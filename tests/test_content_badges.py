"""content_badges: what each source's answer lights, who is asked when, and what the user set."""

import httpx
import pytest
from tests.test_part_spans import conn  # noqa: F401

from lcars import anilist_client, config, content_badges, ddd_client, mal_client, util

S = "s-psp001"


def _keys(rows, least=1):
    return {b for b, _, _, lights in rows if lights >= least}


def _show(c, sid, status="planned", shape="episodic", space="tv", imdb=None, **cols):
    c.execute("INSERT INTO show (id, media_shape, tracking_space, title_english, primary_title,"
              " status, tracked, created_at, updated_at) VALUES (?, ?, ?, ?, 'english', ?, 1, '',"
              " '')", (sid, shape, space, sid, status))
    for k, v in cols.items():
        c.execute(f"UPDATE show SET {k} = ? WHERE id = ?", (v, sid))
    if imdb:
        c.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                  " VALUES (?, 'imdb', ?, '', '')", (sid, imdb))


def _ep(c, sid, days):
    c.execute("INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, created_at,"
              " updated_at) VALUES (?, ?, 1, 1, 'regular', ?, '', '')",
              ("e-" + sid[2:], sid, util.utc_iso_offset(days)))


def test_what_anilist_and_mal_say():
    def al(genres=(), adult=False, **tags):
        return _keys(content_badges.from_anilist({
            "isAdult": adult, "genres": genres,
            "tags": [{"name": k.replace("_", " "), "rank": v} for k, v in tags.items()]}))

    assert al() == set() == _keys(content_badges.from_anilist({}))
    assert al(["Ecchi"], Nudity=49) == {"ecchi"} and al(Nudity=50) == {"nudity"}
    assert al(Gore=20) == {"violence"} and al(Gore=60) == {"gore"} and al(Torture=10) == {"gore"}
    assert al(["Hentai"], True) == {"porn"} and al(adult=True) == {"erotic"}
    assert al(Suicide=5) == {"psychological"} and al(Rape=40) == {"sexual_violence"}
    assert al(["Comedy"], Tragedy=70) == {"happy", "sad"}

    def mal(rating=None, *genres):
        return _keys(content_badges.from_mal(
            {"rating": rating, "genres": [{"name": g} for g in genres]}))

    assert mal("rx") == {"porn"} and mal("r+", "Erotica") == {"erotic"} and mal("r") == {"violence"}
    assert mal("pg_13", "Gore") == {"gore"} and mal() == set()


def _t(yes, no=0, level=None):
    return {"yes": yes, "no": no, "level": level}


def test_what_the_voters_say():
    lit = lambda t: _keys(content_badges.from_ddd(t))  # noqa: E731
    assert lit({}) == set() and lit({279: _t(4)}) == set() and lit({279: _t(5)}) == {"nudity"}
    assert lit({279: _t(9, 5)}) == set()  # disputed
    assert lit({197: _t(50)}) == set()  # sexual content alone is no nudity
    blood = {188: _t(40, 0, "Excessive")}
    assert lit(blood) == {"violence"}
    assert lit({**blood, 203: _t(9), 296: _t(9)}) == {"violence"}
    assert lit({**blood, 203: _t(9), 296: _t(9), 331: _t(9)}) == {"violence", "gore"}
    assert lit({232: _t(9)}) == set() and lit({232: _t(9), 343: _t(9)}) == {"violence"}
    assert lit({167: _t(9)}) == set() and lit({167: _t(30, 2)}) == {"flashing"}
    rows = content_badges.from_ddd({182: _t(22, 2, "Implied")})
    assert rows == [("sexual_violence", "sexual assault", "implied", content_badges.PALE)]
    assert content_badges.from_ddd({182: _t(22, 2, "Explicit")})[0][3] == content_badges.ON


def _of(c, sid=S):
    return {b["key"]: b for b in content_badges.of_show(c, sid)}


def test_the_seasons_together_and_the_stronger_one_wins(conn):  # noqa: F811
    on = content_badges.ON
    content_badges.store(conn, S, 1, "anilist", [("ecchi", "teasing", None, on),
                                                 ("violence", "blood", None, on)])
    assert list(_of(conn)) == ["violence", "ecchi"]
    content_badges.store(conn, S, 2, "mal", [("nudity", "nude scenes", None, on),
                                             ("gore", "graphic gore", None, on)])
    got = _of(conn)
    assert list(got) == ["gore", "nudity"]
    assert {r["reason"] for r in got["gore"]["reasons"]} == {"blood", "graphic gore"}
    content_badges.store(conn, S, 1, "anilist", [("happy", "comedy", None, on)])  # replaced whole
    assert "happy" in _of(conn)
    content_badges.store(conn, S, 3, "anilist", [("sad", "tragedy", None, on)])
    assert not {"happy", "sad"} & set(_of(conn))  # a bit of both: no mask


def test_what_the_user_set_stays(conn):  # noqa: F811
    row = [("nudity", "nude scenes", None, content_badges.ON)]
    content_badges.store(conn, S, 1, "anilist", row)
    content_badges.set_by_hand(conn, S, "nudity", False)
    content_badges.set_by_hand(conn, S, "sad", True)
    content_badges.store(conn, S, 1, "anilist", row)
    assert list(_of(conn)) == ["sad"] and _of(conn)["sad"]["by_hand"]
    content_badges.set_by_hand(conn, S, "nudity", None)
    assert list(_of(conn)) == ["nudity", "sad"]
    with pytest.raises(ValueError):
        content_badges.set_by_hand(conn, S, "nope", True)


def test_votes_are_gone_after_thirty_days_and_the_rest_stays(conn):  # noqa: F811
    row = [("nudity", "nude scenes", None, content_badges.ON)]
    content_badges.store(conn, S, 0, "ddd", row)
    content_badges.store(conn, S, 1, "anilist", [("gore", "torture", None, content_badges.ON)])
    conn.execute("UPDATE content_badge SET fetched_at = ?", (util.utc_iso_offset(-31),))
    assert list(_of(conn)) == ["gore"]  # not shown even before they are deleted
    content_badges.drop_old(conn)
    assert [r["source"] for r in conn.execute("SELECT source FROM content_badge")] == ["anilist"]


def test_the_order_of_the_fill(conn):  # noqa: F811
    _show(conn, "s-plan01", imdb="tt1")
    _ep(conn, "s-plan01", -900)
    _show(conn, "s-soon01", imdb="tt2")
    _show(conn, "s-air001", "watching", imdb="tt3")
    _ep(conn, "s-air001", -3)
    _show(conn, "s-done01", "completed", imdb="tt4")
    _ep(conn, "s-done01", -3)
    _show(conn, "s-noid01")
    _show(conn, "s-film01", shape="movie", imdb="tt5", release_date=util.utc_iso_offset(90)[:10])

    def due():
        return [r["id"] for r in content_badges._ddd_due(conn)]

    assert due() == ["s-air001", "s-film01", "s-soon01", "s-plan01", "s-done01"]
    for s in due():
        content_badges.store(conn, s, 0, "ddd", [], 7)
    assert due() == []
    conn.execute("UPDATE content_badge_check SET checked_at = ?", (util.utc_iso_offset(-15),))
    assert due() == ["s-air001"]  # every other week
    conn.execute("UPDATE content_badge_check SET checked_at = ?", (util.utc_iso_offset(-29),))
    assert len(due()) == 4


def test_a_finished_title_is_asked_when_its_page_opens(conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "get_current", lambda: config.Config(
        doesthedogdie_api_key="a", doesthedogdie_refresh_api_key="b"))
    _show(conn, "s-done01", "completed", imdb="tt4")
    want = content_badges.wanted(conn, "s-done01")
    assert want["ddd"]["imdb"] == "tt4"
    keys = []

    class Client(ddd_client.DddClient):
        def __init__(self, key, **kw):
            keys.append(key)
            super().__init__(key, transport=httpx.MockTransport(_ddd), **kw)

    monkeypatch.setattr(ddd_client, "DddClient", Client)
    for found in content_badges.ask(want):
        content_badges.store(conn, "s-done01", *found)
    assert list(_of(conn, "s-done01")) == ["nudity"]
    assert content_badges.wanted(conn, "s-done01") is None
    assert content_badges.wanted(conn, "s-done01", hours=24) is None  # the button, same day
    conn.execute("UPDATE content_badge_check SET checked_at = ?", (util.utc_iso_offset(-2),))
    content_badges.ask(content_badges.wanted(conn, "s-done01", hours=24), button=True)
    assert keys == ["a", "b"]


def _ddd(request, left=4000, minute=20):
    head = {"x-ratelimit-remaining-month": str(left), "x-ratelimit-remaining-minute": str(minute)}
    if request.url.path.endswith("/items"):
        return httpx.Response(200, headers=head, json=[{"id": 9, "imdbId": "tt4"}])
    rows = [(279, 1, 0), (279, 30, 1), (279, 0, 2)]  # an episode, the series, a season
    return httpx.Response(200, headers=head, json={"topicItemStats": [
        {"topicId": t, "yesSum": y, "noSum": n, "severity": {
            "levels": ["Implied", "Partial"], "counts": [1, 2]}} for t, y, n in rows]})


def test_the_whole_series_is_read_and_the_reserve_kept():
    with ddd_client.DddClient("k", transport=httpx.MockTransport(_ddd)) as c:
        assert c.find("tt4", None, False) == 9 and c.find("tt5", None, False) is None
        assert c.topics(9) == {279: {"yes": 30, "no": 1, "level": "Partial"}}
    for low in ({"left": 500}, {"minute": 2}):
        t = httpx.MockTransport(lambda r, low=low: _ddd(r, **low))
        with ddd_client.DddClient("k", keep=500, transport=t) as c:
            c.find("tt4", None, False)
            with pytest.raises(ddd_client.DddError):
                c.topics(9)


def test_an_hour_of_the_anime_fill(conn, monkeypatch):  # noqa: F811
    from lcars import pieces

    monkeypatch.setattr(config, "get_current", lambda: config.Config(mal_client_id="m"))
    conn.execute("UPDATE season SET anilist_id = 11, mal_id = 22 WHERE id = 'z-parent'")
    monkeypatch.setattr(anilist_client, "fetch_content",
                        lambda ids: {11: {"genres": ["Comedy"], "tags": []}})
    monkeypatch.setattr(mal_client, "fetch_content", lambda i, c: {"rating": "r"})
    assert pieces.all_at_once(content_badges.fill_steps(conn))["filled"] == 2
    assert list(_of(conn)) == ["violence", "happy"]
    assert pieces.all_at_once(content_badges.fill_steps(conn)) == {"filled": 0, "remaining": 0}
    conn.execute("UPDATE content_badge_check SET checked_at = ?", (util.utc_iso_offset(-29),))
    conn.execute("UPDATE show SET status = 'completed'")
    assert pieces.all_at_once(content_badges.fill_steps(conn))["filled"] == 0  # once is enough


def test_what_airs_now_comes_first_among_anime(conn):  # noqa: F811
    from lcars import places

    for n, (sid, status, days) in enumerate((("s-aaa001", "watching", -400),
                                             ("s-bbb001", "completed", -400),
                                             ("s-zzz001", "planned", 3)), 50):
        _show(conn, sid, status, space="anime")
        _ep(conn, sid, days)
        conn.execute("INSERT INTO season (id, show_id, season_number, kind, source, status,"
                     " anilist_id, created_at, updated_at) VALUES (?, ?, 1, 'tvdb_season',"
                     " 'manual', ?, ?, '', '')", ("z-" + sid[2:], sid, status, n))
    want = ["s-zzz001", "s-aaa001", "s-bbb001"]
    assert [s for s, _ in content_badges._anime_due(conn, "anilist")] == want
    places._ids, before = {"anilist": {"50": 1, "51": 2, "52": 3}, "mal": {}}, places._ids
    try:
        assert [d[0] for d in places._anime_due(conn)] == want
    finally:
        places._ids = before


def test_anime_is_asked_too_and_the_votes_add_to_the_others(conn):  # noqa: F811
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES (?, 'imdb', 'tt9', '', '')", (S,))
    _show(conn, "s-tv0001", "watching", imdb="tt8")
    _ep(conn, S, 1)  # the anime airs now, and still comes after the other
    assert [r["id"] for r in content_badges._ddd_due(conn)] == ["s-tv0001", S]
    content_badges.store(conn, S, 1, "anilist", [
        ("sexual_violence", "sexual assault", None, content_badges.ON)])
    content_badges.store(conn, S, 0, "ddd", content_badges.from_ddd(
        {182: _t(22, 2, "Implied"), 167: _t(30, 2)}))
    got = _of(conn)
    assert list(got) == ["sexual_violence", "flashing"] and not got["sexual_violence"]["pale"]
    (reason,) = got["sexual_violence"]["reasons"]
    assert reason["level"] == "implied" and reason["sources"] == ["anilist", "ddd"]


def _age(c, days):
    c.execute("UPDATE content_badge SET first_at = ?", (util.utc_iso_offset(-days),))


def test_the_review_shows_what_is_two_weeks_old_and_what_it_kept_never_changes(conn):  # noqa: F811
    on, pale = content_badges.ON, content_badges.PALE
    votes = [("sexual_violence", "sexual assault", "implied", pale), ("gore", "torture", None, on),
             ("violence", "blood", None, on), ("nudity", "nude scenes", None, on)]
    content_badges.store(conn, S, 0, "ddd", votes)
    assert content_badges.review(conn) == {"titles": [], "younger": 3, "remind": False}
    _age(conn, 15)
    content_badges.store(conn, S, 0, "ddd", votes)  # asked again: as old as before
    got = content_badges.review(conn)
    (title,) = got["titles"]
    assert got["remind"] and title["id"] == S and title["type"] == "anime"
    assert [(b["key"], b["pale"], b["ddd"]) for b in title["badges"]] == [
        ("sexual_violence", True, True), ("gore", False, True), ("nudity", False, True)]
    assert content_badges.validate(conn, [
        {"id": S, "badges": ["sexual_violence", "gore", "sad"], "wrong": ["nudity"]}]) == 3
    assert content_badges.review(conn) == {"titles": [], "younger": 0, "remind": False}

    conn.execute("UPDATE content_badge SET fetched_at = ?", (util.utc_iso_offset(-31),))
    content_badges.drop_old(conn)  # their data goes, the user's word stays
    kept = _of(conn)
    assert list(kept) == ["sexual_violence", "gore"] and kept["sexual_violence"]["pale"]
    assert kept["gore"]["validated"] and kept["gore"]["reasons"] == []

    content_badges.store(conn, S, 1, "anilist", [  # its page is opened later
        ("sexual_violence", "sexual assault", None, on), ("nudity", "nude scenes", None, on),
        ("violence", "blood", None, on), ("sad", "tragedy", None, on)])
    again = _of(conn)
    assert list(again) == ["sexual_violence", "gore", "sad"] and again["sexual_violence"]["pale"]
    _age(conn, 15)
    got = content_badges.review(conn)
    assert [b["key"] for b in got["titles"][0]["badges"]] == ["sad"]
    assert not got["remind"]  # the last review was less than a week ago
    conn.execute("UPDATE content_badge_hand SET created_at = ?", (util.utc_iso_offset(-8),))
    assert content_badges.review(conn)["remind"]


def test_a_validated_mood_is_not_undone_by_the_other(conn):  # noqa: F811
    content_badges.set_by_hand(conn, S, "sad", True, reviewed=True)
    content_badges.store(conn, S, 1, "anilist", [("happy", "comedy", None, content_badges.ON)])
    assert list(_of(conn)) == ["sad"]


def test_finished_titles_come_last_once_and_leave_a_reserve(conn, monkeypatch):  # noqa: F811
    from lcars import pieces

    monkeypatch.setattr(config, "get_current", lambda: config.Config(doesthedogdie_api_key="a"))
    conn.execute("DELETE FROM season")
    _show(conn, "s-aaa001", "completed", imdb="tt1")
    _show(conn, "s-bbb001", "dropped", space="anime", imdb="tt2")
    _show(conn, "s-ccc001", "watching", space="anime", imdb="tt3")
    _show(conn, "s-ddd001", "skipped", imdb="tt5")
    assert [r["id"] for r in content_badges._ddd_due(conn)] == ["s-ccc001", "s-aaa001", "s-bbb001"]
    keeps = []

    class Client(ddd_client.DddClient):
        def find(self, *a):
            keeps.append(self.keep)
            return None

    monkeypatch.setattr(ddd_client, "DddClient", Client)
    assert pieces.all_at_once(content_badges.fill_steps(conn))["filled"] == 3
    assert keeps == [500, 1000, 1000]
    conn.execute("UPDATE content_badge_check SET checked_at = ?", (util.utc_iso_offset(-400),))
    assert [r["id"] for r in content_badges._ddd_due(conn)] == ["s-ccc001"]


def test_a_finished_anime_is_asked_again_after_six_months_when_nothing_waits(conn):  # noqa: F811
    conn.execute("UPDATE season SET anilist_id = 11")
    conn.execute("UPDATE show SET status = 'completed'")
    content_badges.store(conn, S, 11, "anilist", [])
    conn.execute("UPDATE content_badge_check SET checked_at = ?", (util.utc_iso_offset(-100),))
    assert content_badges._anime_due(conn, "anilist") == []
    conn.execute("UPDATE content_badge_check SET checked_at = ?", (util.utc_iso_offset(-190),))
    assert content_badges._anime_due(conn, "anilist") == [(S, 11)]
    _show(conn, "s-new001", "completed", space="anime")
    conn.execute("INSERT INTO season (id, show_id, season_number, kind, source, anilist_id,"
                 " created_at, updated_at) VALUES ('z-new001', 's-new001', 1, 'tvdb_season',"
                 " 'manual', 12, '', '')")
    assert content_badges._anime_due(conn, "anilist") == [("s-new001", 12)]


def test_a_title_removed_meanwhile_is_not_stored(conn):  # noqa: F811
    content_badges.store(conn, "s-gone01", 0, "ddd", [("sad", "sad ending", None, 2)])
    assert conn.execute("SELECT COUNT(*) FROM content_badge").fetchone()[0] == 0
