import os
from pathlib import Path

import pytest

from app.core.config import Settings
from app.services.execution_broker import TestStatus
from app.services.local_qa_runner import LocalSubprocessQARunner


def _create_project(root: Path, test_body: str) -> Path:
    source = root / "sample-project" / "source"
    tests = source / "tests"
    tests.mkdir(parents=True)
    (tests / "test_sample.py").write_text(test_body, encoding="utf-8")
    return source


@pytest.mark.asyncio
async def test_local_runner_passes_only_after_pytest_succeeds(tmp_path, monkeypatch):
    source = _create_project(tmp_path, "def test_success():\n    assert 2 + 2 == 4\n")
    monkeypatch.setattr("app.services.local_qa_runner.shutil.which", lambda *args, **kwargs: None)
    runner = LocalSubprocessQARunner(
        Settings(workspace_root=tmp_path, local_qa_timeout_sec=10)
    )

    result = await runner.execute("sample-project")

    assert result.status is TestStatus.PASS
    assert result.exit_code == 0
    assert not (source / "tests" / "__pycache__").exists()


@pytest.mark.asyncio
async def test_local_runner_reports_timeout(tmp_path, monkeypatch):
    _create_project(
        tmp_path,
        "import time\n\ndef test_slow():\n    time.sleep(3)\n",
    )
    monkeypatch.setattr("app.services.local_qa_runner.shutil.which", lambda *args, **kwargs: None)
    runner = LocalSubprocessQARunner(
        Settings(workspace_root=tmp_path, local_qa_timeout_sec=1)
    )

    result = await runner.execute("sample-project")

    assert result.status is TestStatus.ERROR
    assert "timeout" in result.summary.lower()


def test_local_runner_filters_environment_to_whitelist(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-forward")
    monkeypatch.setenv("GEMINI_API_KEY", "do-not-forward")
    monkeypatch.setenv("GROQ_API_KEY", "do-not-forward")

    environment = LocalSubprocessQARunner._environment(source)

    assert set(environment) <= {"PATH", "SYSTEMROOT", "TEMP", "TMP", "PYTHONPATH"}
    assert environment["PYTHONPATH"] == str(source)
    assert not {"OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY"} & environment.keys()
    assert "do-not-forward" not in os.linesep.join(environment.values())


@pytest.mark.asyncio
async def test_local_runner_rejects_workspace_path_traversal(tmp_path):
    runner = LocalSubprocessQARunner(Settings(workspace_root=tmp_path))

    result = await runner.execute("..")

    assert result.status is TestStatus.UNVERIFIED
