"""A runner the engine could not connect to (ISS-28, D71 Q2).

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-02

No table and no column changes. This release writes two new values. An attempt whose request never went
out, because the engine could not connect to the runner, has the outcome ``not_connected`` in
``lpb_attempts.outcome``, which fits the column's 16 characters. A job such attempts end fails
``unreachable`` with the reason ``not_connected`` in ``lpb_jobs.failure``. The upgrade changes no row: an
attempt stored earlier that could not connect keeps ``unreachable``.

The revision exists for the downgrade. The release at 0018 reads an outcome and a reason only from their
closed sets, so one attempt or job with a new value would fail to load there, and with it every page of
the job list that holds it. The downgrade writes such an attempt's outcome as ``unreachable``, the outcome
the earlier release gave it, and sets the reason ``not_connected`` to null; the kind ``unreachable``, the
message and ``payment_sent`` stay.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OUTCOMES_SINCE_0018 = frozenset({"not_connected"})
REASONS_SINCE_0018 = frozenset({"not_connected"})
_PAGE = 500  # jobs read at a time while their failures are rewritten


def upgrade() -> None:
    """Nothing to change: the new outcome and reason are written from now on."""


def downgrade() -> None:
    attempts = sa.table("lpb_attempts", sa.column("outcome", sa.String))
    new_outcome = attempts.c.outcome.in_(sorted(OUTCOMES_SINCE_0018))
    op.execute(sa.update(attempts).where(new_outcome).values(outcome="unreachable"))
    jobs = sa.table("lpb_jobs", sa.column("id", sa.String), sa.column("failure", sa.JSON))
    bind = op.get_bind()
    page = sa.select(jobs.c.id, jobs.c.failure).order_by(jobs.c.id).limit(_PAGE)
    last = ""
    while True:
        rows = bind.execute(page.where(jobs.c.id > last)).all()
        if not rows:
            return
        for job_id, failure in rows:
            if _not_connected(failure):
                bind.execute(
                    sa.update(jobs).where(jobs.c.id == job_id).values(failure=failure | {"reason": None})
                )
        last = rows[-1][0]


def _not_connected(failure: Any) -> bool:
    return isinstance(failure, dict) and failure.get("reason") in REASONS_SINCE_0018
