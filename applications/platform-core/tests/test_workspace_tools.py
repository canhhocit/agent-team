from pathlib import Path

import pytest

from app.core.config import get_settings
from app.services.workspace import ensure_project_workspace
from app.services.workspace_tools import write_workspace_files


def test_ensure_project_workspace_rejects_prefix_path(tmp_path: Path):
    settings = get_settings()
    settings.workspace_root = tmp_path / "workspace"
    sibling = tmp_path / "workspace-escape"

    with pytest.raises(ValueError):
        ensure_project_workspace("../workspace-escape")

    assert not sibling.exists()


def test_write_workspace_files_creates_nested_files(tmp_path: Path):
    source_dir = tmp_path / "source"

    written = write_workspace_files(
        source_dir,
        {
            "app/main.py": "from fastapi import FastAPI\n",
            "index.html": "<!doctype html>\n",
        },
    )

    assert written == ["app/main.py", "index.html"]
    assert (source_dir / "app" / "main.py").read_text(encoding="utf-8").startswith("from fastapi")
    assert (source_dir / "index.html").read_text(encoding="utf-8") == "<!doctype html>\n"


@pytest.mark.parametrize("path", ["../outside.py", ".env", ".git/config", "private.key"])
def test_write_workspace_files_rejects_unsafe_paths(tmp_path: Path, path: str):
    source_dir = tmp_path / "source"

    with pytest.raises(ValueError):
        write_workspace_files(source_dir, {path: "unsafe"})

    assert not (tmp_path / "outside.py").exists()
