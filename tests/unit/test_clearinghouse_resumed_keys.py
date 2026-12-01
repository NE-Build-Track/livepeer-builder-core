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

from livepeer_builder.errors import NotFound
from tests.unit.payment_ports import Ports, open_ports
from tests.unit.test_clearinghouse_handed_keys import (
    a_whole_before_b_reaches_the_clearinghouse,
    allot,
    fail_the_call,
    later,
    live_keys,
    record_of,
    rotate,
    stored_key,
)
from tests.unit.test_replaced_secret_copy import secrets_named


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
