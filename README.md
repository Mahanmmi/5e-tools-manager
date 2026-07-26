# 5etools-mgr

A single-file manager for a self-hosted [5etools](https://github.com/5etools-mirror-3/5etools-src)
instance. It keeps the site up to date and makes homebrew from
[`TheGiddyLimit/homebrew`](https://github.com/TheGiddyLimit/homebrew) installable in one command —
including **dependency resolution**, **image hosting**, and a **production-correct service worker**.

The shipped CLI, `dist/5etools-mgr`, is a single self-executing [shiv](https://github.com/linkedin/shiv)
zipapp: its runtime dependencies (`InquirerPy`, and `Flask` + `gunicorn` for the dashboard) are baked in,
so it runs as `./5etools-mgr` with no `uv`, venv, or `pip` on the host. State lives in SQLite; everything
is configured through a TOML file so the same artifact runs on any host.

The canonical source is the `src/_5etools_mgr/` package; the runnable single file is bundled from it by
`build.py` (see [Development](#development)). The compiled `dist/` is **not committed** — download it
from the repo's GitHub Releases (built automatically on each tag) or build it locally.

## Requirements

- **Server (runtime):** Python ≥ 3.11, `git`, `nginx`, and (for site builds) Node ≥ 24 — `install` sets
  Node up via NodeSource on Debian/Ubuntu. No `uv` or `pip` — the dependency is bundled.
- **Build host (additionally):** `shiv` (`pip install shiv` or `uv tool install shiv`) to run `make build`.
- Run as **root** on the server for builds / `chown` / nginx wiring.

## Getting Started (Docker)

The fastest path to a running, self-hosted 5etools is Docker Compose — it bundles the manager,
nginx, Node, and git into one container, so the host needs only Docker (Docker Desktop on
Windows/macOS, or Docker Engine on Linux). Everything below can be done from the **browser
dashboard** *or* the **CLI**; pick whichever you like. The `docker compose` commands are identical
across all three platforms — only the log filter in step 2 differs by shell.

### 1. Start the stack

```bash
git clone https://github.com/Mahanmmi/5e-tools-manager.git
cd 5e-tools-manager
docker compose up -d          # pulls the image, starts nginx + the dashboard
```

This starts nginx (not yet serving a site) and the dashboard's gunicorn server in the background.
The built-in defaults are already tuned for the container — you only need a `config.toml` to
override something (see [Docker](#docker)).

### 2. Get the dashboard password

Auth is **on by default**. On first start a random admin password is generated and logged **once**:

```bash
docker compose logs 5etools | grep password            # macOS / Linux / Git Bash
docker compose logs 5etools | findstr password         # Windows (cmd.exe)
docker compose logs 5etools | Select-String password   # Windows (PowerShell)
```

### 3. Open the dashboard

Browse to **http://localhost:8080/mgr-dash/** and log in with that password. The dashboard is
reachable *before* `install`, so you can drive the whole setup from the UI.

### 4. Install the site

Click **Install** in the dashboard (progress streams live over SSE), or from the CLI:

```bash
docker compose exec 5etools 5etools-mgr install
```

`install` clones the site + image + homebrew repos, builds the site, regenerates the service worker,
and wires nginx. When it finishes, browse to **http://localhost:8080** — your 5etools site is live.

### 5. Manage it

From the dashboard (one-click actions with live logs) or the CLI:

```bash
docker compose exec 5etools 5etools-mgr status        # site version, repo revisions, brew counts
docker compose exec -it 5etools 5etools-mgr brew       # interactive homebrew picker (needs a TTY)
docker compose exec 5etools 5etools-mgr update         # pull upstream + upgrade installed brews
```

### 6. Change the password

```bash
docker compose exec -it 5etools 5etools-mgr dashboard passwd
```

Or disable auth entirely for a loopback-only install by setting `[dashboard] auth_enabled = false`
in `config.toml` (then recreate the container).

> **Always use `docker compose exec`** (against the running container), never `docker compose run`,
> for manager commands — the entrypoint owns nginx, and `install`/`wire`/`brew` rely on reloading
> that live nginx master. See [Dashboard](#dashboard) and [Commands](#commands) for full reference.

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

## Docker

Run the whole stack — manager **and** nginx — in a container, so it works on Windows (Docker
Desktop) or any Linux/macOS host without installing Python, Node, git, or nginx locally. The
image is `ubuntu:26.04` + nginx + git + Node 24 + the manager zipapp; the container runs nginx
in the foreground and you drive the manager against it with `docker compose exec`.

```bash
cp config.example.toml config.toml            # optional; defaults already work for Docker
docker compose up -d                          # pulls the published image, starts nginx (serves nothing yet)
docker compose exec 5etools 5etools-mgr install   # clones repos, builds the site, wires nginx
```

> The compose pulls the multi-arch image published to GHCR on each release
> (`ghcr.io/mahanmmi/5e-tools-manager:latest`). To **build from source** instead — e.g. to
> test unreleased changes — run `make local-docker` (builds the image locally, tagged `:latest`
> so compose uses it instead of pulling), then `docker compose up -d`. (Or uncomment the
> `build:` block in `docker-compose.yml` and run `docker compose up -d --build`.)
>
> (On first release push, GHCR creates the package linked to this repo; flip its visibility
> to **public** under your account's Packages if you want others to pull without auth.)

Then browse to **http://localhost:8080**. Manage it like the bare-metal install, just prefixed
with `docker compose exec 5etools`:

```bash
docker compose exec 5etools 5etools-mgr status
docker compose exec 5etools 5etools-mgr brew              # interactive picker (needs a TTY → exec -it)
docker compose exec 5etools 5etools-mgr update
```

> Always use `exec` (against the running container), never `docker compose run`, for manager
> commands — the entrypoint owns nginx, and `install`/`wire`/`brew` rely on reloading that live
> nginx master.

### Mounts (nothing is re-cloned on recreate)

`docker-compose.yml` keeps state out of the container layer:

| Mount | Type | Holds |
|---|---|---|
| `5etools-src` → `/var/www/5etools-src` | named volume | site + `img` submodule + `node_modules` + installed brews |
| `5etools-hb` → `/var/www/5etools-hb` | named volume | homebrew source + image-mirror repos |
| `5etools-state` → `/var/lib/5etools-mgr` | named volume | SQLite state DB |
| `./config.toml` → `/etc/5etools-mgr/config.toml` | bind mount (ro) | your config (host-editable) |

Repos use **named volumes** rather than bind mounts because the image mirror alone is ~12 GB
and named volumes are dramatically faster across the Docker Desktop / WSL2 filesystem boundary.
To inspect or back them up on the host, swap each for a bind mount (e.g.
`./data/5etools-src:/var/www/5etools-src`) — see the comments in `docker-compose.yml`.

### TLS

The shipped nginx site is HTTP-only (`:80` → host `:8080`). For HTTPS, mount your own site file
and certificates over the in-image paths, then reload:

```yaml
    ports:
      - "443:443"
    volumes:
      - ./nginx/5etools.site:/etc/nginx/sites-available/5etools:ro
      - ./certs:/certs:ro
```

```bash
docker compose exec 5etools 5etools-mgr wire     # rewrite the snippet + reload nginx
```

## Dashboard

A built-in web dashboard exposes **every CLI feature** from a browser — install/update, brew
management (a live, dependency-aware picker), rebuild-sw, status, and config — at `/mgr-dash`,
backed by a Flask API at `/mgr-api`. Long operations (multi-GB clones, `npm run build`) run as
background jobs and stream their progress live to the page. It's the same zipapp: Flask +
gunicorn + the built Vue SPA all ship inside `dist/5etools-mgr`.

**Docker:** already running — browse to **http://localhost:8080/mgr-dash/**. It's reachable even
before `install`, so you can log in and click *Install* from the UI.

**Bare-metal:** run the server (e.g. under systemd) after `install`:

```bash
5etools-mgr serve          # gunicorn on 127.0.0.1:8000; nginx proxies /mgr-api + /mgr-dash
```

`install`/`wire` writes the `/mgr-api` + `/mgr-dash` nginx proxy blocks (via the manager-written
snippet), so once nginx is reloaded the dashboard is reachable alongside the site.

### Auth

Auth is **on by default** (PBKDF2-hashed password, signed-cookie session). On first start a random
password is generated and logged once — find it with:

```bash
docker compose logs 5etools | grep password            # macOS / Linux / Git Bash
docker compose logs 5etools | findstr password         # Windows (cmd.exe)
docker compose logs 5etools | Select-String password   # Windows (PowerShell)
# (or the stdout of `5etools-mgr serve` / `install` anywhere)
```

Change it with `5etools-mgr dashboard passwd` (`docker compose exec 5etools 5etools-mgr dashboard passwd`).

To **disable auth** for a local/loopback-only install, set `[dashboard] auth_enabled = false` in
`config.toml`; the dashboard then loads with no login (and shows a warning banner).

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
| `5etools-mgr serve [--host H --port P --threads T]` | Run the web dashboard (Flask API + SPA) under gunicorn, behind nginx. |
| `5etools-mgr dashboard passwd` | Set/change the dashboard login password. |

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
- **Repo fetch (`[repos].method`).** On `install`, each upstream repo is bootstrapped with a
  **codeload tarball** (`tar+git`, default): a blobless `git clone` (commit+tree only) plus the
  GitHub codeload tarball for that commit, then bound into a real git repo so `update` stays an
  incremental `git pull`. Faster than git for many-file repos (blobless clone + tar extraction).
  Note: codeload ignores HTTP Range, so the tarball **isn't byte-resumable** — a dropped download
  restarts (robust retries + a complete-download cache take up the slack). Set `method = "git"`
  for the legacy shallow clone (use it for non-GitHub mirrors or Git-LFS repos — archive tarballs
  hold LFS pointers, not content).

## Development

```
src/_5etools_mgr/   # canonical source package — one module per concern (edit here)
  web/              # Flask app + API blueprints + job runner + auth (the dashboard backend)
pyproject.toml      # package metadata + runtime deps (InquirerPy, Flask, gunicorn) + entry point
build.py            # bundles dist/5etools-mgr via shiv (package + deps into one zipapp)
dashboard/          # Vue 3 SPA source — `make dash` builds it into src/_5etools_mgr/web/static/
dist/5etools-mgr    # generated, gitignored (NOT committed) — built by make build / GitHub Actions
Dockerfile          # multi-stage: dashbuilder (SPA) + builder (shiv) + runtime (ubuntu:26.04 + nginx + node)
docker-compose.yml  # service + named volumes (repos/state) + config bind-mount
docker/             # entrypoint.sh, systemctl-shim, nginx/5etools.site, snippet-placeholder.conf
```

```bash
make dash      # build the Vue SPA into src/_5etools_mgr/web/static (needs npm)
make build     # dash + bundle dist/5etools-mgr via shiv (needs `pip install shiv`)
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
