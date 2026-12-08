"""Validate parity, placeholders, safety, and dock lengths across locale files.

Run this script in CI or before release to confirm that all four DeadHook
locales (`en`, `es`, `fr`, `nl`) ship complete, safe, and matching catalogs.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from string import Formatter
import sys
from typing import Any

SUPPORTED_LOCALES: tuple[str, ...] = ("en", "es", "fr", "nl")
DEFAULT_LOCALE: str = "en"
EXPECTED_FILES: tuple[str, ...] = (
    "auth.json",
    "client_app.json",
    "client_landing.json",
    "client_public.json",
    "client_tools.json",
    "common.json",
    "dashboard.json",
    "emails.json",
    "endpoints.json",
    "errors.json",
    "event_detail.json",
    "guide.json",
    "integrations.json",
    "landing.json",
    "legal.json",
    "tools.json",
)

DOCK_MAX_LEN: int = 9

# Block raw HTML tags and inline script patterns inside translation strings.
_FORBIDDEN_HTML_RE = re.compile(
    r"(?:<\s*/?\s*(?:script|a\b|div\b|span\b|img\b|iframe\b|svg\b|style\b|object\b|embed\b)"
    r"|\bon(?:error|load|click|focus|mouseover)\s*="
    r"|javascript\s*:)",
    re.IGNORECASE,
)

_FORMATTER = Formatter()


def _flatten_json(
    node: Any,
    prefix: str,
    errors: list[str],
    rel_path: str,
) -> dict[str, str]:
    """Flatten nested JSON objects into dot-separated string entries."""
    out: dict[str, str] = {}
    if not isinstance(node, dict):
        errors.append(f"{rel_path}: expected JSON object at '{prefix or '<root>'}'")
        return out

    for raw_key, value in node.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            errors.append(f"{rel_path}: invalid empty key under '{prefix or '<root>'}'")
            continue
        key = f"{prefix}.{raw_key}" if prefix else raw_key
        if isinstance(value, dict):
            if not value:
                errors.append(f"{rel_path}: empty object at '{key}'")
                continue
            out.update(_flatten_json(value, key, errors, rel_path))
        elif isinstance(value, str):
            out[key] = value
        else:
            errors.append(
                f"{rel_path}: key '{key}' must be a string, got {type(value).__name__}"
            )
    return out


def _extract_placeholders(
    text: str,
    rel_path: str,
    key: str,
    errors: list[str],
) -> set[str]:
    """Return named `{placeholder}` tokens found in a translation string."""
    placeholders: set[str] = set()
    try:
        for _, field_name, _, _ in _FORMATTER.parse(text):
            if field_name is not None:
                placeholders.add(field_name)
    except ValueError as exc:
        errors.append(f"{rel_path}: malformed format string at '{key}': {exc}")
    return placeholders


def _is_dock_key(key: str) -> bool:
    """Return True when a key holds a mobile bottom-dock label."""
    return key.startswith("nav.dock.") or ".nav.dock." in key


def check_locales(locales_dir: Path, *, en_only: bool = False) -> list[str]:
    """Run all parity and safety checks and return a list of error strings."""
    errors: list[str] = []
    locales_to_check = (DEFAULT_LOCALE,) if en_only else SUPPORTED_LOCALES
    expected_set = set(EXPECTED_FILES)

    loaded: dict[str, dict[str, dict[str, str]]] = {}

    for loc in locales_to_check:
        loc_dir = locales_dir / loc
        if not loc_dir.is_dir():
            errors.append(f"Missing locale directory: {loc_dir}")
            continue

        actual_files = sorted(p.name for p in loc_dir.glob("*.json"))
        actual_set = set(actual_files)
        missing_files = sorted(expected_set - actual_set)
        extra_files = sorted(actual_set - expected_set)
        if missing_files:
            errors.append(f"{loc}: missing JSON files: {', '.join(missing_files)}")
        if extra_files:
            errors.append(f"{loc}: unexpected JSON files: {', '.join(extra_files)}")

        loaded[loc] = {}
        for filename in sorted(actual_set & expected_set):
            file_path = loc_dir / filename
            rel_path = f"{loc}/{filename}"
            try:
                raw_text = file_path.read_text(encoding="utf-8")
                parsed = json.loads(raw_text)
            except UnicodeDecodeError as exc:
                errors.append(f"{rel_path}: invalid UTF-8 encoding: {exc}")
                continue
            except json.JSONDecodeError as exc:
                errors.append(f"{rel_path}: invalid JSON: {exc}")
                continue

            flat = _flatten_json(parsed, "", errors, rel_path)
            loaded[loc][filename] = flat

            for key, value in flat.items():
                if not value.strip():
                    errors.append(f"{rel_path}: empty string at '{key}'")
                if _FORBIDDEN_HTML_RE.search(value):
                    errors.append(
                        f"{rel_path}: forbidden HTML or script token at '{key}'"
                    )
                if _is_dock_key(key) and len(value.strip()) > DOCK_MAX_LEN:
                    errors.append(
                        f"{rel_path}: dock label '{key}' is {len(value.strip())} "
                        f"chars (max {DOCK_MAX_LEN}): {value!r}"
                    )
                _extract_placeholders(value, rel_path, key, errors)

    if en_only or DEFAULT_LOCALE not in loaded:
        return errors

    en_files = loaded[DEFAULT_LOCALE]
    for loc in SUPPORTED_LOCALES:
        if loc == DEFAULT_LOCALE or loc not in loaded:
            continue
        for filename in EXPECTED_FILES:
            if filename not in en_files or filename not in loaded[loc]:
                continue
            en_map = en_files[filename]
            loc_map = loaded[loc][filename]
            rel_path = f"{loc}/{filename}"

            en_keys = set(en_map.keys())
            loc_keys = set(loc_map.keys())
            missing_keys = sorted(en_keys - loc_keys)
            extra_keys = sorted(loc_keys - en_keys)
            if missing_keys:
                errors.append(
                    f"{rel_path}: missing {len(missing_keys)} key(s): "
                    f"{', '.join(missing_keys[:10])}"
                )
            if extra_keys:
                errors.append(
                    f"{rel_path}: extra {len(extra_keys)} key(s): "
                    f"{', '.join(extra_keys[:10])}"
                )

            for key in sorted(en_keys & loc_keys):
                en_ph = _extract_placeholders(
                    en_map[key], f"{DEFAULT_LOCALE}/{filename}", key, []
                )
                loc_ph = _extract_placeholders(loc_map[key], rel_path, key, [])
                if en_ph != loc_ph:
                    errors.append(
                        f"{rel_path}: placeholder mismatch at '{key}': "
                        f"expected {sorted(en_ph)}, got {sorted(loc_ph)}"
                    )

    return errors


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments, execute parity checks, and return exit code."""
    parser = argparse.ArgumentParser(
        description="Check parity and safety across DeadHook i18n JSON catalogs."
    )
    parser.add_argument(
        "--locales-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "app" / "locales",
        help="Path to the locales root directory.",
    )
    parser.add_argument(
        "--en-only",
        action="store_true",
        help="Validate only the canonical English catalogs.",
    )
    args = parser.parse_args(argv)

    errors = check_locales(args.locales_dir, en_only=args.en_only)
    if errors:
        print(f"i18n parity check FAILED with {len(errors)} error(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    scope = "en only" if args.en_only else ", ".join(SUPPORTED_LOCALES)
    print(f"i18n parity check PASSED ({scope}; {len(EXPECTED_FILES)} files each).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
