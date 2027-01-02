"""places: reading Anitabi and Wikidata, whose turn it is, and which places were seen."""

import httpx
import pytest
from tests.test_part_spans import _eps, _part, conn  # noqa: F401

from lcars import pieces, places, util

S = "s-psp001"
_client = httpx.Client


def test_anitabi_gives_latitude_first_and_odd_answers_are_left_out():
    good = {"id": "a", "name": "宇治橋", "geo": [34.89, 135.8], "ep": "4", "s": 62,
            "image": "https://image.anitabi.cn/points/1/a.jpg?plan=h160", "origin": "Anitabi@x",
            "originURL": "javascript:alert(1)", "originLink": "https://x.y"}
    got = places.read_anitabi([good, {**good, "geo": None}, {**good, "geo": [135.8, 234]},
                               {**good, "id": "b", "ep": "EP2", "image": "https://evil/x.jpg"},
                               {**good, "id": "c", "ep": "OP", "originLink": None}])
    assert [(p["ref"], p["number"], p["second"]) for p in got] == [
        ("a", 4, 62), ("b", 2, 62), ("c", None, 62)]
    assert (got[0]["lat"], got[0]["lon"]) == (34.89, 135.8)
    assert got[0]["image"] == "https://image.anitabi.cn/points/1/a.jpg" and not got[1]["image"]
    assert got[0]["origin_url"] == "https://x.y" and got[2]["origin_url"] is None


def _row(q, name, coord=None, area=None, **codes):
    out = {"imdb": "tt1", "place": f"http://www.wikidata.org/entity/{q}", "placeLabel": name,
           **codes}
    if coord:
        out["coord"] = coord
    if area:
        out["area"] = str(area * 1e6)
    return {k: {"value": v} for k, v in out.items()}


def test_wikidata_gives_longitude_first_and_a_region_is_not_pinned():
    got = places.read_wikidata([
        _row("Q90", "Paris", "Point(2.35 48.85)", 105),
        _row("Q90", "Paris", "Point(2.36 48.86)", 105),  # two coordinates: one place
        _row("Q99", "California", "Point(-119 37)", 423970, r="US-CA"),
        _row("Q3130", "Sydney", "Point(151.2 -33.8)", 12145),
        _row("Q1861", "Bangkok", "Point(100.5 13.7)", 1569, r="TH-10"),
        _row("Q8646", "Hong Kong", "Point(114.1 22.2)", 2755, c="HK"),
        _row("Q5", "Silvercup Studios"), _row("Q6", "Q6")])["tt1"]
    assert {p["name"]: p["broad"] for p in got} == {
        "Paris": 0, "California": 1, "Sydney": 0, "Bangkok": 0, "Hong Kong": 0,
        "Silvercup Studios": 0}
    assert (got[0]["lat"], got[0]["lon"]) == (48.85, 2.35) and got[-1]["lat"] is None


def _spots(*numbers):
    return [{"ref": str(i), "name": f"p{i}", "lat": 35.0, "lon": 135.0, "number": n}
            for i, n in enumerate(numbers)]


def _seen(c):
    return {p["name"]: (p["season"], p["episode"], p["seen"]) for p in places.of_show(c, S)}


def test_an_episode_is_counted_in_its_entry(conn):  # noqa: F811
    _eps(conn, 24)
    conn.execute("UPDATE season SET anilist_id = 1001 WHERE id = 'z-parent'")
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    _part(conn, "z-part02", 2, 12, [(13, 24)])
    conn.execute("UPDATE episode SET state = 'watched' WHERE episode <= 13")
    places.store(conn, S, "anitabi", 1001, _spots(1, None))
    places.store(conn, S, "anitabi", 1002, [
        {**p, "name": "q" + p["ref"]} for p in _spots(1, 2, None, 13)])
    assert _seen(conn) == {
        "p0": (1, 1, True), "p1": (None, None, True),  # the whole first part is watched
        "q0": (1, 13, True), "q1": (1, 14, False), "q2": (None, None, False),
        "q3": (None, None, False)}  # no thirteenth in it
    assert [p[1:] for p in places.seen(conn)["points"]] == [[35.0, 135.0, 0]] * 3
    assert places.seen(conn)["shows"] == [[S, "Show", "anime"]]
    first = places.seen(conn)["points"][0][0]
    assert places.one(conn, first)["id"] == first and places.one(conn, 9999) is None


def test_an_entry_with_a_mal_id_only(conn):  # noqa: F811
    _eps(conn, 3)
    conn.execute("UPDATE season SET mal_id = 77 WHERE id = 'z-parent'")
    conn.execute("UPDATE episode SET state = 'watched' WHERE episode = 2")
    places.store(conn, S, "anitabi", -77, _spots(1, 2))
    assert _seen(conn) == {"p0": (1, 1, False), "p1": (1, 2, True)}


def test_a_filming_place_is_seen_with_the_first_episode(conn):  # noqa: F811
    _eps(conn, 3)
    paris = {"ref": "Q90", "name": "Paris", "lat": 48.8, "lon": 2.3}
    spain = {"ref": "Q29", "name": "Spain", "lat": 40, "lon": -3, "broad": 1}
    places.store(conn, S, "wikidata", 0, [paris, spain, {"ref": "Q5", "name": "Studio"}])
    assert not any(p["seen"] for p in places.of_show(conn, S)) and not places.seen(conn)["points"]
    conn.execute("INSERT INTO watch_event (id, show_id, season, episode, watched_at, created_at)"
                 " VALUES ('w-1', ?, 1, 1, '2026-01-01T00:00:00Z', '')", (S,))
    assert all(p["seen"] for p in places.of_show(conn, S))
    assert len(places.seen(conn)["points"]) == 1  # a region or unknown spot has no pin
    assert places.count(conn, S) == 3


@pytest.fixture
def known(conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(places, "_ids", {"anilist": {"11": 500}, "mal": {"22": 600}})
    conn.execute("UPDATE season SET anilist_id = 11 WHERE id = 'z-parent'")
    return conn


def _answers(monkeypatch, handler):
    monkeypatch.setattr(places.httpx, "Client", lambda **kw: _client(
        transport=httpx.MockTransport(handler), **kw))


def test_an_hour_of_anitabi_and_a_refusal(known, monkeypatch):
    c, asked = known, []
    _eps(c, 2)
    _part(c, "z-part01", 1, 2, [(1, 2)])
    c.execute("UPDATE season SET anilist_id = NULL, mal_id = 22 WHERE id = 'z-part01'")

    def busy(request):
        asked.append(request.url.path)
        return httpx.Response(429)

    _answers(monkeypatch, busy)
    assert pieces.all_at_once(places.fill_steps(c)) == {"filled": 0, "remaining": 2}
    assert len(asked) == 1  # it stops at once
    point = {"id": "a", "name": "橋", "geo": [34.9, 135.8], "ep": 1}
    _answers(monkeypatch, lambda r: httpx.Response(200, json=[point]) if "500" in r.url.path
             else httpx.Response(404))
    assert pieces.all_at_once(places.fill_steps(c)) == {"filled": 2, "remaining": 0}
    assert places.count(c, S) == 1 and places._anime_due(c) == []
    c.execute("UPDATE place_check SET checked_at = ?", (util.utc_iso_offset(-29),))
    assert len(places._anime_due(c)) == 2
    c.execute("UPDATE show SET status = 'completed'")
    assert [d[1] for d in places._anime_due(c)] == [11]  # finished: monthly when it has some
    c.execute("UPDATE place_check SET checked_at = ?", (util.utc_iso_offset(-190),))
    assert len(places._anime_due(c)) == 2
    c.execute("UPDATE place_check SET checked_at = ? WHERE entry = 11",
              (util.utc_iso_offset(-200),))
    assert places._anime_due(c)[0][1] == 11  # the longest ago first


def test_wikidata_is_asked_for_what_is_new_then_all_every_four_weeks(conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(places, "_wikidata_asked", 0.0)
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES (?, 'imdb', 'tt1', '', '')", (S,))
    assert places.wikidata_due(conn) == ["tt1"]
    places.store_wikidata(conn, ["tt1"], {})
    assert places.wikidata_due(conn) == []
    conn.execute("UPDATE place_check SET checked_at = ?", (util.utc_iso_offset(-29),))
    assert places.wikidata_due(conn) == ["tt1"]
    monkeypatch.setattr(places, "_wikidata_asked", places.time.time())
    assert places.wikidata_due(conn) == []  # not again the same day


def test_the_refresh_button_asks_about_one_show_once_a_day(known, monkeypatch):
    c = known
    c.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
              " VALUES (?, 'imdb', 'tt1', '', '')", (S,))
    want = places.wanted(c, S)
    assert want == {"anitabi": [(11, 500)], "imdb": "tt1"}
    film = {"results": {"bindings": [_row("Q90", "Paris", "Point(2.35 48.85)")]}}
    _answers(monkeypatch, lambda r: httpx.Response(200, json=film) if r.method == "POST"
             else httpx.Response(200, json=[{"id": "a", "name": "x", "geo": [1, 2]}]))
    for source, entry, spots in places.ask(want):
        places.store(c, S, source, entry, spots)
    assert places.count(c, S) == 2
    assert places.wanted(c, S) == {"anitabi": [], "imdb": None}
    assert places.ask(places.wanted(c, S)) == []
    _answers(monkeypatch, lambda r: httpx.Response(503))
    with pytest.raises(ValueError):
        places.ask(want)
