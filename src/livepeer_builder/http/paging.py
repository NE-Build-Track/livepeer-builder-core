"""The ``Link: rel="next"`` header of a list page (ISS-29, D72 point 3).

A page that holds ``limit`` items may have more after it: its ``Link`` names the same list, with every
other parameter as the caller sent it and the ``cursor`` that continues after the page's last item. A page
with fewer items is the last, and has none. Only the engine reads a cursor (``contracts/paging.py``).
"""

from typing import Annotated

from fastapi import Query, Request, Response

from livepeer_builder.contracts.common import CursorText

QueryCursor = Annotated[
    CursorText | None,
    Query(description='The `cursor` of the page before\'s `Link: rel="next"` header; opaque.'),
]


def link_next(request: Request, response: Response, *, count: int, limit: int, cursor: str | None) -> None:
    if cursor is None or count < limit:
        return
    # The target keeps the path exactly as the client sent it: ``raw_path`` is still percent-encoded, so a
    # path parameter with ``?``, ``>`` or a code point above U+00FF does not break the RFC 8288 URI or
    # raise while the latin-1 header is set (``request.url.path`` is decoded and would do both).
    query = request.url.include_query_params(cursor=cursor).query
    response.headers["Link"] = f'<{_link_path(request)}?{query}>; rel="next"'


def _link_path(request: Request) -> str:
    """The path a ``Link`` target names, including a mount prefix once.

    A Starlette mount keeps the prefix on ``raw_path`` and also sets ``root_path`` to it, so prepending
    always would write ``/engine/engine/...``. Prepend only when ``raw_path`` does not already begin with
    ``root_path`` and a ``/`` (uvicorn ``--root-path``, where a proxy has stripped the prefix)."""
    raw_path = str(request.scope["raw_path"].decode("ascii"))
    root = request.scope.get("root_path") or ""
    root_path = root if isinstance(root, str) else ""
    if root_path and not raw_path.startswith(f"{root_path}/"):
        return f"{root_path}{raw_path}"
    return raw_path
