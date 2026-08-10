from __future__ import annotations

import hashlib
import os
import re
import select
import shutil
import sqlite3
import subprocess
import tarfile
import threading
import time
from pathlib import Path

from _5etools_mgr.output import info, warn, die, active_sink

# --------------------------------------------------------------------------- #
# subprocess helpers
# --------------------------------------------------------------------------- #
def run(cmd: list[str], cwd: str | Path | None = None, check: bool = True,
        capture: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    if capture:
        return subprocess.run(cmd, cwd=cwd, check=check, env=env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return subprocess.run(cmd, cwd=cwd, check=check, env=env)


# --------------------------------------------------------------------------- #
# GitPython plumbing
# --------------------------------------------------------------------------- #
# GitPython (`import git`) wraps the system `git` binary — it shells out under the hood, so the
# host still needs `git` on PATH (the Dockerfile runtime stage installs it). Imported lazily /
# guarded so `import _5etools_mgr.runtime` succeeds WITHOUT GitPython installed, keeping
# `make check`, `--help`, `config`, `status` runnable from a bare checkout. Any operation that
# actually touches git gates on `_require_git()`.
try:
    import git as _gp
except ModuleNotFoundError:
    _gp = None


def _require_git() -> None:
    if _gp is None:
        die("GitPython missing — rebuild the CLI (make build) or `pip install GitPython`")


# Every git invocation gets these config keys. They're applied as `GIT_CONFIG_*` env vars, which
# git treats as exactly equivalent to repeated `-c key=val` (command-line scope — never written to
# disk, which is what the `safe.directory=*` ownership workaround requires). One source of truth
# replaces the old scattered `-c` flags / CLONE_GIT_OPTS, and unlike the old code it now applies
# to EVERY op uniformly — including the post-failure `gc`, which previously missed core.filemode
# and the http.* transport hardening.
_GIT_CONFIG_PAIRS = [
    ("safe.directory",     "*"),          # operate on www-data-owned repos as root (dubious ownership)
    ("core.filemode",      "false"),      # ignore exec-bit drift (tarball extract -> mode-only diffs)
    ("http.version",       "HTTP/1.1"),   # transport hardening for flaky/proxied links
    ("http.postBuffer",    "524288000"),
    ("http.lowSpeedLimit", "1000"),       # <1KB/s stall detection ...
    ("http.lowSpeedTime",  "300"),        # ... abort after 5min so a stalled link fails fast. 60s was
    #   too aggressive for the image repo's blob fetch on a slow link (a blobless clone lazy-fetches
    #   new image blobs during reset --hard; a brief stall during server-side pack assembly would
    #   trip `curl 28 Operation too slow` and abort a legitimate, near-complete fetch). The wall-clock
    #   `pull_timeout` is the real bound; this just kills genuinely-dead links sooner.
]


def _git_config_env() -> dict[str, str]:
    """The project's git config as `GIT_CONFIG_*` env vars (one `-c key=val` per pair)."""
    env: dict[str, str] = {"GIT_CONFIG_COUNT": str(len(_GIT_CONFIG_PAIRS))}
    for i, (k, v) in enumerate(_GIT_CONFIG_PAIRS):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    return env


def _git_config_argv() -> list[str]:
    """The same config as flat `["-c","key=val",...]` argv — used by the `_pull_subprocess`
    fallback (the GitPython path uses the `_git_config_env` stamp instead)."""
    argv: list[str] = []
    for k, v in _GIT_CONFIG_PAIRS:
        argv += ["-c", f"{k}={v}"]
    return argv


# GitPython's `Repo(path)` constructor shells out to `git rev-parse` itself, and that internal
# call inherits ONLY `os.environ` — `repo.git.custom_environment(...)` (applied after construction)
# can't protect it, so a www-data-owned repo operated as root would fail "dubious ownership" at
# construction time. Stamping the config into `os.environ` once (locked, idempotent, constant
# values) covers every subprocess git spawns — constructor included. `GIT_CONFIG_*` affects only
# `git` invocations, so npm / nginx / curl / node in the same process are untouched. Mutating git
# ops are serialized by the job worker's `_MUTEX`; read-only callers each build a fresh Repo, so
# there is no cross-thread contention on this one-time stamp.
_ENV_STAMPED = False
_ENV_LOCK = threading.Lock()


def _ensure_git_env() -> None:
    global _ENV_STAMPED
    if _ENV_STAMPED:
        return
    with _ENV_LOCK:
        if not _ENV_STAMPED:
            os.environ.update(_git_config_env())
            _ENV_STAMPED = True


def _repo(dest: str | Path):
    """Open `dest` as a GitPython Repo (config env already stamped in). Each call builds a fresh
    Repo — its own `Git` object / `_environment`, no shared mutable state across callers/threads."""
    _require_git()
    _ensure_git_env()
    return _gp.Repo(str(dest))


def _clone(url: str, dest: str, **kw):
    """`Repo.clone_from` with the config env stamped in. Clone flags are passed verbatim via
    `multi_options` (raw argv tokens) so nothing depends on GitPython's kwarg->flag transform."""
    _require_git()
    _ensure_git_env()
    return _gp.Repo.clone_from(url, dest, **kw)


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def db_connect(cfg: dict) -> sqlite3.Connection:
    dbp = Path(cfg["state"]["db"])
    dbp.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(dbp)
    con.row_factory = sqlite3.Row
    # WAL + a busy timeout so the dashboard's reader threads (request handlers, SSE
    # streams) never hit "database is locked" while a long install/update job writes.
    # WAL persists in the DB header, so the single-process CLI benefits too; both pragmas
    # are cheap no-ops once already set.
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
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
        CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, kind TEXT, status TEXT, args TEXT,
            result TEXT, error TEXT, started_at TEXT, ended_at TEXT);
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
# All git config (transport hardening for flaky/proxied links, safe.directory, core.filemode)
# now lives in `_GIT_CONFIG_PAIRS` above and is applied uniformly via the `GIT_CONFIG_*` env.


# Written into `.git/` once a clone has fully completed (the atomic clone for git mode, or
# clone+download+extract+reset for tar+git). Lets `_repo_state` distinguish a finished repo
# from an interrupted one without a slow `git status`.
_BOOTSTRAP_MARKER = "5etools-bootstrapped"


def _has_partialclonefilter(d: Path) -> bool:
    """True if `dest/.git/config` sets partialclonefilter (a tar+git/blobless clone, not a
    plain shallow one)."""
    cfg = d / ".git" / "config"
    try:
        return cfg.is_file() and "partialclonefilter" in cfg.read_text()
    except Exception:
        return False


def _git_head_valid(d: Path) -> bool:
    """True if `dest` has a `.git` with a resolvable HEAD — a usable (if possibly stale) clone
    that tar+git can re-assemble from the cached tarball instead of re-cloning."""
    if not (d / ".git").is_dir():
        return False
    _require_git()
    _ensure_git_env()
    try:
        # `_gp.Git(path)` doesn't shell out at construction (unlike `Repo(path)`), so this is a
        # cheap, raise-free probe equivalent to the old `git rev-parse --verify HEAD` (check=False).
        return bool(_gp.Git(str(d)).rev_parse("--verify", "HEAD").strip())
    except Exception:          # not a git repo / corrupt HEAD — treat as invalid
        return False


def _repo_state(d: Path) -> str:
    """Classify a repo dir — kept cheap (no full `git status`):

    - 'complete': real `.git`, valid HEAD, populated working tree, bootstrap finished — i.e.
      pull-able. Reused as-is.
    - 'partial':  interrupted clone/extract, a stale non-git dir, or a broken HEAD. Re-bootstrapped.
    - 'missing':  nothing there yet. Cloned fresh.
    """
    if not d.exists() or not any(d.iterdir()):
        return "missing"
    if not (d / ".git").is_dir():
        return "partial"            # files without .git — extracted-without-clone / stale
    if not any(p for p in d.iterdir() if p.name != ".git"):
        return "partial"            # .git but no working-tree files — interrupted before extract
    if not _git_head_valid(d):
        return "partial"            # .git + files but no valid HEAD — corrupt/incomplete clone
    if (d / ".git" / _BOOTSTRAP_MARKER).is_file():
        return "complete"           # a 5etools-mgr clone that finished
    # No marker: either a pre-marker repo from an older version (complete) or a tar+git clone
    # whose extract/reset was interrupted (partial). A tar+git clone has partialclonefilter
    # set; a shallow/git clone is atomic, so .git+HEAD+files means it completed.
    return "partial" if _has_partialclonefilter(d) else "complete"


def ensure_repo(url: str, dest: str, branch: str, *, method: str = "tar+git",
                depth: int | None = 1, retries: int = 4) -> bool:
    """Ensure `dest` is a complete, pull-able git repo; (re)fetch it if missing or partial.

    Returns True if it (re)fetched, False if it reused an existing complete repo. A repo is
    *complete* when it has a `.git`, a valid HEAD, a populated working tree, and a finished
    bootstrap (marked) — so an interrupted clone/extract, a stale non-git dir, or a broken
    HEAD is detected and re-bootstrapped (reusing any complete cached tarball) rather than
    silently reused or left broken. `method="tar+git"` (default) bootstraps via a codeload
    tarball + a blobless git clone; `method="git"` does the legacy shallow clone.
    """
    d = Path(dest)
    state = _repo_state(d)
    if state == "complete":
        return False
    if state == "partial":
        if method == "tar+git" and _git_head_valid(d):
            # The blobless .git is still good — don't wipe it. _tar_git_clone re-assembles from
            # the cached tarball and `git pull`s to catch up (no re-clone, no re-download).
            info(f"{dest}: partial install with a usable .git — finishing the assembly")
        else:
            warn(f"{dest}: partial repo (interrupted install?) — removing and re-bootstrapping")
            shutil.rmtree(d, ignore_errors=True)
    d.parent.mkdir(parents=True, exist_ok=True)
    if method == "git":
        ok = _shallow_clone(url, dest, branch, depth, retries)
    else:
        ok = _tar_git_clone(url, dest, branch, retries)
    if ok:
        # Stamp last, so a clone interrupted anywhere before this line is treated as partial
        # on the next run and re-bootstrapped.
        try:
            (Path(dest) / ".git" / _BOOTSTRAP_MARKER).write_text("ok")
        except Exception:
            pass
    return ok


def _shallow_clone(url: str, dest: str, branch: str, depth: int | None,
                   retries: int) -> bool:
    """Legacy path: shallow single-branch `git clone`, retried with cleanup (git's pack
    protocol can't resume a partial clone, so each retry restarts it)."""
    # Flags as raw argv tokens (multi_options) so nothing depends on GitPython's kwarg->flag
    # transform; the config env (safe.directory / transport hardening) is stamped in by `_clone`.
    mo = ["--branch", branch, "--single-branch"]
    if depth:
        mo += ["--depth", str(depth)]
    for attempt in range(1, retries + 1):
        info(f"cloning {url} -> {dest} (attempt {attempt}/{retries})")
        try:
            _clone(url, dest, multi_options=mo)
            return True
        except _gp.GitCommandError as e:
            warn(f"clone failed (rc={e.status}); cleaning up and retrying")
            shutil.rmtree(Path(dest), ignore_errors=True)
    die(f"could not clone {url} after {retries} attempts (network/mirror issue)")


def _codeload_url(git_url: str, sha: str) -> str:
    """`https://github.com/ORG/REPO.git` -> `https://codeload.github.com/ORG/REPO/tar.gz/<sha>`."""
    m = re.match(r"https?://github\.com/(.+?)(?:\.git)?$", git_url)
    if not m:
        die(f"tar+git needs a github.com repo URL; got {git_url} "
            f"(set [repos].method = \"git\" for non-GitHub mirrors or LFS repos)")
    return f"https://codeload.github.com/{m.group(1)}/tar.gz/{sha}"


def _download_tarball(url: str, sha: str, dest: str, retries: int) -> Path:
    """Download the codeload tarball to a per-sha cache file, validating it's a real gzip tar.

    codeload.github.com does NOT support HTTP Range (it ignores `Range:` and always streams
    from byte 0), so byte-level resume (`curl -C -`) is impossible — a dropped transfer has
    to restart from the beginning, same as `git clone`'s pack. Two things compensate:

      1. A complete, valid cached tarball from a prior interrupted run is REUSED (so a re-run
         after a download that already finished doesn't re-pull GBs).
      2. Fresh attempts use `--retry` + `--retry-all-errors` (restart on any transient
         failure) and `--speed-time`/`--speed-limit` (abort a stalled connection fast so it
         retries instead of hanging on a flaky/proxied link).
    """
    tmp = Path(dest).parent / ".5etools-tarball-cache" / f"{sha}.tar.gz"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    if tmp.is_file() and tmp.stat().st_size > 0:
        try:
            with tarfile.open(tmp, "r:gz"):
                info(f"reusing cached tarball for {sha[:7]}")
                return tmp            # a complete download from a prior run — don't re-pull
        except Exception:
            tmp.unlink(missing_ok=True)   # stale/corrupt cache — re-download
    for attempt in range(1, retries + 1):
        info(f"downloading {url} (attempt {attempt}/{retries})")
        r = run(["curl", "-fL", "--retry", "5", "--retry-all-errors", "--retry-delay", "3",
                 "--speed-time", "30", "--speed-limit", "1000",  # <1KB/s for 30s -> abort+retry
                 "-o", str(tmp), url], check=False)
        if r.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            try:
                with tarfile.open(tmp, "r:gz"):  # validate before trusting
                    return tmp
            except Exception:
                warn(f"downloaded tarball for {sha} is corrupt; re-downloading")
                tmp.unlink(missing_ok=True)
        warn(f"download failed (rc={r.returncode}); will retry")
    die(f"could not download {url} after {retries} attempts")


def _extract_tarball(tmp: Path, dest: Path) -> None:
    """Extract file blobs into `dest`, stripping GitHub's top-level `ORG-REPO-<sha>/` prefix.
    Files only (dirs created on demand; symlinks/devices skipped); skips `.git` (dest already
    has one from the blobless clone) and any unsafe path."""
    with tarfile.open(tmp, "r:gz") as tf:
        members = tf.getmembers()
        if not members:
            return
        prefix = members[0].name.split("/", 1)[0]  # GitHub always wraps in one top dir
        plen = len(prefix) + 1
        for m in members:
            if not m.isfile():
                continue
            rel = m.name[plen:]
            if (not rel or rel.startswith("/") or ".." in rel.split("/")
                    or rel == ".git" or rel.startswith(".git/")):
                continue
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            with tf.extractfile(m) as fh:
                out.write_bytes(fh.read())
            # NB: write_bytes lands files 0644, stripping any 0755 git tracks — we don't restore
            # the mode; instead git is told core.filemode=false (see _GIT_CONFIG_PAIRS) so the
            # resulting mode-only diffs are ignored and never block a pull.


def _tar_git_clone(url: str, dest: str, branch: str, retries: int) -> bool:
    """Bootstrap `dest` as a real git repo using a codeload tarball for the file payload.

    Resumable: if `dest` already has a usable `.git` (a prior run finished the blobless clone
    but not the assembly — or assembled an older commit), it is REUSED (no re-clone). The file
    blobs come from the codeload tarball for HEAD (`_download_tarball` reuses a complete cached
    download, so an interrupted run doesn't re-pull GBs), `git reset --mixed HEAD` binds the
    index, and a reused older `.git` is caught up to the branch tip with `git pull --ff-only`
    (incremental — never a full re-download; a no-op if already at HEAD).

    Steps: blobless `git clone --filter=blob:none --no-checkout` (only if no usable .git) →
    resolve HEAD → codeload tarball (cached) → extract → `reset --mixed` → `pull` (if reused).

    GitHub-only (codeload); non-GitHub or Git-LFS repos must use `method="git"`.
    """
    d = Path(dest)
    fresh = False
    if _git_head_valid(d):
        info(f"tar+git: reusing existing .git at {dest}; re-assembling")
    else:
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
        d.parent.mkdir(parents=True, exist_ok=True)
        info(f"tar+git: blobless clone {url} -> {dest}")
        try:
            # `--filter=blob:none` (equals form) — GitPython splits each multi_options entry on
            # space, so the equals form is one argv token (and git accepts either form).
            _clone(url, dest, multi_options=[
                "--depth", "1", "--single-branch", "--no-checkout",
                "--filter=blob:none", "--branch", branch])
        except _gp.GitCommandError as e:
            shutil.rmtree(d, ignore_errors=True)
            die(f"tar+git: blobless clone failed for {url} (rc={e.status}); "
                f"set [repos].method = \"git\" for non-GitHub mirrors or LFS repos")
        fresh = True
    sha = _repo(dest).head.commit.hexsha
    if not sha:
        shutil.rmtree(d, ignore_errors=True)
        die(f"tar+git: could not resolve HEAD for {url}")
    tmp = _download_tarball(_codeload_url(url, sha), sha, dest, retries)  # reuses a cached tarball
    try:
        _extract_tarball(tmp, d)
    except Exception as e:
        die(f"tar+git: corrupt tarball for {url}: {e}")
    try:
        _repo(dest).git.reset("--mixed", "HEAD")   # bind the index to the extracted tree
    except _gp.GitCommandError:
        pass                                        # mirrors the old check=False
    if not fresh:
        # Reused an older .git: the cached tarball assembled an older commit. Catch up to the
        # branch tip incrementally (never a full re-download). No-op if already at HEAD.
        # Unbounded: this is install's bootstrap, which legitimately fetches large blobs to
        # reach tip on a flaky link — it must not be cut short by the update-time pull cap.
        pull(dest, fatal=False, timeout=0)
    tmp.unlink(missing_ok=True)   # assembly complete — free the cache (a re-run re-downloads)
    dirty = _repo(dest).git.status("--porcelain").strip()
    if dirty:
        # Shouldn't happen (tarball is archive/<HEAD> + ff pull); if it does, LFS pointers or a
        # force-push are the usual suspects. Keep the tree; surface it.
        warn(f"tar+git: {dest} tree differs from HEAD after assemble/pull — see `git status`")
    return True


def repo_head(dest: str) -> str:
    try:
        return _repo(dest).git.rev_parse("--short", "HEAD").strip()
    except Exception:
        return "?"


def _git_err(stderr: str) -> str:
    """Condense git stderr into the diagnostic lines. Git's real errors are prefixed with
    `error:`/`fatal:` (often followed by an indented file list); its *last* line is usually
    the least useful part — a bare `Aborting` or an informational `Updating a..b` — so the old
    "last line only" summary surfaced none of the cause (e.g. which file blocked the pull)."""
    lines = [ln for ln in (stderr or "").splitlines() if ln.strip()]
    if not lines:
        return "unknown"
    keep: list[str] = []
    for ln in lines:
        if ln.lstrip().startswith(("error:", "fatal:", "remote:")):
            keep.append(ln.strip())
        elif keep and (ln.startswith(("\t", " ")) or ln.startswith("- ")):  # file list under it
            keep.append(ln.strip())
    if not keep:   # no prefixed error line — keep everything but git's terse conclusions
        keep = [ln.strip() for ln in lines
                if not ln.lstrip().startswith(("Aborting", "Updating", "From ", "warning:"))]
    if not keep:
        keep = [lines[-1].strip()]
    return " ; ".join(dict.fromkeys(keep))[:500]   # de-dup, preserve order, cap length


def _looks_like_conn_reset(text: str) -> bool:
    """True when git aborted a fetch without emitting a `fatal:`/`error:` cause — i.e. the
    remote/proxy dropped the upload-pack connection mid-fetch (git prints a bare `Aborting`, often
    right after a `POST git-upload-pack` line, and no diagnosis). This is the flaky/restricted-egress
    failure mode; distinguishing it from a real git error keeps the warning actionable."""
    t = text or ""
    if not t.strip():
        return False
    if not any(ln.lstrip().startswith(("Aborting", "POST git-upload-pack")) for ln in t.splitlines()):
        return False
    return not any(ln.lstrip().startswith(("error:", "fatal:")) for ln in t.splitlines())


# Per-pull wall-clock cap (seconds). A stalled fetch on a flaky link should fail the pull (and
# keep the existing mirror) rather than hang a dashboard job forever — git's own low-speed timer
# complements but can't replace this (it doesn't cover every stall phase). This is a SINGLE cap
# applied to every `update` / `brew sync` pull; the authoritative value is `[repos].pull_timeout`
# in config (override per-run via CLI `--pull-timeout` or the dashboard field). 0 = no cap.
#
# `PULL_TIMEOUT` is the default for `pull()` and matches the config default; `LONG_PULL_TIMEOUT`
# is the preset behind the deprecated `--long-pull` flag. The install bootstrap catch-up pull is
# always unbounded (see `_tar_git_clone`) — a first install must finish fetching the multi-GB
# image repos, so this cap does NOT apply there.
PULL_TIMEOUT = 1800       # 30 min — fits the multi-GB image deltas (the slowest pull)
LONG_PULL_TIMEOUT = 3600  # 1h — `--long-pull` preset for far-behind repos on a slow link


def pull_timeout_for(cfg: dict, override: int | None = None) -> int:
    """The effective per-pull timeout (seconds): `override` (from CLI / dashboard) if given, else
    `[repos].pull_timeout`. 0 means no cap (unbounded). Used by every recurring update/brew-sync
    pull; the install bootstrap catch-up pull bypasses this (always unbounded)."""
    if override is not None:
        return int(override)
    return int(cfg.get("repos", {}).get("pull_timeout", PULL_TIMEOUT))


def _stream(cmd: list[str], cwd: str | Path | None, on_line, *,
            heartbeat=None, heartbeat_interval: float = 5.0) -> tuple[int, str]:
    """Run `cmd`, streaming merged stdout+stderr to `on_line` as produced — split on \\r OR \\n so
    git's in-place `Receiving objects: X%` updates (\\r-terminated) arrive live, not just the
    \\n phase ends. Returns (returncode, full_output). Reads the pipe with `select`+`os.read` on an
    UNBUFFERED stream (bufsize=0) so the read can be time-bounded — without that, Python's
    BufferedReader would hide buffered bytes from `select` and stall. The coreutils `timeout`
    wrapper relays git's output, so streaming still works under a bounded pull, and a timeout-kill
    closes the pipe -> os.read hits EOF -> loop ends.

    `heartbeat` (a no-arg callable) fires once per `heartbeat_interval` of SILENCE — i.e. when git
    emits nothing for that long. The blobless `reset --hard` fetches its new blobs with zero stderr
    output (git emits no progress for the on-demand fetch), so without a heartbeat the feed would go
    dark for the entire (sometimes minutes-long) download; the heartbeat (see `_download_heartbeat`)
    reports elapsed time so it's clearly alive, not hung. No `heartbeat` => a plain blocking read,
    byte-identical to the original behavior."""
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, bufsize=0)
    fd = proc.stdout.fileno()
    out: list[bytes] = []
    buf = ""
    try:
        while True:
            ready, _, _ = select.select([fd], [], [],
                                        heartbeat_interval if heartbeat else None)
            if ready:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                out.append(chunk)
                buf += chunk.decode("utf-8", "replace")
                *segs, buf = re.split(r"[\r\n]", buf)
                for s in segs:
                    on_line(s)
            elif heartbeat:
                heartbeat()
    finally:
        proc.stdout.close()
        rc = proc.wait()
    return rc, b"".join(out).decode("utf-8", "replace")


def _progress_emitter(sink=None):
    """A throttled on_line for git --progress: dedupes consecutive identical lines and rate-
    limits the chatty `X%` updates to ~1 per 2s, while always passing phase milestones / errors
    through. Each kept line goes to `sink("info", msg)` if given, else `info(msg)` — in web mode
    the sink is the live SSE job log; in CLI mode it prints. Keeps a long pull from flooding the
    buffer.

    `sink` is captured explicitly (via `active_sink()`) rather than read from the ContextVar at
    emit time, because GitPython runs its progress callback on a background thread where the
    `using_sink` ContextVar (set on the job-worker thread) is absent."""
    state = {"last": "", "t": 0.0}
    _important = ("done", "error", "fatal", "Aborting", "remote:", "Updating", "Fast-forward")

    def _emit(line: str) -> None:
        s = line.strip()
        if not s:
            return
        now = time.monotonic()
        if s == state["last"]:
            return
        if not any(k in s for k in _important) and now - state["t"] < 2.0:
            return
        state["last"] = s
        state["t"] = now
        if sink is not None:
            sink("info", s)          # 2-arg (level, msg) — the web SSE sink
        else:
            info(s)                  # 1-arg ContextVar path (CLI mode)
    return _emit


# Checkout-progress line emitted by `reset --hard` once the needed blobs are in place and it writes
# them to the working tree:
#   "Updating files:  12% (29/236)"          (intermediate; \r-terminated, already split by `_stream`)
#   "Updating files: 100% (236/236), done."   (final)
# IMPORTANT: on a blobless clone this is the LOCAL write, NOT the network fetch — git emits nothing
# while it lazy-fetches the blobs (see `_download_heartbeat` for that dark phase). When the working
# tree is empty (a fresh install's catch-up) this counter spans the whole fetch+write and so reads as
# real download progress; when the tree is already populated it BURSTS at the end, after the silent
# fetch. `total` is the count of paths being written. Git omits it entirely for small diffs (its own
# threshold). "Checking out files:" is the pre-2.40 wording.
_BLOB_COUNTER_RE = re.compile(r"(?:Updating|Checking out) files:\s*(\d+)%\s*\((\d+)/(\d+)\)")
# Min seconds between two counter emissions; the first sighting and the final 100% always emit.
_BLOB_COUNTER_INTERVAL = 1.0


def _checkout_counter(base, sink=None):
    """`on_line` for the `reset --hard` phase: turns git's raw `Updating files: X% (Y/Z)` spam
    (~one line per percent) into a throttled `writing files: Y/Z (X%)` counter and suppresses the
    raw line so it isn't relayed twice. Non-matching lines (errors, `HEAD is now at`, `remote:`, …)
    pass through to `base` (`_progress_emitter`) unchanged.

    Labeled "writing files" (not "fetching") because on a blobless clone this is the working-tree
    WRITE that follows the silent blob fetch — the actual download has no per-file progress from
    git, so it's covered separately by `_download_heartbeat` to avoid implying this counter tracks
    the network download. `sink` is the captured SSE sink (or None for CLI); emitted to directly,
    mirroring `_progress_emitter` rather than via `info()` (the reset runs through `_stream` on the
    worker thread, so `info()` would also work — the explicit-sink style keeps both pull paths
    uniform)."""
    state = {"last_t": 0.0, "last_cur": -1, "last_msg": ""}

    def _push(msg: str) -> None:
        if sink is not None:
            sink("info", msg)
        else:
            info(msg)

    def _emit(line: str) -> None:
        m = _BLOB_COUNTER_RE.search(line)
        if not m:
            base(line)                 # not checkout progress — relay to the throttled base
            return
        cur, total = int(m.group(2)), int(m.group(3))
        now = time.monotonic()
        due = cur >= total or state["last_cur"] < 0 or now - state["last_t"] >= _BLOB_COUNTER_INTERVAL
        if due:
            msg = f"writing files: {cur}/{total} ({m.group(1)}%)"
            if msg != state["last_msg"]:   # git redraws the final twice ("…", "…, done.")
                _push(msg)
                state["last_msg"] = msg
                state["last_t"] = now
        state["last_cur"] = cur

    return _emit


def pull(dest: str, *, fatal: bool = True, timeout: int = PULL_TIMEOUT) -> None:
    """Remote-authoritative update: `git fetch origin` then `git reset --hard origin/<branch>`.

    This replaces `git pull --ff-only`. The hard reset advances HEAD to the fetched upstream tip and
    FORCE-overwrites any stale untracked files in its way — so there is no "untracked working tree
    files would be overwritten by merge" whack-a-mole, which is what broke the multi-GB image repo:
    interrupted blob-fetches had left hundreds of stale untracked images that blocked every ff
    merge, and the per-attempt conflict list GitPython surfaced was only partial, so the 3-retry
    recovery never converged. `reset --hard` sidesteps merges entirely.

    On a blobless clone the reset's checkout phase lazy-fetches the new blobs — the slow part,
    bounded by `timeout` (the `[repos].pull_timeout` wall-clock cap). `timeout=0` => unbounded
    (install bootstrap catch-up). Safe for both repos: neither carries local commits, and untracked
    installed brews (the site repo's `homebrew/*.json`) don't collide with upstream paths, so
    `reset --hard` preserves them; tracked local modifications (e.g. a regenerated `index.json`) are
    discarded, which is correct — the tool regenerates that from disk.

    See `_pull_gitpython` (default) and `_pull_subprocess` (fallback)."""
    if _PULL_VIA_GITPYTHON:
        _pull_gitpython(dest, fatal=fatal, timeout=timeout)
    else:
        _pull_subprocess(dest, fatal=fatal, timeout=timeout)


# fetch + reset --hard, in two implementations behind `_PULL_VIA_GITPYTHON`. The GitPython path
# uses `Remote.fetch(progress=...)` (fetch-phase stderr streams live to the dashboard SSE feed via a
# `RemoteProgress` sink) plus `kill_after_timeout` (the wall-clock cap); the reset is streamed
# through `_stream` so its `Updating files: X% (Y/Z)` checkout phase (the slow blob-fetch on a
# blobless clone) flows live too — `_checkout_counter` rewrites it into a throttled
# `fetching blobs: Y/Z files` counter. The exact subprocess implementation is retained as
# `_pull_subprocess`:
# flip `_PULL_VIA_GITPYTHON` to False to fall back to the manual streamer (byte-exact stdout+stderr
# merge) if the GitPython feed ever looks wrong in production.
_PULL_VIA_GITPYTHON = True


def _pull_fail(dest: str, fatal: bool, why: str) -> None:
    msg = f"pull failed in {dest}: {why}"
    if fatal:
        die(msg)
    warn(msg + " — continuing with the local mirror")


def _classify_pull_err(full: str, timed_out: bool) -> str:
    """Summarize a fetch/reset failure for the warning. `_git_err` over the FULL text (stderr +
    progress-captured lines) — GitPython routes `error:`/`fatal:` lines to `error_lines`, not
    `e.stderr`, so summarizing only `e.stderr` surfaced "unknown" and hid the real cause. A bare
    `Aborting` with no `error:`/`fatal:` cause is tagged as a likely connection reset (the flaky/
    restricted-egress failure mode; homebrew-img, the largest repo, hits it first)."""
    if timed_out:
        return "timed out"
    why = _git_err(full)
    if _looks_like_conn_reset(full):
        if why and why != "unknown":
            return f"{why} (likely remote/proxy connection reset during fetch)"
        return "likely remote/proxy connection reset during fetch"
    return why


def _timeout_argv(timeout: int, args: list[str]) -> list[str]:
    """`[timeout N] git <config> <args>` — the bounded argv for the subprocess streamer. `timeout=0`
    omits the coreutils wrapper (unbounded, for the install bootstrap catch-up)."""
    return (["timeout", str(timeout)] if timeout else []) + ["git", *_git_config_argv(), *args]


def _is_timeout_msg(full: str) -> bool:
    # kill_after_timeout surfaces as either "error: process killed because it timed out.
    # kill_after_timeout=N seconds" (handle_process_output — the Remote.fetch+progress path) or
    # "Timeout: the command ... did not complete in N secs." (execute). NOTE: kill_after_timeout
    # only SIGKILLs the parent git, not the fetch child, so on a stalled NETWORK fetch the cap is a
    # lower bound: the pull surfaces once the remote drops the connection, not at N secs.
    return "did not complete in" in full or "kill_after_timeout" in full


def _gc(repo) -> None:
    """Best-effort `git gc --prune=now` after a failed fetch — a killed fetch leaves a partial
    tmp_pack_* under .git/objects/pack/ (git's pack protocol can't resume), so gc the garbage before
    it bloats into multi-GB across repeated catch-up attempts. Carries the full config env."""
    try:
        repo.git.gc("--prune=now")
    except Exception:
        pass


def _sub_gc(dest: str) -> None:
    run(["git", *_git_config_argv(), "gc", "--prune=now"], cwd=dest, check=False, capture=True)


def _safe_head(repo) -> str:
    try:
        return repo.head.commit.hexsha
    except Exception:
        return ""


def _tracking_ref(repo) -> str | None:
    """The upstream tracking ref of the current branch (e.g. 'origin/main'), or None if unset
    (detached HEAD / no upstream). Used as the `git reset --hard` target after a fetch. Both managed
    repos are single-branch clones with tracking set, so this is always populated in practice."""
    try:
        return repo.head.ref.tracking_branch().name
    except Exception:
        return None


def _sub_head(dest: str) -> str:
    try:
        return run(["git", *_git_config_argv(), "rev-parse", "HEAD"],
                   cwd=dest, check=False, capture=True).stdout.strip()
    except Exception:
        return ""


def _sub_tracking_ref(dest: str) -> str | None:
    try:
        r = run(["git", *_git_config_argv(), "rev-parse", "--abbrev-ref", "@{upstream}"],
                cwd=dest, check=False, capture=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return None


def _sub_rev_parse(dest: str, ref: str) -> str:
    """Full sha for `ref` (or '' if unresolvable). Only commit objects are needed to resolve a
    ref, and those are always present after a fetch — so this never lazy-fetches blobs. Safe to
    use to decide whether an upcoming `reset --hard` will move HEAD."""
    try:
        return run(["git", *_git_config_argv(), "rev-parse", ref],
                   cwd=dest, check=False, capture=True).stdout.strip()
    except Exception:
        return ""


def _emit_updating(before: str, after: str) -> None:
    """Synthesize the merge-milestone lines (git wrote them to STDOUT, which neither the progress
    callback nor `_stream` relays as 'important') from the pre/post HEAD, so the dashboard feed
    shows the pull's outcome."""
    if after != before and before:
        info(f"Updating {before[:7]}..{after[:7]}")
        info("Fast-forward")
    elif after != before:
        info(f"Fast-forward to {after[:7]}")
    else:
        info("Already up to date.")


def _changed_blob_count(dest: str, before: str, upstream: str) -> int | None:
    """How many NEW file blobs `git reset --hard <upstream>` (from `before`) will need on a
    blobless clone — a pure tree walk via `diff-tree --raw`, so it resolves SHAs from tree entries
    and NEVER lazy-fetches blob content. Sizes the download-progress header / heartbeat.

    None if it can't be determined. The count is an upper bound — a few SHAs may already be
    present (e.g. carried in by an earlier brew) — but close enough to set expectations, and git's
    `Updating files: Y/Z` confirms the real total once the blobs land."""
    if not before or not upstream:
        return None
    r = run(["git", *_git_config_argv(), "diff-tree", "-r", "--no-renames", "--raw", before, upstream],
            cwd=dest, check=False, capture=True)
    if r.returncode != 0:
        return None
    n = 0
    for ln in r.stdout.splitlines():
        p = ln.split()
        # ":mode mode <src-sha> <dst-sha> <status>\tpath" — dst-sha all-zeros = deleted (no blob to
        # fetch). NB: a real SHA can legitimately START with hex '0' (e.g. 068b…, 0051…), so the
        # guard is "all zeros" (strip('0') == ''), not startswith('0').
        if len(p) >= 5 and p[3].strip("0") != "":
            n += 1
    return n


def _download_heartbeat(count: int | None, sink=None):
    """A `_stream` heartbeat for the dark phase of a blobless `reset --hard`: git emits NOTHING
    while it lazy-fetches the new blobs over the network (no `--progress`, pty, `--no-filter`, or
    per-SHA fetch surfaces it — verified), so without this the feed goes silent for the entire
    (sometimes minutes-long) download. Fires once per `_stream` heartbeat-interval of silence,
    reporting elapsed time so the user can tell it's alive, not hung.

    `count` (from `_changed_blob_count`) sizes it; None if unknown. `sink` is the captured SSE sink
    (or None for CLI) — emitted to directly, mirroring `_progress_emitter` (the heartbeat runs from
    `_stream` on the worker thread where the ContextVar is set, so `info()` would also work; the
    explicit-sink style keeps the pull paths uniform)."""
    start = time.monotonic()

    def _beat() -> None:
        elapsed = int(time.monotonic() - start)
        msg = (f"fetching {count} file blobs… {elapsed}s elapsed"
               if count else f"fetching file blobs… {elapsed}s elapsed")
        if sink is not None:
            sink("info", msg)
        else:
            info(msg)
    return _beat


def _explain_reset(*, dest: str, before: str, upstream: str | None,
                   count: int | None = None) -> None:
    """Emit a one-line label for the upcoming `git reset --hard <upstream>`, so the slow
    blob-fetch phase isn't mistaken for a pointless download.

    A manual `git pull` reports "Already up to date" the moment HEAD matches the upstream tip —
    and `reset --hard` moves HEAD *before* checking out the working tree — so a user who runs
    `git pull` while (or after) the tool fetches blobs sees "up to date" even though data is
    still downloading. This line makes that phase legible in the CLI log and the dashboard SSE
    feed. Paired with `_emit_updating`, which summarizes the outcome *after* the reset.

    Only emits when the reset will actually move HEAD (new upstream commits): on a blobless clone
    that fetches the new file blobs over the network (the large download — `count`, if known,
    sizes it); otherwise it's a local apply. A no-op reset (already at tip) stays silent and lets
    `Already up to date.` have the last word — so we never cry wolf."""
    if not upstream or not before:
        return
    after = _sub_rev_parse(dest, upstream)
    if not after or after == before:
        return
    if _has_partialclonefilter(Path(dest)):
        if count:
            info(f"fetching {count} file blobs for the updated tree — the slow download on a blobless clone")
        else:
            info("fetching new file blobs for the updated tree — the slow download on a blobless clone")
    else:
        info("applying new commits to the working tree")


if _gp is not None:
    class _PullProgress(_gp.RemoteProgress):
        """Routes git's fetch STDERR to the shared `_progress_emitter` sink (in web mode each line
        becomes a live SSE event) and buffers everything so a fetch failure can be summarized from
        the full text.

        GitPython sends %-style progress lines to `update()` and the remaining STDERR lines
        (`remote:`, `From`, `Aborting`, …) to `line_dropped()`. BUT lines starting with `error:`/
        `fatal:` are routed by the base class to `self.error_lines` and returned early — they NEVER
        reach `line_dropped` (and `e.stderr` doesn't reliably carry them either), so without
        `text` unioning in `error_lines` the failure summary would see only `e.stderr` (often empty)
        and report "unknown". `_drain_error_lines` forwards those same lines to the live emitter so
        the dashboard/CLI log shows git's real error instead of bare `POST`/`Aborting` lines."""

        def __init__(self, emit):
            super().__init__()
            self._emit = emit
            self.captured: list[str] = []
            self._emitted_errors: set[str] = set()   # de-dup live emission of error_lines

        def update(self, op_code, cur_count, max_count=None, message=""):
            if message:
                self.captured.append(message)
                self._emit(message)

        def line_dropped(self, line):
            if line:
                self.captured.append(line)
                self._emit(line)

        def _drain_error_lines(self) -> None:
            """Forward `error_lines` (which the base class hid from `line_dropped`) to the live
            emitter, so the dashboard/CLI log shows git's real error (`fatal: ...`,
            `curl 28 Operation too slow`, …) instead of only bare `POST`/`Aborting` lines.
            Idempotent."""
            for el in self.error_lines:
                if el not in self._emitted_errors:
                    self._emitted_errors.add(el)
                    self._emit(el)

        @property
        def text(self) -> str:
            # `error_lines` (error:/fatal:) and `other_lines` (non-progress, non-error) are populated
            # by the base `_parse_progress_line`; union them with `captured` so the full STDERR is
            # available for failure summarization. (overlap with `captured` is de-duped by `_git_err`.)
            return "\n".join([*self.error_lines, *self.other_lines, *self.captured])


def _pull_gitpython(dest: str, *, fatal: bool, timeout: int) -> None:
    _require_git()
    _ensure_git_env()
    kill = float(timeout) if timeout and timeout > 0 else None
    repo = _repo(dest)
    # Capture the SSE sink on this (worker) thread — GitPython's progress callback runs on a
    # background thread where the `using_sink` ContextVar is absent, so we call `out` directly.
    out = active_sink()
    before = _safe_head(repo)
    upstream = _tracking_ref(repo)   # 'origin/main' — the ref to reset to after fetching

    # 1) Fetch (commit+tree only for a blobless clone — fast). Streams live via the progress
    #    callback; kill_after_timeout is the wall-clock cap (replaces the coreutils `timeout`).
    sink = _PullProgress(_progress_emitter(out))
    try:
        repo.remotes.origin.fetch(progress=sink, kill_after_timeout=kill)
    except _gp.GitCommandError as e:
        sink._drain_error_lines()             # surface error:/fatal: lines git hid from line_dropped
        full = (e.stderr or "") + "\n" + sink.text
        _gc(repo)
        _pull_fail(dest, fatal, _classify_pull_err(full, _is_timeout_msg(full)))
        return

    # 2) Reset --hard to the upstream tip. Force-overwrites stale untracked files (no merge, no
    #    "would be overwritten" conflict) and advances HEAD; on a blobless clone this lazy-fetches
    #    the new blobs over the network — the slow part. git emits NO progress for that on-demand
    #    fetch (verified: pipe/pty/--no-filter/per-SHA fetch all silent), so `_download_heartbeat`
    #    keeps the feed alive during it; once the blobs land, `Updating files: X% (Y/Z)` (the
    #    working-tree write) streams and `_checkout_counter` relays it as a throttled
    #    `writing files: Y/Z` counter (the raw per-percent spam is suppressed). Bounded by `timeout`.
    partial = _has_partialclonefilter(Path(dest))
    count = _changed_blob_count(dest, before, upstream) if partial and upstream else None
    _explain_reset(dest=dest, before=before, upstream=upstream, count=count)
    if upstream:
        rc, rst = _stream(_timeout_argv(timeout, ["reset", "--hard", upstream]),
                          cwd=dest, on_line=_checkout_counter(_progress_emitter(out), out),
                          heartbeat=_download_heartbeat(count, out) if partial else None)
        if rc != 0:
            _gc(repo)
            _pull_fail(dest, fatal, "timed out" if rc == 124 else _git_err(rst))
            return

    _emit_updating(before, _safe_head(repo))


def _pull_subprocess(dest: str, *, fatal: bool, timeout: int) -> None:
    # The manual-subprocess implementation of fetch + reset --hard, behind `_PULL_VIA_GITPYTHON` as
    # the verified fallback. Both phases stream live via `_stream` (byte-exact stdout+stderr merge);
    # the coreutils `timeout` wrapper provides the wall-clock cap.
    sink = active_sink()
    emit = _progress_emitter(sink)
    before = _sub_head(dest)
    upstream = _sub_tracking_ref(dest)

    # 1) fetch
    rc, out = _stream(_timeout_argv(timeout, ["fetch", "origin", "--progress"]),
                      cwd=dest, on_line=emit)
    if rc != 0:
        _sub_gc(dest)
        _pull_fail(dest, fatal, _classify_pull_err(out, rc == 124))
        return

    # 2) reset --hard to the upstream tip (lazy-fetches new blobs on a blobless clone — the slow
    #    part; git emits no progress for that fetch, so `_download_heartbeat` keeps the feed alive;
    #    the post-fetch `Updating files: X% (Y/Z)` write streams and is reformatted into a throttled
    #    `writing files: Y/Z` counter by `_checkout_counter`).
    partial = _has_partialclonefilter(Path(dest))
    count = _changed_blob_count(dest, before, upstream) if partial and upstream else None
    _explain_reset(dest=dest, before=before, upstream=upstream, count=count)
    if upstream:
        rc, out = _stream(_timeout_argv(timeout, ["reset", "--hard", upstream]),
                          cwd=dest, on_line=_checkout_counter(emit, sink),
                          heartbeat=_download_heartbeat(count, sink) if partial else None)
        if rc != 0:
            _sub_gc(dest)
            _pull_fail(dest, fatal, "timed out" if rc == 124 else _git_err(out))
            return

    _emit_updating(before, _sub_head(dest))


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
