"""The session's relay (ISS-27, D70 point 2 as amended).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-08

Adds ``lpb_sessions.relay``, how a session's relayed WebSocket carries its start and end: ``verbatim``
(the default) adds no frame, ``frames`` sends the engine's start and end frames around the app's. It is
the caller's wire protocol and not an operator's setting, so no route writes it yet; the column exists
because a session's row records what it chose. The upgrade changes no row: every existing session
relays verbatim, which the server default fills in (``NOT NULL`` would fail without it).

The column is added here and not inside 0020 because 0020 is already the head on ``releases/m4``: a
database stamped ``0020`` never runs that file again, so it would never gain the column the store
reads and writes (Cursor, #227).

The downgrade drops the column; nothing else a session keeps references it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "lpb_sessions",
        sa.Column("relay", sa.String(16), nullable=False, server_default="verbatim"),
    )


def downgrade() -> None:
    op.drop_column("lpb_sessions", "relay")
