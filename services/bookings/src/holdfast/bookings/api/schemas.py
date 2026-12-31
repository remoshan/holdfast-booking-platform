"""Base classes and field types shared by the request and response schemas."""

import unicodedata
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    StringConstraints,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)


class RequestSchema(BaseModel):
    # Reject unknown fields, so that a typo in a field name is reported instead of ignored.
    model_config = ConfigDict(extra="forbid")


class ResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# Unicode categories Cc (control characters, including NUL and line breaks), Zl (line separators)
# and Zp (paragraph separators).
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})


def _one_line(text: str) -> str:
    if any(unicodedata.category(character) in _FORBIDDEN_CATEGORIES for character in text):
        raise ValueError("Must be one line of text, without control characters.")
    return text


def _email_address(value: object, handler: ValidatorFunctionWrapHandler) -> str:
    try:
        return str(handler(value))
    except ValidationError:
        # email-validator's messages can quote part of the address, but a validation problem must
        # not repeat any value from the body.
        raise ValueError("Must be an email address, such as name@example.com.") from None


# For names and addresses, which appear in emails, where a line break could inject a forged line.
# Postgres also rejects NUL.
OneLine = AfterValidator(_one_line)

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100), OneLine
]
# Lower-cased, so that an address identifies the same account in any capitalisation.
Email = Annotated[EmailStr, AfterValidator(str.lower), WrapValidator(_email_address)]
