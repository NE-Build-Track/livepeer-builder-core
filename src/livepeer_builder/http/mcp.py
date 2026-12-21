"""Mount the MCP endpoint (ISS-30) on a listener's app, in the same process and over the same engine.

MCP belongs to the work half of the engine (D73 as amended on 18 November 2026), so this module is typed
against ``WorkApi`` like ``http/work.py``. ``lpb serve`` calls ``mount_mcp`` when ``LPB_MCP=true``, on each
listener's app that serves the work routes (``serves_the_work_half`` in ``http/listeners.py``): every app
of an engine in its ``both`` or its ``work`` role, and none of an engine in its ``clearinghouse`` role.
An embedder's own entrypoint calls it with its settings, or passes
``extend=functools.partial(mount_mcp, settings=settings)`` with ``LPB_MCP`` off; like
``mount_work_routes``, it does not ask the role, so that caller decides where it is served. The settings
have no default: ``WorkApi`` does not carry them, and a default would serve ``/mcp`` with no allowed
origin whatever the engine was started with (#236 review). The ``[mcp]`` extra is imported here, on use,
so the REST service keeps working without it.

The endpoint is one Starlette ``Route``, no ``APIRoute`` and no route of the REST contract: it is not in
the published schema, it reads no query, and the rule that a route of the engine refuses a query name it
does not declare (``http/query_names.py``) is not applied to it, as it is not applied to FastAPI's own
pages (docs/contracts/mcp.md, "Not a REST route"; tests/unit/test_mcp_mounting.py).
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from livepeer_builder.api import WorkApi
from livepeer_builder.config import EngineSettings

MCP_EXTRA_HINT = "the MCP endpoint needs: pip install 'livepeer-builder[mcp]'"


def mount_mcp(
    app: FastAPI,
    engine: WorkApi,
    settings: EngineSettings,
    tools: Callable[[Any], None] | None = None,
) -> None:
    """Serve MCP at ``settings.mcp_path`` on ``app``, to the credentials the app's listener takes, and
    run its session manager inside the app's lifespan. ``tools`` adds the host's own tools on that server,
    after the engine's, and each one sees the actor the gate authenticated. An app that already serves that
    path is refused:
    with ``LPB_MCP=true`` the engine's own app serves it, and a second mount would run a second session
    manager behind a route that is never reached.

    The lifespan is wrapped, not replaced: the engine starts first where this app starts it, and on the
    way out the MCP endpoint ends before the engine stops. Ending it cancels the tool calls still
    running and then the jobs they were waiting for, and waits for each to write its end, so no job is
    left running under an engine that has stopped. That holds for a forced exit of ``serve()`` too,
    which shuts the app's lifespan down itself once its requests have ended (``http/server.py``)."""
    try:
        from livepeer_builder.mcp_server import create_mcp_endpoint
        from livepeer_builder.mcp_server.metadata import metadata_path, protected_resource
    except ImportError as exc:
        raise RuntimeError(MCP_EXTRA_HINT) from exc
    if any(getattr(route, "path", None) == settings.mcp_path for route in app.router.routes):
        raise RuntimeError(f"the app already serves {settings.mcp_path}: MCP is mounted once")
    # The listener says which credentials it takes (http/listeners.py, #167), as it does for a REST
    # route (http/auth.py). An app that is no listener's takes every credential.
    listener = getattr(app.state, "listener", None)
    endpoint = create_mcp_endpoint(
        engine, settings, accepts=None if listener is None else listener.check, tools=tools
    )
    app.router.add_route(settings.mcp_path, endpoint.asgi, include_in_schema=False)  # type: ignore[arg-type]
    document = protected_resource(settings)
    if document is not None:  # RFC 9728, with JWT and LPB_MCP_RESOURCE: no credential, as a discovery page

        async def metadata(_: Request) -> JSONResponse:  # NOSONAR - async: on the loop, not a worker thread
            return JSONResponse(document)

        app.router.add_route(metadata_path(settings), metadata, methods=["GET"], include_in_schema=False)

    parent = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(asgi: Any) -> AsyncIterator[Any]:
        async with parent(asgi) as state, endpoint.run():
            yield state

    app.router.lifespan_context = lifespan
