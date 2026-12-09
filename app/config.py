"""Application configuration loaded from environment variables."""
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All app config in one place. Loads from .env or environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Alpaca
    alpaca_api_key: str = Field(default="")
    alpaca_api_secret: str = Field(default="")
    alpaca_base_url: str = Field(default="https://paper-api.alpaca.markets")

    # Account / risk
    account_equity: float = Field(default=25_000.00)
    risk_per_trade_pct: float = Field(default=1.0, ge=0.1, le=2.0)
    max_daily_loss_pct: float = Field(default=2.0, ge=0.5, le=5.0)
    max_open_positions: int = Field(default=3, ge=1, le=10)

    # Database
    database_url: str = Field(default="sqlite+aiosqlite:///./data/barelyswingtrade.db")

    # Notification channels (all optional; LoggingNotifier always works)
    discord_webhook_briefings: str = Field(default="")
    discord_webhook_errors: str = Field(default="")
    ntfy_topic_url: str = Field(default="")

    @property
    def project_root(self) -> Path:
        return Path(__file__).resolve().parent.parent

    @property
    def data_dir(self) -> Path:
        d = self.project_root / "data"
        d.mkdir(exist_ok=True)
        return d


@lru_cache
def get_settings() -> Settings:
    return Settings()
