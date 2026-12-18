from __future__ import annotations

import ipaddress
import os
import sys
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
HTTP_TIMEOUT_SECONDS = 30.0
ENV_CLIENT_ID = "SPOTIFY_CLIENT_ID"
ENV_REDIRECT_URI = "SPOTIFY_REDIRECT_URI"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Config:
    client_id: str
    redirect_uri: str
    data_dir: Path


def parse_dotenv(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def load_dotenv_file(path: Path, environ: MutableMapping[str, str]) -> None:
    if not path.is_file():
        return
    parsed = parse_dotenv(path.read_text(encoding="utf-8"))
    for key, value in parsed.items():
        if key not in environ:
            environ[key] = value


def _default_dotenv_paths() -> tuple[Path, ...]:
    cwd_env = Path.cwd() / ".env"
    project_env = PROJECT_ROOT / ".env"
    if cwd_env.resolve() == project_env.resolve():
        return (cwd_env,)
    return (cwd_env, project_env)


def validate_redirect_uri(uri: str) -> tuple[str, int, str]:
    parsed = urlsplit(uri)
    if parsed.scheme != "http":
        raise ConfigError("Redirect URI must use http on a loopback IP (127.0.0.1 or [::1]).")
    hostname = parsed.hostname
    if not hostname:
        raise ConfigError("Redirect URI must include a loopback IP host.")
    if hostname.lower() == "localhost":
        raise ConfigError(
            "Redirect URI cannot use localhost. Use http://127.0.0.1:<port>/callback instead."
        )
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError as exc:
        raise ConfigError(f"Redirect URI host {hostname!r} is not a loopback IP address.") from exc
    if not address.is_loopback:
        raise ConfigError(f"Redirect URI host {hostname!r} must be a loopback IP (127.0.0.1).")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError("Redirect URI has an invalid port.") from exc
    if port is None or port < 1 or port > 65535:
        raise ConfigError("Redirect URI must include a port number.")
    if parsed.query or parsed.fragment:
        raise ConfigError("Redirect URI must not contain a query string or fragment.")
    path = parsed.path or "/"
    if not path.startswith("/"):
        raise ConfigError("Redirect URI path must start with '/'.")
    return hostname, port, path


def default_data_dir(
    environ: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        appdata = env.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    elif plat == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        xdg = env.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "spotify-shuffle"


def load_config(
    dotenv_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Config:
    merged = dict(os.environ if environ is None else environ)
    if dotenv_path is not None:
        load_dotenv_file(dotenv_path, merged)
    elif environ is None:
        for path in _default_dotenv_paths():
            load_dotenv_file(path, merged)
    client_id = merged.get(ENV_CLIENT_ID, "").strip()
    if not client_id:
        raise ConfigError(f"Missing {ENV_CLIENT_ID}. Set it in .env or your environment.")
    redirect_uri = merged.get(ENV_REDIRECT_URI, "").strip() or DEFAULT_REDIRECT_URI
    validate_redirect_uri(redirect_uri)
    return Config(
        client_id=client_id,
        redirect_uri=redirect_uri,
        data_dir=default_data_dir(merged),
    )
