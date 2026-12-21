"""Opaque paging cursors (ISS-29, D72 point 3).

A list answers at most ``limit`` items, newest first by ``(created_at, id)`` (an actors list by tenant and
actor). A cursor names the last item of a page and the list it was written for; the next page is the
items after that one, so two items with the same ``created_at`` are neither skipped nor repeated. Only the
engine reads a cursor: a REST client passes it back as it was given, from the ``Link: rel="next"`` header;
an embedded caller writes the next one with ``job_cursor(page[-1].id)``, exported from the root.
``decode`` raises ``ValueError`` for one the engine did not write or wrote for another list;
``services/paging.py`` answers that as ``InvalidCursor``.
"""

import base64
import binascii
import json
from uuid import UUID

JOBS = "jobs"  # GET /v1/jobs: a job's id
COSTS = "costs"  # GET /v1/costs/projections: a job's id
ACTORS = "actors"  # the actors lists: a tenant's and an actor's id
SESSIONS = "sessions"  # GET /v1/sessions: a session's id (ISS-27)

# The most items one page holds, over REST and in-process alike (``services/paging.page_limit``).
MOST_JOBS = 500  # the jobs list, and the sessions list
MOST_COSTS = 25  # the cost projections
MOST_ACTORS = 1000  # an admin's actors list
MOST_USAGE_ROWS = 1000  # a tenant's payment records


def encode(kind: str, *key: str) -> str:
    # ``ensure_ascii=False``: a non-ASCII id is not written as ``\uXXXX`` first. A C0 control still is
    # (``\u00XX``, six bytes). Two stored ids of 200 such characters are 3235, which is ``CursorText``'s
    # bound (``contracts/common.py``). A non-BMP character is four UTF-8 bytes and encodes shorter.
    raw = json.dumps({"k": kind, "v": list(key)}, separators=(",", ":"), ensure_ascii=False).encode()
    return _text(raw)


def _text(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode(kind: str, cursor: str, size: int) -> tuple[str, ...]:
    """The key a cursor of ``kind`` names, ``size`` strings long.

    Only the text ``encode`` writes for that key is the cursor: the decoder drops a character outside its
    alphabet and the unused bits of the last one, and JSON reads the same key from other spacing, another
    order, a field of its own or an escaped character. Each of those read as the cursor it was made from,
    and continued after the same item (reviews of #106)."""
    try:
        raw = base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode("ascii"))
        data = json.loads(raw)
    except (binascii.Error, UnicodeError, RecursionError) as unreadable:
        raise ValueError("not a cursor") from unreadable
    key = data.get("v") if isinstance(data, dict) and data.get("k") == kind else None
    if not isinstance(key, list) or len(key) != size or not all(isinstance(part, str) for part in key):
        raise ValueError("not a cursor of this list")
    if encode(kind, *key) != cursor:
        raise ValueError("not a cursor the engine wrote")
    return tuple(key)


def job_cursor(job_id: UUID, kind: str = JOBS) -> str:
    return encode(kind, str(job_id))


def actor_cursor(tenant_id: str, actor_id: str) -> str:
    return encode(ACTORS, tenant_id, actor_id)
