"""list_queue — changes waiting to be sent to AniList and MAL

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
"""

from alembic import op

revision = "c9d0e1f2a3b4"
down_revision = "b8c9d0e1f2a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE list_queue (
            id           INTEGER PRIMARY KEY,
            season_id    TEXT NOT NULL REFERENCES season (id) ON DELETE CASCADE,
            service      TEXT NOT NULL CHECK (service IN ('anilist', 'mal')),
            what         TEXT NOT NULL,
            value        TEXT,
            rev          INTEGER NOT NULL DEFAULT 1,
            queued_at    TEXT NOT NULL,
            tries        INTEGER NOT NULL DEFAULT 0,
            next_try_at  TEXT,
            last_error   TEXT,
            UNIQUE (season_id, service, what)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE list_queue")
