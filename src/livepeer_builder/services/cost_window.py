"""The window a cost summary covers (docs/contracts/payments.md#cost-classification).

``[start, end)``, half-open. ``end`` defaults to the engine clock's now and ``start`` to 30 days before
``end``. An ``end`` in the first 30 days UTC holds has no such start: the subtraction raised
``OverflowError``, a 500 over REST (#158). It is refused as the service's other checks refuse a request,
with ``InvalidRequest`` (400), for the engine and for ``FakeEngine`` alike.

The window is measured from the instant ``end`` names, as the store reads it: in UTC, and an ``end`` with
no offset is UTC. Measured in ``end``'s own offset, ``0001-01-31T00:00+01:00`` passed and its start was a
time before year 1 in UTC, which overflowed where the window is normalized (review of #187).

The default start is that instant less 30 days of time, also counted in UTC, so it is the same instant
whichever zone names ``end``. Counted on ``end``'s own wall clock, a window that crossed a clock change
began an hour early or late: for an embedded caller only, since REST gives ``end`` in UTC.
"""

from datetime import UTC, datetime, timedelta

from livepeer_builder.errors import InvalidRequest
from livepeer_builder.utils import utc

SUMMARY_WINDOW = timedelta(days=30)  # a summary with no start covers this long before its end


def summary_window(now: datetime, start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    """The summary's ``[start, end)``: ``end`` defaults to ``now``; ``start`` to ``SUMMARY_WINDOW`` before
    ``end``. The window is half-open, so a job created at ``now`` itself is not in it yet."""
    end = end or now
    if start is not None:
        _in_utc("start", start)
        _in_utc("end", end)
        return start, end
    # The first time UTC holds. An ``end`` is naive when it names no offset, whatever ``tzinfo`` it carries.
    first = datetime.min.replace(tzinfo=None if end.utcoffset() is None else UTC)
    since_first = end - first  # between two instants: no offset makes this overflow
    if since_first < SUMMARY_WINDOW:
        raise InvalidRequest("end: must be 0001-01-31T00:00:00Z or later when no start is given")
    _in_utc("end", end)  # an ``end`` late in year 9999 behind UTC passes the check above and is year 10000
    # Thirty days of time before the instant, counted in UTC. ``end - SUMMARY_WINDOW`` counts on ``end``'s
    # own wall clock: across a clock change the start is an hour off, and behind UTC it can be before year 1.
    return first + (since_first - SUMMARY_WINDOW), end


def _in_utc(name: str, bound: datetime) -> None:
    """Refuse a bound that UTC cannot name, as REST refuses it while reading the query: it overflowed
    where the window is normalized, a 500 for an embedded caller (review of #106)."""
    try:
        utc(bound)
    except OverflowError:
        raise InvalidRequest(f"{name}: must be a time from year 1 to year 9999 in UTC") from None
