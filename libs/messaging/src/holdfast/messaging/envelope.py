"""The envelope that every message travels in: an id, a type, a time and the data.

It is the only schema that the services share. Each service has its own definition of the data
that it sends or receives, and contract tests check that both sides match.
"""

import math
import re
from typing import Annotated, Any
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict

# The length of the jobs.kind and outbox.type columns.
TYPE_MAX_LENGTH = 32

# Pydantic can parse data that is nested more than about 100 levels deep, but not serialise it.
# This limit ensures that every valid envelope can be serialised.
DATA_MAX_DEPTH = 32

_TYPE_PATTERN = re.compile(r"[a-z]+\.[a-z][a-z0-9_]*")


def validate_message_type(message_type: str) -> str:
    """Return the type if it is valid, and raise ValueError otherwise.

    A type names the sending service and the message, such as bookings.booking_confirmed. It is
    also the routing key and the kind of the receiving job. Its dot keeps it distinct from a
    service's own job kinds, which have none.
    """
    if len(message_type) > TYPE_MAX_LENGTH or not _TYPE_PATTERN.fullmatch(message_type):
        raise ValueError(
            f"{message_type!r} is not a message type: a service name, a dot and a snake_case"
            f" name, at most {TYPE_MAX_LENGTH} characters."
        )
    return message_type


def sender_of(message_type: str) -> str:
    """Return the service that sends messages of this type: the part before the dot."""
    return message_type.partition(".")[0]


def _check_storable(value: object, depth: int = 0) -> None:
    """Raise ValueError if jsonb cannot store the value or the envelope cannot serialise it.

    The consumer retries a failed store until it succeeds, so a message that can never be
    stored would block it permanently.
    """
    if depth > DATA_MAX_DEPTH:
        raise ValueError(f"Data may nest at most {DATA_MAX_DEPTH} levels deep.")
    match value:
        case str():
            if "\x00" in value:
                raise ValueError("Postgres cannot store the character U+0000.")
            value.encode()  # Raises a ValueError for a lone surrogate.
        case float() if not math.isfinite(value):
            raise ValueError("Postgres cannot store NaN or an infinite number in jsonb.")
        case dict():
            for key, item in value.items():
                _check_storable(key, depth + 1)
                _check_storable(item, depth + 1)
        case list():
            for item in value:
                _check_storable(item, depth + 1)


def _storable(data: dict[str, Any]) -> dict[str, Any]:
    _check_storable(data)
    return data


class Envelope(BaseModel):
    """The JSON body of every published message, and the payload of the job that receives it.

    Unknown attributes are ignored, so a newer sender does not break an older receiver.
    """

    model_config = ConfigDict(frozen=True)

    # Assigned when the message is written to the outbox, so every copy has the same id.
    id: UUID
    type: Annotated[str, AfterValidator(validate_message_type)]
    # When the sending transaction began. A time that matters to the receiver, such as the time
    # of a charge, belongs in the data.
    time: AwareDatetime
    data: Annotated[dict[str, Any], AfterValidator(_storable)]
