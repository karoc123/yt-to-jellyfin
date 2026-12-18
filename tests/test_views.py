"""HTML pages: download queue, library browser, subscriptions and shared UI rules."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import jobs
from app.config import config
from tests.helpers import CHANNEL_ID, add_channel, add_job, add_video, parse_html

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "app" / "templates"
APP_JS = ROOT / "app" / "static" / "js" / "app.js"
PAGES = ["/", "/browser", "/subscriptions", "/settings"]


# --- Layout and UI rules --------------------------------------------------------------


def test_home_renders_quick_download_and_library_switcher(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "Quick Download" in response.text
    assert "lib-switcher" in response.text
    assert "lib-pill" in response.text


@pytest.mark.parametrize("path", PAGES)
def test_nav_links_carry_active_library(client: TestClient, path: str) -> None:
    response = client.get(f"{path}?lib=kids")
    assert response.status_code == 200
    links = {
        link["href"].split("?")[0]: link["href"] for link in parse_html(response.text).nav_links
    }
    assert set(PAGES) <= set(links)
    for href in links.values():
        assert "lib=kids" in href, href


def test_nav_has_no_queue_label(client: TestClient) -> None:
    links = parse_html(client.get("/").text).nav_links
    texts = [" ".join(link["text"].split()) for link in links]
    assert texts
    assert not any("Queue" in text for text in texts), texts


def test_app_js_does_not_use_local_storage() -> None:
    """The active library lives in the URL only."""
    assert "localStorage" not in APP_JS.read_text(encoding="utf-8")


def test_pages_have_no_emoji(client: TestClient) -> None:
    """Main views use the SVG icon set, not emoji."""
    emoji = re.compile("[\U0001f300-\U0001faff☀-➿⬀-⯿]")
    for path in PAGES:
        response = client.get(path)
        assert response.status_code == 200
        assert not emoji.findall(response.text), path


@pytest.mark.parametrize("path", [f"/browser?channel_id={CHANNEL_ID}", "/subscriptions"])
def test_icon_buttons_have_aria_label(client: TestClient, path: str) -> None:
    add_channel()
    add_video("vidIcon0001")
    response = client.get(path)
    assert response.status_code == 200
    buttons = parse_html(response.text).buttons
    icon_only = [b for b in buttons if not any(c.isalnum() for c in b["text"])]
    assert icon_only, "page should render at least one icon-only button"
    missing = [b["attrs"] for b in icon_only if not b["attrs"].get("aria-label")]
    assert not missing, missing


def test_templates_have_no_inline_styles() -> None:
    """Only the dynamic progress bar width may be an inline style."""
    offenders = {}
    for template in sorted(TEMPLATES.rglob("*.html")):
        count = len(re.findall(r'style="(?!width:)', template.read_text(encoding="utf-8")))
        if count:
            offenders[template.name] = count
    assert not offenders, offenders


def test_import_form_is_on_settings_not_on_subscriptions(client: TestClient) -> None:
    subscriptions = client.get("/subscriptions")
    assert subscriptions.status_code == 200
    assert 'action="/api/subscriptions/import"' not in subscriptions.text

    settings_page = client.get("/settings")
    assert settings_page.status_code == 200
    assert 'action="/api/subscriptions/import"' in settings_page.text
    assert "Import subscriptions" in settings_page.text


# --- Download queue -------------------------------------------------------------------


def test_queue_card_shows_title_thumbnail_and_link(client: TestClient) -> None:
    add_job(
        "job_thumb",
        {
            "title": "Super Cool Video Title",
            "thumbnail": "https://i.ytimg.com/vi/cool1234567/hqdefault.jpg",
            "url": "https://www.youtube.com/watch?v=cool1234567",
            "channel_name": "Cool Channel",
            "library": "default",
        },
        status="running",
        progress=42,
    )

    response = client.get("/partials/queue")

    assert response.status_code == 200
    assert "Super Cool Video Title" in response.text
    assert "https://i.ytimg.com/vi/cool1234567/hqdefault.jpg" in response.text
    assert "Cool Channel" in response.text
    assert "queue-link" in response.text
    assert "https://www.youtube.com/watch?v=cool1234567" in response.text


def test_queue_renders_large_playlist_confirmation_without_polling(client: TestClient) -> None:
    add_job(
        "job_wait_confirm",
        {
            "title": "Huge Playlist",
            "url": "https://www.youtube.com/playlist?list=PLhuge",
            "library": "default",
            "needs_confirmation": True,
            "playlist_count": 75,
        },
        status="pending",
        next_attempt_at="9999-12-31T23:59:59Z",
    )

    response = client.get("/partials/queue")

    assert response.status_code == 200
    assert "Confirm 75 videos" in response.text
    assert "/api/jobs/job_wait_confirm/confirm" in response.text
    assert "/api/jobs/job_wait_confirm/cancel" in response.text
    assert 'hx-trigger="every 3s"' not in response.text


def test_queue_card_without_thumbnail_has_no_media_box(client: TestClient) -> None:
    add_job("job_nothumb", {"title": "Audio Only Track", "url": "https://example.com/audio"})

    response = client.get("/partials/queue")

    assert response.status_code == 200
    assert "Audio Only Track" in response.text
    assert '<div class="card-media">' not in response.text


def test_queue_partial_is_a_fragment(client: TestClient) -> None:
    add_job("job_partial", {"url": "https://www.youtube.com/watch?v=synthPart01"})

    response = client.get("/partials/queue")

    assert response.status_code == 200
    assert "synthPart01" in response.text
    assert not parse_html(response.text).has_html_tag


def test_failed_job_shows_error_message(client: TestClient) -> None:
    add_job(
        "job_failed",
        {"url": "https://www.youtube.com/watch?v=synthFail01"},
        status="failed",
        error_message="Synthetic failure XYZ",
    )

    assert "Synthetic failure XYZ" in client.get("/").text


def test_maintenance_jobs_are_not_listed(client: TestClient) -> None:
    add_job("job_pollchan", job_type="poll_channels")
    add_job("job_retention", job_type="retention")
    add_job("job_download", {"url": "https://www.youtube.com/watch?v=synthDown01"})

    html = client.get("/").text

    assert "synthDown01" in html
    assert "job_pollchan" not in html
    assert "job_retention" not in html


def test_library_filter_applies_before_the_queue_limit(client: TestClient) -> None:
    """An old job of the selected library is shown although 25 newer jobs exist elsewhere."""
    add_job("job_kids", {"url": "https://www.youtube.com/watch?v=synthKids01", "library": "kids"})
    for i in range(25):
        add_job(
            f"job_default_{i:02d}",
            {"url": "https://www.youtube.com/watch?v=synthDef001", "library": "default"},
            created_at=f"2026-02-01T00:00:{i:02d}Z",
        )

    assert "synthKids01" in client.get("/?lib=kids").text


def test_home_does_not_reload_each_job(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The queue is built from one query, not one lookup per job."""
    for i in range(3):
        add_job(f"job_many_{i}", {"url": "https://youtube.invalid/many"})
    lookups: list[str] = []
    original = jobs.get

    def counting(job_id: str) -> jobs.Job | None:
        lookups.append(job_id)
        return original(job_id)

    monkeypatch.setattr(jobs, "get", counting)

    assert client.get("/").status_code == 200
    assert lookups == []


def test_download_page_lists_recent_videos_not_completed_jobs(client: TestClient) -> None:
    add_channel()
    add_video("vidRecent01", title="Synthetic recent video")
    add_job("job_done", {"url": "https://youtu.be/synthDone01"}, status="completed")

    html = client.get("/").text

    assert "Recently downloaded" in html
    assert "Synthetic recent video" in html
    assert "synthDone01" not in html


# --- Library browser ------------------------------------------------------------------


def test_browser_lists_channels_filtered_by_library(client: TestClient) -> None:
    add_channel("UCkids_1", "Kids Channel", library="kids")
    add_channel("UCtech_1", "Tech Channel", library="tech")

    everything = client.get("/browser")
    assert everything.status_code == 200
    assert "Kids Channel" in everything.text
    assert "Tech Channel" in everything.text

    kids = client.get("/browser?lib=kids")
    assert kids.status_code == 200
    assert "Kids Channel" in kids.text
    assert "Tech Channel" not in kids.text


def test_browser_channel_view_lists_videos(client: TestClient) -> None:
    add_channel("UCdrill", "Drill Channel")
    add_video("v_drill_1", "Drilled Episode 1", channel_id="UCdrill")

    response = client.get("/browser?channel_id=UCdrill")

    assert response.status_code == 200
    assert "Drill Channel" in response.text
    assert "Drilled Episode 1" in response.text
    assert "bulk-bar" in response.text


def test_browser_channel_view_offers_delete_of_unpinned_videos(client: TestClient) -> None:
    add_channel()
    add_video("vidChanA001")
    add_video("vidChanB001")
    add_video("vidChanPin1", is_pinned=1)

    page = client.get(f"/browser?channel_id={CHANNEL_ID}").text

    assert "Delete all videos" in page
    assert "Delete 2 unpinned videos" in page


def test_browser_search_filters_titles(client: TestClient) -> None:
    add_channel()
    add_video("vidSearch01", title="Alpha foo episode")
    add_video("vidSearch02", title="Beta bar episode")

    response = client.get(f"/browser?channel_id={CHANNEL_ID}&q=foo")

    assert response.status_code == 200
    assert "Alpha foo episode" in response.text
    assert "Beta bar episode" not in response.text


def test_browser_second_page_shows_the_oldest_videos(client: TestClient) -> None:
    add_channel()
    for i in range(1, 31):  # vidPage01 oldest ... vidPage30 newest
        add_video(f"vidPage{i:02d}", published_at=f"2024-01-{i:02d}T00:00:00Z")

    response = client.get(f"/browser?channel_id={CHANNEL_ID}&page=2")

    assert response.status_code == 200
    shown = set(re.findall(r"vidPage\d\d", response.text))
    assert shown == {f"vidPage{i:02d}" for i in range(1, 7)}, sorted(shown)


def test_channel_grid_shows_total_size(client: TestClient) -> None:
    add_channel()
    add_video("vidSize0001", file_size=100 * 1024 * 1024)
    add_video("vidSize0002", file_size=50 * 1024 * 1024)

    response = client.get("/browser")

    assert response.status_code == 200
    assert "150 MB" in response.text


def test_channel_grid_uses_local_poster(client: TestClient) -> None:
    """The grid links poster.jpg through /api/media/poster, which serves the file."""
    poster = config.media_dir / "default" / "Poster Channel" / "poster.jpg"
    poster.parent.mkdir(parents=True)
    poster.write_bytes(b"\xff\xd8synthetic\xff\xd9")
    add_channel("UCposter1", "Poster Channel")

    assert "/api/media/poster?channel_id=UCposter1" in client.get("/browser").text
    response = client.get("/api/media/poster?channel_id=UCposter1")
    assert response.status_code == 200
    assert response.content == poster.read_bytes()
    assert client.get("/api/media/poster?channel_id=UCmissing").status_code == 404


def test_subscribing_from_the_browser_returns_to_the_channel(client: TestClient) -> None:
    """A channel kept after unsubscribing can be subscribed again from its library page."""
    add_channel("UCresub", "Resub", auto_download=0)

    before = client.get("/browser?channel_id=UCresub")
    assert before.status_code == 200
    assert "Not subscribed" in before.text
    assert "subscribe-modal" in before.text

    response = client.post(
        "/api/subscriptions",
        data={
            "channel_input": "UCresub",
            "name": "Resub Channel",
            "library": "default",
            "initial_download": "0",
            "return_to": "/browser",
            "channel_id_redirect": "UCresub",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/browser?")
    assert "channel_id=UCresub" in response.headers["location"]

    after = client.get("/browser?channel_id=UCresub")
    assert "Not subscribed" not in after.text
    assert "Subscribed" in after.text
