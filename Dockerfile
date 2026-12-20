# Builds the image of one service, named by SERVICE, such as bookings:
#   docker build --build-arg SERVICE=bookings .
# The image installs only that service and its dependencies. Compose sets each process's command.
# Every image it starts from is pinned by digest, which Dependabot keeps up to date.

FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76 AS builder
ARG SERVICE
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
WORKDIR /app

# Dependencies first, so code changes don't invalidate this layer.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-workspace --package "holdfast-${SERVICE}"

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package "holdfast-${SERVICE}"


FROM python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76
ARG SERVICE
RUN useradd --system --no-create-home holdfast
WORKDIR /app
COPY --from=builder /app/.venv .venv
# The service's settings, including where Alembic finds its migrations.
COPY services/${SERVICE}/pyproject.toml .
COPY services/${SERVICE}/migrations migrations
ENV PATH="/app/.venv/bin:$PATH"
USER holdfast
