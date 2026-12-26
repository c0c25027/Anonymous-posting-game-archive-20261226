.DEFAULT_GOAL := help
.PHONY: help setup sync lint fmt test up down ps logs
help:
	@echo 'make setup | sync | lint | fmt | test | up | down | ps | logs'
setup:
	bash scripts/setup.sh
sync:
	uv sync --locked
lint:
	uv run --locked ruff check backend scripts
fmt:
	uv run --locked ruff format backend/src scripts
test:
	bash scripts/test.sh
up down ps logs:
	bash scripts/app.sh $@
