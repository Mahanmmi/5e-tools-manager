"""Brew endpoints (mounted at /mgr-api). Read-only queries are synchronous; install /
uninstall / apply / sync run as background jobs."""
from __future__ import annotations

import json

from flask import Blueprint, current_app, jsonify, request

from _5etools_mgr.brew import available_map, brew_sync, installed_set, resolve
from _5etools_mgr.install import apply_brew_changes, do_install, do_uninstall, reapply_installed, write_index
from _5etools_mgr.output import DieError
from _5etools_mgr.system import fix_perms, rebuild_sw
from _5etools_mgr.web import jobs
from _5etools_mgr.web.db import get_con

bp = Blueprint("brew", __name__)


def _row(r, inst) -> dict:
    return {
        "filename": r["filename"], "category": r["category"], "src_path": r["src_path"],
        "names": json.loads(r["names"] or "[]"), "abbrevs": json.loads(r["abbrevs"] or "[]"),
        "installed": r["filename"] in inst,
    }


def _all_rows() -> list[dict]:
    con = get_con()
    inst = installed_set(con)
    rows = [_row(r, inst)
            for r in con.execute("SELECT * FROM available ORDER BY category, filename")]
    # Installed brews float to the top (matches the CLI picker), then category, then filename.
    rows.sort(key=lambda r: (not r["installed"], r["category"], r["filename"]))
    return rows


# --- read-only ------------------------------------------------------------- #
@bp.get("/brew/list")
def brew_list():
    return jsonify({"brews": _all_rows()})


@bp.get("/brew/search")
def brew_search():
    q = (request.args.get("q") or "").lower()
    rows = _all_rows()
    if q:
        def hay(r):
            return (r["filename"] + " " + " ".join(r["names"]) + " " + " ".join(r["abbrevs"])).lower()
        rows = [r for r in rows if q in hay(r)]
    return jsonify({"brews": rows, "q": q})


@bp.get("/brew/info")
def brew_info():
    q = request.args.get("q") or ""
    try:
        fn = resolve(get_con(), q)
    except DieError as e:
        return jsonify({"error": e.message}), 404
    r = get_con().execute("SELECT * FROM available WHERE filename=?", (fn,)).fetchone()
    if r is None:
        return jsonify({"error": "not found"}), 404
    return jsonify(_row(r, installed_set(get_con())))


# --- mutating -> background jobs ------------------------------------------- #
@bp.post("/brew/sync")
def brew_sync_route():
    cfg = current_app.config["FETOOLS_CFG"]
    jid = jobs.submit(cfg, "brew/sync", lambda cfg, con: brew_sync(cfg, con), {})
    return jsonify({"job_id": jid}), 202


@bp.post("/brew/install")
def brew_install():
    data = request.get_json(silent=True) or {}
    queries = data.get("queries") or []
    if not queries:
        return jsonify({"error": "queries required"}), 400
    cfg = current_app.config["FETOOLS_CFG"]
    args = {"queries": queries,
            "no_deps": bool(data.get("no_deps")), "no_sw": bool(data.get("no_sw"))}
    jid = jobs.submit(cfg, "brew/install", _job_install, args)
    return jsonify({"job_id": jid}), 202


def _job_install(cfg, con, queries, no_deps=False, no_sw=False):
    brew_sync(cfg, con, pull_repos=False)
    fns = [resolve(con, q) for q in queries]
    done = do_install(cfg, con, fns, resolve_deps=not no_deps)
    write_index(cfg, con)
    fix_perms(cfg)
    if not no_sw:
        rebuild_sw(cfg)
    return {"installed": done}


@bp.post("/brew/uninstall")
def brew_uninstall():
    data = request.get_json(silent=True) or {}
    queries = data.get("queries") or []
    if not queries:
        return jsonify({"error": "queries required"}), 400
    cfg = current_app.config["FETOOLS_CFG"]
    args = {"queries": queries,
            "force": bool(data.get("force")), "no_sw": bool(data.get("no_sw"))}
    jid = jobs.submit(cfg, "brew/uninstall", _job_uninstall, args)
    return jsonify({"job_id": jid}), 202


def _job_uninstall(cfg, con, queries, force=False, no_sw=False):
    brew_sync(cfg, con, pull_repos=False)
    inst = installed_set(con)
    names = [q if q in inst else resolve(con, q) for q in queries]
    done = do_uninstall(cfg, con, names, force=force)
    write_index(cfg, con)
    fix_perms(cfg)
    if done and not no_sw:
        rebuild_sw(cfg)
    return {"uninstalled": done}


@bp.post("/brew/apply")
def brew_apply():
    """Apply a desired-state diff (the web analog of the interactive picker). Body:
    {"install": [filename,...], "uninstall": [filename,...], "rebuild_sw": true}."""
    data = request.get_json(silent=True) or {}
    to_install = data.get("install") or []
    to_uninstall = data.get("uninstall") or []
    if not to_install and not to_uninstall:
        return jsonify({"error": "install or uninstall list required"}), 400
    cfg = current_app.config["FETOOLS_CFG"]
    args = {"install": to_install, "uninstall": to_uninstall,
            "rebuild": bool(data.get("rebuild_sw", True))}
    jid = jobs.submit(cfg, "brew/apply", _job_apply, args)
    return jsonify({"job_id": jid}), 202


def _job_apply(cfg, con, install, uninstall, rebuild=True):
    brew_sync(cfg, con, pull_repos=False)
    return apply_brew_changes(cfg, con, to_install=install,
                              to_uninstall=uninstall, rebuild=rebuild)


@bp.post("/brew/reapply")
def brew_reapply():
    """Re-copy every installed brew from the homebrew clone with the current rewrite rules.
    Heals deployed files after a rewrite-logic fix (e.g. mangled image URLs) without a full
    update — no repo pulls, no site build. Body (all optional): {"rebuild_sw": true}."""
    data = request.get_json(silent=True) or {}
    cfg = current_app.config["FETOOLS_CFG"]
    args = {"rebuild": bool(data.get("rebuild_sw", True))}
    jid = jobs.submit(cfg, "brew/reapply", _job_reapply, args)
    return jsonify({"job_id": jid}), 202


def _job_reapply(cfg, con, rebuild=True):
    brew_sync(cfg, con, pull_repos=False)
    return {"installed": reapply_installed(cfg, con, rebuild=rebuild)}
