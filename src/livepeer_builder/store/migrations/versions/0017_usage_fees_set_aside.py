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
  too (WARNING ``costs.projection_removed``, with what it held). Bumping the job's evidence version
  would have kept the stored row with its fee until a sync replaced it; nothing reads such a row but
  the sync that replaces it, and that read must not depend on a fee no cost may hold.

Nothing else is touched: a row whose fees pass the rule, its projection, the session log and the sync
cursor stay as they are. A payment session matched to a deleted row stays matched; cost sync matches it
again when a row arrives for its manifest.

The rule is stated here and not imported, as every revision since 0013 states what it needs: a
migration that has run does not change when the package's rule does.
``tests/store/test_usage_fee_migration.py`` fails when the two give different answers. A stored fee
that is no decimal at all, which no release wrote, is set aside as well: no cost read could load its row.

Every statement is a row write, so the run is one transaction on SQLite and on PostgreSQL: one that
dies before its commit changes nothing, and logs rows it did not remove. Rows are read a page at a time
by id and the fees are judged in Python, so the verdict is the same on both.

A downgrade changes nothing: the revision adds no table and no column, and the deleted rows cannot be
brought back (their content is in the upgrade's log). The release at 0016 reads the database as it is.
Its cost sync keeps such a fee, so a page it reads again stores the row again.
"""

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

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


def _remove_projections(bind: sa.Connection, sessions: Sequence[str]) -> None:
    """Delete the projection of each job with a payment session in ``sessions``, logging what it held."""
    for start in range(0, len(sessions), _PAGE):
        paid = sa.select(_SESSIONS.c.job_id).where(
            _SESSIONS.c.payment_session_id.in_(sessions[start : start + _PAGE])
        )
        computed = _PROJECTIONS.c.job_id.in_(paid)
        for stored in bind.execute(sa.select(_PROJECTIONS).where(computed)).mappings():
            held = _content(stored)
            _LOG.warning(
                "a cost projection computed from a usage row that was set aside was deleted; "
                "the job's cost is computed again from its rows: %s",
                held,
                extra={"event": "costs.projection_removed", "job_id": stored["job_id"], "raw": held},
            )
        bind.execute(sa.delete(_PROJECTIONS).where(computed))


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
    _remove_projections(bind, sorted(sessions))


def downgrade() -> None:
    """Nothing to undo: no table or column was added, and a deleted row cannot be brought back."""
