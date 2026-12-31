"""The payments service's settings, read from environment variables."""

from pydantic import AmqpDsn, Field, PostgresDsn
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Settings that every process needs, including the migrations."""

    # Keeps rejected values out of the error message, and so out of the log: some are secrets.
    model_config = SettingsConfigDict(frozen=True, hide_input_in_errors=True)

    # Must use the asyncpg driver, e.g. postgresql+asyncpg://user:pass@host/db.
    database_url: PostgresDsn


class WorkerSettings(DatabaseSettings):
    # Must log in as the service's own user, e.g. amqp://payments:pass@host:5672/. The booking
    # service rejects payment outcomes from any other user.
    rabbitmq_url: AmqpDsn
    # How long the simulated provider takes to answer the first charge and the first refund of
    # each booking. If this exceeds PROVIDER_TIMEOUT, the call times out after the provider has
    # acted, and the retry gets the answer immediately.
    provider_delay_seconds: float = Field(default=0, ge=0)
    # The share of calls that the simulated provider refuses before doing anything.
    provider_failure_rate: float = Field(default=0, ge=0, le=1)
