# 5etools-mgr

A single-file manager for a self-hosted [5etools](https://github.com/5etools-mirror-3/5etools-src)
instance. It keeps the site up to date and makes homebrew from
[`TheGiddyLimit/homebrew`](https://github.com/TheGiddyLimit/homebrew) installable in one command —
including **dependency resolution**, **image hosting**, and a **production-correct service worker**.

The shipped CLI, `dist/5etools-mgr`, is a [uv](https://docs.astral.sh/uv/) PEP 723 script:
dependencies (`InquirerPy`) are declared inline and provisioned automatically on first run. State
lives in SQLite; everything is configured through a TOML file so the same script runs on any host.

The canonical source is `src/5etools_mgr.py`; the runnable single file is generated from it by
`build.py` (see [Development](#development)).

## Requirements

- `uv` (`pip install uv` or the official installer)
- `git`, `nginx`, and (for builds) Node ≥ 24 — `install` will set Node up via NodeSource on Debian/Ubuntu
- Run as **root** on the server for builds / `chown` / nginx wiring

## Quick start

```bash
cp config.example.toml config.toml          # edit paths/URLs for your host
sudo ./dist/5etools-mgr --config config.toml install
```

(Or copy `dist/5etools-mgr` anywhere on the target host and run it directly — it's self-contained.)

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
src/5etools_mgr.py   # canonical source (edit here)
build.py             # emits dist/5etools-mgr (shebang + PEP 723 header + body)
dist/5etools-mgr     # generated, committed, runnable artifact
```

```bash
make build     # regenerate dist/5etools-mgr from src/
make check     # py_compile the source + verify dist/ is up to date (CI gate)
```

Edit only `src/5etools_mgr.py`, then `make build` and commit both. The PEP 723 header is derived from
the `# build-meta:` lines at the top of the source (Python version + dependencies).

## Notes

- Disk: a full mirror of both image repos is ~12 GB — size the host accordingly (or use `proxy` mode).
- Restricted networks: the script only relies on hosts reachable via your mirror
  (github/ghcr/npm/pypi/nodejs.org/raw.githubusercontent). `astral.sh` is **not** required.
