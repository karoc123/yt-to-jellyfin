"""Shared fixtures: every test gets its own database, media folder and cookie path."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import actions, db, poller
from app.config import Config, config
from app.main import app


@pytest.fixture(autouse=True)
def isolated_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point `config` at tmp_path (environment defaults otherwise) and block the network."""
    for name, value in vars(Config()).items():
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "database_path", tmp_path / "app.db")
    monkeypatch.setattr(config, "media_dir", tmp_path / "media")
    monkeypatch.setattr(config, "cookies_path", tmp_path / "cookies.txt")
    monkeypatch.setattr(config, "libraries", [])
    db.run_migrations()

    async def no_oembed(url: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(poller, "fetch_feed", lambda url: None)
    monkeypatch.setattr(actions, "fetch_youtube_oembed", no_oembed)


@pytest.fixture
def client() -> TestClient:
    """HTTP client; the lifespan (worker and scheduler loops) is not started."""
    return TestClient(app)
