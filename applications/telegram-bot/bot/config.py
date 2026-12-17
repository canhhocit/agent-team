from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    telegram_bot_token: str = ""
    telegram_allowed_user_ids: str = ""

    platform_core_url: str = "http://platform-core:8000"
    internal_api_token: str = "change_me_internal_api_token"
    redis_url: str = "redis://:change_me_redis_password@redis:6379/0"

    max_upload_bytes: int = 20 * 1024 * 1024
    max_zip_uncompressed_bytes: int = 100 * 1024 * 1024
    log_level: str = "INFO"

    @property
    def allowed_user_id_set(self) -> set[int]:
        ids: set[int] = set()
        for raw in self.telegram_allowed_user_ids.split(","):
            raw = raw.strip()
            if raw.isdigit():
                ids.add(int(raw))
        return ids


@lru_cache
def get_settings() -> Settings:
    return Settings()
