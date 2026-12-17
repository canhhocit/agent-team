from types import SimpleNamespace
from typing import ClassVar

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.services import external_docs
from app.workflow import graph as graph_module
from app.workflow.graph import build_sdlc_graph


class FakeDatabase:
    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def commit(self):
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


@pytest.mark.parametrize(
    ("mode", "expected_pause"),
    [("A", None), ("B", "BA_SRS_APPROVAL")],
)
async def test_clarification_answer_resumes_to_srs_and_respects_autonomy(
    monkeypatch,
    mode,
    expected_pause,
):
    async def analyze(state, runtime, db):
        return {
            "external_docs_context": "Google Docs content",
            "clarification_questions": [
                "Should account access require email verification?"
            ],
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
        "project_id": "project-1",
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
    assert resumed["quality_passed"] is True
    assert "__interrupt__" not in resumed
