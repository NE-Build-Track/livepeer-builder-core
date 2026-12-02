"""REST adapter (the ``[server]`` extra): the app, and what both halves of the engine share in it.

The routes are two sets (D84): the work half's (``http/work.py``) and the clearinghouse half's, under
``/v1/clearinghouse`` (``http/clearinghouse.py``). Each is one function that adds its routes to an app,
by itself or with the other. ``shared_app`` builds the app both need: the engine's lifecycle, the error
answers, the request limit and the health routes. ``create_app`` adds the routes one listener serves,
of the engine's role (``LPB_ROLE``, #169): every route of the role for a deployment with one listener,
and the public or the private listener's for a deployment with two (``http/listeners.py``, #167).

The sets register their routes on the app itself, as ``create_app`` always did, and not through
``include_router``: every route stays an ``APIRoute`` in ``app.routes``, which the structure tests read
(tests/structure/test_route_params.py).

The generated schema is committed at docs/generated/openapi.json, with the ``clearinghouse`` role's at
docs/generated/openapi-clearinghouse.json, and both are checked for drift in CI.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from livepeer_builder.api import ClearinghouseApi, EngineApi, WorkApi
from livepeer_builder.contracts import EngineHealth
from livepeer_builder.errors import (
    AccessDenied,
    AlreadyAllotted,
    CursorMismatch,
    EngineError,
    InvalidRequest,
    JobFailed,
    JobNotFinished,
    JobNotQueued,
    NoCapacity,
    NotAuthenticated,
    NotFound,
    NotImplementedInMilestone,
    NotProvisioned,
    OperationConflict,
    OperationExists,
    ProviderError,
    ProviderUnavailable,
    ResultExpired,
    SecretReferenceNotKept,
    describe,
)
from livepeer_builder.http.limits import DEFAULT_MAX_REQUEST_BYTES, install_request_limit
from livepeer_builder.http.listeners import ListenerName, delivers_allocation_keys, mount_listener_routes
from livepeer_builder.http.query_names import engine_routes
from livepeer_builder.http.unprocessable import install_unprocessable_handler

_LOG = logging.getLogger(__name__)
# The errors a route answers. Each one's status, body and headers come from ``errors.describe``, which
# the MCP adapter shares (ISS-30), so the two cannot drift. Any other error is a 500.
_ANSWERED: tuple[type[EngineError], ...] = (
    NotAuthenticated,
    JobFailed,
    OperationExists,
    OperationConflict,
    JobNotFinished,
    JobNotQueued,
    ResultExpired,
    AlreadyAllotted,
    CursorMismatch,
    SecretReferenceNotKept,
    NoCapacity,
    NotImplementedInMilestone,
    AccessDenied,
    NotFound,
    InvalidRequest,
    NotProvisioned,
    ProviderUnavailable,
    ProviderError,
)


def create_app(
    engine: EngineApi,
    *,
    manage_lifecycle: bool = True,
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
    listener: ListenerName = "only",
) -> FastAPI:
    """The REST service one listener serves, with the routes of the engine's role (``engine.role``,
    #169): the work routes and the clearinghouse routes for ``both``, and one of the two sets for
    ``work`` and for ``clearinghouse``. Health is served in every role.

    ``listener`` is ``"only"`` for a deployment with one listener, which serves every route of the role
    to every kind of credential. A deployment with a private listener has two apps over one engine,
    ``"public"`` and ``"private"`` (``http/listeners.py``, #167): start the engine once, with
    ``manage_lifecycle`` on one of them at most, since an engine starts once. An engine in its
    ``clearinghouse`` role always has two: ``"only"`` raises ``ValueError`` for it."""
    app = shared_app(engine, manage_lifecycle=manage_lifecycle, max_request_bytes=max_request_bytes)
    # By the role, for every listener: only a clearinghouse hands each allocation's key to the caller.
    mount_listener_routes(
        app, engine, listener, deliver_allocation_keys=delivers_allocation_keys(engine.role)
    )
    return app


def shared_app(
    engine: WorkApi | ClearinghouseApi,
    *,
    manage_lifecycle: bool = True,
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
) -> FastAPI:
    """An app with what both halves share and no set of routes yet: the lifespan that starts and stops the
    engine, the error answers, the request limit and the health routes."""

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if manage_lifecycle:
            # Before the try: a start that fails has already stopped the engine, and one that is refused
            # because the engine is running (#113, C27) must not stop an engine this lifespan did not start.
            await engine.start()
        try:
            yield
        finally:
            if manage_lifecycle:
                await engine.stop()

    app = FastAPI(title="livepeer-builder", version=engine.health().version, lifespan=lifespan)
    _install_error_handlers(app, engine)
    install_request_limit(app, max_request_bytes)  # 413 before a body is held in memory (D59)
    _health_routes(app, engine)
    return app


@engine_routes
def _health_routes(app: FastAPI, engine: WorkApi | ClearinghouseApi) -> None:
    @app.get("/livez", include_in_schema=False)
    async def livez() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", response_model=EngineHealth)
    async def readyz(response: Response) -> EngineHealth:
        health = engine.health()
        response.status_code = 200 if health.ready else 503
        return health


def _install_error_handlers(app: FastAPI, engine: WorkApi | ClearinghouseApi) -> None:
    install_unprocessable_handler(app)

    async def answer(_: Request, exc: Exception) -> Response:
        problem = describe(exc) if isinstance(exc, EngineError) else None
        if problem is None:  # registered for the answered types only; kept for the type checker
            raise exc
        headers = dict(problem.headers)
        if isinstance(exc, NotAuthenticated) and (challenge := engine.authenticator.challenge()):
            headers["WWW-Authenticate"] = challenge
        if isinstance(exc, SecretReferenceNotKept):
            # Logged here, since no server logs an error that was answered: an unhandled error answers
            # the bare text "Internal Server Error", and this one's text is what the caller does next.
            _LOG.error(
                "the secret store returned a reference the engine's records cannot keep",
                extra={"event": "payments.secret_reference_not_kept", "error": str(exc)},
            )
        return JSONResponse(problem.body, status_code=problem.status, headers=headers or None)

    for error_type in _ANSWERED:
        app.add_exception_handler(error_type, answer)
