# app/core/time.py
"""Times are always timezone-aware and stored in UTC."""

from datetime import UTC, datetime, timedelta, timezone

# Pakistan has no daylight saving time, so a fixed offset is exact and needs no
# time zone database (Windows has none without the tzdata package).
PAKISTAN_TIME = timezone(timedelta(hours=5), "PKT")


def utcnow() -> datetime:
    """The current time in UTC, with its time zone."""
    return datetime.now(UTC)


def in_pakistan(moment: datetime) -> datetime:
    """A stored time as farmers read it. Naive values are taken as UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(PAKISTAN_TIME)
