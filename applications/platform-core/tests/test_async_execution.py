import asyncio
import uuid
from types import SimpleNamespace

from app.services.workflow_runner import WorkflowRunner, _WorkflowJob
from app.workflow.teams import _run_parallel_dev_agents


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
    project_by_job = {}
    both_started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    max_active = 0

    async def resolve_project(job):
        return project_by_job[job.item_id]

    async def run_start(task_id, notify_user_id):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active == 2:
            both_started.set()
        await release.wait()
        active -= 1

    monkeypatch.setattr(runner, "_resolve_job_project", resolve_project)
    monkeypatch.setattr(runner, "_run_start", run_start)
    task_a, task_b = uuid.uuid4(), uuid.uuid4()
    project_by_job.update({task_a: "project-a", task_b: "project-b"})
    runner._start_workers()
    runner._schedule(_WorkflowJob("start", task_a, 1))
    runner._schedule(_WorkflowJob("start", task_b, 1))
    await asyncio.wait_for(both_started.wait(), timeout=1)
    release.set()
    await asyncio.wait_for(runner._task_queue.join(), timeout=1)
    await runner.shutdown()

    assert max_active == 2


async def test_workflow_workers_serialize_same_project(monkeypatch):
    runner = WorkflowRunner()
    runner.settings.max_concurrent_tasks = 2
    project_by_job = {}
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    active = 0
    max_active = 0
    calls = 0

    async def resolve_project(job):
        return project_by_job[job.item_id]

    async def run_start(task_id, notify_user_id):
        nonlocal active, max_active, calls
        calls += 1
        active += 1
        max_active = max(max_active, active)
        if calls == 1:
            first_started.set()
            await release_first.wait()
        active -= 1

    monkeypatch.setattr(runner, "_resolve_job_project", resolve_project)
    monkeypatch.setattr(runner, "_run_start", run_start)
    task_a, task_b = uuid.uuid4(), uuid.uuid4()
    project_by_job.update({task_a: "same-project", task_b: "same-project"})
    runner._start_workers()
    runner._schedule(_WorkflowJob("start", task_a, 1))
    await asyncio.wait_for(first_started.wait(), timeout=1)
    runner._schedule(_WorkflowJob("start", task_b, 1))
    await asyncio.sleep(0.05)
    assert calls == 1
    release_first.set()
    await asyncio.wait_for(runner._task_queue.join(), timeout=1)
    await runner.shutdown()

    assert calls == 2
    assert max_active == 1
