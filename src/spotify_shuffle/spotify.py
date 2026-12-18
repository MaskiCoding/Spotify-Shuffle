from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from spotify_shuffle.auth import AuthManager, HttpResponse, Transport, urllib_transport

API_BASE_URL = "https://api.spotify.com/v1"
PLAYLIST_PAGE_LIMIT = 50
ITEMS_PAGE_LIMIT = 100
WRITE_BATCH_LIMIT = 100
MAX_RATE_LIMIT_RETRIES = 4
DEFAULT_RETRY_AFTER_SECONDS = 1.0
MAX_RETRY_AFTER_SECONDS = 30.0

logger = logging.getLogger(__name__)

type WaitCallback = Callable[[float, int, int], None]


class SpotifyApiError(Exception):
    pass


class QuotaExceededError(SpotifyApiError):
    pass


class RateLimitError(SpotifyApiError):
    pass


class ForbiddenError(SpotifyApiError):
    pass


@dataclass(frozen=True, slots=True)
class Playlist:
    id: str
    name: str
    item_count: int
    image_url: str | None


@dataclass(frozen=True, slots=True)
class PlaylistEntry:
    uri: str | None
    is_local: bool

    @property
    def is_writable(self) -> bool:
        return (
            not self.is_local
            and self.uri is not None
            and (self.uri.startswith("spotify:track:") or self.uri.startswith("spotify:episode:"))
        )


def _parse_api_error(response: HttpResponse) -> tuple[str, str]:
    text = response.body.decode("utf-8", errors="replace").strip()
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        return text or "empty response", ""
    if isinstance(payload, dict):
        error_obj = payload.get("error")
        if isinstance(error_obj, dict):
            message = str(error_obj.get("message") or text or "unknown error")
            reason = str(error_obj.get("reason") or "")
            return message, reason
        if isinstance(error_obj, str):
            return error_obj, ""
    return text or "unknown error", ""


def _parse_retry_after(headers: Mapping[str, str]) -> float:
    raw = headers.get("retry-after", "").strip()
    if not raw:
        return DEFAULT_RETRY_AFTER_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        return DEFAULT_RETRY_AFTER_SECONDS
    return seconds if math.isfinite(seconds) and seconds > 0 else DEFAULT_RETRY_AFTER_SECONDS


class SpotifyClient:
    def __init__(
        self,
        auth: AuthManager,
        *,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._auth = auth
        self._transport = transport
        self._stop_event = threading.Event()
        self._sleep = self._wait if sleep is None else sleep

    def cancel(self) -> None:
        self._stop_event.set()
        self._auth.cancel()

    def _wait(self, seconds: float) -> None:
        self._stop_event.wait(seconds)

    def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        query: Mapping[str, str | int] | None = None,
        json_body: object | None = None,
        on_wait: WaitCallback | None = None,
    ) -> dict[str, Any]:
        if path_or_url.startswith(("http://", "https://")):
            url = path_or_url
        else:
            url = f"{API_BASE_URL}{path_or_url}"
        if query:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}{urlencode(query)}"

        body: bytes | None = None
        base_headers: dict[str, str] = {"Accept": "application/json"}
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            base_headers["Content-Type"] = "application/json"

        if self._stop_event.is_set():
            raise SpotifyApiError("Request cancelled.")
        token = self._auth.get_access_token()
        refreshed = False
        rate_limit_attempts = 0

        while True:
            if self._stop_event.is_set():
                raise SpotifyApiError("Request cancelled.")
            headers = {**base_headers, "Authorization": f"Bearer {token}"}
            try:
                response = self._transport(method, url, headers, body)
            except OSError as exc:
                message = f"Spotify network error on {method} {url}: {exc}"
                logger.error(message)
                raise SpotifyApiError(message) from exc

            if 200 <= response.status < 300:
                if not response.body:
                    return {}
                try:
                    decoded = json.loads(response.body.decode("utf-8"))
                except ValueError as exc:
                    message = f"Spotify API returned invalid JSON (HTTP {response.status})."
                    logger.error(message)
                    raise SpotifyApiError(message) from exc
                return decoded if isinstance(decoded, dict) else {}

            if response.status == 401 and not refreshed:
                token = self._auth.get_access_token(force_refresh=True)
                refreshed = True
                continue

            upstream, reason = _parse_api_error(response)

            if response.status == 429:
                retry_after = _parse_retry_after(response.headers)
                if reason == "QUOTA_EXCEEDED":
                    message = (
                        f"Spotify API HTTP 429 (QUOTA_EXCEEDED): {upstream}. "
                        f"Wait {int(retry_after)}s before trying again."
                    )
                    logger.error(message)
                    raise QuotaExceededError(message)
                if retry_after > MAX_RETRY_AFTER_SECONDS:
                    message = (
                        f"Spotify API HTTP 429: {upstream}. "
                        f"Retry-After {int(retry_after)}s exceeds "
                        f"{int(MAX_RETRY_AFTER_SECONDS)}s limit."
                    )
                    logger.error(message)
                    raise RateLimitError(message)
                if rate_limit_attempts >= MAX_RATE_LIMIT_RETRIES:
                    message = (
                        f"Spotify API HTTP 429 after {MAX_RATE_LIMIT_RETRIES} retries: {upstream}"
                    )
                    logger.error(message)
                    raise RateLimitError(message)
                rate_limit_attempts += 1
                if on_wait is not None:
                    on_wait(retry_after, rate_limit_attempts, MAX_RATE_LIMIT_RETRIES)
                self._sleep(retry_after)
                if self._stop_event.is_set():
                    raise SpotifyApiError("Request cancelled.")
                continue

            if response.status == 403:
                message = (
                    f"Spotify API HTTP 403: {upstream}. "
                    "Personal tier apps require the app owner to have Spotify Premium, "
                    "and other users must be added to the app allowlist in the Spotify "
                    "Developer Dashboard."
                )
                logger.error(message)
                raise ForbiddenError(message)

            message = f"Spotify API HTTP {response.status}: {upstream}"
            logger.error(message)
            raise SpotifyApiError(message)

    def get_current_user_id(self, *, on_wait: WaitCallback | None = None) -> str:
        data = self._request("GET", "/me", on_wait=on_wait)
        return str(data["id"])

    def list_editable_playlists(self, *, on_wait: WaitCallback | None = None) -> list[Playlist]:
        user_id = self.get_current_user_id(on_wait=on_wait)
        playlists: list[Playlist] = []
        next_url: str | None = "/me/playlists"
        query: Mapping[str, str | int] | None = {"limit": PLAYLIST_PAGE_LIMIT}

        while next_url is not None:
            page = self._request("GET", next_url, query=query, on_wait=on_wait)
            query = None
            for raw in page.get("items") or []:
                if not isinstance(raw, dict):
                    continue
                owner = raw.get("owner")
                owner_id = str(owner.get("id", "")) if isinstance(owner, dict) else ""
                collaborative = bool(raw.get("collaborative", False))
                if owner_id != user_id and not collaborative:
                    continue
                items_meta = raw.get("items")
                if not isinstance(items_meta, dict):
                    items_meta = raw.get("tracks")
                item_count = int(items_meta.get("total", 0)) if isinstance(items_meta, dict) else 0
                images = raw.get("images") or []
                first_image = images[0] if images and isinstance(images[0], dict) else None
                raw_url = first_image.get("url") if first_image is not None else None
                image_url = str(raw_url) if raw_url else None
                playlists.append(
                    Playlist(
                        id=str(raw["id"]),
                        name=str(raw.get("name", "")),
                        item_count=item_count,
                        image_url=image_url,
                    )
                )
            raw_next = page.get("next")
            next_url = str(raw_next) if raw_next else None

        return playlists

    def get_playlist_items(
        self,
        playlist_id: str,
        *,
        on_wait: WaitCallback | None = None,
    ) -> list[PlaylistEntry]:
        entries: list[PlaylistEntry] = []
        next_url: str | None = f"/playlists/{playlist_id}/items"
        query: Mapping[str, str | int] | None = {
            "limit": ITEMS_PAGE_LIMIT,
            "additional_types": "track,episode",
        }

        while next_url is not None:
            page = self._request("GET", next_url, query=query, on_wait=on_wait)
            query = None
            for raw in page.get("items") or []:
                if not isinstance(raw, dict):
                    continue
                is_local = bool(raw.get("is_local", False))
                inner = raw.get("item")
                uri = str(inner["uri"]) if isinstance(inner, dict) and inner.get("uri") else None
                if uri is not None and uri.startswith("spotify:local:"):
                    is_local = True
                entries.append(PlaylistEntry(uri=uri, is_local=is_local))
            raw_next = page.get("next")
            next_url = str(raw_next) if raw_next else None

        return entries

    def replace_playlist_items(
        self,
        playlist_id: str,
        uris: Sequence[str],
        *,
        on_wait: WaitCallback | None = None,
    ) -> str:
        data = self._request(
            "PUT",
            f"/playlists/{playlist_id}/items",
            json_body={"uris": list(uris)},
            on_wait=on_wait,
        )
        return str(data.get("snapshot_id", ""))

    def add_playlist_items(
        self,
        playlist_id: str,
        uris: Sequence[str],
        *,
        on_wait: WaitCallback | None = None,
    ) -> str:
        data = self._request(
            "POST",
            f"/playlists/{playlist_id}/items",
            json_body={"uris": list(uris)},
            on_wait=on_wait,
        )
        return str(data.get("snapshot_id", ""))

    def reorder_playlist_items(
        self,
        playlist_id: str,
        *,
        range_start: int,
        insert_before: int,
        snapshot_id: str | None = None,
        on_wait: WaitCallback | None = None,
    ) -> str:
        body: dict[str, object] = {
            "range_start": range_start,
            "range_length": 1,
            "insert_before": insert_before,
        }
        if snapshot_id is not None:
            body["snapshot_id"] = snapshot_id
        data = self._request(
            "PUT",
            f"/playlists/{playlist_id}/items",
            json_body=body,
            on_wait=on_wait,
        )
        return str(data.get("snapshot_id", ""))
