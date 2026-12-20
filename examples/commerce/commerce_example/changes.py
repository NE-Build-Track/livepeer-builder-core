"""Poll the engine's job list. The events feed replaces this one class when it lands (D76)."""

from livepeer_builder import ActorContext, EngineApi, Job, job_cursor


class EngineChanges:
    """The fixture's port onto the engine: every job ``jobs.list_jobs`` holds, page by page."""

    def __init__(
        self,
        engine: EngineApi,
        page_size: int = 50,
    ) -> None:
        if page_size < 1:  # an empty page would never be short, and the next cursor names no job
            raise ValueError("page_size must be at least 1")
        self._engine = engine
        self._page_size = page_size

    async def pull(self, actor: ActorContext) -> tuple[Job, ...]:
        # shortcut: reads the whole list on every poll; the events feed (ISS-46) sends only what changed.
        jobs: list[Job] = []
        cursor: str | None = None
        while True:
            page = await self._engine.jobs.list_jobs(actor, limit=self._page_size, cursor=cursor)
            jobs.extend(page)
            if len(page) < self._page_size:
                return tuple(jobs)
            cursor = job_cursor(page[-1].id)
