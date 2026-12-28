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


# ── held / follow: the episodes stay with their part when the numbers move (R1.11d) ──


def _add(c, eid, season, episode, number, kind="special"):
    c.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, absolute_number, state,"
        " created_at, updated_at) VALUES (?, 's-psp001', ?, ?, ?, ?, 'unwatched', ?, ?)",
        (eid, season, episode, kind, number, NOW, NOW))


def _move(c, change):
    """Renumbers inside held/follow, as numbering.apply_plan does."""
    before = part_spans.held(c, "s-psp001")
    change()
    return part_spans.follow(c, "s-psp001", before)


def _episodes(c, zid):
    return [r[0] for r in c.execute(
        "SELECT DISTINCT e.season || '.' || e.episode FROM episode e JOIN season_span s ON"
        " s.season_id = ? AND e.absolute_number BETWEEN s.abs_from AND s.abs_to"
        " ORDER BY e.absolute_number", (zid,))]


def _shift(c, first, by=1):
    c.execute("UPDATE episode SET absolute_number = absolute_number + ? WHERE season = 1"
              " AND episode >= ?", (by, first))


def test_a_film_before_a_part_placed_by_hand_moves_it(conn):  # Apothecary Diaries S3
    _eps(conn, 24)
    _part(conn, "z-part01", 1, 12, [(1, 12)], manual=1)
    _part(conn, "z-part02", 2, 12, [(13, 24)], manual=1)

    def film():
        _shift(conn, 13)
        _add(conn, "e-film01", 0, 1, 13.0)
    assert _move(conn, film) == ["z-part02"]
    assert _spans(conn, "z-part01") == [(1, 12)] and _spans(conn, "z-part02") == [(14, 25)]
    row = conn.execute("SELECT abs_start, abs_end FROM season WHERE id = 'z-part02'").fetchone()
    assert tuple(row) == (14, 25)

    # its corrected date sorts it before the last episode of part 1
    def earlier():
        conn.execute("UPDATE episode SET absolute_number = 12 WHERE id = 'e-film01'")
        conn.execute("UPDATE episode SET absolute_number = 13 WHERE id = 'e-000012'")
    assert _move(conn, earlier) == ["z-part01"]
    assert _episodes(conn, "z-part01") == [f"1.{n}" for n in range(1, 13)]

    # and gone again: back where it was
    def gone():
        conn.execute("DELETE FROM episode WHERE id = 'e-film01'")
        _shift(conn, 12, -1)
    _move(conn, gone)
    assert _spans(conn, "z-part01") == [(1, 12)] and _spans(conn, "z-part02") == [(13, 24)]


def test_a_mini_arriving_inside_a_part_is_not_the_parts(conn):  # Chitose
    _eps(conn, 24)
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    _part(conn, "z-part02", 2, 12, [(13, 24)])
    assert _move(conn, lambda: _add(conn, "e-mini01", 0, 1, 15.5)) == ["z-part02"]
    assert _spans(conn, "z-part02") == [(13, 15), (16, 24)]
    assert _move(conn, lambda: None) == []  # nothing moved: nothing written


def test_new_episodes_join_between_and_into_the_room_left(conn):
    _eps(conn, 20)
    _part(conn, "z-part01", 1, 12, [(1, 12)], manual=1)
    _part(conn, "z-part02", 2, 12, [(13, 24)], manual=1)  # 21-24 are not known yet

    def film():
        _add(conn, "e-film01", 0, 1, 21.0)
    _move(conn, film)
    assert _spans(conn, "z-part02") == [(13, 20), (22, 25)]  # the room stays, behind the film
    assert _move(conn, lambda: None) == []

    def more():
        for i in range(21, 26):
            _add(conn, f"e-{i:06d}", 1, i, i + 1.0, "regular")
    _move(conn, more)
    assert _episodes(conn, "z-part02") == [f"1.{n}" for n in range(13, 25)]  # 25 is nobody's

    def inserted():  # TVDB puts one in the middle
        conn.execute("UPDATE episode SET absolute_number = absolute_number + 1"
                     " WHERE absolute_number >= 6")
        _add(conn, "e-insert", 1, 99, 6.0, "regular")
    _move(conn, inserted)
    assert "1.99" in _episodes(conn, "z-part01") and len(_episodes(conn, "z-part01")) == 13
    assert len(_episodes(conn, "z-part02")) == 12


def test_a_part_that_lost_every_episode_is_left_for_the_check(conn):
    _eps(conn, 12)
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    assert _move(conn, lambda: conn.execute("DELETE FROM episode")) == []
    assert _spans(conn, "z-part01") == [(1, 12)]


def test_a_special_without_a_date_is_not_the_end_of_the_show(conn):
    _eps(conn, 20)
    _part(conn, "z-part02", 2, 12, [(13, 24)], manual=1)
    _move(conn, lambda: _add(conn, "e-undatd", 0, 1, 5000.1))
    assert _spans(conn, "z-part02") == [(13, 24)]

    def film():
        _shift(conn, 13)
        _add(conn, "e-film01", 0, 2, 13.0)
    _move(conn, film)
    assert _spans(conn, "z-part02") == [(14, 25)]


@pytest.mark.parametrize("episode", [13, 18, 24])
def test_an_episode_that_comes_back_under_another_id_is_still_the_parts(conn, episode):
    _eps(conn, 24)
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    _part(conn, "z-part02", 2, 12, [(13, 24)])
    conn.execute("DELETE FROM episode WHERE season = 1 AND episode = ?", (episode,))

    def back_and_a_film_before():
        _shift(conn, 13)
        _add(conn, "e-newrow", 1, episode, episode + 1.0, "regular")
        _add(conn, "e-film01", 0, 1, 13.0)
    _move(conn, back_and_a_film_before)
    assert _episodes(conn, "z-part02") == [f"1.{n}" for n in range(13, 25)]
    assert _episodes(conn, "z-part01") == [f"1.{n}" for n in range(1, 13)]
