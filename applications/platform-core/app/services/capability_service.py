import json
import os
import re
import secrets
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
from app.core.config import get_settings
from app.models.tables import Capability, Project, ProjectCapabilityOverride
from app.services.mcp_security import validate_stdio_command
from app.services.url_security import (
    PublicURLValidationError,
    assert_public_host,
    validate_public_https_url,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

MAX_CAPABILITY_BYTES = 512 * 1024
FETCH_TIMEOUT_SECONDS = 10
PREVIEW_TTL_SECONDS = 600
MAX_PENDING_PREVIEWS = 64
MAX_SKILL_CONTEXT_CHARS = 6000
ALLOWED_ROLES = frozenset({"ba", "dev", "qa"})
ENV_KEY_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]*$")
SLUG_PATTERN = re.compile(r"[^a-z0-9]+")


class CapabilityInstallError(ValueError):
    """Raised when a capability source is invalid or cannot be installed safely."""


@dataclass(frozen=True)
class _PreparedCapability:
    slug: str
    name: str
    kind: str
    source_url: str
    description: str
    config: dict
    roles: list[str]
    trust_level: str
    content: bytes | None = None


class CapabilityService:
    """Two-step installer and role/project capability resolver."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=time.monotonic,
    ) -> None:
        self.root = Path(root or get_settings().cleanup_root).resolve()
        self._transport = transport
        self._clock = clock
        self._previews: dict[str, tuple[float, _PreparedCapability]] = {}

    async def preview_install(self, source_url: str) -> dict:
        url = self._validate_source_url(source_url)
        content, content_type = await self._download_source(url)
        prepared = self._parse_source(url, content, content_type)
        self._expire_previews()
        while len(self._previews) >= MAX_PENDING_PREVIEWS:
            self._previews.pop(next(iter(self._previews)))
        token = secrets.token_urlsafe(24)
        self._previews[token] = (self._clock() + PREVIEW_TTL_SECONDS, prepared)
        return {
            "preview_token": token,
            "kind": prepared.kind,
            "slug": prepared.slug,
            "name": prepared.name,
            "description": prepared.description,
            "roles": prepared.roles,
            "trust_level": prepared.trust_level,
            "config": prepared.config,
        }

    def catalog(self, installed_slugs: set[str] | None = None) -> list[dict]:
        path = self.root / "configs" / "catalog.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CapabilityInstallError("Starter catalog is unavailable or invalid.") from exc
        presets = data.get("presets") if isinstance(data, dict) else None
        if not isinstance(presets, list):
            raise CapabilityInstallError("Starter catalog must contain a presets list.")
        installed = installed_slugs or set()
        return [
            {
                "slug": item["slug"],
                "name": item["name"],
                "kind": item["kind"],
                "description": item["description"],
                "roles": item["roles"],
                "config": {
                    key: value
                    for key, value in (item.get("config") or {}).items()
                    if key not in {"args", "env_keys"}
                },
                "installed": item["slug"] in installed,
            }
            for item in presets
            if isinstance(item, dict)
            and all(key in item for key in ("slug", "name", "kind", "description", "roles"))
        ]

    async def preview_catalog(self, slug: str) -> dict:
        catalog = self.catalog()
        preset = next((item for item in catalog if item["slug"] == slug), None)
        if preset is None:
            raise CapabilityInstallError("Starter preset was not found.")
        raw_catalog = json.loads(
            (self.root / "configs" / "catalog.json").read_text(encoding="utf-8")
        )
        raw_preset = next(
            item for item in raw_catalog["presets"] if item.get("slug") == slug
        )
        source_url = f"catalog://{slug}"
        if raw_preset["kind"] == "skill":
            content = raw_preset.get("content")
            if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_CAPABILITY_BYTES:
                raise CapabilityInstallError("Starter skill content is invalid or too large.")
            prepared = self._parse_skill(source_url, content, content.encode("utf-8"))
        elif raw_preset["kind"] == "mcp":
            config = raw_preset.get("config")
            if not isinstance(config, dict):
                raise CapabilityInstallError("Starter MCP configuration is invalid.")
            payload = {
                **config,
                "name": raw_preset["name"],
                "slug": slug,
                "description": raw_preset["description"],
                "roles": raw_preset["roles"],
                "trust_level": raw_preset.get("trust_level", "read_only"),
            }
            prepared = self._parse_mcp_json(
                source_url,
                json.dumps(payload),
            )
        else:
            raise CapabilityInstallError("Unsupported starter preset kind.")
        self._expire_previews()
        while len(self._previews) >= MAX_PENDING_PREVIEWS:
            self._previews.pop(next(iter(self._previews)))
        token = secrets.token_urlsafe(24)
        self._previews[token] = (self._clock() + PREVIEW_TTL_SECONDS, prepared)
        return {
            "preview_token": token,
            "kind": prepared.kind,
            "slug": prepared.slug,
            "name": prepared.name,
            "description": prepared.description,
            "roles": prepared.roles,
            "trust_level": prepared.trust_level,
            "config": prepared.config,
        }

    async def confirm_install(
        self,
        db: AsyncSession,
        *,
        preview_token: str,
        roles: list[str],
        global_enabled: bool,
        project_id: str | None = None,
    ) -> Capability:
        self._expire_previews()
        item = self._previews.get(preview_token)
        if not item:
            raise CapabilityInstallError("Preview token is invalid or expired.")
        _, prepared = item
        selected_roles = self._validate_roles(roles)
        existing = await db.scalar(select(Capability).where(Capability.slug == prepared.slug))
        if existing:
            raise CapabilityInstallError(f"Capability slug already exists: {prepared.slug}")

        project: Project | None = None
        if project_id:
            try:
                project = await db.get(Project, uuid.UUID(project_id))
            except (ValueError, TypeError):
                project = None
            if project is None:
                raise CapabilityInstallError("Project not found for capability override.")

        skill_path: Path | None = None
        original_mcp_config: bytes | None = None
        mcp_config_path = self.root / "configs" / "mcp.json"
        try:
            config = dict(prepared.config)
            if prepared.kind == "skill":
                skill_path = self.root / "skills" / prepared.slug / "SKILL.md"
                if skill_path.exists():
                    raise CapabilityInstallError(f"Skill file already exists: {skill_path}")
                config["path"] = str(skill_path)
                self._write_atomic(skill_path, prepared.content or b"")
            elif prepared.kind == "mcp":
                current = self._read_mcp_config(mcp_config_path)
                original_mcp_config = (
                    mcp_config_path.read_bytes() if mcp_config_path.is_file() else None
                )
                current[prepared.slug] = config
                self._write_atomic(
                    mcp_config_path,
                    json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8"),
                )

            capability = Capability(
                slug=prepared.slug,
                name=prepared.name,
                kind=prepared.kind,
                source_url=prepared.source_url,
                description=prepared.description,
                config_json=config,
                default_roles_json=selected_roles,
                global_enabled=bool(global_enabled),
                trust_level=prepared.trust_level,
            )
            db.add(capability)
            await db.flush()
            if project is not None:
                db.add(
                    ProjectCapabilityOverride(
                        project_id=project.id,
                        capability_id=capability.id,
                        enabled=True,
                        roles_json=selected_roles,
                    )
                )
            await db.commit()
            await db.refresh(capability)
        except Exception:
            await db.rollback()
            if skill_path is not None:
                skill_path.unlink(missing_ok=True)
                try:
                    skill_path.parent.rmdir()
                except OSError:
                    pass
            elif prepared.kind == "mcp":
                self._restore_file(mcp_config_path, original_mcp_config)
            raise

        self._previews.pop(preview_token, None)
        return capability

    async def list_effective(
        self,
        db: AsyncSession,
        *,
        project_id: str | None = None,
        role: str | None = None,
    ) -> list[tuple[Capability, bool, list[str]]]:
        normalized_role = self._validate_role(role) if role is not None else None
        capabilities = list((await db.scalars(select(Capability).order_by(Capability.name))).all())
        overrides: dict[str, ProjectCapabilityOverride] = {}
        if project_id:
            try:
                project_uuid = uuid.UUID(project_id)
            except (ValueError, TypeError):
                project_uuid = None
            if project_uuid is None:
                raise CapabilityInstallError("Invalid project id.")
            overrides = {
                str(item.capability_id): item
                for item in (
                    await db.scalars(
                        select(ProjectCapabilityOverride).where(
                            ProjectCapabilityOverride.project_id == project_uuid
                        )
                    )
                ).all()
            }

        result = []
        for capability in capabilities:
            override = overrides.get(str(capability.id))
            enabled = override.enabled if override is not None else capability.global_enabled
            roles = (
                self._validate_roles(override.roles_json)
                if override is not None and override.roles_json is not None
                else self._validate_roles(capability.default_roles_json or [])
            )
            if normalized_role and normalized_role not in roles:
                continue
            result.append((capability, enabled, roles))
        return result

    async def resolve_skill_context(
        self,
        db: AsyncSession,
        *,
        project_id: str,
        role: str,
        task_context: str,
    ) -> str:
        role = self._validate_role(role)
        capabilities = await self.list_effective(db, project_id=project_id, role=role)
        tokens = {
            word.casefold()
            for word in re.findall(r"[^\W_]{2,}", task_context, flags=re.UNICODE)
        }
        parts: list[str] = []
        used = 0
        for capability, enabled, roles in capabilities:
            if not enabled or capability.kind != "skill" or role not in roles:
                continue
            description = " ".join((capability.description or "").split())
            header = (
                f"- {capability.name[:80]}: {description[:180]}"
                if description
                else f"- {capability.name[:80]}"
            )
            remaining = MAX_SKILL_CONTEXT_CHARS - used
            if remaining <= 0:
                break
            header = header[:remaining]
            parts.append(header)
            used += len(header)

            skill_path = self._safe_skill_path(capability.config_json.get("path"))
            if skill_path is None or not skill_path.is_file():
                continue
            keywords = {
                word.casefold()
                for word in re.findall(
                    r"[^\W_]{2,}",
                    f"{capability.name} {capability.description}",
                    flags=re.UNICODE,
                )
            }
            if not tokens.intersection(keywords):
                continue
            remaining = MAX_SKILL_CONTEXT_CHARS - used
            if remaining <= 0:
                break
            content = skill_path.read_text(encoding="utf-8", errors="replace")[:remaining]
            parts.append(content)
            used += len(content)
        return "\n\n".join(parts)

    async def delete(self, db: AsyncSession, capability: Capability) -> None:
        config = capability.config_json or {}
        if capability.kind == "skill":
            skill_path = self._safe_skill_path(config.get("path"))
            if skill_path is not None:
                skill_path.unlink(missing_ok=True)
                try:
                    skill_path.parent.rmdir()
                except OSError:
                    pass
        elif capability.kind == "mcp":
            path = self.root / "configs" / "mcp.json"
            original = path.read_bytes() if path.is_file() else None
            try:
                config_data = self._read_mcp_config(path)
                config_data.pop(capability.slug, None)
                self._write_atomic(path, json.dumps(config_data, ensure_ascii=False, indent=2).encode())
            except Exception:
                self._restore_file(path, original)
                raise
        await db.delete(capability)
        await db.commit()

    def _expire_previews(self) -> None:
        now = self._clock()
        for token, (expires_at, _) in list(self._previews.items()):
            if expires_at <= now:
                self._previews.pop(token, None)

    @staticmethod
    def _validate_source_url(source_url: str) -> str:
        try:
            return validate_public_https_url(source_url)
        except PublicURLValidationError as exc:
            raise CapabilityInstallError(str(exc)) from exc

    async def _assert_public_host(self, source_url: str) -> None:
        try:
            await assert_public_host(
                source_url,
                transport=self._transport,
                timeout_seconds=FETCH_TIMEOUT_SECONDS,
            )
        except PublicURLValidationError as exc:
            raise CapabilityInstallError(str(exc)) from exc

    async def _download_source(self, source_url: str) -> tuple[bytes, str]:
        parsed = urlparse(source_url)
        host = (parsed.hostname or "").casefold()
        if host == "github.com":
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) < 2:
                raise CapabilityInstallError("GitHub source must identify a repository.")
            owner, repository = parts[0], parts[1].removesuffix(".git")
            if len(parts) >= 5 and parts[2] in {"blob", "tree"}:
                branch = parts[3]
                path = "/".join(parts[4:])
                skill_path = path if path.endswith("SKILL.md") else f"{path}/SKILL.md"
                raw_url = f"https://raw.githubusercontent.com/{owner}/{repository}/{branch}/{skill_path}"
            else:
                metadata = await self._get_bytes(
                    f"https://api.github.com/repos/{owner}/{repository}",
                    headers={"Accept": "application/vnd.github+json"},
                )
                try:
                    default_branch = json.loads(metadata.decode("utf-8"))["default_branch"]
                except (KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise CapabilityInstallError("GitHub repository metadata is invalid.") from exc
                raw_url = (
                    f"https://raw.githubusercontent.com/{owner}/{repository}/"
                    f"{default_branch}/SKILL.md"
                )
            return await self._get_bytes_with_type(raw_url)
        return await self._get_bytes_with_type(source_url)

    async def _get_bytes_with_type(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        content, content_type = await self._get_bytes(url, headers=headers, with_type=True)
        return content, content_type

    async def _get_bytes(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        with_type: bool = False,
    ) -> bytes | tuple[bytes, str]:
        checked_url = self._validate_source_url(url)
        await self._assert_public_host(checked_url)
        try:
            async with (
                httpx.AsyncClient(
                    timeout=FETCH_TIMEOUT_SECONDS,
                    follow_redirects=False,
                    transport=self._transport,
                    trust_env=False,
                ) as client,
                client.stream("GET", checked_url, headers=headers) as response,
            ):
                if response.status_code >= 300:
                    raise CapabilityInstallError(
                        f"Capability source returned HTTP {response.status_code}."
                    )
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > MAX_CAPABILITY_BYTES:
                    raise CapabilityInstallError("Capability source exceeds 512 KB.")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_CAPABILITY_BYTES:
                        raise CapabilityInstallError("Capability source exceeds 512 KB.")
                content = bytes(body)
                if with_type:
                    return content, response.headers.get("content-type", "")
                return content
        except httpx.TimeoutException as exc:
            raise CapabilityInstallError("Capability source timed out after 10 seconds.") from exc
        except httpx.HTTPError as exc:
            raise CapabilityInstallError(f"Could not fetch capability source: {exc}") from exc

    def _parse_source(self, source_url: str, content: bytes, content_type: str) -> _PreparedCapability:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise CapabilityInstallError("Capability source must be UTF-8 text.") from exc

        if text.lstrip().startswith("{") or "json" in content_type.casefold():
            return self._parse_mcp_json(source_url, text)
        return self._parse_skill(source_url, text, content)

    @classmethod
    def _parse_skill(cls, source_url: str, text: str, content: bytes) -> _PreparedCapability:
        match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.DOTALL)
        if not match:
            raise CapabilityInstallError("SKILL.md frontmatter is missing its closing delimiter.")
        frontmatter = match.group(1)
        metadata: dict[str, str | list[str]] = {}
        current_list = ""
        for line in frontmatter.splitlines():
            if line.startswith((" ", "\t")) and current_list:
                value = line.strip().lstrip("-").strip().strip("'\"")
                if value:
                    metadata.setdefault(current_list, [])
                    if isinstance(metadata[current_list], list):
                        metadata[current_list].append(value)
                continue
            key, separator, value = line.partition(":")
            if not separator:
                continue
            key = key.strip().casefold()
            value = value.strip().strip("'\"")
            current_list = key if not value else ""
            if value.startswith("[") and value.endswith("]"):
                metadata[key] = [part.strip().strip("'\"") for part in value[1:-1].split(",") if part.strip()]
            elif value:
                metadata[key] = value
        name = str(metadata.get("name", "")).strip()
        description = str(metadata.get("description", "")).strip()
        if not name or not description:
            raise CapabilityInstallError("SKILL.md frontmatter requires name and description.")
        roles = cls._validate_roles(metadata.get("roles", ["ba", "dev", "qa"]))
        slug = cls._slug(str(metadata.get("slug", name)))
        if not slug:
            raise CapabilityInstallError("Skill name does not produce a valid slug.")
        return _PreparedCapability(
            slug=slug,
            name=name[:200],
            kind="skill",
            source_url=source_url,
            description=description[:2000],
            config={},
            roles=roles,
            trust_level="read_only",
            content=content,
        )

    @classmethod
    def _parse_mcp_json(cls, source_url: str, text: str) -> _PreparedCapability:
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CapabilityInstallError("MCP configuration is not valid JSON.") from exc
        if isinstance(value, dict) and isinstance(value.get("mcpServers"), dict):
            servers = value["mcpServers"]
            if len(servers) != 1:
                raise CapabilityInstallError("MCP preview must contain exactly one server.")
            name, value = next(iter(servers.items()))
        else:
            name = value.get("name", "") if isinstance(value, dict) else ""
        if not isinstance(value, dict):
            raise CapabilityInstallError("MCP configuration must be a JSON object.")
        transport = value.get("transport")
        if transport not in {"streamable_http", "sse", "stdio"}:
            raise CapabilityInstallError("MCP transport must be streamable_http, sse, or stdio.")
        config = {"transport": transport}
        if transport == "stdio":
            command = value.get("command")
            args = value.get("args", [])
            if not isinstance(command, str) or not command.strip():
                raise CapabilityInstallError("stdio MCP configuration requires a command.")
            try:
                command = validate_stdio_command(command)
            except ValueError as exc:
                raise CapabilityInstallError(str(exc)) from exc
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                raise CapabilityInstallError("MCP args must be a list of strings.")
            config.update({"command": command, "args": args[:64]})
        else:
            url = value.get("url")
            if not isinstance(url, str):
                raise CapabilityInstallError("HTTP MCP configuration requires a URL.")
            config["url"] = cls._validate_source_url(url)
        env_keys = value.get("env_keys", [])
        if (
            not isinstance(env_keys, list)
            or not all(isinstance(key, str) and ENV_KEY_PATTERN.fullmatch(key) for key in env_keys)
        ):
            raise CapabilityInstallError("env_keys must contain valid environment variable names.")
        config["env_keys"] = sorted(set(env_keys))
        if value.get("requires_browser") is True:
            config["requires_browser"] = True
        roles = cls._validate_roles(value.get("roles", ["ba", "dev", "qa"]))
        name = str(name or value.get("name") or config.get("url") or config.get("command") or "MCP server")
        description = str(value.get("description", f"MCP {transport} server"))[:2000]
        slug = cls._slug(str(value.get("slug", name)))
        if not slug:
            raise CapabilityInstallError("MCP name does not produce a valid slug.")
        trust_level = value.get("trust_level", "write_requires_approval")
        if trust_level not in {"read_only", "write_requires_approval"}:
            raise CapabilityInstallError("Unsupported MCP trust level.")
        return _PreparedCapability(
            slug=slug,
            name=name[:200],
            kind="mcp",
            source_url=source_url,
            description=description,
            config=config,
            roles=roles,
            trust_level=trust_level,
        )

    @staticmethod
    def _slug(value: str) -> str:
        return SLUG_PATTERN.sub("-", value.casefold()).strip("-")[:96]

    @staticmethod
    def _validate_role(role: str | None) -> str:
        normalized = (role or "").strip().casefold()
        if normalized not in ALLOWED_ROLES:
            raise CapabilityInstallError(f"Unsupported role: {role}")
        return normalized

    @classmethod
    def _validate_roles(cls, roles: object) -> list[str]:
        if not isinstance(roles, list):
            raise CapabilityInstallError("roles must be a list.")
        normalized = list(dict.fromkeys(cls._validate_role(str(role)) for role in roles))
        if not normalized:
            raise CapabilityInstallError("At least one role must be selected.")
        return normalized

    def _safe_skill_path(self, configured_path: object) -> Path | None:
        if not isinstance(configured_path, str) or not configured_path:
            return None
        path = Path(configured_path).resolve()
        skills_root = (self.root / "skills").resolve()
        if path.name != "SKILL.md" or not path.is_relative_to(skills_root):
            return None
        return path

    @staticmethod
    def _read_mcp_config(path: Path) -> dict:
        if not path.is_file():
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CapabilityInstallError(f"Could not read MCP registry file: {exc}") from exc
        if not isinstance(value, dict):
            raise CapabilityInstallError("MCP registry file must contain an object.")
        return value

    @staticmethod
    def _write_atomic(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp_file:
                temp_name = temp_file.name
                temp_file.write(content)
            os.replace(temp_name, path)
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)

    @classmethod
    def _restore_file(cls, path: Path, original: bytes | None) -> None:
        if original is None:
            path.unlink(missing_ok=True)
        else:
            cls._write_atomic(path, original)
