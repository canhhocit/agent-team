import subprocess
import uuid
from pathlib import Path

MAX_DIFF_BYTES = 512 * 1024
MAX_DIFF_FILES = 60
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class GitDiffError(RuntimeError):
    """Raised when a task's local Git diff cannot be produced."""


def _git(source_dir: Path, args: list[str]) -> bytes:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=source_dir,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitDiffError(f"Could not run git diff: {exc}") from exc
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitDiffError(f"git {' '.join(args)} failed: {error}")
    return result.stdout


def task_git_diff(source_dir: Path, task_id: uuid.UUID | str) -> dict:
    source = source_dir.resolve()
    if not source.is_dir():
        return {
            "branch": None,
            "base_commit": None,
            "files": [],
            "truncated": False,
            "message": "Task workspace is not available yet.",
        }

    short_id = str(task_id).replace("-", "")[:8]
    branch = f"feat/task-{short_id}"
    branch_name = _git(source, ["branch", "--list", branch]).decode("utf-8", errors="replace")
    if not branch_name.strip():
        return {
            "branch": branch,
            "base_commit": None,
            "files": [],
            "truncated": False,
            "message": "Task branch has not been created yet.",
        }

    task_commits = _git(
        source,
        [
            "log",
            "--reverse",
            "--format=%H",
            f"--grep=feat: update project for task {short_id}",
            branch,
        ],
    ).decode("ascii", errors="ignore").splitlines()
    if not task_commits:
        return {
            "branch": branch,
            "base_commit": None,
            "files": [],
            "truncated": False,
            "message": "No committed source changes were found for this task.",
        }

    try:
        base_commit = _git(source, ["rev-parse", f"{task_commits[0]}^"]).decode().strip()
    except GitDiffError:
        commit_line = _git(
            source,
            ["rev-list", "--parents", "-n", "1", task_commits[0]],
        ).decode("ascii", errors="ignore").split()
        if len(commit_line) != 1:
            raise
        base_commit = EMPTY_TREE_SHA
    raw_paths = _git(
        source,
        ["diff", "--no-renames", "--name-only", "-z", base_commit, branch],
    )
    paths = [
        path.decode("utf-8", errors="replace")
        for path in raw_paths.split(b"\0")
        if path
    ]
    truncated = len(paths) > MAX_DIFF_FILES
    paths = paths[:MAX_DIFF_FILES]
    if not paths:
        return {
            "branch": branch,
            "base_commit": base_commit[:12],
            "files": [],
            "truncated": False,
            "message": "No source diff is available for this task.",
        }

    raw_diff = _git(
        source,
        [
            "diff",
            "--no-ext-diff",
            "--no-color",
            "--no-renames",
            "--unified=3",
            base_commit,
            branch,
            "--",
            *paths,
        ],
    ).decode("utf-8", errors="replace")
    sections: list[str] = []
    current: list[str] = []
    for line in raw_diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current:
                sections.append("".join(current))
            current = [line]
        elif current:
            current.append(line)
    if current:
        sections.append("".join(current))

    if len(sections) != len(paths):
        raise GitDiffError("Git diff file headers did not match the changed-file list.")

    files = []
    remaining = MAX_DIFF_BYTES
    for path, diff in zip(paths, sections, strict=True):
        if remaining <= 0:
            truncated = True
            break
        encoded = diff.encode("utf-8", errors="replace")
        if len(encoded) > remaining:
            diff = encoded[:remaining].decode("utf-8", errors="replace")
            truncated = True
        files.append({"path": path, "diff": diff})
        remaining -= len(encoded)
    return {
        "branch": branch,
        "base_commit": base_commit[:12],
        "files": files,
        "truncated": truncated,
        "message": "",
    }
