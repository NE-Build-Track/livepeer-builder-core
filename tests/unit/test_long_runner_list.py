"""A long list of runners does not stop the engine while it is read.

The list of a real network held 13,000 runners. Reading it on the event loop took over a second every 15 s,
and every request that came meanwhile waited for the end of it. Reading and checking run in a worker thread.
"""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime

import httpx
import pytest

from livepeer_builder import utils
from livepeer_builder.adapters import sdk
from livepeer_builder.contracts import Runner
from livepeer_builder.services import discovery
from livepeer_builder.services.discovery import DiscoveryService
from livepeer_builder.services.policy import DefaultPolicy
from livepeer_builder.testing import FixedClock

OBSERVED = datetime(2026, 12, 29, 3, 2, tzinfo=UTC)
RUNNER = Runner(url="https://orch.example/apps/a", app="a/b", observed_at=OBSERVED)
RECORD = {"url": RUNNER.url, "app": RUNNER.app, "observed_at": "2026-12-29T03:02:00Z"}
WAIT_S = 10.0  # only a failure waits this long


class Meanwhile:
    """Work that ends once the event loop ran something else: on the loop itself it never could."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.served = threading.Event()

    def hold(self) -> None:
        self.loop.call_soon_threadsafe(self.started.set)
        assert self.served.wait(WAIT_S), "nothing else ran while the list was read"

    async def request(self) -> None:
        await self.started.wait()
        self.served.set()


async def test_a_request_is_served_while_the_document_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    meanwhile, read = Meanwhile(), sdk.read_inventory

    def slow(raw: bytes) -> tuple[Runner, ...]:
        meanwhile.hold()
        return read(raw)

    monkeypatch.setattr(sdk, "read_inventory", slow)
    body = json.dumps([{"address": "https://orch.example", "runners": [RECORD]}])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
    async with httpx.AsyncClient(transport=transport) as client:
        source = sdk.HttpDiscoverySource("http://discovery:8939/discovery", client=client)
        runners, _ = await asyncio.gather(source.fetch(), meanwhile.request())
    assert [runner.url for runner in runners] == [RUNNER.url]


async def test_a_request_is_served_while_the_runners_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    meanwhile, is_kept = Meanwhile(), discovery.is_kept

    def slow(runner: Runner) -> bool:
        meanwhile.hold()
        return is_kept(runner)

    class Source:
        async def fetch(self) -> tuple[Runner, ...]:
            return (RUNNER,)

    monkeypatch.setattr(discovery, "is_kept", slow)
    service = DiscoveryService(Source(), DefaultPolicy(), FixedClock(OBSERVED))
    snapshot, _ = await asyncio.gather(service.refresh(), meanwhile.request())
    assert (snapshot.runners, snapshot.last_error) == ((RUNNER,), None)


def test_long_work_rests_as_it_goes(monkeypatch: pytest.MonkeyPatch) -> None:
    rests: list[float] = []
    monkeypatch.setattr(time, "sleep", rests.append)
    count = 2 * utils.REST_EVERY + 1
    assert list(utils.with_rests(range(count))) == list(range(count))
    assert rests == [utils.REST_S] * 2
