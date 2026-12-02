"""The failure reasons of ISS-28: why a job was interrupted, and that a queued job expired (D71).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-02

No table and no column changes. ``Failure.reason``, held in ``lpb_jobs.failure``, gains three values that
this release writes: ``restart`` and ``final_save_failed`` on an ``interrupted`` job, and ``queue_expired``
on an async job that failed ``no_capacity`` because it was never dispatched. The upgrade changes no row:
a job stored before keeps no reason and reads as it did, its ``category`` and ``recovery`` computed from
its kind.

The revision exists for the downgrade, and so that an engine of the earlier release refuses to start
against a database this release has written to. That release reads a reason only from its closed set,
so one job with a new reason would fail to load there, and with it every page of the job list that holds
it. The downgrade removes these three reasons from every stored failure, a page of jobs at a time: the
reason becomes null, and the kind, the message and ``payment_sent``, which say what happened, stay.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REASONS_SINCE_0017 = frozenset({"restart", "final_save_failed", "queue_expired"})
_PAGE = 500  # jobs read at a time while their failures are rewritten


def upgrade() -> None:
    """Nothing to change: the new reasons are written from now on, and earlier jobs keep none."""


def downgrade() -> None:
    jobs = sa.table("lpb_jobs", sa.column("id", sa.String), sa.column("failure", sa.JSON))
    bind = op.get_bind()
    page = sa.select(jobs.c.id, jobs.c.failure).order_by(jobs.c.id).limit(_PAGE)
    last = ""
    while True:
        rows = bind.execute(page.where(jobs.c.id > last)).all()
        if not rows:
            return
        for job_id, failure in rows:
            if _has_new_reason(failure):
                bind.execute(
                    sa.update(jobs).where(jobs.c.id == job_id).values(failure=failure | {"reason": None})
                )
        last = rows[-1][0]


def _has_new_reason(failure: Any) -> bool:
    return isinstance(failure, dict) and failure.get("reason") in REASONS_SINCE_0017
