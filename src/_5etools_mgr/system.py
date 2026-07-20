from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from _5etools_mgr.output import info, ok, warn, die
from _5etools_mgr.runtime import run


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
    if cfg["dashboard"]["enabled"]:
        d = cfg["dashboard"]
        up = f"http://{d['host']}:{d['port']}"
        api, dash = d["public_url_prefix_api"], d["public_url_prefix_dash"]
        # proxy_pass with no trailing slash/URI keeps the prefix intact, so Flask's
        # /mgr-api blueprint and /mgr-dash route match unchanged.
        lines += [
            "",
            "# Dashboard: Flask API (/mgr-api) + Vue SPA (/mgr-dash) proxied to the",
            "# manager's gunicorn server (5etools-mgr serve).",
            f"location = {dash} {{ absolute_redirect off; return 302 {dash}/; }}",
            (f"location {dash}/ {{ proxy_pass {up}; proxy_set_header Host $http_host;"
             " proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;"
             " proxy_set_header X-Forwarded-Proto $scheme; }}"),
            (f"location {api}/ {{ proxy_pass {up}; proxy_set_header Host $http_host;"
             " proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;"
             " proxy_set_header X-Forwarded-Proto $scheme; proxy_http_version 1.1;"
             " proxy_buffering off;"        # REQUIRED: stream SSE frames immediately
             " proxy_read_timeout 3600s;"   # long-lived SSE + long-running jobs
             " proxy_send_timeout 3600s; }}"),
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
# Node bootstrap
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
