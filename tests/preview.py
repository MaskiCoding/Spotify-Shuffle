from __future__ import annotations

import io
import random
import sys
import tempfile
import time
import tkinter as tk
from pathlib import Path

from PIL import Image, ImageDraw, ImageGrab

from spotify_shuffle.app import ShuffleApp
from spotify_shuffle.spotify import PlaylistEntry
from tests.fake_spotify import FakeSpotify, make_client

DEMO_COVERS: tuple[tuple[str, tuple[int, int, int], tuple[int, int, int]], ...] = (
    ("https://preview.local/1.png", (29, 185, 84), (16, 84, 42)),
    ("https://preview.local/2.png", (59, 130, 246), (30, 58, 138)),
    ("https://preview.local/3.png", (245, 158, 11), (146, 64, 14)),
    ("https://preview.local/4.png", (236, 72, 153), (131, 24, 67)),
    ("https://preview.local/5.png", (139, 92, 246), (76, 29, 149)),
    ("https://preview.local/6.png", (20, 184, 166), (17, 94, 89)),
    ("https://preview.local/7.png", (239, 68, 68), (127, 29, 29)),
)


def make_cover(url: str) -> bytes:
    top, bottom = (45, 45, 45), (24, 24, 24)
    for key, start, end in DEMO_COVERS:
        if key == url:
            top, bottom = start, end
            break
    size = 160
    image = Image.new("RGB", (size, size), top)
    draw = ImageDraw.Draw(image)
    for y in range(size):
        ratio = y / (size - 1)
        color = (
            int(top[0] * (1 - ratio) + bottom[0] * ratio),
            int(top[1] * (1 - ratio) + bottom[1] * ratio),
            int(top[2] * (1 - ratio) + bottom[2] * ratio),
        )
        draw.line([(0, y), (size, y)], fill=color)
    draw.ellipse((32, 32, 128, 128), outline=(255, 255, 255), width=4)
    draw.polygon([(70, 58), (70, 102), (108, 80)], fill=(255, 255, 255))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def build_demo_fake() -> FakeSpotify:
    fake = FakeSpotify(user_id="demo-user")
    specs: tuple[tuple[str, str, int, str | None], ...] = (
        ("pl-1", "Late Night Focus", 148, DEMO_COVERS[0][0]),
        ("pl-2", "Morning Run", 64, DEMO_COVERS[1][0]),
        ("pl-3", "Road Trip Classics", 250, DEMO_COVERS[2][0]),
        ("pl-4", "Synthwave Drive", 92, DEMO_COVERS[3][0]),
        ("pl-5", "Podcast Queue", 19, DEMO_COVERS[4][0]),
        ("pl-6", "Indie Discoveries", 115, DEMO_COVERS[5][0]),
        ("pl-7", "Local Archive", 42, DEMO_COVERS[6][0]),
        ("pl-8", "Fresh Finds", 27, None),
    )
    for pid, name, count, cover in specs:
        entries = [
            PlaylistEntry(uri=f"spotify:track:{pid}-{i}", is_local=False) for i in range(count)
        ]
        if pid == "pl-7":
            entries[0] = PlaylistEntry(uri="spotify:local:artist:album:demo:180", is_local=True)
        fake.add_playlist(pid, name, entries, image_url=cover)
    return fake


def run(out_path: str | None) -> int:
    fake = build_demo_fake()
    with tempfile.TemporaryDirectory(prefix="spotify-shuffle-preview-") as tmp:
        data_dir = Path(tmp)
        client = make_client(fake, data_dir)
        root = tk.Tk()
        app = ShuffleApp(
            root,
            client,
            data_dir,
            fetch_image=make_cover,
            rng=random.Random(2026),
        )
        try:
            if out_path is None:
                root.mainloop()
                return 0
            root.geometry("840x620+80+80")
            root.attributes("-topmost", True)
            root.lift()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                root.update()
                if len(app.playlists) == 8 and app.covers_pending == 0 and not app.is_busy:
                    break
                time.sleep(0.02)
            root.update_idletasks()
            root.update()
            time.sleep(0.15)
            root.update()
            x = root.winfo_rootx()
            y = root.winfo_rooty()
            w = root.winfo_width()
            h = root.winfo_height()
            shot = ImageGrab.grab(bbox=(x, y, x + w, y + h))
            dest = Path(out_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shot.save(dest)
            print(f"preview saved: {dest}")
            return 0
        finally:
            app.close()


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else None
    raise SystemExit(run(target))
