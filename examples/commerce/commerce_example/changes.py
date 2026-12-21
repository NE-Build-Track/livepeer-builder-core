"""The fixture's port onto the engine: the events feed (ISS-46, docs/contracts/events.md).

It reads, and writes nothing; ``Shop`` applies what it reads to the fixture's own ledger. Until 20 December
2026 this class polled the jobs list in the feed's place (D76 point 4's fallback).
"""

from collections.abc import Callable
from dataclasses import dataclass

from livepeer_builder import (
    ActorContext,
    CursorExpired,
    EngineApi,
    EngineEvent,
    EventPage,
    Job,
    JobCost,
    job_cursor,
)


@dataclass(frozen=True)
class Resync:
    """What the resync of events.md reads: every job of the reader that the fixture keeps, with its cost
    (step 2), and the events after ``floor`` up to ``resume_after`` of the jobs the list no longer has
    (step 3). The reader goes on from ``resume_after``, with ``epoch`` (step 4)."""

    costs: tuple[tuple[Job, JobCost], ...]
    events: tuple[EngineEvent, ...]
    resume_after: int
    epoch: str


class EngineChanges:
    """A tenant's events after its cursor, a page at a time, as the tenant's one reader, and the resync when the
    cursor has expired."""

    def __init__(
        self,
        engine: EngineApi,
        page_size: int = 100,
    ) -> None:
        if not 1 <= page_size <= 500:  # a resync pages the jobs list too, which takes 1 to 500
            raise ValueError("page_size is from 1 to 500")
        self._engine = engine
        self._page_size = page_size

    async def after(self, actor: ActorContext, cursor: int, epoch: str | None) -> EventPage:
        """The next page. ``CursorExpired`` (410) when the feed cannot go on from ``cursor``."""
        return await self._engine.events.after(actor, cursor, self._page_size, epoch)

    async def resync(
        self, actor: ActorContext, expired: CursorExpired, keeps: Callable[[Job], bool]
    ) -> Resync:
        """Steps 2 and 3. Only the costs of the jobs ``keeps`` names are read. A 410 meanwhile means more was
        deleted: the resync starts again, from that 410."""
        while True:
            try:
                return await self._read(actor, expired, keeps)
            except CursorExpired as again:
                expired = again

    async def _read(
        self, actor: ActorContext, expired: CursorExpired, keeps: Callable[[Job], bool]
    ) -> Resync:
        listed = await self._jobs(actor)
        costs = [(job, await self._engine.costs.for_job(actor, job.id)) for job in listed if keeps(job)]
        known = {job.id for job in listed}
        gone: list[EngineEvent] = []
        cursor = expired.floor
        while cursor < expired.resume_after:
            page = await self._engine.events.after(actor, cursor, self._page_size, expired.epoch)
            gone.extend(
                event
                for event in page.events
                if event.sequence <= expired.resume_after and event.job_id not in known
            )
            if not page.events:
                break
            cursor = page.next_cursor
        return Resync(tuple(costs), tuple(gone), expired.resume_after, expired.epoch)

    async def _jobs(self, actor: ActorContext) -> list[Job]:
        """Every page of the jobs list, through the engine cursor."""
        jobs: list[Job] = []
        cursor: str | None = None
        while True:
            page = await self._engine.jobs.list_jobs(actor, limit=self._page_size, cursor=cursor)
            jobs.extend(page)
            if len(page) < self._page_size:
                return jobs
            cursor = job_cursor(page[-1].id)
