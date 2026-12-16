"""The ``FakeEngine``'s event log (ISS-46): an ``EventRepo`` in memory. The engine's own feed service reads
it, so the scope, the pages and the refusals a test meets are the engine's.

It writes what the engine writes: ``job.created``, ``job.finished`` and ``usage.reported`` when a job is
stored, once each. The fake has no cost sync, so a cost event comes from ``FakeEngine.record_cost``.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from livepeer_builder.contracts import EngineEvent, EventType, Job, JobCost
from livepeer_builder.protocols import LoggedEvents

_OPEN = ("queued", "running")


class FakeEventLog:
    def __init__(self) -> None:
        self._events: list[EngineEvent] = []
        self._costs: dict[UUID, tuple[int, JobCost]] = {}  # each job's revision, and its cost as last said
        self._head = 0
        self._floor = 0
        self._epoch = str(uuid4())

    def stored(self, before: Job | None, job: Job) -> None:
        """``job`` was stored over ``before``: write what changed."""
        if before is None:  # the engine stores a job before it runs: it is created open, with no attempt
            opened = {"attempts": (), "failure": None, "result": None, "completed_at": None}
            state = job.state if job.state in _OPEN else "running"
            created = job.model_copy(update={**opened, "state": state})
            self._of_job("job.created", "created", created, job.created_at)
        was_open = before is None or before.state in _OPEN
        if was_open and job.state not in _OPEN and job.completed_at is not None:
            self._of_job("job.finished", "finished", job, job.completed_at)
        if job.usage is not None and (before is None or before.usage is None):
            self._of_job("usage.reported", "usage", job, job.usage.reported_at)

    def cost_stored(self, job: Job, cost: JobCost) -> JobCost:
        """The cost as the engine labels it: a final one is said once, and again when it changes."""
        if cost.status not in ("observed", "corrected"):
            return cost
        revision, said = self._costs.get(job.id, (0, None))
        if said is not None and (said.fees, said.attempts) == (cost.fees, cost.attempts):
            return said
        kept = cost.model_copy(update={"status": "observed" if revision == 0 else "corrected"})
        self._costs[job.id] = (revision + 1, kept)
        kind: EventType = "cost.observed" if revision == 0 else "cost.corrected"
        at = cost.updated_at or datetime.now(UTC)
        self._append(kind, f"cost:{job.id}:r{revision + 1}", job, at, kept.model_dump(mode="json"))
        return kept

    async def events_after(  # NOSONAR - async by protocol (EventRepo); the fake awaits nothing
        self, tenant_id: str, actor_id: str | None, cursor: int, limit: int
    ) -> LoggedEvents:
        scope = [e for e in self._events if e.tenant_id == tenant_id and actor_id in (None, e.actor_id)]
        page = [event for event in scope if event.sequence > cursor][:limit]
        # Copies, as a database gives: a payload is a dict, and a test may change the one it was handed.
        return LoggedEvents(
            events=tuple(event.model_copy(deep=True) for event in page),
            floor=self._floor,
            scoped_head=scope[-1].sequence if scope else 0,
            epoch=self._epoch,
        )

    async def purge_events(self, before: datetime) -> int:  # NOSONAR - async by protocol (EventRepo)
        last = max((event.sequence for event in self._events if event.occurred_at < before), default=None)
        if last is None:
            return 0
        held, self._floor = len(self._events), last
        self._events = [event for event in self._events if event.sequence > last]
        return held - len(self._events)

    async def new_epoch(self) -> str:  # NOSONAR - async by protocol (EventRepo); the fake awaits nothing
        self._epoch = str(uuid4())
        return self._epoch

    def _of_job(self, kind: EventType, change: str, job: Job, at: datetime) -> None:
        self._append(kind, f"job:{job.id}:{change}", job, at, job.model_dump(mode="json"))

    def _append(self, kind: EventType, name: str, job: Job, at: datetime, payload: dict[str, Any]) -> None:
        self._head += 1
        self._events.append(
            EngineEvent(
                sequence=self._head,
                id=name,
                type=kind,
                schema_version=1,
                occurred_at=at,
                tenant_id=job.tenant_id,
                actor_id=job.actor_id,
                job_id=job.id,
                operation_ref=job.operation_ref,
                payload=payload,
            )
        )
