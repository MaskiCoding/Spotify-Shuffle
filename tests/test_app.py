from __future__ import annotations

import io
import random
import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from spotify_shuffle.app import ShuffleApp
from spotify_shuffle.shuffle import PlaylistBackup, save_backup
from spotify_shuffle.spotify import PlaylistEntry
from tests.fake_spotify import FakeSpotify, error_response, make_client


def _make_png_bytes(color: tuple[int, int, int]) -> bytes:
    image = Image.new("RGB", (64, 64), color)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _pump_until(root: tk.Tk, predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for Tk UI state")


def test_app_loads_playlists_and_shuffles_off_ui_thread(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(12)]
    original = list(entries)
    fake.add_playlist("pl-1", "Morning Run", entries, image_url="https://cdn.example/cover.png")
    fake.add_playlist("pl-2", "No Cover", entries[:4], image_url=None)
    client = make_client(fake, tmp_path)

    root = tk.Tk()
    root.withdraw()
    app = ShuffleApp(
        root,
        client,
        tmp_path,
        fetch_image=lambda _url: _make_png_bytes((29, 185, 84)),
        rng=random.Random(123),
    )
    try:
        _pump_until(root, lambda: len(app.playlists) == 2 and app.covers_pending == 0)
        assert [pl.name for pl in app.playlists] == ["Morning Run", "No Cover"]

        app.trigger_shuffle(app.playlists[0])
        _pump_until(root, lambda: not app.is_busy and app.status_text.startswith("Shuffled "))

        assert "Morning Run" in app.status_text
        pl = fake.get_playlist("pl-1")
        assert pl is not None
        assert pl.entries != original
        assert len(pl.entries) == len(original)
    finally:
        app.close()


def test_app_shows_restore_bar_on_failed_shuffle_and_restores(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(250)]
    original = list(entries)
    fake.add_playlist("pl-big", "Long Drive", entries)
    fake.fail_write_at(3, error_response(500, "Upstream exploded"))
    client = make_client(fake, tmp_path)

    root = tk.Tk()
    root.withdraw()
    app = ShuffleApp(
        root,
        client,
        tmp_path,
        fetch_image=lambda _url: _make_png_bytes((50, 50, 50)),
        rng=random.Random(55),
    )
    try:
        _pump_until(root, lambda: len(app.playlists) == 1 and not app.is_busy)

        app.trigger_shuffle(app.playlists[0])
        _pump_until(root, lambda: not app.is_busy and "Upstream exploded" in app.status_text)

        assert "500" in app.status_text
        assert "Restore" in app.status_text
        assert len(app.backups) == 1

        app.trigger_restore(app.backups[0])
        _pump_until(root, lambda: not app.is_busy and app.status_text.startswith("Restored "))

        assert app.backups == []
        pl = fake.get_playlist("pl-big")
        assert pl is not None
        assert pl.entries == original
    finally:
        app.close()


def test_read_error_on_other_playlist_omits_restore_hint(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(5)]
    fake.add_playlist("pl-a", "Saved One", entries)
    fake.add_playlist("pl-b", "Other One", entries)
    save_backup(
        tmp_path,
        PlaylistBackup(playlist_id="pl-a", playlist_name="Saved One", entries=tuple(entries)),
    )
    client = make_client(fake, tmp_path)

    root = tk.Tk()
    root.withdraw()
    app = ShuffleApp(root, client, tmp_path, rng=random.Random(1))
    try:
        _pump_until(root, lambda: len(app.playlists) == 2 and not app.is_busy)

        fake.queue_response(error_response(500, "Read failed"), method="GET")
        app.trigger_shuffle(app.playlists[1])
        _pump_until(root, lambda: not app.is_busy and "Read failed" in app.status_text)

        assert "Restore" not in app.status_text
    finally:
        app.close()


def test_rate_limit_waits_during_load_and_read_reach_status_bar(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(6)]
    fake.add_playlist("pl-1", "Morning Run", entries)
    fake.queue_response(error_response(429, "Burst", retry_after="2"), method="GET")

    release = threading.Event()

    def gated_sleep(_seconds: float) -> None:
        release.wait(timeout=5.0)
        release.clear()

    client = make_client(fake, tmp_path, sleep=gated_sleep)
    root = tk.Tk()
    root.withdraw()
    app = ShuffleApp(root, client, tmp_path, rng=random.Random(9))
    try:
        _pump_until(root, lambda: "Rate limited" in app.status_text)
        assert "2s" in app.status_text
        release.set()
        _pump_until(root, lambda: len(app.playlists) == 1 and not app.is_busy)

        fake.queue_response(error_response(429, "Read burst", retry_after="3"), method="GET")
        app.trigger_shuffle(app.playlists[0])
        _pump_until(root, lambda: "Rate limited" in app.status_text)
        assert "3s" in app.status_text
        release.set()
        _pump_until(root, lambda: not app.is_busy and app.status_text.startswith("Shuffled "))
    finally:
        release.set()
        app.close()
