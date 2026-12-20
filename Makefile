# Recipes are single commands so they run the same under sh (CI, Git Bash) and cmd.exe.
# Each member checks its types and tests, and each service and library its import rules, from its
# own folder, with its own settings, in the environment of the whole workspace: from a member's
# folder, uv would otherwise install only that member and leave out the shared development tools.
IN_BOOKINGS = uv run --all-packages --directory services/bookings
IN_NOTIFICATIONS = uv run --all-packages --directory services/notifications
IN_PAYMENTS = uv run --all-packages --directory services/payments
IN_MESSAGING = uv run --all-packages --directory libs/messaging
IN_OBSERVABILITY = uv run --all-packages --directory libs/observability
IN_SAGA = uv run --all-packages --directory tests/saga

.PHONY: install up down migrate seed explain format imports lint typecheck contracts test check audit

install:
	uv sync
	uv run pre-commit install

# Orphans are containers of services that were renamed or removed: left running, they would
# keep their ports and block the services that replaced them.
up:
	docker compose up --build --detach --remove-orphans

down:
	docker compose down --remove-orphans

migrate:
	docker compose run --build --rm bookings-migrate
	docker compose run --build --rm notifications-migrate
	docker compose run --build --rm payments-migrate

seed:
	$(IN_BOOKINGS) python scripts/seed.py

explain:
	$(IN_BOOKINGS) python scripts/explain.py

format:
	uv run ruff format
	uv run ruff check --fix

imports:
	$(IN_MESSAGING) lint-imports
	$(IN_OBSERVABILITY) lint-imports
	$(IN_BOOKINGS) lint-imports
	$(IN_NOTIFICATIONS) lint-imports
	$(IN_PAYMENTS) lint-imports

lint: imports
	uv run ruff check
	uv run ruff format --check

typecheck:
	$(IN_MESSAGING) mypy
	$(IN_OBSERVABILITY) mypy
	$(IN_BOOKINGS) mypy
	$(IN_NOTIFICATIONS) mypy
	$(IN_PAYMENTS) mypy
	$(IN_SAGA) mypy

# Every receiving service writes its contracts to pacts/ before any sender's suite verifies them:
# bookings and payments receive from each other, so no order of the suites alone would do.
contracts:
	$(IN_BOOKINGS) pytest tests/contracts/test_payment_outcomes.py
	$(IN_NOTIFICATIONS) pytest tests/contracts/test_booking_events.py
	$(IN_PAYMENTS) pytest tests/contracts/test_booking_commands.py

test: contracts
	$(IN_MESSAGING) pytest
	$(IN_OBSERVABILITY) pytest
	$(IN_BOOKINGS) pytest
	$(IN_NOTIFICATIONS) pytest
	$(IN_PAYMENTS) pytest
	$(IN_SAGA) pytest

check: lint typecheck test

# pip-audit checks every third-party package in the lock against the vulnerabilities PyPI lists.
# uv exports the lock in the standard pylock format, whose platform markers pip-audit leaves alone,
# so that a Linux build also checks the packages only Windows installs: from a requirements file it
# would skip them. pip-audit reads such lock files only from a folder, every pylock.toml and
# pylock.*.toml in it, so the export goes to a folder of its own.
AUDIT_FOLDER = $(or $(TEMP),/tmp)/holdfast-audit

audit:
	uv export --locked --all-packages --no-emit-workspace --quiet --format pylock.toml --output-file "$(AUDIT_FOLDER)/pylock.toml"
	uv run pip-audit --locked --strict "$(AUDIT_FOLDER)"
