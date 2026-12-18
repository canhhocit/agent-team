import asyncio
from dataclasses import dataclass, field
from enum import StrEnum
import os
from pathlib import Path
import re
import secrets
import tomllib
from typing import Protocol
from urllib.parse import quote

import httpx
import structlog
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from app.core.config import Settings, get_settings

logger = structlog.get_logger(__name__)
MAX_TEST_LOG_BYTES = 8000
ALLOWED_TEST_DEPENDENCIES = {
    "aiosqlite",
    "fastapi",
    "httpx",
    "pydantic",
    "pytest",
    "pytest-asyncio",
    "sqlalchemy",
    "uvicorn",
}
PROJECT_CODE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
REQUIREMENT_NAME_PATTERN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)")
MOUNT_CHECK_SCRIPT = (
    "import os,sys\n"
    "if not os.path.isfile('/workspace/'+sys.argv[1]):\n"
    " print('AITEAM_MOUNT_UNAVAILABLE', flush=True)\n"
    " raise SystemExit(78)\n"
    "print('AITEAM_MOUNT_OK', flush=True)\n"
    "import pytest\n"
    "raise SystemExit(pytest.main(['-q','-p','no:cacheprovider','--disable-warnings']))\n"
)


class TestStatus(StrEnum):
    __test__ = False

    PASS = "PASS"
    FAIL = "FAIL"
    UNVERIFIED = "UNVERIFIED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class TestExecutionResult:
    __test__ = False

    status: TestStatus
    summary: str
    logs: str = ""
    exit_code: int | None = None
    qa_profiles: dict[str, dict[str, str]] = field(default_factory=dict)


class TestExecutionBackend(Protocol):
    __test__ = False

    async def execute(self, project_code: str) -> TestExecutionResult: ...


class ExecutionBroker:
    """Runs the fixed Python test preset in an isolated Docker container."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._transport = transport
        self._semaphore = asyncio.Semaphore(self.settings.max_concurrent_sandboxes)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.settings.docker_proxy_url.rstrip("/"),
            timeout=float(self.settings.sandbox_timeout_sec + 30),
            transport=self._transport,
        )

    def _local_source(self, project_code: str) -> Path | None:
        if not PROJECT_CODE_PATTERN.fullmatch(project_code) or project_code in {".", ".."}:
            return None

        root = self.settings.workspace_root.resolve()
        source = (root / project_code / "source").resolve()
        if source == root or not source.is_relative_to(root) or not source.is_dir():
            return None
        return source

    @staticmethod
    def _dependency_names(source: Path) -> tuple[set[str] | None, str | None]:
        dependencies: set[str] = set()
        pyproject = source / "pyproject.toml"
        requirements_files = [
            source / "requirements.txt",
            source / "requirements-test.txt",
        ]
        has_pyproject = pyproject.is_file() and not pyproject.is_symlink()
        if has_pyproject:
            try:
                manifest = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as exc:
                return None, f"Could not read pyproject.toml: {exc}"
            project = manifest.get("project", {})
            if not isinstance(project, dict):
                return None, "The pyproject.toml project section is invalid."

            requires_python = project.get("requires-python")
            if requires_python:
                try:
                    supports_runner = Version("3.11") in SpecifierSet(requires_python)
                except (InvalidSpecifier, TypeError) as exc:
                    return None, f"Invalid requires-python declaration: {exc}"
                if not supports_runner:
                    return None, f"Project does not support the Python 3.11 test runner ({requires_python})."

            declared = project.get("dependencies", [])
            if not isinstance(declared, list):
                return None, "The pyproject.toml dependencies must be a list."
            optional = project.get("optional-dependencies", {})
            if not isinstance(optional, dict):
                return None, "The pyproject.toml optional-dependencies section is invalid."
            for group in ("test", "tests", "dev"):
                group_dependencies = optional.get(group, [])
                if not isinstance(group_dependencies, list):
                    return None, f"The pyproject.toml {group} dependencies must be a list."
                declared.extend(group_dependencies)
            for requirement in declared:
                match = REQUIREMENT_NAME_PATTERN.match(str(requirement).strip())
                if match is None:
                    return None, f"Unsupported dependency declaration: {requirement}"
                dependencies.add(match.group(1).lower().replace("_", "-"))

        for requirements in requirements_files:
            if not requirements.is_file() or requirements.is_symlink():
                continue
            try:
                lines = requirements.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                return None, f"Could not read {requirements.name}: {exc}"
            for line in lines:
                requirement = line.partition("#")[0].strip()
                if not requirement:
                    continue
                match = REQUIREMENT_NAME_PATTERN.match(requirement)
                if match is None or requirement.startswith(("-", ".")):
                    return None, f"Unsupported requirement in {requirements.name}: {requirement}"
                dependencies.add(match.group(1).lower().replace("_", "-"))

        if not has_pyproject and not any(
            path.is_file() and not path.is_symlink() for path in requirements_files
        ):
            return None, "No pyproject.toml or requirements manifest was found."
        unsupported = dependencies - ALLOWED_TEST_DEPENDENCIES
        if unsupported:
            return None, f"Dependencies are outside the prebuilt test image: {', '.join(sorted(unsupported))}."
        if "fastapi" not in dependencies:
            return None, "The supported FastAPI test stack was not declared."
        return dependencies, None

    @staticmethod
    def _has_tests(source: Path) -> bool:
        ignored = {".git", ".venv", ".venv-lite", "__pycache__", "node_modules"}
        for current, directories, filenames in os.walk(source, followlinks=False):
            current_path = Path(current)
            directories[:] = [
                directory
                for directory in directories
                if directory not in ignored and not (current_path / directory).is_symlink()
            ]
            if any(name.startswith("test_") or name.endswith("_test.py") for name in filenames):
                return True
        return False

    @staticmethod
    async def _read_logs(client: httpx.AsyncClient, container_id: str) -> str:
        content = bytearray()
        async with client.stream(
            "GET",
            f"/containers/{container_id}/logs",
            params={"stdout": "true", "stderr": "true"},
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                remaining = MAX_TEST_LOG_BYTES - len(content)
                content.extend(chunk[:remaining])
                if len(content) >= MAX_TEST_LOG_BYTES:
                    break
        return content.decode("utf-8", errors="replace")

    @staticmethod
    def _host_source(host_root: str, project_code: str) -> str | None:
        root = host_root.strip()
        if root.startswith("/"):
            root = root.rstrip("/") or "/"
            separator = "/"
        elif re.match(r"^[A-Za-z]:[\\/]", root):
            root = root.rstrip("/\\")
            if len(root) == 2:
                root += "\\"
            separator = "\\"
        else:
            return None
        prefix = "" if root.endswith(separator) else separator
        return f"{root}{prefix}{project_code}{separator}source"

    async def execute(self, project_code: str) -> TestExecutionResult:
        source = self._local_source(project_code)
        if source is None:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "The project source directory is missing or invalid.",
            )
        if not self._has_tests(source):
            return TestExecutionResult(TestStatus.UNVERIFIED, "No Python test suite was found.")

        _, manifest_error = self._dependency_names(source)
        if manifest_error:
            return TestExecutionResult(TestStatus.UNVERIFIED, manifest_error)
        if not self.settings.sandbox_enabled:
            return TestExecutionResult(TestStatus.UNVERIFIED, "Isolated test execution is disabled.")
        if not self.settings.docker_proxy_url:
            return TestExecutionResult(TestStatus.UNVERIFIED, "Docker test backend is not configured.")

        host_source = self._host_source(self.settings.sandbox_host_workspace_root, project_code)
        if host_source is None:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "SANDBOX_HOST_WORKSPACE_ROOT must be an absolute path visible to the Docker daemon.",
            )

        marker_name = f".aiteam-mount-{secrets.token_hex(12)}"
        marker_path = source / marker_name
        try:
            marker_path.write_text("aiteam-mount-check", encoding="ascii")
        except OSError as exc:
            return TestExecutionResult(TestStatus.UNVERIFIED, f"Could not prepare the workspace mount check: {exc}")
        try:
            return await self._run_container(project_code, host_source, marker_name)
        finally:
            marker_path.unlink(missing_ok=True)

    async def _run_container(
        self,
        project_code: str,
        host_source: str,
        marker_name: str,
    ) -> TestExecutionResult:
        container_id: str | None = None
        result: TestExecutionResult | None = None
        cleanup_error: str | None = None

        async with self._semaphore:
            async with self._client() as client:
                memory_bytes = self.settings.sandbox_memory_mb * 1024 * 1024
                cpu_count = self.settings.sandbox_cpu_count
                try:
                    info_response = await client.get("/info")
                    info_response.raise_for_status()
                    info = info_response.json()
                    daemon_memory = int(info["MemTotal"])
                    daemon_cpus = int(info["NCPU"])
                except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                    return TestExecutionResult(
                        TestStatus.UNVERIFIED,
                        f"Docker resource preflight is unavailable: {exc}",
                    )

                required_memory = memory_bytes + 256 * 1024 * 1024
                if daemon_memory < required_memory or daemon_cpus < cpu_count:
                    return TestExecutionResult(
                        TestStatus.UNVERIFIED,
                        "Docker host is below the test resource budget "
                        f"({daemon_memory // (1024 * 1024)} MiB, {daemon_cpus} CPUs reported; "
                        f"{required_memory // (1024 * 1024)} MiB and {cpu_count} CPUs required).",
                    )

                try:
                    image_path = quote(self.settings.sandbox_image, safe="")
                    image_response = await client.get(f"/images/{image_path}/json")
                except httpx.HTTPError as exc:
                    return TestExecutionResult(
                        TestStatus.UNVERIFIED,
                        f"Docker is unavailable: {exc}",
                    )

                if image_response.status_code == 404:
                    return TestExecutionResult(
                        TestStatus.UNVERIFIED,
                        f"Prebuilt test image '{self.settings.sandbox_image}' is not available locally.",
                    )
                if image_response.status_code >= 400:
                    return TestExecutionResult(
                        TestStatus.ERROR,
                        f"Docker image preflight failed: {image_response.text[:500]}",
                    )

                container_spec = {
                    "Image": self.settings.sandbox_image,
                    "Cmd": ["python", "-c", MOUNT_CHECK_SCRIPT, marker_name],
                    "WorkingDir": "/workspace",
                    "User": "10001:10001",
                    "Tty": True,
                    "NetworkDisabled": True,
                    "Env": [
                        "DATABASE_URL=sqlite+aiosqlite:////tmp/aiteam-test.db",
                        "HOME=/tmp",
                        "PIP_NO_INDEX=1",
                        "PYTHONDONTWRITEBYTECODE=1",
                        "TMPDIR=/tmp",
                    ],
                    "HostConfig": {
                        "NetworkMode": "none",
                        "Mounts": [
                            {
                                "Type": "bind",
                                "Source": host_source,
                                "Target": "/workspace",
                                "ReadOnly": True,
                            }
                        ],
                        "Memory": memory_bytes,
                        "MemorySwap": memory_bytes,
                        "NanoCpus": int(cpu_count * 1_000_000_000),
                        "PidsLimit": 128,
                        "ReadonlyRootfs": True,
                        "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=128m"},
                        "CapDrop": ["ALL"],
                        "SecurityOpt": ["no-new-privileges:true"],
                    },
                }

                try:
                    create_response = await client.post("/containers/create", json=container_spec)
                    if create_response.status_code >= 400:
                        return TestExecutionResult(
                            TestStatus.UNVERIFIED,
                            f"Docker could not create the test container or mount the workspace: "
                            f"{create_response.text[:500]}",
                        )
                    container_id = create_response.json()["Id"]
                    await self._execute_container(client, container_id)
                    wait_response = await client.post(
                        f"/containers/{container_id}/wait",
                        timeout=float(self.settings.sandbox_timeout_sec),
                    )
                    wait_response.raise_for_status()
                    exit_code = int(wait_response.json()["StatusCode"])
                    logs = await self._read_logs(client, container_id)
                    if "AITEAM_MOUNT_UNAVAILABLE" in logs:
                        result = TestExecutionResult(
                            TestStatus.UNVERIFIED,
                            "Docker could not access the configured workspace mount.",
                            logs,
                            exit_code,
                        )
                    elif exit_code == 5:
                        result = TestExecutionResult(
                            TestStatus.UNVERIFIED,
                            "pytest did not collect any tests.",
                            logs,
                            exit_code,
                        )
                    elif exit_code == 0:
                        result = TestExecutionResult(TestStatus.PASS, "Python test suite passed.", logs, exit_code)
                    else:
                        result = TestExecutionResult(
                            TestStatus.FAIL,
                            f"Python test suite failed with exit code {exit_code}.",
                            logs,
                            exit_code,
                        )
                except httpx.TimeoutException:
                    result = TestExecutionResult(
                        TestStatus.FAIL,
                        f"Python test suite exceeded the {self.settings.sandbox_timeout_sec}s timeout.",
                        exit_code=124,
                    )
                except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                    result = TestExecutionResult(TestStatus.ERROR, f"Docker test execution failed: {exc}")
                finally:
                    if container_id is not None:
                        try:
                            delete_response = await client.delete(
                                f"/containers/{container_id}",
                                params={"force": "true"},
                            )
                            if delete_response.status_code >= 400 and delete_response.status_code != 404:
                                cleanup_error = delete_response.text[:500]
                        except httpx.HTTPError as exc:
                            cleanup_error = str(exc)

        if cleanup_error:
            logger.error("test_container_cleanup_failed", project_code=project_code, error=cleanup_error)
            return TestExecutionResult(
                TestStatus.ERROR,
                f"Test result is inconclusive because the container could not be removed: {cleanup_error}",
                result.logs if result else "",
                result.exit_code if result else None,
            )
        return result or TestExecutionResult(TestStatus.ERROR, "Docker test execution returned no result.")

    async def _execute_container(self, client: httpx.AsyncClient, container_id: str) -> None:
        start_response = await client.post(f"/containers/{container_id}/start")
        start_response.raise_for_status()
