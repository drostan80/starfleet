"""sync_run — when each service was last compared with LCARS, and how that went

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
"""

from alembic import op

revision = "e1f2a3b4c5d6"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE sync_run (
            service     TEXT PRIMARY KEY CHECK (service IN ('anilist', 'mal', 'jellyfin')),
            ran_at      TEXT NOT NULL,
            ok          INTEGER NOT NULL,
            last_ok_at  TEXT,
            detail      TEXT
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE sync_run")
