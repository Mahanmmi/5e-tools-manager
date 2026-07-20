"""Background job runner for long dashboard operations.

install/update/rebuild-sw/brew changes take minutes (multi-GB clones, `npm run build`) and
have no progress callbacks — they emit via `info/ok/warn`. So the API enqueues them as
jobs and streams progress over SSE. A SINGLE worker thread + a global mutex serialize all
mutating jobs (filesystem/git/nginx must not overlap). Per-job progress is captured by
routing `output.py` through a ContextVar sink (see `using_sink`) while the job runs.

State is in-memory (one gunicorn process, `-w 1`); a `jobs` row records each job's outcome
for post-reconnect status and basic durability. A live SSE stream does not survive a
container restart (acceptable for an admin tool).
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from _5etools_mgr.output import DieError, using_sink
from _5etools_mgr.runtime import _now, db_connect


@dataclass
class Job:
    id: str
    kind: str
    fn: Callable
    args: dict = field(default_factory=dict)
    status: str = "queued"          # queued | running | done | failed
    lines: list = field(default_factory=list)         # [{level, ts, text}]
    result: Any = None
    error: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    # append-only event log + per-job condition for SSE fan-out (no separate queue → no
    # duplicate-on-reconnect problem; a reconnect simply resumes from an index).
    events: list = field(default_factory=list)
    _cond: threading.Condition = field(default_factory=threading.Condition)
    terminal: bool = False


# --------------------------------------------------------------------------- #
# Module globals (single gunicorn worker process)
# --------------------------------------------------------------------------- #
_REGISTRY: dict[str, Job] = {}
_ORDER: list[str] = []              # most-recent-first job ids, capped
_QUEUE: "queue.Queue[str]" = queue.Queue()
_MUTEX = threading.Lock()           # serializes all mutating jobs
_CFG: dict | None = None
_WORKER: threading.Thread | None = None
_WORKER_GUARD = threading.Lock()


def submit(cfg: dict, kind: str, fn: Callable, args: dict | None = None) -> str:
    jid = uuid.uuid4().hex
    job = Job(id=jid, kind=kind, fn=fn, args=args or {})
    _REGISTRY[jid] = job
    _ORDER.insert(0, jid)
    del _ORDER[60:]
    _persist(cfg, job)
    _QUEUE.put(jid)
    _ensure_worker(cfg)
    return jid


def recent(limit: int = 20) -> list[dict]:
    return [_public(_REGISTRY[jid]) for jid in _ORDER[:limit] if jid in _REGISTRY]


def summary(job_id: str) -> dict | None:
    job = _REGISTRY.get(job_id)
    if job is None:
        return None
    return _public(job, include_lines=True)


def stream_events(job_id: str):
    """Generator yielding SSE `data: {...}\\n\\n` frames. Replays buffered events then
    streams live, so a browser refresh mid-job rehydrates the log and resumes."""
    job = _REGISTRY.get(job_id)
    if job is None:
        yield _sse({"type": "error", "error": "job not found"})
        return
    idx = 0
    while True:
        with job._cond:
            while idx >= len(job.events) and not job.terminal:
                job._cond.wait(timeout=15.0)
            new = job.events[idx:]
            idx = len(job.events)
            terminal = job.terminal
        if new:
            for ev in new:
                yield _sse(ev)
        elif not terminal:
            yield ": keepalive\n\n"  # keep proxies from timing an idle stream out
        if terminal:
            return


# --------------------------------------------------------------------------- #
# Internals
# --------------------------------------------------------------------------- #
def _ensure_worker(cfg: dict) -> None:
    global _WORKER, _CFG
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_GUARD:
        if _WORKER is None or not _WORKER.is_alive():
            _CFG = cfg
            _WORKER = threading.Thread(target=_worker_loop, daemon=True,
                                       name="5etools-job-worker")
            _WORKER.start()


def _worker_loop() -> None:
    while True:
        jid = _QUEUE.get()
        job = _REGISTRY.get(jid)
        if job is not None:
            _run_job(job)


def _run_job(job: Job) -> None:
    cfg = _CFG
    job.status = "running"
    job.started_at = _now()
    _persist(cfg, job)
    _emit(job, {"type": "start", "kind": job.kind})
    con = db_connect(cfg)  # worker's OWN connection — valid on this thread only
    try:
        with _MUTEX:  # serialize mutating ops: never two site/git/nginx mutations at once
            with using_sink(lambda lvl, msg: _append_line(job, lvl, msg)):
                result = job.fn(cfg, con, **job.args)
        job.result = result
        job.status = "done"
        _emit(job, {"type": "done", "result": result})
    except DieError as e:
        job.status = "failed"
        job.error = e.message
        _emit(job, {"type": "error", "error": e.message})
    except subprocess.CalledProcessError as e:
        job.status = "failed"
        job.error = f"command failed ({e.returncode}): {' '.join(map(str, e.cmd))}"
        _emit(job, {"type": "error", "error": job.error})
    except Exception as e:  # pragma: no cover  (never let the worker thread die)
        job.status = "failed"
        job.error = f"{type(e).__name__}: {e}"
        _emit(job, {"type": "error", "error": job.error})
    finally:
        job.ended_at = _now()
        _persist(cfg, job)
        try:
            con.close()
        except Exception:
            pass


def _append_line(job: Job, level: str, msg: str) -> None:
    ev = {"type": "line", "level": level, "ts": _now(), "text": msg}
    with job._cond:
        job.lines.append(ev)
        job.events.append(ev)
        job._cond.notify_all()


def _emit(job: Job, payload: dict) -> None:
    with job._cond:
        job.events.append(payload)
        if payload.get("type") in ("done", "error"):
            job.terminal = True
        job._cond.notify_all()


def _public(job: Job, include_lines: bool = False) -> dict:
    d = {
        "id": job.id, "kind": job.kind, "status": job.status, "args": job.args,
        "result": job.result, "error": job.error,
        "started_at": job.started_at, "ended_at": job.ended_at,
    }
    if include_lines:
        d["lines"] = list(job.lines)
    return d


def _persist(cfg: dict, job: Job) -> None:
    """Best-effort record in the `jobs` table for status-after-reconnect / durability."""
    try:
        con = db_connect(cfg)
        con.execute(
            "INSERT INTO jobs(id,kind,status,args,result,error,started_at,ended_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "status=excluded.status,result=excluded.result,error=excluded.error,"
            "started_at=excluded.started_at,ended_at=excluded.ended_at",
            (job.id, job.kind, job.status, json.dumps(job.args),
             json.dumps(job.result) if job.result is not None else None,
             job.error, job.started_at, job.ended_at))
        con.commit()
        con.close()
    except Exception:
        pass  # in-memory registry is the live authority; persistence is advisory


def _sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
