import sqlite3
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.run_eval import (
    _checkpoint_api_contract_present,
    _insert_run,
    _parse_args,
    _result_connection,
    _store_result,
    compare_runs,
    load_tasks,
    run_dry_run,
)


def test_eval_delay_argument_defaults_and_validates():
    assert _parse_args(["--dry-run", "--all"]).delay == 0
    assert _parse_args(["--only", "E01", "--delay", "3"]).delay == 3
    assert _parse_args(["--only", "E01", "--delay", "5.5"]).delay == 5.5


def test_tasks_catalog_has_ten_valid_benchmark_tasks():
    tasks = load_tasks()
    assert [task["id"] for task in tasks] == [f"E{number:02d}" for number in range(1, 11)]
    required = {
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
    assert all(set(task) == required for task in tasks)


def test_dry_run_records_results_and_cleans_each_fixture(tmp_path):
    database_path = tmp_path / "eval-results.db"
    temporary_paths = []

    def tracked_tempdir(**kwargs):
        temporary = tempfile.TemporaryDirectory(dir=tmp_path, **kwargs)
        temporary_paths.append(Path(temporary.name))
        return temporary

    run_id, results = run_dry_run(
        load_tasks(),
        database_path=database_path,
        temp_dir_factory=tracked_tempdir,
    )

    assert len(results) == 10
    assert all(result["status"] == "DRY_RUN" for result in results)
    assert all(not path.exists() for path in temporary_paths)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert connection.execute(
            "SELECT count(*) FROM eval_results WHERE run_id = ?", (run_id,)
        ).fetchone()[0] == 10
        assert connection.execute(
            "SELECT count(*) FROM eval_results "
            "WHERE run_id = ? AND matched_expectation IS NULL",
            (run_id,),
        ).fetchone()[0] == 10


def test_compare_calculates_deltas_and_detects_regression(tmp_path):
    database_path = tmp_path / "compare.db"
    _insert_run(database_path, run_id="run-a", notes="baseline")
    _insert_run(database_path, run_id="run-b", notes="candidate")
    for run_id, rows in (
        (
            "run-a",
            [
                ("E01", "PASS", True, 0, 100, 1000),
                ("E02", "FAIL", False, 0, 300, 3000),
            ],
        ),
        (
            "run-b",
            [
                ("E01", "FAIL", False, 0, 200, 2000),
                ("E02", "PASS", True, 1, 400, 4000),
            ],
        ),
    ):
        for task_id, status, matched, retries, tokens, duration in rows:
            _store_result(
                database_path,
                run_id,
                {
                    "task_id": task_id,
                    "category": "unit",
                    "status": status,
                    "expected_status": "PASS",
                    "matched_expectation": matched,
                    "retry_count": retries,
                    "total_tokens": tokens,
                    "estimated_cost_usd": 0.01,
                    "duration_ms": duration,
                    "changed_files_count": 1,
                    "failure_reason": "",
                },
            )

    result = compare_runs(database_path, "run-a", "run-b")

    assert result["deltas"]["pass_rate"] == 0
    assert result["deltas"]["first_pass_rate"] == -0.5
    assert result["deltas"]["avg_tokens"] == 100
    assert result["deltas"]["avg_duration_ms"] == 1000
    assert {
        (change["task_id"], change["from"], change["to"], change["regression"])
        for change in result["status_changes"]
    } == {
        ("E01", "PASS", "FAIL", True),
        ("E02", "FAIL", "PASS", False),
    }


def test_result_schema_migrates_and_keeps_partial_metrics_nullable(tmp_path):
    database_path = tmp_path / "legacy-results.db"
    with sqlite3.connect(database_path) as connection:
        connection.executescript(
            """
            CREATE TABLE eval_runs (
                id TEXT PRIMARY KEY, git_commit TEXT NOT NULL, ba_model TEXT NOT NULL,
                dev_model TEXT NOT NULL, qa_model TEXT NOT NULL, notes TEXT NOT NULL,
                started_at TEXT NOT NULL, pass_rate REAL, first_pass_rate REAL,
                avg_tokens REAL, avg_duration_ms REAL
            );
            CREATE TABLE eval_results (
                run_id TEXT NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL, category TEXT NOT NULL, status TEXT NOT NULL,
                expected_status TEXT NOT NULL, matched_expectation INTEGER,
                retry_count INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_cost_usd REAL NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
                changed_files_count INTEGER NOT NULL DEFAULT 0,
                failure_reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (run_id, task_id)
            );
            INSERT INTO eval_runs (id, git_commit, ba_model, dev_model, qa_model, notes, started_at)
            VALUES ('legacy', 'commit', 'ba', 'dev', 'qa', '', 'now');
            INSERT INTO eval_results (
                run_id, task_id, category, status, expected_status,
                changed_files_count, failure_reason
            ) VALUES ('legacy', 'E01', 'unit', 'FAIL', 'PASS', 0, 'old failure');
            """
        )

    with _result_connection(database_path) as connection:
        migrated = connection.execute(
            "SELECT changed_files_count, api_contract_present, failure_reason "
            "FROM eval_results WHERE run_id = 'legacy' AND task_id = 'E01'"
        ).fetchone()
        changed_count = next(
            row for row in connection.execute("PRAGMA table_info(eval_results)")
            if row["name"] == "changed_files_count"
        )
    assert tuple(migrated) == (0, None, "old failure")
    assert changed_count["notnull"] == 0

    _store_result(
        database_path,
        "legacy",
        {
            "task_id": "E02",
            "category": "unit",
            "status": "ERROR",
            "expected_status": "PASS",
            "matched_expectation": False,
            "changed_files_count": None,
            "api_contract_present": True,
            "failure_reason": "stopped after contract generation",
        },
    )
    with sqlite3.connect(database_path) as connection:
        partial = connection.execute(
            "SELECT changed_files_count, api_contract_present FROM eval_results "
            "WHERE run_id = 'legacy' AND task_id = 'E02'"
        ).fetchone()
    assert partial == (None, 1)


async def test_partial_eval_can_read_api_contract_from_workflow_checkpoint():
    task_id = uuid.uuid4()

    class FakeGraph:
        async def aget_state(self, config):
            assert config["configurable"]["thread_id"] == f"task-{task_id}"
            return SimpleNamespace(
                values={"api_contract": {"endpoints": [{"path": "/items"}]}}
            )

    runner = SimpleNamespace(graph=FakeGraph())
    assert await _checkpoint_api_contract_present(runner, task_id) is True
