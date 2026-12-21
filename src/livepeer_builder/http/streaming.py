"""Streamed job responses (docs/contracts/engine.md#streaming, D37).

The response headers wait for the runner's first chunk, so any failure before it is an ordinary error
response (504 for a timeout, 502 for a runner error) with the job record, exactly like a buffered job.
After the first chunk, a failure aborts the connection: the body has no clean end, so a client or
proxy sees a cut-off transfer rather than a short but apparently complete body. The engine never
writes anything of its own into the stream, because it does not know the stream's format (D29).
A client that disconnects gives the runner the settle window (``JobStream.disconnected()``, D40).
"""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import Response
from fastapi.responses import StreamingResponse
from starlette.types import Message, Send

from livepeer_builder.api import JobStreamApi
from livepeer_builder.errors import JobFailed


class _Aborted(Exception):
    """The job failed after the first byte: end the response without its closing message."""


class _AbortableStreamingResponse(StreamingResponse):
    body_iterator: AsyncGenerator[bytes, None]

    def __init__(
        self,
        stream: JobStreamApi,
        body: AsyncGenerator[bytes, None],
        source: AsyncGenerator[bytes, None],
        **kwargs: Any,
    ) -> None:
        super().__init__(body, **kwargs)
        self._job_stream = stream
        self._source = source  # the job stream's iterator, which ``body`` reads

    async def stream_response(self, send: Send) -> None:
        start = {"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers}
        try:
            await self._send(send, start)  # guarded too: a disconnect before the headers settles (#113, C27)
            async for chunk in self.body_iterator:
                await self._send(send, {"type": "http.response.body", "body": chunk, "more_body": True})
        except _Aborted:
            return  # the server closes the connection; the job record says what happened
        finally:
            # A disconnect ends the job stream now, not at collection. Both are closed here: when the
            # headers could not be sent, ``body`` had not started, and closing it runs none of its code
            # (review of #106). Closing an iterator that has ended does nothing.
            await self.body_iterator.aclose()
            await self._source.aclose()
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _send(self, send: Send, message: Message) -> None:
        try:
            await send(message)
        except (Exception, asyncio.CancelledError):  # a 2.4 send raises; 2.3 is cancelled
            await self._job_stream.disconnected()  # settle, not the abandon of a closed iterator
            raise


async def stream_response(stream: JobStreamApi, headers: dict[str, str]) -> Response:
    """Wait for the first chunk (JobFailed before it propagates), then stream the rest. The runner's content
    type goes out as a header, unchanged: ``media_type`` would add a charset to a ``text/`` type (C27)."""
    headers = {"Content-Type": stream.content_type, **headers}
    chunks = stream.__aiter__()
    try:
        first = await chunks.__anext__()
    except StopAsyncIteration:  # the runner answered with an empty body
        return Response(b"", status_code=stream.status_code, headers=headers)

    async def body() -> AsyncGenerator[bytes, None]:  # ``chunks`` is closed by the response
        try:
            yield first
            async for chunk in chunks:
                yield chunk
        except JobFailed:
            raise _Aborted from None

    return _AbortableStreamingResponse(
        stream, body(), chunks, status_code=stream.status_code, headers=headers
    )
