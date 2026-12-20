"""Review of #106: a body that is not UTF-8 is answered as a problem, never a 500.

Sent as another type, or with none, the body is the input FastAPI's 422 repeats, as bytes, and FastAPI
decoded them as UTF-8: a 500. Sent as JSON, it is FastAPI's 400 for a body it could not read, with a body
of FastAPI's own rather than the problem every error of the engine is (ISS-29).
"""

import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from livepeer_builder.contracts import ActorContext
from livepeer_builder.http import create_app
from livepeer_builder.http.work import mount_work_routes
from tests.conftest import EngineFactory
from tests.unit.test_unprocessable_numbers import Api

NOT_UTF_8 = b"\x80{\xff}"


@pytest.fixture
async def api(make_engine: EngineFactory, admin: ActorContext) -> AsyncIterator[Api]:
    engine = await make_engine()
    key = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="issue-alice")
    headers = {"Authorization": f"Bearer {key.token}", "Content-Type": "application/json"}
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        yield client, headers, engine


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/octet-stream"])
async def test_a_body_that_is_not_utf_8_is_a_422_that_repeats_it_escaped(
    api: Api, admin: ActorContext, content_type: str | None
) -> None:
    client, headers, engine = api
    sent = {"Authorization": headers["Authorization"]}
    if content_type is not None:
        sent["Content-Type"] = content_type
    answer = await client.post("/v1/jobs", content=NOT_UTF_8, headers=sent)
    assert answer.status_code == 422, answer.text
    assert answer.headers["content-type"] == "application/problem+json"
    (refused,) = answer.json()["errors"]
    assert (refused["loc"], refused["input"]) == (["body"], "\\x80{\\xff}")
    assert await engine.jobs.list_jobs(admin) == []


async def test_a_body_in_utf_8_sent_as_another_type_is_repeated_as_before(api: Api) -> None:
    client, headers, _ = api
    sent = {"Authorization": headers["Authorization"], "Content-Type": "text/plain"}
    answer = await client.post("/v1/jobs", content="é".encode(), headers=sent)
    assert answer.status_code == 422, answer.text
    assert answer.json()["errors"][0]["input"] == "é"


async def test_a_json_body_that_is_not_utf_8_is_a_400_problem(api: Api, admin: ActorContext) -> None:
    client, headers, engine = api
    answer = await client.post("/v1/jobs", content=NOT_UTF_8, headers=headers)
    assert answer.status_code == 400, answer.text
    assert answer.headers["content-type"] == "application/problem+json"
    body = json.loads(answer.content)
    assert (body["code"], body["status"]) == ("invalid_request", 400)
    assert "UTF-8" in body["detail"]
    # read before any credential is asked for, as JSON that does not decode (docs/contracts/access.md)
    unsigned = await client.post("/v1/jobs", content=NOT_UTF_8, headers={"Content-Type": "application/json"})
    assert (unsigned.status_code, unsigned.json()["code"]) == (400, "invalid_request")
    assert await engine.jobs.list_jobs(admin) == []


async def test_an_app_that_mounts_the_routes_itself_answers_the_same_400_problem(
    make_engine: EngineFactory,
) -> None:
    """The route answers it itself: an app of an application's own that mounts the engine's routes
    (docs/contracts/index.md) has no handler for the engine's errors (review of #335)."""
    app = FastAPI()
    mount_work_routes(app, await make_engine())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
        answer = await client.post(
            "/v1/jobs", content=NOT_UTF_8, headers={"Content-Type": "application/json"}
        )
    assert answer.status_code == 400, answer.text
    assert answer.headers["content-type"] == "application/problem+json"
    assert json.loads(answer.content)["code"] == "invalid_request"


class Note(BaseModel):
    text: str


async def test_an_application_route_keeps_fastapi_s_400_for_a_body_it_could_not_read() -> None:
    """Only the engine's routes answer with a problem: a route the application adds is answered as
    FastAPI answers it, as its other errors are (docs/contracts/index.md)."""
    app = FastAPI()

    @app.post("/notes")
    async def note(sent: Note) -> Note:
        return sent

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as client:
        answer = await client.post("/notes", content=NOT_UTF_8, headers={"Content-Type": "application/json"})
    assert (answer.status_code, answer.json()) == (400, {"detail": "There was an error parsing the body"})
