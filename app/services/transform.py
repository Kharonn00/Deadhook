"""Webhook payload transformation and field mapping service.

Provides a declarative mutation engine for outbound webhook payloads.
Preserves raw payload bytes in storage while modifying downstream dispatches.

The dispatcher applies the rules of an endpoint before each delivery to a target.
The stored event keeps the original payload bytes. Only the outbound copy changes.
"""

import copy
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple, Union

from app.config import settings
from app.services.i18n import DEFAULT_LOCALE, t

logger = logging.getLogger(__name__)

# Maximum depth and list index bounds to prevent memory exhaustion (OOM)
MAX_PATH_DEPTH = 12
MAX_PATH_INDEX = 100


class TransformValidationError(ValueError):
    """Carry a translation code and parameters on a transform path error.

    The string representation stays in English for logs and unit tests.
    UI sandbox routes translate code and params for the caller locale.
    """

    def __init__(self, message: str, code: str, **params: object) -> None:
        super().__init__(message)
        self.code = code
        self.params = params


def parse_path(path_str: str) -> List[Union[str, int]]:
    """Parses a dot-notation or array-bracket path string into token components.
    
    Examples:
        'user.profile.email' -> ['user', 'profile', 'email']
        'items[0].sku' -> ['items', 0, 'sku']
        'items.0.sku' -> ['items', 0, 'sku']
    """
    if not path_str or not isinstance(path_str, str):
        return []
    
    # Normalize array brackets 'items[0]' to 'items.0' (ASCII digits only)
    normalized = re.sub(r"\[([0-9]+)\]", r".\1", path_str.strip())
    parts: List[Union[str, int]] = []
    for token in normalized.split("."):
        token = token.strip()
        if not token:
            continue
        if token.isascii() and token.isdigit():
            if len(token) > 7:
                raise TransformValidationError(
                    f"Path index '{token}' exceeds maximum of {MAX_PATH_INDEX}",
                    "errors.validation.dh_transform_path_index_max",
                    index=token,
                    max_index=MAX_PATH_INDEX,
                )
            idx = int(token)
            if idx > MAX_PATH_INDEX:
                raise TransformValidationError(
                    f"Path index {idx} exceeds maximum of {MAX_PATH_INDEX}",
                    "errors.validation.dh_transform_path_index_max",
                    index=idx,
                    max_index=MAX_PATH_INDEX,
                )
            parts.append(idx)
        else:
            parts.append(token)
        if len(parts) > MAX_PATH_DEPTH:
            raise TransformValidationError(
                f"Path exceeds maximum depth of {MAX_PATH_DEPTH}",
                "errors.validation.dh_transform_path_depth_max",
                max_depth=MAX_PATH_DEPTH,
            )
    return parts


def get_path(data: Any, path_tokens: List[Union[str, int]]) -> Tuple[bool, Any]:
    """Retrieves a value at the specified path tokens.
    
    Returns:
        (found: bool, value: Any)
    """
    curr = data
    for token in path_tokens:
        if isinstance(token, str):
            if isinstance(curr, dict) and token in curr:
                curr = curr[token]
            else:
                return False, None
        elif isinstance(token, int):
            if isinstance(curr, list) and 0 <= token < len(curr):
                curr = curr[token]
            else:
                return False, None
        else:
            return False, None
    return True, curr


def set_path(data: Any, path_tokens: List[Union[str, int]], value: Any) -> Any:
    """Sets a value at the specified path tokens, creating intermediate dicts as needed.
    
    Returns the root data object (which may be newly created if data was empty).
    A path over a value with an unexpected container type is a silent no-op.
    The caller decides between fail-closed and fail-open behavior.
    """
    if not path_tokens:
        return value
    if len(path_tokens) > MAX_PATH_DEPTH:
        raise TransformValidationError(
            f"Path exceeds maximum depth of {MAX_PATH_DEPTH}",
            "errors.validation.dh_transform_path_depth_max",
            max_depth=MAX_PATH_DEPTH,
        )

    if not isinstance(data, (dict, list)):
        data = {}

    curr = data
    for i, token in enumerate(path_tokens[:-1]):
        next_token = path_tokens[i + 1]
        if isinstance(token, str):
            if not isinstance(curr, dict):
                return data
            if token not in curr or not isinstance(curr[token], (dict, list)):
                curr[token] = [] if isinstance(next_token, int) else {}
            curr = curr[token]
        elif isinstance(token, int):
            if not isinstance(curr, list):
                return data
            if token < 0 or token > MAX_PATH_INDEX:
                raise TransformValidationError(
                    f"Path index {token} exceeds maximum of {MAX_PATH_INDEX}",
                    "errors.validation.dh_transform_path_index_max",
                    index=token,
                    max_index=MAX_PATH_INDEX,
                )
            # Extend list if index is beyond current bounds
            while len(curr) <= token:
                curr.append({} if isinstance(next_token, str) else [])
            curr = curr[token]
        else:
            return data

    last_token = path_tokens[-1]
    if isinstance(last_token, str) and isinstance(curr, dict):
        curr[last_token] = value
    elif isinstance(last_token, int) and isinstance(curr, list):
        if last_token < 0 or last_token > MAX_PATH_INDEX:
            raise TransformValidationError(
                f"Path index {last_token} exceeds maximum of {MAX_PATH_INDEX}",
                "errors.validation.dh_transform_path_index_max",
                index=last_token,
                max_index=MAX_PATH_INDEX,
            )
        while len(curr) <= last_token:
            curr.append(None)
        curr[last_token] = value

    return data


def delete_path(data: Any, path_tokens: List[Union[str, int]]) -> bool:
    """Deletes a key or list element at the specified path tokens.
    
    Returns True if an element was found and deleted, False otherwise.
    """
    if not path_tokens or not isinstance(data, (dict, list)):
        return False

    curr = data
    for token in path_tokens[:-1]:
        if isinstance(token, str):
            if isinstance(curr, dict) and token in curr:
                curr = curr[token]
            else:
                return False
        elif isinstance(token, int):
            if isinstance(curr, list) and 0 <= token < len(curr):
                curr = curr[token]
            else:
                return False
        else:
            return False

    last_token = path_tokens[-1]
    if isinstance(last_token, str) and isinstance(curr, dict) and last_token in curr:
        del curr[last_token]
        return True
    elif isinstance(last_token, int) and isinstance(curr, list) and 0 <= last_token < len(curr):
        curr.pop(last_token)
        return True

    return False


def apply_transformations(
    payload: Union[bytes, str, dict, list],
    rules: Optional[List[Dict[str, Any]]],
    *,
    compact: bool = True,
    locale: str = DEFAULT_LOCALE,
) -> Tuple[bytes, bool, Optional[str]]:
    """Executes a sequence of declarative transformation rules on a JSON payload.
    
    Supported Actions:
      - 'extract_root': Unwraps the sub-object at 'path' as the top-level payload.
      - 'rename': Moves value from 'from_path' to 'to_path'.
      - 'remove': Deletes the field at 'path'.
      - 'set': Inserts constant 'value' at 'path'.
      - 'mask': Obfuscates string/number at 'path' (supports optional 'keep_last').

    Returns:
        (transformed_bytes, was_modified, error_or_summary)
    """
    if not rules:
        if isinstance(payload, bytes):
            return payload, False, None
        if isinstance(payload, str):
            return payload.encode("utf-8"), False, None
        return json.dumps(payload, indent=2).encode("utf-8"), False, None

    # Parse payload if bytes or str
    if isinstance(payload, (bytes, str)):
        try:
            raw_text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
            data = json.loads(raw_text)
        except Exception:
            # Non-JSON or non-UTF-8 payloads cannot be safely mutated; return raw bytes
            raw_bytes = payload if isinstance(payload, bytes) else payload.encode("utf-8")
            return raw_bytes, False, t(locale, "errors.api.transform_not_json")
    else:
        # Copy dict or list input. The caller keeps the original object unmutated.
        data = copy.deepcopy(payload)

    was_modified = False

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        action = str(rule.get("action", "")).lower().strip()

        if action == "extract_root":
            path_str = rule.get("path")
            if path_str:
                tokens = parse_path(path_str)
                found, extracted = get_path(data, tokens)
                if found and extracted is not None:
                    # `extracted` already references fresh data: parsed JSON,
                    # or the single input copy at the top of this function.
                    # A second deepcopy per rule is redundant and quadratic
                    # for stacked extract_root rules.
                    data = extracted
                    was_modified = True

        elif action == "rename":
            from_path = rule.get("from_path")
            to_path = rule.get("to_path")
            if from_path and to_path and from_path != to_path:
                from_tokens = parse_path(from_path)
                to_tokens = parse_path(to_path)
                found, val = get_path(data, from_tokens)
                if found:
                    delete_path(data, from_tokens)
                    data = set_path(data, to_tokens, val)
                    was_modified = True

        elif action in ("remove", "delete"):
            path_str = rule.get("path")
            if path_str:
                tokens = parse_path(path_str)
                if delete_path(data, tokens):
                    was_modified = True

        elif action in ("set", "insert"):
            path_str = rule.get("path")
            if path_str:
                tokens = parse_path(path_str)
                val = rule.get("value")
                data = set_path(data, tokens, val)
                was_modified = True

        elif action == "mask":
            path_str = rule.get("path")
            if path_str:
                tokens = parse_path(path_str)
                found, val = get_path(data, tokens)
                if found and val is not None:
                    val_str = str(val)
                    try:
                        keep_last = max(0, int(rule.get("keep_last", 0) or 0))
                    except (ValueError, TypeError):
                        keep_last = 0
                    mask_char = str(rule.get("mask_char", "*") or "*")[0]
                    if keep_last > 0 and len(val_str) > keep_last:
                        masked = (mask_char * (len(val_str) - keep_last)) + val_str[-keep_last:]
                    else:
                        masked = mask_char * len(val_str) if len(val_str) > 0 else "***"
                    data = set_path(data, tokens, masked)
                    was_modified = True

    try:
        # Reject a result over MAX_BODY_BYTES. The target would refuse the
        # oversized body, so return the raw bytes and fail closed instead.
        dump_kwargs = {"separators": (",", ":")} if compact else {"indent": 2}
        transformed_bytes = json.dumps(data, **dump_kwargs).encode("utf-8")
        if len(transformed_bytes) > settings.MAX_BODY_BYTES:
            if isinstance(payload, bytes):
                raw_bytes = payload
            elif isinstance(payload, str):
                raw_bytes = payload.encode("utf-8")
            else:
                raw_bytes = json.dumps(payload, **dump_kwargs).encode("utf-8")
            return (
                raw_bytes,
                False,
                t(
                    locale,
                    "errors.api.transform_too_large",
                    size=len(transformed_bytes),
                    max_bytes=settings.MAX_BODY_BYTES,
                ),
            )
        return transformed_bytes, was_modified, None
    except Exception as exc:
        raw_bytes = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
        return (
            raw_bytes,
            False,
            t(locale, "errors.api.transform_serialization_error", error=str(exc)),
        )
