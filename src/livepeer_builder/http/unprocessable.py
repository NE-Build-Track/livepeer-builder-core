"""The 422 the engine's own API answers for a request it cannot read (#113, C3): an RFC 9457 problem with
code ``validation_failed`` whose ``errors`` member is the list FastAPI reports (ISS-29, D72).

FastAPI's 422 repeats the input it refused. A lone surrogate in that input (JSON's ``"\\ud800"``) cannot be
sent as UTF-8, so the 422 itself became a 500. This handler sends FastAPI's own list with such a character
written as the escape it came in as.

A ``NaN`` or an infinity in that input, which Python's JSON reader takes and JSON cannot write as a number,
made the 422 a 500 the same way (#158). It is written as a string of the token it came in as: ``"NaN"``,
``"Infinity"``, ``"-Infinity"``. The body stays JSON that every client reads.

A body sent as another type, or with none, is that input as bytes, and FastAPI decodes bytes as UTF-8: a
body that is not UTF-8 made the 422 a 500 too (review of #106). Such bytes are written with each byte
UTF-8 cannot read as its escape (``"\\x80"``).

A body sent as JSON that is not UTF-8 is no 422: FastAPI answers it 400 with a body of its own, as any body
it could not read. On a route of the engine that 400 is ``InvalidRequest``, a problem as every other error
(``unreadable_body``, which ``EngineRoute`` calls); an application's own route keeps FastAPI's answer.
"""

import json
import math
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException

from livepeer_builder.errors import InvalidRequest
from livepeer_builder.problems import PROBLEM_CONTENT_TYPE, problem

DETAIL = "the request is not valid: errors lists each field"
UNREADABLE = "the request body could not be read: a JSON body must be UTF-8"
_FASTAPI_UNREADABLE = "There was an error parsing the body"  # FastAPI's 400 for a body it could not read
_TOKENS = {"nan": "NaN", "inf": "Infinity", "-inf": "-Infinity"}  # Python's name for each: its JSON token
_BYTES = {bytes: lambda sent: sent.decode("utf-8", "backslashreplace")}


def _writable(value: Any) -> Any:
    """``value`` with each number JSON cannot write as a string of its token."""
    if isinstance(value, float) and not math.isfinite(value):
        return _TOKENS[str(value)]
    if isinstance(value, dict):
        return {key: _writable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_writable(item) for item in value]
    return value


def unreadable_body(exc: HTTPException) -> InvalidRequest | None:
    """``InvalidRequest`` for FastAPI's 400 for a body it could not read; ``None`` for any other."""
    if exc.status_code == 400 and exc.detail == _FASTAPI_UNREADABLE:
        return InvalidRequest(UNREADABLE)
    return None


def install_unprocessable_handler(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def _unprocessable(_: Request, exc: RequestValidationError) -> Response:
        errors = _writable(jsonable_encoder(exc.errors(), custom_encoder=_BYTES))
        refused = problem(422, "validation_failed", DETAIL, errors=errors)
        body = json.dumps(refused.body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return Response(body.encode("utf-8", "backslashreplace"), 422, media_type=PROBLEM_CONTENT_TYPE)
