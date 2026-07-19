from __future__ import annotations

import argparse
import subprocess
import sys

from _5etools_mgr import __version__
from _5etools_mgr.output import info
from _5etools_mgr.config import load_config
from _5etools_mgr.runtime import db_connect
from _5etools_mgr.commands import (cmd_install, cmd_update, cmd_brew, cmd_rebuild_sw,
                                  cmd_wire, cmd_status, cmd_config)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="5etools-mgr", description="Self-host manager for 5etools")
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--version", action="version", version=f"5etools-mgr {__version__}")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("install", help="wire everything: node, repos, build, nginx, symlink")

    up = sub.add_parser("update", help="pull repos, upgrade brews, rebuild site + service worker")
    up.add_argument("--no-seo", action="store_true", help="skip SEO page generation")

    b = sub.add_parser("brew", help="manage homebrew (interactive by default)")
    bs = b.add_subparsers(dest="brew_cmd")
    bl = bs.add_parser("list", help="interactive picker (or --plain for text)")
    bl.add_argument("--plain", action="store_true")
    bl.add_argument("--installed", action="store_true")
    bl.add_argument("filter", nargs="?")
    bs.add_parser("sync", help="refresh local homebrew clone + index")
    se = bs.add_parser("search"); se.add_argument("term")
    bi = bs.add_parser("info"); bi.add_argument("query")
    ins = bs.add_parser("install"); ins.add_argument("queries", nargs="+")
    ins.add_argument("--no-sw", action="store_true"); ins.add_argument("--no-deps", action="store_true")
    un = bs.add_parser("uninstall"); un.add_argument("queries", nargs="+")
    un.add_argument("--no-sw", action="store_true"); un.add_argument("--force", action="store_true")

    sub.add_parser("rebuild-sw", help="rebuild the production service worker")
    sub.add_parser("wire", help="(re)apply nginx config + PATH symlink + ownership")
    sub.add_parser("status", help="show site/homebrew/state status")
    sub.add_parser("config", help="print resolved configuration")
    return p


def main(argv: list[str] | None = None) -> int:
    # argv defaults to sys.argv[1:] so the entry point can be called with no args
    # (as shiv/setuptools console scripts do) as well as with an explicit list.
    if argv is None:
        argv = sys.argv[1:]
    p = build_parser()
    args = p.parse_args(argv)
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
    }
    # default brew subcommand
    if args.cmd == "brew" and getattr(args, "brew_cmd", None) is None:
        args.brew_cmd = None
    try:
        dispatch[args.cmd](cfg, con, args)
    except subprocess.CalledProcessError as e:
        die(f"command failed ({e.returncode}): {' '.join(map(str, e.cmd))}")
    except KeyboardInterrupt:
        print()
        return 130
    return 0
