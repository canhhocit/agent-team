import configparser
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from app.core.config import Settings
from app.services.execution_broker import TestStatus
from app.services.local_qa_runner import LocalSubprocessQARunner
from app.services.qa_profiles import QAProfile, detect_qa_profile


def test_qa_profile_detection_python_node_and_mixed(tmp_path):
    python_project = tmp_path / "python"
    python_project.mkdir()
    (python_project / "main.py").write_text("value = 1\n", encoding="utf-8")
    node_project = tmp_path / "node"
    node_project.mkdir()
    (node_project / "package.json").write_text("{}", encoding="utf-8")
    mixed_project = tmp_path / "mixed"
    mixed_project.mkdir()
    (mixed_project / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (mixed_project / "package.json").write_text("{}", encoding="utf-8")

    assert detect_qa_profile(python_project) is QAProfile.PYTHON
    assert detect_qa_profile(node_project) is QAProfile.NODE_TS
    assert detect_qa_profile(mixed_project) is QAProfile.MIXED_FULLSTACK


def test_qa_profile_detection_static_html(tmp_path):
    static_project = tmp_path / "static"
    static_project.mkdir()
    (static_project / "index.html").write_text(
        "<!doctype html><html lang='vi'><head><title>Demo</title></head><body></body></html>",
        encoding="utf-8",
    )

    assert detect_qa_profile(static_project) is QAProfile.STATIC_HTML


@pytest.mark.asyncio
async def test_static_html_profile_passes_self_contained_responsive_page(tmp_path):
    source = tmp_path / "demo" / "source"
    source.mkdir(parents=True)
    (source / "index.html").write_text(
        """<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Trang chữ ký số</title>
  <style>@media (max-width: 600px) { body { padding: 1rem; } }</style>
</head>
<body>
  <main id="main"><h1>Chữ ký số</h1><a href="#main">Xem thêm</a></main>
</body>
</html>
""",
        encoding="utf-8",
    )
    runner = LocalSubprocessQARunner(Settings(_env_file=None, workspace_root=tmp_path))

    result = await runner.execute("demo")

    assert result.status is TestStatus.PASS
    assert "responsive viewport/CSS" in result.summary


@pytest.mark.asyncio
async def test_static_html_profile_fails_broken_links_and_remote_assets(tmp_path):
    source = tmp_path / "demo" / "source"
    source.mkdir(parents=True)
    (source / "index.html").write_text(
        """<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Demo</title>
  <link rel="stylesheet" href="https://example.test/site.css">
  <style>@media (max-width: 600px) { body { padding: 1rem; } }</style>
</head>
<body><h1>Demo</h1><a href="#missing">Broken</a><button onclick="doSomething()">Do</button></body>
</html>
""",
        encoding="utf-8",
    )
    runner = LocalSubprocessQARunner(Settings(_env_file=None, workspace_root=tmp_path))

    result = await runner.execute("demo")

    assert result.status is TestStatus.FAIL
    assert "unresolved in-page" in result.logs
    assert "external asset dependencies" in result.logs
    assert "inline event handlers" in result.logs


@pytest.mark.asyncio
async def test_node_profile_is_unverified_without_local_node_modules(tmp_path, monkeypatch):
    source = tmp_path / "demo" / "source"
    source.mkdir(parents=True)
    (source / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )
    runner = LocalSubprocessQARunner(Settings(_env_file=None, workspace_root=tmp_path))
    monkeypatch.setattr(
        runner,
        "_run",
        lambda *args, **kwargs: pytest.fail("No command should run without node_modules"),
    )

    result = await runner.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert "node_modules is missing" in result.summary


def test_migration_check_uses_and_removes_temporary_sqlite_database(tmp_path, monkeypatch):
    source = tmp_path / "source"
    migration_dir = source / "alembic" / "versions"
    migration_dir.mkdir(parents=True)
    (source / "alembic.ini").write_text(
        "[alembic]\nscript_location = %(here)s/alembic\n",
        encoding="utf-8",
    )
    (migration_dir / "v1.py").write_text("# migration\n", encoding="utf-8")
    runner = LocalSubprocessQARunner(Settings(_env_file=None, workspace_root=tmp_path))
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        "app.services.local_qa_runner.importlib.util.find_spec",
        lambda name: object() if name == "alembic" else real_find_spec(name),
    )
    observed = {}

    def fake_run(command, **kwargs):
        config_path = Path(command[command.index("-c") + 1])
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(config_path, encoding="utf-8")
        observed["config_path"] = config_path
        observed["database_url"] = parser.get("alembic", "sqlalchemy.url")
        observed["env_database_url"] = kwargs["environment"]["DATABASE_URL"]
        return subprocess.CompletedProcess(command, 0, "migration succeeded", "")

    monkeypatch.setattr(runner, "_run", fake_run)
    live_database = tmp_path / "live.db"
    result = runner._run_migration_check(
        source,
        {"PATH": os.environ.get("PATH", "")},
        time.monotonic() + 10,
    )

    assert result.status is TestStatus.PASS
    assert observed["database_url"] == observed["env_database_url"]
    assert observed["database_url"].startswith("sqlite+aiosqlite:///")
    temp_database = Path(observed["database_url"].removeprefix("sqlite+aiosqlite:///"))
    assert "aiteam-migration-qa-" in str(temp_database)
    assert not observed["config_path"].exists()
    assert not temp_database.exists()
    assert not live_database.exists()


def test_qa_environment_excludes_provider_keys(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "never-forward")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "never-forward")

    environment = LocalSubprocessQARunner._environment(source)

    assert set(environment) <= {"PATH", "SYSTEMROOT", "TEMP", "TMP", "PYTHONPATH"}
    assert environment["PYTHONPATH"] == str(source)
    assert "never-forward" not in "\n".join(environment.values())


@pytest.mark.asyncio
async def test_changed_file_timeout_returns_error_instead_of_silent_empty_list(tmp_path, monkeypatch):
    source = tmp_path / "demo" / "source"
    (source / "node_modules" / ".bin").mkdir(parents=True)
    (source / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )
    runner = LocalSubprocessQARunner(Settings(_env_file=None, workspace_root=tmp_path))

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["git", "status"], timeout=1)

    monkeypatch.setattr(runner, "_changed_paths", timeout)

    result = await runner.execute("demo")

    assert result.status is TestStatus.ERROR
    assert "Git timed out" in result.summary
