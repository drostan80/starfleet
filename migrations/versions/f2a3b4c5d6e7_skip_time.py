"""skip_time — AniSkip's answers: where an episode's intro and outro are (2027-01-02)

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
"""

from alembic import op

revision = "f2a3b4c5d6e7"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE skip_time (
            mal_id      INTEGER NOT NULL,
            episode     INTEGER NOT NULL,  -- as the MAL entry counts it
            length      INTEGER NOT NULL,  -- seconds, of the file it was asked for
            times       TEXT NOT NULL,     -- JSON [{kind, start, end}]; [] = none known
            asked_at    TEXT NOT NULL,
            PRIMARY KEY (mal_id, episode, length)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE skip_time")
