"""Auth endpoints: login / logout / whoami (mounted at /mgr-api/auth)."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, redirect, request, session

from _5etools_mgr.runtime import meta_get
from _5etools_mgr.web.auth import PW_HASH_KEY, verify_password
from _5etools_mgr.web.db import get_con

bp = Blueprint("auth", __name__)


def _password_from_request() -> str:
    # Pull the password from a JSON body OR a form-encoded body — NEVER the query string.
    # Accepting form-encoded lets the login page authenticate even if its JS doesn't load
    # (the form is method=POST, so the password is in the body, not the URL).
    data = request.get_json(silent=True) or request.form.to_dict()
    return (data.get("password") if data else "") or ""


@bp.post("/login")
def login():
    pw = _password_from_request()
    want_json = request.is_json
    auth_enabled = current_app.config.get("DASHBOARD_AUTH_ENABLED", True)

    def ok():
        session.permanent = True
        session["authed"] = True
        # fetch (JSON) -> JSON; native form POST (no JS) -> redirect into the SPA
        return jsonify({"ok": True, "auth_enabled": auth_enabled}) if want_json else redirect("/mgr-dash/")

    if not auth_enabled:
        return ok()
    stored = meta_get(get_con(), PW_HASH_KEY)
    if stored and verify_password(pw, stored):
        return ok()
    if want_json:
        return jsonify({"ok": False, "error": "invalid password"}), 401
    return redirect("/mgr-dash/login?error=1")  # native form POST failed; no secret in the URL


@bp.post("/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


@bp.get("/me")
def me():
    auth_enabled = current_app.config.get("DASHBOARD_AUTH_ENABLED", True)
    authed = (not auth_enabled) or session.get("authed") is True
    return jsonify({"authed": authed, "auth_enabled": auth_enabled})
