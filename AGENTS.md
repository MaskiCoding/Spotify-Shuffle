# Spotify Shuffle

Desktop Python 3.12+ app that signs into Spotify with PKCE and shuffles editable playlists.

## Layout

The package under `src/spotify_shuffle/` holds five modules and an empty `src/spotify_shuffle/__init__.py`.

- `src/spotify_shuffle/config.py` loads `.env` (`SPOTIFY_CLIENT_ID`, optional `SPOTIFY_REDIRECT_URI`), validates loopback redirect URIs, and locates the platform user data directory.
- `src/spotify_shuffle/auth.py` runs Authorization Code with PKCE on a loopback HTTP server, stores `token.json` with `0o600` permissions, and recovers from `invalid_grant`.
- `src/spotify_shuffle/spotify.py` owns `SpotifyClient` and routes every Spotify Web API call through `_request` with 429 rate-limit waits, `QUOTA_EXCEEDED` fail-fast, and upstream error logging.
- `src/spotify_shuffle/shuffle.py` builds uniform Fisher-Yates permutations, saves original order backups, and writes orders via `write_order` (replace+add per 100 or LIS single-item reorders).
- `src/spotify_shuffle/app.py` implements the `tkinter` window, one serialized API worker, a cover download pool, the event queue, and the `spotify-shuffle` `main()` entry point.

Tests under `tests/` mirror the modules and share one stateful fake.

- `tests/fake_spotify.py` simulates Spotify OAuth and Web API rules.
- `tests/preview.py` drives the headless/interactive preview window invoked by `scripts/preview.sh`.
- `tests/test_config.py`, `tests/test_auth.py`, `tests/test_spotify.py`, `tests/test_shuffle.py`, and `tests/test_app.py` cover each module.

## Commands

- `sh scripts/setup.sh` creates `.venv` and installs `-c constraints.txt -e ".[dev]"`.
- `sh scripts/check.sh` runs format check, lint, the comment check, `--help`, and `pytest`.
- `.venv/bin/spotify-shuffle` starts the desktop app.
- `sh scripts/preview.sh [out.png]` launches the window against `tests/fake_spotify.py`, optionally saves a screenshot, and exits.

## Rules

- Keep Python files free of comments; `scripts/check-comments.sh` fails on any `#` comment.
- Put explicit type hints on every function signature; `ruff` enforces them.
- Avoid module-level mutable globals.
- Declare shared protocol constants once in the module that owns them.
- Send every Spotify Web API request through `SpotifyClient._request` in `src/spotify_shuffle/spotify.py`.
- Post every UI change from worker threads through the `ShuffleApp` event queue in `src/spotify_shuffle/app.py`.
- Keep one test file per module with logic.
- Pin every direct and transitive dependency in `pyproject.toml` and `constraints.txt`.

## Never do

- Never commit `.env`, token caches, or playlist backups.
- Never make live Spotify API calls in tests.
- Never add comments to Python files.
- Never add a dependency without pinning it in `pyproject.toml` and `constraints.txt`.
