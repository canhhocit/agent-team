import ipaddress
import os
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.tables import AppSetting, Capability

SETTING_MODELS = ("BA_MODEL", "DEV_MODEL", "QA_MODEL")
SETTING_FALLBACK_MODELS = (
    "BA_FALLBACK_MODEL",
    "DEV_FALLBACK_MODEL",
    "QA_FALLBACK_MODEL",
)
SETTING_LIMITS = {
    "MAX_TOKENS_PER_TASK": (0, 10_000_000),
    "MAX_CONCURRENT_TASKS": (1, 4),
    "LOCAL_QA_TIMEOUT_SEC": (1, 600),
    "BROWSER_QA_CHANNEL": ("chrome", "msedge"),
}
SECRET_MASK_PREFIX = "••••"


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def mask_secret(value: str) -> str:
    return f"{SECRET_MASK_PREFIX}{value[-4:]}" if len(value) > 4 else SECRET_MASK_PREFIX


class SettingsService:
    async def apply_stored(self, db: AsyncSession) -> None:
        rows = await db.scalars(
            select(AppSetting).where(
                AppSetting.key.in_(
                    {*SETTING_MODELS, *SETTING_LIMITS.keys()}
                )
            )
        )
        values = {row.key: (row.value, row.is_secret) for row in rows}
        self.apply_runtime(values)

    async def get(self, db: AsyncSession) -> dict:
        stored = {
            item.key: item.value
            for item in (await db.scalars(select(AppSetting))).all()
        }
        defaults = get_settings()
        models = {
            key: stored.get(key, {
                "BA_MODEL": "ba-qwen",
                "DEV_MODEL": "dev-gpt-120b",
                "QA_MODEL": "test-gpt-20b",
            }[key])
            for key in SETTING_MODELS
        }
        fallback_models = {key: stored.get(key) or None for key in SETTING_FALLBACK_MODELS}
        limits = {
            "MAX_TOKENS_PER_TASK": int(stored.get("MAX_TOKENS_PER_TASK", defaults.max_tokens_per_task)),
            "MAX_CONCURRENT_TASKS": int(stored.get("MAX_CONCURRENT_TASKS", defaults.max_concurrent_tasks)),
            "LOCAL_QA_TIMEOUT_SEC": int(stored.get("LOCAL_QA_TIMEOUT_SEC", defaults.local_qa_timeout_sec)),
            "BROWSER_QA_CHANNEL": stored.get("BROWSER_QA_CHANNEL", defaults.browser_qa_browser_channel),
        }
        capabilities = await db.scalars(
            select(Capability).where(Capability.kind == "mcp").order_by(Capability.name)
        )
        mcp_env = {}
        for capability in capabilities:
            env_keys = (capability.config_json or {}).get("env_keys", [])
            if not isinstance(env_keys, list) or not env_keys:
                continue
            values = {}
            for env_key in env_keys:
                key = self._mcp_setting_key(capability.slug, env_key)
                value = stored.get(key, os.environ.get(env_key, ""))
                values[env_key] = {
                    "is_set": bool(value),
                    "masked": mask_secret(value) if value else "",
                }
            mcp_env[capability.slug] = values
        return {
            "models": models,
            "fallback_models": fallback_models,
            "limits": limits,
            "mcp_env": mcp_env,
        }

    async def update(self, db: AsyncSession, payload: dict[str, Any]) -> dict:
        values: dict[str, tuple[str, bool]] = {}
        models = payload.get("models", {})
        fallback_models = payload.get("fallback_models", {})
        limits = payload.get("limits", {})
        mcp_env = payload.get("mcp_env", {})
        if (
            not isinstance(models, dict)
            or not isinstance(fallback_models, dict)
            or not isinstance(limits, dict)
            or not isinstance(mcp_env, dict)
        ):
            raise TypeError("models, fallback_models, limits, and mcp_env must be objects.")

        for name, value in models.items():
            if name not in SETTING_MODELS or not isinstance(value, str) or not value.strip():
                raise ValueError(f"Invalid model setting: {name}.")
            values[name] = (value.strip()[:128], False)

        delete_keys = set()
        for name, value in fallback_models.items():
            if name not in SETTING_FALLBACK_MODELS or not isinstance(value, str):
                raise ValueError(f"Invalid fallback model setting: {name}.")
            cleaned = value.strip()
            if cleaned:
                values[name] = (cleaned[:128], False)
            else:
                delete_keys.add(name)

        for name, value in limits.items():
            if name not in SETTING_LIMITS:
                raise ValueError(f"Unsupported setting: {name}.")
            allowed = SETTING_LIMITS[name]
            if name == "BROWSER_QA_CHANNEL":
                if value not in allowed:
                    raise ValueError("BROWSER_QA_CHANNEL must be chrome or msedge.")
                values[name] = (str(value), False)
            else:
                if isinstance(value, bool):
                    raise ValueError(f"{name} must be an integer.")
                try:
                    number = int(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{name} must be an integer.") from exc
                if number < allowed[0] or number > allowed[1]:
                    raise ValueError(f"{name} is outside its allowed range.")
                values[name] = (str(number), False)

        for slug, env_values in mcp_env.items():
            capability = await db.scalar(
                select(Capability).where(Capability.slug == slug, Capability.kind == "mcp")
            )
            if capability is None or not isinstance(env_values, dict):
                raise ValueError(f"Unknown MCP environment target: {slug}.")
            allowed_keys = set((capability.config_json or {}).get("env_keys", []))
            for key, raw_value in env_values.items():
                if key not in allowed_keys or not isinstance(raw_value, str):
                    raise ValueError(f"Unsupported MCP environment key for {slug}.")
                cleaned = raw_value.strip()
                if not cleaned or cleaned.startswith(SECRET_MASK_PREFIX):
                    continue
                values[self._mcp_setting_key(slug, key)] = (cleaned, True)

        for key, (value, is_secret) in values.items():
            row = await db.get(AppSetting, key)
            if row is None:
                row = AppSetting(key=key, value=value, is_secret=is_secret)
                db.add(row)
            else:
                row.value = value
                row.is_secret = is_secret
        for key in delete_keys:
            row = await db.get(AppSetting, key)
            if row is not None:
                await db.delete(row)
        await db.commit()
        self.apply_runtime(values)
        return await self.get(db)

    async def model_for_role(self, db: AsyncSession, role: str) -> str | None:
        row = await db.get(AppSetting, f"{role.upper()}_MODEL")
        return row.value if row else None

    async def fallback_model_for_role(self, db: AsyncSession, role: str) -> str | None:
        row = await db.get(AppSetting, f"{role.upper()}_FALLBACK_MODEL")
        return row.value if row and row.value else None

    async def value(self, db: AsyncSession, key: str, default: Any) -> Any:
        row = await db.get(AppSetting, key)
        if row is None:
            return default
        if isinstance(default, int):
            try:
                return int(row.value)
            except ValueError:
                return default
        return row.value

    async def mcp_environment(
        self,
        db: AsyncSession,
        *,
        slug: str,
        env_keys: list[str],
    ) -> dict[str, str]:
        env = {
            key: os.environ[key]
            for key in env_keys
            if isinstance(key, str) and key in os.environ
        }
        if not hasattr(db, "scalars"):
            return env
        rows = await db.scalars(
            select(AppSetting).where(
                AppSetting.key.in_([self._mcp_setting_key(slug, key) for key in env_keys])
            )
        )
        for row in rows:
            env_key = row.key.removeprefix(f"MCP_ENV_{slug.upper()}_")
            if env_key in env_keys:
                env[env_key] = row.value
        return env

    @staticmethod
    def apply_runtime(values: dict[str, tuple[str, bool]]) -> None:
        runtime = get_settings()
        mapping = {
            "MAX_TOKENS_PER_TASK": "max_tokens_per_task",
            "MAX_CONCURRENT_TASKS": "max_concurrent_tasks",
            "LOCAL_QA_TIMEOUT_SEC": "local_qa_timeout_sec",
            "BROWSER_QA_CHANNEL": "browser_qa_browser_channel",
        }
        for key, attr in mapping.items():
            if key in values:
                value = values[key][0]
                setattr(runtime, attr, int(value) if key != "BROWSER_QA_CHANNEL" else value)
        try:
            from app.services.workflow_runner import WorkflowRunner

            runner = WorkflowRunner._instance
            if runner is not None and "MAX_CONCURRENT_TASKS" in values:
                import asyncio

                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return
                loop.create_task(runner.notify_concurrency_change())
        except ImportError:
            pass

    @staticmethod
    def _mcp_setting_key(slug: str, env_key: str) -> str:
        return f"MCP_ENV_{slug.upper()}_{env_key}"
