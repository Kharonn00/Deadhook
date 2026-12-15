"""Tailwind CSS utility class coverage test.

This test verifies that all CSS classes used in HTML templates
are compiled into the production stylesheet.
"""

from pathlib import Path
import re
import pytest
import pytest_asyncio

# Known tokens that are not Tailwind utility classes.
IGNORED_TOKENS = {
    "dark",  # darkMode class trigger on <html>
    "guide-tab-btn",  # DOM query hook in guide.html
    "provider-detail",  # DOM query hook in guide.html
    "provider-pill",  # DOM query hook in guide.html
    "trans-preset",  # DOM query hook in guide.html
    "dh-attempt-body-src",  # JSON data script tag hook in event_detail.html
}


@pytest_asyncio.fixture(autouse=True)
async def setup_test_db():
    """Override database fixture. Static CSS tests do not require SQLite."""
    yield


def is_utility_in_css(cls: str, css_content: str) -> bool:
    """Check if the class selector exists in the compiled CSS."""
    # Direct class check
    if f".{cls}" in css_content:
        return True

    # Tailwind escapes special characters in class selectors.
    # Examples:
    #   hover:text-white     -> hover\:text-white
    #   bg-indigo-900/60     -> bg-indigo-900\/60
    #   max-w-[180px]        -> max-w-\[180px\]
    #   top-1.5              -> top-1\.5
    escaped = cls
    for char in [":", "/", "[", "]", ".", "%", "#"]:
        escaped = escaped.replace(char, f"\\{char}")

    return f".{escaped}" in css_content or escaped in css_content


@pytest.mark.asyncio
async def test_tailwind_classes_are_compiled():
    """Ensure all template classes exist in compiled CSS files."""
    repo_root = Path(__file__).resolve().parent.parent
    tailwind_css = repo_root / "app" / "static" / "tailwind.css"
    deadhook_css = repo_root / "app" / "static" / "deadhook.css"
    templates_dir = repo_root / "app" / "templates"

    assert tailwind_css.exists(), "app/static/tailwind.css does not exist."
    assert deadhook_css.exists(), "app/static/deadhook.css does not exist."

    tailwind_content = tailwind_css.read_text(encoding="utf-8")
    deadhook_content = deadhook_css.read_text(encoding="utf-8")
    combined_css = tailwind_content + "\n" + deadhook_content

    html_files = sorted(templates_dir.glob("*.html"))
    assert len(html_files) > 0, "No HTML templates found."

    missing_classes_by_file = {}
    missing_dh_classes_by_file = {}

    for html_file in html_files:
        content = html_file.read_text(encoding="utf-8")
        candidate_classes = set()
        candidate_dh_classes = set()

        for match in re.finditer(r'class=(["\'])(.*?)\1', content):
            val = match.group(2)
            # Remove Jinja expressions
            val = re.sub(r"\{%.*?%\}", " ", val)
            val = re.sub(r"\{\{.*?\}\}", " ", val)

            for tok in val.split():
                tok = tok.strip()
                if not tok or tok in IGNORED_TOKENS:
                    continue
                if tok in {"?", ":", "true", "false", "null", "undefined"}:
                    continue
                if tok.startswith("${") or tok.startswith("'") or tok.startswith('"'):
                    continue
                clean_tok = tok.rstrip("'\":},")
                if not clean_tok or clean_tok in IGNORED_TOKENS:
                    continue
                if clean_tok.startswith("dh-"):
                    candidate_dh_classes.add(clean_tok)
                else:
                    candidate_classes.add(clean_tok)

        missing = [cls for cls in sorted(candidate_classes) if not is_utility_in_css(cls, combined_css)]
        missing_dh = [cls for cls in sorted(candidate_dh_classes) if f".{cls}" not in deadhook_content]

        if missing:
            missing_classes_by_file[html_file.name] = missing
        if missing_dh:
            missing_dh_classes_by_file[html_file.name] = missing_dh

    error_report = []
    for filename, missing in missing_classes_by_file.items():
        error_report.append(f"{filename} is missing {len(missing)} classes: {missing}")

    assert not missing_classes_by_file, (
        "Found missing Tailwind CSS classes. Run 'npm run build:css' to compile them.\n"
        + "\n".join(error_report)
    )

    dh_error_report = []
    for filename, missing in missing_dh_classes_by_file.items():
        dh_error_report.append(f"{filename} is missing {len(missing)} dh-* classes in deadhook.css: {missing}")

    assert not missing_dh_classes_by_file, (
        "Found missing custom dh-* CSS rules in app/static/deadhook.css.\n"
        + "\n".join(dh_error_report)
    )


def test_hidden_state_rules_in_deadhook_css():
    """Verify deadhook.css keeps HTML hidden elements and hidden alert badges concealed."""
    repo_root = Path(__file__).resolve().parent.parent
    deadhook_css = (repo_root / "app" / "static" / "deadhook.css").read_text(encoding="utf-8")

    hidden_attr_match = re.search(
        r'\[hidden\]:not\(\[hidden="until-found"\]\)\s*\{([^}]*)\}',
        deadhook_css,
    )
    assert hidden_attr_match is not None, "Missing [hidden]:not([hidden=\"until-found\"]) rule in deadhook.css."
    assert re.search(r"display:\s*none\s*!important\s*;", hidden_attr_match.group(1)), (
        "[hidden]:not([hidden=\"until-found\"]) must set display: none !important."
    )

    badge_hidden_match = re.search(
        r"\.hidden\{display:none\}", (repo_root / "app" / "static" / "tailwind.css").read_text(encoding="utf-8")
    )
    assert badge_hidden_match is not None, (
        "Compiled tailwind.css must contain the .hidden display:none utility; "
        "auth alert badges and banners rely on it for concealment."
    )

    # deadhook.css loads after tailwind.css, so .dh-badge's display:inline-flex
    # beats the bare `.hidden` utility. The two-class guard below is what
    # actually conceals the empty alert slots; its removal regresses every
    # auth page to an 8px color strip.
    guard_match = re.search(
        r"\.dh-badge\.hidden,\s*\.dh-alert-banner\.hidden\s*\{[^}]*display:\s*none",
        deadhook_css,
    )
    assert guard_match is not None, (
        "deadhook.css must keep the .dh-badge.hidden/.dh-alert-banner.hidden "
        "cascade guard; the bare .hidden utility loses to .dh-badge inline-flex."
    )


def test_deadhook_min_css_matches_deadhook_css():
    """Verify committed app/static/deadhook.min.css stays in sync with deadhook.css."""
    repo_root = Path(__file__).resolve().parent.parent
    src = (repo_root / "app" / "static" / "deadhook.css").read_text(encoding="utf-8")
    minified = (repo_root / "app" / "static" / "deadhook.min.css").read_text(encoding="utf-8")
    no_comments = re.sub(r"/\*[\s\S]*?\*/", "", src)
    expected = "\n".join(line.strip() for line in no_comments.splitlines() if line.strip()) + "\n"
    assert minified == expected, "app/static/deadhook.min.css is stale. Run 'npm run build'."
