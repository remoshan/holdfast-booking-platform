"""The notifications service's tables, all from the messaging library.

The service stores no data itself, because each event contains everything its email needs.
"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

from holdfast.messaging.records import (
    NAMING_CONVENTION,
    JobRecord,
    ReceivedMessageRecord,
    add_tables_to,
)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# Registers the messaging library's tables, so that the migrations, the schema test and the
# tests' clean-up cover the whole database.
add_tables_to(Base.metadata, JobRecord, ReceivedMessageRecord)
