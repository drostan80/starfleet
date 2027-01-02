"""content_badge — what is in a show or film, for its badges (2027-01-02)

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
"""

from alembic import op

revision = "a3b4c5d6e7f8"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE content_badge (
            show_id     TEXT NOT NULL REFERENCES show (id) ON DELETE CASCADE,
            entry       INTEGER NOT NULL,  -- the AniList / MAL id it was said of; 0 = the whole show
            source      TEXT NOT NULL CHECK (source IN ('anilist', 'mal', 'ddd', 'tmdb', 'wikidata')),
            badge       TEXT NOT NULL,
            reason      TEXT NOT NULL,
            level       TEXT,              -- the source's own word for how strong
            spoiler     INTEGER NOT NULL DEFAULT 0,
            lights      INTEGER NOT NULL,  -- 2 the icon, 1 a pale one, 0 only listed behind it
            fetched_at  TEXT NOT NULL,     -- 'ddd' rows go after 30 days (their terms)
            PRIMARY KEY (show_id, entry, source, badge, reason)
        )
    """)
    op.execute("""
        CREATE TABLE content_badge_check (
            show_id     TEXT NOT NULL REFERENCES show (id) ON DELETE CASCADE,
            entry       INTEGER NOT NULL,
            source      TEXT NOT NULL,
            ref         TEXT,              -- the id this source knows the title by
            checked_at  TEXT NOT NULL,
            PRIMARY KEY (show_id, entry, source)
        )
    """)
    op.execute("""
        CREATE TABLE content_badge_hand (
            show_id     TEXT NOT NULL REFERENCES show (id) ON DELETE CASCADE,
            badge       TEXT NOT NULL,
            shown       INTEGER NOT NULL CHECK (shown IN (0, 1)),
            created_at  TEXT NOT NULL,
            PRIMARY KEY (show_id, badge)
        )
    """)


def downgrade() -> None:
    for table in ("content_badge_hand", "content_badge_check", "content_badge"):
        op.execute(f"DROP TABLE {table}")
