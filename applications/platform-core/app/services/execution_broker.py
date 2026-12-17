import asyncio
from dataclasses import dataclass
import httpx
import structlog

from app.core.config import get_settings

logger = structlog.get_logger(__name__)

# Strict preset mapping: Agents cannot pass arbitrary shell commands
SANDBOX_PRESETS: dict[str, tuple[str, list[str]]] = {
    "maven_test": ("maven:3.9-eclipse-temurin-21", ["mvn", "-B", "test"]),
    "npm_test": ("node:20-alpine", ["npm", "test", "--", "--watchAll=false"]),
    "pytest": ("python:3.12-slim", ["python", "-m", "pytest", "-q"]),
    "lint_py": ("python:3.12-slim", ["python", "-m", "compileall", "-q", "."]),
}

_sandbox_semaphore: asyncio.Semaphore | None = None


def get_sandbox_semaphore() -> asyncio.Semaphore:
    global _sandbox_semaphore
    if _sandbox_semaphore is None:
        _sandbox_semaphore = asyncio.Semaphore(get_settings().max_concurrent_sandboxes)
    return _sandbox_semaphore


class SandboxError(RuntimeError):
    """Raised when sandbox preset is invalid or Docker Proxy fails."""


@dataclass
class SandboxResult:
    exit_code: int
    logs: str
    preset: str


class ExecutionBroker:
    """Spawns ephemeral, hardened sandbox containers via docker-socket-proxy."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = get_settings()
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.settings.docker_proxy_url.rstrip("/"),
            timeout=float(self.settings.sandbox_timeout_sec + 30),
            transport=self._transport,
        )

    async def run_preset(self, project_code: str, preset: str) -> SandboxResult:
        if preset not in SANDBOX_PRESETS:
            raise SandboxError(f"Disallowed sandbox preset: {preset}")

        image, cmd = SANDBOX_PRESETS[preset]
        host_source = f"{self.settings.host_workspace_root.rstrip('/')}/{project_code}/source"

        container_spec = {
            "Image": image,
            "Cmd": cmd,
            "WorkingDir": "/workspace",
            "NetworkDisabled": True,
            "HostConfig": {
                "Binds": [f"{host_source}:/workspace:rw"],
                "Memory": 2048 * 1024 * 1024,
                "NanoCpus": 2_000_000_000,
                "PidsLimit": 256,
                "ReadonlyRootfs": True,
                "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=256m"},
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
            },
        }

        async with get_sandbox_semaphore():
            async with self._client() as client:
                create_resp = await client.post("/containers/create", json=container_spec)
                if create_resp.status_code >= 400:
                    raise SandboxError(f"Container create failed: {create_resp.text}")
                container_id = create_resp.json()["Id"]

                try:
                    start_resp = await client.post(f"/containers/{container_id}/start")
                    if start_resp.status_code >= 400:
                        raise SandboxError(f"Container start failed: {start_resp.text}")

                    wait_resp = await client.post(
                        f"/containers/{container_id}/wait",
                        timeout=float(self.settings.sandbox_timeout_sec),
                    )
                    exit_code = int(wait_resp.json().get("StatusCode", 1))

                    logs_resp = await client.get(
                        f"/containers/{container_id}/logs",
                        params={"stdout": "true", "stderr": "true"},
                    )
                    return SandboxResult(
                        exit_code=exit_code,
                        logs=logs_resp.text[:8000],
                        preset=preset,
                    )
                finally:
                    await client.delete(f"/containers/{container_id}", params={"force": "true"})
