"""What the app keeps with its downloads (offline.py), and the length shown everywhere."""

import pytest
from tests.test_list_page import _episode, _season, _show, _watch, cfg, conn  # noqa: F401

from lcars import config, list_page, metadata, offline, pieces, show_facts, tmdb_client


@pytest.fixture(autouse=True)
def fresh(cfg):  # noqa: F811
    offline._asked.clear()


def _ids(conn):  # noqa: F811
    return [r[0] for r in conn.execute("SELECT id FROM episode ORDER BY season, episode")]


def test_the_length_falls_back_to_the_middle_episode(conn):  # noqa: F811
    _show(conn)
    _season(conn, "z-000001", 1, "watching")
    for n, minutes in enumerate([24, 23, 48, 0], 1):
        _episode(conn, 1, n)
        conn.execute("UPDATE episode SET runtime_minutes = ? WHERE episode = ?", (minutes, n))
    _show(conn, "s-b00001", duration_minutes=45)
    _show(conn, "s-c00001")
    assert show_facts.usual_minutes(conn) == {"s-aaaaaa": 24, "s-b00001": 45}
    assert [show_facts.usual_minutes(conn, s) for s in ("s-aaaaaa", "s-b00001", "s-c00001")] == [
        24, 45, None]
    assert {s["id"]: s["mins"] for s in list_page.build(conn)["shows"]}["s-aaaaaa"] == 24
    got = offline.details(conn, _ids(conn))
    assert [got[i]["mins"] for i in _ids(conn)] == [24, 23, 48, 24]


def test_an_episode_brings_its_show_and_its_season(conn):  # noqa: F811
    _show(conn, synopsis="<i>Hi</i> &amp; bye<br><br>\nnow", series_status="ended")
    _season(conn, "z-000001", 1, "watching", score=14)
    _episode(conn, 1, 1, "2024-04-01T00:00:00Z", state="watched")
    _episode(conn, 1, 2, "2024-04-08T00:00:00Z")
    one, two = _ids(conn)
    got = offline.details(conn, [one, two, "e-nothing"])
    assert set(got) == {one, two}
    assert got[two]["synopsis"] == "Hi & bye\n\nnow"
    assert (got[two]["year"], got[two]["film"]) == (2024, False)
    assert (got[two]["target"], got[two]["asShow"], got[two]["score"]) == ("z-000001", False, 14)
    assert got[one]["left"] == [two]


def test_a_season_that_may_go_on_is_never_finished(conn):  # noqa: F811
    _show(conn)
    _season(conn, "z-000001", 1, "watching", episode_total=12)
    _episode(conn, 1, 1)
    _episode(conn, 0, 1, kind="special")
    special, first = _ids(conn)
    got = offline.details(conn, [special, first])
    assert got[first]["left"] is None
    assert (got[special]["target"], got[special]["left"]) == (None, None)


def test_one_season_scored_as_a_show_keeps_its_score_there(conn):  # noqa: F811
    _show(conn, score=15)
    _season(conn, "z-000001", 1, "watching", episode_total=1)
    _episode(conn, 1, 1)
    got = offline.details(conn, _ids(conn))[_ids(conn)[0]]
    assert (got["asShow"], got["score"]) == (True, 15)


def test_a_film_is_known_by_its_show(conn):  # noqa: F811
    _show(conn, "s-f00001", "planned", shape="movie", duration_minutes=90,
          release_date="2006-11-23")
    got = offline.details(conn, ["s-f00001"])["s-f00001"]
    assert (got["film"], got["mins"], got["year"], got["target"], got["left"]) == (
        True, 90, 2006, "s-f00001", [])


def test_a_missing_synopsis_is_looked_up_once_and_a_film_as_a_film(conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config.get_current(), "tmdb_api_key", "k")
    _show(conn, "s-f00001", "planned", shape="movie")
    _show(conn)
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-f00001', 'tmdb', '4977', 'u', 'a')")
    calls = []
    film = {"overview": " A dream. "}
    monkeypatch.setattr(tmdb_client.TmdbClient, "details",
                        lambda self, i, *, movie: calls.append((i, movie)) or film)
    monkeypatch.setattr(metadata, "fetch_episode_synopses", lambda c, sid: calls.append(sid))
    both = ["s-f00001", "s-aaaaaa"]
    assert offline.details(conn, both)["s-aaaaaa"]["ask"] is True
    for _ in range(2):
        pieces.all_at_once(offline.synopsis_steps(conn, both))
    assert calls == [(4977, True), "s-aaaaaa"]
    got = offline.details(conn, both)
    assert (got["s-f00001"]["synopsis"], got["s-aaaaaa"]["ask"]) == ("A dream.", False)


def test_the_offline_page_is_one_file():
    """The app opens it from its own storage: nothing else may have to be loaded."""
    import re
    from pathlib import Path
    page = (Path(__file__).parent.parent / "ui/src/offline.html").read_text()
    assert re.search(r'<meta name="starfleet-offline-page" content="\d+" data-needs="\d+">', page)
    assert not re.findall(r'(?:\bsrc|\bhref)="|@import|url\((?!data:)', page)
    assert set(re.findall(r"https?://[^'\"\s]+", page)) == {"http://www.w3.org/2000/svg"}
