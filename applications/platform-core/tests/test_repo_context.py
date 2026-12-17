import subprocess

from app.services.repo_context import build_repo_map, search_repo


def _commit_files(root, files):
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Repo context test"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "test: add tracked files"],
        cwd=root,
        check=True,
        capture_output=True,
    )


def test_repo_map_includes_ast_signatures_and_skips_lockfiles_and_binary(tmp_path):
    source = (
        '"""Service module."""\n'
        "class AccountService:\n"
        '    """Manage accounts."""\n'
        "    async def fetch(self, user_id: int = 1) -> str:\n"
        '        """Retrieve the user."""\n'
        "        return str(user_id)\n\n"
        "def normalize(value: str, *, lower: bool = True) -> str:\n"
        '    """Normalize a value."""\n'
        "    return value.lower() if lower else value\n"
    )
    _commit_files(
        tmp_path,
        {
            "src/accounts.py": source,
            "package-lock.json": '{"packages": {}}',
            "assets/icon.png": b"\x89PNG\r\n\x1a\n\x00",
            "node_modules/vendor.py": "def ignored(): pass\n",
        },
    )

    repo_map = build_repo_map(tmp_path)

    assert "class AccountService — Manage accounts." in repo_map
    assert "async def fetch(self, user_id: int = ...) -> str — Retrieve the user." in repo_map
    assert "def normalize(value: str, *, lower: bool = ...) -> str" in repo_map
    assert "package-lock.json" not in repo_map
    assert "assets/icon.png" not in repo_map
    assert "node_modules" not in repo_map


def test_repo_search_falls_back_to_bounded_python_scan(tmp_path, monkeypatch):
    _commit_files(
        tmp_path,
        {"src/auth.py": "def validate_token(token):\n    return token == 'valid'\n"},
    )
    monkeypatch.setattr("app.services.repo_context.shutil.which", lambda _: None)

    hits = search_repo(tmp_path, "validate token", max_results=3)

    assert 1 <= len(hits) <= 3
    assert hits[0].path == "src/auth.py"
    assert any(hit.line == 1 for hit in hits)
