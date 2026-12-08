"""A metered stream the orchestrator released (ISS-28, T17).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-02

No table and no column changes. ``Failure.reason``, held in ``lpb_jobs.failure``, gains ``released``: a
streamed job whose paying session the orchestrator released while it ran (a metered renewal answered 404)
ends ``uncertain``, ``abandoned`` with this reason, however cleanly the runner then ended the stream. The
upgrade changes no row: a stream that ended before kept the state it had.

The revision exists for the downgrade. The release at 0021 reads a reason only from its closed set, so
one job with this reason would fail to load there, and with it every page of the job list that holds it.
The downgrade sets the reason to null, a page of jobs at a time; the kind ``abandoned``, the message, the
state and ``payment_sent``, which say what happened, stay.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REASONS_SINCE_0021 = frozenset({"released"})
_PAGE = 500  # jobs read at a time on the way down


def upgrade() -> None:
    """Nothing to change: a stream the orchestrator releases is given the reason from now on."""


def downgrade() -> None:
    """``released`` back to no reason, which 0021 reads; the rest of each failure stays."""
    jobs = sa.table("lpb_jobs", sa.column("id", sa.String), sa.column("failure", sa.JSON))
    bind = op.get_bind()
    page = sa.select(jobs.c.id, jobs.c.failure).order_by(jobs.c.id).limit(_PAGE)
    last = ""
    while True:
        rows = bind.execute(page.where(jobs.c.id > last)).all()
        if not rows:
            return
        for job_id, failure in rows:
            if _released(failure):
                bind.execute(
                    sa.update(jobs).where(jobs.c.id == job_id).values(failure=failure | {"reason": None})
                )
        last = rows[-1][0]


def _released(failure: Any) -> bool:
    return isinstance(failure, dict) and failure.get("reason") in REASONS_SINCE_0021
