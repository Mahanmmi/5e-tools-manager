from __future__ import annotations

import hashlib
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from _5etools_mgr.output import info, warn, die

# --------------------------------------------------------------------------- #
# subprocess helpers
# --------------------------------------------------------------------------- #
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


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
