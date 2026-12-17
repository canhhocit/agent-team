import json
import os
from pathlib import Path
import subprocess
from cryptography.fernet import Fernet
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Configure test environment before importing app
os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["FERNET_SECRET_KEY"] = Fernet.generate_key().decode("utf-8")

from app.api.v1.events import _event_stream  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.core.security import decrypt_secret, encrypt_secret  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402


def test_default_settings_use_lite_services(monkeypatch):
    for key in (
        "DATABASE_URL",
        "REDIS_URL",
        "MINIO_ENDPOINT",
        "LITELLM_URL",
        "DOCKER_PROXY_URL",
        "SANDBOX_ENABLED",
        "SANDBOX_HOST_WORKSPACE_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)

    settings = Settings(_env_file=None)

    assert settings.database_url.startswith("sqlite+aiosqlite:")
    assert settings.redis_url == ""
    assert settings.minio_endpoint == ""
    assert settings.litellm_url == ""
    assert settings.docker_proxy_url == ""
    assert settings.sandbox_enabled is False
    assert settings.sandbox_host_workspace_root == ""
    assert settings.max_concurrent_llm_requests == 1
    assert settings.local_event_queue_maxsize == 100
    assert settings.cleanup_enabled is True
    assert settings.cleanup_max_age_days == 7
    assert settings.cleanup_max_size_mb == 100


async def test_event_stream_uses_local_bus_without_redis(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    stream = _event_stream()
    try:
        message = await anext(stream)
        assert json.loads(message.removeprefix("data: ").strip()) == {
            "type": "CONNECTED",
            "mode": "local",
        }
    finally:
        await stream.aclose()
        get_settings.cache_clear()


@pytest.fixture
async def test_client(tmp_path: Path):
    get_settings.cache_clear()
    settings = get_settings()
    settings.workspace_root = tmp_path / "workspace"

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()
    await engine.dispose()


async def test_health_and_auth_guard(test_client: AsyncClient):
    res = await test_client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"

    unauth = await test_client.get("/api/v1/projects")
    assert unauth.status_code == 401


async def test_project_and_task_lifecycle(test_client: AsyncClient):
    headers = {"X-Internal-Token": "test-internal-token"}

    create_proj = await test_client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "code": "lib-mgmt",
            "name": "Library Management",
            "autonomy_mode": "A",
            "created_by": 7370342275,
        },
    )
    assert create_proj.status_code == 201
    proj_data = create_proj.json()
    assert proj_data["code"] == "lib-mgmt"
    assert proj_data["autonomy_mode"] == "A"

    mode_res = await test_client.patch(
        "/api/v1/projects/lib-mgmt/mode",
        headers=headers,
        json={"autonomy_mode": "B", "actor_id": "7370342275"},
    )
    assert mode_res.status_code == 200
    assert mode_res.json()["autonomy_mode"] == "B"

    task_res = await test_client.post(
        "/api/v1/tasks",
        headers=headers,
        json={
            "project_code": "lib-mgmt",
            "title": "Implement JWT Auth",
            "description": "Spring Boot + React JWT login",
            "actor_id": "7370342275",
        },
    )
    assert task_res.status_code == 202
    task_id = task_res.json()["id"]
    assert task_res.json()["status"] == "QUEUED"

    pause_res = await test_client.post(f"/api/v1/tasks/{task_id}/pause", headers=headers)
    assert pause_res.status_code == 200
    assert pause_res.json()["status"] == "PAUSED"

    resume_res = await test_client.post(f"/api/v1/tasks/{task_id}/resume", headers=headers)
    assert resume_res.status_code == 200
    assert resume_res.json()["status"] == "RUNNING"


async def test_task_diff_endpoint_returns_files_from_local_task_branch(test_client: AsyncClient):
    headers = {"X-Internal-Token": "test-internal-token"}
    project_response = await test_client.post(
        "/api/v1/projects",
        headers=headers,
        json={"code": "diff-api", "name": "Diff API", "autonomy_mode": "C"},
    )
    assert project_response.status_code == 201
    task_response = await test_client.post(
        "/api/v1/tasks",
        headers=headers,
        json={
            "project_code": "diff-api",
            "title": "Update API behavior",
            "description": "Change the return value",
            "actor_id": "1",
        },
    )
    assert task_response.status_code == 202
    task_id = task_response.json()["id"]
    source = get_settings().workspace_root / "diff-api" / "source"
    source.mkdir(parents=True, exist_ok=True)

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "API test")
    (source / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "chore: base")
    task_short_id = task_id.replace("-", "")[:8]
    branch = f"feat/task-{task_short_id}"
    git("checkout", "-b", branch)
    (source / "app.py").write_text("def value():\n    return 2\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", f"feat: update project for task {task_short_id}")

    diff_response = await test_client.get(f"/api/v1/tasks/{task_id}/diff", headers=headers)

    assert diff_response.status_code == 200
    diff = diff_response.json()
    assert diff["branch"] == branch
    assert [file["path"] for file in diff["files"]] == ["app.py"]
    assert "-    return 1" in diff["files"][0]["diff"]
    assert "+    return 2" in diff["files"][0]["diff"]


async def test_task_diff_endpoint_handles_task_root_commit(test_client: AsyncClient):
    headers = {"X-Internal-Token": "test-internal-token"}
    project_response = await test_client.post(
        "/api/v1/projects",
        headers=headers,
        json={"code": "rootdiff-api", "name": "Root Diff API", "autonomy_mode": "C"},
    )
    assert project_response.status_code == 201
    task_response = await test_client.post(
        "/api/v1/tasks",
        headers=headers,
        json={
            "project_code": "rootdiff-api",
            "title": "Create initial API",
            "description": "Create a new source file",
            "actor_id": "1",
        },
    )
    assert task_response.status_code == 202
    task_id = task_response.json()["id"]
    task_short_id = task_id.replace("-", "")[:8]
    source = get_settings().workspace_root / "rootdiff-api" / "source"
    source.mkdir(parents=True, exist_ok=True)

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)

    git("init", "-b", f"feat/task-{task_short_id}")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "API test")
    (source / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", f"feat: update project for task {task_short_id}")

    diff_response = await test_client.get(f"/api/v1/tasks/{task_id}/diff", headers=headers)

    assert diff_response.status_code == 200
    diff = diff_response.json()
    assert diff["base_commit"] == "4b825dc642cb"
    assert [file["path"] for file in diff["files"]] == ["app.py"]
    assert "+    return 1" in diff["files"][0]["diff"]


def test_fernet_encryption_roundtrip():
    secret = "sk-test-secret-key-123"
    encrypted = encrypt_secret(secret)
    assert encrypted != secret
    assert decrypt_secret(encrypted) == secret
