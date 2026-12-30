"""Status engine (PLAN-CODE phase 4) — RULEBOOK R2.7, R2.13–R2.19."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lcars import status_rules

NOW = "2026-01-01T00:00:00Z"
PAST = "2020-01-01T00:00:00Z"
FUTURE = "2099-01-01T00:00:00Z"


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "status.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "LCARS_DATABASE_URL": f"sqlite:///{path}"},
        check=True,
        capture_output=True,
    )
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    c.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_english, primary_title,"
        " status, created_at, updated_at)"
        " VALUES ('s-stat01', 'episodic', 'anime', 'Show', 'english', 'planned', ?, ?)",
        (NOW, NOW),
    )
    yield c
    c.close()


def _season(conn, zid, n, status, *, kind="tvdb_season", parent=None, part=1, manual=0):
    conn.execute(
        "INSERT INTO season (id, show_id, season_number, part_number, source, status, kind,"
        " parent_id, status_set_manually, created_at, updated_at)"
        " VALUES (?, 's-stat01', ?, ?, 'manual', ?, ?, ?, ?, ?, ?)",
        (zid, n, part, status, kind, parent, manual, NOW, NOW),
    )


def _eps(conn, season, count, *, air=PAST, state="unwatched", start_abs=None):
    for e in range(1, count + 1):
        conn.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,"
            " absolute_number, created_at, updated_at)"
            " VALUES (?, 's-stat01', ?, ?, 'regular', ?, ?, ?, ?, ?)",
            (f"e-{season}{e:05d}", season, e, air, state,
             None if start_abs is None else start_abs + e - 1, NOW, NOW),
        )


def _span(conn, zid, a, b):
    conn.execute("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, ?, ?)",
                 (zid, a, b))


def _status(conn, zid):
    return conn.execute("SELECT status FROM season WHERE id = ?", (zid,)).fetchone()[0]


def _show(conn):
    return conn.execute("SELECT status FROM show WHERE id = 's-stat01'").fetchone()[0]


def _watch(conn, season, episode):
    conn.execute(
        "UPDATE episode SET state = 'watched' WHERE season = ? AND episode = ?", (season, episode)
    )


def test_show_follows_its_last_non_skipped_season(conn):
    _season(conn, "z-s10000", 1, "completed")
    _season(conn, "z-s20000", 2, "planned")
    _season(conn, "z-s30000", 3, "skipped")
    assert status_rules.derive_show_status(conn, "s-stat01") == "planned"  # R2.13


def test_every_season_skipped_makes_the_show_skipped(conn):
    _season(conn, "z-s10000", 1, "skipped")
    assert status_rules.derive_show_status(conn, "s-stat01") == "skipped"


def test_planned_season_with_a_watched_episode_becomes_watching(conn):
    _season(conn, "z-s10000", 1, "planned")
    _eps(conn, 1, 3)
    _watch(conn, 1, 1)
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "watching"  # R2.14
    assert _show(conn) == "watching"


@pytest.mark.parametrize("status", ["paused", "dropped", "watching"])
def test_every_episode_watched_completes_the_level(conn, status):
    _season(conn, "z-s10000", 1, status)
    conn.execute("UPDATE season SET episode_total = 2 WHERE id = 'z-s10000'")  # R2.15a: confirmed
    _eps(conn, 1, 2, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "completed"  # R2.15, paused/dropped included


def test_a_skipped_season_is_not_completed_by_watches(conn):
    _season(conn, "z-s10000", 1, "skipped")
    _eps(conn, 1, 1, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "skipped"


def test_setting_completed_asks_before_marking_unaired_episodes(conn):
    _season(conn, "z-s10000", 1, "watching")
    _eps(conn, 1, 1)
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, created_at,"
        " updated_at) VALUES ('e-futur1', 's-stat01', 1, 2, 'regular', ?, ?, ?)",
        (FUTURE, NOW, NOW),
    )
    with pytest.raises(status_rules.NeedsConfirmation, match="1 unaired"):
        status_rules.set_level_status(conn, "z-s10000", "completed", "web")
    fx = status_rules.set_level_status(conn, "z-s10000", "completed", "web", confirmed=True)
    states = {r[0] for r in conn.execute("SELECT state FROM episode")}
    assert states == {"watched"}  # R2.7: all of them, unaired included
    assert len(fx.watched) == 2
    assert conn.execute("SELECT COUNT(*) FROM watch_event").fetchone()[0] == 2


def test_new_season_after_a_stop_is_skipped_and_after_progress_planned(conn):
    _season(conn, "z-s10000", 1, "completed")
    assert status_rules.new_season_status(conn, "s-stat01", 2) == "planned"  # R2.16
    _season(conn, "z-s20000", 2, "dropped")
    assert status_rules.new_season_status(conn, "s-stat01", 3) == "skipped"


def test_earlier_season_found_late_is_skipped(conn):
    _season(conn, "z-s30000", 3, "watching")
    assert status_rules.new_season_status(conn, "s-stat01", 2) == "skipped"  # R2.19


def test_dropping_a_season_skips_later_auto_planned_ones(conn):
    _season(conn, "z-s10000", 1, "completed")
    _season(conn, "z-s20000", 2, "watching")
    _season(conn, "z-s30000", 3, "planned")  # auto-added
    status_rules.set_level_status(conn, "z-s20000", "dropped", "web")
    assert _status(conn, "z-s30000") == "skipped"  # R2.16 / Q-J3
    assert _show(conn) == "dropped"  # R2.13: last non-skipped season


def test_later_seasons_you_set_planned_are_skipped_only_after_a_warning(conn):
    _season(conn, "z-s10000", 1, "watching")
    _season(conn, "z-s20000", 2, "planned", manual=1)
    with pytest.raises(status_rules.NeedsConfirmation, match="you set planned"):
        status_rules.set_level_status(conn, "z-s10000", "paused", "web")
    assert _status(conn, "z-s10000") == "watching"
    status_rules.set_level_status(conn, "z-s10000", "paused", "web", confirmed=True)
    assert _status(conn, "z-s20000") == "skipped"  # Q-J4


def test_show_status_goes_on_the_last_non_skipped_season(conn):
    _season(conn, "z-s10000", 1, "completed")
    _season(conn, "z-s20000", 2, "watching")
    _season(conn, "z-s30000", 3, "skipped")
    status_rules.set_show_status(conn, "s-stat01", "paused", "web", confirmed=True)  # R2.13b (1)
    # R2.13a
    assert (_status(conn, "z-s10000"), _status(conn, "z-s20000")) == ("completed", "paused")
    assert _show(conn) == "paused"


def test_tvdb_season_cascades_to_parts_but_a_completed_part_stays(conn):
    _season(conn, "z-s20000", 2, "watching")
    _season(conn, "z-p10000", 2, "completed", kind="part", parent="z-s20000")
    _season(conn, "z-p20000", 2, "planned", kind="part", parent="z-s20000", part=2)
    status_rules.set_level_status(conn, "z-s20000", "dropped", "web")
    # R2.18
    assert (_status(conn, "z-p10000"), _status(conn, "z-p20000")) == ("completed", "dropped")


def test_tvdb_season_status_comes_from_its_parts(conn):
    _season(conn, "z-s20000", 2, "planned")
    _season(conn, "z-p10000", 2, "planned", kind="part", parent="z-s20000")
    _season(conn, "z-p20000", 2, "planned", kind="part", parent="z-s20000", part=2)
    _span(conn, "z-s20000", 1, 4)
    _span(conn, "z-p10000", 1, 2)
    _span(conn, "z-p20000", 3, 4)
    conn.execute("UPDATE season SET episode_total = 2 WHERE id = 'z-p10000'")  # R2.15a
    _eps(conn, 2, 4, start_abs=1)
    _watch(conn, 2, 1)
    _watch(conn, 2, 2)
    status_rules.after_episodes_changed(conn, "s-stat01")
    # Part 1 completed, part 2 planned → the TVDB season is watching (R2.18).
    assert (_status(conn, "z-p10000"), _status(conn, "z-p20000")) == ("completed", "planned")
    assert _status(conn, "z-s20000") == "watching"
    assert _show(conn) == "watching"


def test_a_season_without_a_status_changes_nothing(conn):
    conn.execute("UPDATE show SET status = 'watching'")
    _season(conn, "z-s10000", 1, None)
    status_rules.recompute_show(conn, "s-stat01", "test")
    assert _show(conn) == "watching"


def test_episodes_of_a_skipped_season_are_not_followed(conn):
    # R2.10: no calendar/next-up/backlog, availability or air-date updates.
    _season(conn, "z-s10000", 1, "watching")
    _season(conn, "z-s20000", 2, "skipped")
    _eps(conn, 1, 1)
    _eps(conn, 2, 1)
    followed = [r[0] for r in conn.execute(
        f"SELECT season FROM episode WHERE {status_rules.followed_sql()}")]
    assert followed == [1]
    assert status_rules.episode_followed(conn, "e-100001")
    assert not status_rules.episode_followed(conn, "e-200001")


# ── R2.13b: skipped picked on the show ─────────────────────────────────


def test_skipping_a_show_never_watched_makes_it_skipped(conn):
    _season(conn, "z-s10000", 1, "planned")
    status_rules.set_show_status(conn, "s-stat01", "skipped", "web")
    assert _status(conn, "z-s10000") == "skipped"
    assert _show(conn) == "skipped"


def test_skipping_after_a_completed_season_reads_dropped(conn):
    _season(conn, "z-s10000", 1, "completed")
    _season(conn, "z-s20000", 2, "planned")
    _season(conn, "z-s30000", 3, "planned")
    status_rules.set_show_status(conn, "s-stat01", "skipped", "web")
    statuses = [_status(conn, z) for z in ("z-s10000", "z-s20000", "z-s30000")]
    assert statuses == ["completed", "skipped", "skipped"]
    assert _show(conn) == "dropped"  # the one exception to R2.13


# ── R2.13c: dropped picked on the show after a completed season ───────


def _completed_with_count(conn, zid, n, count):
    _season(conn, zid, n, "completed")
    conn.execute("UPDATE season SET episode_total = ? WHERE id = ?", (count, zid))
    _eps(conn, n, count, state="watched")


def test_dropping_after_a_completed_season_keeps_it_completed_and_skips_later_ones(conn):
    # Made in Abyss: every episode watched, count confirmed (R2.15b would flip a season
    # set dropped straight back to completed); S3 was auto-added planned.
    _completed_with_count(conn, "z-s10000", 1, 3)
    _completed_with_count(conn, "z-s20000", 2, 3)
    _season(conn, "z-s30000", 3, "planned")
    status_rules.set_show_status(conn, "s-stat01", "dropped", "web")
    statuses = [_status(conn, z) for z in ("z-s10000", "z-s20000", "z-s30000")]
    assert statuses == ["completed", "completed", "skipped"]
    assert _show(conn) == "dropped"


def test_the_drop_holds_when_the_last_season_is_the_completed_one(conn):
    _completed_with_count(conn, "z-s10000", 1, 3)
    status_rules.set_show_status(conn, "s-stat01", "dropped", "web")
    assert _status(conn, "z-s10000") == "completed"
    assert _show(conn) == "dropped"
    status_rules.recompute_show(conn, "s-stat01", "test")  # a later refresh keeps it
    assert _show(conn) == "dropped"


def test_dropping_ends_when_another_status_is_picked(conn):
    _completed_with_count(conn, "z-s10000", 1, 3)
    _season(conn, "z-s20000", 2, "planned")
    status_rules.set_show_status(conn, "s-stat01", "dropped", "web")
    with pytest.raises(status_rules.NeedsConfirmation, match="skipped seasons"):
        status_rules.set_show_status(conn, "s-stat01", "planned", "web")
    status_rules.set_show_status(conn, "s-stat01", "planned", "web", confirmed=True)
    assert _show(conn) == "planned"  # R2.13b (c)


def test_dropping_a_season_in_progress_still_goes_on_that_season(conn):
    _completed_with_count(conn, "z-s10000", 1, 3)
    _season(conn, "z-s20000", 2, "watching")
    status_rules.set_show_status(conn, "s-stat01", "dropped", "web")
    assert (_status(conn, "z-s10000"), _status(conn, "z-s20000")) == ("completed", "dropped")
    assert _show(conn) == "dropped"


def test_dropping_skips_planned_specials_but_not_ones_you_set(conn):
    _completed_with_count(conn, "z-s10000", 1, 3)
    _season(conn, "z-sp0000", None, "planned", kind="special")
    _season(conn, "z-sp1000", None, "planned", kind="special", part=2, manual=1)
    status_rules.set_show_status(conn, "s-stat01", "dropped", "web")
    assert _status(conn, "z-sp0000") == "skipped"
    assert _status(conn, "z-sp1000") == "planned"


def test_an_unplaced_special_of_a_dropped_show_is_not_followed(conn):
    _completed_with_count(conn, "z-s10000", 1, 3)
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,"
        " created_at, updated_at) VALUES ('e-spc001', 's-stat01', 0, 16, 'special', ?,"
        " 'unwatched', ?, ?)", (FUTURE, NOW, NOW))
    assert status_rules.episode_followed(conn, "e-spc001")
    status_rules.set_show_status(conn, "s-stat01", "dropped", "web")
    assert not status_rules.episode_followed(conn, "e-spc001")
    assert status_rules.episode_followed(conn, "e-100001")  # the watched season's own


def test_an_episode_under_a_skipped_level_is_not_followed(conn):
    _season(conn, "z-s10000", 1, "watching")
    _season(conn, "z-sp0000", None, "skipped", kind="special")
    _eps(conn, 1, 1)
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,"
        " season_id, created_at, updated_at) VALUES ('e-spc002', 's-stat01', 0, 1, 'special',"
        " ?, 'unwatched', 'z-sp0000', ?, ?)", (FUTURE, NOW, NOW))
    assert not status_rules.episode_followed(conn, "e-spc002")
    assert status_rules.episode_followed(conn, "e-100001")


def test_skipping_with_a_season_in_progress_warns_then_drops_it(conn):
    _season(conn, "z-s10000", 1, "completed")
    _season(conn, "z-s20000", 2, "watching")
    _season(conn, "z-s30000", 3, "planned")
    with pytest.raises(status_rules.NeedsConfirmation, match="in progress"):
        status_rules.set_show_status(conn, "s-stat01", "skipped", "web")
    status_rules.set_show_status(conn, "s-stat01", "skipped", "web", confirmed=True)
    assert (_status(conn, "z-s20000"), _status(conn, "z-s30000")) == ("dropped", "skipped")
    assert _show(conn) == "dropped"


def test_a_pick_on_a_show_with_skipped_seasons_warns_and_goes_to_the_last_season(conn):
    _season(conn, "z-s10000", 1, "completed")
    _season(conn, "z-s20000", 2, "planned")
    status_rules.set_show_status(conn, "s-stat01", "skipped", "web")
    with pytest.raises(status_rules.NeedsConfirmation, match="skipped seasons"):
        status_rules.set_show_status(conn, "s-stat01", "planned", "web")
    status_rules.set_show_status(conn, "s-stat01", "planned", "web", confirmed=True)
    assert _status(conn, "z-s20000") == "planned"  # (b): planned goes on the last season
    assert _show(conn) == "planned"  # (c): the exception ended


def test_paused_on_a_show_with_skipped_seasons_goes_on_the_last_non_skipped(conn):
    _season(conn, "z-s10000", 1, "watching")
    _season(conn, "z-s20000", 2, "skipped")
    status_rules.set_show_status(conn, "s-stat01", "paused", "web", confirmed=True)
    assert (_status(conn, "z-s10000"), _status(conn, "z-s20000")) == ("paused", "skipped")


def test_watching_an_episode_of_a_skipped_season_makes_it_watching(conn):
    _season(conn, "z-s10000", 1, "skipped")
    _season(conn, "z-s20000", 2, "skipped")
    _season(conn, "z-s30000", 3, "skipped")
    _eps(conn, 2, 3)
    conn.execute("UPDATE show SET skip_picked = 1")
    _watch(conn, 2, 1)
    status_rules.watched_in_skipped_season(conn, "s-stat01", 2, "web")
    status_rules.after_episodes_changed(conn, "s-stat01")
    statuses = [_status(conn, z) for z in ("z-s10000", "z-s20000", "z-s30000")]
    assert statuses == ["skipped", "watching", "skipped"]  # (d): later stays skipped
    assert _show(conn) == "watching"


# ── R2.15a: a level completes by itself only with a confirmed episode count ─────


def _list_id(conn, zid, anilist=100):
    conn.execute("UPDATE season SET anilist_id = ? WHERE id = ?", (anilist, zid))


def test_overgeared_one_known_episode_watched_does_not_complete_the_show(conn):
    # Live 09-27: S1E1 was the only episode row; AniList had no total yet.
    _season(conn, "z-s10000", 1, "planned")
    _list_id(conn, "z-s10000")
    _eps(conn, 1, 1, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "watching"  # R2.14 still applies
    assert _show(conn) == "watching"


def test_an_entry_with_no_total_never_completes_by_itself(conn):
    _season(conn, "z-s10000", 1, "watching")
    _list_id(conn, "z-s10000")
    _eps(conn, 1, 3, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "watching"


def test_a_total_that_differs_from_the_known_episodes_is_not_confirmed(conn):
    _season(conn, "z-s10000", 1, "watching")
    _list_id(conn, "z-s10000")
    conn.execute("UPDATE season SET episode_total = 12 WHERE id = 'z-s10000'")
    _eps(conn, 1, 11, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "watching"


def test_an_equal_total_confirms_even_before_the_season_finishes_airing(conn):
    # leaked or early episodes: every episode LCARS holds is watched, some not yet aired
    _season(conn, "z-s10000", 1, "watching")
    _list_id(conn, "z-s10000")
    conn.execute("UPDATE season SET episode_total = 3 WHERE id = 'z-s10000'")
    _eps(conn, 1, 2, state="watched")
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,"
        " created_at, updated_at) VALUES ('e-early1', 's-stat01', 1, 3, 'regular', ?,"
        " 'watched', ?, ?)", (FUTURE, NOW, NOW))
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "completed"


def test_a_level_with_no_list_entry_completes_when_its_series_has_ended(conn):
    _season(conn, "z-s10000", 1, "watching")
    _eps(conn, 1, 2, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "watching"  # nothing says it is over
    conn.execute("UPDATE show SET series_status = 'continuing'")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "watching"
    conn.execute("UPDATE show SET series_status = 'ended'")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "completed"


def test_a_level_with_no_list_entry_completes_when_a_later_season_exists(conn):
    _season(conn, "z-s10000", 1, "watching")
    _season(conn, "z-s20000", 2, "planned")
    _eps(conn, 1, 2, state="watched")
    _eps(conn, 2, 2)
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "completed"
    assert _status(conn, "z-s20000") == "planned"


def test_without_the_gate_the_old_derivation_stands(conn):
    # the rebuild derives historical data this way; past seasons aren't reviewed
    _season(conn, "z-s10000", 1, "planned")
    _list_id(conn, "z-s10000")
    _eps(conn, 1, 1, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01", require_confirmed=False)
    assert _status(conn, "z-s10000") == "completed"


def test_a_level_you_set_completed_stays_completed(conn):
    _season(conn, "z-s10000", 1, "completed", manual=1)
    _list_id(conn, "z-s10000")
    _eps(conn, 1, 1, state="watched")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s10000") == "completed"


# ── 2026-12-30: one season at a time ───────────────────────────────────


def _four(conn, *statuses, eps=2):
    for n, st in enumerate(statuses, 1):
        _season(conn, f"z-s{n}0000", n, st)
        _eps(conn, n, eps)
        conn.execute("UPDATE season SET list_sync = 0 WHERE id = ?", (f"z-s{n}0000",))


def _all(conn):
    return [r[0] for r in conn.execute(
        "SELECT status FROM season WHERE kind = 'tvdb_season' ORDER BY season_number")]


def _unwatch(conn, season, episode, at=NOW):
    conn.execute("UPDATE episode SET state = 'unwatched' WHERE season = ? AND episode = ?",
                 (season, episode))
    return status_rules.after_unwatch(conn, "s-stat01", season, episode, at, "watch_undone")


def test_a_watch_taken_back_gives_the_season_its_status_back(conn):
    """Banshee: S4E1 marked by mistake and unmarked, then S1E1."""
    _four(conn, "planned", "planned", "planned", "planned")
    _watch(conn, 4, 1)
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _all(conn) == ["planned", "planned", "planned", "watching"]
    conn.execute("UPDATE season SET started_at = ? WHERE id = 'z-s40000'", (NOW,))
    _unwatch(conn, 4, 1)
    assert _all(conn) == ["planned"] * 4 and _show(conn) == "planned"
    assert conn.execute("SELECT started_at FROM season WHERE id = 'z-s40000'").fetchone()[0] is None
    _watch(conn, 1, 1)
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _all(conn) == ["watching", "planned", "planned", "planned"]
    assert _show(conn) == "watching"


def test_a_watch_taken_back_leaves_a_season_with_other_watches_or_that_you_set(conn):
    _four(conn, "planned", "planned")
    _watch(conn, 1, 1)
    _watch(conn, 1, 2)
    conn.execute("UPDATE season SET episode_total = 9")  # not complete
    status_rules.after_episodes_changed(conn, "s-stat01")
    _unwatch(conn, 1, 2)
    assert _all(conn)[0] == "watching"
    status_rules.set_level_status(conn, "z-s10000", "watching", "web")  # yours now
    _unwatch(conn, 1, 1)
    assert _all(conn)[0] == "watching"


def test_a_watch_taken_back_in_a_skipped_season_of_a_dropped_show(conn):
    _four(conn, "completed", "skipped", "skipped")
    conn.execute("UPDATE show SET skip_picked = 1, status = 'dropped'")
    _watch(conn, 2, 1)
    status_rules.watched_in_skipped_season(conn, "s-stat01", 2, "web")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _show(conn) == "watching"
    _unwatch(conn, 2, 1)
    assert _all(conn) == ["completed", "skipped", "skipped"]
    assert _show(conn) == "dropped"  # not completed: the exception holds again


@pytest.mark.parametrize("before, after, show", [
    (["planned"] * 3, ["watching", "planned", "planned"], "watching"),
    (["completed", "planned", "planned"], ["completed", "watching", "planned"], "watching"),
    (["skipped", "planned", "planned"], ["skipped", "watching", "planned"], "watching"),
    (["watching", "planned", "planned"], ["watching", "planned", "planned"], "watching"),
    (["completed", "paused", "skipped"], ["completed", "watching", "skipped"], "watching"),
    (["watching", "paused", "paused"], ["watching", "paused", "watching"], "watching"),
    # nothing left to start: as before, the show's last season (R2.13b (2))
    (["completed", "skipped", "skipped"], ["completed", "skipped", "watching"], "watching"),
])
def test_watching_picked_on_the_show_goes_to_the_season_you_are_at(conn, before, after, show):
    _four(conn, *before)
    status_rules.set_show_status(conn, "s-stat01", "watching", "web", confirmed=True)
    assert (_all(conn), _show(conn)) == (after, show)


@pytest.mark.parametrize("seasons, show", [
    (["watching", "planned", "planned"], "watching"),
    (["watching", "planned", "skipped"], "watching"),
    (["completed", "planned", "planned"], "planned"),  # between two seasons
    (["watching", "completed"], "completed"),
    (["watching", "paused", "planned"], "planned"),
    (["watching", "dropped"], "dropped"),
])
def test_show_reads_watching_when_only_planned_seasons_follow(conn, seasons, show):
    _four(conn, *seasons)
    assert status_rules.derive_show_status(conn, "s-stat01") == show


def test_skipping_a_season_asks_about_the_later_ones(conn):
    _four(conn, "planned", "planned", "planned")
    with pytest.raises(status_rules.NeedsConfirmation, match="S2, S3 .*Skip the later seasons too"):
        status_rules.set_level_status(conn, "z-s10000", "skipped", "web")
    assert _all(conn) == ["planned"] * 3
    status_rules.set_level_status(conn, "z-s10000", "skipped", "web", skip_later=False)
    assert _all(conn) == ["skipped", "planned", "planned"]
    status_rules.set_level_status(conn, "z-s20000", "skipped", "web", skip_later=True)
    assert _all(conn) == ["skipped"] * 3


def test_skipping_the_last_season_asks_nothing(conn):
    _four(conn, "watching", "planned")
    status_rules.set_level_status(conn, "z-s20000", "skipped", "web")
    assert (_all(conn), _show(conn)) == (["watching", "skipped"], "watching")


def test_episodes_of_a_skipped_part_or_mini_group_are_not_followed(conn):
    _season(conn, "z-s10000", 1, "watching")
    _season(conn, "z-p10000", 1, "watching", kind="part", parent="z-s10000")
    _season(conn, "z-p20000", 1, "skipped", kind="part", parent="z-s10000", part=2)
    _eps(conn, 1, 4, start_abs=1)
    _span(conn, "z-p10000", 1, 2)
    _span(conn, "z-p20000", 3, 4)
    _season(conn, "z-m10000", None, "skipped", kind="special", parent="z-s10000")
    _season(conn, "z-f10000", None, "planned", kind="special", part=2)
    _span(conn, "z-m10000", 1.1, 1.3)
    _span(conn, "z-f10000", 1.3, 1.3)  # a film you follow inside the skipped group
    for n, a in ((1, 1.1), (2, 1.2), (3, 1.3)):
        conn.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, state, absolute_number,"
            " created_at, updated_at)"
            " VALUES (?, 's-stat01', 0, ?, 'special', 'unwatched', ?, ?, ?)",
            (f"e-0{n:05d}", n, a, NOW, NOW))
    followed = [tuple(r) for r in conn.execute(
        f"SELECT season, episode FROM episode WHERE {status_rules.followed_sql()} ORDER BY 1, 2")]
    assert followed == [(0, 3), (1, 1), (1, 2)]
