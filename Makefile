# Every recipe line is a single command, so it runs the same under sh and cmd.exe.
#
# Each workspace member is checked from its own folder, with its own settings. --all-packages gives
# it the environment of the whole workspace, which includes the shared development tools.
RUN_IN = uv run --all-packages --directory

.PHONY: install up down migrate seed explain format imports lint typecheck contracts test check audit

install:
	uv sync
	uv run pre-commit install

# Containers of renamed or removed services are orphans, and would keep their ports in use.
up:
	docker compose up --build --detach --remove-orphans

down:
	docker compose down --remove-orphans

migrate:
	docker compose run --build --rm bookings-migrate
	docker compose run --build --rm notifications-migrate
	docker compose run --build --rm payments-migrate

seed:
	$(RUN_IN) services/bookings python scripts/seed.py

explain:
	$(RUN_IN) services/bookings python scripts/explain.py

format:
	uv run ruff check --fix --exit-zero
	uv run ruff format

imports:
	$(RUN_IN) libs/messaging lint-imports
	$(RUN_IN) libs/observability lint-imports
	$(RUN_IN) services/bookings lint-imports
	$(RUN_IN) services/notifications lint-imports
	$(RUN_IN) services/payments lint-imports

lint: imports
	uv run ruff check
	uv run ruff format --check

typecheck:
	$(RUN_IN) libs/messaging mypy
	$(RUN_IN) libs/observability mypy
	$(RUN_IN) services/bookings mypy
	$(RUN_IN) services/notifications mypy
	$(RUN_IN) services/payments mypy
	$(RUN_IN) tests/saga mypy

# Receivers write their contracts to pacts/ and senders verify them. Bookings and payments receive
# from each other, so all contracts are written before any suite runs.
contracts:
	$(RUN_IN) services/bookings pytest tests/contracts/test_payment_outcomes.py
	$(RUN_IN) services/notifications pytest tests/contracts/test_booking_events.py
	$(RUN_IN) services/payments pytest tests/contracts/test_booking_commands.py

test: contracts
	$(RUN_IN) libs/messaging pytest
	$(RUN_IN) libs/observability pytest
	$(RUN_IN) services/bookings pytest
	$(RUN_IN) services/notifications pytest
	$(RUN_IN) services/payments pytest
	$(RUN_IN) tests/saga pytest

check: lint typecheck test

# The lock file is exported as pylock.toml because pip-audit applies the platform markers of a
# requirements file, and would skip Windows-only packages on Linux. pip-audit checks every lock file
# in a folder, so the export has a separate folder.
AUDIT_FOLDER = $(or $(TEMP),/tmp)/holdfast-audit

audit:
	uv export --locked --all-packages --no-emit-workspace --quiet --format pylock.toml --output-file "$(AUDIT_FOLDER)/pylock.toml"
	uv run pip-audit --locked --strict "$(AUDIT_FOLDER)"
