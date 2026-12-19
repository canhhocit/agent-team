import asyncio
import uuid
from types import SimpleNamespace

import pytest
from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.models.enums import TaskStatus, WorkflowStatus
from app.models.tables import Project, Task, WorkflowRun
from app.services.settings_service import SettingsService
from app.services.workflow_runner import WorkflowRunner, _WorkflowJob
from app.workflow import teams
from app.workflow.teams import _run_parallel_dev_agents, _validate_disjoint_dev_outputs


class FakeAgentSession:
    def __init__(self):
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def commit(self):
        self.committed = True


class FakeSessionFactory:
    def __init__(self):
        self.sessions = []

    def __call__(self):
        session = FakeAgentSession()
        self.sessions.append(session)
        return session


async def test_backend_and_frontend_dev_agents_run_in_parallel_with_separate_sessions():
    sessions = FakeSessionFactory()
    both_started = asyncio.Event()
    active = 0
    max_active = 0

    async def run_agent(db, *, agent_code, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1)
        await asyncio.sleep(0)
        active -= 1
        return {"agent_code": agent_code, "content": agent_code}

    result = await _run_parallel_dev_agents(
        SimpleNamespace(run_agent=run_agent),
        FakeAgentSession(),
        db_factory=sessions,
        project_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        workflow_run_id=uuid.uuid4(),
        backend_prompt="backend",
        frontend_prompt="frontend",
    )

    assert max_active == 2
    assert [item["agent_code"] for item in result] == ["dev_backend", "dev_frontend"]
    assert len(sessions.sessions) == 2
    assert all(session.committed for session in sessions.sessions)


async def test_workflow_workers_run_different_projects_concurrently(monkeypatch):
    runner = WorkflowRunner()
    runner.settings.max_concurrent_tasks = 2
    both_started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    max_active = 0

    async def run_start(task_id, notify_user_id):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active == 2:
            both_started.set()
        await release.wait()
        active -= 1

    monkeypatch.setattr(runner, "_run_start", run_start)
    task_a, task_b = uuid.uuid4(), uuid.uuid4()
    runner._start_workers()
    runner._schedule(_WorkflowJob("start", task_a, "project-a", 1))
    runner._schedule(_WorkflowJob("start", task_b, "project-b", 1))
    await asyncio.wait_for(both_started.wait(), timeout=1)
    release.set()
    await asyncio.wait_for(runner._ready_projects.join(), timeout=1)
    await runner.shutdown()

    assert max_active == 2


async def test_workflow_workers_serialize_same_project(monkeypatch):
    runner = WorkflowRunner()
    runner.settings.max_concurrent_tasks = 2
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    active = 0
    max_active = 0
    calls = 0

    async def run_start(task_id, notify_user_id):
        nonlocal active, max_active, calls
        calls += 1
        active += 1
        max_active = max(max_active, active)
        if calls == 1:
            first_started.set()
            await release_first.wait()
        active -= 1

    monkeypatch.setattr(runner, "_run_start", run_start)
    task_a, task_b = uuid.uuid4(), uuid.uuid4()
    runner._start_workers()
    runner._schedule(_WorkflowJob("start", task_a, "same-project", 1))
    await asyncio.wait_for(first_started.wait(), timeout=1)
    runner._schedule(_WorkflowJob("start", task_b, "same-project", 1))
    await asyncio.sleep(0.05)
    assert calls == 1
    release_first.set()
    await asyncio.wait_for(runner._ready_projects.join(), timeout=1)
    await runner.shutdown()

    assert calls == 2
    assert max_active == 1


async def test_project_queues_preserve_fifo_and_run_projects_in_parallel():
    runner = WorkflowRunner()
    runner.settings.max_concurrent_tasks = 2
    work = {
        **{uuid.uuid4(): "project-a" for _ in range(12)},
        **{uuid.uuid4(): "project-b" for _ in range(4)},
        **{uuid.uuid4(): "project-c" for _ in range(4)},
    }
    expected_a = [task_id for task_id, project_id in work.items() if project_id == "project-a"]
    calls = {"project-a": [], "project-b": [], "project-c": []}
    active = 0
    max_active = 0

    async def run_start(task_id, notify_user_id):
        nonlocal active, max_active
        project_id = work[task_id]
        active += 1
        max_active = max(max_active, active)
        calls[project_id].append(task_id)
        await asyncio.sleep(0.003)
        active -= 1

    runner._run_start = run_start
    for task_id, project_id in work.items():
        runner._schedule(_WorkflowJob("start", task_id, project_id, 1))
    runner._start_workers()
    await asyncio.wait_for(runner._ready_projects.join(), timeout=2)
    await runner.shutdown()

    assert calls["project-a"] == expected_a
    assert max_active == 2
    assert sum(map(len, calls.values())) == len(work)


def test_parallel_dev_outputs_reject_overlapping_patch_paths():
    backend_patch = teams.SearchReplacePatch("app/service.py", "old", "backend")
    frontend_patch = teams.SearchReplacePatch("app\\service.py", "old", "frontend")

    with pytest.raises(ValueError, match="overlapping files"):
        _validate_disjoint_dev_outputs(
            {},
            [backend_patch],
            {},
            [frontend_patch],
        )


@pytest.fixture
async def workflow_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'workflow.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("app.services.workflow_runner.AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


async def test_sqlite_checkpoints_survive_runner_restart(workflow_db, monkeypatch):
    async def skip_settings_load(self, db):
        return None

    monkeypatch.setattr(SettingsService, "apply_stored", skip_settings_load)
    runner = WorkflowRunner()
    db_path = workflow_db.kw["bind"].url.database
    runner.settings.database_url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setattr(runner, "_start_workers", lambda: None)
    await runner.startup()

    builder = StateGraph(dict)
    builder.add_node("save", lambda state: state)
    builder.add_edge(START, "save")
    builder.add_edge("save", END)
    config = {"configurable": {"thread_id": "persistent-checkpoint"}}
    await builder.compile(checkpointer=runner.checkpointer).ainvoke(
        {"value": "persisted"},
        config=config,
    )
    await runner.shutdown()

    reopened = WorkflowRunner()
    monkeypatch.setattr(reopened, "_start_workers", lambda: None)
    await reopened.startup()
    graph = builder.compile(checkpointer=reopened.checkpointer)
    snapshot = await graph.aget_state(config)
    assert snapshot.values == {"value": "persisted"}
    await reopened.shutdown()


async def test_shutdown_marks_active_and_queued_tasks_retryable(workflow_db):
    async with workflow_db() as db:
        project = Project(
            code="shutdown-project",
            name="Shutdown project",
            workspace_path="unused",
        )
        db.add(project)
        await db.flush()
        tasks = [
            Task(
                project_id=project.id,
                title=f"Task {index}",
                description="test",
                status=TaskStatus.QUEUED.value,
            )
            for index in range(2)
        ]
        db.add_all(tasks)
        await db.flush()
        workflows = [
            WorkflowRun(
                task_id=task.id,
                thread_id=f"shutdown-{index}",
                status=WorkflowStatus.WF_RUNNING.value,
            )
            for index, task in enumerate(tasks)
        ]
        db.add_all(workflows)
        await db.commit()
        task_ids = [task.id for task in tasks]
        project_id = str(project.id)

    runner = WorkflowRunner()
    first_started = asyncio.Event()
    keep_running = asyncio.Event()

    async def run_start(task_id, notify_user_id):
        first_started.set()
        await keep_running.wait()

    runner._run_start = run_start
    runner._start_workers()
    for task_id in task_ids:
        runner._schedule(_WorkflowJob("start", task_id, project_id, 1))
    await asyncio.wait_for(first_started.wait(), timeout=1)
    await runner.shutdown()

    async with workflow_db() as db:
        updated_tasks = [
            await db.get(Task, task_id)
            for task_id in task_ids
        ]
        updated_workflows = list(
            await db.scalars(select(WorkflowRun).order_by(WorkflowRun.thread_id))
        )
    assert all(task.status == TaskStatus.FAILED.value for task in updated_tasks)
    assert all(
        task.failure_reason
        == (
            "Workflow interrupted because the server is shutting down. "
            "Retry can continue from the last saved checkpoint."
        )
        for task in updated_tasks
    )
    assert all(workflow.status == WorkflowStatus.WF_FAILED.value for workflow in updated_workflows)
