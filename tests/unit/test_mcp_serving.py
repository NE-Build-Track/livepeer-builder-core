"""ISS-30 spike on M4: ``serve()`` with ``LPB_MCP=true``, and a ``run_job`` in flight when it is forced
to exit (the rule of tests/unit/test_forced_exit_requests.py, for the MCP endpoint).

``mount_mcp`` wraps the app's lifespan to run the SDK's session manager. The SDK runs a tool call in the
manager's task group, not in the request's task, so ending the request does not end the tool call, and a
cancelled ``run_job`` leaves its job running. A forced exit cancels the requests, shuts the lifespan down
and stops the engine: the endpoint must end those jobs on its way out, or the engine stops under a job
that stays ``running`` in a database it has closed. A paid job cut off that way ends ``uncertain``, with
its paid attempt kept, as it does over REST.

Each test serves on loopback ports the system picked, over a database in a file, with the repo's fakes:
the runner takes the payment and never answers, and nothing outside the process is called.
"""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from livepeer_builder import EngineApi, EngineSupply, generate_secret_key
from livepeer_builder.http.server import serve
from livepeer_builder.testing import FakeAllocationManager, FakeUsageSource, runner
from livepeer_builder.testing import serve as serve_discovery
from tests.conftest import allot
from tests.unit.test_forced_exit_requests import ADMIN, ALICE, UNCERTAIN, PaysThenWaits, request_tasks, stored
from tests.unit.test_listener_serving import (  # noqa: F401 - the two fixtures are used by name
    both_listen,
    free_port,
    lifespan_tasks,
    listening,
    signals,
    the_root_logger_as_it_was,
)
from tests.unit.test_service_mode_example import settings

LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
STREAMS = {"Accept": "application/json, text/event-stream"}


async def run_job(port: int, token: str) -> Any:
    """One paid ``run_job`` over MCP, with the SDK's own client, as a host calls it."""
    headers = {"Authorization": f"Bearer {token}"}
    url = f"http://127.0.0.1:{port}/mcp"
    async with (
        httpx2.AsyncClient(headers=headers, timeout=30) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        return await client.call_tool("run_job", {"app": "example/echo", "payload": {"n": 1}})


@pytest.mark.parametrize("listeners", [1, 2], ids=["one listener", "two listeners"])
async def test_a_cancelled_serve_ends_the_mcp_job_in_flight_before_it_stops_the_engine(
    tmp_path: Path,
    signals: dict[int, object],  # noqa: F811 - the fixture
    listeners: int,
) -> None:
    ports = [free_port() for _ in range(listeners)]
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}"
    transport = PaysThenWaits()
    engines: list[EngineApi] = []
    provider = FakeAllocationManager()
    provider.add_grant("default")
    install, discovery = serve_discovery((runner(),))
    private = {"http_private_port": ports[1]} if listeners == 2 else {}
    serving = asyncio.create_task(
        serve(
            settings(
                database_url=database_url,
                http_port=ports[0],
                secret_key=generate_secret_key(),
                mcp=True,
                **private,
            ),
            supply=EngineSupply(
                transport=transport,
                allocation_manager=provider,
                grants_manager=provider,
                usage_source=FakeUsageSource(),
            ),
            decorate=install,
            extend=lambda _, engine: engines.append(engine),
        )
    )
    asking: asyncio.Task[Any] | None = None
    try:
        await both_listen(serving, *ports)
        engine: Any = engines[0]
        await allot(engine, ALICE)
        key = await engine.keys.issue(ADMIN, kind="actor", actor_id="alice", operation_ref="key:alice")
        admin = await engine.keys.issue(
            ADMIN, kind="clearinghouse_admin", actor_id="operator", operation_ref="key:operator"
        )
        # the endpoint is served on every listener of the engine, to the credentials each one takes
        for port, token, status in [(ports[0], key.token, 200), *[(p, key.token, 403) for p in ports[1:]]]:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5) as rest:
                headers = {**STREAMS, "Authorization": f"Bearer {token}"}
                assert (await rest.post("/mcp", json=LIST_TOOLS, headers=headers)).status_code == status
        for port in ports[1:]:  # the private listener takes a clearinghouse admin, and answers it
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5) as rest:
                headers = {**STREAMS, "Authorization": f"Bearer {admin.token}"}
                assert (await rest.post("/mcp", json=LIST_TOOLS, headers=headers)).status_code == 200

        asking = asyncio.create_task(run_job(ports[0], key.token))
        await asyncio.wait_for(transport.at_runner.wait(), timeout=5)
        serving.cancel()
    finally:
        done, _ = await asyncio.wait([serving], timeout=10)
        if not done:
            serving.cancel()
            await asyncio.wait([serving], timeout=10)
        still_running, lifespans_waiting = len(request_tasks()), len(lifespan_tasks())
        if asking is not None:
            asking.cancel()
            await asyncio.wait([asking], timeout=5)
        await discovery.aclose()
    assert done, "serve() had not returned 10 s after it was cancelled"
    assert serving.cancelled()  # the caller sees its own cancellation
    assert still_running == 0, "a request was still running after serve() returned"
    assert lifespans_waiting == 0, "the app's lifespan was still waiting after serve() returned"
    assert not any(listening(port) for port in ports)
    # the job's end was written before the engine closed its database: paid, and its outcome unknown
    assert await stored(database_url) == UNCERTAIN
