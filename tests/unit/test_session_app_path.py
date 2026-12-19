"""The path a session's app receives, read from the request as written (CodeQL review of #106)."""

import contextlib
import time

from starlette.requests import HTTPConnection

from livepeer_builder.errors import InvalidRequest
from livepeer_builder.http.sessions import to_the_app


def _connection(raw_path: bytes) -> HTTPConnection:
    return HTTPConnection(
        {
            "type": "http",
            "path": raw_path.decode("latin-1"),
            "raw_path": raw_path,
            "query_string": b"",
            "headers": [],
        }
    )


def test_the_path_after_app_is_passed_as_written() -> None:
    sid = "/v1/sessions/00000000-0000-0000-0000-000000000001/app"
    assert to_the_app(_connection(f"{sid}/status".encode()), "GET", b"").path == "/status"
    assert to_the_app(_connection(f"/engine{sid}/a/b%20c".encode()), "GET", b"").path == "/a/b%20c"
    assert to_the_app(_connection(sid.encode()), "GET", b"").path == "/"


def test_a_path_that_repeats_the_prefix_and_ends_badly_is_read_in_linear_time() -> None:
    """The pattern could backtrack once per repeat when a line break stopped ``.*`` short of the end."""
    raw = ("/v1/sessions/./app/" * 5_000 + "\n!").encode("latin-1")  # took about 3 s; 20 000 took 51 s
    began = time.perf_counter()
    with contextlib.suppress(
        InvalidRequest
    ):  # the app's path may refuse the line break: only the time counts
        to_the_app(_connection(raw), "GET", b"")
    assert time.perf_counter() - began < 0.5
