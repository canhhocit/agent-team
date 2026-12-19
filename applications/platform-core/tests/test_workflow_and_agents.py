import os
import subprocess
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["FERNET_SECRET_KEY"] = Fernet.generate_key().decode("utf-8")

from app.core.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.models.enums import PermissionTier  # noqa: E402
from app.models.tables import Project, Task, WorkflowRun  # noqa: E402
from app.services.agent_registry import ensure_default_agents  # noqa: E402
from app.services.agent_runtime import (  # noqa: E402
    AgentRuntime,
    PermissionDeniedError,
    check_permission,
)
from app.services.execution_broker import TestExecutionResult, TestStatus  # noqa: E402
from app.services.git_manager import GitPolicyError, GitWorkspaceManager  # noqa: E402
from app.services.llm_gateway import BudgetExceededError, LLMGatewayClient  # noqa: E402
from app.services.patch_service import PatchApplyError, PatchService  # noqa: E402
from app.services.settings_service import SettingsService  # noqa: E402
from app.workflow.graph import _qa_error_hash, build_sdlc_graph  # noqa: E402
from app.workflow.teams import _extract_file_blocks, run_dev_team, run_test_team  # noqa: E402


class FakeTestBackend:
    def __init__(self, *results: TestExecutionResult) -> None:
        self.results = list(results)

    async def execute(self, project_code: str) -> TestExecutionResult:
        assert project_code
        return self.results.pop(0)


@pytest.fixture
async def db_env(tmp_path: Path):
    get_settings.cache_clear()
    settings = get_settings()
    settings.workspace_root = tmp_path / "workspace"
    settings.litellm_url = "http://mock-litellm"

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wf.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    yield factory, tmp_path
    await engine.dispose()


async def test_agent_registry_and_permissions(db_env):
    factory, _ = db_env
    async with factory() as db:
        agents = await ensure_default_agents(db)
        assert len(agents) == 20

        ba_req = next(a for a in agents if a.code == "ba_requirement")
        check_permission(ba_req, PermissionTier.READ_WORKSPACE)
        with pytest.raises(PermissionDeniedError):
            check_permission(ba_req, PermissionTier.GIT_PUSH)

        runtime = AgentRuntime()
        await runtime.require_permission(
            db,
            agent_code="ba_requirement",
            required_tier=PermissionTier.READ_WORKSPACE,
        )
        with pytest.raises(PermissionDeniedError):
            await runtime.require_permission(
                db,
                agent_code="ba_requirement",
                required_tier=PermissionTier.GIT_PUSH,
            )


async def test_agent_runtime_uses_team_primary_and_fallback_settings(db_env):
    factory, tmp_path = db_env
    captured = {}

    class CaptureGateway:
        async def chat_completion(self, _db, **kwargs):
            captured.update(kwargs)
            return {
                "content": "done",
                "model_used": kwargs["model_alias"],
                "cost_usd": 0.0,
            }

    async def publish_event(_payload):
        return None

    async with factory() as db:
        await ensure_default_agents(db)
        project = Project(
            code="model-routing",
            name="Model routing",
            workspace_path=str(tmp_path / "model-routing"),
        )
        db.add(project)
        await db.flush()
        task = Task(project_id=project.id, title="Task", description="Test model routing")
        db.add(task)
        await db.flush()
        workflow = WorkflowRun(task_id=task.id, thread_id="model-routing-thread")
        db.add(workflow)
        await db.flush()
        await SettingsService().update(
            db,
            {
                "models": {"DEV_MODEL": "custom-dev-model"},
                "fallback_models": {"DEV_FALLBACK_MODEL": "custom-dev-fallback"},
            },
        )

        await AgentRuntime(
            gateway=CaptureGateway(),
            event_publisher=publish_event,
        ).run_agent(
            db,
            agent_code="dev_backend",
            project_id=project.id,
            task_id=task.id,
            workflow_run_id=workflow.id,
            prompt="Implement a small change.",
            max_tokens=8192,
        )

    assert captured["model_alias"] == "custom-dev-model"
    assert captured["fallback_alias"] == "custom-dev-fallback"
    assert captured["max_tokens"] == 8192


async def test_dev_team_checks_git_permission_before_creating_workspace(db_env):
    factory, tmp_path = db_env
    async with factory() as db:
        agents = await ensure_default_agents(db)
        dev_lead = next(agent for agent in agents if agent.code == "dev_lead")
        dev_lead.permission_tier = PermissionTier.READ_WORKSPACE.value
        await db.commit()

        with pytest.raises(PermissionDeniedError):
            await run_dev_team(
                {
                    "project_id": str(uuid.uuid4()),
                    "project_code": "denied-project",
                    "task_id": str(uuid.uuid4()),
                    "workflow_run_id": str(uuid.uuid4()),
                    "goal": "Create a page",
                    "complexity": "SMALL",
                },
                AgentRuntime(),
                db,
            )

    assert not (tmp_path / "workspace" / "denied-project").exists()


async def test_test_team_checks_sandbox_permission_before_execution(db_env):
    factory, _ = db_env
    backend = FakeTestBackend(TestExecutionResult(TestStatus.PASS, "passed", exit_code=0))
    async with factory() as db:
        agents = await ensure_default_agents(db)
        tester = next(agent for agent in agents if agent.code == "test_automation")
        tester.permission_tier = PermissionTier.READ_WORKSPACE.value
        await db.commit()

        with pytest.raises(PermissionDeniedError):
            await run_test_team(
                {"project_code": "project"},
                backend,
                AgentRuntime(),
                db,
            )

    assert len(backend.results) == 1


async def test_llm_gateway_fallback_and_optional_budget(db_env):
    factory, _ = db_env
    call_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        body = json.loads(request.content.decode("utf-8"))
        call_models.append(body["model"])
        if body["model"] == "coding-primary":
            return httpx.Response(503, text="Upstream overloaded")
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": "OK from fallback"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_cost": 0.01},
            },
        )

    gateway = LLMGatewayClient(transport=httpx.MockTransport(handler))
    async with factory() as db:
        proj = Project(
            code="demo",
            name="Demo",
            workspace_path="/tmp/demo",
            budget_enforcement_enabled=True,
            budget_limit_usd=Decimal("0.005"),
        )
        db.add(proj)
        await db.flush()

        # First call succeeds via fallback
        res = await gateway.chat_completion(
            db,
            project_id=proj.id,
            task_id=None,
            execution_id=None,
            model_alias="coding-primary",
            fallback_alias="coding-fallback",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert call_models == ["coding-primary", "coding-fallback"]
        assert res["content"] == "OK from fallback"

        # Second call hits budget cap (0.01 >= 0.005)
        with pytest.raises(BudgetExceededError):
            await gateway.chat_completion(
                db,
                project_id=proj.id,
                task_id=None,
                execution_id=None,
                model_alias="coding-primary",
                fallback_alias=None,
                messages=[{"role": "user", "content": "hi again"}],
            )


def test_git_policy_guards(tmp_path: Path):
    mgr = GitWorkspaceManager(tmp_path)
    with pytest.raises(GitPolicyError):
        mgr.ensure_repo_and_branch("main")
    with pytest.raises(GitPolicyError):
        mgr.validate_push("feat/x", autonomy_mode="A")
    with pytest.raises(GitPolicyError):
        mgr.validate_push("main", autonomy_mode="C", force=True)


def test_extract_file_blocks_parses_project_paths():
    files = _extract_file_blocks(
        "```file path=app/main.py\napp = True\n```\n"
        "```file path='tests/test_app.py'\ndef test_app(): pass\n```"
    )

    assert files == {
        "app/main.py": "app = True\n",
        "tests/test_app.py": "def test_app(): pass\n",
    }


async def test_sdlc_workflow_hitl_and_dev_test_loop(db_env):
    factory, tmp_path = db_env
    get_settings().litellm_url = "http://mock-litellm"
    backend_prompts: list[str] = []
    backend_attempts = 0

    source_dir = tmp_path / "workspace" / "lib" / "source"
    (source_dir / "app").mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=source_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=source_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Workflow test"],
        cwd=source_dir,
        check=True,
        capture_output=True,
    )
    (source_dir / "app" / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "def status() -> dict:\n"
        '    """Return API status."""\n'
        '    return {"status": "ok"}\n'
        "# legacy marker\n"
        "# JWT login route\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=source_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: base API"],
        cwd=source_dir,
        check=True,
        capture_output=True,
    )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal backend_attempts
        import json
        body = json.loads(request.content.decode("utf-8"))
        sys_prompt = body["messages"][0]["content"]
        user_prompt = body["messages"][-1]["content"]
        if "check only for material ambiguity" in user_prompt.lower():
            content = '{"clarification_questions": []}'
        elif "backend" in sys_prompt.lower():
            backend_prompts.append(body["messages"][-1]["content"])
            marker = "# legacy marker" if backend_attempts == 0 else "# updated marker"
            replacement = "# updated marker" if backend_attempts == 0 else "# repaired marker"
            backend_attempts += 1
            content = (
                "```patch-json\n"
                '[{"file_path":"app/main.py",'
                f'"search_block":"{marker}\\n","replace_block":"{replacement}\\n"}}]'
                "\n```"
            )
        elif "frontend" in sys_prompt.lower():
            content = "```file path=index.html\n<!doctype html><html><body>Demo</body></html>\n```"
        else:
            content = "Generated structured output"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_cost": 0.001},
            },
        )

    async with factory() as db:
        await ensure_default_agents(db)
        proj = Project(code="lib", name="Library", workspace_path=str(tmp_path / "workspace" / "lib"))
        db.add(proj)
        await db.flush()
        task = Task(project_id=proj.id, title="JWT Auth", description="Build JWT login")
        db.add(task)
        await db.flush()
        wf = WorkflowRun(task_id=task.id, thread_id="thread-lib-1")
        db.add(wf)
        await db.commit()

        init_state = {
            "project_id": str(proj.id),
            "project_code": proj.code,
            "task_id": str(task.id),
            "workflow_run_id": str(wf.id),
            "autonomy_mode": "B",
            "goal": "Build FastAPI JWT login",
            "loop_count": 0,
            "max_loops": 3,
        }

    runtime = AgentRuntime(gateway=LLMGatewayClient(transport=httpx.MockTransport(llm_handler)))
    graph = build_sdlc_graph(
        runtime,
        factory,
        test_backend=FakeTestBackend(
            TestExecutionResult(
                TestStatus.FAIL,
                "Test failed.",
                "FAILED tests/test_auth.py::test_rejects_bad_token - AssertionError\n"
                "Traceback (most recent call last):\nAssertionError: expected 2",
                1,
            ),
            TestExecutionResult(TestStatus.PASS, "Python test suite passed.", "1 passed", 0),
        ),
    )
    cfg = {"configurable": {"thread_id": "thread-lib-1"}}

    # 1. Runs BA Team and pauses at HITL interrupt
    interrupted = await graph.ainvoke(init_state, config=cfg)
    assert "__interrupt__" in interrupted
    assert Path(interrupted["srs_path"]).exists()

    # 2. Resume with APPROVED -> DEV -> TEST (FAIL, loop=1) -> DEV -> TEST (PASS) -> Final Report
    final_state = await graph.ainvoke(Command(resume="APPROVED"), config=cfg)
    assert final_state["quality_passed"] is True
    assert final_state["loop_count"] == 1
    assert final_state["retry_count"] == 1
    assert [attempt["status"] for attempt in final_state["test_attempts"]] == [
        TestStatus.FAIL.value,
        TestStatus.PASS.value,
    ]
    assert final_state["escalated"] is False
    assert "COMPLETED" in final_state["final_report"]
    assert final_state["git_branch"].startswith("feat/task-")
    assert "pyproject.toml" in backend_prompts[0]
    assert "tests/test_*.py" in backend_prompts[0]
    assert "Lightweight repository map" in backend_prompts[0]
    assert "def status() -> dict" in backend_prompts[0]
    assert "QA feedback for this repair" in backend_prompts[1]
    assert "test_rejects_bad_token" in backend_prompts[1]
    assert "# repaired marker" in (source_dir / "app" / "main.py").read_text(encoding="utf-8")
    assert not (tmp_path / "workspace" / "lib" / "source" / "index.html").exists()


def test_qa_error_hash_ignores_runtime_timestamp_and_memory_address():
    first = (
        "Failed tests: tests/test_api.py::test_rejects_invalid_input\n"
        "Failure details:\nAssertionError: expected 400\n"
        "2026-12-17T14:41:07.255+07:00 at 0x7ffabc\n1 failed in 0.41s"
    )
    second = (
        "Failed tests: tests/test_api.py::test_rejects_invalid_input\n"
        "Failure details:\nAssertionError: expected 400\n"
        "2026-12-17T14:41:18.901+07:00 at 0x12\n1 failed in 0.58s"
    )

    assert _qa_error_hash(first) == _qa_error_hash(second)


@pytest.mark.parametrize(
    (
        "max_retries",
        "expected_attempt_count",
        "stop_reason",
        "force_patch_error",
        "expected_dev_calls",
    ),
    [
        (3, 2, "same failure", False, 2),
        (0, 1, "maximum", False, 1),
        (3, 0, "PATCH_CORRECTION_FAILED", True, 2),
    ],
)
async def test_sdlc_workflow_stops_on_qa_limit_or_repeated_failure(
    db_env,
    max_retries,
    expected_attempt_count,
    stop_reason,
    force_patch_error,
    expected_dev_calls,
    monkeypatch,
):
    factory, tmp_path = db_env
    backend_prompts: list[str] = []
    correction_agents: list[str] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        system_prompt = body["messages"][0]["content"].lower()
        user_prompt = body["messages"][-1]["content"].lower()
        if "check only for material ambiguity" in user_prompt:
            content = '{"clarification_questions": []}'
        else:
            if "previous workspace changes were rejected" in user_prompt:
                correction_agents.append(
                    "dev_frontend" if "frontend" in system_prompt else "dev_backend"
                )
            if "backend" in system_prompt:
                backend_prompts.append(body["messages"][-1]["content"])
                content = "```file path=app/main.py\nfrom fastapi import FastAPI\napp = FastAPI()\n```"
            elif "frontend" in system_prompt:
                content = "```file path=index.html\n<!doctype html><html><body>Demo</body></html>\n```"
            else:
                content = "Generated structured output"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_cost": 0.001},
            },
        )

    async with factory() as db:
        await ensure_default_agents(db)
        project = Project(
            code="repeat-qa",
            name="Repeated QA",
            workspace_path=str(tmp_path / "workspace" / "repeat-qa"),
            autonomy_mode="A",
        )
        db.add(project)
        await db.flush()
        task = Task(project_id=project.id, title="Build API", description="Build a small FastAPI API")
        db.add(task)
        await db.flush()
        workflow = WorkflowRun(task_id=task.id, thread_id="thread-repeat-qa")
        db.add(workflow)
        await db.commit()
        initial_state = {
            "project_id": str(project.id),
            "project_code": project.code,
            "task_id": str(task.id),
            "workflow_run_id": str(workflow.id),
            "autonomy_mode": "A",
            "complexity": "MEDIUM",
            "goal": "Build a small FastAPI API",
            "retry_count": 0,
            "max_retries": max_retries,
            "last_error_hash": "",
            "qa_feedback": "",
        }

    repeated_failure = TestExecutionResult(
        TestStatus.FAIL,
        "pytest reported a failure.",
        "FAILED tests/test_api.py::test_rejects_invalid_input - AssertionError\n"
        "Traceback (most recent call last):\nAssertionError: expected 400\n"
        "1 failed in 0.41s",
        1,
    )
    repeated_failure_with_different_runtime = TestExecutionResult(
        TestStatus.FAIL,
        "pytest reported a failure.",
        "FAILED tests/test_api.py::test_rejects_invalid_input - AssertionError\n"
        "Traceback (most recent call last):\nAssertionError: expected 400\n"
        "1 failed in 0.58s",
        1,
    )
    backend = FakeTestBackend(
        repeated_failure,
        repeated_failure_with_different_runtime,
        TestExecutionResult(TestStatus.PASS, "Python test suite passed.", "1 passed", 0),
    )
    runtime = AgentRuntime(gateway=LLMGatewayClient(transport=httpx.MockTransport(llm_handler)))
    graph = build_sdlc_graph(runtime, factory, test_backend=backend)
    if force_patch_error:
        def reject_patch(self, source_dir, patches, files):
            raise PatchApplyError("Python syntax error in index.html at line 1.")

        monkeypatch.setattr(PatchService, "apply_changes", reject_patch)

    final_state = await graph.ainvoke(
        initial_state,
        config={"configurable": {"thread_id": "thread-repeat-qa"}},
    )

    assert len(backend_prompts) == expected_dev_calls
    if force_patch_error:
        assert final_state["dev_error"]["code"] == stop_reason
        assert final_state["escalated"] is True
        assert len(final_state.get("test_attempts", [])) == 0
        assert correction_agents == ["dev_backend"]
        assert len(backend.results) == 3
    else:
        assert final_state["test_status"] == TestStatus.FAIL.value
        assert final_state["retry_count"] == expected_attempt_count - 1
        assert len(final_state["test_attempts"]) == expected_attempt_count
        assert stop_reason in final_state["retry_stop_reason"]
        assert len(backend.results) == 3 - expected_attempt_count
        if expected_attempt_count > 1:
            assert "test_rejects_invalid_input" in backend_prompts[1]


async def test_small_task_runs_only_3_agents(db_env):
    from app.workflow.teams import classify_task_complexity

    assert classify_task_complexity("Tạo landing page đơn giản 1 file HTML") == "SMALL"
    assert classify_task_complexity("Build Spring Boot JWT API + PostgreSQL") == "MEDIUM"
    assert (
        classify_task_complexity(
            "Xây dựng hệ thống microservice thương mại điện tử có RBAC, OAuth, payment và kiến trúc đa tenant"
        )
        == "LARGE"
    )

    factory, tmp_path = db_env
    llm_calls = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        import json
        llm_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        sys_prompt = body["messages"][0]["content"]
        user_prompt = body["messages"][-1]["content"].lower()
        if "check only for material ambiguity" in user_prompt:
            content = '{"clarification_questions": []}'
        elif "frontend" in sys_prompt.lower():
            content = "```html\n<!DOCTYPE html><html><body><h1>Coffee</h1></body></html>\n```"
        else:
            content = "Short 1-page landing spec"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_cost": 0.001},
            },
        )

    async with factory() as db:
        await ensure_default_agents(db)
        proj = Project(code="fe-small", name="FE Small", workspace_path=str(tmp_path / "workspace" / "fe-small"))
        db.add(proj)
        await db.flush()
        task = Task(project_id=proj.id, title="Landing", description="Simple landing page HTML")
        db.add(task)
        await db.flush()
        wf = WorkflowRun(task_id=task.id, thread_id="thread-small-1")
        db.add(wf)
        await db.commit()

        init_state = {
            "project_id": str(proj.id),
            "project_code": proj.code,
            "task_id": str(task.id),
            "workflow_run_id": str(wf.id),
            "autonomy_mode": "A",
            "complexity": "SMALL",
            "goal": "Simple landing page HTML",
            "loop_count": 0,
            "max_loops": 3,
        }

    runtime = AgentRuntime(gateway=LLMGatewayClient(transport=httpx.MockTransport(llm_handler)))
    graph = build_sdlc_graph(
        runtime,
        factory,
        test_backend=FakeTestBackend(
            TestExecutionResult(TestStatus.UNVERIFIED, "No Python test suite was found.")
        ),
    )
    final_state = await graph.ainvoke(init_state, config={"configurable": {"thread_id": "thread-small-1"}})

    assert llm_calls == 3
    assert final_state["test_status"] == TestStatus.UNVERIFIED.value
    assert len(final_state["test_attempts"]) == 1
    assert final_state["quality_passed"] is False
    assert final_state["loop_count"] == 0
    assert final_state["escalated"] is True
    assert "UNVERIFIED" in final_state["final_report"]
    assert "__interrupt__" not in final_state
    assert (tmp_path / "workspace" / "fe-small" / "source" / "index.html").exists()


async def test_mode_c_requests_approval_at_each_workflow_boundary(db_env, monkeypatch):
    factory, tmp_path = db_env

    async def browser_qa_pass(*args, **kwargs):
        return {
            "status": TestStatus.PASS.value,
            "summary": "Browser QA passed at all required viewports.",
            "console_errors": [],
            "page_errors": [],
            "failed_network_requests": [],
            "layout_errors": [],
        }

    monkeypatch.setattr("app.workflow.graph.BrowserQARunner.run", browser_qa_pass)

    def llm_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][0]["content"].lower()
        user_prompt = body["messages"][-1]["content"].lower()
        if "check only for material ambiguity" in user_prompt:
            content = '{"clarification_questions": []}'
        elif "frontend" in prompt:
            content = "```html\n<!DOCTYPE html><html><body><h1>Demo</h1></body></html>\n```"
        else:
            content = "Short implementation specification"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_cost": 0.001},
            },
        )

    async with factory() as db:
        await ensure_default_agents(db)
        project = Project(
            code="mode-c",
            name="Mode C",
            workspace_path=str(tmp_path / "workspace" / "mode-c"),
        )
        db.add(project)
        await db.flush()
        task = Task(project_id=project.id, title="Small page", description="Create a small HTML page")
        db.add(task)
        await db.flush()
        workflow = WorkflowRun(task_id=task.id, thread_id="thread-mode-c")
        db.add(workflow)
        await db.commit()
        initial_state = {
            "project_id": str(project.id),
            "project_code": project.code,
            "task_id": str(task.id),
            "workflow_run_id": str(workflow.id),
            "autonomy_mode": "C",
            "complexity": "SMALL",
            "goal": "Create a small HTML page",
            "loop_count": 0,
            "max_loops": 3,
        }

    runtime = AgentRuntime(gateway=LLMGatewayClient(transport=httpx.MockTransport(llm_handler)))
    graph = build_sdlc_graph(
        runtime,
        factory,
        test_backend=FakeTestBackend(
            TestExecutionResult(TestStatus.PASS, "Python test suite passed.", "1 passed", 0)
        ),
    )
    config = {"configurable": {"thread_id": "thread-mode-c"}}

    ba_pause = await graph.ainvoke(initial_state, config=config)
    assert ba_pause["__interrupt__"][0].value["action_type"] == "BA_SRS_APPROVAL"

    dev_pause = await graph.ainvoke(Command(resume="APPROVED"), config=config)
    assert dev_pause["__interrupt__"][0].value["action_type"] == "DEV_CHANGE_APPROVAL"

    qa_pause = await graph.ainvoke(Command(resume="APPROVED"), config=config)
    assert qa_pause["__interrupt__"][0].value["action_type"] == "QA_RESULT_APPROVAL"

    final_state = await graph.ainvoke(Command(resume="APPROVED"), config=config)
    assert final_state["quality_passed"] is True
    assert final_state["git_delivery"]["status"] == "SKIPPED"
    assert final_state["escalated"] is False
    assert "COMPLETED" in final_state["final_report"]
