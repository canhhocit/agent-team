from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from app.core.config import get_settings

router = APIRouter(prefix="/workspace", tags=["workspace"])

IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".venv"}
MAX_FILES = 400
MAX_READ_BYTES = 512 * 1024


def _resolve_project_dir(project_code: str) -> Path:
    root = get_settings().workspace_root.resolve()
    project_dir = (root / project_code).resolve()
    if project_dir == root or not project_dir.is_relative_to(root):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid project code")
    if not project_dir.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")
    return project_dir


@router.get("/{project_code}/artifact")
async def read_workspace_artifact(
    project_code: str,
    path: str = Query(..., min_length=1),
) -> FileResponse:
    project_dir = _resolve_project_dir(project_code)
    target = (project_dir / path).resolve()
    media_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }
    media_type = media_types.get(target.suffix.lower())
    if not target.is_relative_to(project_dir) or not target.is_file() or media_type is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artifact not found")
    return FileResponse(target, media_type=media_type)


@router.get("/{project_code}/files")
async def list_workspace_files(project_code: str) -> dict:
    project_dir = _resolve_project_dir(project_code)
    files: list[dict] = []

    for item in sorted(project_dir.rglob("*")):
        if any(part in IGNORED_DIRS for part in item.parts):
            continue
        if item.is_file():
            stat = item.stat()
            rel = item.relative_to(project_dir).as_posix()
            files.append(
                {
                    "path": rel,
                    "size": stat.st_size,
                    "ext": item.suffix.lower().lstrip("."),
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                }
            )
            if len(files) >= MAX_FILES:
                break

    return {"project_code": project_code, "count": len(files), "files": files}


@router.get("/{project_code}/file")
async def read_workspace_file(
    project_code: str,
    path: str = Query(..., min_length=1),
    raw: bool = False,
):
    project_dir = _resolve_project_dir(project_code)
    target = (project_dir / path).resolve()
    if not str(target).startswith(str(project_dir)) or not target.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    raw_bytes = target.read_bytes()
    truncated = len(raw_bytes) > MAX_READ_BYTES
    content = raw_bytes[:MAX_READ_BYTES].decode("utf-8", errors="replace")

    if raw:
        if target.suffix.lower() in {".html", ".htm"}:
            return HTMLResponse(content=content)
        return PlainTextResponse(content=content)

    return {
        "path": target.relative_to(project_dir).as_posix(),
        "size": len(raw_bytes),
        "truncated": truncated,
        "ext": target.suffix.lower().lstrip("."),
        "content": content,
    }
