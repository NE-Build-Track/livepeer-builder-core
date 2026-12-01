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
from livepeer_builder.errors import NotFound
from tests.unit.payment_ports import Ports, open_ports
from tests.unit.test_clearinghouse_handed_keys import (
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


def delete_fails_for(ports: Ports, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The engine's secret store fails the delete of every reference in the set this returns."""
    assert ports.secrets is not None
    stuck: set[str] = set()
    delete = ports.secrets.delete

    async def sealed(ref: SecretRef) -> None:
        if ref.ref in stuck:
            raise ConnectionError("the vault is sealed")
        await delete(ref)

    monkeypatch.setattr(ports.secrets, "delete", sealed)
    return stuck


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
    stuck = delete_fails_for(ports, monkeypatch)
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
    assert stored(ports) == {held.secret_ref.ref: taken} and live_keys(ports) == {taken}
    assert await named(ports, "rotate-1") == ("done", names)
    assert await stored_key(ports) == taken and ports.provider.calls.count("create_key") == 2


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
