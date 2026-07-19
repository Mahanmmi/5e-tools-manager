#!/usr/bin/env python3
"""Bundle the `_5etools_mgr` package into a single self-executing `dist/5etools-mgr`.

The package (under `src/_5etools_mgr/`) plus its runtime dependency InquirerPy are
packed by **shiv** into a zipapp: one file you can copy to a server and run as
`./5etools-mgr`. No `uv`, no venv, no pip on the target — only Python >= 3.11 and npm
(npm is only used when the manager shells out to build the 5etools site).

Usage:
    python3 build.py          # build dist/5etools-mgr
    python3 build.py --check  # smoke-test the existing dist/5etools-mgr
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
BIN = DIST / "5etools-mgr"
ENTRY_POINT = "_5etools_mgr.cli:main"
# shiv's --python is the interpreter used in the shebang (`#!` + this). /usr/bin/env
# python3 means: run with whatever python3 is on PATH on the target box (>= 3.11).
PYTHON = "/usr/bin/env python3"
# Fixed epoch so zip/pyc timestamps are reproducible across builds.
SOURCE_DATE_EPOCH = "1700000000"


def _have_shiv() -> bool:
    return shutil.which("shiv") is not None


def build() -> None:
    if not _have_shiv():
        sys.exit(
            "shiv not found on PATH. Install it once on the build host:\n"
            "    pip install shiv        # or:  uv tool install shiv"
        )
    DIST.mkdir(parents=True, exist_ok=True)
    cmd = [
        "shiv",
        "--entry-point", ENTRY_POINT,
        "--output-file", str(BIN),
        "--python", PYTHON,
        "--reproducible",
        ".",  # install this project (pyproject.toml) + dependencies into the zipapp
    ]
    print("+ " + " ".join(cmd))
    env = dict(os.environ, SOURCE_DATE_EPOCH=SOURCE_DATE_EPOCH)
    subprocess.run(cmd, check=True, cwd=str(ROOT), env=env)
    BIN.chmod(0o755)
    size = BIN.stat().st_size
    print(f"wrote {BIN} ({size} bytes, ~{size // 1024} KiB)")


def check() -> None:
    if not BIN.exists() or not os.access(BIN, os.X_OK):
        sys.exit(f"{BIN} missing or not executable — run: make build")
    r = subprocess.run([str(BIN), "--help"], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True)
    if r.returncode != 0:
        sys.exit(f"{BIN} smoke test failed (rc={r.returncode}):\n{r.stdout}")
    print(f"{BIN} OK (smoke test passed)")


def main(argv: list[str]) -> int:
    if "--check" in argv:
        check()
    else:
        build()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
