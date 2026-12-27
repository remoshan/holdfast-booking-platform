"""The payments service's settings, read from environment variables."""

from pydantic import AmqpDsn, Field, PostgresDsn
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """What every process needs, migrations included."""

    # A value the settings refuse never reaches the error, and so the log: some are secrets.
    model_config = SettingsConfigDict(frozen=True, hide_input_in_errors=True)

    database_url: PostgresDsn
    """SQLAlchemy URL using the asyncpg driver, e.g. postgresql+asyncpg://user:pass@host/db."""


class WorkerSettings(DatabaseSettings):
    rabbitmq_url: AmqpDsn
    """The broker the worker takes commands from and publishes their outcomes to, logged in to as
    the service's own user, payments: the booking service accepts outcomes only from it."""
    provider_delay_seconds: float = Field(default=0, ge=0)
    """How long the simulated provider takes to answer the first charge, and the first refund, of
    each booking. A repeat is answered at once, so a delay past PROVIDER_TIMEOUT makes each of
    those first calls time out after the provider acted, and its retry find what was done."""
    provider_failure_rate: float = Field(default=0, ge=0, le=1)
    """The share of calls the simulated provider refuses as unavailable, before it does anything."""
