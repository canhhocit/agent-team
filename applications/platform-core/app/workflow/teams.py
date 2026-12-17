import re
import uuid
from pathlib import Path
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import PermissionTier
from app.services.agent_runtime import AgentRuntime
from app.services.git_manager import GitWorkspaceManager
from app.services.workspace import ensure_project_workspace
from app.services.workspace_tools import write_workspace_files
from app.workflow.state import SDLCState


def classify_task_complexity(goal: str) -> str:
    """Deterministic complexity classifier (0 LLM tokens) to scale agent count to task size."""
    text = goal.lower()
    large_kw = (
        "hệ thống", "he thong", "system", "microservice", "payment",
        "multi-tenant", "rbac", "oauth", "kiến trúc", "enterprise",
    )
    medium_kw = (
        "backend", "api", "database", "sql", "jwt", "auth", "crud",
        "spring boot", "fastapi", "django", "fullstack", "docker",
    )
    small_kw = (
        "landing page", "1 file", "html", "css", "fe", "frontend",
        "giao diện", "giao dien", "form", "fix", "sửa nhỏ", "script",
    )

    if len(text) >= 450 or sum(1 for k in large_kw if k in text) >= 2:
        return "LARGE"
    if any(k in text for k in medium_kw):
        return "MEDIUM"
    if any(k in text for k in small_kw) or len(text) < 220:
        return "SMALL"
    return "MEDIUM"


def _extract_code_block(text: str, lang: str = "html") -> str | None:
    pattern = rf"```{lang}\s*\n(.*?)```"
    m = re.search(pattern, text, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m_any = re.search(r"```[a-zA-Z0-9_-]*\s*\n(.*?)```", text, re.DOTALL)
    return m_any.group(1).strip() if m_any else None


def _extract_file_blocks(text: str) -> dict[str, str]:
    pattern = r"```file\s+path=(.+?)\s*\n(.*?)```"
    files: dict[str, str] = {}
    for match in re.finditer(pattern, text, re.DOTALL | re.IGNORECASE):
        path = match.group(1).strip().strip("\"'")
        if path in files:
            raise ValueError(f"Agent returned duplicate file path: {path}")
        files[path] = match.group(2).strip() + "\n"
    return files


async def run_ba_team(state: SDLCState, runtime: AgentRuntime, db: AsyncSession) -> dict:
    """Phase 7: BA Team scales from 1 agent (SMALL) to 4 agents (LARGE)."""
    pid = uuid.UUID(state["project_id"])
    tid = uuid.UUID(state["task_id"])
    wid = uuid.UUID(state["workflow_run_id"])
    goal = state["goal"]
    complexity = state.get("complexity", "MEDIUM")

    ba_notes: dict[str, str] = {}

    if complexity == "SMALL":
        srs = await runtime.run_agent(
            db, agent_code="ba_lead", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Write a brief, actionable 1-page spec (sections, UI, colors, interactions) for:\n{goal}",
        )
    elif complexity == "MEDIUM":
        req = await runtime.run_agent(
            db, agent_code="ba_requirement", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Extract functional requirements and API endpoints for:\n{goal}",
        )
        ba_notes["requirement"] = req["content"][:500]
        srs = await runtime.run_agent(
            db, agent_code="ba_lead", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Goal: {goal}\n\n[Requirements]\n{req['content']}\n\nSynthesize a concise SRS in Markdown.",
        )
    else:
        req = await runtime.run_agent(
            db, agent_code="ba_requirement", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Analyze functional requirements and user stories for:\n{goal}",
        )
        sys_an = await runtime.run_agent(
            db, agent_code="ba_system", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Define API contracts and data model outline for:\n{goal}",
        )
        sec_an = await runtime.run_agent(
            db, agent_code="ba_security", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Identify auth, RBAC, and security threats for:\n{goal}",
        )
        ba_notes = {
            "requirement": req["content"][:500],
            "system": sys_an["content"][:500],
            "security": sec_an["content"][:500],
        }
        srs = await runtime.run_agent(
            db, agent_code="ba_lead", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Goal: {goal}\n\n[Requirements]\n{req['content']}\n\n"
                f"[System]\n{sys_an['content']}\n\n[Security]\n{sec_an['content']}\n\n"
                "Synthesize a concise, structured SRS in Markdown."
            ),
        )

    await runtime.require_permission(
        db,
        agent_code="ba_lead",
        required_tier=PermissionTier.WRITE_WORKSPACE,
    )
    ws_dir = ensure_project_workspace(state["project_code"])
    docs_dir = Path(ws_dir) / "documents"
    docs_dir.mkdir(parents=True, exist_ok=True)
    srs_file = docs_dir / f"SRS_{state['task_id'][:8]}.md"
    srs_file.write_text(srs["content"], encoding="utf-8")

    return {
        "ba_notes": ba_notes,
        "srs_summary": srs["content"][:1500],
        "srs_path": str(srs_file),
    }


async def run_dev_team(state: SDLCState, runtime: AgentRuntime, db: AsyncSession) -> dict:
    """Phase 8: DEV Team scales from 1 agent (SMALL) to 4 agents (LARGE)."""
    pid = uuid.UUID(state["project_id"])
    tid = uuid.UUID(state["task_id"])
    wid = uuid.UUID(state["workflow_run_id"])
    complexity = state.get("complexity", "MEDIUM")

    await runtime.require_permission(
        db,
        agent_code="dev_lead",
        required_tier=PermissionTier.GIT_COMMIT,
    )
    ws_dir = ensure_project_workspace(state["project_code"])
    source_dir = Path(ws_dir) / "source"
    git_mgr = GitWorkspaceManager(source_dir)
    branch = git_mgr.ensure_repo_and_branch(f"feat/task-{state['task_id'][:8]}")

    bugs_context = ""
    if state.get("bugs"):
        bugs_context = "\n\nFix these reported bugs:\n" + "\n".join(f"- {b}" for b in state["bugs"])

    spec_ctx = state.get("srs_summary", state["goal"])
    arch_summary = ""
    be_summary = ""
    review_notes = "Skipped for SMALL task"

    if complexity == "SMALL":
        fe = await runtime.run_agent(
            db, agent_code="dev_frontend", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Implement the complete frontend as a single self-contained HTML file (inline CSS/JS) "
                f"inside a ```html code block on branch {branch}.\nGoal: {state['goal']}\nSpec:\n{spec_ctx}{bugs_context}"
            ),
        )
    else:
        arch = await runtime.run_agent(
            db, agent_code="dev_architect", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Design architecture for:\n{spec_ctx}{bugs_context}",
        )
        arch_summary = arch["content"][:1000]
        be = await runtime.run_agent(
            db, agent_code="dev_backend", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Implement the backend on branch {branch} based on:\n{arch['content']}{bugs_context}\n"
                "Return each complete source or test file as a fenced block in this exact format:\n"
                "```file path=relative/path\nfile contents\n```\n"
                "Use only paths inside the project source directory. Include tests when appropriate."
            ),
        )
        be_summary = be["content"][:600]
        fe = await runtime.run_agent(
            db, agent_code="dev_frontend", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Implement the frontend on branch {branch} based on:\n{arch['content']}{bugs_context}\n"
                "Return each complete frontend source or test file as a fenced block in this exact format:\n"
                "```file path=relative/path\nfile contents\n```\n"
                "Use only paths inside the project source directory."
            ),
        )
        if complexity == "LARGE":
            rev = await runtime.run_agent(
                db, agent_code="dev_code_reviewer", project_id=pid, task_id=tid, workflow_run_id=wid,
                prompt=f"Review implementation:\nBackend: {be_summary}\nFrontend: {fe['content'][:800]}",
            )
            review_notes = rev["content"][:800]

    backend_files: dict[str, str] = {}
    frontend_files: dict[str, str] = {}
    if complexity == "SMALL":
        html_code = _extract_code_block(fe["content"], "html")
        if html_code and ("<html" in html_code.lower() or "<!doctype" in html_code.lower()):
            frontend_files["index.html"] = html_code
    else:
        backend_files = _extract_file_blocks(be["content"])
        frontend_files = _extract_file_blocks(fe["content"])
        if not frontend_files:
            html_code = _extract_code_block(fe["content"], "html")
            if html_code and ("<html" in html_code.lower() or "<!doctype" in html_code.lower()):
                frontend_files["index.html"] = html_code
        if not backend_files:
            raise ValueError("Backend agent did not return any valid project files")
        if not frontend_files:
            raise ValueError("Frontend agent did not return any valid project files")

    output_files: dict[str, str] = {}
    if complexity != "SMALL":
        duplicate_paths = backend_files.keys() & frontend_files.keys()
        if duplicate_paths:
            raise ValueError(f"DEV agents returned duplicate files: {', '.join(sorted(duplicate_paths))}")
        output_files.update(backend_files)
    output_files.update(frontend_files)

    if frontend_files:
        await runtime.require_permission(
            db,
            agent_code="dev_frontend",
            required_tier=PermissionTier.WRITE_WORKSPACE,
        )
    if backend_files:
        await runtime.require_permission(
            db,
            agent_code="dev_backend",
            required_tier=PermissionTier.WRITE_WORKSPACE,
        )

    written_files = write_workspace_files(source_dir, output_files)
    await runtime.require_permission(
        db,
        agent_code="dev_lead",
        required_tier=PermissionTier.GIT_COMMIT,
    )
    git_mgr._run(["add", "--", *written_files])
    if git_mgr._run(["status", "--porcelain"]):
        git_mgr._run(["commit", "-m", f"feat: update project for task {state['task_id'][:8]}"])

    return {
        "git_branch": branch,
        "arch_summary": arch_summary,
        "dev_changes": f"Files: {', '.join(written_files)}\nBE: {be_summary}\nFE: {fe['content'][:600]}",
        "review_notes": review_notes,
    }


async def run_test_team(state: SDLCState, runtime: AgentRuntime, db: AsyncSession) -> dict:
    """Phase 9: TEST Team scales from 1 agent (SMALL/MEDIUM) to 3 agents (LARGE)."""
    pid = uuid.UUID(state["project_id"])
    tid = uuid.UUID(state["task_id"])
    wid = uuid.UUID(state["workflow_run_id"])
    complexity = state.get("complexity", "MEDIUM")

    if complexity in {"SMALL", "MEDIUM"}:
        qa = await runtime.run_agent(
            db, agent_code="qa_lead", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Evaluate quality gate for:\n{state.get('dev_changes', '')[:800]}\n"
                "Reply starting with PASS or FAIL followed by any bug items."
            ),
        )
    else:
        cases = await runtime.run_agent(
            db, agent_code="test_case_designer", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Design test cases for:\n{state.get('srs_summary', state['goal'])}",
        )
        api_test = await runtime.run_agent(
            db, agent_code="test_api", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Evaluate API & integration behavior for:\n{state.get('dev_changes', '')}",
        )
        qa = await runtime.run_agent(
            db, agent_code="qa_lead", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Evaluate quality gate.\nTest Cases:\n{cases['content'][:600]}\n"
                f"API Results:\n{api_test['content'][:600]}\n"
                "Reply starting with PASS or FAIL followed by any bug items."
            ),
        )

    verdict = qa["content"].strip()
    passed = verdict.upper().startswith("PASS")
    bugs = [] if passed else [verdict[:500]]

    return {
        "test_report": verdict[:1200],
        "bugs": bugs,
        "quality_passed": passed,
    }
