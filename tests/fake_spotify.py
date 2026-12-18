from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from spotify_shuffle.auth import (
    SCOPES,
    TOKEN_URL,
    AuthManager,
    HttpResponse,
    TokenSet,
    compute_code_challenge,
)
from spotify_shuffle.shuffle import apply_single_move
from spotify_shuffle.spotify import (
    API_BASE_URL,
    ITEMS_PAGE_LIMIT,
    PLAYLIST_PAGE_LIMIT,
    WRITE_BATCH_LIMIT,
    PlaylistEntry,
    SpotifyClient,
)


def json_response(
    status: int,
    payload: object,
    *,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    merged = {"content-type": "application/json"}
    if headers is not None:
        for key, value in headers.items():
            merged[key.lower()] = value
    return HttpResponse(status=status, headers=merged, body=json.dumps(payload).encode("utf-8"))


def error_response(
    status: int,
    message: str,
    *,
    reason: str | None = None,
    retry_after: str | None = None,
) -> HttpResponse:
    error_body: dict[str, object] = {"status": status, "message": message}
    if reason is not None:
        error_body["reason"] = reason
    headers = {"retry-after": retry_after} if retry_after is not None else None
    return json_response(status, {"error": error_body}, headers=headers)


def _noop_sleep(_seconds: float) -> None:
    return


def make_client(
    fake: FakeSpotify,
    data_dir: Path,
    *,
    sleep: Callable[[float], None] | None = _noop_sleep,
) -> SpotifyClient:
    auth = AuthManager(
        client_id="client-1",
        redirect_uri="http://127.0.0.1:8888/callback",
        data_dir=data_dir,
        transport=fake.transport,
        now=lambda: 1000.0,
    )
    auth._save_token(
        TokenSet(
            access_token="tok-1",
            refresh_token="ref-1",
            expires_at=5000.0,
            scope=" ".join(SCOPES),
        )
    )
    return SpotifyClient(auth, transport=fake.transport, sleep=sleep)


@dataclass
class FakePlaylist:
    id: str
    name: str
    owner_id: str
    entries: list[PlaylistEntry] = field(default_factory=list)
    collaborative: bool = False
    image_url: str | None = None
    snapshot_counter: int = 1

    @property
    def snapshot_id(self) -> str:
        return f"snap-{self.id}-{self.snapshot_counter}"


class FakeSpotify:
    def __init__(self, *, user_id: str = "user-1", initial_access_token: str = "tok-1") -> None:
        self.user_id = user_id
        self.playlists: list[FakePlaylist] = []
        self.valid_access_tokens: set[str] = {initial_access_token}
        self.valid_refresh_tokens: set[str] = {"ref-1"}
        self.expected_challenges: dict[str, str] = {}
        self.rotate_refresh_token = False
        self.fail_refresh_invalid_grant = False
        self.token_requests: list[dict[str, str]] = []
        self.token_request_headers: list[dict[str, str]] = []
        self.api_requests: list[tuple[str, str, dict[str, object] | None]] = []
        self.write_count = 0
        self._queued_responses: list[tuple[str | None, HttpResponse]] = []
        self._write_failures: dict[int, HttpResponse] = {}
        self._token_seq = 1

    def add_playlist(
        self,
        playlist_id: str,
        name: str,
        entries: Sequence[PlaylistEntry] = (),
        *,
        owner_id: str | None = None,
        collaborative: bool = False,
        image_url: str | None = None,
    ) -> FakePlaylist:
        playlist = FakePlaylist(
            id=playlist_id,
            name=name,
            owner_id=self.user_id if owner_id is None else owner_id,
            entries=list(entries),
            collaborative=collaborative,
            image_url=image_url,
        )
        self.playlists.append(playlist)
        return playlist

    def get_playlist(self, playlist_id: str) -> FakePlaylist | None:
        for playlist in self.playlists:
            if playlist.id == playlist_id:
                return playlist
        return None

    def queue_response(self, response: HttpResponse, *, method: str | None = None) -> None:
        self._queued_responses.append((method, response))

    def fail_write_at(self, write_number: int, response: HttpResponse) -> None:
        self._write_failures[write_number] = response

    def transport(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> HttpResponse:
        if url == TOKEN_URL:
            return self._handle_token(method, headers, body)
        if url.startswith(API_BASE_URL):
            return self._handle_api(method, url, headers, body)
        return error_response(404, f"Unknown URL: {url}")

    def _next_token_id(self) -> int:
        self._token_seq += 1
        return self._token_seq

    def _handle_token(
        self,
        method: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> HttpResponse:
        if method != "POST":
            return json_response(
                405,
                {"error": "invalid_request", "error_description": "POST only"},
            )
        lower_headers = {k.lower(): v for k, v in headers.items()}
        self.token_request_headers.append(lower_headers)
        if "authorization" in lower_headers:
            return json_response(
                400,
                {
                    "error": "invalid_client",
                    "error_description": "PKCE clients must not send Authorization header",
                },
            )
        parsed = parse_qs((body or b"").decode("utf-8"))
        fields = {key: values[0] for key, values in parsed.items() if values}
        self.token_requests.append(fields)
        if "client_secret" in fields:
            return json_response(
                400,
                {
                    "error": "invalid_client",
                    "error_description": "PKCE clients must not send client_secret",
                },
            )
        grant_type = fields.get("grant_type")
        if grant_type == "authorization_code":
            code = fields.get("code", "")
            verifier = fields.get("code_verifier", "")
            expected = self.expected_challenges.get(code)
            if expected is not None and compute_code_challenge(verifier) != expected:
                return json_response(
                    400,
                    {
                        "error": "invalid_grant",
                        "error_description": "PKCE code_verifier mismatch",
                    },
                )
            seq = self._next_token_id()
            access = f"tok-{seq}"
            refresh = f"ref-{seq}"
            self.valid_access_tokens.add(access)
            self.valid_refresh_tokens.add(refresh)
            return json_response(
                200,
                {
                    "access_token": access,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": refresh,
                    "scope": " ".join(SCOPES),
                },
            )
        if grant_type == "refresh_token":
            if self.fail_refresh_invalid_grant:
                self.fail_refresh_invalid_grant = False
                return json_response(
                    400,
                    {
                        "error": "invalid_grant",
                        "error_description": "Refresh token expired",
                    },
                )
            old_refresh = fields.get("refresh_token", "")
            if old_refresh not in self.valid_refresh_tokens:
                return json_response(
                    400,
                    {
                        "error": "invalid_grant",
                        "error_description": "Unknown refresh token",
                    },
                )
            seq = self._next_token_id()
            access = f"tok-{seq}"
            self.valid_access_tokens.add(access)
            payload: dict[str, object] = {
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": " ".join(SCOPES),
            }
            if self.rotate_refresh_token:
                self.valid_refresh_tokens.discard(old_refresh)
                new_refresh = f"ref-{seq}"
                self.valid_refresh_tokens.add(new_refresh)
                payload["refresh_token"] = new_refresh
            return json_response(200, payload)
        return json_response(
            400,
            {"error": "unsupported_grant_type", "error_description": str(grant_type)},
        )

    def _pop_queued_response(self, method: str) -> HttpResponse | None:
        for index, (wanted_method, response) in enumerate(self._queued_responses):
            if wanted_method is None or wanted_method == method:
                self._queued_responses.pop(index)
                return response
        return None

    def _handle_api(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> HttpResponse:
        lower_headers = {k.lower(): v for k, v in headers.items()}
        auth_header = lower_headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return error_response(401, "No token provided")
        token = auth_header[len("Bearer ") :]
        if token not in self.valid_access_tokens:
            return error_response(401, "The access token expired")

        parsed = urlsplit(url)
        path = parsed.path.removeprefix("/v1")
        query = parse_qs(parsed.query)
        decoded_body: object | None = None
        if body:
            try:
                decoded_body = json.loads(body.decode("utf-8"))
            except ValueError:
                return error_response(400, "Malformed JSON body")
        self.api_requests.append(
            (method, path, decoded_body if isinstance(decoded_body, dict) else None)
        )

        queued = self._pop_queued_response(method)
        if queued is not None:
            return queued

        if method == "GET" and path == "/me":
            return json_response(200, {"id": self.user_id})

        if method == "GET" and path == "/me/playlists":
            return self._handle_list_playlists(query)

        parts = [part for part in path.split("/") if part]
        if len(parts) == 3 and parts[0] == "playlists" and parts[2] == "items":
            playlist_id = parts[1]
            if method == "GET":
                return self._handle_get_items(playlist_id, query)
            if method in ("PUT", "POST"):
                self.write_count += 1
                scripted = self._write_failures.pop(self.write_count, None)
                if scripted is not None:
                    return scripted
                if method == "PUT":
                    return self._handle_put_items(playlist_id, decoded_body)
                return self._handle_post_items(playlist_id, decoded_body)

        return error_response(404, f"Endpoint not found: {method} {path}")

    def _handle_list_playlists(self, query: Mapping[str, list[str]]) -> HttpResponse:
        limit = int(query.get("limit", ["20"])[0])
        offset = int(query.get("offset", ["0"])[0])
        if limit < 1 or limit > PLAYLIST_PAGE_LIMIT:
            return error_response(400, f"limit must be between 1 and {PLAYLIST_PAGE_LIMIT}")
        page = self.playlists[offset : offset + limit]
        items = [
            {
                "id": pl.id,
                "name": pl.name,
                "owner": {"id": pl.owner_id},
                "collaborative": pl.collaborative,
                "snapshot_id": pl.snapshot_id,
                "images": [{"url": pl.image_url}] if pl.image_url is not None else [],
                "items": {"total": len(pl.entries)},
            }
            for pl in page
        ]
        next_offset = offset + limit
        next_url = (
            f"{API_BASE_URL}/me/playlists?{urlencode({'limit': limit, 'offset': next_offset})}"
            if next_offset < len(self.playlists)
            else None
        )
        return json_response(
            200,
            {
                "items": items,
                "total": len(self.playlists),
                "limit": limit,
                "offset": offset,
                "next": next_url,
            },
        )

    def _handle_get_items(
        self,
        playlist_id: str,
        query: Mapping[str, list[str]],
    ) -> HttpResponse:
        playlist = self.get_playlist(playlist_id)
        if playlist is None:
            return error_response(404, "Playlist not found")
        limit = int(query.get("limit", [str(ITEMS_PAGE_LIMIT)])[0])
        offset = int(query.get("offset", ["0"])[0])
        if limit < 1 or limit > ITEMS_PAGE_LIMIT:
            return error_response(400, f"limit must be between 1 and {ITEMS_PAGE_LIMIT}")
        additional_raw = query.get("additional_types", ["track"])[0]
        additional = {part.strip() for part in additional_raw.split(",") if part.strip()}

        page = playlist.entries[offset : offset + limit]
        items: list[dict[str, object]] = []
        for entry in page:
            if (
                entry.uri is not None
                and entry.uri.startswith("spotify:episode:")
                and "episode" not in additional
            ):
                items.append({"is_local": False, "item": None})
                continue
            item_obj = {"uri": entry.uri} if entry.uri is not None else None
            items.append({"is_local": entry.is_local, "item": item_obj})

        next_offset = offset + limit
        next_query = urlencode(
            {"limit": limit, "offset": next_offset, "additional_types": additional_raw}
        )
        next_url = (
            f"{API_BASE_URL}/playlists/{playlist_id}/items?{next_query}"
            if next_offset < len(playlist.entries)
            else None
        )
        return json_response(
            200,
            {
                "items": items,
                "total": len(playlist.entries),
                "limit": limit,
                "offset": offset,
                "next": next_url,
            },
        )

    def _validate_write_uris(self, raw_uris: object) -> list[PlaylistEntry] | HttpResponse:
        if not isinstance(raw_uris, list):
            return error_response(400, "uris must be a JSON array")
        if len(raw_uris) > WRITE_BATCH_LIMIT:
            return error_response(400, f"At most {WRITE_BATCH_LIMIT} URIs allowed per request")
        entries: list[PlaylistEntry] = []
        for raw_uri in raw_uris:
            if not isinstance(raw_uri, str) or not (
                raw_uri.startswith("spotify:track:") or raw_uri.startswith("spotify:episode:")
            ):
                return error_response(400, f"Unsupported URI for replace or add: {raw_uri!r}")
            entries.append(PlaylistEntry(uri=raw_uri, is_local=False))
        return entries

    def _handle_put_items(self, playlist_id: str, body: object | None) -> HttpResponse:
        playlist = self.get_playlist(playlist_id)
        if playlist is None:
            return error_response(404, "Playlist not found")
        if not isinstance(body, dict):
            return error_response(400, "PUT body must be a JSON object")
        has_uris = "uris" in body
        has_reorder = "range_start" in body or "insert_before" in body
        if has_uris and has_reorder:
            return error_response(400, "Cannot combine uris and reorder fields")
        if has_uris:
            validated = self._validate_write_uris(body["uris"])
            if isinstance(validated, HttpResponse):
                return validated
            playlist.entries = validated
            playlist.snapshot_counter += 1
            return json_response(200, {"snapshot_id": playlist.snapshot_id})
        if has_reorder:
            snapshot_id = body.get("snapshot_id")
            if snapshot_id is not None and snapshot_id != playlist.snapshot_id:
                return error_response(400, "Invalid snapshot_id")
            range_start = body.get("range_start")
            insert_before = body.get("insert_before")
            range_length = body.get("range_length", 1)
            if (
                not isinstance(range_start, int)
                or not isinstance(insert_before, int)
                or not isinstance(range_length, int)
                or range_length != 1
            ):
                return error_response(400, "Invalid reorder parameters")
            try:
                playlist.entries = apply_single_move(playlist.entries, range_start, insert_before)
            except ValueError as exc:
                return error_response(400, str(exc))
            playlist.snapshot_counter += 1
            return json_response(200, {"snapshot_id": playlist.snapshot_id})
        return error_response(400, "Missing uris or reorder fields")

    def _handle_post_items(self, playlist_id: str, body: object | None) -> HttpResponse:
        playlist = self.get_playlist(playlist_id)
        if playlist is None:
            return error_response(404, "Playlist not found")
        if not isinstance(body, dict) or "uris" not in body:
            return error_response(400, "POST body must be a JSON object with uris")
        validated = self._validate_write_uris(body["uris"])
        if isinstance(validated, HttpResponse):
            return validated
        playlist.entries.extend(validated)
        playlist.snapshot_counter += 1
        return json_response(201, {"snapshot_id": playlist.snapshot_id})
