from typing import Any
import httpx


class PlatformAPIError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"Platform API error ({status_code}): {detail}")
        self.status_code = status_code
        self.detail = detail


class PlatformClient:
    """Async HTTP client communicating with platform-core internal REST API."""

    def __init__(
        self,
        base_url: str,
        internal_token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = {"X-Internal-Token": internal_token}
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            headers=self.headers,
            timeout=15.0,
            transport=self._transport,
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        async with self._client() as client:
            resp = await client.request(method, path, **kwargs)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except Exception:
                detail = resp.text
            raise PlatformAPIError(resp.status_code, str(detail))
        return resp.json()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Perform an authenticated request for API operations without a typed wrapper."""
        return await self._request(method, path, **kwargs)

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health")

    async def create_project(
        self,
        *,
        code: str,
        name: str,
        created_by: int,
        autonomy_mode: str = "A",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/projects",
            json={
                "code": code,
                "name": name,
                "autonomy_mode": autonomy_mode,
                "created_by": created_by,
            },
        )

    async def list_projects(self, include_archived: bool = False) -> list[dict[str, Any]]:
        return await self._request(
            "GET",
            "/api/v1/projects",
            params={"include_archived": str(include_archived).lower()},
        )

    async def get_project(self, code: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/v1/projects/{code}")

    async def set_project_mode(self, code: str, mode: str, actor_id: int) -> dict[str, Any]:
        return await self._request(
            "PATCH",
            f"/api/v1/projects/{code}/mode",
            json={"autonomy_mode": mode, "actor_id": str(actor_id)},
        )

    async def archive_project(self, code: str, actor_id: int) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/api/v1/projects/{code}/archive",
            params={"actor_id": str(actor_id)},
        )

    async def create_task(
        self,
        *,
        project_code: str,
        title: str,
        description: str,
        actor_id: int,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/tasks",
            json={
                "project_code": project_code,
                "title": title,
                "description": description,
                "actor_id": str(actor_id),
            },
        )

    async def list_tasks(self, project_code: str | None = None) -> list[dict[str, Any]]:
        params = {"project_code": project_code} if project_code else {}
        return await self._request("GET", "/api/v1/tasks", params=params)

    async def pause_task(self, task_id: str, actor_id: int) -> dict[str, Any]:
        return await self._request(
            "POST", f"/api/v1/tasks/{task_id}/pause", params={"actor_id": str(actor_id)}
        )

    async def resume_task(self, task_id: str, actor_id: int) -> dict[str, Any]:
        return await self._request(
            "POST", f"/api/v1/tasks/{task_id}/resume", params={"actor_id": str(actor_id)}
        )

    async def cancel_task(self, task_id: str, actor_id: int) -> dict[str, Any]:
        return await self._request(
            "POST", f"/api/v1/tasks/{task_id}/cancel", params={"actor_id": str(actor_id)}
        )
