# Builds the image of one service, selected with SERVICE:
#
#   docker build --build-arg SERVICE=bookings .
#
# The image contains only that service and its dependencies. Compose sets each process's command.

FROM ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 AS uv

FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS builder
ARG SERVICE
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
WORKDIR /app

# Dependencies are installed first, so that code changes do not invalidate their layer.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-workspace --package "holdfast-${SERVICE}"

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package "holdfast-${SERVICE}"


FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0
ARG SERVICE
RUN useradd --system --no-create-home holdfast
WORKDIR /app
COPY --from=builder /app/.venv .venv
# Alembic reads the location of the migrations from pyproject.toml.
COPY services/${SERVICE}/pyproject.toml .
COPY services/${SERVICE}/migrations migrations
ENV PATH="/app/.venv/bin:$PATH"
USER holdfast
