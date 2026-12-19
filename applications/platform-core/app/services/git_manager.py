import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

PROTECTED_BRANCHES = {"main", "master"}
GITHUB_OWNER_OR_REPO = re.compile(r"^[A-Za-z0-9_.-]+$")


class GitPolicyError(PermissionError):
    """Raised when a Git operation violates branch protection or Autonomy Mode."""


def normalize_github_repository_url(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    value = value.strip()
    if any(character in value for character in "\r\n\t"):
        raise ValueError("GitHub repository URL contains invalid whitespace.")

    scp_match = re.fullmatch(
        r"git@github\.com:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?",
        value,
        flags=re.IGNORECASE,
    )
    if scp_match:
        owner, repository = scp_match.groups()
        transport = "ssh"
    else:
        parsed = urlsplit(value)
        if (
            parsed.hostname is None
            or parsed.hostname.casefold() != "github.com"
            or parsed.query
            or parsed.fragment
            or "%" in parsed.path
        ):
            raise ValueError("GitHub repository URL must point to github.com/owner/repo.")
        if parsed.scheme == "https":
            if parsed.username or parsed.password or parsed.port not in {None, 443}:
                raise ValueError("GitHub HTTPS repository URLs cannot contain credentials or custom ports.")
            transport = "https"
        elif parsed.scheme == "ssh":
            if (
                parsed.username != "git"
                or parsed.password
                or parsed.port not in {None, 22}
            ):
                raise ValueError("GitHub SSH repository URLs must use git@github.com.")
            transport = "ssh"
        else:
            raise ValueError("GitHub repository URL must use HTTPS or SSH.")
        parts = parsed.path.strip("/").split("/")
        if len(parts) != 2:
            raise ValueError("GitHub repository URL must include one owner and one repository.")
        owner, repository = parts
        if repository.casefold().endswith(".git"):
            repository = repository[:-4]

    if (
        not owner
        or not repository
        or owner in {".", ".."}
        or repository in {".", ".."}
        or not GITHUB_OWNER_OR_REPO.fullmatch(owner)
        or not GITHUB_OWNER_OR_REPO.fullmatch(repository)
    ):
        raise ValueError("GitHub repository owner or name is invalid.")
    suffix = f"{owner}/{repository}.git"
    return f"git@github.com:{suffix}" if transport == "ssh" else f"https://github.com/{suffix}"


def _github_repository_key(value: str) -> str:
    normalized = normalize_github_repository_url(value)
    if normalized is None:
        raise ValueError("GitHub repository URL is required.")
    if normalized.startswith("git@github.com:"):
        path = normalized.removeprefix("git@github.com:")
    else:
        path = urlsplit(normalized).path.lstrip("/")
    return path.removesuffix(".git").casefold()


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

    def validate_push(
        self,
        branch_name: str,
        autonomy_mode: str,
        force: bool = False,
        *,
        approval_granted: bool = False,
    ) -> None:
        if force and branch_name in PROTECTED_BRANCHES:
            raise GitPolicyError("Force push to main/master is forbidden in all modes")
        if autonomy_mode == "A" and not approval_granted:
            raise GitPolicyError("Mode A requires explicit Human Approval before git push")

    def push_task_branch(
        self,
        *,
        repository_url: str,
        branch_name: str,
        autonomy_mode: str,
        approval_granted: bool = False,
    ) -> dict[str, str]:
        normalized_url = normalize_github_repository_url(repository_url)
        if normalized_url is None:
            raise GitPolicyError("No GitHub repository is configured for this project.")
        if branch_name in PROTECTED_BRANCHES or not re.fullmatch(
            r"feat/task-[a-f0-9]{8}",
            branch_name,
            flags=re.IGNORECASE,
        ):
            raise GitPolicyError("Publishing is limited to the task's feature branch.")
        self.validate_push(
            branch_name,
            autonomy_mode,
            approval_granted=approval_granted,
        )
        current_branch = self._run(["branch", "--show-current"])
        if current_branch != branch_name:
            raise GitPolicyError("The task feature branch is not currently checked out.")
        if self._run(["status", "--porcelain", "--untracked-files=all"]):
            raise GitPolicyError("Push refused because the task branch has uncommitted changes.")

        remote_names = self._run(["remote"]).splitlines()
        remote_name = None
        expected_key = _github_repository_key(normalized_url)
        for candidate in remote_names:
            try:
                remote_url = self._run(["remote", "get-url", candidate])
                if _github_repository_key(remote_url) == expected_key:
                    remote_name = candidate
                    break
            except ValueError:
                continue
        if remote_name is None:
            if remote_names:
                raise GitPolicyError(
                    "Configured GitHub repository does not match any existing Git remote."
                )
            self._run(["remote", "add", "origin", normalized_url])
            remote_name = "origin"

        try:
            result = subprocess.run(
                ["git", "push", "--set-upstream", remote_name, branch_name],
                cwd=self.source_dir,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                "GitHub push timed out; verify network connectivity and repository access."
            ) from exc
        if result.returncode != 0:
            raise RuntimeError(
                "GitHub push failed; verify that Git credentials are configured and have access."
            )
        return {
            "repository": expected_key,
            "remote": remote_name,
            "branch": branch_name,
        }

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
