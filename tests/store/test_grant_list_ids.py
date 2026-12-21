"""#158: a grant on a list page whose id has a lone surrogate fails no search for another grant.

A resumed onboarding reads the grants page by page to find the one its earlier run created, by its tag.
The reader refused an id with a lone surrogate, which is no Unicode text, for every grant of a page,
before any tag was looked at. One such grant, of anyone's, then failed its page on every resume: the
tagged grant on that page was never found, and the cursor, recorded only after a page is read, never
moved past it. The page is now read with that id as the provider served it, and the id is checked on
the one grant the search takes, before the engine's records or a path name it.

What still fails the page: an item whose id is missing, empty or no string (#114, C21). Such an object
is never "a grant with no tag", or a resumed create would make a second grant.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.adapters.batteries import BatteriesClient
from livepeer_builder.config import generate_secret_key
from livepeer_builder.contracts import ActorContext, Money
from livepeer_builder.errors import ProviderError, ProviderOutcomeUnknown, ProviderUnavailable
from livepeer_builder.services.ledger import definite_refusal
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock, make_engine

ADMIN = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
BASE = "https://batteries.test"
USD = Money(amount=Decimal(5), currency="USD")
GRANT = {"id": "grant_1", "name": "ops", "status": "active", "currency": "usd", "total_usd": "5"}
NO_TEXT = "grant_\ud800"  # an id with a lone surrogate, which JSON writes as "\ud800"
OF_ANOTHER = GRANT | {"id": NO_TEXT, "name": "someone else's"}  # a grant the engine did not create
STALE_S = 121  # past LPB_OPERATION_STALE_S: a repeat may resume a command whose outcome is unknown
DOWN = httpx.Response(503, content=b'{"error": "overloaded"}')


class Batteries:
    """A Batteries whose grant list is ``pages``: page ``n`` is asked for with the cursor ``c<n>`` and
    names the cursor of the next. A create is answered with ``created_id``, and its grant goes on the
    last page with the metadata it was created with. The read of one grant answers 503: the create's
    outcome is unknown to the engine, and a repeat resumes it."""

    def __init__(self, *pages: list[dict[str, Any]], created_id: str = "grant_1") -> None:
        self.pages = [list(page) for page in pages]
        self.created_id = created_id
        self.asked: list[str] = []  # each request: its method and path
        self.listed: list[str | None] = []  # the cursor each page was asked with
        self.down_at: str | None = None  # the cursor of a page that answers 503

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            metadata = json.loads(request.content)["metadata"]
            self.pages[-1].append(GRANT | {"id": self.created_id, "metadata": metadata})
            return httpx.Response(201, content=json.dumps({"id": self.created_id}).encode())
        if request.url.path != "/v1/grants":
            return DOWN
        cursor = request.url.params.get("cursor")
        self.listed.append(cursor)
        if cursor is not None and cursor == self.down_at:
            return DOWN
        at = int(cursor[1:]) if cursor else 0
        following = {"next_cursor": f"c{at + 1}"} if at + 1 < len(self.pages) else {}
        return httpx.Response(200, content=json.dumps({"items": self.pages[at]} | following).encode())


@asynccontextmanager
async def engine_over(
    provider: Batteries, database_url: str, clock: FixedClock
) -> AsyncIterator[BuilderEngine]:
    client = httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(provider.handle))
    manager = BatteriesClient(BASE, "t", client=client)
    supply = EngineSupply(allocation_manager=manager, grants_manager=manager, clock=clock)
    settings = {"database_url": database_url, "secret_key": generate_secret_key()}
    async with make_engine(supply=supply, **settings) as engine:
        yield engine
    await client.aclose()


async def kept(engine: BuilderEngine) -> dict[str, Any]:
    """What the engine's database holds of the onboarding: its record's state and what it noted, and the
    tenants that have an access key."""
    async with engine.store.engine.connect() as conn:  # type: ignore[attr-defined]
        [(state, context)] = await conn.execute(select(t.operations.c.state, t.operations.c.context))
        key_tenants = list((await conn.execute(select(t.access_keys.c.tenant_id))).scalars())
    return {"state": state, "noted": dict(context), "key_tenants": key_tenants}


async def test_a_resumed_onboarding_finds_its_grant_on_a_page_that_holds_a_grant_with_a_lone_surrogate_id(
    database_url: str, clock: FixedClock
) -> None:
    provider = Batteries([OF_ANOTHER])
    async with engine_over(provider, database_url, clock) as engine:
        desk = engine.payments.tenants
        assert desk is not None
        with pytest.raises(ProviderOutcomeUnknown):  # created, and not read back: unknown, and held
            await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        assert [grant["id"] for grant in provider.pages[0]] == [NO_TEXT, "grant_1"]  # on one page
        clock.advance(STALE_S)
        onboarded = await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        assert onboarded.tenant_id == "grant_1"
        assert provider.asked.count("POST /v1/grants") == 1  # no second grant
        stored = await kept(engine)
        assert (stored["state"], stored["key_tenants"]) == ("done", ["grant_1"])
        assert stored["noted"]["tenant_id"] == "grant_1"


async def test_the_search_goes_on_from_the_cursor_after_a_page_whose_only_oddity_is_such_an_id(
    database_url: str, clock: FixedClock
) -> None:
    """The cursor is recorded once a page is read. That page was never read, so every resume began at
    it again and stopped there."""
    provider = Batteries([OF_ANOTHER], [])  # the created grant is on the second page
    async with engine_over(provider, database_url, clock) as engine:
        desk = engine.payments.tenants
        assert desk is not None
        with pytest.raises(ProviderUnavailable):
            await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        clock.advance(STALE_S)
        provider.down_at = "c1"  # the second page does not answer this time
        with pytest.raises(ProviderError) as unknown:
            await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        assert provider.listed == [None, "c1"]  # the first page was read, and the search went on
        assert unknown.value.status_code == 503 and not definite_refusal(unknown.value)
        assert (await kept(engine))["noted"]["grant_list_cursor"] == "c1"
        clock.advance(STALE_S)
        provider.down_at = None
        onboarded = await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        assert provider.listed == [None, "c1", "c1"]  # the next resume starts past the first page
        assert onboarded.tenant_id == "grant_1"
        assert provider.asked.count("POST /v1/grants") == 1


async def test_the_grant_a_resume_finds_by_its_tag_is_refused_when_its_own_id_has_a_lone_surrogate(
    database_url: str, clock: FixedClock
) -> None:
    """The check is on the grant the search takes. No path is built from that id, the record notes
    nothing and no key is issued; the grant exists, so the reference stays held."""
    provider = Batteries([GRANT | {"id": "grant_0"}], created_id=NO_TEXT)
    async with engine_over(provider, database_url, clock) as engine:
        desk = engine.payments.tenants
        assert desk is not None
        with pytest.raises(ProviderError):  # the create's answer names no usable id
            await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        clock.advance(STALE_S)
        with pytest.raises(ProviderError) as refused:
            await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        said = str(refused.value)
        assert refused.value.status_code == 200 and not definite_refusal(refused.value)
        assert "a grant id the engine cannot store" in said  # of the grant it took, not of its page
        assert NO_TEXT not in said and "ud800" not in said
        assert provider.asked == ["POST /v1/grants", "GET /v1/grants"]  # one grant, and no path with its id
        assert await kept(engine) == {"state": "started", "noted": {}, "key_tenants": []}


def answering(body: dict[str, Any]) -> BatteriesClient:
    """A Batteries that answers every grant route with ``body``, and holds no allocation."""

    def handle(request: httpx.Request) -> httpx.Response:
        answer = {"items": []} if request.url.path == "/v1/allocations" else body
        return httpx.Response(200, content=json.dumps(answer).encode())

    client = httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(handle))
    return BatteriesClient(BASE, "t", client=client)


async def test_a_page_serves_a_grant_with_such_an_id_as_the_provider_named_it_with_its_tag() -> None:
    """Never left out: a page without it would read as "no such grant" to the resume that tagged it."""
    tagged = OF_ANOTHER | {"metadata": json.dumps({"lpb_operation": "tag-1"})}
    page = await answering({"items": [GRANT, tagged]}).grant_page(None)
    assert [(grant.id, grant.metadata) for grant in page.grants] == [
        ("grant_1", {}),
        (NO_TEXT, {"lpb_operation": "tag-1"}),
    ]


NO_ID: dict[str, dict[str, Any]] = {
    "missing": {key: value for key, value in GRANT.items() if key != "id"},
    "null": GRANT | {"id": None},
    "empty": GRANT | {"id": ""},
    "a number": GRANT | {"id": 7},
    "a list": GRANT | {"id": ["grant_1"]},
}


@pytest.mark.parametrize("item", NO_ID)
async def test_a_list_item_with_no_id_that_is_a_string_still_fails_its_page(item: str) -> None:
    tagged = GRANT | {"id": "grant_2", "metadata": json.dumps({"lpb_operation": "tag-1"})}
    with pytest.raises(ProviderError, match="no usable id") as refused:
        await answering({"items": [NO_ID[item], tagged]}).grant_page(None)
    assert refused.value.status_code == 200 and not definite_refusal(refused.value)


@pytest.mark.parametrize("item", NO_ID)
async def test_a_resumed_onboarding_still_stops_at_a_page_with_such_an_item_and_creates_no_second_grant(
    database_url: str, clock: FixedClock, item: str
) -> None:
    provider = Batteries([NO_ID[item]])
    async with engine_over(provider, database_url, clock) as engine:
        desk = engine.payments.tenants
        assert desk is not None
        with pytest.raises(ProviderUnavailable):
            await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        clock.advance(STALE_S)
        with pytest.raises(ProviderError, match="no usable id") as refused:
            await desk.onboard(ADMIN, "ops", USD, operation_ref="o-1")
        assert not definite_refusal(refused.value)
        assert provider.asked.count("POST /v1/grants") == 1
        assert await kept(engine) == {"state": "started", "noted": {}, "key_tenants": []}


async def test_only_the_page_a_tag_is_searched_on_takes_such_an_id() -> None:
    """Every other answer that names a grant still refuses it: the whole list, the tenant list, the read
    of one grant, and the id a create answers with, which goes into the path of its read-back."""
    client = answering({"items": [OF_ANOTHER]})
    for read in (client.list_grants, client.grant_balances):
        with pytest.raises(ProviderError, match="no usable id") as refused:
            await read()
        assert refused.value.status_code == 200
    with pytest.raises(ProviderError, match="no usable id"):
        await answering(OF_ANOTHER).read_grant("grant_1")
    with pytest.raises(ProviderError, match="no usable id"):
        await answering({"id": NO_TEXT}).create_grant("ops", USD)
