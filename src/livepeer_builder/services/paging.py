"""Reading a paging cursor (ISS-29; ``contracts/paging.py``): one the engine did not write, or wrote for
another list, is ``InvalidCursor``. One naming an item the caller's list does not hold is refused by the
store, in the list's own scope (``store/paging.py``)."""

from uuid import UUID

from livepeer_builder.contracts.paging import ACTORS, JOBS, actor_cursor, decode, job_cursor
from livepeer_builder.errors import InvalidCursor

__all__ = ["actor_cursor", "after_actor", "after_job", "job_cursor"]
_INVALID = "the cursor is not one this list wrote; list again from the first page"


def after_job(cursor: str | None, kind: str = JOBS) -> UUID | None:
    """The job a cursor of the jobs list (or the cost projections) continues after."""
    if cursor is None:
        return None
    try:
        (job_id,) = decode(kind, cursor, 1)
        return UUID(job_id)
    except ValueError:
        raise InvalidCursor(_INVALID) from None


def after_actor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    try:
        tenant_id, actor_id = decode(ACTORS, cursor, 2)
    except ValueError:
        raise InvalidCursor(_INVALID) from None
    return tenant_id, actor_id
