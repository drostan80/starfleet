"""placement.py: a new entry finds the show it continues, and its season by episode order."""

import asyncio
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lcars import add_check, anilist_client, browse, browse_tmdb, config, placement, reviews, shows
from lcars import status_rules as rules

NOW = "2026-12-24T00:00:00Z"


@pytest.fixture(scope="module")
def blank(tmp_path_factory):
    path = tmp_path_factory.mktemp("placement") / "blank.db"
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                   cwd=Path(__file__).resolve().parent.parent, check=True, capture_output=True,
                   env={**os.environ, "LCARS_DATABASE_URL": f"sqlite:///{path}"})
    return path.read_bytes()


@pytest.fixture
def conn(blank, tmp_path, monkeypatch):
    config.set_current(config.Config())
    monkeypatch.setattr(shows, "_try_load_fribb_dataset", lambda: [])
    (tmp_path / "p.db").write_bytes(blank)
    c = sqlite3.connect(tmp_path / "p.db")
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def link(start=None, episodes=None, fmt="TV", prequels=(), titles=(), year=None):
    return {"start": start, "start_year": start.year if start else year, "episodes": episodes,
            "status": None, "format": fmt, "mal_id": None, "titles": list(titles),
            "title": titles[0] if titles else None, "prequels": list(prequels)}


@pytest.fixture
def anilist(monkeypatch):
    known: dict = {}
    monkeypatch.setattr(placement, "links_for", lambda ids: {i: known.get(i) for i in ids})
    return known


def add_show(c, sid="s-aaaaaa", title="Undead Adventurer", *, status="completed", tracked=1,
             native=None, shape="episodic"):
    c.execute("INSERT INTO show (id, media_shape, tracking_space, title_romaji, title_native,"
              " primary_title, status, tracked, created_at, updated_at) VALUES (?, ?, 'anime', ?,"
              " ?, 'romaji', ?, ?, ?, ?)", (sid, shape, title, native, status, tracked, NOW, NOW))
    return sid


def add_season(c, zid, n, anilist_id=None, *, sid="s-aaaaaa", status="completed", days=(),
               first=1, kind="tvdb_season", span=None):
    c.execute("INSERT INTO season (id, show_id, season_number, anilist_id, kind, source, status,"
              " abs_start, abs_end, created_at, updated_at)"
              " VALUES (?, ?, ?, ?, ?, 'manual', ?, ?, ?, ?, ?)",
              (zid, sid, n, anilist_id, kind, status, *(span or (None, None)), NOW, NOW))
    for i, day in enumerate(days):
        c.execute("INSERT INTO episode (id, show_id, season, episode, kind, absolute_number,"
                  " air_date_utc, state, created_at, updated_at)"
                  " VALUES (?, ?, ?, ?, ?, ?, ?, 'unwatched', ?, ?)",
                  (f"e-{zid[-3:]}{i:03d}", sid, n or 0, i + 1, "regular" if n else "special",
                   first + i, f"{day}T12:00:00Z" if day else None, NOW, NOW))
    if days:
        c.execute("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, ?, ?)",
                  (zid, first, first + len(days) - 1))


def weekly(start: dt.date, n: int):
    return [(start + dt.timedelta(days=7 * i)).isoformat() for i in range(n)]


def entry(aid, *titles):
    return add_check.Candidate(add_check.USER, anilist_id=aid, titles=list(titles))


@pytest.mark.parametrize("title, base, season, part", [
    ("Nozomanu Fushi no Boukensha 2nd Season", "nozomanufushinoboukensha", 2, None),
    ("アオアシ 第2期", "アオアシ", 2, None),
    ("Aoashi 2nd Season Part 2", "aoashi", 2, 2),
    ("Mob Psycho 100 III", "mobpsycho100", 3, None),
    ("Attack on Titan: The Final Season Part 2", "attackontitan", None, 2),
    ("Season 2", "season2", None, None),
])
def test_season_endings_are_taken_off(title, base, season, part):
    assert placement.split_title(title) == (base, season, part)


def test_two_japanese_titles_are_not_the_same_title():
    assert not add_check.titles_match(["葬送のフリーレン"], ["呪術廻戦"])
    assert add_check.titles_match(["葬送のフリーレン 第2期"], ["葬送のフリーレン"])


def test_a_new_season_fills_the_empty_one(conn, anilist):
    add_show(conn)
    add_season(conn, "z-aaaaa1", 1, 100, days=weekly(dt.date(2024, 1, 8), 12))
    add_season(conn, "z-aaaaa2", 2, status="planned", days=[None], first=13)
    anilist.update({100: link(dt.date(2024, 1, 8), 12), 200: link(year=2027, prequels=[100])})
    p = placement.propose(conn, entry(200, "Nozomanu 2nd Season"))
    assert (p["kind"], p["season"], p["level"], p["how"]) == ("season", 2, "z-aaaaa2", "prequel")
    assert placement.apply(conn, entry(200), "s-aaaaaa", "season", 2) == "z-aaaaa2"


def test_a_special_never_holds_a_season_number(conn, anilist):
    """I Got a Cheat Skill (user, 12-24): AniList 170110, one episode, sat on season 2."""
    add_show(conn)
    add_season(conn, "z-aaaaa1", 1, 100, days=weekly(dt.date(2023, 4, 3), 13))
    add_season(conn, "z-aaaaa2", 2, 170, status="completed")
    conn.execute("UPDATE season SET score = 7, completed_at = ? WHERE id = 'z-aaaaa2'", (NOW,))
    add_season(conn, "z-aaaaas", None, kind="special", days=["2026-03-31"], first=13.5,
               span=(13.5, 13.5))
    anilist.update({100: link(dt.date(2023, 4, 4), 13),
                    170: link(dt.date(2026, 3, 30), 1, "SPECIAL", [100], ["Special"]),
                    209: link(dt.date(2027, 1, 13), None, prequels=[170])})
    p = placement.propose(conn, entry(209, "Cheat Skill 2nd Season"))
    assert (p["kind"], p["season"]) == ("season", 2)
    assert "13.5" in p["moves"]
    new = placement.apply(conn, entry(209), "s-aaaaaa", "season", 2)
    rules.set_level_status(conn, new, "planned", "holodeck")
    z = {r["id"]: r for r in conn.execute("SELECT * FROM season")}
    assert "z-aaaaa2" not in z
    assert (z["z-aaaaas"]["anilist_id"], z["z-aaaaas"]["status"], z["z-aaaaas"]["score"]) == (
        170, "completed", 7)
    assert (z[new]["season_number"], z[new]["anilist_id"], z[new]["status"], z[new]["score"],
            z[new]["completed_at"]) == (2, 209, "planned", None, None)


def test_unclaimed_episodes_of_the_season_come_before_a_new_season(conn, anilist):
    add_show(conn)
    add_season(conn, "z-aaaaa1", 1, 100, days=weekly(dt.date(2026, 7, 1), 12) + [None] * 12)
    anilist.update({100: link(dt.date(2026, 7, 1), 12),
                    200: link(year=2027, prequels=[100], titles=["X 2nd Season"])})
    p = placement.propose(conn, entry(200, "X 2nd Season"))
    assert (p["kind"], p["season"]) == ("part", 1)


def test_part_two_of_a_skipped_season_is_followed_again_when_you_plan_it(conn, anilist):
    add_show(conn, status="dropped")
    add_season(conn, "z-aaaaa1", 1, 100, status="dropped", days=weekly(dt.date(2025, 7, 1), 24))
    add_season(conn, "z-aaaaa2", 2, 150, status="skipped")
    anilist.update({100: link(dt.date(2025, 7, 1), 24), 150: link(year=2026, prequels=[100]),
                    200: link(year=2027, prequels=[150])})
    p = placement.propose(conn, entry(200, "Tougen Anki Part 2"))
    assert (p["kind"], p["season"], p["followsStatus"]) == ("part", 2, "skipped")
    new = placement.apply(conn, entry(200), "s-aaaaaa", "part", 2)
    rules.set_level_status(conn, new, "planned", "holodeck")
    rules.follow_part_again(conn, new, "holodeck")
    got = {r["anilist_id"]: r["status"] for r in conn.execute("SELECT * FROM season")}
    assert got == {100: "dropped", None: "planned", 150: "skipped", 200: "planned"}
    assert conn.execute("SELECT status FROM show").fetchone()[0] == "planned"


def test_what_follows_a_skipped_show_waits(conn, anilist):
    add_show(conn, title="Aoashi 2nd Season", status="skipped", tracked=0)
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-aaaaaa', 'anilist', '189', '', ?)", (NOW,))
    anilist[221] = link(year=2027, episodes=12, prequels=[189])
    p = placement.propose(conn, entry(221, "Aoashi 2nd Season Part 2"))
    assert (p["kind"], p["showTitle"], p["followsStatus"]) == ("wait", "Aoashi 2nd Season",
                                                              "skipped")
    with pytest.raises(placement.Refused):
        placement.apply(conn, entry(221), "s-aaaaaa", "season", 2)


def test_the_same_title_finds_the_show_by_alias_but_a_remake_does_not_join(conn, anilist):
    add_show(conn, title="Spirit Circle")
    conn.execute("INSERT INTO show_synonym (show_id, synonym, created_at) VALUES"
                 " ('s-aaaaaa', 'スピリットサークル', ?)", (NOW,))
    add_season(conn, "z-aaaaa1", 1, status="planned", days=weekly(dt.date(2026, 12, 27), 18))
    anilist[300] = link(dt.date(2026, 12, 27), 18)
    p = placement.propose(conn, entry(300, "スピリットサークル"))
    assert (p["how"], p["kind"], p["season"]) == ("title", "season", 1)
    conn.execute("UPDATE season SET anilist_id = 1")
    anilist.update({1: link(dt.date(2026, 12, 27), 18), 301: link(dt.date(2036, 1, 5), 12)})
    assert placement.propose(conn, entry(301, "Spirit Circle")) is None
    assert placement.propose(conn, entry(302, "呪術廻戦")) is None


def test_anilist_down_still_proposes_by_title(conn, monkeypatch):
    def down(ids):
        raise anilist_client.AniListError("down")

    monkeypatch.setattr(placement, "links_for", down)
    add_show(conn)
    add_season(conn, "z-aaaaa1", 1, 100, days=weekly(dt.date(2024, 1, 8), 12))
    p = placement.propose(conn, entry(200, "Undead Adventurer 2nd Season"))
    assert (p["kind"], p["season"]) == ("season", 2)
    assert "can't be reached" in p["unsure"]
    add_check.create_individual_season(conn, entry(200, "Undead Adventurer 2nd Season"))
    assert placement.suggestions(conn)[0]["place"] is None  # no button on half the facts


def test_a_taken_season_and_a_gap_are_refused(conn, anilist):
    add_show(conn)
    add_season(conn, "z-aaaaa1", 1, 100, days=weekly(dt.date(2024, 1, 8), 12))
    for season in (1, 3, 0, None):
        with pytest.raises(placement.Refused):
            placement.apply(conn, entry(200), "s-aaaaaa", "season", season)


def test_an_add_with_the_shows_tmdb_id_asks_instead_of_already_tracked(conn, anilist):
    add_show(conn)
    add_season(conn, "z-aaaaa1", 1, 100, days=weekly(dt.date(2024, 1, 8), 12))
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-aaaaaa', 'tmdb', '55', '', ?)", (NOW,))
    anilist[200] = link(year=2027, prequels=[100])
    add = {"media_shape": "episodic", "tracking_space": "anime", "primary_title": "romaji",
           "title_romaji": "Undead Adventurer 2nd Season", "anilist_id": 200, "tmdb_id": 55}
    with pytest.raises(shows.SequelDetectedError):
        shows.create_show_with_arr_add(conn, add)
    shows.skip_show(conn, add)  # skipping it leaves the show alone and is remembered
    assert conn.execute("SELECT status FROM show WHERE id = 's-aaaaaa'").fetchone()[0] \
        == "completed"
    assert browse._cross_reference(conn, [200])[200]["status"] == "skipped"


def test_discover_says_what_an_entry_continues(conn):
    add_show(conn, status="dropped")
    add_season(conn, "z-aaaaa1", 1, 100, status="dropped")
    media = {"id": 200, "title": {"romaji": "Something Else"}, "relations": {"edges": [
        {"relationType": "PREQUEL", "node": {"id": 100, "type": "ANIME"}}]}}
    assert placement.follows(conn, [media])[200] == {
        "show_id": "s-aaaaaa", "title": "Undead Adventurer", "status": "dropped",
        "stopped": True}


def test_a_film_skipped_as_anime_is_known_in_the_film_tab(conn):
    add_show(conn, title="SEED FREEDOM ZERO", native="機動戦士ガンダムSEED FREEDOM ZERO",
             status="skipped", tracked=0, shape="movie")
    film = {"id": 1695893, "original_language": "ja",
            "original_title": "機動戦士ガンダムSEED FREEDOM ZERO"}
    assert browse_tmdb._cross_reference_titles(conn, [film], "movie")[1695893]["status"] \
        == "skipped"
    assert browse_tmdb._cross_reference_titles(
        conn, [{**film, "original_title": "別の映画"}], "movie") == {}


def test_a_waiting_season_joins_with_its_status(conn, anilist):
    add_show(conn)
    add_season(conn, "z-aaaaa1", 1, 100, days=weekly(dt.date(2024, 1, 8), 12))
    waiting = add_check.create_individual_season(conn, entry(200, "Nozomanu 2nd Season"), "paused")
    anilist.update({100: link(dt.date(2024, 1, 8), 12),
                    200: link(year=2027, prequels=[100], titles=["Undead Adventurer Season 2"])})
    (s,) = placement.suggestions(conn)
    assert (s["title"], s["place"]["season"]) == ("Undead Adventurer Season 2", 2)
    new = placement.apply(conn, entry(200), "s-aaaaaa", "season", 2, waiting=waiting)
    row = conn.execute("SELECT * FROM season WHERE id = ?", (new,)).fetchone()
    assert (row["status"], row["anilist_id"], row["season_number"]) == ("paused", 200, 2)
    assert conn.execute("SELECT COUNT(*) FROM season WHERE kind = 'individual_season'"
                        ).fetchone()[0] == 0


def _dropped_show(conn, anilist, *, how="dropped"):
    add_show(conn, status=how)
    add_season(conn, "z-aaaaa1", 1, 100, status=how, days=weekly(dt.date(2025, 7, 1), 12))
    anilist.update({100: link(dt.date(2025, 7, 1), 12), 200: link(year=2027, prequels=[100])})


ADD = {"media_shape": "episodic", "tracking_space": "anime", "primary_title": "romaji",
       "title_romaji": "Undead Adventurer 2nd Season", "anilist_id": 200}


def _ask(conn, **extra):
    with pytest.raises(shows.SequelDetectedError) as err:
        shows.create_show_with_arr_add(conn, {**ADD, **extra})
    return json.loads(str(err.value)[len("sequel_of:"):])["place"]


@pytest.mark.parametrize("how", ["paused", "dropped", "skipped"])
def test_what_continues_a_stopped_show_is_asked_in_reviews(conn, anilist, how):
    _dropped_show(conn, anilist, how=how)
    place = _ask(conn, wanted_status="planned")
    assert f"season 1 as {how}" in place["question"] and "as planned?" in place["question"]
    assert _ask(conn)["reviewId"] == place["reviewId"]  # asked twice: one question
    assert placement.in_review(conn) == {200}
    assert conn.execute("SELECT COUNT(*) FROM season").fetchone()[0] == 1  # nothing added yet
    offered = json.loads(conn.execute("SELECT choices FROM pending_review").fetchone()[0])
    assert [o["id"] for o in offered] == placement.CHOICES


@pytest.mark.parametrize("choice, seasons", [
    ("yes_add_season", {100: ("tvdb_season", "dropped"), 200: ("tvdb_season", "planned")}),
    ("no_skip_entry", {100: ("tvdb_season", "dropped")}),
    ("remove_entry", {100: ("tvdb_season", "dropped")}),
    ("add_as_other_show", {100: ("tvdb_season", "dropped"), 200: ("individual_season", "planned")}),
])
def test_each_answer_does_what_it_says(conn, anilist, choice, seasons):
    _dropped_show(conn, anilist)
    place = _ask(conn)
    reviews.resolve_choice(conn, place["reviewId"], choice, "holodeck", None)
    assert {r["anilist_id"]: (r["kind"], r["status"]) for r in conn.execute(
        "SELECT * FROM season")} == seasons
    skipped = browse._cross_reference(conn, [200]).get(200, {}).get("status") == "skipped"
    assert skipped == (choice == "no_skip_entry")
    assert placement.in_review(conn) == set()
    if choice == "add_as_other_show":  # the wrong match is not proposed again
        assert placement.suggestions(conn)[0]["place"] is None


def _media(aid, prequel=None, title="Other"):
    edges = [{"relationType": "PREQUEL", "node": {"id": prequel, "type": "ANIME"}}] \
        if prequel else []
    return {"id": aid, "title": {"romaji": title}, "relations": {"edges": edges}}


def test_discover_leaves_out_what_you_stopped(conn, anilist):
    _dropped_show(conn, anilist)
    got = placement.follows(conn, [_media(200, 100), _media(300, None, "Undead Adventurer")])
    assert got[200]["stopped"] is True
    assert got[300]["stopped"] is False  # only the title matches: offered, then asked about


def test_a_skipped_special_or_an_old_skipped_season_hides_nothing(conn, anilist):
    add_show(conn, status="watching")
    add_season(conn, "z-aaaaa1", 1, 100, status="skipped", days=weekly(dt.date(2024, 7, 1), 12))
    add_season(conn, "z-aaaaa2", 2, 101, status="watching", first=13,
               days=weekly(dt.date(2025, 7, 1), 12))
    add_season(conn, "z-aaaaas", None, 102, kind="special", status="skipped")
    got = placement.follows(conn, [_media(200, 100), _media(201, 102)])
    assert (got[200]["stopped"], got[201]["stopped"]) == (False, False)


def _discover(conn, *media):
    result = {"items": [{"anilist_id": m["id"]} for m in media], "stopped_media": list(media)}
    placement.remember(list(media))
    asyncio.run(browse.skip_what_follows_stopped(conn, result))
    return result["items"]


def _facts(anilist, *ids):
    """The facts are remembered, as after a real fetch."""
    for i in ids:
        placement._cache[i] = (time.time(), anilist[i])


@pytest.mark.parametrize("how", ["paused", "dropped"])
def test_the_next_season_of_a_stopped_show_is_skipped_and_can_be_unskipped(conn, anilist, how):
    _dropped_show(conn, anilist, how=how)
    _facts(anilist, 100)
    (item,) = _discover(conn, _media(200, 100))
    z = conn.execute("SELECT * FROM season WHERE anilist_id = 200").fetchone()
    assert (z["season_number"], z["status"], z["status_set_manually"]) == (2, "skipped", 0)
    assert (item["lcars_season_id"], item["lcars_season_status"]) == (z["id"], "skipped")
    assert conn.execute("SELECT status FROM show").fetchone()[0] == how
    rules.set_level_status(conn, z["id"], "planned", "holodeck")
    assert conn.execute("SELECT status FROM show").fetchone()[0] == "planned"


def test_what_follows_a_skip_record_gets_one_and_can_be_unskipped(conn, anilist):
    add_show(conn, title="Aoashi 2nd Season", status="skipped", tracked=0)
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-aaaaaa', 'anilist', '189', '', ?)", (NOW,))
    anilist[200] = link(year=2027, episodes=12, prequels=[189])
    (item,) = _discover(conn, _media(200, 189, "Aoashi 2nd Season Part 2"))
    assert (item["lcars_status"], item["lcars_season_id"]) == ("skipped", None)
    place = _ask(conn)  # un-skipping it is the answer: no "are you sure"
    assert place["kind"] == "wait" and "reviewId" not in place
    add_check.create_individual_season(conn, entry(200, "Aoashi 2nd Season Part 2"))
    assert browse._cross_reference(conn, [200])[200]["season_status"] == "planned"
    assert conn.execute("SELECT status FROM show WHERE id = 's-aaaaaa'").fetchone()[0] \
        == "skipped"


def test_nothing_is_skipped_on_unknown_facts_nor_split_by_itself(conn, anilist):
    _dropped_show(conn, anilist)
    _discover(conn, _media(200, 100))  # season 1's facts were never fetched
    assert conn.execute("SELECT COUNT(*) FROM season").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM show").fetchone()[0] == 1
    _facts(anilist, 100)
    _discover(conn, _media(200, 100, "Undead Adventurer Part 2"))  # would split season 1
    assert [r[0] for r in conn.execute("SELECT kind FROM season")] == ["tvdb_season"]
    assert browse._cross_reference(conn, [200])[200]["status"] == "skipped"


def test_a_refusal_is_not_asked_again_for_every_row(conn, monkeypatch):
    asked = []

    def refuse(ids):
        asked.append(ids)
        raise anilist_client.AniListError("HTTP 429")

    monkeypatch.setattr(placement, "links_for", refuse)
    for i in range(300, 306):
        add_check.create_individual_season(conn, entry(i, f"Show {i}"))
    assert len(placement.suggestions(conn)) == 6
    assert len([ids for ids in asked if ids]) == 1


def test_anilist_is_asked_in_another_thread(conn, anilist, monkeypatch):
    _dropped_show(conn, anilist)
    anilist[100]["title"] = "Undead Adventurer"
    conn.execute("UPDATE show SET status = 'completed'")
    conn.execute("UPDATE season SET status = 'completed'")
    add_check.create_individual_season(conn, entry(200, "Undead Adventurer 2nd Season"))
    threads = []

    def fetch(ids):
        threads.append(threading.current_thread() is threading.main_thread())
        placement._cache.update({i: (time.time(), anilist.get(i)) for i in ids})
        return {i: anilist.get(i) for i in ids}

    def links(ids):
        missing = [i for i in ids if i not in placement._cache]
        return fetch(missing) if missing else {i: placement._cache[i][1] for i in ids}

    monkeypatch.setattr(placement, "links_for", links)
    (row,) = asyncio.run(placement.without_waiting(lambda: placement.suggestions(conn)))
    assert (row["place"]["kind"], row["place"]["season"]) == ("season", 2)
    assert threads and not any(threads)


def test_a_removed_entry_is_not_recorded_as_skipped_afterwards(conn, anilist):
    _dropped_show(conn, anilist)
    reviews.resolve_choice(conn, _ask(conn)["reviewId"], "remove_entry", "holodeck", None)
    _facts(anilist, 100)
    _discover(conn, _media(200, 100))
    assert conn.execute("SELECT COUNT(*) FROM season").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM show").fetchone()[0] == 1


def test_yes_checks_the_place_again(conn, anilist, monkeypatch):
    _dropped_show(conn, anilist)
    review = _ask(conn)["reviewId"]
    good = placement.links_for

    def refuse(ids):
        raise anilist_client.AniListError("HTTP 429")

    monkeypatch.setattr(placement, "links_for", refuse)
    with pytest.raises(reviews.ReviewError, match="can't be reached"):
        reviews.resolve_choice(conn, review, "yes_add_season", "holodeck", None)
    conn.rollback()
    monkeypatch.setattr(placement, "links_for", good)
    placement._refused_at = 0.0
    payload = json.loads(conn.execute("SELECT payload FROM pending_review").fetchone()[0])
    payload["place"]["season"] = 3  # as guessed while AniList was away
    conn.execute("UPDATE pending_review SET payload = ?", (json.dumps(payload),))
    with pytest.raises(reviews.ReviewError, match="another place"):
        reviews.resolve_choice(conn, review, "yes_add_season", "holodeck", None)
    reviews.resolve_choice(conn, review, "yes_add_season", "holodeck", None)
    assert conn.execute("SELECT season_number, status FROM season WHERE anilist_id = 200"
                        ).fetchone()[:] == (2, "planned")


def test_adding_a_skipped_film_unskips_it(conn, monkeypatch):
    monkeypatch.setattr(shows.metadata, "fetch_and_populate", lambda *a, **k: None)
    film = {"media_shape": "movie", "tracking_space": "tv", "primary_title": "english",
            "title_english": "Some Film", "tmdb_id": 77}
    sid = shows.skip_show(conn, film)
    assert shows.create_show(conn, film) == sid
    assert conn.execute("SELECT tracked, status FROM show WHERE id = ?", (sid,)).fetchone()[:] \
        == (1, "planned")
