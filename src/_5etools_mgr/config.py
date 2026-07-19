from __future__ import annotations

import json
import os
from pathlib import Path

try:
    import tomllib  # py3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

from _5etools_mgr.output import die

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
