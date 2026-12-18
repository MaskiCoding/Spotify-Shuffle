from __future__ import annotations

import argparse
import contextlib
import io
import logging
import queue
import random
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from spotify_shuffle.auth import AuthManager
from spotify_shuffle.config import (
    HTTP_TIMEOUT_SECONDS,
    PROJECT_ROOT,
    ConfigError,
    default_data_dir,
    load_config,
)
from spotify_shuffle.shuffle import (
    PlaylistBackup,
    ShuffleError,
    ShuffleResult,
    has_backup,
    list_backups,
    restore_backup,
    shuffle_playlist,
)
from spotify_shuffle.spotify import Playlist, SpotifyClient

if TYPE_CHECKING:
    import tkinter as tk

    from PIL import Image, ImageTk

WINDOW_TITLE = "Spotify Shuffle"
WINDOW_GEOMETRY = "840x620"
COVER_SIZE = 160
CARD_SLOT_WIDTH = 196
POLL_INTERVAL_MS = 50
COVER_WORKERS = 4

COLOR_BG = "#121212"
COLOR_SURFACE = "#181818"
COLOR_CARD = "#1e1e1e"
COLOR_CARD_HOVER = "#2a2a2a"
COLOR_TEXT = "#ffffff"
COLOR_MUTED = "#a7a7a7"
COLOR_ACCENT = "#1db954"
COLOR_WARN = "#f59e0b"
COLOR_WARN_BG = "#2b2112"
COLOR_ERROR = "#ef4444"

logger = logging.getLogger(__name__)

type ImageFetcher = Callable[[str], bytes]


@dataclass(frozen=True, slots=True)
class _StatusEvent:
    text: str
    tone: str = "normal"


@dataclass(frozen=True, slots=True)
class _PlaylistsLoadedEvent:
    playlists: tuple[Playlist, ...]
    generation: int


@dataclass(frozen=True, slots=True)
class _CoverLoadedEvent:
    playlist_id: str
    image: Image.Image
    generation: int


@dataclass(frozen=True, slots=True)
class _CoverFailedEvent:
    generation: int


@dataclass(frozen=True, slots=True)
class _ShuffleDoneEvent:
    result: ShuffleResult


@dataclass(frozen=True, slots=True)
class _RestoreDoneEvent:
    playlist_name: str


@dataclass(frozen=True, slots=True)
class _TaskErrorEvent:
    message: str


type _UiEvent = (
    _StatusEvent
    | _PlaylistsLoadedEvent
    | _CoverLoadedEvent
    | _CoverFailedEvent
    | _ShuffleDoneEvent
    | _RestoreDoneEvent
    | _TaskErrorEvent
)


def fetch_cover_bytes(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_SECONDS) as response:
        return bytes(response.read())


def _item_count_label(count: int) -> str:
    return "1 item" if count == 1 else f"{count} items"


def _make_placeholder_image() -> Image.Image:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (COVER_SIZE, COVER_SIZE), "#282828")
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        (2, 2, COVER_SIZE - 3, COVER_SIZE - 3),
        outline="#383838",
        width=2,
    )
    draw.ellipse((54, 96, 82, 122), fill="#525252")
    draw.ellipse((94, 86, 122, 112), fill="#525252")
    draw.rectangle((76, 44, 84, 108), fill="#525252")
    draw.rectangle((116, 36, 124, 98), fill="#525252")
    draw.polygon([(76, 44), (124, 34), (124, 46), (76, 56)], fill="#525252")
    return image


def _decode_cover(raw_bytes: bytes) -> Image.Image:
    from PIL import Image

    with Image.open(io.BytesIO(raw_bytes)) as opened:
        rgb = opened.convert("RGB")
        return rgb.resize((COVER_SIZE, COVER_SIZE), Image.Resampling.LANCZOS)


def _find_icon_path() -> Path | None:
    candidate = PROJECT_ROOT / "assets" / "shuffle.ico"
    return candidate if candidate.is_file() else None


class ShuffleApp:
    def __init__(
        self,
        root: tk.Tk,
        client: SpotifyClient | None,
        data_dir: Path,
        *,
        config_error: str | None = None,
        fetch_image: ImageFetcher = fetch_cover_bytes,
        rng: random.Random | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import ttk

        from PIL import ImageTk

        self._tk = tk
        self._ttk = ttk
        self._image_tk = ImageTk
        self.root = root
        self._client = client
        self._data_dir = data_dir
        self._fetch_image = fetch_image
        self._rng = rng
        self._events: queue.Queue[_UiEvent] = queue.Queue()
        self._api_executor = ThreadPoolExecutor(max_workers=1)
        self._cover_executor = ThreadPoolExecutor(max_workers=COVER_WORKERS)
        self._closed = False
        self._busy = False
        self._playlists: list[Playlist] = []
        self._backups: list[PlaylistBackup] = []
        self._load_generation = 0
        self._covers_pending = 0
        self._columns = 0
        self._card_frames: list[tk.Frame] = []
        self._cover_labels: dict[str, tk.Label] = {}
        self._photo_refs: dict[str, ImageTk.PhotoImage] = {}
        self._icon_ref: ImageTk.PhotoImage | None = None
        self._after_id: str | None = None

        self.root.title(WINDOW_TITLE)
        self.root.geometry(WINDOW_GEOMETRY)
        self.root.minsize(460, 400)
        self.root.configure(bg=COLOR_BG)
        self._apply_window_icon()

        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "Dark.Vertical.TScrollbar",
            background="#333333",
            troughcolor=COLOR_BG,
            bordercolor=COLOR_BG,
            arrowcolor=COLOR_MUTED,
        )
        style.configure(
            "Dark.TButton",
            background=COLOR_CARD,
            foreground=COLOR_TEXT,
            borderwidth=0,
            focusthickness=0,
            padding=(14, 6),
            font=("Helvetica", 11, "bold"),
        )
        style.map(
            "Dark.TButton",
            background=[("active", COLOR_CARD_HOVER), ("disabled", COLOR_SURFACE)],
            foreground=[("disabled", "#666666")],
        )
        style.configure(
            "Warn.TButton",
            background=COLOR_WARN,
            foreground="#121212",
            borderwidth=0,
            focusthickness=0,
            padding=(12, 4),
            font=("Helvetica", 11, "bold"),
        )
        style.map(
            "Warn.TButton",
            background=[("active", "#fbbf24"), ("disabled", "#554422")],
            foreground=[("disabled", "#999999")],
        )

        self._placeholder_photo: ImageTk.PhotoImage = ImageTk.PhotoImage(_make_placeholder_image())

        header = tk.Frame(self.root, bg=COLOR_SURFACE, padx=18, pady=12)
        header.pack(fill=tk.X)
        tk.Label(
            header,
            text=WINDOW_TITLE,
            bg=COLOR_SURFACE,
            fg=COLOR_TEXT,
            font=("Helvetica", 16, "bold"),
        ).pack(side=tk.LEFT)
        self._refresh_button = ttk.Button(
            header,
            text="Refresh",
            command=self.trigger_refresh,
            style="Dark.TButton",
            cursor="hand2",
        )
        self._refresh_button.pack(side=tk.RIGHT)

        self._restore_bar = tk.Frame(self.root, bg=COLOR_WARN_BG, padx=18, pady=8)

        body = tk.Frame(self.root, bg=COLOR_BG)
        body.pack(fill=tk.BOTH, expand=True)

        self._canvas = tk.Canvas(body, bg=COLOR_BG, highlightthickness=0)
        scrollbar = ttk.Scrollbar(
            body,
            orient=tk.VERTICAL,
            command=self._canvas.yview,
            style="Dark.Vertical.TScrollbar",
        )
        self._canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._grid_frame = tk.Frame(self._canvas, bg=COLOR_BG, padx=12, pady=12)
        self._canvas_window = self._canvas.create_window(
            (0, 0), window=self._grid_frame, anchor=tk.NW
        )

        self._grid_frame.bind("<Configure>", self._on_grid_configure)
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self._canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        self._canvas.bind_all("<Button-4>", self._on_scroll_up)
        self._canvas.bind_all("<Button-5>", self._on_scroll_down)

        status_frame = tk.Frame(self.root, bg=COLOR_SURFACE, padx=18, pady=10)
        status_frame.pack(fill=tk.X, side=tk.BOTTOM)
        self._status_var = tk.StringVar(value="")
        self._status_label = tk.Label(
            status_frame,
            textvariable=self._status_var,
            bg=COLOR_SURFACE,
            fg=COLOR_TEXT,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=780,
            font=("Helvetica", 11),
        )
        self._status_label.pack(fill=tk.X)

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._refresh_restore_bar()

        if config_error is not None:
            self._set_status(config_error, tone="error")
            self._refresh_button.configure(state=tk.DISABLED)
        elif self._client is not None:
            self.trigger_refresh()
        else:
            self._set_status("Ready.")

        self._schedule_poll()

    @property
    def status_text(self) -> str:
        return self._status_var.get()

    @property
    def playlists(self) -> list[Playlist]:
        return list(self._playlists)

    @property
    def backups(self) -> list[PlaylistBackup]:
        return list(self._backups)

    @property
    def is_busy(self) -> bool:
        return self._busy

    @property
    def covers_pending(self) -> int:
        return self._covers_pending

    def _apply_window_icon(self) -> None:
        from PIL import Image

        icon_path = _find_icon_path()
        if icon_path is None:
            return
        try:
            with Image.open(icon_path) as icon_img:
                photo = self._image_tk.PhotoImage(icon_img.convert("RGBA"))
            self._icon_ref = photo
            self.root.iconphoto(True, photo)
        except (OSError, self._tk.TclError):
            return

    def _set_status(self, text: str, *, tone: str = "normal") -> None:
        color = {
            "normal": COLOR_TEXT,
            "accent": COLOR_ACCENT,
            "warn": COLOR_WARN,
            "error": COLOR_ERROR,
        }.get(tone, COLOR_TEXT)
        self._status_var.set(text)
        self._status_label.configure(fg=color)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = self._tk.DISABLED if (busy or self._client is None) else self._tk.NORMAL
        self._refresh_button.configure(state=state)
        self._refresh_restore_bar()

    def _refresh_restore_bar(self) -> None:
        for child in self._restore_bar.winfo_children():
            child.destroy()
        try:
            self._backups = list_backups(self._data_dir)
        except ShuffleError as exc:
            self._backups = []
            if not self._restore_bar.winfo_ismapped():
                self._restore_bar.pack(fill=self._tk.X, after=self.root.winfo_children()[0])
            self._tk.Label(
                self._restore_bar,
                text=str(exc),
                bg=COLOR_WARN_BG,
                fg=COLOR_ERROR,
                anchor=self._tk.W,
                justify=self._tk.LEFT,
                wraplength=780,
                font=("Helvetica", 11),
            ).pack(fill=self._tk.X)
            return
        if not self._backups:
            self._restore_bar.pack_forget()
            return
        if not self._restore_bar.winfo_ismapped():
            self._restore_bar.pack(fill=self._tk.X, after=self.root.winfo_children()[0])
        button_state = (
            self._tk.DISABLED if (self._busy or self._client is None) else self._tk.NORMAL
        )
        for backup in self._backups:
            row = self._tk.Frame(self._restore_bar, bg=COLOR_WARN_BG)
            row.pack(fill=self._tk.X, pady=2)
            item_label = _item_count_label(len(backup.entries))
            self._tk.Label(
                row,
                text=f"Saved original order for {backup.playlist_name} ({item_label}).",
                bg=COLOR_WARN_BG,
                fg=COLOR_WARN,
                anchor=self._tk.W,
                font=("Helvetica", 11),
            ).pack(side=self._tk.LEFT, fill=self._tk.X, expand=True)
            self._ttk.Button(
                row,
                text="Restore",
                command=lambda b=backup: self.trigger_restore(b),
                style="Warn.TButton",
                state=button_state,
                cursor="hand2",
            ).pack(side=self._tk.RIGHT)

    def _on_grid_configure(self, _event: object) -> None:
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event[tk.Canvas]) -> None:
        self._canvas.itemconfigure(self._canvas_window, width=event.width)
        self._status_label.configure(wraplength=max(320, event.width - 36))
        columns = max(1, (event.width - 24) // CARD_SLOT_WIDTH)
        if columns != self._columns:
            self._columns = columns
            self._layout_cards()

    def _on_mousewheel(self, event: tk.Event[tk.Misc]) -> None:
        if event.delta == 0:
            return
        step = -1 if event.delta > 0 else 1
        self._canvas.yview_scroll(step, "units")

    def _on_scroll_up(self, _event: object) -> None:
        self._canvas.yview_scroll(-1, "units")

    def _on_scroll_down(self, _event: object) -> None:
        self._canvas.yview_scroll(1, "units")

    def _render_playlists(self, playlists: Sequence[Playlist], generation: int) -> None:
        for child in self._grid_frame.winfo_children():
            child.destroy()
        self._card_frames.clear()
        self._cover_labels.clear()
        self._photo_refs.clear()
        self._playlists = list(playlists)
        self._covers_pending = 0

        if not self._playlists:
            self._set_status("No editable playlists found.")
            return

        for playlist in self._playlists:
            card = self._build_card(playlist)
            self._card_frames.append(card)
            if playlist.image_url is not None:
                self._covers_pending += 1
                self._cover_executor.submit(
                    self._load_cover_worker, playlist.id, playlist.image_url, generation
                )

        width = self._canvas.winfo_width()
        self._columns = max(1, (width - 24) // CARD_SLOT_WIDTH) if width > 24 else 4
        self._layout_cards()
        self._set_status("Ready. Click a playlist to shuffle.")

    def _build_card(self, playlist: Playlist) -> tk.Frame:
        tk = self._tk
        card = tk.Frame(
            self._grid_frame,
            bg=COLOR_CARD,
            padx=10,
            pady=10,
            cursor="hand2",
        )
        cover_label = tk.Label(
            card,
            image=self._placeholder_photo,
            bg=COLOR_CARD,
            cursor="hand2",
        )
        cover_label.pack()
        self._cover_labels[playlist.id] = cover_label

        name_label = tk.Label(
            card,
            text=playlist.name,
            bg=COLOR_CARD,
            fg=COLOR_TEXT,
            font=("Helvetica", 11, "bold"),
            wraplength=COVER_SIZE,
            justify=tk.LEFT,
            anchor=tk.W,
            cursor="hand2",
        )
        name_label.pack(fill=tk.X, pady=(8, 2))

        count_label = tk.Label(
            card,
            text=_item_count_label(playlist.item_count),
            bg=COLOR_CARD,
            fg=COLOR_MUTED,
            font=("Helvetica", 10),
            anchor=tk.W,
            cursor="hand2",
        )
        count_label.pack(fill=tk.X)

        widgets: tuple[tk.Widget, ...] = (card, cover_label, name_label, count_label)

        def on_click(_event: object, target: Playlist = playlist) -> None:
            self.trigger_shuffle(target)

        def on_enter(_event: object) -> None:
            for widget in widgets:
                widget.configure(bg=COLOR_CARD_HOVER)

        def on_leave(_event: object) -> None:
            for widget in widgets:
                widget.configure(bg=COLOR_CARD)

        for widget in widgets:
            widget.bind("<Button-1>", on_click)
            widget.bind("<Enter>", on_enter)
            widget.bind("<Leave>", on_leave)

        return card

    def _layout_cards(self) -> None:
        if not self._card_frames:
            return
        columns = max(1, self._columns)
        for index, card in enumerate(self._card_frames):
            row, col = divmod(index, columns)
            card.grid(row=row, column=col, padx=8, pady=8, sticky=self._tk.NSEW)
        for col in range(columns):
            self._grid_frame.grid_columnconfigure(col, weight=1)

    def _load_cover_worker(self, playlist_id: str, url: str, generation: int) -> None:
        try:
            raw_bytes = self._fetch_image(url)
            image = _decode_cover(raw_bytes)
        except Exception as exc:
            logger.warning("Could not load cover for %s: %s", playlist_id, exc)
            self._events.put(_CoverFailedEvent(generation=generation))
            return
        self._events.put(
            _CoverLoadedEvent(playlist_id=playlist_id, image=image, generation=generation)
        )

    def trigger_refresh(self) -> None:
        if self._busy or self._client is None:
            return
        self._load_generation += 1
        generation = self._load_generation
        self._set_busy(True)
        self._set_status("Signing in and loading playlists...", tone="accent")
        self._api_executor.submit(self._load_playlists_worker, generation)

    def _on_rate_limit_wait(self, seconds: float, attempt: int, limit: int) -> None:
        self._events.put(
            _StatusEvent(
                text=(
                    f"Rate limited by Spotify. Waiting {int(seconds)}s "
                    f"(retry {attempt} of {limit})..."
                ),
                tone="warn",
            )
        )

    def _load_playlists_worker(self, generation: int) -> None:
        assert self._client is not None
        try:
            playlists = self._client.list_editable_playlists(on_wait=self._on_rate_limit_wait)
        except Exception as exc:
            if self._closed:
                return
            logger.error("Playlist load error: %s", exc)
            self._events.put(_TaskErrorEvent(message=str(exc)))
            return
        self._events.put(_PlaylistsLoadedEvent(playlists=tuple(playlists), generation=generation))

    def trigger_shuffle(self, playlist: Playlist) -> None:
        if self._busy or self._client is None:
            return
        self._set_busy(True)
        self._set_status(f"Reading {playlist.name}...", tone="accent")
        self._api_executor.submit(self._shuffle_worker, playlist)

    def _shuffle_worker(self, playlist: Playlist) -> None:
        assert self._client is not None

        def on_progress(done: int, total: int) -> None:
            self._events.put(
                _StatusEvent(text=f"Shuffling {playlist.name}: {done} of {total}", tone="accent")
            )

        try:
            result = shuffle_playlist(
                self._client,
                playlist,
                self._data_dir,
                rng=self._rng,
                on_progress=on_progress,
                on_wait=self._on_rate_limit_wait,
            )
        except Exception as exc:
            if self._closed:
                return
            logger.error("Shuffle error on %s: %s", playlist.id, exc)
            message = str(exc)
            if has_backup(self._data_dir, playlist.id) and "Restore" not in message:
                message = f"{message} Original order is saved; click Restore above."
            self._events.put(_TaskErrorEvent(message=message))
            return
        self._events.put(_ShuffleDoneEvent(result=result))

    def trigger_restore(self, backup: PlaylistBackup) -> None:
        if self._busy or self._client is None:
            return
        self._set_busy(True)
        self._set_status(f"Restoring {backup.playlist_name}...", tone="warn")
        self._api_executor.submit(self._restore_worker, backup)

    def _restore_worker(self, backup: PlaylistBackup) -> None:
        assert self._client is not None

        def on_progress(done: int, total: int) -> None:
            self._events.put(
                _StatusEvent(
                    text=f"Restoring {backup.playlist_name}: {done} of {total}",
                    tone="warn",
                )
            )

        try:
            restore_backup(
                self._client,
                backup,
                self._data_dir,
                on_progress=on_progress,
                on_wait=self._on_rate_limit_wait,
            )
        except Exception as exc:
            if self._closed:
                return
            logger.error("Restore error on %s: %s", backup.playlist_id, exc)
            self._events.put(_TaskErrorEvent(message=str(exc)))
            return
        self._events.put(_RestoreDoneEvent(playlist_name=backup.playlist_name))

    def _schedule_poll(self) -> None:
        if not self._closed:
            self._after_id = self.root.after(POLL_INTERVAL_MS, self._poll_events)

    def _poll_events(self) -> None:
        if self._closed:
            return
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            self._handle_event(event)
        self._schedule_poll()

    def _handle_event(self, event: _UiEvent) -> None:
        if isinstance(event, _StatusEvent):
            self._set_status(event.text, tone=event.tone)
        elif isinstance(event, _PlaylistsLoadedEvent):
            if event.generation == self._load_generation:
                self._set_busy(False)
                self._render_playlists(event.playlists, event.generation)
        elif isinstance(event, _CoverLoadedEvent):
            if event.generation == self._load_generation:
                self._covers_pending = max(0, self._covers_pending - 1)
                label = self._cover_labels.get(event.playlist_id)
                if label is not None and label.winfo_exists():
                    photo = self._image_tk.PhotoImage(event.image)
                    self._photo_refs[event.playlist_id] = photo
                    label.configure(image=photo)
        elif isinstance(event, _CoverFailedEvent):
            if event.generation == self._load_generation:
                self._covers_pending = max(0, self._covers_pending - 1)
        elif isinstance(event, _ShuffleDoneEvent):
            self._set_busy(False)
            result = event.result
            if result.item_count < 2:
                self._set_status(f"{result.playlist_name} has fewer than 2 items.")
            else:
                self._set_status(
                    f"Shuffled {result.playlist_name} ({_item_count_label(result.item_count)}).",
                    tone="accent",
                )
        elif isinstance(event, _RestoreDoneEvent):
            self._set_busy(False)
            self._set_status(f"Restored {event.playlist_name}.", tone="accent")
        elif isinstance(event, _TaskErrorEvent):
            self._set_busy(False)
            self._set_status(event.message, tone="error")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._client is not None:
            self._client.cancel()
        if self._after_id is not None:
            with contextlib.suppress(self._tk.TclError):
                self.root.after_cancel(self._after_id)
            self._after_id = None
        self._api_executor.shutdown(wait=False, cancel_futures=True)
        self._cover_executor.shutdown(wait=False, cancel_futures=True)
        with contextlib.suppress(self._tk.TclError):
            self.root.destroy()


def build_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog="spotify-shuffle",
        description="Shuffle your Spotify playlists.",
    )


def main(argv: Sequence[str] | None = None) -> int:
    build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    import tkinter as tk

    config_error: str | None = None
    client: SpotifyClient | None = None
    data_dir = default_data_dir()

    try:
        config = load_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        config_error = str(exc)
    else:
        data_dir = config.data_dir
        auth = AuthManager(config.client_id, config.redirect_uri, config.data_dir)
        client = SpotifyClient(auth)

    root = tk.Tk()
    app = ShuffleApp(root, client, data_dir, config_error=config_error)
    try:
        root.mainloop()
    finally:
        app.close()
    return 0
