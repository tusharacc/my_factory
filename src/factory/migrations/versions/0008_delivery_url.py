"""tasks are merged, not proposed as pull requests: pr_url becomes delivery_url (design §22)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-26 18:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# SQLite renames a column in place (3.25+). A batch migration would rebuild ``tasks``, and
# dropping the old table fails while other tables' foreign keys point at it.


def upgrade() -> None:
    op.execute("ALTER TABLE tasks RENAME COLUMN pr_url TO delivery_url")


def downgrade() -> None:
    op.execute("ALTER TABLE tasks RENAME COLUMN delivery_url TO pr_url")
