#!/usr/bin/env python
"""Run the small AI-Team benchmark using only the standard library and Lite Core."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
EVALS_DIR = Path(__file__).resolve().parent
TASKS_FILE = EVALS_DIR / "tasks.json"
FIXTURES_DIR = EVALS_DIR / "fixtures"
RESULTS_DB = EVALS_DIR / "results.db"
TASK_IDS = tuple(f"E{number:02d}" for number in range(1, 11))
TASK_FIELDS = {
    "id",
    "category",
    "fixture",
    "prompt",
    "autonomy_mode",
    "plan_only",
    "expected_status",
    "expect_api_contract",
    "expect_no_file_changes",
    "max_retries",
}
TERMINAL_TASK_STATUSES = {
    "COMPLETED",
    "PLAN_COMPLETED",
    "FAILED",
    "ESCALATED",
    "CANCELLED",
}
DEFAULT_MODELS = {
    "BA_MODEL": "ba-qwen",
    "DEV_MODEL": "dev-gpt-120b",
    "QA_MODEL": "test-gpt-20b",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS eval_runs (
    id TEXT PRIMARY KEY,
    git_commit TEXT NOT NULL,
    ba_model TEXT NOT NULL,
    dev_model TEXT NOT NULL,
    qa_model TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    pass_rate REAL,
    first_pass_rate REAL,
    avg_tokens REAL,
    avg_duration_ms REAL
);
CREATE TABLE IF NOT EXISTS eval_results (
    run_id TEXT NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    expected_status TEXT NOT NULL,
    matched_expectation INTEGER,
    retry_count INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    changed_files_count INTEGER,
    api_contract_present INTEGER,
    failure_reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, task_id)
);
"""
EVAL_RESULTS_TABLE = """
CREATE TABLE eval_results (
    run_id TEXT NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    expected_status TEXT NOT NULL,
    matched_expectation INTEGER,
    retry_count INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    changed_files_count INTEGER,
    api_contract_present INTEGER,
    failure_reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, task_id)
)
"""


class EvalError(RuntimeError):
    """Raised when benchmark input or fixture preparation is invalid."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _result_connection(database_path: Path) -> sqlite3.Connection:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.executescript(SCHEMA)
    _migrate_eval_results(connection)
    return connection


def _migrate_eval_results(connection: sqlite3.Connection) -> None:
    columns = {
        row["name"]: row
        for row in connection.execute("PRAGMA table_info(eval_results)").fetchall()
    }
    if "changed_files_count" in columns and columns["changed_files_count"]["notnull"]:
        connection.execute("BEGIN")
        connection.execute("ALTER TABLE eval_results RENAME TO eval_results_previous")
        connection.execute(EVAL_RESULTS_TABLE)
        previous_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(eval_results_previous)"
            ).fetchall()
        }
        fields = (
            "run_id", "task_id", "category", "status", "expected_status",
            "matched_expectation", "retry_count", "total_tokens",
            "estimated_cost_usd", "duration_ms", "changed_files_count",
            "api_contract_present", "failure_reason",
        )
        select_fields = [
            field if field in previous_columns else "NULL AS api_contract_present"
            for field in fields
        ]
        connection.execute(
            "INSERT INTO eval_results ("
            + ", ".join(fields)
            + ") SELECT "
            + ", ".join(select_fields)
            + " FROM eval_results_previous"
        )
        connection.execute("DROP TABLE eval_results_previous")
        connection.commit()
    elif "api_contract_present" not in columns:
        connection.execute(
            "ALTER TABLE eval_results ADD COLUMN api_contract_present INTEGER"
        )
        connection.commit()


def load_tasks(
    tasks_file: Path = TASKS_FILE,
    fixtures_root: Path = FIXTURES_DIR,
) -> list[dict[str, Any]]:
    try:
        tasks = json.loads(tasks_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvalError(f"Could not load task catalog: {exc}") from exc
    if not isinstance(tasks, list) or len(tasks) != len(TASK_IDS):
        raise EvalError("tasks.json must contain exactly ten task objects.")

    seen: set[str] = set()
    for task in tasks:
        if not isinstance(task, dict) or set(task) != TASK_FIELDS:
            raise EvalError("Each task must contain exactly the documented fields.")
        task_id = task["id"]
        if not isinstance(task_id, str) or task_id not in TASK_IDS or task_id in seen:
            raise EvalError(f"Invalid or duplicate task id: {task_id!r}.")
        seen.add(task_id)
        if not all(
            isinstance(task[field], str) and task[field].strip()
            for field in ("category", "fixture", "prompt", "expected_status")
        ):
            raise EvalError(f"{task_id} has an empty or invalid text field.")
        if not isinstance(task["autonomy_mode"], str) or task["autonomy_mode"] not in {"A", "B", "C"}:
            raise EvalError(f"{task_id} autonomy_mode must be A, B, or C.")
        if task["expected_status"] not in {
            "PASS",
            "BA_CLARIFICATION_REQUIRED",
            "PLAN_COMPLETED",
        }:
            raise EvalError(f"{task_id} has an unsupported expected_status.")
        for field in ("plan_only", "expect_api_contract", "expect_no_file_changes"):
            if not isinstance(task[field], bool):
                raise EvalError(f"{task_id} {field} must be a boolean.")
        retries = task["max_retries"]
        if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 5:
            raise EvalError(f"{task_id} max_retries must be an integer from 0 to 5.")
        fixture_name = task["fixture"]
        if Path(fixture_name).name != fixture_name or fixture_name in {".", ".."}:
            raise EvalError(f"{task_id} contains an invalid fixture path.")
        fixture = fixtures_root / fixture_name
        if not fixture.is_dir() or fixture.is_symlink():
            raise EvalError(f"{task_id} fixture is missing or unsafe: {fixture_name}.")
    if seen != set(TASK_IDS):
        raise EvalError("tasks.json must define E01 through E10 exactly once.")
    return tasks


def select_tasks(tasks: list[dict[str, Any]], task_ids: str | None) -> list[dict[str, Any]]:
    if task_ids is None:
        return tasks
    requested = [item.strip().upper() for item in task_ids.split(",") if item.strip()]
    if not requested or len(requested) != len(set(requested)):
        raise EvalError("--only requires a non-empty, duplicate-free comma-separated task list.")
    known = {task["id"] for task in tasks}
    unknown = sorted(set(requested) - known)
    if unknown:
        raise EvalError(f"Unknown task id(s): {', '.join(unknown)}.")
    wanted = set(requested)
    return [task for task in tasks if task["id"] in wanted]


def _git(source: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(source), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EvalError(f"Could not prepare fixture Git repository: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise EvalError(f"Git {' '.join(arguments)} failed: {detail[:300]}")
    return result.stdout.rstrip("\r\n")


def _initialize_fixture(
    fixture: Path,
    temporary_root: Path,
    node_modules_path: Path | None = None,
) -> tuple[Path, str]:
    source = temporary_root / "source"
    shutil.copytree(
        fixture,
        source,
        ignore=shutil.ignore_patterns(
            ".git",
            ".pytest_cache",
            ".ruff_cache",
            "__pycache__",
            "*.pyc",
            "node_modules",
        ),
    )
    if node_modules_path is not None and (source / "package.json").is_file():
        _link_node_modules(node_modules_path, source / "node_modules")
    _git(source, "init", "-b", "main")
    _git(source, "config", "user.name", "AI-Team Eval")
    _git(source, "config", "user.email", "eval@localhost")
    _git(source, "add", "--all")
    _git(source, "commit", "-m", "eval: fixture baseline")
    return source, _git(source, "rev-parse", "HEAD")


def _link_node_modules(target: Path, link: Path) -> None:
    target = target.expanduser().resolve()
    if not target.is_dir():
        raise EvalError(f"External node_modules directory does not exist: {target}")
    if os.name == "nt":
        command_shell = os.environ.get("COMSPEC", "cmd.exe")
        result = subprocess.run(
            [command_shell, "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if result.returncode:
            raise EvalError(
                f"Could not create a temporary node_modules junction: "
                f"{(result.stderr or result.stdout).strip()[:300]}"
            )
        return
    link.symlink_to(target, target_is_directory=True)


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def _model_defaults() -> dict[str, str]:
    return {
        key.lower(): os.environ.get(key, fallback)
        for key, fallback in DEFAULT_MODELS.items()
    }


def _insert_run(
    database_path: Path,
    *,
    run_id: str,
    notes: str,
    models: dict[str, str] | None = None,
) -> None:
    models = models or {
        "ba_model": DEFAULT_MODELS["BA_MODEL"],
        "dev_model": DEFAULT_MODELS["DEV_MODEL"],
        "qa_model": DEFAULT_MODELS["QA_MODEL"],
    }
    with closing(_result_connection(database_path)) as connection, connection:
        connection.execute(
            """
                INSERT INTO eval_runs
                    (id, git_commit, ba_model, dev_model, qa_model, notes, started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
            (
                run_id,
                _git_commit(),
                models["ba_model"],
                models["dev_model"],
                models["qa_model"],
                notes,
                _utc_now(),
            ),
        )


def _store_result(database_path: Path, run_id: str, result: dict[str, Any]) -> None:
    with closing(_result_connection(database_path)) as connection, connection:
        connection.execute(
            """
                INSERT OR REPLACE INTO eval_results (
                    run_id, task_id, category, status, expected_status,
                    matched_expectation, retry_count, total_tokens,
                    estimated_cost_usd, duration_ms, changed_files_count,
                    api_contract_present, failure_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
            (
                run_id,
                result["task_id"],
                result["category"],
                result["status"],
                result["expected_status"],
                (
                    None
                    if result.get("matched_expectation") is None
                    else int(bool(result["matched_expectation"]))
                ),
                result.get("retry_count", 0),
                result.get("total_tokens", 0),
                result.get("estimated_cost_usd", 0),
                result.get("duration_ms", 0),
                result.get("changed_files_count"),
                (
                    None
                    if result.get("api_contract_present") is None
                    else int(bool(result["api_contract_present"]))
                ),
                result.get("failure_reason", "")[:1200],
            ),
        )
        _refresh_run_metrics(connection, run_id)


def _refresh_run_metrics(connection: sqlite3.Connection, run_id: str) -> None:
    rows = connection.execute(
        "SELECT matched_expectation, retry_count, total_tokens, duration_ms "
        "FROM eval_results WHERE run_id = ?",
        (run_id,),
    ).fetchall()
    completed = [row for row in rows if row["matched_expectation"] is not None]
    if not completed:
        return
    pass_rate = sum(row["matched_expectation"] for row in completed) / len(completed)
    first_pass_rate = sum(
        row["matched_expectation"] and row["retry_count"] == 0
        for row in completed
    ) / len(completed)
    avg_tokens = sum(row["total_tokens"] for row in completed) / len(completed)
    avg_duration = sum(row["duration_ms"] for row in completed) / len(completed)
    connection.execute(
        """
        UPDATE eval_runs SET pass_rate = ?, first_pass_rate = ?,
            avg_tokens = ?, avg_duration_ms = ? WHERE id = ?
        """,
        (pass_rate, first_pass_rate, avg_tokens, avg_duration, run_id),
    )


def run_dry_run(
    tasks: list[dict[str, Any]],
    *,
    database_path: Path = RESULTS_DB,
    fixtures_root: Path = FIXTURES_DIR,
    notes: str = "",
    temp_dir_factory: Callable[..., Any] = tempfile.TemporaryDirectory,
) -> tuple[str, list[dict[str, Any]]]:
    run_id = str(uuid.uuid4())
    _insert_run(
        database_path,
        run_id=run_id,
        notes=f"DRY_RUN; {notes}".strip("; "),
        models=_model_defaults(),
    )
    results: list[dict[str, Any]] = []
    for task in tasks:
        temporary = temp_dir_factory(prefix=f"aiteam-{task['id'].lower()}-")
        started = time.perf_counter()
        result = {
            "task_id": task["id"],
            "category": task["category"],
            "status": "DRY_RUN",
            "expected_status": task["expected_status"],
            "matched_expectation": None,
            "retry_count": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0,
            "duration_ms": 0,
            "changed_files_count": 0,
            "failure_reason": "",
        }
        try:
            _initialize_fixture(fixtures_root / task["fixture"], Path(temporary.name))
            result["duration_ms"] = int((time.perf_counter() - started) * 1000)
            _store_result(database_path, run_id, result)
            results.append(result)
        except (EvalError, OSError, sqlite3.Error) as exc:
            result["status"] = "ERROR"
            result["failure_reason"] = str(exc)[:1200]
            result["duration_ms"] = int((time.perf_counter() - started) * 1000)
            _store_result(database_path, run_id, result)
            results.append(result)
        finally:
            temporary.cleanup()
    return run_id, results


def _compare_run_rows(
    database_path: Path,
    run_a: str,
    run_b: str,
) -> dict[str, Any]:
    with closing(_result_connection(database_path)) as connection:
        first = connection.execute("SELECT * FROM eval_runs WHERE id = ?", (run_a,)).fetchone()
        second = connection.execute("SELECT * FROM eval_runs WHERE id = ?", (run_b,)).fetchone()
        if first is None or second is None:
            missing = run_a if first is None else run_b
            raise EvalError(f"Evaluation run was not found: {missing}.")
        rows_a = {
            row["task_id"]: row["status"]
            for row in connection.execute(
                "SELECT task_id, status FROM eval_results WHERE run_id = ?", (run_a,)
            )
        }
        rows_b = {
            row["task_id"]: row["status"]
            for row in connection.execute(
                "SELECT task_id, status FROM eval_results WHERE run_id = ?", (run_b,)
            )
        }

    deltas = {}
    for column in ("pass_rate", "first_pass_rate", "avg_tokens", "avg_duration_ms"):
        value_a, value_b = first[column], second[column]
        deltas[column] = (
            None if value_a is None or value_b is None else float(value_b) - float(value_a)
        )
    status_changes = []
    for task_id in sorted(set(rows_a) | set(rows_b)):
        status_a = rows_a.get(task_id)
        status_b = rows_b.get(task_id)
        if (
            {status_a, status_b} == {"PASS", "FAIL"}
            and status_a is not None
            and status_b is not None
        ):
            status_changes.append(
                {
                    "task_id": task_id,
                    "from": status_a,
                    "to": status_b,
                    "regression": status_a == "PASS" and status_b == "FAIL",
                }
            )
    return {
        "run_a": run_a,
        "run_b": run_b,
        "deltas": deltas,
        "status_changes": status_changes,
    }


def compare_runs(
    database_path: Path,
    run_a: str,
    run_b: str,
) -> dict[str, Any]:
    return _compare_run_rows(database_path, run_a, run_b)


def _format_table(rows: list[dict[str, Any]]) -> str:
    columns = [
        ("Task", "task_id"),
        ("Category", "category"),
        ("Status", "status"),
        ("Expected", "expected_status"),
        ("Match", "matched_expectation"),
        ("Retry", "retry_count"),
        ("Tokens", "total_tokens"),
        ("Duration ms", "duration_ms"),
    ]
    widths = [
        max(len(title), *(len(str(row.get(key) if row.get(key) is not None else "N/A")) for row in rows))
        for title, key in columns
    ]

    def line(values: list[str]) -> str:
        return "  ".join(value.ljust(width) for value, width in zip(values, widths, strict=True))

    output = [line([title for title, _ in columns])]
    output.append(line(["-" * width for width in widths]))
    output.extend(
        line(
            [
                str(
                    "YES"
                    if key == "matched_expectation" and row.get(key) is True
                    else "NO"
                    if key == "matched_expectation" and row.get(key) is False
                    else row.get(key)
                    if row.get(key) is not None
                    else "N/A"
                )
                for _, key in columns
            ]
        )
        for row in rows
    )
    return "\n".join(output)


def _print_run(run_id: str, results: list[dict[str, Any]], *, dry_run: bool) -> None:
    mode = "dry-run; no LLM calls" if dry_run else "workflow run"
    print(f"Run ID: {run_id}")
    print(f"Mode: {mode}; tasks: {len(results)}")
    print(_format_table(results))
    if not dry_run:
        matched = sum(bool(row.get("matched_expectation")) for row in results)
        denominator = len(results) or 1
        first_pass = sum(
            bool(row.get("matched_expectation")) and row.get("retry_count", 0) == 0
            for row in results
        )
        print(f"Expectation match: {matched}/{denominator} ({matched / denominator:.1%})")
        print(f"First-pass match: {first_pass}/{denominator} ({first_pass / denominator:.1%})")


def _print_comparison(comparison: dict[str, Any]) -> None:
    print(f"Compare: {comparison['run_a']} -> {comparison['run_b']}")
    titles = {
        "pass_rate": "Pass rate",
        "first_pass_rate": "First-pass rate",
        "avg_tokens": "Average tokens",
        "avg_duration_ms": "Average duration ms",
    }
    for key, title in titles.items():
        delta = comparison["deltas"][key]
        if delta is None:
            formatted = "N/A"
        elif key in {"pass_rate", "first_pass_rate"}:
            formatted = f"{delta:+.1%}"
        elif key == "avg_duration_ms":
            formatted = f"{delta:+.0f}"
        else:
            formatted = f"{delta:+.1f}"
        print(f"{title}: {formatted}")
    changes = comparison["status_changes"]
    if not changes:
        print("PASS/FAIL status changes: none")
        return
    print("Task status changes:")
    for change in changes:
        marker = "REGRESSION" if change["regression"] else "CHANGE"
        print(f"{marker}: {change['task_id']} {change['from']} -> {change['to']}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Lite AI-Team evaluation benchmark.")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--all", action="store_true", help="Run all ten benchmark tasks.")
    selection.add_argument("--only", metavar="E01,E03", help="Run selected task IDs.")
    parser.add_argument("--dry-run", action="store_true", help="Validate fixtures without calling LLMs.")
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("RUN_A", "RUN_B"),
        help="Compare metrics and task outcomes from two stored runs.",
    )
    parser.add_argument("--notes", default="", help="Short note attached to the run.")
    parser.add_argument("--max-tokens", type=int, help="Override the token budget per task.")
    parser.add_argument(
        "--delay",
        type=float,
        default=0,
        help="Seconds between real tasks (default 0; 3-5 seconds recommended for workflow runs).",
    )
    parser.add_argument(
        "--node-modules",
        type=Path,
        help="External node_modules directory to link into temporary Node fixtures.",
    )
    parser.add_argument("--db", type=Path, default=RESULTS_DB, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.max_tokens is not None and args.max_tokens < 0:
        parser.error("--max-tokens cannot be negative.")
    if not math.isfinite(args.delay) or args.delay < 0:
        parser.error("--delay must be a finite, non-negative number.")
    if args.compare and (args.all or args.only or args.dry_run):
        parser.error("--compare cannot be combined with task selection or --dry-run.")
    if not args.compare and not (args.all or args.only):
        parser.error("Choose --all, --only, or --compare.")
    if args.dry_run and args.node_modules:
        parser.error("--node-modules is only used for a real workflow run.")
    if args.dry_run and args.delay:
        parser.error("--delay only applies to real workflow runs.")
    return args


def _import_core():
    core_path = ROOT / "applications" / "platform-core"
    if str(core_path) not in sys.path:
        sys.path.insert(0, str(core_path))
    from app.core.config import get_settings
    from app.db.base import Base
    from app.db.session import AsyncSessionLocal, engine
    from app.models.enums import TaskStatus
    from app.models.tables import (
        ApprovalRequest,
        AppSetting,
        Project,
        Task,
        UsageLog,
    )
    from app.services.agent_registry import ensure_default_agents
    from app.services.workflow_runner import WorkflowRunner
    from sqlalchemy import func, select

    return {
        "get_settings": get_settings,
        "Base": Base,
        "AsyncSessionLocal": AsyncSessionLocal,
        "engine": engine,
        "TaskStatus": TaskStatus,
        "AppSetting": AppSetting,
        "ApprovalRequest": ApprovalRequest,
        "Project": Project,
        "Task": Task,
        "UsageLog": UsageLog,
        "ensure_default_agents": ensure_default_agents,
        "WorkflowRunner": WorkflowRunner,
        "func": func,
        "select": select,
    }


async def _read_run_models(core: dict[str, Any]) -> dict[str, str]:
    defaults = {
        "ba_model": DEFAULT_MODELS["BA_MODEL"],
        "dev_model": DEFAULT_MODELS["DEV_MODEL"],
        "qa_model": DEFAULT_MODELS["QA_MODEL"],
    }
    async with core["AsyncSessionLocal"]() as db:
        rows = await db.scalars(
            core["select"](core["AppSetting"]).where(
                core["AppSetting"].key.in_(("BA_MODEL", "DEV_MODEL", "QA_MODEL"))
            )
        )
        for row in rows:
            defaults[row.key.casefold()] = row.value
    return defaults


async def _wait_for_task(
    core: dict[str, Any],
    task_id: uuid.UUID,
    *,
    timeout_seconds: int = 1800,
) -> tuple[Any, str | None]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        async with core["AsyncSessionLocal"]() as db:
            task = await db.get(core["Task"], task_id)
            if task is None:
                raise EvalError("Workflow task disappeared from the evaluation database.")
            if task.status in TERMINAL_TASK_STATUSES:
                return task, None
            if task.status == core["TaskStatus"].WAITING_APPROVAL.value:
                approval = await db.scalar(
                    core["select"](core["ApprovalRequest"])
                    .where(core["ApprovalRequest"].task_id == task_id)
                    .order_by(core["ApprovalRequest"].expires_at)
                )
                return task, approval.action_type if approval else None
        await asyncio.sleep(0.2)
    raise TimeoutError("Workflow exceeded the 30-minute per-task evaluation limit.")


def _changed_files(source: Path, base_commit: str) -> set[str]:
    names = set(
        filter(
            None,
            _git(source, "diff", "--name-only", f"{base_commit}..HEAD").splitlines(),
        )
    )
    status = _git(source, "status", "--porcelain=v1", "--untracked-files=all")
    for line in status.splitlines():
        if len(line) >= 4:
            names.add(line[3:])
    return names


def _eval_status(task: Any, approval_action: str | None) -> str:
    if task.status == "COMPLETED" and task.qa_status:
        return task.qa_status
    if task.status == "WAITING_APPROVAL" and approval_action == "BA_CLARIFICATION_REQUIRED":
        return "BA_CLARIFICATION_REQUIRED"
    return task.status


async def _collect_actual_result(
    core: dict[str, Any],
    task: Any,
    approval_action: str | None,
    task_spec: dict[str, Any],
    source: Path,
    base_commit: str,
    duration_ms: int,
) -> dict[str, Any]:
    async with core["AsyncSessionLocal"]() as db:
        usage = await db.execute(
            core["select"](
                core["func"].coalesce(core["func"].sum(core["UsageLog"].total_tokens), 0),
                core["func"].coalesce(
                    core["func"].sum(core["UsageLog"].estimated_cost_usd), 0
                ),
            ).where(core["UsageLog"].task_id == task.id)
        )
        total_tokens, cost = usage.one()
    status = _eval_status(task, approval_action)
    changed_files = _changed_files(source, base_commit)
    api_contract_present = task.api_contract_json is not None
    has_nonempty_api_contract = bool(
        isinstance(task.api_contract_json, dict)
        and task.api_contract_json.get("endpoints")
    )
    matched = status == task_spec["expected_status"]
    reasons = []
    if not matched:
        reasons.append(f"expected {task_spec['expected_status']}, got {status}")
    if task_spec["expect_api_contract"] and not has_nonempty_api_contract:
        matched = False
        reasons.append("expected a non-empty API contract")
    if task_spec["expect_no_file_changes"] and changed_files:
        matched = False
        reasons.append(f"expected no file changes, found {len(changed_files)}")
    if not reasons and status != task_spec["expected_status"]:
        reasons.append(f"unexpected workflow status {status}")
    failure_reason = (
        task.failure_reason
        or task.qa_summary
        or "; ".join(reasons)
    )
    return {
        "task_id": task_spec["id"],
        "category": task_spec["category"],
        "status": status,
        "expected_status": task_spec["expected_status"],
        "matched_expectation": matched,
        "retry_count": int(task.retry_count or 0),
        "total_tokens": int(total_tokens or 0),
        "estimated_cost_usd": float(cost or 0),
        "duration_ms": duration_ms,
        "changed_files_count": len(changed_files),
        "api_contract_present": api_contract_present,
        "failure_reason": "" if matched else str(failure_reason)[:1200],
    }


async def _collect_partial_result(
    core: dict[str, Any],
    runner: Any,
    task_id: uuid.UUID | None,
    source: Path | None,
    base_commit: str | None,
    result: dict[str, Any],
) -> None:
    if task_id is not None:
        try:
            async with core["AsyncSessionLocal"]() as db:
                task = await db.get(core["Task"], task_id)
                if task is not None:
                    result["retry_count"] = int(task.retry_count or 0)
                    result["api_contract_present"] = task.api_contract_json is not None
                    usage = await db.execute(
                        core["select"](
                            core["func"].coalesce(
                                core["func"].sum(core["UsageLog"].total_tokens), 0
                            ),
                            core["func"].coalesce(
                                core["func"].sum(
                                    core["UsageLog"].estimated_cost_usd
                                ),
                                0,
                            ),
                        ).where(core["UsageLog"].task_id == task_id)
                    )
                    total_tokens, cost = usage.one()
                    result["total_tokens"] = int(total_tokens or 0)
                    result["estimated_cost_usd"] = float(cost or 0)
        except Exception as exc:  # noqa: BLE001 - preserve the original task failure.
            result["failure_reason"] = (
                f"{result['failure_reason']}; partial metrics unavailable: {exc}"
            )[:1200]

        if result.get("api_contract_present") is not True:
            try:
                checkpoint_value = await _checkpoint_api_contract_present(runner, task_id)
                if checkpoint_value is not None:
                    result["api_contract_present"] = checkpoint_value
            except Exception as exc:  # noqa: BLE001 - preserve the original task failure.
                result["failure_reason"] = (
                    f"{result['failure_reason']}; checkpoint metrics unavailable: {exc}"
                )[:1200]

    if source is not None and base_commit is not None:
        try:
            result["changed_files_count"] = len(_changed_files(source, base_commit))
        except EvalError:
            result["changed_files_count"] = None


async def _checkpoint_api_contract_present(
    runner: Any,
    task_id: uuid.UUID,
) -> bool | None:
    graph = getattr(runner, "graph", None)
    if graph is None:
        return None
    snapshot = await graph.aget_state(
        {"configurable": {"thread_id": f"task-{task_id}"}}
    )
    values = getattr(snapshot, "values", None)
    if not isinstance(values, dict) or "api_contract" not in values:
        return None
    return values["api_contract"] is not None


async def run_workflow_tasks(
    tasks: list[dict[str, Any]],
    *,
    database_path: Path = RESULTS_DB,
    fixtures_root: Path = FIXTURES_DIR,
    notes: str = "",
    max_tokens: int | None = None,
    delay_seconds: float = 0,
    node_modules_path: Path | None = None,
    temp_dir_factory: Callable[..., Any] = tempfile.TemporaryDirectory,
) -> tuple[str, list[dict[str, Any]]]:
    if node_modules_path is not None and not node_modules_path.is_dir():
        raise EvalError(f"External node_modules directory does not exist: {node_modules_path}.")
    if not math.isfinite(delay_seconds) or delay_seconds < 0:
        raise EvalError("Delay between tasks must be a finite, non-negative number.")
    run_id = str(uuid.uuid4())
    results: list[dict[str, Any]] = []
    deferred_cleanup: list[Any] = []
    runner = None
    core = None
    original_environment = {
        key: os.environ.get(key)
        for key in (
            "DATABASE_URL",
            "WORKSPACE_ROOT",
            "MAX_CONCURRENT_TASKS",
            "MAX_CONCURRENT_LLM_REQUESTS",
            "MAX_TOKENS_PER_TASK",
            "CLEANUP_ENABLED",
            "REDIS_URL",
            "MINIO_ENDPOINT",
            "BROWSER_QA_BASE_URL",
            "BROWSER_QA_START_CMD",
            "LOG_LEVEL",
            "INTERNAL_API_TOKEN",
            "FERNET_SECRET_KEY",
        )
    }
    with tempfile.TemporaryDirectory(prefix="aiteam-eval-core-") as core_directory:
        core_root = Path(core_directory)
        environment = {
            "DATABASE_URL": f"sqlite+aiosqlite:///{(core_root / 'platform-core.db').as_posix()}",
            "WORKSPACE_ROOT": str(core_root / "workspace"),
            "MAX_CONCURRENT_TASKS": "1",
            "MAX_CONCURRENT_LLM_REQUESTS": "1",
            "CLEANUP_ENABLED": "false",
            "REDIS_URL": "",
            "MINIO_ENDPOINT": "",
            "BROWSER_QA_BASE_URL": "",
            "BROWSER_QA_START_CMD": "",
            "LOG_LEVEL": "ERROR",
            "INTERNAL_API_TOKEN": f"eval-{uuid.uuid4().hex}",
        }
        if max_tokens is not None:
            environment["MAX_TOKENS_PER_TASK"] = str(max_tokens)
        try:
            from cryptography.fernet import Fernet

            environment["FERNET_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
            os.environ.update(environment)
            core = _import_core()
            core["get_settings"].cache_clear()
            settings = core["get_settings"]()
            settings.max_concurrent_tasks = 1
            settings.max_concurrent_llm_requests = 1
            settings.cleanup_enabled = False
            async with core["engine"].begin() as connection:
                await connection.run_sync(core["Base"].metadata.create_all)

            runner = core["WorkflowRunner"].get()
            await runner.startup()
            models = await _read_run_models(core)
            _insert_run(database_path, run_id=run_id, notes=notes, models=models)
            for task_index, task_spec in enumerate(tasks):
                temporary = temp_dir_factory(prefix=f"aiteam-{task_spec['id'].lower()}-")
                started = time.perf_counter()
                timed_out = False
                task_result = {
                    "task_id": task_spec["id"],
                    "category": task_spec["category"],
                    "status": "ERROR",
                    "expected_status": task_spec["expected_status"],
                    "matched_expectation": False,
                    "retry_count": 0,
                    "total_tokens": 0,
                    "estimated_cost_usd": 0,
                    "duration_ms": 0,
                    "changed_files_count": None,
                    "api_contract_present": None,
                    "failure_reason": "",
                }
                task_id = None
                source = None
                base_commit = None
                try:
                    workspace_root = Path(temporary.name).resolve()
                    settings.workspace_root = workspace_root
                    project_code = f"eval-{task_spec['id'].lower()}-{uuid.uuid4().hex[:8]}"
                    project_root = workspace_root / project_code
                    source, base_commit = _initialize_fixture(
                        fixtures_root / task_spec["fixture"],
                        project_root,
                        node_modules_path,
                    )
                    async with core["AsyncSessionLocal"]() as db:
                        project = core["Project"](
                            code=project_code,
                            name=f"Eval {task_spec['id']}",
                            description="Temporary Lite benchmark project.",
                            autonomy_mode=task_spec["autonomy_mode"],
                            workspace_path=str(project_root),
                        )
                        db.add(project)
                        await db.flush()
                        task = core["Task"](
                            project_id=project.id,
                            title=f"{task_spec['id']} {task_spec['category']}",
                            description=task_spec["prompt"],
                            status=core["TaskStatus"].QUEUED.value,
                            autonomy_mode_override=task_spec["autonomy_mode"],
                            max_retries=task_spec["max_retries"],
                            plan_only=task_spec["plan_only"],
                        )
                        db.add(task)
                        await db.commit()
                        task_id = task.id
                        project_id = project.id
                        await core["ensure_default_agents"](db)
                    runner.schedule_start(task_id, None, project_id=str(project_id))
                    completed_task, approval_action = await _wait_for_task(core, task_id)
                    elapsed = int((time.perf_counter() - started) * 1000)
                    task_result = await _collect_actual_result(
                        core,
                        completed_task,
                        approval_action,
                        task_spec,
                        source,
                        base_commit,
                        elapsed,
                    )
                except TimeoutError as exc:
                    task_result["status"] = "TIMEOUT"
                    task_result["failure_reason"] = str(exc)[:1200]
                    task_result["duration_ms"] = int((time.perf_counter() - started) * 1000)
                    timed_out = True
                    await _collect_partial_result(
                        core, runner, task_id, source, base_commit, task_result
                    )
                except Exception as exc:  # noqa: BLE001 - record per-task failures in benchmark metrics.
                    task_result["failure_reason"] = str(exc)[:1200]
                    task_result["duration_ms"] = int((time.perf_counter() - started) * 1000)
                    await _collect_partial_result(
                        core, runner, task_id, source, base_commit, task_result
                    )
                finally:
                    try:
                        _store_result(database_path, run_id, task_result)
                        results.append(task_result)
                    finally:
                        if timed_out:
                            deferred_cleanup.append(temporary)
                        else:
                            temporary.cleanup()
                if timed_out:
                    break
                if delay_seconds and task_index < len(tasks) - 1:
                    await asyncio.sleep(delay_seconds)
        finally:
            try:
                if runner is not None:
                    await runner.shutdown()
            finally:
                try:
                    for temporary in deferred_cleanup:
                        temporary.cleanup()
                finally:
                    try:
                        if core is not None:
                            await core["engine"].dispose()
                            core["WorkflowRunner"]._instance = None
                    finally:
                        for key, value in original_environment.items():
                            if value is None:
                                os.environ.pop(key, None)
                            else:
                                os.environ[key] = value
    return run_id, results


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.compare:
            _print_comparison(compare_runs(args.db, *args.compare))
            return 0
        tasks = select_tasks(load_tasks(), args.only)
        if args.dry_run:
            run_id, results = run_dry_run(
                tasks,
                database_path=args.db,
                notes=args.notes,
            )
        else:
            run_id, results = asyncio.run(
                run_workflow_tasks(
                    tasks,
                    database_path=args.db,
                    notes=args.notes,
                    max_tokens=args.max_tokens,
                    delay_seconds=args.delay,
                    node_modules_path=args.node_modules,
                )
            )
        _print_run(run_id, results, dry_run=args.dry_run)
        return 0 if args.dry_run or all(row["matched_expectation"] for row in results) else 1
    except Exception as exc:  # noqa: BLE001 - keep CLI failures concise and explicit.
        print(f"Evaluation error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
