import os
from pathlib import Path
from cryptography.fernet import Fernet
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Configure test environment before importing app
os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["FERNET_SECRET_KEY"] = Fernet.generate_key().decode("utf-8")

from app.core.config import get_settings  # noqa: E402
from app.core.security import decrypt_secret, encrypt_secret  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402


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


def test_fernet_encryption_roundtrip():
    secret = "sk-test-secret-key-123"
    encrypted = encrypt_secret(secret)
    assert encrypted != secret
    assert decrypt_secret(encrypted) == secret
