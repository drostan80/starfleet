"""The Statistics page (stats.py), what to score (score_ask.py) and the missing lengths and genres
(show_facts.py)."""

import json

import pytest
from tests.test_list_page import _episode, _season, _show, _watch, cfg, conn  # noqa: F401

from lcars import config, list_page, pieces, score_ask, show_facts, stats, util


@pytest.fixture(autouse=True)
def home(monkeypatch, cfg):  # noqa: F811
    monkeypatch.setattr(config.get_current(), "home_timezone", "Europe/Dublin")
    show_facts._asked.clear()


def _one(conn):  # noqa: F811
    return stats.build(conn)["shows"][0]


def test_ready_is_what_is_on_the_server_and_not_watched(conn):  # noqa: F811
    _show(conn, status="planned")
    _season(conn, "z-000001", 1, "planned")
    _episode(conn, 1, 1, state="watched", file=True)
    _episode(conn, 1, 2, file=True)
    _episode(conn, 1, 3)
    _show(conn, "s-f00001", "planned", shape="movie", available_via_radarr="available")
    _show(conn, "s-f00002", "completed", shape="movie", available_via_radarr="available")
    got = {s["id"]: s for s in list_page.build(conn)["shows"]}
    assert [got[i]["ready"] for i in ("s-aaaaaa", "s-f00001", "s-f00002")] == [1, 1, 0]
    assert got["s-aaaaaa"]["seasons"][0]["ready"] == 1


def test_time_uses_the_shows_length_and_says_what_is_unknown(conn):  # noqa: F811
    _show(conn, duration_minutes=24)
    _season(conn, "z-000001", 1, "watching")
    for n, state in enumerate(["watched", "watched", "unwatched"], 1):
        _episode(conn, 1, n, state=state)
    s = _one(conn)
    assert (s["mins"], s["left"], s["known"], s["watched"]) == (48, 24, 2, 2)
    conn.execute("UPDATE show SET duration_minutes = NULL")
    s = _one(conn)
    assert (s["mins"], s["known"], s["watched"]) == (0, 0, 2)


def test_skipped_seasons_do_not_add_time(conn):  # noqa: F811
    _show(conn, duration_minutes=24)
    _season(conn, "z-000001", 1, "watching")
    _season(conn, "z-000002", 2, "skipped")
    _episode(conn, 1, 1, state="watched")
    _episode(conn, 2, 1)
    assert (_one(conn)["mins"], _one(conn)["left"]) == (24, 0)


def test_the_day_is_the_day_at_home_and_a_watch_counts_once(conn):  # noqa: F811
    _show(conn, duration_minutes=24)
    _season(conn, "z-000001", 1, "watching")
    _episode(conn, 1, 1, state="watched")
    _watch(conn, "2026-07-01T23:30:00Z")  # 00:30 on the 2nd in Dublin
    _watch(conn, "2026-07-02T08:00:00Z")  # the same episode, the same day
    got = stats.build(conn)
    assert got["days"] == [["2026-07-02", "tv", 1, 24]]
    assert got["clock"]["tv"][3 * 24 + 0] == 1  # Thursday, midnight
    assert got["undated"]["tv"] == 0


def test_imports_are_counted_as_undated(conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(list_page, "BULK_WATCH_DAY", 2)
    _show(conn)
    for n in range(1, 4):
        _episode(conn, 1, n, state="watched")
        _watch(conn, "2026-07-11T10:00:00Z", episode=n)
    _watch(conn, "2026-07-20T10:00:00Z", episode=1)  # this one also has a real day
    got = stats.build(conn)
    assert [d[0] for d in got["days"]] == ["2026-07-20"]
    assert got["undated"]["tv"] == 2
    json.dumps(got)


def test_the_score_is_the_shows_own_or_its_seasons_mean(conn):  # noqa: F811
    _show(conn)
    _season(conn, "z-000001", 1, "completed", score=10)
    _season(conn, "z-000002", 2, "completed", score=13)
    assert _one(conn)["score"] == 11.5
    conn.execute("UPDATE show SET score = 15")
    assert _one(conn)["score"] == 15


# ── what to score ──


def _finished(conn, season, days=0, show="s-aaaaaa", before="watching"):  # noqa: F811
    conn.execute(
        "INSERT INTO season_status_change (season_id, show_id, previous_status, new_status,"
        " changed_at, changed_by) VALUES (?, ?, ?, 'completed', ?, 'auto_complete')",
        (season, show, before, util.utc_iso_offset(-days)))


def test_a_season_just_finished_is_asked_for_with_its_score(conn):  # noqa: F811
    _show(conn)
    for n, more in enumerate([{}, {"score": 12}, {}], 1):
        _season(conn, f"z-00000{n}", n, "completed", **more)
    _finished(conn, "z-000001")
    _finished(conn, "z-000002")  # has one: asked all the same
    _finished(conn, "z-000003", days=9)  # too long ago
    got = {t["season"]: (t["n"], t["score"], t["asShow"]) for t in score_ask.build(conn)}
    assert got == {"z-000001": (1, None, False), "z-000002": (2, 12, False)}
    conn.execute("UPDATE season SET status = 'watching' WHERE id = 'z-000001'")  # taken back
    assert [t["season"] for t in score_ask.build(conn)] == ["z-000002"]


def test_an_answered_card_comes_back_only_when_finished_again(conn):  # noqa: F811
    _show(conn)
    _season(conn, "z-000001", 1, "completed")
    _finished(conn, "z-000001", days=1)
    score_ask.answer(conn, ["z-000001"])
    score_ask.answer(conn, ["z-000001"])  # from another device
    assert score_ask.build(conn) == []
    conn.execute("UPDATE finish_answered SET answered_at = ?", (util.utc_iso_offset(-0.5),))
    _finished(conn, "z-000001")
    assert len(score_ask.build(conn)) == 1


def test_a_one_season_show_scored_as_a_show_offers_that_score(conn):  # noqa: F811
    _show(conn, score=15)
    _season(conn, "z-000001", 1, "completed")
    _finished(conn, "z-000001")
    [t] = score_ask.build(conn)
    assert (t["score"], t["asShow"]) == (15, True)
    _season(conn, "z-000002", 2, "planned")  # several seasons: each has its own
    [t] = score_ask.build(conn)
    assert (t["score"], t["asShow"]) == (None, False)


def _in(days):
    return util.utc_iso_offset(days)[:10]


def test_it_says_when_the_files_go(conn):  # noqa: F811
    _show(conn, status="watching")
    _season(conn, "z-000001", 1, "completed")
    _finished(conn, "z-000001", days=1)
    _episode(conn, 1, 1, date=util.utc_iso_offset(-400))

    def files():
        [t] = score_ask.build(conn)
        return t["files"], t["gone"]

    assert files() == (False, None)
    _episode(conn, 1, 2, date=util.utc_iso_offset(-300), file=True)
    assert files() == (True, None)  # the show goes on: its files stay
    conn.execute("UPDATE show SET status = 'completed'")
    assert files() == (True, _in(14))  # old show: 15 days from the day it was finished
    conn.execute("INSERT INTO status_change (id, show_id, previous_status, new_status, changed_at,"
                 " changed_by) VALUES ('c-000001', 's-aaaaaa', 'watching', 'completed', ?, 'x')",
                 (util.now_utc_iso(),))
    assert files() == (True, _in(15))  # the show was finished after the season
    _episode(conn, 1, 3, date=util.utc_iso_offset(-2), file=True)
    assert files() == (True, _in(23))  # aired 2 days ago: 10 days after airing, then 15


def test_a_film_with_a_score_and_a_file(conn):  # noqa: F811
    _show(conn, "s-f00001", "completed", shape="movie", score=11,
          available_via_radarr="available")
    conn.execute("INSERT INTO status_change (id, show_id, previous_status, new_status, changed_at,"
                 " changed_by) VALUES ('c-000001', 's-f00001', 'planned', 'completed', ?, 'x')",
                 (util.now_utc_iso(),))
    [t] = score_ask.build(conn)
    assert (t["score"], t["asShow"], t["files"], t["gone"]) == (11, True, True, _in(20))
    score_ask.answer(conn, ["s-f00001"])
    assert score_ask.build(conn) == []


def test_a_film_just_finished_is_asked_for_and_a_clean_up_is_not(conn, monkeypatch):  # noqa: F811
    _show(conn, "s-f00001", "completed", shape="movie")
    conn.execute("INSERT INTO status_change (show_id, previous_status, new_status, changed_at,"
                 " changed_by) VALUES ('s-f00001', 'planned', 'completed', ?, 'holodeck')",
                 (util.now_utc_iso(),))
    got = score_ask.build(conn)
    assert [(t["show"], t["season"]) for t in got] == [("s-f00001", None)]
    monkeypatch.setattr(score_ask, "MOST", 0)
    assert score_ask.build(conn) == []


# ── lengths and genres ──


def _tmdb(conn, sid, tmdb):  # noqa: F811
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES (?, 'tmdb', ?, 'u', 'a')", (sid, tmdb))


@pytest.fixture
def tmdb(monkeypatch):
    asked = []
    answers = {
        1: {"genres": [{"name": "Sci-Fi & Fantasy"}, {"name": "Drama"}],
            "season/1": {"episodes": [{"runtime": 42}, {"runtime": 44}, {"runtime": 90}]}},
        2: {"genres": [{"name": "Comedy"}], "runtime": 101},
    }

    def details(self, tmdb_id, *, movie):
        asked.append(tmdb_id)
        return answers.get(tmdb_id)

    monkeypatch.setattr("lcars.tmdb_client.TmdbClient.details", details)
    return asked


def _fill(conn, **more):  # noqa: F811
    return pieces.all_at_once(show_facts.fill_steps(conn, **more))


def _facts(conn, sid):  # noqa: F811
    r = conn.execute("SELECT duration_minutes, genres_raw FROM show WHERE id = ?", (sid,))
    minutes, genres = r.fetchone()
    return minutes, json.loads(genres or "[]")


def test_series_and_films_get_length_and_genres(conn, tmdb):  # noqa: F811
    _show(conn, "s-000001", "completed")
    _show(conn, "s-000002", "completed", shape="movie")
    _tmdb(conn, "s-000001", "1")
    _tmdb(conn, "s-000002", "2")
    assert _fill(conn) == {"filled": 2, "remaining": 0}
    assert _facts(conn, "s-000001") == (44, ["Sci-Fi & Fantasy", "Drama"])
    assert _facts(conn, "s-000002") == (101, ["Comedy"])


def test_what_is_there_is_never_replaced(conn, tmdb):  # noqa: F811
    _show(conn, "s-000001", duration_minutes=30)
    _show(conn, "s-000003", genres_raw='["Crime"]')
    for sid in ("s-000001", "s-000003"):
        _tmdb(conn, sid, "1")
    _fill(conn)
    assert _facts(conn, "s-000001") == (30, ["Sci-Fi & Fantasy", "Drama"])
    assert _facts(conn, "s-000003") == (44, ["Crime"])


def test_what_tmdb_does_not_know_does_not_block_the_rest(conn, tmdb):  # noqa: F811
    _show(conn, "s-000001", "completed", shape="movie")
    _show(conn, "s-000002", "completed")
    _show(conn, "s-000003", "completed", shape="movie")
    for sid, i in (("s-000001", "77"), ("s-000002", "78"), ("s-000003", "2")):
        _tmdb(conn, sid, i)
    for _ in range(4):
        _fill(conn, limit=1)
    assert tmdb == [77, 78, 2]  # each asked once
    assert _facts(conn, "s-000003")[0] == 101


def test_anime_and_skipped_shows_are_left_alone(conn, tmdb):  # noqa: F811
    _show(conn, "s-000001", space="anime")
    _show(conn, "s-000002", "skipped")
    for sid in ("s-000001", "s-000002"):
        _tmdb(conn, sid, "1")
    assert _fill(conn) == {"filled": 0, "remaining": 0}
    assert tmdb == []


def test_a_season_ticked_as_a_whole_says_nothing_about_the_day(conn):  # noqa: F811
    _show(conn)
    for n in range(1, 9):
        _episode(conn, 1, n, state="watched")
        _watch(conn, "2026-12-21T14:28:14Z", episode=n)
    for n in range(1, 4):  # AniList: "watched episode 1 - 3 of season 2"
        _episode(conn, 2, n, state="watched")
        _watch(conn, "2026-12-20T14:00:00Z", season=2, episode=n)
    got = stats.build(conn)
    assert got["days"] == [["2026-12-20", "tv", 3, 0]]
    assert got["undated"]["tv"] == 8


# ── what LCARS would ask before a status change ──


def test_the_question_changes_nothing(conn):  # noqa: F811
    from lcars import status_rules
    _show(conn, status="watching")
    _season(conn, "z-000001", 1, "watching")
    _episode(conn, 1, 1, date="2999-01-01T00:00:00Z")
    conn.commit()
    before = list(conn.iterdump())
    assert "unaired" in status_rules.question(conn, "completed", season_id="z-000001")
    assert "unaired" in status_rules.question(conn, "completed", show_id="s-aaaaaa")
    assert status_rules.question(conn, "paused", show_id="s-aaaaaa") is None
    assert not conn.in_transaction
    assert list(conn.iterdump()) == before


# ── a real evening beside a season ticked as a whole, one day's viewings, and correcting one ──


def _ticked(conn, sid, n, at="2026-12-28T09:07"):  # noqa: F811
    for e in range(1, n + 1):  # a click each, a moment apart
        _episode(conn, 1, e, state="watched", show=sid)
        _watch(conn, f"{at}:{e:02d}.{e:03d}Z", episode=e, show=sid)


def test_a_real_watch_beside_batches_keeps_its_day(conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(list_page, "BULK_WATCH_DAY", 20)
    for sid in ("s-old001", "s-old002", "s-real01"):
        _show(conn, sid)
        _season(conn, sid.replace("s-", "z-"), 1, "watching", show=sid)
    _ticked(conn, "s-old001", 15)
    _ticked(conn, "s-old002", 8)
    _episode(conn, 1, 1, state="watched", show="s-real01")
    _watch(conn, "2026-12-28T18:56:59.139Z", show="s-real01")
    _watch(conn, "2026-12-28T18:57:30Z", show="s-real01", platform="mpv-helper")
    got = stats.build(conn)
    assert got["days"] == [["2026-12-28", "tv", 1, 0]]
    [w] = stats.watch_log(conn, day="2026-12-28")
    assert (w["show"], len(w["ids"]), w["at"]) == ("s-real01", 2, "2026-12-28T18:56:59.139Z")
    lw = {s["id"]: s["lw"] for s in list_page.build(conn)["shows"]}
    assert lw["s-old001"] is None and lw["s-real01"] == "2026-12-28T18:57:30Z"
    assert all(w["batch"] for w in stats.watch_log(conn, show_id="s-old002", season=1))


@pytest.fixture
def sent(monkeypatch):
    """What AniList and MAL are told."""
    from lcars import anilist_client, mal_client
    box = []
    monkeypatch.setattr(config.get_current(), "anilist_access_token", "a")
    monkeypatch.setattr(config.get_current(), "mal_access_token", "m")
    monkeypatch.setattr(anilist_client, "save_media_list_entry",
                        lambda _t, ext, **f: box.append((ext, f)) or {})
    monkeypatch.setattr(mal_client, "update_my_list_status",
                        lambda _t, ext, **f: box.append((ext, f)) or {})
    return box


def _move(conn, monkeypatch, at, **which):  # noqa: F811
    from lcars import db, resolvers
    monkeypatch.setattr(db, "get_connection", lambda: conn)
    where = " AND ".join(f"{k} IS ?" for k in which)
    ids = [r[0] for r in conn.execute(f"SELECT id FROM watch_event WHERE {where}",
                                      tuple(which.values()))]
    assert resolvers.resolve_update_watch_events(None, None, ids, at)


def _seen_in_july(conn):  # noqa: F811
    _show(conn, space="anime", status="completed")
    _season(conn, "z-000001", 1, "completed", anilist_id=11, mal_id=22,
            started_at="2026-07-10T20:00:00Z", completed_at="2026-07-12T20:00:00Z")
    for n in (1, 2, 3):
        _episode(conn, 1, n, state="watched")
        _watch(conn, f"2026-07-{9 + n}T20:00:00Z", episode=n)


def test_the_first_and_last_episode_move_the_dates_on_the_lists(conn, sent, monkeypatch):  # noqa: F811
    _seen_in_july(conn)
    _move(conn, monkeypatch, "2026-07-04T23:30:00Z", episode=1)  # 00:30 on the 5th at home
    assert sent == [(11, {"started_at": "2026-07-05"}), (22, {"start_date": "2026-07-05"})]
    sent.clear()
    _move(conn, monkeypatch, "2026-07-08T20:00:00+01:00", episode=2)
    assert sent == []
    _move(conn, monkeypatch, "2026-07-20T10:00:00Z", episode=3)
    assert sent == [(11, {"completed_at": "2026-07-20"}), (22, {"finish_date": "2026-07-20"})]
    z = conn.execute("SELECT started_at, completed_at FROM season").fetchone()
    assert tuple(z) == ("2026-07-04T23:30:00Z", "2026-07-20T10:00:00Z")


def test_correcting_a_rewatch_moves_no_date(conn, sent, monkeypatch):  # noqa: F811
    _seen_in_july(conn)
    _watch(conn, "2026-11-01T20:00:00Z", episode=1)
    _move(conn, monkeypatch, "2026-10-01T20:00:00Z", watched_at="2026-11-01T20:00:00Z")
    assert sent == []


def test_a_season_not_finished_gets_no_end_and_a_future_time_is_refused(
        conn, sent, monkeypatch):  # noqa: F811
    from graphql import GraphQLError
    _seen_in_july(conn)
    conn.execute("UPDATE season SET status = 'watching', completed_at = NULL")
    _move(conn, monkeypatch, "2026-07-20T10:00:00Z", episode=3)
    assert sent == []
    with pytest.raises(GraphQLError, match="future"):
        _move(conn, monkeypatch, "2999-01-01T00:00:00Z", episode=3)


def test_seasons_in_one_entry_start_with_the_first_and_end_with_the_last(
        conn, sent, monkeypatch):  # noqa: F811
    _seen_in_july(conn)
    _season(conn, "z-000002", 2, "completed", anilist_id=11, mal_id=22)
    _episode(conn, 2, 1, state="watched")
    _watch(conn, "2026-08-01T20:00:00Z", season=2)
    _move(conn, monkeypatch, "2026-08-02T20:00:00Z", season=2)
    assert [f for _, f in sent] == [{"completed_at": "2026-08-02"}, {"finish_date": "2026-08-02"}]


def test_a_film_watched_offline_keeps_its_day(conn, sent, monkeypatch):  # noqa: F811
    from lcars import db, resolvers
    monkeypatch.setattr(db, "get_connection", lambda: conn)
    _show(conn, shape="movie", status="planned", space="anime")
    _season(conn, "z-000001", 1, "planned", anilist_id=11, mal_id=22)
    resolvers.resolve_add_watch_event(None, None, "s-aaaaaa", None, None, "2026-07-04T12:00:00Z")
    told = {k: v for _, f in sent for k, v in f.items() if "date" in k or k.endswith("_at")}
    assert told == {"completed_at": "2026-07-04", "finish_date": "2026-07-04"}
    _move(conn, monkeypatch, "2026-07-03T12:00:00Z", show_id="s-aaaaaa")
    z = conn.execute("SELECT started_at, completed_at FROM season").fetchone()
    assert tuple(z) == ("2026-07-03T12:00:00Z",) * 2
