"""ISS-27, slice 4b: persistent sessions over REST, and their proxy (``http/sessions.py``).

An actor opens a session (201, or 200 with ``Idempotent-Replayed`` for a repeat), reads, lists and closes
it, and uses it through ``{proxy_path}/{path}``: the app receives the path, the query, the body and the
caller's headers less its credentials and ``Livepeer-*``; the caller receives the app's status, headers
and body, streamed, less any header that may name the runner's address (P2). Every request is
authenticated and owned: another actor's session is 404, and a key revoked mid-session is refused at once.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext
from livepeer_builder.errors import SessionAppUnavailable
from livepeer_builder.http import create_app
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.testing import (
    MemorySecretStore,
    ScriptedReply,
    ScriptedReservation,
    ScriptedReservations,
)
from tests.conftest import EngineFactory, allot
from tests.unit.test_sessions import ALICE, APP, BOB, persistent

OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")


@dataclass
class Served:
    client: httpx.AsyncClient
    engine: BuilderEngine
    held: list[ScriptedReservation]
    alice: dict[str, str]
    bob: dict[str, str]
    alice_key: str


@pytest.fixture
async def served(make_engine: EngineFactory) -> AsyncIterator[Served]:
    held = [ScriptedReservation(session_id=f"s-{n}") for n in range(4)]
    transport = ScriptedReservations(reservations=list(held))
    supply = EngineSupply(transport=transport, secret_store=MemorySecretStore())
    engine = await make_engine((persistent(),), supply=supply)
    await allot(engine, ALICE, BOB)
    assert engine.keys is not None
    alice = await engine.keys.issue(OPERATOR, kind="actor", actor_id="alice", operation_ref="key-alice")
    bob = await engine.keys.issue(OPERATOR, kind="actor", actor_id="bob", operation_ref="key-bob")
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        yield Served(
            client, engine, held,
            {"Authorization": f"Bearer {alice.token}"}, {"Authorization": f"Bearer {bob.token}"}, alice.key.key_id,
        )  # fmt: skip


async def opened(served: Served, **body: object) -> dict[str, object]:
    answer = await served.client.post("/v1/sessions", json={"app": APP, **body}, headers=served.alice)
    assert answer.status_code == 201, answer.text
    return answer.json()  # type: ignore[no-any-return]


async def test_a_session_is_opened_read_listed_and_closed_over_rest(served: Served) -> None:
    client, alice = served.client, served.alice
    first = await client.post("/v1/sessions", json={"app": APP, "operation_ref": "live"}, headers=alice)
    assert first.status_code == 201
    session = first.json()
    assert first.headers["location"] == f"/v1/sessions/{session['id']}"
    assert first.headers["livepeer-job-id"] == session["job_id"]
    again = await client.post("/v1/sessions", json={"app": APP, "operation_ref": "live"}, headers=alice)
    assert (again.status_code, again.headers["idempotent-replayed"], again.json()) == (200, "true", session)
    changed = {"app": APP, "operation_ref": "live", "idle_timeout_s": 5}
    conflict = await client.post("/v1/sessions", json=changed, headers=alice)
    assert (conflict.status_code, conflict.json()["code"]) == (409, "operation_conflict")

    second = await opened(served)
    assert (await client.get(f"/v1/sessions/{session['id']}", headers=alice)).json() == session
    assert (await client.get(f"/v1/sessions/{session['id']}", headers=served.bob)).status_code == 404
    page = await client.get("/v1/sessions", params={"limit": 1}, headers=alice)
    assert len(page.json()) == 1 and 'rel="next"' in page.headers["link"]
    rest = await client.get(page.links["next"]["url"], headers=alice)
    listed = [item["id"] for item in page.json() + rest.json()]
    assert sorted(listed) == sorted([session["id"], second["id"]])  # newest first, none twice
    assert (await client.get("/v1/sessions", headers=served.bob)).json() == []

    closed = await client.post(f"/v1/sessions/{session['id']}/close", headers=alice)
    assert (closed.status_code, closed.json()["state"], closed.json()["ending"]) == (200, "closed", "closed")
    job = await client.get(f"/v1/jobs/{session['job_id']}", headers=alice)
    assert (job.json()["mode"], job.json()["state"]) == ("session", "succeeded")


async def test_the_proxy_hands_the_app_the_request_and_the_caller_its_answer(served: Served) -> None:
    session = await opened(served)
    sent = await served.client.post(
        f"{session['proxy_path']}/run/it?lang=en&lang=fr",
        content=b'{"audio": 1}',
        headers={
            **served.alice,
            "Content-Type": "application/json",
            "X-Custom": "yes",
            "Livepeer-Payment": "x",
        },
    )
    assert (sent.status_code, sent.content, sent.headers["content-type"]) == (
        200,
        b'{"audio": 1}',
        "application/json",
    )
    (received,) = served.held[0].forwarded
    assert (received.method, received.path, received.query) == ("POST", "/run/it", "lang=en&lang=fr")
    names = dict(received.headers)
    assert names["x-custom"] == "yes" and "authorization" not in names and "livepeer-payment" not in names

    served.held[0].replies.append(
        ScriptedReply(
            status_code=404,
            headers=(("content-type", "text/plain"), ("location", "https://orch.example/s"), ("x-app", "1")),
            parts=(b"no such route",),
        )
    )
    missing = await served.client.get(f"{session['proxy_path']}/nope", headers=served.alice)
    assert (missing.status_code, missing.text, missing.headers["x-app"]) == (404, "no such route", "1")
    assert "location" not in missing.headers  # the app's own 404, and no address with it (P2)
    root = await served.client.get(f"{session['proxy_path']}/", headers=served.alice)
    assert root.status_code == 200 and served.held[0].forwarded[-1].path == "/"


async def test_the_proxy_s_answers_are_never_sniffed(served: Served) -> None:
    """The app's content is served on the engine's origin: its content type is kept, for a browser that
    uses the app, and is never sniffed into another, whatever the app said (review of #106)."""
    session = await opened(served)
    page = (("content-type", "text/html"), ("x-content-type-options", "none"))
    served.held[0].replies.append(ScriptedReply(headers=page, parts=(b"<p>hi</p>",)))
    html = await served.client.get(f"{session['proxy_path']}/page", headers=served.alice)
    assert (html.status_code, html.headers["content-type"]) == (200, "text/html")
    assert html.headers.get_list("x-content-type-options") == ["nosniff"]
    echoed = await served.client.post(f"{session['proxy_path']}/run", content=b"<p>", headers=served.alice)
    assert echoed.headers.get_list("x-content-type-options") == ["nosniff"]


async def test_an_event_stream_is_streamed_back(served: Served) -> None:
    session = await opened(served)
    stream = ScriptedReply(
        headers=(("content-type", "text/event-stream"),), parts=(b"data: 1\n\n", b"data: 2\n\n")
    )
    served.held[0].replies.append(stream)
    async with served.client.stream("GET", f"{session['proxy_path']}/events", headers=served.alice) as answer:
        assert answer.headers["content-type"] == "text/event-stream"
        assert b"".join([chunk async for chunk in answer.aiter_bytes()]) == b"data: 1\n\ndata: 2\n\n"


async def test_the_proxy_answers_for_itself_only_before_the_app_does(served: Served) -> None:
    session = await opened(served)
    app = session["proxy_path"]
    assert (await served.client.get(f"{app}/x", headers=served.bob)).status_code == 404  # not bob's
    bad = await served.client.get(f"{app}/a/%2e%2e/b", headers=served.alice)
    assert (bad.status_code, bad.json()["code"]) == (400, "invalid_request")
    served.held[0].replies.append(SessionAppUnavailable("the session's app could not be reached (OSError)"))
    down = await served.client.get(f"{app}/x", headers=served.alice)
    assert (down.status_code, down.json()["code"]) == (502, "session_app_unavailable")
    assert down.json()["recovery"] == "retry"
    dropped = SessionAppUnavailable("the session's app gave no answer", may_have_acted=True)
    served.held[0].replies.append(dropped)
    lost = await served.client.post(f"{app}/x", headers=served.alice)
    assert (lost.status_code, lost.json()["recovery"]) == (502, "check")  # it may have done its work
    await served.client.post(f"/v1/sessions/{session['id']}/close", headers=served.alice)
    gone = await served.client.get(f"{app}/x", headers=served.alice)
    assert (gone.status_code, gone.json()["code"]) == (404, "not_found")


async def test_a_key_revoked_mid_session_is_refused_on_the_next_request(served: Served) -> None:
    session = await opened(served)
    assert (await served.client.get(f"{session['proxy_path']}/x", headers=served.alice)).status_code == 200
    assert served.engine.keys is not None
    await served.engine.keys.revoke(OPERATOR, served.alice_key)
    refused = await served.client.get(f"{session['proxy_path']}/x", headers=served.alice)
    assert refused.status_code == 401
    assert len(served.held[0].forwarded) == 1  # nothing more reached the app


async def raw_get(app: object, path: str, headers: dict[str, str]) -> list[dict[str, object]]:
    """GET ``path`` straight through ASGI, as uvicorn speaks it, recording every message the app sends."""
    sent: list[dict[str, object]] = []
    asked = False

    async def receive() -> dict[str, object]:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()  # the caller stays: the response is cancelled only by its own end
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "client": ("127.0.0.1", 1), "server": ("engine", 80),
        "headers": [(b"host", b"engine"), *((k.lower().encode(), v.encode()) for k, v in headers.items())],
    }  # fmt: skip
    await app(scope, receive, send)  # type: ignore[operator]
    return sent


async def test_an_answer_the_app_broke_off_is_cut_off_and_not_closed(served: Served) -> None:
    """The app dropped its connection mid-answer: the caller's transfer ends without its closing message, so
    it is visibly incomplete, as a job stream's is, and not a short body that looks finished."""
    session = await opened(served)
    served.held[0].replies.append(ScriptedReply(parts=(b"half", SessionAppUnavailable("broke off"))))
    sent = await raw_get(
        create_app(served.engine, manage_lifecycle=False), f"{session['proxy_path']}/x", served.alice
    )
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert [m["body"] for m in bodies] == [b"half"]
    assert all(m["more_body"] for m in bodies)


async def test_a_mounted_engine_points_an_opened_session_at_its_own_prefix(served: Served) -> None:
    """Review of #106: ``Location`` was ``/v1/sessions/{id}`` wherever the engine was mounted, as an async
    submit's once was. Behind ``mount("/engine", ...)`` the session is read at ``/engine/v1/sessions/{id}``."""
    host = Starlette(routes=[Mount("/engine", app=create_app(served.engine, manage_lifecycle=False))])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host), base_url="http://host") as client:
        named = {"app": APP, "operation_ref": "mounted-1"}
        first = await client.post("/engine/v1/sessions", json=named, headers=served.alice)
        assert first.status_code == 201, first.text
        session_id = first.json()["id"]
        assert first.headers["location"] == f"/engine/v1/sessions/{session_id}"
        followed = await client.get(first.headers["location"], headers=served.alice)
        assert (followed.status_code, followed.json()["id"]) == (200, session_id)
        again = await client.post("/engine/v1/sessions", json=named, headers=served.alice)
        assert (again.status_code, again.headers["location"]) == (200, f"/engine/v1/sessions/{session_id}")


async def test_an_opened_session_behind_a_proxy_that_stripped_a_prefix_names_it(served: Served) -> None:
    """Review of #106: uvicorn's ``--root-path``, the prefix a proxy took off before the engine saw it."""
    app = create_app(served.engine, manage_lifecycle=False)
    proxied = httpx.ASGITransport(app=app, root_path="/engine")
    async with httpx.AsyncClient(transport=proxied, base_url="http://host") as client:
        named = {"app": APP, "operation_ref": "proxied-1"}
        for status in (201, 200):  # opened, then the replay
            answer = await client.post("/v1/sessions", json=named, headers=served.alice)
            assert (answer.status_code, answer.headers["location"]) == (
                status,
                f"/engine/v1/sessions/{answer.json()['id']}",
            )


async def test_the_proxy_keeps_each_of_the_app_s_repeated_headers(served: Served) -> None:
    """Review of #106: the proxy built its answer from a dict, so of two fields with one name only the last
    reached the caller. Two ``Content-Security-Policy`` fields are both enforced; with one lost, the page
    ran under the looser policy alone."""
    session = await opened(served)
    sent = (
        ("content-type", "text/html"),
        ("vary", "Accept"),
        ("content-security-policy", "default-src 'self'"),
        ("x-content-type-options", "none"),
        ("vary", "Accept-Language"),
        ("content-security-policy", "script-src 'none'"),
    )
    served.held[0].replies.append(ScriptedReply(headers=sent, parts=(b"<p>hi</p>",)))
    page = await served.client.get(f"{session['proxy_path']}/page", headers=served.alice)
    assert page.status_code == 200
    assert page.headers.get_list("vary") == ["Accept", "Accept-Language"]
    assert page.headers.get_list("content-security-policy") == ["default-src 'self'", "script-src 'none'"]
    assert page.headers.get_list("content-type") == ["text/html"]
    assert page.headers.get_list("x-content-type-options") == ["nosniff"]
    names = [name for name, _ in page.headers.multi_items() if name != "x-content-type-options"]
    assert names == ["content-type", "vary", "content-security-policy", "vary", "content-security-policy"]


@pytest.mark.parametrize(
    "written",
    [
        "/v1/sessions/{id}/%61pp/x/y%20z",  # a letter of ``app``
        "/%761/sessions/{id}/app/x/y%20z",  # a letter of ``v1``
        "/v1/%73essions/{id}/app/x/y%20z",  # a letter of ``sessions``
    ],
)
async def test_an_escape_before_the_app_s_path_does_not_send_the_app_its_root(
    served: Served, written: str
) -> None:
    """Review of #106: the route matches the decoded path, and the proxy looked for ``/app`` in the path
    as written. With an escape in that part it found none, and sent the request to ``/``."""
    session = await opened(served)
    answer = await served.client.post(written.format(id=session["id"]), content=b"1", headers=served.alice)
    assert answer.status_code == 200, answer.text
    assert served.held[0].forwarded[-1].path == "/x/y%20z"


@pytest.mark.parametrize("after_app", ["%2Fa%2Fb", "%2Fa/b", "%2f", "%2Fx/y%20z"])
async def test_the_slash_before_the_app_s_path_written_as_an_escape_is_refused(
    served: Served, after_app: str
) -> None:
    """Review of #347: the route still matches ``/app%2Fa%2Fb``, as ``a/b``, and no end of the written path
    decodes to that. Sent on escaped again it was ``/a/b``: both encoded separators arrived as real ones,
    where ``/app/a%2Fb`` is refused. The slash before the app's path is an encoded separator too."""
    session = await opened(served)
    sent = len(served.held[0].forwarded)
    answer = await served.client.get(f"/v1/sessions/{session['id']}/app{after_app}", headers=served.alice)
    assert (answer.status_code, answer.json()["code"]) == (400, "invalid_request")
    assert "cannot be read from the path as written" in answer.json()["detail"]
    assert len(served.held[0].forwarded) == sent  # the app was not asked


async def test_escapes_in_the_app_s_own_path_stay_as_the_caller_wrote_them(served: Served) -> None:
    """``%3F`` in the app's path is the app's to read: decoded, it would start a query. An encoded slash is
    still refused as written, not read as a separator (``request_path``). Under a mount as well."""
    session = await opened(served)
    kept = "/a/c%3Fd/%E6%9D%B1%20e"
    await served.client.get(f"{session['proxy_path']}{kept}?q=1", headers=served.alice)
    assert (served.held[0].forwarded[-1].path, served.held[0].forwarded[-1].query) == (kept, "q=1")
    refused = await served.client.get(f"{session['proxy_path']}/a%2Fb", headers=served.alice)
    assert (refused.status_code, refused.json()["code"]) == (400, "invalid_request")
    host = Starlette(routes=[Mount("/engine", app=create_app(served.engine, manage_lifecycle=False))])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host), base_url="http://host") as client:
        for prefix in ("/engine/v1/sessions/{id}/app", "/%65ngine/v1/sessions/{id}/%61pp"):
            answer = await client.get(prefix.format(id=session["id"]) + kept, headers=served.alice)
            assert answer.status_code == 200, answer.text
            assert served.held[0].forwarded[-1].path == kept


async def test_a_sessions_cursor_that_spells_its_session_another_way_is_invalid_cursor(
    served: Served,
) -> None:
    """Review of #106: as the jobs list, the sessions list continued after a cursor ``job_cursor`` never
    wrote."""
    from livepeer_builder.contracts.paging import SESSIONS, encode, job_cursor

    older, newer = await opened(served), await opened(served)
    assert older["id"] != newer["id"]
    page = await served.client.get("/v1/sessions", params={"limit": 1}, headers=served.alice)
    last = page.json()[0]["id"]
    written = job_cursor(UUID(last), SESSIONS)
    assert written in page.headers["link"]
    assert (
        await served.client.get("/v1/sessions", params={"cursor": written}, headers=served.alice)
    ).status_code == 200
    for other in (UUID(last).hex, last.upper()):
        answer = await served.client.get(
            "/v1/sessions", params={"cursor": encode(SESSIONS, other)}, headers=served.alice
        )
        assert (answer.status_code, answer.json()["code"]) == (400, "invalid_cursor")
