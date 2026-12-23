"""show.release_date — a film's release day (a film has no episodes to take a date from), and
when it was last looked up

Revision ID: a7b8c9d0e1f2
Revises: f5a6b7c8d9e0
"""

from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "f5a6b7c8d9e0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE show ADD COLUMN release_date TEXT")
    op.execute("ALTER TABLE show ADD COLUMN release_checked_at TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE show DROP COLUMN release_checked_at")
    op.execute("ALTER TABLE show DROP COLUMN release_date")
