"""#158 (review of #203): the secrets a rotation's record notes, at an engine that is handed its keys by
a payment clearinghouse.

A clearinghouse keeps one key for an allocation: its rotation ends the key before it in the same
command, and it hands the new key over once (``OneKeyPerAllocation``). So the order of an engine's own
steps decides whether the actor can pay while a rotation is left unfinished, and a secret the engine
keeps for an ended key is one nothing will ever read.

The engine's secret store here is the harness's own (``Ports.secrets``); a test makes its ``delete``
fail for the references it names.
"""

from collections.abc import AsyncIterator

import pytest

from livepeer_builder.contracts import SecretRef
from livepeer_builder.errors import AlreadyAllotted, NotFound, NotProvisioned, ProviderError
from tests.unit.payment_ports import CLEARINGHOUSE_URL, Ports, open_ports
from tests.unit.test_clearinghouse_handed_keys import (
    ALLOCATION,
    a_whole_before_b_reaches_the_clearinghouse,
    allot,
    fail_the_call,
    later,
    live_keys,
    lose_once,
    record_of,
    rotate,
    stored_key,
)
from tests.unit.test_replaced_secret_copy import secrets_named

ANOTHER_ENGINE = "another-engine"  # LPB_ENGINE_ID after it was changed


@pytest.fixture
async def ports() -> AsyncIterator[Ports]:
    async with open_ports("remote") as opened:
        yield opened


async def named(ports: Ports, ref: str) -> tuple[str, dict[str, str]]:
    """The state of the record of ``ref`` and every secret it names."""
    held = await record_of(ports, ref)
    assert held is not None
    return held.state, secrets_named(held.context)


def stored(ports: Ports) -> dict[str, str]:
    """Everything in the engine's own secret store."""
    assert ports.secrets is not None
    return dict(ports.secrets.values)


def delete_fails_for(ports: Ports, monkeypatch: pytest.MonkeyPatch) -> tuple[set[str], list[str]]:
    """The engine's secret store fails the delete of every reference in the set this returns, and
    lists each delete it made in the list."""
    assert ports.secrets is not None
    stuck: set[str] = set()
    deleted: list[str] = []
    delete = ports.secrets.delete

    async def sealed(ref: SecretRef) -> None:
        if ref.ref in stuck:
            raise ConnectionError("the vault is sealed")
        deleted.append(ref.ref)
        await delete(ref)

    monkeypatch.setattr(ports.secrets, "delete", sealed)
    return stuck, deleted


def under_another_engine_id(ports: Ports) -> None:
    """The enterprise's engine as it runs after ``LPB_ENGINE_ID`` was changed: every command it sends
    the clearinghouse from now on is a new one there."""
    ports.engine.payments._engine_id = ANOTHER_ENGINE


# -- a rotation resumed under another LPB_ENGINE_ID: the actor is pointed before anything is deleted ------


async def test_a_resumed_rotation_whose_delete_fails_has_pointed_the_actor_at_the_live_key(
    ports: Ports, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run was handed a second key, stored it and died at its write of the actor: the
    clearinghouse has ended the first key, which the actor still holds. The resume, under another
    ``LPB_ENGINE_ID``, is a new rotation there: a third key, and the second is ended. The engine noted
    the third key's secret and deleted the second's before it pointed the actor, so when that delete
    failed the actor was left on the first key and could not pay, with the live key's secret stored
    beside it (review of #203). The actor is pointed first now: the delete fails, the command answers
    with the store's error, and the actor pays. The repeat, once the store deletes again, asks the
    clearinghouse nothing, deletes what is left and ends ``done``."""
    first = await allot(ports)
    old = await stored_key(ports)
    lose_once(monkeypatch, ports.engine.store, "set_actor_key")
    with pytest.raises(ConnectionError):
        await rotate(ports, "rotate-1")
    [copy_2] = set(stored(ports)) - {first.secret_ref.ref}
    assert await named(ports, "rotate-1") == ("started", {"previous": first.secret_ref.ref, "new": copy_2})
    assert await stored_key(ports) == old and await ports.pays_for(old) is None  # ended there

    under_another_engine_id(ports)
    stuck, deleted = delete_fails_for(ports, monkeypatch)
    stuck.add(copy_2)
    later(ports)
    with pytest.raises(ConnectionError, match="the vault is sealed"):
        await rotate(ports, "rotate-1")

    [taken] = live_keys(ports)
    assert await stored_key(ports) == taken and await ports.pays_for(taken) == first.allocation_id
    held = await ports.engine.store.get_actor(ports.tenant_id, "alice")
    assert held is not None
    names = {"previous": first.secret_ref.ref, "new": held.secret_ref.ref, "replaced": copy_2}
    assert await named(ports, "rotate-1") == ("started", names)
    assert set(stored(ports)) == set(names.values())
    assert ports.provider.calls.count("create_key") == 2

    stuck.clear()
    later(ports)
    sent = len(ports.requests)
    rotated = await rotate(ports, "rotate-1")

    assert rotated == held and len(ports.requests) == sent  # finished from the engine's own copy
    assert deleted == [copy_2, first.secret_ref.ref]
    assert stored(ports) == {held.secret_ref.ref: taken} and live_keys(ports) == {taken}
    assert await named(ports, "rotate-1") == ("done", names)
    assert await stored_key(ports) == taken and ports.provider.calls.count("create_key") == 2


# -- what a resume under another LPB_ENGINE_ID comes to, by where the first run stopped -------------------
#
# docs/contracts/payments.md, "A resume under another engine id": the clearinghouse column of its table.
# The reference the engine sends the clearinghouse is built from its id, so the resume is a new command
# there, which the clearinghouse judges by its own record of the actor.


async def test_an_allotment_resumed_under_another_engine_id_before_the_actor_was_saved_is_refused_there(
    ports: Ports, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run was handed the key, stored it and died before it saved the actor. To the
    clearinghouse the resume is a second allotment of an actor that has one: 409, and nothing is
    applied. No second allocation, no actor record here, and the record stays ``started`` naming the
    stored secret of a key that is live and that no actor points at. Every later resume is the same.
    The way out is a lost allotment's: the tenant's admin revokes the allocation at the clearinghouse,
    the engine allots again under a new reference, and the first reference's repeat is then refused
    as already allotted, which deletes the secret it stored and frees the reference."""
    lose_once(monkeypatch, ports.engine.store, "allot_actor")
    with pytest.raises(ConnectionError):
        await allot(ports)
    [copy] = stored(ports)
    under_another_engine_id(ports)
    for _ in range(2):
        later(ports)
        with pytest.raises(ProviderError, match=r"already has an allocation .*top it up instead") as refused:
            await allot(ports)
        assert refused.value.status_code == 409

    [taken] = live_keys(ports)
    assert len(ports.provider.allocations) == 1 and ports.provider.unallocated(ports.tenant_id) == 95
    assert await ports.engine.store.get_actor(ports.tenant_id, "alice") is None
    assert stored(ports) == {copy: taken}
    assert await named(ports, "allot-alice") == ("started", {"new": copy})
    with pytest.raises(NotProvisioned):
        await stored_key(ports)

    assert ports.wire is not None
    revoke = f"{CLEARINGHOUSE_URL}/v1/clearinghouse{ALLOCATION}/revoke"  # the tenant's own route
    answer = await ports.wire._client.post(revoke, headers={"Authorization": f"Bearer {ports.token}"})
    assert answer.status_code == 200 and answer.json()["status"] == "revoked"
    anew = await allot(ports, ref="allot-alice-again")
    later(ports)
    with pytest.raises(AlreadyAllotted):
        await allot(ports)

    [taken] = live_keys(ports)
    assert stored(ports) == {anew.secret_ref.ref: taken} and await stored_key(ports) == taken
    assert await record_of(ports, "allot-alice") is None
    assert ports.provider.unallocated(ports.tenant_id) == 95


async def test_an_allotment_resumed_under_another_engine_id_after_the_actor_was_saved_sends_nothing(
    ports: Ports, monkeypatch: pytest.MonkeyPatch
) -> None:
    lose_once(monkeypatch, ports.engine.store, "complete_operation")
    with pytest.raises(ConnectionError):
        await allot(ports)
    saved = await ports.engine.store.get_actor(ports.tenant_id, "alice")
    assert saved is not None
    under_another_engine_id(ports)
    later(ports)
    sent = len(ports.requests)

    assert await allot(ports) == saved

    [taken] = live_keys(ports)
    assert len(ports.requests) == sent and len(ports.provider.allocations) == 1
    assert stored(ports) == {saved.secret_ref.ref: taken} and await stored_key(ports) == taken
    assert await named(ports, "allot-alice") == ("done", {"new": saved.secret_ref.ref})


async def test_a_rotation_resumed_under_another_engine_id_before_the_actor_was_pointed_keeps_a_third_key(
    ports: Ports, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resume is a second rotation at the clearinghouse, which ends the first run's key as it
    mints a third. The engine points the actor at the third and deletes the first run's secret."""
    first = await allot(ports)
    lose_once(monkeypatch, ports.engine.store, "set_actor_key")
    with pytest.raises(ConnectionError):
        await rotate(ports, "rotate-1")
    [copy_2] = set(stored(ports)) - {first.secret_ref.ref}
    under_another_engine_id(ports)
    later(ports)

    rotated = await rotate(ports, "rotate-1")

    [taken] = live_keys(ports)
    assert await stored_key(ports) == taken and await ports.pays_for(taken) == first.allocation_id
    assert stored(ports) == {rotated.secret_ref.ref: taken}
    names = {"previous": first.secret_ref.ref, "new": rotated.secret_ref.ref, "replaced": copy_2}
    assert await named(ports, "rotate-1") == ("done", names)
    assert ports.provider.calls.count("create_key") == 2 and len(ports.provider.keys) == 3


async def test_a_rotation_resumed_under_another_engine_id_after_the_actor_was_pointed_replaces_its_key(
    ports: Ports, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run pointed the actor at its key and died before it deleted the old key's secret. The
    resume is a second rotation at the clearinghouse: the key the actor paid with is ended, and a third
    is handed over. The engine asks which key the allocation takes, points the actor at the third over
    the ended one, and only then deletes: when the delete of the ended key's secret fails, the actor
    already pays with the third key. The repeat sends nothing and deletes what is left."""
    first = await allot(ports)
    assert ports.secrets is not None
    lose_once(monkeypatch, ports.secrets, "delete")  # the first run's last step
    with pytest.raises(ConnectionError):
        await rotate(ports, "rotate-1")
    paid_with = await stored_key(ports)
    [copy_2] = set(stored(ports)) - {first.secret_ref.ref}
    assert await ports.pays_for(paid_with) == first.allocation_id

    under_another_engine_id(ports)
    stuck, deleted = delete_fails_for(ports, monkeypatch)
    stuck.add(copy_2)
    later(ports)
    with pytest.raises(ConnectionError, match="the vault is sealed"):
        await rotate(ports, "rotate-1")

    [taken] = live_keys(ports)
    assert taken != paid_with and await ports.pays_for(paid_with) is None
    assert await stored_key(ports) == taken and await ports.pays_for(taken) == first.allocation_id
    held = await ports.engine.store.get_actor(ports.tenant_id, "alice")
    assert held is not None
    names = {
        "previous": first.secret_ref.ref,
        "new": held.secret_ref.ref,
        "replaced": copy_2,
        "superseded": copy_2,
    }
    assert await named(ports, "rotate-1") == ("started", names)
    assert set(stored(ports)) == set(names.values())

    stuck.clear()
    later(ports)
    sent = len(ports.requests)
    assert await rotate(ports, "rotate-1") == held

    assert len(ports.requests) == sent and ports.provider.calls.count("create_key") == 2
    assert stored(ports) == {held.secret_ref.ref: taken} and live_keys(ports) == {taken}
    assert await named(ports, "rotate-1") == ("done", names)
    assert deleted == [copy_2, first.secret_ref.ref]  # each once, though the record names one twice


# -- a rotation refused because the actor was revoked and allotted again ----------------------------------


async def test_a_refused_rotation_deletes_the_secret_of_the_ended_key_it_wrote_over(
    ports: Ports, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rotation B wrote its key over rotation A's, which the clearinghouse had ended, and died before
    it deleted A's secret: its record notes that secret (``superseded_secret_ref``). The actor is then
    revoked and allotted again, and B's resume is refused. A's secret stayed in the engine's store,
    named by a record no resume finishes. The refusal deletes it now."""
    first = await allot(ports)
    a_whole_before_b_reaches_the_clearinghouse(ports, monkeypatch)
    assert ports.secrets is not None
    fail_the_call(monkeypatch, ports.secrets, "delete", 2)  # A forgets the first key; B, the key it replaced
    with pytest.raises(ConnectionError):
        await rotate(ports, "r-b")
    held = await ports.engine.store.get_actor(ports.tenant_id, "alice")
    assert held is not None
    [superseded] = set(stored(ports)) - {held.secret_ref.ref}
    names = {"previous": first.secret_ref.ref, "new": held.secret_ref.ref, "superseded": superseded}
    assert await named(ports, "r-b") == ("started", names)

    await ports.engine.payments.revoke(ports.admin, ports.tenant_id, "alice")
    again = await allot(ports, ref="allot-again")
    assert set(stored(ports)) == {superseded, again.secret_ref.ref}
    later(ports)
    with pytest.raises(NotFound, match="revoked and allotted again"):
        await rotate(ports, "r-b")

    [taken] = live_keys(ports)
    assert stored(ports) == {again.secret_ref.ref: taken} and await stored_key(ports) == taken
    assert await named(ports, "r-b") == ("started", names)
