"""Costs: sync provider usage, classify each charge, persist per-job projections, reconcile allocations.

Classification (accepted 12 October, docs/contracts/payments.md#cost-classification):
  delivered             the attempt succeeded
  failed_after_payment  payment went out and the attempt failed (refused, rejected tickets, errors),
                        including an attempt the job failed over from (D52)
  uncertain             the attempt that left the job uncertain, or one that never reported back; also an
                        attempt with a payment whose charge cannot be told (its first answer was lost)
  pending               a charge is known to be missing, or one may still come (never zero)
Rows on an allocation whose payment session is no recorded attempt's are ``unattributed``: reconciliation
only. ``billable`` is the delivered fees only: what an enterprise bills its user for. A job's cost is
``pending`` until the job ends, and only an ended job is projected (#33): only cost sync stores projections,
and reads compute live any job no projection covers yet (running, or ended since its projection was stored),
so a paid job never reads as ``none``.

**A charge is found by its ``payment_session_id``,** which the engine stored when it paid (ISS-49, D88). How
many to expect follows from the signings it counted, so a job is not stored ``observed`` with a sum that is
too low (``cost_classes.waits``). A charge that may never have been made is waited for until a read that
began five minutes after the job ended: that decision is stored (``settle_waited``), and a read of a cost
never judges the time.
"""

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from livepeer_builder.contracts import (
    ActorContext,
    CostClass,
    CostSummary,
    FailureCode,
    Fees,
    Job,
    JobCost,
    Money,
    Operation,
    PendingTooLong,
    Reconciliation,
    ResourceRef,
    SetAsideUsage,
    SyncCheckpoint,
    SyncReport,
    UsagePage,
    UsageRow,
    add_fees,
)
from livepeer_builder.contracts.paging import COSTS, MOST_COSTS
from livepeer_builder.errors import CursorMismatch, NotFound, ProviderError, ProviderUnavailable
from livepeer_builder.protocols import (
    AccessPolicy,
    AllowanceReader,
    Clock,
    CostRepo,
    CostSnapshot,
    JobRepo,
    PendingCostReads,
    PendingCostSnapshot,
    PurgedFeesSnapshot,
    UsageSource,
)
from livepeer_builder.services.cost_classes import ENDED as _ENDED
from livepeer_builder.services.cost_classes import classify as classify  # the names stay importable here
from livepeer_builder.services.cost_classes import fees_of as fees_of
from livepeer_builder.services.cost_schedule import CostSchedule
from livepeer_builder.services.cost_window import summary_window
from livepeer_builder.services.failure_codes import STORE_ERROR, from_source, raised_by_source, source_failure
from livepeer_builder.services.ownership import check_owner, sees_every_actor
from livepeer_builder.services.paging import after_job, page_limit
from livepeer_builder.services.reconciliation import PaidAttempts, current_allocation
from livepeer_builder.services.usage_intake import SetAsideRecorder, count_set_aside, sort_page
from livepeer_builder.utils import CursorTrail

_LOG = logging.getLogger(__name__)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FAR_FUTURE = datetime(9999, 1, 1, tzinfo=UTC)

COST_CLASSES: tuple[CostClass, ...] = ("delivered", "failed_after_payment", "uncertain", "pending")


class CostStore(JobRepo, CostRepo, Protocol):
    """What the cost service needs from persistence."""


class CostSyncWorker:
    """Copies Batteries usage rows after a durable cursor. Re-reads the last page when the cursor ends."""

    def __init__(
        self, source: UsageSource, store: CostRepo, filters: Mapping[str, str] | None = None
    ) -> None:
        self._source = source
        self._store = store
        self._aside = SetAsideRecorder(store)
        self._filters = dict(filters or {})

    async def sync_once(self) -> SyncReport:
        checkpoint = await self._store.cost_checkpoint()
        cursor = checkpoint.resume_cursor if checkpoint and checkpoint.filters == self._filters else None
        pages = rows_seen = rows_new = set_aside = 0
        restarted, trail = False, CursorTrail(cursor)
        while True:
            try:
                page = await self._page(cursor, trail)
            except CursorMismatch:
                if restarted:
                    raise
                restarted, cursor, trail = True, None, CursorTrail(None)
                await self._store.apply_usage((), SyncCheckpoint(resume_cursor=None, filters=self._filters))
                continue
            rows, aside = sort_page(page)  # a row the engine cannot read or store never stops the sync
            set_aside += await self._set_aside(aside)  # recorded before the cursor moves past it
            resume = page.next_cursor or cursor  # an empty cursor means "re-read this page next time"
            checkpoint = SyncCheckpoint(resume_cursor=resume, filters=self._filters)
            rows_new += len(await self._store.apply_usage(rows, checkpoint))
            pages += 1
            rows_seen += len(rows) + len(aside)
            if not page.next_cursor:
                return SyncReport(
                    pages=pages, rows_seen=rows_seen, rows_new=rows_new, rows_set_aside=set_aside
                )
            cursor = page.next_cursor

    async def _page(self, cursor: str | None, trail: CursorTrail) -> UsagePage:
        try:
            page = await self._source.page(cursor, limit=1000)
            if page.next_cursor and trail.repeats(page.next_cursor):  # following it would never end
                raise ProviderError(200, "the usage cursor did not advance")
            return page
        except Exception as error:
            from_source(error)  # noted on the error: its health code is the source's, for this run
            raise

    async def _set_aside(self, rows: Sequence[SetAsideUsage]) -> int:
        """Record the rows left out (#114, C13). A row is recorded, counted and logged once, however often
        its page is read again, and its content is in both."""
        recorded = await self._aside.record(rows) if rows else []
        for row in recorded:
            _LOG.warning(
                "a usage row was set aside: no cost includes it",
                extra={
                    "event": "costs.usage_set_aside",
                    "row_id": row.id,
                    "reason": row.reason,
                    "fee_eth": None if row.computed_fee_eth is None else str(row.computed_fee_eth),
                    "fee_usd": None if row.computed_fee_usd is None else str(row.computed_fee_usd),
                    "raw": row.raw,
                },
            )
        return len(recorded)


_PendingCount = tuple[int, float | None]  # ended jobs pending past the threshold, the oldest's age in seconds


class CostService:
    def __init__(
        self,
        store: CostStore,
        policy: AccessPolicy,
        clock: Clock,
        worker: CostSyncWorker | None = None,
        allowances: AllowanceReader | None = None,
        interval_s: float = 3600.0,
        pending_alert_s: float = 3600.0,
    ) -> None:
        self._store = store
        self._policy = policy
        self._clock = clock
        self._worker = worker
        self._allowances = allowances
        self._pending_alert_s = pending_alert_s  # LPB_COST_PENDING_ALERT_S (ISS-28, Q4)
        self._reading = asyncio.Lock()  # one read of usage at a time
        self.read_began: datetime | None = None  # the last one, however it ended
        self.schedule = CostSchedule(self, store, clock, interval_s)
        # ended jobs whose cost stayed pending past it, and how long ago the oldest ended
        self.pending_too_long: _PendingCount | None = None
        self.last_synced_at: datetime | None = None
        self.last_error: FailureCode | None = None
        self.set_aside_rows: int | None = None  # every usage row left out so far, as of the last sync

    async def sync_once(self) -> SyncReport:
        """One sync, for the schedule and for an admin's ``sync_now`` alike, once any other has ended. A
        failure is raised and noted for health either way (#158): the code in ``last_error``, the text in
        the log (#113, C7)."""
        if self._worker is None:
            raise ProviderUnavailable("no usage source is configured")
        async with self._reading:
            return await self._sync_noted(self._worker)

    async def sync_if_none_since(self, decided_at: datetime) -> None:
        """The schedule's read: one that was due at ``decided_at``. If another read began since then (an
        admin's, while this one waited its turn), that one was the read that was due, and the provider is not
        asked a second time. An admin's own request is always made (``sync_once``)."""
        if self._worker is None:
            raise ProviderUnavailable("no usage source is configured")
        async with self._reading:
            if self.read_began is not None and self.read_began >= decided_at:
                return
            await self._sync_noted(self._worker)

    async def _sync_noted(self, worker: CostSyncWorker) -> SyncReport:
        try:
            return await self._sync(worker)
        except Exception as exc:
            code: FailureCode = source_failure(exc) if raised_by_source(exc) else STORE_ERROR
            self.last_error = code
            _LOG.warning(
                "cost sync failed", extra={"event": "costs.sync_failed", "code": code, "error": str(exc)}
            )
            raise

    async def _sync(self, worker: CostSyncWorker) -> SyncReport:
        began = self.read_began = self._clock.now()
        try:
            report = await worker.sync_once()
        except Exception:  # the pages before the failure may have set rows aside: the table has them
            self.set_aside_rows = await count_set_aside(self._store, self.set_aside_rows)
            raise
        self.set_aside_rows = await count_set_aside(self._store, self.set_aside_rows)  # before a later step
        await self._store.settle_waited(began)
        updated = await self.work_out()
        await self.count_pending()
        self.last_synced_at, self.last_error = self._clock.now(), None
        return report.model_copy(update={"jobs_updated": updated})

    async def work_out(self) -> int:
        """Store the cost of every job whose evidence is newer than it, from the charges that are stored.
        Returns how many."""
        jobs = await self._store.jobs_for_projection()
        for job_id in jobs:
            found = await self._store.job_for_projection(job_id)  # with its evidence version
            if found is not None:
                await self._refresh_projection(*found)
        return len(jobs)

    async def count_pending(self) -> None:
        """For health, as of now and from the store alone."""
        self.pending_too_long = await self._pending_too_long()

    async def _pending_too_long(self) -> tuple[int, float | None] | None:
        """For health: how many ended jobs' costs stayed pending past the threshold, and the oldest's age.
        ``None`` with a store that cannot count them, and when this sync could not: usage intake
        has committed, so the sync stands, but an earlier count beside a fresh sync time would
        say nothing is overdue when nobody knows (Cursor, #231). The failure is logged."""
        if not isinstance(self._store, PendingCostReads):
            return None
        now = self._clock.now()
        try:
            count, oldest = await self._store.pending_costs_ended_before(now - self._threshold, limit=1)
        except Exception as exc:
            _LOG.warning(
                "pending costs could not be counted",
                extra={"event": "costs.pending_count_failed", "error_type": type(exc).__name__},
            )
            return None
        return count, ((now - oldest[0][1]).total_seconds() if oldest else None)

    @property
    def _threshold(self) -> timedelta:
        return timedelta(seconds=self._pending_alert_s)

    async def sync_now(self, admin: ActorContext) -> SyncReport:
        """Operator-triggered sync. It waits for one that is running, then reads again."""
        self._policy.check(admin, Operation.ADMIN_COSTS)
        return await self.sync_once()

    async def run(self, stop: asyncio.Event) -> None:
        """Read usage when it is due (``CostSchedule``), until ``stop``."""
        if self._worker is None:
            await stop.wait()
            return
        await self.schedule.run(stop)

    async def refresh_projection(self, job_id: UUID) -> JobCost | None:
        found = await self._store.job_for_projection(job_id)
        if found is None:
            return None
        return await self._refresh_projection(*found)

    async def _refresh_projection(self, job: Job, evidence_version: int) -> JobCost:
        computed = await self._compute(job)
        if job.state not in _ENDED:
            return computed  # it may still pay: never stored, computed on each read instead
        previous = await self._store.get_projection(job.id)
        first = previous.first_observed_at if previous and previous.first_observed_at else None
        if first is None and computed.status == "observed":
            first = self._clock.now()
        projection = computed.model_copy(update={"first_observed_at": first, "updated_at": self._clock.now()})
        return await self._store.save_projection(
            projection, evidence_version=evidence_version
        )  # it labels it

    async def for_job(self, actor: ActorContext, job_id: UUID) -> JobCost:
        self._policy.check(actor, Operation.COSTS_READ)  # before any lookup: 403, then ownership 404 (D44)
        async with self._store.cost_snapshot() as reads:
            found = await reads.job_with_projection(job_id)
            if found is None:
                raise NotFound(f"job {job_id} not found")
            job, projection = found
            owner = _resource(job.tenant_id, job.actor_id)
            check_owner(self._policy, actor, Operation.COSTS_READ, owner, f"job {job_id} not found")
            if projection is not None and _covered(projection, job):
                return projection
            return (await _compute_all([job], reads))[0]  # running, or ended since sync stored it (#33)

    async def recent(self, actor: ActorContext, limit: int = 25, cursor: str | None = None) -> list[JobCost]:
        """The newest costs first; ``cursor`` continues after a page's last job (ISS-29)."""
        target = None if sees_every_actor(actor) else actor.actor_id
        self._policy.check(actor, Operation.COSTS_READ, _resource(actor.tenant_id, target))
        page_limit(limit, MOST_COSTS)
        after = after_job(cursor, COSTS)
        async with self._store.cost_snapshot() as reads:
            found = (
                {} if after is None else {"after": after}
            )  # a supplied store without paging lists as before
            recent = await reads.recent_with_projections(actor.tenant_id, target, limit, **found)
            due = [job for job, cost in recent if not _covered(cost, job)]
            computed = {cost.job_id: cost for cost in await _compute_all(due, reads)}
        return [
            cost if cost is not None and _covered(cost, job) else computed[job.id] for job, cost in recent
        ]

    async def summary(
        self,
        actor: ActorContext,
        start: datetime | None = None,
        end: datetime | None = None,
        actor_id: str | None = None,
    ) -> CostSummary:
        target = actor_id or (None if sees_every_actor(actor) else actor.actor_id)
        self._policy.check(actor, Operation.COSTS_READ, _resource(actor.tenant_id, target))
        start, end = summary_window(self._clock.now(), start, end)
        async with self._store.cost_snapshot() as reads:
            costs = await _rollup(reads, actor.tenant_id, target, start, end)
        return summarize(start, end, costs)

    async def reconcile(
        self, admin: ActorContext, tenant_id: str, actor_id: str | None, allocation_id: str | None = None
    ) -> Reconciliation:
        """provider spent == delivered + failed_after_payment + uncertain + pending + unattributed + purged,
        for one allocation: the actor's current one, or an earlier one named by ``allocation_id`` (#115, C9).
        Only the attempts that allocation paid are counted, and ``purged`` is what retention removed of them.

        The engine side (the classes, the unattributed rows and the purged fees) comes from one snapshot,
        so a sync running alongside can never count a row twice or nowhere. ``spent`` is read from the
        provider afterwards and can be ahead of usage the engine has not synced yet; ``balanced`` is then
        ``False`` until it is.
        """
        self._policy.check(admin, Operation.ADMIN_READ, _resource(tenant_id, actor_id))
        if self._allowances is None:
            raise ProviderUnavailable("no payment provider is configured")
        current = await current_allocation(self._allowances, tenant_id, actor_id)
        totals: dict[CostClass, list[Fees]] = {cls: [] for cls in COST_CLASSES}
        cutoff = self._clock.now() - self._threshold
        count: int | None = None  # unknown unless the snapshot reads it (Cursor, #231)
        overdue: list[tuple[UUID, datetime]] | None = None
        async with self._store.cost_snapshot() as reads:
            paid = await PaidAttempts.read(reads, tenant_id, actor_id)
            allocation_id = paid.reconciled(current, allocation_id)
            costs = await _rollup(reads, tenant_id, actor_id, _EPOCH, _FAR_FUTURE)
            unattributed = fees_of(await reads.unattributed_usage(allocation_id))
            purged = await reads.purged_fees(allocation_id) if isinstance(reads, PurgedFeesSnapshot) else None
            if isinstance(reads, PendingCostSnapshot):  # Q4: the allocation's own, beside its classes
                count, overdue = await reads.pending_costs_for(allocation_id, cutoff, tenant_id, actor_id)
        for _, cost in costs:
            for attempt in paid.by(allocation_id, cost):
                totals[attempt.cost_class].append(attempt.fees)
        by_class = {cls: add_fees(totals[cls]) for cls in COST_CLASSES}
        spent: Money | None = None
        try:
            spent = (await self._allowances.read_allowance(allocation_id)).spent
        except ProviderUnavailable:
            spent = None
        return Reconciliation(
            tenant_id=tenant_id,
            actor_id=actor_id,
            allocation_id=allocation_id,
            other_allocations=paid.others(current, allocation_id),
            provider_spent=spent,
            by_class=by_class,
            unattributed=unattributed,
            purged=purged,
            balanced=_balanced(spent, [*by_class.values(), unattributed, purged or Fees()]),
            pending_too_long=None
            if overdue is None
            else tuple(PendingTooLong(job_id=j, ended_at=at) for j, at in overdue),
            pending_too_long_count=count,
        )

    async def _compute(self, job: Job) -> JobCost:
        return (await _compute_all([job], self._store))[0]


class _UsageReads(Protocol):
    async def usage_for_payment_sessions(self, payment_session_ids: Sequence[str]) -> list[UsageRow]: ...


async def _rollup(
    reads: CostSnapshot, tenant_id: str, actor_id: str | None, start: datetime, end: datetime
) -> list[tuple[str, JobCost]]:
    """One cost per job in the window, with the job's runner app: the stored projections, plus a live
    compute of the jobs none covers."""
    stored, not_projected = await reads.projections_and_unprojected(tenant_id, actor_id, start, end)
    costs = {cost.job_id: cost for _, cost in stored}
    apps = {cost.job_id: app for app, cost in stored} | {job.id: job.app for job in not_projected}
    due = [job for job in not_projected if not _covered(costs.get(job.id), job)]
    costs.update((cost.job_id, cost) for cost in await _compute_all(due, reads))
    return [(apps[job_id], cost) for job_id, cost in costs.items()]


async def _compute_all(jobs: Sequence[Job], reads: _UsageReads) -> list[JobCost]:
    """Classify jobs from their charges, read once for all of them. Never stored."""
    keys = sorted({key for job in jobs for key in _payment_sessions(job)})
    rows = await reads.usage_for_payment_sessions(keys) if keys else []
    return [
        classify(job, [row for row in rows if row.payment_session_id in _payment_sessions(job)])
        for job in jobs
    ]


def _payment_sessions(job: Job) -> set[str]:
    return {
        session.payment_session_id
        for attempt in job.attempts
        for session in attempt.sessions
        if session.payment_session_id
    }


def _covered(cost: JobCost | None, job: Job) -> bool:
    """A stored projection stands for the job only once the job ended and was projected after that."""
    if cost is None or job.state not in _ENDED or cost.updated_at is None:
        return False
    return job.completed_at is None or cost.updated_at >= job.completed_at


def summarize(start: datetime, end: datetime, costs: Iterable[tuple[str, JobCost]]) -> CostSummary:
    """Totals of each job's cost, given with its runner app: by class, and the same fees by app and class
    (D60). Pending jobs are counted beside the totals; their fees so far stay in the ``pending`` class."""
    totals: dict[CostClass, list[Fees]] = {cls: [] for cls in COST_CLASSES}
    per_app: dict[str, dict[CostClass, list[Fees]]] = {}
    with_cost = pending = 0
    for app, cost in costs:
        with_cost += cost.status in ("observed", "corrected")
        pending += cost.status == "pending"
        for attempt in cost.attempts:
            totals[attempt.cost_class].append(attempt.fees)
            per_app.setdefault(app, {}).setdefault(attempt.cost_class, []).append(attempt.fees)
    return CostSummary(
        start=start,
        end=end,
        by_class={cls: add_fees(totals[cls]) for cls in COST_CLASSES},
        jobs_with_cost=with_cost,
        jobs_pending=pending,
        by_app={
            app: {cls: add_fees(classes[cls]) for cls in COST_CLASSES if cls in classes}
            for app, classes in sorted(per_app.items())
        },
    )


def _balanced(spent: Money | None, parts: list[Fees]) -> bool | None:
    if spent is None:
        return None
    total = add_fees(parts)
    if spent.currency == "ETH":
        return total.fee_eth == spent.amount
    return None if total.fee_usd is None else total.fee_usd == spent.amount


def _resource(tenant_id: str, owner: str | None) -> ResourceRef:
    return ResourceRef(kind="costs", tenant_id=tenant_id, owner_actor_id=owner)
