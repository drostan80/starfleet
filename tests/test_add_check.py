"""The one add check (PLAN-CODE phase 5.1) — RULEBOOK R3.1–R3.7a, R4.7."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lcars import add_check, config
from lcars.add_check import LIST, RELATION, SONARR, USER, Candidate

NOW = "2026-01-01T00:00:00Z"
TVDB = 371310

# Fribb rows (anime-lists): Mushoku Tensei's shape.
DATASET = [
    {"anilist_id": 108465, "mal_id": 39535, "tvdb_id": TVDB, "type": "TV", "season": {"tvdb": 1}},
    {"anilist_id": 127720, "mal_id": 45576, "tvdb_id": TVDB, "type": "TV", "season": {"tvdb": 1},
     "episode_offset": {"tvdb": 11}},
    {"anilist_id": 146065, "mal_id": 51179, "tvdb_id": TVDB, "type": "TV", "season": {"tvdb": 2}},
    {"anilist_id": 178789, "mal_id": 59193, "tvdb_id": TVDB, "type": "TV", "season": {"tvdb": 3}},
    {"anilist_id": 150000, "mal_id": 60000, "tvdb_id": TVDB, "type": "OVA", "season": {"tvdb": 0}},
    {"anilist_id": 500, "mal_id": 501, "tvdb_id": 999, "type": "TV", "season": {"tvdb": 1}},
]


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "add.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "LCARS_DATABASE_URL": f"sqlite:///{path}"},
        check=True,
        capture_output=True,
    )
    config.set_current(config.Config())  # the file passes on its own, not by another test's config
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_romaji, title_english,"
        " primary_title, status, created_at, updated_at) VALUES ('s-mush01', 'episodic',"
        " 'anime', 'Mushoku Tensei: Isekai Ittara Honki Dasu', 'Mushoku Tensei: Jobless"
        " Reincarnation', 'romaji', 'watching', ?, ?)",
        (NOW, NOW),
    )
    c.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES ('s-mush01', 'tvdb', ?, '', ?)",
        (str(TVDB), NOW),
    )
    seasons = (("z-mush01", 1, 108465), ("z-mush02", 2, None), ("z-mush03", 3, 178789))
    for zid, n, anilist in seasons:
        c.execute(
            "INSERT INTO season (id, show_id, season_number, anilist_id, source, status,"
            " created_at, updated_at) VALUES (?, 's-mush01', ?, ?, 'fribb', 'watching', ?, ?)",
            (zid, n, anilist, NOW, NOW),
        )
    yield c
    c.close()


def _c(origin, **kw):
    kw.setdefault("titles", ["Mushoku Tensei"])
    return Candidate(origin, **kw)


def test_a_season_already_linked_is_already_tracked(conn):
    d = add_check.classify(conn, _c(LIST, anilist_id=108465), DATASET)
    assert (d.kind, d.season_id) == ("already_tracked", "z-mush01")


def test_second_cour_of_a_tracked_tvdb_season_is_a_part(conn):
    d = add_check.classify(conn, _c(LIST, anilist_id=127720), DATASET)
    assert (d.kind, d.season_id, d.season_number) == ("part", "z-mush01", 1)


def test_tvdb_season_without_list_ids_gets_this_one(conn):
    d = add_check.classify(conn, _c(RELATION, anilist_id=146065), DATASET)
    assert (d.kind, d.season_id) == ("link_season", "z-mush02")


def test_season_0_piece_is_a_special_level(conn):
    d = add_check.classify(conn, _c(RELATION, anilist_id=150000, media_type="OVA"), DATASET)
    assert d.kind == "special"


def test_related_entry_of_an_untracked_tvdb_show_is_not_added(conn):
    d = add_check.classify(conn, _c(RELATION, anilist_id=500, titles=["Other"]), DATASET)
    assert d.kind == "not_added"  # R3.5


def test_your_add_of_an_untracked_tvdb_show_is_a_new_show(conn):
    d = add_check.classify(conn, _c(USER, anilist_id=500, titles=["Other"]), DATASET)
    assert (d.kind, d.tvdb_id) == ("new_show", 999)


def test_tvdb_not_listing_it_yet_goes_to_you_with_the_prequels_show(conn):
    # AniList 217434 (Mushoku Tensei III part 2): not in Fribb yet, sequel of 178789.
    c = _c(LIST, anilist_id=217434, prequel_anilist_ids=[178789])
    d = add_check.classify(conn, c, DATASET)
    assert (d.kind, d.show_id) == ("needs_user", "s-mush01")  # R3.7a
    assert "after AniList 178789" in d.proposal


def test_no_tvdb_id_at_all(conn):
    assert add_check.classify(conn, _c(LIST, anilist_id=42), DATASET).kind == "individual_season"
    assert add_check.classify(conn, _c(RELATION, anilist_id=42), DATASET).kind == "not_added"


def test_sonarr_tvdb_id_disagreeing_with_fribb_goes_to_you(conn):
    d = add_check.classify(conn, _c(SONARR, anilist_id=500, tvdb_id=TVDB), DATASET)
    assert d.kind == "needs_user"


def test_title_search_alone_is_never_accepted(conn):
    # A TVDB id with no independent source (not Sonarr, not you, not Fribb).
    d = add_check.classify(conn, _c(LIST, anilist_id=42, tvdb_id=12345), DATASET)
    assert d.kind == "needs_user"  # R3.7


def test_sonarr_series_with_a_different_name_goes_to_you(conn):
    c = _c(SONARR, tvdb_id=777, tvdb_name="Completely Different", titles=["Some Anime"])
    assert add_check.classify(conn, c, DATASET).kind == "needs_user"
    c = _c(SONARR, tvdb_id=777, tvdb_name="Some Anime", titles=["Some Anime"])
    assert add_check.classify(conn, c, DATASET).kind == "new_show"


def test_sonarr_add_latest_season_planned_earlier_skipped(conn):
    # R5.3: none tracked yet → latest planned, every earlier one skipped.
    add_check.apply_sonarr_initial_statuses(conn, "s-mush01")
    statuses = [r[0] for r in conn.execute(
        "SELECT status FROM season WHERE show_id = 's-mush01' ORDER BY season_number")]
    assert statuses == ["skipped", "skipped", "planned"]
    show = conn.execute("SELECT status FROM show WHERE id = 's-mush01'").fetchone()[0]
    assert show == "planned"


def test_sonarr_series_of_a_tracked_show_is_left_alone(conn):
    assert add_check.add_sonarr_series(conn, TVDB, "Mushoku Tensei", "anime", "webhook") == (
        "already_tracked", "s-mush01"
    )


def test_a_new_cour_moves_the_first_into_part_1_and_adds_part_2(conn):
    c = _c(RELATION, anilist_id=127720, mal_id=45576)
    d = add_check.classify(conn, c, DATASET)
    add_check.apply_decision(conn, d, c)
    parent = conn.execute("SELECT anilist_id FROM season WHERE id = 'z-mush01'").fetchone()
    assert parent["anilist_id"] is None  # R1.22: each id on one level
    parts = conn.execute(
        "SELECT part_number, anilist_id, status FROM season WHERE parent_id = 'z-mush01'"
        " AND kind = 'part' ORDER BY part_number"
    ).fetchall()
    assert [(p["part_number"], p["anilist_id"]) for p in parts] == [(1, 108465), (2, 127720)]
    assert parts[1]["status"] == "planned"  # R2.16 after a watching season


def test_a_related_new_tvdb_season_is_added_with_r2_16_status(conn):
    conn.execute("DELETE FROM season WHERE id = 'z-mush03'")
    conn.execute("UPDATE season SET status = 'dropped' WHERE id = 'z-mush02'")
    c = _c(RELATION, anilist_id=178789)
    d = add_check.classify(conn, c, DATASET)
    assert d.kind == "new_season"
    season_id = add_check.apply_decision(conn, d, c)
    row = conn.execute("SELECT season_number, status FROM season WHERE id = ?",
                       (season_id,)).fetchone()
    assert (row["season_number"], row["status"]) == (3, "skipped")  # after a dropped season


def test_anidb_drip_stops_at_the_daily_cap(conn, monkeypatch):
    # 2026-09-28: AniDB bans an IP after ~250 requests; prod keeps to 200/day.
    from lcars import anidb, util

    today = util.now_utc_iso()
    conn.executemany(
        "INSERT INTO anidb_episode (anidb_anime_id, anidb_season, anidb_epno, fetched_at)"
        " VALUES (?, 1, 1, ?)",
        [(i, today) for i in range(1, anidb.ANIDB_DAILY_CAP + 1)],
    )
    called = []
    monkeypatch.setattr(anidb, "fetch_anime_episodes", lambda *a, **kw: called.append(a))
    stats = anidb.drip_fetch_episodes(conn, limit=5)
    assert (stats["fetched"], called) == (0, [])


def _user_add(conn, monkeypatch, **input):
    from lcars import shows

    monkeypatch.setattr(shows, "_try_load_fribb_dataset", lambda: DATASET)
    base = {"media_shape": "episodic", "tracking_space": "anime", "primary_title": "romaji",
            "title_romaji": "Mushoku Tensei"}
    return shows.add_checked(conn, {**base, **input})


def test_your_add_of_a_new_tvdb_season_asks_to_add_it_as_season_n(conn, monkeypatch):
    from lcars import shows

    conn.execute("DELETE FROM season WHERE id = 'z-mush03'")
    with pytest.raises(shows.SequelDetectedError) as err:
        _user_add(conn, monkeypatch, anilist_id=178789)
    assert (err.value.parent_show_id, err.value.next_season) == ("s-mush01", 3)


def test_your_add_of_another_cour_asks_then_splits_the_season(conn, monkeypatch):
    from lcars import placement, shows

    conn.execute("UPDATE season SET score = 9, list_sync = 1, status_set_manually = 1"
                 " WHERE id = 'z-mush01'")
    with pytest.raises(shows.SequelDetectedError) as err:
        _user_add(conn, monkeypatch, anilist_id=127720)
    place = json.loads(str(err.value)[len("sequel_of:"):])["place"]
    assert (place["kind"], place["season"], place["showId"]) == ("part", 1, "s-mush01")
    placement.apply(conn, _c(USER, anilist_id=127720), "s-mush01", "part", 1)
    first = conn.execute("SELECT * FROM season WHERE anilist_id = 108465").fetchone()
    assert (first["kind"], first["score"], first["list_sync"]) == ("part", 9, 1)
    assert conn.execute(
        "SELECT COUNT(*) FROM season WHERE parent_id = 'z-mush01' AND kind = 'part'"
    ).fetchone()[0] == 2


def test_your_add_of_something_tracked_is_refused(conn, monkeypatch):
    from lcars import shows

    with pytest.raises(shows.ShowInputError, match="already tracked"):
        _user_add(conn, monkeypatch, anilist_id=108465)


def test_arr_search_also_tries_the_japanese_title(conn, monkeypatch):
    # R3.7b: Bless was only found as ブレス.
    from lcars import shows

    found = {"Bless": [], "ブレス": [{"tvdbId": 1, "title": "Bless"}]}
    monkeypatch.setattr(shows, "_lookup_arr", lambda conn, shape, term: list(found.get(term, [])))
    assert shows.search_arr_candidates(conn, "episodic", "Bless", "ブレス") == [
        {"tvdbId": 1, "title": "Bless"}
    ]


def _needs_you_review(conn):
    from lcars import reviews

    c = _c(LIST, anilist_id=217434, prequel_anilist_ids=[178789], status="PLANNING")
    d = add_check.classify(conn, c, DATASET)
    add_check.review(conn, "anilist:217434", d, "list", c)
    row = conn.execute(
        "SELECT id, choices, show_id FROM pending_review WHERE entity_id = 'anilist:217434'"
    ).fetchone()
    return reviews, row


def test_needs_you_review_offers_its_choices_and_the_show(conn):
    _reviews, row = _needs_you_review(conn)
    choices = [c["id"] for c in __import__("json").loads(row["choices"])]
    assert choices == ["add_to_show", "individual", "dont_add", "use_tvdb_id"]
    assert row["show_id"] == "s-mush01"  # R4.8b: links to the show page


def test_choosing_add_to_show_adds_the_cour_to_the_season_it_follows(conn):
    reviews, row = _needs_you_review(conn)
    reviews.resolve_choice(conn, row["id"], "add_to_show", "captains_log", None)
    parts = conn.execute(
        "SELECT part_number, anilist_id FROM season WHERE parent_id = 'z-mush03' AND kind = 'part'"
        " ORDER BY part_number"
    ).fetchall()
    assert [tuple(p) for p in parts] == [(1, 178789), (2, 217434)]  # Mushoku S3 part 2
    assert conn.execute(
        "SELECT resolved_at IS NOT NULL FROM pending_review WHERE id = ?", (row["id"],)
    ).fetchone()[0] == 1


def test_choosing_individual_season_creates_one_without_a_show(conn):
    reviews, row = _needs_you_review(conn)
    reviews.resolve_choice(conn, row["id"], "individual", "captains_log", "wait for TVDB")
    ind = conn.execute(
        "SELECT show_id, kind, anilist_id, status FROM season WHERE anilist_id = 217434"
    ).fetchone()
    assert tuple(ind) == (None, "individual_season", 217434, "planned")


def test_a_choice_the_review_doesnt_offer_is_refused(conn):
    reviews, row = _needs_you_review(conn)
    with pytest.raises(reviews.ReviewError):
        reviews.resolve_choice(conn, row["id"], "merge", "captains_log", None)


# ── an entry that fills several whole TVDB seasons (Rayearth, 10-06) ───────

RAY_TVDB = 71634
RAY = [{"anilist_id": 435, "mal_id": 435, "anidb_id": 127, "tvdb_id": RAY_TVDB, "type": "TV"}]


@pytest.fixture
def ray(conn):
    """Magic Knight Rayearth: AniList 435 = 49 episodes = TVDB S1 1–20 + S2 21–49 (anime-lists)."""
    conn.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_english, primary_title, status,"
        " tracked, created_at, updated_at) VALUES ('s-rayl01', 'episodic', 'anime',"
        " 'Magic Knight Rayearth', 'english', 'planned', 1, ?, ?)", (NOW, NOW))
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-rayl01', 'tvdb', ?, '', ?)", (str(RAY_TVDB), NOW))
    for zid, n, status in (("z-rayl01", 1, "planned"), ("z-rayl02", 2, "planned")):
        conn.execute(
            "INSERT INTO season (id, show_id, season_number, kind, source, status, created_at,"
            " updated_at) VALUES (?, 's-rayl01', ?, 'tvdb_season', 'auto', ?, ?, ?)",
            (zid, n, status, NOW, NOW))
    conn.execute(
        "INSERT INTO anime_list_entry (id, anidb_id, tvdb_id, default_tvdb_season, name, source,"
        " fetched_at) VALUES (122, 127, ?, 'a', 'Magic Knight Rayearth', 'community', ?)",
        (RAY_TVDB, NOW))
    for anidb_season, tvdb_season, start, end, offset in ((0, 0, 1, 4, 4), (1, 1, 1, 20, None),
                                                          (1, 2, 21, 49, -20)):
        conn.execute(
            'INSERT INTO anime_list_mapping (entry_id, anidb_season, tvdb_season, start, "end",'
            " offset) VALUES (122, ?, ?, ?, ?, ?)", (anidb_season, tvdb_season, start, end, offset))
    conn.commit()
    return conn


def test_an_entry_filling_two_tvdb_seasons_goes_on_both_as_one_entry(ray):
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, mal_id=435, episodes=49,
                                   titles=["Magic Knight Rayearth"]), RAY)
    assert (d.kind, d.season_numbers, d.season_id) == ("span", [1, 2], "z-rayl02")
    add_check.apply_decision(ray, d, _c(RELATION, anilist_id=435, mal_id=435))
    held = ray.execute("SELECT season_number, anilist_id, mal_id FROM season WHERE show_id ="
                       " 's-rayl01' ORDER BY season_number").fetchall()
    assert [tuple(r) for r in held] == [(1, 435, 435), (2, 435, 435)]


def test_a_skipped_season_in_the_span_is_yours_to_say(ray):
    ray.execute("UPDATE season SET status = 'skipped' WHERE id = 'z-rayl01'")
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, mal_id=435, episodes=49,
                                   titles=["Magic Knight Rayearth"]), RAY)
    assert d.kind == "needs_user"
    assert "S1 is skipped" in d.reason and "S1, S2" in d.reason
    add_check.review(ray, "anilist:435", d, "anilist_relation",
                     _c(RELATION, anilist_id=435, mal_id=435, titles=["Magic Knight Rayearth"]))
    row = ray.execute("SELECT * FROM pending_review").fetchone()
    import json
    assert [c["id"] for c in json.loads(row["choices"])] == [
        "attach_span", "individual", "dont_add", "use_tvdb_id"]
    from lcars import reviews
    reviews.resolve_choice(ray, row["id"], "attach_span", "captains_log", None)
    held = ray.execute("SELECT season_number, anilist_id FROM season WHERE show_id = 's-rayl01'"
                       " ORDER BY season_number").fetchall()
    assert [tuple(r) for r in held] == [(1, 435), (2, 435)]


def test_a_season_holding_another_entry_blocks_the_span_and_offers_no_attach(ray):
    ray.execute("UPDATE season SET anilist_id = 999 WHERE id = 'z-rayl02'")
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, episodes=49,
                                   titles=["Magic Knight Rayearth"]), RAY)
    assert d.kind == "needs_user" and "S2 already holds another entry" in d.reason
    add_check.review(ray, "anilist:435", d, "anilist_relation", _c(RELATION, anilist_id=435))
    import json
    row = ray.execute("SELECT choices FROM pending_review").fetchone()
    assert "attach_span" not in [c["id"] for c in json.loads(row["choices"])]


def test_anilist_435_has_20_episodes_so_it_is_season_1_only_even_when_s1_is_skipped(ray):
    """10-06: the AniDB entry has 49 episodes (S1 + S2), AniList 435 only the first 20: placed on
    S1 by its own count, no question — the review that asked 'attach to S1 and S2' was wrong."""
    ray.execute("UPDATE season SET status = 'skipped' WHERE id = 'z-rayl01'")
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, mal_id=435, episodes=20,
                                   titles=["Magic Knight Rayearth"]), RAY)
    assert (d.kind, d.season_id, d.season_number) == ("link_season", "z-rayl01", 1)


def test_a_count_that_ends_inside_a_season_or_is_unknown_asks_which_season(ray, monkeypatch):
    from lcars import tvdb_vetting

    d = add_check.classify(ray, _c(RELATION, anilist_id=435, episodes=30,
                                   titles=["Magic Knight Rayearth"]), RAY)
    assert d.kind == "needs_user" and "AniList says 30 episodes, anime-lists maps 49" in d.reason
    monkeypatch.setattr(tvdb_vetting, "entry_facts", lambda *a, **k: {"episodes": None})
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, titles=["Magic Knight Rayearth"]),
                           RAY)
    assert d.kind == "needs_user" and "can't be read" in d.reason
    assert d.season_numbers == []  # no attach is offered


def test_the_count_is_read_from_anilist_when_the_source_has_none(ray, monkeypatch):
    from lcars import tvdb_vetting

    monkeypatch.setattr(tvdb_vetting, "entry_facts", lambda *a, **k: {"episodes": 20})
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, titles=["Magic Knight Rayearth"]),
                           RAY)
    assert (d.kind, d.season_id) == ("link_season", "z-rayl01")


def test_an_entry_with_no_mapping_still_asks_which_season(ray):
    ray.execute("DELETE FROM anime_list_mapping")
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, titles=["Magic Knight Rayearth"]),
                           RAY)
    assert d.kind == "needs_user" and "TVDB season" in d.reason


def test_a_mapping_to_one_season_places_it_there(ray):
    ray.execute("DELETE FROM anime_list_mapping WHERE tvdb_season = 2")
    ray.execute('UPDATE anime_list_mapping SET "end" = 49 WHERE tvdb_season = 1')
    d = add_check.classify(ray, _c(RELATION, anilist_id=435, titles=["Magic Knight Rayearth"]),
                           RAY)
    assert (d.kind, d.season_id) == ("link_season", "z-rayl01")


def test_your_tvdb_id_in_the_note_runs_the_check_again(conn, monkeypatch):
    from lcars import config, fribb, reviews

    config.set_current(config.Config())
    monkeypatch.setattr(fribb, "load_dataset", lambda *a, **k: DATASET)
    d = add_check.Decision("needs_user", reason="x")
    add_check.review(conn, "anilist:42", d, "list", _c(LIST, anilist_id=42, titles=["Other"]))
    row = conn.execute("SELECT id FROM pending_review").fetchone()
    with pytest.raises(reviews.ReviewError, match="put the TVDB id in the note"):
        reviews.resolve_choice(conn, row["id"], "use_tvdb_id", "captains_log", "no id here")
    # TVDB 12345 is no tracked show: nothing is applied blind, the review stays open and says why
    with pytest.raises(reviews.ReviewError, match="doesn't track yet|doesn't settle"):
        reviews.resolve_choice(conn, row["id"], "use_tvdb_id", "captains_log", "TVDB 12345")
    assert conn.execute("SELECT resolved_at FROM pending_review").fetchone()[0] is None
    # AniList 217434 has no TVDB id in Fribb; your TVDB id of the tracked show alone doesn't say
    # which season, with "season 4" in the note it does
    d2 = add_check.Decision("needs_user", reason="x")
    add_check.review(conn, "anilist:217434", d2, "list",
                     _c(LIST, anilist_id=217434, titles=["Mushoku Tensei"]))
    row2 = conn.execute("SELECT id FROM pending_review WHERE entity_id = 'anilist:217434'"
                        ).fetchone()
    with pytest.raises(reviews.ReviewError, match="no single TVDB season"):
        reviews.resolve_choice(conn, row2["id"], "use_tvdb_id", "captains_log", str(TVDB))
    reviews.resolve_choice(conn, row2["id"], "use_tvdb_id", "captains_log", f"{TVDB} season 4")
    assert conn.execute("SELECT resolved_at FROM pending_review WHERE id = ?",
                        (row2["id"],)).fetchone()[0] is not None
    assert conn.execute("SELECT season_number FROM season WHERE anilist_id = 217434"
                        ).fetchone()[0] == 4


# ── 2026-10-10: an entry Fribb does not know is placed by the show's episodes (R1.10a) ───────
# With Vengeance, Sincerely, Your Broken Saintess: TVDB S1 and S2 hold 12 episodes each, AniList
# 212144 is S2 (starts 2026-10-02, 12 episodes), its prequel 195209 is S1. The add check used to say
# "TVDB doesn't list it yet — part of S1" and the button made exactly that part.

import datetime as dt  # noqa: E402

from lcars import anilist_client, reviews  # noqa: E402

WV = 454916


def with_vengeance(conn, *, s2_episodes=12):
    conn.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_romaji, primary_title, status,"
        " tracked, created_at, updated_at) VALUES ('s-wv0001', 'episodic', 'anime',"
        " 'With Vengeance, Sincerely, Your Broken Saintess', 'romaji', 'completed', 1, ?, ?)",
        (NOW, NOW))
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-wv0001', 'tvdb', ?, '', ?)", (str(WV), NOW))
    for zid, n, anilist, first, count, start in (
            ("z-wv1000", 1, 195209, 1, 12, "2025-07-09T15:30:00Z"),
            ("z-wv2000", 2, None, 13, s2_episodes, "2026-10-01T15:00:00Z")):
        conn.execute(
            "INSERT INTO season (id, show_id, season_number, kind, anilist_id, status, source,"
            " created_at, updated_at) VALUES (?, 's-wv0001', ?, 'tvdb_season', ?, 'watching',"
            " 'fribb', ?, ?)", (zid, n, anilist, NOW, NOW))
        base = dt.datetime.fromisoformat(start.replace("Z", ""))
        for i in range(count):
            when = (base + dt.timedelta(days=7 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "INSERT INTO episode (id, show_id, season, episode, kind, absolute_number,"
                " air_date_utc, state, season_id, created_at, updated_at) VALUES (?, 's-wv0001',"
                " ?, ?, 'regular', ?, ?, 'unwatched', ?, ?, ?)",
                (f"e-{n}{i:05d}", n, i + 1, first + i, when, zid, NOW, NOW))
    conn.commit()


def sequel(**kw):
    return Candidate(RELATION, anilist_id=212144, mal_id=64180, prequel_anilist_ids=[195209],
                     titles=["With Vengeance, Sincerely, Your Broken Saintess Season 2"], **kw)


def wv_facts(start=dt.date(2026, 10, 2), episodes=12):
    return lambda ids: {i: {"start": start, "episodes": episodes if i == 212144 else 12,
                            "status": "x"} for i in ids}


def test_two_sources_agree_so_the_sequel_attaches_to_the_season_its_episodes_sit_in(conn):
    with_vengeance(conn)
    d = add_check.classify(conn, sequel(), [], facts=wv_facts())
    assert (d.kind, d.season_id, d.season_number) == ("link_season", "z-wv2000", 2)
    assert "two sources agree" in d.reason and "2026-10-02" in d.reason  # R1.10a
    assert d.kind in add_check.AUTOMATIC


def test_a_count_that_does_not_match_the_free_episodes_asks_with_the_evidence(conn):
    with_vengeance(conn)
    d = add_check.classify(conn, sequel(), [], facts=wv_facts(episodes=13))
    assert (d.kind, d.season_id, d.then, d.season_number) == ("needs_user", "z-wv2000",
                                                              "link_season", 2)
    assert "13 episodes against 12 free" in d.reason and "TVDB season 2" in d.proposal


def test_when_no_start_date_matches_the_one_season_with_exactly_its_free_episodes_is_proposed(conn):
    with_vengeance(conn)
    d = add_check.classify(conn, sequel(), [], facts=wv_facts(start=dt.date(2027, 4, 1)))
    assert (d.kind, d.then, d.season_id) == ("needs_user", "link_season", "z-wv2000")  # one source
    assert "TVDB season 2 has exactly its 12 episodes free" in d.reason


def test_when_tvdb_lacks_its_episodes_nothing_is_guessed_and_the_default_says_so(conn):
    with_vengeance(conn)
    facts = wv_facts(start=dt.date(2027, 4, 1), episodes=10)  # no start date, no count fits
    d = add_check.classify(conn, sequel(), [], facts=facts)
    assert (d.kind, d.then, d.season_id) == ("needs_user", "part", "z-wv1000")
    assert "TVDB does not list its episodes yet" in d.reason
    assert "if it is another cour of that season" in d.proposal and "after AniList 195209" \
        in d.proposal


def test_unreadable_anilist_facts_ask_instead_of_guessing(conn):
    with_vengeance(conn)

    def down(ids):
        raise anilist_client.AniListError("down")

    d = add_check.classify(conn, sequel(), [], facts=down)
    assert d.kind == "needs_user" and "couldn't be read" in d.reason


def test_the_button_does_what_the_proposal_says(conn):
    with_vengeance(conn)
    c = sequel()
    d = add_check.classify(conn, c, [], facts=wv_facts(episodes=13))  # one source: you confirm
    add_check.review(conn, "anilist:212144", d, "anilist_relation", c)
    row = conn.execute("SELECT id FROM pending_review WHERE entity_id = 'anilist:212144'"
                       ).fetchone()
    reviews.resolve_choice(conn, row["id"], "add_to_show", "captains_log", None)
    s2 = conn.execute("SELECT anilist_id, mal_id FROM season WHERE id = 'z-wv2000'").fetchone()
    assert tuple(s2) == (212144, 64180)  # on TVDB S2 itself ...
    parts = conn.execute("SELECT COUNT(*) FROM season WHERE kind = 'part'").fetchone()[0]
    assert parts == 0  # ... and not a part of S1, which is what the old button made


def test_a_second_cour_inside_a_bigger_season_is_a_part_with_the_count_fitting(conn):
    with_vengeance(conn, s2_episodes=24)  # S2 has two cours of 12; the first one is held
    conn.execute("UPDATE season SET anilist_id = 300001 WHERE id = 'z-wv2000'")
    conn.commit()
    c = Candidate(RELATION, anilist_id=300002, prequel_anilist_ids=[300001], titles=["x"])
    second_cour = dt.date(2026, 10, 2) + dt.timedelta(days=84)  # its 13th weekly episode

    def facts(ids):
        return {i: {"start": second_cour if i == 300002 else dt.date(2026, 10, 2),
                    "episodes": 12, "status": "x"} for i in ids}

    d = add_check.classify(conn, c, [], facts=facts)
    assert (d.kind, d.season_id, d.season_number) == ("part", "z-wv2000", 2)


def test_a_known_tvdb_id_with_no_named_season_is_placed_by_the_episodes_too(conn):
    with_vengeance(conn)
    # Sonarr gives the TVDB id; Fribb and the anime-lists name no season for this entry
    c = Candidate(SONARR, anilist_id=212144, mal_id=64180, tvdb_id=WV,
                  titles=["With Vengeance, Sincerely, Your Broken Saintess"])
    d = add_check.classify(conn, c, [], facts=wv_facts())
    assert (d.kind, d.season_id) == ("link_season", "z-wv2000")
