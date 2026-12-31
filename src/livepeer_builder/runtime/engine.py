"""BuilderEngine: wires settings, adapters and services into one object (App Wiring in ARCHITECTURE.md).

Imported mode: ``engine = await BuilderEngine.create(settings)`` then call services with an
``ActorContext`` the application built. Service mode: livepeer_builder.http wraps this same object.
Construction (supply, decorate, assemble) lives in livepeer_builder.runtime.assembly.
"""

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from datetime import timedelta
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import ActorContext, EngineHealth, Me, PurgeReport, Role
from livepeer_builder.protocols import EventRepo
from livepeer_builder.runtime.assembly import Decorate, EngineServices, EngineSupply, build
from livepeer_builder.services.sessions import SessionService
from livepeer_builder.utils import run_shielded

_LOG = logging.getLogger(__name__)


def package_version() -> str:
    try:
        return version("livepeer-builder")
    except PackageNotFoundError:
        return "0.0.0+unknown"


class BuilderEngine:
    def __init__(
        self,
        settings: EngineSettings,
        services: EngineServices,
        resources: contextlib.AsyncExitStack | None = None,
    ) -> None:
        """Hold the assembled services; ``resources`` is what construction opened, closed by ``stop()``.

        Use ``BuilderEngine.create`` rather than calling this directly.
        """
        self.settings = settings
        self.role: Role = settings.role  # which half of the engine this deployment runs (D84, #169)
        self.store = services.store
        self.clock = services.clock
        self.policy = services.policy
        self.authenticator = services.authenticator
        self.discovery = services.discovery
        self.jobs = services.jobs
        self.payments = services.payments
        self.costs = services.costs
        self.keys = services.keys
        self.runner_list = services.runner_list
        self.admission = services.admission
        self.events = services.events
        self.sessions = services.sessions
        self._own_authenticators = services.own_authenticators  # the deployment's, tried before API keys
        self._resources = resources or contextlib.AsyncExitStack()
        self._stopped = False
        self._started = False  # one start() per engine (#113, C27)
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    @classmethod
    async def create(
        cls,
        settings: EngineSettings,
        *,
        supply: EngineSupply | None = None,
        decorate: Decorate | None = None,
    ) -> "BuilderEngine":
        """Build an engine: supplied parts replace defaults, then ``decorate`` wraps the parts.

        See livepeer_builder.runtime.assembly and docs/design-docs/extending-the-engine.md.
        """
        services, resources = await build(settings, supply=supply, decorate=decorate)
        return cls(settings, services, resources)

    async def start(self) -> None:
        """Check the discovery address and the schema, resolve jobs a restart interrupted, take one
        discovery snapshot, then start background loops.

        An engine does not start without ``LPB_DISCOVERY_URL`` (D63), whatever its discovery source is:
        the refusal comes before anything is polled or written (#154).

        An engine in its ``clearinghouse`` role (#169) starts none of the work half's machinery: it
        resolves no interrupted job, and runs no cost sync, no retention purge and no async worker,
        because it holds no job. It still reads discovery, for the runner list it publishes.

        An engine that does not own the database's work (``LPB_OWNS_WORK=false``, a serving replica
        beside one owner; docs/design-docs/2026-12-30-serving-replicas.md) starts the same way, less: it
        resolves no interrupted job (the owner's were its own), runs none of the three job loops, and
        holds no session watchers. It still reads discovery and checks the schema, and it still serves.

        If starting fails (no address, a schema that does not match, a store error, or a cancellation), the
        engine stops: what ``create`` opened is closed before the error reaches the caller, and a new
        engine is needed.
        A second ``start()`` is refused, and the running engine carries on (#113, C27).
        """
        if self._stopped:
            raise RuntimeError("engine is stopped; create a new one")
        if self._started:
            raise RuntimeError(
                "engine is already started; stop() it, then create a new one to start again. "
                "To serve an engine you start yourself, pass create_app(engine, manage_lifecycle=False)"
            )
        self._started = True
        runs_jobs = self.settings.runs_jobs
        # What this process owns: the work half's machinery, and only where it runs jobs (D84) and the
        # deployment says this process owns the database's work
        # (docs/design-docs/2026-12-30-serving-replicas.md).
        # A serving replica (LPB_OWNS_WORK=false) resolves nothing and runs no loop but discovery: the
        # owner's jobs are the owner's to resolve, and two engines resolving one database's are the race
        # T44 names.
        owns_work = runs_jobs and self.settings.owns_work
        try:
            self.settings.require_discovery_url()
            await self._require_current_schema()
            if owns_work:
                await self.jobs.recover_interrupted()
                if isinstance(self.sessions, SessionService):  # what a restart left open (ISS-27)
                    await self.sessions.recover()
                # what the async worker finds waiting (ISS-26): counted here, before any loop runs, so
                # the worker's loop reads the queue only while a job waits
                await self.jobs.worker.count_queue()
            await self.discovery.refresh()
        except BaseException:
            await run_shielded(self.stop())  # __aexit__ and a lifespan's finally never run after this
            raise
        self._stop.clear()
        self._tasks = []
        self._run_loop(self.discovery.run(self._stop), "lpb-discovery")
        if owns_work:
            self._run_loop(self.costs.run(self._stop), "lpb-cost-sync")
            self._run_loop(self._retention_loop(), "lpb-retention")
            # after recover_interrupted, which put back the jobs a restart left claimed (ISS-26)
            self._run_loop(self.jobs.worker.run(self._stop), "lpb-async-jobs")
        _LOG.info(
            "engine started",
            extra={
                "event": "engine.started",
                "role": self.role,
                "owns_work": owns_work,
                "version": package_version(),
                "api_keys": "on" if self.keys is not None else "off",
                "own_authenticators": self._own_authenticators,
                "tenant_desk": "on" if self.payments.tenants is not None else "off",
            },
        )

    def _run_loop(self, loop: Coroutine[Any, Any, None], name: str) -> None:
        """Start a background loop and keep its task until ``stop()`` has cancelled and awaited it. The
        event loop holds a running task only weakly, so the engine holds it."""
        task = asyncio.create_task(loop, name=name)
        self._tasks.append(task)

    async def stop(self) -> None:
        # First, and with no await before it: from here on no async job is claimed, so none is claimed
        # and paid while the streams below are given their time (ISS-26). Running ones carry on.
        self.jobs.worker.close()
        await self.jobs.close_streams()  # before the store closes: open streams drain, then end abandoned
        if isinstance(self.sessions, SessionService):  # open sessions end engine_stopped (ISS-27)
            await self.sessions.drain()
        self._stop.set()
        await self.jobs.worker.drain()  # running async jobs end or are cancelled, and every end is written
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks = []
        await self._resources.aclose()  # reverse order: clients before the store; failures are logged
        self._stopped = True
        _LOG.info("engine stopped", extra={"event": "engine.stopped"})

    async def __aenter__(self) -> "BuilderEngine":
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.stop()

    async def whoami(self, actor: ActorContext) -> Me:  # NOSONAR - async by protocol (ActorApi)
        """Who is asking (ISS-29, ``GET /v1/me``): any authenticated caller, of either half."""
        return Me.of(actor)

    def health(self) -> EngineHealth:
        snapshot = self.discovery.snapshot
        pending = self.costs.pending_too_long  # as of the last cost sync (ISS-28, Q4)
        return EngineHealth(
            role=self.role,
            ready=snapshot.last_attempt_at is not None,
            discovery_fresh=self.discovery.is_fresh(),
            discovery_observed_at=snapshot.observed_at,
            discovery_error=snapshot.last_error,
            cost_sync_at=self.costs.last_synced_at,
            cost_sync_error=self.costs.last_error,
            cost_sync_set_aside=self.costs.set_aside_rows,
            costs_pending_too_long=None if pending is None else pending[0],
            oldest_pending_cost_s=None if pending is None else pending[1],
            payments_without_id=self.jobs.payments_without_id,
            running_jobs=self.admission.running,
            queued_jobs=self.jobs.worker.queued_jobs,
            oldest_queued_s=self.jobs.worker.oldest_queued_s,
            version=package_version(),
        )

    async def purge(self) -> PurgeReport:
        now, settings = self.clock.now(), self.settings
        maintenance = self.store.maintenance
        # Unset, events go when jobs do: deleting jobs must not leave their records in the log (#295 review).
        events_days = settings.retention_events_days or settings.retention_jobs_days
        report = PurgeReport(jobs_deleted=0, usage_rows_deleted=0)
        if maintenance is not None:
            report = await maintenance.purge(now, settings.retention_jobs_days, settings.retention_usage_days)
        if events_days is not None and isinstance(self.store, EventRepo):  # the event log (ISS-46)
            deleted = await self.store.purge_events(now - timedelta(days=events_days))
            report = report.model_copy(update={"events_deleted": deleted})
        return report

    async def schema_revision(self) -> str | None:
        maintenance = self.store.maintenance
        return None if maintenance is None else await maintenance.schema_revision()

    async def _require_current_schema(self) -> None:
        """With ``LPB_AUTO_MIGRATE=false``, the database must be at this package's revision, neither behind
        nor ahead, or the engine would pay and then fail to record (#112, C8). Checked at start only, so a
        replica already running through a rolling deploy is not stopped. Only the packaged migrations are
        checked: a supplied store with housekeeping of its own reports revisions of its own schema, which
        ``lpb migrate`` cannot change, and one with no ``maintenance`` reports none."""
        if self.settings.auto_migrate:
            return
        # here: importing the package loads no Alembic
        from livepeer_builder.store.maintenance import SqlMaintenance

        maintenance = self.store.maintenance
        if not isinstance(maintenance, SqlMaintenance):
            return
        mismatch = await maintenance.schema_mismatch()
        if mismatch is not None:
            raise RuntimeError(f"{mismatch} (checked at start: LPB_AUTO_MIGRATE is false)")

    async def _retention_loop(self) -> None:
        """Purge every ``retention_interval_s``, in every engine that runs jobs. The first purge runs at
        start where it did before ISS-26: with job, usage or event retention on. Otherwise it waits one
        interval first, so an engine with the default settings, where results retention alone is on
        (D69 (6)), adds no write at start beside its caller's own first ones.

        The loop does not ask whether a setting is on. A stored result says itself when it goes
        (``expires_at``, stamped when its job ended), and one stored while results had a time keeps it
        after every retention setting is turned off: the purge deletes it when that time comes. An
        expired result is never served meanwhile (``read_result`` reads its ``expires_at``): only its
        space waits. With no setting on and no such result, a purge deletes nothing."""
        settings = self.settings
        kept_for = (
            settings.retention_jobs_days,
            settings.retention_usage_days,
            settings.retention_events_days,
        )
        at_start = any(days is not None for days in kept_for)
        if not at_start and await self._stopped_within(settings.retention_interval_s):
            return
        while not self._stop.is_set():
            try:
                report = await self.purge()
                _LOG.info("retention purge", extra={"event": "store.purged", **report.model_dump()})
            except Exception:
                _LOG.exception("retention purge failed", extra={"event": "store.purge_failed"})
            if await self._stopped_within(settings.retention_interval_s):
                return

    async def _stopped_within(self, seconds: float) -> bool:
        """Wait up to ``seconds`` for the engine to stop. Whether it did."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            return False
        return True
