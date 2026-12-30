"""The ID editor's matches (user 2026-12-30): ui/src/js/ext-search.js, run with node, no network."""

import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parent.parent / "ui" / "src" / "js" / "ext-search.js"
ANIME = {"id": 1, "name": "From Me to You", "original_name": "君に届け", "genre_ids": [16],
         "origin_country": ["JP"], "first_air_date": "2009-10-07"}
DRAMA = {**ANIME, "id": 2, "genre_ids": [18], "first_air_date": "2023-03-30"}
SHOW = {"id": "s-1", "displayTitle": "Kimi ni Todoke", "titleRomaji": "Kimi ni Todoke",
        "titleEnglish": "From Me to You", "titleNative": "君に届け", "mediaShape": "EPISODIC",
        "trackingSpace": "ANIME", "externalIds": [], "seasons": [],
        "episodes": [{"season": 1, "airDateUtc": "2009-10-07T00:00:00Z"}]}


def _run(show, service, answers, gql=None):
    """`answers`: {part of an address: what it gives}; anything else is a 404."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    module = "data:text/javascript;base64," + base64.b64encode(UI.read_bytes()).decode()
    src = f"""import {{ finder, searchLink }} from {json.dumps(module)};
      const answers = {json.dumps(answers)}, said = {json.dumps(gql or {})}, asked = [];
      const fetcher = async (u) => {{ asked.push(u);
        const k = Object.keys(answers).find((x) => decodeURIComponent(u).includes(x));
        return {{ ok: !!k, status: k ? 200 : 404, json: async () => answers[k] }}; }};
      const gql = async (q) => said[Object.keys(said).find((x) => q.includes(x))];
      const url = (name) => (id) => name + '/' + id;
      const urls = Object.fromEntries(['tmdb', 'tvdb', 'imdb', 'anilist', 'mal'].map((s) =>
        [s, url(s)]));
      const show = {json.dumps(show)};
      const f = finder(show, {{ tmdbKey: 'k', gql, urls, fetcher }});
      console.log(JSON.stringify({{ found: await f.find({json.dumps(service)}),
        link: searchLink({json.dumps(service)}, show) }}));"""
    out = subprocess.run([node, "--input-type=module", "-e", src], check=True, text=True,
                         capture_output=True)
    return json.loads(out.stdout)


def test_two_shows_of_one_name_are_both_listed_told_apart_and_linked():
    r = _run(SHOW, "tmdb", {"/search/tv": {"results": [DRAMA, ANIME]}})["found"]
    assert [(m["id"], m["kind"], m["country"], m["year"], m["url"]) for m in r] == [
        ("1", "Animation", "Japan", 2009, "tmdb/1"), ("2", "Live action", "Japan", 2023, "tmdb/2")]
    assert not any(m["exact"] for m in r)  # nothing is filled in by itself
    live = {**SHOW, "trackingSpace": "TV", "episodes": []}
    assert _run(live, "tmdb", {"/search/tv": {"results": [ANIME, DRAMA]}})["found"][0]["id"] == "2"


def test_the_entry_with_this_shows_id_comes_first_and_the_others_stay_listed():
    show = {**SHOW, "externalIds": [{"service": "tvdb", "externalId": "77"}]}
    r = _run(show, "tmdb", {"/find/77": {"tv_results": [DRAMA]},
                            "/search/tv": {"results": [ANIME, DRAMA]}})["found"]
    assert [(m["id"], m["exact"]) for m in r] == [("2", True), ("1", False)]
    assert r[0]["note"] == "has this show's TVDB ID"


def test_an_id_found_through_tmdb_is_shown_under_tmdbs_title():
    """Not under ours: the show's TMDB link itself may be wrong."""
    show = {**SHOW, "externalIds": [{"service": "tmdb", "externalId": "9"}]}
    page = {"id": 9, "name": "Another Show", "genres": [{"id": 18}], "origin_country": ["US"],
            "first_air_date": "2001-01-01"}
    m = _run(show, "imdb", {"/tv/9/external_ids": {"imdb_id": "tt9"}, "/tv/9?": page})["found"][0]
    assert (m["id"], m["title"], m["kind"], m["year"], m["url"]) == (
        "tt9", "Another Show", "Live action", 2001, "imdb/tt9")


def test_anidb_is_asked_for_the_japanese_title_of_the_shows_own_anilist_entry():
    """Nabetama: LCARS has no Japanese title and AniDB reads it differently."""
    show = {**SHOW, "titleNative": None, "seasons": [{"seasonNumber": 1, "anilistId": 5}]}
    r = _run(show, "anidb", {}, {
        "searchAniList": {"searchAniList": [{"anilistId": 5, "titleNative": "鍋"}]},
        "suggestAniDbId": {"r": []},
        "searchAniDb": {"r": [{"anidbId": 8, "mainTitle": "Nabe", "matchedTitle": "鍋",
                               "url": "https://anidb.net/anime/8"}]}})
    assert [(m["id"], m["url"]) for m in r["found"]] == [("8", "https://anidb.net/anime/8")]


@pytest.mark.parametrize("service, site", [
    ("anilist", "anilist.co"), ("mal", "myanimelist.net"), ("tmdb", "themoviedb.org"),
    ("tvdb", "thetvdb.com"), ("imdb", "imdb.com"), ("anidb", "anidb.net"),
    ("syoboi", "cal.syoboi.jp"), ("tvmaze", "tvmaze.com")])
def test_every_service_has_a_link_to_its_own_search(service, site):
    link = _run(SHOW, service, {}, {"searchAniList": {"searchAniList": []},
                                    "suggestAniDbId": {"r": []},
                                    "searchArrCandidates": {"searchArrCandidates": []}})["link"]
    assert site in link
    assert ("%E5%90%9B" if service == "syoboi" else "Kimi") in link
