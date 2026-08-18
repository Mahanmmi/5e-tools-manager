"""System endpoints: status / config / install / update / rebuild-sw / jobs (mounted at
/mgr-api). Long ops return 202 {job_id} and run on the background worker."""
from __future__ import annotations

from argparse import Namespace

from flask import Blueprint, Response, current_app, jsonify, request

from _5etools_mgr.commands import gather_status
from _5etools_mgr.system import rebuild_sw
from _5etools_mgr.web import jobs
from _5etools_mgr.web.db import get_con

bp = Blueprint("system", __name__)


@bp.get("/status")
def status():
    return jsonify(gather_status(current_app.config["FETOOLS_CFG"], get_con()))


@bp.get("/config")
def config():
    import json
    cfg = json.loads(json.dumps(current_app.config["FETOOLS_CFG"]))  # deep copy
    if cfg["dashboard"].get("secret_key"):
        cfg["dashboard"]["secret_key"] = "***"
    return jsonify(cfg)


# --- mutating ops -> background jobs --------------------------------------- #
@bp.post("/install")
def install():
    cfg = current_app.config["FETOOLS_CFG"]
    jid = jobs.submit(cfg, "install", _do_install, {})
    return jsonify({"job_id": jid}), 202


def _do_install(cfg, con):
    from _5etools_mgr.commands import cmd_install
    cmd_install(cfg, con, Namespace())


@bp.post("/update")
def update():
    cfg = current_app.config["FETOOLS_CFG"]
    data = request.get_json(silent=True) or {}
    pt = data.get("pull_timeout")
    # back-compat: an older SPA still sending `long_pull` (and no pull_timeout) maps to the 1h preset.
    if pt is None and data.get("long_pull"):
        pt = 3600
    try:
        pt = int(pt) if pt is not None else None
    except (TypeError, ValueError):
        pt = None
    jid = jobs.submit(cfg, "update", _do_update, {
        "no_seo": bool(data.get("no_seo")),
        "pull_timeout": pt,
    })
    return jsonify({"job_id": jid}), 202


def _do_update(cfg, con, no_seo=False, pull_timeout=None):
    from _5etools_mgr.commands import cmd_update
    cmd_update(cfg, con, Namespace(no_seo=no_seo, pull_timeout=pull_timeout))


@bp.post("/rebuild-sw")
def rebuild_sw_route():
    cfg = current_app.config["FETOOLS_CFG"]
    jid = jobs.submit(cfg, "rebuild-sw", lambda cfg, con: rebuild_sw(cfg), {})
    return jsonify({"job_id": jid}), 202


@bp.post("/wire")
def wire_route():
    """(Re)apply nginx config + PATH symlink + ownership (`5etools-mgr wire`). A job, not a
    sync call, because it rewrites the nginx snippet and reloads nginx — must not overlap
    with install/update under the job mutex."""
    cfg = current_app.config["FETOOLS_CFG"]
    jid = jobs.submit(cfg, "wire", _do_wire, {})
    return jsonify({"job_id": jid}), 202


def _do_wire(cfg, con):
    from _5etools_mgr.commands import cmd_wire
    cmd_wire(cfg, con, Namespace())


# --- jobs ------------------------------------------------------------------ #
@bp.get("/jobs")
def list_jobs():
    return jsonify({"jobs": jobs.recent()})


@bp.get("/jobs/<job_id>")
def get_job(job_id):
    s = jobs.summary(job_id)
    if s is None:
        return jsonify({"error": "job not found"}), 404
    return jsonify(s)


@bp.get("/jobs/<job_id>/stream")
def stream_job(job_id):
    def gen():
        for frame in jobs.stream_events(job_id):
            yield frame
    # X-Accel-Buffering disables nginx buffering for this response too (belt+braces with
    # the snippet's proxy_buffering off).
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
