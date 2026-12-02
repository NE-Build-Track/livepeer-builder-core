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
    url = request.url.include_query_params(cursor=cursor)
    response.headers["Link"] = f'<{url.path}?{url.query}>; rel="next"'
