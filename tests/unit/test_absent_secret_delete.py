"""#158: the delete of a secret reference that is not there is a cleanup that is finished.

A command deletes a secret and then writes: its record, or the actor. When that write fails, the repeat
deletes the same reference again, and the reference is gone by then. Every built-in store deletes an
absent reference silently, and ``SecretStore.delete`` now says so. A supplied store may still answer it
as its ``get`` does, with the engine's ``NotFound``: the command took that for its own answer, on every
repeat, and never finished. The engine now reads ``NotFound`` from ``delete`` as done, where a command
drops a copy (``PaymentKeys._drop``) and where a revoke forgets the actor's key
(``PaymentsService._forget``). Any other error of the store is still the command's answer.
"""

import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext, SecretRef
from livepeer_builder.errors import NotFound
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import FakeAllocationManager, FixedClock, MemorySecretStore
from tests.conftest import EngineFactory
from tests.unit.test_admin_repeats import allot_request
from tests.unit.test_replaced_secret_copy import loses_the_actor_write, record_row


class StrictVault(MemorySecretStore):
    """A supplied store that answers the delete of a reference it does not hold as its ``get`` answers
    it, with the engine's ``NotFound``, or with ``fails``, an error of its own, when a test sets one.
    ``absent`` lists those deletes."""

    def __init__(self, fails: Exception | None = None) -> None:
        super().__init__()
        self.absent: list[str] = []
        self.fails = fails

    async def delete(self, ref: SecretRef) -> None:
        if ref.ref not in self.values:
            self.absent.append(ref.ref)
            raise self.fails or NotFound("unknown secret reference")
        await super().delete(ref)


async def test_a_replaced_copy_that_is_already_deleted_does_not_stop_the_repeat_of_an_allotment(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resume stored a second key's secret, deleted the copy it replaced, and died at its write of
    the actor. The record still names that copy as replaced, so the repeat deletes it again. The store
    answered ``NotFound``, which was the repeat's answer, and the next repeat's: the record stayed
    ``started`` for good. The repeat now saves the actor."""
    vault = StrictVault()
    engine = await make_engine(supply=EngineSupply(secret_store=vault))
    loses_the_actor_write(store, monkeypatch, "allot_actor")
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    [copy_a] = vault.values
    await engine.payments.allot(admin, allot_request(ref="p-a"))
    await engine.payments.revoke(admin, "default", "alice")
    clock.advance(120)
    loses_the_actor_write(store, monkeypatch, "allot_actor")
    with pytest.raises(ConnectionError, match="the database went away"):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    [copy_b] = vault.values
    assert await record_row(store, "p-b") == ("started", {"new": copy_b, "replaced": copy_a})
    assert vault.absent == []

    clock.advance(120)
    again = await engine.payments.allot(admin, allot_request(ref="p-b"))

    assert vault.absent == [copy_a]  # deleted a second time, and that was no error
    assert again.secret_ref.ref == copy_b
    assert vault.values == {copy_b: manager.keys[again.api_key_id][1]}
    assert await record_row(store, "p-b") == ("done", {"new": copy_b, "replaced": copy_a})
    assert (await engine.payments.credential(alice)).token == manager.keys[again.api_key_id][1]


async def test_a_revoke_repeated_after_its_status_write_failed_finds_the_secret_gone_and_finishes(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoke deletes the actor's secret before it marks the actor revoked. When that write fails the
    actor is still active, and the repeat deletes the same reference: gone, and the revoke goes on."""
    vault = StrictVault()
    engine = await make_engine(supply=EngineSupply(secret_store=vault))
    allotted = await engine.payments.allot(admin, allot_request())
    loses_the_actor_write(store, monkeypatch, "set_actor_status")
    with pytest.raises(ConnectionError, match="the database went away"):
        await engine.payments.revoke(admin, "default", "alice")
    assert vault.values == {} and vault.absent == []
    assert (await engine.payments.get_actor(admin, "default", "alice")).status == "active"

    revoked = await engine.payments.revoke(admin, "default", "alice")

    assert revoked.status == "revoked" and vault.absent == [allotted.secret_ref.ref]
    assert vault.values == {}
    assert manager.allocations[allotted.allocation_id].status == "revoked"


async def test_a_rotation_resumed_after_its_record_was_not_closed_finds_the_old_secret_gone_and_finishes(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rotation did every step, the delete of the old key's secret included, and died as it closed
    its record. The resume is handed the same key, finds the actor holding it, and deletes the old
    secret again: gone, and the record is closed."""
    vault = StrictVault()
    engine = await make_engine(supply=EngineSupply(secret_store=vault))
    before = await engine.payments.allot(admin, allot_request())
    loses_the_actor_write(store, monkeypatch, "complete_operation")
    with pytest.raises(ConnectionError, match="the database went away"):
        await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    held = await engine.payments.get_actor(admin, "default", "alice")
    names = {"previous": before.secret_ref.ref, "new": held.secret_ref.ref}
    assert await record_row(store, "rotate-1") == ("started", names) and vault.absent == []

    clock.advance(120)
    rotated = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")

    assert rotated == held and vault.absent == [before.secret_ref.ref]
    assert vault.values == {held.secret_ref.ref: manager.keys[held.api_key_id][1]}
    assert await record_row(store, "rotate-1") == ("done", names)
    assert (await engine.payments.credential(alice)).token == manager.keys[held.api_key_id][1]


@pytest.mark.parametrize("command", ["a revoke", "a rotation"])
async def test_another_error_of_the_store_for_an_absent_reference_is_still_the_commands_answer(
    make_engine: EngineFactory,
    admin: ActorContext,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """Only ``NotFound`` says the reference is gone. A store that fails the same delete with an error
    of its own has not said so: the repeat answers with that error, the revoked actor stays active and
    the rotation's record stays ``started``."""
    vault = StrictVault(fails=PermissionError("the vault refused the delete"))
    engine = await make_engine(supply=EngineSupply(secret_store=vault))
    before = await engine.payments.allot(admin, allot_request())
    if command == "a revoke":
        loses_the_actor_write(store, monkeypatch, "set_actor_status")
        with pytest.raises(ConnectionError):
            await engine.payments.revoke(admin, "default", "alice")
        with pytest.raises(PermissionError, match="the vault refused the delete"):
            await engine.payments.revoke(admin, "default", "alice")
        assert (await engine.payments.get_actor(admin, "default", "alice")).status == "active"
    else:
        loses_the_actor_write(store, monkeypatch, "complete_operation")
        with pytest.raises(ConnectionError):
            await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
        held = await engine.payments.get_actor(admin, "default", "alice")
        clock.advance(120)
        with pytest.raises(PermissionError, match="the vault refused the delete"):
            await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
        names = {"previous": before.secret_ref.ref, "new": held.secret_ref.ref}
        assert await record_row(store, "rotate-1") == ("started", names)
    assert vault.absent == [before.secret_ref.ref]
