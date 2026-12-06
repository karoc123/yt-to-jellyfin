"""Settings page and its endpoints: cookies, libraries, settings forms, connection tests."""

import pytest
from fastapi.testclient import TestClient

from app import jellyfin, settings
from app.config import config
from tests.helpers import add_channel, scalar

VALID_COOKIES_TEXT = (
    "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\tsynthetic\n"
)


# --- Cookies --------------------------------------------------------------------------


def test_settings_page_without_cookies(client: TestClient) -> None:
    response = client.get("/settings")
    assert response.status_code == 200
    assert "Settings" in response.text
    assert "YouTube Authentication (Cookies)" in response.text
    assert "No cookies saved" in response.text
    assert "Netscape" in response.text


def test_settings_page_with_valid_cookies(client: TestClient) -> None:
    config.cookies_path.write_text(VALID_COOKIES_TEXT, encoding="utf-8")

    response = client.get("/settings")

    assert response.status_code == 200
    assert "Cookies active" in response.text
    assert "Delete saved cookies" in response.text


def test_settings_page_with_invalid_cookies(client: TestClient) -> None:
    config.cookies_path.write_text("not a netscape cookie file", encoding="utf-8")

    response = client.get("/settings")

    assert response.status_code == 200
    assert "Invalid file" in response.text


def test_save_cookies_via_file_upload(client: TestClient) -> None:
    response = client.post(
        "/api/settings/cookies",
        files={"file": ("cookies.txt", VALID_COOKIES_TEXT.encode(), "text/plain")},
        data={"library": "kids"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/settings?lib=kids&msg=cookies_saved"
    assert config.cookies_path.read_text(encoding="utf-8").strip() == VALID_COOKIES_TEXT.strip()
    assert config.cookies_path.stat().st_mode & 0o777 == 0o600


def test_save_cookies_via_textarea(client: TestClient) -> None:
    response = client.post(
        "/api/settings/cookies",
        data={"cookies": VALID_COOKIES_TEXT, "library": "tech"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/settings?lib=tech&msg=cookies_saved"
    assert config.cookies_path.read_text(encoding="utf-8").strip() == VALID_COOKIES_TEXT.strip()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("   \n  ", "cookies_empty"),
        ("just random invalid text without tabs or hash", "cookies_invalid"),
    ],
)
def test_save_cookies_rejects_empty_and_invalid_content(
    client: TestClient, content: str, message: str
) -> None:
    response = client.post(
        "/api/settings/cookies", data={"cookies": content}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/settings?msg={message}"
    assert not config.cookies_path.exists()


def test_delete_cookies(client: TestClient) -> None:
    config.cookies_path.write_text(VALID_COOKIES_TEXT, encoding="utf-8")

    response = client.post(
        "/api/settings/cookies/delete", data={"library": "kids"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/settings?lib=kids&msg=cookies_deleted"
    assert not config.cookies_path.exists()


def test_cookie_test_reports_via_redirect_or_htmx_fragment(client: TestClient) -> None:
    missing = client.post("/api/settings/cookies/test", follow_redirects=False)
    assert missing.status_code == 303
    assert "msg=cookie_test_err" in missing.headers["location"]

    config.cookies_path.write_text(VALID_COOKIES_TEXT, encoding="utf-8")

    valid = client.post("/api/settings/cookies/test", follow_redirects=False)
    assert valid.status_code == 303
    assert "msg=cookie_test_ok" in valid.headers["location"]

    fragment = client.post("/api/settings/cookies/test", headers={"HX-Request": "true"})
    assert fragment.status_code == 200
    assert "badge-status-completed" in fragment.text
    assert "LOGIN_INFO" in fragment.text


def test_flash_messages_are_rendered(client: TestClient) -> None:
    assert "Cookies saved successfully" in client.get("/settings?msg=cookies_saved").text
    assert "Saved cookies deleted" in client.get("/settings?msg=cookies_deleted").text
    assert "Invalid cookie format" in client.get("/settings?msg=cookies_invalid").text


# --- Libraries ------------------------------------------------------------------------


def test_library_can_be_added_and_deleted(client: TestClient) -> None:
    added = client.post(
        "/api/settings/libraries",
        data={"name": "gaming", "label": "Gaming Videos", "library": "all"},
        follow_redirects=False,
    )
    assert added.status_code == 303
    assert added.headers["location"] == "/settings?msg=library_added"

    page = client.get("/settings")
    assert "<code>gaming</code>" in page.text
    assert "Gaming Videos" in page.text

    deleted = client.post(
        "/api/settings/libraries/gaming/delete", data={"library": "all"}, follow_redirects=False
    )
    assert deleted.status_code == 303
    assert deleted.headers["location"] == "/settings?msg=library_deleted"
    assert "<code>gaming</code>" not in client.get("/settings").text


@pytest.mark.parametrize("name", ["default", "kids"])
def test_default_library_and_libraries_with_channels_cannot_be_deleted(
    client: TestClient, name: str
) -> None:
    add_channel("UCtest", "Test Channel", library="kids")

    response = client.post(
        f"/api/settings/libraries/{name}/delete", data={"library": "all"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/settings?msg=library_delete_forbidden"
    assert scalar("SELECT COUNT(*) FROM libraries WHERE name = ?", name) == 1


# --- Settings forms -------------------------------------------------------------------


def test_retention_settings_and_manual_run(client: TestClient) -> None:
    saved = client.post(
        "/api/settings/retention",
        data={"retention_days": "60", "retention_count": "25", "library": "all"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/settings?msg=retention_saved"

    page = client.get("/settings")
    assert 'value="60"' in page.text
    assert 'value="25"' in page.text

    run = client.post(
        "/api/settings/retention/run", data={"library": "all"}, follow_redirects=False
    )
    assert run.status_code == 303
    assert run.headers["location"] == "/settings?msg=retention_triggered"
    assert scalar("SELECT COUNT(*) FROM jobs WHERE type = 'retention'") == 1


def test_download_settings(client: TestClient) -> None:
    response = client.post(
        "/api/settings/download",
        data={
            "default_max_height": "1080",
            "format_sort": "res:1080,fps",
            "subtitles_langs": "de,en,fr",
            "throttled_rate_bytes": "5242880",
            "library": "all",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?msg=download_settings_saved"

    page = client.get("/settings")
    assert 'value="1080" selected' in page.text
    assert "res:1080,fps" in page.text
    assert "de,en,fr" in page.text
    assert "5242880" in page.text


def test_filter_and_sponsorblock_settings(client: TestClient) -> None:
    """Checkboxes left out of the form (unchecked) are stored as off."""
    response = client.post(
        "/api/settings/filters",
        data={
            "ignore_shorts": "1",
            "sponsorblock_enabled": "1",
            "sponsorblock_categories": "sponsor,intro,outro",
            "library": "all",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?msg=filter_settings_saved"

    assert "sponsor,intro,outro" in client.get("/settings").text
    assert settings.get_bool("ignore_shorts") is True
    assert settings.get_bool("ignore_live") is False


def test_schedule_setting_and_manual_poll(client: TestClient) -> None:
    saved = client.post(
        "/api/settings/schedule",
        data={"rss_poll_interval": "1800", "library": "all"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/settings?msg=schedule_saved"
    assert 'value="1800" selected' in client.get("/settings").text

    run = client.post("/api/settings/poller/run", data={"library": "all"}, follow_redirects=False)
    assert run.status_code == 303
    assert run.headers["location"] == "/settings?msg=poller_triggered"
    assert scalar("SELECT COUNT(*) FROM jobs WHERE type = 'poll_channels'") == 1


def test_jellyfin_settings_and_connection_test(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = client.post(
        "/api/settings/jellyfin",
        data={
            "jellyfin_url": "http://jellyfin.invalid:8096",
            "jellyfin_api_key": "synthetic-key",
            "library": "all",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/settings?msg=jellyfin_saved"

    tested: list[tuple[str, str]] = []

    async def fake_test_connection(url: str, key: str) -> tuple[bool, str]:
        tested.append((url, key))
        return True, "Connection successful! Server: MyJellyfin (v10.8.10)"

    monkeypatch.setattr(jellyfin, "test_connection", fake_test_connection)

    # Empty form fields fall back to the saved settings
    response = client.post("/api/settings/jellyfin/test", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "MyJellyfin" in response.text
    assert "badge-status-completed" in response.text
    assert tested == [("http://jellyfin.invalid:8096", "synthetic-key")]
