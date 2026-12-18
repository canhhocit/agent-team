import json
import subprocess
import uuid

import pytest
from app.core.config import get_settings
from app.models.tables import Task
from app.workflow.teams import (
    _validate_api_contract,
    generate_api_contract,
    run_dev_team,
    should_generate_api_contract,
)


class FakeDB:
    def __init__(self, task):
        self.task = task

    async def get(self, model, key):
        assert model is Task
        return self.task

    async def commit(self):
        return None


class ContractRuntime:
    def __init__(self):
        self.prompts = {}

    async def require_permission(self, *args, **kwargs):
        return None

    async def run_agent(self, db, *, agent_code, prompt, **kwargs):
        self.prompts[agent_code] = prompt
        if agent_code == "ba_system":
            content = json.dumps(
                {
                    "endpoints": [
                        {
                            "method": "POST",
                            "path": "/api/items",
                            "request_schema": {"name": "string"},
                            "response_schema": {"id": "integer"},
                            "error_codes": [400, 409],
                            "auth_required": True,
                        }
                    ]
                }
            )
        elif agent_code == "dev_backend":
            content = "```file path=backend.py\nVALUE = 1\n```"
        elif agent_code == "dev_frontend":
            content = "```file path=frontend.js\nconst value = 1;\n```"
        else:
            content = "Architecture: FastAPI backend and plain JS frontend."
        return {"content": content}


def _git(source, *args):
    subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)


def _state():
    return {
        "project_id": str(uuid.uuid4()),
        "task_id": str(uuid.uuid4()),
        "workflow_run_id": str(uuid.uuid4()),
        "project_code": "contract-demo",
        "complexity": "MEDIUM",
        "goal": "Add a backend API endpoint and a frontend UI that calls it.",
        "srs_document": "Create a POST /api/items endpoint and a JavaScript form.",
        "srs_summary": "POST /api/items with a name field and a form.",
        "planned_files": ["app/api.py", "frontend.js"],
        "qa_feedback": "",
    }


@pytest.mark.parametrize("method", ["TRACE", "CONNECT", "OPTIONS_EXTRA"])
def test_api_contract_rejects_unknown_http_methods(method):
    with pytest.raises(ValueError, match="endpoint fields"):
        _validate_api_contract(
            {
                "endpoints": [
                    {
                        "method": method,
                        "path": "/api/items",
                        "request_schema": {},
                        "response_schema": {},
                        "error_codes": [],
                        "auth_required": False,
                    }
                ]
            }
        )


@pytest.mark.parametrize("path", ["//api/items", "/api/items with space", "/api/items\r\nbad"])
def test_api_contract_rejects_invalid_paths(path):
    with pytest.raises(ValueError, match="endpoint fields"):
        _validate_api_contract(
            {
                "endpoints": [
                    {
                        "method": "GET",
                        "path": path,
                        "request_schema": {},
                        "response_schema": {},
                        "error_codes": [],
                        "auth_required": False,
                    }
                ]
            }
        )


@pytest.mark.asyncio
async def test_contract_generated_only_for_cross_layer_work(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "workspace_root", tmp_path / "workspace")
    state = _state()
    runtime = ContractRuntime()

    assert should_generate_api_contract(state)
    contract = await generate_api_contract(state, runtime, FakeDB(None))
    assert contract["endpoints"][0]["path"] == "/api/items"
    assert contract["endpoints"][0]["auth_required"] is True

    backend_only = {
        **state,
        "goal": "Update backend API validation.",
        "srs_document": "Add validation to the backend endpoint.",
        "planned_files": ["app/api.py"],
    }
    assert not should_generate_api_contract(backend_only)
    assert await generate_api_contract(backend_only, runtime, FakeDB(None)) is None


@pytest.mark.asyncio
async def test_backend_and_frontend_receive_identical_contract(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "workspace_root", tmp_path / "workspace")
    source = settings.workspace_root / "contract-demo" / "source"
    source.mkdir(parents=True)
    _git(source, "init", "-b", "main")
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "API contract test")
    (source / "README.md").write_text("base\n", encoding="utf-8")
    _git(source, "add", "README.md")
    _git(source, "commit", "-m", "chore: base")

    state = _state()
    runtime = ContractRuntime()
    task = type("FakeTask", (), {"base_commit_sha": None})()
    db = FakeDB(task)
    contract = await generate_api_contract(state, runtime, db)
    state["api_contract"] = contract

    result = await run_dev_team(state, runtime, db)
    serialized = json.dumps(contract, ensure_ascii=False, separators=(",", ":"))

    assert serialized in runtime.prompts["dev_backend"]
    assert serialized in runtime.prompts["dev_frontend"]
    assert result["changed_files"] == ["backend.py", "frontend.js"]
