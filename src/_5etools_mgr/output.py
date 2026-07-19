from __future__ import annotations

import sys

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
