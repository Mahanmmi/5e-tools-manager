"""Per-request SQLite connection helper for the dashboard.

Each request thread gets its own connection (sqlite3's default check_same_thread=True is
satisfied because the connection is created and used within the same thread). The
background job worker in web.jobs opens its OWN connection — it never touches a request's
`g`-scoped one.
"""
from __future__ import annotations

from flask import current_app, g

from _5etools_mgr.runtime import db_connect


def get_con():
    if "con" not in g:
        g.con = db_connect(current_app.config["FETOOLS_CFG"])
    return g.con


def close_con(exc=None) -> None:
    con = g.pop("con", None)
    if con is not None:
        con.close()
