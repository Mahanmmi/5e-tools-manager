#!/bin/sh
# 5etools-mgr container entrypoint.
#
# The container's only long-running process is nginx (foreground). The manager is driven
# against this live container with `docker compose exec ... 5etools-mgr <cmd>`; its
# `systemctl reload nginx` call is handled by the /usr/local/bin/systemctl shim, which sends
# `nginx -s reload` to this master.
set -eu

# Defensive: named volumes are mounted at these points, but make sure the parents exist.
mkdir -p /var/www /var/lib/5etools-mgr /var/cache/nginx /var/log/nginx /etc/nginx/snippets

# The manager writes /etc/nginx/snippets/5etools-mgr.conf on install/wire. Until then, ship a
# placeholder so nginx can start (and serve a 404 placeholder) before the site is installed.
if [ ! -s /etc/nginx/snippets/5etools-mgr.conf ]; then
    printf '# placeholder — 5etools-mgr overwrites this on install/wire\n' \
        > /etc/nginx/snippets/5etools-mgr.conf
fi

# Fail fast with a clear message if a mounted/shipped nginx config is invalid.
if ! nginx -t; then
    echo "5etools-mgr: nginx config test failed — fix the config (or your mounts) and restart." >&2
    exit 1
fi

echo "5etools-mgr: nginx starting on :80"
echo "  manage the site with: docker compose exec 5etools 5etools-mgr install"
exec nginx -g 'daemon off;'
