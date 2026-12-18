import json
import subprocess
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.tables import Project, Task
from app.workflow.graph import build_sdlc_graph


@pytest.fixture
async def rollback_client(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    monkeypatch.setattr(get_settings(), "workspace_root", root)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rollback.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers={"X-Internal-Token": get_settings().internal_api_token},
    ) as client:
        yield client, factory, root
    app.dependency_overrides.clear()
    await engine.dispose()


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=path,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return result.stdout.strip()


async def test_rollback_reverts_only_local_task_commit_with_confirmation(rollback_client):
    client, factory, root = rollback_client
    task_id = uuid.uuid4()
    short_id = task_id.hex[:8]
    source = root / "rollback-project" / "source"
    source.mkdir(parents=True)
    _git(source, "init", "-b", "main")
    _git(source, "config", "user.email", "test@local")
    _git(source, "config", "user.name", "Test")
    target = source / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")
    base_sha = _git(source, "rev-parse", "HEAD")
    branch = f"feat/task-{short_id}"
    _git(source, "checkout", "-b", branch)
    target.write_text("value = 2\n", encoding="utf-8")
    _git(source, "add", "app.py")
    _git(source, "commit", "-m", f"feat: update project for task {short_id}")

    async with factory() as db:
        project = Project(
            id=uuid.uuid4(),
            code="rollback-project",
            name="Rollback",
            workspace_path=str(root / "rollback-project"),
        )
        task = Task(
            id=task_id,
            project_id=project.id,
            title="Rollback test",
            description="Revert task output",
            status="COMPLETED",
            base_commit_sha=base_sha,
        )
        db.add_all([project, task])
        await db.commit()

    rejected = await client.post(
        f"/api/v1/tasks/{task_id}/rollback",
        json={"confirm": False},
    )
    assert rejected.status_code == 400
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    response = await client.post(
        f"/api/v1/tasks/{task_id}/rollback",
        json={"confirm": True, "actor_id": "test"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ROLLED_BACK"
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert _git(source, "branch", "--show-current") == branch
    assert _git(source, "remote", "-v") == ""


async def test_plan_only_finishes_after_ba_without_writing_workspace_files(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(get_settings(), "workspace_root", workspace)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'plan.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    class CapabilityResolver:
        async def list_effective(self, *_args, **_kwargs):
            return []

    class Runtime:
        capabilities = CapabilityResolver()

        def __init__(self):
            self.called_agents = []

        async def run_agent(self, _db, *, agent_code, **_kwargs):
            self.called_agents.append(agent_code)
            if agent_code == "ba_requirement":
                return {"content": json.dumps({"clarification_questions": []})}
            return {
                "content": (
                    "# SRS\n- Feature: Add health endpoint\n"
                    "- Acceptance criteria: GET /health returns 200\n"
                    "## Files expected to create or update\n- `app/health.py`\n"
                )
            }

        async def require_permission(self, *_args, **_kwargs):
            raise AssertionError("Plan Only must not request write permissions.")

        async def publish_event(self, *_args, **_kwargs):
            return None

    class Backend:
        async def execute(self, *_args, **_kwargs):
            raise AssertionError("Plan Only must not run QA.")

    runtime = Runtime()
    graph = build_sdlc_graph(runtime, factory, test_backend=Backend())
    state = {
        "project_id": str(uuid.uuid4()),
        "project_code": "plan-project",
        "task_id": str(uuid.uuid4()),
        "workflow_run_id": str(uuid.uuid4()),
        "autonomy_mode": "C",
        "plan_only": True,
        "complexity": "SMALL",
        "goal": "Add a health endpoint",
        "clarification_history": [],
        "clarification_round": 0,
        "max_clarification_rounds": 2,
        "retry_count": 0,
        "max_retries": 1,
        "test_attempts": [],
    }
    result = await graph.ainvoke(
        state,
        config={"configurable": {"thread_id": "plan-only-test"}},
    )
    source = workspace / "plan-project" / "source"
    assert result["plan_only_completed"] is True
    assert result["planned_files"] == ["app/health.py"]
    assert "dev_frontend" not in runtime.called_agents
    assert list(source.rglob("*")) == []
    await engine.dispose()
