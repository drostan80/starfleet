"""Browse by studio, TheTVDB's own search beside Sonarr's, and the list entry an episode opens."""

import asyncio

import httpx
import pytest
from test_browse import _make_anilist_page, _make_media, mem_db  # noqa: F401  (fixture)
from test_list_queue import NOW, conn  # noqa: F401  (fixture)

from lcars import anilist_client, browse, config, resolvers, shows, sonarr_client, tvdb_client

FOUND = {"tvdb_id": "424536", "name": "葬送のフリーレン", "year": "2023",
         "aliases": ["Sousou no Frieren"], "overview": "ja",
         "translations": {"eng": "Frieren: Beyond Journey's End"}, "overviews": {"eng": "en"}}


def _tvdb(answer):
    def handle(request):
        if request.url.path.endswith("/login"):
            return httpx.Response(200, json={"data": {"token": "t"}})
        assert request.url.path.endswith("/search")
        assert request.url.params["type"] == "series"
        return httpx.Response(200, json=answer)
    return tvdb_client.TvdbClient(
        "k", client=httpx.Client(transport=httpx.MockTransport(handle), base_url="http://tvdb"))


def test_tvdb_search_answers_like_sonarrs_lookup():
    found = _tvdb({"data": [FOUND, {"name": "no id"}]}).search_series("Sousou no Frieren")
    assert [(f["tvdbId"], f["title"], f["year"], f["overview"]) for f in found] == [
        (424536, "Frieren: Beyond Journey's End", 2023, "en")]
    # its other names count for the likeness check
    assert browse._best_matching_result("Sousou no Frieren", found) is found[0]
    assert browse._best_matching_result("Something else entirely", found) is None
    assert _tvdb({"data": None}).search_series("x") == []


@pytest.fixture
def services(monkeypatch):
    class Services:
        sonarr = [{"tvdbId": 1, "title": "A"}]
        tvdb = [{"tvdbId": 1, "title": "A"}, {"tvdbId": 2, "title": "B"}]
        asked: list = []

    box = Services()
    box.asked = []

    def client(name):
        class Client:
            def __init__(self, *a): pass
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def close(self): pass

            def search_series(self, title):
                box.asked.append((name, title))
                answer = getattr(box, name)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            lookup_series = search_series
        return Client

    monkeypatch.setattr(sonarr_client, "SonarrClient", client("sonarr"))
    monkeypatch.setattr(tvdb_client, "TvdbClient", client("tvdb"))
    config.set_current(config.Config(sonarr_url="http://s", sonarr_api_key="k", tvdb_api_key="k"))
    browse._sonarr_title_cache.clear()
    yield box
    browse._sonarr_title_cache.clear()
    config.set_current(config.Config())


def _search(c, title="Re:Zero"):
    found = asyncio.run(shows.search_arr_candidates_waiting(c, "episodic", title))
    return [f["tvdbId"] for f in found]


def test_what_only_tvdb_finds_comes_after_sonarrs(conn, services):  # noqa: F811
    config.set_current(config.Config(sonarr_url="http://s", sonarr_api_key="k", tvdb_api_key="k"))
    assert _search(conn) == [1, 2]
    services.sonarr = []
    assert _search(conn) == [1, 2]
    services.asked.clear()
    assert _search(conn, "tvdb:1") == []  # an id is Sonarr's to look up
    assert services.asked == [("sonarr", "tvdb:1")]


def test_tvdb_stands_in_for_sonarr_and_never_in_its_way(conn, services):  # noqa: F811
    config.set_current(config.Config(sonarr_url="http://s", sonarr_api_key="k", tvdb_api_key="k"))
    services.sonarr = sonarr_client.SonarrError("down")
    assert _search(conn) == [1, 2]
    services.tvdb = ValueError("not json")
    with pytest.raises(shows.ShowInputError, match="couldn't search Sonarr"):
        _search(conn)
    services.sonarr = [{"tvdbId": 7, "title": "A"}]
    assert _search(conn) == [7]


def test_a_page_asks_a_dead_sonarr_once(services):
    services.sonarr = sonarr_client.SonarrError("down")
    services.tvdb = [{"tvdbId": 5, "title": "Alpha"}, {"tvdbId": 6, "title": "Omega"}]
    items = [{"title_romaji": "Alpha"}, {"title_romaji": "Omega"}, {"title_romaji": "Zzyx"}]
    browse._enrich_tvdb_via_sonarr(items)
    assert [i.get("tvdb_id") for i in items] == [5, 6, None]
    assert [a for a in services.asked if a[0] == "sonarr"] == [("sonarr", "Alpha")]


def test_studios_and_their_pages(monkeypatch):
    monkeypatch.setattr(anilist_client, "_graphql_request", lambda q, v, **k: {"Page": {"studios": [
        {"id": 1, "name": "Bones Film", "isAnimationStudio": True},
        {"id": 2, "name": "Bones", "isAnimationStudio": True},
        {"id": 3, "name": "Bones Publishing", "isAnimationStudio": False}]}})
    assert [s["id"] for s in anilist_client.search_studios("bones")] == [2, 1]

    info = {"currentPage": 1, "hasNextPage": True}
    clip = {**_make_media(5, fmt="MUSIC"), "type": "ANIME"}
    monkeypatch.setattr(anilist_client, "_graphql_request", lambda q, v, **k: {
        "Studio": {"media": {"pageInfo": info, "nodes": [clip]}}})
    # nothing left on this page, and still a next one
    assert anilist_client.fetch_studio_page(2) == {"pageInfo": info, "media": []}
    monkeypatch.setattr(anilist_client, "_graphql_request", lambda q, v, **k: {"Studio": None})
    assert anilist_client.fetch_studio_page(99)["media"] == []


def test_a_studio_page_is_marked_kept_and_records_nothing(conn, monkeypatch):  # noqa: F811
    config.set_current(config.Config())
    asked = []

    def page(studio, number):
        asked.append((studio, number))
        old = _make_media(11)
        new = {**_make_media(500, "Q 2nd Season"),
               "relations": {"edges": [{"relationType": "PREQUEL",
                                        "node": {"id": 11, "type": "ANIME"}}]}}
        return _make_anilist_page([old, new], has_next=True)

    monkeypatch.setattr(anilist_client, "fetch_studio_page", page)
    monkeypatch.setattr(browse.fribb, "load_dataset", lambda: [])
    browse._studio_cache.clear()
    # on a season's page what follows a dropped show is recorded as skipped; not here
    conn.execute("UPDATE show SET status = 'dropped'")
    conn.execute("UPDATE season SET status = 'dropped'")
    conn.commit()
    before = list(conn.iterdump())
    got = asyncio.run(browse.studio_browse(conn, 7))
    asyncio.run(browse.studio_browse(conn, 7))
    assert asked == [(7, 1)]
    assert [i["lcars_show_id"] for i in got["items"]] == ["s-queue1", None]
    assert got["has_next_page"] and "stopped_media" not in got
    assert list(conn.iterdump()) == before
    browse._studio_cache.clear()


def test_an_episode_opens_its_own_entry(conn):  # noqa: F811
    def entry(episode):
        row = conn.execute("SELECT * FROM episode WHERE id = ?", (episode,)).fetchone()
        return resolvers.resolve_episode_list_entry(row, None)

    assert entry("e-queue1") is None  # no season
    conn.execute("UPDATE episode SET season_id = 'z-queue1'")
    assert entry("e-queue1") == {"anilist_id": 11, "mal_id": 22}
    for i, kind, a, m, frm, to in (("z-part22", "part", 33, None, 2, 3),
                                   ("z-specia", "special", 44, 55, 3, 3),
                                   ("z-noidss", "part", None, None, 1, 1)):
        conn.execute(
            "INSERT INTO season (id, show_id, season_number, parent_id, kind, source, status,"
            " anilist_id, mal_id, created_at, updated_at)"
            " VALUES (?, 's-queue1', NULL, 'z-queue1', ?, 'manual', 'watching', ?, ?, ?, ?)",
            (i, kind, a, m, NOW, NOW))
        conn.execute("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, ?, ?)",
                     (i, frm, to))
    assert entry("e-queue1") == {"anilist_id": 11, "mal_id": 22}  # a part without ids: the season's
    assert entry("e-queue2") == {"anilist_id": 33, "mal_id": None}  # the part's, not the season's
    assert entry("e-queue3") == {"anilist_id": 44, "mal_id": 55}  # the smallest that holds it
    conn.execute("UPDATE season SET anilist_id = NULL, mal_id = NULL")
    assert entry("e-queue2") is None


def test_a_search_result_says_its_cover_and_where_it_was_found():
    from lcars import shows

    tvdb = "https://artworks.thetvdb.com/a.jpg"
    assert shows.poster_of({"remotePoster": tvdb, "images": []}) == tvdb
    assert shows.poster_of({"images": [
        {"coverType": "banner", "remoteUrl": "https://x/b.jpg"},
        {"coverType": "poster", "remoteUrl": tvdb, "url": "/MediaCover/7/poster.jpg"}]}) == tvdb
    local = {"coverType": "poster", "url": "/MediaCover/7/p.jpg"}  # behind Radarr's key
    assert shows.poster_of({"images": [local]}) is None
    assert shows.poster_of({"remotePoster": "javascript:alert(1)"}) is None
    assert shows.poster_of({}) is None
