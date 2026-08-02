from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
import subprocess
import tarfile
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
    # `-c safe.directory=*` avoids "dubious ownership" when files are owned by www-data.
    # `core.filemode=false` ignores executable-bit drift (e.g. tarball extraction) so mode-only
    # diffs never show as "modified" and block a pull — we serve files via nginx, exec bit is moot.
    return run(["git", "-c", "safe.directory=*", "-c", "core.filemode=false", *args],
               cwd=cwd, capture=capture, check=check)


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
# git transport hardening for large clones over flaky/proxied links
CLONE_GIT_OPTS = [
    "-c", "http.version=HTTP/1.1",
    "-c", "http.postBuffer=524288000",
    "-c", "http.lowSpeedLimit=1000",
    "-c", "http.lowSpeedTime=60",
    "-c", "core.filemode=false",   # ignore exec-bit drift so mode-only diffs don't block pulls
]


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
    r = git(["rev-parse", "--verify", "HEAD"], cwd=str(d), check=False, capture=True)
    return r.returncode == 0 and bool(r.stdout.strip())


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
            # the mode; instead git is told core.filemode=false (see git()/CLONE_GIT_OPTS) so the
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
        r = run(["git", "-c", "safe.directory=*", *CLONE_GIT_OPTS, "clone", "--depth", "1",
                 "--single-branch", "--no-checkout", "--filter", "blob:none", "--branch", branch,
                 url, dest], check=False)
        if r.returncode != 0:
            shutil.rmtree(d, ignore_errors=True)
            die(f"tar+git: blobless clone failed for {url} (rc={r.returncode}); "
                f"set [repos].method = \"git\" for non-GitHub mirrors or LFS repos")
        fresh = True
    sha = git(["rev-parse", "HEAD"], cwd=dest, capture=True).stdout.strip()
    if not sha:
        shutil.rmtree(d, ignore_errors=True)
        die(f"tar+git: could not resolve HEAD for {url}")
    tmp = _download_tarball(_codeload_url(url, sha), sha, dest, retries)  # reuses a cached tarball
    try:
        _extract_tarball(tmp, d)
    except Exception as e:
        die(f"tar+git: corrupt tarball for {url}: {e}")
    git(["reset", "--mixed", "HEAD"], cwd=dest, check=False)   # bind the index to the tree
    if not fresh:
        # Reused an older .git: the cached tarball assembled an older commit. Catch up to the
        # branch tip incrementally (never a full re-download). No-op if already at HEAD.
        # Unbounded: this is install's bootstrap, which legitimately fetches large blobs to
        # reach tip on a flaky link — it must not be cut short by the update-time pull cap.
        pull(dest, fatal=False, timeout=0)
    tmp.unlink(missing_ok=True)   # assembly complete — free the cache (a re-run re-downloads)
    dirty = git(["status", "--porcelain"], cwd=dest, capture=True).stdout.strip()
    if dirty:
        # Shouldn't happen (tarball is archive/<HEAD> + ff pull); if it does, LFS pointers or a
        # force-push are the usual suspects. Keep the tree; surface it.
        warn(f"tar+git: {dest} tree differs from HEAD after assemble/pull — see `git status`")
    return True


def repo_head(dest: str) -> str:
    try:
        return git(["rev-parse", "--short", "HEAD"], cwd=dest, capture=True).stdout.strip()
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


# Hard wall-clock caps (seconds) bounding an incremental `update` pull, so a stalled fetch on a
# flaky link fails the pull instead of hanging a dashboard job forever (git's low-speed timer
# complements but can't replace this — it doesn't cover every stall phase). Source repos are
# small and get a generous window; image repos are multi-GB and best-effort — if they can't
# finish in time we keep the existing mirror (images may lag behind). `timeout=0` disables the
# cap: install's bootstrap downloads are legitimately lengthy and have their own retry, so they
# stay unbounded.
# Source repos are small (JSON); image repos are multi-GB, so they get a larger default window.
PULL_TIMEOUT = 600       # 10 min — homebrew / site source
IMG_PULL_TIMEOUT = 1800  # 30 min — site-img / homebrew-img (large deltas)
# Opt-in "long pull" (CLI `--long-pull` / dashboard checkbox): lets a pull run up to an hour so
# a far-behind repo can catch up on a slow/flaky link (the delta fetch can be large). Routine
# updates stay bounded; this is for the occasional big catch-up.
LONG_PULL_TIMEOUT = 3600


def _merge_conflicts(stderr: str) -> list[str]:
    """Files git names when a fast-forward can't proceed — either tracked files with local
    changes ('Your local changes ... would be overwritten by merge') or untracked files in the
    way ('The following untracked working tree files ...'), each followed by an indented file
    list (one pull can contain several blocks). We REMOVE these and let the merge recreate them
    rather than restoring to HEAD: on a blobless clone `git checkout -- <f>` first fetches the
    OLD blob (slow — every stale image, times out), whereas removing lets the ff merge write the
    new content, fetching only the small delta. A ff merge recreates a removed tracked file just
    like an untracked one (verified empirically)."""
    files: list[str] = []
    in_list = False
    for ln in (stderr or "").splitlines():
        if "would be overwritten by merge" in ln:
            in_list = True
            continue
        if not in_list:
            continue
        if ln.startswith((" ", "\t")):          # indented file path
            if ln.strip():
                files.append(ln.strip())
        elif ln.strip():                        # first non-indented line ends this list
            in_list = False
    return files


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


def _progress_emitter():
    """A throttled on_line for git --progress: dedupes consecutive identical lines and rate-
    limits the chatty `X%` updates to ~1 per 2s, while always passing phase milestones / errors
    through. Routes via output.info — in web mode each kept line becomes a live SSE event on the
    job log; in CLI mode it prints. Keeps a long pull from flooding the buffer."""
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
        info(s)
    return _emit


def pull(dest: str, *, fatal: bool = True, timeout: int = PULL_TIMEOUT) -> None:
    # Remote is authoritative. On a recoverable failure we fix it and retry (max 3 attempts):
    #  - local changes blocking the ff merge -> restore just those files (cheap; see helper);
    #  - a stale index.lock left by a `timeout`-killed git -> remove it.
    # Untracked files (installed brews, generated pages) are never touched. `timeout=0` =>
    # unbounded (install bootstrap).
    def _argv(args: list[str]) -> list[str]:
        return (["timeout", str(timeout)] if timeout else []) + \
               ["git", "-c", "safe.directory=*", *CLONE_GIT_OPTS, *args]

    rc, out = -1, ""
    emit = _progress_emitter()
    for _ in range(3):
        # --no-rebase: force a merge-fast-forward regardless of the host's pull.rebase config
        # (a rebase would replay local commits and fail differently than the "would be
        # overwritten by merge" conflicts we recover from below).
        # --progress + _stream: live-stream remote:/Receiving-objects: progress to the job log.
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
    run(["git", "-c", "safe.directory=*", "gc", "--prune=now"],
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
