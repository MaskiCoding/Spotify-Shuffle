<p align="center">
  <img src="assets/readme/icon.svg" width="128" height="128" alt="Spotify Shuffle icon">
</p>

<h1 align="center">Spotify Shuffle</h1>

<p align="center">True random order for Spotify playlists of any size.</p>

<p align="center">
  <a href="https://github.com/MaskiCoding/Spotify-Shuffle/actions/workflows/ci.yml"><img src="https://github.com/MaskiCoding/Spotify-Shuffle/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-blue" alt="MIT licence"></a>
</p>

Spotify Shuffle signs into your Spotify account with PKCE, lists every playlist you can edit, and rewrites the full playlist in a uniform random order.

<table>
  <tr>
    <td width="33%"><b>PKCE sign-in</b><br>Uses Authorization Code with PKCE over <code>127.0.0.1</code> and no client secret.</td>
    <td width="33%"><b>Any playlist size</b><br>Reads every page from <code>/items</code> and writes in 100-item batches.</td>
    <td width="33%"><b>Keeps every item</b><br>Reorders in place when local files or unavailable items are present so nothing is dropped.</td>
  </tr>
  <tr>
    <td><b>Safe recovery</b><br>Saves the original order before writing so the Restore bar can bring it back on failure.</td>
    <td><b>Rate-limit aware</b><br>Waits on burst 429 responses and stops at once on <code>QUOTA_EXCEEDED</code>.</td>
    <td><b>Responsive UI</b><br>Runs API calls on one worker thread and loads cover art asynchronously.</td>
  </tr>
</table>

## Quick start

You need Python 3.12 or newer with `tkinter` and a Spotify Developer account. On Spotify's Personal tier, the app owner must have Spotify Premium, and any other account (up to 5) must be added by email under User Management in the Spotify Developer Dashboard.

1. Open the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard/) and create an app.
2. Add `http://127.0.0.1:8888/callback` as a Redirect URI. Spotify rejects `localhost`.
3. Copy the Client ID. You do not need a client secret.
4. Clone the repository, install it, and create `.env`.

```sh
git clone https://github.com/MaskiCoding/Spotify-Shuffle.git && cd Spotify-Shuffle
sh scripts/setup.sh
cp .env.example .env
```

Set `SPOTIFY_CLIENT_ID` in `.env`. `SPOTIFY_REDIRECT_URI` is optional and defaults to `http://127.0.0.1:8888/callback`.

```sh
.venv/bin/spotify-shuffle
```

## Use

The window opens immediately and starts sign-in. On first run, your browser opens Spotify's consent page and redirects back to `127.0.0.1`. Your token cache is stored outside the repository with `0o600` permissions. When a refresh token expires after 6 months, the next launch starts sign-in again automatically.

Every owned and collaborative playlist appears in a scrollable grid with its cover, name, and item count. Click a tile to shuffle it. The status bar shows write progress as `n of m`, rate-limit waits, and any upstream Spotify error. If a shuffle stops partway on a quota or server error, the original order remains saved and a Restore bar appears at the top of the window.

## Develop

Five flat modules live under `src/spotify_shuffle/`. `config.py` loads `.env` and validates redirect URIs. `auth.py` handles PKCE sign-in and `token.json`. `spotify.py` routes all Spotify Web API calls through `_request`. `shuffle.py` builds Fisher-Yates permutations and writes orders through `write_order`. `app.py` owns the `tkinter` window, the worker queue, and `main()`.

Keep Python files free of comments (`scripts/check-comments.sh` enforces this). Send every Spotify Web API call through `_request` in `spotify.py`, and post every UI update through the worker queue in `app.py`. Keep one test file per module under `tests/`. Run `sh scripts/check.sh` for all checks, and run `sh scripts/preview.sh [out.png]` to open the window against `tests/fake_spotify.py` without a Spotify account. See [AGENTS.md](AGENTS.md) for the full guide.

## Licence

[MIT](LICENSE)
