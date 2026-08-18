from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from _5etools_mgr.output import info, ok, warn, die, _c
from _5etools_mgr.runtime import (ensure_repo, pull, pull_timeout_for,
                                 LONG_PULL_TIMEOUT, meta_get, meta_set, repo_head, _sha256, _now)
from _5etools_mgr.brew import brew_sync, installed_set, available_map, resolve
from _5etools_mgr.install import (brew_dir, copy_brew, do_install, do_uninstall,
                                 write_index, apply_brew_changes, reapply_installed)
from _5etools_mgr.system import (guard_is_deployed, build_site, configure_nginx,
                                fix_perms, rebuild_sw, node_major, ensure_node)


# --------------------------------------------------------------------------- #
# Interactive picker
# --------------------------------------------------------------------------- #
def interactive_manage(cfg, con) -> None:
    if not sys.stdout.isatty():
        die("interactive picker needs a TTY — use 'brew list --plain' or explicit install/uninstall")
    brew_sync(cfg, con)
    try:
        from InquirerPy import inquirer
        from InquirerPy.base.control import Choice
    except ModuleNotFoundError:
        die("InquirerPy missing — rebuild the CLI (make build)")

    inst = installed_set(con)
    rows = list(con.execute("SELECT * FROM available"))

    def label(r):
        names = json.loads(r["names"] or "[]")
        nm = names[0] if names else r["filename"].rsplit(".json", 1)[0]
        return f"[{r['category']}] {nm} — {r['filename']}"

    rows.sort(key=lambda r: (r["filename"] not in inst, r["filename"].lower()))
    choices = [Choice(value=r["filename"], name=label(r), enabled=(r["filename"] in inst)) for r in rows]

    selected = inquirer.fuzzy(
        message="Select brews to install/uninstall (installed are pre-checked):",
        choices=choices, multiselect=True, border=True, max_height="75%",
        instruction="[type=filter  Tab=toggle  ^A=all  ^R=invert  Enter=apply]",
        long_instruction=(
            "Type to fuzzy-filter. Tab / Shift-Tab toggles the highlighted brew (● = selected) and "
            "moves down / up. Ctrl-A selects all; Ctrl-R inverts. Arrows move without toggling. "
            "Enter applies: newly-checked are installed, unchecked are removed."
        ),
        marker="● ",
    ).execute()

    sel = set(selected)
    to_install = sorted(sel - inst)
    to_uninstall = sorted(inst - sel)
    if not to_install and not to_uninstall:
        info("no changes")
        return
    if to_install:
        print(_c("32", "install:") + "\n  " + "\n  ".join(to_install))
    if to_uninstall:
        print(_c("31", "uninstall:") + "\n  " + "\n  ".join(to_uninstall))
    if not inquirer.confirm(message="Apply these changes?", default=True).execute():
        info("aborted")
        return
    apply_brew_changes(cfg, con, to_install=to_install, to_uninstall=to_uninstall)
    ok("done")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_install(cfg, con, args) -> None:
    ensure_node(cfg)
    ensure_repo(cfg["site"]["src_repo"], cfg["site"]["dir"], cfg["site"]["src_branch"], method=cfg["repos"]["method"])
    ensure_repo(cfg["site"]["img_repo"], str(Path(cfg["site"]["dir"]) / "img"), cfg["site"]["img_branch"], method=cfg["repos"]["method"])
    brew_sync(cfg, con)
    guard_is_deployed(cfg)
    # migrate any pre-existing brews into the DB
    for p in brew_dir(cfg).glob("*.json"):
        if p.name == "index.json":
            continue
        fn = p.name
        if not con.execute("SELECT 1 FROM installed WHERE filename=?", (fn,)).fetchone():
            r = con.execute("SELECT * FROM available WHERE filename=?", (fn,)).fetchone()
            con.execute("INSERT OR REPLACE INTO installed VALUES(?,?,?,?,?,?,?)",
                        (fn, r["category"] if r else "?", r["src_path"] if r else fn,
                         _sha256(p), meta_get(con, "repo_commit", "?"), _now(), _now()))
    con.commit()
    write_index(cfg, con)
    build_site(cfg, seo=cfg["build"]["seo"])
    wire(cfg)
    ok("install complete")


def symlink_cli() -> None:
    if os.geteuid() != 0:
        return
    target = Path("/usr/local/bin/5etools-mgr")
    # sys.argv[0] is the path used to invoke us — correct for a shiv zipapp (where __file__
    # points into a temp extraction dir) and for a plain script alike.
    self_path = Path(sys.argv[0]).resolve()
    try:
        if target.is_symlink() or target.exists():
            target.unlink()
        target.symlink_to(self_path)
        ok(f"symlinked {target} -> {self_path}")
    except Exception as e:
        warn(f"symlink skipped: {e}")


def wire(cfg) -> None:
    """Idempotent post-build wiring: nginx image serving, PATH symlink, ownership."""
    configure_nginx(cfg)
    symlink_cli()
    fix_perms(cfg)


def cmd_wire(cfg, con, args) -> None:
    wire(cfg)
    ok("wiring complete")


def cmd_update(cfg, con, args) -> None:
    # `--pull-timeout SECS` overrides the config cap ([repos].pull_timeout) for this run; 0 = no
    # cap. `--long-pull` is a deprecated alias for --pull-timeout 3600 (1h). Either way `t` is the
    # single per-pull cap applied to every pull in this update.
    override = getattr(args, "pull_timeout", None)
    if override is None and getattr(args, "long_pull", False):
        override = LONG_PULL_TIMEOUT
    t = pull_timeout_for(cfg, override)
    brew_sync(cfg, con, pull_timeout=t)
    sdir = cfg["site"]["dir"]
    info("updating site repo")
    pull(sdir, timeout=t)
    imgdir = Path(sdir) / "img"
    if (imgdir / ".git").is_dir():
        info("updating site images")
        # Best-effort: the img repo is multi-GB and on a flaky link its fetch can stall for the
        # full window. Don't let that block the update — keep the existing mirror and move on.
        pull(str(imgdir), fatal=False, timeout=t)
    guard_is_deployed(cfg)
    # upgrade installed brews to latest upstream
    inst = sorted(installed_set(con))
    if inst:
        info(f"upgrading {len(inst)} installed brews to latest")
        avail = available_map(con)
        for fn in inst:
            if fn in avail:
                copy_brew(cfg, con, fn)
                con.execute("UPDATE installed SET sha256=?, repo_commit=?, updated_at=? WHERE filename=?",
                            (_sha256(brew_dir(cfg) / fn), meta_get(con, "repo_commit", "?"), _now(), fn))
            else:
                warn(f"installed brew '{fn}' no longer upstream — keeping existing copy")
        con.commit()
    write_index(cfg, con)
    build_site(cfg, seo=(cfg["build"]["seo"] and not args.no_seo))
    fix_perms(cfg)
    ver = json.loads((Path(sdir) / "package.json").read_text()).get("version", "?")
    ok(f"updated to site v{ver}")


def cmd_brew(cfg, con, args) -> None:
    sub = args.brew_cmd
    if sub in (None, "list") and not getattr(args, "plain", False):
        interactive_manage(cfg, con)
        return
    if sub == "sync":
        brew_sync(cfg, con, pull_timeout=pull_timeout_for(cfg, getattr(args, "pull_timeout", None)))
        return
    brew_sync(cfg, con, pull_repos=False)  # ensure index exists; cheap
    if sub == "list":
        inst = installed_set(con)
        rows = list(con.execute("SELECT * FROM available ORDER BY category, filename"))
        flt = (args.filter or "").lower()
        only_inst = args.installed
        for r in rows:
            fn = r["filename"]
            if only_inst and fn not in inst:
                continue
            line = f"{r['category']}/{fn}"
            if flt and flt not in line.lower():
                continue
            print(("* " if fn in inst else "  ") + line)
        return
    if sub == "search":
        q = args.term.lower()
        for r in con.execute("SELECT * FROM available ORDER BY filename"):
            hay = " ".join([r["filename"], " ".join(json.loads(r["names"] or "[]")),
                            " ".join(json.loads(r["abbrevs"] or "[]"))]).lower()
            if q in hay:
                print(f"{r['category']}/{r['filename']}")
        return
    if sub == "info":
        fn = resolve(con, args.query)
        r = con.execute("SELECT * FROM available WHERE filename=?", (fn,)).fetchone()
        inst = fn in installed_set(con)
        print(json.dumps({
            "filename": fn, "category": r["category"], "src_path": r["src_path"],
            "names": json.loads(r["names"] or "[]"), "abbrevs": json.loads(r["abbrevs"] or "[]"),
            "installed": inst,
        }, indent=2, ensure_ascii=False))
        return
    if sub == "install":
        fns = [resolve(con, q) for q in args.queries]
        done = do_install(cfg, con, fns, resolve_deps=not args.no_deps)
        write_index(cfg, con)
        fix_perms(cfg)
        if not args.no_sw:
            rebuild_sw(cfg)
        ok("installed: " + ", ".join(done))
        return
    if sub == "uninstall":
        # accept names or queries; match against installed first
        inst = installed_set(con)
        names = []
        for q in args.queries:
            if q in inst:
                names.append(q)
            else:
                names.append(resolve(con, q))
        done = do_uninstall(cfg, con, names, force=args.force)
        write_index(cfg, con)
        fix_perms(cfg)
        if done and not args.no_sw:
            rebuild_sw(cfg)
        ok("uninstalled: " + (", ".join(done) if done else "(nothing)"))
        return
    if sub == "reapply":
        done = reapply_installed(cfg, con, rebuild=not args.no_sw)
        ok("re-applied: " + (", ".join(done) if done else "(nothing)"))
        return


def cmd_rebuild_sw(cfg, con, args) -> None:
    rebuild_sw(cfg)


def gather_status(cfg, con) -> dict:
    """Collect site/homebrew/state status as a dict (shared by `status` CLI and the
    dashboard /status endpoint)."""
    sdir = Path(cfg["site"]["dir"])
    pkg = sdir / "package.json"
    ver = json.loads(pkg.read_text()).get("version") if pkg.is_file() else None
    sw = sdir / "sw.js"
    swinfo = (time.strftime("%Y-%m-%d %H:%M", time.localtime(sw.stat().st_mtime))
              if sw.is_file() else None)
    imgdir = Path(cfg["homebrew"]["img_dir"])
    mirror = cfg["images"]["mode"] == "mirror"
    img_present = mirror and (imgdir / ".git").is_dir()
    return {
        "site": {
            "dir": str(sdir),
            "version": ver,
            "src_head": repo_head(str(sdir)),
            "img_head": repo_head(str(sdir / "img")),
            "sw_js": swinfo,
        },
        "homebrew": {
            "repo_dir": cfg["homebrew"]["repo_dir"],
            "repo_commit": meta_get(con, "repo_commit", "?"),
            "synced_at": meta_get(con, "synced_at", "never"),
            "available": con.execute("SELECT COUNT(*) c FROM available").fetchone()["c"],
            "installed": con.execute("SELECT COUNT(*) c FROM installed").fetchone()["c"],
        },
        "images": {
            "mode": cfg["images"]["mode"],
            "img_dir": cfg["homebrew"]["img_dir"],
            "img_head": repo_head(str(imgdir)) if img_present else None,
            "img_present": img_present,
            "serve_gh": cfg["images"]["serve_gh"],
        },
        "node": node_major(),
    }


def cmd_status(cfg, con, args) -> None:
    s = gather_status(cfg, con)
    site, hb, im, n = s["site"], s["homebrew"], s["images"], s["node"]
    ver = site["version"] if site["version"] is not None else "(no site)"
    print(f"site:        {site['dir']}  v{ver}")
    print(f"  src @ {site['src_head']}   img @ {site['img_head']}")
    print(f"  sw.js:     {site['sw_js'] or 'MISSING'}")
    print(f"homebrew:    {hb['repo_dir']} @ {hb['repo_commit']}  (synced {hb['synced_at']})")
    print(f"  available: {hb['available']}")
    print(f"  installed: {hb['installed']}")
    if im["mode"] == "mirror":
        if im["img_present"]:
            print(f"hb-images:   {im['img_dir']} @ {im['img_head']}  (mirror)")
        else:
            print(f"hb-images:   {im['img_dir']}  MISSING (run 'brew sync')")
    else:
        print(f"hb-images:   mode={im['mode']} (proxy via {im['serve_gh']})")
    print(f"node:        v{n}" if n else "node:        (missing)")


def cmd_config(cfg, con, args) -> None:
    print(json.dumps(cfg, indent=2))


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
def cmd_serve(cfg, con, args) -> None:
    """Run the web dashboard (Flask API + Vue SPA) under gunicorn, behind nginx.

    Long ops stream over SSE; a single worker process + threads owns the in-memory job
    state. gunicorn is launched programmatically (no shell-out) with the already-built app
    object, so the shiv zipapp's sys.path is inherited by the forked worker.
    """
    if not cfg["dashboard"]["enabled"]:
        info("dashboard disabled ([dashboard].enabled=false) — not serving")
        return
    dash = cfg["dashboard"]
    if getattr(args, "host", None):
        dash["host"] = args.host
    if getattr(args, "port", None):
        dash["port"] = int(args.port)
    if getattr(args, "threads", None):
        dash["threads"] = int(args.threads)
    try:
        from gunicorn.app.base import BaseApplication
    except ModuleNotFoundError:
        die("gunicorn missing — rebuild the CLI (make build) or `pip install gunicorn`")
    from _5etools_mgr.web.app import create_app
    app = create_app(cfg)  # runs bootstrap_auth (logs the generated password if first run)
    opts = {
        "bind": [f"{dash['host']}:{dash['port']}"],
        "workers": 1,            # one process: shared in-memory job/SSE state
        "threads": int(dash["threads"]),
        "preload_app": True,     # load the app in the arbiter; worker inherits via fork
        "timeout": 0,            # never kill workers — long jobs + long-lived SSE streams
        "graceful_timeout": 30,
        "accesslog": "-",        # stdout
        "errorlog": "-",         # stderr
        "default_proc_name": "5etools-mgr",
    }

    class _GunicornApp(BaseApplication):
        def __init__(self, application, options):
            self.application = application
            self.options = options
            super().__init__()

        def load_config(self):
            for k, v in self.options.items():
                self.cfg.set(k.lower(), v)

        def load(self):
            return self.application

    info(f"dashboard: serving on http://{dash['host']}:{dash['port']} "
         f"(nginx proxies {dash['public_url_prefix_api']} + {dash['public_url_prefix_dash']})")
    _GunicornApp(app, opts).run()


def cmd_dashboard(cfg, con, args) -> None:
    """Dashboard admin. Currently: `passwd` sets/changes the login password."""
    if getattr(args, "dash_cmd", None) != "passwd":
        die("usage: 5etools-mgr dashboard passwd")
    import getpass
    from _5etools_mgr.web.auth import hash_password, PW_HASH_KEY
    pw = getpass.getpass("New dashboard password: ")
    pw2 = getpass.getpass("Confirm: ")
    if not pw or pw != pw2:
        die("passwords did not match (or empty)")
    meta_set(con, PW_HASH_KEY, hash_password(pw))
    ok("dashboard password updated")
