"""Application settings and RSS feed source configuration."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, HttpUrl, TypeAdapter, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class FeedSource(BaseModel):
    """Configuration for a single RSS/Atom feed source."""

    name: str = Field(min_length=1, max_length=120)
    url: HttpUrl
    category: str = Field(min_length=1, max_length=60)
    enabled: bool = True

    @field_validator("name", "category")
    @classmethod
    def _normalize_text(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Value cannot be blank.")
        return cleaned

    @field_validator("category")
    @classmethod
    def _lowercase_category(cls, value: str) -> str:
        return value.lower()


class Settings(BaseSettings):
    """Runtime application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "News Aggregator"
    app_env: str = "development"
    log_level: str = "INFO"

    feeds_config_path: Path = Path("config/feeds.json")
    fetch_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    fetch_max_concurrency: int = Field(default=5, ge=1, le=20)
    summary_max_length: int = Field(default=280, ge=50, le=1000)


_FEED_LIST_ADAPTER = TypeAdapter(list[FeedSource])


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()


def load_feed_sources(
    config_path: Path,
    *,
    include_disabled: bool = False,
) -> list[FeedSource]:
    """Load and validate configured feed sources from a JSON file."""
    if not config_path.exists():
        raise FileNotFoundError(f"Feed configuration file not found: {config_path}")

    raw_data = json.loads(config_path.read_text(encoding="utf-8"))
    sources = _FEED_LIST_ADAPTER.validate_python(raw_data)
    if include_disabled:
        return sources
    return [source for source in sources if source.enabled]
