"""Stored usage rows with a fee no new row may have are set aside (#158).

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-01

Cost sync keeps a usage row only when the store's 64-character column holds each of its fees. Until
#158 it measured a fee as Python writes it, and Python writes ``9E+999999`` in nine characters: such a
row was stored. Two of them, ``applied``, cannot be added (``decimal.Overflow``), so every cost read
that summed them failed: a job's cost, the summary, the reconciliation. A fee is now measured by its
digits written out with no exponent, and a new row with such a fee is set aside. That does nothing for
a row already stored: a stored row id is never replaced, and a page read again records the row as set
aside and leaves the stored copy ``applied``. Such a fee was never a charge (Mike, 1 December 2026).

This revision holds every stored row to the rule for a new one, in both fee columns and whatever the
row's status, and makes the database what it would be had the rule always been applied:

- The row is deleted from ``lpb_usage_rows``.
- ``lpb_usage_set_aside`` gets its record, as cost sync writes one: the row's id, the reason
  (``unstorable_computed_fee_eth``, or ``unstorable_computed_fee_usd`` when only that fee is refused),
  and each fee the table keeps, so the refused one is null. A record that is already there, from a
  page read again since the upgrade of the package, is kept as it is.
- The row's content goes to the log, as it does when cost sync sets a row aside: one WARNING
  ``costs.usage_set_aside`` for each row, with every column as it was stored. The table has no column
  for it (ISS-35 adds one). The content is in the message as well as in the line's fields, because
  ``lpb migrate`` configures no log format and Python then prints a warning's message alone. Keep the
  output of the run that migrates: it is the only copy.
- A cost projection computed from such a row is deleted: the projection of each job with a payment
  session matched to a deleted ``applied`` row. Every cost read computes a job with no projection from
  its rows, and the next cost sync stores it again, so the job's cost answers at once without those
  fees. What is not kept is the projection's history: the job is ``observed`` anew, with a new
  ``first_observed_at``, never ``corrected``, and stays ``pending`` when no applied row is left on a
  session it paid, as a job whose row was set aside on arrival does. Each projection deleted is logged
  too (WARNING ``costs.projection_removed``, with every column it held). Bumping the job's evidence
  version would have kept the stored row with its fee until a sync replaced it; nothing reads such a
  row but the sync that replaces it, and that read must not depend on a fee no cost may hold.
- A cost projection that holds such a fee itself is deleted too, and logged the same way, whether or
  not a usage row is left for it. A projection outlives its rows: usage retention deletes usage rows
  by age and leaves projections, so the pass over the rows reaches none of those. Every stored fee of
  a projection is judged by the rule: its own ``fee_eth`` and ``fee_usd``, and the two fees of each
  attempt in ``attempts``, which are the ones a read adds (the billable fees when a projection is
  loaded, each class's total in a summary and in a reconciliation). A sum writes one such fee in 37
  characters (``9.000000000000000000000000000E+999999``), so the column held it, and two such
  projections could not be added either.

  **A job whose usage rows retention has deleted cannot be computed again.** With its projection
  deleted, the job has no cost on record: every cost read answers it ``pending`` with no fee and no
  row (its attempt paid, and no usage row says what), and the next cost sync stores that. The log
  line of this run, which carries every column of the deleted projection, is all that is left of the
  figure, and that figure held a fee that was never a charge.

Nothing else is touched: a row whose fees pass the rule, a projection none of whose fees fails it (one
whose usage rows are gone included), the session log and the sync cursor stay as they are. A payment
session matched to a deleted row stays matched; cost sync matches it again when a row arrives for its
manifest.

The rule is stated here and not imported, as every revision since 0013 states what it needs: a
migration that has run does not change when the package's rule does.
``tests/store/test_usage_fee_migration.py`` fails when the two give different answers. A stored fee
that is no decimal at all, which no release wrote, is set aside as well: no cost read could load its row.

Every statement is a row write, so the run is one transaction on SQLite and on PostgreSQL: one that
dies before its commit changes nothing, and logs rows it did not remove. Usage rows and then
projections are read a page at a time by id and their fees are judged in Python, so the verdict is the
same on both: the JSON of ``attempts`` is read as the driver's own decoder returns it.

**Stop every process of the release at 0016 before this revision is applied.** The revision adds no
column and no constraint, so nothing in the database refuses what that release writes: its cost sync
keeps such a fee, reads its last page again on every pass, and stores the row again as ``applied``. This
revision runs once, so nothing removes that row afterwards, short of a step back to 0016, which
changes no row, and this upgrade again. A process of that release cannot start against a database at
0017 (it refuses the revision, or fails to migrate it); one that was started before the migration
keeps running, and that is the one to stop.

A downgrade changes nothing: the revision adds no table and no column, and the deleted rows cannot be
brought back (their content is in the upgrade's log). The release at 0016 reads the database as it is,
and stores such a row again as said above.
"""

import json
import logging
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import sqlalchemy as sa
from alembic import op

from livepeer_builder.store.schema import UTCDateTime

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOG = logging.getLogger("livepeer_builder.store.migrations")
# The fee columns, in the order cost sync checks them: the first one refused names the reason.
_FEES = ("computed_fee_eth", "computed_fee_usd")
_AMOUNT = 64  # the length of each fee column: a decimal string
_PAGE = 500  # usage rows read at a time, and ids named in one statement

_ROWS = sa.table(
    "lpb_usage_rows",
    sa.column("id", sa.String),
    sa.column("event_id", sa.String),
    sa.column("status", sa.String),
    sa.column("manifest_id", sa.String),
    sa.column("allocation_id", sa.String),
    sa.column("payment_session_id", sa.String),
    sa.column("request_id", sa.String),
    sa.column("pipeline", sa.String),
    sa.column("computed_fee_eth", sa.String),
    sa.column("computed_fee_usd", sa.String),
    sa.column("currency", sa.String),
    sa.column("created_at", UTCDateTime),
    sa.column("synced_at", UTCDateTime),
)
_SET_ASIDE = sa.table(
    "lpb_usage_set_aside",
    sa.column("id", sa.String),
    sa.column("reason", sa.String),
    sa.column("computed_fee_eth", sa.String),
    sa.column("computed_fee_usd", sa.String),
    sa.column("set_aside_at", UTCDateTime),
)
_SESSIONS = sa.table(
    "lpb_payment_sessions", sa.column("job_id", sa.String), sa.column("payment_session_id", sa.String)
)
_PROJECTIONS = sa.table(
    "lpb_cost_projections",
    sa.column("job_id", sa.String),
    sa.column("status", sa.String),
    sa.column("fee_eth", sa.String),
    sa.column("fee_usd", sa.String),
    sa.column("row_count", sa.Integer),
    sa.column("attempts", sa.JSON),
    sa.column("first_observed_at", UTCDateTime),
    sa.column("updated_at", UTCDateTime),
    sa.column("evidence_version", sa.Integer),
)


def _plain_length(fee: Decimal) -> int:
    """How many characters a finite fee takes written out with no exponent: its digits, a point when it
    has a fraction, a minus sign when it is negative. Counted, never written."""
    sign, digits, exponent = fee.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("a fee is a finite number")
    if exponent >= 0:
        return sign + (1 if fee.is_zero() else len(digits) + exponent)
    return sign + (len(digits) + 1 if len(digits) > -exponent else 2 - exponent)


def _kept(stored: str | None) -> bool:
    """Whether a new row may have the fee stored as this text: none, or a finite number whose digits
    written out fit the column, as the text Python writes for it does (``contracts.costs.storable_fee``
    at this revision)."""
    if stored is None:
        return True
    try:
        fee = Decimal(stored)
    except InvalidOperation:
        return False
    return fee.is_finite() and _plain_length(fee) <= _AMOUNT and len(str(fee)) <= _AMOUNT


def _refused_fee(*stored: str | None) -> str | None:
    """The first fee column of a row whose stored text is refused, or None when both are kept."""
    return next((name for name, text in zip(_FEES, stored, strict=True) if not _kept(text)), None)


def _stored_fees(projection: Mapping[Any, Any]) -> Iterator[object]:
    """Every fee a stored projection holds: its own two, then the two of each attempt, as the store
    wrote them (``AttemptCost`` as JSON: ``{"attempt_number", "cost_class", "fees": {"fee_eth",
    "fee_usd", "row_count"}}``, each fee as text or null). Anything of another shape holds no fee."""
    yield projection["fee_eth"]
    yield projection["fee_usd"]
    attempts = projection["attempts"]
    for attempt in attempts if isinstance(attempts, list) else ():
        fees = attempt.get("fees") if isinstance(attempt, dict) else None
        if isinstance(fees, dict):
            yield fees.get("fee_eth")
            yield fees.get("fee_usd")


def _projection_kept(projection: Mapping[Any, Any]) -> bool:
    """Whether every fee the projection holds is one a new usage row may have. A fee is judged as text,
    the form it is stored in; a JSON number is judged as the text Python writes for it."""
    return all(_kept(None if fee is None else str(fee)) for fee in _stored_fees(projection))


def _content(row: sa.RowMapping) -> str:
    """Every column of a stored row, as JSON: what the log keeps of a row that is deleted."""
    return json.dumps(dict(row), sort_keys=True, default=str)


def _set_aside(bind: sa.Connection, refused: Mapping[str, str], at: datetime) -> set[str]:
    """Record, log and delete the rows of one page named in ``refused`` (id to refused fee column).
    Returns the payment sessions of the ``applied`` ones: only an applied row is in a job's cost."""
    ids = sorted(refused)
    rows = bind.execute(sa.select(_ROWS).where(_ROWS.c.id.in_(ids)).order_by(_ROWS.c.id)).mappings().all()
    recorded = set(bind.execute(sa.select(_SET_ASIDE.c.id).where(_SET_ASIDE.c.id.in_(ids))).scalars())
    for row in rows:
        reason = f"unstorable_{refused[row['id']]}"
        fees = {name: row[name] if _kept(row[name]) else None for name in _FEES}
        if row["id"] not in recorded:
            record = {"id": row["id"], "reason": reason, "set_aside_at": at}
            bind.execute(sa.insert(_SET_ASIDE).values(record | fees))
        raw = _content(row)
        _LOG.warning(
            "a stored usage row was set aside and deleted: no cost includes it: %s",
            raw,
            extra={
                "event": "costs.usage_set_aside",
                "row_id": row["id"],
                "reason": reason,
                "fee_eth": fees["computed_fee_eth"],
                "fee_usd": fees["computed_fee_usd"],
                "raw": raw,
            },
        )
    bind.execute(sa.delete(_ROWS).where(_ROWS.c.id.in_(ids)))
    return {row["payment_session_id"] for row in rows if row["status"] == "applied"} - {None}


def _delete_projections(bind: sa.Connection, projections: Sequence[sa.RowMapping], why: str) -> None:
    """Log each of ``projections`` with every column it holds, then delete them. The line says what a
    cost read answers afterwards in either case, since the run's output is the only copy."""
    for stored in projections:
        held = _content(stored)
        _LOG.warning(
            "a cost projection %s was deleted. Where the job's usage rows are still stored, its cost is "
            "computed again from them; where retention has deleted them, the job is pending with no fee, "
            "and this line is all that is left of the projection: %s",
            why,
            held,
            extra={"event": "costs.projection_removed", "job_id": stored["job_id"], "raw": held},
        )
    if projections:
        ids = [stored["job_id"] for stored in projections]
        bind.execute(sa.delete(_PROJECTIONS).where(_PROJECTIONS.c.job_id.in_(ids)))


def _remove_projections_of(bind: sa.Connection, sessions: Sequence[str]) -> None:
    """Delete the projection of each job with a payment session in ``sessions``."""
    for start in range(0, len(sessions), _PAGE):
        paid = sa.select(_SESSIONS.c.job_id).where(
            _SESSIONS.c.payment_session_id.in_(sessions[start : start + _PAGE])
        )
        computed = bind.execute(sa.select(_PROJECTIONS).where(_PROJECTIONS.c.job_id.in_(paid)))
        _delete_projections(bind, computed.mappings().all(), "computed from a usage row that was set aside")


def _remove_projections_with_such_a_fee(bind: sa.Connection) -> None:
    """Delete every projection that holds a fee the rule refuses, read a page at a time by job id: one
    whose usage rows are gone is reached only here."""
    page = sa.select(_PROJECTIONS).order_by(_PROJECTIONS.c.job_id).limit(_PAGE)
    last: str | None = None
    while True:
        stored = bind.execute(page if last is None else page.where(_PROJECTIONS.c.job_id > last))
        projections = stored.mappings().all()
        if not projections:
            return
        refused = [projection for projection in projections if not _projection_kept(projection)]
        _delete_projections(bind, refused, "that holds a fee no usage row may have")
        last = projections[-1]["job_id"]


def upgrade() -> None:
    bind = op.get_bind()
    at = datetime.now(UTC)
    fees = [_ROWS.c[name] for name in _FEES]
    page = sa.select(_ROWS.c.id, *fees).order_by(_ROWS.c.id).limit(_PAGE)
    sessions: set[str] = set()
    last: str | None = None
    while True:
        rows = bind.execute(page if last is None else page.where(_ROWS.c.id > last)).all()
        if not rows:
            break
        refused = {row_id: _refused_fee(*stored) for row_id, *stored in rows}
        named = {row_id: column for row_id, column in refused.items() if column is not None}
        if named:
            sessions |= _set_aside(bind, named, at)
        last = rows[-1][0]
    _remove_projections_of(bind, sorted(sessions))
    _remove_projections_with_such_a_fee(bind)


def downgrade() -> None:
    """Nothing to undo: no table or column was added, and a deleted row cannot be brought back."""
