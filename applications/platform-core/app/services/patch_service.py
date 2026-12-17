import ast
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile

from app.services.workspace_tools import (
    BLOCKED_PATH_PARTS,
    MAX_OUTPUT_FILE_BYTES,
    MAX_OUTPUT_FILES,
    write_workspace_files,
)

MAX_PATCH_OPERATIONS = 50
_PATCH_JSON_PATTERN = re.compile(r"```patch-json\s*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_PATCH_BLOCK_PATTERN = re.compile(
    r"```patch\s+file_path=(?P<path>[^\r\n]+)\r?\n"
    r"<<<<<<< SEARCH\r?\n(?P<search>.*?)\r?\n=======\r?\n"
    r"(?P<replace>.*?)\r?\n>>>>>>> REPLACE\r?\n```",
    re.DOTALL | re.IGNORECASE,
)


@dataclass(frozen=True)
class SearchReplacePatch:
    file_path: str
    search_block: str
    replace_block: str


class PatchApplyError(ValueError):
    """Raised when an agent patch cannot be applied without risking file damage."""


def parse_search_replace_patches(text: str) -> list[SearchReplacePatch]:
    patches: list[SearchReplacePatch] = []
    for match in _PATCH_JSON_PATTERN.finditer(text):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise PatchApplyError(f"Invalid patch-json block: {exc}") from exc
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise PatchApplyError("patch-json must contain an object or a list of patch objects.")
        for item in data:
            if not isinstance(item, dict):
                raise PatchApplyError("Each patch-json entry must be an object.")
            patches.append(
                SearchReplacePatch(
                    file_path=item.get("file_path"),
                    search_block=item.get("search_block"),
                    replace_block=item.get("replace_block"),
                )
            )

    for match in _PATCH_BLOCK_PATTERN.finditer(text):
        patches.append(
            SearchReplacePatch(
                file_path=match.group("path").strip(),
                search_block=match.group("search"),
                replace_block=match.group("replace"),
            )
        )
    if len(patches) > MAX_PATCH_OPERATIONS:
        raise PatchApplyError(f"At most {MAX_PATCH_OPERATIONS} patch operations are allowed.")
    return patches


class PatchService:
    """Validate agent patches and file outputs before atomically writing changed files."""

    @staticmethod
    def _resolve_path(root: Path, relative_name: str) -> tuple[str, Path]:
        if not isinstance(relative_name, str) or not relative_name.strip():
            raise PatchApplyError("Patch file_path must be a non-empty relative path.")
        normalized = relative_name.replace("\\", "/")
        relative = Path(normalized)
        if (
            relative.is_absolute()
            or any(part in {"", ".", ".."} or part.lower() in BLOCKED_PATH_PARTS for part in relative.parts)
            or relative.name.lower() == ".env"
            or relative.suffix.lower() in {".key", ".pem"}
        ):
            raise PatchApplyError(f"Disallowed workspace path: {relative_name}")
        candidate = root / relative
        if candidate.is_symlink():
            raise PatchApplyError(f"Symbolic-link targets cannot be patched: {relative_name}")
        resolved = candidate.resolve()
        if resolved == root or not resolved.is_relative_to(root):
            raise PatchApplyError(f"Workspace path escapes source directory: {relative_name}")
        return relative.as_posix(), resolved

    @staticmethod
    def _validate_python(relative_name: str, content: str) -> None:
        if not relative_name.lower().endswith(".py"):
            return
        try:
            ast.parse(content, filename=relative_name)
        except SyntaxError as exc:
            location = f"line {exc.lineno}, column {exc.offset}" if exc.lineno else "unknown location"
            raise PatchApplyError(
                f"Python syntax error in {relative_name} at {location}: {exc.msg}"
            ) from exc

    def apply_changes(
        self,
        source_dir: Path,
        patches: list[SearchReplacePatch],
        files: dict[str, str],
    ) -> list[str]:
        root = source_dir.resolve()
        if not root.is_dir():
            raise PatchApplyError(f"Workspace source directory does not exist: {root}")
        if len(patches) > MAX_PATCH_OPERATIONS:
            raise PatchApplyError(f"At most {MAX_PATCH_OPERATIONS} patch operations are allowed.")
        if not patches and not files:
            raise PatchApplyError("DEV returned no valid patches or file blocks.")

        changes: dict[str, str] = {}
        for patch in patches:
            if not isinstance(patch, SearchReplacePatch):
                raise PatchApplyError("Patch operations must use SearchReplacePatch values.")
            relative_name, target = self._resolve_path(root, patch.file_path)
            if not isinstance(patch.search_block, str) or not patch.search_block:
                raise PatchApplyError(f"search_block must not be empty: {relative_name}")
            if not isinstance(patch.replace_block, str):
                raise PatchApplyError(f"replace_block must be text: {relative_name}")
            if relative_name in files:
                raise PatchApplyError(f"Use either patches or a full file block for {relative_name}, not both.")

            if relative_name not in changes:
                if not target.is_file():
                    raise PatchApplyError(f"Patch target file does not exist: {relative_name}")
                if target.stat().st_size > MAX_OUTPUT_FILE_BYTES:
                    raise PatchApplyError(
                        f"Patch target exceeds {MAX_OUTPUT_FILE_BYTES} bytes: {relative_name}"
                    )
                try:
                    changes[relative_name] = target.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    raise PatchApplyError(f"Could not read patch target {relative_name}: {exc}") from exc

            current = changes[relative_name]
            matches = current.count(patch.search_block)
            if matches != 1:
                raise PatchApplyError(
                    f"search_block in {relative_name} matched {matches} times; expected exactly once."
                )
            updated = current.replace(patch.search_block, patch.replace_block, 1)
            if len(updated.encode("utf-8")) > MAX_OUTPUT_FILE_BYTES:
                raise PatchApplyError(
                    f"Patched file exceeds {MAX_OUTPUT_FILE_BYTES} bytes: {relative_name}"
                )
            changes[relative_name] = updated

        for relative_name, content in files.items():
            normalized_name, target = self._resolve_path(root, relative_name)
            if normalized_name in changes:
                raise PatchApplyError(f"File is specified more than once: {normalized_name}")
            if not isinstance(content, str):
                raise PatchApplyError(f"Workspace content must be text: {normalized_name}")
            if target.is_file() and target.stat().st_size > MAX_OUTPUT_FILE_BYTES:
                raise PatchApplyError(
                    f"Existing file exceeds {MAX_OUTPUT_FILE_BYTES} bytes: {normalized_name}"
                )
            if len(content.encode("utf-8")) > MAX_OUTPUT_FILE_BYTES:
                raise PatchApplyError(
                    f"Workspace file exceeds {MAX_OUTPUT_FILE_BYTES} bytes: {normalized_name}"
                )
            changes[normalized_name] = content

        if len(changes) > MAX_OUTPUT_FILES:
            raise PatchApplyError(f"At most {MAX_OUTPUT_FILES} changed files are allowed.")
        for relative_name, content in changes.items():
            self._validate_python(relative_name, content)

        original_files: dict[str, bytes | None] = {}
        for relative_name in changes:
            _, target = self._resolve_path(root, relative_name)
            original_files[relative_name] = target.read_bytes() if target.is_file() else None
        try:
            written = write_workspace_files(root, changes)
        except OSError as exc:
            self._rollback(root, original_files)
            raise PatchApplyError(f"Could not write workspace changes: {exc}") from exc
        return written

    @staticmethod
    def _rollback(root: Path, originals: dict[str, bytes | None]) -> None:
        for relative_name, content in originals.items():
            _, target = PatchService._resolve_path(root, relative_name)
            if content is None:
                if target.exists():
                    target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            temp_name: str | None = None
            try:
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp_file:
                    temp_file.write(content)
                    temp_name = temp_file.name
                os.replace(temp_name, target)
            finally:
                if temp_name and os.path.exists(temp_name):
                    os.unlink(temp_name)
