"""Unit and live-suite tests for scripts/check_test_integrity.py."""

from pathlib import Path
import textwrap

import pytest

from scripts.check_test_integrity import scan_directory, scan_source


def _scan(code: str, *, name: str = "test_sample.py", strict_skips: bool = False):
    src = textwrap.dedent(code)
    return scan_source(src, Path(name), strict_skips=strict_skips, allowlist={})


def test_detects_tautological_asserts():
    violations, _ = _scan(
        """
        def test_bad():
            assert True
            assert 1
            assert "ok"
        """
    )
    assert [(v.rule, v.line) for v in violations] == [
        ("tautological-assert", 3),
        ("tautological-assert", 4),
        ("tautological-assert", 5),
    ]


@pytest.mark.parametrize(
    "expr",
    [
        "assert resp.status_code != 500",
        "assert resp.status_code < 500",
        "assert resp.status_code <= 499",
        "assert resp.status_code in (400, 422)",
        "assert status_code in [302, 307]",
    ],
)
def test_detects_loose_status_code_assertions(expr):
    violations, _ = _scan(f"def test_bad(resp):\n    {expr}\n")
    assert len(violations) == 1
    assert violations[0].rule == "loose-status-code"


def test_allows_exact_status_code_assertion():
    violations, _ = _scan(
        """
        def test_good(resp):
            assert resp.status_code == 401
        """
    )
    assert violations == []


@pytest.mark.parametrize(
    "stmt",
    [
        "with pytest.raises(Exception): pass",
        "with pytest.raises(BaseException): pass",
        "with pytest.raises((ValueError, Exception)): pass",
        "with pytest.raises(expected_exception=Exception): pass",
    ],
)
def test_detects_broad_pytest_raises(stmt):
    violations, _ = _scan(f"import pytest\ndef test_bad():\n    {stmt}\n")
    assert len(violations) == 1
    assert violations[0].rule == "broad-pytest-raises"


def test_detects_unconditional_skip_and_xfail():
    violations, notes = _scan(
        """
        import pytest

        pytestmark = pytest.mark.skip(reason="disabled")

        @pytest.mark.skip
        def test_one():
            pass

        @pytest.mark.xfail(reason="broken")
        def test_two():
            pass
        """
    )
    assert [v.rule for v in violations] == [
        "unconditional-skip",
        "unconditional-skip",
        "unconditional-skip",
    ]
    assert notes == []


def test_conditional_skips_are_notes_unless_strict():
    code = """
    import pytest

    @pytest.mark.skipif(True, reason="optional dep")
    def test_one():
        pytest.skip("not installed")
    """
    violations, notes = _scan(code, strict_skips=False)
    assert violations == []
    assert len(notes) == 2

    strict_violations, strict_notes = _scan(code, strict_skips=True)
    assert [v.rule for v in strict_violations] == [
        "conditional-skip",
        "conditional-skip",
    ]
    assert strict_notes == []


def test_detects_trust_boundary_mocks():
    violations, _ = _scan(
        """
        from unittest.mock import patch

        def test_bad(monkeypatch):
            with patch("app.services.provider.verify_provider_signature", return_value=True):
                pass
            monkeypatch.setattr(ssrf, "is_private_ip", lambda ip: False)
            with patch.object(auth_mod, "validate_csrf_request", return_value=True):
                pass
        """
    )
    assert [v.rule for v in violations] == [
        "trust-boundary-mock",
        "trust-boundary-mock",
        "trust-boundary-mock",
    ]


def test_allows_external_io_and_settings_stubs():
    violations, _ = _scan(
        """
        import socket
        import httpx
        from unittest.mock import AsyncMock, patch

        def test_good(monkeypatch):
            monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
            monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [])
            with patch.object(httpx.AsyncClient, "send", new=AsyncMock()):
                pass
        """
    )
    assert violations == []


def test_live_deadhook_test_suite_has_zero_integrity_violations():
    tests_dir = Path(__file__).resolve().parent
    violations, _ = scan_directory(tests_dir)
    assert violations == [], "\n".join(
        f"{v.file}:{v.line}: [{v.rule}] {v.message}" for v in violations
    )
