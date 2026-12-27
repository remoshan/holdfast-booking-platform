"""Base classes and field types shared by the request and response schemas."""

import unicodedata
from datetime import datetime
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
    # Unknown fields are rejected, so a typo in a field name is reported instead of ignored.
    model_config = ConfigDict(extra="forbid")


class ResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class PeriodResponse(ResponseSchema):
    start: datetime
    end: datetime


_LINE_BREAKERS = frozenset({"Cc", "Zl", "Zp"})
"""Unicode's control characters, NUL and line breaks among them, and its line and paragraph
separators."""


def _one_line(text: str) -> str:
    if any(unicodedata.category(character) in _LINE_BREAKERS for character in text):
        raise ValueError("Must be one line of text, without control characters.")
    return text


def _email_address(value: object, handler: ValidatorFunctionWrapHandler) -> str:
    try:
        return str(handler(value))
    except ValidationError:
        # The validator's reasons can quote a whole part of the address, and a validation problem
        # repeats no value from the body (ADR-0004).
        raise ValueError("Must be an email address, such as name@example.com.") from None


OneLine = AfterValidator(_one_line)
"""Keeps text that goes into emails and logs, such as a name or an address, to one line, so that
no part of it can pass for a line of Holdfast's own. Postgres refuses NUL besides."""

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100), OneLine
]
# Lower-cased, so the same address typed in different case is always the same account.
Email = Annotated[EmailStr, AfterValidator(str.lower), WrapValidator(_email_address)]
