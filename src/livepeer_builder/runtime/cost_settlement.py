"""``lpb costs open`` and ``lpb costs settle``: the payments whose charges the engine still waits for, and an
operator's answer for one (ISS-49, D88; docs/contracts/payments.md#settling-what-stays-open).

Most open costs close by themselves: the charge comes, or the wait for one that may never have been made is
over. Three kinds do not, and stay ``pending`` with the alert until somebody says what is true:

- a payment from before the engine recorded ids that the signer confirmed and that was never matched. Its job
  may have been delivered, so the upgrade does not call it ``uncertain``;
- a payment whose charge the payment provider set aside. The provider never applies it later;
- a payment whose charge the provider has lost, or that is older than the engine's usage retention.

An answer is either the provider's id of the payment session, which the operator found in its usage, or a
write-off: no further charge of it is to be waited for.

``open_costs`` only reads the database, and also reads one that is not upgraded yet, so that an operator sees
before the upgrade what it will leave open. ``settle_costs`` writes to the database beside a running engine:
both go through the same rows, in the same order, as the engine's own writers.
"""

import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, cast
from uuid import UUID

from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts.settlement import OpenPayments, PaymentAnswer, Settlement
from livepeer_builder.errors import InvalidRequest, ProviderError
from livepeer_builder.protocols import Clock, UsageSource
from livepeer_builder.runtime.payment_defaults import payment_defaults
from livepeer_builder.services.costs import CostSyncWorker
from livepeer_builder.utils import CursorTrail

if TYPE_CHECKING:
    from livepeer_builder.store import SqlStore


async def open_costs(database_url: str) -> OpenPayments:
    """The payments that are open, from the database alone. Nothing is written, and nobody is asked."""
    from livepeer_builder.store import create_engine
    from livepeer_builder.store.payment_answers import report

    engine = create_engine(database_url, read_only=True)
    try:
        return await report(engine)
    finally:
        await engine.dispose()


async def settle_costs(
    settings: EngineSettings,
    *,
    by: str,
    reason: str,
    job_id: UUID | None = None,
    attempt_number: int = 1,
    seq: int = 0,
    payment_session_id: str | None = None,
    allocation_id: str | None = None,
    ended_from: datetime | None = None,
    ended_before: datetime | None = None,
) -> Settlement:
    """One payment of ``job_id`` is given its ``payment_session_id``, or written off when none is named. Or
    every open payment ``allocation_id`` made, of jobs that ended in ``[ended_from, ended_before)``, is
    written off. Usage is read first, from the provider these settings name, so that what is known is
    current: without a provider to read, nothing is settled.

    **The read of usage is a write of its own.** What it brings is stored as any cost sync stores it, before
    the answer's transaction begins, and stays when the answer is refused afterwards (an id with no charge,
    one that another payment has). A payment that is not there, or cannot be settled, is refused before it."""
    from livepeer_builder.adapters.clock import SystemClock  # here: importing the package loads no adapter
    from livepeer_builder.adapters.secrets import RoutingSecretStore
    from livepeer_builder.store import SqlStore
    from livepeer_builder.store.payment_answers import require_head

    if not by.strip() or not reason.strip():
        raise InvalidRequest("say who settles this and why: both are kept with the answer")
    if (job_id is None) == (allocation_id is None):
        raise InvalidRequest("name one payment by its job, or an allocation and a time range, and not both")
    if allocation_id is not None and (payment_session_id or ended_from is None or ended_before is None):
        raise InvalidRequest(
            "an allocation's open payments are written off, within a time range that is given"
        )
    if job_id is not None and (ended_from is not None or ended_before is not None):
        # the other way round: a time range bounds an allocation's write-off, and a job is named outright.
        # Taken silently, a payment outside the range that was given would be settled
        raise InvalidRequest(
            "a time range goes with an allocation: a job's payment is named by the job, so leave the "
            "range out"
        )
    if allocation_id is not None and (attempt_number, seq) != (1, 0):
        # they name one payment of a job, and an allocation's write-off takes every open payment in the range:
        # taken silently, the command would write off more than was asked for
        raise InvalidRequest(
            "an attempt or a place names one payment of a job: with an allocation every open payment in the "
            "time range is written off, so give the job, or leave them out"
        )
    if not settings.runs_jobs:
        raise InvalidRequest("an engine in its clearinghouse role runs no job and keeps no cost to settle")
    async with contextlib.AsyncExitStack() as stack:
        store = await SqlStore.connect(settings.database_url, migrate=False)
        stack.push_async_callback(store.close)
        await require_head(store.engine)
        nothing = await SqlStore.connect("sqlite+aiosqlite:///:memory:", migrate=False)
        stack.push_async_callback(nothing.close)

        def keep(_: object, close: Callable[[], Awaitable[None]]) -> None:
            stack.push_async_callback(close)

        source = payment_defaults(settings, keep, nothing, RoutingSecretStore(None)).usage_source()
        if source is None:
            # without a read, a charge that is at the provider by now would be written off as missing
            raise InvalidRequest(
                "these settings name no payment provider to read usage from, and a cost is settled only from "
                "usage that was just read: run this with the engine's own settings"
            )
        return await settle(
            store, source, SystemClock(), by=by.strip(), reason=reason.strip(), job_id=job_id,
            attempt_number=attempt_number, seq=seq, payment_session_id=payment_session_id,
            allocation_id=allocation_id, ended_from=ended_from, ended_before=ended_before,
        )  # fmt: skip


async def _name_what_was_purged(store: "SqlStore", source: UsageSource | None) -> None:
    """Before an id is taken: find the payment session of each usage row that retention deleted before 0027.

    Such a row is in the purged total, and the engine kept only its id. If the payment session that is about
    to be given to a job had one, the job would count that charge a second time, once the provider's usage is
    read from the start and the row is cached again. The provider still lists the row with its payment
    session, so its whole usage is read here, once, and what it says is kept: the check that follows then
    finds it. A row the provider no longer lists can never be cached again, and stays as it is. Nothing of
    the read is stored as usage. Without a provider to read, the question cannot be answered, and no id is
    taken."""
    from livepeer_builder.store import payment_answers as answers

    async with store.engine.connect() as conn:
        unnamed = await answers.purged_unnamed(conn)
    if not unnamed:
        return
    if source is None:
        raise InvalidRequest(
            "retention deleted usage rows from this database before it recorded their payment sessions, and "
            "there is no payment provider to read them from: whether this payment session lost a charge to "
            "it cannot be told. Write the payment off"
        )
    cursor: str | None = None
    trail = CursorTrail(None)
    while True:
        page = await source.page(cursor, limit=1000)
        if page.next_cursor and trail.repeats(page.next_cursor):
            # as cost sync has it. The read did not reach the end, so it has not shown that no deleted row
            # is this payment session's: nothing is settled from it
            raise ProviderError(200, "the usage cursor did not advance")
        # a row with no payment session, or one that was not applied, is said too: it is no charge of any
        found = {
            row.id: (row.payment_session_id, row.status == "applied")
            for row in page.items
            if row.id in unnamed
        }
        if found:
            async with store.engine.begin() as conn:
                await answers.name_purged(conn, found)
        if not page.next_cursor:
            return
        cursor = page.next_cursor


async def settle(
    store: "SqlStore",
    source: UsageSource | None,
    clock: Clock,
    *,
    by: str,
    reason: str,
    job_id: UUID | None,
    attempt_number: int = 1,
    seq: int = 0,
    payment_session_id: str | None = None,
    allocation_id: str | None = None,
    ended_from: datetime | None = None,
    ended_before: datetime | None = None,
) -> Settlement:
    from livepeer_builder.store import payment_answers as answers
    from livepeer_builder.store.evidence import lock_books

    if job_id is not None:  # before usage is read: what is refused here has written nothing at all
        async with store.engine.connect() as conn:
            wants_id = payment_session_id is not None
            await answers.check(conn, (job_id, attempt_number, seq), wants_id=wants_id)
    read = 0 if source is None else (await CostSyncWorker(source, store).sync_once()).rows_new
    if job_id is not None and payment_session_id is not None:
        await _name_what_was_purged(store, source)
    said: list[PaymentAnswer]
    async with store.engine.begin() as conn:
        await lock_books(conn)  # no purge takes a charge between the look at it and the answer
        now = clock.now()
        if job_id is not None and payment_session_id is not None:
            key = (job_id, attempt_number, seq)
            said = [await answers.give_id(conn, key, payment_session_id, by, reason, now)]
        elif job_id is not None:
            said = await answers.write_off(conn, [(job_id, attempt_number, seq)], by, reason, now)
        else:
            found = await answers.open_on(
                conn, cast(str, allocation_id), cast(datetime, ended_from), cast(datetime, ended_before)
            )
            keys = [(each.job_id, each.attempt_number, each.seq) for each in found]
            said = await answers.write_off(conn, keys, by, reason, now)
    return Settlement(usage_rows_read=read, answers=tuple(said))
