"""A page of results from a list query."""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Page[T]:
    items: Sequence[T]
    # The key after which the next page continues, or None on the last page.
    next_after: UUID | None
