"""ISS-29, D72 points 3 and 4: lists page with an opaque cursor, and ``GET /v1/me`` says who is asking.

A list answers an array, newest first by ``(created_at, id)``, at most ``limit`` long. A page that holds
``limit`` items has a ``Link: <...>; rel="next"`` header whose ``cursor`` only the engine reads; the page
after it continues from its last item, so two items with the same ``created_at`` are neither skipped nor
repeated. A page with fewer items is the last, and has no ``Link``. ``before`` stays a date filter (D59).
A cursor that is not the engine's, names an item outside the caller's own list, or was written for
another list is 400 ``invalid_cursor``. The jobs list, the cost projections and an admin's actors page so.
"""

import base64
import json
import re
from collections.abc import AsyncIterator, Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response

from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.contracts.paging import (
    ACTORS,
    COSTS,
    JOBS,
    SESSIONS,
    actor_cursor,
    decode,
    encode,
    job_cursor,
)
from livepeer_builder.errors import InvalidCursor
from livepeer_builder.http import create_app
from livepeer_builder.http.paging import link_next
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.testing import ScriptedStreamTransport, ScriptedTransport
from tests.conftest import EngineFactory, allot

ALICE = ActorContext(
    actor_id="alice", permissions=frozenset({"discover", "jobs.run", "jobs.read", "costs.read"})
)
BOB = ActorContext(actor_id="bob", permissions=ALICE.permissions)
OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
NEXT = re.compile(r'<([^>]+)>; rel="next"')


@pytest.fixture
async def api(
    make_engine: EngineFactory, transport: ScriptedStreamTransport
) -> AsyncIterator[tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]]]:
    """Five jobs of alice's, all created at the same instant (the clock does not move), and one of bob's."""
    engine = await make_engine()
    assert engine.keys is not None
    await allot(engine, ALICE, BOB)
    transport.steps = [ScriptedTransport.ok() for _ in range(6)]
    ids = [str((await engine.jobs.run(ALICE, JobRequest(app="example/echo"))).job.id) for _ in range(5)]
    await engine.jobs.run(BOB, JobRequest(app="example/echo"))
    key = await engine.keys.issue(OPERATOR, kind="actor", actor_id="alice", operation_ref="paging-alice")
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        yield client, engine, {"Authorization": f"Bearer {key.token}"}, ids


async def every_page(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> list[list[Any]]:
    pages: list[list[Any]] = []
    while url:
        answer = await client.get(url, headers=headers)
        assert answer.status_code == 200, answer.text
        pages.append(answer.json())
        found = NEXT.search(answer.headers.get("link", ""))
        url = found.group(1) if found else ""
        assert len(pages) < 10
    return pages


async def test_the_jobs_list_pages_through_ties_with_neither_a_skip_nor_a_repeat(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    client, _engine, alice, ids = api
    pages = await every_page(client, "/v1/jobs?limit=2", alice)
    assert [len(page) for page in pages] == [2, 2, 1]
    listed = [job["id"] for page in pages for job in page]
    assert sorted(listed) == sorted(ids) and len(set(listed)) == 5  # all of alice's, once, none of bob's
    assert listed == sorted(listed, reverse=True)  # one instant: newest first is by id


async def test_a_full_last_page_is_followed_by_an_empty_one(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    client, _engine, alice, _ids = api
    assert [len(page) for page in await every_page(client, "/v1/jobs?limit=5", alice)] == [5, 0]


async def test_the_next_link_keeps_the_other_parameters(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    client, _engine, alice, _ids = api
    answer = await client.get("/v1/jobs?limit=2&before=2999-01-01T00:00:00Z", headers=alice)
    found = NEXT.search(answer.headers["link"])
    assert found is not None
    link = httpx.URL(found.group(1))
    assert (link.path, link.params["limit"], link.params["before"]) == (
        "/v1/jobs",
        "2",
        "2999-01-01T00:00:00Z",
    )
    assert link.params["cursor"]


@pytest.mark.parametrize(
    "cursor", ["not-a-cursor", "eyJrIjoiam9icyJ9", ""], ids=["not base64 json", "no item", "empty"]
)
async def test_a_cursor_that_is_not_the_engines_is_invalid_cursor(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]], cursor: str
) -> None:
    client, _engine, alice, _ids = api
    answer = await client.get("/v1/jobs", params={"cursor": cursor}, headers=alice)
    assert (answer.status_code, answer.json()["code"]) == (400, "invalid_cursor")


CORRUPTIONS: dict[str, Callable[[str], str]] = {
    "a character inside": lambda cursor: cursor[:10] + "!" + cursor[10:],
    "a dot after": lambda cursor: cursor + ".",
    "a space before": lambda cursor: " " + cursor,
    "a star after": lambda cursor: cursor + "*",
    "padding after": lambda cursor: cursor + "==",
}


@pytest.mark.parametrize("corrupt", CORRUPTIONS.values(), ids=CORRUPTIONS.keys())
async def test_a_cursor_with_a_character_the_engine_did_not_write_is_invalid_cursor(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]], corrupt: Callable[[str], str]
) -> None:
    """The base64 decoder drops a character outside its alphabet: each of these read as the cursor it was
    made from (review of #106)."""
    client, _engine, alice, ids = api
    cursor = job_cursor(UUID(ids[0]))
    assert (await client.get("/v1/jobs", params={"cursor": cursor}, headers=alice)).status_code == 200
    answer = await client.get("/v1/jobs", params={"cursor": corrupt(cursor)}, headers=alice)
    assert (answer.status_code, answer.json()["code"]) == (400, "invalid_cursor")


def test_a_cursor_whose_last_character_carries_other_unused_bits_is_not_the_engines() -> None:
    cursor = actor_cursor("acme", "alice")  # 47 characters: the last one holds two bits it does not use
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    other = cursor[:-1] + alphabet[alphabet.index(cursor[-1]) ^ 1]
    assert base64.urlsafe_b64decode(other + "=") == base64.urlsafe_b64decode(cursor + "=")  # the same bytes
    assert decode(ACTORS, cursor, 2) == ("acme", "alice")
    with pytest.raises(ValueError, match="not a cursor"):
        decode(ACTORS, other, 2)


def written(payload: str) -> str:
    """``payload`` as a cursor's text, base64 as the engine writes it, whatever JSON it holds."""
    return base64.urlsafe_b64encode(payload.encode()).decode("ascii").rstrip("=")


REWRITTEN: dict[str, Callable[[str, list[str]], str]] = {
    "a space after each separator": lambda kind, key: json.dumps({"k": kind, "v": key}),
    "the keys the other way round": lambda kind, key: json.dumps(
        {"v": key, "k": kind}, separators=(",", ":")
    ),
    "a field of its own": lambda kind, key: json.dumps({"k": kind, "v": key, "x": 1}, separators=(",", ":")),
    "a line break after": lambda kind, key: json.dumps({"k": kind, "v": key}, separators=(",", ":")) + "\n",
}


@pytest.mark.parametrize("rewrite", REWRITTEN.values(), ids=REWRITTEN.keys())
async def test_a_cursor_that_holds_its_key_in_json_the_engine_did_not_write_is_invalid_cursor(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
    rewrite: Callable[[str, list[str]], str],
) -> None:
    """Each decodes to the right list and the right key, and continued after that item: only the base64
    was held to the engine's own text (review of #106). Last, a character escaped: ``json.dumps`` writes
    ``é`` as ``\\u00e9`` unless told not to, and the engine writes it as it is."""
    client, engine, alice, ids = api
    assert engine.keys is not None
    admin = {"Authorization": f"Bearer {(await engine.keys.bootstrap_admin()).token}"}
    lists = (
        ("/v1/jobs", alice, JOBS, [ids[0]], job_cursor(UUID(ids[0]))),
        (
            "/v1/clearinghouse/tenants/default/actors",
            admin,
            ACTORS,
            ["default", "alice"],
            actor_cursor("default", "alice"),
        ),
    )
    for url, caller, kind, key, cursor in lists:
        assert (await client.get(url, params={"cursor": cursor}, headers=caller)).status_code == 200
        other = written(rewrite(kind, key))
        assert other != cursor
        answer = await client.get(url, params={"cursor": other}, headers=caller)
        assert (answer.status_code, answer.json()["code"]) == (400, "invalid_cursor"), url
    escaped = written(json.dumps({"k": ACTORS, "v": ["default", "andré"]}, separators=(",", ":")))
    assert escaped != actor_cursor("default", "andré")
    with pytest.raises(ValueError, match="not a cursor"):
        decode(ACTORS, escaped, 2)
    assert decode(ACTORS, actor_cursor("default", "andré"), 2) == ("default", "andré")


SPELLINGS: dict[str, Callable[[str], str]] = {
    "no hyphens": lambda written: UUID(written).hex,
    "upper case": str.upper,
    "braces": lambda written: "{" + written + "}",
    "a urn": lambda written: "urn:uuid:" + written,
}


@pytest.mark.parametrize("respell", SPELLINGS.values(), ids=SPELLINGS.keys())
async def test_a_cursor_that_spells_its_job_another_way_is_invalid_cursor(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]], respell: Callable[[str], str]
) -> None:
    """``UUID()`` reads spellings ``job_cursor`` never writes, so a cursor with one continued after the same
    job, where a client passes a cursor back as it was given (review of #106)."""
    from livepeer_builder.services.paging import after_job
    from livepeer_builder.testing import FakeEngine

    client, engine, alice, _ids = api
    newest = (await engine.jobs.list_jobs(ALICE, limit=1))[0].id
    for kind, url in ((JOBS, "/v1/jobs"), (COSTS, "/v1/costs/projections")):
        written, other = job_cursor(newest, kind), encode(kind, respell(str(newest)))
        assert (await client.get(url, params={"cursor": written}, headers=alice)).status_code == 200
        answer = await client.get(url, params={"cursor": other}, headers=alice)
        assert (answer.status_code, answer.json()["code"]) == (400, "invalid_cursor")
    with pytest.raises(InvalidCursor):
        await engine.jobs.list_jobs(ALICE, cursor=encode(JOBS, respell(str(newest))))
    with pytest.raises(InvalidCursor):
        await engine.costs.recent(ALICE, cursor=encode(COSTS, respell(str(newest))))
    for kind in (JOBS, COSTS, SESSIONS):  # the one reader of all three lists, and of the fakes'
        assert after_job(job_cursor(newest, kind), kind) == newest
        with pytest.raises(InvalidCursor):
            after_job(encode(kind, respell(str(newest))), kind)
    fake = FakeEngine()
    made = (await fake.jobs.run(ALICE, JobRequest(app="example/echo"))).job.id
    assert list(await fake.jobs.list_jobs(ALICE, cursor=job_cursor(made))) == []
    with pytest.raises(InvalidCursor):
        await fake.jobs.list_jobs(ALICE, cursor=encode(JOBS, respell(str(made))))


async def test_a_cursor_from_another_actors_list_or_another_list_is_invalid_cursor(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    client, engine, alice, _ids = api
    bobs = list(await engine.jobs.list_jobs(BOB, limit=1))
    from livepeer_builder.services.paging import job_cursor

    foreign = await client.get("/v1/jobs", params={"cursor": job_cursor(bobs[0].id)}, headers=alice)
    assert (foreign.status_code, foreign.json()["code"]) == (400, "invalid_cursor")
    jobs_page = await client.get("/v1/jobs?limit=1", headers=alice)
    cursor = httpx.URL(NEXT.search(jobs_page.headers["link"]).group(1)).params["cursor"]  # type: ignore[union-attr]
    other_list = await client.get("/v1/costs/projections", params={"cursor": cursor}, headers=alice)
    assert (other_list.status_code, other_list.json()["code"]) == (400, "invalid_cursor")


async def test_the_cost_projections_page_the_same_way(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    client, _engine, alice, ids = api
    pages = await every_page(client, "/v1/costs/projections?limit=2", alice)
    assert [len(page) for page in pages] == [2, 2, 1]
    assert sorted(cost["job_id"] for page in pages for cost in page) == sorted(ids)


async def test_the_facade_pages_as_rest_does(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    _client, engine, _alice, ids = api
    from livepeer_builder.services.paging import job_cursor

    first = list(await engine.jobs.list_jobs(ALICE, limit=3))
    rest = list(await engine.jobs.list_jobs(ALICE, limit=3, cursor=job_cursor(first[-1].id)))
    assert sorted(str(job.id) for job in first + rest) == sorted(ids)


async def test_me_says_who_is_asking(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    client, engine, alice, _ids = api
    me = await client.get("/v1/me", headers=alice)
    assert me.status_code == 200
    assert me.json() == {
        "actor_id": "alice",
        "tenant_id": "default",
        "kind": "actor",
        "permissions": ["costs.read", "discover", "jobs.read", "jobs.run"],
    }
    assert (await client.get("/v1/me")).status_code == 401
    assert (await engine.whoami(OPERATOR)).kind == "clearinghouse_admin"


async def test_an_admins_actors_list_pages_by_actor(
    api: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str], list[str]],
) -> None:
    client, engine, _alice, _ids = api
    assert engine.keys is not None
    admin = {"Authorization": f"Bearer {(await engine.keys.bootstrap_admin()).token}"}
    pages = await every_page(client, "/v1/clearinghouse/tenants/default/actors?limit=1", admin)
    assert [[actor["actor_id"] for actor in page] for page in pages] == [["alice"], ["bob"], []]
    refused = await client.get(
        "/v1/clearinghouse/tenants/default/actors", params={"cursor": "e30"}, headers=admin
    )
    assert (refused.status_code, refused.json()["code"]) == (400, "invalid_cursor")
    # A well-formed actors cursor that names an actor this list does not hold, or one in another tenant,
    # is 400 invalid_cursor, not a silently wrong page (as the jobs list refuses one its scope lacks).
    for missing in (actor_cursor("default", "mike"), actor_cursor("other", "alice")):
        answer = await client.get(
            "/v1/clearinghouse/tenants/default/actors", params={"cursor": missing}, headers=admin
        )
        assert (answer.status_code, answer.json()["code"]) == (400, "invalid_cursor")


async def test_the_fake_engine_pages_and_says_who_is_asking_as_the_engine_does() -> None:
    from uuid import uuid4

    from livepeer_builder.errors import InvalidCursor
    from livepeer_builder.services.paging import job_cursor
    from livepeer_builder.testing import FakeEngine

    engine = FakeEngine()
    ids = {(await engine.jobs.run(ALICE, JobRequest(app="example/echo"))).job.id for _ in range(3)}
    first = list(await engine.jobs.list_jobs(ALICE, limit=2))
    rest = list(await engine.jobs.list_jobs(ALICE, limit=2, cursor=job_cursor(first[-1].id)))
    assert {job.id for job in first + rest} == ids and len(rest) == 1
    with pytest.raises(InvalidCursor):
        await engine.jobs.list_jobs(ALICE, cursor=job_cursor(uuid4()))
    assert (await engine.whoami(ALICE)).actor_id == "alice"


def _link_request(
    raw_path: bytes,
    query: bytes,
    root_path: str = "",
    *,
    path: str | None = None,
    app_root_path: str | None = None,
) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "http_version": "1.1",
        "scheme": "http",
        "server": ("test", 80),
        "headers": [(b"host", b"test")],
        "path": raw_path.decode("ascii") if path is None else path,
        "raw_path": raw_path,
        "query_string": query,
        "root_path": root_path,
    }
    if app_root_path is not None:  # a mount sets this; an unmounted --root-path does not
        scope["app_root_path"] = app_root_path
    return Request(scope)


def test_a_mounted_app_does_not_repeat_its_prefix() -> None:
    """A Starlette mount leaves the prefix on ``raw_path`` and sets ``root_path`` to the same prefix."""
    response = Response()
    link_next(
        _link_request(b"/engine/v1/clearinghouse/tenants/a%3Fb/actors", b"limit=1", root_path="/engine"),
        response,
        count=1,
        limit=1,
        cursor="CUR",
    )
    assert response.headers["Link"] == (
        '</engine/v1/clearinghouse/tenants/a%3Fb/actors?limit=1&cursor=CUR>; rel="next"'
    )


def test_a_mount_behind_a_stripped_proxy_prepends_the_proxy_prefix_once() -> None:
    """uvicorn ``--root-path /api`` forwarding into ``mount("/engine", app)``: ``root_path`` is
    ``/api/engine`` and ``app_root_path`` is ``/api``. Prepending ``root_path`` would repeat ``/engine``."""
    response = Response()
    link_next(
        _link_request(
            b"/engine/v1/clearinghouse/tenants/a%3Fb/actors",
            b"limit=1",
            root_path="/api/engine",
            path="/engine/v1/clearinghouse/tenants/a?b/actors",
            app_root_path="/api",
        ),
        response,
        count=1,
        limit=1,
        cursor="CUR",
    )
    assert response.headers["Link"] == (
        '</api/engine/v1/clearinghouse/tenants/a%3Fb/actors?limit=1&cursor=CUR>; rel="next"'
    )


def test_the_next_link_keeps_the_path_as_sent_and_adds_root_path() -> None:
    """The Link target is built from the still-encoded ``raw_path`` (with ``root_path`` in front), so a
    path parameter with ``?``, ``>`` or a non-latin-1 code point does not break the RFC 8288 URI or raise
    while the header is set (ISS-29)."""
    response = Response()
    link_next(
        _link_request(b"/v1/clearinghouse/tenants/a%3Fb/actors", b"limit=1", root_path="/api"),
        response,
        count=1,
        limit=1,
        cursor="CUR",
    )
    assert response.headers["Link"] == (
        '</api/v1/clearinghouse/tenants/a%3Fb/actors?limit=1&cursor=CUR>; rel="next"'
    )


def test_an_actors_cursor_of_two_longest_ids_is_one_the_next_request_accepts() -> None:
    from pydantic import TypeAdapter, ValidationError

    from livepeer_builder.contracts.common import CursorText
    from livepeer_builder.contracts.paging import ACTORS, decode

    # A C0 control is escaped as \u00XX (six bytes). A non-BMP character is four UTF-8 bytes, shorter.
    control = "\u0001" * 200
    token = actor_cursor(control, control)
    assert len(token) == 3235
    assert len(actor_cursor("\U0001f600" * 200, "\U0001f600" * 200)) < len(token)
    assert TypeAdapter(CursorText).validate_python(token) == token
    assert decode(ACTORS, token, 2) == (control, control)
    with pytest.raises(ValidationError):
        TypeAdapter(CursorText).validate_python("x" * 3236)


def test_a_short_page_has_no_next_link() -> None:
    response = Response()
    link_next(_link_request(b"/v1/jobs", b"limit=5"), response, count=3, limit=5, cursor="CUR")
    assert "Link" not in response.headers


@pytest.mark.parametrize("raw_path", ["absent", None])
def test_a_server_that_sends_no_raw_path_gets_the_path_percent_encoded(raw_path: str | None) -> None:
    """ASGI makes ``raw_path`` optional (review of #106): without it the link is built from ``path``,
    percent-encoded, and not a 500."""
    request = _link_request(
        b"/v1/clearinghouse/tenants/a%3Fb/actors", b"limit=1", path="/v1/clearinghouse/tenants/a?b/actors"
    )
    if raw_path == "absent":
        del request.scope["raw_path"]
    else:
        request.scope["raw_path"] = None
    response = Response()
    link_next(request, response, count=1, limit=1, cursor="CUR")
    assert (
        response.headers["Link"] == '</v1/clearinghouse/tenants/a%3Fb/actors?limit=1&cursor=CUR>; rel="next"'
    )


def test_a_prefix_a_proxy_stripped_is_percent_encoded() -> None:
    """Review of #332: ASGI gives ``root_path`` decoded. A proxy that stripped ``/東京`` made a header Starlette
    cannot write as Latin-1, a 500; for an async submit, after the job was queued."""
    request = _link_request(b"/v1/jobs", b"limit=1", root_path="/東京", path="/v1/jobs")
    response = Response()
    link_next(request, response, count=1, limit=1, cursor="CUR")
    assert response.headers["Link"] == '</%E6%9D%B1%E4%BA%AC/v1/jobs?limit=1&cursor=CUR>; rel="next"'


@pytest.mark.parametrize("root_path", ["/", "/api/"])
def test_a_root_path_that_ends_in_a_slash_names_no_other_host(root_path: str) -> None:
    """Review of #332: ``root_path="/"`` joined to ``/v1/jobs`` made ``//v1/jobs``, which a client reads as
    the host ``v1``. A trailing slash of the stripped prefix is dropped before the join."""
    request = _link_request(b"/v1/jobs", b"limit=1", root_path=root_path, path="/v1/jobs")
    response = Response()
    link_next(request, response, count=1, limit=1, cursor="CUR")
    expected = root_path.rstrip("/") + "/v1/jobs?limit=1&cursor=CUR"
    assert response.headers["Link"] == f'<{expected}>; rel="next"'
    assert not response.headers["Link"].startswith("<//")


@pytest.mark.parametrize(
    ("root_path", "expected"),
    [("/", "/v1/jobs"), ("/東京", "/%E6%9D%B1%E4%BA%AC/v1/jobs"), ("/a%20b", "/a%20b/v1/jobs")],
)
def test_a_root_the_server_already_put_in_the_path_is_kept_once_and_encoded(
    root_path: str, expected: str
) -> None:
    """Review of #332: uvicorn's ``--root-path`` is in ``path`` and ``raw_path`` too, as raw UTF-8 bytes. ``/``
    made ``//v1/jobs``, another host, and ``/東京`` raised while ``raw_path`` was decoded as ASCII."""
    raw = root_path.encode() + b"/v1/jobs"
    request = _link_request(raw, b"limit=1", root_path=root_path, path=root_path.rstrip("/") + "/v1/jobs")
    request.scope["path"] = root_path + "/v1/jobs" if root_path != "/" else "//v1/jobs"
    response = Response()
    link_next(request, response, count=1, limit=1, cursor="CUR")
    assert response.headers["Link"] == f'<{expected}?limit=1&cursor=CUR>; rel="next"'


def test_a_raw_path_byte_a_header_cannot_hold_is_escaped() -> None:
    """A space or a control byte in ``raw_path`` is escaped, as a byte above 0x7F is, and an escape stays."""
    request = _link_request(b"/v1/a b\x7f/%41/\xc3\xa9", b"limit=1", path="/v1/a b\x7f/A/\u00e9")
    response = Response()
    link_next(request, response, count=1, limit=1, cursor="CUR")
    assert response.headers["Link"] == '</v1/a%20b%7F/%41/%C3%A9?limit=1&cursor=CUR>; rel="next"'


def test_a_uri_delimiter_a_server_put_in_the_path_is_escaped() -> None:
    """Review of #332: uvicorn prepends its decoded ``--root-path``, so ``/team%231`` arrives as ``/team#1``. A
    literal ``#`` or ``?`` made the rest of the job's path a fragment or a query; they are escaped."""
    request = _link_request(b"/team#1?x/v1/jobs", b"limit=1", root_path="/team#1?x", path="/team#1?x/v1/jobs")
    response = Response()
    link_next(request, response, count=1, limit=1, cursor="CUR")
    assert response.headers["Link"] == '</team%231%3Fx/v1/jobs?limit=1&cursor=CUR>; rel="next"'


def test_only_what_a_path_may_hold_is_kept_as_it_is() -> None:
    """Review of #332: a backslash a server put in the path made browsers read the next segment as a host.
    Every byte RFC 3986 does not allow in a path is escaped; its own characters and existing escapes stay."""
    raw = b"/\\team.example/<a>\"b`{c}|^[d]/%41-._~!$&'()*+,;=:@/v1/jobs"
    request = _link_request(raw, b"limit=1", path="/v1/jobs")  # no root: the raw path is the public path
    response = Response()
    link_next(request, response, count=1, limit=1, cursor="CUR")
    kept = "/%5Cteam.example/%3Ca%3E%22b%60%7Bc%7D%7C%5E%5Bd%5D/%41-._~!$&'()*+,;=:@/v1/jobs"
    assert response.headers["Link"] == f'<{kept}?limit=1&cursor=CUR>; rel="next"'
