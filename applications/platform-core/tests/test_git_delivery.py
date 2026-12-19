from types import SimpleNamespace

import pytest

from app.services import git_manager
from app.services.git_manager import (
    GitPolicyError,
    GitWorkspaceManager,
    normalize_github_repository_url,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "https://github.com/Example/landing-page",
            "https://github.com/Example/landing-page.git",
        ),
        (
            "git@github.com:Example/landing-page.git",
            "git@github.com:Example/landing-page.git",
        ),
        (
            "ssh://git@github.com/Example/landing-page",
            "git@github.com:Example/landing-page.git",
        ),
        (None, None),
        ("  ", None),
    ],
)
def test_normalize_github_repository_url(value, expected):
    assert normalize_github_repository_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "http://github.com/example/repo",
        "https://example.com/example/repo",
        "https://user:token@github.com/example/repo",
        "https://github.com/example/repo?token=secret",
        "file:///C:/workspace/repo",
        "git@github.com:example/repo;--upload-pack=bad",
    ],
)
def test_normalize_rejects_noncanonical_or_credentialed_urls(value):
    with pytest.raises(ValueError):
        normalize_github_repository_url(value)


def _push_manager(tmp_path, monkeypatch, *, remotes="", remote_url=""):
    manager = GitWorkspaceManager(tmp_path)
    state = {"remotes": remotes, "remote_url": remote_url, "added": None}

    def fake_git(args):
        if args == ["branch", "--show-current"]:
            return "feat/task-12345678"
        if args == ["status", "--porcelain", "--untracked-files=all"]:
            return ""
        if args == ["remote"]:
            return state["remotes"]
        if args[:2] == ["remote", "get-url"]:
            return state["remote_url"]
        if args[:2] == ["remote", "add"]:
            state["added"] = args[2:]
            state["remotes"] = "origin"
            state["remote_url"] = args[3]
            return ""
        raise AssertionError(f"Unexpected git command: {args}")

    monkeypatch.setattr(manager, "_run", fake_git)
    pushed = []

    def fake_subprocess_run(args, **kwargs):
        pushed.append((args, kwargs))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(git_manager.subprocess, "run", fake_subprocess_run)
    return manager, state, pushed


def test_push_adds_only_validated_remote_and_pushes_feature_branch(tmp_path, monkeypatch):
    manager, state, pushed = _push_manager(tmp_path, monkeypatch)

    result = manager.push_task_branch(
        repository_url="https://github.com/example/project",
        branch_name="feat/task-12345678",
        autonomy_mode="B",
    )

    assert result == {
        "repository": "example/project",
        "remote": "origin",
        "branch": "feat/task-12345678",
    }
    assert state["added"] == ["origin", "https://github.com/example/project.git"]
    assert pushed[0][0] == [
        "git",
        "push",
        "--set-upstream",
        "origin",
        "feat/task-12345678",
    ]


def test_push_refuses_wrong_remote_and_mode_a_without_approval(tmp_path, monkeypatch):
    manager, _, pushed = _push_manager(
        tmp_path,
        monkeypatch,
        remotes="origin",
        remote_url="https://github.com/other/project.git",
    )

    with pytest.raises(GitPolicyError, match="does not match"):
        manager.push_task_branch(
            repository_url="https://github.com/example/project",
            branch_name="feat/task-12345678",
            autonomy_mode="B",
        )
    with pytest.raises(GitPolicyError, match="Human Approval"):
        manager.push_task_branch(
            repository_url="https://github.com/example/project",
            branch_name="feat/task-12345678",
            autonomy_mode="A",
        )
    assert pushed == []


def test_push_refuses_protected_or_dirty_branches(tmp_path, monkeypatch):
    manager, _, pushed = _push_manager(tmp_path, monkeypatch)
    with pytest.raises(GitPolicyError, match="feature branch"):
        manager.push_task_branch(
            repository_url="https://github.com/example/project",
            branch_name="main",
            autonomy_mode="B",
        )
    assert pushed == []

    monkeypatch.setattr(
        manager,
        "_run",
        lambda args: (
            "feat/task-12345678"
            if args == ["branch", "--show-current"]
            else " M index.html"
            if args == ["status", "--porcelain", "--untracked-files=all"]
            else ""
        ),
    )
    with pytest.raises(GitPolicyError, match="uncommitted changes"):
        manager.push_task_branch(
            repository_url="https://github.com/example/project",
            branch_name="feat/task-12345678",
            autonomy_mode="B",
        )
