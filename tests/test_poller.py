"""RSS poller: feed parsing, enqueueing new videos, initial limits, retention and tombstones."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import jobs, poller, retention
from app.db import connect, utc_str

CHANNEL_ID = "UCpollertest0001"
FEED_HEADER = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">"""


def _feed(entries: list[tuple[str, datetime]]) -> str:
    """Feed with one plain video per (video_id, published) pair."""
    items = "".join(
        f"""
 <entry>
  <yt:videoId>{video_id}</yt:videoId>
  <title>Synthetic {video_id}</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v={video_id}"/>
  <published>{utc_str(published)}</published>
 </entry>"""
        for video_id, published in entries
    )
    return f"{FEED_HEADER}{items}\n</feed>"


def _serve(monkeypatch: pytest.MonkeyPatch, xml: str) -> None:
    monkeypatch.setattr(poller, "fetch_feed", lambda url: xml)


def _insert_video(video_id: str, published: datetime, video_path: Path | None = None) -> None:
    if video_path:
        video_path.parent.mkdir(parents=True, exist_ok=True)
        video_path.write_bytes(b"dummy mp4")
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO videos (id, channel_id, title, published_at, file_path)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                video_id,
                CHANNEL_ID,
                f"Synthetic {video_id}",
                utc_str(published),
                str(video_path) if video_path else None,
            ),
        )


def _set_channel(**columns: object) -> None:
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with connect() as conn:
        conn.execute(
            f"UPDATE channels SET {assignments} WHERE id = ?", (*columns.values(), CHANNEL_ID)
        )


def _video_statuses() -> dict[str, str]:
    with connect() as conn:
        return {row["id"]: row["status"] for row in conn.execute("SELECT id, status FROM videos")}


@pytest.fixture(autouse=True)
def channel() -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO channels (id, name, url, folder_name, library, auto_download)
            VALUES (?, 'Poller Channel', 'https://youtube.com/@poller', 'Poller Channel', 'kids', 1)
            """,
            (CHANNEL_ID,),
        )


# --- Feed parsing ---------------------------------------------------------------------


def test_parse_feed_flags_shorts_and_live_streams() -> None:
    xml = f"""{FEED_HEADER}
     <title>Sample Channel</title>
     <entry>
      <id>yt:video:vid_standard</id>
      <yt:videoId>vid_standard</yt:videoId>
      <yt:channelId>UC123456</yt:channelId>
      <title>Normal In-Depth Document</title>
      <link rel="alternate" href="https://www.youtube.com/watch?v=vid_standard"/>
      <author><name>Sample Channel</name></author>
      <published>2026-11-01T10:00:00+00:00</published>
      <media:group>
       <media:description>In-depth documentary description.</media:description>
       <media:thumbnail url="https://i.ytimg.com/vi/vid_standard/hqdefault.jpg"/>
      </media:group>
     </entry>
     <entry>
      <yt:videoId>vid_short</yt:videoId>
      <title>Quick Tip #shorts</title>
      <link rel="alternate" href="https://www.youtube.com/shorts/vid_short"/>
      <published>2026-11-02T10:00:00+00:00</published>
     </entry>
     <entry>
      <yt:videoId>vid_live</yt:videoId>
      <title>Live Stream Q&amp;A</title>
      <link rel="alternate" href="https://www.youtube.com/watch?v=vid_live"/>
      <published>2026-11-03T10:00:00+00:00</published>
     </entry>
    </feed>
    """

    standard, short, live = poller.parse_feed(xml)

    assert standard == poller.RssEntry(
        video_id="vid_standard",
        title="Normal In-Depth Document",
        link="https://www.youtube.com/watch?v=vid_standard",
        published="2026-11-01T10:00:00+00:00",
        thumbnail_url="https://i.ytimg.com/vi/vid_standard/hqdefault.jpg",
    )
    assert (short.video_id, short.is_short, short.is_live) == ("vid_short", True, False)
    assert (live.video_id, live.is_short, live.is_live) == ("vid_live", False, True)


# --- Polling --------------------------------------------------------------------------


def test_poll_enqueues_new_videos_once_and_ignores_shorts(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(
        monkeypatch,
        f"""{FEED_HEADER}
     <entry>
      <yt:videoId>ep1</yt:videoId>
      <title>Episode 1</title>
      <link rel="alternate" href="https://www.youtube.com/watch?v=ep1"/>
      <published>{utc_str()}</published>
     </entry>
     <entry>
      <yt:videoId>ep_short</yt:videoId>
      <title>Short Clip #shorts</title>
      <link rel="alternate" href="https://www.youtube.com/shorts/ep_short"/>
      <published>{utc_str()}</published>
     </entry>
    </feed>""",
    )

    assert poller.poll_channel(CHANNEL_ID) == ["ep1"]

    job = jobs.claim_next()
    assert job is not None
    assert job.type == "download_video"
    assert job.payload["video_id"] == "ep1"
    assert job.payload["title"] == "Episode 1"
    assert job.payload["thumbnail"]
    assert job.payload["library"] == "kids"

    # the job is still open: a second poll must not enqueue the video again
    assert poller.poll_channel(CHANNEL_ID) == []


def test_initial_limit_zero_marks_whole_feed_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    _serve(monkeypatch, _feed([("v2", now - timedelta(days=1)), ("v1", now - timedelta(days=2))]))

    assert poller.poll_channel(CHANNEL_ID, limit=0) == []
    assert jobs.claim_next() is None
    assert _video_statuses() == {"v1": "skipped", "v2": "skipped"}

    # later polls leave the skipped videos alone
    assert poller.poll_channel(CHANNEL_ID) == []


def test_initial_limit_enqueues_newest_and_skips_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    _serve(
        monkeypatch, _feed([("v_new", now - timedelta(days=1)), ("v_old", now - timedelta(days=3))])
    )

    assert poller.poll_channel(CHANNEL_ID, limit=1) == ["v_new"]

    assert jobs.claim_next().payload["video_id"] == "v_new"
    assert _video_statuses() == {"v_old": "skipped"}


# --- Tombstones: deleted videos are never downloaded again ----------------------------


def test_manually_deleted_video_is_not_repolled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    published = datetime.now(UTC) - timedelta(days=1)
    video_path = tmp_path / "m" / "2026-01-01 - Synthetic [vid_del01].mp4"
    _insert_video("vid_del01", published, video_path)

    assert retention.delete_video("vid_del01") is True
    assert not video_path.exists()

    _serve(monkeypatch, _feed([("vid_del01", published)]))
    assert poller.poll_channel(CHANNEL_ID) == []


def test_retention_deleted_video_is_not_repolled(monkeypatch: pytest.MonkeyPatch) -> None:
    published = datetime.now(UTC) - timedelta(days=10)
    _insert_video("vid_ttl01", published)
    _set_channel(retention_days=7)

    assert retention.apply_retention(CHANNEL_ID) == ["vid_ttl01"]

    # without the tombstone the age rule alone would also filter this entry
    _set_channel(retention_days=None)
    _serve(monkeypatch, _feed([("vid_ttl01", published)]))
    assert poller.poll_channel(CHANNEL_ID) == []


# --- Retention-aware polling: do not download what retention would delete at once ------


def test_poll_skips_videos_older_than_retention_days(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    _set_channel(retention_days=7)
    _serve(
        monkeypatch,
        _feed([("vid_new01", now - timedelta(days=1)), ("vid_old01", now - timedelta(days=10))]),
    )

    assert poller.poll_channel(CHANNEL_ID) == ["vid_new01"]


def test_poll_skips_videos_outside_retention_count(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    _set_channel(retention_count=2)
    _insert_video("vid_kept1", now - timedelta(days=1))
    _insert_video("vid_kept2", now - timedelta(days=2))
    _serve(
        monkeypatch,
        _feed(
            [
                ("vid_fresh", now - timedelta(hours=3)),  # newer than the known ones: download
                ("vid_kept1", now - timedelta(days=1)),
                ("vid_kept2", now - timedelta(days=2)),
                ("vid_stale", now - timedelta(days=5)),  # older than the 2 newest: skip
            ]
        ),
    )

    assert poller.poll_channel(CHANNEL_ID) == ["vid_fresh"]
