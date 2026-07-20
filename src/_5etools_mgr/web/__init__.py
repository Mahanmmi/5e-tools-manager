"""Web management dashboard for 5etools-mgr.

A Flask application (`app.create_app`) exposing every CLI feature over an API mounted at
`/mgr-api` and a Vue SPA served at `/mgr-dash`, run via `5etools-mgr serve` (gunicorn) and
proxied by nginx. Long operations run as background jobs whose progress is streamed over
SSE. See CLAUDE.md → Dashboard.
"""
