from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import pytest

from spotify_shuffle.spotify import (
    MAX_RATE_LIMIT_RETRIES,
    MAX_RETRY_AFTER_SECONDS,
    ForbiddenError,
    PlaylistEntry,
    QuotaExceededError,
    RateLimitError,
    SpotifyApiError,
)
from tests.fake_spotify import FakeSpotify, error_response, make_client


def test_list_editable_playlists_paginates_filters_and_keeps_duplicates(tmp_path: Path) -> None:
    fake = FakeSpotify(user_id="alice")
    expected_ids: list[str] = []
    for index in range(120):
        pid = f"pl-{index:03d}"
        if index % 3 == 0:
            name = "Road Trip" if index in (0, 3) else f"Mine {index}"
            fake.add_playlist(
                pid,
                name,
                [PlaylistEntry(uri=f"spotify:track:{index}", is_local=False)],
                owner_id="alice",
                image_url=f"https://cdn.example/{pid}.jpg",
            )
            expected_ids.append(pid)
        elif index % 3 == 1:
            fake.add_playlist(pid, f"Collab {index}", owner_id="bob", collaborative=True)
            expected_ids.append(pid)
        else:
            fake.add_playlist(pid, f"ReadOnly {index}", owner_id="bob", collaborative=False)

    client = make_client(fake, tmp_path)
    playlists = client.list_editable_playlists()

    assert [pl.id for pl in playlists] == expected_ids
    assert playlists[0].name == "Road Trip"
    assert playlists[2].name == "Road Trip"
    assert playlists[0].item_count == 1
    assert playlists[0].image_url == "https://cdn.example/pl-000.jpg"
    assert playlists[1].image_url is None


def test_get_playlist_items_paginates_and_keeps_local_episode_and_null(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(247)]
    entries.insert(10, PlaylistEntry(uri="spotify:local:artist:album:song:180", is_local=True))
    entries.insert(120, PlaylistEntry(uri="spotify:episode:ep1", is_local=False))
    entries.insert(240, PlaylistEntry(uri=None, is_local=False))
    fake.add_playlist("pl-big", "Big Mix", entries)

    client = make_client(fake, tmp_path)
    fetched = client.get_playlist_items("pl-big")

    assert len(fetched) == 250
    assert fetched == entries


def test_burst_429_waits_and_retries_until_success(tmp_path: Path) -> None:
    fake = FakeSpotify()
    fake.queue_response(error_response(429, "Too many requests", retry_after="2"))
    fake.queue_response(error_response(429, "Too many requests", retry_after="3"))
    sleeps: list[float] = []
    waits: list[tuple[float, int, int]] = []
    client = make_client(fake, tmp_path, sleep=sleeps.append)

    user_id = client.get_current_user_id(
        on_wait=lambda seconds, attempt, limit: waits.append((seconds, attempt, limit))
    )

    assert user_id == "user-1"
    assert sleeps == [2.0, 3.0]
    assert waits == [
        (2.0, 1, MAX_RATE_LIMIT_RETRIES),
        (3.0, 2, MAX_RATE_LIMIT_RETRIES),
    ]


def test_burst_429_caps_retries_and_raises_rate_limit_error(tmp_path: Path) -> None:
    fake = FakeSpotify()
    for _ in range(MAX_RATE_LIMIT_RETRIES + 1):
        fake.queue_response(error_response(429, "Slow down", retry_after="1"))
    sleeps: list[float] = []
    client = make_client(fake, tmp_path, sleep=sleeps.append)

    with pytest.raises(RateLimitError) as exc_info:
        client.get_current_user_id()

    assert sleeps == [1.0] * MAX_RATE_LIMIT_RETRIES
    assert "429" in str(exc_info.value)
    assert "Slow down" in str(exc_info.value)


def test_plain_429_with_excessive_retry_after_fails_fast(tmp_path: Path) -> None:
    fake = FakeSpotify()
    excessive = int(MAX_RETRY_AFTER_SECONDS) + 120
    fake.queue_response(error_response(429, "Too many requests", retry_after=str(excessive)))
    sleeps: list[float] = []
    client = make_client(fake, tmp_path, sleep=sleeps.append)

    with pytest.raises(RateLimitError) as exc_info:
        client.get_current_user_id()

    assert sleeps == []
    assert str(excessive) in str(exc_info.value)


def test_cancel_interrupts_rate_limit_wait(tmp_path: Path) -> None:
    fake = FakeSpotify()
    fake.queue_response(error_response(429, "Slow down", retry_after="25"))
    client = make_client(fake, tmp_path, sleep=None)
    waiting = threading.Event()
    errors: list[Exception] = []

    def run_call() -> None:
        try:
            client.get_current_user_id(on_wait=lambda _s, _a, _l: waiting.set())
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=run_call)
    thread.start()
    assert waiting.wait(timeout=2.0)

    started = time.monotonic()
    client.cancel()
    thread.join(timeout=2.0)
    elapsed = time.monotonic() - started

    assert not thread.is_alive()
    assert elapsed < 1.0
    assert len(errors) == 1
    assert isinstance(errors[0], SpotifyApiError)


def test_quota_exceeded_429_stops_with_zero_sleeps(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeSpotify()
    fake.queue_response(
        error_response(429, "Daily quota reached", reason="QUOTA_EXCEEDED", retry_after="3600")
    )
    sleeps: list[float] = []
    client = make_client(fake, tmp_path, sleep=sleeps.append)

    with caplog.at_level(logging.ERROR), pytest.raises(QuotaExceededError) as exc_info:
        client.get_current_user_id()

    assert sleeps == []
    assert "429" in str(exc_info.value)
    assert "QUOTA_EXCEEDED" in str(exc_info.value)
    assert "Daily quota reached" in str(exc_info.value)
    assert "Daily quota reached" in caplog.text


def test_403_reports_upstream_message_and_personal_tier_rules(tmp_path: Path) -> None:
    fake = FakeSpotify()
    fake.queue_response(error_response(403, "User not registered in the Developer Dashboard"))
    client = make_client(fake, tmp_path)

    with pytest.raises(ForbiddenError) as exc_info:
        client.get_current_user_id()

    text = str(exc_info.value)
    assert "403" in text
    assert "User not registered in the Developer Dashboard" in text
    assert "Premium" in text
    assert "allowlist" in text
