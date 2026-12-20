"""The ``Link: rel="next"`` header of a list page (ISS-29, D72 point 3).

A page that holds ``limit`` items may have more after it: its ``Link`` names the same list, with every
other parameter as the caller sent it and the ``cursor`` that continues after the page's last item. A page
with fewer items is the last, and has none. Only the engine reads a cursor (``contracts/paging.py``).
"""

import string
from typing import Annotated
from urllib.parse import quote

from fastapi import Query, Request, Response

from livepeer_builder.contracts.common import CursorText

# What RFC 3986 lets a path hold as it is (unreserved, sub-delims, ":", "@", "/"), and "%" for its escapes.
_PATH_BYTES = frozenset(string.ascii_letters.encode() + string.digits.encode() + b"-._~!$&'()*+,;=:@/%")
_PATH_SAFE = "/:@!$&'()*+,;="  # what RFC 3986 lets a path segment hold as it is, besides letters and digits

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
    response.headers["Link"] = f'<{public_path(request)}?{query}>; rel="next"'


def public_path(request: Request) -> str:
    """The path the client addressed this request at, including a prefix a server stripped, once: what a
    ``Link`` target names, and where an async submit says its job is read (``http/job_handles.py``).

    Starlette's ``get_route_path`` compares ``path`` with ``root_path``. When ``path`` already begins
    with ``root_path`` (a mount the client addressed directly), ``raw_path`` is the public path and the
    link uses it alone. Otherwise a proxy stripped a prefix: a mount records that prefix as
    ``app_root_path`` and adds its own path onto ``root_path``, so prepending ``root_path`` would write
    the mount twice (``/api/engine`` + ``/engine/v1/...``). With no mount, the stripped prefix is
    ``root_path`` itself (uvicorn ``--root-path``)."""
    raw = request.scope.get("raw_path")  # optional in ASGI (review of #106): the decoded path, encoded again
    raw_path = _escaped(raw) if isinstance(raw, bytes) else quote(str(request.scope["path"]), safe=_PATH_SAFE)
    path = str(request.scope.get("path", raw_path))
    root = request.scope.get("root_path") or ""
    root_path = root if isinstance(root, str) else ""
    if root_path and (path == root_path or path.startswith(f"{root_path}/")):
        return _one_leading_slash(raw_path)
    if "app_root_path" in request.scope:
        prefix = request.scope["app_root_path"] or ""
        prefix = prefix if isinstance(prefix, str) else ""
    else:
        prefix = root_path
    # ``root_path`` and ``app_root_path`` are decoded, as ``path`` is: a prefix such as ``/東京`` is encoded
    # again, or the header cannot be written as Latin-1, a 500 after an async job was queued (review of #332).
    # A trailing slash is dropped: ``root_path="/"`` joined to ``/v1/jobs`` made ``//v1/jobs``, which a client
    # reads as the host ``v1`` (review of #332).
    return _one_leading_slash(f"{quote(prefix.rstrip('/'), safe=_PATH_SAFE)}{raw_path}")


def _escaped(raw: bytes) -> str:
    """``raw_path`` with only what RFC 3986 lets a path hold kept as it is, and its escapes: every other
    byte is escaped. uvicorn puts its decoded ``--root-path`` into it, as raw UTF-8, so it can hold what a
    request's own path never does: bytes above 0x7F, which raised; ``#`` and ``?``, which end a path; and
    ``\\``, which a browser reads as ``/`` (review of #332)."""
    return "".join(chr(byte) if byte in _PATH_BYTES else f"%{byte:02X}" for byte in raw)


def _one_leading_slash(path: str) -> str:
    """``//v1/jobs`` is a network-path reference to the host ``v1``: a server's root of ``/`` written into the
    path, or joined to it, must not make one (review of #332)."""
    return "/" + path.lstrip("/") if path.startswith("//") else path
