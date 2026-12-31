"""Keyset pagination of the list endpoints: query parameters, cursors and the page envelope."""

import base64
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field

from holdfast.bookings.domain.pagination import Page

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


@dataclass(frozen=True, slots=True)
class PageRequest:
    after: UUID | None
    limit: int


class PageResponse[ItemT](BaseModel):
    items: list[ItemT]
    next_cursor: str | None = Field(
        description="Pass as `cursor` to get the next page; null on the last page."
    )


def _page_request(
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(description="`next_cursor` of the previous page.")] = None,
) -> PageRequest:
    return PageRequest(after=None if cursor is None else _decode_cursor(cursor), limit=limit)


PageQuery = Annotated[PageRequest, Depends(_page_request)]


def next_cursor[ItemT](page: Page[ItemT]) -> str | None:
    """Return the cursor of the next page, or None on the last page.

    Clients must treat it as opaque, so that its encoding can change.
    """
    if page.next_after is None:
        return None
    return base64.urlsafe_b64encode(page.next_after.bytes).rstrip(b"=").decode()


def _decode_cursor(cursor: str) -> UUID:
    try:
        return UUID(bytes=base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError as error:
        invalid = {"type": "value_error", "loc": ("query", "cursor"), "msg": "Invalid cursor."}
        raise RequestValidationError([invalid]) from error
