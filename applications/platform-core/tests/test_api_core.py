import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Configure test environment before importing app
os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["FERNET_SECRET_KEY"] = Fernet.generate_key().decode("utf-8")

from app.api.v1 import capabilities as capabilities_api  # noqa: E402
from app.api.v1 import tasks as tasks_api  # noqa: E402
from app.api.v1.events import _event_stream  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.core.security import decrypt_secret, encrypt_secret  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.enums import ApprovalStatus, TaskStatus, WorkflowStatus  # noqa: E402
from app.models.tables import ApprovalRequest, Project, Task, WorkflowRun  # noqa: E402
from app.services.capability_service import CapabilityService  # noqa: E402
from app.services.workflow_runner import WorkflowRunner  # noqa: E402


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


async def test_local_lite_same_origin_browser_does_not_need_token(
    test_client: AsyncClient,
    monkeypatch,
):
    settings = get_settings()
    monkeypatch.setattr(settings, "database_url", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "sandbox_mode", "local")
    headers = {
        "origin": "http://127.0.0.1:8000",
        "sec-fetch-site": "same-origin",
    }
    transport = ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:8000",
        headers=headers,
    ) as client:
        status = await client.get("/api/v1/setup/status")
        projects = await client.get("/api/v1/projects")

    assert status.json()["auth_required"] is False
    assert projects.status_code == 200


async def test_local_lite_cross_site_request_still_needs_token(
    test_client: AsyncClient,
    monkeypatch,
):
    settings = get_settings()
    monkeypatch.setattr(settings, "database_url", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "sandbox_mode", "local")
    headers = {
        "origin": "https://untrusted.example",
        "sec-fetch-site": "cross-site",
    }
    transport = ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:8000",
        headers=headers,
    ) as client:
        status = await client.get("/api/v1/setup/status")
        projects = await client.get("/api/v1/projects")

    assert status.json()["auth_required"] is True
    assert projects.status_code == 401


async def test_compose_mode_still_requires_token_on_loopback(
    test_client: AsyncClient,
    monkeypatch,
):
    settings = get_settings()
    monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://user:pass@db/test")
    monkeypatch.setattr(settings, "sandbox_mode", "docker")
    headers = {
        "origin": "http://127.0.0.1:8000",
        "sec-fetch-site": "same-origin",
    }
    transport = ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:8000",
        headers=headers,
    ) as client:
        response = await client.get("/api/v1/projects")

    assert response.status_code == 401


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

    repo_res = await test_client.patch(
        "/api/v1/projects/lib-mgmt/git-repository",
        headers=headers,
        json={"git_repo_url": "https://github.com/acme/library.git", "actor_id": "owner"},
    )
    assert repo_res.status_code == 200
    assert repo_res.json()["git_repo_url"] == "https://github.com/acme/library.git"
    invalid_repo_res = await test_client.patch(
        "/api/v1/projects/lib-mgmt/git-repository",
        headers=headers,
        json={"git_repo_url": "https://example.com/acme/library", "actor_id": "owner"},
    )
    assert invalid_repo_res.status_code == 422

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
    retry_res = await test_client.post(f"/api/v1/tasks/{task_id}/retry", headers=headers)
    assert retry_res.status_code == 409


async def test_failed_task_retry_schedules_checkpoint_resume(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'retry.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    class RetryScheduler:
        scheduled = None

        def schedule_task_retry(self, task_id, notify_user_id, *, project_id):
            self.scheduled = (task_id, notify_user_id, project_id)

    scheduler = RetryScheduler()
    monkeypatch.setattr(
        WorkflowRunner,
        "get",
        classmethod(lambda cls: scheduler),
    )
    try:
        async with session_factory() as db:
            project = Project(
                code="retry-api",
                name="Retry API",
                workspace_path=str(tmp_path / "workspace"),
                created_by=7,
            )
            db.add(project)
            await db.flush()
            task = Task(
                project_id=project.id,
                title="Retry task",
                description="Resume a saved workflow",
                status=TaskStatus.FAILED.value,
                failure_reason="Temporary failure",
            )
            db.add(task)
            await db.flush()
            workflow = WorkflowRun(
                task_id=task.id,
                thread_id="retry-api-thread",
                status=WorkflowStatus.WF_FAILED.value,
            )
            db.add(workflow)
            await db.commit()
            task_id = task.id
            project_id = str(project.id)

        async with session_factory() as db:
            retried = await tasks_api.retry_task(task_id, actor_id="7", db=db)
            assert retried.status == TaskStatus.QUEUED.value
            assert retried.failure_reason is None
        assert scheduler.scheduled == (task_id, 7, project_id)
    finally:
        await engine.dispose()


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


async def test_capability_api_preview_confirm_overrides_and_delete(
    test_client: AsyncClient,
    tmp_path: Path,
    monkeypatch,
):
    import httpx

    headers = {"X-Internal-Token": "test-internal-token"}
    project_response = await test_client.post(
        "/api/v1/projects",
        headers=headers,
        json={"code": "capability-api", "name": "Capability API", "autonomy_mode": "B"},
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["id"]

    content = (
        "---\n"
        "name: API Test Skill\n"
        "description: Read API requirements and acceptance criteria.\n"
        "roles: [ba, qa]\n"
        "---\n"
        "Check required fields and API response behavior.\n"
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=content,
            headers={"content-type": "text/markdown"},
        )

    monkeypatch.setattr(
        capabilities_api,
        "capability_service",
        CapabilityService(root=tmp_path, transport=httpx.MockTransport(handler)),
    )
    preview_response = await test_client.post(
        "/api/v1/capabilities/preview-install",
        headers=headers,
        json={"source_url": "https://example.test/skills/api-test/SKILL.md"},
    )
    assert preview_response.status_code == 200
    preview = preview_response.json()

    confirm_response = await test_client.post(
        "/api/v1/capabilities/confirm-install",
        headers=headers,
        json={
            "preview_token": preview["preview_token"],
            "roles": ["ba"],
            "global_enabled": False,
            "project_id": project_id,
        },
    )
    assert confirm_response.status_code == 201
    capability = confirm_response.json()

    effective = await test_client.get(
        "/api/v1/capabilities",
        headers=headers,
        params={"project_id": project_id, "role": "ba"},
    )
    assert effective.status_code == 200
    assert effective.json()[0]["enabled"] is True
    assert effective.json()[0]["roles"] == ["ba"]

    disabled = await test_client.put(
        f"/api/v1/projects/{project_id}/capabilities/{capability['id']}",
        headers=headers,
        json={"enabled": False, "roles": ["qa"]},
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False

    inherit_roles = await test_client.put(
        f"/api/v1/projects/{project_id}/capabilities/{capability['id']}",
        headers=headers,
        json={"enabled": False, "roles": None},
    )
    assert inherit_roles.status_code == 200
    assert inherit_roles.json()["roles"] is None
    inherited = await test_client.get(
        "/api/v1/capabilities",
        headers=headers,
        params={"project_id": project_id},
    )
    assert inherited.json()[0]["roles_override"] is None
    assert inherited.json()[0]["roles"] == ["ba"]

    global_update = await test_client.patch(
        f"/api/v1/capabilities/{capability['id']}",
        headers=headers,
        json={"global_enabled": True, "default_roles": ["ba", "qa"]},
    )
    assert global_update.status_code == 200
    assert global_update.json()["global_enabled"] is True

    delete_response = await test_client.delete(
        f"/api/v1/capabilities/{capability['id']}",
        headers=headers,
    )
    assert delete_response.status_code == 204
    remaining = await test_client.get("/api/v1/capabilities", headers=headers)
    assert remaining.status_code == 200
    assert remaining.json() == []


async def test_task_clarify_resumes_pending_ba_interaction(
    test_client: AsyncClient,
    tmp_path: Path,
    monkeypatch,
):
    headers = {"X-Internal-Token": "test-internal-token"}
    project_response = await test_client.post(
        "/api/v1/projects",
        headers=headers,
        json={"code": "clarify-api", "name": "Clarify API", "autonomy_mode": "A"},
    )
    task_response = await test_client.post(
        "/api/v1/tasks",
        headers=headers,
        json={
            "project_code": "clarify-api",
            "title": "Clarify requirement",
            "description": "Implement the request",
            "actor_id": "1",
        },
    )
    assert project_response.status_code == 201
    assert task_response.status_code == 202
    project_id = project_response.json()["id"]
    task_id = task_response.json()["id"]

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as db:
        task = await db.get(Task, uuid.UUID(task_id))
        project = await db.get(Project, uuid.UUID(project_id))
        workflow = WorkflowRun(task_id=task.id, thread_id="clarify-api-thread")
        db.add(workflow)
        await db.flush()
        approval = ApprovalRequest(
            project_id=project.id,
            task_id=task.id,
            workflow_run_id=workflow.id,
            action_type="BA_CLARIFICATION_REQUIRED",
            payload={"clarification_questions": ["Should users sign in?"]},
            status=ApprovalStatus.AP_PENDING.value,
            requested_by_agent="ba_requirement",
        )
        db.add(approval)
        await db.commit()
        approval_id = approval.id
    await engine.dispose()

    scheduled = []

    class ResumeRecorder:
        def schedule_resume(self, approval_id, decision, notify_user_id, *, project_id):
            scheduled.append((approval_id, decision, notify_user_id, project_id))

    monkeypatch.setattr(WorkflowRunner, "get", classmethod(lambda cls: ResumeRecorder()))
    response = await test_client.post(
        f"/api/v1/tasks/{task_id}/clarify",
        headers=headers,
        json={"answers": "Yes, use email and password.", "actor_id": 42},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "RESUMING"
    assert scheduled == [
        (
            approval_id,
            {"answers": "Yes, use email and password."},
            42,
            project_id,
        )
    ]
