"""Configuration from environment variables (names as documented in the README).

Fields are read when `Config()` is instantiated; code reads the module-level `config` at
call time. Most values are only fallbacks for what the Settings page stores in SQLite
(see `app.settings`).
"""

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, "").strip() or default


def _env_int(name: str, default: int | None = None) -> int | None:
    value = _env(name)
    return int(value) if value is not None else default


def _env_libraries() -> list[str]:
    names = [lib.strip() for lib in (_env("LIBRARIES") or "").split(",")]
    return list(dict.fromkeys(name for name in names if name))


@dataclass
class Config:
    media_dir: Path = field(default_factory=lambda: Path(_env("MEDIA_PATH", "/media")))
    database_path: Path = field(default_factory=lambda: Path(_env("DATABASE_PATH", "/data/app.db")))
    cookies_path: Path = field(
        default_factory=lambda: Path(_env("COOKIES_PATH", "/data/cookies.txt"))
    )
    # Set: overrides the libraries managed in the UI. Empty: libraries come from SQLite.
    libraries: list[str] = field(default_factory=_env_libraries)

    # Fallbacks for the settings of the same name
    default_format: str | None = field(default_factory=lambda: _env("DEFAULT_FORMAT"))
    default_max_height: int | None = field(default_factory=lambda: _env_int("DEFAULT_MAX_HEIGHT"))
    format_sort: str | None = field(default_factory=lambda: _env("FORMAT_SORT"))
    throttled_rate_bytes: int | None = field(
        default_factory=lambda: _env_int("THROTTLED_RATE_BYTES")
    )
    retention_days: int | None = field(default_factory=lambda: _env_int("RETENTION_DAYS"))
    retention_count: int | None = field(default_factory=lambda: _env_int("RETENTION_COUNT"))
    rss_poll_interval: int = field(default_factory=lambda: _env_int("RSS_POLL_INTERVAL", 900))


config = Config()
