import json
from pathlib import Path

import httpx
import pytest

from app.core.config import Settings
from app.services.execution_broker import ExecutionBroker, TestStatus


def _project(source: Path, *, manifest: str | None = None, tests: bool = True) -> None:
    source.mkdir(parents=True)
    if manifest is not None:
        (source / "pyproject.toml").write_text(manifest, encoding="utf-8")
    if tests:
        (source / "tests").mkdir()
        (source / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")


def _settings(root: Path) -> Settings:
    return Settings(
        _env_file=None,
        workspace_root=root,
        sandbox_enabled=True,
        docker_proxy_url="http://docker",
        sandbox_image="aiteam-python311-test:local",
        sandbox_host_workspace_root=str(root),
        sandbox_memory_mb=512,
        sandbox_cpu_count=0.5,
    )


def _docker_handler(exit_code: int, logs: str, captured: dict, deleted: list[str]):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/info":
            return httpx.Response(200, json={"MemTotal": 8 * 1024**3, "NCPU": 8})
        if request.method == "GET" and request.url.path.startswith("/images/"):
            return httpx.Response(200, json={"Id": "test-image"})
        if request.method == "POST" and request.url.path == "/containers/create":
            captured.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"Id": "test-container"})
        if request.method == "POST" and request.url.path == "/containers/test-container/start":
            return httpx.Response(204)
        if request.method == "POST" and request.url.path == "/containers/test-container/wait":
            return httpx.Response(200, json={"StatusCode": exit_code})
        if request.method == "GET" and request.url.path == "/containers/test-container/logs":
            return httpx.Response(200, text=logs)
        if request.method == "DELETE" and request.url.path == "/containers/test-container":
            deleted.append("test-container")
            return httpx.Response(204)
        return httpx.Response(404)

    return handle


async def test_runner_passes_only_from_zero_exit_and_uses_hardened_limits(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(
        source,
        manifest='[project]\nname="demo"\nversion="0.1.0"\ndependencies=["fastapi"]\n',
    )
    captured: dict = {}
    deleted: list[str] = []
    broker = ExecutionBroker(
        settings=_settings(tmp_path),
        transport=httpx.MockTransport(
            _docker_handler(0, "AITEAM_MOUNT_OK\n2 passed", captured, deleted)
        ),
    )

    result = await broker.execute("demo")

    assert result.status is TestStatus.PASS
    assert result.exit_code == 0
    assert "2 passed" in result.logs
    assert deleted == ["test-container"]
    assert captured["NetworkDisabled"] is True
    assert captured["HostConfig"]["NetworkMode"] == "none"
    assert captured["User"] == "10001:10001"
    assert captured["HostConfig"]["Mounts"][0]["ReadOnly"] is True
    assert captured["HostConfig"]["Mounts"][0]["Source"] == str(source)
    assert captured["HostConfig"]["Memory"] == 512 * 1024 * 1024
    assert captured["HostConfig"]["NanoCpus"] == 500_000_000
    assert captured["HostConfig"]["CapDrop"] == ["ALL"]
    assert captured["HostConfig"]["ReadonlyRootfs"] is True
    assert not list(source.glob(".aiteam-mount-*"))


async def test_nonzero_process_exit_is_fail_and_container_is_removed(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')
    deleted: list[str] = []
    broker = ExecutionBroker(
        settings=_settings(tmp_path),
        transport=httpx.MockTransport(
            _docker_handler(1, "AITEAM_MOUNT_OK\n1 failed", {}, deleted)
        ),
    )

    result = await broker.execute("demo")

    assert result.status is TestStatus.FAIL
    assert result.exit_code == 1
    assert deleted == ["test-container"]


@pytest.mark.parametrize(
    ("manifest", "tests", "expected_reason"),
    [
        (None, True, "manifest"),
        ('[project]\nname="demo"\ndependencies=["fastapi", "requests"]\n', True, "outside"),
        (
            '[project]\nname="demo"\nrequires-python=">=3.12"\ndependencies=["fastapi"]\n',
            True,
            "does not support the Python 3.11",
        ),
        ('[project]\nname="demo"\ndependencies=["fastapi"]\n', False, "No Python test suite"),
    ],
)
async def test_missing_or_unsupported_test_inputs_are_unverified(
    tmp_path: Path,
    manifest: str | None,
    tests: bool,
    expected_reason: str,
):
    source = tmp_path / "demo" / "source"
    _project(source, manifest=manifest, tests=tests)
    broker = ExecutionBroker(settings=_settings(tmp_path))

    result = await broker.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert expected_reason.lower() in result.summary.lower()


async def test_missing_prebuilt_image_is_unverified_without_starting_container(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/info":
            return httpx.Response(200, json={"MemTotal": 8 * 1024**3, "NCPU": 8})
        return httpx.Response(404, text="image not found")

    broker = ExecutionBroker(settings=_settings(tmp_path), transport=httpx.MockTransport(handler))

    result = await broker.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert "not available locally" in result.summary
    assert calls[-1].startswith("/images/")


async def test_unavailable_workspace_mount_is_unverified_and_cleaned_up(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')
    deleted: list[str] = []
    broker = ExecutionBroker(
        settings=_settings(tmp_path),
        transport=httpx.MockTransport(
            _docker_handler(78, "AITEAM_MOUNT_UNAVAILABLE", {}, deleted)
        ),
    )

    result = await broker.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert "workspace mount" in result.summary
    assert deleted == ["test-container"]


async def test_pytest_no_collection_is_unverified(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')
    deleted: list[str] = []
    broker = ExecutionBroker(
        settings=_settings(tmp_path),
        transport=httpx.MockTransport(
            _docker_handler(5, "AITEAM_MOUNT_OK\nno tests ran in 0.01s", {}, deleted)
        ),
    )

    result = await broker.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert "did not collect any tests" in result.summary
    assert deleted == ["test-container"]


async def test_disabled_runner_is_unverified(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')
    settings = _settings(tmp_path)
    settings.sandbox_enabled = False
    broker = ExecutionBroker(settings=settings)

    result = await broker.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert "disabled" in result.summary.lower()


async def test_docker_connectivity_failure_is_unverified(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')

    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("proxy unavailable")

    broker = ExecutionBroker(settings=_settings(tmp_path), transport=httpx.MockTransport(handler))

    result = await broker.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert "Docker resource preflight is unavailable" in result.summary


async def test_runner_api_error_is_error_and_container_is_removed(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')
    deleted: list[str] = []
    base_handler = _docker_handler(0, "AITEAM_MOUNT_OK", {}, deleted)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/test-container/logs":
            return httpx.Response(500, text="Docker logs failed")
        return base_handler(request)

    broker = ExecutionBroker(settings=_settings(tmp_path), transport=httpx.MockTransport(handler))

    result = await broker.execute("demo")

    assert result.status is TestStatus.ERROR
    assert "Docker test execution failed" in result.summary
    assert deleted == ["test-container"]


async def test_insufficient_docker_resources_are_unverified(tmp_path: Path):
    source = tmp_path / "demo" / "source"
    _project(source, manifest='[project]\nname="demo"\ndependencies=["fastapi"]\n')

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info":
            return httpx.Response(200, json={"MemTotal": 512 * 1024**2, "NCPU": 1})
        pytest.fail(f"Runner continued after resource preflight: {request.url.path}")

    broker = ExecutionBroker(settings=_settings(tmp_path), transport=httpx.MockTransport(handler))

    result = await broker.execute("demo")

    assert result.status is TestStatus.UNVERIFIED
    assert "below the test resource budget" in result.summary
