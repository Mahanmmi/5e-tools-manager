.PHONY: build check clean help run dash local-docker

BIN := dist/5etools-mgr
PKG := src/_5etools_mgr
# The image ref docker-compose.yml references. `make local-docker` tags a local build with
# this exact name so `docker compose up -d` uses it instead of pulling from GHCR.
IMAGE ?= ghcr.io/mahanmmi/5e-tools-manager:latest

help:
	@echo "make dash         - build the Vue SPA into $(PKG)/web/static"
	@echo "make build        - dash + bundle $(BIN) via shiv"
	@echo "make check        - compileall $(PKG) + source smoke (no build needed)"
	@echo "make run ARGS=..  - build then run $(BIN)"
	@echo "make local-docker - build the Docker image locally (tagged so compose uses it)"
	@echo "make clean        - remove dist/, build caches, dashboard node_modules"

# Build the dashboard SPA into src/_5etools_mgr/web/static so `make build` (shiv) bundles
# it. Skips gracefully when npm is absent — the zipapp still builds; /mgr-dash just 404s.
dash:
	@command -v npm >/dev/null 2>&1 || { echo "npm not found — skipping dashboard build (/mgr-dash will 404 until built)"; exit 0; }
	npm --prefix dashboard install --no-audit --no-fund
	npm --prefix dashboard run build

build: dash
	python3 build.py

# Build the Docker image locally, tagged with the ref docker-compose.yml expects, so a dev
# `docker compose up -d` picks up this local build (no GHCR pull). The whole image — SPA +
# zipapp — is built inside the Dockerfile's stages, so no npm/shiv on the host is required.
# Override the ref with: make local-docker IMAGE=5e-tools-manager:dev
local-docker:
	docker build --network=host -t $(IMAGE) -t 5e-tools-manager:latest .
	@echo "built $(IMAGE) — run 'docker compose up -d' to use it (no pull)"

check:
	python3 -m compileall -q $(PKG)
	PYTHONPATH=src python3 -m _5etools_mgr --help >/dev/null || { echo "source smoke failed"; exit 1; }
	PYTHONPATH=src python3 -m _5etools_mgr serve --help >/dev/null
	@PYTHONPATH=src python3 -c "import importlib.util as u; s=u.find_spec('flask'); print('web import OK') if s else print('(web import skipped — install flask to enable)'); s and __import__('_5etools_mgr.web.app', fromlist=['create_app'])"
	@echo "check OK"

run: build
	./$(BIN) $(ARGS)

clean:
	rm -rf dist build *.egg-info
	find src -type d -name __pycache__ -exec rm -rf {} +
	find src -type f -name '*.pyc' -delete
	rm -rf dashboard/node_modules src/_5etools_mgr/web/static
