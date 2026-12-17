from functools import lru_cache
from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "AI-Team Platform Core"
    app_env: str = "development"
    log_level: str = "INFO"

    database_url: str = "sqlite+aiosqlite:///./data/aiteam.db"
    redis_url: str = ""

    minio_endpoint: str = ""
    minio_access_key: str = "aiteam_minio"
    minio_secret_key: str = "change_me_minio_password"
    minio_bucket_artifacts: str = "aiteam-artifacts"
    minio_bucket_backups: str = "aiteam-backups"

    internal_api_token: str = "change_me_internal_api_token"
    fernet_secret_key: str = ""

    litellm_url: str = ""
    litellm_master_key: str = "sk-aiteam-master-change-me"
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    groq_api_key: str = ""
    ninerouter_api_base: str = ""
    ninerouter_api_key: str = ""
    telegram_bot_token: str = ""
    telegram_allowed_user_ids: str = ""
    max_concurrent_llm_requests: int = 5

    docker_proxy_url: str = ""
    sandbox_enabled: bool = False
    sandbox_image: str = Field(default="aiteam-python311-test:local", min_length=1)
    sandbox_host_workspace_root: str = ""
    max_concurrent_sandboxes: int = Field(default=1, ge=1, le=4)
    sandbox_timeout_sec: int = Field(default=300, ge=1, le=1800)
    sandbox_memory_mb: int = Field(default=768, ge=128, le=4096)
    sandbox_cpu_count: float = Field(default=1.0, gt=0, le=4.0)

    workspace_root: Path = Path("/app/workspace")

    default_autonomy_mode: str = "A"
    budget_enforcement_enabled: bool = False
    default_task_budget_usd: float = 5.0
    default_project_budget_usd: float = 20.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
