"""Settings for each process, read from environment variables. Each process gets only what it
needs, so the worker never holds the key that signs access tokens."""

from pydantic import AmqpDsn, Field, HttpUrl, PostgresDsn, RedisDsn, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """What every process needs, migrations included."""

    # A value the settings refuse never reaches the error, and so the log: some are secrets.
    model_config = SettingsConfigDict(frozen=True, hide_input_in_errors=True)

    database_url: PostgresDsn
    """SQLAlchemy URL using the asyncpg driver, e.g. postgresql+asyncpg://user:pass@host/db."""


class ApiSettings(DatabaseSettings):
    jwt_secret: SecretStr = Field(min_length=32)
    """Key that signs access tokens: at least 32 random characters, different per environment."""
    redis_url: RedisDsn
    """Where the API counts requests against its rate limits, e.g. redis://host:6379/0."""
    public_url: HttpUrl
    """Where clients reach the API, e.g. https://api.example.com. The links the API emails point
    there: taking their address from a request's Host header would let a client point the link
    in someone else's email at a server of its own."""


class WorkerSettings(DatabaseSettings):
    rabbitmq_url: AmqpDsn
    """The broker the worker publishes the service's events and commands to, and receives the
    payments service's outcomes from, logged in to as the service's own user, e.g.
    amqp://bookings:pass@host:5672/: the other services accept its messages only from it."""
