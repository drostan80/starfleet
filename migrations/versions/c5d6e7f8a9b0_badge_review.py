"""The weekly badge review: when a badge was first seen, and which ones the user validated.

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2027-01-02
"""

from alembic import op

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE content_badge ADD COLUMN first_at TEXT")
    op.execute("UPDATE content_badge SET first_at = fetched_at")
    # reviewed: decided in the review, not put on or taken off on a show's page
    op.execute("ALTER TABLE content_badge_hand ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE content_badge_hand ADD COLUMN pale INTEGER NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE content_badge_hand DROP COLUMN pale")
    op.execute("ALTER TABLE content_badge_hand DROP COLUMN reviewed")
    op.execute("ALTER TABLE content_badge DROP COLUMN first_at")
