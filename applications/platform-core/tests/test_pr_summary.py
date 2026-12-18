import subprocess
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1 import tasks as tasks_api
from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.tables import Project, Task, UsageLog
from app.services.git_diff import GitDiffError


@pytest.fixture
async def summary_client(tmp_path: Path, monkeypatch):
    root = tmp_path / "workspace"
    monkeypatch.setattr(get_settings(), "workspace_root", root)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'summary.db'}")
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


async def test_pr_summary_includes_spec_diff_qa_and_usage(summary_client):
    client, factory, root = summary_client
    task_id = uuid.uuid4()
    short_id = task_id.hex[:8]
    source = root / "summary-project" / "source"
    source.mkdir(parents=True)
    _git(source, "init", "-b", "main")
    _git(source, "config", "user.email", "test@local")
    _git(source, "config", "user.name", "Test")
    target = source / "app.py"
    target.write_text("answer = 0\n", encoding="utf-8")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")
    base_sha = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", "-b", f"feat/task-{short_id}")
    target.write_text("answer = 42\n", encoding="utf-8")
    _git(source, "add", "app.py")
    _git(source, "commit", "-m", f"feat: update project for task {short_id}")

    async with factory() as db:
        project = Project(
            id=uuid.uuid4(),
            code="summary-project",
            name="Summary",
            workspace_path=str(root / "summary-project"),
        )
        task = Task(
            id=task_id,
            project_id=project.id,
            title="Add answer",
            description="Return the expected answer from the API.",
            status="COMPLETED",
            base_commit_sha=base_sha,
            srs_document="# SRS\nExpose answer=42.",
            qa_status="PASS",
            qa_summary="pytest: 12 passed",
            browser_qa_json={"summary": "Browser smoke test passed"},
        )
        db.add_all([project, task])
        db.add(
            UsageLog(
                task_id=task_id,
                role="dev",
                model="gpt-4o-mini",
                input_tokens=100,
                output_tokens=25,
                total_tokens=125,
                estimated_cost_usd=0.000125,
                duration_ms=2200,
                is_estimated=False,
            )
        )
        await db.commit()

    response = await client.get(f"/api/v1/tasks/{task_id}/pr-summary")
    assert response.status_code == 200
    markdown = response.json()["markdown"]
    for text in (
        "# PR Summary: Add answer",
        "Return the expected answer from the API.",
        "Expose answer=42.",
        "`app.py` (+1/-1)",
        "pytest: 12 passed",
        "Browser smoke test passed",
        "125",
        "$0.000125",
    ):
        assert text in markdown


async def test_plan_completed_pr_summary_without_git_diff(summary_client, monkeypatch):
    client, factory, root = summary_client
    task_id = uuid.uuid4()
    no_history_task_id = uuid.uuid4()
    async with factory() as db:
        project = Project(
            id=uuid.uuid4(),
            code="plan-summary-project",
            name="Plan summary",
            workspace_path=str(root / "plan-summary-project"),
        )
        no_history_project = Project(
            id=uuid.uuid4(),
            code="no-history-summary-project",
            name="No history summary",
            workspace_path=str(root / "no-history-summary-project"),
        )
        task = Task(
            id=task_id,
            project_id=project.id,
            title="Plan only task",
            description="Prepare a plan without committing changes.",
            status="PLAN_COMPLETED",
            plan_only=True,
            srs_document="# SRS\nPlan to update one endpoint.",
        )
        no_history_task = Task(
            id=no_history_task_id,
            project_id=no_history_project.id,
            title="No history task",
            description="No task commit exists.",
            status="COMPLETED",
        )
        db.add_all([project, no_history_project, task, no_history_task])
        await db.commit()

    def fail_if_diff_requested(*_args):
        raise GitDiffError("fatal: ambiguous argument HEAD^: unknown revision")

    monkeypatch.setattr(tasks_api, "task_git_diff", fail_if_diff_requested)
    response = await client.get(f"/api/v1/tasks/{task_id}/pr-summary")
    assert response.status_code == 200
    markdown = response.json()["markdown"]
    assert "PLAN_COMPLETED" in markdown
    assert "Không có diff file đã commit" in markdown

    no_history_response = await client.get(
        f"/api/v1/tasks/{no_history_task_id}/pr-summary"
    )
    assert no_history_response.status_code == 200
    assert "Không có diff file đã commit" in no_history_response.json()["markdown"]


async def test_pr_summary_truncates_api_contract_as_valid_json(summary_client):
    client, factory, _root = summary_client
    task_id = uuid.uuid4()
    async with factory() as db:
        project = Project(
            id=uuid.uuid4(),
            code="contract-summary-project",
            name="Contract summary",
            workspace_path=".",
        )
        task = Task(
            id=task_id,
            project_id=project.id,
            title="Large API contract",
            description="Exercise contract truncation.",
            status="COMPLETED",
            api_contract_json={
                "endpoints": [
                    {
                        "method": "POST",
                        "path": f"/api/items/{index}",
                        "request_schema": {"payload": "x" * 100},
                        "response_schema": {"id": "integer"},
                        "error_codes": ["400"],
                        "auth_required": False,
                    }
                    for index in range(80)
                ]
            },
        )
        db.add_all([project, task])
        await db.commit()

    response = await client.get(f"/api/v1/tasks/{task_id}/pr-summary")
    assert response.status_code == 200
    markdown = response.json()["markdown"]
    assert "```json" in markdown
    assert "... (truncated," in markdown
    contract_section = markdown.split("```json\n", 1)[1].split("\n```", 1)[0]
    import json
    parsed = json.loads(contract_section)
    assert isinstance(parsed["endpoints"], list)
