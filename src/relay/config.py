from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Relay"
    app_env: Literal["development", "staging", "production", "test"] = "development"
    log_level: str = "INFO"

    database_url: str = "sqlite:///./relay_dev.db"

    jwt_secret_key: str = Field(
        default="dev-only-insecure-secret-change-me-in-production",
        min_length=16,
    )
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 720
    session_encryption_key: str = ""

    bootstrap_admin_email: str = "admin@relay.local"
    bootstrap_admin_password: str = "relay-admin-change-me"
    bootstrap_admin_name: str = "Relay Admin"
    allow_public_signup: bool = True

    whatsapp_session_dsn: str = "./session.sqlite3"
    worker_poll_interval_seconds: float = 2.0
    worker_lock_file: str = ".relay_worker.lock"
    worker_advisory_lock_id: int = 748291034

    default_issue_tag: str = "#issue"
    default_grouping_window_minutes: int = 30
    default_daily_sync_time: str = "11:00"
    default_timezone: str = "Asia/Karachi"
    sync_overlap_minutes: int = 15

    cors_origins: str = "http://localhost:5173,http://localhost:3000,http://localhost:8080"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
