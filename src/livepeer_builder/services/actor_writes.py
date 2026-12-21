"""Each admin command writes only its own actor columns, under a condition (#115, C4).

``top_up``, ``set_status``, ``revoke`` and ``rotate_payment_key`` read the actor, call the provider, then
write. They used to save the whole row from that read, so a command that finished in between was
overwritten: a rotation's new key by a pause, a pause by a rotation, a revoke by any of them. Now:

- a status command writes ``status`` and ``updated_at``;
- a key rotation writes ``api_key_id``, ``secret_ref``, ``credential_custody`` and ``updated_at``, and only
  over the key it began from: an actor holding another key got it from a rotation that finished first;
- a top-up moves ``exhausted`` to ``active`` and writes nothing else. It acts only on the allocation it
  began on (``begins_as``, ``began_as``; #158);
- no write applies to a ``revoked`` actor, or to an allocation other than the one the command acted on
  (one allotted after a revoke);
- allotment, the one command that writes the whole row, writes it only where the actor is as it read
  it: no row, or the ``revoked`` row it is replacing.

A store that has the conditional writes (``ActorCommandRepo``, as the packaged SQL store does) checks the
condition in the write itself. For a supplied store without them, the engine reads the actor again,
checks the same condition and saves the whole row with ``save_actor``: a command that lands between that
read and the save is still overwritten, which only the store's own write can prevent.

Two status commands write the same column, so no condition orders them: a pause and an activate at the
same moment could reach the provider in one order and the store in the other. A status command therefore
reads the provider's status back after its write and stores that (``status_read_back``, #158).
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import TypeAdapter

from livepeer_builder.contracts import (
    ActorAllocation,
    AllocationStatus,
    Allowance,
    CredentialCustody,
    OperationRecord,
    SecretRef,
)
from livepeer_builder.errors import OperationConflict, ProviderError, ProviderUnavailable
from livepeer_builder.protocols import ActorCommandRepo, ActorRepo, Clock
from livepeer_builder.utils import BODY_LIMIT

_LOG = logging.getLogger(__name__)
_ACTOR = TypeAdapter(ActorAllocation)
BEGAN_AS = "began_as"  # in a top-up's record: the actor as the top-up read it when it began, as JSON
# The statuses a status command sets, and so the only ones it stores from a read of the provider. The
# provider reports others: ``revoked`` is a revoke's to store, with the key it deletes, and ``exhausted``
# there is an allocation with nothing left, which the engine's record does not follow.
_SET_BY_A_COMMAND: tuple[AllocationStatus, ...] = ("active", "paused")
# How often one status command reads the provider back. One read settles a command alone, and each
# further one follows another command that was at the provider meanwhile.
_READ_BACKS = 3


class ActorWrites:
    """A command's write to the actor it read. ``None`` means the condition did not hold and nothing was
    written: the actor was revoked, or revoked and allotted again, since the command read it."""

    def __init__(self, store: ActorRepo, clock: Clock) -> None:
        self._store = store
        self._clock = clock

    async def status(
        self, actor: ActorAllocation, status: AllocationStatus, *, only_from: AllocationStatus | None = None
    ) -> ActorAllocation | None:
        """Write ``status``; with ``only_from``, only where that is the stored status."""
        if isinstance(self._store, ActorCommandRepo):
            return await self._store.set_actor_status(
                actor.tenant_id,
                actor.actor_id,
                actor.allocation_id,
                status,
                self._clock.now(),
                only_from=only_from,
            )
        current = await self._held(actor)
        if current is None or only_from not in (None, current.status):
            return None
        return await self._saved(current, {"status": status})

    async def status_read_back(
        self,
        actor: ActorAllocation,
        status: AllocationStatus,
        read: Callable[[str], Awaitable[Allowance]],
    ) -> ActorAllocation | None:
        """Write ``status``, which the provider has just taken, then store what the provider reports, and
        answer with the actor as stored when that is done.

        ``read`` reads the allocation at the provider. When it reports the other status a command sets,
        another status command reached the provider after this one: that status is stored and the
        provider read again, ``_READ_BACKS`` times at most. The write comes before the read, so two
        status commands that overlap end on the status of the one the provider took last. A read that
        fails, or reports a status no status command sets, leaves the record as written.

        The limit (docs/contracts/payments.md#allotment). A read is out of date once another command
        reaches the provider, and when it reports the other status, that is stored over whatever was
        written meanwhile, a finished command's status included. The next read puts that right, but
        what the last of the ``_READ_BACKS`` reads reports is stored and not read again. Five or more
        status commands on one actor that alternate can therefore leave the record the opposite of the
        provider's status, until the next status command. Closing it needs a version on the actor's
        row that this write is conditional on, which is not built.

        The answer is never one of this command's own writes. Another command can finish while a read of
        the provider is on its way back, and a read that reports the status this command stored last
        writes nothing over it: so the row is read once more at the end, and that row is the answer,
        with the status, the key and the secret reference it holds then. ``None`` when the actor was
        revoked, or revoked and allotted again, at any point since the command read it."""
        written = await self.status(actor, status)
        reads = 0
        while written is not None and reads < _READ_BACKS:
            reported = await _reported(actor, read)
            reads += 1
            if reported is None or reported == written.status:
                break
            written = await self.status(actor, reported)
        if written is None:
            return None
        return await self._held(actor)

    async def key(
        self,
        actor: ActorAllocation,
        api_key_id: str,
        secret_ref: SecretRef,
        *,
        credential_custody: CredentialCustody,
        only_from: str,
    ) -> ActorAllocation | None:
        """Point the actor at a new payment key, and record who holds its credential, only where it still
        holds the key ``only_from`` (the one the rotation began from) or holds the new key already. An
        actor that holds another key got it from a rotation that finished first: nothing is written, and
        the answer is the actor as stored, holding that key."""
        if isinstance(self._store, ActorCommandRepo):
            written = await self._store.set_actor_key(
                actor.tenant_id,
                actor.actor_id,
                actor.allocation_id,
                api_key_id,
                secret_ref,
                self._clock.now(),
                only_from,
                credential_custody=credential_custody,
            )
            return written or await self._held(actor)  # nothing written: read why
        current = await self._held(actor)
        if current is None or current.api_key_id not in (only_from, api_key_id):
            return current
        changes = {"api_key_id": api_key_id, "secret_ref": secret_ref}
        return await self._saved(current, changes | {"credential_custody": credential_custody})

    async def allotted(self, actor: ActorAllocation, *, replacing: ActorAllocation | None) -> bool:
        """Write a newly allotted actor's whole row, only where the actor is still as allotment read
        it: no row (``replacing`` is ``None``) or the ``revoked`` row ``replacing``. ``False`` means
        another command wrote the actor first and nothing was written."""
        if isinstance(self._store, ActorCommandRepo):
            allocation_id = replacing.allocation_id if replacing is not None else None
            return await self._store.allot_actor(actor, replacing=allocation_id)
        if await self._store.get_actor(actor.tenant_id, actor.actor_id) != replacing:
            return False
        await self._store.save_actor(actor)
        return True

    def revoked(self, actor: ActorAllocation) -> ActorAllocation:
        """The answer of a command whose actor no longer holds the allocation it acted on: ``actor`` as
        the command was given it, ``revoked`` now. Nothing is written: the stored row is another
        allocation's, allotted since, and is never the answer to this command."""
        return actor.model_copy(update={"status": "revoked", "updated_at": self._clock.now()})

    async def topped_up(
        self, actor: ActorAllocation, began: ActorAllocation | None = None
    ) -> ActorAllocation:
        """After a top-up: ``exhausted`` becomes ``active``. Any other status stays as it is stored, one
        another command wrote meanwhile included, and the answer is the actor as stored while it holds
        the allocation that was topped up. An actor revoked and allotted again meanwhile holds another,
        which got none of this money: the answer is then the actor the top-up began as, ``revoked``, and
        so it is when the actor has no row any more. ``began`` is that actor, as the record notes it: a
        resume may have read ``actor`` with a key rotated since, and the answer is the first run's
        (#204 review). Without it the answer is ``actor``."""
        activated = await self.status(actor, "active", only_from="exhausted")
        if activated is not None:
            return activated
        stored = await self._store.get_actor(actor.tenant_id, actor.actor_id)
        if stored is not None and stored.allocation_id == actor.allocation_id:
            return stored
        return self.revoked(began or actor)

    async def _held(self, actor: ActorAllocation) -> ActorAllocation | None:
        """The actor as stored now, when it still holds the allocation the command acted on and is not
        revoked: what a write is checked against without the store's conditional write, and what a status
        command answers with."""
        current = await self._store.get_actor(actor.tenant_id, actor.actor_id)
        if current is None or current.allocation_id != actor.allocation_id or current.status == "revoked":
            return None
        return current

    async def _saved(self, current: ActorAllocation, changes: dict[str, Any]) -> ActorAllocation:
        updated = current.model_copy(update=changes | {"updated_at": self._clock.now()})
        await self._store.save_actor(updated)
        return updated


def begins_as(actor: ActorAllocation) -> dict[str, str]:
    """What a top-up's record notes as it begins, before any provider call: the actor as the top-up read
    it. The allocation in it is the one the top-up acts on. The whole row is noted, since a resume can
    find the actor on another allocation, with this row gone from the store, and still answers with it."""
    return {BEGAN_AS: _ACTOR.dump_json(actor).decode()}


def _unfinished(held: OperationRecord | None) -> bool:
    return held is not None and held.state == "started" and held.command == "top_up"


def sends_nothing(held: OperationRecord | None, actor: ActorAllocation) -> bool:
    """Whether a repeat that finds ``held``, a top-up's record that has not finished, calls no provider:
    the record notes no actor, and is never resumed (``resumes``), or notes one on another allocation than
    ``actor`` holds now, and its resume answers with the noted actor. Such a repeat has no provider to
    wait for: one that cannot be made ready would only refuse it first (#204 review). A record that is
    finished or is another command's is not one."""
    if held is None or not _unfinished(held):
        return False
    return BEGAN_AS not in held.context or began_as(held).allocation_id != actor.allocation_id


def resumes(held: OperationRecord) -> None:
    """Refuse to resume a top-up whose record notes no actor: one a release before the note (#158) began
    and did not finish. It does not say which allocation the top-up was for, and its first run may have
    been applied. Begun again on the allocation the actor holds now, it could add the amount a second
    time, under an idempotency key the provider never saw, or to an allocation allotted since. The ledger
    asks before it takes the record over: nothing is sent or written, and the record stays ``started``.
    The allocation's total cannot settle it: it does not say which top-up made it (review of #349)."""
    if BEGAN_AS not in held.context:
        raise OperationConflict(
            held,
            f"operation_ref {held.operation_ref!r} is a top-up an earlier release began and did not "
            "finish. Its record does not say which allocation it was for, so it is not resumed: nothing "
            "was sent now. The allocation's total does not show whether its amount was added. Top up "
            "under a new operation_ref only once the payment provider's record of this top-up, or a "
            "total reconciled against every change since, shows that it was not; until then it stays "
            "unresolved (docs/contracts/payments.md, Allotment)",
        )


def began_as(record: OperationRecord) -> ActorAllocation:
    """The actor a top-up began as, from its record: every run notes it as the record begins, and a
    record without the note is never run (``resumes``)."""
    return _ACTOR.validate_json(record.context[BEGAN_AS])


async def _reported(
    actor: ActorAllocation, read: Callable[[str], Awaitable[Allowance]]
) -> AllocationStatus | None:
    """The status the provider reports for ``actor``'s allocation, when it is one a status command sets.
    ``None`` otherwise, and when the provider cannot be read: the command it follows is done, so the
    failure is logged and is not the command's."""
    try:
        status = (await read(actor.allocation_id)).status
    except (ProviderError, ProviderUnavailable) as error:
        _LOG.warning(
            "status stored without the provider's read-back",
            extra={
                "event": "payments.status_read_back_failed",
                "tenant_id": actor.tenant_id,
                "actor_id": actor.actor_id,
                "allocation_id": actor.allocation_id,
                "provider_status": error.status_code if isinstance(error, ProviderError) else None,
                "detail": str(error)[:BODY_LIMIT],
            },
        )
        return None
    return next((known for known in _SET_BY_A_COMMAND if known == status), None)
