"""Time primitives shared by locations, bookings and availability."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta

# Bookings and opening hours start and end on multiples of this, in local time.
GRID_MINUTES = 15


def is_on_grid(moment: time | datetime) -> bool:
    return moment.minute % GRID_MINUTES == 0 and moment.second == 0 and moment.microsecond == 0


@dataclass(frozen=True, slots=True, order=True)
class Period:
    """A half-open time range, [start, end), in UTC.

    Python compares and subtracts datetimes that share a ZoneInfo by wall-clock time, which is
    wrong across a daylight-saving change. UTC avoids that.
    """

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.utcoffset() != timedelta(0) or self.end.utcoffset() != timedelta(0):
            raise ValueError("Period bounds must be UTC datetimes.")
        if self.start >= self.end:
            raise ValueError("A period must end after it starts.")

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    def contains(self, other: Period) -> bool:
        return self.start <= other.start and other.end <= self.end
