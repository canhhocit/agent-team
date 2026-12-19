import asyncio
import configparser
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from app.core.config import Settings, get_settings
from app.services.execution_broker import (
    MAX_TEST_LOG_BYTES,
    PROJECT_CODE_PATTERN,
    ExecutionBroker,
    TestExecutionResult,
    TestStatus,
)
from app.services.qa_profiles import QAProfile, detect_qa_profile

MAX_STATIC_CHECK_FILES = 256
MAX_STATIC_HTML_FILES = 50
MAX_STATIC_HTML_BYTES = 1_000_000
IGNORED_STATIC_CHECK_DIRECTORIES = {
    ".git",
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


class _StaticHTMLDocument(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_doctype = False
        self.html_lang = ""
        self.has_charset = False
        self.has_viewport = False
        self.title = ""
        self.heading_count = 0
        self.ids: set[str] = set()
        self.duplicate_ids: set[str] = set()
        self.fragment_links: set[str] = set()
        self.id_references: set[str] = set()
        self.external_assets: list[str] = []
        self.inline_handlers: list[str] = []
        self.css_parts: list[str] = []
        self.in_title = False
        self.in_style = False

    def handle_decl(self, decl: str) -> None:
        if decl.casefold().startswith("doctype html"):
            self.has_doctype = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name.casefold(): value or "" for name, value in attrs}
        tag = tag.casefold()
        self.inline_handlers.extend(
            f"<{tag}> {name}" for name, _ in attrs if name.casefold().startswith("on")
        )
        if tag == "html":
            self.html_lang = values.get("lang", "").strip()
        elif tag == "meta":
            self.has_charset |= bool(values.get("charset", "").strip())
            viewport = values.get("name", "").casefold() == "viewport"
            content = values.get("content", "").casefold()
            self.has_viewport |= viewport and "width=device-width" in content
        elif tag == "title":
            self.in_title = True
        elif tag == "h1":
            self.heading_count += 1
        elif tag == "style":
            self.in_style = True

        element_id = values.get("id", "").strip()
        if element_id:
            if element_id in self.ids:
                self.duplicate_ids.add(element_id)
            self.ids.add(element_id)

        href = values.get("href", "").strip()
        if tag == "a" and href.startswith("#") and len(href) > 1:
            self.fragment_links.add(href[1:])
        for attr_name in ("aria-controls", "aria-labelledby", "aria-describedby"):
            self.id_references.update(values.get(attr_name, "").split())

        resource_url = ""
        if tag in {"img", "script", "iframe", "source", "video", "audio"}:
            resource_url = values.get("src", "").strip()
        elif tag == "link" and "stylesheet" in values.get("rel", "").casefold().split():
            resource_url = href
        if resource_url:
            scheme = urlsplit(resource_url).scheme.casefold()
            if scheme in {"http", "https"} or resource_url.startswith("//"):
                self.external_assets.append(resource_url)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "title":
            self.in_title = False
        elif tag.casefold() == "style":
            self.in_style = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data
        if self.in_style:
            self.css_parts.append(data)


class LocalSubprocessQARunner:
    """Runs bounded static checks and pytest using the shared Lite Python environment."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._semaphore = asyncio.Semaphore(1)

    def _run_static_html_profile(self, source: Path) -> TestExecutionResult:
        html_files: list[Path] = []
        for current, directories, filenames in os.walk(source, followlinks=False):
            current_path = Path(current)
            directories[:] = [
                name
                for name in directories
                if name not in IGNORED_STATIC_CHECK_DIRECTORIES
                and not (current_path / name).is_symlink()
            ]
            for name in filenames:
                candidate = current_path / name
                if (
                    candidate.suffix.casefold() in {".html", ".htm"}
                    and not candidate.is_symlink()
                    and candidate.resolve().is_relative_to(source)
                ):
                    html_files.append(candidate)
                    if len(html_files) > MAX_STATIC_HTML_FILES:
                        return TestExecutionResult(
                            TestStatus.ERROR,
                            f"Static HTML QA is limited to {MAX_STATIC_HTML_FILES} files.",
                        )

        if not html_files:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "No static HTML files were found.",
            )

        failures: list[str] = []
        for path in html_files:
            relative = path.relative_to(source).as_posix()
            try:
                if path.stat().st_size > MAX_STATIC_HTML_BYTES:
                    failures.append(f"{relative}: exceeds the 1 MB static QA limit.")
                    continue
                document = _StaticHTMLDocument()
                document.feed(path.read_text(encoding="utf-8"))
                document.close()
            except (OSError, UnicodeError, ValueError) as exc:
                failures.append(f"{relative}: could not be parsed as UTF-8 HTML ({exc}).")
                continue

            if not document.has_doctype:
                failures.append(f"{relative}: missing HTML5 doctype.")
            if not document.html_lang:
                failures.append(f"{relative}: <html> must declare a language.")
            if not document.has_charset:
                failures.append(f"{relative}: missing character encoding metadata.")
            if not document.has_viewport:
                failures.append(f"{relative}: missing responsive viewport metadata.")
            if not document.title.strip():
                failures.append(f"{relative}: missing a non-empty <title>.")
            if document.heading_count == 0:
                failures.append(f"{relative}: missing a primary heading.")
            if document.duplicate_ids:
                failures.append(
                    f"{relative}: duplicate IDs: "
                    f"{', '.join(sorted(document.duplicate_ids))}."
                )
            unresolved = (document.fragment_links | document.id_references) - document.ids
            if unresolved:
                failures.append(
                    f"{relative}: unresolved in-page or ARIA references: "
                    f"{', '.join(sorted(unresolved))}."
                )
            if document.external_assets:
                failures.append(
                    f"{relative}: external asset dependencies: "
                    f"{', '.join(sorted(set(document.external_assets)))}."
                )
            if document.inline_handlers:
                failures.append(
                    f"{relative}: inline event handlers are not allowed: "
                    f"{', '.join(sorted(set(document.inline_handlers)))}."
                )
            css = "\n".join(document.css_parts)
            if not re.search(r"@media\b", css, re.IGNORECASE):
                failures.append(f"{relative}: no responsive CSS @media rule was found.")
            if re.search(r"url\(\s*['\"]?\s*(?:https?:)?//", css, re.IGNORECASE):
                failures.append(f"{relative}: CSS contains an external asset URL.")

        if failures:
            return TestExecutionResult(
                TestStatus.FAIL,
                f"Static HTML checks failed for {len(failures)} issue(s).",
                "\n".join(failures),
                1,
                {
                    "static_html": {
                        "status": TestStatus.FAIL.value,
                        "summary": "; ".join(failures)[:500],
                    }
                },
            )
        return TestExecutionResult(
            TestStatus.PASS,
            f"Static HTML checks passed for {len(html_files)} file(s): document metadata, "
            "responsive viewport/CSS, unique IDs, in-page/ARIA references, and offline assets.",
            "",
            0,
            {
                "static_html": {
                    "status": TestStatus.PASS.value,
                    "summary": f"Validated {len(html_files)} HTML file(s).",
                }
            }
        )

    def _local_source(self, project_code: str) -> Path | None:
        if not PROJECT_CODE_PATTERN.fullmatch(project_code) or project_code in {".", ".."}:
            return None

        root = self.settings.workspace_root.resolve()
        source = (root / project_code / "source").resolve()
        if source == root or not source.is_relative_to(root) or not source.is_dir():
            return None
        return source

    @staticmethod
    def _environment(source: Path) -> dict[str, str]:
        allowed = ("PATH", "SYSTEMROOT", "TEMP", "TMP")
        environment = {key: os.environ[key] for key in allowed if key in os.environ}
        environment["PYTHONPATH"] = str(source)
        return environment

    @staticmethod
    def _run(
        command: list[str],
        *,
        cwd: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> subprocess.CompletedProcess[str]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, timeout=0)
        return subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=remaining,
            check=False,
        )

    def _changed_python_files(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> list[Path]:
        source = source.resolve()
        names: set[str] = set()
        try:
            diff_result = self._run(
                ["git", "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "HEAD"],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )
        except FileNotFoundError:
            diff_result = None
        if diff_result is not None and diff_result.returncode == 0:
            names.update(name for name in diff_result.stdout.splitlines() if name.endswith(".py"))

        try:
            status_result = self._run(
                ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )
        except FileNotFoundError:
            status_result = None
        if status_result is not None and status_result.returncode == 0:
            entries = iter(status_result.stdout.split("\0"))
            for entry in entries:
                if len(entry) < 4:
                    continue
                status, name = entry[:2], entry[3:]
                if "D" not in status and name.endswith(".py"):
                    names.add(name)
                if "R" in status or "C" in status:
                    next(entries, None)

        if len(names) > MAX_STATIC_CHECK_FILES:
            raise ValueError(
                f"Static check is limited to {MAX_STATIC_CHECK_FILES} changed Python files."
            )
        files: list[Path] = []
        for name in sorted(names):
            candidate = source / name
            if candidate.is_symlink() or not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved.is_relative_to(source):
                files.append(resolved)

        if not files:
            for current, directories, filenames in os.walk(source, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    name
                    for name in directories
                    if name not in IGNORED_STATIC_CHECK_DIRECTORIES
                    and not (current_path / name).is_symlink()
                ]
                for name in filenames:
                    if not name.endswith(".py"):
                        continue
                    candidate = current_path / name
                    if candidate.is_symlink():
                        continue
                    resolved = candidate.resolve()
                    if resolved.is_relative_to(source):
                        files.append(resolved)
                        if len(files) > MAX_STATIC_CHECK_FILES:
                            raise ValueError(
                                f"Static fallback is limited to {MAX_STATIC_CHECK_FILES} Python files."
                            )
        if len(files) > MAX_STATIC_CHECK_FILES:
            raise ValueError(
                f"Static fallback is limited to {MAX_STATIC_CHECK_FILES} changed Python files."
            )
        return files

    def _static_check(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> subprocess.CompletedProcess[str] | None:
        executable_dir = Path(sys.executable).resolve().parent
        ruff_name = "ruff.exe" if os.name == "nt" else "ruff"
        venv_ruff = executable_dir / ruff_name
        ruff = str(venv_ruff) if venv_ruff.is_file() else shutil.which(
            "ruff",
            path=environment.get("PATH"),
        )
        if ruff:
            return self._run(
                [ruff, "check", "--no-cache", "."],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )

        files = self._changed_python_files(source, environment, deadline)
        if not files:
            return None

        with tempfile.TemporaryDirectory(prefix=".aiteam-qa-", dir=source) as temp_dir:
            temp_root = Path(temp_dir)
            copies: list[str] = []
            for index, file_path in enumerate(files):
                name = f"{index:03d}_{file_path.name}"
                copy_path = temp_root / name
                copy_path.write_bytes(file_path.read_bytes())
                copies.append(str(copy_path))
            return self._run(
                [sys.executable, "-m", "py_compile", *copies],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )

    @staticmethod
    def _format_logs(*outputs: str) -> str:
        chunks: list[bytes] = []
        remaining = MAX_TEST_LOG_BYTES
        for output in outputs:
            if not output or not output.strip() or remaining <= 0:
                continue
            separator = b"\n" if chunks else b""
            chunks.append(separator)
            remaining -= len(separator)
            chunk = output.strip().encode("utf-8", errors="replace")[:remaining]
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")

    def _changed_paths(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> list[str]:
        names: set[str] = set()
        try:
            result = self._run(
                ["git", "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "HEAD"],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )
        except subprocess.TimeoutExpired as exc:
            raise subprocess.TimeoutExpired(
                exc.cmd,
                exc.timeout,
                output="Timed out while listing committed Git changes.",
            ) from exc
        except FileNotFoundError:
            result = None
        if result is not None and result.returncode == 0:
            names.update(result.stdout.splitlines())
        try:
            result = self._run(
                ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )
        except subprocess.TimeoutExpired as exc:
            raise subprocess.TimeoutExpired(
                exc.cmd,
                exc.timeout,
                output="Timed out while listing uncommitted Git changes.",
            ) from exc
        except FileNotFoundError:
            result = None
        if result is not None and result.returncode == 0:
            entries = iter(result.stdout.split("\0"))
            for entry in entries:
                if len(entry) < 4:
                    continue
                status, name = entry[:2], entry[3:]
                if "D" not in status:
                    names.add(name)
                if "R" in status or "C" in status:
                    next(entries, None)

        safe_names = []
        resolved_source = source.resolve()
        for name in sorted(names):
            candidate = Path(name)
            if candidate.is_absolute() or ".." in candidate.parts:
                continue
            absolute = (resolved_source / candidate).resolve()
            if absolute.is_relative_to(resolved_source):
                safe_names.append(candidate.as_posix())
        return safe_names

    def _node_binary(self, source: Path, name: str) -> str | None:
        bin_dir = source / "node_modules" / ".bin"
        suffixes = (".cmd", ".exe", "") if os.name == "nt" else ("",)
        node_modules = (source / "node_modules").resolve()
        for suffix in suffixes:
            candidate = bin_dir / f"{name}{suffix}"
            if candidate.is_file():
                resolved = candidate.resolve()
                if resolved.is_relative_to(node_modules):
                    return str(candidate)
        return None

    def _run_node_profile(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
        changed_paths: list[str],
    ) -> TestExecutionResult:
        node_modules = source / "node_modules"
        manifest_path = source / "package.json"
        if not node_modules.is_dir() or node_modules.is_symlink():
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "Node/TS profile detected, but local node_modules is missing; dependencies were not installed.",
            )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return TestExecutionResult(TestStatus.ERROR, f"Could not read package.json: {exc}")
        scripts = manifest.get("scripts", {}) if isinstance(manifest, dict) else {}
        if not isinstance(scripts, dict):
            return TestExecutionResult(TestStatus.ERROR, "package.json scripts must be an object.")

        local_path = str(source / "node_modules" / ".bin")
        node_env = dict(environment)
        node_env["PATH"] = os.pathsep.join(
            part for part in (local_path, node_env.get("PATH", "")) if part
        )
        node_env["CI"] = "true"
        commands: list[tuple[str, list[str]]] = []
        if (source / "tsconfig.json").is_file():
            tsc = self._node_binary(source, "tsc")
            if tsc:
                commands.append(("tsc", [tsc, "--noEmit"]))
        npm = shutil.which("npm", path=environment.get("PATH"))
        for script in ("lint", "test"):
            script_text = scripts.get(script)
            if not isinstance(script_text, str) or not script_text.strip():
                continue
            if re.search(r"(^|\s)--(?:watch|watchAll)(?:\s|$)", script_text):
                return TestExecutionResult(
                    TestStatus.UNVERIFIED,
                    f"Node/TS {script} script is configured in watch mode and was not started.",
                )
            if npm is None:
                return TestExecutionResult(
                    TestStatus.UNVERIFIED,
                    "Node/TS scripts are configured, but npm is unavailable in the local environment.",
                )
            commands.append((script, [npm, "run", script]))

        build_script = scripts.get("build")
        build_skipped = False
        build_changed = any(
            Path(path).suffix.casefold()
            in {".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"}
            or Path(path).name.casefold()
            in {"package.json", "tsconfig.json", "vite.config.js", "vite.config.ts", "webpack.config.js"}
            for path in changed_paths
        )
        if build_changed and isinstance(build_script, str) and build_script.strip():
            if npm is None:
                return TestExecutionResult(
                    TestStatus.UNVERIFIED,
                    "A frontend/build change needs the configured build script, but npm is unavailable.",
                )
            if deadline - time.monotonic() >= 5:
                commands.append(("build", [npm, "run", "build"]))
            else:
                build_skipped = True

        if not commands:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "Node/TS profile detected, but no local TypeScript compiler or non-watch lint/test script is available.",
            )

        logs: list[str] = []
        completed: list[str] = []
        for name, command in commands:
            try:
                result = self._run(
                    command,
                    cwd=source,
                    environment=node_env,
                    deadline=deadline,
                )
            except subprocess.TimeoutExpired:
                return TestExecutionResult(
                    TestStatus.ERROR,
                    f"Node/TS {name} exceeded the shared QA timeout.",
                    self._format_logs(*logs),
                )
            except OSError as exc:
                return TestExecutionResult(
                    TestStatus.ERROR,
                    f"Node/TS {name} could not run: {exc}",
                    self._format_logs(*logs),
                )
            logs.extend((result.stdout, result.stderr))
            if result.returncode:
                return TestExecutionResult(
                    TestStatus.FAIL,
                    f"Node/TS {name} failed (exit code {result.returncode}).",
                    self._format_logs(*logs),
                    result.returncode,
                )
            completed.append(name)
        if build_skipped:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "Node/TS checks completed, but build skipped due to timeout budget.",
                self._format_logs(*logs),
                0,
            )
        return TestExecutionResult(
            TestStatus.PASS,
            f"Node/TS checks passed: {', '.join(completed)}.",
            self._format_logs(*logs),
            0,
        )

    def _run_python_profile(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> TestExecutionResult:
        if not importlib.util.find_spec("pytest"):
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "Python profile detected, but pytest is not installed in the shared environment.",
            )
        if not ExecutionBroker._has_tests(source):
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "Python profile detected, but no pytest test files were found.",
            )
        logs: list[str] = []
        try:
            static_result = self._static_check(source, environment, deadline)
            static_failed = static_result is not None and static_result.returncode != 0
            if static_result is not None:
                logs.extend((static_result.stdout, static_result.stderr))
            pytest_result = self._run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "-p",
                    "no:cacheprovider",
                ],
                cwd=source,
                environment=environment,
                deadline=deadline,
            )
            logs.extend((pytest_result.stdout, pytest_result.stderr))
        except subprocess.TimeoutExpired:
            return TestExecutionResult(
                TestStatus.ERROR,
                f"Python profile exceeded its {self.settings.local_qa_timeout_sec}-second timeout.",
                self._format_logs(*logs),
            )
        except (OSError, ValueError) as exc:
            return TestExecutionResult(
                TestStatus.ERROR,
                f"Python profile could not run: {exc}",
                self._format_logs(*logs),
            )

        output = self._format_logs(*logs)
        if pytest_result.returncode == 5:
            return TestExecutionResult(TestStatus.UNVERIFIED, "pytest found no tests to run.", output, 5)
        if pytest_result.returncode not in {0, 1}:
            return TestExecutionResult(
                TestStatus.ERROR,
                f"pytest could not complete successfully (exit code {pytest_result.returncode}).",
                output,
                pytest_result.returncode,
            )
        if pytest_result.returncode != 0 or static_failed:
            return TestExecutionResult(
                TestStatus.FAIL,
                "Python static check or pytest reported a failure.",
                output,
                pytest_result.returncode,
            )
        return TestExecutionResult(
            TestStatus.PASS,
            "Python static check and pytest completed successfully.",
            output,
            pytest_result.returncode,
        )

    def _run_migration_check(
        self,
        source: Path,
        environment: dict[str, str],
        deadline: float,
    ) -> TestExecutionResult:
        ini_path = source / "alembic.ini"
        if not ini_path.is_file() or ini_path.is_symlink():
            return TestExecutionResult(TestStatus.UNVERIFIED, "alembic.ini was not found.")
        if importlib.util.find_spec("alembic") is None:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "DB migration files changed, but Alembic is not installed locally.",
            )
        try:
            with tempfile.TemporaryDirectory(prefix="aiteam-migration-qa-") as directory:
                temp_root = Path(directory)
                database_path = (temp_root / "migration-check.db").resolve()
                if importlib.util.find_spec("aiosqlite") is not None:
                    database_url = f"sqlite+aiosqlite:///{database_path.as_posix()}"
                else:
                    database_url = f"sqlite:///{database_path.as_posix()}"
                parser = configparser.ConfigParser(interpolation=None)
                if not parser.read(ini_path, encoding="utf-8") or not parser.has_section("alembic"):
                    return TestExecutionResult(TestStatus.ERROR, "alembic.ini is invalid.")
                script_location = parser.get("alembic", "script_location", fallback="alembic")
                script_location = script_location.replace("%(here)s", str(source.resolve()))
                script_path = Path(script_location)
                if not script_path.is_absolute():
                    script_location = str((source / script_path).resolve())
                if not Path(script_location).is_relative_to(source.resolve()):
                    return TestExecutionResult(
                        TestStatus.UNVERIFIED,
                        "Alembic script_location resolves outside the project source.",
                    )
                escaped_script_location = script_location.replace("%", "%%")
                parser.set("alembic", "script_location", escaped_script_location)
                if parser.has_option("alembic", "version_locations"):
                    version_locations = parser.get("alembic", "version_locations")
                    version_locations = version_locations.replace(
                        "%(here)s",
                        str(source.resolve()),
                    )
                    parser.set(
                        "alembic",
                        "version_locations",
                        version_locations.replace("%", "%%"),
                    )
                parser.set(
                    "alembic",
                    "sqlalchemy.url",
                    database_url.replace("%", "%%"),
                )
                temp_ini = temp_root / "alembic.ini"
                with temp_ini.open("w", encoding="utf-8") as file:
                    parser.write(file)
                migration_env = dict(environment)
                migration_env["DATABASE_URL"] = database_url
                migration_env["SQLALCHEMY_DATABASE_URL"] = database_url
                result = self._run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "alembic",
                        "-c",
                        str(temp_ini),
                        "upgrade",
                        "head",
                    ],
                    cwd=source,
                    environment=migration_env,
                    deadline=deadline,
                )
                logs = self._format_logs(result.stdout, result.stderr)
                if result.returncode:
                    return TestExecutionResult(
                        TestStatus.FAIL,
                        "DB migration check failed on a temporary SQLite database.",
                        logs,
                        result.returncode,
                    )
                return TestExecutionResult(
                    TestStatus.PASS,
                    "DB migrations upgraded successfully on temporary SQLite.",
                    logs,
                    0,
                )
        except subprocess.TimeoutExpired:
            return TestExecutionResult(
                TestStatus.ERROR,
                "DB migration check exceeded the shared QA timeout.",
            )
        except (configparser.Error, OSError, ValueError) as exc:
            return TestExecutionResult(TestStatus.ERROR, f"DB migration check could not run: {exc}")

    def _execute_sync(self, project_code: str) -> TestExecutionResult:
        source = self._local_source(project_code)
        if source is None:
            return TestExecutionResult(
                TestStatus.UNVERIFIED,
                "The project source directory is missing or outside the configured workspace.",
            )
        profile = detect_qa_profile(source)
        if profile is QAProfile.NONE:
            return TestExecutionResult(TestStatus.UNVERIFIED, "No supported Python or Node/TS project profile was found.")
        if profile is QAProfile.STATIC_HTML:
            return self._run_static_html_profile(source)
        environment = self._environment(source)
        deadline = time.monotonic() + self.settings.local_qa_timeout_sec
        changed_paths: list[str] = []
        results: dict[str, TestExecutionResult] = {}
        if profile in {QAProfile.PYTHON, QAProfile.MIXED_FULLSTACK}:
            results["python"] = self._run_python_profile(source, environment, deadline)
        if profile in {QAProfile.NODE_TS, QAProfile.MIXED_FULLSTACK}:
            if (source / "node_modules").is_dir() or (source / "alembic.ini").is_file():
                try:
                    changed_paths = self._changed_paths(source, environment, deadline)
                except subprocess.TimeoutExpired as exc:
                    return TestExecutionResult(
                        TestStatus.ERROR,
                        f"Could not determine changed files because Git timed out: {str(exc)[:300]}",
                    )
                except (OSError, subprocess.TimeoutExpired, ValueError):
                    changed_paths = []
            results["node_ts"] = self._run_node_profile(
                source,
                environment,
                deadline,
                changed_paths,
            )
        if (source / "alembic.ini").is_file() and not changed_paths:
            try:
                changed_paths = self._changed_paths(source, environment, deadline)
            except subprocess.TimeoutExpired as exc:
                return TestExecutionResult(
                    TestStatus.ERROR,
                    f"Could not determine changed files because Git timed out: {str(exc)[:300]}",
                )
            except (OSError, subprocess.TimeoutExpired, ValueError):
                changed_paths = []
        migration_touched = any(
            name.casefold().endswith((".py", ".sql"))
            and (
                "alembic" in name.casefold()
                or "migration" in name.casefold()
                or Path(name).name.casefold() in {"models.py", "tables.py"}
            )
            for name in changed_paths
        )
        if (source / "alembic.ini").is_file() and migration_touched:
            results["db_migration"] = self._run_migration_check(
                source,
                environment,
                deadline,
            )

        statuses = [result.status for result in results.values()]
        if TestStatus.FAIL in statuses:
            status = TestStatus.FAIL
        elif TestStatus.ERROR in statuses:
            status = TestStatus.ERROR
        elif TestStatus.UNVERIFIED in statuses:
            status = TestStatus.UNVERIFIED
        else:
            status = TestStatus.PASS
        profiles = {
            name: {
                "status": result.status.value,
                "summary": result.summary[:500],
                "logs": result.logs[:MAX_TEST_LOG_BYTES],
            }
            for name, result in results.items()
        }
        summary = " | ".join(
            f"{name}: {result.status.value} - {result.summary}"
            for name, result in results.items()
        )
        logs = self._format_logs(*(result.logs for result in results.values()))
        exit_code = next(
            (result.exit_code for result in results.values() if result.exit_code not in (None, 0)),
            0 if status is TestStatus.PASS else None,
        )
        return TestExecutionResult(status, summary[:1600], logs, exit_code, profiles)

    async def execute(self, project_code: str) -> TestExecutionResult:
        async with self._semaphore:
            return await asyncio.to_thread(self._execute_sync, project_code)
