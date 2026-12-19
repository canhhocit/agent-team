import asyncio
import hashlib
import re
import uuid
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.core.config import get_settings
from app.models.enums import PermissionTier
from app.models.tables import Project
from app.services.agent_runtime import AgentRuntime
from app.services.audit import record_audit_log
from app.services.browser_qa_runner import BrowserQARunner
from app.services.execution_broker import (
    PROJECT_CODE_PATTERN,
    ExecutionBroker,
    TestExecutionBackend,
    TestStatus,
)
from app.services.git_manager import (
    GitPolicyError,
    GitWorkspaceManager,
    normalize_github_repository_url,
)
from app.services.local_qa_runner import LocalSubprocessQARunner
from app.workflow.state import SDLCState
from app.workflow.teams import (
    analyze_ba_clarifications,
    generate_api_contract,
    run_ba_team,
    run_dev_team,
    run_test_team,
    should_generate_api_contract,
)

QA_FEEDBACK_LIMIT = 1800
FRONTEND_SUFFIXES = {".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"}


def _requires_browser_qa(state: SDLCState) -> bool:
    if any(
        re.search(r"(?:^|/)(?:web-ui|static|templates)(?:/|$)", path.replace("\\", "/"))
        or any(path.casefold().endswith(suffix) for suffix in FRONTEND_SUFFIXES)
        for path in state.get("changed_files", [])
    ):
        return True
    acceptance = " ".join(
        [
            str(state.get("goal", "")),
            str(state.get("srs_document", "")),
            str(state.get("feature_list", "")),
        ]
    ).casefold()
    return any(
        term in acceptance
        for term in ("browser", "e2e", "frontend", "front-end", "web ui", "responsive", "visual check")
    )


def _summarize_qa_failure(summary: str, logs: str) -> str:
    failed_tests = [
        name[:160]
        for name in dict.fromkeys(re.findall(r"(?m)^(?:FAILED|ERROR)\s+([^\s]+)", logs))
    ][:5]
    header_parts = []
    if failed_tests:
        header_parts.append(f"Failed tests: {', '.join(failed_tests)}")
    if summary.strip():
        header_parts.append(f"QA: {summary.strip()[:400]}")
    header = "\n".join(header_parts) or "QA reported a failure."
    if not logs.strip():
        return header[:QA_FEEDBACK_LIMIT]
    label = "\nFailure details:\n"
    available = QA_FEEDBACK_LIMIT - len(header) - len(label)
    if available <= 0:
        return header[:QA_FEEDBACK_LIMIT]
    return f"{header}{label}{logs.strip()[-available:]}"


def _qa_error_hash(feedback: str) -> str:
    normalized = re.sub(r"\bin\s+\d+(?:\.\d+)?s\b", "", feedback, flags=re.IGNORECASE)
    normalized = re.sub(
        r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
        r"(?:Z|[+-]\d{2}:?\d{2})?\b",
        "",
        normalized,
    )
    normalized = re.sub(
        r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z| UTC)?\b",
        "",
        normalized,
        flags=re.IGNORECASE,
    )
    normalized = re.sub(r"0x[0-9a-f]+", "<address>", normalized, flags=re.IGNORECASE)

    test_list = re.search(r"(?m)^Failed tests:\s*(.+)$", normalized)
    failed_tests = (
        [name.strip() for name in test_list.group(1).split(",") if name.strip()]
        if test_list
        else re.findall(r"(?m)^(?:FAILED|ERROR)\s+([^\s]+)", normalized)
    )
    error_types = re.findall(
        r"(?im)^\s*(?:E\s+)?([A-Za-z_]\w*(?:Error|Exception))(?::[^\n]*)?",
        normalized,
    )
    stable_parts = [
        f"tests:{','.join(dict.fromkeys(failed_tests))}",
        f"errors:{','.join(dict.fromkeys(error_types))}",
    ]
    if failed_tests or error_types:
        signature = "|".join(part for part in stable_parts if not part.endswith(":"))
    else:
        signature = " ".join(normalized.split())
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()


def build_sdlc_graph(
    runtime: AgentRuntime,
    db_factory: Any,
    checkpointer: Any | None = None,
    test_backend: TestExecutionBackend | None = None,
):
    """Build the configurable LangGraph SDLC workflow with HITL approval and loop guard."""
    if test_backend is not None:
        execution_backend = test_backend
    else:
        settings = get_settings()
        execution_backend = (
            LocalSubprocessQARunner(settings)
            if settings.sandbox_mode == "local"
            else ExecutionBroker(settings=settings)
        )
    browser_runner = BrowserQARunner()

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
            res = await analyze_ba_clarifications(state, runtime, db)
            await db.commit()
            return res

    async def ba_clarification_node(state: SDLCState) -> dict:
        clarification_round = int(state.get("clarification_round", 0))
        max_rounds = int(state.get("max_clarification_rounds", 2))
        answer = interrupt(
            {
                "action_type": "BA_CLARIFICATION_REQUIRED",
                "requested_by_agent": "ba_requirement",
                "task_id": state["task_id"],
                "clarification_round": clarification_round + 1,
                "clarification_questions": state.get("clarification_questions", [])[:5],
            }
        )
        if isinstance(answer, dict):
            answer = answer.get("answers", "")
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("BA clarification response must contain non-empty answers.")
        return {
            "clarification_round": min(clarification_round + 1, max_rounds),
            "clarification_answers": answer.strip()[:4000],
            "clarification_history": [
                *state.get("clarification_history", []),
                {
                    "round": clarification_round + 1,
                    "questions": state.get("clarification_questions", [])[:5],
                    "answers": answer.strip()[:4000],
                },
            ],
            "clarification_questions": [],
        }

    async def ba_finalize_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_ba_team(state, runtime, db)
            await db.commit()
            return res

    async def api_contract_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            contract = await generate_api_contract(state, runtime, db)
            await db.commit()
        return {"api_contract": contract} if contract else {}

    async def plan_completed_node(state: SDLCState) -> dict:
        return {
            "plan_only_completed": True,
            "final_report": (
                f"Task {state['task_id']} PLAN_COMPLETED. "
                f"SRS prepared; no source files were changed. "
                f"Planned files: {', '.join(state.get('planned_files', [])) or 'not specified'}."
            ),
        }
    def route_after_ba_finalize(state: SDLCState) -> str:
        if state.get("plan_only", False):
            return "plan_completed"
        return (
            "api_contract"
            if should_generate_api_contract(state)
            else "ba_approval_gate"
        )

    def route_after_ba_analysis(state: SDLCState) -> str:
        questions = state.get("clarification_questions", [])
        clarification_round = int(state.get("clarification_round", 0))
        max_rounds = int(state.get("max_clarification_rounds", 2))
        if questions and clarification_round < max_rounds:
            return "ba_clarification"
        return "ba_finalize"

    async def ba_approval_node(state: SDLCState) -> dict:
        return await request_approval(
            state,
            action_type="BA_SRS_APPROVAL",
            requested_by_agent="ba_lead",
            modes={"B", "C"},
            details={
                "srs_path": state.get("srs_path", ""),
                "srs_summary": state.get("srs_summary", "")[:500],
                "api_contract": state.get("api_contract", {}),
            },
        )

    def route_after_approval(state: SDLCState) -> str:
        if str(state.get("approval_decision", "")).upper() == "APPROVED":
            return "dev_implementation"
        return "escalate_human"

    def route_after_dev(state: SDLCState) -> str:
        if state.get("dev_error"):
            return "escalate_human"
        return "dev_approval_gate"

    async def dev_node(state: SDLCState) -> dict:
        async with db_factory() as db:
            res = await run_dev_team(state, runtime, db, db_factory=db_factory)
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
            if _requires_browser_qa(state):
                browser_result = await browser_runner.run(
                    db,
                    runtime,
                    project_id=state["project_id"],
                    autonomy_mode=state.get("autonomy_mode", "A"),
                    project_code=state["project_code"],
                )
                if browser_result is not None:
                    attempt = res.get("test_attempt", {})
                    browser_summary = browser_result["summary"]
                    attempt["browser_qa"] = browser_result
                    attempt["summary"] = f"{attempt.get('summary', '')}\n{browser_summary}"[:800]
                    attempt["logs"] = (
                        f"{attempt.get('logs', '')}\n"
                        f"Console errors: {browser_result['console_errors']}\n"
                        f"Page errors: {browser_result['page_errors']}\n"
                        f"Failed network requests: {browser_result['failed_network_requests']}\n"
                        f"Layout errors: {browser_result.get('layout_errors', [])}"
                    )[:1800]
                    res["browser_qa"] = browser_result
                    res["test_report"] = (
                        f"{res.get('test_report', '')}\n{browser_summary}"
                    )[:1800]
                    if browser_result["status"] != TestStatus.PASS.value:
                        res["quality_passed"] = False
                        if browser_result["status"] == TestStatus.FAIL.value:
                            res["test_status"] = TestStatus.FAIL.value
                            res.setdefault("bugs", []).append(browser_summary)
                        elif res["test_status"] == TestStatus.PASS.value:
                            res["test_status"] = TestStatus.UNVERIFIED.value
            await db.commit()
        retry_count = int(state.get("retry_count", state.get("loop_count", 0)))
        max_retries = int(state.get("max_retries", state.get("max_loops", 3)))
        if retry_count < 0 or max_retries < 0:
            raise ValueError("QA retry counters must not be negative.")
        attempts = list(state.get("test_attempts", []))
        attempt = res.pop("test_attempt")
        attempts.append(attempt)
        res["max_retries"] = max_retries
        res["max_loops"] = max_retries
        res["qa_retry_allowed"] = False
        res["retry_stop_reason"] = ""
        if res["test_status"] == TestStatus.FAIL.value:
            feedback = _summarize_qa_failure(
                attempt.get("summary", ""),
                attempt.get("logs", ""),
            )
            error_hash = _qa_error_hash(feedback)
            previous_hash = state.get("last_error_hash", "")
            res["qa_feedback"] = feedback
            res["last_error_hash"] = error_hash
            res["bugs"] = [feedback]
            if previous_hash and error_hash == previous_hash:
                res["retry_stop_reason"] = (
                    "Stopped early because QA produced the same failure as the previous attempt."
                )
            elif retry_count >= max_retries:
                res["retry_stop_reason"] = (
                    f"Stopped because the maximum of {max_retries} QA repair retries was reached."
                )
            else:
                retry_count += 1
                res["qa_retry_allowed"] = True
        res["retry_count"] = retry_count
        res["loop_count"] = retry_count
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
                "test_report": state.get("test_report", "")[:1800],
                "bugs": state.get("bugs", [])[:5],
                "retry_count": state.get("retry_count", 0),
                "retry_stop_reason": state.get("retry_stop_reason", ""),
                "browser_qa": state.get("browser_qa", {}),
                "qa_profiles": state.get("qa_profiles", {}),
            },
        )

    def route_after_test_approval(state: SDLCState) -> str:
        if str(state.get("approval_decision", "")).upper() != "APPROVED":
            return "escalate_human"
        test_status = state.get("test_status", TestStatus.UNVERIFIED.value)
        if test_status != TestStatus.FAIL.value:
            if test_status == TestStatus.PASS.value:
                return "git_delivery_prepare"
            return "escalate_human"
        if not state.get("qa_retry_allowed", False):
            return "escalate_human"
        return "dev_implementation"

    async def prepare_git_delivery_node(state: SDLCState) -> dict:
        if state.get("plan_only"):
            return {
                "git_repo_url": "",
                "git_delivery": {
                    "status": "SKIPPED",
                    "summary": "Plan-only tasks do not publish code.",
                },
            }
        async with db_factory() as db:
            project = await db.get(Project, uuid.UUID(state["project_id"]))
            if project is None:
                return {
                    "git_delivery": {
                        "status": "FAILED",
                        "summary": "Project is missing; GitHub delivery cannot continue.",
                    }
                }
            if not project.git_repo_url:
                return {
                    "git_repo_url": "",
                    "git_delivery": {
                        "status": "SKIPPED",
                        "summary": "No GitHub repository is linked to this project.",
                    },
                }
            try:
                repository_url = normalize_github_repository_url(project.git_repo_url)
            except ValueError as exc:
                return {
                    "git_delivery": {
                        "status": "FAILED",
                        "summary": f"Configured GitHub repository is invalid: {exc}",
                    }
                }
            if repository_url is None:
                return {
                    "git_repo_url": "",
                    "git_delivery": {
                        "status": "SKIPPED",
                        "summary": "No GitHub repository is linked to this project.",
                    },
                }
            return {
                "git_repo_url": repository_url,
                "git_delivery": {
                    "status": "READY",
                    "summary": "QA passed; GitHub delivery is ready.",
                },
            }

    def route_after_git_delivery_prepare(state: SDLCState) -> str:
        delivery_status = state.get("git_delivery", {}).get("status")
        if delivery_status == "SKIPPED":
            return "final_report"
        if delivery_status == "FAILED":
            return "escalate_human"
        return "git_push_approval_gate"

    async def git_push_approval_node(state: SDLCState) -> dict:
        return await request_approval(
            state,
            action_type="GIT_PUSH_APPROVAL",
            requested_by_agent="git_delivery",
            modes={"A"},
            details={
                "git_branch": state.get("git_branch", ""),
                "git_repo_url": state.get("git_repo_url", ""),
            },
        )

    def route_after_git_push_approval(state: SDLCState) -> str:
        if str(state.get("approval_decision", "")).upper() != "APPROVED":
            return "escalate_human"
        return "github_publish"

    async def github_publish_node(state: SDLCState) -> dict:
        project_id = uuid.UUID(state["project_id"])
        project_code = state["project_code"]
        branch = state.get("git_branch", "")
        repository_url = state.get("git_repo_url", "")
        failure_summary = None

        async with db_factory() as db:
            project = await db.get(Project, project_id)
            if project is None:
                failure_summary = "Project is missing; GitHub delivery cannot continue."
            elif normalize_github_repository_url(project.git_repo_url) != repository_url:
                failure_summary = "The linked GitHub repository changed after delivery approval."
            elif not PROJECT_CODE_PATTERN.fullmatch(project_code):
                failure_summary = "Project code is invalid; GitHub delivery was refused."
            else:
                source_dir = (
                    get_settings().workspace_root.resolve() / project_code / "source"
                ).resolve()
                workspace_root = get_settings().workspace_root.resolve()
                if (
                    source_dir == workspace_root
                    or not source_dir.is_relative_to(workspace_root)
                    or not source_dir.is_dir()
                ):
                    failure_summary = "Project source directory is unavailable."
                else:
                    try:
                        await runtime.require_permission(
                            db,
                            agent_code="dev_lead",
                            required_tier=PermissionTier.GIT_PUSH,
                        )
                        published = await asyncio.to_thread(
                            GitWorkspaceManager(source_dir).push_task_branch,
                            repository_url=repository_url,
                            branch_name=branch,
                            autonomy_mode=state.get("autonomy_mode", "A"),
                            approval_granted=(
                                str(state.get("approval_decision", "")).upper() == "APPROVED"
                            ),
                        )
                        summary = (
                            f"Pushed {published['branch']} to "
                            f"github.com/{published['repository']}."
                        )
                        await record_audit_log(
                            db,
                            actor_type="SYSTEM",
                            actor_id="git_delivery",
                            project_id=project_id,
                            action="TASK_GITHUB_BRANCH_PUSHED",
                            target_resource=f"task:{state['task_id']}",
                            details={
                                "repository": published["repository"],
                                "branch": published["branch"],
                            },
                        )
                        await db.commit()
                        await runtime.publish_event(
                            {
                                "type": "EXECUTION_LOG",
                                "task_id": state["task_id"],
                                "project_code": project_code,
                                "agent_code": "git_delivery",
                                "status": "PUSHED",
                                "message": summary,
                            }
                        )
                        return {
                            "git_delivery": {
                                "status": "PUSHED",
                                "summary": summary,
                                "repository": published["repository"],
                                "branch": published["branch"],
                            }
                        }
                    except (GitPolicyError, RuntimeError, ValueError, OSError) as exc:
                        failure_summary = str(exc)[:500]

        summary = failure_summary or "GitHub push failed for an unknown reason."
        await runtime.publish_event(
            {
                "type": "EXECUTION_LOG",
                "task_id": state["task_id"],
                "project_code": project_code,
                "agent_code": "git_delivery",
                "status": "FAILED",
                "message": summary[:240],
            }
        )
        return {
            "git_delivery": {
                "status": "FAILED",
                "summary": summary,
                "repository": repository_url,
                "branch": branch,
            }
        }

    def route_after_github_publish(state: SDLCState) -> str:
        return (
            "final_report"
            if state.get("git_delivery", {}).get("status") == "PUSHED"
            else "escalate_human"
        )

    async def escalate_node(state: SDLCState) -> dict:
        delivery = state.get("git_delivery") or {}
        if delivery.get("status") == "FAILED":
            return {
                "escalated": True,
                "final_report": (
                    f"Task {state['task_id']} passed QA, but GitHub delivery failed: "
                    f"{delivery.get('summary', 'Human intervention is required.')}"
                ),
            }
        dev_error = state.get("dev_error")
        if dev_error:
            return {
                "escalated": True,
                "final_report": (
                    f"Task {state['task_id']} stopped before QA because DEV could not apply "
                    f"its corrected patch ({dev_error.get('code', 'DEV_ERROR')}): "
                    f"{dev_error.get('message', 'Human intervention is required.')}"
                ),
            }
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
                f"Task {state['task_id']} escalated after "
                f"{state.get('retry_count', state.get('loop_count', 0))} "
                f"QA repair retries. {state.get('retry_stop_reason', 'Human intervention is required.')}\n"
                f"Remaining bugs: {state.get('bugs', [])}"
            ),
        }

    async def final_report_node(state: SDLCState) -> dict:
        return {
            "escalated": False,
            "final_report": (
                f"Task {state['task_id']} COMPLETED on branch {state.get('git_branch', 'N/A')}.\n"
                f"SRS: {state.get('srs_path', 'N/A')}\n"
                f"QA ({state.get('test_status', 'UNVERIFIED')}, {len(state.get('test_attempts', []))} attempt(s)): "
                f"{state.get('test_report', '')[:400]}\n"
                f"Browser QA: {state.get('browser_qa', {}).get('summary', 'not requested')}"
                f"\nGitHub delivery: "
                f"{state.get('git_delivery', {}).get('summary', 'not requested')}"
            ),
        }

    graph = StateGraph(SDLCState)
    graph.add_node("ba_analysis", ba_analysis_node)
    graph.add_node("ba_clarification", ba_clarification_node)
    graph.add_node("ba_finalize", ba_finalize_node)
    graph.add_node("api_contract", api_contract_node)
    graph.add_node("plan_completed", plan_completed_node)
    graph.add_node("ba_approval_gate", ba_approval_node)
    graph.add_node("dev_implementation", dev_node)
    graph.add_node("dev_approval_gate", dev_approval_node)
    graph.add_node("test_execution", test_node)
    graph.add_node("test_approval_gate", test_approval_node)
    graph.add_node("git_delivery_prepare", prepare_git_delivery_node)
    graph.add_node("git_push_approval_gate", git_push_approval_node)
    graph.add_node("github_publish", github_publish_node)
    graph.add_node("escalate_human", escalate_node)
    graph.add_node("final_report", final_report_node)

    graph.add_edge(START, "ba_analysis")
    graph.add_conditional_edges(
        "ba_analysis",
        route_after_ba_analysis,
        {"ba_clarification": "ba_clarification", "ba_finalize": "ba_finalize"},
    )
    graph.add_edge("ba_clarification", "ba_analysis")
    graph.add_conditional_edges(
        "ba_finalize",
        route_after_ba_finalize,
        {
            "plan_completed": "plan_completed",
            "api_contract": "api_contract",
            "ba_approval_gate": "ba_approval_gate",
        },
    )
    graph.add_edge("api_contract", "ba_approval_gate")
    graph.add_edge("plan_completed", END)
    graph.add_conditional_edges(
        "ba_approval_gate",
        route_after_approval,
        {
            "dev_implementation": "dev_implementation",
            "escalate_human": "escalate_human",
        },
    )
    graph.add_conditional_edges(
        "dev_implementation",
        route_after_dev,
        {
            "dev_approval_gate": "dev_approval_gate",
            "escalate_human": "escalate_human",
        },
    )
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
            "git_delivery_prepare": "git_delivery_prepare",
            "escalate_human": "escalate_human",
            "dev_implementation": "dev_implementation",
        },
    )
    graph.add_conditional_edges(
        "git_delivery_prepare",
        route_after_git_delivery_prepare,
        {
            "final_report": "final_report",
            "escalate_human": "escalate_human",
            "git_push_approval_gate": "git_push_approval_gate",
        },
    )
    graph.add_conditional_edges(
        "git_push_approval_gate",
        route_after_git_push_approval,
        {"github_publish": "github_publish", "escalate_human": "escalate_human"},
    )
    graph.add_conditional_edges(
        "github_publish",
        route_after_github_publish,
        {"final_report": "final_report", "escalate_human": "escalate_human"},
    )
    graph.add_edge("escalate_human", END)
    graph.add_edge("final_report", END)

    return graph.compile(checkpointer=checkpointer or MemorySaver())
