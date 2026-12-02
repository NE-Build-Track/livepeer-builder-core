"""#158: a status command stores the status the provider reports after it, not only the one it asked for.

``set_status`` sets the status at the provider, then stores it. Two of them at the same moment, a pause
and an activate, could reach the provider in one order and the store in the other, and the stored status
ended the opposite of the provider's. After its write, a status command now reads the allocation back at
the provider, and when the provider reports the other of the two statuses, it stores that and reads again,
three reads at most. Two commands that overlap therefore end on the status of the one the provider took
last. What the third read reports is stored and not read again: that is the limit the contract states,
which one test here pins.

The command answers with the actor's row as it is stored when the command ends, read once more after the
last read of the provider: a command that finished while that read was on its way back (a revoke, a
rotation, another status command) is in the answer, or is the 404 of an actor with no allocation.

``tests/unit/test_payment_port_suite.py`` plays the two commands against the provider itself and through
a clearinghouse. Here: what the read-back does with each thing a provider can answer.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorAllocation, ActorContext, Allowance
from livepeer_builder.errors import NotFound, ProviderError, ProviderUnavailable
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import FakeAllocationManager
from tests.conftest import EngineFactory
from tests.unit.test_actor_writes import Command, Desk, _WholeRowStore, allot_request, during


@pytest.fixture
async def desk(make_engine: EngineFactory, admin: ActorContext) -> Desk:
    return Desk(await make_engine(), admin)


@pytest.fixture(params=["the SQL store", "a store without the column writes"])
async def either_desk(
    request: pytest.FixtureRequest, make_engine: EngineFactory, store: SqlStore, admin: ActorContext
) -> Desk:
    """The same commands over the packaged store, whose writes carry their condition, and over a supplied
    store that has only ``save_actor``, where the engine checks the condition itself."""
    if request.param == "the SQL store":
        return Desk(await make_engine(), admin)
    supplied = _WholeRowStore(store)
    return Desk(await make_engine(supply=EngineSupply(store=supplied)), admin)  # type: ignore[arg-type]


async def allotted(desk: Desk) -> ActorAllocation:
    return await desk.payments.allot(desk.admin, allot_request())


async def stored(desk: Desk) -> ActorAllocation:
    return await desk.payments.get_actor(desk.admin, "default", "alice")


def since(manager: FakeAllocationManager) -> list[str]:
    """Forget the provider calls made so far, and answer the list the next ones are added to."""
    manager.calls.clear()
    return manager.calls


async def test_a_status_command_reads_the_provider_once_after_its_write(
    desk: Desk, manager: FakeAllocationManager
) -> None:
    """The ordinary command: the provider reports the status it was sent, and nothing more is done."""
    await allotted(desk)
    calls = since(manager)
    paused = await desk.pause()
    assert calls == ["set_allocation_status", "read_allocation"]
    assert paused.status == "paused" and await stored(desk) == paused
    active = await desk.activate()
    assert calls == ["set_allocation_status", "read_allocation"] * 2
    assert active.status == "active" and await stored(desk) == active


async def test_a_read_that_went_stale_before_the_command_ended_does_not_put_the_old_status_back(
    desk: Desk, manager: FakeAllocationManager
) -> None:
    """A read of the provider is only good until the next command. A pause that read ``paused`` and was
    then held up, while an activate ran to its end, must not store what it read: the write comes
    before the read, so the pause has nothing left to write, and the activate's status stays. The
    pause answers with the row as it is stored by then, ``active``, and not with what it wrote."""
    await allotted(desk)
    during(manager, "read_allocation", desk.activate)
    answer = await desk.pause()
    assert manager.allocations[answer.allocation_id].status == "active"
    assert (await stored(desk)).status == "active"
    assert answer == await stored(desk)


@pytest.mark.parametrize(
    "failure",
    [ProviderUnavailable("Batteries unreachable"), ProviderError(500, "boom"), ProviderError(404, "gone")],
    ids=["unreachable", "500", "404"],
)
async def test_a_provider_that_cannot_be_read_back_leaves_the_status_the_command_set(
    desk: Desk, manager: FakeAllocationManager, failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """The provider took the status, so the command is done and answers as it did before there was a
    read-back. The failed read is logged, and is not tried again."""
    await allotted(desk)
    manager.fail_once("read_allocation", failure)
    caplog.set_level(logging.WARNING)
    calls = since(manager)
    paused = await desk.pause()
    assert paused.status == "paused" and await stored(desk) == paused
    assert calls == ["set_allocation_status", "read_allocation"]
    [logged] = [entry for entry in caplog.records if hasattr(entry, "event")]
    assert logged.event == "payments.status_read_back_failed"  # type: ignore[attr-defined]
    assert (logged.actor_id, logged.allocation_id) == ("alice", paused.allocation_id)  # type: ignore[attr-defined]


@pytest.mark.parametrize("reported", ["exhausted", "revoked", "closed", ""])
async def test_only_the_two_statuses_a_command_sets_are_stored_from_the_read_back(
    desk: Desk, manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch, reported: str
) -> None:
    """The provider also reports ``exhausted`` (the allocation has nothing left) and ``revoked``. Neither
    is a status command's to store: a revoke stores ``revoked`` and deletes the key, and the engine's
    ``exhausted`` is an allocation allotted with nothing. The status the command set stays."""
    allocation = await allotted(desk)
    read = manager.read_allocation

    async def reports(allocation_id: str) -> Allowance:
        return (await read(allocation_id)).model_copy(update={"status": reported})

    monkeypatch.setattr(manager, "read_allocation", reports)
    paused = await desk.pause()
    assert paused.status == "paused" and await stored(desk) == paused
    assert manager.calls.count("read_allocation") == 1 and allocation.status == "active"


async def test_a_provider_that_reports_the_other_status_each_time_is_read_three_times_at_most(
    desk: Desk, manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each read that reports the other status is stored and read again, since another command was at
    the provider meanwhile. Three reads, then the command answers with what it stored last."""
    await allotted(desk)
    read = manager.read_allocation

    async def the_other(allocation_id: str) -> Allowance:
        allowance = await read(allocation_id)
        held = (await stored(desk)).status
        return allowance.model_copy(update={"status": "active" if held == "paused" else "paused"})

    monkeypatch.setattr(manager, "read_allocation", the_other)
    calls = since(manager)
    answer = await desk.pause()
    assert calls.count("set_allocation_status") == 1 and calls.count("read_allocation") == 3
    assert answer == await stored(desk)
    assert answer.status == "active"  # paused, then the three reads' active, paused and active


async def test_a_status_command_overtaken_by_a_revoke_is_not_read_back(
    desk: Desk, manager: FakeAllocationManager
) -> None:
    """The actor stays revoked and the command answers 404, as before: there is nothing to settle."""
    await allotted(desk)
    during(manager, "set_allocation_status", desk.revoke)
    calls = since(manager)
    with pytest.raises(NotFound):
        await desk.pause()
    assert "read_allocation" not in calls and (await stored(desk)).status == "revoked"


async def test_three_status_commands_at_the_same_moment_still_end_on_the_providers_status(
    desk: Desk, manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pause is held up after the provider took it. An activate overtakes it and is held up after its
    own read, and a second pause then runs to its end. The provider ended ``paused``. The first pause
    writes ``paused`` and the activate, which read ``active`` before the second pause, has stored
    nothing since: each record write here is followed by a read, and the last one found what it wrote."""
    allocation = await allotted(desk)
    taken, first_may_end, read_once, activate_may_end = (asyncio.Event() for _ in range(4))
    set_status, read = manager.set_allocation_status, manager.read_allocation

    async def held_up(allocation_id: str, status: str) -> None:
        await set_status(allocation_id, status)
        if not taken.is_set():
            taken.set()
            await first_may_end.wait()

    async def held_after(allocation_id: str) -> Allowance:
        allowance = await read(allocation_id)
        if not read_once.is_set():
            read_once.set()
            await activate_may_end.wait()
        return allowance

    monkeypatch.setattr(manager, "set_allocation_status", held_up)
    monkeypatch.setattr(manager, "read_allocation", held_after)
    first = asyncio.ensure_future(desk.pause())
    await taken.wait()
    activate = asyncio.ensure_future(desk.activate())
    await asyncio.wait_for(read_once.wait(), 5)
    await desk.pause()
    first_may_end.set()
    await first
    activate_may_end.set()
    await activate
    assert manager.allocations[allocation.allocation_id].status == "paused"
    assert (await stored(desk)).status == "paused"


async def test_the_stated_limit_five_interleaved_status_commands_end_stored_active_with_the_provider_paused(
    either_desk: Desk, manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit the contract states, pinned here, and not wanted behaviour
    (docs/contracts/payments.md#allotment, "Two status commands at the same moment").

    A pause reads the provider three times at most, and what its third read reports is stored and not
    read again. Here a whole other status command runs before each of its reads (an activate, a pause,
    an activate), so each read reports the other status than the pause stored last, and one more whole
    pause runs after the third read sampled the provider and before the pause sees that sample. The
    pause then stores ``active`` over the last pause, which had finished. All five commands succeed,
    and every status is the fake provider's own: the record says ``active`` and the provider
    ``paused``, until the next status command reads the provider back.

    Closing it needs a version on the actor's row that this last write is conditional on, so that a
    read's status is written only while no other command has written the row since the provider was
    read. That is a migration and a change for supplied stores, and it is not built. When it is, this
    test changes: the record ends ``paused``."""
    desk = either_desk
    allocation = await allotted(desk)
    read = manager.read_allocation
    before_each_read = [desk.activate, desk.pause, desk.activate]
    others: list[ActorAllocation] = []
    in_another_command = False

    async def another(command: Callable[[], Awaitable[ActorAllocation]]) -> None:
        nonlocal in_another_command
        in_another_command = True
        others.append(await command())
        in_another_command = False

    async def interleaved(allocation_id: str) -> Allowance:
        if in_another_command:  # a read one of the other four makes for itself
            return await read(allocation_id)
        await another(before_each_read.pop(0))
        sampled = await read(allocation_id)
        if not before_each_read:  # the third read: on its way back while the last pause runs to its end
            await another(desk.pause)
        return sampled

    monkeypatch.setattr(manager, "read_allocation", interleaved)
    calls = since(manager)
    answer = await desk.pause()
    assert [other.status for other in others] == ["active", "paused", "active", "paused"]
    assert calls.count("set_allocation_status") == 5 and calls.count("read_allocation") == 3 + 4
    assert manager.allocations[allocation.allocation_id].status == "paused"
    assert (await stored(desk)).status == "active"
    assert answer == await stored(desk)  # 200, with the row as stored: nothing tells the caller


# -- a command that finishes while the last read of the provider is on its way back ----------------------

# What the provider answers a pause's reads with, in turn, for each way the command stops reading. A
# status is reported in place of the allocation's own, and an error is raised.
EXITS: dict[str, list[str | Exception]] = {
    "settled at once": ["paused"],
    "the read failed": [ProviderUnavailable("Batteries unreachable")],
    "the provider reported another status": ["exhausted"],
    "overtaken, then settled": ["active", "active"],
    "three reads used up": ["active", "paused", "active"],
}


def meanwhile(
    manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch, exit_: str, other: Command
) -> None:
    """The provider answers the next command's reads as ``EXITS[exit_]`` says, and ``other`` runs to its
    end after the provider answered the last of them and before the command sees that answer."""
    read, left = manager.read_allocation, list(EXITS[exit_])

    async def answered(allocation_id: str) -> Allowance:
        allowance = await read(allocation_id)
        if not left:  # a read ``other`` makes for itself
            return allowance
        answer = left.pop(0)
        if not left:
            await other()
        if isinstance(answer, Exception):
            raise answer
        return allowance.model_copy(update={"status": answer})

    monkeypatch.setattr(manager, "read_allocation", answered)


@pytest.mark.parametrize("exit_", list(EXITS))
async def test_a_revoke_that_finished_during_the_last_read_is_the_404_of_a_revoked_actor(
    either_desk: Desk, manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch, exit_: str
) -> None:
    """The command had written ``paused`` and answered with that write: 200, the paused actor and the
    reference of a secret the revoke had deleted, for a row that says ``revoked``."""
    desk = either_desk
    await allotted(desk)
    meanwhile(manager, monkeypatch, exit_, desk.revoke)
    with pytest.raises(NotFound):
        await desk.pause()
    assert (await stored(desk)).status == "revoked"


async def test_an_actor_revoked_and_allotted_again_during_the_last_read_is_the_404_too(
    either_desk: Desk, manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is another allocation's by the end, and live: it is not this command's answer."""
    desk = either_desk
    before = await allotted(desk)

    async def revoked_and_allotted_again() -> None:
        await desk.revoke()
        await desk.payments.allot(desk.admin, allot_request().model_copy(update={"operation_ref": "again"}))

    meanwhile(manager, monkeypatch, "settled at once", revoked_and_allotted_again)
    with pytest.raises(NotFound):
        await desk.pause()
    row = await stored(desk)
    assert (row.status, row.allocation_id != before.allocation_id) == ("active", True)


@pytest.mark.parametrize("other", ["rotate", "activate"])
@pytest.mark.parametrize("exit_", list(EXITS))
async def test_the_answer_is_the_row_as_stored_when_the_command_ends(
    either_desk: Desk, manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch, exit_: str, other: str
) -> None:
    """A rotation or an activate that finished during the last read is in the answer: the key and the
    secret reference the row holds, and its status, never the ones this command wrote before it."""
    desk = either_desk
    before = await allotted(desk)
    meanwhile(manager, monkeypatch, exit_, getattr(desk, other))
    answer = await desk.pause()
    row = await stored(desk)
    assert answer == row
    assert (row.api_key_id != before.api_key_id) == (other == "rotate")
