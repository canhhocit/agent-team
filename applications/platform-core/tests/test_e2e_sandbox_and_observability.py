import json
import os
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["FERNET_SECRET_KEY"] = Fernet.generate_key().decode("utf-8")

from app.core.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.tables import WorkflowRun  # noqa: E402
from app.services.agent_registry import ensure_default_agents  # noqa: E402
from app.services.agent_runtime import AgentRuntime  # noqa: E402
from app.services.execution_broker import ExecutionBroker, SandboxError  # noqa: E402
from app.services.llm_gateway import LLMGatewayClient  # noqa: E402
from app.workflow.graph import build_sdlc_graph  # noqa: E402


async def test_execution_broker_hardened_sandbox():
    captured_spec = {}
    deleted_containers = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/create":
            captured_spec.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"Id": "sbx-123"})
        if request.url.path == "/containers/sbx-123/start":
            return httpx.Response(204)
        if request.url.path == "/containers/sbx-123/wait":
            return httpx.Response(200, json={"StatusCode": 0})
        if request.url.path == "/containers/sbx-123/logs":
            return httpx.Response(200, text="[INFO] Tests run: 12, Failures: 0")
        if request.method == "DELETE" and request.url.path == "/containers/sbx-123":
            deleted_containers.append("sbx-123")
            return httpx.Response(204)
        return httpx.Response(404)

    broker = ExecutionBroker(transport=httpx.MockTransport(proxy_handler))
    res = await broker.run_preset("lib-mgmt", "maven_test")

    assert res.exit_code == 0
    assert "Tests run: 12" in res.logs
    assert deleted_containers == ["sbx-123"]
    assert captured_spec["NetworkDisabled"] is True
    assert captured_spec["HostConfig"]["CapDrop"] == ["ALL"]
    assert captured_spec["HostConfig"]["ReadonlyRootfs"] is True
    assert captured_spec["HostConfig"]["Memory"] == 2048 * 1024 * 1024

    with pytest.raises(SandboxError):
        await broker.run_preset("lib-mgmt", "rm_rf_root")


async def test_full_e2e_library_management_and_observability(tmp_path: Path):
    get_settings.cache_clear()
    settings = get_settings()
    settings.workspace_root = tmp_path / "workspace"

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'e2e.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    headers = {"X-Internal-Token": "test-internal-token"}

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_prompt = body["messages"][0]["content"]
        if "qa lead" in sys_prompt.lower():
            content = "PASS: 100% tests passed"
        elif "backend" in sys_prompt.lower():
            content = "```file path=app/main.py\nfrom fastapi import FastAPI\napp = FastAPI()\n```"
        elif "frontend" in sys_prompt.lower():
            content = "```file path=index.html\n<!doctype html><html><body>Library</body></html>\n```"
        else:
            content = "Generated artifact"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 25, "total_cost": 0.002},
            },
        )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Create Project via REST API
            p_res = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"code": "lib-e2e", "name": "Library Management System", "created_by": 7370342275},
            )
            assert p_res.status_code == 201
            project_id = p_res.json()["id"]

            # 2. Create Task via REST API
            t_res = await client.post(
                "/api/v1/tasks",
                headers=headers,
                json={
                    "project_code": "lib-e2e",
                    "title": "Library System MVP",
                    "description": "Spring Boot + React with JWT, ADMIN/USER RBAC",
                    "actor_id": "7370342275",
                },
            )
            assert t_res.status_code == 202
            task_id = t_res.json()["id"]

            # 3. Seed agents & WorkflowRun, then execute SDLC Graph end-to-end
            async with factory() as db:
                await ensure_default_agents(db)
                wf = WorkflowRun(task_id=uuid_from_str(task_id), thread_id="e2e-thread-1")
                db.add(wf)
                await db.commit()
                wf_id = str(wf.id)

            runtime = AgentRuntime(gateway=LLMGatewayClient(transport=httpx.MockTransport(llm_handler)))
            graph = build_sdlc_graph(runtime, factory)
            cfg = {"configurable": {"thread_id": "e2e-thread-1"}}

            interrupted = await graph.ainvoke(
                {
                    "project_id": project_id,
                    "project_code": "lib-e2e",
                    "task_id": task_id,
                    "workflow_run_id": wf_id,
                    "autonomy_mode": "B",
                    "complexity": "LARGE",
                    "goal": "Spring Boot + React with JWT, ADMIN/USER RBAC",
                    "loop_count": 0,
                    "max_loops": 3,
                },
                config=cfg,
            )
            assert "__interrupt__" in interrupted

            final_state = await graph.ainvoke(Command(resume="APPROVED"), config=cfg)
            assert final_state["quality_passed"] is True
            assert "COMPLETED" in final_state["final_report"]

            # 4. Verify Observability API (/logs & /metrics)
            logs_res = await client.get("/api/v1/logs", headers=headers, params={"project_code": "lib-e2e"})
            assert logs_res.status_code == 200
            actions = [r["action"] for r in logs_res.json()]
            assert "PROJECT_CREATED" in actions
            assert "TASK_CREATED" in actions

            metrics_res = await client.get("/api/v1/metrics", headers=headers)
            assert metrics_res.status_code == 200
            m = metrics_res.json()
            assert m["projects"] == 1
            assert m["tasks"] == 1
            assert m["agent_executions"] >= 11
            assert m["total_cost_usd"] > 0
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def uuid_from_str(val: str):
    import uuid
    return uuid.UUID(val)
