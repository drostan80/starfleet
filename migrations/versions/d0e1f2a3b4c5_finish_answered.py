"""finish_answered — the finished titles whose card (score, keep) was answered

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
"""

from alembic import op

revision = "d0e1f2a3b4c5"
down_revision = "c9d0e1f2a3b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # target: a season id, or a film's show id
    op.execute("""
        CREATE TABLE finish_answered (
            target       TEXT PRIMARY KEY,
            answered_at  TEXT NOT NULL
        )
    """)
    # what already has a score was never asked for: do not start with the last days' titles
    now = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
    op.execute(f"""
        INSERT INTO finish_answered (target, answered_at)
        SELECT z.id, {now} FROM season z JOIN show s ON s.id = z.show_id
        WHERE z.status = 'completed' AND (z.score IS NOT NULL OR s.score IS NOT NULL)
        UNION SELECT id, {now} FROM show
        WHERE media_shape = 'movie' AND status = 'completed' AND score IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("DROP TABLE finish_answered")
