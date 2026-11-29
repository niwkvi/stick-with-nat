"""Settings loaded from the environment or a .env file."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

# search from the working directory: an installed package lives far from the project's .env
load_dotenv(find_dotenv(usecwd=True))


@dataclass(frozen=True)
class Config:
    bot_token: str
    database: Path | str  # a SQLite file, or a postgres:// URL from DATABASE_URL
    max_parallel_jobs: int
    port: int | None  # set by hosts like Render: with webhook_url, the webhook listens on it
    webhook_url: str | None  # public address: with it the bot takes updates by webhook instead of polling
    take_over_webhook: bool  # let polling clear a webhook that is set, e.g. when moving off a host
    admin_chat_id: int | None  # where unexpected errors are reported, if set


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN is not set. Put it in .env or the environment.")
    # Render sets RENDER_EXTERNAL_URL itself, so there the webhook needs no extra setting
    webhook = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
    return Config(
        bot_token=token,
        database=os.getenv("DATABASE_URL", "").strip() or Path(os.getenv("DB_PATH", "data/stickers.db")),
        # zero would leave the conversion semaphore with no slots and hang every request
        max_parallel_jobs=max(1, int(os.getenv("MAX_PARALLEL_JOBS", "2"))),
        port=int(os.environ["PORT"]) if os.getenv("PORT") else None,
        webhook_url=webhook.strip().rstrip("/") or None,
        admin_chat_id=int(os.environ["ADMIN_CHAT_ID"]) if os.getenv("ADMIN_CHAT_ID", "").strip() else None,
        take_over_webhook=os.getenv("TAKE_OVER_WEBHOOK", "").strip().lower() in ("1", "true", "yes"),
    )
