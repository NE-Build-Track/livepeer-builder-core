"""What is read of an actor's allocation: its record, and its amounts at the payment provider (#168).

Three reads, split from ``payments.py``, which decides who may read and which allocation is meant:

- ``with_allowance``: ``GET .../actors/{actor_id}/allocation`` answers the allocation's record and, as
  ``allowance``, what the payment provider reports for it now: allotted, spent, available and the
  provider's status. It is the read ``GET /v1/allowance`` makes, through the same ``AllowanceReader``
  member, so the two routes cannot mean different things by an amount. An enterprise's engine reads an
  actor's allowance from this route, and so needs no work route of its clearinghouse. The record is the
  engine's own and never depended on the provider. It still does not: when the provider cannot be read,
  the amounts are unknown (``None``, never zero), the failure is logged with the provider's words, and
  the record is answered.
- ``for_a_builder``: the allowance a builder reads (``GET /v1/allowance``). The provider's own words go
  to the log, and the builder reads the engine's (D58).
- ``known_actors``: the rows of an admin's actor list, each made by ``known`` (D46, D48).
"""

import logging
from collections.abc import Awaitable, Callable, Sequence

from livepeer_builder.contracts import (
    ActorAllocation,
    AllocationRead,
    AllocationStatus,
    Allowance,
    KnownActor,
    SeenActor,
)
from livepeer_builder.contracts.paging import MOST_ACTORS
from livepeer_builder.errors import InvalidCursor, ProviderError, ProviderUnavailable
from livepeer_builder.services.paging import after_actor, page_limit
from livepeer_builder.utils import BODY_LIMIT

_LOG = logging.getLogger(__name__)
_UNREADABLE = "the allowance could not be read"  # what a builder reads when the provider fails (D58)
_NOT_IN_THE_LIST = "the cursor names no actor of this list; list again from the first page"


async def with_allowance(
    actor: ActorAllocation, read_allowance: Callable[[str], Awaitable[Allowance]]
) -> AllocationRead:
    """``actor``'s record with the allowance of the allocation it holds, read with ``read_allowance``."""
    allowance: Allowance | None = None
    try:
        allowance = await read_allowance(actor.allocation_id)
    except (ProviderError, ProviderUnavailable) as error:
        _LOG.warning(
            "allocation read without its allowance",
            extra={
                "event": "payments.allocation_allowance_unread",
                "tenant_id": actor.tenant_id,
                "actor_id": actor.actor_id,
                "allocation_id": actor.allocation_id,
                "provider_status": error.status_code if isinstance(error, ProviderError) else None,
                "detail": str(error)[:BODY_LIMIT],
            },
        )
    return AllocationRead.model_validate(actor.model_dump() | {"allowance": allowance})


async def for_a_builder(
    read_allowance: Callable[[str], Awaitable[Allowance]], allocation_id: str
) -> Allowance:
    """The allowance of ``allocation_id`` as a builder reads it: a provider failure keeps its kind and its
    status, and its words go to the log."""
    try:
        return await read_allowance(allocation_id)
    except (ProviderError, ProviderUnavailable) as error:  # a builder's read: provider words to the log
        status = error.status_code if isinstance(error, ProviderError) else None
        extra = {"provider_status": status, "detail": str(error)[:BODY_LIMIT]}
        _LOG.warning("allowance read failed", extra={"event": "payments.allowance_failed", **extra})
        if status is None:  # httpx's text can name the provider's host (D58)
            raise ProviderUnavailable(f"{_UNREADABLE}: the provider is unavailable") from error
        raise ProviderError(status, _UNREADABLE) from error


def known_actors(
    rows: Sequence[ActorAllocation],
    seen: Sequence[SeenActor],
    *,
    status: AllocationStatus | None = None,
    allotted: bool | None = None,
    cursor: str | None = None,
    limit: int = MOST_ACTORS,
) -> list[KnownActor]:
    """The actor list: one row for each actor that is allotted, was signed in, or both, in the order of
    tenant and actor. ``allotted`` keeps the actors that are, or that are not. ``status`` keeps the
    actors whose allocation has it, so it leaves out the unallotted. ``cursor`` keeps the actors after
    the one it names: the next page (ISS-29). A cursor that names an actor this list does not hold is
    ``InvalidCursor``, as the jobs list refuses one its scope does not hold (``store/paging.py``). A page
    holds at most ``limit`` actors, 1 to ``MOST_ACTORS``: a negative one sliced the last actors off."""
    page_limit(limit, MOST_ACTORS)
    after = after_actor(cursor)
    allocations = {(a.tenant_id, a.actor_id): a for a in rows}
    sightings = {(s.tenant_id, s.actor_id): s for s in seen}
    keys = allocations.keys() | sightings.keys()
    if after is not None and after not in keys:
        raise InvalidCursor(_NOT_IN_THE_LIST)
    listed = [
        known(key, allocations.get(key), sightings.get(key))
        for key in sorted(keys)
        if after is None or key > after
    ]
    return [
        actor
        for actor in listed
        if (allotted is None or actor.allotted == allotted)
        and (status is None or (actor.allocation is not None and actor.allocation.status == status))
    ][:limit]


def known(key: tuple[str, str], allocation: ActorAllocation | None, seen: SeenActor | None) -> KnownActor:
    """One row of the actor list: the allocation an admin allotted, the person an identity provider
    signed in, or both."""
    name = seen.name if seen is not None and seen.name else None
    return KnownActor(
        tenant_id=key[0],
        actor_id=key[1],
        label=(allocation.label if allocation is not None else "") or name or "",
        name=name if seen is not None else None,
        allocation=allocation,
        first_seen_at=seen.first_seen_at if seen is not None else None,
        last_seen_at=seen.last_seen_at if seen is not None else None,
    )
