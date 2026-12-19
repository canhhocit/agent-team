from types import SimpleNamespace
from typing import ClassVar

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.services import external_docs
from app.workflow import graph as graph_module
from app.workflow import teams
from app.workflow.graph import build_sdlc_graph
from app.workflow.teams import _parse_clarification_json


class FakeDatabase:
    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def commit(self):
        return None

    async def get(self, model, item_id):
        if model.__name__ == "Project":
            return SimpleNamespace(git_repo_url=None)
        return None


class FakeMCPClient:
    calls: ClassVar[list] = []

    def __init__(self, config, **kwargs):
        self.config = config

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def list_tools(self):
        return [
            {
                "name": "read_document",
                "description": "Read Google document contents",
                "annotations": {"readOnlyHint": True},
                "inputSchema": {"properties": {"document_id": {"type": "string"}}},
            },
            {
                "name": "get_spreadsheet",
                "description": "Get Google spreadsheet data",
                "annotations": {"readOnlyHint": True},
                "inputSchema": {
                    "properties": {
                        "spreadsheet_id": {"type": "string"},
                        "range": {"type": "string"},
                    }
                },
            },
        ]

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": f"{name}:{arguments}"}]}


async def test_google_docs_and_sheets_are_read_through_enabled_ba_mcp(monkeypatch):
    FakeMCPClient.calls = []
    monkeypatch.setattr(external_docs, "MCPClient", FakeMCPClient)
    docs = SimpleNamespace(
        kind="mcp",
        slug="google-docs",
        name="Google Docs MCP",
        description="Read Google documents",
        source_url="https://example.test/docs",
        config_json={
            "transport": "stdio",
            "command": "fake",
            "args": [],
            "env_keys": [],
        },
        trust_level="read_only",
    )
    sheets = SimpleNamespace(
        kind="mcp",
        slug="google-sheets",
        name="Google Sheets MCP",
        description="Read Google spreadsheets",
        source_url="https://example.test/sheets",
        config_json={
            "transport": "stdio",
            "command": "fake",
            "args": [],
            "env_keys": [],
        },
        trust_level="read_only",
    )

    class CapabilityResolver:
        async def list_effective(self, db, **kwargs):
            return [(docs, True, ["ba"]), (sheets, True, ["ba"])]

    runtime = SimpleNamespace(capabilities=CapabilityResolver())
    context = await external_docs.load_external_docs_context(
        object(),
        runtime,
        project_id="project-id",
        prompt=(
            "Read https://docs.google.com/document/d/doc_123/edit and "
            "https://docs.google.com/spreadsheets/d/sheet_456/edit"
        ),
    )

    assert "read_document" in context
    assert "doc_123" in context
    assert "get_spreadsheet" in context
    assert "sheet_456" in context
    assert ("read_document", {"document_id": "doc_123"}) in FakeMCPClient.calls
    assert (
        "get_spreadsheet",
        {"spreadsheet_id": "sheet_456", "range": "A1:Z100"},
    ) in FakeMCPClient.calls


async def test_google_doc_without_enabled_mcp_is_reported_not_invented():
    class CapabilityResolver:
        async def list_effective(self, db, **kwargs):
            return []

    context = await external_docs.load_external_docs_context(
        object(),
        SimpleNamespace(capabilities=CapabilityResolver()),
        project_id="project-id",
        prompt="See https://docs.google.com/document/d/doc_123/edit",
    )
    assert "not read" in context
    assert "no enabled Google Docs/Sheets MCP capability" in context


def test_read_tool_fallback_allows_unannotated_read_names_but_rejects_writes():
    assert external_docs._select_read_tool(
        [{"name": "get_document"}],
        "document",
    ) == {"name": "get_document"}
    assert external_docs._select_read_tool(
        [{"name": "read_spreadsheet"}],
        "spreadsheet",
    ) == {"name": "read_spreadsheet"}
    for action in ("write", "update", "create", "delete", "append", "clear", "batch_update"):
        assert external_docs._select_read_tool(
            [{"name": f"{action}_document"}],
            "document",
        ) is None
    assert external_docs._select_read_tool(
        [
            {
                "name": "get_document",
                "annotations": {"readOnlyHint": False},
            }
        ],
        "document",
    ) is None


def test_clarification_json_can_be_extracted_from_explanatory_text():
    content = (
        "Here is the requested analysis:\n"
        "```json\n"
        '{"clarification_questions":["Which authentication provider?"]}\n'
        "```\n"
        "The question identifies a missing decision."
    )
    assert _parse_clarification_json(content) == {
        "clarification_questions": ["Which authentication provider?"]
    }
    assert _parse_clarification_json("not JSON at all") == {}


async def test_concrete_request_prompt_defaults_to_no_clarification(monkeypatch):
    captured = {}

    class FakeRuntime:
        async def run_agent(self, db, **kwargs):
            captured.update(kwargs)
            return {
                "content": (
                    '{"needs_clarification":false,"clarification_questions":[]}'
                )
            }

    def repo_context(*_args):
        return "FastAPI app; GET /items"

    async def external_context(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(teams, "build_repo_context", repo_context)
    monkeypatch.setattr(teams, "load_external_docs_context", external_context)
    monkeypatch.setattr(teams, "ensure_project_workspace", lambda _code: "/tmp/project")

    state = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "task_id": "00000000-0000-0000-0000-000000000002",
        "workflow_run_id": "00000000-0000-0000-0000-000000000003",
        "project_code": "eval-project",
        "goal": "Add POST /items with Pydantic validation.",
        "clarification_history": [],
    }

    result = await teams.analyze_ba_clarifications(
        state, FakeRuntime(), object()
    )

    assert result["clarification_questions"] == []
    assert "Default to needs_clarification=false" in captured["prompt"]
    assert "Make a statistics page look nice" in captured["prompt"]


async def test_ambiguous_request_prompt_can_trigger_clarification(monkeypatch):
    class FakeRuntime:
        async def run_agent(self, db, **kwargs):
            return {
                "content": (
                    '{"needs_clarification":true,'
                    '"clarification_questions":["Which statistics should be displayed?"]}'
                )
            }

    monkeypatch.setattr(
        teams, "build_repo_context", lambda *_args: "Plain HTML task board"
    )

    async def external_context(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(teams, "load_external_docs_context", external_context)
    monkeypatch.setattr(teams, "ensure_project_workspace", lambda _code: "/tmp/project")

    state = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "task_id": "00000000-0000-0000-0000-000000000002",
        "workflow_run_id": "00000000-0000-0000-0000-000000000003",
        "project_code": "eval-project",
        "goal": "Làm trang thống kê cho đẹp.",
        "clarification_history": [],
    }

    result = await teams.analyze_ba_clarifications(
        state, FakeRuntime(), object()
    )

    assert result["clarification_questions"] == [
        "Which statistics should be displayed?"
    ]


@pytest.mark.parametrize(
    ("mode", "expected_pause"),
    [("A", None), ("B", "BA_SRS_APPROVAL")],
)
async def test_clarification_answer_resumes_to_srs_and_respects_autonomy(
    monkeypatch,
    mode,
    expected_pause,
):
    analysis_calls = 0

    async def analyze(state, runtime, db):
        nonlocal analysis_calls
        analysis_calls += 1
        return {
            "external_docs_context": "Google Docs content",
            "clarification_questions": [
                "Should account access require email verification?"
            ] if state.get("clarification_round", 0) == 0 else [],
        }

    async def finalize(state, runtime, db):
        assert state["clarification_answers"] == "Require email verification."
        assert state["external_docs_context"] == "Google Docs content"
        return {
            "srs_summary": "SRS summary",
            "srs_path": "SRS.md",
            "srs_document": "# SRS\n",
            "feature_list": [
                {"name": "Login", "acceptance_criteria": ["Valid email required"]}
            ],
        }

    async def dev(state, runtime, db, **kwargs):
        return {"dev_changes": "Implemented"}

    async def qa(state, backend, runtime, db):
        return {
            "test_status": "PASS",
            "test_report": "1 passed",
            "quality_passed": True,
            "test_attempt": {"status": "PASS", "summary": "1 passed", "logs": ""},
        }

    monkeypatch.setattr(graph_module, "analyze_ba_clarifications", analyze)
    monkeypatch.setattr(graph_module, "run_ba_team", finalize)
    monkeypatch.setattr(graph_module, "run_dev_team", dev)
    monkeypatch.setattr(graph_module, "run_test_team", qa)

    graph = build_sdlc_graph(
        runtime=object(),
        db_factory=FakeDatabase(),
        checkpointer=MemorySaver(),
        test_backend=object(),
    )
    config = {"configurable": {"thread_id": f"clarify-{mode}"}}
    initial = {
        "task_id": "task-1",
        "project_id": "00000000-0000-0000-0000-000000000001",
        "project_code": "project",
        "workflow_run_id": "workflow-1",
        "autonomy_mode": mode,
        "complexity": "SMALL",
        "goal": "Implement account login",
        "clarification_round": 0,
        "max_clarification_rounds": 2,
    }

    clarification = await graph.ainvoke(initial, config=config)
    assert (
        clarification["__interrupt__"][0].value["action_type"]
        == "BA_CLARIFICATION_REQUIRED"
    )
    assert clarification["__interrupt__"][0].value["clarification_questions"] == [
        "Should account access require email verification?"
    ]

    resumed = await graph.ainvoke(
        Command(resume={"answers": "Require email verification."}),
        config=config,
    )
    if expected_pause:
        assert resumed["__interrupt__"][0].value["action_type"] == expected_pause
        resumed = await graph.ainvoke(Command(resume="APPROVED"), config=config)
    assert resumed["srs_document"] == "# SRS\n"
    assert resumed["feature_list"][0]["name"] == "Login"
    assert resumed["clarification_round"] == 1
    assert analysis_calls == 2
    assert resumed["quality_passed"] is True
    assert "__interrupt__" not in resumed


async def test_clarification_supports_two_answer_rounds(monkeypatch):
    async def analyze(state, runtime, db):
        round_number = state.get("clarification_round", 0)
        questions = {
            0: ["Should login use email verification?"],
            1: ["Should sessions expire after inactivity?"],
        }
        return {
            "clarification_questions": questions.get(round_number, []),
            "external_docs_context": "",
        }

    async def finalize(state, runtime, db):
        return {
            "srs_summary": "SRS",
            "srs_path": "SRS.md",
            "srs_document": "# SRS",
            "feature_list": [],
        }

    async def dev(state, runtime, db, **kwargs):
        return {"dev_changes": "Implemented"}

    async def qa(state, backend, runtime, db):
        return {
            "test_status": "PASS",
            "test_report": "passed",
            "quality_passed": True,
            "test_attempt": {"status": "PASS", "summary": "passed", "logs": ""},
        }

    monkeypatch.setattr(graph_module, "analyze_ba_clarifications", analyze)
    monkeypatch.setattr(graph_module, "run_ba_team", finalize)
    monkeypatch.setattr(graph_module, "run_dev_team", dev)
    monkeypatch.setattr(graph_module, "run_test_team", qa)
    graph = build_sdlc_graph(
        runtime=object(),
        db_factory=FakeDatabase(),
        checkpointer=MemorySaver(),
        test_backend=object(),
    )
    config = {"configurable": {"thread_id": "two-clarification-rounds"}}
    state = {
        "task_id": "task-2",
        "project_id": "00000000-0000-0000-0000-000000000002",
        "project_code": "project",
        "workflow_run_id": "workflow-2",
        "autonomy_mode": "A",
        "complexity": "SMALL",
        "goal": "Implement account login",
        "clarification_round": 0,
        "max_clarification_rounds": 2,
    }

    first = await graph.ainvoke(state, config=config)
    assert first["__interrupt__"][0].value["clarification_round"] == 1
    second = await graph.ainvoke(
        Command(resume={"answers": "Require verified email."}),
        config=config,
    )
    assert second["__interrupt__"][0].value["clarification_round"] == 2
    final = await graph.ainvoke(
        Command(resume={"answers": "Expire after 30 minutes."}),
        config=config,
    )
    assert final["clarification_round"] == 2
    assert final["clarification_history"][-1]["answers"] == "Expire after 30 minutes."
    assert final["srs_document"] == "# SRS"
