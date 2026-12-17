from typing import Any
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.agent_runtime import AgentRuntime
from app.services.execution_broker import ExecutionBroker, TestExecutionBackend, TestStatus
from app.workflow.state import SDLCState
from app.workflow.teams import run_ba_team, run_dev_team, run_test_team


def build_sdlc_graph(
    runtime: AgentRuntime,
    db_factory: Any,
    checkpointer: Any | None = None,
    test_backend: TestExecutionBackend | None = None,
):
    """Build the configurable LangGraph SDLC workflow with HITL approval and loop guard."""
    execution_backend = test_backend or ExecutionBroker()

    async def request_approval(
        state: SDLCState,
        *,
        action_type: str,
        requested_by_agent: str,
        modes: set[str],
        details: dict[str, Any],
    ) -> dict:
        mode = str(state.get("autonomy_mode", "A")).upper()
        if mode not in {"A", "B", "C"}:
            raise ValueError(f"Unsupported autonomy mode: {mode}")

        if mode not in modes:
            return {"approval_action": action_type, "approval_decision": "APPROVED"}

        decision = interrupt(
            {
                "action_type": action_type,
                "requested_by_agent": requested_by_agent,
                "task_id": state["task_id"],
                **details,
            }
        )
        return {
            "approval_action": action_type,
            "approval_decision": str(decision).strip().upper(),
        }

    async def ba_analysis_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_ba_team(state, runtime, db)
            await db.commit()
            return res

    async def ba_approval_node(state: SDLCState) -> dict:
        return await request_approval(
            state,
            action_type="BA_SRS_APPROVAL",
            requested_by_agent="ba_lead",
            modes={"B", "C"},
            details={
                "srs_path": state.get("srs_path", ""),
                "srs_summary": state.get("srs_summary", "")[:500],
            },
        )

    def route_after_approval(state: SDLCState) -> str:
        if str(state.get("approval_decision", "")).upper() == "APPROVED":
            return "dev_implementation"
        return "escalate_human"

    async def dev_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_dev_team(state, runtime, db)
            await db.commit()
            return res

    async def dev_approval_node(state: SDLCState) -> dict:
        return await request_approval(
            state,
            action_type="DEV_CHANGE_APPROVAL",
            requested_by_agent="dev_lead",
            modes={"C"},
            details={
                "git_branch": state.get("git_branch", ""),
                "dev_summary": state.get("dev_changes", "")[:700],
            },
        )

    def route_after_dev_approval(state: SDLCState) -> str:
        if str(state.get("approval_decision", "")).upper() == "APPROVED":
            return "test_execution"
        return "escalate_human"

    async def test_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_test_team(state, execution_backend, runtime, db)
            await db.commit()
        loop_count = int(state.get("loop_count", 0))
        if res["test_status"] == TestStatus.FAIL.value:
            loop_count += 1
        attempts = list(state.get("test_attempts", []))
        attempts.append(res.pop("test_attempt"))
        res["loop_count"] = loop_count
        res["test_attempts"] = attempts
        return res

    async def test_approval_node(state: SDLCState) -> dict:
        return await request_approval(
            state,
            action_type="QA_RESULT_APPROVAL",
            requested_by_agent="test_automation",
            modes={"C"},
            details={
                "git_branch": state.get("git_branch", ""),
                "test_status": state.get("test_status", TestStatus.UNVERIFIED.value),
                "quality_passed": bool(state.get("quality_passed", False)),
                "test_report": state.get("test_report", "")[:700],
                "bugs": state.get("bugs", [])[:5],
            },
        )

    def route_after_test_approval(state: SDLCState) -> str:
        if str(state.get("approval_decision", "")).upper() != "APPROVED":
            return "escalate_human"
        test_status = state.get("test_status", TestStatus.UNVERIFIED.value)
        if test_status != TestStatus.FAIL.value:
            if test_status == TestStatus.PASS.value:
                return "final_report"
            return "escalate_human"
        if int(state.get("loop_count", 0)) >= int(state.get("max_loops", 3)):
            return "escalate_human"
        return "dev_implementation"

    async def escalate_node(state: SDLCState) -> dict:
        if str(state.get("approval_decision", "")).upper() == "REJECTED":
            return {
                "escalated": True,
                "final_report": (
                    f"Task {state['task_id']} stopped because approval "
                    f"{state.get('approval_action', 'UNKNOWN')} was rejected."
                ),
            }
        test_status = state.get("test_status")
        if test_status in {TestStatus.UNVERIFIED.value, TestStatus.ERROR.value}:
            return {
                "escalated": True,
                "final_report": (
                    f"Task {state['task_id']} was not marked as passed: "
                    f"QA {test_status}. {state.get('test_report', '')[:800]}"
                ),
            }
        return {
            "escalated": True,
            "final_report": (
                f"Task {state['task_id']} escalated after {state.get('loop_count', 0)} "
                f"DEV-TEST loops. Remaining bugs: {state.get('bugs', [])}"
            ),
        }

    async def final_report_node(state: SDLCState) -> dict:
        return {
            "escalated": False,
            "final_report": (
                f"Task {state['task_id']} COMPLETED on branch {state.get('git_branch', 'N/A')}.\n"
                f"SRS: {state.get('srs_path', 'N/A')}\n"
                f"QA ({state.get('test_status', 'UNVERIFIED')}, {len(state.get('test_attempts', []))} attempt(s)): "
                f"{state.get('test_report', '')[:400]}"
            ),
        }

    graph = StateGraph(SDLCState)
    graph.add_node("ba_analysis", ba_analysis_node)
    graph.add_node("ba_approval_gate", ba_approval_node)
    graph.add_node("dev_implementation", dev_node)
    graph.add_node("dev_approval_gate", dev_approval_node)
    graph.add_node("test_execution", test_node)
    graph.add_node("test_approval_gate", test_approval_node)
    graph.add_node("escalate_human", escalate_node)
    graph.add_node("final_report", final_report_node)

    graph.add_edge(START, "ba_analysis")
    graph.add_edge("ba_analysis", "ba_approval_gate")
    graph.add_conditional_edges(
        "ba_approval_gate",
        route_after_approval,
        {
            "dev_implementation": "dev_implementation",
            "escalate_human": "escalate_human",
        },
    )
    graph.add_edge("dev_implementation", "dev_approval_gate")
    graph.add_conditional_edges(
        "dev_approval_gate",
        route_after_dev_approval,
        {"test_execution": "test_execution", "escalate_human": "escalate_human"},
    )
    graph.add_edge("test_execution", "test_approval_gate")
    graph.add_conditional_edges(
        "test_approval_gate",
        route_after_test_approval,
        {
            "final_report": "final_report",
            "escalate_human": "escalate_human",
            "dev_implementation": "dev_implementation",
        },
    )
    graph.add_edge("escalate_human", END)
    graph.add_edge("final_report", END)

    return graph.compile(checkpointer=checkpointer or MemorySaver())
