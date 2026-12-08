"""Provide zero-dependency internationalization, formatting, and locale routing.

This module loads JSON catalogs into immutable in-memory mappings at startup.
It provides translation lookup, CLDR plural selection, pure-Python number and
date formatters, RFC 9110 Accept-Language negotiation, URL prefix helpers,
localized HTTP exceptions, and startup-compiled client JavaScript bundles.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional, Union
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, Request

logger = logging.getLogger("deadhook.i18n")

SUPPORTED_LOCALES: tuple[str, ...] = ("en", "es", "fr", "nl")
NON_DEFAULT_LOCALES: tuple[str, ...] = ("es", "fr", "nl")
DEFAULT_LOCALE: str = "en"
LOCALE_COOKIE_NAME: str = "deadhook_locale"

BCP47_TAGS: Mapping[str, str] = MappingProxyType(
    {
        "en": "en-US",
        "es": "es-ES",
        "fr": "fr-FR",
        "nl": "nl-NL",
    }
)

OG_LOCALES: Mapping[str, str] = MappingProxyType(
    {
        "en": "en_US",
        "es": "es_ES",
        "fr": "fr_FR",
        "nl": "nl_NL",
    }
)

LOCALE_ENDONYMS: Mapping[str, str] = MappingProxyType(
    {
        "en": "English",
        "es": "Español",
        "fr": "Français",
        "nl": "Nederlands",
    }
)

SUPPORTED_LOCALE_SET: frozenset[str] = frozenset(SUPPORTED_LOCALES)
NON_DEFAULT_LOCALE_SET: frozenset[str] = frozenset(NON_DEFAULT_LOCALES)

# Tier 1 routes are public and indexable, so their locale comes from the path.
TIER1_PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/landing",
        "/privacy",
        "/terms",
        "/register",
        "/signup",
        "/guide",
        "/tools",
        "/tools/hmac-verifier",
        "/tools/backoff-calculator",
        "/tools/payload-transform",
        "/integrations",
        "/integrations/stripe",
        "/integrations/shopify",
        "/integrations/github",
        "/integrations/twilio",
    }
)
CANONICAL_TIER1_PATHS: tuple[str, ...] = (
    "/",
    "/guide",
    "/tools",
    "/tools/hmac-verifier",
    "/tools/backoff-calculator",
    "/tools/payload-transform",
    "/integrations",
    "/integrations/stripe",
    "/integrations/shopify",
    "/integrations/github",
    "/integrations/twilio",
    "/privacy",
    "/terms",
    "/register",
)
_TIER1_CANONICAL_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "/landing": "/",
        "/signup": "/register",
    }
)

CLIENT_BUNDLE_NAMES: tuple[str, ...] = ("public", "landing", "tools", "app")
_CLIENT_BUNDLE_NAMESPACES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "public": ("client_public",),
        "landing": ("client_public", "client_landing"),
        "tools": ("client_public", "client_tools"),
        "app": ("client_public", "client_app"),
    }
)

LOCALES_DIR: Path = Path(__file__).resolve().parent.parent / "locales"

# Use U+00A0 (NBSP) for French grouping because both shipped .woff2 fonts
# include U+00A0 and omit U+202F (NNBSP).
_NUMBER_SEPARATORS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "en": (",", "."),
        "es": (".", ","),
        "fr": ("\u00a0", ","),
        "nl": (".", ","),
    }
)

_MONTHS_LONG: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "en": (
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ),
        "es": (
            "enero",
            "febrero",
            "marzo",
            "abril",
            "mayo",
            "junio",
            "julio",
            "agosto",
            "septiembre",
            "octubre",
            "noviembre",
            "diciembre",
        ),
        "fr": (
            "janvier",
            "février",
            "mars",
            "avril",
            "mai",
            "juin",
            "juillet",
            "août",
            "septembre",
            "octobre",
            "novembre",
            "décembre",
        ),
        "nl": (
            "januari",
            "februari",
            "maart",
            "april",
            "mei",
            "juni",
            "juli",
            "augustus",
            "september",
            "oktober",
            "november",
            "december",
        ),
    }
)

_MONTHS_SHORT: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "en": (
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        ),
        "es": (
            "ene",
            "feb",
            "mar",
            "abr",
            "may",
            "jun",
            "jul",
            "ago",
            "sep",
            "oct",
            "nov",
            "dic",
        ),
        "fr": (
            "janv.",
            "févr.",
            "mars",
            "avr.",
            "mai",
            "juin",
            "juil.",
            "août",
            "sept.",
            "oct.",
            "nov.",
            "déc.",
        ),
        "nl": (
            "jan",
            "feb",
            "mrt",
            "apr",
            "mei",
            "jun",
            "jul",
            "aug",
            "sep",
            "okt",
            "nov",
            "dec",
        ),
    }
)


@dataclass(slots=True, frozen=True)
class CompiledClientBundle:
    """Store a precompiled client translation JavaScript bundle and hashes."""

    body: bytes
    version: str
    etag: str


_CATALOGS: Mapping[str, Mapping[str, str]] = MappingProxyType({})
_NAMESPACES: Mapping[str, Mapping[str, Mapping[str, str]]] = MappingProxyType({})
_CLIENT_BUNDLES: Mapping[tuple[str, str], CompiledClientBundle] = MappingProxyType({})


def is_supported_locale(value: Optional[str]) -> bool:
    """Return True when the input matches a supported locale code."""
    if not isinstance(value, str):
        return False
    return value.strip().lower() in SUPPORTED_LOCALE_SET


def validate_locale(
    value: Optional[str],
    default: str = DEFAULT_LOCALE,
) -> str:
    """Return a canonical supported locale code, or the fallback value."""
    if isinstance(value, str):
        cleaned = value.strip().lower()
        for code in SUPPORTED_LOCALES:
            if cleaned == code:
                return code
    return default


def _flatten_catalog(
    node: Any,
    prefix: str = "",
    *,
    source: str = "",
) -> dict[str, str]:
    """Flatten nested JSON objects into dot-separated key-value pairs.

    Supports both flat dotted keys with plural sub-objects and nested dicts.
    """
    flattened: dict[str, str] = {}
    if not isinstance(node, dict):
        logger.warning(
            "Skip non-object catalog root in %s (got %s).",
            source or "catalog",
            type(node).__name__,
        )
        return flattened

    for raw_key, value in node.items():
        key = f"{prefix}.{raw_key}" if prefix else str(raw_key)
        if isinstance(value, dict):
            flattened.update(_flatten_catalog(value, key, source=source))
        elif isinstance(value, str):
            flattened[key] = value
        else:
            logger.warning(
                "Skip non-string catalog value at %s in %s (got %s).",
                key,
                source or "catalog",
                type(value).__name__,
            )
    return flattened


def _build_client_bundles(
    namespaces: Mapping[str, Mapping[str, Mapping[str, str]]],
) -> Mapping[tuple[str, str], CompiledClientBundle]:
    """Compile route-scoped client JavaScript bundles in memory.

    Each bundle merges English fallbacks first so missing locale keys do not
    require a second browser request. It also includes `errors.fields.*` keys
    so client validation formatting can localize Pydantic field names.
    """
    compiled: dict[tuple[str, str], CompiledClientBundle] = {}
    en_namespaces = namespaces.get(DEFAULT_LOCALE, {})
    en_field_labels = {
        key: val
        for key, val in en_namespaces.get("errors", {}).items()
        if key.startswith("errors.fields.")
    }

    for bundle_name, ns_names in _CLIENT_BUNDLE_NAMESPACES.items():
        for loc in SUPPORTED_LOCALES:
            loc_namespaces = namespaces.get(loc, {})
            merged: dict[str, str] = dict(en_field_labels)
            for ns_name in ns_names:
                merged.update(en_namespaces.get(ns_name, {}))
            if loc != DEFAULT_LOCALE:
                for key, val in loc_namespaces.get("errors", {}).items():
                    if key.startswith("errors.fields."):
                        merged[key] = val
                for ns_name in ns_names:
                    merged.update(loc_namespaces.get(ns_name, {}))

            # ensure_ascii=True escapes U+2028/U+2029 and non-ASCII safely.
            payload_json = json.dumps(
                merged,
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            )
            body = f"window.__DH_I18N__=Object.freeze({payload_json});\n".encode(
                "utf-8"
            )
            version = hashlib.sha256(body).hexdigest()[:10]
            etag = f'"{bundle_name}-{loc}-{version}"'
            compiled[(bundle_name, loc)] = CompiledClientBundle(
                body=body,
                version=version,
                etag=etag,
            )

    return MappingProxyType(compiled)


def reload_catalogs(locales_dir: Optional[Path] = None) -> None:
    """Load all locale JSON files into immutable mappings and rebuild bundles.

    Reading JSON files once at startup avoids per-request disk I/O.
    """
    global _CATALOGS, _NAMESPACES, _CLIENT_BUNDLES

    base_dir = Path(locales_dir) if locales_dir is not None else LOCALES_DIR
    merged_by_locale: dict[str, Mapping[str, str]] = {}
    ns_by_locale: dict[str, Mapping[str, Mapping[str, str]]] = {}

    for loc in SUPPORTED_LOCALES:
        loc_dir = base_dir / loc
        loc_merged: dict[str, str] = {}
        loc_namespaces: dict[str, Mapping[str, str]] = {}

        if loc_dir.is_dir():
            for json_path in sorted(loc_dir.glob("*.json")):
                try:
                    raw = json.loads(json_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    logger.error(
                        "Failed to load locale file %s: %s",
                        json_path,
                        exc,
                    )
                    continue
                flat = _flatten_catalog(raw, source=str(json_path))
                loc_namespaces[json_path.stem] = MappingProxyType(flat)
                loc_merged.update(flat)

        merged_by_locale[loc] = MappingProxyType(loc_merged)
        ns_by_locale[loc] = MappingProxyType(loc_namespaces)

    _CATALOGS = MappingProxyType(merged_by_locale)
    _NAMESPACES = MappingProxyType(ns_by_locale)
    _CLIENT_BUNDLES = _build_client_bundles(_NAMESPACES)


def get_catalog(locale: str) -> Mapping[str, str]:
    """Return the immutable flattened catalog for one locale."""
    loc = validate_locale(locale)
    return _CATALOGS.get(loc, MappingProxyType({}))


def get_namespace_catalog(locale: str, namespace: str) -> Mapping[str, str]:
    """Return the immutable catalog for one locale and JSON file stem."""
    loc = validate_locale(locale)
    return _NAMESPACES.get(loc, {}).get(namespace, MappingProxyType({}))


def t(locale: str, key: str, /, **params: Any) -> str:
    """Resolve a translation key with English and raw-key fallback.

    Format failures log a warning and return the fallback string without
    raising an exception.
    """
    loc = validate_locale(locale)
    loc_catalog = _CATALOGS.get(loc)
    en_catalog = _CATALOGS.get(DEFAULT_LOCALE)

    template: Optional[str] = None
    from_default = False
    if loc_catalog is not None and key in loc_catalog:
        template = loc_catalog[key]
    elif en_catalog is not None and key in en_catalog:
        template = en_catalog[key]
        from_default = True
    else:
        return key

    if not params:
        return template

    try:
        return template.format(**params)
    except (KeyError, ValueError, IndexError) as exc:
        logger.warning(
            "Translation format failed for locale=%s key=%s: %s",
            loc,
            key,
            exc,
        )
        if not from_default and en_catalog is not None and key in en_catalog:
            try:
                return en_catalog[key].format(**params)
            except (KeyError, ValueError, IndexError):
                return en_catalog[key]
        return template


def plural_category(locale: str, count: Union[int, float]) -> str:
    """Return the CLDR cardinal plural category (`one` or `other`).

    French treats 0 and 1 as `one`. English, Spanish, and Dutch treat only
    exact integer 1 as `one`.
    """
    loc = validate_locale(locale)
    if isinstance(count, bool):
        numeric: Union[int, float] = int(count)
    else:
        numeric = count

    if loc == "fr":
        return "one" if int(abs(numeric)) in (0, 1) else "other"
    if isinstance(numeric, int) and abs(numeric) == 1:
        return "one"
    return "other"


def tn(
    locale: str,
    key: str,
    n: Union[int, float],
    /,
    count: Optional[str] = None,
    **params: Any,
) -> str:
    """Resolve a pluralized translation key for the given count.

    `n` selects the plural category. `count` optionally overrides the rendered
    `{count}` value, for example a locale-formatted number string.
    """
    loc = validate_locale(locale)
    category = plural_category(loc, n)
    merged_params = {"count": count if count is not None else n, **params}

    candidate = f"{key}.{category}"
    loc_catalog = _CATALOGS.get(loc, {})
    en_catalog = _CATALOGS.get(DEFAULT_LOCALE, {})
    if candidate in loc_catalog or candidate in en_catalog:
        return t(loc, candidate, **merged_params)

    fallback_key = f"{key}.other"
    if fallback_key in loc_catalog or fallback_key in en_catalog:
        return t(loc, fallback_key, **merged_params)

    return t(loc, key, **merged_params)


def _group_integer_digits(digits: str, separator: str) -> str:
    """Insert a grouping separator every three digits from the right."""
    if len(digits) <= 3:
        return digits
    chunks: list[str] = []
    idx = len(digits)
    while idx > 0:
        start = max(0, idx - 3)
        chunks.append(digits[start:idx])
        idx = start
    chunks.reverse()
    return separator.join(chunks)


def format_number(
    n: Union[int, float, Decimal],
    locale: str = DEFAULT_LOCALE,
    max_dec: Optional[int] = None,
    *,
    min_dec: int = 0,
) -> str:
    """Format a number with locale grouping and decimal separators.

    Does not depend on OS locale packages in container images.
    """
    loc = validate_locale(locale)
    group_sep, dec_sep = _NUMBER_SEPARATORS[loc]
    negative = n < 0
    abs_val = abs(n)

    if max_dec is not None:
        raw = f"{abs_val:.{max_dec}f}"
        if "." in raw:
            int_part, frac_part = raw.split(".", 1)
            if min_dec < max_dec:
                trimmed = frac_part.rstrip("0")
                if len(trimmed) < min_dec:
                    trimmed = frac_part[:min_dec]
                frac_part = trimmed
        else:
            int_part, frac_part = raw, ""
    elif isinstance(abs_val, int) and not isinstance(abs_val, bool):
        int_part, frac_part = str(abs_val), ""
    else:
        raw = format(abs_val, "f")
        if "." in raw:
            int_part, frac_part = raw.split(".", 1)
            frac_part = frac_part.rstrip("0")
        else:
            int_part, frac_part = raw, ""

    grouped = _group_integer_digits(int_part, group_sep)
    formatted = f"{grouped}{dec_sep}{frac_part}" if frac_part else grouped
    if negative and formatted != "0":
        return f"-{formatted}"
    return formatted


def format_percent(
    pct: Union[int, float],
    locale: str = DEFAULT_LOCALE,
    max_dec: int = 1,
) -> str:
    """Format a percentage value with locale percent spacing."""
    loc = validate_locale(locale)
    number = format_number(pct, loc, max_dec=max_dec)
    if loc in ("es", "fr"):
        return f"{number}\u00a0%"
    return f"{number}%"


def format_ms(
    ms: Union[int, float],
    locale: str = DEFAULT_LOCALE,
    max_dec: int = 1,
) -> str:
    """Format a latency value in milliseconds."""
    loc = validate_locale(locale)
    number = format_number(ms, loc, max_dec=max_dec)
    spacer = " " if loc == "en" else "\u00a0"
    return f"{number}{spacer}ms"


def format_bytes(
    value: Union[int, float],
    unit: str,
    locale: str = DEFAULT_LOCALE,
    max_dec: Optional[int] = 1,
) -> str:
    """Format a byte size value while keeping standard unit tokens."""
    loc = validate_locale(locale)
    number = format_number(value, loc, max_dec=max_dec)
    spacer = " " if loc == "en" else "\u00a0"
    return f"{number}{spacer}{unit}"


def format_currency(
    amount: Union[int, float, Decimal],
    locale: str = DEFAULT_LOCALE,
    currency: str = "USD",
) -> str:
    """Format a monetary amount using locale currency conventions."""
    loc = validate_locale(locale)
    negative = amount < 0
    abs_amount = abs(amount)

    if isinstance(abs_amount, int) or abs_amount == int(abs_amount):
        num = format_number(int(abs_amount), loc, max_dec=0)
    else:
        num = format_number(abs_amount, loc, max_dec=2, min_dec=2)

    sign = "-" if negative and num != "0" else ""
    code = currency.strip().upper()
    if code == "USD":
        if loc == "en":
            return f"{sign}${num}"
        if loc == "es":
            return f"{sign}{num}\u00a0US$"
        if loc == "fr":
            return f"{sign}{num}\u00a0$US"
        return f"{sign}US$\u00a0{num}"

    if loc in ("en", "nl"):
        return f"{sign}{code}\u00a0{num}"
    return f"{sign}{num}\u00a0{code}"


def format_date(
    d: Union[date, datetime],
    locale: str = DEFAULT_LOCALE,
    style: str = "long",
) -> str:
    """Format a date or datetime object using pure-Python month tables."""
    loc = validate_locale(locale)
    month_idx = d.month - 1

    if style == "short":
        if loc == "en":
            return f"{d.month:02d}/{d.day:02d}/{d.year:04d}"
        if loc == "nl":
            return f"{d.day:02d}-{d.month:02d}-{d.year:04d}"
        return f"{d.day:02d}/{d.month:02d}/{d.year:04d}"

    if style == "medium":
        month_short = _MONTHS_SHORT[loc][month_idx]
        if loc == "en":
            return f"{month_short} {d.day}, {d.year}"
        return f"{d.day} {month_short} {d.year}"

    month_long = _MONTHS_LONG[loc][month_idx]
    if loc == "en":
        return f"{month_long} {d.day}, {d.year}"
    if loc == "es":
        return f"{d.day} de {month_long} de {d.year}"
    return f"{d.day} {month_long} {d.year}"


def parse_accept_language(header: Optional[str]) -> Optional[str]:
    """Negotiate the best supported locale from an Accept-Language header.

    Follows RFC 9110 q-value ordering and matches primary language subtags.
    """
    if not header or not isinstance(header, str):
        return None

    candidates: list[tuple[float, int, str]] = []
    for index, raw_part in enumerate(header.split(",")):
        part = raw_part.strip()
        if not part:
            continue
        segments = [seg.strip() for seg in part.split(";")]
        tag = segments[0].lower()
        if not tag or tag == "*":
            continue

        q_value = 1.0
        invalid_q = False
        for param in segments[1:]:
            if param.lower().startswith("q="):
                try:
                    parsed_q = float(param[2:].strip())
                except ValueError:
                    invalid_q = True
                    break
                if parsed_q < 0.0 or parsed_q > 1.0:
                    invalid_q = True
                    break
                q_value = parsed_q
        if invalid_q or q_value <= 0.0:
            continue

        base_tag = tag.split("-", 1)[0].strip()
        if base_tag in SUPPORTED_LOCALE_SET:
            candidates.append((q_value, index, base_tag))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates[0][2]


def resolve_request_locale(
    request: Request,
    *,
    path_locale: Optional[str] = None,
    allow_query_lang: bool = False,
) -> str:
    """Resolve the active locale for an HTTP request.

    Tier 1 public routes pass `path_locale` so responses never vary on cookies
    or Accept-Language. Tier 2 and API routes resolve from optional query param,
    cookie, Accept-Language, and English default.
    """
    if path_locale is not None:
        return validate_locale(path_locale, default=DEFAULT_LOCALE)

    if allow_query_lang:
        query_lang = request.query_params.get("lang")
        if is_supported_locale(query_lang):
            return validate_locale(query_lang)

    cookie_lang = request.cookies.get(LOCALE_COOKIE_NAME)
    if is_supported_locale(cookie_lang):
        return validate_locale(cookie_lang)

    header_lang = parse_accept_language(request.headers.get("accept-language"))
    if header_lang is not None:
        return header_lang

    return DEFAULT_LOCALE


def _strip_locale_prefix(path: str) -> str:
    """Remove a leading non-default locale segment from a URL path."""
    if not path.startswith("/"):
        return path
    for loc in NON_DEFAULT_LOCALES:
        prefix = f"/{loc}"
        if path == prefix or path == f"{prefix}/":
            return "/"
        if path.startswith(f"{prefix}/"):
            return path[len(prefix) :]
    return path


def locale_url(path: str, locale: str) -> str:
    """Apply a locale subpath prefix to Tier 1 public paths only.

    Leaves Tier 2 app routes and Tier 3 machine routes unprefixed. Preserves
    query strings and URL fragments.
    """
    loc = validate_locale(locale)
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc:
        return path

    bare_path = _strip_locale_prefix(parsed.path or "/")
    if bare_path != "/" and bare_path.endswith("/"):
        bare_path = bare_path.rstrip("/")

    if bare_path not in TIER1_PUBLIC_PATHS:
        return path

    if loc == DEFAULT_LOCALE:
        target_path = bare_path
    elif bare_path == "/":
        target_path = f"/{loc}"
    else:
        target_path = f"/{loc}{bare_path}"

    return urlunsplit(("", "", target_path, parsed.query, parsed.fragment))


def canonical_path_for(path: str) -> str:
    """Return the bare canonical path for any Tier 1 route or alias."""
    bare = _strip_locale_prefix(path or "/")
    if bare != "/" and bare.endswith("/"):
        bare = bare.rstrip("/")
    return _TIER1_CANONICAL_ALIASES.get(bare, bare)


def canonical_url_for(base_url: str, canonical_path: str, locale: str) -> str:
    """Build the absolute canonical URL for a Tier 1 public page and locale."""
    base = base_url.rstrip("/")
    canon_bare = canonical_path_for(canonical_path)
    localized_path = locale_url(canon_bare, locale)
    return f"{base}{localized_path}"


def build_hreflang_alternates(
    base_url: str,
    canonical_path: str,
) -> list[tuple[str, str]]:
    """Return the five bidirectional hreflang entries for a Tier 1 page."""
    alternates: list[tuple[str, str]] = [
        (loc, canonical_url_for(base_url, canonical_path, loc))
        for loc in SUPPORTED_LOCALES
    ]
    alternates.append(
        ("x-default", canonical_url_for(base_url, canonical_path, DEFAULT_LOCALE))
    )
    return alternates


def build_i18n_client_config(locale: str) -> dict[str, Any]:
    """Return the JSON metadata island consumed by client scripts."""
    loc = validate_locale(locale)
    return {
        "locale": loc,
        "bcp47": BCP47_TAGS[loc],
        "prefix": "" if loc == DEFAULT_LOCALE else f"/{loc}",
        "homeUrl": "/" if loc == DEFAULT_LOCALE else f"/{loc}",
        "supported": list(SUPPORTED_LOCALES),
    }


def get_client_bundle(bundle: str, locale: str) -> Optional[CompiledClientBundle]:
    """Return the precompiled JS bundle for a valid bundle name and locale."""
    if bundle not in CLIENT_BUNDLE_NAMES or not is_supported_locale(locale):
        return None
    return _CLIENT_BUNDLES.get((bundle, locale.strip().lower()))


def client_bundle_url(bundle: str, locale: str) -> str:
    """Return the versioned URL for a compiled client translation bundle."""
    loc = validate_locale(locale)
    bundle_key = bundle if bundle in CLIENT_BUNDLE_NAMES else "public"
    compiled = _CLIENT_BUNDLES.get((bundle_key, loc))
    version = compiled.version if compiled is not None else "0"
    return f"/i18n/{bundle_key}-{loc}.js?v={version}"


def has_plural_key(locale: str, key: str) -> bool:
    """Return True when `<key>.other` exists in the locale or English catalog."""
    loc = validate_locale(locale)
    other_key = f"{key}.other"
    return (
        other_key in _CATALOGS.get(loc, {})
        or other_key in _CATALOGS.get(DEFAULT_LOCALE, {})
    )


def has_translation_key(locale: str, key: str) -> bool:
    """Return True when `key` exists in the locale or English catalog."""
    loc = validate_locale(locale)
    return (
        key in _CATALOGS.get(loc, {})
        or key in _CATALOGS.get(DEFAULT_LOCALE, {})
    )


def resolve_error_detail(
    locale: str,
    error_code: str,
    error_params: Optional[Mapping[str, Any]] = None,
    *,
    fallback: Optional[str] = None,
) -> str:
    """Resolve a localized error string, using plural rules when applicable.

    Uses `tn()` when `count` is present in `error_params` and `<error_code>.other`
    exists in the catalog. Resolves an optional `prefix_code` parameter into
    `prefix` before formatting.
    """
    loc = validate_locale(locale)
    params: dict[str, Any] = dict(error_params) if error_params else {}

    if "prefix_code" in params and "prefix" not in params:
        prefix_code = params.pop("prefix_code")
        if isinstance(prefix_code, str) and prefix_code:
            params["prefix"] = t(loc, prefix_code)

    if "count" in params and has_plural_key(loc, error_code):
        count_val = params.pop("count")
        return tn(loc, error_code, count_val, **params)

    if has_translation_key(loc, error_code):
        return t(loc, error_code, **params)

    if fallback is not None:
        return fallback
    return error_code


class LocalizedHTTPException(HTTPException):
    """Store a translation key and parameters on an HTTPException.

    The application exception handler resolves `detail` for the active request
    locale while keeping the English fallback ready on `exc.detail`.
    """

    def __init__(
        self,
        status_code: int,
        error_code: str,
        *,
        error_params: Optional[dict[str, Any]] = None,
        detail: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self.error_code = error_code
        self.error_params: dict[str, Any] = dict(error_params) if error_params else {}
        fallback_detail = (
            detail
            if detail is not None
            else resolve_error_detail(DEFAULT_LOCALE, error_code, self.error_params)
        )
        super().__init__(
            status_code=status_code,
            detail=fallback_detail,
            headers=headers,
        )


reload_catalogs()
