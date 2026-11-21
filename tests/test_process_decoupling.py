"""Tests for Track 25: Process Decoupling (deadhook api vs deadhook worker).

Verifies configuration, CLI parsing, lifespan behavior, and broadcaster bridging.
"""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.cli import build_cli_parser
from app.config import Settings, settings
from app.main import app, lifespan
from app.services.broadcaster import DashboardBroadcaster


def test_process_mode_validation():
    """Verify PROCESS_MODE accepts server, api, worker and rejects invalid values."""
    s_server = Settings(PROCESS_MODE="server")
    assert s_server.PROCESS_MODE == "server"

    s_api = Settings(PROCESS_MODE="api")
    assert s_api.PROCESS_MODE == "api"

    s_worker = Settings(PROCESS_MODE="worker")
    assert s_worker.PROCESS_MODE == "worker"

    with pytest.raises(ValueError, match="PROCESS_MODE must be one of"):
        Settings(PROCESS_MODE="invalid_mode")


def test_production_mode_requires_redis_for_decoupled_modes():
    """Verify production startup rejects decoupled modes if QUEUE_BACKEND is not redis."""
    with pytest.raises(ValueError, match="requires QUEUE_BACKEND='redis'"):
        Settings(
            DEBUG=False,
            SECRET_KEY="a" * 32,
            PAYLOAD_ENCRYPTION_KEY="b" * 32,
            METRICS_SECRET_TOKEN="c" * 32,
            ALLOWED_HOSTS=["deadhook.example"],
            DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/deadhook",
            PROCESS_MODE="api",
            QUEUE_BACKEND="builtin",
        )

    with pytest.raises(ValueError, match="requires QUEUE_BACKEND='redis'"):
        Settings(
            DEBUG=False,
            SECRET_KEY="a" * 32,
            PAYLOAD_ENCRYPTION_KEY="b" * 32,
            METRICS_SECRET_TOKEN="c" * 32,
            ALLOWED_HOSTS=["deadhook.example"],
            DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/deadhook",
            PROCESS_MODE="worker",
            QUEUE_BACKEND="builtin",
        )


def test_cli_parser_server_command():
    """Verify deadhook server arguments."""
    parser = build_cli_parser()
    args = parser.parse_args(["server", "-H", "127.0.0.1", "-p", "9000", "-w", "4", "-r"])
    assert args.command == "server"
    assert args.host == "127.0.0.1"
    assert args.port == 9000
    assert args.workers == 4
    assert args.reload is True


def test_cli_parser_api_command():
    """Verify deadhook api arguments."""
    parser = build_cli_parser()
    args = parser.parse_args(["api", "-H", "0.0.0.0", "-p", "8000", "-w", "2"])
    assert args.command == "api"
    assert args.host == "0.0.0.0"
    assert args.port == 8000
    assert args.workers == 2
    assert args.reload is False


def test_cli_parser_worker_command():
    """Verify deadhook worker arguments."""
    parser = build_cli_parser()
    args = parser.parse_args(["worker", "-b", "25", "--poll-interval", "2.5", "--metrics-port", "9100"])
    assert args.command == "worker"
    assert args.batch_size == 25
    assert args.poll_interval == 2.5
    assert args.metrics_port == 9100


@pytest.mark.asyncio
async def test_lifespan_api_mode_disables_worker_loops(monkeypatch):
    """Verify that deadhook api mode does not start retry_worker or archival_sweeper."""
    monkeypatch.setattr(settings, "PROCESS_MODE", "api")

    mock_retry_start = AsyncMock()
    mock_retry_stop = AsyncMock()
    mock_archival_start = AsyncMock()
    mock_archival_stop = AsyncMock()
    mock_init_db = AsyncMock()
    mock_init_redis = AsyncMock()
    mock_close_redis = AsyncMock()
    mock_broker = MagicMock()
    mock_broker.start = AsyncMock()
    mock_broker.stop = AsyncMock()

    with patch("app.main.init_db", mock_init_db), \
         patch("app.main.init_redis_client", mock_init_redis), \
         patch("app.main.close_redis_client", mock_close_redis), \
         patch("app.main.get_queue_broker", return_value=mock_broker), \
         patch("app.main.retry_worker.start", mock_retry_start), \
         patch("app.main.retry_worker.stop", mock_retry_stop), \
         patch("app.main.archival_sweeper.start", mock_archival_start), \
         patch("app.main.archival_sweeper.stop", mock_archival_stop):

        async with lifespan(app):
            mock_init_db.assert_awaited_once()
            mock_init_redis.assert_awaited_once()
            mock_broker.start.assert_awaited_once()
            # Worker and archival must NOT be started in api mode
            mock_retry_start.assert_not_called()
            mock_archival_start.assert_not_called()

        mock_retry_stop.assert_not_called()
        mock_archival_stop.assert_not_called()
        mock_broker.stop.assert_awaited_once()
        mock_close_redis.assert_awaited_once()


@pytest.mark.asyncio
async def test_lifespan_server_mode_starts_worker_loops(monkeypatch):
    """Verify that deadhook server mode starts retry_worker and archival_sweeper."""
    monkeypatch.setattr(settings, "PROCESS_MODE", "server")

    mock_retry_start = AsyncMock()
    mock_retry_stop = AsyncMock()
    mock_archival_start = AsyncMock()
    mock_archival_stop = AsyncMock()
    mock_init_db = AsyncMock()
    mock_init_redis = AsyncMock()
    mock_close_redis = AsyncMock()
    mock_broker = MagicMock()
    mock_broker.start = AsyncMock()
    mock_broker.stop = AsyncMock()

    with patch("app.main.init_db", mock_init_db), \
         patch("app.main.init_redis_client", mock_init_redis), \
         patch("app.main.close_redis_client", mock_close_redis), \
         patch("app.main.get_queue_broker", return_value=mock_broker), \
         patch("app.main.retry_worker.start", mock_retry_start), \
         patch("app.main.retry_worker.stop", mock_retry_stop), \
         patch("app.main.archival_sweeper.start", mock_archival_start), \
         patch("app.main.archival_sweeper.stop", mock_archival_stop):

        async with lifespan(app):
            mock_retry_start.assert_awaited_once()
            mock_archival_start.assert_awaited_once()

        mock_archival_stop.assert_awaited_once()
        mock_retry_stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_broadcaster_pubsub_bridge():
    """Verify broadcaster publishes to Redis channel when Redis client is present."""
    bc = DashboardBroadcaster()
    mock_redis = MagicMock()
    mock_redis.publish = AsyncMock()

    with patch("app.services.redis_client.get_redis_client", return_value=mock_redis):
        await bc.broadcast_event(user_id="usr_123", event_data={"type": "delivery_success"})
        mock_redis.publish.assert_awaited_once()
        channel, message = mock_redis.publish.call_args[0]
        assert channel == "deadhook:broadcast:events"
        assert "usr_123" in message
        assert "delivery_success" in message


@pytest.mark.asyncio
async def test_lifespan_creates_partitions_before_serving(monkeypatch):
    """Verify the lifespan pre-creates partitions before the app serves traffic."""
    monkeypatch.setattr(settings, "PROCESS_MODE", "api")

    mock_partitions = AsyncMock()
    mock_broker = MagicMock()
    mock_broker.start = AsyncMock()
    mock_broker.stop = AsyncMock()

    with patch("app.main.init_db", AsyncMock()), \
         patch("app.main.ensure_partitions_on_startup", mock_partitions), \
         patch("app.main.init_redis_client", AsyncMock()), \
         patch("app.main.close_redis_client", AsyncMock()), \
         patch("app.main.get_queue_broker", return_value=mock_broker):
        async with lifespan(app):
            mock_partitions.assert_awaited_once()


@pytest.mark.asyncio
async def test_startup_partition_check_is_fail_open(monkeypatch):
    """A database error in the startup check must not stop the service."""
    import app.database as db_module
    from app.main import ensure_partitions_on_startup

    def _boom():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db_module, "AsyncSessionLocal", _boom)

    await ensure_partitions_on_startup()
