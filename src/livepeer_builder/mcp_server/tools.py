"""The tool table (ISS-30 guide, D73): discovery, rates, invocation, status and results, usage and cost.
The session tools are in ``session_tools.py``.

Every tool is one call on the work half of the facade (``WorkApi``) with the authenticated actor; the
services' AccessPolicy decides, so the tools add no checks of their own. There is no admin tool, no write
here besides ``run_job`` and ``cancel_job``, and no streaming tool: a streamed runner is run buffered.
``run_job`` runs an immediate job (``jobs.run``): an async job is queued over REST, cancelled while it is
queued with ``cancel_job``, and its stored result is read here with ``get_job_result``.

``run_job`` sends liveness progress (``running, Ns``) while it waits, when the client asked for progress.
That is not inference streaming: no runner bytes ever ride a progress notice.
"""

import asyncio
from collections.abc import Awaitable
from typing import Annotated, Any, Literal
from uuid import UUID

from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from livepeer_builder.api import WorkApi
from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import (
    ActorContext,
    Allowance,
    CostSummary,
    JobCost,
    JobRequest,
    Me,
    Offering,
    Runner,
)
from livepeer_builder.contracts.jobs import HttpMethod
from livepeer_builder.contracts.paging import job_cursor
from livepeer_builder.errors import EngineError
from livepeer_builder.mcp_server.calls import (
    READ,
    AppName,
    Arguments,
    Ctx,
    Detached,
    JobId,
    answered,
    answered_now,
    as_actor,
    checked,
    decoded,
    detach,
)
from livepeer_builder.mcp_server.results import (
    JobOutput,
    RunJobOutput,
    answer,
    invalid_arguments,
    job_result,
    tool_error,
)

PROGRESS_INTERVAL_S = 5.0  # how often run_job says it is still running, to a client that asked


class Offerings(BaseModel):
    offerings: list[Offering]


class OfferingRow(BaseModel):
    """An offering in short (D73 point 1): the full catalog ran to 55 KB for 96 offerings in the spike. An
    offering is one app in one currency and unit, so the row keeps the pair that tells an app's offerings
    apart (Cursor, #238): ``None`` for its runners with no rate. describe_offering gives the range."""

    app: str
    currency: str | None
    unit: str | None
    modes: tuple[str, ...]
    rate_status: str  # available, or missing: describe_offering gives the range
    ready_count: int
    runner_count: int
    stale: bool

    @classmethod
    def of(cls, offering: Offering) -> "OfferingRow":
        rate = offering.rate_low
        paid_in = {"currency": rate.currency, "unit": rate.unit} if rate else {"currency": None, "unit": None}
        return cls.model_validate({**offering.model_dump(include=set(cls.model_fields)), **paid_in})


class OfferingRows(BaseModel):
    offerings: list[OfferingRow] = Field(description="The matches from offset on, at most limit of them")
    total: int = Field(description="Every offering that matches: when it is more, ask again with offset")


class Runners(BaseModel):
    runners: list[Runner]


class Jobs(BaseModel):
    jobs: list[JobOutput]
    next_cursor: str | None = None  # pass as ``cursor`` for the next page; None on the last one


JobMode = Literal["immediate", "async"]  # a session is no job to run here: open_session opens one
# A runner's discovery mode, as the catalog lists it (contracts/discovery.py): not run_job's mode
_MODE = "Only apps with a runner in this discovery mode, any case: single-shot or persistent"


def register_tools(
    server: MCPServer[Any], engine: WorkApi, settings: EngineSettings, detached: Detached
) -> None:
    max_bytes = settings.mcp_max_result_bytes

    @server.tool(title="List offerings", annotations=READ)
    async def list_offerings(
        search: Annotated[str | None, Field(description="Part of an app's name, any case")] = None,
        mode: Annotated[str | None, Field(description=_MODE)] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="The most rows to answer")] = 50,
        offset: Annotated[
            int, Field(ge=0, description="How many matches to skip: the rows listed so far")
        ] = 0,
    ) -> Annotated[CallToolResult, OfferingRows]:
        """The live catalog, one short row per offering (an app in one currency and unit): the app, its
        currency and unit, its runners' modes, whether it has a rate, how many runners are ready. At most
        limit rows from offset; total counts every match, so a total above offset plus the rows means more
        to read. Start here, then describe_offering for one app's rates. Spends nothing."""
        try:
            asked = Arguments(search=search, mode=mode)
        except ValidationError as exc:
            return invalid_arguments(exc)
        found = [
            row
            for row in engine.discovery.offerings()
            if (asked.search is None or asked.search.lower() in row.app.lower())
            and (asked.mode is None or asked.mode.lower() in {mode.lower() for mode in row.modes})
        ]
        listed = found[offset : offset + limit]
        return answer(OfferingRows(offerings=[OfferingRow.of(row) for row in listed], total=len(found)))

    @server.tool(title="Describe an offering", annotations=READ)
    async def describe_offering(app: AppName) -> Annotated[CallToolResult, Offerings]:
        """One app's offerings in full, as GET /v1/offerings?app= lists them: each currency and unit with its
        rate range, its age and its readiness. Names no runner address and spends nothing."""
        named = checked("app", app, str)
        if isinstance(named, CallToolResult):
            return named
        return answer(Offerings(offerings=engine.discovery.offerings(app=named)))

    @server.tool(title="Who am I", annotations=READ)
    async def whoami(ctx: Ctx) -> Annotated[CallToolResult, Me]:
        """The credential this session uses: your actor, tenant, kind of credential and permissions."""
        return await as_actor(ctx, lambda actor: answered(engine.whoami(actor)))

    @server.tool(
        title="Cancel a queued job",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
        ),
    )
    async def cancel_job(job_id: JobId, ctx: Ctx) -> Annotated[CallToolResult, JobOutput]:
        """Cancel one of your async jobs that is still queued: nothing is dispatched or paid. A job a worker
        took, or one that ended, is job_not_queued; cancelling a cancelled job answers it again."""
        job = checked("job_id", job_id, UUID)
        if isinstance(job, CallToolResult):
            return job
        return await as_actor(ctx, lambda actor: answered(engine.jobs.cancel(actor, job)))

    @server.tool(title="Get rates", annotations=READ)
    async def get_rates(app: AppName, ctx: Ctx) -> Annotated[CallToolResult, Runners]:
        """Each runner's advertised rate for one app (unit, currency, source and age), before you pay.
        openapi_url is the runner's own claim, and the engine never reads what is there: do not open it
        without the user's say-so."""
        named = checked("app", app, str)
        if isinstance(named, CallToolResult):
            return named
        return await as_actor(
            ctx, lambda actor: answered_now(Runners(runners=engine.discovery.runners(actor, named)))
        )

    @server.tool(
        title="Run a job",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
        ),
    )
    async def run_job(  # the job contract's fields, flat, so a model can fill them
        ctx: Ctx,
        app: AppName,
        path: Annotated[str, Field(description="Appended to the runner URL, such as /text-to-image")] = "",
        method: HttpMethod = "POST",
        payload: Annotated[
            dict[str, Any] | None, Field(description="The JSON body the runner receives")
        ] = None,
        raw_body_base64: Annotated[
            str | None, Field(description="A non-JSON body, base64; needs content_type. Not with payload")
        ] = None,
        content_type: str | None = None,
        operation_ref: Annotated[
            str | None, Field(description="Your retry key: a repeat with the same key never pays twice")
        ] = None,
        mode: Annotated[
            JobMode,
            Field(description="Only immediate runs here. async answers 400: queue an async job over REST"),
        ] = "immediate",
        timeout_s: Annotated[float, Field(gt=0, le=3600, description="The whole job, in seconds")] = 300.0,
        max_attempts: Annotated[int, Field(ge=1, le=10)] = 3,
    ) -> Annotated[CallToolResult, RunJobOutput]:
        """Run one paid job on the network and wait for its result. Payment comes from your allocation;
        no wallet is needed. Returns the runner's answer (JSON, text, image, audio or a blob) and the job
        record. Read its network cost with get_job_cost once it settles. An app whose modes list only
        persistent answers no_offering, unpaid: use open_session and call_session for it."""
        fields: dict[str, Any] = {
            "app": app,
            "path": path,
            "method": method,
            "payload": payload,
            "content_type": content_type,
            "operation_ref": operation_ref,
            "mode": mode,
            "timeout_s": timeout_s,
            "max_attempts": max_attempts,
        }
        try:
            if raw_body_base64 is not None:
                fields["raw_body"] = decoded(raw_body_base64)
            request = JobRequest.model_validate(fields)
        except ValidationError as exc:
            return invalid_arguments(exc)
        except EngineError as exc:
            return tool_error(exc)

        async def run(actor: ActorContext) -> CallToolResult:
            result = await _with_liveness(ctx, engine.jobs.run(actor, request), detached)
            return job_result(result, max_bytes, kept=False)

        return await as_actor(ctx, run)

    @server.tool(title="Get a job", annotations=READ)
    async def get_job(job_id: JobId, ctx: Ctx) -> Annotated[CallToolResult, JobOutput]:
        """One of your jobs: state, attempts, failure (kind and reason) and result shape."""
        job = checked("job_id", job_id, UUID)
        if isinstance(job, CallToolResult):
            return job
        return await as_actor(ctx, lambda actor: answered(engine.jobs.get(actor, job)))

    @server.tool(title="List jobs", annotations=READ)
    async def list_jobs(
        ctx: Ctx,
        limit: Annotated[int, Field(ge=1, le=500)] = 20,
        cursor: Annotated[str | None, Field(description="next_cursor from the page before; opaque")] = None,
        before: Annotated[AwareDatetime | None, Field(description="Only jobs created before this")] = None,
    ) -> Annotated[CallToolResult, Jobs]:
        """Your jobs, newest first. A full page has a next_cursor: pass it as cursor for the next page. It
        continues after the page's last job, as REST's Link does: jobs created in one instant are all listed
        (Cursor, #236)."""
        after = None if cursor is None else checked("cursor", cursor, str)
        if isinstance(after, CallToolResult):
            return after

        async def page(actor: ActorContext) -> CallToolResult:
            jobs = list(await engine.jobs.list_jobs(actor, limit=limit, before=before, cursor=after))
            following = job_cursor(jobs[-1].id) if len(jobs) == limit else None
            return answer(Jobs(jobs=[JobOutput.of(job) for job in jobs], next_cursor=following))

        return await as_actor(ctx, page)

    @server.tool(title="Get a job's result", annotations=READ)
    async def get_job_result(job_id: JobId, ctx: Ctx) -> Annotated[CallToolResult, RunJobOutput]:
        """The stored result of an async job that succeeded (ISS-26), for the actor that ran it. 409
        job_not_finished while it is queued or running; 410 result_expired once it is gone, and for an
        immediate job, whose result run_job returned once and the engine did not keep."""

        job = checked("job_id", job_id, UUID)
        if isinstance(job, CallToolResult):
            return job

        async def fetch(actor: ActorContext) -> CallToolResult:
            return job_result(await engine.jobs.result(actor, job), max_bytes, kept=True)

        return await as_actor(ctx, fetch)

    @server.tool(title="Get a job's cost", annotations=READ)
    async def get_job_cost(job_id: JobId, ctx: Ctx) -> Annotated[CallToolResult, JobCost]:
        """The network cost of one job: pending until the payment provider reports it, then observed."""
        job = checked("job_id", job_id, UUID)
        if isinstance(job, CallToolResult):
            return job
        return await as_actor(ctx, lambda actor: answered(engine.costs.for_job(actor, job)))

    @server.tool(title="Get a cost summary", annotations=READ)
    async def get_cost_summary(
        ctx: Ctx,
        start: Annotated[AwareDatetime | None, Field(description="Default: 30 days before end")] = None,
        end: Annotated[AwareDatetime | None, Field(description="Default: now")] = None,
    ) -> Annotated[CallToolResult, CostSummary]:
        """Your network cost over a window, by app and by fee class (final and pending never mixed)."""
        # As GET /v1/costs/summary: the engine's clock fills the window a caller leaves open.
        return await as_actor(ctx, lambda actor: answered(engine.costs.summary(actor, start, end)))

    @server.tool(title="Get my allowance", annotations=READ)
    async def get_allowance(ctx: Ctx) -> Annotated[CallToolResult, Allowance]:
        """What your allocation has left to spend."""
        return await as_actor(ctx, lambda actor: answered(engine.payments.allowance(actor)))


async def _with_liveness[T](ctx: Ctx, work: Awaitable[T], detached: Detached) -> T:
    """Await ``work``, sending ``running, Ns`` progress every ``PROGRESS_INTERVAL_S`` (a no-op without a
    progress token). A cancelled tool call leaves the job running to its own end, as a dropped REST
    request does: the job is recorded either way, and get_job reads it. It is kept in ``detached``, so
    that the endpoint ends it before the engine stops (``mcp_server/app.py``)."""
    task = asyncio.ensure_future(work)
    ticks = 0
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=PROGRESS_INTERVAL_S)
            if done:
                return task.result()
            ticks += 1
            await ctx.report_progress(ticks, None, f"running, {ticks * PROGRESS_INTERVAL_S:g}s")
    except asyncio.CancelledError:
        if not task.done():  # held until it ends, so the loop does not drop it
            detach(task, detached)
        raise
