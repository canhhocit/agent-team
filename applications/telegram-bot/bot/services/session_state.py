class UserContextStore:
    """Tracks each user's active project code in-memory (fast local cache)."""

    def __init__(self) -> None:
        self._active_projects: dict[int, str] = {}

    def get_active_project(self, user_id: int) -> str | None:
        return self._active_projects.get(user_id)

    def set_active_project(self, user_id: int, project_code: str) -> None:
        self._active_projects[user_id] = project_code
