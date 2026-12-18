from __future__ import annotations

from pathlib import Path

import pytest

from spotify_shuffle import config as config_module
from spotify_shuffle.config import (
    DEFAULT_REDIRECT_URI,
    ENV_CLIENT_ID,
    ENV_REDIRECT_URI,
    ConfigError,
    default_data_dir,
    load_config,
    parse_dotenv,
    validate_redirect_uri,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ALLOWED_ENV_KEYS = frozenset({ENV_CLIENT_ID, ENV_REDIRECT_URI})


def test_load_config_reads_dotenv_and_defaults_redirect(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text('SPOTIFY_CLIENT_ID="abc-123"\n', encoding="utf-8")

    config = load_config(dotenv_path=env_file, environ={})

    assert config.client_id == "abc-123"
    assert config.redirect_uri == DEFAULT_REDIRECT_URI


def test_load_config_prefers_environment_over_dotenv(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SPOTIFY_CLIENT_ID=from-file\nSPOTIFY_REDIRECT_URI=http://127.0.0.1:9000/callback\n",
        encoding="utf-8",
    )

    config = load_config(
        dotenv_path=env_file,
        environ={"SPOTIFY_CLIENT_ID": "from-env"},
    )

    assert config.client_id == "from-env"
    assert config.redirect_uri == "http://127.0.0.1:9000/callback"


def test_load_config_requires_client_id(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="SPOTIFY_CLIENT_ID"):
        load_config(dotenv_path=tmp_path / "missing.env", environ={})


def test_load_config_falls_back_to_project_root_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".env").write_text("SPOTIFY_CLIENT_ID=from-project\n", encoding="utf-8")

    monkeypatch.chdir(other_dir)
    monkeypatch.setattr(config_module, "PROJECT_ROOT", project_dir)
    monkeypatch.delenv(ENV_CLIENT_ID, raising=False)
    monkeypatch.delenv(ENV_REDIRECT_URI, raising=False)

    loaded = load_config()

    assert loaded.client_id == "from-project"


@pytest.mark.parametrize(
    "uri",
    [
        "http://localhost:8888/callback",
        "http://LOCALHOST:8888/callback",
        "https://127.0.0.1:8888/callback",
        "http://127.0.0.1/callback",
        "http://192.168.1.5:8888/callback",
        "http://127.0.0.1:0/callback",
    ],
)
def test_validate_redirect_uri_rejects_invalid_uris(uri: str) -> None:
    with pytest.raises(ConfigError):
        validate_redirect_uri(uri)


def test_validate_redirect_uri_accepts_ipv4_and_ipv6_loopback() -> None:
    assert validate_redirect_uri("http://127.0.0.1:8888/callback") == (
        "127.0.0.1",
        8888,
        "/callback",
    )
    assert validate_redirect_uri("http://[::1]:8888/callback") == ("::1", 8888, "/callback")


def test_default_data_dir_uses_platform_config_root(tmp_path: Path) -> None:
    linux_dir = default_data_dir({"XDG_CONFIG_HOME": str(tmp_path)}, platform="linux")
    assert linux_dir == tmp_path / "spotify-shuffle"

    win_dir = default_data_dir({"APPDATA": str(tmp_path)}, platform="win32")
    assert win_dir == tmp_path / "spotify-shuffle"


def test_env_example_holds_only_allowed_keys() -> None:
    env_example = REPO_ROOT / ".env.example"
    parsed = parse_dotenv(env_example.read_text(encoding="utf-8"))
    assert set(parsed.keys()) == set(ALLOWED_ENV_KEYS)


def test_agents_md_names_every_package_module() -> None:
    agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    package_dir = REPO_ROOT / "src" / "spotify_shuffle"
    module_files = sorted(path.name for path in package_dir.glob("*.py"))
    assert module_files
    for name in module_files:
        assert f"src/spotify_shuffle/{name}" in agents_text
