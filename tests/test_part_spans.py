"""part_spans: a part's span follows the episodes (Romeria Senki, Chitose — 2026-11-06)."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lcars import part_spans, rulecheck

NOW = "2026-01-01T00:00:00Z"


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "ps.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "LCARS_DATABASE_URL": f"sqlite:///{path}"},
        check=True, capture_output=True)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_english, primary_title, status,"
        " tracked, created_at, updated_at)"
        " VALUES ('s-psp001', 'episodic', 'anime', 'Show', 'english', 'watching', 1, ?, ?)",
        (NOW, NOW))
    c.execute(
        "INSERT INTO season (id, show_id, season_number, part_number, kind, source, status,"
        " created_at, updated_at) VALUES ('z-parent', 's-psp001', 1, 1, 'tvdb_season', 'manual',"
        " 'watching', ?, ?)", (NOW, NOW))
    c.execute("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES ('z-parent', 1, 30)")
    yield c
    c.close()


def _eps(c, n, special_after=None):
    for i in range(1, n + 1):
        c.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, absolute_number, state,"
            " season_id, created_at, updated_at) VALUES (?, 's-psp001', 1, ?, 'regular', ?,"
            " 'unwatched', 'z-parent', ?, ?)", (f"e-{i:06d}", i, float(i), NOW, NOW))
    for k, a in enumerate(special_after or []):  # special episodes numbered between
        c.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, absolute_number, state,"
            " created_at, updated_at)"
            " VALUES (?, 's-psp001', 0, ?, 'special', ?, 'unwatched', ?, ?)",
            (f"e-sp{k:04d}", k + 1, a, NOW, NOW))


def _part(c, zid, number, total, spans=(), manual=0):
    c.execute(
        "INSERT INTO season (id, show_id, season_number, part_number, kind, parent_id, anilist_id,"
        " source, status, manual_override, episode_total, created_at, updated_at)"
        " VALUES (?, 's-psp001', 1, ?, 'part', 'z-parent', ?, 'auto', 'planned', ?, ?, ?, ?)",
        (zid, number, 1000 + number, manual, total, NOW, NOW))
    for a, b in spans:
        c.execute("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, ?, ?)",
                  (zid, a, b))


def _spans(c, zid):
    return [tuple(r) for r in c.execute(
        "SELECT abs_from, abs_to FROM season_span WHERE season_id = ? ORDER BY abs_from", (zid,))]


def test_parts_without_a_span_divide_the_season_by_their_counts(conn):  # Romeria
    _eps(conn, 24)
    _part(conn, "z-part01", 1, 12)
    _part(conn, "z-part02", 2, 12)
    out = part_spans.repair_all(conn)
    assert out["parts"] == 2 and out["shows"] == ["s-psp001"]
    assert _spans(conn, "z-part01") == [(1.0, 12.0)] and _spans(conn, "z-part02") == [(13.0, 24.0)]
    row = conn.execute("SELECT abs_start, abs_end FROM season WHERE id = 'z-part02'").fetchone()
    assert (row[0], row[1]) == (13, 24)


def test_the_last_part_grows_to_its_count_and_skips_specials(conn):  # Chitose
    _eps(conn, 25, special_after=[15.1, 15.2, 16.5])
    _part(conn, "z-part01", 1, 13, [(1, 13)])
    _part(conn, "z-part02", 2, 11, [(14, 15)])
    part_spans.repair_all(conn)
    assert _spans(conn, "z-part01") == [(1.0, 13.0)]
    # 14..24 = its 11 episodes; the specials 15.x/16.5 stay out; episode 25 is nobody's yet
    assert _spans(conn, "z-part02") == [(14.0, 15.0), (16.0, 16.0), (17.0, 24.0)]


def test_nothing_is_derived_without_an_anilist_count(conn):  # Attack on Titan S4
    _eps(conn, 20)
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    _part(conn, "z-part02", 2, None, [(13, 14)])
    assert part_spans.repair_all(conn)["parts"] == 0
    assert _spans(conn, "z-part02") == [(13.0, 14.0)]


def test_a_season_holding_its_own_list_entry_is_left_alone(conn):  # Mushoku S3
    _eps(conn, 14)
    conn.execute("UPDATE season SET anilist_id = 178789 WHERE id = 'z-parent'")
    _part(conn, "z-part02", 2, 11)
    assert part_spans.repair_all(conn)["parts"] == 0
    assert _spans(conn, "z-part02") == []


def test_a_settled_season_is_left_alone(conn):
    _eps(conn, 24)
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    _part(conn, "z-part02", 2, 12, [(13, 24)])
    assert part_spans.repair_all(conn) == {"parts": 0, "shows": []}


def test_a_part_placed_by_hand_is_never_moved(conn):
    _eps(conn, 24)
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    _part(conn, "z-part02", 2, 12, [(13, 14)], manual=1)
    assert part_spans.repair_all(conn)["parts"] == 0
    assert _spans(conn, "z-part02") == [(13.0, 14.0)]


def test_a_middle_part_with_no_count_is_not_guessed(conn):
    _eps(conn, 24)
    _part(conn, "z-part01", 1, None)
    _part(conn, "z-part02", 2, 12, [(13, 24)])
    part_spans.repair_all(conn)
    assert _spans(conn, "z-part01") == []


def test_rulecheck_sees_a_part_with_no_span_and_episodes_no_part_holds(conn):
    _eps(conn, 24)
    _part(conn, "z-part01", 1, 12)
    _part(conn, "z-part02", 2, 12, [(13, 18)])
    conn.commit()
    found = {f.rule: f for f in rulecheck.run(conn)}
    assert found["R1.11"].count == 1                       # the span-less part, no longer hidden
    assert found["R1.11c"].count == 1 and "18 episodes in no part" in found["R1.11c"].samples[0]
    part_spans.repair_all(conn)
    conn.commit()
    found = {f.rule: f for f in rulecheck.run(conn)}
    assert found["R1.11"].count == 0 and found["R1.11c"].count == 0
