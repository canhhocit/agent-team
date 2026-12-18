from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_cleanup_root() -> Path:
    config_path = Path(__file__).resolve()
    for parent in config_path.parents:
        if (
            (parent / "applications" / "platform-core").is_dir()
            and (parent / "logs").is_dir()
            and (parent / "artifacts").is_dir()
        ):
            return parent
    return Path.cwd()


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
    max_concurrent_llm_requests: int = Field(default=1, ge=1, le=10)
    max_concurrent_tasks: int = Field(default=2, ge=1, le=4)
    max_tokens_per_task: int = Field(default=0, ge=0)
    qa_model: str = "test-gpt-20b"

    local_event_queue_maxsize: int = Field(default=100, ge=1, le=10000)
    cleanup_enabled: bool = True
    cleanup_root: Path = Field(default_factory=_default_cleanup_root)
    cleanup_max_age_days: int = Field(default=7, ge=1)
    cleanup_max_size_mb: int = Field(default=100, ge=1)
    cleanup_interval_hours: int = Field(default=24, ge=1)

    sandbox_mode: Literal["local", "docker"] = "local"
    local_qa_timeout_sec: int = Field(default=45, ge=1, le=60)
    docker_proxy_url: str = ""
    sandbox_enabled: bool = False
    sandbox_image: str = Field(default="aiteam-python311-test:local", min_length=1)
    sandbox_host_workspace_root: str = ""
    max_concurrent_sandboxes: int = Field(default=1, ge=1, le=4)
    sandbox_timeout_sec: int = Field(default=300, ge=1, le=1800)
    sandbox_memory_mb: int = Field(default=768, ge=128, le=4096)
    sandbox_cpu_count: float = Field(default=1.0, gt=0, le=4.0)
    browser_qa_base_url: str = ""
    browser_qa_browser_channel: Literal["chrome", "msedge"] = "chrome"
    browser_qa_timeout_sec: int = Field(default=45, ge=1, le=120)
    browser_qa_start_cmd: str = ""
    browser_qa_startup_timeout_sec: int = Field(default=15, ge=1, le=60)

    workspace_root: Path = Path("/app/workspace")

    default_autonomy_mode: str = "A"
    budget_enforcement_enabled: bool = False
    default_task_budget_usd: float = 5.0
    default_project_budget_usd: float = 20.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
