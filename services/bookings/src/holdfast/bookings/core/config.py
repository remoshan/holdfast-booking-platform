"""Settings read from environment variables.

Each process loads only the settings it needs, so the worker never holds the key that signs access
tokens.
"""

from pydantic import AmqpDsn, Field, HttpUrl, PostgresDsn, RedisDsn, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Settings that every process needs, including the migrations."""

    # Keeps rejected values out of the error message, and so out of the log: some are secrets.
    model_config = SettingsConfigDict(frozen=True, hide_input_in_errors=True)

    # Must use the asyncpg driver, e.g. postgresql+asyncpg://user:pass@host/db.
    database_url: PostgresDsn


class ApiSettings(DatabaseSettings):
    # Signs access tokens, and is the source of the key that hashes rate-limit keys. Use at least 32
    # random characters, and a different value in every environment.
    jwt_secret: SecretStr = Field(min_length=32)
    # Holds the rate-limit counters, e.g. redis://host:6379/0.
    redis_url: RedisDsn
    # Base URL of the links in emails, e.g. https://api.example.com. Taking it from the request's
    # Host header instead would let a client send other users links to its own server.
    public_url: HttpUrl


class WorkerSettings(DatabaseSettings):
    # Must log in as the service's own user, e.g. amqp://bookings:pass@host:5672/. The other
    # services reject its messages from any other user.
    rabbitmq_url: AmqpDsn
