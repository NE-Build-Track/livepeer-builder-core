"""Reading a paging cursor (ISS-29; ``contracts/paging.py``): one the engine did not write, or wrote for
another list, is ``InvalidCursor``. One naming an item the caller's list does not hold is refused by the
store, in the list's own scope (``store/paging.py``)."""

from uuid import UUID

from livepeer_builder.contracts.paging import ACTORS, JOBS, actor_cursor, decode, job_cursor
from livepeer_builder.errors import InvalidCursor, InvalidRequest

__all__ = ["actor_cursor", "after_actor", "after_job", "job_cursor", "page_limit"]
_INVALID = "the cursor is not one this list wrote; list again from the first page"


def after_job(cursor: str | None, kind: str = JOBS) -> UUID | None:
    """The job a cursor of the jobs list (or the cost projections) continues after."""
    if cursor is None:
        return None
    try:
        (job_id,) = decode(kind, cursor, 1)
        after = UUID(job_id)
    except ValueError:
        raise InvalidCursor(_INVALID) from None
    # ``UUID()`` also reads spellings ``job_cursor`` never writes: no hyphens, upper case, braces, a URN. A
    # cursor is passed back as it was given, so one with another spelling is not the engine's (review of
    # #106).
    if str(after) != job_id:
        raise InvalidCursor(_INVALID)
    return after


def page_limit(limit: int, most: int) -> int:
    """``limit`` when it is a whole number from 1 to ``most``, the bound REST puts on it; ``InvalidRequest``
    otherwise. An in-process caller is held to it too: a store read 0 as an empty page, which a caller
    paging until a short page never left, and SQLite reads a negative one as no limit at all. A caller
    with no type checker can pass what is no ``int``: 1.5 is inside the bound, and reached a fake's slice as
    a ``TypeError`` and a store's ``LIMIT`` as its database reads it; ``True`` counts as 1 (review of
    #106)."""
    given: object = limit
    if isinstance(given, bool) or not isinstance(given, int):
        raise InvalidRequest(f"limit is a whole number from 1 to {most}")
    if not 1 <= limit <= most:
        raise InvalidRequest(f"limit is from 1 to {most}")
    return limit


def after_actor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    try:
        tenant_id, actor_id = decode(ACTORS, cursor, 2)
    except ValueError:
        raise InvalidCursor(_INVALID) from None
    return tenant_id, actor_id
