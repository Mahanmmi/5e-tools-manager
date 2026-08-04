from __future__ import annotations

import hashlib
import os
import re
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
    ("http.lowSpeedTime",  "60"),         # ... abort after 60s so a stalled link fails fast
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


def _merge_conflicts(stderr: str) -> list[str]:
    """Files git names when a fast-forward can't proceed — either tracked files with local
    changes ('Your local changes ... would be overwritten by merge') or untracked files in the
    way ('The following untracked working tree files ...'), each followed by a TAB-indented file
    list (one pull can contain several blocks). We REMOVE these and let the merge recreate them
    rather than restoring to HEAD: on a blobless clone `git checkout -- <f>` first fetches the
    OLD blob (slow — every stale image, times out), whereas removing lets the ff merge write the
    new content, fetching only the small delta. A ff merge recreates a removed tracked file just
    like an untracked one (verified empirically).

    Git indents the blocked-file list with a TAB; ref-update lines and merge file-stats use
    spaces, so TAB-indented lines are unambiguously the files. We collect them whenever the
    conflict header is present — order-independent, so this works whether the header and file
    list arrive together (the subprocess `_stream` merger, in temporal order) or SPLIT (GitPython
    routes the header to `GitCommandError.stderr` and the file list to the progress callback's
    `line_dropped`)."""
    text = stderr or ""
    if "would be overwritten by merge" not in text:
        return []
    return [ln.strip() for ln in text.splitlines() if ln.startswith("\t") and ln.strip()]


def _remove_paths(dest: str, files: list[str]) -> None:
    """Remove untracked files/dirs blocking a merge. Paths are repo-relative (from git's conflict
    list); anything resolving outside the repo is refused (defensive against path traversal)."""
    base = Path(dest).resolve()
    for f in files:
        p = (base / f).resolve()
        try:
            p.relative_to(base)
        except ValueError:
            continue
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)


def _stream(cmd: list[str], cwd: str | Path | None, on_line) -> tuple[int, str]:
    """Run `cmd`, streaming merged stdout+stderr to `on_line` as produced — split on \\r OR \\n so
    git's in-place `Receiving objects: X%` updates (\\r-terminated) arrive live, not just the
    \\n phase ends. Returns (returncode, full_output). Low-latency via BufferedReader.read1 (no
    os/fileno). The coreutils `timeout` wrapper relays git's output, so streaming still works
    under a bounded pull, and a timeout-kill closes the pipe -> read1 hits EOF -> loop ends."""
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out: list[bytes] = []
    buf = ""
    try:
        while True:
            chunk = proc.stdout.read1(4096)
            if not chunk:
                break
            out.append(chunk)
            buf += chunk.decode("utf-8", "replace")
            *segs, buf = re.split(r"[\r\n]", buf)
            for s in segs:
                on_line(s)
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


def pull(dest: str, *, fatal: bool = True, timeout: int = PULL_TIMEOUT) -> None:
    # Remote-authoritative incremental `git pull --ff-only --no-rebase`, bounded by a wall-clock
    # cap, with recovery for local-change/index.lock conflicts. See `_pull_gitpython` (default)
    # and `_pull_subprocess` (fallback). `timeout=0` => unbounded (install bootstrap).
    if _PULL_VIA_GITPYTHON:
        _pull_gitpython(dest, fatal=fatal, timeout=timeout)
    else:
        _pull_subprocess(dest, fatal=fatal, timeout=timeout)


# Default pull path is GitPython's `Remote.pull` with a `RemoteProgress` sink (fetch-phase stderr
# streams live to the dashboard SSE feed) plus `kill_after_timeout` (replacing the coreutils
# `timeout` wrapper). GitPython's progress callback only sees STDERR, so git's merge result on
# STDOUT (`Updating a..b` / `Fast-forward` / `Already up to date.`) is synthesized from the
# pre/post-pull HEAD — see `_pull_gitpython`. The exact previous subprocess implementation is
# retained as `_pull_subprocess` behind this flag: flip to False to fall back to the manual
# streamer (byte-exact stdout+stderr merge, incl. file-stat lines) if the synthesized feed ever
# looks wrong in production.
_PULL_VIA_GITPYTHON = True


if _gp is not None:
    class _PullProgress(_gp.RemoteProgress):
        """Routes git's pull STDERR to the shared `_progress_emitter` sink (in web mode each line
        becomes a live SSE event) and buffers everything so the retry loop can parse conflicts /
        index.lock / timeout out of the captured stream, mirroring the old `_stream`.

        GitPython sends %-style progress lines to `update()` and the remaining STDERR lines
        (`remote:`, `From`, `error:`, `Aborting`, …) to `line_dropped()` — overriding BOTH keeps
        fetch-phase progress + errors flowing. NOTE: git writes the merge result (`Updating a..b`,
        `Fast-forward`, `Already up to date.`) to STDOUT, which GitPython does NOT route here —
        those are synthesized after the pull returns (see `_pull_gitpython`)."""

        def __init__(self, emit):
            super().__init__()
            self._emit = emit
            self.captured: list[str] = []

        def update(self, op_code, cur_count, max_count=None, message=""):
            if message:
                self.captured.append(message)
                self._emit(message)

        def line_dropped(self, line):
            if line:
                self.captured.append(line)
                self._emit(line)

        @property
        def text(self) -> str:
            return "\n".join(self.captured)


def _pull_gitpython(dest: str, *, fatal: bool, timeout: int) -> None:
    _require_git()
    _ensure_git_env()
    kill = float(timeout) if timeout and timeout > 0 else None
    repo = _repo(dest)
    # Capture the SSE sink on this (worker) thread — GitPython's progress callback runs on a
    # background thread where the `using_sink` ContextVar is absent, so we call `out` directly.
    out = active_sink()
    # Pre-pull HEAD, to synthesize the merge-milestone lines (see below).
    try:
        before = repo.head.commit.hexsha
    except Exception:
        before = ""
    # On a recoverable failure we fix it and retry (max 3 attempts):
    #  - local changes blocking the ff merge -> remove just those files (remote wins; see helper);
    #  - a stale index.lock left by a killed git -> remove it.
    # Untracked files (installed brews, generated pages) are never touched.
    timed_out = False
    err_stderr = ""
    for _ in range(3):
        sink = _PullProgress(_progress_emitter(out))
        try:
            # --no-rebase: force a merge-fast-forward regardless of the host's pull.rebase config
            # (a rebase would replay local commits and fail differently than the "would be
            # overwritten by merge" conflicts we recover from below). GitPython supplies --progress
            # automatically when a progress callback is given; kill_after_timeout replaces the
            # coreutils `timeout` wall-clock cap.
            repo.remotes.origin.pull(progress=sink, kill_after_timeout=kill,
                                     no_rebase=True, ff_only=True)
            # GitPython's progress callback only sees STDERR; git writes the merge result
            # (`Updating a..b` / `Fast-forward`, or `Already up to date.`) to STDOUT, which never
            # reaches it. We're back on the worker thread here (the ContextVar sink IS visible), so
            # synthesize those lines from the pre/post-pull HEAD via `info` — keeps the dashboard
            # feed showing the pull's outcome. (File-stat lines `f | 2 +-` are dropped — cosmetic.)
            try:
                after = repo.git.rev_parse("HEAD").strip()
            except Exception:
                after = before
            if after != before:
                info(f"Updating {before[:7]}..{after[:7]}")
                info("Fast-forward")
            else:
                info("Already up to date.")
            return
        except _gp.GitCommandError as e:
            # `e.stderr` carries git's error text (and kill_after_timeout's timeout message);
            # `sink.text` carries the pre-failure progress/milestone lines a timeout may have
            # stranded there. Union them so conflict/lock recovery works either way.
            full = (e.stderr or "") + "\n" + sink.text
            conflicts = _merge_conflicts(full)
            if conflicts:                         # remote wins: remove blockers; merge recreates
                _remove_paths(dest, conflicts)    # them (no blob fetch — unlike checkout -- <f>)
                continue
            if "index.lock" in full:              # a killed git left its lock behind
                (Path(dest) / ".git" / "index.lock").unlink(missing_ok=True)
                continue
            err_stderr = e.stderr or ""
            # kill_after_timeout surfaces as one of two messages depending on GitPython's code
            # path: "error: process killed because it timed out. kill_after_timeout=N seconds"
            # (handle_process_output — the path Remote.pull+progress takes) or
            # "Timeout: the command ... did not complete in N secs." (execute). Detect either.
            # NOTE: kill_after_timeout only SIGKILLs the parent git, not the fetch child — so on a
            # stalled NETWORK fetch the cap is a lower bound: the pull surfaces once the remote
            # drops the connection (git's own low-speed timer or server-side close), not at N secs.
            if "did not complete in" in full or "kill_after_timeout" in full:
                timed_out = True
            break                                 # genuine failure (or timeout) — stop retrying
    # A killed fetch leaves a partial tmp_pack_* under .git/objects/pack/ (git's pack protocol
    # can't resume, so the next attempt re-downloads from zero). gc the garbage so it doesn't
    # accumulate into multi-GB bloat across repeated catch-up attempts. Best-effort. Unlike the old
    # code this gc now carries the full config env (incl. core.filemode / the http.* hardening).
    try:
        repo.git.gc("--prune=now")
    except Exception:
        pass
    why = "timed out" if timed_out else _git_err(err_stderr)
    msg = f"pull failed in {dest}: {why}"
    if fatal:
        die(msg)
    warn(msg + " — continuing with the local mirror")


def _pull_subprocess(dest: str, *, fatal: bool, timeout: int) -> None:
    # The previous (manual subprocess) implementation, kept verbatim as the verified fallback
    # behind `_PULL_VIA_GITPYTHON`. Config comes from `_git_config_argv()` (same keys as the
    # GitPython path); the coreutils `timeout` wrapper provides the wall-clock cap.
    def _argv(args: list[str]) -> list[str]:
        return (["timeout", str(timeout)] if timeout else []) + \
               ["git", *_git_config_argv(), *args]

    rc, out = -1, ""
    emit = _progress_emitter(active_sink())
    for _ in range(3):
        rc, out = _stream(_argv(["pull", "--no-rebase", "--ff-only", "--progress"]),
                          cwd=dest, on_line=emit)
        if rc == 0:
            return
        conflicts = _merge_conflicts(out)
        if conflicts:                           # remote wins: remove blockers; merge recreates
            _remove_paths(dest, conflicts)      # them (no blob fetch — unlike checkout -- <f>)
            continue
        if out and "index.lock" in out:         # a killed git left its lock behind
            (Path(dest) / ".git" / "index.lock").unlink(missing_ok=True)
            continue
        break                                   # genuine failure — stop retrying
    # A `timeout`-killed fetch leaves a partial tmp_pack_* under .git/objects/pack/ (git's pack
    # protocol can't resume, so the next attempt re-downloads from zero). gc the garbage so it
    # doesn't accumulate into multi-GB bloat across repeated catch-up attempts. Best-effort.
    run(["git", *_git_config_argv(), "gc", "--prune=now"],
        cwd=dest, check=False, capture=True)
    why = "timed out" if rc == 124 else _git_err(out)
    msg = f"pull failed in {dest}: {why}"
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
