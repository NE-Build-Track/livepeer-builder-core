"""#158: a top-up acts only on the allocation it began on (Mike, 29 November 2026).

A top-up read the actor before its record began and used that row in every step. An actor that was
revoked and allotted again meanwhile holds another allocation, and the top-up then reached it two ways:

- **Resumed.** A top-up left ``started`` was repeated under its reference after the revoke and the new
  allotment. The repeat read the new row and topped up the new allocation. The provider's idempotency key
  names the allocation, so the provider took it as another top-up and applied it.
- **In flight.** The revoke and the new allotment finished while the top-up was at the provider. Its
  write found another allocation's row, and the top-up answered with that row and recorded it as its
  result, although that allocation got none of the money.

Now the record notes the actor as the top-up read it when it began, before any provider call. When the
actor holds another allocation by the time the top-up resumes or writes, nothing is sent for that
allocation, and the answer is the allocation the top-up began on, ``revoked``, as a revoke answers when
its actor was allotted again.

Each test runs on a store with the conditional writes and on one without them (``ActorCommandRepo``).
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import (
    OPERATION_REPLAYED,
    ActorAllocation,
    ActorContext,
    Money,
    OperationRecord,
    TopUpRequest,
)
from livepeer_builder.errors import NotFound, OperationConflict, ProviderUnavailable
from livepeer_builder.services import ledger, payments
from livepeer_builder.services.actor_writes import ActorWrites
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import FakeAllocationManager, FixedClock
from tests.conftest import EngineFactory
from tests.unit.test_actor_writes import Desk, _WholeRowStore, allot_request, during, usd

# What the provider is sent for the reference ``fund`` on ``alloc_1`` under the engine id ``engine-1``:
# the key tests/unit/test_hashed_forms.py pins for a top-up. It never changes.
KEY = "9t5UMwz545mkGq7vhproaAeAtGGjlDktQthvXUfX9Uo"
TIMED_OUT = "Batteries unreachable: timed out"
CALL = "top_up_allocation"  # the provider call a top-up makes
FINGERPRINT = ledger.fingerprint("top_up", {"tenant_id": "default", "actor_id": "alice", "amount": usd("1")})


@pytest.fixture(params=[False, True], ids=["column-writes", "whole-row"])
async def desk(
    request: pytest.FixtureRequest, make_engine: EngineFactory, store: SqlStore, admin: ActorContext
) -> Desk:
    supplied = _WholeRowStore(store) if request.param else store
    engine = await make_engine(engine_id="engine-1", supply=EngineSupply(store=supplied))  # type: ignore[arg-type]
    return Desk(engine, admin)


@pytest.fixture
def sent(manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every top-up sent to the provider, in order: the allocation it names and its idempotency key."""
    calls: list[tuple[str, str]] = []
    top_up_allocation = manager.top_up_allocation

    async def noted(allocation_id: str, amount: Money, idempotency_key: str) -> None:
        calls.append((allocation_id, idempotency_key))
        await top_up_allocation(allocation_id, amount, idempotency_key)

    monkeypatch.setattr(manager, "top_up_allocation", noted)
    return calls


def answer_lost(manager: FakeAllocationManager) -> None:
    """The provider applies the next top-up, and its answer never arrives."""
    sending = manager.top_up_allocation

    async def applied(*args: Any) -> None:
        setattr(manager, CALL, sending)  # once
        await sending(*args)
        raise ProviderUnavailable(TIMED_OUT)

    setattr(manager, CALL, applied)


async def top_up(desk: Desk) -> ActorAllocation:
    request = TopUpRequest(amount=usd("1"), operation_ref="fund")
    return await desk.payments.top_up(desk.admin, "default", "alice", request)


async def allotted_again(desk: Desk, ref: str = "allot-again") -> ActorAllocation:
    """Revoked, then allotted 5 USD under another reference: the actor holds a new allocation."""
    await desk.revoke()
    return await desk.payments.allot(desk.admin, allot_request().model_copy(update={"operation_ref": ref}))


async def stored(desk: Desk) -> ActorAllocation:
    return await desk.payments.get_actor(desk.admin, "default", "alice")


async def record(store: SqlStore) -> OperationRecord:
    held = await store.get_operation("default", "operator", "fund")
    assert held is not None
    return held


def revoked(actor: ActorAllocation, at: datetime) -> ActorAllocation:
    """``actor`` as a top-up answers for an allocation its actor no longer holds."""
    return actor.model_copy(update={"status": "revoked", "updated_at": at})


def finished(
    began_as: ActorAllocation, answer: ActorAllocation, at: datetime, *, runs: int
) -> OperationRecord:
    """The top-up's whole record once its run number ``runs`` finished at ``at``: it notes the actor as
    the top-up read it when it began, and holds the answer as its result."""
    return OperationRecord(
        tenant_id="default",
        actor_id="operator",
        operation_ref="fund",
        command="top_up",
        fingerprint=FINGERPRINT,
        state="done",
        fencing_token=runs,
        context={"began_as": began_as.model_dump_json()},
        result=answer.model_dump(mode="json"),
        started_at=at,
        completed_at=at,
    )


# -- resumed after a revoke and a new allotment ----------------------------------------------------------


@pytest.mark.parametrize("credited", [True, False], ids=["first-run-credited", "first-run-sent-nothing"])
async def test_a_top_up_resumed_after_a_revoke_and_a_new_allotment_answers_for_the_allocation_it_began_on(
    desk: Desk,
    store: SqlStore,
    manager: FakeAllocationManager,
    clock: FixedClock,
    sent: list[tuple[str, str]],
    credited: bool,
) -> None:
    """Before, the resume read the new row and topped up the new allocation, under a key the provider
    had not seen: the amount was applied again there, and that actor was the answer. The first run's
    call either was applied and its answer lost, or failed before the provider did anything."""
    first = await desk.payments.allot(desk.admin, allot_request("0"))
    if credited:
        answer_lost(manager)
    else:
        manager.fail_once("top_up_allocation", ProviderUnavailable(TIMED_OUT))
    with pytest.raises(ProviderUnavailable):
        await top_up(desk)
    assert manager.allocations[first.allocation_id].granted == Decimal(1 if credited else 0)
    second = await allotted_again(desk)
    left_in_the_grant = manager.unallocated("default")
    clock.advance(120)  # LPB_OPERATION_STALE_S: the first run is presumed dead
    answer = await top_up(desk)

    assert sent == [("alloc_1", KEY)]  # the first run's call: the resume sent nothing
    assert answer == revoked(first, clock.now())
    assert manager.allocations[second.allocation_id].granted == Decimal(5)
    assert manager.unallocated("default") == left_in_the_grant
    assert await stored(desk) == second  # the new allotment is as it was
    assert await record(store) == finished(first, answer, clock.now(), runs=2)
    calls = list(manager.calls)
    clock.advance(120)
    assert await top_up(desk) == answer and OPERATION_REPLAYED.get()  # a third repeat: the same answer
    assert manager.calls == calls


async def test_a_top_up_repeated_while_its_actor_is_revoked_and_not_allotted_again_is_refused(
    desk: Desk,
    store: SqlStore,
    manager: FakeAllocationManager,
    clock: FixedClock,
    sent: list[tuple[str, str]],
) -> None:
    """Not changed by #158: an actor with no allocation is a 404 before the ledger is read, so the
    record stays as the first run left it."""
    await desk.payments.allot(desk.admin, allot_request("0"))
    manager.fail_once("top_up_allocation", ProviderUnavailable(TIMED_OUT))
    with pytest.raises(ProviderUnavailable):
        await top_up(desk)
    left = await record(store)
    await desk.revoke()
    clock.advance(120)
    with pytest.raises(NotFound, match="has no allocation"):
        await top_up(desk)
    assert await record(store) == left and left.state == "started"
    assert sent == [("alloc_1", KEY)]


# -- overtaken at the provider by a revoke and a new allotment --------------------------------------------


async def test_a_top_up_overtaken_by_a_revoke_and_a_new_allotment_answers_for_its_own_allocation(
    desk: Desk,
    store: SqlStore,
    manager: FakeAllocationManager,
    clock: FixedClock,
    sent: list[tuple[str, str]],
) -> None:
    """Before, the top-up's write was refused, as the row was another allocation's, and it then
    answered with the actor as stored: the new allocation, which it had not topped up. That row was
    recorded as the result, so every repeat answered it too."""
    first = await desk.payments.allot(desk.admin, allot_request("0"))
    clock.advance(60)
    replaced: list[ActorAllocation] = []

    async def revoked_and_allotted_again() -> None:
        replaced.append(await allotted_again(desk))

    during(manager, "top_up_allocation", revoked_and_allotted_again)
    answer = await top_up(desk)

    assert answer == revoked(first, clock.now())
    assert sent == [("alloc_1", KEY)]
    assert await stored(desk) == replaced[0]  # the new allotment is as it was
    assert manager.allocations[replaced[0].allocation_id].granted == Decimal(5)
    assert await record(store) == finished(first, answer, clock.now(), runs=1)
    assert await top_up(desk) == answer and OPERATION_REPLAYED.get()


async def test_a_top_up_of_an_actor_whose_row_is_gone_answers_for_the_allocation_it_was_given(
    desk: Desk, clock: FixedClock
) -> None:
    """A supplied store may drop a row. Before, the top-up answered with the row it had read, with the
    status it had then."""
    alice = await desk.payments.allot(desk.admin, allot_request("0"))
    never_stored = alice.model_copy(update={"actor_id": "bob"})
    clock.advance(60)
    writes = ActorWrites(desk.payments._store, clock)  # the store under this engine, of either kind
    assert await writes.topped_up(never_stored) == revoked(never_stored, clock.now())


# -- a record with no note --------------------------------------------------------------------------------


def left_started(clock: FixedClock) -> OperationRecord:
    """The record of a top-up as a release before #158 left it: begun, with nothing noted."""
    return OperationRecord(
        tenant_id="default",
        actor_id="operator",
        operation_ref="fund",
        command="top_up",
        fingerprint=FINGERPRINT,
        state="started",
        started_at=clock.now(),
    )


@pytest.mark.parametrize("allotted_since", [False, True], ids=["the same allocation", "allotted again"])
async def test_a_top_up_whose_record_notes_no_actor_is_never_resumed(
    desk: Desk,
    store: SqlStore,
    manager: FakeAllocationManager,
    clock: FixedClock,
    sent: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    allotted_since: bool,
) -> None:
    """Such a record does not say which allocation its top-up began on, and its first run may have been
    sent. A resume on the allocation the actor holds now could add the amount a second time, or to an
    allocation the top-up was never for. So no repeat finishes it: nothing is sent, the provider is not
    made ready, and the record stays as it was, ``started``, for whoever settles it at the provider."""
    await desk.payments.allot(desk.admin, allot_request("0"))
    left = left_started(clock)
    await store.begin_operation(left)
    held = await stored(desk)
    if allotted_since:
        held = await allotted_again(desk)
    granted = {name: allocation.granted for name, allocation in manager.allocations.items()}
    not_ready(monkeypatch)  # a provider call of any kind, to be made ready included, fails the test
    for _ in range(2):  # the repeat once the record is stale, and the repeat of that
        clock.advance(120)
        with pytest.raises(OperationConflict, match="does not say which allocation") as refused:
            await top_up(desk)
        assert refused.value.operation == left
        assert "total does not show whether its amount was added" in str(refused.value)
        assert sent == []
        assert await record(store) == left  # not taken over: its token and its start are the first run's
        assert await stored(desk) == held
        assert {name: allocation.granted for name, allocation in manager.allocations.items()} == granted


async def test_a_top_up_under_a_new_reference_is_sent_beside_such_a_record(
    desk: Desk, store: SqlStore, clock: FixedClock, sent: list[tuple[str, str]]
) -> None:
    """The record holds its reference and nothing else: the actor is topped up under another one."""
    await desk.payments.allot(desk.admin, allot_request("0"))
    await store.begin_operation(left_started(clock))
    request = TopUpRequest(amount=usd("1"), operation_ref="fund-again")
    funded = await desk.payments.top_up(desk.admin, "default", "alice", request)
    assert funded == await stored(desk)
    assert [allocation for allocation, _ in sent] == ["alloc_1"] and sent[0][1] != KEY


async def test_a_record_of_another_request_under_the_reference_is_a_conflict_as_before(
    desk: Desk, store: SqlStore, clock: FixedClock, sent: list[tuple[str, str]]
) -> None:
    """A record with no note that is another request's is refused for that, as any other is."""
    await desk.payments.allot(desk.admin, allot_request("0"))
    other = left_started(clock).model_copy(update={"fingerprint": "0" * 64})
    await store.begin_operation(other)
    with pytest.raises(OperationConflict) as refused:
        await top_up(desk)
    assert "does not say which allocation" not in str(refused.value) and sent == []
    assert await record(store) == other


# -- the same allocation: as before ------------------------------------------------------------------------


async def test_an_ordinary_top_up_is_sent_and_answered_as_before(
    desk: Desk, manager: FakeAllocationManager, clock: FixedClock, sent: list[tuple[str, str]]
) -> None:
    first = await desk.payments.allot(desk.admin, allot_request("0"))
    clock.advance(60)
    funded = await top_up(desk)

    assert funded == first.model_copy(update={"status": "active", "updated_at": clock.now()})
    assert sent == [("alloc_1", KEY)] and manager.allocations["alloc_1"].granted == Decimal(1)
    assert await stored(desk) == funded
    assert await top_up(desk) == funded and OPERATION_REPLAYED.get() and len(sent) == 1


async def test_a_top_up_notes_the_actor_it_began_as_before_its_provider_call(
    desk: Desk,
    store: SqlStore,
    manager: FakeAllocationManager,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The note is in the record as the record begins, so a run that died at any point left it."""
    first = await desk.payments.allot(desk.admin, allot_request("0"))
    noted: list[dict[str, str]] = []
    sending = manager.top_up_allocation

    async def reads_the_record_first(*args: Any) -> None:
        noted.append((await record(store)).context)
        await sending(*args)

    monkeypatch.setattr(manager, "top_up_allocation", reads_the_record_first)
    clock.advance(60)
    funded = await top_up(desk)

    assert noted == [{"began_as": first.model_dump_json()}]
    assert await record(store) == finished(first, funded, clock.now(), runs=1)


@pytest.mark.parametrize("meanwhile", ["nothing", "pause", "rotate"])
async def test_an_ordinary_resume_is_sent_under_the_same_key_and_answers_with_the_actor_as_stored(
    desk: Desk, manager: FakeAllocationManager, clock: FixedClock, sent: list[tuple[str, str]], meanwhile: str
) -> None:
    """The actor holds the allocation the top-up began on, whatever another command changed on it since:
    the resume sends the first run's call again, which the provider replays, and the money moves once."""
    await desk.payments.allot(desk.admin, allot_request("0"))
    answer_lost(manager)
    with pytest.raises(ProviderUnavailable):
        await top_up(desk)
    if meanwhile != "nothing":
        await getattr(desk, meanwhile)()
    clock.advance(120)
    funded = await top_up(desk)

    assert sent == [("alloc_1", KEY), ("alloc_1", KEY)] and manager.allocations["alloc_1"].granted == Decimal(
        1
    )
    assert funded == await stored(desk)
    assert funded.status == ("paused" if meanwhile == "pause" else "active")


# -- after review of #204 ------------------------------------------------------------------------------


def not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider cannot be made ready for a command: a payment clearinghouse whose grant an engine
    reads first, after a restart, and that read fails."""

    async def unreachable(*_: Any, **__: Any) -> None:
        raise ProviderUnavailable("the clearinghouse is unreachable")

    monkeypatch.setattr(payments, "manager_for_command", unreachable)


async def test_a_top_up_that_began_on_another_allocation_is_answered_without_its_provider_made_ready(
    desk: Desk,
    store: SqlStore,
    manager: FakeAllocationManager,
    clock: FixedClock,
    sent: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record already says the top-up began on an allocation the actor no longer holds, and such a
    resume sends nothing. So it does not wait for its provider to be ready: before, a provider that
    could not be made ready refused the resume first, and the record stayed ``started`` (#204 review)."""
    first = await desk.payments.allot(desk.admin, allot_request("0"))
    answer_lost(manager)
    with pytest.raises(ProviderUnavailable):
        await top_up(desk)
    second = await allotted_again(desk)
    clock.advance(120)
    not_ready(monkeypatch)
    answer = await top_up(desk)

    assert answer == revoked(first, clock.now())
    assert sent == [("alloc_1", KEY)]
    assert await stored(desk) == second
    assert await record(store) == finished(first, answer, clock.now(), runs=2)


async def test_a_top_up_on_the_allocation_it_began_on_still_waits_for_its_provider_to_be_ready(
    desk: Desk,
    store: SqlStore,
    manager: FakeAllocationManager,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What does not change: a first run whose provider cannot be made ready is refused with no record
    and its reference free, and a resume on the same allocation is refused with its record as it was."""
    await desk.payments.allot(desk.admin, allot_request("0"))
    not_ready(monkeypatch)
    with pytest.raises(ProviderUnavailable, match="unreachable"):
        await top_up(desk)
    assert await store.get_operation("default", "operator", "fund") is None
    monkeypatch.undo()
    answer_lost(manager)
    with pytest.raises(ProviderUnavailable):
        await top_up(desk)
    left = await record(store)
    clock.advance(120)
    not_ready(monkeypatch)
    with pytest.raises(ProviderUnavailable, match="unreachable"):
        await top_up(desk)
    assert await record(store) == left


async def test_a_resumed_top_up_overtaken_at_the_provider_answers_with_the_actor_it_began_as(
    desk: Desk, store: SqlStore, manager: FakeAllocationManager, clock: FixedClock
) -> None:
    """The key was rotated between the two runs, and the actor was revoked and allotted again while the
    resume was at the provider. The answer is the actor the top-up began as, ``revoked``: the key and
    the secret reference of its first run, which the record notes, and not those the resume read
    (#204 review). A resume that finds the allocation unchanged still answers with the row as stored."""
    first = await desk.payments.allot(desk.admin, allot_request("0"))
    answer_lost(manager)
    with pytest.raises(ProviderUnavailable):
        await top_up(desk)
    rotated = await desk.rotate()
    assert (rotated.allocation_id, rotated.api_key_id != first.api_key_id) == (first.allocation_id, True)
    clock.advance(120)

    async def revoked_and_allotted_again() -> None:
        await allotted_again(desk)

    during(manager, "top_up_allocation", revoked_and_allotted_again)
    answer = await top_up(desk)

    assert answer == revoked(first, clock.now())
    assert (answer.api_key_id, answer.secret_ref) == (first.api_key_id, first.secret_ref)
    assert await record(store) == finished(first, answer, clock.now(), runs=2)
