"""When the engine asks for its jobs' charges (ISS-49, D88; docs/contracts/payments.md#when-usage-is-read).

**Every job has one moment when paying is over:** its funding has stopped and its end is written. Its cost is
looked at 5 seconds later, and again 5 and 30 minutes after the end while it is not final. Beyond that there
is one read an hour (``LPB_COST_SYNC_INTERVAL_S``), whether a cost is open or not: it finds a charge that
came late, and one that is no job's. The engine's start reads too, and so does an admin's ``sync_now``.

**A read is for all jobs.** It brings every new charge, so whatever caused it, it is the follow-up and the
retry of every job that has reached one of its times. There is one at a time, and two that the engine starts
by itself are at least 5 seconds apart: 10,000 jobs that end in a minute cause no more reads than a few do.

**A read that failed counts as one.** An outage uses up a job's retries, and then there is the hourly read. No
count of retries is stored: what is due follows from when jobs ended and when the last read began. So an
engine that was restarted needs to remember nothing: it reads as it starts.

**Nothing is asked when nothing can come.** At a job's time the charges that are stored already are looked at
first. A job that had each of its charges brought by another's read is final without a request, and so is one
that paid nobody.
"""

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from livepeer_builder.protocols import Clock, CostRepo

_LOG = logging.getLogger(__name__)
_EVER = datetime(1970, 1, 1, tzinfo=UTC)
FOLLOW_UP = timedelta(seconds=5)  # provisional until a paid run shows how soon a charge can be read
TIMES = (FOLLOW_UP, timedelta(minutes=5), timedelta(minutes=30))  # after a job's end
APART = timedelta(seconds=5)  # from the start of one read to the next
WATCH = timedelta(seconds=60)  # how often the age of the open costs is looked at, with no read


class Costs(Protocol):
    """What the schedule asks of the cost service."""

    @property
    def read_began(self) -> datetime | None:
        """When the last read of usage began, whoever asked for it and however it ended."""
        ...

    @property
    def pending_too_long(self) -> tuple[int, float | None] | None: ...

    async def sync_if_none_since(self, decided_at: datetime) -> None: ...

    async def work_out(self) -> int:
        """Store the cost of every job whose evidence is newer, from the charges that are stored."""
        ...

    async def count_pending(self) -> None: ...


class CostSchedule:
    def __init__(self, costs: Costs, store: CostRepo, clock: Clock, interval_s: float) -> None:
        self._costs = costs
        self._store = store
        self._clock = clock
        self._interval = timedelta(seconds=interval_s)
        self._wake = asyncio.Event()
        self._next = _EVER  # when ``step`` is to run again
        self._ended_at: datetime | None = None  # the last end of a job this was told of
        self._counted_at = _EVER

    def job_ended(self) -> None:
        """A job's end was just written. No query, and no wait: however many jobs end, the loop is woken only
        when it would sleep past this one's follow-up."""
        self._ended_at = self._clock.now()
        soon = self._ended_at + FOLLOW_UP
        if self._next > soon:
            self._next = soon
            self._wake.set()

    async def run(self, stop: asyncio.Event) -> None:
        stopped = asyncio.ensure_future(stop.wait())
        try:
            while not stop.is_set():
                self._wake.clear()
                began = self._clock.now()
                if began >= self._next:
                    after = await self._step_logged()
                    # A job that ended while the step ran may be in none of its queries, and was not noted
                    # either, because the step was due then. Its follow-up is looked for at its own time.
                    told = self._ended_at
                    self._next = after if told is None or told < began else min(after, told + FOLLOW_UP)
                await self._sleep(stopped)
        finally:
            stopped.cancel()

    async def _sleep(self, stopped: "asyncio.Task[Any]") -> None:
        woken = asyncio.ensure_future(self._wake.wait())
        try:
            left = max((self._next - self._clock.now()).total_seconds(), 0.0)
            await asyncio.wait((stopped, woken), timeout=left, return_when=asyncio.FIRST_COMPLETED)
        finally:
            woken.cancel()

    async def _step_logged(self) -> datetime:
        try:
            return await self.step()
        except Exception as error:  # the store: a read that failed has been noted by ``sync_once``
            _LOG.warning(
                "the open costs could not be looked at",
                extra={"event": "costs.follow_up_failed", "error_type": type(error).__name__},
            )
            return self._clock.now() + APART

    async def step(self) -> datetime:
        """Do what is due now, and say when to look again."""
        now = self._clock.now()  # read once: a clock that moves must not make a due read look early
        if await self._read_is_due(now) and await self._still_due(now):
            with contextlib.suppress(Exception):  # keep going: ``sync_once`` noted the failure
                await self._costs.sync_if_none_since(now)
        open_since = await self._store.first_open_cost(_EVER)
        if open_since is None:
            if (self._costs.pending_too_long or (0, None))[0]:  # another process settled what was overdue
                await self._costs.count_pending()
            return await self._next_read()
        if self._clock.now() >= self._counted_at + WATCH:
            self._counted_at = self._clock.now()
            await self._costs.count_pending()  # an alert must not wait for the hourly read
        return min(await self._next_read(), self._counted_at + WATCH)

    async def _read_is_due(self, now: datetime) -> bool:
        """An engine that has read nothing yet reads at once: it has just started."""
        return self._costs.read_began is None or now >= await self._next_read()

    async def _still_due(self, now: datetime) -> bool:
        """Whether a read is due once the charges stored already have been looked at."""
        began = self._costs.read_began
        if began is None or now >= began + self._interval:
            return True
        await self._costs.work_out()
        return await self._read_is_due(now)

    async def _next_read(self) -> datetime:
        """The first time of an open job that comes after the last read began, or an hour after that read."""
        began = self._costs.read_began
        if began is None:  # no usage source answered yet, or none is there: look again soon, and not at once
            return self._clock.now() + APART
        times = [began + self._interval]
        for after in TIMES:
            ended = await self._store.first_open_cost(began - after)
            if ended is not None:
                times.append(ended + after)
        return max(min(times), began + APART)
