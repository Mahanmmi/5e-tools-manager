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
    jid = jobs.submit(cfg, "update", _do_update, {
        "no_seo": bool(data.get("no_seo")),
        "long_pull": bool(data.get("long_pull")),
    })
    return jsonify({"job_id": jid}), 202


def _do_update(cfg, con, no_seo=False, long_pull=False):
    from _5etools_mgr.commands import cmd_update
    cmd_update(cfg, con, Namespace(no_seo=no_seo, long_pull=long_pull))


@bp.post("/rebuild-sw")
def rebuild_sw_route():
    cfg = current_app.config["FETOOLS_CFG"]
    jid = jobs.submit(cfg, "rebuild-sw", lambda cfg, con: rebuild_sw(cfg), {})
    return jsonify({"job_id": jid}), 202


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
