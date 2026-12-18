from __future__ import annotations

import logging
import os
import random
import stat
from collections import Counter
from pathlib import Path

import pytest

from spotify_shuffle.shuffle import (
    ShuffleError,
    apply_single_move,
    backup_path,
    list_backups,
    plan_reorder_moves,
    restore_backup,
    shuffle_playlist,
    uniform_permutation,
)
from spotify_shuffle.spotify import (
    Playlist,
    PlaylistEntry,
    QuotaExceededError,
    SpotifyApiError,
)
from tests.fake_spotify import FakeSpotify, error_response, make_client


def _playlist_meta(playlist_id: str, name: str, count: int) -> Playlist:
    return Playlist(
        id=playlist_id,
        name=name,
        item_count=count,
        image_url=None,
    )


def test_uniform_permutation_passes_chi_square_and_keeps_multiset() -> None:
    rng = random.Random(20261218)
    trials = 24_000
    counts: Counter[tuple[int, ...]] = Counter()
    for _ in range(trials):
        perm = uniform_permutation(4, rng=rng)
        assert sorted(perm) == [0, 1, 2, 3]
        counts[tuple(perm)] += 1

    assert len(counts) == 24
    expected = trials / 24
    chi_square = sum((observed - expected) ** 2 / expected for observed in counts.values())
    assert chi_square < 49.73


def test_plan_reorder_moves_reaches_target_with_duplicates_and_nulls() -> None:
    current = [
        PlaylistEntry(uri="spotify:track:a", is_local=False),
        PlaylistEntry(uri=None, is_local=False),
        PlaylistEntry(uri="spotify:local:x:y:z:1", is_local=True),
        PlaylistEntry(uri="spotify:track:a", is_local=False),
        PlaylistEntry(uri=None, is_local=False),
        PlaylistEntry(uri="spotify:episode:e1", is_local=False),
    ]
    rng = random.Random(42)
    for _ in range(25):
        perm = uniform_permutation(len(current), rng=rng)
        target = [current[i] for i in perm]
        moves = plan_reorder_moves(current, target)
        working = list(current)
        for range_start, insert_before in moves:
            working = apply_single_move(working, range_start, insert_before)
        assert working == target


def test_shuffle_250_writable_items_uses_three_calls_and_clears_backup(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(249)]
    entries.append(PlaylistEntry(uri="spotify:episode:ep1", is_local=False))
    pl = fake.add_playlist("pl-pure", "Pure 250", entries)
    client = make_client(fake, tmp_path)

    expected_perm = uniform_permutation(len(entries), rng=random.Random(7))
    expected_order = [entries[i] for i in expected_perm]
    progress: list[tuple[int, int]] = []

    result = shuffle_playlist(
        client,
        _playlist_meta(pl.id, pl.name, len(entries)),
        tmp_path,
        rng=random.Random(7),
        on_progress=lambda done, total: progress.append((done, total)),
    )

    assert result.writes_done == 3
    assert fake.write_count == 3
    assert pl.entries == expected_order
    assert Counter(pl.entries) == Counter(entries)
    assert progress == [(1, 3), (2, 3), (3, 3)]
    assert list_backups(tmp_path) == []


def test_shuffle_250_items_with_local_episode_and_null_uses_reorder(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(247)]
    entries.insert(5, PlaylistEntry(uri="spotify:local:a:b:c:10", is_local=True))
    entries.insert(100, PlaylistEntry(uri="spotify:episode:ep1", is_local=False))
    entries.insert(200, PlaylistEntry(uri=None, is_local=False))
    pl = fake.add_playlist("pl-mixed", "Mixed 250", entries)
    client = make_client(fake, tmp_path)

    expected_perm = uniform_permutation(len(entries), rng=random.Random(11))
    expected_order = [entries[i] for i in expected_perm]

    result = shuffle_playlist(
        client,
        _playlist_meta(pl.id, pl.name, len(entries)),
        tmp_path,
        rng=random.Random(11),
    )

    assert result.writes_done > 0
    assert pl.entries == expected_order
    assert Counter(pl.entries) == Counter(entries)
    assert list_backups(tmp_path) == []


@pytest.mark.parametrize("use_local", [False, True])
@pytest.mark.parametrize("quota_error", [False, True])
def test_mid_shuffle_failure_keeps_backup_and_restore_recovers_original(
    tmp_path: Path,
    use_local: bool,
    quota_error: bool,
) -> None:
    fake = FakeSpotify()
    if use_local:
        entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(18)]
        entries.append(PlaylistEntry(uri="spotify:local:a:b:c:10", is_local=True))
        entries.append(PlaylistEntry(uri=None, is_local=False))
    else:
        entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(250)]

    original = list(entries)
    pl = fake.add_playlist("pl-fail", "Recoverable", entries)
    if quota_error:
        fake.fail_write_at(
            3,
            error_response(429, "Quota exceeded", reason="QUOTA_EXCEEDED", retry_after="600"),
        )
        expected_exc: type[Exception] = QuotaExceededError
    else:
        fake.fail_write_at(3, error_response(500, "Backend failure"))
        expected_exc = SpotifyApiError

    client = make_client(fake, tmp_path)

    with pytest.raises(expected_exc):
        shuffle_playlist(
            client,
            _playlist_meta(pl.id, pl.name, len(entries)),
            tmp_path,
            rng=random.Random(99),
        )

    assert fake.write_count == 3
    backups = list_backups(tmp_path)
    assert len(backups) == 1
    assert backups[0].playlist_id == pl.id
    assert list(backups[0].entries) == original
    if os.name == "posix":
        assert stat.S_IMODE(backup_path(tmp_path, pl.id).stat().st_mode) == 0o600

    restore_backup(client, backups[0], tmp_path)

    assert pl.entries == original
    assert list_backups(tmp_path) == []


def test_second_shuffle_refuses_while_backup_exists_and_keeps_original(tmp_path: Path) -> None:
    fake = FakeSpotify()
    entries = [PlaylistEntry(uri=f"spotify:track:t{i}", is_local=False) for i in range(250)]
    original = list(entries)
    pl = fake.add_playlist("pl-partial", "Partial 250", entries)
    fake.fail_write_at(2, error_response(500, "Second batch failed"))
    client = make_client(fake, tmp_path)
    meta = _playlist_meta(pl.id, pl.name, len(entries))

    with pytest.raises(SpotifyApiError):
        shuffle_playlist(client, meta, tmp_path, rng=random.Random(5))

    assert len(pl.entries) == 100
    writes_after_failure = fake.write_count

    with pytest.raises(ShuffleError, match="Restore"):
        shuffle_playlist(client, meta, tmp_path, rng=random.Random(6))

    assert fake.write_count == writes_after_failure
    backups = list_backups(tmp_path)
    assert len(backups) == 1
    assert list(backups[0].entries) == original

    restore_backup(client, backups[0], tmp_path)
    assert pl.entries == original
    assert list_backups(tmp_path) == []


def test_list_backups_raises_and_logs_on_unreadable_backup(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_file = backup_path(tmp_path, "pl-corrupt")
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("{not valid json", encoding="utf-8")

    with caplog.at_level(logging.ERROR), pytest.raises(ShuffleError) as exc_info:
        list_backups(tmp_path)

    assert str(bad_file) in str(exc_info.value)
    assert str(bad_file) in caplog.text

    fake = FakeSpotify()
    fake.add_playlist("pl-corrupt", "Corrupt", [])
    client = make_client(fake, tmp_path)
    with pytest.raises(ShuffleError, match="Restore"):
        shuffle_playlist(client, _playlist_meta("pl-corrupt", "Corrupt", 0), tmp_path)
