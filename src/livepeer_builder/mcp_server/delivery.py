"""Whether a tool's answer was sent, and which ``open_session`` calls may still tell a session's id.

A tool cannot know what became of its answer: the SDK writes it after the tool has returned, and a client
that has gone by then is noticed only by the ASGI server. So the gate watches each request (``Delivery``),
and ``open_session``, whose session is paid for until somebody closes it, asks it whether the answer that
names the session was sent.

The id may reach a client through another call too: a repeat of an ``operation_ref`` answers the session
while the first call still waits for the app. ``Openings`` counts the calls under one reference, and closes
the session when the last of them ended and none told its id.
"""

from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from livepeer_builder.contracts import ActorContext

Message = MutableMapping[str, Any]
DELIVERY_SCOPE_KEY = "livepeer_builder.delivery"


class Delivery:
    """One HTTP request's messages, passed on as they are. An answer counts as sent when the server took
    the body part that holds it and had not reported the client gone. What the network loses after that
    nobody here can see."""

    def __init__(self, receive: Callable[[], Awaitable[Message]], send: Callable[[Message], Awaitable[None]]):
        self._receive, self._send = receive, send
        self._closed = False  # the client has gone, or the request is over
        self._awaited: tuple[bytes, Callable[[bool], None]] | None = None

    async def receive(self) -> Message:
        message = await self._receive()
        if message["type"] == "http.disconnect":
            self.close()
        return message

    async def send(self, message: Message) -> None:
        await self._send(message)
        if self._awaited is not None and self._awaited[0] in message.get("body", b""):
            self._settle(True)

    def when_sent(self, text: str, settled: Callable[[bool], None]) -> None:
        """Call ``settled`` once: with True when an answer holding ``text`` was sent, with False when the
        request ends without it, which it may have done already."""
        self._awaited = (text.encode(), settled)
        if self._closed:
            self._settle(False)

    def close(self) -> None:
        self._closed = True
        self._settle(False)

    def _settle(self, sent: bool) -> None:
        awaited, self._awaited = self._awaited, None
        if awaited is not None:
            awaited[1](sent)


@dataclass(eq=False)
class Opening:
    """The ``open_session`` calls in progress under one ``operation_ref``."""

    actor: ActorContext
    operation_ref: str | None
    calls: int = 0
    opened: UUID | None = None  # the session one of them opened; a repeat's was opened before
    told: bool = False  # somebody has its id


class Openings:
    def __init__(self, abandon: Callable[[ActorContext, UUID], None]) -> None:
        self._abandon = abandon  # closes a session nobody was told of
        self._current: list[Opening] = []  # as many as there are open_session calls running, at most

    def join(self, actor: ActorContext, operation_ref: str | None) -> Opening:
        same = (
            each
            for each in self._current
            if operation_ref is not None
            and each.operation_ref == operation_ref
            and _is_same(each.actor, actor)
        )
        opening = next(same, None)
        if opening is None:
            opening = Opening(actor, operation_ref)
            self._current.append(opening)
        opening.calls += 1
        return opening

    def leave(self, opening: Opening, told: bool) -> None:
        """One call ended. ``told``: its answer, which names the session, was sent."""
        opening.told = opening.told or told
        opening.calls -= 1
        if opening.calls:
            return
        self._current.remove(opening)
        if opening.opened is not None and not opening.told:
            self._abandon(opening.actor, opening.opened)

    def used(self, actor: ActorContext, session_id: UUID) -> None:
        """The actor uses the session, so it has the id (``list_sessions`` shows it): it is not closed
        under that use."""
        for opening in self._current:
            if opening.opened == session_id and _is_same(opening.actor, actor):
                opening.told = True


def _is_same(one: ActorContext, other: ActorContext) -> bool:
    return (one.tenant_id, one.actor_id) == (other.tenant_id, other.actor_id)
