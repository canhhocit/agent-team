import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.pool import NullPool
from langgraph.checkpoint.memory import MemorySaver

from app.api.v1.events import _event_stream
from app.core.config import get_settings
from app.db.session import create_database_engine
from app.services.cleanup_service import CleanupService
from app.services.event_bus import LocalEventBus, get_event_bus
from app.services.workflow_runner import WorkflowRunner


@pytest.mark.asyncio
async def test_sqlite_engine_initializes_wal_pragmas_and_does_not_pool(tmp_path: Path):
    database_engine = create_database_engine(f"sqlite+aiosqlite:///{tmp_path / 'wal.db'}")
    try:
        assert isinstance(database_engine.sync_engine.pool, NullPool)
        async with database_engine.connect() as connection:
            journal_mode = await connection.scalar(text("PRAGMA journal_mode"))
            synchronous = await connection.scalar(text("PRAGMA synchronous"))
            busy_timeout = await connection.scalar(text("PRAGMA busy_timeout"))

        assert journal_mode.lower() == "wal"
        assert synchronous == 1
        assert busy_timeout == 5000
    finally:
        await database_engine.dispose()


def test_cleanup_removes_expired_files_then_oldest_until_under_size_cap(tmp_path: Path):
    now = datetime.now(timezone.utc)
    logs = tmp_path / "logs"
    artifacts = tmp_path / "artifacts"
    logs.mkdir()
    artifacts.mkdir()

    expired = logs / "expired.log"
    placeholder = logs / ".gitkeep"
    oldest = artifacts / "oldest.bin"
    newest = artifacts / "newest.bin"
    expired.write_bytes(b"x" * 100)
    placeholder.write_bytes(b"")
    oldest.write_bytes(b"x" * 700_000)
    newest.write_bytes(b"x" * 500_000)

    os.utime(expired, (now.timestamp() - 8 * 86400,) * 2)
    os.utime(placeholder, (now.timestamp() - 30 * 86400,) * 2)
    os.utime(oldest, (now.timestamp() - 6 * 86400,) * 2)
    os.utime(newest, (now.timestamp() - 86400,) * 2)

    result = CleanupService(
        root=tmp_path,
        max_age_days=7,
        max_size_mb=1,
        interval_hours=24,
    ).cleanup_once(now)

    assert not expired.exists()
    assert placeholder.exists()
    assert not oldest.exists()
    assert newest.exists()
    assert result.deleted_files == 2
    assert result.freed_bytes == 700_100
    assert result.remaining_bytes == 500_000


def test_cleanup_includes_backups_in_size_limit_and_removes_empty_subdirectories(tmp_path: Path):
    now = datetime.now(timezone.utc)
    logs = tmp_path / "logs"
    artifacts = tmp_path / "artifacts"
    backups = tmp_path / "backups" / "nested"
    logs.mkdir()
    artifacts.mkdir()
    backups.mkdir(parents=True)

    log_file = logs / "current.log"
    artifact_file = artifacts / "current.bin"
    backup_file = backups / "old.bin"
    log_file.write_bytes(b"x" * 400_000)
    artifact_file.write_bytes(b"x" * 400_000)
    backup_file.write_bytes(b"x" * 400_000)
    os.utime(backup_file, (now.timestamp() - 2 * 86400,) * 2)
    empty_artifact_dir = artifacts / "empty" / "nested"
    empty_artifact_dir.mkdir(parents=True)

    result = CleanupService(
        root=tmp_path,
        max_age_days=7,
        max_size_mb=1,
        interval_hours=24,
    ).cleanup_once(now)

    assert not backup_file.exists()
    assert not backups.exists()
    assert not empty_artifact_dir.exists()
    assert result.deleted_files == 1
    assert result.freed_bytes == 400_000
    assert result.remaining_bytes == 800_000


@pytest.mark.asyncio
async def test_terminal_lite_workflow_checkpoint_can_be_discarded():
    class TrackingMemorySaver(MemorySaver):
        def __init__(self):
            super().__init__()
            self.deleted_threads = []

        async def adelete_thread(self, thread_id: str) -> None:
            self.deleted_threads.append(thread_id)

    runner = WorkflowRunner()
    runner.checkpointer = TrackingMemorySaver()

    await runner._discard_lite_checkpoint("task-thread")

    assert runner.checkpointer.deleted_threads == ["task-thread"]


@pytest.mark.asyncio
async def test_local_event_bus_drops_new_events_when_bounded_queue_is_full():
    bus = LocalEventBus(maxsize=2)
    subscription = bus.subscribe()
    first_read = asyncio.create_task(anext(subscription))
    for _ in range(10):
        if bus.subscriber_count:
            break
        await asyncio.sleep(0)
    assert bus.subscriber_count == 1

    await bus.publish({"number": 1})
    assert json.loads(await first_read) == {"number": 1}
    await bus.publish({"number": 2})
    await bus.publish({"number": 3})
    await bus.publish({"number": 4})

    queue = next(iter(bus._subscribers))
    assert queue.qsize() == 2
    assert queue.maxsize == 2
    assert bus.dropped_events == 1
    assert json.loads(await anext(subscription)) == {"number": 3}
    assert json.loads(await anext(subscription)) == {"number": 4}

    await subscription.aclose()
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
async def test_sse_stream_delivers_task_status_and_execution_log(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    stream = _event_stream()
    bus = get_event_bus()
    try:
        connected = await anext(stream)
        assert json.loads(connected.removeprefix("data: ").strip())["mode"] == "local"

        event_task = asyncio.create_task(anext(stream))
        for _ in range(10):
            if bus.subscriber_count:
                break
            await asyncio.sleep(0)
        assert bus.subscriber_count >= 1
        status_payload = {
            "type": "TASK_STATUS",
            "task_id": "task-123",
            "status": "RUNNING",
        }
        await bus.publish(status_payload)
        status_message = await asyncio.wait_for(event_task, timeout=1)
        assert json.loads(status_message.removeprefix("data: ").strip()) == status_payload

        log_payload = {
            "type": "EXECUTION_LOG",
            "task_id": "task-123",
            "agent_code": "dev_backend",
            "status": "RUNNING",
            "message": "dev_backend started.",
        }
        log_task = asyncio.create_task(anext(stream))
        await bus.publish(log_payload)
        log_message = await asyncio.wait_for(log_task, timeout=1)
        assert json.loads(log_message.removeprefix("data: ").strip()) == log_payload
    finally:
        await stream.aclose()
        get_settings.cache_clear()
    assert bus.subscriber_count == 0
