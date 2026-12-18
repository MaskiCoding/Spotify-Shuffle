from __future__ import annotations

import json
import logging
import random
import secrets
from bisect import bisect_left
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from spotify_shuffle.auth import write_private_json
from spotify_shuffle.spotify import (
    WRITE_BATCH_LIMIT,
    Playlist,
    PlaylistEntry,
    SpotifyClient,
    WaitCallback,
)

logger = logging.getLogger(__name__)

type ProgressCallback = Callable[[int, int], None]


class ShuffleError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class PlaylistBackup:
    playlist_id: str
    playlist_name: str
    entries: tuple[PlaylistEntry, ...]


@dataclass(frozen=True, slots=True)
class ShuffleResult:
    playlist_name: str
    item_count: int
    writes_done: int


def uniform_permutation(length: int, rng: random.Random | None = None) -> list[int]:
    generator = secrets.SystemRandom() if rng is None else rng
    order = list(range(length))
    for i in range(length - 1, 0, -1):
        j = generator.randrange(i + 1)
        order[i], order[j] = order[j], order[i]
    return order


def apply_single_move[T](
    items: Sequence[T],
    range_start: int,
    insert_before: int,
) -> list[T]:
    length = len(items)
    if range_start < 0 or range_start >= length:
        raise ValueError(f"range_start {range_start} out of bounds for length {length}")
    if insert_before < 0 or insert_before > length:
        raise ValueError(f"insert_before {insert_before} out of bounds for length {length}")
    result = list(items)
    if range_start <= insert_before <= range_start + 1:
        return result
    item = result.pop(range_start)
    dest = insert_before - 1 if insert_before > range_start else insert_before
    result.insert(dest, item)
    return result


def _longest_increasing_subsequence(values: Sequence[int]) -> set[int]:
    if not values:
        return set()
    tail_values: list[int] = []
    tail_indices: list[int] = []
    previous: list[int] = [-1] * len(values)
    for index, value in enumerate(values):
        pos = bisect_left(tail_values, value)
        if pos == len(tail_values):
            tail_values.append(value)
            tail_indices.append(index)
        else:
            tail_values[pos] = value
            tail_indices[pos] = index
        if pos > 0:
            previous[index] = tail_indices[pos - 1]
    keep: set[int] = set()
    cursor = tail_indices[-1]
    while cursor != -1:
        keep.add(values[cursor])
        cursor = previous[cursor]
    return keep


def _entry_key(entry: PlaylistEntry) -> tuple[str | None, bool]:
    if entry.uri is None:
        return (None, False)
    return (entry.uri, entry.is_local)


def plan_reorder_moves(
    current_entries: Sequence[PlaylistEntry],
    target_entries: Sequence[PlaylistEntry],
) -> list[tuple[int, int]]:
    if len(current_entries) != len(target_entries):
        raise ShuffleError("Playlist length changed since the backup was saved.")
    positions_by_key: dict[tuple[str | None, bool], deque[int]] = defaultdict(deque)
    for target_index, entry in enumerate(target_entries):
        positions_by_key[_entry_key(entry)].append(target_index)

    current_ids: list[int] = []
    for entry in current_entries:
        bucket = positions_by_key.get(_entry_key(entry))
        if not bucket:
            raise ShuffleError("Playlist contents changed since the backup was saved.")
        current_ids.append(bucket.popleft())

    fixed = _longest_increasing_subsequence(current_ids)
    moves: list[tuple[int, int]] = []
    for target_index in range(len(target_entries)):
        if target_index in fixed:
            continue
        source = current_ids.index(target_index)
        insert_before = 0 if target_index == 0 else current_ids.index(target_index - 1) + 1
        if insert_before != source and insert_before != source + 1:
            moves.append((source, insert_before))
            current_ids = apply_single_move(current_ids, source, insert_before)
        fixed.add(target_index)
    return moves


def write_order(
    sp: SpotifyClient,
    playlist_id: str,
    current_entries: Sequence[PlaylistEntry],
    target_entries: Sequence[PlaylistEntry],
    *,
    on_progress: ProgressCallback | None = None,
    on_wait: WaitCallback | None = None,
) -> int:
    if all(entry.is_writable for entry in target_entries) and all(
        entry.is_writable for entry in current_entries
    ):
        uris = [entry.uri for entry in target_entries if entry.uri is not None]
        if not uris:
            sp.replace_playlist_items(playlist_id, [], on_wait=on_wait)
            if on_progress is not None:
                on_progress(1, 1)
            return 1
        chunks = [uris[i : i + WRITE_BATCH_LIMIT] for i in range(0, len(uris), WRITE_BATCH_LIMIT)]
        total = len(chunks)
        sp.replace_playlist_items(playlist_id, chunks[0], on_wait=on_wait)
        if on_progress is not None:
            on_progress(1, total)
        for step, chunk in enumerate(chunks[1:], start=2):
            sp.add_playlist_items(playlist_id, chunk, on_wait=on_wait)
            if on_progress is not None:
                on_progress(step, total)
        return total

    moves = plan_reorder_moves(current_entries, target_entries)
    total = len(moves)
    current_snapshot: str | None = None
    for step, (range_start, insert_before) in enumerate(moves, start=1):
        current_snapshot = sp.reorder_playlist_items(
            playlist_id,
            range_start=range_start,
            insert_before=insert_before,
            snapshot_id=current_snapshot,
            on_wait=on_wait,
        )
        if on_progress is not None:
            on_progress(step, total)
    return total


def _validate_playlist_id(playlist_id: str) -> str:
    if (
        not playlist_id
        or "/" in playlist_id
        or "\\" in playlist_id
        or ".." in playlist_id
        or playlist_id.startswith(".")
    ):
        raise ShuffleError(f"Invalid playlist id: {playlist_id!r}")
    return playlist_id


def backup_path(data_dir: Path, playlist_id: str) -> Path:
    safe_id = _validate_playlist_id(playlist_id)
    return data_dir / "backups" / f"{safe_id}.json"


def has_backup(data_dir: Path, playlist_id: str) -> bool:
    try:
        return backup_path(data_dir, playlist_id).exists()
    except ShuffleError:
        return False


def save_backup(data_dir: Path, backup: PlaylistBackup) -> Path:
    path = backup_path(data_dir, backup.playlist_id)
    if path.exists():
        raise ShuffleError(
            f"Saved original order already exists for {backup.playlist_name}. "
            "Restore it before shuffling again."
        )
    write_private_json(
        path,
        {
            "playlist_id": backup.playlist_id,
            "playlist_name": backup.playlist_name,
            "entries": [{"uri": entry.uri, "is_local": entry.is_local} for entry in backup.entries],
        },
    )
    return path


def delete_backup(data_dir: Path, playlist_id: str) -> None:
    backup_path(data_dir, playlist_id).unlink(missing_ok=True)


def list_backups(data_dir: Path) -> list[PlaylistBackup]:
    backups_dir = data_dir / "backups"
    if not backups_dir.is_dir():
        return []
    backups: list[PlaylistBackup] = []
    for file_path in sorted(backups_dir.glob("*.json")):
        try:
            raw = json.loads(file_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
                raise ValueError("backup file must be a JSON object with an entries list")
            entries = tuple(
                PlaylistEntry(
                    uri=str(item["uri"]) if item.get("uri") is not None else None,
                    is_local=bool(item.get("is_local", False)),
                )
                for item in raw["entries"]
            )
            backups.append(
                PlaylistBackup(
                    playlist_id=str(raw["playlist_id"]),
                    playlist_name=str(raw["playlist_name"]),
                    entries=entries,
                )
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            message = f"Unreadable backup file {file_path}: {exc}"
            logger.error(message)
            raise ShuffleError(message) from exc
    return backups


def shuffle_playlist(
    sp: SpotifyClient,
    playlist: Playlist,
    data_dir: Path,
    *,
    rng: random.Random | None = None,
    on_progress: ProgressCallback | None = None,
    on_wait: WaitCallback | None = None,
) -> ShuffleResult:
    if backup_path(data_dir, playlist.id).exists():
        raise ShuffleError(
            f"Saved original order already exists for {playlist.name}. "
            "Restore it before shuffling again."
        )
    entries = sp.get_playlist_items(playlist.id, on_wait=on_wait)
    if len(entries) < 2:
        return ShuffleResult(
            playlist_name=playlist.name,
            item_count=len(entries),
            writes_done=0,
        )
    permutation = uniform_permutation(len(entries), rng=rng)
    target = [entries[index] for index in permutation]
    save_backup(
        data_dir,
        PlaylistBackup(
            playlist_id=playlist.id,
            playlist_name=playlist.name,
            entries=tuple(entries),
        ),
    )
    writes = write_order(
        sp,
        playlist.id,
        entries,
        target,
        on_progress=on_progress,
        on_wait=on_wait,
    )
    delete_backup(data_dir, playlist.id)
    return ShuffleResult(
        playlist_name=playlist.name,
        item_count=len(entries),
        writes_done=writes,
    )


def restore_backup(
    sp: SpotifyClient,
    backup: PlaylistBackup,
    data_dir: Path,
    *,
    on_progress: ProgressCallback | None = None,
    on_wait: WaitCallback | None = None,
) -> int:
    current_entries = sp.get_playlist_items(backup.playlist_id, on_wait=on_wait)
    writes = write_order(
        sp,
        backup.playlist_id,
        current_entries,
        backup.entries,
        on_progress=on_progress,
        on_wait=on_wait,
    )
    delete_backup(data_dir, backup.playlist_id)
    return writes
