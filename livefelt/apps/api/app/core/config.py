"""Application configuration loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _repo_root() -> Path:
    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / "packages" / "shared-types" / "cards.json").is_file():
            return parent
    return Path.cwd()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_repo_root() / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "LiveFelt Blackjack API"
    api_prefix: str = "/api/v1"
    database_url: str = "sqlite:///./livefelt.db"
    wallet_service_url: str | None = None
    wallet_service_key: str | None = None
    hazard_identity_url: str | None = None
    redis_url: str | None = None
    enable_simulator: bool = True
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    public_base_url: str = "http://localhost:3000"
    session_secret: str = "dev-only-insecure-secret-change-in-production"
    session_cookie_name: str = "livefelt_session"
    cookie_secure: bool = False
    session_ttl_hours: int = Field(default=168, ge=1, le=24 * 365)
    default_faucet_chips: int = Field(default=10_000, ge=100)
    model_path: str = "./services/vision/models/cards-yolo26n.onnx"
    debug_save_raw_frames: bool = False
    camera_pairing_ttl_minutes: int = Field(default=10, ge=1, le=60)
    camera_session_ttl_hours: int = Field(default=12, ge=1, le=72)
    camera_claim_rate_limit_per_min: int = Field(default=20, ge=1, le=1000)
    camera_max_frame_bytes: int = Field(default=2_000_000, ge=10_000, le=10_000_000)
    camera_preview_relay_interval_ms: int = Field(default=250, ge=50, le=5000)

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def resolved_model_path(self) -> Path:
        candidate = Path(self.model_path)
        if candidate.is_absolute():
            return candidate
        return (_repo_root() / candidate).resolve()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
