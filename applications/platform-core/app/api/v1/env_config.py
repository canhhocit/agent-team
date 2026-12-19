import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel

from app.core.config import get_settings
from app.core.security import is_local_lite_browser_request
from app.services.settings_service import is_loopback_host

router = APIRouter(tags=["env-config"])
public_setup_router = APIRouter(tags=["setup"])

ENV_FIELDS = [
    {"key": "GROQ_API_KEY", "group": "llm", "label": "Groq API Key", "secret": True, "placeholder": "gsk_..."},
    {"key": "GEMINI_API_KEY", "group": "llm", "label": "Gemini API Key", "secret": True, "placeholder": "AIza..."},
    {"key": "OPENAI_API_KEY", "group": "llm", "label": "OpenAI API Key", "secret": True, "placeholder": "sk-..."},
    {"key": "ANTHROPIC_API_KEY", "group": "llm", "label": "Anthropic API Key", "secret": True, "placeholder": "sk-ant-..."},
    {"key": "NINEROUTER_API_BASE", "group": "llm", "label": "NineRouter Base URL", "secret": False, "placeholder": "https://..."},
    {"key": "NINEROUTER_API_KEY", "group": "llm", "label": "NineRouter API Key", "secret": True, "placeholder": "nr-..."},
    {"key": "LITELLM_URL", "group": "llm", "label": "LiteLLM URL (trống = gọi thẳng provider)", "secret": False, "placeholder": "http://localhost:4000"},
    {"key": "LITELLM_MASTER_KEY", "group": "llm", "label": "LiteLLM Master Key", "secret": True, "placeholder": "sk-..."},
    {"key": "TELEGRAM_BOT_TOKEN", "group": "telegram", "label": "Telegram Bot Token", "secret": True, "placeholder": "123456:ABC-..."},
    {"key": "TELEGRAM_ALLOWED_USER_IDS", "group": "telegram", "label": "Telegram User IDs (cách nhau dấu phẩy)", "secret": False, "placeholder": "7370342275"},
    {"key": "INTERNAL_API_TOKEN", "group": "platform", "label": "Web / Internal API Token", "secret": True, "placeholder": "change_me_internal_api_token"},
    {"key": "DEFAULT_AUTONOMY_MODE", "group": "platform", "label": "Autonomy Mode Mặc Định (A / B / C)", "secret": False, "placeholder": "A"},
    {"key": "BUDGET_ENFORCEMENT_ENABLED", "group": "platform", "label": "Giới Hạn Ngân Sách (true / false)", "secret": False, "placeholder": "false"},
    {"key": "DEFAULT_TASK_BUDGET_USD", "group": "platform", "label": "Ngân Sách / Task (USD)", "secret": False, "placeholder": "5.00"},
    {"key": "DEFAULT_PROJECT_BUDGET_USD", "group": "platform", "label": "Ngân Sách / Dự Án (USD)", "secret": False, "placeholder": "20.00"},
]
ALLOWED_KEYS = {f["key"]: f for f in ENV_FIELDS}


def _resolve_env_path() -> Path:
    override = os.environ.get("ENV_FILE_PATH")
    if override:
        return Path(override)
    repo_root = Path(__file__).resolve().parents[5]
    if (repo_root / "infrastructure").is_dir():
        return repo_root / ".env"
    return Path.cwd() / ".env"


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def _require_local_config_request(request: Request) -> None:
    host = request.client.host if request.client else None
    if not is_loopback_host(host):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Environment configuration is available only from the local machine.",
        )


def _write_env_file(path: Path, updates: dict[str, str]) -> None:
    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    seen: set[str] = set()
    out_lines: list[str] = []

    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in updates:
                out_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        out_lines.append(raw_line)

    for k, v in updates.items():
        if k not in seen:
            out_lines.append(f"{k}={v}")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _mask(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 6:
        return "••••"
    return f"••••{val[-4:]}"


class EnvUpdateIn(BaseModel):
    values: dict[str, str]


@public_setup_router.get("/setup/status")
async def get_setup_status(request: Request) -> dict:
    env_path = _resolve_env_path()
    settings = get_settings()
    using_default = settings.internal_api_token == "change_me_internal_api_token"
    has_llm = any(
        [
            settings.groq_api_key,
            settings.gemini_api_key,
            settings.openai_api_key,
            settings.anthropic_api_key,
            settings.ninerouter_api_key,
        ]
    )
    return {
        "env_exists": env_path.is_file(),
        "env_path": str(env_path),
        "using_default_token": using_default,
        "default_token": None,
        "auth_required": not is_local_lite_browser_request(request),
        "lite_mode": settings.database_url.startswith("sqlite"),
        "has_llm_key": has_llm,
        "has_telegram": bool(settings.telegram_bot_token and settings.telegram_allowed_user_ids),
    }


@router.get("/env")
async def get_env_config(request: Request) -> dict:
    _require_local_config_request(request)
    env_path = _resolve_env_path()
    file_vals = _parse_env_file(env_path)
    items = []
    for meta in ENV_FIELDS:
        k = meta["key"]
        raw = file_vals.get(k, os.environ.get(k, ""))
        items.append(
            {
                **meta,
                "is_set": bool(raw),
                "value": _mask(raw) if meta["secret"] else raw,
            }
        )
    return {"env_exists": env_path.is_file(), "env_path": str(env_path), "fields": items}


@router.put("/env")
async def update_env_config(payload: EnvUpdateIn, request: Request) -> dict:
    _require_local_config_request(request)
    env_path = _resolve_env_path()
    current = _parse_env_file(env_path)
    updates: dict[str, str] = {}

    for k, val in payload.values.items():
        if k not in ALLOWED_KEYS:
            continue
        meta = ALLOWED_KEYS[k]
        cleaned = val.strip()
        if meta["secret"] and (not cleaned or cleaned.startswith("••••")):
            if k in current:
                updates[k] = current[k]
            continue
        updates[k] = cleaned
        os.environ[k] = cleaned

    _write_env_file(env_path, updates)
    get_settings.cache_clear()
    return {"saved": True, "env_path": str(env_path), "updated_keys": list(updates.keys())}
