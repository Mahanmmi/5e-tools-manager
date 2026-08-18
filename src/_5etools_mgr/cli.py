from __future__ import annotations

import argparse
import subprocess
import sys

from _5etools_mgr import __version__
from _5etools_mgr.output import info, err, DieError
from _5etools_mgr.config import load_config
from _5etools_mgr.runtime import db_connect
from _5etools_mgr.commands import (cmd_install, cmd_update, cmd_brew, cmd_rebuild_sw,
                                  cmd_wire, cmd_status, cmd_config, cmd_serve, cmd_dashboard)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="5etools-mgr", description="Self-host manager for 5etools")
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--version", action="version", version=f"5etools-mgr {__version__}")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("install", help="wire everything: node, repos, build, nginx, symlink")

    up = sub.add_parser("update", help="pull repos, upgrade brews, rebuild site + service worker")
    up.add_argument("--no-seo", action="store_true", help="skip SEO page generation")
    up.add_argument("--pull-timeout", type=int, default=None, metavar="SECS",
                    help="per-pull timeout in seconds (overrides [repos].pull_timeout; 0 = no cap)")
    up.add_argument("--long-pull", action="store_true",
                    help="(deprecated, use --pull-timeout) alias for --pull-timeout 3600 (1h)")

    b = sub.add_parser("brew", help="manage homebrew (interactive by default)")
    bs = b.add_subparsers(dest="brew_cmd")
    bl = bs.add_parser("list", help="interactive picker (or --plain for text)")
    bl.add_argument("--plain", action="store_true")
    bl.add_argument("--installed", action="store_true")
    bl.add_argument("filter", nargs="?")
    bsyc = bs.add_parser("sync", help="refresh local homebrew clone + index")
    bsyc.add_argument("--pull-timeout", type=int, default=None, metavar="SECS",
                      help="per-pull timeout in seconds (overrides [repos].pull_timeout; 0 = no cap)")
    se = bs.add_parser("search"); se.add_argument("term")
    bi = bs.add_parser("info"); bi.add_argument("query")
    ins = bs.add_parser("install"); ins.add_argument("queries", nargs="+")
    ins.add_argument("--no-sw", action="store_true"); ins.add_argument("--no-deps", action="store_true")
    un = bs.add_parser("uninstall"); un.add_argument("queries", nargs="+")
    un.add_argument("--no-sw", action="store_true"); un.add_argument("--force", action="store_true")
    rp = bs.add_parser("reapply", help="re-copy all installed brews from the clone "
                                       "(heal deployed files after a rewrite-logic change)")
    rp.add_argument("--no-sw", action="store_true")

    sub.add_parser("rebuild-sw", help="rebuild the production service worker")
    sub.add_parser("wire", help="(re)apply nginx config + PATH symlink + ownership")
    sub.add_parser("status", help="show site/homebrew/state status")
    sub.add_parser("config", help="print resolved configuration")

    srv = sub.add_parser("serve", help="run the web dashboard (Flask API + SPA) via gunicorn")
    srv.add_argument("--host", help="bind host (default: 127.0.0.1)")
    srv.add_argument("--port", type=int, help="bind port (default: 8000)")
    srv.add_argument("--threads", type=int, help="gunicorn threads (default: 8)")

    dsh = sub.add_parser("dashboard", help="dashboard admin (set login password)")
    dsh_sub = dsh.add_subparsers(dest="dash_cmd")
    dsh_sub.add_parser("passwd", help="set/change the dashboard login password")
    return p


def main(argv: list[str] | None = None) -> int:
    # argv defaults to sys.argv[1:] so the entry point can be called with no args
    # (as shiv/setuptools console scripts do) as well as with an explicit list.
    if argv is None:
        argv = sys.argv[1:]
    p = build_parser()
    args = p.parse_args(argv)
    # `die` raises DieError (config.py's load_config and the command handlers can all hit
    # it), so the whole post-parse body is wrapped here. KeyboardInterrupt stays distinct.
    try:
        cfg, used = load_config(args.config)
        con = db_connect(cfg)

        if args.cmd is None:
            p.print_help()
            return 0
        if used:
            info(f"config: {used}")

        dispatch = {
            "install": cmd_install,
            "update": cmd_update,
            "brew": cmd_brew,
            "rebuild-sw": cmd_rebuild_sw,
            "wire": cmd_wire,
            "status": cmd_status,
            "config": cmd_config,
            "serve": cmd_serve,
            "dashboard": cmd_dashboard,
        }
        # default brew subcommand
        if args.cmd == "brew" and getattr(args, "brew_cmd", None) is None:
            args.brew_cmd = None
        dispatch[args.cmd](cfg, con, args)
    except DieError as e:
        err(e.message)
        return e.code
    except subprocess.CalledProcessError as e:
        # NOTE: do not call `die` here — a raise inside an except clause escapes this try.
        err(f"command failed ({e.returncode}): {' '.join(map(str, e.cmd))}")
        return 1
    except KeyboardInterrupt:
        print()
        return 130
    return 0
