import os
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch, AsyncMock
import pytest

import app
from app.cli import main, ping_server


def test_pyproject_toml_structure():
    """Verify pyproject.toml defines required PEP 517/621 packaging metadata."""
    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    assert pyproject_path.exists(), "pyproject.toml file is missing."

    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)

    # Build system
    assert "build-system" in data
    assert "setuptools>=61.0.0" in data["build-system"]["requires"]
    assert data["build-system"]["build-backend"] == "setuptools.build_meta"

    # Project metadata
    project = data["project"]
    assert project["name"] == "deadhook"
    assert project["version"] == "1.0.0"
    assert project["requires-python"] == ">=3.10"

    # Console script entry point
    scripts = project.get("scripts", {})
    assert scripts.get("deadhook") == "app.cli:main"

    # Core dependencies
    deps = project.get("dependencies", [])
    dep_names = [d.split(">=")[0].split("[")[0].strip() for d in deps]
    assert "fastapi" in dep_names
    assert "uvicorn" in dep_names
    assert "httpx" in dep_names
    assert "sqlalchemy" in dep_names
    assert "websockets" in dep_names

    # Package data
    package_data = data.get("tool", {}).get("setuptools", {}).get("package-data", {})
    assert "app" in package_data
    assert "templates/*" in package_data["app"]
    assert "static/*" in package_data["app"]


def test_app_version_defined():
    """Verify app package exposes version attribute matching packaging."""
    assert hasattr(app, "__version__")
    assert app.__version__ == "1.0.0"


def test_cli_version_flag(capsys):
    """Verify deadhook -v / --version outputs package version and exits 0."""
    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "deadhook 1.0.0" in captured.out or "deadhook 1.0.0" in captured.err


def test_cli_missing_command():
    """Verify deadhook with no subcommand exits with code 2."""
    with pytest.raises(SystemExit) as exc_info:
        main([])
    assert exc_info.value.code == 2


def test_cli_listen_missing_api_key(monkeypatch, capsys):
    """Verify listen command exits with error when API key is missing."""
    monkeypatch.delenv("DEADHOOK_API_KEY", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        main(["listen", "-e", "test-ep", "-f", "http://localhost:3000/webhook"])
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "API key is required" in captured.out


def test_cli_tail_missing_api_key(monkeypatch, capsys):
    """Verify tail command exits with error when API key is missing."""
    monkeypatch.delenv("DEADHOOK_API_KEY", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        main(["tail", "-e", "test-ep"])
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "API key is required" in captured.out


@pytest.mark.asyncio
async def test_ping_server_success(capsys):
    """Verify ping_server returns True and logs latency when server responds 200."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    @asynccontextmanager
    async def _fake_stream(self, method, url, **kwargs):
        yield SimpleNamespace(status_code=200)

    with patch("httpx.AsyncClient.stream", _fake_stream):
        result = await ping_server("http://localhost:8000")
        assert result is True
        captured = capsys.readouterr()
        assert "server online" in captured.out


@pytest.mark.asyncio
async def test_ping_server_unreachable(capsys):
    """Verify ping_server returns False when server connection fails."""
    with patch("httpx.AsyncClient.stream", side_effect=Exception("Connection refused")):
        result = await ping_server("http://localhost:8000")
        assert result is False
        captured = capsys.readouterr()
        assert "unreachable" in captured.out


def test_cli_listen_dispatches_tunnel(monkeypatch):
    """Verify listen command parses arguments and invokes run_tunnel with forward mode."""
    monkeypatch.delenv("DEADHOOK_API_KEY", raising=False)
    with patch("app.cli.run_tunnel") as mock_tunnel:
        with patch("asyncio.run", side_effect=lambda coro: coro.close() if hasattr(coro, "close") else None) as mock_asyncio_run:
            main([
                "listen",
                "-e", "my-slug",
                "-f", "http://localhost:4000/hook",
                "-k", "dh_live_secretkey123",
                "-s", "http://127.0.0.1:8000",
                "-t", "15.0",
            ])
            mock_asyncio_run.assert_called_once()
            mock_tunnel.assert_called_once_with(
                server_url="http://127.0.0.1:8000",
                endpoint="my-slug",
                api_key="dh_live_secretkey123",
                forward_to="http://localhost:4000/hook",
                mode="forward",
                timeout_sec=15.0,
            )


def test_cli_server_command_invokes_uvicorn():
    """Verify server command invokes uvicorn.run with specified parameters."""
    with patch("uvicorn.run") as mock_uvicorn_run:
        main(["server", "--host", "127.0.0.1", "--port", "9000", "--reload"])
        mock_uvicorn_run.assert_called_once_with(
            "app.main:app",
            host="127.0.0.1",
            port=9000,
            reload=True,
            ws_max_size=65536,
            proxy_headers=False,
        )
