"""The path a session's app receives, read from the request as written (``http/sessions.app_path``; CodeQL
and Copilot reviews of #106)."""

import time
from urllib.parse import unquote

from starlette.requests import HTTPConnection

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


def test_what_the_route_matched_is_sent_escaped_again_when_no_end_of_the_path_decodes_to_it() -> None:
    """The slash before the app's path written as an escape, a server that decodes by another rule than
    ``unquote``, and a server that gives no ``raw_path`` (it is optional in ASGI)."""
    assert app_path(_connection(f"{SESSION}%2Fx/y%20z".encode(), "x/y z")) == "/x/y%20z"
    assert app_path(_connection(f"{SESSION}/caf%E9".encode(), "caf\u00e9")) == "/caf%C3%A9"  # read as Latin-1
    assert app_path(_connection(None, "a b/c?d")) == "/a%20b/c%3Fd"
    assert app_path(_connection(None, "")) == "/"


def test_a_long_path_is_read_in_linear_time_whether_or_not_an_end_of_it_matches() -> None:
    """Only the ends that begin in the route's own part are decoded. Decoding every end of a 64 KB path of
    escapes took 26 s when none matched (review of #106); the pattern this replaces took 3 s on 5 000
    repeats of its prefix before a line break."""
    escapes = "%41/" * 16_000 + "%41"
    began = time.perf_counter()
    assert app_path(_connection(f"{SESSION}/{escapes}".encode(), unquote(escapes))) == "/" + escapes
    no_match = app_path(_connection(f"{SESSION}%2F{escapes}".encode(), unquote(escapes)))
    assert no_match == "/" + unquote(escapes)
    repeats = ("/v1/sessions/./app/" * 5_000 + "\n!").encode("latin-1")
    app_path(_connection(SESSION.encode() + repeats, unquote(repeats.decode("latin-1"))[1:]))
    assert time.perf_counter() - began < 2
