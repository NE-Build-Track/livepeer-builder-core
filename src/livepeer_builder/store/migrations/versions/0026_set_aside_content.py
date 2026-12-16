"""The content of a usage row cost sync set aside (ISS-35, #158).

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-15

``lpb_usage_set_aside`` named the row, and its content went to one log line written after the record had
committed: an engine killed between the two lost it for good. ``content`` keeps up to 2000 characters of
the row as received, written with the record. It is null for a record from before this revision, whose
content is in the log of that time. A downgrade drops the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("lpb_usage_set_aside", sa.Column("content", sa.String(2000), nullable=True))


def downgrade() -> None:
    op.drop_column("lpb_usage_set_aside", "content")
