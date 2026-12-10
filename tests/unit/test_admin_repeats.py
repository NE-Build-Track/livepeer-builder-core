"""ISS-11 (D57): a repeated admin command never applies twice. The operation ledger answers a repeat.

Through the services, with the real SqlStore on SQLite and FakeAllocationManager, which replays
Batteries' idempotency keys. ``LPB_OPERATION_STALE_S`` (120 s by default) decides when a run that never
finished is resumed rather than reported in progress.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from livepeer_builder import BuilderEngine, EngineSettings, EngineSupply
from livepeer_builder.contracts import (
    OPERATION_REPLAYED,
    OPERATION_RESUMED,
    AccessKey,
    ActorAllocation,
    ActorContext,
    AllotRequest,
    GrantRecord,
    Money,
    OperationRecord,
    SecretRef,
    SeenActor,
    TopUpRequest,
)
from livepeer_builder.errors import (
    AccessDenied,
    AlreadyAllotted,
    InvalidRequest,
    NotFound,
    OperationConflict,
    OperationInProgress,
    ProviderError,
    ProviderUnavailable,
)
from livepeer_builder.services.ledger import definite_refusal
from livepeer_builder.store import SqlStore
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FakeAllocationManager, FixedClock, MemorySecretStore
from tests.conftest import EngineFactory


def usd(amount: str) -> Money:
    return Money(amount=Decimal(amount), currency="USD")


def allot_request(actor_id: str = "alice", amount: str = "5", *, ref: str = "") -> AllotRequest:
    return AllotRequest(
        tenant_id="default",
        actor_id=actor_id,
        amount=usd(amount),
        operation_ref=ref or f"allot:{actor_id}",
    )


async def test_top_up_repeated_with_one_ref_is_answered_without_calling_the_provider_again(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    first = await engine.payments.top_up(admin, "default", "alice", request)
    again = await engine.payments.top_up(admin, "default", "alice", request)  # a lost response
    assert again == first
    assert manager.calls.count("top_up_allocation") == 1


async def test_top_up_with_one_ref_and_another_amount_is_a_conflict_before_the_provider_call(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(amount="0"))
    await engine.payments.top_up(
        admin, "default", "alice", TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    )
    with pytest.raises(OperationConflict) as conflict:
        await engine.payments.top_up(
            admin, "default", "alice", TopUpRequest(amount=usd("11"), operation_ref="topup-1")
        )
    assert manager.calls.count("top_up_allocation") == 1
    assert conflict.value.job is None
    assert conflict.value.operation is not None and conflict.value.operation.command == "top_up"


async def test_a_repeat_while_the_first_run_may_still_be_going_is_in_progress(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, clock: FixedClock
) -> None:
    """The first call's outcome is unknown (the provider timed out), so its record stays started."""
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    manager.fail_once("top_up_allocation", ProviderUnavailable("Batteries unreachable: timed out"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.top_up(admin, "default", "alice", request)
    clock.advance(30)
    with pytest.raises(OperationInProgress) as early:
        await engine.payments.top_up(admin, "default", "alice", request)
    assert early.value.retry_after_s == 90  # the seconds until a repeat may resume it
    clock.advance(89)  # 119 s: younger than LPB_OPERATION_STALE_S (120 s)
    with pytest.raises(OperationInProgress) as running:
        await engine.payments.top_up(admin, "default", "alice", request)
    assert running.value.operation is not None and running.value.operation.state == "started"
    assert running.value.retry_after_s == 1
    assert manager.calls.count("top_up_allocation") == 1


async def test_a_repeat_after_the_first_run_went_stale_resumes_it_and_applies_once(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, clock: FixedClock
) -> None:
    engine = await make_engine()
    actor = await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    manager.fail_once("top_up_allocation", ProviderUnavailable("Batteries unreachable: timed out"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.top_up(admin, "default", "alice", request)
    clock.advance(120)  # LPB_OPERATION_STALE_S: the first run is presumed dead
    funded = await engine.payments.top_up(admin, "default", "alice", request)
    assert funded.status == "active"
    assert manager.allocations[actor.allocation_id].granted == Decimal(10)
    assert await engine.payments.top_up(admin, "default", "alice", request) == funded  # done: a replay
    assert manager.calls.count("top_up_allocation") == 2  # the timed-out call and the resume


async def test_two_repeats_racing_to_resume_a_stale_run_resume_it_once(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both repeats read the stale record before either takes it over; the fencing token lets one win."""
    engine = await make_engine()
    actor = await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    manager.fail_once("top_up_allocation", ProviderUnavailable("Batteries unreachable: timed out"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.top_up(admin, "default", "alice", request)
    clock.advance(600)
    both_read = asyncio.Barrier(2)
    resume = store.resume_operation

    async def after_both_read(record: OperationRecord, started_at: datetime) -> OperationRecord | None:
        await both_read.wait()
        return await resume(record, started_at)

    monkeypatch.setattr(store, "resume_operation", after_both_read)
    answers = await asyncio.gather(
        *(engine.payments.top_up(admin, "default", "alice", request) for _ in range(2)),
        return_exceptions=True,
    )
    assert manager.calls.count("top_up_allocation") == 2  # the timed-out call and one resume
    assert manager.allocations[actor.allocation_id].granted == Decimal(10)
    # The loser answers from the record as it is now: the winner's result once done, else in progress
    # with a full stale window, since the winner restarted it now (Cursor, #76 review: it said 1 s).
    assert any(isinstance(answer, ActorAllocation) for answer in answers)
    lost = [answer for answer in answers if isinstance(answer, OperationInProgress)]
    assert [answer.retry_after_s for answer in lost] in ([], [120])
    assert lost, "the race should leave the loser in progress here: the winner is still funding"


async def test_top_up_a_grant_with_one_ref_and_another_grant_is_a_conflict(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    manager.add_grant("grant_a")
    manager.add_grant("grant_b")
    engine = await make_engine()
    request = TopUpRequest(amount=usd("10"), operation_ref="grant-topup-1")
    await engine.payments.top_up_grant(admin, "grant_a", request)
    with pytest.raises(OperationConflict):
        await engine.payments.top_up_grant(admin, "grant_b", request)
    await engine.payments.top_up_grant(admin, "grant_a", request)  # a lost response: answered from the ledger
    assert [grant for grant, _, _ in manager.topped_up_grants] == ["grant_a"]
    assert manager.calls.count("top_up_grant") == 1


async def test_a_definite_refusal_frees_the_ref_for_a_corrected_repeat(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, store: SqlStore
) -> None:
    """A 4xx from the provider applied nothing, so the caller may fix the request and repeat it."""
    manager.add_grant("grant_a")
    engine = await make_engine()
    request = TopUpRequest(amount=usd("10"), operation_ref="grant-topup-1")
    with pytest.raises(ProviderError, match="404"):  # no such grant: the provider's own refusal
        await engine.payments.top_up_grant(admin, "grant_typo", request)
    assert await store.get_operation("default", "operator", "grant-topup-1") is None
    await engine.payments.top_up_grant(admin, "grant_a", request)
    assert [grant for grant, _, _ in manager.topped_up_grants] == ["grant_a"]


@pytest.mark.parametrize(
    ("error", "refused"),
    [
        (InvalidRequest("choose a grant"), True),
        (NotFound("actor 'alice' has no allocation"), True),
        (AccessDenied("admin only"), True),
        (ProviderError(400, "bad amount"), True),
        (ProviderError(409, "idempotency key was already used with different parameters"), True),
        (ProviderError(408, "request timeout"), False),  # the provider may still apply it
        (ProviderError(502, "bad gateway"), False),
        (ProviderUnavailable("Batteries unreachable: timed out"), False),
        (ConnectionError("the database went away"), False),
    ],
)
def test_only_a_definite_refusal_frees_a_reference(error: Exception, refused: bool) -> None:
    assert definite_refusal(error) is refused


# -- rotating the payment key (B1 and the crash between its steps) --------------------------------------


async def test_a_rotation_that_died_before_revoking_the_old_key_is_finished_by_a_resume(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
) -> None:
    """The new key is stored and the actor uses it, then the old key's revoke times out. The old key must
    not stay live: a resume reads it from the ledger's context, not from the actor as it is now."""
    engine = await make_engine()
    before = await engine.payments.allot(admin, allot_request())
    manager.fail_once("revoke_key", ProviderUnavailable("Batteries unreachable: timed out"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    assert manager.keys[before.api_key_id][2] is False  # the old key is still live
    clock.advance(120)
    rotated = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    assert manager.keys[before.api_key_id][2] is True  # revoked by the resume
    assert manager.keys[rotated.api_key_id][2] is False
    assert len(manager.keys) == 2  # allotment's key and one rotation
    assert (await engine.payments.credential(alice)).token == manager.keys[rotated.api_key_id][1]


async def test_a_rotation_refused_after_its_new_key_was_stored_stays_resumable(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
) -> None:
    """Cursor, #76 review: a 4xx is a definite refusal, but here a step was already applied (the new key is
    stored and live). Freeing the reference would lose the old key from the ledger's context, and a repeat
    would take the new key for the old one: two live payment keys. The record stays started instead."""
    engine = await make_engine()
    before = await engine.payments.allot(admin, allot_request())
    manager.fail_once("revoke_key", ProviderError(409, "key busy"))
    with pytest.raises(ProviderError):
        await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    assert manager.keys[before.api_key_id][2] is False  # the old key is still live
    clock.advance(120)
    rotated = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    assert manager.keys[before.api_key_id][2] is True  # revoked by the resume
    assert manager.keys[rotated.api_key_id][2] is False
    assert len(manager.keys) == 2


async def test_a_command_refused_before_any_step_applied_still_frees_its_reference(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    """The other side of the rule: nothing was applied, so the caller may fix the request and repeat it."""
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    manager.fail_once("top_up_allocation", ProviderError(400, "bad amount"))
    with pytest.raises(ProviderError):
        await engine.payments.top_up(admin, "default", "alice", request)
    await engine.payments.top_up(admin, "default", "alice", request)  # not in progress: the record was freed
    assert manager.calls.count("top_up_allocation") == 2


async def test_a_refusal_on_a_resumed_run_keeps_its_reference(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    store: SqlStore,
    clock: FixedClock,
) -> None:
    """A resumed run follows an attempt whose outcome is unknown: the provider may have applied a call
    that timed out, with nothing noted. So a refusal on it never frees the reference (review of #128):
    freed, the next repeat would run as a new command, and another request could take the reference."""
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    manager.fail_once("top_up_allocation", ProviderUnavailable("Batteries unreachable: timed out"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.top_up(admin, "default", "alice", request)
    clock.advance(120)
    manager.fail_once("top_up_allocation", ProviderError(400, "bad amount"))
    with pytest.raises(ProviderError):
        await engine.payments.top_up(admin, "default", "alice", request)  # resumed, and refused
    held = await store.get_operation("default", "operator", "topup-1")
    assert held is not None and held.state == "started"
    other = request.model_copy(update={"amount": usd("9")})
    with pytest.raises(OperationConflict):
        await engine.payments.top_up(admin, "default", "alice", other)
    clock.advance(120)
    await engine.payments.top_up(admin, "default", "alice", request)  # the same request still resumes
    assert manager.allocations["alloc_1"].granted == Decimal("10")


async def test_a_rotation_resumed_after_storing_the_secret_failed_revokes_the_old_key_once(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await make_engine()
    before = await engine.payments.allot(admin, allot_request())
    put_secret = store.put_secret

    async def unavailable(*args: object) -> None:
        monkeypatch.setattr(store, "put_secret", put_secret)  # only this one write fails
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "put_secret", unavailable)
    revoked: list[str] = []
    revoke_key = manager.revoke_key

    async def counted(api_key_id: str) -> None:
        revoked.append(api_key_id)
        await revoke_key(api_key_id)

    monkeypatch.setattr(manager, "revoke_key", counted)
    with pytest.raises(ConnectionError):
        await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    clock.advance(120)
    rotated = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    assert revoked == [before.api_key_id]
    assert manager.keys[rotated.api_key_id][2] is False and len(manager.keys) == 2
    assert (await engine.payments.credential(alice)).token == manager.keys[rotated.api_key_id][1]


async def test_a_rotation_resumed_after_its_secret_was_stored_keeps_one_copy_of_the_key(
    make_engine: EngineFactory,
    admin: ActorContext,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The secret is written, then the actor's save fails. The resume reuses that secret, recorded in the
    ledger's context, instead of writing a second copy of the live key that nothing points to."""
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request())
    set_actor_key = store.set_actor_key  # the rotation's write since #115 (C4)

    async def lost(*_: object, **__: object) -> None:
        monkeypatch.setattr(store, "set_actor_key", set_actor_key)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "set_actor_key", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    clock.advance(120)
    rotated = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    async with store.engine.connect() as conn:
        refs = set((await conn.execute(select(t.secrets.c.ref))).scalars())
    assert refs == {rotated.secret_ref.ref}  # the old key's secret is deleted, and no orphan copy


async def test_a_slow_run_taken_over_by_a_resume_answers_with_the_recorded_result(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first run is not dead, only slow: it funded, then stalled past LPB_OPERATION_STALE_S. The resume
    replays the funding at the provider and records its answer; the slow run's complete is fenced off, so
    both callers get the one recorded answer and the money moved once."""
    engine = await make_engine()
    actor = await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    stalled, release = asyncio.Event(), asyncio.Event()
    top_up_allocation = manager.top_up_allocation

    async def slow_once(*args: object) -> None:
        monkeypatch.setattr(manager, "top_up_allocation", top_up_allocation)
        await top_up_allocation(*args)  # type: ignore[arg-type]
        stalled.set()
        await release.wait()

    monkeypatch.setattr(manager, "top_up_allocation", slow_once)
    slow = asyncio.create_task(engine.payments.top_up(admin, "default", "alice", request))
    await stalled.wait()
    clock.advance(120)
    resumed = await engine.payments.top_up(admin, "default", "alice", request)
    clock.advance(1)
    release.set()
    assert await slow == resumed
    record = await store.get_operation("default", "operator", "topup-1")
    assert (
        record is not None and record.fencing_token == 2 and record.result == resumed.model_dump(mode="json")
    )
    assert manager.allocations[actor.allocation_id].granted == Decimal(10)


async def test_a_slow_rotation_taken_over_while_storing_its_secret_drops_its_copy(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await make_engine()
    before = await engine.payments.allot(admin, allot_request())
    stalled, release = asyncio.Event(), asyncio.Event()
    put_secret = store.put_secret

    async def slow_once(*args: object) -> None:
        monkeypatch.setattr(store, "put_secret", put_secret)
        await put_secret(*args)  # type: ignore[arg-type]
        stalled.set()
        await release.wait()

    monkeypatch.setattr(store, "put_secret", slow_once)
    slow = asyncio.create_task(engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1"))
    await stalled.wait()
    clock.advance(120)
    resumed = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    release.set()
    assert await slow == resumed
    async with store.engine.connect() as conn:
        refs = set((await conn.execute(select(t.secrets.c.ref))).scalars())
    assert refs == {resumed.secret_ref.ref}
    assert manager.keys[before.api_key_id][2] is True and manager.keys[resumed.api_key_id][2] is False
    assert (await engine.payments.credential(alice)).token == manager.keys[resumed.api_key_id][1]


async def test_a_slow_run_whose_resume_is_still_going_is_told_it_is_in_progress(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    stalled, release = asyncio.Event(), asyncio.Event()
    top_up_allocation = manager.top_up_allocation

    async def slow(*args: object) -> None:
        await top_up_allocation(*args)  # type: ignore[arg-type]
        stalled.set()
        await release.wait()

    monkeypatch.setattr(manager, "top_up_allocation", slow)
    first = asyncio.create_task(engine.payments.top_up(admin, "default", "alice", request))
    await stalled.wait()
    clock.advance(120)
    held = await store.get_operation("default", "operator", "topup-1")
    assert (
        held is not None and await store.resume_operation(held, clock.now()) is not None
    )  # a resume, running
    release.set()
    with pytest.raises(OperationInProgress):
        await first


def test_the_stale_window_must_outlast_a_commands_batteries_calls() -> None:
    """Cursor, #76 review: a resume is a lease, not a lock. Grant creation has no provider idempotency key,
    so a resume must not start while the presumed-dead run's calls may still be in flight: its two calls
    (create, then read back) each take up to LPB_BATTERIES_TIMEOUT_S. The window is four of them."""
    with pytest.raises(ValidationError, match="LPB_OPERATION_STALE_S"):
        EngineSettings(operation_stale_s=60, batteries_timeout_s=30)
    assert EngineSettings(operation_stale_s=120, batteries_timeout_s=30).operation_stale_s == 120


async def test_a_run_that_outlives_half_the_stale_window_is_cancelled_and_left_for_a_resume(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor, #76 review: a resumed grant create lists every page before it creates, so a run could still
    be calling Batteries when the next resume starts. Every run gets half the stale window: past it, the
    run's provider call is cancelled and its outcome is unknown, so no run is alive when a resume begins."""
    engine = await make_engine(operation_stale_s=0.4, batteries_timeout_s=0.1)  # a run gets 0.2 s
    await engine.payments.allot(admin, allot_request(amount="0"))
    cancelled = asyncio.Event()

    async def hangs(*args: object) -> None:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(manager, "top_up_allocation", hangs)
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    with pytest.raises(ProviderUnavailable, match=r"0\.2 s"):
        await asyncio.wait_for(engine.payments.top_up(admin, "default", "alice", request), timeout=2)
    assert cancelled.is_set()
    with pytest.raises(OperationInProgress):  # unknown outcome: the record stays started, for a resume
        await engine.payments.top_up(admin, "default", "alice", request)


async def test_the_stale_threshold_is_configurable_and_120_s_by_default(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, clock: FixedClock
) -> None:
    assert EngineSettings().operation_stale_s == 120  # Q3
    shorter = {
        "LPB_OPERATION_STALE_S": "30",
        "LPB_BATTERIES_TIMEOUT_S": "5",
    }
    assert EngineSettings.from_env(shorter).operation_stale_s == 30
    engine = await make_engine(operation_stale_s=30, batteries_timeout_s=5)
    await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    manager.fail_once("top_up_allocation", ProviderUnavailable("Batteries unreachable: timed out"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.top_up(admin, "default", "alice", request)
    clock.advance(30)
    assert (await engine.payments.top_up(admin, "default", "alice", request)).status == "active"


async def test_one_ref_used_for_another_command_is_a_conflict(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(amount="0"))
    await engine.payments.top_up(
        admin, "default", "alice", TopUpRequest(amount=usd("10"), operation_ref="op-1")
    )
    with pytest.raises(OperationConflict):
        await engine.payments.rotate_payment_key(admin, "default", "alice", "op-1")
    assert "create_key" not in manager.calls


# -- allotment (slice 4) ---------------------------------------------------------------------------------


def test_a_allotment_request_needs_an_operation_ref() -> None:
    """Q4: required now, so a repeat after a lost response can never create a second allocation."""
    with pytest.raises(ValidationError, match="operation_ref"):
        AllotRequest(tenant_id="default", actor_id="alice", amount=usd("1"))  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="operation_ref"):
        AllotRequest(tenant_id="default", actor_id="alice", amount=usd("1"), operation_ref="")


async def test_allotment_with_one_ref_and_another_body_is_a_conflict_before_any_provider_call(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    engine = await make_engine()
    await engine.payments.allot(admin, allot_request(ref="p-1"))
    with pytest.raises(OperationConflict):
        await engine.payments.allot(admin, allot_request(actor_id="bob", ref="p-1"))
    assert manager.calls == ["create_key_for_grant"]
    with pytest.raises(OperationConflict):
        await engine.payments.allot(admin, allot_request(amount="6", ref="p-1"))  # same actor


async def test_two_concurrent_allots_with_one_ref_create_one_allocation(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second request arrives while the first is at the provider, and runs whole there: the two
    overlap without two writers on the shared in-memory test database, which does not isolate concurrent
    transactions (two requests started together can lose each other's writes on it)."""
    engine = await make_engine()
    create = manager.create_key_for_grant

    async def overlapped(*args: Any) -> Any:
        monkeypatch.setattr(manager, "create_key_for_grant", create)
        with pytest.raises(OperationInProgress):
            await engine.payments.allot(admin, allot_request())
        return await create(*args)

    monkeypatch.setattr(manager, "create_key_for_grant", overlapped)
    allotted = await engine.payments.allot(admin, allot_request())
    assert allotted.status == "active" and await engine.payments.allot(admin, allot_request()) == allotted
    assert manager.calls == ["create_key_for_grant"] and len(manager.allocations) == 1


async def test_a_allotment_resumed_after_its_secret_was_stored_keeps_one_copy_of_the_key(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await make_engine()
    allot_actor = store.allot_actor  # allotment's write since #115 (C4)

    async def lost(*_: object, **__: object) -> None:
        monkeypatch.setattr(store, "allot_actor", allot_actor)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "allot_actor", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request())
    clock.advance(120)
    actor = await engine.payments.allot(admin, allot_request())
    async with store.engine.connect() as conn:
        refs = set((await conn.execute(select(t.secrets.c.ref))).scalars())
    assert refs == {actor.secret_ref.ref}
    assert (await engine.payments.credential(alice)).token == manager.keys[actor.api_key_id][1]


# -- onboarding a tenant: its grant is created once (slice 4, Q5; #165) ------------------------------------


def onboarded(manager: FakeAllocationManager) -> list[GrantRecord]:
    """The grants made since the test began: every one but the ``default`` tenant's."""
    return [grant for grant in manager.grants if grant.id != "default"]


async def tenant_admin_keys(engine: BuilderEngine, tenant_id: str) -> list[str]:
    return [
        key.key_id for key in await engine.store.list_access_keys(tenant_id) if key.kind == "tenant_admin"
    ]


async def test_onboarding_a_tenant_twice_with_one_ref_creates_one_grant_and_one_key(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    engine = await make_engine()
    desk = engine.payments.tenants
    assert desk is not None
    first = await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
    again = await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")  # a lost response
    assert first.admin_key is not None and again.admin_key is not None
    assert (again.tenant_id, again.admin_key.key) == (first.tenant_id, first.admin_key.key)
    assert first.admin_key.token is not None and again.admin_key.token is None  # shown once
    assert manager.calls.count("create_grant") == 1 and len(onboarded(manager)) == 1
    assert await tenant_admin_keys(engine, first.tenant_id) == [first.admin_key.key.key_id]


async def test_an_onboarding_resumed_after_the_provider_created_the_grant_adopts_that_grant(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batteries has no idempotency key on grant creation, so the engine tags each grant it creates with
    ``metadata.lpb_operation`` and a resume lists the grants to find it."""
    engine = await make_engine()
    desk = engine.payments.tenants
    assert desk is not None
    create_grant = manager.create_grant

    async def answer_lost(*args: object, **kwargs: object) -> GrantRecord:
        monkeypatch.setattr(manager, "create_grant", create_grant)
        await create_grant(*args, **kwargs)  # type: ignore[arg-type]
        raise ProviderUnavailable("Batteries unreachable: timed out")

    monkeypatch.setattr(manager, "create_grant", answer_lost)
    with pytest.raises(ProviderUnavailable):
        await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
    clock.advance(120)
    adopted = await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
    assert [grant.id for grant in onboarded(manager)] == [adopted.tenant_id]
    assert manager.calls.count("create_grant") == 1 and onboarded(manager)[0].metadata["lpb_operation"]
    # the first run never got as far as the key: this run issued it, and shows its token
    assert adopted.admin_key is not None and adopted.admin_key.token is not None
    assert len(await tenant_admin_keys(engine, adopted.tenant_id)) == 1


@pytest.fixture
async def on_a_file(tmp_path: Path) -> AsyncIterator[EngineSupply]:
    """A store on a database file, for a test whose runs are cancelled by their budget. The budget ends
    whatever the run is doing, and that can be a store write. A write cancelled part-way costs the store
    that connection, and the in-memory store is one connection: the next one it opens is a new, empty
    database, and the test then failed with ``no such table`` (#158). A file keeps what was committed."""
    store = await SqlStore.connect(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}")
    yield EngineSupply(store=store)
    await store.close()


async def test_an_onboarding_resumed_over_a_slow_catalog_continues_where_the_last_resume_stopped(
    on_a_file: EngineSupply,  # first, so it is closed after the engine has stopped
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor, #76 review: a resume lists grants page by page before it adopts or creates, and each run gets
    half the stale window. When the pages take longer than that, every resume died in the listing and the
    reference never finished. The list cursor is recorded after each page, so each resume goes on from where
    the last stopped (pages before it lacked the tag, and a newer grant is always on a later page)."""
    # a run gets 0.2 s
    engine = await make_engine(supply=on_a_file, operation_stale_s=0.4, batteries_timeout_s=0.1)
    desk = engine.payments.tenants
    assert desk is not None
    for n in range(6):  # grants made by hand, before the engine's
        await manager.create_grant(f"by hand {n}", usd("1"))
    create_grant = manager.create_grant

    async def answer_lost(*args: object, **kwargs: object) -> GrantRecord:
        monkeypatch.setattr(manager, "create_grant", create_grant)
        await create_grant(*args, **kwargs)  # type: ignore[arg-type]
        raise ProviderUnavailable("Batteries unreachable: timed out")

    monkeypatch.setattr(manager, "create_grant", answer_lost)
    with pytest.raises(ProviderUnavailable):
        await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
    manager.grant_page_size, manager.grant_page_delay_s = 1, 0.08  # two pages fit in a run, eight exist
    for _ in range(8):
        clock.advance(0.4)
        try:
            adopted = await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
            break
        except ProviderUnavailable:  # ran out of its budget in the listing: the next resume goes on
            continue
    else:
        pytest.fail("the resumed onboarding never finished")
    assert onboarded(manager)[-1].id == adopted.tenant_id and len(onboarded(manager)) == 7
    assert onboarded(manager)[-1].metadata["lpb_operation"]
    assert manager.calls.count("create_grant") == 7  # six by hand and the engine's one


async def test_an_onboarding_resumed_after_the_provider_never_created_the_grant_creates_one(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, clock: FixedClock
) -> None:
    """The first run's create never reached Batteries: no grant carries the tag, so the resume creates it."""
    engine = await make_engine()
    desk = engine.payments.tenants
    assert desk is not None
    await manager.create_grant("by hand", usd("1"))
    manager.fail_once("create_grant", ProviderUnavailable("Batteries unreachable: refused"))
    with pytest.raises(ProviderUnavailable):
        await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
    clock.advance(120)
    created = await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
    assert [grant.name for grant in onboarded(manager)] == ["by hand", "ops"]
    assert onboarded(manager)[-1].metadata["lpb_operation"] and onboarded(manager)[-1].id == created.tenant_id


async def test_two_tenants_with_one_name_and_different_refs_are_both_onboarded(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    engine = await make_engine()
    desk = engine.payments.tenants
    assert desk is not None
    first = await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-1")
    second = await desk.onboard(admin, "ops", usd("5"), operation_ref="grant-2")
    assert first.tenant_id != second.tenant_id and len(onboarded(manager)) == 2
    tags = [grant.metadata["lpb_operation"] for grant in onboarded(manager)]
    assert tags[0] != tags[1]


# -- engine access keys (slice 4, B4) ---------------------------------------------------------------------


async def test_issuing_a_key_twice_with_one_ref_issues_one_key_and_the_replay_has_no_token(
    make_engine: EngineFactory, admin: ActorContext
) -> None:
    """B4: a lost response and a repeat must not leave two live credentials. The token is never stored, so a
    replay cannot show it again: it returns the key without it, and an admin who lost it rotates the key."""
    engine = await make_engine()
    assert engine.keys is not None
    first = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    again = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    assert first.token is not None and first.token.startswith("lpk_") and not first.replayed
    assert (again.key, again.token, again.replayed) == (first.key, None, True)
    assert [key.key_id for key in await engine.keys.list_keys(admin)] == [first.key.key_id]


async def test_rotating_a_key_repeated_after_success_rotates_once_and_the_replay_has_no_token(
    make_engine: EngineFactory, admin: ActorContext
) -> None:
    """Before the ledger, the repeat after a lost response answered 400 "no active key": the first call
    had already revoked it."""
    engine = await make_engine()
    assert engine.keys is not None
    issued = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    rotated = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    again = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    assert rotated.token is not None and not rotated.replayed
    assert (again.key, again.token, again.replayed) == (rotated.key, None, True)
    assert len(await engine.keys.list_keys(admin)) == 2  # the old key and one replacement


@pytest.mark.parametrize("command", ["issue", "issue-replayed", "rotate", "rotate-replayed"])
async def test_an_access_key_command_after_a_resumed_command_is_not_marked_resumed(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    command: str,
) -> None:
    """``OPERATION_RESUMED`` says what the last command did, and each command resets it. An access key
    is never resumed (its record is written done), so a key command that follows a resumed payment
    command must not be read as resumed: a caller would take its answer for one of unknown history."""
    engine = await make_engine()
    assert engine.keys is not None
    issued = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    replacement = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    await a_resumed_top_up(engine, admin, manager, clock)

    fresh = "replayed" not in command
    if command.startswith("issue"):
        ref = "key-2" if fresh else "key-1"
        answer = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref=ref)
    else:
        ref = "rotate-key-2" if fresh else "rotate-key-1"
        # the active key, by the rotation's own answer: both keys were created at one instant of the clock
        key_id = replacement.key.key_id if fresh else issued.key.key_id
        answer = await engine.keys.rotate(admin, key_id, operation_ref=ref)
    assert not OPERATION_RESUMED.get()
    assert OPERATION_REPLAYED.get() is answer.replayed is (not fresh)


OTHER_TENANTS_ADMIN = ActorContext(actor_id="operator", tenant_id="other", credential_kind="tenant_admin")


@pytest.mark.parametrize("command", ["issue", "rotate"])
async def test_an_access_key_command_refused_for_its_tenant_still_resets_the_markers(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    command: str,
) -> None:
    """The markers are reset before the caller is authorized (John, #192 review). A key command refused
    for a tenant the caller may not reach raises before it does anything, and a caller that catches the
    refusal must not read the markers of the payment command that ran before it."""
    engine = await make_engine()
    assert engine.keys is not None
    issued = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    await a_resumed_top_up(engine, admin, manager, clock)
    OPERATION_REPLAYED.set(True)  # no one command leaves both set: this one stands for an earlier replay
    keys, other = engine.keys, OTHER_TENANTS_ADMIN
    if command == "issue":
        refused = keys.issue(other, kind="actor", actor_id="bob", tenant_id="default", operation_ref="key-2")
    else:
        refused = keys.rotate(other, issued.key.key_id, operation_ref="rotate-key-2", tenant_id="default")
    with pytest.raises(AccessDenied):
        await refused
    assert not OPERATION_RESUMED.get() and not OPERATION_REPLAYED.get()


async def a_resumed_top_up(
    engine: BuilderEngine, admin: ActorContext, manager: FakeAllocationManager, clock: FixedClock
) -> None:
    """A payment command that resumed an unfinished run: ``OPERATION_RESUMED`` is true after it."""
    await engine.payments.allot(admin, allot_request(amount="0"))
    request = TopUpRequest(amount=usd("10"), operation_ref="topup-1")
    manager.fail_once("top_up_allocation", ProviderUnavailable("Batteries unreachable: timed out"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.top_up(admin, "default", "alice", request)
    clock.advance(120)
    await engine.payments.top_up(admin, "default", "alice", request)
    assert OPERATION_RESUMED.get() and not OPERATION_REPLAYED.get()


async def test_a_repeat_that_found_the_ref_free_but_lost_the_write_answers_from_the_winner(
    make_engine: EngineFactory, admin: ActorContext, store: SqlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race window: the repeat looked before the first request's key and record committed. The store
    refuses its key because the reference is held, and it answers from the winner's record. (Real
    concurrency is a store contract test: this in-memory store shares one connection.)"""
    engine = await make_engine()
    assert engine.keys is not None
    first = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    get_operation = store.get_operation

    async def looked_too_early(*scope: str) -> OperationRecord | None:
        monkeypatch.setattr(store, "get_operation", get_operation)
        return None

    monkeypatch.setattr(store, "get_operation", looked_too_early)
    again = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    assert (again.key, again.token) == (first.key, None)
    assert len(await engine.keys.list_keys(admin)) == 1


async def test_a_rotation_repeat_that_looked_too_early_answers_from_the_first_rotation(
    make_engine: EngineFactory, admin: ActorContext, store: SqlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = await make_engine()
    assert engine.keys is not None
    issued = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    rotated = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    get_operation, get_access_key = store.get_operation, store.get_access_key

    async def looked_too_early(*scope: str) -> OperationRecord | None:
        monkeypatch.setattr(store, "get_operation", get_operation)
        return None

    async def still_active(key_id: str) -> AccessKey | None:
        old = await get_access_key(key_id)
        return None if old is None else old.model_copy(update={"revoked_at": None})

    monkeypatch.setattr(store, "get_operation", looked_too_early)
    monkeypatch.setattr(store, "get_access_key", still_active)
    again = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    assert (again.key, again.token) == (rotated.key, None)
    with pytest.raises(InvalidRequest, match="no active key"):  # rotated meanwhile by another reference
        await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-2")
    assert len(await engine.keys.list_keys(admin)) == 2


# -- a repeated key rotation is answered only to a caller the first run would have answered (#165 review) --

TENANT_ADMIN_TWIN = ActorContext(actor_id="operator", tenant_id="default", credential_kind="tenant_admin")


async def looks_too_early(store: SqlStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lost race of a rotation: the repeat finds the reference free and the key still active, and
    the store then refuses its write because the first rotation has the reference."""
    get_operation, get_access_key = store.get_operation, store.get_access_key

    async def looked_too_early(*scope: str) -> OperationRecord | None:
        monkeypatch.setattr(store, "get_operation", get_operation)
        return None

    async def still_active(key_id: str) -> AccessKey | None:
        old = await get_access_key(key_id)
        return None if old is None else old.model_copy(update={"revoked_at": None})

    monkeypatch.setattr(store, "get_operation", looked_too_early)
    monkeypatch.setattr(store, "get_access_key", still_active)


@pytest.mark.parametrize("lost_race", [False, True], ids=["the reference is held", "the write lost the race"])
async def test_a_rotation_repeated_under_another_tenant_reads_as_missing_and_shows_no_key(
    make_engine: EngineFactory,
    admin: ActorContext,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
    lost_race: bool,
) -> None:
    """A clearinghouse admin may name any tenant, so the policy does not stop the repeat. The first run
    under tenant ``two`` would have found no such key there: the repeat says the same, and never
    answers with tenant ``one``'s replacement key."""
    engine = await make_engine()
    assert engine.keys is not None
    issued = await engine.keys.issue(
        admin, kind="auditor", actor_id="dashboard", tenant_id="one", operation_ref="key-1"
    )
    old = issued.key.key_id
    rotated = await engine.keys.rotate(admin, old, operation_ref="rotate-key-1", tenant_id="one")
    if lost_race:
        await looks_too_early(store, monkeypatch)
    with pytest.raises(InvalidRequest, match="no active key") as missing:
        await engine.keys.rotate(admin, old, operation_ref="rotate-key-1", tenant_id="two")
    assert rotated.key.key_id not in str(missing.value) and old in str(missing.value)
    again = await engine.keys.rotate(admin, old, operation_ref="rotate-key-1", tenant_id="one")
    assert (again.key, again.token, again.replayed) == (rotated.key, None, True)  # its own tenant: as before
    assert len(await engine.keys.list_keys(admin)) == 2  # the old key and one replacement


@pytest.mark.parametrize("lost_race", [False, True], ids=["the reference is held", "the write lost the race"])
async def test_a_rotation_repeated_by_a_caller_who_may_not_change_that_kind_of_key_is_refused(
    make_engine: EngineFactory,
    admin: ActorContext,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
    lost_race: bool,
) -> None:
    """The ledger keys a reference by the caller's tenant and actor, not by its credential. A tenant
    admin with the clearinghouse admin's tenant and actor id repeats the rotation of a tenant admin key:
    a tenant admin changes no admin key, so it is 403 as its own first run would be, and the replacement
    key is not shown."""
    engine = await make_engine()
    assert engine.keys is not None
    issued = await engine.keys.issue(
        admin, kind="tenant_admin", actor_id="second", tenant_id="default", operation_ref="key-1"
    )
    rotated = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    if lost_race:
        await looks_too_early(store, monkeypatch)
    with pytest.raises(AccessDenied, match="tenant_admin key"):
        await engine.keys.rotate(TENANT_ADMIN_TWIN, issued.key.key_id, operation_ref="rotate-key-1")
    again = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    assert (again.key, again.token, again.replayed) == (rotated.key, None, True)


async def test_no_token_or_payment_key_is_ever_stored_in_the_ledger(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, store: SqlStore
) -> None:
    """Core belief 8: the ledger holds the public result and what a resume needs, never a secret."""
    engine = await make_engine()
    assert engine.keys is not None
    issued = await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    rotated = await engine.keys.rotate(admin, issued.key.key_id, operation_ref="rotate-key-1")
    await engine.payments.allot(admin, allot_request())
    await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-payment-1")
    async with store.engine.connect() as conn:
        rows = str((await conn.execute(select(t.operations))).all())
    secrets = [issued.token, rotated.token] + [secret for _, secret, _ in manager.keys.values()]
    assert len(secrets) == 4 and all(secret and secret not in rows for secret in secrets)
    assert rows.count("'done'") == 4


async def test_issuing_with_one_ref_and_another_body_is_a_conflict(
    make_engine: EngineFactory, admin: ActorContext
) -> None:
    engine = await make_engine()
    assert engine.keys is not None
    await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-1")
    with pytest.raises(OperationConflict):
        await engine.keys.issue(admin, kind="actor", actor_id="bob", operation_ref="key-1")
    with pytest.raises(OperationConflict):  # one reference, another command
        await engine.keys.rotate(admin, "key_anything", operation_ref="key-1")
    assert len(await engine.keys.list_keys(admin)) == 1


async def test_allotment_an_actor_already_allotted_under_a_new_ref_is_refused(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    """Mike, 29 October: returning the actor as if allotted silently dropped the amount, so an operator
    could believe it was funded. Refused with the actor (409 ``already_allotted``); funding is ``fund``.
    Nothing was applied, so the new reference stays free."""
    engine = await make_engine()
    first = await engine.payments.allot(admin, allot_request(ref="p-1"))
    with pytest.raises(AlreadyAllotted) as refused:
        await engine.payments.allot(admin, allot_request(ref="p-2"))
    assert refused.value.actor == first and manager.calls == ["create_key_for_grant"]
    bob = await engine.payments.allot(admin, allot_request("bob", ref="p-2"))
    assert bob.actor_id == "bob"


async def test_a_resumed_allotment_that_never_reached_the_provider_does_not_claim_another_refs_actor(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, clock: FixedClock
) -> None:
    """Cursor, #76 review: reference B dies before its provider call; reference A then allots the actor
    with another amount. B's resume must not answer with A's actor as its own result (B's amount would be
    silently dropped): it is refused, applied nothing, and frees B's reference."""
    engine = await make_engine()
    manager.fail_once("create_key_for_grant", ProviderUnavailable("Batteries unreachable: refused"))
    with pytest.raises(ProviderUnavailable):
        await engine.payments.allot(admin, allot_request(amount="5", ref="p-b"))
    a = await engine.payments.allot(admin, allot_request(amount="7", ref="p-a"))
    clock.advance(120)
    with pytest.raises(AlreadyAllotted) as refused:
        await engine.payments.allot(admin, allot_request(amount="5", ref="p-b"))
    assert refused.value.actor == a
    with pytest.raises(AlreadyAllotted):  # freed, so not in progress: refused again at once
        await engine.payments.allot(admin, allot_request(amount="5", ref="p-b"))


async def test_a_resumed_allotment_that_reached_the_provider_answers_with_the_shared_allocation(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B got its key and stored its secret, then died before saving the actor; A then allotted the same
    actor. The provider key is actor-derived, so A got B's allocation replayed: B's command did apply, and
    its resume answers with the actor, dropping B's now unused copy of the secret."""
    engine = await make_engine()
    allot_actor = store.allot_actor  # allotment's write since #115 (C4)

    async def lost(*_: object, **__: object) -> None:
        monkeypatch.setattr(store, "allot_actor", allot_actor)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "allot_actor", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    a = await engine.payments.allot(admin, allot_request(ref="p-a"))
    clock.advance(120)
    assert await engine.payments.allot(admin, allot_request(ref="p-b")) == a
    assert manager.calls == ["create_key_for_grant", "create_key_for_grant"]  # one allocation, replayed
    async with store.engine.connect() as conn:
        refs = set((await conn.execute(select(t.secrets.c.ref))).scalars())
    assert refs == {a.secret_ref.ref}


async def test_a_resumed_allotment_that_gets_a_new_key_stores_that_keys_secret(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor, #76 review: the run saved the actor, then died before completing; the actor was revoked (its
    secret deleted) before the resume. The resume allots again under a new provider key, so the secret on
    the record belongs to the old key: reusing it would leave the live key's secret unknown to the engine."""
    engine = await make_engine()
    complete = store.complete_operation

    async def lost(*args: object) -> bool:
        monkeypatch.setattr(store, "complete_operation", complete)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "complete_operation", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request())
    await engine.payments.revoke(admin, "default", "alice")
    clock.advance(120)
    again = await engine.payments.allot(admin, allot_request())
    assert (await engine.payments.credential(alice)).token == manager.keys[again.api_key_id][1]


async def test_a_resumed_allotment_does_not_claim_an_actor_re_allotted_under_another_ref(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor, #76 review: A saved its actor (key K1) and died before completing; the actor was revoked and
    allotted again under B (key K2, a new provider key since the revoke). A's retry must not answer with
    B's actor as its own: K2 is not A's allocation. It is refused, and A's reference is freed."""
    engine = await make_engine()
    complete = store.complete_operation

    async def lost(*args: object) -> bool:
        monkeypatch.setattr(store, "complete_operation", complete)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "complete_operation", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(amount="5", ref="p-a"))
    await engine.payments.revoke(admin, "default", "alice")
    b = await engine.payments.allot(admin, allot_request(amount="7", ref="p-b"))
    clock.advance(120)
    with pytest.raises(AlreadyAllotted) as refused:
        await engine.payments.allot(admin, allot_request(amount="5", ref="p-a"))
    assert refused.value.actor == b
    with pytest.raises(AlreadyAllotted):  # freed, so refused again at once, not in progress
        await engine.payments.allot(admin, allot_request(amount="5", ref="p-a"))


@pytest.mark.parametrize("moved_on_by", ["a rotation", "a revoke and a new allotment"])
async def test_a_resumed_allotment_that_is_refused_drops_the_secret_its_first_run_stored(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
    moved_on_by: str,
) -> None:
    """#158: B got its key and stored its secret, then died before saving the actor. A allotted the same
    actor, which then came to hold another key: rotated, or revoked and allotted again. B's resume is
    refused, ``AlreadyAllotted``, and its reference freed, so nothing would ever name the copy B's first
    run stored. It is dropped before the refusal: the only secret kept is the one the actor points at."""
    engine = await make_engine()
    allot_actor = store.allot_actor

    async def lost(*_: object, **__: object) -> None:
        monkeypatch.setattr(store, "allot_actor", allot_actor)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "allot_actor", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    await engine.payments.allot(admin, allot_request(ref="p-a"))
    if moved_on_by == "a rotation":
        holds = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    else:
        await engine.payments.revoke(admin, "default", "alice")
        holds = await engine.payments.allot(admin, allot_request(ref="p-c"))
    clock.advance(120)
    with pytest.raises(AlreadyAllotted) as refused:
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    assert refused.value.actor == holds
    async with store.engine.connect() as conn:
        refs = set((await conn.execute(select(t.secrets.c.ref))).scalars())
    assert refs == {holds.secret_ref.ref}
    assert (await engine.payments.credential(alice)).token == manager.keys[holds.api_key_id][1]


class OnePathVault(MemorySecretStore):
    """A store that breaks the rule of ``SecretStore.put`` (#158): it keeps an actor's secret at one
    path, so every ``put`` for the actor returns one reference. No such store is supported. It is here
    because it is the store an engine's guard has to hold against."""

    async def put(self, name: str, secret: str) -> SecretRef:
        self.values[f"vault:{name}"] = secret
        return SecretRef(ref=f"vault:{name}")


async def test_a_resumed_allotment_that_is_refused_keeps_a_reference_the_actor_holds(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard of the refused resume: it never deletes the reference the actor's row holds. It is
    tested with a store that breaks the rule of ``SecretStore.put``, the only kind that returns B's
    reference again for another command's secret: the reference B's first run noted names the live
    key's secret by now, and the refusal leaves it alone."""
    vault = OnePathVault()
    engine = await make_engine(supply=EngineSupply(secret_store=vault))
    allot_actor = store.allot_actor

    async def lost(*_: object, **__: object) -> None:
        monkeypatch.setattr(store, "allot_actor", allot_actor)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "allot_actor", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    await engine.payments.allot(admin, allot_request(ref="p-a"))
    rotated = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    clock.advance(120)
    with pytest.raises(AlreadyAllotted):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    assert set(vault.values) == {rotated.secret_ref.ref}
    assert (await engine.payments.credential(alice)).token == manager.keys[rotated.api_key_id][1]


async def test_a_refusal_whose_delete_failed_stays_resumable_and_a_repeat_deletes_the_copy(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy goes before the refusal frees the reference. A store that fails then answers the
    command with its own error, and the record stays ``started`` for the repeat that deletes it."""
    vault = MemorySecretStore()
    engine = await make_engine(supply=EngineSupply(secret_store=vault))
    allot_actor = store.allot_actor

    async def lost(*_: object, **__: object) -> None:
        monkeypatch.setattr(store, "allot_actor", allot_actor)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "allot_actor", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    await engine.payments.allot(admin, allot_request(ref="p-a"))
    rotated = await engine.payments.rotate_payment_key(admin, "default", "alice", "rotate-1")
    assert len(vault.values) == 2
    delete = vault.delete

    async def sealed(_: SecretRef) -> None:
        monkeypatch.setattr(vault, "delete", delete)
        raise ConnectionError("the vault is sealed")

    monkeypatch.setattr(vault, "delete", sealed)
    clock.advance(120)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    with pytest.raises(OperationInProgress):  # not freed: the copy is still stored
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    clock.advance(120)
    with pytest.raises(AlreadyAllotted):
        await engine.payments.allot(admin, allot_request(ref="p-b"))
    assert set(vault.values) == {rotated.secret_ref.ref}


async def test_a_allotment_resumed_after_its_actor_was_saved_returns_that_actor(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The actor a resume finds may be its own earlier run's: that is the command's result, not a refusal."""
    engine = await make_engine()
    complete = store.complete_operation

    async def lost(*args: object) -> bool:
        monkeypatch.setattr(store, "complete_operation", complete)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "complete_operation", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request())
    saved = await store.get_actor("default", "alice")
    clock.advance(120)
    assert await engine.payments.allot(admin, allot_request()) == saved
    assert manager.calls == ["create_key_for_grant"]


async def signed_in(store: SqlStore, clock: FixedClock, name: str) -> None:
    """Alice signs in, or signs in again under another name: her sighting holds the latest name."""
    seen = SeenActor(
        tenant_id="default", actor_id="alice", name=name, first_seen_at=clock.now(), last_seen_at=clock.now()
    )  # fmt: skip
    await store.save_sighting(seen)


def names_sent(manager: FakeAllocationManager, monkeypatch: pytest.MonkeyPatch, *, lose: bool) -> list[str]:
    """The name of every allocation the provider is asked for, in order. With ``lose``, the first answer
    is lost after the provider applied the call: the allocation is funded and the engine never hears."""
    create, names = manager.create_key_for_grant, []

    async def named(grant_id: str, name: str, amount: Money, sent_as: str) -> object:
        names.append(name)
        key = await create(grant_id, name, amount, sent_as)
        if lose and len(names) == 1:
            raise ProviderUnavailable("Batteries unreachable: timed out")
        return key

    monkeypatch.setattr(manager, "create_key_for_grant", named)
    return names


async def forget_the_label(store: SqlStore, ref: str) -> None:
    """Rewrite an allotment's record as a release that did not note the label wrote it."""
    async with store.engine.begin() as conn:
        rows = (await conn.execute(select(t.operations.c.operation_ref, t.operations.c.context))).all()
        [context] = [row[1] for row in rows if row[0] == ref]
        old = {name: value for name, value in context.items() if name != "sent_label"}
        assert old != context, context
        await conn.execute(
            update(t.operations).where(t.operations.c.operation_ref == ref).values(context=old)
        )


@pytest.mark.parametrize("deliver", [False, True], ids=["allot", "allot_for_delivery"])
@pytest.mark.parametrize("died", ["the-provider-answer-lost", "before-the-actor-row"])
@pytest.mark.parametrize("before", ["", "Alice Example"], ids=["first-sign-in", "renamed"])
async def test_an_allotment_resumes_with_the_name_its_first_run_sent(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    died: str,
    deliver: bool,
) -> None:
    """An allotment with no label names its allocation after the person's sign-in name. The first run
    funds the allocation and dies before the actor is saved; the person then signs in for the first
    time, or under another name. The resume used to read the name again and send the new one under the
    first run's idempotency key, which Batteries refuses for good (409): the allocation stayed funded at
    the provider with no actor here, and the request could never finish (#166 review). The label is now
    noted as the record begins, before the provider call, and the resume sends that one."""
    engine = await make_engine()

    async def allot() -> ActorAllocation:
        if deliver:
            return await engine.payments.allot_for_delivery(admin, allot_request())
        return await engine.payments.allot(admin, allot_request())

    if before:
        await signed_in(store, clock, before)
    names = names_sent(manager, monkeypatch, lose=died == "the-provider-answer-lost")
    if died == "before-the-actor-row":
        allot_actor = store.allot_actor

        async def lost(*_: object, **__: object) -> None:
            monkeypatch.setattr(store, "allot_actor", allot_actor)
            raise ConnectionError("the database went away")

        monkeypatch.setattr(store, "allot_actor", lost)
    with pytest.raises((ConnectionError, ProviderUnavailable)):
        await allot()
    record = await store.get_operation("default", "operator", "allot:alice")
    assert record is not None and record.context["sent_label"] == before  # noted, whatever the run reached
    assert len(manager.allocations) == 1 and await store.get_actor("default", "alice") is None

    await signed_in(store, clock, "Alice E. Example")
    clock.advance(120)
    resumed = await allot()

    assert names == [before or "default/alice"] * 2  # the resume sent the first run's name
    saved = await store.get_actor("default", "alice")
    assert saved is not None and saved.label == resumed.label == before  # the label that name was sent for
    assert len(manager.allocations) == 1 and len(manager.keys) == 1
    assert manager.unallocated("default") == 995  # the grant's balance was taken once
    assert (await manager.read_allocation(resumed.allocation_id)).granted == usd("5")
    again = await allot()  # finished: answered from the record, not sent again
    assert again.allocation_id == resumed.allocation_id and names == [before or "default/alice"] * 2


@pytest.mark.parametrize("renamed", [False, True], ids=["the-same-name", "renamed"])
async def test_an_allotment_recorded_before_its_label_was_noted_resumes_by_reading_the_name_again(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
    renamed: bool,
) -> None:
    """A record an earlier release wrote notes no label, and nothing says what its run sent. Its resume
    reads the sign-in name again, as that release did: it finishes when the name is the same, and is
    still refused by the provider when the person was renamed in between."""
    engine = await make_engine()
    await signed_in(store, clock, "Alice Example")
    names = names_sent(manager, monkeypatch, lose=True)
    with pytest.raises(ProviderUnavailable):
        await engine.payments.allot(admin, allot_request())
    await forget_the_label(store, "allot:alice")
    if renamed:
        await signed_in(store, clock, "Alice E. Example")
    clock.advance(120)
    if renamed:
        with pytest.raises(ProviderError) as refused:
            await engine.payments.allot(admin, allot_request())
        assert refused.value.status_code == 409 and "idempotency key" in refused.value.message
        assert names == ["Alice Example", "Alice E. Example"]
        assert await store.get_actor("default", "alice") is None
    else:
        resumed = await engine.payments.allot(admin, allot_request())
        assert names == ["Alice Example"] * 2 and resumed.label == "Alice Example"
    assert len(manager.allocations) == 1 and manager.unallocated("default") == 995


async def test_an_allotment_refused_outright_still_frees_its_reference_though_it_noted_a_label(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager, store: SqlStore
) -> None:
    """The label is in the context the record begins with, not added by a later step: a record whose
    context changed after it began is never freed, and an allotment the provider refuses outright (more
    than the grant's unallocated balance) must be, so that a corrected request can use the reference."""
    engine = await make_engine()
    with pytest.raises(ProviderError, match="insufficient unallocated grant balance"):
        await engine.payments.allot(admin, allot_request(amount="5000"))
    assert await store.get_operation("default", "operator", "allot:alice") is None
    assert (await engine.payments.allot(admin, allot_request(amount="5"))).status == "active"


async def test_another_amount_for_an_actor_whose_allotment_died_at_the_provider_is_refused_there(
    make_engine: EngineFactory,
    admin: ActorContext,
    manager: FakeAllocationManager,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider key is actor-derived, so a second reference meets the first one's allocation there.
    With the first run's amount it gets that allocation replayed; with another amount Batteries refuses
    it (409), so that amount is never recorded as allotted when it was not. Nothing was applied, the
    reference is freed, and the first reference still resumes to the allocation it funded."""
    engine = await make_engine()
    allot_actor = store.allot_actor

    async def lost(*_: object, **__: object) -> None:
        monkeypatch.setattr(store, "allot_actor", allot_actor)
        raise ConnectionError("the database went away")

    monkeypatch.setattr(store, "allot_actor", lost)
    with pytest.raises(ConnectionError):
        await engine.payments.allot(admin, allot_request(amount="5", ref="p-a"))
    for _ in range(2):  # freed each time, so refused again at once and never in progress
        with pytest.raises(ProviderError) as refused:
            await engine.payments.allot(admin, allot_request(amount="7", ref="p-b"))
        assert refused.value.status_code == 409 and "idempotency key" in refused.value.message
    assert await store.get_actor("default", "alice") is None
    clock.advance(120)
    resumed = await engine.payments.allot(admin, allot_request(amount="5", ref="p-a"))
    assert (await manager.read_allocation(resumed.allocation_id)).granted == usd("5")
    assert len(manager.allocations) == 1 and manager.unallocated("default") == 995
