import os
from enum import StrEnum
from pathlib import Path


IGNORED_PROFILE_DIRECTORIES = {
    ".git",
    ".next",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    ".venv-lite",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
}


class QAProfile(StrEnum):
    NONE = "none"
    PYTHON = "python"
    NODE_TS = "node_ts"
    MIXED_FULLSTACK = "mixed_fullstack"
    STATIC_HTML = "static_html"


def detect_qa_profile(source: Path) -> QAProfile:
    source = source.resolve()
    has_python = any(
        (source / name).is_file() and not (source / name).is_symlink()
        for name in ("pyproject.toml", "requirements.txt")
    )
    has_node = (source / "package.json").is_file() and not (source / "package.json").is_symlink()
    has_html = False
    for current, directories, filenames in os.walk(source, followlinks=False):
        current_path = Path(current)
        directories[:] = [
            name
            for name in directories
            if name not in IGNORED_PROFILE_DIRECTORIES
            and not (current_path / name).is_symlink()
        ]
        if any(name.endswith(".py") for name in filenames):
            has_python = True
        if any(Path(name).suffix.casefold() in {".html", ".htm"} for name in filenames):
            has_html = True
        if has_python and has_node:
            return QAProfile.MIXED_FULLSTACK
    if has_node:
        return QAProfile.NODE_TS
    if has_python:
        return QAProfile.PYTHON
    if has_html:
        return QAProfile.STATIC_HTML
    return QAProfile.NONE
