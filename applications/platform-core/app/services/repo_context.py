import ast
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess

IGNORED_DIRS = {
    ".git",
    ".venv",
    ".venv-lite",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "node_modules",
    "dist",
    "build",
    "target",
    "vendor",
    "coverage",
    "artifacts",
    "backups",
}
LOCKFILE_NAMES = {
    "cargo.lock",
    "composer.lock",
    "gemfile.lock",
    "go.sum",
    "package-lock.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "uv.lock",
    "yarn.lock",
}
SAFE_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}
SENSITIVE_SUFFIXES = {".key", ".pem", ".p12", ".pfx"}
BINARY_SUFFIXES = {
    ".7z",
    ".class",
    ".dll",
    ".dylib",
    ".exe",
    ".gif",
    ".ico",
    ".jpeg",
    ".jpg",
    ".pdf",
    ".png",
    ".pyc",
    ".so",
    ".sqlite",
    ".woff",
    ".woff2",
    ".zip",
}
MAX_TRACKED_FILES = 3000
MAX_CONTEXT_FILE_BYTES = 96 * 1024
MAX_REPO_MAP_CHARS = 10000
MAX_REPO_FILE_READ_CHARS = 16000
MAX_PYTHON_MAP_FILES = 160
MAX_SEARCH_RESULTS = 16
MAX_FALLBACK_SEARCH_FILES = 600
SEARCH_STOP_WORDS = {
    "about",
    "add",
    "and",
    "api",
    "are",
    "for",
    "from",
    "into",
    "that",
    "the",
    "this",
    "with",
}


def _is_context_path(relative: str) -> bool:
    path = Path(relative)
    parts = [part.lower() for part in path.parts]
    filename = parts[-1] if parts else ""
    suffix = path.suffix.lower()
    return not (
        not relative
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in parts)
        or any(part in IGNORED_DIRS for part in parts)
        or filename in LOCKFILE_NAMES
        or filename.endswith(".lock")
        or (filename.startswith(".env") and filename not in SAFE_ENV_EXAMPLES)
        or suffix in SENSITIVE_SUFFIXES
        or suffix in BINARY_SUFFIXES
    )


class RepoContextError(RuntimeError):
    """Raised when a workspace repository cannot be inspected safely."""


@dataclass(frozen=True)
class SearchHit:
    path: str
    line: int
    text: str


def _tracked_paths(repo_root: Path) -> tuple[Path, list[str], bool]:
    root = repo_root.resolve()
    if not root.is_dir():
        raise RepoContextError(f"Repository directory does not exist: {root}")
    if not (root / ".git").exists():
        return root, [], False

    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=root,
            capture_output=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepoContextError(f"Could not list tracked repository files: {exc}") from exc
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise RepoContextError(f"git ls-files failed: {error}")

    paths: list[str] = []
    truncated = False
    for raw_path in result.stdout.split(b"\0"):
        if not raw_path:
            continue
        if len(paths) >= MAX_TRACKED_FILES:
            truncated = True
            break
        relative = os.fsdecode(raw_path).replace("\\", "/")
        if not _is_context_path(relative):
            continue

        unresolved = root / relative
        if unresolved.is_symlink():
            continue
        candidate = unresolved.resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            continue
        try:
            size = candidate.stat().st_size
        except OSError:
            continue
        if size > MAX_CONTEXT_FILE_BYTES:
            continue
        try:
            sample = candidate.read_bytes()[:4096]
        except OSError:
            continue
        if b"\0" in sample:
            continue
        try:
            sample.decode("utf-8")
        except UnicodeDecodeError:
            continue
        paths.append(relative)

    return root, paths, truncated


def _short_docstring(node: ast.AST) -> str:
    doc = ast.get_docstring(node, clean=True)
    if not doc:
        return ""
    first_line = " ".join(doc.splitlines()).strip()
    return first_line[:120]


def _format_argument(arg: ast.arg, default: ast.expr | None = None) -> str:
    name = arg.arg
    if arg.annotation is not None:
        name += f": {ast.unparse(arg.annotation)}"
    if default is not None:
        name += " = ..."
    return name


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    parts: list[str] = []
    for index, (arg, default) in enumerate(zip(positional, defaults, strict=True)):
        parts.append(_format_argument(arg, default))
        if args.posonlyargs and index == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg:
        parts.append(f"*{_format_argument(args.vararg)}")
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        parts.append(_format_argument(arg, default))
    if args.kwarg:
        parts.append(f"**{_format_argument(args.kwarg)}")

    signature = f"({', '.join(parts)})"
    if node.returns is not None:
        signature += f" -> {ast.unparse(node.returns)}"
    return signature


def extract_python_structure(source: str) -> list[str]:
    """Return compact top-level class/function signatures and short docstrings."""
    try:
        module = ast.parse(source)
    except SyntaxError:
        return []

    entries: list[str] = []
    for node in module.body:
        if isinstance(node, ast.ClassDef):
            doc = _short_docstring(node)
            entries.append(f"class {node.name}" + (f" — {doc}" if doc else ""))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async def" if isinstance(child, ast.AsyncFunctionDef) else "def"
                    doc = _short_docstring(child)
                    line = f"  {prefix} {child.name}{_format_signature(child)}"
                    entries.append(line + (f" — {doc}" if doc else ""))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            doc = _short_docstring(node)
            line = f"{prefix} {node.name}{_format_signature(node)}"
            entries.append(line + (f" — {doc}" if doc else ""))
    return entries


def build_repo_map(repo_root: Path, max_chars: int = MAX_REPO_MAP_CHARS) -> str:
    root, paths, truncated = _tracked_paths(repo_root)
    if not paths:
        return "No tracked source files are available in this workspace yet."

    lines = ["Tracked workspace files:"]
    lines.extend(f"- {path}" for path in paths[:500])
    if len(paths) > 500 or truncated:
        lines.append("... file list truncated")

    lines.append("\nPython structure (classes and function signatures):")
    python_count = 0
    for relative in paths:
        if not relative.lower().endswith(".py"):
            continue
        if python_count >= MAX_PYTHON_MAP_FILES:
            lines.append("... Python symbol map truncated")
            break
        candidate = root / relative
        try:
            source = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        symbols = extract_python_structure(source)
        if symbols:
            python_count += 1
            lines.append(f"\n{relative}")
            lines.extend(f"  {symbol}" for symbol in symbols[:80])

    content = "\n".join(lines)
    if len(content) > max_chars:
        content = content[: max_chars - 24].rstrip() + "\n... repo map limited"
    return content


def _search_terms(query: str) -> list[str]:
    terms = []
    for token in re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", query):
        normalized = token.lower()
        if normalized not in SEARCH_STOP_WORDS and normalized not in terms:
            terms.append(normalized)
        if len(terms) >= 6:
            break
    return terms


def _python_search(root: Path, paths: list[str], terms: list[str], limit: int) -> list[SearchHit]:
    hits: list[SearchHit] = []
    for relative in paths[:MAX_FALLBACK_SEARCH_FILES]:
        target = root / relative
        try:
            source = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line_number, line in enumerate(source.splitlines(), start=1):
            if any(term in line.lower() for term in terms):
                hits.append(SearchHit(relative, line_number, line[:240]))
                if len(hits) >= limit:
                    return hits
    return hits


def search_repo(repo_root: Path, query: str, max_results: int = MAX_SEARCH_RESULTS) -> list[SearchHit]:
    """Search tracked text files with ripgrep, falling back to bounded Python scanning."""
    root, paths, _ = _tracked_paths(repo_root)
    terms = _search_terms(query)
    if not paths or not terms or max_results < 1:
        return []

    rg = shutil.which("rg")
    if not rg:
        return _python_search(root, paths, terms, min(max_results, MAX_SEARCH_RESULTS))

    command = [
        rg,
        "--no-heading",
        "--line-number",
        "--color",
        "never",
        "--fixed-strings",
        "--max-count",
        "2",
        "--max-filesize",
        str(MAX_CONTEXT_FILE_BYTES),
        "--max-columns",
        "240",
        "--max-columns-preview",
    ]
    for term in terms:
        command.extend(["-e", term])
    command.extend(["--", "."])
    try:
        result = subprocess.run(
            command,
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepoContextError(f"Repository text search failed: {exc}") from exc
    if result.returncode not in {0, 1}:
        raise RepoContextError(f"ripgrep failed: {result.stderr.strip()}")

    tracked = set(paths)
    hits: list[SearchHit] = []
    seen: set[tuple[str, int]] = set()
    for result_line in result.stdout.splitlines():
        path, separator, remainder = result_line.partition(":")
        line_number, separator_number, text = remainder.partition(":")
        normalized_path = path.replace("\\", "/").removeprefix("./")
        if not separator or not separator_number or normalized_path not in tracked:
            continue
        try:
            number = int(line_number)
        except ValueError:
            continue
        key = (normalized_path, number)
        if key in seen:
            continue
        seen.add(key)
        hits.append(SearchHit(normalized_path, number, text[:240]))
        if len(hits) >= min(max_results, MAX_SEARCH_RESULTS):
            break
    return hits


def read_repo_file(repo_root: Path, relative_path: str, max_chars: int = MAX_REPO_FILE_READ_CHARS) -> str:
    root = repo_root.resolve()
    normalized = relative_path.replace("\\", "/")
    if not _is_context_path(normalized):
        raise RepoContextError(f"Invalid repository file path: {relative_path}")
    relative = Path(normalized)
    unresolved = root / relative
    if unresolved.is_symlink():
        raise RepoContextError(f"Symbolic-link files cannot be read as repository source: {relative_path}")
    target = unresolved.resolve()
    if target == root or not target.is_relative_to(root) or not target.is_file():
        raise RepoContextError(f"Repository file is unavailable: {relative_path}")
    try:
        if target.stat().st_size > MAX_CONTEXT_FILE_BYTES:
            raise RepoContextError(f"Repository file is too large to read: {relative_path}")
        content = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RepoContextError(f"Could not read repository file {relative_path}: {exc}") from exc
    return content[:max(0, max_chars)]


def build_repo_context(repo_root: Path, query: str = "") -> str:
    """Build a bounded repository map and relevant text matches for an agent prompt."""
    repo_map = build_repo_map(repo_root)
    if not query.strip():
        return repo_map

    hits = search_repo(repo_root, query)
    if not hits:
        return repo_map + "\n\nSearch results: no matching tracked lines."

    sections = [repo_map, "\n\nText search matches:"]
    for hit in hits:
        sections.append(f"- {hit.path}:{hit.line}: {hit.text}")

    relevant_paths = list(dict.fromkeys(hit.path for hit in hits))[:3]
    for relative in relevant_paths:
        try:
            content = read_repo_file(repo_root, relative)
        except RepoContextError:
            continue
        lines = content.splitlines()
        hit_line = next((hit.line for hit in hits if hit.path == relative), 1)
        start = max(0, hit_line - 4)
        excerpt = "\n".join(
            f"{line_number}: {line}"
            for line_number, line in enumerate(lines[start : start + 12], start=start + 1)
        )
        sections.append(f"\nRelevant excerpt from {relative}:\n{excerpt[:1800]}")
    return "\n".join(sections)[: MAX_REPO_MAP_CHARS + 8500]
