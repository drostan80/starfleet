"""show.art_checked_at — when the art refresh last visited the show

Revision ID: f5a6b7c8d9e0
Revises: e4f5a6b7c8d9
"""

from alembic import op

revision = "f5a6b7c8d9e0"
down_revision = "e4f5a6b7c8d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE show ADD COLUMN art_checked_at TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE show DROP COLUMN art_checked_at")
