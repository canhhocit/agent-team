from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "AI-Team Platform Core"
    app_env: str = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://aiteam:change_me_postgres_password@postgres:5432/aiteam"
    redis_url: str = "redis://:change_me_redis_password@redis:6379/0"

    minio_endpoint: str = "http://minio:9000"
    minio_access_key: str = "aiteam_minio"
    minio_secret_key: str = "change_me_minio_password"
    minio_bucket_artifacts: str = "aiteam-artifacts"
    minio_bucket_backups: str = "aiteam-backups"

    internal_api_token: str = "change_me_internal_api_token"
    fernet_secret_key: str = ""

    litellm_url: str = "http://litellm:4000"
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

    docker_proxy_url: str = "http://docker-proxy:2375"
    max_concurrent_sandboxes: int = 2
    sandbox_timeout_sec: int = 300
    host_workspace_root: str = "/app/workspace"

    workspace_root: Path = Path("/app/workspace")

    default_autonomy_mode: str = "A"
    budget_enforcement_enabled: bool = False
    default_task_budget_usd: float = 5.0
    default_project_budget_usd: float = 20.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
