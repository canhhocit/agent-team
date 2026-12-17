import asyncio
import ipaddress
import json
import os
import re
import secrets
import socket
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.tables import Capability, Project, ProjectCapabilityOverride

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
            for word in re.findall(r"[A-Za-z0-9_-]{3,}", task_context)
        }
        parts: list[str] = []
        used = 0
        for capability, enabled, roles in capabilities:
            if not enabled or capability.kind != "skill" or role not in roles:
                continue
            header = f"[Skill: {capability.name}]\n{capability.description}".strip()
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
                    r"[A-Za-z0-9_-]{3,}",
                    f"{capability.name} {capability.description}",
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
        parsed = urlparse(source_url.strip())
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
        ):
            raise CapabilityInstallError("Capability sources must use a public HTTPS URL.")
        host = parsed.hostname.rstrip(".").casefold()
        if (
            host in {"localhost", "localhost.localdomain"}
            or host.endswith((".localhost", ".local", ".internal"))
        ):
            raise CapabilityInstallError("Local and private capability URLs are not allowed.")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise CapabilityInstallError("Local and private capability URLs are not allowed.")
        return source_url.strip()

    async def _assert_public_host(self, source_url: str) -> None:
        if self._transport is not None:
            return
        host = urlparse(source_url).hostname or ""
        if host.casefold() in {
            "github.com",
            "api.github.com",
            "raw.githubusercontent.com",
            "gist.githubusercontent.com",
        }:
            return
        try:
            addresses = await asyncio.wait_for(
                asyncio.to_thread(
                    socket.getaddrinfo,
                    host,
                    443,
                    0,
                    socket.SOCK_STREAM,
                ),
                timeout=FETCH_TIMEOUT_SECONDS,
            )
        except (OSError, TimeoutError) as exc:
            raise CapabilityInstallError(f"Could not resolve capability source host: {host}") from exc
        if any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            raise CapabilityInstallError("Local and private capability URLs are not allowed.")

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
        roles = cls._validate_roles(value.get("roles", ["ba", "dev", "qa"]))
        name = str(name or value.get("name") or config.get("url") or config.get("command") or "MCP server")
        description = str(value.get("description", f"MCP {transport} server"))[:2000]
        slug = cls._slug(str(value.get("slug", name)))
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
