"""Subscription import: OPML, JSON dumps and the TubeArchivist channel API."""

import json

import httpx
import pytest

from app import importer
from app.db import connect

OPML = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="1.0">
  <head><title>YouTube Subscriptions</title></head>
  <body>
    <outline text="YouTube Subscriptions" title="YouTube Subscriptions">
      <outline type="rss" text="Synth Science" title="Synth Science"
               xmlUrl="https://www.youtube.com/feeds/videos.xml?channel_id=UCsynth-opml_000000000001"
               htmlUrl="https://www.youtube.com/channel/UCsynth-opml_000000000001"/>
      <outline type="rss" text="Synth Maths" title="Synth Maths"
               xmlUrl="https://www.youtube.com/feeds/videos.xml?channel_id=UCsynth-opml_000000000002"
               htmlUrl="https://www.youtube.com/channel/UCsynth-opml_000000000002"/>
    </outline>
  </body>
</opml>
"""

TA_API_JSON = {
    "data": [
        {
            "channel_id": "UCsynth-json_000000000001",
            "channel_name": "Synth – In a Nutshell",
            "channel_subscribed": True,
        },
        {
            "channel_id": "UCsynth-json_unsubscribed",
            "channel_name": "Unsubscribed Channel",
            "channel_subscribed": False,
        },
    ]
}

ELASTICSEARCH_JSON = {
    "hits": {
        "hits": [
            {
                "_source": {
                    "channel_id": "UCsynth-es_00000000000001",
                    "channel_name": "ES Channel",
                    "channel_subscribed": True,
                }
            }
        ]
    }
}


def test_opml_subscriptions_are_parsed_and_imported_as_subscribed_channels() -> None:
    channels = importer.parse_opml(OPML)
    assert [(c.channel_id, c.name) for c in channels] == [
        ("UCsynth-opml_000000000001", "Synth Science"),
        ("UCsynth-opml_000000000002", "Synth Maths"),
    ]

    assert importer.import_channels(channels, library="tech") == 2

    with connect() as conn:
        rows = conn.execute("SELECT * FROM channels WHERE library = 'tech' ORDER BY id").fetchall()
    assert len(rows) == 2
    assert all(r["auto_download"] == 1 for r in rows)
    assert rows[0]["folder_name"] == "Synth Science"
    assert rows[0]["feed_url"] == (
        "https://www.youtube.com/feeds/videos.xml?channel_id=UCsynth-opml_000000000001"
    )


def test_json_subscriptions_skip_unsubscribed_channels() -> None:
    """Both the TubeArchivist API format and an Elasticsearch dump are understood."""
    api_channels = importer.parse_json(json.dumps(TA_API_JSON))
    assert [(c.channel_id, c.name) for c in api_channels] == [
        ("UCsynth-json_000000000001", "Synth – In a Nutshell")
    ]

    es_channels = importer.parse_json(json.dumps(ELASTICSEARCH_JSON))
    assert [c.channel_id for c in es_channels] == ["UCsynth-es_00000000000001"]

    importer.import_channels(api_channels + es_channels, library="dokus")
    with connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM channels WHERE auto_download = 1").fetchone()[0]
    assert count == 2


def test_uploaded_file_format_is_detected_by_content() -> None:
    assert len(importer.parse_subscriptions(OPML.encode())) == 2
    assert len(importer.parse_subscriptions(json.dumps(TA_API_JSON).encode())) == 1


def test_tubearchivist_api_is_paged_and_errors_are_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing page must raise instead of returning a silently truncated list."""
    pages = {
        "1": [
            {"channel_id": "UCsynth-api_000000000001", "channel_name": "One"},
            {"channel_id": "UCsynth-api_unsubscribed", "channel_subscribed": False},
        ],
        "2": [{"channel_id": "UCsynth-api_000000000002", "channel_subscribed": True}],
    }
    broken_page = ""

    def fake_send(self: httpx.Client, req: httpx.Request, **kwargs: object) -> httpx.Response:
        assert str(req.url).startswith("http://ta.invalid:8000/api/channel/")
        assert req.headers["Authorization"] == "Token synthetic-test-token"
        page = req.url.params["page"]
        if page == broken_page:
            return httpx.Response(500, request=req)
        body = {"data": pages[page], "paginate": {"last_page": len(pages)}}
        return httpx.Response(200, json=body, request=req)

    monkeypatch.setattr(httpx.Client, "send", fake_send)

    channels = importer.fetch_from_tubearchivist_api(
        "http://ta.invalid:8000/", " synthetic-test-token "
    )
    assert [(c.channel_id, c.name) for c in channels] == [
        ("UCsynth-api_000000000001", "One"),
        ("UCsynth-api_000000000002", "UCsynth-api_000000000002"),
    ]

    broken_page = "2"
    with pytest.raises(httpx.HTTPStatusError):
        importer.fetch_from_tubearchivist_api("http://ta.invalid:8000", "synthetic-test-token")
