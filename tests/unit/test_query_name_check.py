"""The check behind a refused query name: what it costs and how it is declared (#158, #205 review).

A route of the engine refuses a query name it does not declare, before it asks for a credential's
permission and on the routes that ask for none. So what the check costs is paid for any request: it
reads a query once however many names it holds, it is no parameter of any published operation, and it
never waits for a worker thread.

``tests/unit/test_unknown_query_names.py`` says what the refusal answers.
"""

from typing import Annotated, Any

import httpx
import pytest
from fastapi import FastAPI, Query
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import ImmutableMultiDict

from livepeer_builder.http import create_app
from livepeer_builder.http.query_names import engine_routes
from tests.conftest import EngineFactory


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")


def scans_counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every call of Starlette's ``getlist``, which walks the whole query to find one name's values."""
    scans: list[str] = []
    scan = ImmutableMultiDict.getlist

    def counted(self: ImmutableMultiDict[Any, Any], key: Any) -> list[Any]:
        scans.append(key)
        return scan(self, key)

    monkeypatch.setattr(ImmutableMultiDict, "getlist", counted)
    return scans


@pytest.mark.parametrize("path", ["/livez", "/v1/offerings", "/v1/keys"])
async def test_a_query_is_read_once_however_many_names_it_holds(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """FastAPI asks a query for the values of each distinct name a query parameter model is sent, and
    Starlette walks the whole query for each: n unknown names were n walks of n, on a route that asks
    for no credential and before the 401 of one that does (16,000 names: 4.9 s). Counted, not timed."""
    engine = await make_engine()
    assert engine.keys is not None
    admin = {"Authorization": f"Bearer {(await engine.keys.bootstrap_admin()).token}"}
    scans = scans_counted(monkeypatch)
    async with client_of(create_app(engine, manage_lifecycle=False)) as client:
        for count in (50, 400):
            names = [f"n{index}" for index in range(count)]
            refused = await client.get(f"{path}?{'&'.join(names)}", headers=admin)
            assert refused.status_code == 422, refused.text
            assert [entry["loc"] for entry in refused.json()["detail"]] == [["query", name] for name in names]
            assert scans == [], f"{len(scans)} walks of a query of {count} names"


async def test_the_entries_are_fastapis_own_for_the_same_query(make_engine: EngineFactory) -> None:
    """Reading the query once changes no answer: the entries, their order and what a name sent twice
    is answered are those of a plain FastAPI route whose query parameter model forbids every name."""

    class Nothing(BaseModel):
        model_config = ConfigDict(extra="forbid")

    plain = FastAPI()

    @plain.get("/livez")
    async def livez(_: Annotated[Nothing, Query()]) -> dict[str, str]:
        return {}

    query = "zeta=1&alpha=&zeta=3&beta=x&alpha=2&gamma&zeta=1&%C3%A9=%00"
    async with client_of(create_app(await make_engine(), manage_lifecycle=False)) as client:
        engine_answer = await client.get(f"/livez?{query}")
    async with client_of(plain) as client:
        fastapi_answer = await client.get(f"/livez?{query}")
    assert engine_answer.status_code == fastapi_answer.status_code == 422
    assert engine_answer.json() == fastapi_answer.json()
    named = [entry["loc"][1] for entry in engine_answer.json()["detail"]]
    assert named == ["zeta", "alpha", "beta", "gamma", "é"]  # each once, in the order first sent


async def test_a_declared_name_sent_twice_is_read_with_every_value_in_order() -> None:
    @engine_routes
    def mount(app: FastAPI) -> None:
        @app.get("/tagged")
        async def tagged(tag: Annotated[list[str], Query()], limit: int = 1) -> dict[str, Any]:
            return {"tag": tag, "limit": limit}

    app = FastAPI()
    mount(app)
    async with client_of(app) as client:
        read = await client.get("/tagged?tag=b&limit=2&tag=a&tag=b")
        assert read.json() == {"tag": ["b", "a", "b"], "limit": 2}
        refused = await client.get("/tagged?tag=b&nope=1&tag=a")
        assert [entry["loc"] for entry in refused.json()["detail"]] == [["query", "nope"]]
