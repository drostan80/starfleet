"""An index on episode.season_id: "the episodes of this season" read the whole table

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
"""

from alembic import op

revision = "b8c9d0e1f2a3"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS ix_episode_season_id ON episode (season_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_episode_season_id")
