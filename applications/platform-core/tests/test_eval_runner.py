import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.run_eval import (
    _insert_run,
    _parse_args,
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
