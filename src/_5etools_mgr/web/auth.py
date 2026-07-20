"""Authentication for the dashboard.

A single admin password, PBKDF2-HMAC-SHA256 hashed, stored in the `meta` table. Flask's
built-in signed-cookie session holds the login (no server-side session store). When
`[dashboard].auth_enabled` is false, every check passes (local/loopback installs).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import timedelta
from functools import wraps
from typing import Callable

from flask import current_app, redirect, request, session

from _5etools_mgr.runtime import meta_get

PW_HASH_KEY = "dashboard_pw_hash"
SECRET_KEY = "dashboard_secret_key"
# OWASP-recommended minimum iterations for PBKDF2-HMAC-SHA256.
_ITER = 310_000


# --------------------------------------------------------------------------- #
# Password hashing (stdlib only — no argon2 dependency)
# --------------------------------------------------------------------------- #
def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, _ITER)
    return f"pbkdf2_sha256${_ITER}${salt.hex()}${digest.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        iters_i = int(iters)
        salt = bytes.fromhex(salt_hex)
        want = bytes.fromhex(hash_hex)
    except Exception:
        return False
    got = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters_i)
    return hmac.compare_digest(got, want)


# --------------------------------------------------------------------------- #
# Secret key (session signing)
# --------------------------------------------------------------------------- #
def get_secret_key(cfg: dict, con) -> str:
    if cfg["dashboard"]["secret_key"]:
        return cfg["dashboard"]["secret_key"]
    stored = meta_get(con, SECRET_KEY)
    if stored:
        return stored
    # Not bootstrapped yet — an ephemeral key keeps create_app() usable; bootstrap_auth()
    # persists a stable one so sessions survive across gunicorn restarts.
    return secrets.token_urlsafe(32)


# --------------------------------------------------------------------------- #
# First-run bootstrap (generate & log once)
# --------------------------------------------------------------------------- #
def bootstrap_auth(cfg: dict, con) -> str | None:
    """Ensure a password hash + a stable secret key exist.

    If `auth_enabled` and no password is set, generate a random one, persist only its
    hash, and return the plaintext so the caller can log it ONCE (it then appears in
    `docker compose logs`). Returns None when no password was generated. Also persists a
    generated secret key when neither config nor meta provides one.
    """
    from _5etools_mgr.runtime import meta_set

    generated = None
    if cfg["dashboard"]["auth_enabled"] and not meta_get(con, PW_HASH_KEY):
        pw = secrets.token_urlsafe(18)
        meta_set(con, PW_HASH_KEY, hash_password(pw))
        generated = pw
    if not cfg["dashboard"]["secret_key"] and not meta_get(con, SECRET_KEY):
        meta_set(con, SECRET_KEY, secrets.token_urlsafe(32))
    return generated


def init_auth(app, cfg: dict, con) -> None:
    """Wire Flask session config. Call AFTER bootstrap_auth so meta keys exist."""
    app.config["DASHBOARD_AUTH_ENABLED"] = bool(cfg["dashboard"]["auth_enabled"])
    app.secret_key = get_secret_key(cfg, con)
    app.permanent_session_lifetime = timedelta(hours=cfg["dashboard"]["session_lifetime_hours"])


# --------------------------------------------------------------------------- #
# Request-time checks
# --------------------------------------------------------------------------- #
def is_authed() -> bool:
    if not current_app.config.get("DASHBOARD_AUTH_ENABLED", True):
        return True
    return session.get("authed") is True


def login_required(view: Callable) -> Callable:
    """Belt-and-suspenders per-route guard. The app-wide `before_request` gate in
    web.app is the primary enforcement; this is available for any route that opts in."""

    @wraps(view)
    def _wrap(*args, **kwargs):
        if not is_authed():
            if request.path.startswith("/mgr-api/"):
                from flask import jsonify
                return jsonify({"error": "unauthorized"}), 401
            return redirect("/mgr-dash/login")
        return view(*args, **kwargs)

    return _wrap
