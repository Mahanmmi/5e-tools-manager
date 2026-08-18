# CLAUDE.md

Guidance for working on **5etools-mgr** — a self-host manager for a [5etools](https://5e.tools)
instance. Read this before editing; it explains every subsystem, the runtime environment, and the
non-obvious constraints that shaped the design.

## What this project is

A **single executable file**, `5etools-mgr`, that automates running a self-hosted 5etools server:

1. **Updating the site** — pulling the two upstream repos (`5etools-src` + its `img` submodule-clone),
   rebuilding the **service worker** so clients don't get pinned to a stale cache, regenerating SEO
   pages, and fixing file ownership.
2. **Managing homebrew** — discovering, installing, and uninstalling community content from
   `TheGiddyLimit/homebrew`, including **transitive dependency resolution** and **local image
   hosting** (so a restricted-network audience isn't reaching out to GitHub for every image).

There is no application server — 5etools is a static site served by nginx. This tool manipulates the
files on disk and the web-server config; it does not run as a daemon.

## Repository layout

```
src/_5etools_mgr/      # canonical source PACKAGE — EDIT HERE (one module per concern)
  web/                 # Flask dashboard: app factory, auth, jobs (SSE), API blueprints (under /mgr-api)
pyproject.toml         # package metadata + runtime deps (InquirerPy, Flask, gunicorn) + entry point
build.py               # bundles dist/5etools-mgr via shiv (package + deps -> one self-executing zipapp)
dashboard/             # Vue 3 SPA source — `make dash` builds it into src/_5etools_mgr/web/static/
dist/5etools-mgr       # GENERATED, gitignored, NOT committed — produced by `make build` / CI releases
Makefile               # `make dash` / `make build` / `make check`
config.example.toml    # documented default config; copy to config.toml (gitignored)
README.md / CLAUDE.md  # docs
LICENSE                # MIT
.gitignore             # ignores config.toml, *.db, venvs, the built SPA (web/static/)
```

**Build workflow:** edit modules under `src/_5etools_mgr/`, then `make build` (runs **shiv**: `pip
install .` per `pyproject.toml`, packs the package + InquirerPy into `dist/5etools-mgr`). `dist/` is
**gitignored and not committed** — it's a release artifact, not a source file. `make check` (CI gate)
`compileall`s the package and smoke-tests it from source (`python3 -m _5etools_mgr --help`). Runtime
deps (Python version, InquirerPy) live in `pyproject.toml`'s `[project]` table. The build host needs
`shiv` (`pip install shiv` or `uv tool install shiv`); the server needs none of `uv`/`pip`/`pypi`.

**Releases:** pushing a tag (e.g. `v0.2.0`) triggers `.github/workflows/release.yml`, which installs
shiv, runs `make check` + `make build`, smoke-tests the artifact, and attaches `dist/5etools-mgr` to a
GitHub Release (with auto-generated notes). Deploy by downloading that asset to the server and running
`./5etools-mgr install`. The zipapp is pure-Python, so an Ubuntu x86_64 build runs on any Linux with
Python ≥ 3.11.

`config.toml` and `*.db` are intentionally **gitignored** — config is host-specific and the SQLite DB
is runtime state.

## Docker (`Dockerfile`, `docker-compose.yml`, `docker/`)

The whole stack — manager **and** nginx — also runs in a container (so it works on Windows / Docker
Desktop). It reuses the project **unchanged** (no Python edits); all Docker-specific accommodation
lives in `docker/`:

- **Multi-stage `Dockerfile`** on `ubuntu:26.04` (three stages): a `node:24-slim AS dashbuilder`
  stage builds the Vue SPA; the `builder` stage runs `build.py` (shiv — with the SPA
  `COPY --from=dashbuilder`'d into `src/_5etools_mgr/web/static/` first) to produce `dist/5etools-mgr`;
  the runtime stage copies only that zipapp (it bundles InquirerPy + Flask + gunicorn + the SPA, so
  runtime needs just `python3`) plus `nginx`, `git`, and **Node 24** (pre-installed via NodeSource
  so `ensure_node()` is a no-op at runtime — no network needed). The artifact is placed at
  `/opt/5etools-mgr/bin/5etools-mgr`, **not** `/usr/local/bin`, so `symlink_cli()` can safely create
  the `/usr/local/bin/5etools-mgr` symlink on `install` instead of replacing the artifact with a
  self-referential symlink.
- **No systemd.** The container's PID 1 is nginx (`daemon off;`, via `docker/entrypoint.sh`). The
  manager's `systemctl reload nginx` call (in `configure_nginx`) is intercepted by
  `docker/systemctl-shim`, installed at `/usr/local/bin/systemctl` (ahead of `/usr/bin` on PATH),
  which forwards it to `nginx -s reload` against the running master. This is the single reason the
  existing `systemctl` call works unmodified in a container. The entrypoint **also starts
  `5etools-mgr serve` (gunicorn, the dashboard) in the background** before `exec nginx` — its output
  (incl. the generated admin password on first run) goes to the container stdout (`docker compose logs`).
- **Shipped nginx site** (`docker/nginx/5etools.site`) is HTTP-only, serves from
  `/var/www/5etools-src`, and already `include`s `/etc/nginx/snippets/5etools-mgr.conf`. Because
  the include is pre-baked, `configure_nginx()` sees `"nginx include already present"` and only
  rewrites the snippet + reloads — it never edits the site file. The snippet itself is the **real
  default**, generated at image-build time **from the shipped zipapp** (zipimport against
  `<zipapp>/site-packages`, bogus config path → pure `DEFAULTS` → `nginx_snippet(cfg)`), so the
  image aliases (`/hb-img/`, `/hb/`, `/gh/`), `/sw.js` cache-busting, and the dashboard blocks all
  work on first boot **and survive container recreates** — `install`/`wire` only rewrites the
  snippet when a mounted config overrides the defaults (custom serve paths, dashboard port,
  proxy mode, dashboard disabled). There is deliberately **no placeholder file** to keep in
  sync; if you need the raw default snippet, regenerate it the same way the Dockerfile does.
- **Mounts** (`docker-compose.yml`): named volumes for `5etools-src` (`/var/www/5etools-src`),
  `5etools-hb` (`/var/www/5etools-hb`), and `5etools-state` (`/var/lib/5etools-mgr`) so repos +
  state survive recreate and are **not re-cloned**; a read-only bind-mount lands host
  `config.toml` at `/etc/5etools-mgr/config.toml`. `ENV XDG_DATA_HOME=/var/lib` makes the default
  SQLite DB land at `/var/lib/5etools-mgr/state.db` (the persisted volume) even with no mounted
  config. Named volumes are preferred over bind mounts for the multi-GB repos (WSL2 boundary cost).

**Driving it:** the manager is run via `docker compose exec 5etools 5etools-mgr <cmd>`, never
`docker compose run` — the entrypoint owns nginx, and `install`/`wire`/`brew` depend on reloading
that live master. The `.dockerignore` keeps the build context to `pyproject.toml` + `build.py` +
`src/` + `docker/` + `dashboard/` (the runtime stage `COPY`s from `docker/`; the dashbuilder stage
needs `dashboard/`).

## Dashboard (`/mgr-api` + `/mgr-dash`, `src/_5etools_mgr/web/`, `dashboard/`)

A browser UI that exposes **every CLI command** — `install`/`update`/`rebuild-sw`/`wire`/`brew`/`status`/`config`
— over a Flask API at `/mgr-api` and a Vue 3 SPA at `/mgr-dash`, both proxied by the same nginx and
**auth-gated**. It reuses the command primitives (`do_install`, `do_uninstall`, `resolve`,
`collect_with_deps`, `write_index`, `brew_sync`, `build_site`, `rebuild_sw`) unchanged; the two
reusable extractions are `install.apply_brew_changes` (the interactive picker's apply body, shared with
`/brew/apply`) and `commands.gather_status` (the `status` dict). Flask, gunicorn, and the prebuilt SPA
all ship inside the zipapp, so `serve` needs no extra files on the host.

- **Process model.** `5etools-mgr serve` runs **gunicorn** (`-w 1 --threads <n> --preload`) bound to
  `127.0.0.1:8000` (loopback only). `-w 1` is deliberate: the job registry + SSE queues are in-process
  memory. gunicorn is launched **programmatically** (a `gunicorn.app.base.BaseApplication` subclass in
  `cmd_serve`) with the already-built app object, so the shiv zipapp's `sys.path` is inherited by the
  forked worker — no `gunicorn _5etools_mgr.web.app:app` URI, no re-import. `serve` self-gates on
  `[dashboard].enabled`.
- **Long ops = background jobs (`web/jobs.py`).** `install`/`update`/`rebuild-sw`/brew changes take
  minutes and have **no progress callback** (they print via `info/ok/warn`). Those endpoints return
  `202 {job_id}` and a single worker thread runs the primitive under a global `_MUTEX` (no two
  filesystem/git/nginx mutations overlap). Progress is captured by routing `output.py` through a
  `ContextVar` sink (`using_sink`) — the same calls that print in CLI mode push SSE events in web mode.
  `GET /jobs/<id>/stream` is the SSE feed (replays buffered lines, then streams live); `GET /jobs/<id>`
  returns buffered state for reconnects. Read-only endpoints (`status`/`config`/`brew list|search|info`)
  are synchronous. The `jobs` table records each outcome; live SSE state is in-memory and does not
  survive a process restart.
- **Shared-code changes (the only edits to existing modules).** `output.die` now **raises `DieError`**
  instead of `sys.exit`; `cli.main` wraps its whole body (including `load_config`, which can `die`) in
  `try/except DieError`, and the job runner catches it to fail a job. `output.info/ok/warn` gained a
  pluggable sink. Both keep CLI behavior byte-identical.
- **SQLite (`web/db.py`, `runtime.py`).** Each request opens its own `con` (satisfies
  `check_same_thread`); **the job worker opens its own `con`** inside its thread — never a request's.
  `db_connect` now sets `PRAGMA journal_mode=WAL` + `busy_timeout=5000` so a long install doesn't block
  `/status` reads, and creates a `jobs` table.
- **Auth (`web/auth.py`).** Single admin password, **PBKDF2-HMAC-SHA256**, stored in `meta`
  (`dashboard_pw_hash`); Flask's signed-cookie session (no Flask-Session). On first `serve`/`install`,
  if `auth_enabled` and no hash exists, a random password is generated, its hash persisted, and the
  plaintext logged **once**. `5etools-mgr dashboard passwd` sets it. `[dashboard].auth_enabled = false`
  disables auth (local/loopback). The SPA shell is itself gated; `/mgr-dash/login` is a standalone
  HTML page (the only public dashboard route).
- **Build.** `make dash` runs Vite (`base: '/mgr-dash/'`, `outDir: src/_5etools_mgr/web/static`) to
  build the SPA into the package; `make build` depends on it (and skips `dash` gracefully when `npm` is
  absent — the zipapp still builds, `/mgr-dash` just 404s). shiv bundles the assets via
  `[tool.setuptools.package-data] "_5etools_mgr.web" = ["static/**/*"]` (without which they're silently
  dropped). The `Dockerfile` builds the SPA in its `dashbuilder` stage. `dashboard/` source never ships
  in the zipapp.
- **nginx.** `system.nginx_snippet` emits the `/mgr-api/` + `/mgr-dash/` proxy blocks when
  `[dashboard].enabled` — `/mgr-api/` carries `proxy_buffering off` + 3600s timeouts (required for SSE),
  and `proxy_pass` has no trailing slash so the prefix reaches Flask's `/mgr-api` blueprint unchanged.
  The Docker image bakes the full default snippet at build time (see Docker section), so the
  dashboard works before `install` — no placeholder involved.

## Runtime stack & why

- **Python ≥ 3.11**, shipped as a single self-executing **shiv** zipapp. `build.py` runs
  [`shiv`](https://github.com/linkedin/shiv) to `pip install .` the `src/_5etools_mgr/` package plus its
  one runtime dependency **InquirerPy** (the fuzzy TUI) and pack them into `dist/5etools-mgr`. The
  shebang is `#!/usr/bin/env python3`, so the artifact runs as `./5etools-mgr` with **no `uv`, `pip`,
  venv, or `pypi` on the host** — only Python ≥ 3.11 (and `npm` when the manager builds the site).
- **Why `_5etools_mgr` (leading underscore)?** Python identifiers can't start with a digit, so the
  import package can't be named `5etools_mgr`. The distribution/CLI name stays `5etools-mgr`; the import
  package is `_5etools_mgr` (the underscore is the standard escape for a digit-leading name).
- **SQLite** (stdlib `sqlite3`) holds all state. No ORM.
- Everything else is **stdlib** (`argparse`, `subprocess`, `pathlib`, `hashlib`, `re`, `tomllib`).
- The package is also runnable from source (`PYTHONPATH=src python3 -m _5etools_mgr`) for quick
  `config`/`status`/`--help` checks — InquirerPy is imported lazily so non-interactive commands work
  even if it isn't installed.

When editing: keep the dependency list minimal. If you add a runtime dependency, add it to
`pyproject.toml`'s `[project] dependencies` (and keep InquirerPy's import lazy in
`commands.interactive_manage`).

## Target environment & constraints

This manager is designed to run on a server that may be **network-restricted** (only a curated set of
domains reachable, often via a mirror) and where the deploying user is **root** while nginx serves as a
lower-privileged user. The code makes the following assumptions — keep them in mind when editing:

- **Restricted egress.** The running artifact only reaches `github.com` (git clones/pulls + the
  blobless partial clone), `codeload.github.com` (the **default** `tar+git` repo fetch —
  tarball downloads), the npm registry, `nodejs.org` / NodeSource, and (in `proxy` image mode)
  `raw.githubusercontent.com`. It no longer needs `uv`, `pypi`, or `astral.sh` at all — those are
  **build-host only** (the build host needs `pypi` for `shiv` and InquirerPy). Don't add dependencies
  on new external domains without flagging it.
- **Privilege split.** The tool runs as **root**; nginx workers run as a service user (`www_user`,
  default `www-data`). A root-only home (mode `700`) is **not readable** by that user, so anything nginx
  must serve (the site, mirrored images) has to live under a world-traversable path like `/var/www`.
  Keep served data out of root-only directories.
- **Git "dubious ownership".** Repos owned by `www_user` but operated on as root make git refuse to run.
  **Every git call must go through the `git()` helper** (which adds `-c safe.directory='*'`). Don't call
  git via `subprocess` directly.
- **Node version.** Distro packages are often too old (Node 18 vs. required ≥ 24). `ensure_node()`
  installs from NodeSource on Debian/Ubuntu.
- **Repo fetches can drop mid-stream** on flaky/proxied links (`curl 92 ... CANCEL`, `early EOF`,
  `fetch-pack: unexpected disconnect`). The **default `[repos].method = "tar+git"`** bootstraps each
  repo with a **codeload tarball** (cached per-sha under `<dest parent>/.5etools-tarball-cache/`; a
  complete cached download is reused on re-run) plus a **blobless**
  `git clone --filter=blob:none --no-checkout` (tiny — commit+tree only) + `git reset --mixed` to bind
  them into a real git repo, so `update` stays an incremental fetch + `reset --hard` (see `pull()`).
  (codeload ignores HTTP `Range`, so the tarball **isn't byte-resumable** — a dropped download
  restarts from 0; robust
  `--retry-all-errors` + a low-speed timeout + the complete-download cache compensate.) `method = "git"` is the
  legacy path: shallow `--depth 1` single-branch clones using the shared `_GIT_CONFIG_PAIRS`
  transport hardening (HTTP/1.1, large `postBuffer`, low-speed timeouts) + retry-the-whole-clone
  (git's pack can't resume). tar+git is
  GitHub-only (codeload) and **breaks on Git-LFS repos** (archive tarballs hold LFS pointers, not
  content) — use `git` for those / non-GitHub mirrors. Do not switch to full (non-shallow, non-blobless)
  clones. `ensure_repo()` classifies each repo (`_repo_state`: complete / partial / missing) and
  **reuses complete repos** (marker present) and **resumes partial ones**: a partial repo with a
  still-valid `.git` is re-assembled from the cached tarball + `pull`ed (fetch + `reset --hard`) to
  catch up (no re-clone, no re-download), while a broken/missing `.git` (stale dir, corrupt HEAD) is
  wiped and re-bootstrapped.
  Completion is tracked by a `.git/5etools-bootstrapped` marker written only after a clone fully
  assembles, plus a `partialclonefilter` probe — so a re-clicked Install resumes rather than restarts.

All host-specific values (paths, repo URLs, branches, the service user) come from config — never hardcode
them in logic.

## Configuration system

`load_config()` deep-merges TOML over `DEFAULTS`. Search order (first existing file wins), unless
`--config PATH` is given:

1. `$FETOOLS_MGR_CONFIG`
2. `./config.toml`
3. `~/.config/5etools-mgr/config.toml`
4. `/etc/5etools-mgr/config.toml`

Every key has a built-in default (see `DEFAULTS`), so a missing config is fine. The SQLite DB path
defaults to `$XDG_DATA_HOME/5etools-mgr/state.db` when `[state].db` is empty.

Config sections: `[site]` (paths, repo URLs/branches, `www_user`), `[homebrew]` (repo URLs/dirs),
`[images]` (`mode`, the three serve-paths, nginx wiring), `[repos]` (`method`: `tar+git` default or
`git`), `[build]` (SEO toggle, NodeSource URL, min Node major), `[dashboard]` (web UI), `[state]` (DB
path). `5etools-mgr config` prints the fully-resolved result.

## SQLite schema (`state.db`)

| Table | Purpose |
|---|---|
| `meta(key, value)` | scalar state: `repo_commit`, `synced_at`. |
| `available(filename, category, src_path, names, abbrevs)` | every upstream brew; rebuilt on each sync by walking the clone, enriched from `_generated/index-meta.json`. `names`/`abbrevs` are JSON arrays. |
| `sources(abbrev, src_path)` | source-abbreviation → brew path, loaded from `_generated/index-sources.json`. **Drives dependency resolution.** |
| `installed(filename, category, src_path, sha256, repo_commit, installed_at, updated_at)` | the **single source of truth** for what's deployed. |

The `installed` table — not the filesystem and not `homebrew/index.json` — is authoritative.
`homebrew/index.json`'s `toImport` is regenerated *from disk* (`write_index()` lists `homebrew/*.json`),
which stays consistent because installs/uninstalls update both the files and the table together.

## How upstream 5etools / homebrew actually work (domain knowledge)

These facts are baked into the code; changing them means re-checking upstream.

- **Service worker is not committed.** `sw.js` is generated by `npm run build:sw:prod`. If you change
  site files (including installing homebrew) without rebuilding it, browsers keep serving the old cached
  version — the site "looks stuck". Hence the tool rebuilds `sw.js` after every update and every brew
  change. `npm run build` already includes `build:sw:prod`.
- **`build_site()` runs the upstream `npm run build` verbatim** (`clean-jsons && gen && build:css
  && build:sw:prod`). It used to parse `scripts.build` and skip `clean-jsons`: that step normalizes
  every string in `homebrew/*.json` (smart-quote→ASCII) and rewrote `index.json`'s `toImport`
  entries to ASCII, desyncing them from smart-quoted on-disk filenames → 404s (the Smuggler's
  Secrets bug, whose filename held a U+2019). Upstream has since normalized the brew filenames to
  ASCII, so the rewrite is now a no-op and the desync can't recur — the skip was removed to track
  upstream's build as-is. If a non-ASCII brew filename ever reappears upstream, the 404 will recur
  and the skip (or an ASCII filename normalize) would need to come back.
- **Homebrew folder loading is gated** by `IS_DEPLOYED` in `js/utils.js`. The committed (dev) value is
  `undefined`, which *enables* the local `homebrew/` loader; the production ZIP sets it to a version
  string, which disables it. `guard_is_deployed()` keeps it `undefined`.
- **`homebrew/index.json`** has shape `{"readme": [...], "toImport": ["file.json", ...]}`. Brew JSON
  files placed in `homebrew/` are untracked by the `src` repo, so they survive `pull` (the
  `git reset --hard` only touches tracked paths); `index.json` is tracked, so the reset discards any
  local changes to it, and `update`/`brew sync` regenerate it from disk afterward.
- **Brew dependencies**: a brew's `_meta.dependencies` maps an entity type → list of **source
  abbreviations**, e.g. `{"spell": ["UltSpell", "XPHB"]}`. An abbreviation that appears in
  `sources` is another homebrew (install it, recursively); one that doesn't is an *official* source
  already shipped with the site (skip it). `collect_with_deps()` does the transitive walk with a
  visited-set to avoid cycles.
- **Brew images** are **hardcoded absolute URLs** to `raw.githubusercontent.com`, across two repos:
  - `…/TheGiddyLimit/homebrew-img/main/img/<Source>/…` (the large dedicated image repo, ~6.4 GB)
  - `…/TheGiddyLimit/homebrew/master/_img/<Source>/…` (the main repo's `_img`, part of ~5 GB)

## Image hosting (`[images].mode`)

Because image URLs point at GitHub, a restricted-network *visitor* can't load them. Two strategies:

- **`mirror`** (default): clone both image repos locally and **rewrite the URLs** in each installed
  brew JSON to local paths. `rewrite_images()` maps:
  - `homebrew-img/<branch>/` → `serve_img` (`/hb-img/`)
  - `homebrew/<branch>/_img/` → `serve_main` + `_img/` (`/hb/` aliases the homebrew repo root, so
    `/hb/_img/...` resolves)
  - any other `raw.githubusercontent.com/` → `serve_gh` (`/gh/`, a reverse-proxy) as a catch-all
    (e.g. the `unearthed-arcana` repo).
- **`proxy`**: mirror nothing; rewrite only the host to `/gh/` and let nginx reverse-proxy GitHub on
  demand (with caching). Near-zero disk, but depends on the host's ongoing access to GitHub raw.

`configure_nginx()` writes `nginx_snippet` (alias/proxy `location` blocks **plus** a cache-busting
`location = /sw.js`) and `include`s it into the TLS server block of `nginx_site`, backing up the
original and validating with `nginx -t` (auto-reverting on failure) before `systemctl reload nginx`.

> Disk note: a full mirror of both image repos is ~12 GB. Git keeps both a packed copy and a working
> tree, so naive cloning roughly doubles that — size the host accordingly, or use `proxy` mode.

## Command reference (code map)

All commands take resolved `cfg` + an open `con`. Dispatch is in `main()`.

- `install` → `cmd_install`: `ensure_node` → `ensure_repo` (site src + img) → `brew_sync` →
  `guard_is_deployed` → migrate pre-existing brews into `installed` → `write_index` → `build_site` →
  `configure_nginx` → `fix_perms` → symlink `/usr/local/bin/5etools-mgr`. Idempotent.
- `update [--no-seo]` → `cmd_update`: `brew_sync` → `pull` site (**fatal** on failure) & site img
  (non-fatal — keep the existing mirror on a flaky link) → `guard_is_deployed` → re-copy every
  installed brew from the freshly pulled repo (upgrade) → `write_index` → `build_site` → `fix_perms`.
- `brew` (no subcommand) / `brew list` → `interactive_manage`: `brew_sync`, then an
  `InquirerPy.fuzzy(multiselect=True)` picker. Installed brews are sorted to the top and pre-checked;
  the checked set after Enter is the **desired** state. Diff vs. `installed`: checked−installed = install,
  installed−checked = uninstall. Confirm → apply → one `rebuild_sw`. (The apply body is
  `install.apply_brew_changes`, shared with the dashboard's `/brew/apply`.)
- `brew list --plain [--installed] [filter]` → text list (scriptable / no-TTY).
- `brew sync` → `brew_sync` (clone-if-missing, pull homebrew + homebrew-img, reindex).
- `brew search <term>` / `brew info <query>` → read-only queries over `available`.
- `brew install <q...> [--no-deps] [--no-sw]` → `resolve` each query → `do_install`
  (+`collect_with_deps`) → `write_index` → `fix_perms` → `rebuild_sw`.
- `brew uninstall <q...> [--force] [--no-sw]` → `do_uninstall` refuses to remove a brew still required
  by another installed brew unless `--force`.
- `brew reapply [--no-sw]` → `reapply_installed` re-copies every installed brew from the homebrew
  clone with the **current** rewrite rules (no repo pulls, no site build). Heals deployed brew files
  after a rewrite-logic change (e.g. the 2026-08 `refs/heads/` URL-shape fix left mangled
  `/hb-img/heads/...` paths in already-deployed JSONs). Also on the dashboard: `POST /brew/reapply`
  + a "Re-apply installed" button on the Brews page.
- `rebuild-sw`, `status`, `config` → as named (`status`/`config` also feed the dashboard via
  `gather_status`; `status`/`config`/`brew list|search|info` are synchronous GETs, the rest are jobs).
- `serve [--host --port --threads]` → `cmd_serve`: `bootstrap_auth` then run gunicorn (the dashboard).
  Self-gates on `[dashboard].enabled`. See **Dashboard** above.
- `dashboard passwd` → `cmd_dashboard`: set the login password (PBKDF2 hash stored in `meta`).

## Key helpers / invariants

- Every git op goes through GitPython (`_repo`/`_clone`/`pull`) or the `run()` subprocess wrapper,
  and inherits `_GIT_CONFIG_PAIRS` — stamped into `os.environ` as `GIT_CONFIG_*` by
  `_ensure_git_env()` (so even GitPython's internal `git rev-parse` on construction is covered), or
  passed as `-c key=val` argv via `_git_config_argv()` for raw subprocess calls. The pairs are
  `safe.directory=*` (operate on www-data-owned repos as root — the "dubious ownership" workaround,
  which requires command-line scope and must NOT be written to disk), `core.filemode=false` (ignore
  exec-bit drift), and the `http.*` flaky-link hardening. Never call `subprocess` git directly —
  you'd skip the stamp.
- `pull(dest, fatal=)` — `git fetch origin` + `git reset --hard origin/<branch>` (NOT `git pull`).
  The hard reset force-overwrites stale untracked files (no "would be overwritten by merge"
  whack-a-mole, which is what broke the multi-GB image repo) and advances HEAD to the fetched tip;
  on a blobless clone the reset's checkout phase lazy-fetches the new blobs (the slow part, bounded
  by `timeout`/`[repos].pull_timeout`). Untracked installed brews are preserved (reset --hard touches
  only tracked paths). Non-fatal in `brew_sync` and for the site img (keep the existing mirror on a
  flaky link); fatal for the site `src` pull in `update`. `http.lowSpeedTime=300` so a legitimate
  slow blob-fetch isn't aborted by `curl 28` (the wall-clock `pull_timeout` is the real bound).
- `run(cmd, ...)` — thin `subprocess.run` wrapper; raises `CalledProcessError` (caught in `main`).
- `fix_perms()` / `configure_nginx()` / `ensure_node()` — **no-op or warn when not root** (so the tool
  is safe to run unprivileged for read-only commands).
- `rebuild_sw()` asserts `sw.js` exists afterward and raises `DieError` if not — never silently ship a missing SW.
- `die()` raises `DieError` (not `sys.exit`) — caught by `cli.main` (whole body) and the web job runner.
  `output.info/ok/warn` route through a ContextVar sink (`using_sink`) so the web jobs can capture them.
- `collect_with_deps(con, start, cfg)` takes `cfg` explicitly (it needs homebrew paths). It used to read
  a `con_cfg` module global; that was threaded through when the source was split into a package.

## Testing

There is no committed test suite; the development loop is a **sandbox script** (see git history /
session notes) that builds a throwaway fake site + fake homebrew git repos + a stub `npm` on `PATH`,
points a temp `config.toml` at them, and exercises sync/list/install (with deps)/uninstall/status. When
changing install/uninstall/dependency/rewrite logic, re-run that sandbox before deploying. Things worth
asserting: dependency pull-in, official-source skip, both image-URL rewrites, dependency-protected
uninstall, `index.json` contents, `sw.js` regeneration, and `IS_DEPLOYED` patching.

Quick checks that need no host: `python3 -m compileall src/_5etools_mgr`,
`PYTHONPATH=src python3 -m _5etools_mgr config`, and after `make build`, `./dist/5etools-mgr --help`
and `./dist/5etools-mgr config`. For the dashboard: `make check` (imports `_5etools_mgr.web.app` when
Flask is installed), then `./dist/5etools-mgr serve` + browse `/mgr-dash/`; the SPA assets must appear
in the zipapp at `site-packages/_5etools_mgr/web/static/` (verify with `zipfile`).

## Conventions

- Build to **one runnable file**, but don't commit it. Sources are split into a small package
  (`src/_5etools_mgr/`, one module per concern) for maintainability; `make build` bundles the whole
  package — plus InquirerPy — into a single self-executing `dist/5etools-mgr` via shiv. `dist/` is
  gitignored; releases are built by GitHub Actions on tags (see Build workflow). Runtime deps go in
  `pyproject.toml`; `shiv` is a build-host-only tool.
- Keep it **config-driven** — no hardcoded host paths in logic; add a key to `DEFAULTS` +
  `config.example.toml` instead.
- Prefer **idempotent** operations (clone-if-missing, upsert, regenerate-from-truth) so commands are
  safe to re-run.
- User-facing output goes through `info`/`ok`/`warn`/`die` (which colorize only on a TTY). Don't
  `print()` raw status.
