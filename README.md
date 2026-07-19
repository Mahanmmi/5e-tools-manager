# 5etools-mgr

A single-file manager for a self-hosted [5etools](https://github.com/5etools-mirror-3/5etools-src)
instance. It keeps the site up to date and makes homebrew from
[`TheGiddyLimit/homebrew`](https://github.com/TheGiddyLimit/homebrew) installable in one command —
including **dependency resolution**, **image hosting**, and a **production-correct service worker**.

The shipped CLI, `dist/5etools-mgr`, is a single self-executing [shiv](https://github.com/linkedin/shiv)
zipapp: the runtime dependency (`InquirerPy`) is baked in, so it runs as `./5etools-mgr` with no `uv`,
venv, or `pip` on the host. State lives in SQLite; everything is configured through a TOML file so the
same artifact runs on any host.

The canonical source is the `src/_5etools_mgr/` package; the runnable single file is bundled from it by
`build.py` (see [Development](#development)). The compiled `dist/` is **not committed** — download it
from the repo's GitHub Releases (built automatically on each tag) or build it locally.

## Requirements

- **Server (runtime):** Python ≥ 3.11, `git`, `nginx`, and (for site builds) Node ≥ 24 — `install` sets
  Node up via NodeSource on Debian/Ubuntu. No `uv` or `pip` — the dependency is bundled.
- **Build host (additionally):** `shiv` (`pip install shiv` or `uv tool install shiv`) to run `make build`.
- Run as **root** on the server for builds / `chown` / nginx wiring.

## Quick start

Grab the latest `5etools-mgr` from GitHub Releases (built on each tag), then on the server:

```bash
cp config.example.toml config.toml          # edit paths/URLs for your host
sudo ./5etools-mgr --config config.toml install
```

(Or build it yourself with `make build` and copy `dist/5etools-mgr` to the target host — it's
self-contained: only Python ≥ 3.11 is needed at runtime.)

`install` is idempotent and wires everything together:
1. ensures Node ≥ 24 (NodeSource if missing),
2. clones the site (`src` + `img`) and homebrew repos if absent,
3. enables local homebrew loading (`IS_DEPLOYED = undefined`),
4. migrates any pre-existing brews into the DB and writes `homebrew/index.json`,
5. builds the site (`npm ci && build && build:seo`, regenerating `sw.js`),
6. configures nginx to serve homebrew images + cache-bust `sw.js`,
7. symlinks `/usr/local/bin/5etools-mgr`, and resets ownership to `www_user`.

## Commands

| Command | What it does |
|---|---|
| `5etools-mgr update [--no-seo]` | Pull `src`+`img`+homebrew, **upgrade installed brews to latest**, rebuild site + service worker, chown. |
| `5etools-mgr brew` / `brew list` | **Interactive fuzzy picker** — installed pre-checked & on top; **Tab** toggles, **Enter** confirms; diff is applied + SW rebuilt once. |
| `5etools-mgr brew list --plain [--installed] [filter]` | Non-interactive list (scriptable). |
| `5etools-mgr brew search <term>` | Search available brews by name/abbrev/filename. |
| `5etools-mgr brew info <query>` | Show metadata + installed state for one brew. |
| `5etools-mgr brew install <q...> [--no-deps] [--no-sw]` | Install brews (+ homebrew dependencies), rebuild SW. |
| `5etools-mgr brew uninstall <q...> [--force] [--no-sw]` | Remove brews (refuses to break a dependency unless `--force`). |
| `5etools-mgr brew sync` | Refresh the local homebrew clone + index. |
| `5etools-mgr rebuild-sw` | Rebuild the production service worker only. |
| `5etools-mgr status` | Site version, repo revisions, `sw.js` age, brew counts, node version. |
| `5etools-mgr config` | Print the resolved configuration. |

### Picker keys

It's a fuzzy prompt, so **Space types into the search filter** — it does *not* toggle. Use:

| Key | Action |
|---|---|
| type text | fuzzy-filter the list |
| **Tab** / **Shift-Tab** | toggle highlighted brew (● = selected) and move down / up |
| **Ctrl-A** | select all (filtered) · **Ctrl-R** invert |
| **↑ / ↓** | move without toggling |
| **Enter** | apply: newly-checked → install, unchecked → uninstall |

## How it works

- **Service worker.** 5etools' `sw.js` isn't committed; it must be rebuilt (`build:sw:prod`) or
  clients stay pinned to an old cache. The manager rebuilds it after every update and every brew
  change.
- **Homebrew loading.** The server-side `homebrew/` loader is gated by `IS_DEPLOYED`. The manager
  keeps it `undefined`. `homebrew/index.json`'s `toImport` is regenerated from the installed-brews
  table (the single source of truth), so it never conflicts with `git pull`.
- **Dependencies.** Each brew's `_meta.dependencies` lists *source abbreviations*. Homebrew sources
  resolve to brew files via `_generated/index-sources.json` and are installed transitively; official
  sources (already shipped with the site) are skipped.
- **Images.** Brew image URLs are hardcoded to `raw.githubusercontent.com` across the `homebrew`
  (`_img/…`) and `homebrew-img` repos. In `mirror` mode both repos are cloned and the URLs in
  installed brews are rewritten to locally-served paths (`/hb/`, `/hb-img/`); a `/gh/` reverse-proxy
  covers any other `raw.githubusercontent.com` reference. In `proxy` mode nothing is mirrored and
  only the host is rewritten to `/gh/`.

## Development

```
src/_5etools_mgr/   # canonical source package — one module per concern (edit here)
pyproject.toml      # package metadata + runtime dep (InquirerPy) + entry point
build.py            # bundles dist/5etools-mgr via shiv (package + deps into one zipapp)
dist/5etools-mgr    # generated, gitignored (NOT committed) — built by make build / GitHub Actions
```

```bash
make build     # bundle dist/5etools-mgr from src/ via shiv (needs `pip install shiv`)
make check     # compileall the package + source smoke (CI gate; no build needed)
```

Edit modules under `src/_5etools_mgr/`. Runtime dependencies live in `pyproject.toml` (`[project]`).
`dist/` is gitignored — pushing a `v*` tag triggers `.github/workflows/release.yml`, which builds the
zipapp and publishes a GitHub Release.

## Notes

- Disk: a full mirror of both image repos is ~12 GB — size the host accordingly (or use `proxy` mode).
- Restricted networks: the running artifact only needs the git forges, the npm registry, nodejs.org,
  and (in `proxy` image mode) raw.githubusercontent — all typically reachable via a mirror. `uv`,
  `pypi`, and `astral.sh` are **not** required on the server (only on the build host, for `shiv`).
