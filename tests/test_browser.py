"""Regression coverage for media responses consumed by the Remote."""

import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.media_items import Track
from music_assistant_models.queue_item import QueueItem
from ucapi.api_definitions import Paging
from ucapi.media_player import BrowseOptions, SearchOptions

import browser


def track(duration=236.28):
    """Use the fractional duration from the reported Remote error."""
    return Track(item_id="123", provider="library", name="Example track", provider_mappings=set(), duration=duration)


@pytest.mark.parametrize(
    "media_id,method",
    [
        ("library:tracks", "get_library_tracks"),
        ("library://album/1", "get_album_tracks"),
        ("library://playlist/1", "get_playlist_tracks"),
        ("provider://folder/tracks", "browse"),
    ],
)
def test_browse_serializes_fractional_duration_as_integer_seconds(media_id, method):
    music = SimpleNamespace(
        get_album=AsyncMock(return_value=SimpleNamespace(name="Album")),
        get_playlist=AsyncMock(return_value=SimpleNamespace(name="Playlist")),
    )
    setattr(music, method, AsyncMock(return_value=[track()]))
    result = asyncio.run(browser.browse(SimpleNamespace(music=music), BrowseOptions(media_id=media_id)))

    # Match ucapi's dataclass-to-JSON response, where type hints do not coerce values.
    payload = json.loads(json.dumps(asdict(result)))
    item = payload["media"]["items"][0]
    assert type(item["duration"]) is int
    assert item["duration"] == 236
    assert item["media_id"] == "library://track/123"
    assert item["can_play"] is True


def test_search_serializes_fractional_duration_as_integer_seconds():
    music = SimpleNamespace(
        search=AsyncMock(return_value=SimpleNamespace(tracks=[track()], albums=[], artists=[], playlists=[], radio=[]))
    )
    result = asyncio.run(browser.search(SimpleNamespace(music=music), SearchOptions(query="Example")))

    item = json.loads(json.dumps(asdict(result)))["media"][0]
    assert type(item["duration"]) is int
    assert item["duration"] == 236


@pytest.mark.parametrize(
    "duration,expected",
    [
        (None, None),
        (0, 0),
        (236, 236),
        (236.0, 236),
        (236.99, 236),
        (0xFFFFFFFF, 0xFFFFFFFF),
        (-1, None),
        (0x100000000, None),
        (float("nan"), None),
        (float("inf"), None),
    ],
)
def test_track_duration_is_optional_unsigned_integer(duration, expected):
    item = browser._track_item(SimpleNamespace(), track(duration))
    payload = json.loads(json.dumps(asdict(item), allow_nan=False))
    assert payload["duration"] == expected
    if expected is not None:
        assert type(payload["duration"]) is int


def test_root_offers_current_queue_with_exact_pagination():
    result = asyncio.run(browser.browse(SimpleNamespace(), BrowseOptions()))
    entries = result.media.items
    assert entries[0].title == "Current Queue"
    assert entries[0].media_id == "current-queue"
    assert entries[0].can_browse is True
    assert entries[0].can_play is False
    assert result.pagination.count == len(entries) == 6


def test_queue_fetches_requested_page_and_preserves_duplicate_track_identity():
    items = [
        QueueItem(
            queue_id="group/one",
            queue_item_id=identifier,
            name="Queued track",
            duration=236.28,
            media_item=track(),
            available=available,
        )
        for identifier, available in [("first", True), ("second/item", False)]
    ]
    queue = SimpleNamespace(queue_id="group/one", available=True, items=72, current_item=items[0])
    queues = SimpleNamespace(get_queue_items=AsyncMock(return_value=items))
    options = BrowseOptions(media_id="current-queue", paging=Paging(page=2, limit=10))
    result = asyncio.run(browser.browse(SimpleNamespace(player_queues=queues), options, queue=queue))

    queues.get_queue_items.assert_awaited_once_with(queue_id="group/one", offset=10, limit=10)
    assert result.pagination.page == 2
    assert result.pagination.limit == 10
    assert result.pagination.count == 72
    first, second = result.media.items
    assert first.title == "Example track"
    assert first.subtitle == "Now playing"
    assert first.duration == 236
    assert second.can_play is False
    assert second.subtitle is None
    assert first.media_id != second.media_id
    assert browser.parse_queue_item_id(second.media_id) == ("group/one", "second/item")


def test_queue_item_without_library_metadata_still_displays():
    item = QueueItem(queue_id="kitchen", queue_item_id="radio", name="Live station", duration=None)
    queue = SimpleNamespace(queue_id="kitchen", available=True, items=1, current_item=None)
    client = SimpleNamespace(player_queues=SimpleNamespace(get_queue_items=AsyncMock(return_value=[item])))
    result = asyncio.run(browser.browse(client, BrowseOptions(media_id="current-queue"), queue=queue))
    assert result.media.items[0].title == "Live station"
    assert result.media.items[0].duration is None
    assert result.media.items[0].can_play is True


@pytest.mark.parametrize("queue", [None, SimpleNamespace(available=False)])
def test_missing_or_unavailable_active_queue_returns_empty_list(queue):
    queues = SimpleNamespace(get_queue_items=AsyncMock())
    result = asyncio.run(
        browser.browse(SimpleNamespace(player_queues=queues), BrowseOptions(media_id="current-queue"), queue=queue)
    )
    assert result.media.items == []
    assert result.pagination.count == 0
    queues.get_queue_items.assert_not_awaited()


@pytest.mark.parametrize("media_id", ["queue-item:", "queue-item:one", "queue-item:one/", "queue-item:a/b/c"])
def test_malformed_queue_references_are_rejected(media_id):
    with pytest.raises(ValueError):
        browser.parse_queue_item_id(media_id)


def test_library_uri_is_not_a_queue_reference():
    assert browser.parse_queue_item_id("library://track/123") is None
