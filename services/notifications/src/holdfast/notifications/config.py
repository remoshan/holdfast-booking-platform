"""The notifications service's settings, read from environment variables."""

from email.headerregistry import Address

from pydantic import AmqpDsn, Field, NameEmail, PostgresDsn
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Settings that every process needs, including the migrations."""

    # Keeps rejected values out of the error message, and so out of the log: some are secrets.
    model_config = SettingsConfigDict(frozen=True, hide_input_in_errors=True)

    # Must use the asyncpg driver, e.g. postgresql+asyncpg://user:pass@host/db.
    database_url: PostgresDsn


class WorkerSettings(DatabaseSettings):
    # Must log in as the service's own user, e.g. amqp://notifications:pass@host:5672/. No
    # other service's user may read its queue.
    rabbitmq_url: AmqpDsn
    smtp_host: str = Field(min_length=1)
    smtp_port: int = Field(ge=1, le=65535)
    # The sender of every email, e.g. Holdfast <bookings@example.com>.
    mail_from: NameEmail

    @property
    def sender(self) -> str:
        """MAIL_FROM as a From header, with the display name quoted where needed.

        str(NameEmail) drops those quotes, and an unquoted comma would split the header into
        two addresses. formataddr rejects non-ASCII addresses, and Address(addr_spec=...)
        rejects a non-ASCII local part.
        """
        username, _, domain = self.mail_from.email.rpartition("@")
        return str(Address(self.mail_from.name, username, domain))
