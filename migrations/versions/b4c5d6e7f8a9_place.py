"""The real places of a show or film: Anitabi's spots and Wikidata's filming places (places.py).

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
Create Date: 2027-01-02
"""

from alembic import op

revision = "b4c5d6e7f8a9"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE place (
            id          INTEGER PRIMARY KEY,
            show_id     TEXT NOT NULL REFERENCES show (id) ON DELETE CASCADE,
            source      TEXT NOT NULL CHECK (source IN ('anitabi', 'wikidata')),
            entry       INTEGER NOT NULL,  -- AniList id, or minus the MAL id; 0 = the whole show
            ref         TEXT NOT NULL,     -- the place's id at its source
            name        TEXT NOT NULL,
            lat         REAL,
            lon         REAL,
            broad       INTEGER NOT NULL DEFAULT 0,  -- a country or region: named, not pinned
            number      INTEGER,           -- the episode's number in its entry
            second      INTEGER,
            image       TEXT,
            origin      TEXT,
            origin_url  TEXT,
            UNIQUE (show_id, source, entry, ref)
        )
    """)
    op.execute("""
        CREATE TABLE place_check (
            show_id     TEXT NOT NULL REFERENCES show (id) ON DELETE CASCADE,
            source      TEXT NOT NULL,
            entry       INTEGER NOT NULL,
            checked_at  TEXT NOT NULL,
            PRIMARY KEY (show_id, source, entry)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE place_check")
    op.execute("DROP TABLE place")
