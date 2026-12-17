from typing import Any
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.agent_runtime import AgentRuntime
from app.workflow.state import SDLCState
from app.workflow.teams import run_ba_team, run_dev_team, run_test_team


def build_sdlc_graph(
    runtime: AgentRuntime,
    db_factory: Any,
    checkpointer: Any | None = None,
):
    """Build the configurable LangGraph SDLC workflow with HITL approval and loop guard."""

    async def ba_analysis_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_ba_team(state, runtime, db)
            await db.commit()
            return res

    async def ba_approval_node(state: SDLCState) -> dict:
        if str(state.get("autonomy_mode", "A")).upper() in {"B", "C"}:
            return {"approval_decision": "APPROVED"}
        decision = interrupt(
            {
                "action_type": "BA_SRS_APPROVAL",
                "task_id": state["task_id"],
                "srs_path": state.get("srs_path", ""),
                "srs_summary": state.get("srs_summary", "")[:500],
            }
        )
        return {"approval_decision": str(decision)}

    def route_after_approval(state: SDLCState) -> str:
        if str(state.get("approval_decision", "")).upper() == "APPROVED":
            return "dev_implementation"
        return "ba_analysis"

    async def dev_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_dev_team(state, runtime, db)
            await db.commit()
            return res

    async def test_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_test_team(state, runtime, db)
            await db.commit()
            loop_count = int(state.get("loop_count", 0))
            if not res["quality_passed"]:
                loop_count += 1
            res["loop_count"] = loop_count
            return res

    def route_quality_gate(state: SDLCState) -> str:
        if state.get("quality_passed"):
            return "final_report"
        if int(state.get("loop_count", 0)) >= int(state.get("max_loops", 3)):
            return "escalate_human"
        return "dev_implementation"

    async def escalate_node(state: SDLCState) -> dict:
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
                f"QA: {state.get('test_report', 'PASS')[:400]}"
            ),
        }

    graph = StateGraph(SDLCState)
    graph.add_node("ba_analysis", ba_analysis_node)
    graph.add_node("ba_approval_gate", ba_approval_node)
    graph.add_node("dev_implementation", dev_node)
    graph.add_node("test_execution", test_node)
    graph.add_node("escalate_human", escalate_node)
    graph.add_node("final_report", final_report_node)

    graph.add_edge(START, "ba_analysis")
    graph.add_edge("ba_analysis", "ba_approval_gate")
    graph.add_conditional_edges(
        "ba_approval_gate",
        route_after_approval,
        {"dev_implementation": "dev_implementation", "ba_analysis": "ba_analysis"},
    )
    graph.add_edge("dev_implementation", "test_execution")
    graph.add_conditional_edges(
        "test_execution",
        route_quality_gate,
        {
            "final_report": "final_report",
            "escalate_human": "escalate_human",
            "dev_implementation": "dev_implementation",
        },
    )
    graph.add_edge("escalate_human", END)
    graph.add_edge("final_report", END)

    return graph.compile(checkpointer=checkpointer or MemorySaver())
