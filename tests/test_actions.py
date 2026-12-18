"""POST endpoints: downloads, jobs, videos, subscriptions and import; health and startup."""

import ast
import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app import __version__, actions, downloader, poller
from app.actions import extract_youtube_video_id

# Imported here because the autouse fixture replaces `actions.fetch_youtube_oembed`
from app.actions import fetch_youtube_oembed as real_fetch_youtube_oembed
from app.config import config
from app.db import MIGRATIONS_DIR, connect
from app.main import app
from tests.helpers import (
    CHANNEL_ID,
    add_channel,
    add_job,
    add_video,
    parse_html,
    scalar,
    video_status,
)

ROOT = Path(__file__).resolve().parent.parent


def channel_row(channel_id: str) -> Any:
    with connect() as conn:
        return conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()


async def max_loop_gap(action: Callable[[], Awaitable[Any]]) -> float:
    """Longest pause of the event loop (seconds) while `action` runs."""
    loop = asyncio.get_running_loop()
    max_gap = 0.0
    stop = asyncio.Event()

    async def ticker() -> None:
        nonlocal max_gap
        last = loop.time()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            current = loop.time()
            max_gap = max(max_gap, current - last)
            last = current

    tick_task = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    await action()
    stop.set()
    await tick_task
    return max_gap


# --- Health and startup ---------------------------------------------------------------


def test_version() -> None:
    assert __version__ == "0.1.0"


def test_health_endpoint(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_lifespan_runs_migrations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "database_path", tmp_path / "fresh.db")

    with TestClient(app):
        with connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]

    assert version == len(list(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")))


def test_endpoints_use_their_database_dependency() -> None:
    """No endpoint opens a transaction (`conn=Depends(get_conn)`) it never uses."""
    unused = []
    for module in ("actions.py", "views.py"):
        tree = ast.parse((ROOT / "app" / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
                continue
            if "conn" not in [arg.arg for arg in node.args.args + node.args.kwonlyargs]:
                continue
            used = any(
                isinstance(n, ast.Name) and n.id == "conn"
                for statement in node.body
                for n in ast.walk(statement)
            )
            if not used:
                unused.append(f"{module}:{node.name}")
    assert not unused, unused


# --- Downloads and jobs ---------------------------------------------------------------


def test_quick_download_enqueues_job_with_library_and_options(client: TestClient) -> None:
    response = client.post(
        "/api/downloads",
        data={
            "url": "https://www.youtube.com/watch?v=new_vid_123",
            "target_library": "kids",
            "max_height": "1080",
            "sponsorblock": "1",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/?lib=kids&msg=download_queued"
    payload = json.loads(scalar("SELECT payload FROM jobs WHERE type = 'download_video'"))
    assert payload["url"] == "https://www.youtube.com/watch?v=new_vid_123"
    assert payload["video_id"] == "new_vid_123"
    assert payload["library"] == "kids"
    assert payload["max_height"] == 1080
    assert payload["sponsorblock_remove"] == ["sponsor", "intro"]


def test_extract_youtube_video_id_patterns() -> None:
    video_id = "dQw4w9WgXcQ"
    for url in (
        f"https://www.youtube.com/watch?v={video_id}",
        f"https://youtu.be/{video_id}?t=10",
        f"https://www.youtube.com/shorts/{video_id}",
        f"https://www.youtube.com/embed/{video_id}",
        f"https://www.youtube.com/live/{video_id}",
        video_id,
    ):
        assert extract_youtube_video_id(url) == video_id, url
    assert extract_youtube_video_id("https://www.youtube.com/playlist?list=PL1234567890") is None
    assert extract_youtube_video_id("https://vimeo.com/12345") is None


def test_fetch_youtube_oembed_maps_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "title": "Mock Video Title",
                "author_name": "Mock Author",
                "thumbnail_url": "https://i.ytimg.com/vi/mock/hqdefault.jpg",
                "html": "<iframe></iframe>",
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        actions.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    result = asyncio.run(real_fetch_youtube_oembed("https://www.youtube.com/watch?v=mock1234567"))

    assert result == {
        "title": "Mock Video Title",
        "channel_name": "Mock Author",
        "thumbnail": "https://i.ytimg.com/vi/mock/hqdefault.jpg",
    }


def test_retry_sets_failed_job_pending(client: TestClient) -> None:
    add_job("job_retry", status="failed", error_message="boom")

    response = client.post("/api/jobs/job_retry/retry", follow_redirects=False)

    assert response.status_code == 303
    assert scalar("SELECT status FROM jobs WHERE id = 'job_retry'") == "pending"


def test_cancel_pending_job(client: TestClient) -> None:
    add_job("job_cancel")

    response = client.post("/api/jobs/job_cancel/cancel", follow_redirects=False)

    assert response.status_code == 303
    assert scalar("SELECT status FROM jobs WHERE id = 'job_cancel'") == "cancelled"


def test_remove_failed_job_drops_it_and_the_video_retry(client: TestClient) -> None:
    add_channel()
    add_video("vidRemove01", status="failed", next_attempt_at="2026-01-02T00:00:00Z")
    add_job("job_remove", {"video_id": "vidRemove01"}, status="failed", error_message="boom")

    response = client.post("/api/jobs/job_remove/remove", follow_redirects=False)

    assert response.status_code == 303
    assert "msg=job_removed" in response.headers["location"]
    assert scalar("SELECT COUNT(*) FROM jobs WHERE id = 'job_remove'") == 0
    assert scalar("SELECT next_attempt_at FROM videos WHERE id = 'vidRemove01'") is None


@pytest.mark.parametrize("status", ["pending", "running"])
def test_remove_open_job_is_refused(client: TestClient, status: str) -> None:
    add_job("job_open", status=status)

    response = client.post(
        "/api/jobs/job_open/remove", headers={"HX-Request": "true"}, follow_redirects=False
    )

    assert response.status_code == 409
    assert scalar("SELECT status FROM jobs WHERE id = 'job_open'") == status


def test_quick_download_strips_radio_mix_to_single_video(client: TestClient) -> None:
    response = client.post(
        "/api/downloads",
        data={
            "url": "https://m.youtube.com/watch?v=gIZHLHPZWHQ&list=RDgIZHLHPZWHQ&start_radio=1",
            "target_library": "tech",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/?lib=tech&msg=download_queued_single_from_mix"
    payload = json.loads(scalar("SELECT payload FROM jobs WHERE type = 'download_video'"))
    assert payload["url"] == "https://m.youtube.com/watch?v=gIZHLHPZWHQ"
    assert payload["video_id"] == "gIZHLHPZWHQ"


def test_quick_download_rejects_pure_radio_mix_playlist(client: TestClient) -> None:
    response = client.post(
        "/api/downloads",
        data={
            "url": "https://www.youtube.com/playlist?list=RDgIZHLHPZWHQ",
            "target_library": "tech",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/?lib=tech&msg=radio_mix_rejected"
    assert scalar("SELECT COUNT(*) FROM jobs WHERE type = 'download_video'") == 0


def test_confirm_large_playlist_job(client: TestClient) -> None:
    add_job(
        "job_confirm",
        {"url": "https://www.youtube.com/playlist?list=PLbig", "needs_confirmation": True},
        status="pending",
        next_attempt_at="9999-12-31T23:59:59Z",
    )

    response = client.post("/api/jobs/job_confirm/confirm", follow_redirects=False)

    assert response.status_code == 303
    assert "msg=job_confirmed" in response.headers["location"]
    payload = json.loads(scalar("SELECT payload FROM jobs WHERE id = 'job_confirm'"))
    assert payload["confirmed"] is True
    assert "needs_confirmation" not in payload
    assert scalar("SELECT next_attempt_at FROM jobs WHERE id = 'job_confirm'") is None


def test_confirm_non_waiting_job_returns_409(client: TestClient) -> None:
    add_job("job_plain", status="pending")

    response = client.post(
        "/api/jobs/job_plain/confirm", headers={"HX-Request": "true"}, follow_redirects=False
    )

    assert response.status_code == 409


# --- Videos ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["pin", "delete"])
@pytest.mark.parametrize("lib", [None, "kids"])
def test_video_action_redirects_back_to_channel(
    client: TestClient, action: str, lib: str | None
) -> None:
    add_channel(library=lib or "default")
    add_video("vidAction01")
    data = {"video_id": "vidAction01"}
    if action == "pin":
        data["is_pinned"] = "1"
    if lib:
        data["lib"] = lib

    response = client.post(f"/api/videos/{action}", data=data, follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/browser?")
    assert f"channel_id={CHANNEL_ID}" in location
    assert ("lib=kids" in location) == bool(lib)


def test_delete_from_download_page_returns_there(client: TestClient) -> None:
    add_channel()
    add_video("vidDelHome1")

    response = client.post(
        "/api/videos/delete",
        data={"video_id": "vidDelHome1", "return_to": "/"},
        follow_redirects=False,
    )

    assert response.headers["location"].startswith("/?")
    assert video_status("vidDelHome1") == "deleted"


def test_delete_ignores_foreign_return_to(client: TestClient) -> None:
    add_channel()
    add_video("vidDelEvil1")

    response = client.post(
        "/api/videos/delete",
        data={"video_id": "vidDelEvil1", "return_to": "//evil.invalid"},
        follow_redirects=False,
    )

    assert response.headers["location"].startswith("/browser?")


def test_bulk_pin_and_bulk_delete(client: TestClient) -> None:
    add_channel()
    add_video("vb1")
    add_video("vb2")

    pinned = client.post(
        "/api/videos/bulk-pin", json={"video_ids": ["vb1", "vb2"], "is_pinned": True}
    )
    assert pinned.status_code == 200
    assert pinned.json() == {"updated": 2}
    assert scalar("SELECT COUNT(*) FROM videos WHERE is_pinned = 1") == 2

    deleted = client.post("/api/videos/bulk-delete", json={"video_ids": ["vb1", "vb2"]})
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": 2}
    assert scalar("SELECT COUNT(*) FROM videos WHERE status = 'completed'") == 0


def test_delete_channel_videos_keeps_pinned_and_the_channel(client: TestClient) -> None:
    add_channel()
    add_video("vidChanA001")
    add_video("vidChanB001")
    add_video("vidChanPin1", is_pinned=1)

    response = client.post(
        "/api/channels/delete-videos", data={"channel_id": CHANNEL_ID}, follow_redirects=False
    )

    assert "n=2" in response.headers["location"]
    assert video_status("vidChanA001") == "deleted"
    assert video_status("vidChanB001") == "deleted"
    assert video_status("vidChanPin1") == "completed"
    assert channel_row(CHANNEL_ID) is not None


# --- Subscriptions --------------------------------------------------------------------


def test_subscribe_list_and_delete(client: TestClient) -> None:
    added = client.post(
        "/api/subscriptions",
        data={
            "channel_input": "UCnewsub",
            "name": "New Sub Channel",
            "library": "dokus",
            "retention_count": "5",
            "retention_days": "14",
        },
        follow_redirects=False,
    )
    assert added.status_code == 303

    page = client.get("/subscriptions")
    assert page.status_code == 200
    assert "New Sub Channel" in page.text
    assert "dokus" in page.text
    assert "5 videos" in page.text
    assert "14 days" in page.text

    deleted = client.post(
        "/api/subscriptions/delete", data={"channel_id": "UCnewsub"}, follow_redirects=False
    )
    assert deleted.status_code == 303
    assert channel_row("UCnewsub") is None


@pytest.mark.parametrize("value", ["0", "", " "])
def test_subscribe_stores_zero_or_empty_retention_as_null(client: TestClient, value: str) -> None:
    response = client.post(
        "/api/subscriptions",
        data={
            "channel_input": "UCnull0001",
            "name": "Null Channel",
            "retention_count": value,
            "retention_days": value,
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    row = channel_row("UCnull0001")
    assert row["retention_count"] is None
    assert row["retention_days"] is None


def test_resubscribe_keeps_videos(client: TestClient) -> None:
    form = {"channel_input": "UCresub0001", "name": "Resub Channel", "library": "default"}
    assert client.post("/api/subscriptions", data=form, follow_redirects=False).status_code == 303
    add_video("vidPinned1", channel_id="UCresub0001", is_pinned=1)

    assert client.post("/api/subscriptions", data=form, follow_redirects=False).status_code == 303

    assert scalar("SELECT is_pinned FROM videos WHERE id = 'vidPinned1'") == 1


def test_subscribe_unresolvable_channel_shows_error_and_inserts_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(channel_input: str) -> tuple[str, str]:
        raise ValueError("synthetic resolution failure")

    monkeypatch.setattr(actions, "resolve_channel", fail)

    response = client.post(
        "/api/subscriptions", data={"channel_input": "@doesnotexist", "library": "default"}
    )

    assert response.status_code == 200
    assert "Channel not found" in " ".join(parse_html(response.text).notices)
    assert scalar("SELECT COUNT(*) FROM channels") == 0


def test_subscribe_ignores_foreign_return_to(client: TestClient) -> None:
    response = client.post(
        "/api/subscriptions",
        data={
            "channel_input": "UCsynthRedirect0000000x",
            "name": "Synth Redirect",
            "initial_download": "0",
            "return_to": "//evil.invalid",
        },
        follow_redirects=False,
    )

    assert response.headers["location"].startswith("/subscriptions")


def test_update_subscription(client: TestClient) -> None:
    add_channel(retention_count=3, retention_days=7)

    response = client.post(
        "/api/subscriptions/update",
        data={
            "channel_id": CHANNEL_ID,
            "library": "kids",
            "retention_count": "5",
            "retention_days": "0",
            "auto_download": "0",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    row = channel_row(CHANNEL_ID)
    assert row["library"] == "kids"
    assert row["retention_count"] == 5
    assert row["retention_days"] is None
    assert row["auto_download"] == 0


def test_unsubscribe_keeps_channel_and_videos_in_the_library(client: TestClient) -> None:
    add_channel("UCkeep", "Keeper Channel")
    add_video("vid_keep_1", channel_id="UCkeep")

    response = client.post(
        "/api/subscriptions/delete",
        data={"channel_id": "UCkeep", "mode": "unsubscribe"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert channel_row("UCkeep")["auto_download"] == 0
    assert video_status("vid_keep_1") == "completed"
    assert "Keeper Channel" not in client.get("/subscriptions").text
    assert "Keeper Channel" in client.get("/browser").text


def test_delete_all_removes_channel_videos_and_files(client: TestClient) -> None:
    channel_dir = config.media_dir / "default" / "Purge Channel"
    channel_dir.mkdir(parents=True)
    (channel_dir / "video.mp4").write_bytes(b"data")
    add_channel("UCpurge", "Purge", folder_name="Purge Channel")
    add_video("vid_purge_1", channel_id="UCpurge")

    response = client.post(
        "/api/subscriptions/delete",
        data={"channel_id": "UCpurge", "mode": "delete_all", "delete_files": "1"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert channel_row("UCpurge") is None
    assert video_status("vid_purge_1") is None
    assert not channel_dir.exists()
    assert config.media_dir.is_dir()


def test_sync_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    add_channel()

    def slow_feed(url: str) -> str:
        time.sleep(0.3)  # simulate a slow YouTube RSS response
        return "<feed xmlns='http://www.w3.org/2005/Atom'/>"

    monkeypatch.setattr(poller, "fetch_feed", slow_feed)

    gap = asyncio.run(
        max_loop_gap(lambda: actions.sync_single_subscription(channel_id=CHANNEL_ID, lib=None))
    )

    assert gap < 0.15, f"event loop was blocked for {gap:.2f}s"


# --- Import ---------------------------------------------------------------------------


def test_import_subscriptions_from_uploaded_opml(client: TestClient) -> None:
    opml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <opml version="1.0">
      <body>
        <outline text="Uploaded Channel" title="Uploaded Channel"
                 xmlUrl="https://www.youtube.com/feeds/videos.xml?channel_id=UCimported_upload"
                 htmlUrl="https://www.youtube.com/channel/UCimported_upload"/>
      </body>
    </opml>"""

    response = client.post(
        "/api/subscriptions/import",
        files={"subscriptions_file": ("subs.opml", opml, "application/xml")},
        data={"library": "kids"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/subscriptions?lib=kids&msg=imported&n=1"
    row = channel_row("UCimported_upload")
    assert row["name"] == "Uploaded Channel"
    assert row["library"] == "kids"
    assert row["auto_download"] == 1


def test_import_without_input_redirects_to_settings(client: TestClient) -> None:
    response = client.post(
        "/api/subscriptions/import", data={"library": "default"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/settings?lib=default&msg=import_missing"


def test_import_without_channels_shows_zero_notice(client: TestClient) -> None:
    response = client.post(
        "/api/subscriptions/import",
        data={"library": "default"},
        files={"subscriptions_file": ("empty.opml", b"<opml><body></body></opml>", "text/xml")},
    )

    assert response.status_code == 200
    notices = parse_html(response.text).notices
    assert any("0 channel(s) imported" in notice for notice in notices), notices


def test_tubearchivist_import_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow_get(self: httpx.Client, url: str, *args: Any, **kwargs: Any) -> httpx.Response:
        time.sleep(0.3)  # simulate a slow TubeArchivist instance
        return httpx.Response(
            200, json={"data": [], "paginate": {}}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx.Client, "get", slow_get)

    async def do_import() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.post(
                "/api/subscriptions/import",
                data={"ta_url": "http://ta.invalid", "ta_token": "synthetic", "library": "default"},
            )
        assert response.headers["location"].startswith("/subscriptions?")

    gap = asyncio.run(max_loop_gap(do_import))

    assert gap < 0.15, f"event loop was blocked for {gap:.2f}s"


HANDLE_CHANNEL_ID = "UCsynthD000000000000001"
HANDLE_CHANNEL_NAME = "Synth D Channel"


@pytest.mark.parametrize("channel_input", ["@synthhandle", "https://www.youtube.com/@synthhandle"])
def test_subscribe_by_handle_resolves_channel_without_name(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, channel_input: str
) -> None:
    lookups: list[str] = []

    def extract_channel_info(url: str) -> dict[str, str]:
        lookups.append(url)
        return {"channel_id": HANDLE_CHANNEL_ID, "channel": HANDLE_CHANNEL_NAME}

    monkeypatch.setattr(downloader, "extract_channel_info", extract_channel_info)

    resp = client.post(
        "/api/subscriptions",
        data={"channel_input": channel_input, "library": "default"},
        follow_redirects=False,
    )

    assert resp.status_code == 303, resp.text
    assert lookups == ["https://www.youtube.com/@synthhandle"]
    with connect() as conn:
        rows = conn.execute("SELECT id, name, feed_url, auto_download FROM channels").fetchall()
    assert [tuple(row) for row in rows] == [
        (
            HANDLE_CHANNEL_ID,
            HANDLE_CHANNEL_NAME,
            f"https://www.youtube.com/feeds/videos.xml?channel_id={HANDLE_CHANNEL_ID}",
            1,
        )
    ]


def test_subscribe_with_limit_zero_marks_feed_as_skipped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The initial sync sees the channel added by the same request."""
    feed = """<feed xmlns="http://www.w3.org/2005/Atom"
        xmlns:yt="http://www.youtube.com/xml/schemas/2015"><entry>
        <yt:videoId>aaaaaaaaaaa</yt:videoId><title>Old video</title>
        <published>2026-01-01T00:00:00+00:00</published></entry></feed>"""
    monkeypatch.setattr(poller, "fetch_feed", lambda url: feed)

    client.post(
        "/api/subscriptions",
        data={"channel_input": "UCsynthskip", "name": "Skip", "initial_download": "0"},
        follow_redirects=False,
    )

    with connect() as conn:
        rows = conn.execute("SELECT id, status FROM videos").fetchall()
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert [tuple(row) for row in rows] == [("aaaaaaaaaaa", "skipped")]
