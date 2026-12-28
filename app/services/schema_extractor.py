"""Payload schema extractor for DeadHook.

Extracts structural paths and data types from JSON and URL-encoded form payloads.
Does not store or log payload values.

The schema drift analyzer is the only consumer of this module.
The caps bound the work for one webhook payload. A poisoned payload cannot
exhaust memory or starve the analysis of the rest of a batch.
"""

import json
import logging
import urllib.parse
from typing import Any, Optional

# Bound form parsing. A large '&'-packed body must not stall the worker.
MAX_FORM_FIELDS = 1000

logger = logging.getLogger(__name__)


def _json_type_name(val: Any) -> str:
    """Returns the JSON type name for a python value.

    Booleans are checked before integers because bool is an int subclass.
    """
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "boolean"
    if isinstance(val, int):
        return "integer"
    if isinstance(val, float):
        return "number"
    if isinstance(val, str):
        return "string"
    if isinstance(val, list):
        return "array"
    if isinstance(val, dict):
        return "object"
    return "string"


def extract_payload_schema(
    payload: bytes | str | None,
    content_type: str | None,
    *,
    max_fields: int = 500,
    max_depth: int = 8,
    max_payload_bytes: int = 262144,
    max_array_items: int = 100,
    max_nodes: int = 5000,
) -> Optional[dict[str, set[str]]]:
    """Extracts field paths and data types from a webhook payload.

    Returns None for invalid, empty, oversized, or unsupported payloads.
    The caps limit the payload size, the field count, the path depth, the
    array elements visited per node, and the total visited node count.
    """
    if payload is None:
        return None

    if isinstance(payload, bytes):
        if len(payload) > max_payload_bytes:
            return None
        if not payload.strip():
            return None
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif isinstance(payload, str):
        raw_bytes = payload.encode("utf-8")
        if len(raw_bytes) > max_payload_bytes:
            return None
        if not payload.strip():
            return None
        text = payload
    else:
        return None

    # Parse content-type header
    ct = ""
    if content_type:
        ct = content_type.split(";")[0].strip().lower()

    is_json = ct == "application/json" or ct.endswith("+json")
    is_form = ct == "application/x-www-form-urlencoded"
    is_missing = not ct

    if not (is_json or is_form or is_missing):
        return None

    # Determine parser
    parsed_json: Any = None
    parsed_form: Optional[dict[str, list[str]]] = None

    if is_json:
        try:
            parsed_json = json.loads(text)
        except (json.JSONDecodeError, ValueError, RecursionError):
            # json.loads raises RecursionError on deeply nested input.
            # Catch it, so a poisoned webhook payload cannot stop the analysis
            # of the remaining events in a batch.
            return None
    elif is_form:
        try:
            if text.count("&") > MAX_FORM_FIELDS:
                return None
            parsed_form = urllib.parse.parse_qs(
                text,
                keep_blank_values=True,
                max_num_fields=MAX_FORM_FIELDS,
            )
            if not parsed_form:
                return None
        except Exception:
            return None
    else:
        # Missing content-type: try JSON first, then form if text contains "="
        try:
            parsed_json = json.loads(text)
            is_json = True
        except (json.JSONDecodeError, ValueError, RecursionError):
            if "=" in text:
                try:
                    if text.count("&") > MAX_FORM_FIELDS:
                        return None
                    parsed_form = urllib.parse.parse_qs(
                        text,
                        keep_blank_values=True,
                        max_num_fields=MAX_FORM_FIELDS,
                    )
                    if not parsed_form:
                        return None
                    is_form = True
                except Exception:
                    return None
            else:
                return None

    fields: dict[str, set[str]] = {}

    # The field cap and the path length cap bound the memory of the result.

    def _add_path(path: str, type_name: str) -> bool:
        if len(path) > 512:
            return False
        if path in fields:
            fields[path].add(type_name)
            return True
        if len(fields) < max_fields:
            fields[path] = {type_name}
            return True
        return False

    if is_form and parsed_form is not None:
        for key in parsed_form.keys():
            _add_path(key, "string")
        logger.debug(f"Extracted {len(fields)} form schema paths")
        return fields

    # Handle JSON schema extraction
    # The depth cap stops deep recursion on deeply nested payloads.
    # All array elements share one path with an "[]" suffix. The schema does
    # not track indexes, so one large array cannot create many paths. The
    # node budget bounds total traversal work on hostile payloads.
    visited_nodes = {"count": 0}

    def _traverse(val: Any, path: str, depth: int) -> None:
        if len(path) > 512:
            return
        visited_nodes["count"] += 1
        if visited_nodes["count"] > max_nodes:
            return
        t = _json_type_name(val)
        added = _add_path(path, t)
        if not added:
            return
        if depth >= max_depth:
            return

        if t == "object" and isinstance(val, dict):
            for k, child_val in val.items():
                child_path = f"{path}.{k}"
                _traverse(child_val, child_path, depth + 1)
        elif t == "array" and isinstance(val, list):
            if len(val) == 0:
                return
            elem_path = f"{path}[]"
            # Cap the elements visited per array; all elements share one
            # path, so sampling keeps the schema shape intact.
            for elem in val[:max_array_items]:
                _traverse(elem, elem_path, depth + 1)

    if isinstance(parsed_json, dict):
        for k, v in parsed_json.items():
            _traverse(v, k, 1)
    elif isinstance(parsed_json, list):
        for elem in parsed_json:
            _traverse(elem, "[]", 1)
    else:
        # Top-level scalar
        _add_path("$", _json_type_name(parsed_json))

    logger.debug(f"Extracted {len(fields)} JSON schema paths")
    return fields
