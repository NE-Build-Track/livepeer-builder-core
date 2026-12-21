"""The path a session's app receives, read from the request as written (``http/sessions.app_path``; CodeQL
and Copilot reviews of #106)."""

import time
from urllib.parse import unquote

import pytest
from starlette.requests import HTTPConnection

from livepeer_builder.errors import InvalidRequest
from livepeer_builder.http.sessions import app_path, to_the_app

SESSION = "/v1/sessions/00000000-0000-0000-0000-000000000001/app"


def _connection(raw_path: bytes | None, matched: str) -> HTTPConnection:
    """A connection as the proxy route hands it over: ``matched`` is the route's decoded copy of the path
    after ``/app/``."""
    scope: dict[str, object] = {"type": "http", "query_string": b"", "headers": []}
    scope["path_params"] = {"path": matched}
    if raw_path is not None:
        scope["raw_path"] = raw_path
        scope["path"] = unquote(raw_path.decode("latin-1"))
    return HTTPConnection(scope)


def test_the_path_after_app_is_passed_as_written() -> None:
    assert to_the_app(_connection(f"{SESSION}/status".encode(), "status"), "GET", b"").path == "/status"
    mounted = _connection(f"/engine{SESSION}/a/b%20c".encode(), "a/b c")
    assert to_the_app(mounted, "GET", b"").path == "/a/b%20c"
    assert app_path(_connection(f"{SESSION}/".encode(), "")) == "/"
    assert app_path(_connection(f"{SESSION}/a/".encode(), "a/")) == "/a/"  # a trailing slash is the caller's


def test_an_escape_in_the_route_s_own_part_does_not_hide_where_the_app_s_path_begins() -> None:
    """Review of #106: ``/app`` was looked for in the text as written, and ``/%61pp`` is not that text."""
    for written in ("/v1/sessions/1/%61pp", "/%761/%73essions/1/app", "/%65ngine/v1/sessions/1/%61pp"):
        assert app_path(_connection(f"{written}/x/y%20z".encode(), "x/y z")) == "/x/y%20z"
    # the app's path may itself repeat the route's: the end the route matched is the one found
    again = _connection(f"{SESSION}/v1/sessions/2/app/x".encode(), "v1/sessions/2/app/x")
    assert app_path(again) == "/v1/sessions/2/app/x"
    assert app_path(_connection(f"{SESSION}/x/x".encode(), "x/x")) == "/x/x"


def test_a_path_no_end_of_which_decodes_to_what_the_route_matched_is_refused() -> None:
    """Review of #347. The slash before the app's path was written as an escape: an encoded separator, as
    one inside the app's path is. Or the server decoded the path by another rule than ``unquote``, and what
    the caller wrote cannot be told."""
    for raw, matched in (
        (f"{SESSION}%2Fa%2Fb", "a/b"),
        (f"{SESSION}%2Fa/b", "a/b"),
        (f"{SESSION}%2F", ""),
        (f"{SESSION}/caf%E9", "caf\u00e9"),  # read as Latin-1 by the server
    ):
        with pytest.raises(InvalidRequest, match="cannot be read from the path as written"):
            app_path(_connection(raw.encode(), matched))
        with pytest.raises(InvalidRequest, match="cannot be read from the path as written"):
            to_the_app(_connection(raw.encode(), matched), "GET", b"")


def test_a_server_that_gives_no_raw_path_has_what_the_route_matched_escaped_again() -> None:
    """``raw_path`` is optional in ASGI. Without it there is no written form, and no escape to lose."""
    assert app_path(_connection(None, "a b/c?d")) == "/a%20b/c%3Fd"
    assert app_path(_connection(None, "")) == "/"


def test_a_long_path_is_read_in_linear_time_whether_or_not_an_end_of_it_matches() -> None:
    """Only the ends that begin in the route's own part are decoded. Decoding every end of a 64 KB path of
    escapes took 26 s when none matched (review of #106); the pattern this replaces took 3 s on 5 000
    repeats of its prefix before a line break."""
    escapes = "%41/" * 16_000 + "%41"
    began = time.perf_counter()
    assert app_path(_connection(f"{SESSION}/{escapes}".encode(), unquote(escapes))) == "/" + escapes
    with pytest.raises(InvalidRequest):
        app_path(_connection(f"{SESSION}%2F{escapes}".encode(), unquote(escapes)))
    repeats = ("/v1/sessions/./app/" * 5_000 + "\n!").encode("latin-1")
    app_path(_connection(SESSION.encode() + repeats, unquote(repeats.decode("latin-1"))[1:]))
    assert time.perf_counter() - began < 2
