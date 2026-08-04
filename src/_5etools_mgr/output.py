from __future__ import annotations

import contextlib
import contextvars
import sys
from typing import Callable, NoReturn

# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #
_TTY = sys.stdout.isatty()

# Optional progress sink. When set (via the `using_sink` context manager), `info/ok/warn`
# route each emission to it as `(level, msg)` instead of printing — used by the web job
# runner to stream CLI progress to the dashboard over SSE. A ContextVar keeps concurrent
# jobs (gunicorn threads) isolated from one another. Unset (the default) reproduces the
# original print-to-stdout/stderr behavior exactly.
_SINK: contextvars.ContextVar[Callable[[str, str], None] | None] = contextvars.ContextVar(
    "_5etools_sink", default=None
)

# (ansi_code, glyph) per level — kept identical to the original ad-hoc prints.
_LEVELS = {"info": ("36", "›"), "ok": ("32", "✓"), "warn": ("33", "!")}


class DieError(Exception):
    """Raised by `die` instead of exiting the process.

    Lets the same fatal path work both as a process (the CLI `main` catches it to print
    + exit) and as a request/job (the web job runner catches it to fail the job). Carries
    the original exit code so CLI behavior is preserved.
    """

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def _emit(level: str, msg: str, *, file=None) -> None:
    sink = _SINK.get()
    if sink is not None:
        sink(level, msg)
        return
    code, glyph = _LEVELS[level]
    print(_c(code, glyph) + " " + msg, file=file, flush=True)


def info(msg: str) -> None:
    _emit("info", msg)


def ok(msg: str) -> None:
    _emit("ok", msg)


def warn(msg: str) -> None:
    _emit("warn", msg, file=sys.stderr)


def err(msg: str) -> None:
    """Print a fatal-style red message to stderr without raising or exiting.

    Used by top-level dispatchers (CLI `main`) when they catch `DieError`. Kept separate
    from `die` so the message format lives in one place.
    """
    print(_c("31", "✗") + " " + msg, file=sys.stderr)


def die(msg: str, code: int = 1) -> NoReturn:
    """Signal a fatal error by raising `DieError`. Never returns."""
    raise DieError(msg, code)


@contextlib.contextmanager
def using_sink(fn: Callable[[str, str], None]):
    """Within this block, `info/ok/warn` call `fn(level, msg)` instead of printing.

    Per-context (ContextVar token restore), so nested or concurrent uses on different
    threads/greenlets don't clobber each other's sink.
    """
    token = _SINK.set(fn)
    try:
        yield
    finally:
        _SINK.reset(token)


def active_sink() -> Callable[[str, str], None] | None:
    """The progress sink set by `using_sink` (or None if none is active).

    Capture this once on the thread where `using_sink` is in effect and call it directly when
    emitting from a thread that didn't inherit the ContextVar: GitPython runs its progress
    callback on a background reader thread, where the `_SINK` ContextVar (set on the job-worker
    thread) is absent, so `info()` there would print instead of reaching the SSE sink.
    """
    return _SINK.get()
