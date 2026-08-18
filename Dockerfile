# syntax=docker/dockerfile:1
#
# 5etools-mgr Docker image.
#
# Packages everything the project needs — the manager, nginx, git, and Node — into one
# image so it runs on any host with Docker (incl. Windows / Docker Desktop). The container
# runs nginx in the foreground and serves the 5etools site on :80; the manager is driven
# against the live container with:
#
#     docker compose exec 5etools 5etools-mgr install
#     docker compose exec 5etools 5etools-mgr brew          # interactive picker
#
# Repos, state DB, and config live in mounts (see docker-compose.yml) so nothing is
# re-cloned or lost when the container is recreated.
#
# Two stages:
#   1. builder  — runs `build.py` (shiv) to produce dist/5etools-mgr, exactly like
#                 `make build`. The zipapp bundles InquirerPy, so the runtime needs only
#                 python3 (no pip/pypi at runtime). Needs pypi at BUILD time only.
#   2. runtime  — ubuntu:26.04 + nginx + python3 + git + node>=24.

############################
# 0. dashbuilder (build the Vue SPA -> static assets bundled into the zipapp)
############################
FROM node:24-slim AS dashbuilder
WORKDIR /dash
COPY dashboard/ .
RUN npm ci && npm run build -- --outDir /out --emptyOutDir

############################
# 1. builder
############################
FROM ubuntu:26.04 AS builder
ARG DEBIAN_FRONTEND=noninteractive
# PEP 668: this throwaway stage installs shiv into the system environment.
ENV PIP_BREAK_SYSTEM_PACKAGES=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip python3-setuptools python3-wheel ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m pip install --no-cache-dir shiv
# Build the project wheel against the system setuptools (no PEP 517 build isolation), so
# shiv's internal `pip install .` doesn't have to fetch build deps from PyPI mid-build.
ENV PIP_NO_BUILD_ISOLATION=1

WORKDIR /build
COPY . .
# Drop the SPA build into the package so shiv bundles it (pyproject package-data).
COPY --from=dashbuilder /out/ /build/src/_5etools_mgr/web/static/
# Produces /build/dist/5etools-mgr (the self-executing shiv zipapp).
RUN python3 build.py

############################
# 2. runtime
############################
FROM ubuntu:26.04
ARG DEBIAN_FRONTEND=noninteractive

LABEL org.opencontainers.image.title="5e-tools-manager" \
      org.opencontainers.image.description="Self-host manager for a 5etools instance — nginx + manager in one image."

# nginx serves the static site; python3 runs the manager zipapp; git clones the repos;
# node/npm build the 5etools service worker + SEO pages; curl + ca-certificates for git
# over HTTPS and the (fallback) NodeSource bootstrap.
RUN printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d && chmod +x /usr/sbin/policy-rc.d \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      nginx python3 git curl ca-certificates \
 && rm -f /usr/sbin/policy-rc.d \
 && rm -rf /var/lib/apt/lists/*

# Node >= 24 is required by the 5etools build. Pre-install it so the image is self-contained:
# ensure_node() then sees a sufficient version and skips its NodeSource install (which would
# otherwise need network access at runtime).
ARG NODE_MAJOR=24
RUN curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && rm -rf /var/lib/apt/lists/* \
 && node -v && npm -v

# The manager zipapp. Placed under /opt (not /usr/local/bin) so the manager's own
# symlink_cli() can safely create /usr/local/bin/5etools-mgr -> here on install/wire,
# instead of clobbering the artifact with a self-referential symlink.
COPY --from=builder /build/dist/5etools-mgr /opt/5etools-mgr/bin/5etools-mgr
RUN chmod +x /opt/5etools-mgr/bin/5etools-mgr

# nginx: ship an HTTP server block that already includes the manager-written snippet, so
# configure_nginx() only has to (re)write the snippet and reload. Drop Ubuntu's default site.
RUN rm -f /etc/nginx/sites-enabled/default
COPY docker/nginx/5etools.site /etc/nginx/sites-available/5etools
RUN ln -sf /etc/nginx/sites-available/5etools /etc/nginx/sites-enabled/5etools \
 && mkdir -p /etc/nginx/snippets
# Default nginx snippet: generated at build time FROM THE SHIPPED ZIPAPP (zipimport against
# <zipapp>/site-packages, with a bogus config path so load_config yields pure DEFAULTS) — the
# baked file is, by construction, exactly what configure_nginx() writes for the default
# config. The image aliases (/hb-img/, /hb/, /gh/), /sw.js cache-busting, and the dashboard
# blocks therefore all work on FIRST boot and survive container recreates; `install`/`wire`
# only needs to rewrite the snippet when a mounted config overrides the defaults (custom
# serve paths, dashboard port, proxy mode, dashboard disabled).
RUN python3 -c "import sys; sys.path.insert(0, '/opt/5etools-mgr/bin/5etools-mgr/site-packages'); \
    from _5etools_mgr.config import load_config; \
    from _5etools_mgr.system import nginx_snippet; \
    cfg, _ = load_config('/nonexistent'); \
    open('/etc/nginx/snippets/5etools-mgr.conf', 'w').write(nginx_snippet(cfg))"

# systemctl shim: the manager calls `systemctl reload nginx`, but there is no systemd as
# PID 1 in this image. /usr/local/bin precedes /usr/bin on PATH, so this shadows the real
# (useless-without-systemd) binary and maps the call to `nginx -s reload`.
COPY docker/systemctl-shim /usr/local/bin/systemctl
RUN chmod +x /usr/local/bin/systemctl

COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# PATH            — make `5etools-mgr` runnable regardless of the /usr/local/bin symlink.
# FETOOLS_MGR_CONFIG — authoritative config path (bind-mount config.toml here; see compose).
# XDG_DATA_HOME   — lands the default SQLite state.db at /var/lib/5etools-mgr/state.db
#                   (the persisted named volume), so state survives recreate even with no
#                   mounted config.
ENV PATH=/opt/5etools-mgr/bin:$PATH \
    FETOOLS_MGR_CONFIG=/etc/5etools-mgr/config.toml \
    XDG_DATA_HOME=/var/lib

EXPOSE 80
ENTRYPOINT ["/entrypoint.sh"]
