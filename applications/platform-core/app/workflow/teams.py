import asyncio
import json
import logging
import re
import uuid
from pathlib import Path

from app.models.enums import PermissionTier
from app.models.tables import Task
from app.services.agent_runtime import AgentRuntime
from app.services.execution_broker import TestExecutionBackend, TestStatus
from app.services.external_docs import load_external_docs_context
from app.services.git_manager import GitWorkspaceManager
from app.services.patch_service import (
    PatchApplyError,
    PatchService,
    SearchReplacePatch,
    parse_search_replace_patches,
)
from app.services.repo_context import build_repo_context
from app.services.workspace import ensure_project_workspace
from app.workflow.state import SDLCState
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def analyze_ba_clarifications(
    state: SDLCState,
    runtime: AgentRuntime,
    db: AsyncSession,
) -> dict:
    project_id = uuid.UUID(state["project_id"])
    task_id = uuid.UUID(state["task_id"])
    workflow_run_id = uuid.UUID(state["workflow_run_id"])
    goal = state["goal"]
    source_dir = Path(ensure_project_workspace(state["project_code"])) / "source"
    repo_context, external_docs = await asyncio.gather(
        asyncio.to_thread(build_repo_context, source_dir, goal),
        load_external_docs_context(
            db,
            runtime,
            project_id=state["project_id"],
            prompt=goal,
        ),
    )
    response = await runtime.run_agent(
        db,
        agent_code="ba_requirement",
        project_id=project_id,
        task_id=task_id,
        workflow_run_id=workflow_run_id,
        prompt=(
            "Default to needs_clarification=false. For a concrete technical request that names "
            "an endpoint, function, bug, desired behavior, or a small-repository change, do not "
            "stop for clarification; proceed with safe, conventional assumptions. Ask a question "
            "only when the core goal is genuinely unclear and cannot be inferred safely from the "
            "repository, or when source documents directly contradict each other. For optional "
            "details, choose a minimal safe default and record the assumption in the SRS. "
            "Examples: 'Add POST /items with validation' and 'Fix division by zero in "
            "calculate_discount' are clear; 'Make a statistics page look nice' is not. Do not "
            "ask cosmetic, implementation-choice, or already-answered questions. Re-check prior "
            "answers before asking again. Return exactly one JSON object with this shape: "
            '{"needs_clarification": false, "clarification_questions": []}. Set the boolean '
            "true only for a blocking ambiguity or direct contradiction, and include only the "
            "short questions needed to resolve it. When false, the questions array must be empty.\n\n"
            f"[Prior clarification history]\n"
            f"{json.dumps(state.get('clarification_history', []), ensure_ascii=False)}\n\n"
            f"[User request]\n{goal}\n\n"
            f"[Repository context]\n{repo_context[:5000]}\n\n"
            f"[External document context]\n{external_docs[:12000]}"
        ),
    )
    content = response["content"].strip()
    analysis = _parse_clarification_json(content)
    questions = (
        analysis.get("clarification_questions", [])
        if isinstance(analysis, dict)
        else []
    )
    if not isinstance(analysis, dict) or analysis.get("needs_clarification") is not True:
        questions = []
    if not isinstance(questions, list) or not all(isinstance(item, str) for item in questions):
        questions = []
    normalized_questions = [item.strip()[:400] for item in questions if item.strip()][:5]
    return {
        "external_docs_context": external_docs,
        "clarification_questions": normalized_questions,
    }


def _parse_clarification_json(content: str) -> dict:
    fenced = re.search(
        r"```(?:json)?\s*(.*?)```",
        content,
        flags=re.IGNORECASE | re.DOTALL,
    )
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(content)
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            value = json.loads(candidate.strip())
        except json.JSONDecodeError:
            value = None
        if isinstance(value, dict):
            return value
        for index, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                value, _ = decoder.raw_decode(candidate[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
    return {}


def _contains_positive_term(text: str, term: str) -> bool:
    pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)")
    negation = re.compile(
        r"(?:\bno\b|\bnot\b|\bnever\b|\bwithout\b|\bavoid\b|\bskip\b|"
        r"\bexclude\b|\bdo\s+not\b|\bdon't\b|\bdoesn't\b|không|đừng)"
        r"(?:\s+\w+){0,3}\s*$"
    )
    return any(
        not negation.search(text[max(0, match.start() - 48):match.start()])
        for match in pattern.finditer(text)
    )


def _classify_dev_scope(state: SDLCState) -> str:
    goal = str(state.get("goal", "")).casefold()
    paths = [str(path).replace("\\", "/").casefold() for path in state.get("planned_files", [])]

    def contains_term(term: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", goal) is not None

    backend_terms = (
        "backend", "back-end", "api", "endpoint", "server", "python",
        "fastapi", "django", "flask", "spring boot",
    )
    frontend_terms = (
        "frontend", "front-end", "web ui", "browser", "interface", "ui",
        "html", "css", "react", "vue", "angular", "website",
    )
    frontend_technology_terms = ("javascript", "typescript", "node.js")
    backend = any(_contains_positive_term(goal, term) for term in backend_terms) or any(
        any(part in f"/{path.strip('/')}/" for part in ("backend/", "server/", "api/"))
        or path.endswith(".py")
        for path in paths
    )
    frontend = any(contains_term(term) for term in frontend_terms) or any(
        any(part in f"/{path.strip('/')}/" for part in ("frontend/", "web/", "web-ui/", "static/", "templates/"))
        or Path(path).suffix in {".html", ".htm", ".css", ".jsx", ".tsx", ".vue", ".svelte"}
        for path in paths
    )
    page_phrases = ("the page", "a page", "landing page", "web page", "page layout", "page design")
    if (
        any(contains_term(term) for term in frontend_technology_terms)
        or any(Path(path).suffix in {".js", ".ts"} for path in paths)
        or any(phrase in goal for phrase in page_phrases)
    ):
        frontend = True
    if backend and frontend:
        return "fullstack"
    if frontend:
        return "frontend"
    return "backend"


def should_generate_api_contract(state: SDLCState) -> bool:
    if str(state.get("complexity", "MEDIUM")).upper() == "SMALL":
        return False
    return _classify_dev_scope(state) == "fullstack"


def _validate_api_contract(value: dict) -> dict:
    endpoints = value.get("endpoints")
    if not isinstance(endpoints, list) or len(endpoints) > 40:
        raise ValueError("API contract must contain an endpoints array with at most 40 entries.")
    normalized = []
    allowed_methods = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            raise ValueError("Each API contract endpoint must be an object.")
        method = endpoint.get("method")
        path = endpoint.get("path")
        request_schema = endpoint.get("request_schema", {})
        response_schema = endpoint.get("response_schema", {})
        error_codes = endpoint.get("error_codes", [])
        if (
            not isinstance(method, str)
            or method.upper() not in allowed_methods
            or not isinstance(path, str)
            or not path.startswith("/")
            or path.startswith("//")
            or any(character.isspace() for character in path)
            or "\r" in path
            or "\n" in path
            or len(path) > 300
            or not isinstance(request_schema, dict)
            or not isinstance(response_schema, dict)
            or not isinstance(error_codes, list)
            or not all(isinstance(code, (str, int)) for code in error_codes)
        ):
            raise ValueError("API contract endpoint fields are invalid.")
        auth_required = endpoint.get("auth_required")
        if not isinstance(auth_required, bool):
            raise ValueError("API contract auth_required must be a boolean.")
        normalized.append(
            {
                "method": method.upper(),
                "path": path,
                "request_schema": request_schema,
                "response_schema": response_schema,
                "error_codes": [str(code)[:64] for code in error_codes[:20]],
                "auth_required": auth_required,
            }
        )
    return {"endpoints": normalized}


async def generate_api_contract(
    state: SDLCState,
    runtime: AgentRuntime,
    db: AsyncSession,
) -> dict | None:
    if not should_generate_api_contract(state):
        return None
    project_id = uuid.UUID(state["project_id"])
    task_id = uuid.UUID(state["task_id"])
    workflow_run_id = uuid.UUID(state["workflow_run_id"])
    source_dir = Path(ensure_project_workspace(state["project_code"])) / "source"
    repo_context = await asyncio.to_thread(build_repo_context, source_dir, state["goal"])
    response = await runtime.run_agent(
        db,
        agent_code="ba_system",
        project_id=project_id,
        task_id=task_id,
        workflow_run_id=workflow_run_id,
        prompt=(
            "Produce one concise API contract shared by backend and frontend implementers. "
            "Return only JSON with this shape: "
            '{"endpoints":[{"method":"GET","path":"/example",'
            '"request_schema":{},"response_schema":{},"error_codes":[],"auth_required":false}]}. '
            "Use only endpoints required by the SRS; do not invent unrelated endpoints. "
            "Use an empty object for a schema that has no fields.\n\n"
            f"[Task]\n{state['goal'][:4000]}\n\n"
            f"[SRS]\n{state.get('srs_document', '')[:12000]}\n\n"
            f"[Repository context]\n{repo_context[:7000]}"
        ),
    )
    parsed = _parse_clarification_json(str(response.get("content", "")))
    contract = _validate_api_contract(parsed)
    if not contract["endpoints"]:
        logger.info("Skipping empty API contract for task %s.", task_id)
        return {}
    return contract


def _api_contract_prompt_section(contract: dict | None) -> str:
    if not contract:
        return ""
    return (
        "\n\n[Shared API contract - follow these exact methods, paths, and JSON fields]\n"
        + json.dumps(contract, ensure_ascii=False, separators=(",", ":"))
    )


def _extract_feature_list(srs: str) -> list[dict]:
    features: list[dict] = []
    current: dict | None = None
    for line in srs.splitlines():
        feature_match = re.match(
            r"\s*[-*]\s*(?:Feature|Chức năng)\s*:\s*(.+)",
            line,
            re.IGNORECASE,
        )
        if feature_match:
            current = {"name": feature_match.group(1).strip()[:200], "acceptance_criteria": []}
            features.append(current)
            continue
        criteria_match = re.match(
            r"\s*[-*]\s*(?:Acceptance criteria|Tiêu chí chấp nhận)\s*:\s*(.+)",
            line,
            re.IGNORECASE,
        )
        if criteria_match and current is not None:
            current["acceptance_criteria"].append(criteria_match.group(1).strip()[:300])
    return features[:50]


def _extract_planned_files(srs: str) -> list[str]:
    files = []
    for line in srs.splitlines():
        match = re.match(r"\s*[-*]\s*`?([A-Za-z0-9_./\\-]+\.[A-Za-z0-9_]+)`?\s*$", line)
        if match:
            raw_path = match.group(1)
            path = raw_path.replace("\\", "/")
            is_absolute = raw_path.startswith(("/", "\\")) or re.match(
                r"^[A-Za-z]:[\\/]", raw_path
            )
            if not is_absolute and ".." not in Path(path).parts and path not in files:
                files.append(path)
    return files[:100]


def _correction_agent_for_patch_error(
    error: PatchApplyError,
    backend_files: dict[str, str],
    backend_patches: list[SearchReplacePatch],
    frontend_files: dict[str, str],
    frontend_patches: list[SearchReplacePatch],
) -> str:
    owners: dict[str, set[str]] = {}
    for agent_code, paths in (
        ("dev_backend", [*backend_files, *(patch.file_path for patch in backend_patches)]),
        ("dev_frontend", [*frontend_files, *(patch.file_path for patch in frontend_patches)]),
    ):
        for path in paths:
            owners.setdefault(path.replace("\\", "/").casefold(), set()).add(agent_code)

    error_paths = [getattr(error, "file_path", None)]
    cause = error.__cause__
    error_paths.append(getattr(cause, "filename", None))
    error_message = str(error).replace("\\", "/").casefold()
    matching_agents: set[str] = set()
    for path in error_paths:
        if path:
            normalized = str(path).replace("\\", "/").casefold()
            for candidate, agents in owners.items():
                if normalized.endswith(candidate):
                    matching_agents.update(agents)
    if not matching_agents:
        matching_agents = {
            agent_code
            for path, agents in owners.items()
            if path in error_message
            for agent_code in agents
        }
    if len(matching_agents) == 1:
        return matching_agents.pop()

    has_backend_output = bool(backend_files or backend_patches)
    has_frontend_output = bool(frontend_files or frontend_patches)
    if has_backend_output != has_frontend_output:
        return "dev_backend" if has_backend_output else "dev_frontend"
    return "dev_backend"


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

    if sum(1 for k in large_kw if _contains_positive_term(text, k)) >= 2:
        return "LARGE"
    if any(_contains_positive_term(text, k) for k in medium_kw):
        return "MEDIUM"
    if any(k in text for k in small_kw) or len(text) < 220:
        return "SMALL"
    return "MEDIUM"


async def _run_parallel_dev_agents(
    runtime: AgentRuntime,
    db: AsyncSession,
    *,
    db_factory,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    workflow_run_id: uuid.UUID,
    backend_prompt: str,
    frontend_prompt: str,
) -> tuple[dict, dict]:
    async def run_agent(agent_code: str, prompt: str) -> dict:
        if db_factory is None:
            return await runtime.run_agent(
                db,
                agent_code=agent_code,
                project_id=project_id,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
                prompt=prompt,
            )
        async with db_factory() as agent_db:
            result = await runtime.run_agent(
                agent_db,
                agent_code=agent_code,
                project_id=project_id,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
                prompt=prompt,
                commit_execution_before_call=True,
            )
            await agent_db.commit()
            return result

    if db_factory is None:
        backend = await run_agent("dev_backend", backend_prompt)
        frontend = await run_agent("dev_frontend", frontend_prompt)
        return backend, frontend

    results = await asyncio.gather(
        run_agent("dev_backend", backend_prompt),
        run_agent("dev_frontend", frontend_prompt),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results[0], results[1]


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


def _extract_dev_outputs(
    text: str,
    *,
    allow_html: bool = False,
) -> tuple[dict[str, str], list[SearchReplacePatch]]:
    files = _extract_file_blocks(text)
    patches = parse_search_replace_patches(text)
    if allow_html and not files and not patches:
        html_code = _extract_code_block(text, "html")
        if html_code and ("<html" in html_code.lower() or "<!doctype" in html_code.lower()):
            files["index.html"] = html_code
    return files, patches


def _validate_disjoint_dev_outputs(
    backend_files: dict[str, str],
    backend_patches: list[SearchReplacePatch],
    frontend_files: dict[str, str],
    frontend_patches: list[SearchReplacePatch],
) -> None:
    backend_paths = set(backend_files) | {
        patch.file_path for patch in backend_patches
    }
    frontend_paths = set(frontend_files) | {
        patch.file_path for patch in frontend_patches
    }
    backend_normalized = {path.replace("\\", "/").casefold() for path in backend_paths}
    frontend_normalized = {
        path.replace("\\", "/").casefold() for path in frontend_paths
    }
    duplicate_paths = sorted(backend_normalized & frontend_normalized)
    if duplicate_paths:
        raise ValueError(
            "DEV agents returned changes for overlapping files: "
            + ", ".join(duplicate_paths)
        )
    ui_directories = {"web", "web-ui", "static", "templates", "frontend"}
    ui_extensions = {".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx"}
    backend_non_ui_extensions = {".html", ".htm", ".css"}

    def normalized_parts(path: str) -> tuple[list[str], str]:
        normalized = path.replace("\\", "/").casefold()
        return normalized.split("/"), Path(normalized).suffix

    backend_ui_paths = []
    for path in backend_paths:
        parts, suffix = normalized_parts(path)
        if ui_directories.intersection(parts) or suffix in backend_non_ui_extensions:
            backend_ui_paths.append(path)
    frontend_non_ui_paths = []
    for path in frontend_paths:
        parts, suffix = normalized_parts(path)
        if not ui_directories.intersection(parts) and suffix not in ui_extensions:
            frontend_non_ui_paths.append(path)
    if backend_ui_paths or frontend_non_ui_paths:
        invalid_paths = sorted(backend_ui_paths + frontend_non_ui_paths)
        raise ValueError(
            "DEV agents returned files outside their assigned ownership: "
            + ", ".join(invalid_paths)
        )


async def run_ba_team(state: SDLCState, runtime: AgentRuntime, db: AsyncSession) -> dict:
    """Phase 7: BA Team scales from 1 agent (SMALL) to 4 agents (LARGE)."""
    pid = uuid.UUID(state["project_id"])
    tid = uuid.UUID(state["task_id"])
    wid = uuid.UUID(state["workflow_run_id"])
    goal = state["goal"]
    complexity = state.get("complexity", "MEDIUM")
    ws_dir = ensure_project_workspace(state["project_code"])
    source_dir = Path(ws_dir) / "source"
    repo_context = await asyncio.to_thread(build_repo_context, source_dir, goal)
    repo_context_section = (
        "\n\n[Lightweight repository map and relevant source snippets]\n"
        f"{repo_context}"
    )
    decision_policy_section = (
        "\n\n[Assumptions policy]\n"
        "Do not block implementation on optional details that can be resolved safely. "
        "Choose minimal, conventional defaults and state those assumptions explicitly in "
        "the SRS and acceptance criteria. Ask for clarification only when the core goal is "
        "unclear or source requirements directly conflict."
    )
    external_docs_context = state.get("external_docs_context", "")
    external_docs_section = (
        f"\n\n[External Google Docs/Sheets context]\n{external_docs_context}"
        if external_docs_context
        else ""
    )
    clarification_answers = state.get("clarification_answers")
    clarification_section = (
        f"\n\n[User answers to BA clarification questions]\n{clarification_answers}"
        if clarification_answers
        else ""
    )
    plan_only_guidance = (
        "\n\n[Plan Only] Do not implement or modify files. Include a section "
        "'Files expected to create or update' listing only relative paths, with no writes."
        if state.get("plan_only", False)
        else ""
    )
    pending_questions = state.get("clarification_questions", [])
    if not clarification_answers and pending_questions:
        clarification_section = (
            "\n\n[Open questions not answered within the configured clarification rounds]\n"
            + "\n".join(f"- {question}" for question in pending_questions[:5])
        )
    ba_context = (
        repo_context_section
        + decision_policy_section
        + external_docs_section
        + clarification_section
        + plan_only_guidance
    )

    ba_notes: dict[str, str] = {}

    if complexity == "SMALL":
        srs = await runtime.run_agent(
            db, agent_code="ba_lead", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Write a brief, actionable 1-page SRS with a Feature List and acceptance criteria "
                f"for each feature (sections, UI, colors, interactions):\n{goal}{ba_context}"
            ),
        )
    elif complexity == "MEDIUM":
        req = await runtime.run_agent(
            db, agent_code="ba_requirement", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Extract functional requirements, API endpoints, features, and acceptance criteria for:\n{goal}{ba_context}",
        )
        ba_notes["requirement"] = req["content"][:500]
        srs = await runtime.run_agent(
            db, agent_code="ba_lead", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                f"Goal: {goal}\n\n[Requirements]\n{req['content']}{ba_context}\n\n"
                "Synthesize a concise SRS in Markdown. Include a Feature List with explicit "
                "acceptance criteria for each feature."
            ),
        )
    else:
        req = await runtime.run_agent(
            db, agent_code="ba_requirement", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Analyze functional requirements, features, user stories, and acceptance criteria for:\n{goal}{ba_context}",
        )
        sys_an = await runtime.run_agent(
            db, agent_code="ba_system", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Define API contracts and data model outline for:\n{goal}{external_docs_section}{clarification_section}",
        )
        sec_an = await runtime.run_agent(
            db, agent_code="ba_security", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=f"Identify auth, RBAC, and security threats for:\n{goal}{external_docs_section}{clarification_section}",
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
                f"{ba_context}\nSynthesize a concise, structured SRS in Markdown. Include "
                "a Feature List with explicit acceptance criteria for each feature."
            ),
        )

    srs_path = ""
    if not state.get("plan_only", False):
        await runtime.require_permission(
            db,
            agent_code="ba_lead",
            required_tier=PermissionTier.WRITE_WORKSPACE,
        )
        docs_dir = Path(ws_dir) / "documents"
        docs_dir.mkdir(parents=True, exist_ok=True)
        srs_file = docs_dir / f"SRS_{state['task_id'][:8]}.md"
        srs_file.write_text(srs["content"], encoding="utf-8")
        srs_path = str(srs_file)

    return {
        "ba_notes": ba_notes,
        "srs_summary": srs["content"][:1500],
        "srs_path": srs_path,
        "srs_document": srs["content"],
        "feature_list": _extract_feature_list(srs["content"]),
        "planned_files": _extract_planned_files(srs["content"]),
    }


async def run_dev_team(
    state: SDLCState,
    runtime: AgentRuntime,
    db: AsyncSession,
    db_factory=None,
) -> dict:
    """Run one scoped DEV agent or the backend/frontend pair for full-stack work."""
    pid = uuid.UUID(state["project_id"])
    tid = uuid.UUID(state["task_id"])
    wid = uuid.UUID(state["workflow_run_id"])
    complexity = state.get("complexity", "MEDIUM")
    dev_scope = _classify_dev_scope(state)
    single_html_frontend = (
        complexity == "SMALL"
        and dev_scope == "frontend"
        and not any(
            term in str(state.get("goal", "")).casefold()
            for term in ("typescript", "javascript", "node.js")
        )
        and not any(
            Path(str(path)).suffix.casefold() in {".js", ".jsx", ".ts", ".tsx"}
            for path in state.get("planned_files", [])
        )
    )

    await runtime.require_permission(
        db,
        agent_code="dev_lead",
        required_tier=PermissionTier.GIT_COMMIT,
    )
    ws_dir = ensure_project_workspace(state["project_code"])
    source_dir = Path(ws_dir) / "source"
    git_mgr = GitWorkspaceManager(source_dir)
    branch = git_mgr.ensure_repo_and_branch(f"feat/task-{state['task_id'][:8]}")
    base_commit_sha = git_mgr.head_commit()
    task = await db.get(Task, tid)
    if task is not None:
        if not task.base_commit_sha:
            task.base_commit_sha = base_commit_sha
        else:
            base_commit_sha = task.base_commit_sha
        await db.commit()
    repo_context = await asyncio.to_thread(build_repo_context, source_dir, state["goal"])
    repo_context_section = (
        "\n\n[Lightweight repository map and relevant source snippets]\n"
        f"{repo_context}"
    )
    patch_guidance = (
        "\nFor changes to existing files, prefer a `patch-json` block with an exact, unique "
        "search_block and replacement. Preserve indentation and encode newlines as \\n. Example:\n"
        "```patch-json\n"
        '[{"file_path":"app/example.py","search_block":"old exact text\\n",'
        '"replace_block":"new exact text\\n"}]\n'
        "```\n"
        "Use `file` blocks for new files or when a full-file replacement is necessary. "
        "All file_path values must be relative to the source directory."
    )

    bugs_context = ""
    qa_feedback = state.get("qa_feedback", "").strip()
    if qa_feedback:
        bugs_context = f"\n\nQA feedback for this repair:\n{qa_feedback[:1800]}"
    elif state.get("bugs"):
        bugs_context = "\n\nFix these reported bugs:\n" + "\n".join(f"- {b}" for b in state["bugs"])

    spec_ctx = state.get("srs_summary", state["goal"])
    api_contract_section = _api_contract_prompt_section(state.get("api_contract"))
    arch_summary = ""
    be_summary = ""
    review_notes = "Skipped for task scope/size"

    if single_html_frontend:
        fe = await runtime.run_agent(
            db, agent_code="dev_frontend", project_id=pid, task_id=tid, workflow_run_id=wid,
            prompt=(
                "Implement the complete frontend as one self-contained index.html file with "
                "inline CSS and JavaScript. Return exactly one ```html fenced block containing "
                "the complete HTML document. Do not call tools, return patches, or add prose.\n"
                f"Task: {state['goal']}\n"
                f"SRS: {state.get('srs_summary', spec_ctx)[:1800]}\n"
                f"Existing source context:\n{repo_context_section[:2200]}"
                f"{bugs_context}"
            ),
            max_tokens=8192,
            commit_execution_before_call=True,
        )
    else:
        if dev_scope == "fullstack" and complexity != "SMALL":
            arch = await runtime.run_agent(
                db, agent_code="dev_architect", project_id=pid, task_id=tid, workflow_run_id=wid,
                prompt=f"Design architecture for:\n{spec_ctx}{repo_context_section}{bugs_context}",
            )
            await db.commit()
            arch_summary = arch["content"][:1000]
            implementation_context = arch["content"]
        else:
            implementation_context = spec_ctx

        stack_context = f"{state['goal']}\n{implementation_context}".lower()
        test_guidance = ""
        if "fastapi" in stack_context:
            test_guidance = (
                "\nFor this FastAPI task, target Python 3.11 and SQLite. Include a pyproject.toml "
                "with requires-python >=3.11, declare only dependencies available in the prebuilt "
                "FastAPI test image, and include pytest tests under tests/test_*.py."
            )
        backend_prompt = (
            f"Implement the backend on branch {branch} based on:\n{implementation_context}"
            f"{repo_context_section}{api_contract_section}{bugs_context}{patch_guidance}\n"
            "You own backend/API/server code and server-side tests only. Do not edit UI assets "
            "or frontend directories. Return each complete source or test file as a fenced block "
            "in this exact format:\n"
            "```file path=relative/path\nfile contents\n```\n"
            f"Use only paths inside the project source directory. Include tests when appropriate.{test_guidance}"
        )
        frontend_prompt = (
            f"Implement the frontend on branch {branch} based on:\n{implementation_context}"
            f"{repo_context_section}{api_contract_section}{bugs_context}{patch_guidance}\n"
            "You own UI code only: web/, static/, templates/, frontend/, and UI .html, .css, "
            ".js, or .ts files. Do not edit backend/API/server code or server-side tests. "
            "Return each complete source or test file as a fenced block in this exact format:\n"
            "```file path=relative/path\nfile contents\n```\n"
            "Use only paths inside the project source directory."
        )
        if dev_scope == "backend":
            be = await runtime.run_agent(
                db, agent_code="dev_backend", project_id=pid, task_id=tid,
                workflow_run_id=wid, prompt=backend_prompt,
            )
            be_summary = be["content"][:600]
            fe = {"content": ""}
        elif dev_scope == "frontend":
            fe = await runtime.run_agent(
                db, agent_code="dev_frontend", project_id=pid, task_id=tid,
                workflow_run_id=wid, prompt=frontend_prompt,
            )
            be = {"content": ""}
        else:
            be, fe = await _run_parallel_dev_agents(
                runtime,
                db,
                db_factory=db_factory,
                project_id=pid,
                task_id=tid,
                workflow_run_id=wid,
                backend_prompt=backend_prompt,
                frontend_prompt=frontend_prompt,
            )
            be_summary = be["content"][:600]
        if dev_scope == "fullstack" and complexity == "LARGE":
            rev = await runtime.run_agent(
                db, agent_code="dev_code_reviewer", project_id=pid, task_id=tid, workflow_run_id=wid,
                prompt=f"Review implementation:\nBackend: {be_summary}\nFrontend: {fe['content'][:800]}",
            )
            review_notes = rev["content"][:800]

    backend_files: dict[str, str] = {}
    frontend_files: dict[str, str] = {}
    backend_patches: list[SearchReplacePatch] = []
    frontend_patches: list[SearchReplacePatch] = []
    if single_html_frontend:
        frontend_files, frontend_patches = _extract_dev_outputs(
            fe["content"],
            allow_html=True,
        )
    elif dev_scope == "backend":
        backend_files, backend_patches = _extract_dev_outputs(be["content"])
    elif dev_scope == "frontend":
        frontend_files, frontend_patches = _extract_dev_outputs(fe["content"])
    else:
        backend_files, backend_patches = _extract_dev_outputs(be["content"])
        frontend_files, frontend_patches = _extract_dev_outputs(
            fe["content"],
            allow_html=True,
        )

    def collect_output_files() -> dict[str, str]:
        if dev_scope == "fullstack":
            _validate_disjoint_dev_outputs(
                backend_files,
                backend_patches,
                frontend_files,
                frontend_patches,
            )
            return {**backend_files, **frontend_files}
        return dict(backend_files if dev_scope == "backend" else frontend_files)

    def collect_patches() -> list[SearchReplacePatch]:
        return [*backend_patches, *frontend_patches]

    output_files = collect_output_files()
    patches = collect_patches()
    if not output_files and not patches:
        raise ValueError("DEV agents returned no valid file blocks or search/replace patches")

    async def require_write_permissions() -> None:
        if frontend_files or frontend_patches:
            await runtime.require_permission(
                db,
                agent_code="dev_frontend",
                required_tier=PermissionTier.WRITE_WORKSPACE,
            )
        if backend_files or backend_patches:
            await runtime.require_permission(
                db,
                agent_code="dev_backend",
                required_tier=PermissionTier.WRITE_WORKSPACE,
            )

    await require_write_permissions()
    patch_service = PatchService()

    def patch_failure(error: PatchApplyError) -> dict:
        return {
            "git_branch": branch,
            "base_commit_sha": base_commit_sha,
            "dev_changes": f"DEV changes were not applied: {error}"[:800],
            "dev_error": {
                "code": "PATCH_CORRECTION_FAILED",
                "message": str(error)[:800],
                "file_path": getattr(error, "file_path", None),
            },
        }

    try:
        written_files = patch_service.apply_changes(source_dir, patches, output_files)
    except PatchApplyError as patch_error:
        correction_agent = _correction_agent_for_patch_error(
            patch_error,
            backend_files,
            backend_patches,
            frontend_files,
            frontend_patches,
        )
        correction = await runtime.run_agent(
            db,
            agent_code=correction_agent,
            project_id=pid,
            task_id=tid,
            workflow_run_id=wid,
            prompt=(
                f"Your previous workspace changes were rejected and nothing was written.\n"
                f"Validation error: {patch_error}\n"
                f"Task: {state['goal']}\n"
                f"{repo_context_section}\n"
                "Correct only the rejected patch/file output. Return a valid patch-json block "
                "with an exact unique search_block, or a valid file block. Do not repeat the "
                "same invalid change."
            ),
        )
        if correction_agent == "dev_backend":
            be = correction
            be_summary = correction["content"][:600]
            backend_files, backend_patches = _extract_dev_outputs(correction["content"])
        else:
            fe = correction
            frontend_files, frontend_patches = _extract_dev_outputs(
                correction["content"],
                allow_html=True,
            )
        output_files = collect_output_files()
        patches = collect_patches()
        if not output_files and not patches:
            correction_error = PatchApplyError(
                "DEV correction returned no valid file blocks or patches."
            )
            return patch_failure(correction_error)
        await require_write_permissions()
        try:
            written_files = patch_service.apply_changes(source_dir, patches, output_files)
        except PatchApplyError as correction_error:
            return patch_failure(correction_error)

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
        "changed_files": written_files,
        "arch_summary": arch_summary,
        "dev_changes": f"Files: {', '.join(written_files)}\nBE: {be_summary}\nFE: {fe['content'][:600]}",
        "review_notes": review_notes,
    }


async def run_test_team(
    state: SDLCState,
    backend: TestExecutionBackend,
    runtime: AgentRuntime,
    db: AsyncSession,
) -> dict:
    """Run the task's tests and use process evidence as the sole quality verdict."""
    await runtime.require_permission(
        db,
        agent_code="test_automation",
        required_tier=PermissionTier.RUN_SANDBOX_CMD,
    )
    await runtime.publish_event(
        {
            "type": "EXECUTION_LOG",
            "task_id": state["task_id"],
            "project_code": state["project_code"],
            "agent_code": "test_automation",
            "status": "RUNNING",
            "message": "QA started.",
        }
    )
    result = await backend.execute(state["project_code"])
    await runtime.publish_event(
        {
            "type": "EXECUTION_LOG",
            "task_id": state["task_id"],
            "project_code": state["project_code"],
            "agent_code": "test_automation",
            "status": result.status.value,
            "message": result.summary[:240],
        }
    )
    report_lines = [f"QA status: {result.status.value}", result.summary]
    if result.exit_code is not None:
        report_lines.append(f"Exit code: {result.exit_code}")
    if result.logs:
        report_lines.append(f"Logs:\n{result.logs[:1200]}")

    bugs = []
    if result.status is TestStatus.FAIL:
        bugs.append(f"{result.summary}\n{result.logs[:1200]}")

    return {
        "test_status": result.status.value,
        "test_report": "\n".join(report_lines)[:1800],
        "test_attempt": {
            "status": result.status.value,
            "summary": result.summary[:500],
            "exit_code": result.exit_code,
            "logs": result.logs[:1200],
            "qa_profiles": result.qa_profiles,
        },
        "qa_profiles": result.qa_profiles,
        "bugs": bugs,
        "quality_passed": result.status is TestStatus.PASS,
    }
