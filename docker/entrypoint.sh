#!/bin/sh
# 5etools-mgr container entrypoint.
#
# Two long-running processes: the dashboard (gunicorn, `5etools-mgr serve`) in the
# background, and nginx in the foreground (this script's final `exec`). nginx proxies
# /mgr-api + /mgr-dash to the gunicorn server; the manager's `systemctl reload nginx` is
# handled by /usr/local/bin/systemctl (shim), which sends `nginx -s reload` to this master.
set -eu

# Defensive: named volumes are mounted at these points, but make sure the parents exist.
mkdir -p /var/www /var/lib/5etools-mgr /var/cache/nginx /var/log/nginx /etc/nginx/snippets

# Dashboard (gunicorn): serves the Flask API + Vue SPA on 127.0.0.1:8000. Self-gates on
# [dashboard].enabled. Its output — including the generated admin password on first run —
# goes to the container stdout (`docker compose logs 5etools`). Started before nginx so it
# is ready when nginx begins proxying /mgr-api + /mgr-dash.
5etools-mgr serve &

# Fail fast with a clear message if a mounted/shipped nginx config is invalid.
if ! nginx -t; then
    echo "5etools-mgr: nginx config test failed — fix the config (or your mounts) and restart." >&2
    exit 1
fi

echo "5etools-mgr: nginx starting on :80"
echo "  manage the site with: docker compose exec 5etools 5etools-mgr install"
echo "  dashboard:             http://<host>:8080/mgr-dash/  (password in 'docker compose logs 5etools')"
exec nginx -g 'daemon off;'
