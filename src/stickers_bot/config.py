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
    db_path: Path
    max_parallel_jobs: int
    port: int | None  # set by hosts like Render that expect a web service to answer on it


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN is not set. Put it in .env or the environment.")
    db_path = Path(os.getenv("DB_PATH", "data/stickers.db"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return Config(
        bot_token=token,
        db_path=db_path,
        # zero would leave the conversion semaphore with no slots and hang every request
        max_parallel_jobs=max(1, int(os.getenv("MAX_PARALLEL_JOBS", "2"))),
        port=int(os.environ["PORT"]) if os.getenv("PORT") else None,
    )
