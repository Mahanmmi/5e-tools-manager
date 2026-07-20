"""Flask application factory for the dashboard.

API blueprints mount under `/mgr-api` (auth-gated except `/auth/login` + `/auth/me`); the
Vue SPA is served under `/mgr-dash` from package-bundled static assets (also auth-gated,
except the standalone `/mgr-dash/login` page).
"""
from __future__ import annotations

import importlib.resources
from pathlib import Path

from flask import Flask, jsonify, redirect, request, send_from_directory

from _5etools_mgr.config import load_config
from _5etools_mgr.output import info
from _5etools_mgr.runtime import db_connect
from _5etools_mgr.web.auth import bootstrap_auth, init_auth, is_authed
from _5etools_mgr.web.db import close_con
from _5etools_mgr.web.api.auth import bp as auth_bp
from _5etools_mgr.web.api.system import bp as system_bp
from _5etools_mgr.web.api.brew import bp as brew_bp


def create_app(cfg: dict | None = None) -> Flask:
    if cfg is None:
        cfg = load_config(None)[0]
    app = Flask(__name__, static_folder=None)
    app.config["FETOOLS_CFG"] = cfg

    # First-run auth bootstrap (generate & log the password once), then wire sessions.
    con = db_connect(cfg)
    generated = bootstrap_auth(cfg, con)
    init_auth(app, cfg, con)
    con.close()
    if generated:
        info("dashboard: generated admin password (change it with `5etools-mgr dashboard passwd`): "
             + generated)

    api = cfg["dashboard"]["public_url_prefix_api"]   # /mgr-api
    dash = cfg["dashboard"]["public_url_prefix_dash"]  # /mgr-dash

    app.register_blueprint(auth_bp, url_prefix=api + "/auth")
    app.register_blueprint(system_bp, url_prefix=api)
    app.register_blueprint(brew_bp, url_prefix=api)

    _register_dashboard(app, api, dash)
    app.before_request(lambda: _gate(api, dash))
    app.teardown_appcontext(close_con)
    return app


def _register_dashboard(app: Flask, api: str, dash: str) -> None:
    try:
        static_root = str(importlib.resources.files("_5etools_mgr.web") / "static")
    except Exception:
        static_root = None

    @app.route(dash + "/login")
    def _dash_login():
        # Standalone self-contained login (no SPA dependency) so the dashboard shell itself
        # stays behind auth. The form is method=POST pointed at the API login endpoint, so
        # it works even with JS off; with JS on, the handler below does an async fetch.
        return _login_html(api, dash)

    @app.route(dash + "/", defaults={"path": ""})
    @app.route(dash + "/<path:path>")
    def _dash(path=""):
        if static_root is None or not Path(static_root).is_dir():
            return "dashboard not built (run `make dash` before `make build`)", 404
        # Real asset → serve it; anything else → SPA fallback (client-side routing).
        if path and (Path(static_root) / path).is_file():
            return send_from_directory(static_root, path)
        return send_from_directory(static_root, "index.html")


def _gate(api: str, dash: str):
    """Auth gate for API + dashboard. Login endpoints are exempt; API failures return JSON
    401, dashboard failures redirect to the login page. No-op when auth is disabled."""
    path = request.path
    # Public entry points: login (posts credentials) + me (lets the SPA detect auth state
    # before deciding whether to show the login screen) on the API, and the login page on
    # the dashboard. Everything else under /mgr-api and /mgr-dash requires a session.
    if path in (api + "/auth/login", api + "/auth/me", dash + "/login"):
        return None
    if path.startswith(api + "/") or path.startswith(dash + "/"):
        if not is_authed():
            if path.startswith(api + "/"):
                return jsonify({"error": "unauthorized"}), 401
            return redirect(dash + "/login")
    return None


def _login_html(api: str, dash: str) -> str:
    # Plain (non-f-)string: the CSS/JS braces below are LITERAL SINGLE BRACES. The form is
    # method=POST + action=<login endpoint> so that even if this script does not run, the
    # browser POSTs the password in the BODY (never the query string); the endpoint accepts
    # form-encoded and redirects into the SPA. {API}/{DASH} are filled by .replace below.
    html = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>5etools-mgr login</title><style>
body{font-family:system-ui,Segoe UI,sans-serif;background:#0b0f14;color:#e5e7eb;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.box{background:#111827;padding:2rem 1.75rem;border-radius:14px;
box-shadow:0 10px 40px rgba(0,0,0,.45);width:330px;border:1px solid #1f2937}
h1{margin:0 0 .25rem;font-size:1.05rem;font-weight:600}
p.sub{margin:0 0 1.25rem;color:#94a3b8;font-size:.8rem}
label{display:block;font-size:.78rem;color:#94a3b8;margin:.6rem 0 .25rem}
input{width:100%;box-sizing:border-box;padding:.6rem .7rem;border:1px solid #374151;
border-radius:8px;background:#0b0f14;color:#e5e7eb;font-size:.95rem}
input:focus{outline:none;border-color:#2563eb}
button{width:100%;margin-top:1rem;padding:.65rem;border:0;border-radius:8px;
background:#2563eb;color:#fff;font-weight:600;cursor:pointer;font-size:.95rem}
button:hover{background:#1d4ed8}
.err{color:#f87171;font-size:.82rem;min-height:1.1em;margin-top:.6rem}
</style></head><body>
<form class=box id=f method=post action="{API}/auth/login" autocomplete=on>
<h1>5etools-mgr</h1><p class=sub>management dashboard</p>
<label for=pw>Password</label>
<input id=pw type=password name=password autofocus required>
<div class=err id=e></div>
<button type=submit>Log in</button>
</form><script>
const API = "{API}", DASH = "{DASH}";
if (new URLSearchParams(location.search).get("error")) e.textContent = "Invalid password";
f.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  e.textContent = "";
  const r = await fetch(API + "/auth/login", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({password: pw.value}),
  });
  if (r.ok) { location.href = DASH + "/"; }
  else { e.textContent = "Invalid password"; }
});
</script></body></html>"""
    return html.replace("{API}", api).replace("{DASH}", dash)
