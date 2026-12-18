import json
import os
import uuid

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("INTERNAL_API_TOKEN", "epic-test-token")
os.environ.setdefault("FERNET_SECRET_KEY", Fernet.generate_key().decode("utf-8"))

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.enums import EpicStatus, EpicSubtaskStatus, TaskStatus
from app.models.tables import Epic, EpicSubtask, Project, Task, UsageLog
from app.services.epic_service import EpicPlanValidationError, EpicService
from app.services.llm_gateway import LLMGatewayClient, TokenBudgetExceededError
from app.services.workflow_runner import WorkflowRunner


class FakeGateway:
    def __init__(self, content: str):
        self.content = content
        self.calls = []

    async def chat_completion(self, db, **kwargs):
        self.calls.append(kwargs)
        return {"content": self.content, "model_used": "test-model"}


class FakeWorkflowRunner:
    def __init__(self):
        self.scheduled = []
        self.events = []

    def schedule_start(self, task_id, notify_user_id, *, project_id):
        self.scheduled.append((task_id, notify_user_id, project_id))

    async def publish_event(self, payload):
        self.events.append(payload)


@pytest.fixture
async def epic_db(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "workspace_root", tmp_path / "workspace")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'epics.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        project = Project(
            code=f"epic-{uuid.uuid4().hex[:8]}",
            name="Epic test project",
            autonomy_mode="A",
            workspace_path=str(settings.workspace_root),
            created_by=12345,
        )
        db.add(project)
        await db.commit()
        await db.refresh(project)
        yield db, project
    await engine.dispose()


def _plan(items):
    return json.dumps({"subtasks": items})


def _item(seq_order, title, prompt, *, depends_on=None, risk="low"):
    return {
        "seq_order": seq_order,
        "title": title,
        "prompt": prompt,
        "depends_on": depends_on or [],
        "risk_level": risk,
        "risk_reasons": [],
    }


async def _create_epic(
    db, project, *, status=EpicStatus.DRAFT.value, mode="A", max_tokens=None
):
    epic = Epic(
        project_id=project.id,
        title="Complete order workflow",
        raw_prompt="Implement order creation, status updates, and tests.",
        status=status,
        autonomy_mode=mode,
        max_tokens_per_subtask=max_tokens,
    )
    db.add(epic)
    await db.commit()
    await db.refresh(epic)
    return epic


@pytest.mark.asyncio
async def test_split_epic_parses_fenced_json_and_persists_in_order(epic_db):
    db, project = epic_db
    response = (
        "```json\n"
        + _plan(
            [
                _item(
                    2, "Add order tests", "Cover order API behavior.", depends_on=[1]
                ),
                _item(1, "Add order API", "Create the order API endpoint."),
            ]
        )
        + "\n```"
    )
    publisher = FakeWorkflowRunner()
    service = EpicService(
        gateway=FakeGateway(response),
        workflow_runner=publisher,
        repo_context_builder=lambda _path, _prompt: "compact file map",
    )
    epic = await _create_epic(db, project)

    subtasks = await service.split_epic(db, epic.id)

    assert [item.seq_order for item in subtasks] == [1, 2]
    assert subtasks[1].depends_on_json == [1]
    assert all(item.status == EpicSubtaskStatus.PENDING.value for item in subtasks)
    assert (
        await db.get(Epic, epic.id)
    ).status == EpicStatus.WAITING_PLAN_APPROVAL.value
    assert publisher.events[-1]["type"] == "EPIC_PLAN_READY"


@pytest.mark.asyncio
async def test_split_epic_rejects_dependency_cycles_without_saving_subtasks(epic_db):
    db, project = epic_db
    service = EpicService(
        gateway=FakeGateway(
            _plan(
                [
                    _item(1, "First", "Do the first step.", depends_on=[2]),
                    _item(2, "Second", "Do the second step.", depends_on=[1]),
                ]
            )
        ),
        event_publisher=lambda _event: _async_noop(),
        repo_context_builder=lambda _path, _prompt: "compact file map",
    )
    epic = await _create_epic(db, project)

    with pytest.raises(EpicPlanValidationError, match="cycle"):
        await service.split_epic(db, epic.id)

    saved = list(
        (
            await db.scalars(select(EpicSubtask).where(EpicSubtask.epic_id == epic.id))
        ).all()
    )
    assert saved == []
    assert (await db.get(Epic, epic.id)).status == EpicStatus.DRAFT.value


async def _async_noop():
    return None


@pytest.mark.asyncio
async def test_risk_rules_upgrade_sensitive_subtasks_even_if_llm_says_low(epic_db):
    db, project = epic_db
    service = EpicService(
        gateway=FakeGateway(
            _plan(
                [
                    _item(1, "Update .env", "Change a secret value in .env."),
                    _item(2, "Database migration", "Add an alembic migration."),
                    _item(3, "Delete old data", "Delete an unused database table."),
                ]
            )
        ),
        event_publisher=lambda _event: _async_noop(),
        repo_context_builder=lambda _path, _prompt: "compact file map",
    )
    epic = await _create_epic(db, project)

    subtasks = await service.split_epic(db, epic.id)

    assert [item.risk_level for item in subtasks] == ["high", "high", "high"]
    assert all(item.requires_approval for item in subtasks)
    assert all(item.risk_reasons_json for item in subtasks)


@pytest.mark.asyncio
async def test_dispatch_obeys_dependencies_risk_gate_and_pauses_on_failure(epic_db):
    db, project = epic_db
    epic = await _create_epic(
        db, project, status=EpicStatus.RUNNING.value, max_tokens=700
    )
    first = EpicSubtask(
        epic_id=epic.id,
        seq_order=1,
        title="Create API",
        prompt="Create the API.",
        depends_on_json=[],
        risk_level="low",
        risk_reasons_json=[],
        requires_approval=False,
        status=EpicSubtaskStatus.PENDING.value,
    )
    second = EpicSubtask(
        epic_id=epic.id,
        seq_order=2,
        title="Update auth configuration",
        prompt="Update auth configuration safely.",
        depends_on_json=[1],
        risk_level="high",
        risk_reasons_json=["Requires approval."],
        requires_approval=True,
        status=EpicSubtaskStatus.PENDING.value,
    )
    third = EpicSubtask(
        epic_id=epic.id,
        seq_order=3,
        title="Add tests",
        prompt="Add endpoint tests.",
        depends_on_json=[2],
        risk_level="low",
        risk_reasons_json=[],
        requires_approval=False,
        status=EpicSubtaskStatus.PENDING.value,
    )
    db.add_all([first, second, third])
    await db.commit()
    runner = FakeWorkflowRunner()
    service = EpicService(workflow_runner=runner)

    first_dispatch = await service.dispatch_next_ready_subtasks(db, epic.id)
    assert first_dispatch["dispatched"] is True
    assert (
        await db.get(EpicSubtask, first.id)
    ).status == EpicSubtaskStatus.QUEUED.value
    first_task = await db.get(Task, uuid.UUID(first_dispatch["task_id"]))
    assert first_task.epic_id == epic.id
    assert first_task.epic_seq_order == 1
    assert first_task.max_tokens_override == 700

    first_task.status = TaskStatus.COMPLETED.value
    first_task.qa_status = "PASS"
    await db.commit()
    await service.on_task_finished(db, first_task.id)
    refreshed_second = await db.get(EpicSubtask, second.id)
    assert refreshed_second.status == EpicSubtaskStatus.WAITING_APPROVAL.value
    assert len(runner.scheduled) == 1

    await service.approve_subtask(db, epic.id, second.id)
    assert (
        await db.get(EpicSubtask, second.id)
    ).status == EpicSubtaskStatus.QUEUED.value
    second_task = await db.get(Task, (await db.get(EpicSubtask, second.id)).task_id)
    second_task.status = TaskStatus.FAILED.value
    second_task.failure_reason = "QA failed."
    await db.commit()
    await service.on_task_finished(db, second_task.id)

    assert (await db.get(Epic, epic.id)).status == EpicStatus.PAUSED.value
    assert (
        await db.get(EpicSubtask, second.id)
    ).status == EpicSubtaskStatus.FAILED.value
    assert (
        await db.get(EpicSubtask, third.id)
    ).status == EpicSubtaskStatus.PENDING.value
    assert len(runner.scheduled) == 2
    assert runner.events[-1]["type"] == "EPIC_PAUSED"


@pytest.mark.asyncio
async def test_subtask_token_override_is_enforced_by_existing_task_budget(
    epic_db, monkeypatch
):
    db, project = epic_db
    monkeypatch.setattr(get_settings(), "max_tokens_per_task", 0)
    task = Task(
        project_id=project.id,
        title="Bounded epic task",
        description="Use a task-specific token cap.",
        max_tokens_override=25,
    )
    db.add(task)
    await db.flush()
    db.add(
        UsageLog(
            task_id=task.id,
            role="dev",
            model="test",
            input_tokens=25,
            output_tokens=0,
            total_tokens=25,
        )
    )
    await db.commit()

    with pytest.raises(TokenBudgetExceededError, match="limit 25"):
        await LLMGatewayClient().check_token_budget(db, task.id)


@pytest.mark.asyncio
async def test_lite_mode_sends_epic_telegram_notice_without_redis(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
    monkeypatch.setattr(settings, "telegram_allowed_user_ids", "42")
    captured = []

    def handle(request):
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    service = EpicService(
        workflow_runner=WorkflowRunner(),
        telegram_transport=httpx.MockTransport(handle),
    )
    await service._publish(
        {
            "type": "EPIC_PLAN_READY",
            "user_id": 42,
            "project_code": "orders",
            "epic_id": "epic-id",
            "title": "<script>unsafe</script>",
            "subtask_count": 3,
        }
    )

    assert len(captured) == 1
    payload = json.loads(captured[0].content)
    assert payload["chat_id"] == 42
    assert "&lt;script&gt;" in payload["text"]


@pytest.mark.parametrize(
    "task_status",
    [
        TaskStatus.WAITING_APPROVAL.value,
        TaskStatus.PAUSED.value,
        "BA_CLARIFICATION_REQUIRED",
    ],
)
@pytest.mark.asyncio
async def test_on_task_finished_ignores_non_terminal_status(
    epic_db, task_status
):
    db, project = epic_db
    epic = await _create_epic(
        db, project, status=EpicStatus.RUNNING.value
    )
    subtask = EpicSubtask(
        epic_id=epic.id,
        seq_order=1,
        title="Wait safely",
        prompt="Keep epic state unchanged.",
        depends_on_json=[],
        risk_level="low",
        risk_reasons_json=[],
        requires_approval=False,
        status=EpicSubtaskStatus.QUEUED.value,
    )
    db.add(subtask)
    await db.flush()
    task = Task(
        project_id=project.id,
        epic_id=epic.id,
        epic_seq_order=1,
        title=subtask.title,
        description=subtask.prompt,
        status=task_status,
    )
    db.add(task)
    await db.flush()
    subtask.task_id = task.id
    await db.commit()

    await EpicService(workflow_runner=FakeWorkflowRunner()).on_task_finished(
        db, task.id
    )

    assert (await db.get(Epic, epic.id)).status == EpicStatus.RUNNING.value
    assert (
        await db.get(EpicSubtask, subtask.id)
    ).status == EpicSubtaskStatus.QUEUED.value


@pytest.mark.asyncio
async def test_patch_missing_epic_subtask_returns_404(epic_db):
    db, project = epic_db
    epic = await _create_epic(
        db, project, status=EpicStatus.WAITING_PLAN_APPROVAL.value
    )
    factory = async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app, client=("127.0.0.1", 12345))
    headers = {"X-Internal-Token": get_settings().internal_api_token}
    missing_subtask_id = uuid.uuid4()

    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.patch(
                f"/api/v1/epics/{epic.id}/subtasks/{missing_subtask_id}",
                headers=headers,
                json={"title": "Updated title"},
            )
        assert response.status_code == 404
        assert "Epic subtask not found" in response.text
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_epic_routes_reject_non_loopback_requests(epic_db, monkeypatch):
    db, _project = epic_db
    factory = async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app, client=("203.0.113.10", 12345))
    headers = {"X-Internal-Token": get_settings().internal_api_token}
    epic_id, subtask_id = uuid.uuid4(), uuid.uuid4()
    requests = [
        ("GET", "/api/v1/epics", None),
        (
            "POST",
            "/api/v1/epics",
            {"project_id": str(uuid.uuid4()), "title": "Epic", "raw_prompt": "Do work"},
        ),
        ("GET", f"/api/v1/epics/{epic_id}", None),
        ("POST", f"/api/v1/epics/{epic_id}/split", None),
        (
            "PATCH",
            f"/api/v1/epics/{epic_id}/subtasks/{subtask_id}",
            {"title": "Updated"},
        ),
        ("POST", f"/api/v1/epics/{epic_id}/approve-plan", None),
        ("POST", f"/api/v1/epics/{epic_id}/subtasks/{subtask_id}/approve", None),
        ("POST", f"/api/v1/epics/{epic_id}/subtasks/{subtask_id}/retry", None),
        ("POST", f"/api/v1/epics/{epic_id}/subtasks/{subtask_id}/skip", None),
        ("POST", f"/api/v1/epics/{epic_id}/pause", None),
        ("POST", f"/api/v1/epics/{epic_id}/resume", None),
        ("POST", f"/api/v1/epics/{epic_id}/cancel", None),
    ]

    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            for method, path, body in requests:
                response = await client.request(
                    method, path, headers=headers, json=body
                )
                assert response.status_code == 403, (method, path, response.text)
    finally:
        app.dependency_overrides.clear()
