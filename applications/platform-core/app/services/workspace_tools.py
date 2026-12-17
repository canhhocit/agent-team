import os
from pathlib import Path
import tempfile

MAX_OUTPUT_FILES = 20
MAX_OUTPUT_FILE_BYTES = 512 * 1024
BLOCKED_PATH_PARTS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".venv", ".venv-lite"}


def write_workspace_files(source_dir: Path, files: dict[str, str]) -> list[str]:
    if not files or len(files) > MAX_OUTPUT_FILES:
        raise ValueError(f"Expected between 1 and {MAX_OUTPUT_FILES} output files")

    root = source_dir.resolve()
    validated: list[tuple[str, Path, str]] = []
    for relative_name, content in files.items():
        relative_path = Path(relative_name)
        if (
            not relative_name
            or relative_path.is_absolute()
            or any(part in {"", ".", ".."} or part.lower() in BLOCKED_PATH_PARTS for part in relative_path.parts)
            or relative_path.name.lower() == ".env"
            or relative_path.suffix.lower() in {".key", ".pem"}
        ):
            raise ValueError(f"Disallowed workspace path: {relative_name}")
        if not isinstance(content, str):
            raise ValueError(f"Workspace content must be text: {relative_name}")

        encoded = content.encode("utf-8")
        if len(encoded) > MAX_OUTPUT_FILE_BYTES:
            raise ValueError(f"Workspace file exceeds {MAX_OUTPUT_FILE_BYTES} bytes: {relative_name}")

        target = (root / relative_path).resolve()
        if target == root or not target.is_relative_to(root):
            raise ValueError(f"Workspace path escapes source directory: {relative_name}")
        validated.append((relative_path.as_posix(), target, content))

    written: list[str] = []
    for relative_name, target, content in validated:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                delete=False,
            ) as temp_file:
                temp_file.write(content)
                temp_path = temp_file.name
            os.replace(temp_path, target)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
        written.append(relative_name)

    return written
