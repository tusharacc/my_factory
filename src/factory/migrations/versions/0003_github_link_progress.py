"""github link progress (M5 watcher)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-13 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("github_links", schema=None) as batch_op:
        batch_op.add_column(sa.Column("last_event_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("closed_at", sa.DateTime(), nullable=True))
    # Until M5 `factory add` marked every project watched, but nothing watched. The watcher
    # now comments on GitHub issues, so watching is opt-in (`factory watch`): start unwatched.
    op.execute("UPDATE projects SET watched = 0")


def downgrade() -> None:
    with op.batch_alter_table("github_links", schema=None) as batch_op:
        batch_op.drop_column("closed_at")
        batch_op.drop_column("last_event_id")
