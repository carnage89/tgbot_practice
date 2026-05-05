from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    google_client_id: str
    google_client_secret: str
    google_redirect_uri: str
    token_encryption_key: str
    database_path: str
    poll_interval_minutes: int
    default_timezone: str


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Environment variable {name} is required.")
    return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv()
    poll_minutes = int(os.getenv("POLL_INTERVAL_MINUTES", "5"))
    if poll_minutes < 1:
        raise ValueError("POLL_INTERVAL_MINUTES must be >= 1.")

    return Settings(
        telegram_bot_token=_require_env("TELEGRAM_BOT_TOKEN"),
        google_client_id=_require_env("GOOGLE_CLIENT_ID"),
        google_client_secret=_require_env("GOOGLE_CLIENT_SECRET"),
        google_redirect_uri=_require_env("GOOGLE_REDIRECT_URI"),
        token_encryption_key=_require_env("TOKEN_ENCRYPTION_KEY"),
        database_path=os.getenv("DATABASE_PATH", "bot.db"),
        poll_interval_minutes=poll_minutes,
        default_timezone=os.getenv("DEFAULT_TIMEZONE", "Europe/Moscow"),
    )

