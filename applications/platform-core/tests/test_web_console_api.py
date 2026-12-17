import os
from pathlib import Path
from cryptography.fernet import Fernet
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["FERNET_SECRET_KEY"] = Fernet.generate_key().decode("utf-8")

from app.core.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture
async def web_client(tmp_path: Path):
    get_settings.cache_clear()
    settings = get_settings()
    settings.workspace_root = tmp_path / "workspace"

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'web_test.db'}"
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


async def test_web_ui_served_and_workspace_browser(web_client: AsyncClient):
    root_res = await web_client.get("/")
    assert root_res.status_code == 200
    assert "AI-Team Command Center" in root_res.text

    headers = {"X-Internal-Token": "test-internal-token"}
    proj = await web_client.post(
        "/api/v1/projects",
        headers=headers,
        json={"code": "web-demo", "name": "Web Demo", "autonomy_mode": "A"},
    )
    assert proj.status_code == 201

    ws_file = get_settings().workspace_root / "web-demo" / "source" / "index.html"
    ws_file.write_text("<h1>Hello AI-Team</h1>", encoding="utf-8")

    files_res = await web_client.get("/api/v1/workspace/web-demo/files", headers=headers)
    assert files_res.status_code == 200
    assert any(f["path"] == "source/index.html" for f in files_res.json()["files"])

    read_res = await web_client.get(
        "/api/v1/workspace/web-demo/file",
        params={"path": "source/index.html", "token": "test-internal-token"},
    )
    assert read_res.status_code == 200
    assert "Hello AI-Team" in read_res.json()["content"]


async def test_task_details_and_agent_config_patch(web_client: AsyncClient):
    headers = {"X-Internal-Token": "test-internal-token"}
    await web_client.post(
        "/api/v1/projects",
        headers=headers,
        json={"code": "cfg-demo", "name": "Config Demo", "autonomy_mode": "B"},
    )
    task_res = await web_client.post(
        "/api/v1/tasks",
        headers=headers,
        json={"project_code": "cfg-demo", "title": "Build UI", "description": "Create dashboard"},
    )
    assert task_res.status_code == 202
    task_id = task_res.json()["id"]

    details = await web_client.get(f"/api/v1/tasks/{task_id}/details", headers=headers)
    assert details.status_code == 200
    assert details.json()["task"]["title"] == "Build UI"

    agents_res = await web_client.get("/api/v1/agents", headers=headers)
    assert agents_res.status_code == 200
    first_code = agents_res.json()[0]["code"]

    patch_res = await web_client.patch(
        f"/api/v1/agents/{first_code}",
        headers=headers,
        json={"system_prompt": "Updated prompt for test", "is_active": True},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["system_prompt"] == "Updated prompt for test"


async def test_setup_status_and_env_configurator(web_client: AsyncClient, tmp_path: Path):
    env_file = tmp_path / ".env"
    os.environ["ENV_FILE_PATH"] = str(env_file)
    try:
        setup_res = await web_client.get("/api/v1/setup/status")
        assert setup_res.status_code == 200
        assert setup_res.json()["env_exists"] is False

        headers = {"X-Internal-Token": "test-internal-token"}
        put_res = await web_client.put(
            "/api/v1/env",
            headers=headers,
            json={
                "values": {
                    "GROQ_API_KEY": "gsk_test_1234567890",
                    "TELEGRAM_ALLOWED_USER_IDS": "7370342275",
                    "DEFAULT_AUTONOMY_MODE": "B",
                }
            },
        )
        assert put_res.status_code == 200
        assert env_file.is_file()

        get_res = await web_client.get("/api/v1/env", headers=headers)
        assert get_res.status_code == 200
        fields = {f["key"]: f for f in get_res.json()["fields"]}
        assert fields["GROQ_API_KEY"]["is_set"] is True
        assert fields["GROQ_API_KEY"]["value"].startswith("••••")
        assert fields["TELEGRAM_ALLOWED_USER_IDS"]["value"] == "7370342275"
    finally:
        os.environ.pop("ENV_FILE_PATH", None)
