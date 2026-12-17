from pathlib import Path
from app.core.config import get_settings


def ensure_project_workspace(project_code: str) -> Path:
    """Create isolated source directory for a project under workspace_root."""
    root = get_settings().workspace_root.resolve()
    project_dir = (root / project_code).resolve()
    if not str(project_dir).startswith(str(root)):
        raise ValueError(f"Invalid project code path traversal attempt: {project_code}")

    (project_dir / "source").mkdir(parents=True, exist_ok=True)
    (project_dir / "metadata").mkdir(parents=True, exist_ok=True)
    return project_dir
