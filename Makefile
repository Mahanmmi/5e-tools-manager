.PHONY: build check clean help run

BIN := dist/5etools-mgr
PKG := src/_5etools_mgr

help:
	@echo "make build        - bundle $(BIN) from $(PKG) via shiv"
	@echo "make check        - compileall $(PKG) + source smoke (no build needed)"
	@echo "make run ARGS=... - build then run $(BIN)"
	@echo "make clean        - remove dist/ and build caches"

build:
	python3 build.py

check:
	python3 -m compileall -q $(PKG)
	PYTHONPATH=src python3 -m _5etools_mgr --help >/dev/null || { echo "source smoke test failed"; exit 1; }
	@echo "check OK"

run:
	python3 build.py
	./$(BIN) $(ARGS)

clean:
	rm -rf dist build *.egg-info
	find src -type d -name __pycache__ -exec rm -rf {} +
	find src -type f -name '*.pyc' -delete
