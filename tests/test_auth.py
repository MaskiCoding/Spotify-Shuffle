from __future__ import annotations

import logging
import os
import socket
import stat
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from spotify_shuffle.auth import (
    SCOPES,
    AuthError,
    AuthManager,
    HttpResponse,
    TokenSet,
    compute_code_challenge,
)
from spotify_shuffle.config import ConfigError
from tests.fake_spotify import FakeSpotify, json_response


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get_status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5.0) as response:
            return int(response.status)
    except urllib.error.HTTPError as err:
        return int(err.code)


def test_pkce_flow_verifies_challenge_state_scopes_and_permissions(tmp_path: Path) -> None:
    fake = FakeSpotify()
    observed_statuses: dict[str, int] = {}
    captured_auth_params: dict[str, str] = {}
    callback_threads: list[threading.Thread] = []

    def open_browser(auth_url: str) -> None:
        parsed = urlsplit(auth_url)
        params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        captured_auth_params.update(params)
        fake.expected_challenges["good-code"] = params["code_challenge"]
        redirect = urlsplit(params["redirect_uri"])
        base = f"{redirect.scheme}://{redirect.netloc}"

        def drive_callback() -> None:
            observed_statuses["favicon"] = _http_get_status(f"{base}/favicon.ico")
            bad_query = urlencode({"code": "bad-code", "state": "wrong-state"})
            observed_statuses["bad_state"] = _http_get_status(f"{base}{redirect.path}?{bad_query}")
            good_query = urlencode({"code": "good-code", "state": params["state"]})
            observed_statuses["good"] = _http_get_status(f"{base}{redirect.path}?{good_query}")

        thread = threading.Thread(target=drive_callback, daemon=True)
        callback_threads.append(thread)
        thread.start()

    port = _free_loopback_port()
    auth = AuthManager(
        client_id="client-xyz",
        redirect_uri=f"http://127.0.0.1:{port}/callback",
        data_dir=tmp_path / "state",
        transport=fake.transport,
        open_browser=open_browser,
        now=lambda: 1000.0,
        callback_timeout=5.0,
    )

    access_token = auth.get_access_token()
    for thread in callback_threads:
        thread.join(timeout=5.0)

    assert access_token.startswith("tok-")
    assert observed_statuses == {"favicon": 404, "bad_state": 400, "good": 200}
    assert captured_auth_params["code_challenge_method"] == "S256"
    assert captured_auth_params["scope"] == " ".join(SCOPES)
    assert len(fake.token_requests) == 1
    token_form = fake.token_requests[0]
    assert token_form["code"] == "good-code"
    assert token_form["client_id"] == "client-xyz"
    assert "client_secret" not in token_form
    assert "authorization" not in fake.token_request_headers[0]
    assert (
        compute_code_challenge(token_form["code_verifier"])
        == captured_auth_params["code_challenge"]
    )
    if os.name == "posix":
        dir_mode = stat.S_IMODE(auth.token_path.parent.stat().st_mode)
        file_mode = stat.S_IMODE(auth.token_path.stat().st_mode)
        assert dir_mode == 0o700
        assert file_mode == 0o600


def test_auth_manager_rejects_localhost_redirect(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="localhost"):
        AuthManager(
            client_id="client-xyz",
            redirect_uri="http://localhost:8888/callback",
            data_dir=tmp_path,
        )


def test_refresh_stores_rotated_refresh_token(tmp_path: Path) -> None:
    fake = FakeSpotify()
    fake.rotate_refresh_token = True
    clock = [1000.0]

    auth = AuthManager(
        client_id="client-xyz",
        redirect_uri="http://127.0.0.1:8888/callback",
        data_dir=tmp_path,
        transport=fake.transport,
        now=lambda: clock[0],
    )
    auth._save_token(
        TokenSet(
            access_token="tok-1",
            refresh_token="ref-1",
            expires_at=1030.0,
            scope=" ".join(SCOPES),
        )
    )

    new_access = auth.get_access_token()
    cached = auth.load_cached_token()

    assert new_access != "tok-1"
    assert cached is not None
    assert cached.refresh_token != "ref-1"
    assert cached.refresh_token in fake.valid_refresh_tokens
    assert "client_secret" not in fake.token_requests[0]


def test_invalid_grant_on_refresh_clears_cache_and_reauthorizes(tmp_path: Path) -> None:
    fake = FakeSpotify()
    fake.fail_refresh_invalid_grant = True
    browser_calls = 0
    callback_threads: list[threading.Thread] = []

    def open_browser(auth_url: str) -> None:
        nonlocal browser_calls
        browser_calls += 1
        params = {key: values[0] for key, values in parse_qs(urlsplit(auth_url).query).items()}
        fake.expected_challenges["reauth-code"] = params["code_challenge"]
        callback_query = urlencode({"code": "reauth-code", "state": params["state"]})
        callback_url = f"{params['redirect_uri']}?{callback_query}"
        thread = threading.Thread(
            target=_http_get_status,
            args=(callback_url,),
            daemon=True,
        )
        callback_threads.append(thread)
        thread.start()

    port = _free_loopback_port()
    auth = AuthManager(
        client_id="client-xyz",
        redirect_uri=f"http://127.0.0.1:{port}/callback",
        data_dir=tmp_path,
        transport=fake.transport,
        open_browser=open_browser,
        now=lambda: 2000.0,
        callback_timeout=5.0,
    )
    auth._save_token(
        TokenSet(
            access_token="expired-tok",
            refresh_token="expired-ref",
            expires_at=1500.0,
            scope=" ".join(SCOPES),
        )
    )

    new_access = auth.get_access_token()
    for thread in callback_threads:
        thread.join(timeout=5.0)

    assert browser_calls == 1
    assert new_access in fake.valid_access_tokens
    assert [req["grant_type"] for req in fake.token_requests] == [
        "refresh_token",
        "authorization_code",
    ]


def test_token_error_includes_status_upstream_message_and_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing_transport(
        _method: str,
        _url: str,
        _headers: Mapping[str, str],
        _body: bytes | None,
    ) -> HttpResponse:
        return json_response(
            400,
            {"error": "invalid_client", "error_description": "Invalid client ID"},
        )

    auth = AuthManager(
        client_id="bad-client",
        redirect_uri="http://127.0.0.1:8888/callback",
        data_dir=tmp_path,
        transport=failing_transport,
        now=lambda: 1000.0,
    )
    auth._save_token(
        TokenSet(
            access_token="tok-1",
            refresh_token="ref-1",
            expires_at=500.0,
            scope=" ".join(SCOPES),
        )
    )

    with caplog.at_level(logging.ERROR), pytest.raises(AuthError) as exc_info:
        auth.get_access_token()

    assert "400" in str(exc_info.value)
    assert "invalid_client" in str(exc_info.value)
    assert "Invalid client ID" in str(exc_info.value)
    assert "Invalid client ID" in caplog.text


def test_cancel_stops_authorize_and_releases_callback_port(tmp_path: Path) -> None:
    port = _free_loopback_port()
    browser_opened = threading.Event()
    errors: list[Exception] = []

    auth = AuthManager(
        client_id="client-xyz",
        redirect_uri=f"http://127.0.0.1:{port}/callback",
        data_dir=tmp_path,
        open_browser=lambda _url: browser_opened.set(),
        callback_timeout=180.0,
    )

    def run_auth() -> None:
        try:
            auth.authorize()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=run_auth)
    thread.start()
    assert browser_opened.wait(timeout=2.0)

    started = time.monotonic()
    auth.cancel()
    thread.join(timeout=2.0)
    elapsed = time.monotonic() - started

    assert not thread.is_alive()
    assert elapsed < 1.5
    assert len(errors) == 1
    assert isinstance(errors[0], AuthError)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", port))
