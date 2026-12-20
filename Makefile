CMD ?= .venv/bin/gitsmith

.PHONY: check
check:
	uv sync -q
	uv run ruff check .
	uv run -- mypy src/
	uv run -- pytest -q tests
	@tmp=$$(mktemp -d) && \
		git -C $$tmp init -q && \
		git -C $$tmp -c user.name=t -c user.email=t@t commit --allow-empty -m "init" -q && \
		git -C $$tmp tag v0.1.0 && \
		git -C $$tmp remote add origin https://gitlab.com/org/repo.git && \
		GITSMITH_CONFIG_DIR=$$tmp/cfg ./scripts/verify-cli $(CMD) "rollback refs --repo $$tmp" "rollback apply v0.1.0 --repo $$tmp --branch master"; rc=$$?; rm -rf $$tmp; exit $$rc
