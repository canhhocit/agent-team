import asyncio
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from app.core.config import Settings, get_settings
from app.services.execution_broker import (
    ExecutionBroker,
    MAX_TEST_LOG_BYTES,
    PROJECT_CODE_PATTERN,
    TestExecutionResult,
    TestStatus,
)

MAX_STATIC_CHECK_FILES = 256


class LocalSubprocessQARunner:
    """Runs bounded static checks and pytest using the shared Lite Python environment."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._semaphore = asyncio.Semaphore(1)

    def _local_source(self, project_code: str) -> Path | None:
        if not PROJECT_CODE_PATTERN.fullmatch(project_code) or project_code in {".", ".."}:
            return None

        root = self.settings.workspace_root.resolve()
        source = (root / project_code / "source").resolve()
        if source == root or not source.is_relative_to(root) or not source.is_dir():
            return None
        return source

    @staticmethod
    def _environment(source: Path) -> dict[str, str]:
        allowed = ("PATH", "SYSTEMROOT", "TEMP", "TMP")
        environment = {key: os.environ[key] for key in allowed if key in os.environ}
        environment["PYTHONPATH"] = str(source)
        return environment

    @staticmethod
    def _run(
        command: list[str],
        *,
        cwd: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> subprocess.CompletedProcess[str]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, timeout=0)
        return subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=remaining,
            check=False,
        )

    def _changed_python_files(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> list[Path]:
        try:
            result = self._run(
                ["git", "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "HEAD"],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )
        except FileNotFoundError:
            result = None

        if result is not None and result.returncode == 0:
            candidates = [
                source / name for name in result.stdout.splitlines() if name.endswith(".py")
            ]
        else:
            ignored = {".git", ".venv", ".venv-lite", "__pycache__", "node_modules"}
            candidates = []
            for current, directories, filenames in os.walk(source, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    name
                    for name in directories
                    if name not in ignored and not (current_path / name).is_symlink()
                ]
                candidates.extend(
                    current_path / name for name in filenames if name.endswith(".py")
                )

        files: list[Path] = []
        for candidate in candidates:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved.is_relative_to(source):
                files.append(resolved)
        if len(files) > MAX_STATIC_CHECK_FILES:
            raise ValueError(
                f"Static fallback is limited to {MAX_STATIC_CHECK_FILES} changed Python files."
            )
        return files

    def _static_check(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> subprocess.CompletedProcess[str] | None:
        ruff = shutil.which("ruff", path=environment.get("PATH"))
        if ruff:
            return self._run(
                [ruff, "check", "--no-cache", "."],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )

        files = self._changed_python_files(source, environment, deadline)
        if not files:
            return None

        with tempfile.TemporaryDirectory(prefix=".aiteam-qa-", dir=source) as temp_dir:
            temp_root = Path(temp_dir)
            copies: list[str] = []
            for index, file_path in enumerate(files):
                name = f"{index:03d}_{file_path.name}"
                copy_path = temp_root / name
                copy_path.write_bytes(file_path.read_bytes())
                copies.append(str(copy_path))
            return self._run(
                [sys.executable, "-m", "py_compile", *copies],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )

    @staticmethod
    def _format_logs(*outputs: str) -> str:
        chunks: list[bytes] = []
        remaining = MAX_TEST_LOG_BYTES
        for output in outputs:
            if not output or not output.strip() or remaining <= 0:
                continue
            separator = b"\n" if chunks else b""
            chunks.append(separator)
            remaining -= len(separator)
            chunk = output.strip().encode("utf-8", errors="replace")[:remaining]
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")

    def _execute_sync(self, project_code: str) -> TestExecutionResult:
        source = self._local_source(project_code)
        if source is None:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "The project source directory is missing or outside the configured workspace.",
            )
        if not importlib.util.find_spec("pytest"):
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "pytest is not installed in the shared Python environment.",
            )
        if not ExecutionBroker._has_tests(source):
            return TestExecutionResult(TestStatus.UNVERIFIED, "No pytest test files were found.")

        environment = self._environment(source)
        deadline = time.monotonic() + self.settings.local_qa_timeout_sec
        logs: list[str] = []
        static_failed = False
        try:
            static_result = self._static_check(source, environment, deadline)
            if static_result is not None:
                logs.extend((static_result.stdout, static_result.stderr))
                static_failed = static_result.returncode != 0

            pytest_result = self._run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "-p",
                    "no:cacheprovider",
                ],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )
            logs.extend((pytest_result.stdout, pytest_result.stderr))
        except subprocess.TimeoutExpired:
            return TestExecutionResult(
                TestStatus.ERROR,
                f"Local QA exceeded its {self.settings.local_qa_timeout_sec}-second timeout.",
                self._format_logs(*logs),
            )
        except (OSError, ValueError) as exc:
            return TestExecutionResult(
                TestStatus.ERROR,
                f"Local QA could not run: {exc}",
                self._format_logs(*logs),
            )

        output = self._format_logs(*logs)
        if pytest_result.returncode == 5:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "pytest found no tests to run.",
                output,
                pytest_result.returncode,
            )
        if pytest_result.returncode not in {0, 1}:
            return TestExecutionResult(
                TestStatus.ERROR,
                f"pytest could not complete successfully (exit code {pytest_result.returncode}).",
                output,
                pytest_result.returncode,
            )
        if pytest_result.returncode != 0 or static_failed:
            return TestExecutionResult(
                TestStatus.FAIL,
                "Local static check or pytest reported a failure.",
                output,
                pytest_result.returncode,
            )
        return TestExecutionResult(
            TestStatus.PASS,
            "Static check and pytest completed successfully.",
            output,
            pytest_result.returncode,
        )

    async def execute(self, project_code: str) -> TestExecutionResult:
        async with self._semaphore:
            return await asyncio.to_thread(self._execute_sync, project_code)
