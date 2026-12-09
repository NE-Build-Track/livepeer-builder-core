"""Poll the engine's job list. The events feed replaces this one class when it lands (D76)."""

from commerce_example.ledger import Ledger
from livepeer_builder import ActorContext, EngineApi, Job


class EngineChanges:
    """The fixture's port onto the engine: ``jobs.list_jobs``, deduped by job id, cursor in the ledger."""

    def __init__(
        self,
        engine: EngineApi,
        ledger: Ledger,
    ) -> None:
        self._engine = engine
        self._ledger = ledger

    async def pull(self, actor: ActorContext) -> tuple[Job, ...]:
        listed = await self._engine.jobs.list_jobs(actor, limit=50)
        fresh = [job for job in listed if self._ledger.mark_seen(str(job.id))]
        return tuple(fresh)
