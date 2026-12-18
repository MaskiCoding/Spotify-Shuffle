from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from spotify_shuffle.config import HTTP_TIMEOUT_SECONDS, validate_redirect_uri

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES: tuple[str, ...] = (
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-public",
    "playlist-modify-private",
)
TOKEN_REFRESH_MARGIN_SECONDS = 60.0
DEFAULT_CALLBACK_TIMEOUT_SECONDS = 180.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


type Transport = Callable[[str, str, Mapping[str, str], bytes | None], HttpResponse]


class AuthError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class TokenSet:
    access_token: str
    refresh_token: str
    expires_at: float
    scope: str


def urllib_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
) -> HttpResponse:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            return HttpResponse(status=response.status, headers=resp_headers, body=response.read())
    except urllib.error.HTTPError as err:
        resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return HttpResponse(status=err.code, headers=resp_headers, body=err.read())


def write_private_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
    data = json.dumps(payload, indent=2).encode("utf-8")
    tmp_path = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(tmp_path, flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def generate_code_verifier() -> str:
    return secrets.token_urlsafe(64)


def compute_code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def format_redirect_uri(host: str, port: int, path: str) -> str:
    host_part = f"[{host}]" if ":" in host else host
    return f"http://{host_part}:{port}{path}"


def _parse_token_error(response: HttpResponse) -> tuple[str, str]:
    text = response.body.decode("utf-8", errors="replace").strip()
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        return "", text or "empty response"
    if not isinstance(payload, dict):
        return "", text or "unexpected response"
    error = str(payload.get("error") or "")
    description = str(payload.get("error_description") or "")
    return error, description


def _format_token_error(status: int, error: str, description: str) -> str:
    if error and description:
        detail = f"{error}: {description}"
    else:
        detail = error or description or "unknown error"
    return f"Spotify token request returned HTTP {status} ({detail})."


class _CallbackServer(HTTPServer):
    def __init__(
        self,
        host: str,
        port: int,
        callback_path: str,
        expected_state: str,
    ) -> None:
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.callback_path = callback_path
        self.expected_state = expected_state
        self.auth_code: str | None = None
        self.auth_error: str | None = None
        self.done = False
        super().__init__((host, port), _CallbackHandler)


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_body(self, status: int, content_type: str, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != self.server.callback_path:
            self._send_body(404, "text/plain; charset=utf-8", "Not found")
            return
        params = parse_qs(parsed.query)
        got_state = params.get("state", [""])[0]
        if not got_state or not secrets.compare_digest(got_state, self.server.expected_state):
            self._send_body(400, "text/plain; charset=utf-8", "Sign-in state did not match.")
            return
        if "error" in params:
            self.server.auth_error = params["error"][0]
            self.server.done = True
            self._send_body(
                200,
                "text/html; charset=utf-8",
                "<!doctype html><html><body><h1>Sign-in cancelled</h1>"
                "<p>You can close this tab and return to Spotify Shuffle.</p></body></html>",
            )
            return
        code = params.get("code", [""])[0]
        if not code:
            self._send_body(400, "text/plain; charset=utf-8", "Missing authorization code.")
            return
        self.server.auth_code = code
        self.server.done = True
        self._send_body(
            200,
            "text/html; charset=utf-8",
            "<!doctype html><html><body><h1>Signed in</h1>"
            "<p>You can close this tab and return to Spotify Shuffle.</p></body></html>",
        )


class AuthManager:
    def __init__(
        self,
        client_id: str,
        redirect_uri: str,
        data_dir: Path,
        *,
        transport: Transport = urllib_transport,
        open_browser: Callable[[str], object] = webbrowser.open,
        now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        callback_timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS,
    ) -> None:
        self._client_id = client_id
        self._host, self._port, self._path = validate_redirect_uri(redirect_uri)
        self._data_dir = data_dir
        self._transport = transport
        self._open_browser = open_browser
        self._now = now
        self._monotonic = monotonic
        self._callback_timeout = callback_timeout
        self._stop_event = threading.Event()

    def cancel(self) -> None:
        self._stop_event.set()

    @property
    def token_path(self) -> Path:
        return self._data_dir / "token.json"

    def load_cached_token(self) -> TokenSet | None:
        if not self.token_path.is_file():
            return None
        try:
            raw = json.loads(self.token_path.read_text(encoding="utf-8"))
            return TokenSet(
                access_token=str(raw["access_token"]),
                refresh_token=str(raw["refresh_token"]),
                expires_at=float(raw["expires_at"]),
                scope=str(raw.get("scope", "")),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Clearing unreadable token cache %s: %s", self.token_path, exc)
            self.clear_token_cache()
            return None

    def clear_token_cache(self) -> None:
        self.token_path.unlink(missing_ok=True)

    def _save_token(self, token: TokenSet) -> None:
        write_private_json(
            self.token_path,
            {
                "access_token": token.access_token,
                "refresh_token": token.refresh_token,
                "expires_at": token.expires_at,
                "scope": token.scope,
            },
        )

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        if self._stop_event.is_set():
            raise AuthError("Spotify sign-in cancelled.")
        cached = self.load_cached_token()
        if (
            cached is not None
            and not force_refresh
            and self._now() < cached.expires_at - TOKEN_REFRESH_MARGIN_SECONDS
        ):
            return cached.access_token
        if cached is not None and cached.refresh_token:
            refreshed = self._refresh_token(cached)
            if refreshed is not None:
                return refreshed.access_token
        return self.authorize().access_token

    def authorize(self) -> TokenSet:
        if self._stop_event.is_set():
            raise AuthError("Spotify sign-in cancelled.")
        verifier = generate_code_verifier()
        challenge = compute_code_challenge(verifier)
        state = secrets.token_urlsafe(32)
        actual_redirect_uri = format_redirect_uri(self._host, self._port, self._path)
        server = _CallbackServer(self._host, self._port, self._path, state)
        try:
            query = urlencode(
                {
                    "client_id": self._client_id,
                    "response_type": "code",
                    "redirect_uri": actual_redirect_uri,
                    "scope": " ".join(SCOPES),
                    "state": state,
                    "code_challenge_method": "S256",
                    "code_challenge": challenge,
                }
            )
            self._open_browser(f"{AUTHORIZE_URL}?{query}")
            deadline = self._monotonic() + self._callback_timeout
            while not server.done and not self._stop_event.is_set():
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    break
                server.timeout = min(0.1, remaining)
                server.handle_request()
        finally:
            server.server_close()

        if self._stop_event.is_set():
            raise AuthError("Spotify sign-in cancelled.")

        if server.auth_error:
            message = f"Spotify sign-in returned error: {server.auth_error}."
            logger.error(message)
            raise AuthError(message)
        if not server.auth_code:
            message = "Spotify sign-in timed out before the browser returned."
            logger.error(message)
            raise AuthError(message)

        response = self._post_token(
            {
                "grant_type": "authorization_code",
                "code": server.auth_code,
                "redirect_uri": actual_redirect_uri,
                "client_id": self._client_id,
                "code_verifier": verifier,
            }
        )
        token = self._decode_token_response(response, fallback_refresh_token="")
        self._save_token(token)
        return token

    def _refresh_token(self, cached: TokenSet) -> TokenSet | None:
        response = self._post_token(
            {
                "grant_type": "refresh_token",
                "refresh_token": cached.refresh_token,
                "client_id": self._client_id,
            }
        )
        if response.status == 400:
            error, description = _parse_token_error(response)
            if error == "invalid_grant":
                logger.warning(
                    "Spotify token refresh returned HTTP 400 (invalid_grant: %s); signing in again",
                    description,
                )
                self.clear_token_cache()
                return None
        token = self._decode_token_response(response, fallback_refresh_token=cached.refresh_token)
        self._save_token(token)
        return token

    def _post_token(self, fields: Mapping[str, str]) -> HttpResponse:
        body = urlencode(fields).encode("utf-8")
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        try:
            return self._transport("POST", TOKEN_URL, headers, body)
        except OSError as exc:
            message = f"Could not reach Spotify token endpoint: {exc}"
            logger.error(message)
            raise AuthError(message) from exc

    def _decode_token_response(
        self,
        response: HttpResponse,
        *,
        fallback_refresh_token: str,
    ) -> TokenSet:
        if not (200 <= response.status < 300):
            error, description = _parse_token_error(response)
            message = _format_token_error(response.status, error, description)
            logger.error(message)
            raise AuthError(message)
        try:
            payload = json.loads(response.body.decode("utf-8"))
            access_token = str(payload["access_token"])
            expires_in = float(payload.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as exc:
            message = f"Spotify token endpoint returned malformed JSON (HTTP {response.status})."
            logger.error(message)
            raise AuthError(message) from exc
        refresh_token = str(payload.get("refresh_token") or fallback_refresh_token)
        scope = str(payload.get("scope") or " ".join(SCOPES))
        return TokenSet(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=self._now() + expires_in,
            scope=scope,
        )
