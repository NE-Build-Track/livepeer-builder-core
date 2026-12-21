"""The handles of a job that outlives its request (D69, ISS-26): the answer to an async submit, the
stored result, and the cancel of a job that is still queued. Work routes, typed against ``WorkApi``.
They are part of the work half's one group: ``mount_work_routes`` adds them with the rest
(``http/work.py``), so they are served wherever the job routes are and are no group of their own in
``http/listeners.py``.

The answers: a submit is 202 with the queued job, ``Location`` and ``Livepeer-Job-Id``, or 200 with
``Idempotent-Replayed: true`` when the reference already named a job. The result is the stored bytes
with their content type; 409 ``job_not_finished`` with ``Retry-After`` while the job has not ended; the
failure ``POST /v1/jobs`` would have answered for a failed or uncertain job; 410 ``result_expired`` for
a result the engine no longer holds, or never held (an immediate job's). A cancel is 200 with the job,
or 409 ``job_not_queued``. The error answers are built in ``http/app.py``.
"""

from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from livepeer_builder.api import WorkApi
from livepeer_builder.contracts import ActorContext, Job, JobRequest
from livepeer_builder.http.auth import actor_dependency
from livepeer_builder.http.paging import public_path
from livepeer_builder.http.query_names import engine_routes
from livepeer_builder.http.replies import JOB_ID_HEADER, replayed

POLL_AFTER_S = "1"  # Retry-After on a job that has not ended: polling is how a caller learns its end


async def submitted(engine: WorkApi, actor: ActorContext, body: JobRequest, request: Request) -> Response:
    """Queue the job and answer at once: 202, or 200 for a repeat that named an existing job. ``Location``
    is the job below the path the submit was sent to, so a mount or a proxy's prefix is kept, as a list's
    ``Link`` keeps it (review of #106)."""
    job = await engine.jobs.submit(actor, body)
    replay = replayed()
    location = f"{public_path(request).rstrip('/')}/{job.id}"
    headers = {"Location": location, JOB_ID_HEADER: str(job.id), **replay}
    return JSONResponse(job.model_dump(mode="json"), status_code=200 if replay else 202, headers=headers)


@engine_routes
def add_job_handle_routes(app: FastAPI, engine: WorkApi) -> None:
    """Add the result route and the cancel route to ``app``."""
    Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]

    @app.get("/v1/jobs/{job_id}/result", status_code=200)
    async def get_result(actor: Actor, job_id: UUID) -> Response:
        result = await engine.jobs.result(actor, job_id)
        # As the job route: the stored content type as a header, since media_type would add a charset (C27).
        # The runner's bytes are a download and never sniffed: HTML or SVG opened in a browser would run on
        # the engine's origin, under the caller's cookie when an authenticator takes one (review of #106).
        headers = {
            "Content-Type": result.content_type,
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        }
        return Response(content=result.content, headers=headers)

    @app.post("/v1/jobs/{job_id}/cancel")
    async def cancel_job(actor: Actor, job_id: UUID) -> Job:
        return await engine.jobs.cancel(actor, job_id)
