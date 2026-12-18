import subprocess
from pathlib import Path

PROTECTED_BRANCHES = {"main", "master"}


class GitPolicyError(PermissionError):
    """Raised when a Git operation violates branch protection or Autonomy Mode."""


class GitWorkspaceManager:
    """Safe Git operations scoped strictly to a project's source directory."""

    def __init__(self, source_dir: Path) -> None:
        self.source_dir = source_dir.resolve()

    def _run(self, args: list[str]) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=self.source_dir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def ensure_repo_and_branch(self, branch_name: str) -> str:
        if branch_name in PROTECTED_BRANCHES:
            raise GitPolicyError(f"Cannot develop directly on protected branch: {branch_name}")
        if not (self.source_dir / ".git").exists():
            self._run(["init", "-b", "main"])
            self._run(["config", "user.email", "aiteam@local"])
            self._run(["config", "user.name", "AI-Team Bot"])
            readme = self.source_dir / "README.md"
            if not readme.exists():
                readme.write_text("# Project Workspace\n", encoding="utf-8")
            self._run(["add", "."])
            self._run(["commit", "-m", "chore: initial workspace"])

        existing = self._run(["branch", "--list", branch_name])
        if existing:
            self._run(["checkout", branch_name])
        else:
            self._run(["checkout", "-b", branch_name])
        return branch_name

    def validate_push(self, branch_name: str, autonomy_mode: str, force: bool = False) -> None:
        if force and branch_name in PROTECTED_BRANCHES:
            raise GitPolicyError("Force push to main/master is forbidden in all modes")
        if autonomy_mode == "A":
            raise GitPolicyError("Mode A requires explicit Human Approval before git push")

    def head_commit(self) -> str | None:
        try:
            return self._run(["rev-parse", "HEAD"])
        except RuntimeError:
            return None

    def rollback_task(
        self,
        task_id: str,
        base_commit_sha: str | None = None,
    ) -> list[str]:
        short_id = task_id.replace("-", "")[:8]
        expected_branch = f"feat/task-{short_id}"
        current_branch = self._run(["branch", "--show-current"])
        if current_branch != expected_branch:
            raise GitPolicyError(
                f"Rollback is limited to the task's current local branch ({expected_branch})."
            )
        if self._run(["status", "--porcelain", "--untracked-files=all"]):
            raise GitPolicyError("Rollback refused because the workspace has uncommitted changes.")
        commit_range = (
            f"{base_commit_sha}..HEAD"
            if base_commit_sha
            else "HEAD"
        )
        if base_commit_sha:
            self._run(["merge-base", "--is-ancestor", base_commit_sha, "HEAD"])
        commits = self._run(
            [
                "log",
                "--format=%H",
                "--fixed-strings",
                f"--grep=feat: update project for task {short_id}",
                commit_range,
            ]
        ).splitlines()
        if not commits:
            raise GitPolicyError("No committed changes for this task were found on the current branch.")
        try:
            self._run(["revert", "--no-edit", "--no-commit", *commits])
            self._run(["commit", "-m", f"revert: task {short_id}"])
        except RuntimeError:
            try:
                subprocess.run(
                    ["git", "revert", "--abort"],
                    cwd=self.source_dir,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            raise
        return commits
