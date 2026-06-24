.PHONY: build check clean help

BIN := dist/5etools-mgr

help:
	@echo "make build   - generate $(BIN) from src/5etools_mgr.py"
	@echo "make check   - verify $(BIN) is up to date + syntax-check source"
	@echo "make clean    - remove dist/ and caches"

build:
	python3 build.py

check:
	python3 -m py_compile src/5etools_mgr.py
	python3 build.py --check

clean:
	rm -rf dist __pycache__ src/__pycache__
