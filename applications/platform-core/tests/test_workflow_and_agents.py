import os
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
from app.models.tables import AgentDefinition, LlmUsageLog, Project, Task, WorkflowRun  # noqa: E402
from app.services.agent_registry import ensure_default_agents  # noqa: E402
from app.services.agent_runtime import AgentRuntime, PermissionDeniedError, check_permission  # noqa: E402
from app.services.git_manager import GitPolicyError, GitWorkspaceManager  # noqa: E402
from app.services.llm_gateway import BudgetExceededError, LLMGatewayClient  # noqa: E402
from app.workflow.graph import build_sdlc_graph  # noqa: E402
from app.workflow.teams import _extract_file_blocks, run_dev_team  # noqa: E402


@pytest.fixture
async def db_env(tmp_path: Path):
    get_settings.cache_clear()
    settings = get_settings()
    settings.workspace_root = tmp_path / "workspace"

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
    qa_attempts = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal qa_attempts
        import json
        body = json.loads(request.content.decode("utf-8"))
        sys_prompt = body["messages"][0]["content"]
        if "QA Lead" in sys_prompt:
            qa_attempts += 1
            content = "FAIL: missing null check" if qa_attempts == 1 else "PASS: all tests green"
        elif "backend" in sys_prompt.lower():
            content = "```file path=app/main.py\nfrom fastapi import FastAPI\napp = FastAPI()\n```"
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
            "goal": "Build JWT login",
            "loop_count": 0,
            "max_loops": 3,
        }

    runtime = AgentRuntime(gateway=LLMGatewayClient(transport=httpx.MockTransport(llm_handler)))
    graph = build_sdlc_graph(runtime, factory)
    cfg = {"configurable": {"thread_id": "thread-lib-1"}}

    # 1. Runs BA Team and pauses at HITL interrupt
    interrupted = await graph.ainvoke(init_state, config=cfg)
    assert "__interrupt__" in interrupted
    assert Path(interrupted["srs_path"]).exists()

    # 2. Resume with APPROVED -> DEV -> TEST (FAIL, loop=1) -> DEV -> TEST (PASS) -> Final Report
    final_state = await graph.ainvoke(Command(resume="APPROVED"), config=cfg)
    assert final_state["quality_passed"] is True
    assert final_state["loop_count"] == 1
    assert final_state["escalated"] is False
    assert "COMPLETED" in final_state["final_report"]
    assert final_state["git_branch"].startswith("feat/task-")
    assert (tmp_path / "workspace" / "lib" / "source" / "app" / "main.py").exists()
    assert (tmp_path / "workspace" / "lib" / "source" / "index.html").exists()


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
        if "qa lead" in sys_prompt.lower():
            content = "PASS: clean HTML"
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
    graph = build_sdlc_graph(runtime, factory)
    final_state = await graph.ainvoke(init_state, config={"configurable": {"thread_id": "thread-small-1"}})

    assert llm_calls == 3
    assert final_state["quality_passed"] is True
    assert "__interrupt__" not in final_state
    assert (tmp_path / "workspace" / "fe-small" / "source" / "index.html").exists()


async def test_mode_c_requests_approval_at_each_workflow_boundary(db_env):
    factory, tmp_path = db_env

    def llm_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][0]["content"].lower()
        if "qa lead" in prompt:
            content = "PASS: clean HTML"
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
    graph = build_sdlc_graph(runtime, factory)
    config = {"configurable": {"thread_id": "thread-mode-c"}}

    ba_pause = await graph.ainvoke(initial_state, config=config)
    assert ba_pause["__interrupt__"][0].value["action_type"] == "BA_SRS_APPROVAL"

    dev_pause = await graph.ainvoke(Command(resume="APPROVED"), config=config)
    assert dev_pause["__interrupt__"][0].value["action_type"] == "DEV_CHANGE_APPROVAL"

    qa_pause = await graph.ainvoke(Command(resume="APPROVED"), config=config)
    assert qa_pause["__interrupt__"][0].value["action_type"] == "QA_RESULT_APPROVAL"

    final_state = await graph.ainvoke(Command(resume="APPROVED"), config=config)
    assert final_state["quality_passed"] is True
    assert final_state["escalated"] is False
    assert "COMPLETED" in final_state["final_report"]
