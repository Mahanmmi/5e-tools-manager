# build-meta: requires-python = >=3.11
# build-meta: dependency = InquirerPy>=0.3.4
# (The runnable single-file CLI is produced by build.py, which prepends a
#  uv PEP 723 header derived from the build-meta lines above. Do not add a
#  shebang or '# /// script' block here.)

"""
5etools-mgr — a self-host manager for a 5etools instance.

Capabilities:
  * update      Pull the site (src + img) and the homebrew repos, upgrade installed
                brews to their latest upstream version, rebuild the production service
                worker (and SEO pages), and reset ownership.
  * brew        Interactively browse / search / install / uninstall homebrew from
                TheGiddyLimit/homebrew (fuzzy multi-select; installed pre-checked).
                Resolves brew dependencies and rewrites image URLs to locally-served paths.
  * install     One-shot wiring: install Node, clone any missing repos, build the site,
                configure nginx image serving, symlink the CLI onto PATH.

Everything is driven by a TOML config so the same script works on any host. See
`config.example.toml`. Run `5etools-mgr config` to see the resolved configuration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

try:
    import tomllib  # py3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

VERSION = "0.1.0"

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
DEFAULTS: dict = {
    "site": {
        "dir": "/var/www/5etools-src",
        "src_repo": "https://github.com/5etools-mirror-3/5etools-src.git",
        "src_branch": "main",
        "img_repo": "https://github.com/5etools-mirror-3/5etools-img.git",
        "img_branch": "main",
        "www_user": "www-data",
        "base_url": "",  # informational only; rewrites use root-relative paths
    },
    "homebrew": {
        "repo": "https://github.com/TheGiddyLimit/homebrew.git",
        "repo_branch": "master",
        "repo_dir": "/var/www/5etools-hb/homebrew",
        "img_repo": "https://github.com/TheGiddyLimit/homebrew-img.git",
        "img_branch": "main",
        "img_dir": "/var/www/5etools-hb/homebrew-img",
    },
    "images": {
        # mirror = serve cloned repos locally; proxy = reverse-proxy raw.githubusercontent
        "mode": "mirror",
        "serve_main": "/hb/",        # -> alias homebrew.repo_dir  (serves _img/...)
        "serve_img": "/hb-img/",     # -> alias homebrew.img_dir
        "serve_gh": "/gh/",          # -> proxy https://raw.githubusercontent.com/
        "manage_nginx": True,
        "nginx_site": "/etc/nginx/sites-available/5etools",
        "nginx_snippet": "/etc/nginx/snippets/5etools-mgr.conf",
    },
    "build": {
        "seo": True,
        "node_setup_url": "https://deb.nodesource.com/setup_24.x",
        "node_min_major": 24,
        # cap V8 heap (MB) for memory-heavy build steps on small hosts; null = node default
        "node_max_mb": None,
    },
    "state": {
        # default resolved at runtime to XDG data dir if empty
        "db": "",
    },
}

RAW = "https://raw.githubusercontent.com/"
RX_IMG = re.compile(r"https://raw\.githubusercontent\.com/TheGiddyLimit/homebrew-img/[^/]+/")
RX_MAIN = re.compile(r"https://raw\.githubusercontent\.com/TheGiddyLimit/homebrew/[^/]+/")
RX_RAW = re.compile(r"https://raw\.githubusercontent\.com/")

CONFIG_SEARCH = [
    os.environ.get("FETOOLS_MGR_CONFIG"),
    "./config.toml",
    str(Path.home() / ".config" / "5etools-mgr" / "config.toml"),
    "/etc/5etools-mgr/config.toml",
]


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | None) -> tuple[dict, str | None]:
    cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
    used = None
    candidates = [path] if path else CONFIG_SEARCH
    for c in candidates:
        if not c:
            continue
        p = Path(c).expanduser()
        if p.is_file():
            if tomllib is None:
                die("Python 3.11+ (tomllib) required to read a config file")
            with open(p, "rb") as f:
                cfg = _deep_merge(cfg, tomllib.load(f))
            used = str(p)
            break
    # resolve dynamic defaults
    if not cfg["state"]["db"]:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        cfg["state"]["db"] = str(Path(xdg) / "5etools-mgr" / "state.db")
    return cfg, used


# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #
_TTY = sys.stdout.isatty()


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def info(msg: str) -> None:
    print(_c("36", "›") + " " + msg, flush=True)


def ok(msg: str) -> None:
    print(_c("32", "✓") + " " + msg, flush=True)


def warn(msg: str) -> None:
    print(_c("33", "!") + " " + msg, file=sys.stderr, flush=True)


def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(_c("31", "✗") + " " + msg, file=sys.stderr)
    sys.exit(code)


def run(cmd: list[str], cwd: str | Path | None = None, check: bool = True,
        capture: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    if capture:
        return subprocess.run(cmd, cwd=cwd, check=check, env=env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return subprocess.run(cmd, cwd=cwd, check=check, env=env)


def git(args: list[str], cwd: str | Path | None = None, capture: bool = False, check: bool = True):
    # `-c safe.directory=*` avoids "dubious ownership" when files are owned by www-data
    return run(["git", "-c", "safe.directory=*", *args], cwd=cwd, capture=capture, check=check)


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def db_connect(cfg: dict) -> sqlite3.Connection:
    dbp = Path(cfg["state"]["db"])
    dbp.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(dbp)
    con.row_factory = sqlite3.Row
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS available(
            filename TEXT PRIMARY KEY, category TEXT, src_path TEXT,
            names TEXT, abbrevs TEXT);
        CREATE TABLE IF NOT EXISTS sources(abbrev TEXT PRIMARY KEY, src_path TEXT);
        CREATE TABLE IF NOT EXISTS installed(
            filename TEXT PRIMARY KEY, category TEXT, src_path TEXT,
            sha256 TEXT, repo_commit TEXT, installed_at TEXT, updated_at TEXT);
        """
    )
    con.commit()
    return con


def meta_set(con, key, value):
    con.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    con.commit()


def meta_get(con, key, default=None):
    r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


# --------------------------------------------------------------------------- #
# Repos
# --------------------------------------------------------------------------- #
# git transport hardening for large clones over flaky/proxied links
CLONE_GIT_OPTS = [
    "-c", "http.version=HTTP/1.1",
    "-c", "http.postBuffer=524288000",
    "-c", "http.lowSpeedLimit=1000",
    "-c", "http.lowSpeedTime=60",
]


def ensure_repo(url: str, dest: str, branch: str, *, depth: int | None = 1,
                retries: int = 4) -> bool:
    """Clone the repo if absent. Returns True if it was freshly cloned.

    Uses a shallow single-branch clone by default (depth=1) — we only ever need the
    current files, not history — and retries with HTTP/1.1 + large buffers because the
    mirror occasionally drops large transfers mid-stream.
    """
    d = Path(dest)
    if (d / ".git").is_dir():
        return False
    if d.exists() and any(d.iterdir()):
        warn(f"{dest} exists but is not a git repo; leaving as-is")
        return False
    d.parent.mkdir(parents=True, exist_ok=True)
    args = ["clone", "--branch", branch, "--single-branch"]
    if depth:
        args += ["--depth", str(depth)]
    args += [url, dest]
    for attempt in range(1, retries + 1):
        info(f"cloning {url} -> {dest} (attempt {attempt}/{retries})")
        r = run(["git", "-c", "safe.directory=*", *CLONE_GIT_OPTS, *args], check=False)
        if r.returncode == 0:
            return True
        warn(f"clone failed (rc={r.returncode}); cleaning up and retrying")
        shutil.rmtree(d, ignore_errors=True)
    die(f"could not clone {url} after {retries} attempts (network/mirror issue)")


def repo_head(dest: str) -> str:
    try:
        return git(["rev-parse", "--short", "HEAD"], cwd=dest, capture=True).stdout.strip()
    except Exception:
        return "?"


def pull(dest: str, *, fatal: bool = True) -> None:
    # Fail fast (low-speed timeout) so an unreachable remote falls back to the local
    # mirror in seconds instead of hanging — homebrew management must not block on the network.
    r = run(["git", "-c", "safe.directory=*", *CLONE_GIT_OPTS, "pull", "--ff-only"],
            cwd=dest, check=False, capture=True)
    if r.returncode != 0:
        last = r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "unknown"
        msg = f"pull failed in {dest}: {last}"
        if fatal:
            die(msg)
        warn(msg + " — continuing with the local mirror")


def brew_sync(cfg: dict, con: sqlite3.Connection, *, pull_repos: bool = True) -> None:
    """Ensure homebrew repos exist, optionally pull, then (re)index into sqlite."""
    repo_dir = cfg["homebrew"]["repo_dir"]
    fresh_repo = ensure_repo(cfg["homebrew"]["repo"], repo_dir, cfg["homebrew"]["repo_branch"])
    fresh_img = False
    if cfg["images"]["mode"] == "mirror":
        fresh_img = ensure_repo(cfg["homebrew"]["img_repo"], cfg["homebrew"]["img_dir"], cfg["homebrew"]["img_branch"])
    if pull_repos and not fresh_repo:  # a fresh clone is already at HEAD
        info("pulling homebrew repo")
        pull(repo_dir, fatal=False)
    if (pull_repos and cfg["images"]["mode"] == "mirror" and not fresh_img
            and Path(cfg["homebrew"]["img_dir"], ".git").is_dir()):
        info("pulling homebrew-img repo")
        pull(cfg["homebrew"]["img_dir"], fatal=False)
    _reindex(repo_dir, con)
    meta_set(con, "repo_commit", repo_head(repo_dir))
    meta_set(con, "synced_at", _now())
    if cfg["images"]["mode"] == "mirror" and Path(cfg["homebrew"]["img_dir"], ".git").is_dir():
        meta_set(con, "img_commit", repo_head(cfg["homebrew"]["img_dir"]))
    ok(f"indexed {con.execute('SELECT COUNT(*) c FROM available').fetchone()['c']} brews")


def _reindex(repo_dir: str, con: sqlite3.Connection) -> None:
    root = Path(repo_dir)
    # enrichment from generated metadata (best-effort)
    meta = {}
    mp = root / "_generated" / "index-meta.json"
    if mp.is_file():
        meta = json.loads(mp.read_text())
    con.execute("DELETE FROM available")
    rows = []
    for cat_dir in sorted(root.iterdir()):
        if not cat_dir.is_dir() or cat_dir.name.startswith(("_", ".")):
            continue
        for jf in cat_dir.rglob("*.json"):
            fn = jf.name
            rel = str(jf.relative_to(root))
            m = meta.get(fn, {})
            rows.append((fn, cat_dir.name, rel,
                         json.dumps(m.get("n", [])), json.dumps(m.get("a", []))))
    con.executemany("INSERT OR REPLACE INTO available VALUES(?,?,?,?,?)", rows)
    # source-abbrev -> path map (drives dependency resolution)
    con.execute("DELETE FROM sources")
    sp = root / "_generated" / "index-sources.json"
    if sp.is_file():
        src = json.loads(sp.read_text())
        con.executemany("INSERT OR REPLACE INTO sources VALUES(?,?)", list(src.items()))
    con.commit()


# --------------------------------------------------------------------------- #
# Brew resolution / dependency graph
# --------------------------------------------------------------------------- #
def available_map(con) -> dict[str, sqlite3.Row]:
    return {r["filename"]: r for r in con.execute("SELECT * FROM available")}


def installed_set(con) -> set[str]:
    return {r["filename"] for r in con.execute("SELECT filename FROM installed")}


def resolve(con, query: str) -> str:
    """Resolve a user query to a single available brew filename, else raise."""
    avail = available_map(con)
    if query in avail:
        return query
    # category/filename
    for fn, r in avail.items():
        if r["src_path"] == query or r["src_path"].endswith("/" + query):
            return fn
    q = query.lower()
    hits = []
    for fn, r in avail.items():
        hay = " ".join([fn, " ".join(json.loads(r["names"] or "[]")),
                        " ".join(json.loads(r["abbrevs"] or "[]"))]).lower()
        if q in hay:
            hits.append(fn)
    if len(hits) == 1:
        return hits[0]
    if not hits:
        die(f"no brew matches '{query}' (try: 5etools-mgr brew search ...)")
    die("ambiguous '%s' — matches:\n  %s" % (query, "\n  ".join(sorted(hits)[:25])))


def collect_with_deps(con, start: list[str]) -> list[str]:
    """Transitively add homebrew dependencies (via _meta.dependencies -> source abbrevs)."""
    avail = available_map(con)
    src = {r["abbrev"]: r["src_path"] for r in con.execute("SELECT * FROM sources")}
    repo_dir = Path(con_cfg["homebrew"]["repo_dir"])
    want: list[str] = []
    seen: set[str] = set()
    queue = list(start)
    while queue:
        fn = queue.pop(0)
        if fn in seen:
            continue
        seen.add(fn)
        if fn not in avail:
            warn(f"unknown brew '{fn}' skipped")
            continue
        want.append(fn)
        jf = repo_dir / avail[fn]["src_path"]
        try:
            deps = (json.loads(jf.read_text()).get("_meta", {}) or {}).get("dependencies") or {}
        except Exception:
            deps = {}
        for _ent, abbrevs in deps.items():
            for ab in abbrevs:
                p = src.get(ab)
                if p:  # homebrew dependency
                    depfn = Path(p).name
                    if depfn not in seen:
                        queue.append(depfn)
                # else: official source already shipped with the site -> skip
    return want


# --------------------------------------------------------------------------- #
# Image URL rewriting
# --------------------------------------------------------------------------- #
def rewrite_images(text: str, cfg: dict) -> str:
    mode = cfg["images"]["mode"]
    img, main, gh = (cfg["images"]["serve_img"], cfg["images"]["serve_main"], cfg["images"]["serve_gh"])
    if mode == "mirror":
        text = RX_IMG.sub(img, text)
        text = RX_MAIN.sub(main, text)
        text = RX_RAW.sub(gh, text)  # any leftover raw.gh (e.g. UA repo) -> proxy
    elif mode == "proxy":
        text = RX_RAW.sub(gh, text)
    # lazy mode handled by caller (download subset) then same as mirror
    return text


# --------------------------------------------------------------------------- #
# Install / uninstall
# --------------------------------------------------------------------------- #
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def brew_dir(cfg) -> Path:
    return Path(cfg["site"]["dir"]) / "homebrew"


def copy_brew(cfg: dict, con, fn: str) -> str:
    """Copy a brew file from the repo into the site homebrew/ dir, rewriting image URLs."""
    avail = available_map(con)
    if fn not in avail:
        die(f"'{fn}' not in available index")
    src = Path(cfg["homebrew"]["repo_dir"]) / avail[fn]["src_path"]
    dst = brew_dir(cfg) / fn
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(rewrite_images(src.read_text(), cfg))
    return avail[fn]["src_path"]


def do_install(cfg, con, filenames: list[str], *, resolve_deps: bool = True) -> list[str]:
    final = collect_with_deps(con, filenames) if resolve_deps else filenames
    extra = [f for f in final if f not in set(filenames)]
    if extra:
        info("pulling in dependencies: " + ", ".join(extra))
    avail = available_map(con)
    commit = meta_get(con, "repo_commit", "?")
    for fn in final:
        sp = copy_brew(cfg, con, fn)
        h = _sha256(brew_dir(cfg) / fn)
        con.execute(
            "INSERT INTO installed(filename,category,src_path,sha256,repo_commit,installed_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(filename) DO UPDATE SET "
            "sha256=excluded.sha256, repo_commit=excluded.repo_commit, updated_at=excluded.updated_at",
            (fn, avail[fn]["category"], sp, h, commit, _now(), _now()))
    con.commit()
    return final


def do_uninstall(cfg, con, filenames: list[str], *, force: bool = False) -> list[str]:
    inst = installed_set(con)
    avail = available_map(con)
    targets = [f for f in filenames if f in inst]
    missing = [f for f in filenames if f not in inst]
    for m in missing:
        warn(f"'{m}' is not installed")
    # protect dependencies of still-installed brews
    if not force and targets:
        remaining = inst - set(targets)
        src = {r["abbrev"]: Path(r["src_path"]).name for r in con.execute("SELECT * FROM sources")}
        # provided-abbrev -> filename (a brew "provides" its own source abbrevs)
        provides = {}
        for fn in targets:
            for ab in json.loads(avail.get(fn, {"abbrevs": "[]"})["abbrevs"] or "[]"):
                provides.setdefault(ab, fn)
        needed_by = {}
        repo_dir = Path(cfg["homebrew"]["repo_dir"])
        for rfn in remaining:
            r = avail.get(rfn)
            if not r:
                continue
            try:
                deps = (json.loads((repo_dir / r["src_path"]).read_text())
                        .get("_meta", {}) or {}).get("dependencies") or {}
            except Exception:
                deps = {}
            for _e, abbrevs in deps.items():
                for ab in abbrevs:
                    if ab in provides:
                        needed_by.setdefault(provides[ab], []).append(rfn)
        blocked = [t for t in targets if t in needed_by]
        for b in blocked:
            warn(f"keeping '{b}' — still required by: {', '.join(needed_by[b])} (use --force to remove)")
        targets = [t for t in targets if t not in needed_by]
    for fn in targets:
        p = brew_dir(cfg) / fn
        if p.exists():
            p.unlink()
        con.execute("DELETE FROM installed WHERE filename=?", (fn,))
    con.commit()
    return targets


def write_index(cfg, con) -> None:
    bd = brew_dir(cfg)
    bd.mkdir(parents=True, exist_ok=True)
    idx = bd / "index.json"
    readme = None
    if idx.is_file():
        try:
            readme = json.loads(idx.read_text()).get("readme")
        except Exception:
            readme = None
    if readme is None:
        readme = [
            "This file is an index for other homebrew files in this directory.",
            "Managed by 5etools-mgr — do not edit by hand.",
        ]
    to_import = sorted(p.name for p in bd.glob("*.json") if p.name != "index.json")
    idx.write_text(json.dumps({"readme": readme, "toImport": to_import}, indent=2, ensure_ascii=False))


# --------------------------------------------------------------------------- #
# Site build
# --------------------------------------------------------------------------- #
def _node_env(cfg, node_max_mb: int | None = None) -> dict:
    env = dict(os.environ)
    if node_max_mb:
        # cap V8 heap so memory-heavy generators degrade gracefully on small hosts
        env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "") + f" --max-old-space-size={node_max_mb}").strip()
    return env


def npm(cfg, *args: str, node_max_mb: int | None = None) -> None:
    run(["npm", *args], cwd=cfg["site"]["dir"], env=_node_env(cfg, node_max_mb))


def ensure_deps(cfg) -> None:
    if not (Path(cfg["site"]["dir"]) / "node_modules").is_dir():
        info("installing site dependencies (npm ci)")
        npm(cfg, "ci")


def rebuild_sw(cfg) -> None:
    ensure_deps(cfg)
    info("building production service worker")
    npm(cfg, "run", "build:sw:prod")
    fix_perms(cfg)
    if not (Path(cfg["site"]["dir"]) / "sw.js").is_file():
        die("sw.js was not produced — service worker build failed")
    ok("service worker rebuilt")


def build_site(cfg, *, seo: bool) -> None:
    info("building site (gen + css + service worker)")
    ensure_deps(cfg)
    maxmb = cfg["build"].get("node_max_mb")
    # Upstream's `npm run build` is `clean-jsons && gen && build:css && build:sw:prod`. We run
    # every step EXCEPT `clean-jsons`: it canonicalizes JSON the upstream maintainers commit
    # themselves (our ./data is already canonical, and `gen` doesn't depend on it), and on our
    # dropped-in homebrew it only re-formats files (pointless) and rewrites index.json's toImport
    # — smart-quote -> ASCII — desyncing it from the unchanged on-disk filenames -> 404s. Parsing
    # the script (rather than hardcoding steps) keeps us tracking upstream's build composition.
    pkg = json.loads((Path(cfg["site"]["dir"]) / "package.json").read_text())
    steps = [s.strip() for s in pkg["scripts"]["build"].split("&&")]
    if not any("clean-jsons" in s for s in steps):
        # upstream build no longer contains clean-jsons — nothing to skip, run it verbatim
        npm(cfg, "run", "build", node_max_mb=maxmb)
    else:
        for step in steps:
            if not step or "clean-jsons" in step:
                continue
            run(shlex.split(step), cwd=cfg["site"]["dir"], env=_node_env(cfg, maxmb))
    if seo:
        info("building SEO pages")
        try:
            npm(cfg, "run", "build:seo", node_max_mb=maxmb)
        except subprocess.CalledProcessError:
            # SEO is optional (search-engine indexing only) and is the most memory-hungry
            # step — never let it block a deploy on a small host.
            warn("SEO build failed (often OOM on low-RAM hosts) — skipping; site is fully functional")


def fix_perms(cfg) -> None:
    user = cfg["site"]["www_user"]
    if os.geteuid() != 0:
        return
    try:
        run(["chown", "-R", f"{user}:{user}", cfg["site"]["dir"]])
    except Exception as e:  # pragma: no cover
        warn(f"chown skipped: {e}")


def guard_is_deployed(cfg) -> None:
    u = Path(cfg["site"]["dir"]) / "js" / "utils.js"
    if not u.is_file():
        return
    txt = u.read_text()
    if re.search(r"IS_DEPLOYED\s*=\s*undefined", txt):
        return
    new = re.sub(r"(globalThis\.)?IS_DEPLOYED\s*=\s*\"[^\"]*\";",
                 "globalThis.IS_DEPLOYED = undefined;", txt, count=1)
    if new != txt:
        u.write_text(new)
        warn("re-enabled local homebrew loading (IS_DEPLOYED = undefined)")


# --------------------------------------------------------------------------- #
# Interactive picker
# --------------------------------------------------------------------------- #
def interactive_manage(cfg, con) -> None:
    if not sys.stdout.isatty():
        die("interactive picker needs a TTY — use 'brew list --plain' or explicit install/uninstall")
    brew_sync(cfg, con)
    try:
        from InquirerPy import inquirer
        from InquirerPy.base.control import Choice
    except ModuleNotFoundError:
        die("InquirerPy missing — run via uv (the shebang) so deps are provisioned")

    inst = installed_set(con)
    rows = list(con.execute("SELECT * FROM available"))

    def label(r):
        names = json.loads(r["names"] or "[]")
        nm = names[0] if names else r["filename"].rsplit(".json", 1)[0]
        return f"[{r['category']}] {nm} — {r['filename']}"

    rows.sort(key=lambda r: (r["filename"] not in inst, r["filename"].lower()))
    choices = [Choice(value=r["filename"], name=label(r), enabled=(r["filename"] in inst)) for r in rows]

    selected = inquirer.fuzzy(
        message="Select brews to install/uninstall (installed are pre-checked):",
        choices=choices, multiselect=True, border=True, max_height="75%",
        instruction="[type=filter  Tab=toggle  ^A=all  ^R=invert  Enter=apply]",
        long_instruction=(
            "Type to fuzzy-filter. Tab / Shift-Tab toggles the highlighted brew (● = selected) and "
            "moves down / up. Ctrl-A selects all; Ctrl-R inverts. Arrows move without toggling. "
            "Enter applies: newly-checked are installed, unchecked are removed."
        ),
        marker="● ",
    ).execute()

    sel = set(selected)
    to_install = sorted(sel - inst)
    to_uninstall = sorted(inst - sel)
    if not to_install and not to_uninstall:
        info("no changes")
        return
    if to_install:
        print(_c("32", "install:") + "\n  " + "\n  ".join(to_install))
    if to_uninstall:
        print(_c("31", "uninstall:") + "\n  " + "\n  ".join(to_uninstall))
    if not inquirer.confirm(message="Apply these changes?", default=True).execute():
        info("aborted")
        return
    if to_uninstall:
        do_uninstall(cfg, con, to_uninstall)
    if to_install:
        do_install(cfg, con, to_install)
    write_index(cfg, con)
    fix_perms(cfg)
    rebuild_sw(cfg)
    ok("done")


# --------------------------------------------------------------------------- #
# nginx wiring
# --------------------------------------------------------------------------- #
def nginx_snippet(cfg) -> str:
    im = cfg["images"]
    lines = [
        "# Managed by 5etools-mgr — homebrew image serving + service-worker headers",
        "location = /sw.js {",
        '    add_header Cache-Control "no-cache, no-store, must-revalidate" always;',
        "    expires off;",
        "    try_files $uri =404;",
        "}",
    ]
    if im["mode"] == "mirror":
        lines += [
            f"location {im['serve_img']} {{ alias {cfg['homebrew']['img_dir']}/; access_log off; expires 30d; }}",
            f"location {im['serve_main']} {{ alias {cfg['homebrew']['repo_dir']}/; access_log off; expires 30d; }}",
        ]
    lines += [
        f"location {im['serve_gh']} {{",
        "    proxy_pass https://raw.githubusercontent.com/;",
        "    proxy_set_header Host raw.githubusercontent.com;",
        "    proxy_ssl_server_name on;",
        "    proxy_cache_valid 200 30d;",
        "    expires 30d;",
        "}",
    ]
    return "\n".join(lines) + "\n"


def configure_nginx(cfg) -> None:
    if not cfg["images"]["manage_nginx"]:
        return
    snip = Path(cfg["images"]["nginx_snippet"])
    site = Path(cfg["images"]["nginx_site"])
    if os.geteuid() != 0:
        warn("not root — skipping nginx config; snippet content:\n" + nginx_snippet(cfg))
        return
    snip.parent.mkdir(parents=True, exist_ok=True)
    snip.write_text(nginx_snippet(cfg))
    ok(f"wrote {snip}")
    include = f"include {snip};"
    if not site.is_file():
        warn(f"nginx site {site} not found — add `{include}` to your TLS server block manually")
        return
    txt = site.read_text()
    if include in txt:
        info("nginx include already present")
    else:
        backup = site.with_suffix(site.suffix + ".5etools-mgr.bak")
        backup.write_text(txt)
        # insert include after the first server_name line inside the 443 block
        m = re.search(r"(listen\s+443[^}]*?server_name[^\n;]*;)", txt, re.S)
        if not m:
            m = re.search(r"(server_name[^\n;]*;)", txt)
        if not m:
            warn(f"could not locate a server block; add `{include}` manually")
            return
        txt = txt[:m.end()] + f"\n    {include}" + txt[m.end():]
        site.write_text(txt)
        info(f"added include to {site} (backup: {backup})")
    # validate + reload, rollback on failure
    r = run(["nginx", "-t"], check=False, capture=True)
    if r.returncode != 0:
        warn("nginx -t failed:\n" + r.stderr)
        bak = site.with_suffix(site.suffix + ".5etools-mgr.bak")
        if bak.is_file():
            site.write_text(bak.read_text())
            warn("reverted nginx site change")
        return
    run(["systemctl", "reload", "nginx"], check=False)
    ok("nginx reloaded")


# --------------------------------------------------------------------------- #
# Node / uv bootstrap
# --------------------------------------------------------------------------- #
def node_major() -> int | None:
    exe = shutil.which("node")
    if not exe:
        return None
    try:
        v = run([exe, "-v"], capture=True).stdout.strip().lstrip("v")
        return int(v.split(".")[0])
    except Exception:
        return None


def ensure_node(cfg) -> None:
    maj = node_major()
    need = cfg["build"]["node_min_major"]
    if maj and maj >= need:
        info(f"node v{maj} present")
        return
    if os.geteuid() != 0 or not shutil.which("apt-get"):
        die(f"node >= {need} required; install it manually (found: {maj})")
    info("installing Node via NodeSource")
    setup = run(["bash", "-c", f"curl -fsSL {cfg['build']['node_setup_url']} | bash -"], check=False)
    if setup.returncode != 0:
        die("NodeSource setup failed")
    run(["apt-get", "install", "-y", "nodejs"])
    ok(f"installed node {run(['node','-v'], capture=True).stdout.strip()}")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
con_cfg: dict = {}  # set in main() so deep helpers can read homebrew paths


def cmd_install(cfg, con, args) -> None:
    ensure_node(cfg)
    ensure_repo(cfg["site"]["src_repo"], cfg["site"]["dir"], cfg["site"]["src_branch"])
    ensure_repo(cfg["site"]["img_repo"], str(Path(cfg["site"]["dir"]) / "img"), cfg["site"]["img_branch"])
    brew_sync(cfg, con)
    guard_is_deployed(cfg)
    # migrate any pre-existing brews into the DB
    for p in brew_dir(cfg).glob("*.json"):
        if p.name == "index.json":
            continue
        fn = p.name
        if not con.execute("SELECT 1 FROM installed WHERE filename=?", (fn,)).fetchone():
            r = con.execute("SELECT * FROM available WHERE filename=?", (fn,)).fetchone()
            con.execute("INSERT OR REPLACE INTO installed VALUES(?,?,?,?,?,?,?)",
                        (fn, r["category"] if r else "?", r["src_path"] if r else fn,
                         _sha256(p), meta_get(con, "repo_commit", "?"), _now(), _now()))
    con.commit()
    write_index(cfg, con)
    build_site(cfg, seo=cfg["build"]["seo"])
    wire(cfg)
    ok("install complete")


def symlink_cli() -> None:
    if os.geteuid() != 0:
        return
    target = Path("/usr/local/bin/5etools-mgr")
    self_path = Path(__file__).resolve()
    try:
        if target.is_symlink() or target.exists():
            target.unlink()
        target.symlink_to(self_path)
        ok(f"symlinked {target} -> {self_path}")
    except Exception as e:
        warn(f"symlink skipped: {e}")


def wire(cfg) -> None:
    """Idempotent post-build wiring: nginx image serving, PATH symlink, ownership."""
    configure_nginx(cfg)
    symlink_cli()
    fix_perms(cfg)


def cmd_wire(cfg, con, args) -> None:
    wire(cfg)
    ok("wiring complete")


def cmd_update(cfg, con, args) -> None:
    brew_sync(cfg, con)
    sdir = cfg["site"]["dir"]
    info("updating site repo")
    git(["checkout", "--", "homebrew/index.json"], cwd=sdir, check=False)
    pull(sdir)
    imgdir = Path(sdir) / "img"
    if (imgdir / ".git").is_dir():
        info("updating site images")
        pull(str(imgdir))
    guard_is_deployed(cfg)
    # upgrade installed brews to latest upstream
    inst = sorted(installed_set(con))
    if inst:
        info(f"upgrading {len(inst)} installed brews to latest")
        avail = available_map(con)
        for fn in inst:
            if fn in avail:
                copy_brew(cfg, con, fn)
                con.execute("UPDATE installed SET sha256=?, repo_commit=?, updated_at=? WHERE filename=?",
                            (_sha256(brew_dir(cfg) / fn), meta_get(con, "repo_commit", "?"), _now(), fn))
            else:
                warn(f"installed brew '{fn}' no longer upstream — keeping existing copy")
        con.commit()
    write_index(cfg, con)
    build_site(cfg, seo=(cfg["build"]["seo"] and not args.no_seo))
    fix_perms(cfg)
    ver = json.loads((Path(sdir) / "package.json").read_text()).get("version", "?")
    ok(f"updated to site v{ver}")


def cmd_brew(cfg, con, args) -> None:
    sub = args.brew_cmd
    if sub in (None, "list") and not getattr(args, "plain", False):
        interactive_manage(cfg, con)
        return
    if sub == "sync":
        brew_sync(cfg, con)
        return
    brew_sync(cfg, con, pull_repos=False)  # ensure index exists; cheap
    if sub == "list":
        inst = installed_set(con)
        rows = list(con.execute("SELECT * FROM available ORDER BY category, filename"))
        flt = (args.filter or "").lower()
        only_inst = args.installed
        for r in rows:
            fn = r["filename"]
            if only_inst and fn not in inst:
                continue
            line = f"{r['category']}/{fn}"
            if flt and flt not in line.lower():
                continue
            print(("* " if fn in inst else "  ") + line)
        return
    if sub == "search":
        q = args.term.lower()
        for r in con.execute("SELECT * FROM available ORDER BY filename"):
            hay = " ".join([r["filename"], " ".join(json.loads(r["names"] or "[]")),
                            " ".join(json.loads(r["abbrevs"] or "[]"))]).lower()
            if q in hay:
                print(f"{r['category']}/{r['filename']}")
        return
    if sub == "info":
        fn = resolve(con, args.query)
        r = con.execute("SELECT * FROM available WHERE filename=?", (fn,)).fetchone()
        inst = fn in installed_set(con)
        print(json.dumps({
            "filename": fn, "category": r["category"], "src_path": r["src_path"],
            "names": json.loads(r["names"] or "[]"), "abbrevs": json.loads(r["abbrevs"] or "[]"),
            "installed": inst,
        }, indent=2, ensure_ascii=False))
        return
    if sub == "install":
        fns = [resolve(con, q) for q in args.queries]
        done = do_install(cfg, con, fns, resolve_deps=not args.no_deps)
        write_index(cfg, con)
        fix_perms(cfg)
        if not args.no_sw:
            rebuild_sw(cfg)
        ok("installed: " + ", ".join(done))
        return
    if sub == "uninstall":
        # accept names or queries; match against installed first
        inst = installed_set(con)
        names = []
        for q in args.queries:
            if q in inst:
                names.append(q)
            else:
                names.append(resolve(con, q))
        done = do_uninstall(cfg, con, names, force=args.force)
        write_index(cfg, con)
        fix_perms(cfg)
        if done and not args.no_sw:
            rebuild_sw(cfg)
        ok("uninstalled: " + (", ".join(done) if done else "(nothing)"))
        return


def cmd_rebuild_sw(cfg, con, args) -> None:
    rebuild_sw(cfg)


def cmd_status(cfg, con, args) -> None:
    sdir = Path(cfg["site"]["dir"])
    pkg = sdir / "package.json"
    ver = json.loads(pkg.read_text()).get("version", "?") if pkg.is_file() else "(no site)"
    sw = sdir / "sw.js"
    swinfo = time.strftime("%Y-%m-%d %H:%M", time.localtime(sw.stat().st_mtime)) if sw.is_file() else "MISSING"
    n = node_major()
    print(f"site:        {sdir}  v{ver}")
    print(f"  src @ {repo_head(str(sdir))}   img @ {repo_head(str(sdir / 'img'))}")
    print(f"  sw.js:     {swinfo}")
    print(f"homebrew:    {cfg['homebrew']['repo_dir']} @ {meta_get(con, 'repo_commit', '?')}  (synced {meta_get(con,'synced_at','never')})")
    print(f"  available: {con.execute('SELECT COUNT(*) c FROM available').fetchone()['c']}")
    print(f"  installed: {con.execute('SELECT COUNT(*) c FROM installed').fetchone()['c']}")
    # homebrew image repo (mirror mode)
    imgdir = Path(cfg["homebrew"]["img_dir"])
    if cfg["images"]["mode"] == "mirror":
        if (imgdir / ".git").is_dir():
            print(f"hb-images:   {imgdir} @ {repo_head(str(imgdir))}  (mirror)")
        else:
            print(f"hb-images:   {imgdir}  MISSING (run 'brew sync')")
    else:
        print(f"hb-images:   mode={cfg['images']['mode']} (proxy via {cfg['images']['serve_gh']})")
    print(f"node:        v{n}" if n else "node:        (missing)")


def cmd_config(cfg, con, args) -> None:
    print(json.dumps(cfg, indent=2))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="5etools-mgr", description="Self-host manager for 5etools")
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--version", action="version", version=f"5etools-mgr {VERSION}")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("install", help="wire everything: node, repos, build, nginx, symlink")

    up = sub.add_parser("update", help="pull repos, upgrade brews, rebuild site + service worker")
    up.add_argument("--no-seo", action="store_true", help="skip SEO page generation")

    b = sub.add_parser("brew", help="manage homebrew (interactive by default)")
    bs = b.add_subparsers(dest="brew_cmd")
    bl = bs.add_parser("list", help="interactive picker (or --plain for text)")
    bl.add_argument("--plain", action="store_true")
    bl.add_argument("--installed", action="store_true")
    bl.add_argument("filter", nargs="?")
    bs.add_parser("sync", help="refresh local homebrew clone + index")
    se = bs.add_parser("search"); se.add_argument("term")
    bi = bs.add_parser("info"); bi.add_argument("query")
    ins = bs.add_parser("install"); ins.add_argument("queries", nargs="+")
    ins.add_argument("--no-sw", action="store_true"); ins.add_argument("--no-deps", action="store_true")
    un = bs.add_parser("uninstall"); un.add_argument("queries", nargs="+")
    un.add_argument("--no-sw", action="store_true"); un.add_argument("--force", action="store_true")

    sub.add_parser("rebuild-sw", help="rebuild the production service worker")
    sub.add_parser("wire", help="(re)apply nginx config + PATH symlink + ownership")
    sub.add_parser("status", help="show site/homebrew/state status")
    sub.add_parser("config", help="print resolved configuration")
    return p


def main(argv: list[str]) -> int:
    p = build_parser()
    args = p.parse_args(argv)
    cfg, used = load_config(args.config)
    global con_cfg
    con_cfg = cfg
    con = db_connect(cfg)

    if args.cmd is None:
        p.print_help()
        return 0
    if used:
        info(f"config: {used}")

    dispatch = {
        "install": cmd_install,
        "update": cmd_update,
        "brew": cmd_brew,
        "rebuild-sw": cmd_rebuild_sw,
        "wire": cmd_wire,
        "status": cmd_status,
        "config": cmd_config,
    }
    # default brew subcommand
    if args.cmd == "brew" and getattr(args, "brew_cmd", None) is None:
        args.brew_cmd = None
    try:
        dispatch[args.cmd](cfg, con, args)
    except subprocess.CalledProcessError as e:
        die(f"command failed ({e.returncode}): {' '.join(map(str, e.cmd))}")
    except KeyboardInterrupt:
        print()
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
