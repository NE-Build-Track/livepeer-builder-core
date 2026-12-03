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
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse

from livepeer_builder.api import ClearinghouseApi, EngineApi, WorkApi
from livepeer_builder.contracts import ActorContext, EngineHealth, Me, ProblemBody
from livepeer_builder.errors import EngineError, NotAuthenticated, SecretReferenceNotKept
from livepeer_builder.http.auth import actor_dependency
from livepeer_builder.http.limits import DEFAULT_MAX_REQUEST_BYTES, install_request_limit
from livepeer_builder.http.listeners import ListenerName, delivers_allocation_keys, mount_listener_routes
from livepeer_builder.http.query_names import engine_routes
from livepeer_builder.http.unprocessable import install_unprocessable_handler
from livepeer_builder.problems import PROBLEM_CONTENT_TYPE, describe

_LOG = logging.getLogger(__name__)
# Every operation's 4XX and 5XX answers are RFC 9457 problems (ISS-29, D72), declared once for all of them.
_PROBLEM = {
    "model": ProblemBody,
    "description": "An RFC 9457 problem (`application/problem+json`): branch on its `code` "
    "(docs/contracts/engine.md#problems).",
}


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

    app = FastAPI(
        title="livepeer-builder",
        version=engine.health().version,
        lifespan=lifespan,
        responses={"4XX": _PROBLEM, "5XX": _PROBLEM},
    )
    _problems_in_the_schema(app)
    _install_error_handlers(app, engine)
    install_request_limit(app, max_request_bytes)  # 413 before a body is held in memory (D59)
    _health_routes(app, engine)
    return app


@engine_routes
def _health_routes(app: FastAPI, engine: WorkApi | ClearinghouseApi) -> None:
    @app.get("/livez", include_in_schema=False)
    async def livez() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/readyz",
        response_model=EngineHealth,
        responses={503: {"model": EngineHealth, "description": "The engine is not ready."}},
    )
    async def readyz(response: Response) -> EngineHealth:
        health = engine.health()
        response.status_code = 200 if health.ready else 503
        return health

    Caller = Annotated[ActorContext, Depends(actor_dependency(engine))]

    @app.get("/v1/me")
    async def me(caller: Caller) -> Me:
        """Who is asking: the actor the credential stands for, its tenant, the kind of credential and what
        it may do (ISS-29). Any authenticated caller, of either half; never the credential itself."""
        return await engine.whoami(caller)


def _install_error_handlers(app: FastAPI, engine: WorkApi | ClearinghouseApi) -> None:
    """Every engine error is answered as its problem (``problems.describe``), the MCP adapter's too."""
    install_unprocessable_handler(app)

    def answer(_: Request, exc: Exception) -> Response:
        problem = describe(exc) if isinstance(exc, EngineError) else None
        if problem is None:  # registered for EngineError only; kept for the type checker
            raise exc
        headers = dict(problem.headers)
        if isinstance(exc, NotAuthenticated) and (challenge := engine.authenticator.challenge()):
            headers["WWW-Authenticate"] = challenge
        if isinstance(exc, SecretReferenceNotKept):
            # Logged here, since no server logs an error that was answered, and its text is what the
            # caller does next.
            _LOG.error(
                "the secret store returned a reference the engine's records cannot keep",
                extra={"event": "payments.secret_reference_not_kept", "error": str(exc)},
            )
        elif problem.code == "internal":  # its words stay in the log: they may name an address
            _LOG.error(
                "an engine error reached a route",
                extra={"event": "http.engine_error", "error_type": type(exc).__name__, "error": str(exc)},
            )
        return JSONResponse(
            problem.body, problem.status, headers=headers or None, media_type=PROBLEM_CONTENT_TYPE
        )

    app.add_exception_handler(EngineError, answer)


def _problems_in_the_schema(app: FastAPI) -> None:
    """The published schema says what the engine sends. FastAPI files a response model under
    ``application/json``; every error answer is a ``ProblemBody`` sent as ``application/problem+json``. A
    declared ``4XX`` also stands for the 422 FastAPI would document, whose field errors are ``errors``."""
    generate = app.openapi
    as_problem = {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemBody"}}}

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = generate()
        for path, operations in schema.get("paths", {}).items():
            for method, operation in operations.items():
                _declare_problems(path, method, operation, as_problem)
        app.openapi_schema = schema
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


# A streamed job can answer with the runner's own status and bytes (return_http_errors).
_RUNNER_BODY = {
    "schema": {
        "type": "string",
        "format": "binary",
        "description": "The runner's body, with the runner's status and content type.",
    }
}


def _declare_problems(path: str, method: str, operation: dict[str, Any], as_problem: dict[str, Any]) -> None:
    """A specific status that already names a body wins. ``/readyz`` answers 503 with ``EngineHealth``.
    A 4xx or 5xx with no body is the problem the handler sends. ``POST /v1/jobs`` also returns the
    runner's body when a stream stops on the runner's status."""
    for status, answer in operation.get("responses", {}).items():
        if not _error_status(status):
            continue
        if status not in ("4XX", "5XX") and answer.get("content"):
            continue
        content = dict(as_problem)
        if path == "/v1/jobs" and method == "post" and status in ("4XX", "5XX"):
            content["*/*"] = dict(_RUNNER_BODY)
        answer["content"] = content


def _error_status(status: str) -> bool:
    """A wildcard error range, or one HTTP error status."""
    return status in ("4XX", "5XX") or (len(status) == 3 and status.isdigit() and status[0] in "45")
