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
from app.models.tables import Project, Task, UsageLog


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
