"""AniList's air-date reconcile for a TVDB season split into parts (cours), each with its own
AniList entry (Kusuriya no Hitorigoto S3, 10-05): AniList's episode N is the N-th episode of the
PART, and the part's count — not the whole season's — is what AniList's count is compared with."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lcars import anilist_client, config, metadata, util

NOW = "2026-10-05T00:00:00Z"
P1 = 1760000000  # a Thursday, 2025-10-09
WEEK = 7 * 86400


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "parts.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "LCARS_DATABASE_URL": f"sqlite:///{path}"},
        check=True, capture_output=True)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_romaji, primary_title, status,"
        " tracked, created_at, updated_at)"
        " VALUES ('s-prt001', 'episodic', 'anime', 'P', 'romaji', 'watching', 1, ?, ?)",
        (NOW, NOW))
    c.execute(
        "INSERT INTO season (id, show_id, season_number, kind, status, source, created_at,"
        " updated_at) VALUES ('z-prt000', 's-prt001', 3, 'tvdb_season', 'watching', 'manual',"
        " ?, ?)", (NOW, NOW))
    parts = (("z-prt001", 1, 195516, 49, 60), ("z-prt002", 2, 200927, 61, 72))
    for zid, part, al, lo, hi in parts:
        c.execute(
            "INSERT INTO season (id, show_id, season_number, part_number, kind, parent_id,"
            " anilist_id, source, status, created_at, updated_at)"
            " VALUES (?, 's-prt001', 3, ?, 'part', 'z-prt000', ?, 'manual', 'watching', ?, ?)",
            (zid, part, al, NOW, NOW))
        c.execute("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, ?, ?)",
                  (zid, lo, hi))
    for n in range(1, 25):
        c.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, absolute_number,"
            " air_date_utc, air_date_source, state, season_id, created_at, updated_at)"
            " VALUES (?, 's-prt001', 3, ?, 'regular', ?, NULL, NULL, 'unwatched', 'z-prt000',"
            " ?, ?)",
            (f"e-prt{n:03d}", n, 48 + n, NOW, NOW))
    c.commit()
    config.set_current(config.Config())
    yield c
    c.close()


def _schedule(monkeypatch, per_entry):
    def fake(anilist_id, *a, **kw):
        start = per_entry[anilist_id]
        if start is None:
            return None
        nodes = [{"episode": n, "airingAt": start + (n - 1) * WEEK} for n in range(1, 13)]
        return {"episodes": 12, "nodes": nodes}

    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", fake)


def test_each_part_gets_its_own_schedule_on_its_own_episodes_and_no_review(conn, monkeypatch):
    _schedule(monkeypatch, {195516: P1, 200927: P1 + 20 * WEEK})
    metadata._reconcile_air_dates(conn, {"id": "s-prt001"})

    dates = {r["episode"]: r["air_date_utc"] for r in conn.execute(
        "SELECT episode, air_date_utc FROM episode WHERE show_id = 's-prt001'")}
    assert dates[1] == util.unix_to_iso(P1)
    assert dates[12] == util.unix_to_iso(P1 + 11 * WEEK)
    assert dates[13] == util.unix_to_iso(P1 + 20 * WEEK)        # part 2's first, not part 1's
    assert dates[24] == util.unix_to_iso(P1 + 31 * WEEK)
    assert conn.execute("SELECT COUNT(*) FROM pending_review").fetchone()[0] == 0  # no split guard


def test_a_part_with_no_schedule_yet_leaves_its_episodes_alone(conn, monkeypatch):
    _schedule(monkeypatch, {195516: P1, 200927: None})  # part 2 announced, no dates
    metadata._reconcile_air_dates(conn, {"id": "s-prt001"})
    dates = {r["episode"]: r["air_date_utc"] for r in conn.execute(
        "SELECT episode, air_date_utc FROM episode WHERE show_id = 's-prt001'")}
    assert dates[1] is not None and dates[13] is None


def test_an_old_wrong_entry_review_closes_itself_once_the_schedule_agrees(conn, monkeypatch):
    # Kanojo no Tomodachi: Sonarr's dates were wrong when the review opened; refreshed, they agree
    from lcars import pending_review

    pending_review.open_or_extend(
        conn, "season", "z-prt001", "anilist_id", "anilist", None,
        "season 3: AniList media 195516's airing schedule is ~5451 days from Sonarr's own dates")
    conn.commit()
    _schedule(monkeypatch, {195516: P1, 200927: P1 + 20 * WEEK})
    metadata._reconcile_air_dates(conn, {"id": "s-prt001"})
    assert conn.execute("SELECT COUNT(*) FROM pending_review WHERE resolved_at IS NULL"
                        ).fetchone()[0] == 0


# --- a date AniList has withdrawn (Romelia War Chronicle, 12-27) --------------
# The entry listed 24 weekly episodes; AniList then made it 12 and announced the second cour as an
# entry of its own with no dates. Episodes 13-24 kept the old weekly dates.


def _iso(days):
    return util.utc_iso_offset(days)


def _unix(days):
    import time

    return int(time.time()) + days * 86400


def _old_weekly_dates(conn):
    """24 weekly AniList dates: episode 12 a week ago, 13 today, 14 in a week..."""
    for n in range(1, 25):
        _date(conn, n, (n - 13) * 7 - 1, "anilist")
        _candidate(conn, n, (n - 13) * 7 - 1, "anilist")
    conn.execute("UPDATE episode SET state = 'watched' WHERE episode <= 12")
    conn.commit()


def _date(conn, n, days, source):
    conn.execute("UPDATE episode SET air_date_utc = ?, air_date_source = ? WHERE id = ?",
                 (_iso(days), source, f"e-prt{n:03d}"))


def _candidate(conn, n, days, source):
    conn.execute(
        "INSERT INTO episode_air_candidate (episode_id, source, channel, air_date_utc, precision,"
        " first_air_date_utc, fetched_at) VALUES (?, ?, '', ?, 'time', ?, ?)",
        (f"e-prt{n:03d}", source, _iso(days), _iso(days), NOW))


def _answers(monkeypatch, per_entry):
    def fake(anilist_id, *a, **kw):
        answer = per_entry[anilist_id]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", fake)


def _entry(count, first_day=None, complete=True):
    nodes = [] if first_day is None else [
        {"episode": n, "airingAt": _unix(first_day + (n - 1) * 7)} for n in range(1, count + 1)]
    return {"episodes": count, "nodes": nodes, "complete": complete}


def _dates(conn):
    return {r["episode"]: r["air_date_utc"] for r in conn.execute(
        "SELECT episode, air_date_utc FROM episode WHERE show_id = 's-prt001'")}


def _refresh(conn):
    from lcars import air_sources

    metadata._reconcile_air_dates(conn, {"id": "s-prt001"})
    air_sources.refresh_show_schedules(conn, "s-prt001")


COUR1 = -85  # the first cour's first day, so that episode 12 aired 8 days ago


def test_a_second_cour_that_lost_its_dates_becomes_undated_then_takes_the_new_ones(
        conn, monkeypatch):
    from lcars import numbering

    _old_weekly_dates(conn)
    conn.execute("INSERT INTO season_air_choice (season_id, source, channel, chosen_at)"
                 " VALUES ('z-prt000', 'anidb', '', ?)", (NOW,))  # as on production
    before = _dates(conn)
    _answers(monkeypatch, {195516: _entry(12, COUR1), 200927: _entry(12)})
    _refresh(conn)
    dates = _dates(conn)
    assert [dates[n] for n in range(1, 13)] == [before[n] for n in range(1, 13)]
    assert all(dates[n] is None for n in range(13, 25))
    _refresh(conn)  # nothing brings the old date back
    assert _dates(conn)[13] is None

    numbering.renumber_show(conn, "s-prt001")
    # (this fixture's spans start at 49; the renumber starts the show at 1)
    conn.execute("UPDATE season_span SET abs_from = 1, abs_to = 12 WHERE season_id = 'z-prt001'")
    conn.execute("UPDATE season_span SET abs_from = 13, abs_to = 24 WHERE season_id = 'z-prt002'")
    _answers(monkeypatch, {195516: _entry(12, COUR1), 200927: _entry(12, 100)})
    _refresh(conn)
    dates = _dates(conn)
    assert dates[13][:10] == _iso(100)[:10] and dates[24][:10] == _iso(177)[:10]


def test_an_entry_that_shrank_before_the_parts_exist_withdraws_the_rest(conn, monkeypatch):
    _old_weekly_dates(conn)
    conn.execute("DELETE FROM season_span")
    conn.execute("DELETE FROM season WHERE kind = 'part'")
    conn.execute("UPDATE season SET anilist_id = 195516 WHERE id = 'z-prt000'")
    _answers(monkeypatch, {195516: _entry(12, COUR1)})
    _refresh(conn)
    assert _dates(conn)[12] is not None and _dates(conn)[13] is None


def test_a_season_entry_does_not_withdraw_what_a_part_entry_lists(conn, monkeypatch):
    _old_weekly_dates(conn)
    conn.execute("UPDATE season SET anilist_id = 111 WHERE id = 'z-prt000'")
    _answers(monkeypatch, {111: _entry(12, COUR1), 195516: _entry(12, COUR1),
                           200927: _entry(12, -1)})
    _refresh(conn)
    assert all(_dates(conn).values())


@pytest.mark.parametrize("answer", [
    _entry(12, complete=False), None, anilist_client.AniListError("down")])
def test_a_partial_missing_or_failed_answer_withdraws_nothing(conn, monkeypatch, answer):
    _old_weekly_dates(conn)
    before = _dates(conn)
    _answers(monkeypatch, {195516: _entry(12, COUR1), 200927: answer})
    try:
        metadata._reconcile_air_dates(conn, {"id": "s-prt001"})
    except anilist_client.AniListError:
        pass
    assert _dates(conn) == before


def test_watched_downloaded_manual_and_other_sources_dates_are_kept(conn, monkeypatch):
    _old_weekly_dates(conn)
    conn.execute("UPDATE episode SET state = 'watched' WHERE episode = 13")
    conn.execute("UPDATE episode SET available_via_sonarr = 'available' WHERE episode = 14")
    _date(conn, 15, 13, "manual")
    _date(conn, 16, 20, "animeschedule")
    _candidate(conn, 17, 30, "animeschedule")  # another source takes over
    before = _dates(conn)
    _answers(monkeypatch, {195516: _entry(12, COUR1), 200927: _entry(12)})
    _refresh(conn)
    dates = _dates(conn)
    assert [dates[n] for n in (13, 14, 15, 16)] == [before[n] for n in (13, 14, 15, 16)]
    assert dates[17] == _iso(30) or dates[17][:10] == _iso(30)[:10]
    assert dates[18] is None
