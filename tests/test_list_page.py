"""Query.listPage's data (list_page.py) and the films' release dates (film_dates.py)."""

import json

import pytest

from lcars import air_sources, config, db, film_dates, list_page, util


@pytest.fixture
def conn(tmp_path):
    from alembic import command
    from alembic.config import Config

    path = tmp_path / "t.db"
    cfg = Config()
    cfg.set_main_option("script_location", "migrations")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(cfg, "head")
    c = db.connect(path)
    yield c
    db.close()


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    monkeypatch.setattr(config, "_current", config.Config(
        db_path="", bearer_token="t", tmdb_api_key="k", radarr_url="http://radarr",
        radarr_api_key="k", jellyfin_url="http://jelly/"))


def _show(conn, sid="s-aaaaaa", status="watching", shape="episodic", space="tv", **more):
    row = {"id": sid, "media_shape": shape, "tracking_space": space, "title_english": sid,
           "primary_title": "english", "status": status, "created_at": "a", "updated_at": "a",
           **more}
    conn.execute(f"INSERT INTO show ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                 tuple(row.values()))


def _season(conn, zid, n, status=None, show="s-aaaaaa", kind="tvdb_season", **more):
    row = {"id": zid, "show_id": show, "season_number": n, "kind": kind, "status": status,
           "source": "manual", "created_at": "a", "updated_at": "a", **more}
    conn.execute(f"INSERT INTO season ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                 tuple(row.values()))


_n = iter(range(10**6))


def _episode(conn, season, episode, date="2020-01-01T00:00:00Z", state="unwatched", file=False,
             show="s-aaaaaa", kind="regular"):
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,"
        " available_via_sonarr, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'a', 'a')",
        (f"e-{next(_n):06d}", show, season, episode, kind, date, state,
         "available" if file else "unavailable"))


def _watch(conn, at, season=1, episode=1, show="s-aaaaaa", platform=None):
    conn.execute(
        "INSERT INTO watch_event (id, show_id, season, episode, watched_at, platform, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'a')",
        (f"w-{next(_n):06d}", show, season, episode, at, platform))


def _one(conn):
    [show] = list_page.build(conn)["shows"]
    return show


def test_specials_and_skipped_seasons_do_not_count(conn):
    _show(conn)
    _season(conn, "z-000001", 1, "completed")
    _season(conn, "z-000002", 2, "skipped")
    _season(conn, "z-000000", 0, kind="special")
    _episode(conn, 1, 1, state="watched")
    _episode(conn, 1, 2, "2021-02-03T00:00:00Z", state="watched")
    _episode(conn, 2, 1, "2024-01-01T00:00:00Z")
    _episode(conn, 0, 1, state="watched", kind="special")
    s = _one(conn)
    assert (s["watched"], s["total"]) == (2, 2)
    assert (s["first"], s["last"], s["years"]) == ("2020-01-01", "2021-02-03", [2020, 2021])
    assert [z["n"] for z in s["seasons"]] == [1]


def test_an_announced_season_leaves_nothing_to_watch_yet(conn):
    """ "Started, not finished" lists what has something aired left (user, 2026-12-28)."""
    _show(conn, status="planned")
    for n in (1, 2, 3, 4):
        _season(conn, f"z-00000{n}", n)
    _episode(conn, 1, 1, state="watched")
    _episode(conn, 2, 1, date=None)                        # announced, no date
    _episode(conn, 2, 2, date="2999-01-01T00:00:00Z")      # announced, with one
    s = _one(conn)
    assert (s["watched"], s["total"], s["due"]) == (1, 3, 0)
    _episode(conn, 3, 1)                                   # aired, not watched
    _episode(conn, 4, 1, date=None, file=True)             # here before its date is known
    s = _one(conn)
    assert (s["due"], [z["due"] for z in s["seasons"]]) == (2, [0, 0, 1, 1])


def test_a_date_only_episode_is_due_once_its_day_is_over(conn):
    _show(conn)
    _season(conn, "z-000001", 1)
    _episode(conn, 1, 1, date=util.utc_iso_offset(0)[:10] + "T00:00:00Z")
    conn.execute("UPDATE episode SET air_precision = 'date', air_local_date = '2026-01-01',"
                 " air_aired_at = '2999-01-01T00:00:00Z'")
    assert _one(conn)["due"] == 0


def test_skipped_and_untracked_shows_are_left_out(conn):
    _show(conn, "s-000001", "skipped")
    _show(conn, "s-000002", tracked=0)
    _show(conn, "s-000003", "dropped")
    assert [s["id"] for s in list_page.build(conn)["shows"]] == ["s-000003"]


def test_airing_agrees_with_the_rule_the_refresh_uses(conn):
    _show(conn)
    for n, date in enumerate((None, util.utc_iso_offset(5), util.utc_iso_offset(-13),
                              util.utc_iso_offset(-15)), start=1):
        _season(conn, f"z-00000{n}", n)
        _episode(conn, n, 1, date)
    states = air_sources.season_states(conn, "s-aaaaaa")
    got = {z["n"]: z["airing"] for z in _one(conn)["seasons"]}
    assert got == {n: state == "airing" for n, state in states.items()}
    assert got == {1: True, 2: True, 3: True, 4: False}


def test_backlog_counts_per_season(conn):
    _show(conn)
    _season(conn, "z-000001", 1)
    _episode(conn, 1, 1, "2020-01-01T00:00:00Z", file=True)
    _episode(conn, 1, 2, "2020-01-08T00:00:00Z", file=True)
    _episode(conn, 1, 3, file=True, state="watched")
    _episode(conn, 1, 4)
    assert _one(conn)["todo"] == [[1, 2, "2020-01-08"]]


def test_what_is_on_the_server_per_season_show_and_film(conn):
    _show(conn)
    _season(conn, "z-000001", 1)
    _season(conn, "z-000002", 2)
    _season(conn, "z-000003", 3, "skipped")
    _episode(conn, 1, 1, file=True, state="watched")
    _episode(conn, 1, 2, file=True)
    _episode(conn, 1, 3)
    _episode(conn, 2, 1)
    _episode(conn, 3, 1, file=True)  # a skipped season does not count
    _show(conn, "s-film01", shape="movie", available_via_radarr="available")
    _show(conn, "s-film02", shape="movie")
    by = {s["id"]: s for s in list_page.build(conn)["shows"]}
    assert [z["here"] for z in by["s-aaaaaa"]["seasons"]] == [2, 0]
    assert by["s-aaaaaa"]["here"] == 2
    assert (by["s-film01"]["here"], by["s-film02"]["here"]) == (1, 0)


def test_next_to_play_is_the_first_unwatched_episode_with_a_file(conn):
    _show(conn)
    _season(conn, "z-000001", 1)
    _season(conn, "z-000002", 2)
    _season(conn, "z-000003", 3, "skipped")
    _episode(conn, 0, 1, file=True, kind="special")
    _episode(conn, 1, 1, file=True, state="watched")
    _episode(conn, 1, 2)
    _episode(conn, 2, 2, file=True)
    _episode(conn, 2, 1, file=True)
    _episode(conn, 3, 1, file=True)
    conn.execute("UPDATE episode SET file_path_sonarr = '/data/' || season || 'x' || episode"
                 " WHERE available_via_sonarr = 'available'")
    s = _one(conn)
    assert s["next"][1:] == [2, 1, "/data/2x1"]
    assert [z["next"] and z["next"][1:] for z in s["seasons"]] == [None, [2, 1, "/data/2x1"]]
    conn.execute("UPDATE episode SET state = 'watched' WHERE season = 2")
    assert _one(conn)["next"][1:] == [0, 1, "/data/0x1"]  # a special, when nothing else is left


def test_next_to_play_of_a_film(conn):
    more = {"shape": "movie", "available_via_radarr": "available", "file_path_radarr": "/data/f"}
    _show(conn, "s-film01", **more)
    _show(conn, "s-film02", "completed", **more)
    _show(conn, "s-film03", shape="movie")
    by = {s["id"]: s["next"] for s in list_page.build(conn)["shows"]}
    assert by == {"s-film01": ["s-film01", None, None, "/data/f"],
                  "s-film02": None, "s-film03": None}


def test_last_watched_ignores_import_days(conn, monkeypatch):
    monkeypatch.setattr(list_page, "BULK_WATCH_DAY", 2)
    _show(conn)
    _season(conn, "z-000001", 1)
    _episode(conn, 1, 1)
    _watch(conn, "2024-05-05T20:00:00Z")
    _watch(conn, "2024-06-06T20:00:00Z", platform="trakt_import")
    for h in range(3):
        _watch(conn, f"2025-01-01T0{h}:00:00Z")
    s = _one(conn)
    assert s["lw"] == s["seasons"][0]["lw"] == "2024-05-05T20:00:00Z"


def test_a_season_shows_its_own_list_links_and_the_show_its_first(conn):
    _show(conn, space="anime")
    _season(conn, "z-000001", 1, anilist_id=11, mal_id=12)
    _season(conn, "z-000002", 2, anilist_id=21)
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-aaaaaa', 'tvmaze', '-1', 'x', 'a'),"
                 " ('s-aaaaaa', 'tvdb', '5', 'u', 'a')")
    s = _one(conn)
    assert [x[:2] for x in s["ext"]] == [["tvdb", "5"], ["anilist", "11"], ["mal", "12"]]
    assert s["seasons"][1]["ext"] == [["anilist", "21", "https://anilist.co/anime/21"]]
    assert s["type"] == "anime"


def test_a_film_takes_its_release_date_and_status(conn):
    _show(conn, "s-000001", "completed", "movie", release_date="2001-12-19")
    _show(conn, "s-000002", "planned", "movie", release_date=util.utc_iso_offset(30)[:10])
    _show(conn, "s-000003", "planned", "movie")
    a, b, c = list_page.build(conn)["shows"]
    assert (a["watched"], a["total"], a["first"], a["years"]) == (1, 1, "2001-12-19", [2001])
    assert (b["watched"], a["airing"], b["airing"], c["airing"]) == (0, False, True, False)
    assert c["first"] is None and c["years"] == []


def test_the_answer_is_plain_json(conn):
    _show(conn, genres_raw=json.dumps(["Drama"]))
    assert json.loads(json.dumps(list_page.build(conn)))["shows"][0]["genres"] == ["Drama"]


# --- film dates -----------------------------------------------------------------


def _film(conn, sid, tmdb=None, **more):
    _show(conn, sid, shape="movie", status=more.pop("status", "planned"), **more)
    if tmdb:
        conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                     " VALUES (?, 'tmdb', ?, 'u', 'a')", (sid, tmdb))


def _date(conn, sid):
    return conn.execute("SELECT release_date FROM show WHERE id = ?", (sid,)).fetchone()[0]


@pytest.fixture
def sources(monkeypatch):
    calls = []
    monkeypatch.setattr(film_dates, "_from_radarr",
                        lambda cfg: calls.append("radarr") or {"1": "1999-03-31"})
    monkeypatch.setattr("lcars.tmdb_client.TmdbClient.movie_release_date",
                        lambda self, i: calls.append(i) or {2: "2003-05-15"}.get(i))
    monkeypatch.setattr("lcars.anilist_client.fetch_media_facts", lambda i: calls.append(f"al{i}")
                        or {"startDate": {"year": 2009, "month": 8, "day": 1}})
    return calls


def test_film_dates_radarr_first_then_tmdb_then_anilist(conn, sources):
    _film(conn, "s-000001", "1")
    _film(conn, "s-000002", "2")
    _film(conn, "s-000003", space="anime")
    _season(conn, "z-000001", 1, show="s-000003", anilist_id=77)
    assert film_dates.fill(conn) == {"filled": 3, "remaining": 0}
    assert [_date(conn, f"s-00000{n}") for n in (1, 2, 3)] == [
        "1999-03-31", "2003-05-15", "2009-08-01"]
    assert sources == ["radarr", 2, "al77"]


def test_a_film_with_a_past_date_is_never_asked_about_again(conn, sources):
    _film(conn, "s-000001", "2", release_date="2003-05-15",
          release_checked_at=util.utc_iso_offset(-900))
    assert film_dates.fill(conn) == {"filled": 0, "remaining": 0}
    assert sources == []


def test_an_unknown_date_waits_a_week_and_a_known_one_is_kept(conn, sources):
    future = util.utc_iso_offset(60)[:10]
    _film(conn, "s-000001", "9")
    _film(conn, "s-000002", "8", release_date=future)
    film_dates.fill(conn)
    assert _date(conn, "s-000001") is None and _date(conn, "s-000002") == future
    sources.clear()
    film_dates.fill(conn)
    assert sources == []
    conn.execute("UPDATE show SET release_checked_at = ?", (util.utc_iso_offset(-8),))
    film_dates.fill(conn)
    assert sorted(sources, key=str) == [8, 9, "radarr"]


def test_a_film_nobody_can_be_asked_about_is_not_marked_checked(conn, sources, monkeypatch):
    monkeypatch.setattr(config.get_current(), "tmdb_api_key", None)
    _film(conn, "s-000001", "2")
    _film(conn, "s-000002", "3", space="anime")
    _season(conn, "z-000001", 1, show="s-000002", anilist_id=77)
    assert film_dates.fill(conn) == {"filled": 1, "remaining": 1}
    assert _date(conn, "s-000002") == "2009-08-01"  # AniList stands in
    assert conn.execute("SELECT COUNT(release_checked_at) FROM show").fetchone()[0] == 1


def test_only_a_few_lookups_per_call(conn, sources):
    for n in range(5):
        _film(conn, f"s-00000{n}", str(100 + n))
    assert film_dates.fill(conn, limit=2) == {"filled": 0, "remaining": 3}
    assert film_dates.fill(conn, limit=9) == {"filled": 0, "remaining": 0}


def test_a_service_that_fails_leaves_the_film_for_next_time(conn, sources, monkeypatch):
    from lcars import tmdb_client

    def boom(self, i):
        raise tmdb_client.TmdbError("down")

    monkeypatch.setattr("lcars.tmdb_client.TmdbClient.movie_release_date", boom)
    for n in range(4):
        _film(conn, f"s-00000{n}", str(100 + n))
    assert film_dates.fill(conn) == {"filled": 0, "remaining": 4}
    assert conn.execute("SELECT COUNT(release_checked_at) FROM show").fetchone()[0] == 0


def test_when_a_show_and_a_season_were_added(conn):
    """The "Recently added" sort: a season has its own day, a new one can join an old show."""
    _show(conn, created_at="2026-08-11T10:00:00Z")
    _season(conn, "z-000001", 1, created_at="2026-08-11T10:00:00Z")
    _season(conn, "z-000002", 2, created_at="2026-12-29T09:00:00Z")
    s = _one(conn)
    assert s["added"] == "2026-08-11T10:00:00Z"
    assert [z["added"] for z in s["seasons"]] == ["2026-08-11T10:00:00Z", "2026-12-29T09:00:00Z"]
