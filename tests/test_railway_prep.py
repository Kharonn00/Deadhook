"""Tests for Railway deployment readiness and Render compatibility."""

import json
import re
from pathlib import Path
import tomllib

import pytest_asyncio

from app.cli import build_cli_parser
from app.config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest_asyncio.fixture(autouse=True)
async def setup_test_db():
    """Skip SQLite test database setup for deployment configuration tests."""
    yield


def _clear_origin_env(monkeypatch) -> None:
    """Remove BASE_URL and platform origin environment variables."""
    for var_name in (
        "BASE_URL",
        "RENDER_EXTERNAL_URL",
        "RENDER_EXTERNAL_HOSTNAME",
        "RAILWAY_PUBLIC_DOMAIN",
    ):
        monkeypatch.delenv(var_name, raising=False)


def test_base_url_explicit_env_beats_render_and_railway(monkeypatch):
    """Explicit BASE_URL takes priority over Render and Railway variables."""
    _clear_origin_env(monkeypatch)
    monkeypatch.setenv("BASE_URL", "https://custom.deadhook.dev/")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://deadhook.onrender.com")
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "deadhook-host.onrender.com")
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "deadhook-prod.up.railway.app")

    s = Settings(_env_file=None, DEBUG=True)
    assert s.BASE_URL == "https://custom.deadhook.dev"


def test_base_url_render_external_url_beats_hostname_and_railway(monkeypatch):
    """RENDER_EXTERNAL_URL takes priority over RENDER_EXTERNAL_HOSTNAME and Railway."""
    _clear_origin_env(monkeypatch)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://deadhook.onrender.com/")
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "deadhook-host.onrender.com")
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "deadhook-prod.up.railway.app")

    s = Settings(_env_file=None, DEBUG=True)
    assert s.BASE_URL == "https://deadhook.onrender.com"


def test_base_url_render_hostname_beats_railway(monkeypatch):
    """RENDER_EXTERNAL_HOSTNAME takes priority over RAILWAY_PUBLIC_DOMAIN."""
    _clear_origin_env(monkeypatch)
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "deadhook-host.onrender.com")
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "deadhook-prod.up.railway.app")

    s = Settings(_env_file=None, DEBUG=True)
    assert s.BASE_URL == "https://deadhook-host.onrender.com"


def test_base_url_falls_back_to_railway_public_domain(monkeypatch):
    """RAILWAY_PUBLIC_DOMAIN sets BASE_URL and avoids duplicate HTTPS prefixes."""
    _clear_origin_env(monkeypatch)
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "deadhook-prod.up.railway.app")

    s = Settings(_env_file=None, DEBUG=True)
    assert s.BASE_URL == "https://deadhook-prod.up.railway.app"

    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "https://deadhook-prod.up.railway.app/")
    s_prefixed = Settings(_env_file=None, DEBUG=True)
    assert s_prefixed.BASE_URL == "https://deadhook-prod.up.railway.app"


def test_base_url_empty_env_falls_back_to_railway(monkeypatch):
    """An empty BASE_URL variable falls back to RAILWAY_PUBLIC_DOMAIN."""
    _clear_origin_env(monkeypatch)
    monkeypatch.setenv("BASE_URL", "   ")
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "deadhook-prod.up.railway.app")

    s = Settings(_env_file=None, DEBUG=True)
    assert s.BASE_URL == "https://deadhook-prod.up.railway.app"


def test_base_url_defaults_to_localhost(monkeypatch):
    """BASE_URL defaults to localhost when no origin variable exists."""
    _clear_origin_env(monkeypatch)

    s = Settings(_env_file=None, DEBUG=True)
    assert s.BASE_URL == "http://localhost:8000"


def test_cli_port_defaults_to_port_then_app_port_then_8000(monkeypatch):
    """CLI server and api commands follow PORT, then APP_PORT, then 8000."""
    for subcommand in ("server", "api"):
        monkeypatch.delenv("PORT", raising=False)
        monkeypatch.delenv("APP_PORT", raising=False)
        assert build_cli_parser().parse_args([subcommand]).port == 8000

        monkeypatch.setenv("APP_PORT", "9100")
        assert build_cli_parser().parse_args([subcommand]).port == 9100

        monkeypatch.setenv("PORT", "4321")
        assert build_cli_parser().parse_args([subcommand]).port == 4321

        # Explicit CLI flag overrides environment defaults.
        assert build_cli_parser().parse_args([subcommand, "--port", "5050"]).port == 5050

        # Invalid or out-of-range PORT falls back to APP_PORT or 8000.
        for bad_port in ("not-a-number", "0", "70000"):
            monkeypatch.setenv("PORT", bad_port)
            monkeypatch.setenv("APP_PORT", "9100")
            assert build_cli_parser().parse_args([subcommand]).port == 9100

            monkeypatch.delenv("APP_PORT", raising=False)
            assert build_cli_parser().parse_args([subcommand]).port == 8000


def test_dockerfile_multi_stage_and_runtime_invariants():
    """Dockerfile defines the CSS build stage and secure runtime invariants."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert re.search(r"FROM node:22-slim@sha256:[0-9a-f]{64} AS css-builder", dockerfile)
    assert re.search(r"FROM python:3.12-slim@sha256:[0-9a-f]{64} AS runtime", dockerfile)
    assert "npm ci" in dockerfile
    assert "npm run build" in dockerfile
    assert "COPY --from=css-builder /build/app/static/tailwind.css ./app/static/tailwind.css" in dockerfile
    assert "COPY requirements.txt requirements.lock ./" in dockerfile
    assert "pip install --no-cache-dir --require-hashes -r requirements.lock" in dockerfile
    assert "pip install --no-cache-dir --no-deps --no-build-isolation -e ." in dockerfile
    assert "USER appuser" in dockerfile

    cmd_lines = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
    assert len(cmd_lines) == 1
    cmd_exec = json.loads(cmd_lines[0][4:])
    assert cmd_exec[:2] == ["sh", "-c"]
    assert "exec deadhook worker" in cmd_exec[2]
    assert 'exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"' in cmd_exec[2]


def test_railway_toml_valid_syntax_and_healthcheck():
    """railway.toml parses as valid TOML and configures Dockerfile and /readyz."""
    raw = (REPO_ROOT / "railway.toml").read_text(encoding="utf-8")
    data = tomllib.loads(raw)

    assert data["build"]["builder"] == "DOCKERFILE"
    assert data["build"]["dockerfilePath"] == "Dockerfile"
    assert data["deploy"]["healthcheckPath"] == "/readyz"
    assert data["deploy"]["healthcheckTimeout"] == 100
    assert data["deploy"]["restartPolicyType"] == "ON_FAILURE"


def test_dockerignore_excludes_node_modules_and_tmp():
    """Verify .dockerignore excludes local Node packages and temporary files."""
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    }
    assert "node_modules/" in lines
    assert "tmp/" in lines
    assert "!README.md" in lines
