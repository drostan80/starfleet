"""End-to-end: real GraphQL requests (httpx.ASGITransport, no bound
port) against the real ASGI app, over a real migrated SQLite database.
BUILD_PLAN.md A.3's vertical slice — Show/Episode/WatchEvent + their
core mutations, plus the bearer-token/X-LCARS-Client plumbing.
"""

import itertools
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from lcars import (
    anilist_client,
    availability,
    config,
    db,
    export_import,
    freeze,
    fribb,
    mal_client,
    pending_review,
    radarr_client,
    shows,
    sonarr_client,
    tmdb_client,
    util,
)
from lcars.server import build_app

BEARER_TOKEN = "test-token-123"


@pytest.fixture
def migrated_db(tmp_path) -> Path:
    db_path = tmp_path / "lcars_test.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "LCARS_DATABASE_URL": f"sqlite:///{db_path}"},
        check=True,
        capture_output=True,
    )
    return db_path


def _seed_list_baselines():
    """2026-09-25 — the AniList/MAL reconcilers compare against a baseline
    (list_baseline.py); on a first run they only seed it. Tests about
    applying a list's changes start from the seeded steady state."""
    db.get_connection().execute(
        "INSERT OR IGNORE INTO list_baseline_seed (service, seeded_at)"
        " VALUES ('anilist', 'x'), ('mal', 'x')"
    )

@pytest.fixture
async def client(migrated_db, monkeypatch):
    db.connect(migrated_db)
    # A.8 — no Sonarr/Radarr credentials by default, so metadata.py's own
    # "not configured, same as not linked" guard skips those branches
    # without a test needing to know anything about them; AniList has no
    # such gate (public endpoint, §5.1's mandatory-for-anime link), so it's
    # stubbed directly here instead — every existing pre-A.8 test that adds
    # an anime show would otherwise make a real network call. Tests that
    # want to exercise the real A.8 fetch behavior re-monkeypatch these
    # themselves (see the "on-demand metadata fetch" test section below).
    config.set_current(config.Config())
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: None)
    # B.4 — same reasoning: metadata.py's _reconcile_air_dates calls this
    # once per season with a real anilist_id, so any test that overrides
    # fetch_media above to return real data (setting season 1's anilist_id
    # via _upsert_season) would otherwise make a real network call here
    # too. Tests exercising the real reconciliation behavior re-monkeypatch
    # this themselves (see the "AniList airingSchedule reconciliation"
    # test section below).
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    # A.20 — same reasoning as the AniList stub above: _fetch_sonarr now
    # reconciles any newly-discovered season against the Fribb dataset
    # immediately (season_mapping.reconcile_season), so every pre-A.20
    # Sonarr-fetch test that links a tvdb id would otherwise make a real
    # network call too. Tests exercising real Fribb matching already
    # override this via their own _patch_fribb_dataset() call below.
    monkeypatch.setattr(fribb, "load_dataset", lambda: [])
    app = build_app(BEARER_TOKEN)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    db.close()


SONARR_WEBHOOK_SECRET = "sonarr-secret-abc"
RADARR_WEBHOOK_SECRET = "radarr-secret-xyz"


@pytest.fixture
async def webhook_client(migrated_db, monkeypatch):
    """B.5.1 — same shape as `client` above, but built with both webhook
    secrets configured so `/webhooks/sonarr`/`/webhooks/radarr` are open
    for these tests specifically; the plain `client` fixture deliberately
    leaves them unconfigured (closed) so every other test in this file
    stays a clean negative case for "webhooks not set up"."""
    db.connect(migrated_db)
    config.set_current(config.Config())
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: None)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    monkeypatch.setattr(fribb, "load_dataset", lambda: [])
    app = build_app(BEARER_TOKEN, SONARR_WEBHOOK_SECRET, RADARR_WEBHOOK_SECRET)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    db.close()


def auth_headers(client_name: str | None = "data") -> dict:
    headers = {"Authorization": f"Bearer {BEARER_TOKEN}"}
    if client_name is not None:
        headers["X-LCARS-Client"] = client_name
    return headers


async def gql(client: httpx.AsyncClient, query: str, variables: dict | None = None, **kw) -> dict:
    resp = await client.post("/", json={"query": query, "variables": variables or {}}, **kw)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "errors" not in body, body["errors"]
    return body["data"]


_next_tvdb_id = itertools.count(7_000_001)


async def add_show(client, **overrides) -> dict:
    # RULEBOOK R3.2: every show has a TVDB id — an add without one becomes an
    # individual season (PLAN-CODE 8.4). Pass tvdbId=None to add without one.
    input_ = {
        "mediaShape": "EPISODIC",
        "trackingSpace": "ANIME",
        "titleRomaji": "Konosuba",
        "primaryTitle": "ROMAJI",
        "tvdbId": next(_next_tvdb_id),
        **overrides,
    }
    if input_["mediaShape"] == "MOVIE" and "tvdbId" not in overrides:
        input_["tvdbId"] = None  # a film never carries a TVDB series id (R3.2a)
    if input_["tvdbId"] is None:
        del input_["tvdbId"]
    data = await gql(
        client,
        """
        mutation($input: AddShowInput!) {
          addShow(input: $input) {
            id displayTitle status tracked score mediaShape trackingSpace
          }
        }
        """,
        {"input": input_},
        headers=auth_headers(),
    )
    return data["addShow"]


async def add_show_without_tvdb(client, **overrides) -> dict:
    """A show with no TVDB link — only a historical one can be like this
    (R3.3); a new add without a TVDB id becomes an individual season."""
    show = await add_show(client, **overrides)
    conn = db.get_connection()
    conn.execute(
        "DELETE FROM show_external_id WHERE show_id = ? AND service = 'tvdb'", (show["id"],)
    )
    conn.commit()
    return show


# --- auth --------------------------------------------------------------


async def test_missing_bearer_token_rejected(client):
    resp = await client.post("/", json={"query": "{ shows { edges { node { id } } } }"})
    assert resp.status_code == 401


async def test_wrong_bearer_token_rejected(client):
    resp = await client.post(
        "/",
        json={"query": "{ shows { edges { node { id } } } }"},
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert resp.status_code == 401


async def test_correct_bearer_token_accepted(client):
    resp = await client.post(
        "/", json={"query": "{ shows { edges { node { id } } } }"}, headers=auth_headers()
    )
    assert resp.status_code == 200


async def test_mutation_without_client_header_rejected(client):
    show = await add_show(client)
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { id } }",
            "variables": {"id": show["id"]},
        },
        headers=auth_headers(client_name=None),
    )
    # Ariadne returns 400 (not 200-with-errors) when the top-level mutation
    # field itself errors out to null data — confirmed against a real
    # request rather than assumed, see this test's own history.
    assert resp.status_code == 400
    body = resp.json()
    assert "errors" in body
    assert "X-LCARS-Client" in body["errors"][0]["message"]


# --- addShow / show lifecycle ------------------------------------------


async def test_add_show_then_fetch_by_id(client):
    show = await add_show(client)
    assert show["id"].startswith("s-")
    assert show["displayTitle"] == "Konosuba"
    assert show["status"] == "PLANNED"
    assert show["tracked"] is True
    assert show["mediaShape"] == "EPISODIC"
    assert show["trackingSpace"] == "ANIME"

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { id displayTitle } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["id"] == show["id"]


async def test_add_show_display_title_follows_primary_title(client):
    show = await add_show(
        client, titleRomaji="Konosuba", titleEnglish="KonoSuba", primaryTitle="ENGLISH"
    )
    assert show["displayTitle"] == "KonoSuba"


async def test_add_show_rejects_mismatched_primary_title(client):
    resp = await client.post(
        "/",
        json={
            "query": """
                mutation($input: AddShowInput!) { addShow(input: $input) { id } }
            """,
            "variables": {
                "input": {
                    "mediaShape": "EPISODIC",
                    "trackingSpace": "ANIME",
                    "primaryTitle": "ENGLISH",  # no titleEnglish provided
                }
            },
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body


async def test_add_show_with_external_ids_creates_crosswalk_rows(client):
    show = await add_show(client, anilistId=12345, tvdbId=67890)
    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { externalIds { edges { node { service externalId url } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    links = {e["node"]["service"]: e["node"] for e in data["show"]["externalIds"]["edges"]}
    assert links["anilist"]["externalId"] == "12345"
    assert links["anilist"]["url"] == "https://anilist.co/anime/12345"
    assert links["tvdb"]["externalId"] == "67890"


@pytest.mark.anyio
async def test_tvmaze_tombstone_filtered_from_external_ids(client):
    """A tvmaze external_id of '-1' (the drip-fetch's "not found"
    tombstone) is filtered out of the Show.externalIds resolver, while
    real tvmaze IDs and other services' IDs come through normally."""
    show = await add_show(client, anilistId=99999)
    conn = db.get_connection()
    now = "2026-09-12T00:00:00Z"
    # Insert a tvmaze tombstone and a real tvmaze row for a different show
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'tvmaze', '-1', '', ?)",
        (show["id"], now),
    )
    conn.commit()
    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { externalIds { edges { node { service externalId } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    services = {e["node"]["service"] for e in data["show"]["externalIds"]["edges"]}
    assert "anilist" in services, "real IDs must be present"
    assert "tvmaze" not in services, "tvmaze tombstone (-1) must be filtered"


# --- on-demand metadata fetch (§4 Phase A, A.8) ------------------------------
#
# The `client` fixture stubs anilist_client.fetch_media to a no-op and sets
# empty Sonarr/Radarr config by default, so every test above this section
# never touches these paths for real. These tests re-monkeypatch each client
# to exercise the real addShow-triggers-fetch / refreshShowMetadata behavior.

FAKE_ANILIST_MEDIA = {
    "title": {"romaji": "Golden Kamuy"},
    "coverImage": {"large": "https://anilist.co/img/cover.jpg"},
    "bannerImage": "https://anilist.co/img/banner.jpg",
    "description": "A gold rush story.",
    "genres": ["Action", "Adventure"],
    "episodes": 12,
    "duration": 24,
    "idMal": 99999,
    "studios": {"nodes": [{"id": 501, "name": "Geno Studio"}]},
    "characters": {
        "edges": [
            {
                "role": "MAIN",
                "node": {"id": 701, "name": {"full": "Saichi Sugimoto"}},
                "voiceActors": [{"id": 801, "name": {"full": "Kenta Miyake"}}],
            }
        ]
    },
}

SHOW_METADATA_QUERY = """
    query($id: ID!) {
      show(id: $id) {
        posterUrl bannerUrl synopsis genresRaw totalEpisodes durationMinutes
        seasons { edges { node {
          seasonNumber decimalSeasonNumber anilistId malId source manualOverride
        } } }
        cast { edges { node { roleType characterName person { name } } } }
        studioCredits { edges { node { roleType studio { name } } } }
      }
    }
"""


class _FakeSonarrClient:
    def __init__(
        self, series=None, episodes=None, error=None, lookup_results=None, add_series_result=None,
        history_page_result=None,
    ):
        # a real Sonarr series has the air time TVDB gives it; without one its dates are days
        # (R1.0e)
        self._series = None if series is None else {"airTime": "20:00", **series}
        self._episodes = episodes or []
        self._error = error
        self._lookup_results = lookup_results if lookup_results is not None else []
        self._add_series_result = add_series_result
        self._history_page_result = history_page_result or {"records": []}
        self.calls = []

    def history_page(self, page=1, page_size=20, event_type=None):
        self.calls.append(("history_page", page, page_size))
        self.history_event_type = event_type
        return self._history_page_result

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def series_by_tvdb_id(self, tvdb_id):
        self.calls.append(("series_by_tvdb_id", tvdb_id))
        return self._series

    def episodes(self, series_id, include_episode_file=False):
        return self._episodes

    def update_series(self, series):
        """B.21 — auto-unmonitor-on-drop's own write."""
        self.calls.append(("update_series", series))
        if self._error is not None:
            raise self._error
        return series

    def lookup_series(self, term):
        """B.21 — addShowWithArr's own search."""
        self.calls.append(("lookup_series", term))
        if self._error is not None:
            raise self._error
        return self._lookup_results

    def add_series(self, payload):
        """B.21 — addShowWithArr's own write."""
        self.calls.append(("add_series", payload))
        if self._error is not None:
            raise self._error
        return self._add_series_result


class _FakeTmdbClient:
    def __init__(
        self, tvdb_to_tmdb=None, movie_runtime=None, tv_runtime=None, error=None,
        movie_images=None, tv_images=None,
    ):
        self._tvdb_to_tmdb = tvdb_to_tmdb or {}
        self._movie_runtime = movie_runtime
        self._tv_runtime = tv_runtime
        self._error = error
        self._movie_images = movie_images or {"posters": [], "backdrops": []}
        self._tv_images = tv_images or {"posters": [], "backdrops": []}
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def find_by_tvdb_id(self, tvdb_id):
        self.calls.append(("find_by_tvdb_id", tvdb_id))
        if self._error is not None:
            raise self._error
        return self._tvdb_to_tmdb.get(tvdb_id)

    def movie_runtime(self, tmdb_id):
        self.calls.append(("movie_runtime", tmdb_id))
        if self._error is not None:
            raise self._error
        return self._movie_runtime

    def tv_episode_runtime(self, tmdb_id):
        self.calls.append(("tv_episode_runtime", tmdb_id))
        if self._error is not None:
            raise self._error
        return self._tv_runtime

    def movie_images(self, tmdb_id):
        self.calls.append(("movie_images", tmdb_id))
        if self._error is not None:
            raise self._error
        return self._movie_images

    def tv_images(self, tmdb_id):
        self.calls.append(("tv_images", tmdb_id))
        if self._error is not None:
            raise self._error
        return self._tv_images


class _FakeRadarrClient:
    def __init__(
        self, movie=None, error=None, lookup_results=None, add_movie_result=None
    ):
        self._movie = movie
        self._error = error
        self._lookup_results = lookup_results if lookup_results is not None else []
        self._add_movie_result = add_movie_result
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def movie_by_tmdb_id(self, tmdb_id):
        self.calls.append(("movie_by_tmdb_id", tmdb_id))
        return self._movie

    def update_movie(self, movie):
        """B.21 — auto-unmonitor-on-drop's own write."""
        self.calls.append(("update_movie", movie))
        if self._error is not None:
            raise self._error
        return movie

    def lookup_movie(self, term):
        """B.21 — addShowWithArr's own search."""
        self.calls.append(("lookup_movie", term))
        if self._error is not None:
            raise self._error
        return self._lookup_results

    def add_movie(self, payload):
        """B.21 — addShowWithArr's own write."""
        self.calls.append(("add_movie", payload))
        if self._error is not None:
            raise self._error
        return self._add_movie_result


async def test_add_show_anilist_fetch_populates_metadata_season_and_cast(client, monkeypatch):
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    show = await add_show(client, anilistId=12345)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    result = data["show"]
    assert result["posterUrl"] == "https://anilist.co/img/cover.jpg"
    assert result["bannerUrl"] == "https://anilist.co/img/banner.jpg"
    assert result["synopsis"] == "A gold rush story."
    assert result["genresRaw"] == ["Action", "Adventure"]
    assert result["totalEpisodes"] == 12
    assert result["durationMinutes"] == 24

    seasons = result["seasons"]["edges"]
    assert len(seasons) == 1
    season = seasons[0]["node"]
    assert season["seasonNumber"] == 1
    assert season["decimalSeasonNumber"] == 1.0  # R1.9a, filled alongside (phase 2)
    assert season["anilistId"] == 12345
    assert season["malId"] == 99999
    assert season["source"] == "MANUAL"
    assert season["manualOverride"] is True

    cast = result["cast"]["edges"]
    assert len(cast) == 1
    assert cast[0]["node"]["roleType"] == "VOICE_ACTOR"
    assert cast[0]["node"]["characterName"] == "Saichi Sugimoto"
    assert cast[0]["node"]["person"]["name"] == "Kenta Miyake"

    studios = result["studioCredits"]["edges"]
    assert len(studios) == 1
    assert studios[0]["node"]["roleType"] == "STUDIO"
    assert studios[0]["node"]["studio"]["name"] == "Geno Studio"


async def test_add_show_anilist_fetch_reuses_existing_studio_and_person(client, monkeypatch):
    """Upsert-by-AniList-id (metadata.py's own _link_studio/_link_person) —
    two shows sharing a studio/voice actor shouldn't duplicate either row."""
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    await add_show(client, anilistId=111, titleRomaji="Show One")
    await add_show(client, anilistId=222, titleRomaji="Show Two")

    data = await gql(
        client,
        "query { people { edges { node { id } } } studios { edges { node { id } } } }",
        headers=auth_headers(),
    )
    assert len(data["people"]["edges"]) == 1
    assert len(data["studios"]["edges"]) == 1


FAKE_ANILIST_MEDIA_WITH_RELATIONS = {
    **FAKE_ANILIST_MEDIA,
    "relations": {
        "edges": [
            {
                "relationType": "SIDE_STORY",
                "node": {
                    "id": 333,
                    "idMal": 433,
                    "format": "TV",
                    "title": {"romaji": "Golden Kamuy 2", "english": None, "native": None},
                },
            },
            {
                "relationType": "SIDE_STORY",
                "node": {
                    "id": 444,
                    "idMal": None,
                    "format": "MOVIE",
                    "title": {"romaji": "Golden Kamuy Movie", "english": None, "native": None},
                },
            },
            {
                "relationType": "SOURCE",
                "node": {
                    "id": 999,
                    "idMal": None,
                    "format": "MANGA",
                    "title": {"romaji": "Golden Kamuy (manga)", "english": None, "native": None},
                },
            },
        ]
    },
}


async def test_add_show_relation_to_an_unknown_show_creates_no_stub(client, monkeypatch):
    """Phase 5.2 (R3.5a): a relation to a show LCARS doesn't have creates no
    untracked stub any more; whether it's added is the add check's call
    (here: no TVDB id anywhere, so not added)."""
    monkeypatch.setattr(
        anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA_WITH_RELATIONS
    )
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    show = await add_show(client, anilistId=111)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { relatedShows { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["relatedShows"]["edges"] == []
    all_shows = await gql(
        client, "query { shows(first: 10) { edges { node { id } } } }", headers=auth_headers()
    )
    assert len(all_shows["shows"]["edges"]) == 1


async def test_add_show_anilist_fetch_relation_reuses_existing_show(client, monkeypatch):
    """When the related AniList id is already a real, tracked show in
    LCARS, the edge must point at that show — no duplicate stub."""
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    existing = await add_show(client, anilistId=333, titleRomaji="Golden Kamuy 2")

    monkeypatch.setattr(
        anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA_WITH_RELATIONS
    )
    show = await add_show(client, anilistId=111)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { relatedShows { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    related_ids = {e["node"]["id"] for e in data["show"]["relatedShows"]["edges"]}
    assert existing["id"] in related_ids

    all_shows = await gql(
        client,
        "query { shows(first: 10) { edges { node { id } } } }",
        headers=auth_headers(),
    )
    assert len(all_shows["shows"]["edges"]) == 2  # existing + the new show, no stub


FAKE_ANILIST_MEDIA_WITH_SEQUEL = {
    **FAKE_ANILIST_MEDIA,
    "relations": {
        "edges": [
            {
                "relationType": "SEQUEL",
                "node": {
                    "id": 777,
                    "idMal": 877,
                    "format": "TV",
                    "title": {"romaji": "Golden Kamuy 2", "english": None, "native": None},
                },
            },
        ]
    },
}


async def test_sequel_tvdb_doesnt_list_yet_goes_to_you_once(client, monkeypatch):
    """Phase 5 (R3.7a): a SEQUEL with no TVDB id yet is proposed as the next
    piece of this show, in one actionable review — not duplicated on a
    refresh, not reopened once you resolved it."""
    monkeypatch.setattr(
        anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA_WITH_SEQUEL
    )
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    show = await add_show(client, anilistId=111)

    async def open_reviews():
        rows = db.get_connection().execute(
            "SELECT id, proposed_value_chain FROM pending_review"
            " WHERE entity_id = 'anilist:777' AND field = 'add_check:needs_user'"
            " AND resolved_at IS NULL"
        ).fetchall()
        return [dict(r) for r in rows]

    first = await open_reviews()
    assert len(first) == 1
    assert "after AniList 111" in first[0]["proposed_value_chain"]

    refresh = "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }"
    await gql(client, refresh, {"id": show["id"]}, headers=auth_headers())
    assert await open_reviews() == first  # no duplicate entry

    await gql(
        client,
        'mutation($id: ID!) { resolvePendingReview(id: $id, resolutionNote: "no") { id } }',
        {"id": first[0]["id"]},
        headers=auth_headers("captains_log"),
    )
    await gql(client, refresh, {"id": show["id"]}, headers=auth_headers())
    assert await open_reviews() == []  # not reopened


async def test_sequel_relation_suppressed_when_already_mapped_to_season(client, monkeypatch):
    """B.4.2 — if the sequel's AniList id is already mapped to a season
    (on any show), no pending_review is opened."""
    monkeypatch.setattr(
        anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA_WITH_SEQUEL
    )
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)

    # First: create a show whose S1 has anilist_id=777 (the sequel target)
    await add_show(client, anilistId=777, titleRomaji="Golden Kamuy 2")

    # Now add the show with the sequel edge — 777 is already a season
    show = await add_show(client, anilistId=111)
    reviews = await _pending_reviews_for(client, show["id"])
    sequel_reviews = [r for r in reviews if r["field"].startswith("sequel_season:")]
    assert len(sequel_reviews) == 0


async def test_add_show_takes_a_show_off_the_skip_list_instead_of_duplicating(client):
    """The skip list (untracked, skipped — browse's filter) is the one kind
    of untracked row left (phase 5.2). Adding that show turns the same row
    into a tracked show, not a second row."""
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_romaji, primary_title,"
        " status, tracked, created_at, updated_at) VALUES ('s-skip01', 'episodic', 'anime',"
        " 'Golden Kamuy 2', 'romaji', 'skipped', 0, 'x', 'x')"
    )
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES ('s-skip01', 'anilist', '333', '', 'x')"
    )
    conn.commit()
    promoted = await add_show(
        client, anilistId=333, tvdbId=98765, titleRomaji="Golden Kamuy 2 (direct add)"
    )
    assert promoted["id"] == "s-skip01"
    assert promoted["tracked"] is True
    all_shows = await gql(
        client, "query { shows(first: 10) { edges { node { id } } } }", headers=auth_headers()
    )
    assert len(all_shows["shows"]["edges"]) == 1


async def test_add_show_rejects_a_duplicate_external_id_already_tracked(client):
    """The other half of the same fix: a match against an
    already-tracked show (not an untracked stub) is a genuine
    duplicate-add attempt, rejected outright rather than silently
    creating a second row for it."""
    await add_show(client, anilistId=555, titleRomaji="Already Tracked")
    resp = await client.post(
        "/",
        json={
            "query": """
                mutation($input: AddShowInput!) {
                  addShow(input: $input) { id }
                }
            """,
            "variables": {
                "input": {
                    "mediaShape": "EPISODIC",
                    "trackingSpace": "ANIME",
                    "titleRomaji": "Already Tracked Again",
                    "primaryTitle": "ROMAJI",
                    "anilistId": 555,
                }
            },
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "already" in body["errors"][0]["message"].lower()

    data = await gql(
        client, "query { shows(first: 10) { edges { node { id } } } }", headers=auth_headers()
    )
    assert len(data["shows"]["edges"]) == 1  # the rejected attempt created nothing


FAKE_ANILIST_MEDIA_WITH_MAL_COLLIDING_RELATIONS = {
    **FAKE_ANILIST_MEDIA,
    "relations": {
        "edges": [
            {
                "node": {
                    "id": 501,
                    "idMal": 601,  # same MAL id as the edge below — real AniList shape,
                    "format": "TV",  # e.g. Ao Haru Ride PAGE.13 / unwritten, both mal 24151
                    "title": {"romaji": "Split Part A", "english": None, "native": None},
                }
            },
            {
                "node": {
                    "id": 502,
                    "idMal": 601,
                    "format": "TV",
                    "title": {"romaji": "Split Part B", "english": None, "native": None},
                }
            },
        ]
    },
}


async def test_add_show_anilist_fetch_no_media_found_leaves_show_bare(client, monkeypatch):
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: None)
    show = await add_show(client, anilistId=12345)
    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["posterUrl"] is None
    # R1.23 (phase 5): the AniList id you added it with sits on its season.
    seasons = data["show"]["seasons"]["edges"]
    assert [(e["node"]["seasonNumber"], e["node"]["anilistId"]) for e in seasons] == [(1, 12345)]


async def test_add_show_sonarr_fetch_creates_episodes(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2026-01-01T00:00:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1), _ep(2)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            episodes { edges { node { season episode airDateUtc runtimeMinutes } } }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    episodes = data["show"]["episodes"]["edges"]
    assert len(episodes) == 2
    assert {e["node"]["episode"] for e in episodes} == {1, 2}
    assert episodes[0]["node"]["runtimeMinutes"] == 24


async def test_add_show_sonarr_fetch_captures_episode_title(client, monkeypatch):
    """2026-08-16 — the Data thin-client swap's own last gap: episode
    title, sourced straight from Sonarr's own episode.title, same
    source-fact-capture shape runtime/absolute_number already have."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    fake = _FakeSonarrClient(
        series={"id": 42},
        episodes=[
            {
                "seasonNumber": 1,
                "episodeNumber": 1,
                "airDateUtc": "2026-01-01T00:00:00Z",
                "title": "A Journey Begins",
            }
        ],
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { title } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["episodes"]["edges"][0]["node"]["title"] == "A Journey Begins"


async def test_sonarr_fetch_backfills_title_only_when_never_captured(
    client, migrated_db, monkeypatch
):
    # No Sonarr configured yet — addShow's own inline fetch no-ops, so the
    # manual row inserted below is untouched until the explicit refresh call.
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, title,"
        " state, created_at, updated_at)"
        " VALUES ('e-titl01', ?, 1, 1, 'regular', '2026-01-01T00:00:00Z', 'Manual Title',"
        " 'unwatched', 'x', 'x')",
        (show["id"],),
    )
    conn.commit()

    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    fake = _FakeSonarrClient(
        series={"id": 42},
        episodes=[
            {
                "seasonNumber": 1,
                "episodeNumber": 1,
                "airDateUtc": "2026-01-01T00:00:00Z",
                "title": "Sonarr's Own Title",
            }
        ],
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    row = conn.execute("SELECT title FROM episode WHERE id = 'e-titl01'").fetchone()
    assert row["title"] == "Manual Title"  # never overwritten once captured


async def test_add_show_sonarr_fetch_captures_availability_from_hasfile(client, monkeypatch):
    """Real bug, found 2026-08-13: a freshly-Sonarr-linked show whose
    real import history predates the link showed every episode
    "missing" even with real files on disk — INSERT INTO episode never
    touched available_via_sonarr/file_path_sonarr, and the regular
    checkpoint-based poller can never retroactively discover an import
    that happened before the link existed. Fixed by reading the exact
    same hasFile/episodeFile Sonarr already returns on this same
    response (include_episode_file=True, no second API call)."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))

    def _ep(number, has_file):
        ep = {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2026-01-01T00:00:00Z",
            "runtime": 24,
            "hasFile": has_file,
        }
        if has_file:
            ep["episodeFile"] = {"path": f"/data/media/show/S01E{number:02d}.mkv"}
        return ep

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1, True), _ep(2, False)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            episodes {
              edges { node { episode availableViaSonarr filePathSonarr availableCheckedAt } }
            }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    by_episode = {e["node"]["episode"]: e["node"] for e in data["show"]["episodes"]["edges"]}
    assert by_episode[1]["availableViaSonarr"] == "AVAILABLE"
    assert by_episode[1]["filePathSonarr"] == "/data/media/show/S01E01.mkv"
    assert by_episode[1]["availableCheckedAt"] is not None
    assert by_episode[2]["availableViaSonarr"] == "UNAVAILABLE"
    assert by_episode[2]["filePathSonarr"] is None
    assert by_episode[2]["availableCheckedAt"] is not None  # checked, genuinely not available


async def test_sonarr_fetch_backfills_availability_only_when_never_checked(client, monkeypatch):
    """The existing-row half of the same fix: only ever fills a row
    that's never been checked at all (available_checked_at IS NULL) —
    never fights with the regular checkpoint-based poller or a real
    webhook (B.5.1), both more authoritative for a row they've already
    reached."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))

    def _ep(has_file):
        ep = {
            "seasonNumber": 1,
            "episodeNumber": 1,
            "airDateUtc": "2026-01-01T00:00:00Z",
            "runtime": 24,
            "hasFile": has_file,
        }
        if has_file:
            ep["episodeFile"] = {"path": "/data/media/show/S01E01.mkv"}
        return ep

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(False)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)
    episode_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"][0]["node"]["id"]

    # Simulate the regular poller (or a real webhook) having already
    # reached this row with its own, more authoritative state.
    conn = db.get_connection()
    conn.execute(
        "UPDATE episode SET available_via_sonarr = 'available',"
        " file_path_sonarr = '/real/path.mkv', available_checked_at = '2026-08-15T00:00:00Z'"
        " WHERE id = ?",
        (episode_id,),
    )
    conn.commit()

    # A later Sonarr fetch disagrees (hasFile now false — e.g. a file
    # was deleted between the poller's own check and this refresh).
    fake._episodes = [_ep(False)]
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(
        client,
        "query($id: ID!) {"
        " show(id: $id) { episodes { edges { node { availableViaSonarr filePathSonarr } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep = data["show"]["episodes"]["edges"][0]["node"]
    # Untouched — already checked once, this fetch's job is filling a
    # never-checked gap, not re-arbitrating against a more authoritative
    # source.
    assert ep["availableViaSonarr"] == "AVAILABLE"
    assert ep["filePathSonarr"] == "/real/path.mkv"


async def test_add_show_sonarr_fetch_creates_season_rows_and_sets_episode_season_id(
    client, monkeypatch
):
    """A.20 (2026-08-09 consolidation audit) — the real gap: episodes
    arriving from Sonarr for a season number never seen before must get
    a `season` row (§5.5) and their own `episode.season_id` set, not just
    an episode row with no season entity behind it."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)  # tvdb_id 555, seasons 1+2

    def _ep(season, number):
        return {"seasonNumber": season, "episodeNumber": number, "airDateUtc": None, "runtime": 24}

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1, 1), _ep(2, 1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    # trackingSpace ANIME (add_show's own default) — Fribb only ever maps
    # anime (2026-08-12 fix), so a tv show would never match here.
    show = await add_show(client, tvdbId=555)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            seasons { edges { node { seasonNumber anilistId malId source } } }
            episodes { edges { node { season seasonEntity { seasonNumber anilistId } } } }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    seasons = {s["node"]["seasonNumber"]: s["node"] for s in data["show"]["seasons"]["edges"]}
    assert seasons[1]["anilistId"] == 111
    assert seasons[2]["anilistId"] == 222
    assert seasons[1]["source"] == "FRIBB"

    episodes = {e["node"]["season"]: e["node"] for e in data["show"]["episodes"]["edges"]}
    assert episodes[1]["seasonEntity"]["anilistId"] == 111
    assert episodes[2]["seasonEntity"]["anilistId"] == 222


async def test_add_show_sonarr_fetch_leaves_manual_override_season_untouched(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": None, "runtime": None}

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)
    await gql(
        client,
        """
        mutation($id: ID!) {
          setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 999, malId: 999) { id }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )

    fake._episodes = [_ep(1)]  # simulate a later refetch discovering season 1's episodes
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { seasons { edges { node { anilistId manualOverride } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    season = data["show"]["seasons"]["edges"][0]["node"]
    assert season["anilistId"] == 999  # untouched by the Fribb dataset's own 111
    assert season["manualOverride"] is True


async def test_add_show_sonarr_fetch_backfills_season_id_on_preexisting_episode(
    client, monkeypatch
):
    """Simulates data written before A.20 existed: an episode row with
    season_id already NULL, from a first fetch with no Fribb dataset
    reachable at all. A later refetch (dataset now reachable) must
    backfill season_id onto that same row, not just new ones."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": None, "runtime": None}

    def _raise():
        raise RuntimeError("no cache, no network")

    monkeypatch.setattr(fribb, "load_dataset", lambda: _raise())
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    # trackingSpace ANIME (add_show's own default) — see note above.
    show = await add_show(client, tvdbId=555)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { seasonEntity { id } } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # unmatched, not null — season row exists even without a Fribb candidate
    assert data["show"]["episodes"]["edges"][0]["node"]["seasonEntity"] is not None

    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)
    conn = db.get_connection()
    conn.execute("UPDATE episode SET season_id = NULL WHERE show_id = ?", (show["id"],))
    conn.execute("DELETE FROM season WHERE show_id = ?", (show["id"],))
    conn.commit()
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { episodes { edges { node { seasonEntity { anilistId } } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["episodes"]["edges"][0]["node"]["seasonEntity"]["anilistId"] == 111


async def test_add_show_sonarr_fetch_fribb_failure_still_creates_season_and_opens_review(
    client, monkeypatch
):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))

    def _raise():
        raise RuntimeError("dataset unreachable")

    monkeypatch.setattr(fribb, "load_dataset", _raise)

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": None, "runtime": None}

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    # trackingSpace ANIME (add_show's own default) — this test is about a
    # Fribb outage (transient failure -> review), which only applies to
    # anime shows at all after the 2026-08-12 fix.
    show = await add_show(client, tvdbId=555)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { seasons { edges { node { id source matched } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    season = data["show"]["seasons"]["edges"][0]["node"]
    assert season["source"] == "UNMATCHED"
    assert season["matched"] is False
    reviews = await _pending_reviews_for(client, season["id"])
    assert any(
        r["field"] == "anilist_id" and "dataset unreachable" in r["proposedValueChain"][-1]
        for r in reviews
    )


# --- addShowWithArr (B.21) --------------------------------------------------

ADD_SHOW_WITH_ARR = """
mutation($input: AddShowWithArrInput!) {
  addShowWithArr(input: $input) {
    show { id status tracked mediaShape trackingSpace }
    sonarrSeriesCreated radarrMovieCreated matchedTitle matchedTvdbId matchedTmdbId
  }
}
"""


def _sonarr_configured_config(**overrides):
    defaults = dict(
        sonarr_url="http://sonarr:8989",  # internal-only — LCARS's own outbound API address
        sonarr_public_url="http://sonarr.public.test",  # browser-facing — deep/add links use this
        sonarr_api_key="key",
        sonarr_anime_root_folder="/data/media/anime",
        sonarr_anime_quality_profile_id=9,
        sonarr_tv_root_folder="/data/media/Series",
        sonarr_tv_quality_profile_id=4,
    )
    defaults.update(overrides)
    return config.Config(**defaults)


def _radarr_configured_config(**overrides):
    defaults = dict(
        radarr_url="http://radarr:7878",  # internal-only — LCARS's own outbound API address
        radarr_public_url="http://radarr.public.test",  # browser-facing — deep/add links use this
        radarr_api_key="key",
        radarr_root_folder="/data/media/movies",
        radarr_quality_profile_id=7,
    )
    defaults.update(overrides)
    return config.Config(**defaults)


async def test_add_show_with_arr_creates_new_sonarr_series(client, monkeypatch):
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        series=None,  # not yet in Sonarr's library
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
        add_series_result={"id": 4, "tvdbId": 421855, "title": "Shangri-La Frontier"},
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "Shangri-La Frontier",
                "primaryTitle": "ROMAJI",
                    "tvdbId": 421855,
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["sonarrSeriesCreated"] is True
    assert result["matchedTvdbId"] == 421855
    assert result["matchedTitle"] == "Shangri-La Frontier"

    add_calls = [c for c in fake.calls if c[0] == "add_series"]
    assert len(add_calls) == 1
    payload = add_calls[0][1]
    assert payload["tvdbId"] == 421855
    assert payload["rootFolderPath"] == "/data/media/anime"
    assert payload["qualityProfileId"] == 9
    assert payload["monitored"] is True

    tvdb_link = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { externalIds(first: 5) { edges { node { service externalId } } } }
        }
        """,
        {"id": result["show"]["id"]},
        headers=auth_headers(),
    )
    services = {
        e["node"]["service"]: e["node"]["externalId"]
        for e in tvdb_link["show"]["externalIds"]["edges"]
    }
    assert services["tvdb"] == "421855"


async def test_add_show_with_arr_matches_existing_sonarr_series(client, monkeypatch):
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        series={"id": 4, "tvdbId": 421855, "title": "Shangri-La Frontier"},
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "Shangri-La Frontier",
                "primaryTitle": "ROMAJI",
                "tvdbId": 421855,
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["sonarrSeriesCreated"] is False
    assert result["matchedTvdbId"] == 421855
    assert [c for c in fake.calls if c[0] == "add_series"] == []


async def _external_id_url(client, show_id, service):
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { externalIds(first: 10)"
        " { edges { node { service url } } } } }",
        {"id": show_id},
        headers=auth_headers(),
    )
    edges = data["show"]["externalIds"]["edges"]
    services = {e["node"]["service"]: e["node"]["url"] for e in edges}
    return services.get(service)


async def test_add_show_with_arr_new_sonarr_series_writes_a_real_sonarr_deep_link(
    client, monkeypatch
):
    # 2026-08-18 — the actual gap the user flagged: LCARS is the one
    # place that knows sonarr_url + the real titleSlug Sonarr assigned;
    # a client asking for it should get a real answer, not have to
    # guess a URL itself (or lose the link entirely, the prior state).
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        series=None,
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
        add_series_result={
            "id": 4,
            "tvdbId": 421855,
            "title": "Shangri-La Frontier",
            "titleSlug": "shangri-la-frontier",
        },
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "Shangri-La Frontier",
                "primaryTitle": "ROMAJI",
                    "tvdbId": 421855,
            }
        },
        headers=auth_headers(),
    )
    show_id = data["addShowWithArr"]["show"]["id"]
    url = await _external_id_url(client, show_id, "sonarr")
    assert url == "http://sonarr.public.test/series/shangri-la-frontier"


async def test_add_show_with_arr_matched_existing_sonarr_series_writes_a_deep_link(
    client, monkeypatch
):
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        series={
            "id": 4,
            "tvdbId": 421855,
            "title": "Shangri-La Frontier",
            "titleSlug": "shangri-la-frontier",
        },
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "Shangri-La Frontier",
                "primaryTitle": "ROMAJI",
                "tvdbId": 421855,
            }
        },
        headers=auth_headers(),
    )
    show_id = data["addShowWithArr"]["show"]["id"]
    url = await _external_id_url(client, show_id, "sonarr")
    assert url == "http://sonarr.public.test/series/shangri-la-frontier"


async def test_add_show_with_arr_no_title_slug_writes_no_sonarr_link(client, monkeypatch):
    # Real, known limitation (this mutation's own docstring): a Sonarr
    # response with no titleSlug at all leaves nothing to link from —
    # not silently wrong, just genuinely nothing to write.
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        series=None,
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
        add_series_result={"id": 4, "tvdbId": 421855, "title": "Shangri-La Frontier"},
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "Shangri-La Frontier",
                "primaryTitle": "ROMAJI",
                "tvdbId": 421855,
            }
        },
        headers=auth_headers(),
    )
    show_id = data["addShowWithArr"]["show"]["id"]
    assert await _external_id_url(client, show_id, "sonarr") is None


# --- synthetic Sonarr/Radarr "add" link (2026-08-18) ---------------------


async def test_external_ids_offers_a_sonarr_add_link_when_not_yet_followed(client):
    # The user's own follow-up correction to the deep-link work above:
    # a show LCARS already knows a tvdb_id for, but isn't followed in
    # Sonarr yet, should offer Sonarr's own "Add New" page pre-filled
    # with that id — not silently offer nothing.
    config.set_current(_sonarr_configured_config())
    show = await add_show(client, tvdbId=421855)
    url = await _external_id_url(client, show["id"], "sonarr:add")
    assert url == "http://sonarr.public.test/add/new?term=tvdb:421855"
    # Still no real "sonarr" link — this show has never actually been added.
    assert await _external_id_url(client, show["id"], "sonarr") is None


async def test_external_ids_offers_a_radarr_add_link_when_not_yet_followed(client):
    config.set_current(_radarr_configured_config())
    show = await add_show(client, mediaShape="MOVIE", tmdbId=27205)
    url = await _external_id_url(client, show["id"], "radarr:add")
    assert url == "http://radarr.public.test/add/new?term=tmdb:27205"


async def test_external_ids_add_link_falls_back_to_a_title_search_without_a_known_tvdb_id(client):
    # Real gap hit live 2026-08-18 (Akame ga Kill!): most of this
    # library predates Sonarr/Radarr integration entirely, so most
    # shows have no tvdb_id captured at all — refusing every one of
    # those a link would be a regression for most of the library, not
    # an edge case. Falls back to Sonarr's/Radarr's own free-text
    # search (?term=<title>) instead of a guessed id.
    config.set_current(_sonarr_configured_config())
    show = await add_show_without_tvdb(client, titleRomaji="Akame ga Kill!")
    url = await _external_id_url(client, show["id"], "sonarr:add")
    assert url == "http://sonarr.public.test/add/new?term=Akame%20ga%20Kill%21"


async def test_external_ids_no_add_link_when_sonarr_not_configured(client):
    config.set_current(config.Config())  # no sonarr_url at all
    show = await add_show(client, tvdbId=421855)
    assert await _external_id_url(client, show["id"], "sonarr:add") is None


async def test_external_ids_no_add_link_when_only_the_internal_sonarr_url_is_configured(client):
    # Real bug caught live 2026-08-18: sonarr_url is LCARS's own
    # outbound-API address (a docker-network hostname on this
    # deployment), not reachable from a browser — an add link must not
    # be built from it just because *some* Sonarr config is present.
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client, tvdbId=421855)
    assert await _external_id_url(client, show["id"], "sonarr:add") is None


async def test_external_ids_no_add_link_once_really_followed_in_sonarr(client):
    # A real "sonarr" link (write_arr_external_id) already answers the
    # question — the synthetic "add" suggestion has nothing left to add,
    # and shouldn't clutter the picker alongside the real link.
    config.set_current(_sonarr_configured_config())
    show = await add_show(client, tvdbId=421855)
    from lcars import shows as shows_module

    shows_module.write_arr_external_id(db.get_connection(), show["id"], "episodic", "some-show")
    assert await _external_id_url(client, show["id"], "sonarr") is not None
    assert await _external_id_url(client, show["id"], "sonarr:add") is None


async def test_add_show_with_arr_movie_creates_new_radarr_movie(client, monkeypatch):
    config.set_current(_radarr_configured_config())
    fake = _FakeRadarrClient(
        movie=None,
        lookup_results=[{"tmdbId": 27205, "title": "Inception", "titleSlug": "x"}],
        add_movie_result={"id": 4, "tmdbId": 27205, "title": "Inception"},
    )
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "MOVIE",
                "trackingSpace": "TV",
                "titleRomaji": "Inception",
                "primaryTitle": "ROMAJI",
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["radarrMovieCreated"] is True
    assert result["matchedTmdbId"] == 27205

    add_calls = [c for c in fake.calls if c[0] == "add_movie"]
    assert len(add_calls) == 1
    payload = add_calls[0][1]
    assert payload["tmdbId"] == 27205
    assert payload["rootFolderPath"] == "/data/media/movies"
    assert payload["qualityProfileId"] == 7


async def test_add_show_with_arr_movie_matches_existing_radarr_movie(client, monkeypatch):
    config.set_current(_radarr_configured_config())
    fake = _FakeRadarrClient(
        movie={"id": 4, "tmdbId": 27205, "title": "Inception"},
        lookup_results=[{"tmdbId": 27205, "title": "Inception", "titleSlug": "x"}],
    )
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "MOVIE",
                "trackingSpace": "TV",
                "titleRomaji": "Inception",
                "primaryTitle": "ROMAJI",
                "tmdbId": 27205,
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["radarrMovieCreated"] is False
    assert [c for c in fake.calls if c[0] == "add_movie"] == []


async def test_add_show_with_arr_new_radarr_movie_writes_a_real_radarr_deep_link(
    client, monkeypatch
):
    config.set_current(_radarr_configured_config())
    fake = _FakeRadarrClient(
        movie=None,
        lookup_results=[{"tmdbId": 27205, "title": "Inception", "titleSlug": "x"}],
        add_movie_result={
            "id": 4,
            "tmdbId": 27205,
            "title": "Inception",
            "titleSlug": "inception",
        },
    )
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "MOVIE",
                "trackingSpace": "TV",
                "titleRomaji": "Inception",
                "primaryTitle": "ROMAJI",
            }
        },
        headers=auth_headers(),
    )
    show_id = data["addShowWithArr"]["show"]["id"]
    url = await _external_id_url(client, show_id, "radarr")
    assert url == "http://radarr.public.test/movie/inception"


# --- addShowWithArr unmonitored flag (PAUSED status) -----------------------


async def test_add_show_with_arr_unmonitored_sonarr_adds_as_unmonitored(client, monkeypatch):
    """unmonitored: true → Sonarr payload has monitored=false and no initial search."""
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        series=None,
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
        add_series_result={"id": 4, "tvdbId": 421855, "title": "Shangri-La Frontier"},
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "Shangri-La Frontier",
                "primaryTitle": "ROMAJI",
                    "tvdbId": 421855,
                "unmonitored": True,
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["sonarrSeriesCreated"] is True

    add_calls = [c for c in fake.calls if c[0] == "add_series"]
    assert len(add_calls) == 1
    payload = add_calls[0][1]
    assert payload["monitored"] is False
    assert payload["addOptions"]["searchForMissingEpisodes"] is False


async def test_add_show_with_arr_unmonitored_radarr_adds_as_unmonitored(client, monkeypatch):
    """unmonitored: true → Radarr payload has monitored=false and no initial search."""
    config.set_current(_radarr_configured_config())
    fake = _FakeRadarrClient(
        movie=None,
        lookup_results=[{"tmdbId": 27205, "title": "Inception", "titleSlug": "x"}],
        add_movie_result={"id": 4, "tmdbId": 27205, "title": "Inception"},
    )
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "MOVIE",
                "trackingSpace": "TV",
                "titleRomaji": "Inception",
                "primaryTitle": "ROMAJI",
                "unmonitored": True,
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["radarrMovieCreated"] is True

    add_calls = [c for c in fake.calls if c[0] == "add_movie"]
    assert len(add_calls) == 1
    payload = add_calls[0][1]
    assert payload["monitored"] is False
    assert payload["addOptions"]["searchForMovie"] is False


async def test_add_show_with_arr_unmonitored_existing_sonarr_series_is_moot(
    client, monkeypatch
):
    """When the series already exists in Sonarr, unmonitored is ignored — we just
    link, not create. The existing series's monitored state is untouched."""
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        series={"id": 4, "tvdbId": 421855, "title": "Shangri-La Frontier"},
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "Shangri-La Frontier",
                "primaryTitle": "ROMAJI",
                "tvdbId": 421855,
                "unmonitored": True,
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["sonarrSeriesCreated"] is False
    # No add_series call — we linked to the existing one, didn't create
    assert [c for c in fake.calls if c[0] == "add_series"] == []


async def test_add_show_with_arr_zero_lookup_results_rejects_nothing_created(client, monkeypatch):
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(lookup_results=[])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    resp = await client.post(
        "/",
        json={
            "query": ADD_SHOW_WITH_ARR,
            "variables": {
                "input": {
                    "mediaShape": "EPISODIC",
                    "trackingSpace": "ANIME",
                    "titleRomaji": "Does Not Exist",
                    "primaryTitle": "ROMAJI",
                    "tvdbId": 999999,
                }
            },
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "no Sonarr match" in body["errors"][0]["message"]
    row = db.get_connection().execute(
        "SELECT COUNT(*) AS n FROM show WHERE title_romaji = 'Does Not Exist'"
    ).fetchone()
    assert row["n"] == 0


async def test_add_show_with_arr_already_tracked_rejects_before_any_sonarr_call(
    client, monkeypatch
):
    await add_show(client, anilistId=555555)
    config.set_current(_sonarr_configured_config())
    called = []
    monkeypatch.setattr(
        sonarr_client, "SonarrClient", lambda *a, **kw: called.append(True) or _FakeSonarrClient()
    )

    resp = await client.post(
        "/",
        json={
            "query": ADD_SHOW_WITH_ARR,
            "variables": {
                "input": {
                    "mediaShape": "EPISODIC",
                    "trackingSpace": "ANIME",
                    "titleRomaji": "Konosuba",
                    "primaryTitle": "ROMAJI",
                    "anilistId": 555555,
                }
            },
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "already" in body["errors"][0]["message"]
    assert called == []  # rejected before any outbound Sonarr call


async def test_add_show_with_arr_not_configured_falls_through_to_plain_local_create(client):
    # default `client` fixture config has no sonarr_url at all
    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {
            "input": {
                "mediaShape": "EPISODIC",
                "trackingSpace": "ANIME",
                "titleRomaji": "No Sonarr Configured",
                "primaryTitle": "ROMAJI",
                "tvdbId": 421856,
            }
        },
        headers=auth_headers(),
    )
    result = data["addShowWithArr"]
    assert result["sonarrSeriesCreated"] is False
    assert result["matchedTitle"] is None
    assert result["show"]["id"] is not None


async def test_add_show_with_arr_missing_add_defaults_raises_before_writing(client, monkeypatch):
    """sonarr_url/api_key configured, but no root folder/quality profile
    default for this tracking space — must not silently guess, and must
    not have already written to Sonarr by the time it raises."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    fake = _FakeSonarrClient(
        series=None,
        lookup_results=[{"tvdbId": 421855, "title": "x", "titleSlug": "x"}],
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    resp = await client.post(
        "/",
        json={
            "query": ADD_SHOW_WITH_ARR,
            "variables": {
                "input": {
                    "mediaShape": "EPISODIC",
                    "trackingSpace": "ANIME",
                    "titleRomaji": "x",
                    "primaryTitle": "ROMAJI",
                    "tvdbId": 421855,
                }
            },
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "aren't fully configured" in body["errors"][0]["message"]
    assert [c for c in fake.calls if c[0] == "add_series"] == []


# --- searchArrCandidates (2026-08-18, Data's own `A` disambiguation picker) --

SEARCH_ARR_CANDIDATES = """
    query($mediaShape: MediaShape!, $title: String!) {
      searchArrCandidates(mediaShape: $mediaShape, title: $title) {
        title year tvdbId tmdbId overview
      }
    }
"""


async def test_search_arr_candidates_returns_every_sonarr_result_not_just_the_first(
    client, monkeypatch
):
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        lookup_results=[
            {"tvdbId": 1, "title": "Silo", "year": 2023, "overview": "A silo."},
            {"tvdbId": 2, "title": "Silo (2005)", "year": 2005, "overview": "A different silo."},
        ]
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        SEARCH_ARR_CANDIDATES,
        {"mediaShape": "EPISODIC", "title": "Silo"},
        headers=auth_headers(),
    )
    candidates = data["searchArrCandidates"]
    assert candidates == [
        {"title": "Silo", "year": 2023, "tvdbId": 1, "tmdbId": None, "overview": "A silo."},
        {
            "title": "Silo (2005)",
            "year": 2005,
            "tvdbId": 2,
            "tmdbId": None,
            "overview": "A different silo.",
        },
    ]
    assert fake.calls == [("lookup_series", "Silo")]  # the raw title, not a tvdb: term


async def test_search_arr_candidates_returns_every_radarr_result(client, monkeypatch):
    config.set_current(_radarr_configured_config())
    fake = _FakeRadarrClient(
        lookup_results=[{"tmdbId": 27205, "title": "Inception", "year": 2010}]
    )
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        SEARCH_ARR_CANDIDATES,
        {"mediaShape": "MOVIE", "title": "Inception"},
        headers=auth_headers(),
    )
    assert data["searchArrCandidates"] == [
        {"title": "Inception", "year": 2010, "tvdbId": None, "tmdbId": 27205, "overview": None}
    ]


async def test_search_arr_candidates_empty_result_is_not_an_error(client, monkeypatch):
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(lookup_results=[])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        SEARCH_ARR_CANDIDATES,
        {"mediaShape": "EPISODIC", "title": "Nothing Like This Exists"},
        headers=auth_headers(),
    )
    assert data["searchArrCandidates"] == []


async def test_search_arr_candidates_not_configured_returns_empty_not_an_error(client):
    config.set_current(config.Config())  # no sonarr_url at all
    data = await gql(
        client,
        SEARCH_ARR_CANDIDATES,
        {"mediaShape": "EPISODIC", "title": "Anything"},
        headers=auth_headers(),
    )
    assert data["searchArrCandidates"] == []


async def test_search_arr_candidates_a_real_sonarr_failure_raises(client, monkeypatch):
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(error=sonarr_client.SonarrError("unreachable"))
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    resp = await client.post(
        "/",
        json={
            "query": SEARCH_ARR_CANDIDATES,
            "variables": {"mediaShape": "EPISODIC", "title": "Silo"},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "couldn't search Sonarr" in body["errors"][0]["message"]


async def test_search_arr_candidates_does_not_write_or_track_anything(client, monkeypatch):
    # The whole point: this is a preview, addShowWithArr (called separately,
    # once the user picks one) is the only thing that ever tracks a show.
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "year": 2023}]
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    await gql(
        client,
        SEARCH_ARR_CANDIDATES,
        {"mediaShape": "EPISODIC", "title": "Shangri-La Frontier"},
        headers=auth_headers(),
    )
    assert [c for c in fake.calls if c[0] != "lookup_series"] == []
    stats = await gql(client, "{ stats { totalShows } }", headers=auth_headers())
    assert stats["stats"]["totalShows"] == 0


# --- source-fact capture: absolute_number + kind (§5.2, A.25) ---------------
#
# Both are *capture*, not behavior: nothing reads `kind` to decide anything,
# and nextUp orders by air date precisely so a source platform's filing
# convention can't drive watch order.


async def test_sonarr_fetch_keeps_tvdb_absolute_as_a_mapping(client, monkeypatch):
    """R1.2a/R1.2c (phase 3.2): LCARS numbers its own episodes (Memory
    Alpha); Sonarr's absolute number is only stored as `tvdb_absolute`."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    eps = [
        {
            "seasonNumber": 1,
            "episodeNumber": 1,
            "absoluteEpisodeNumber": 1,
            "airDateUtc": None,
            "runtime": None,
        },
        {
            "seasonNumber": 2,
            "episodeNumber": 1,
            "absoluteEpisodeNumber": 13,
            "airDateUtc": None,
            "runtime": None,
        },
    ]
    fake = _FakeSonarrClient(series={"id": 42, "seriesType": "anime"}, episodes=eps)
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { episodes { edges { node { season absoluteNumber } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    by_season = {e["node"]["season"]: e["node"] for e in data["show"]["episodes"]["edges"]}
    assert by_season[1]["absoluteNumber"] == 1
    assert by_season[2]["absoluteNumber"] == 2
    conn = db.get_connection()
    mapped = {r[0]: r[1] for r in conn.execute("SELECT season, tvdb_absolute FROM episode")}
    assert mapped == {1: 1, 2: 13}


async def test_sonarr_refetch_updates_the_tvdb_absolute_mapping(client, monkeypatch):
    """A refetch records Sonarr's absolute number as the mapping; LCARS's
    own number stays Memory Alpha's."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    bare = {"seasonNumber": 1, "episodeNumber": 1, "airDateUtc": None, "runtime": None}
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[bare])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    fake._episodes = [{**bare, "absoluteEpisodeNumber": 7}]
    await gql(
        client,
        "mutation($i:ID!){ refreshShowMetadata(showId:$i){ id } }",
        {"i": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { absoluteNumber } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["episodes"]["edges"][0]["node"]["absoluteNumber"] == 1
    conn = db.get_connection()
    assert conn.execute("SELECT tvdb_absolute FROM episode").fetchone()[0] == 7


async def test_sonarr_fetch_does_not_duplicate_a_renumbered_episode(client, monkeypatch):
    """NEXT_UP.md, 2026-08-25 (setEpisodeNumber) — the actual durability
    problem the sonarr_season/sonarr_episode columns exist to solve:
    Sonarr keeps reporting the episode under its own original number
    forever, so a refetch after a manual renumber must still recognize
    the row (via sonarr_season/sonarr_episode, unaffected by the
    renumber) rather than treat it as unseen and insert a duplicate."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    ep = {"seasonNumber": 1, "episodeNumber": 5, "airDateUtc": None, "runtime": None}
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[ep])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    # Simulate setEpisodeNumber's own write directly (mutation covered
    # end-to-end in its own test section) — renumber the display slot,
    # sonarr_season/sonarr_episode deliberately untouched.
    conn = db.get_connection()
    conn.execute(
        "UPDATE episode SET season = 1, episode = 6 WHERE show_id = ?", (show["id"],)
    )
    conn.commit()

    # Sonarr still reports the same episode under its own original number.
    await gql(
        client,
        "mutation($i:ID!){ refreshShowMetadata(showId:$i){ id } }",
        {"i": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { season episode } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    edges = data["show"]["episodes"]["edges"]
    assert len(edges) == 1  # no phantom duplicate inserted
    assert (edges[0]["node"]["season"], edges[0]["node"]["episode"]) == (1, 6)  # not reverted


async def test_set_episode_number_survives_a_sonarr_resync_end_to_end(client, monkeypatch):
    """Same durability problem as the raw-SQL test above, but exercised through the real
    setEpisodeNumber mutation end to end (episode fetched from Sonarr, renumbered via the
    mutation, re-synced) rather than a bare UPDATE standing in for it — proves the full write
    path (season_id resolution, watch_event repoint, defer_foreign_keys) composes correctly
    with the fetch path's own sonarr_season/sonarr_episode lookup, not just the columns in
    isolation."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    ep = {"seasonNumber": 1, "episodeNumber": 5, "airDateUtc": None, "runtime": None}
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[ep])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    episode_id = data["show"]["episodes"]["edges"][0]["node"]["id"]

    await gql(
        client,
        "mutation($id: ID!) { setEpisodeNumber(episodeId: $id, season: 1, episode: 6)"
        " { season episode } }",
        {"id": episode_id},
        headers=auth_headers(),
    )

    # Sonarr still reports the same episode under its own original number.
    await gql(
        client,
        "mutation($i:ID!){ refreshShowMetadata(showId:$i){ id } }",
        {"i": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { season episode } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    edges = data["show"]["episodes"]["edges"]
    assert len(edges) == 1  # no phantom duplicate inserted
    assert (edges[0]["node"]["season"], edges[0]["node"]["episode"]) == (1, 6)  # not reverted


async def test_sonarr_fetch_recognizes_a_pre_existing_episode_with_no_raw_numbering_captured(
    client, monkeypatch
):
    """A row that predates sonarr_season/sonarr_episode capture entirely
    (e.g. scripts/import_trakt_history.py's own synthesized episodes,
    which never set them) must still be recognized as "already known"
    by its first real Sonarr fetch — the legacy display-column fallback
    — and get backfilled, not duplicated. No tvdbId at add_show time
    (nothing to fetch yet, §5.1 — addShow's own inline fetch no-ops
    cleanly): the Trakt-style row is inserted, then the show is linked
    to Sonarr and fetched explicitly, so the fetch under test is
    genuinely the first one that ever touches this show."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    show = await add_show(client, trackingSpace="TV")
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)"
        " VALUES ('e-trak01', ?, 1, 5, 'regular', 'watched', 'x', 'x')",
        (show["id"],),
    )
    conn.commit()

    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "555", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    ep = {"seasonNumber": 1, "episodeNumber": 5, "airDateUtc": None, "runtime": None}
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[ep])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    await gql(
        client,
        "mutation($i:ID!){ refreshShowMetadata(showId:$i){ id } }",
        {"i": show["id"]},
        headers=auth_headers(),
    )

    edges = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id state } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"]
    assert len(edges) == 1  # no duplicate — the Trakt-imported row itself was recognized
    assert edges[0]["node"]["id"] == "e-trak01"
    assert edges[0]["node"]["state"] == "WATCHED"  # untouched by the fetch
    row = conn.execute(
        "SELECT sonarr_season, sonarr_episode FROM episode WHERE id = 'e-trak01'"
    ).fetchone()
    assert (row["sonarr_season"], row["sonarr_episode"]) == (1, 5)  # backfilled


async def test_sonarr_fetch_captures_season_zero_as_special_kind(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])

    def _ep(season, number):
        return {
            "seasonNumber": season,
            "episodeNumber": number,
            "airDateUtc": None,
            "runtime": None,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(0, 1), _ep(1, 1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { season kind } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    by_season = {e["node"]["season"]: e["node"]["kind"] for e in data["show"]["episodes"]["edges"]}
    assert by_season == {0: "SPECIAL", 1: "REGULAR"}


async def test_set_episode_kind_overrides_the_captured_value(client, migrated_db):
    """Sonarr can't tell special from ova/bonus_movie; `kind` was
    read-only across the whole API until this mutation existed."""
    show = await add_show(client)
    _insert_next_up_episode(migrated_db, "e-knd001", show["id"], season=0, episode=1)
    data = await gql(
        client,
        "mutation($i: ID!) { setEpisodeKind(episodeId: $i, kind: BONUS_MOVIE) { id kind } }",
        {"i": "e-knd001"},
        headers=auth_headers(),
    )
    assert data["setEpisodeKind"]["kind"] == "BONUS_MOVIE"


async def test_set_episode_kind_rejects_unknown_episode(client):
    resp = await client.post(
        "/",
        json={
            "query": 'mutation { setEpisodeKind(episodeId: "e-nope00", kind: OVA) { id } }',
        },
        headers=auth_headers(),
    )
    assert "no such episode" in resp.text


# --- episode-numbering-scheme automatic derivation (§5.5, A.22) -------------


async def test_sonarr_fetch_derives_absolute_scheme_from_series_type(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(monkeypatch, dataset=[])

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": None, "runtime": None}

    fake = _FakeSonarrClient(series={"id": 42, "seriesType": "anime"}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodeNumberingMapping { scheme source matched } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    mapping = data["show"]["episodeNumberingMapping"]
    assert mapping["scheme"] == "ABSOLUTE"
    assert mapping["source"] == "SONARR"
    assert mapping["matched"] is True


async def test_sonarr_fetch_derives_absolute_scheme_from_absolute_episode_number(
    client, monkeypatch
):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    ep = {
        "seasonNumber": 1,
        "episodeNumber": 1,
        "absoluteEpisodeNumber": 13,
        "airDateUtc": None,
        "runtime": None,
    }
    fake = _FakeSonarrClient(series={"id": 42, "seriesType": "standard"}, episodes=[ep])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodeNumberingMapping { scheme } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["episodeNumberingMapping"]["scheme"] == "ABSOLUTE"


async def test_sonarr_fetch_derives_season_episode_scheme_by_default(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(monkeypatch, dataset=[])

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": None, "runtime": None}

    fake = _FakeSonarrClient(series={"id": 42, "seriesType": "standard"}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodeNumberingMapping { scheme } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["episodeNumberingMapping"]["scheme"] == "SEASON_EPISODE"


async def test_sonarr_fetch_never_overwrites_manual_numbering_scheme(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(monkeypatch, dataset=[])

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": None, "runtime": None}

    fake = _FakeSonarrClient(series={"id": 42, "seriesType": "anime"}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)
    await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeNumberingScheme(showId: $id, scheme: SEASON_EPISODE) { id }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )

    fake._episodes = [_ep(2)]  # a later fetch would otherwise re-derive ABSOLUTE
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodeNumberingMapping { scheme source } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    mapping = data["show"]["episodeNumberingMapping"]
    assert mapping["scheme"] == "SEASON_EPISODE"
    assert mapping["source"] == "MANUAL"


async def test_anime_show_with_only_tvdb_id_still_gets_anilist_metadata(client, monkeypatch):
    """A.24 — the gap this closes: Data's bridge (A.17) never sends an
    anilistId, so every anime show it added landed permanently bare, even
    though Fribb resolves the right id one table away. LCARS now resolves
    the show-level link itself, before the fetch that needs it."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)  # tvdb 555 -> anilist 111
    fetched = []

    def _spy(anilist_id, *a, **kw):
        fetched.append(anilist_id)
        return FAKE_ANILIST_MEDIA

    monkeypatch.setattr(anilist_client, "fetch_media", _spy)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    show = await add_show(client, trackingSpace="ANIME", tvdbId=555)  # no anilistId

    assert fetched == [111], "AniList should have been fetched with the Fribb-resolved id"
    data = await gql(
        client,
        """
        query($id: ID!) { show(id: $id) {
            synopsis posterUrl
            externalIds { edges { node { service externalId } } }
        } }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["synopsis"] == "A gold rush story."
    assert data["show"]["posterUrl"] == "https://anilist.co/img/cover.jpg"
    edges = data["show"]["externalIds"]["edges"]
    links = {e["node"]["service"]: e["node"]["externalId"] for e in edges}
    assert links["anilist"] == "111"  # §5.1's mandate now actually satisfied


async def test_anime_show_never_overwrites_a_caller_supplied_anilist_id(client, monkeypatch):
    """A human-supplied id outranks a dataset lookup (§3 principle 6)."""
    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)  # would resolve tvdb 555 -> 111
    fetched = []
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda aid, *a, **kw: fetched.append(aid) or FAKE_ANILIST_MEDIA,
    )
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    show = await add_show(client, trackingSpace="ANIME", tvdbId=555, anilistId=777)
    # fetch_media is called once for metadata, and possibly again by
    # find_sequel_parent's AniList fallback (no local show yet).
    assert fetched[0] == 777
    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { externalIds { edges { node { service externalId } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    edges = data["show"]["externalIds"]["edges"]
    links = {e["node"]["service"]: e["node"]["externalId"] for e in edges}
    assert links["anilist"] == "777"


async def test_already_bare_anime_show_recovers_on_refresh(client, monkeypatch):
    """The case that actually motivated A.24 — not a fresh add, but a
    show *already sitting in the database* bare, as every anime show
    Data bridged in before this fix does. It must recover on the next
    `refreshShowMetadata`, with no re-add and no manual id entry."""
    _patch_fribb_dataset(monkeypatch, dataset=[])  # nothing resolvable yet
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: None)
    show = await add_show(client, trackingSpace="ANIME", tvdbId=555)

    bare = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { synopsis externalIds { edges { node { service } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert bare["show"]["synopsis"] is None
    services = {e["node"]["service"] for e in bare["show"]["externalIds"]["edges"]}
    assert services == {"tvdb"}, "precondition: the show really is bare"

    # Now the dataset knows it (a refreshed Fribb download, or simply the
    # first fetch that reaches the network) and AniList answers.
    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)  # tvdb 555 -> 111
    fetched = []
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda aid, *a, **kw: fetched.append(aid) or FAKE_ANILIST_MEDIA,
    )
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    await gql(
        client,
        "mutation($i:ID!){ refreshShowMetadata(showId:$i){ id } }",
        {"i": show["id"]},
        headers=auth_headers(),
    )

    assert fetched == [111]
    healed = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            synopsis posterUrl
            externalIds { edges { node { service externalId } } }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert healed["show"]["synopsis"] == "A gold rush story."
    assert healed["show"]["posterUrl"] == "https://anilist.co/img/cover.jpg"
    links = {
        e["node"]["service"]: e["node"]["externalId"]
        for e in healed["show"]["externalIds"]["edges"]
    }
    assert links["anilist"] == "111"


async def test_anime_show_with_no_resolvable_anilist_id_is_added_without_a_review(
    client, monkeypatch
):
    """Never gate (§3 principle 1): hard-rejecting would break Data's bridge on every anime add.
    Since 10-05 it is not reviewed either — AniList ids live on seasons (R1.23) and a TVDB show
    without an AniList entry is normal information, not a question."""
    _patch_fribb_dataset(monkeypatch, dataset=[])  # no match for anything
    show = await add_show(client, trackingSpace="ANIME", tvdbId=555)
    reviews = await _pending_reviews_for(client, show["id"])
    assert not any(r["field"] == "anilist_id" for r in reviews), reviews
    # ...and the show still exists and is usable, not rejected
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["id"] == show["id"]


async def test_sonarr_fetch_skips_season_zero_entirely(client, monkeypatch):
    """Season 0 is Sonarr/TVDB's specials bucket (§5.2), not a season with
    a cross-service identity — A.20 originally reconciled it like any
    other, creating one permanently unresolvable pending_review per show
    with specials. No season row, no review, season_id stays NULL."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)

    def _ep(season, number):
        return {
            "seasonNumber": season,
            "episodeNumber": number,
            "airDateUtc": None,
            "runtime": None,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(0, 1), _ep(1, 1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        """
        query($id: ID!) { show(id: $id) {
            seasons { edges { node { seasonNumber } } }
            episodes { edges { node { season seasonEntity { seasonNumber } } } }
        } }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    numbers = {e["node"]["seasonNumber"] for e in data["show"]["seasons"]["edges"]}
    assert numbers == {1}, "no TVDB season row should exist for season 0"
    levels = await gql(
        client,
        "query($id: ID!) { show(id: $id) { levels { edges { node { seasonNumber kind } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    kinds = sorted(e["node"]["kind"] for e in levels["show"]["levels"]["edges"])
    assert kinds == ["special", "tvdb_season"]  # R1.13b: the special has its own level
    by_season = {e["node"]["season"]: e["node"] for e in data["show"]["episodes"]["edges"]}
    assert by_season[0]["seasonEntity"] is None  # specials carry no season identity
    assert by_season[1]["seasonEntity"]["seasonNumber"] == 1

    all_reviews = await gql(
        client,
        "query { pendingReviews { edges { node { entityType field } } } }",
        headers=auth_headers(),
    )
    season_reviews = [
        e["node"]
        for e in all_reviews["pendingReviews"]["edges"]
        if e["node"]["entityType"] == "season"
    ]
    assert season_reviews == [], f"season 0 should generate no review noise: {season_reviews}"


# --- multi-show Sonarr routing (2026-08-15, Ascendance of a Bookworm) -------


def _abs_ep(season, number, absolute, air_date):
    return {
        "seasonNumber": season,
        "episodeNumber": number,
        "absoluteEpisodeNumber": absolute,
        "airDateUtc": air_date,
        "runtime": 24,
    }


async def test_add_show_sonarr_fetch_no_op_when_not_in_sonarr_library(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    fake = _FakeSonarrClient(series=None)
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["episodes"]["edges"] == []


async def test_add_show_radarr_fetch_populates_movie_metadata(client, monkeypatch):
    config.set_current(config.Config(radarr_url="http://radarr:7878", radarr_api_key="key"))
    movie = {
        "overview": "A boy and a girl reconnect.",
        "genres": ["Drama", "Romance"],
        "images": [
            {"coverType": "fanart", "remoteUrl": "https://radarr.example/fanart.jpg"},
            {"coverType": "poster", "remoteUrl": "https://radarr.example/poster.jpg"},
        ],
    }
    fake = _FakeRadarrClient(movie=movie)
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)
    show = await add_show(
        client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="A Silent Voice", tmdbId=555
    )
    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["posterUrl"] == "https://radarr.example/poster.jpg"
    assert data["show"]["synopsis"] == "A boy and a girl reconnect."
    assert data["show"]["genresRaw"] == ["Drama", "Romance"]


async def test_add_show_metadata_fetch_skips_silently_when_not_configured(client):
    """Default fixture: no Sonarr/Radarr config at all — confirms this is
    treated the same as "not linked", not a failure worth a pending_review."""
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)
    reviews = await _pending_reviews_for(client, show["id"])
    assert reviews == []


async def test_add_show_fetch_failure_logs_pending_review_and_refresh_retries(client, monkeypatch):
    down = lambda *a, **kw: (_ for _ in ()).throw(  # noqa: E731
        anilist_client.AniListError("AniList returned a malformed response")
    )
    monkeypatch.setattr(anilist_client, "fetch_media", down)
    # AniList is failing for every call (the season you added it with now
    # exists from the start, so the airing-schedule call runs too).
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", down)
    show = await add_show(client, anilistId=12345)

    bare = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert bare["show"]["posterUrl"] is None

    reviews = await _pending_reviews_for(client, show["id"])
    assert len(reviews) == 1
    assert reviews[0]["entityType"] == "show"
    assert reviews[0]["field"] == "metadata_fetch"
    assert reviews[0]["source"] == "anilist"
    assert set(reviews[0]["proposedValueChain"]) == {"AniList returned a malformed response"}

    # §6.7, B.6 — the same failure that opened the pending_review above
    # also recorded a service_health entry, through metadata._guarded's
    # own choke point.
    health_data = await gql(client, SERVICE_HEALTH_QUERY, headers=auth_headers())
    anilist_health = next(e for e in health_data["serviceHealth"] if e["service"] == "ANILIST")
    assert anilist_health["status"] == "UNREACHABLE"
    assert anilist_health["lastErrorMessage"] == "AniList returned a malformed response"

    # whatever was unreachable is back — retry via refreshShowMetadata,
    # the manual-fix-by-user path (confirmed 2026-08-08)
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    refreshed = await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { posterUrl } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert refreshed["refreshShowMetadata"]["posterUrl"] == "https://anilist.co/img/cover.jpg"

    # §6.7, B.6 — and the recovery flips it back to OK, clearing the error.
    health_data = await gql(client, SERVICE_HEALTH_QUERY, headers=auth_headers())
    anilist_health = next(e for e in health_data["serviceHealth"] if e["service"] == "ANILIST")
    assert anilist_health["status"] == "OK"
    assert anilist_health["lastErrorMessage"] is None


async def test_failed_metadata_step_leaves_no_partial_writes(client, monkeypatch):
    """2026-09-26 — a step that fails part-way is undone: _fetch_anilist
    wrote the poster, then failed on synonyms; the poster must not stay
    behind to be committed by whatever commits next."""
    from lcars import metadata

    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)

    def _boom(*a, **kw):
        raise RuntimeError("synonyms broke")

    monkeypatch.setattr(metadata, "_sync_synonyms", _boom)
    show = await add_show(client, anilistId=12345)

    bare = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert bare["show"]["posterUrl"] is None
    reviews = await _pending_reviews_for(client, show["id"])
    assert [r["proposedValueChain"] for r in reviews] == [["synonyms broke"]]
    # AniList itself answered: the health record says so despite the undo.
    health_data = await gql(client, SERVICE_HEALTH_QUERY, headers=auth_headers())
    anilist_health = next(e for e in health_data["serviceHealth"] if e["service"] == "ANILIST")
    assert anilist_health["status"] == "OK"


# --- AniList→MAL source failover (2026-09-05) --------------------------------

FAKE_MAL_DETAILS = {
    "title": "Konosuba",
    "main_picture": {"large": "https://cdn.myanimelist.net/poster.jpg"},
    "synopsis": "An adventurer's tale from MAL.",
    "num_episodes": 10,
    "average_episode_duration": 1440,  # 24 minutes, in seconds
    "genres": [{"id": 1, "name": "Action"}],
    "status": "finished_airing",
}


async def test_mal_fallback_fills_null_columns_on_anilist_outage(client, monkeypatch):
    """When AniList is unreachable, MAL fills poster/synopsis/episodes/duration
    into columns that are still NULL.  A pending_review still opens for the
    AniList failure so the user knows to retry for full metadata."""
    config.set_current(config.Config(mal_client_id="cid"))
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("403 Forbidden")),
    )
    monkeypatch.setattr(
        mal_client,
        "fetch_anime_details",
        lambda *a, **kw: FAKE_MAL_DETAILS,
    )
    show = await add_show(client, anilistId=12345, malId=99999)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["posterUrl"] == "https://cdn.myanimelist.net/poster.jpg"
    assert data["show"]["synopsis"] == "An adventurer's tale from MAL."
    assert data["show"]["totalEpisodes"] is None  # deliberately excluded — see docstring
    assert data["show"]["durationMinutes"] == 24  # 1440s / 60

    # AniList pending_review still opens — the fallback is gap-fill, not a substitute
    reviews = await _pending_reviews_for(client, show["id"])
    assert len(reviews) == 1
    assert reviews[0]["source"] == "anilist"
    assert reviews[0]["field"] == "metadata_fetch"


async def test_mal_fallback_does_not_overwrite_existing_values(client, monkeypatch):
    """Non-NULL columns survive the fallback — MAL never overwrites AniList data."""
    # First, add the show with AniList working so columns get filled
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    show = await add_show(client, anilistId=12345, malId=99999)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["posterUrl"] == "https://anilist.co/img/cover.jpg"

    # Now AniList goes down — MAL fallback fires on refresh, but existing values stick
    config.set_current(config.Config(mal_client_id="cid"))
    different_mal = {
        **FAKE_MAL_DETAILS,
        "main_picture": {"large": "https://cdn.myanimelist.net/DIFFERENT.jpg"},
    }
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("403 Forbidden")),
    )
    monkeypatch.setattr(
        mal_client,
        "fetch_anime_details",
        lambda *a, **kw: different_mal,
    )
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { posterUrl } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    # AniList-sourced values survive — MAL can't overwrite them
    assert data["show"]["posterUrl"] == "https://anilist.co/img/cover.jpg"


async def test_mal_fallback_skips_zero_episodes_and_empty_synopsis(client, monkeypatch):
    """MAL returns 0 for unknown episode count and sometimes empty synopsis —
    both should be treated as NULL, not written."""
    config.set_current(config.Config(mal_client_id="cid"))
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("403 Forbidden")),
    )
    sparse_mal = {
        "title": "Mini Anime",
        "main_picture": {"large": "https://cdn.myanimelist.net/poster.jpg"},
        "synopsis": "",
        "num_episodes": 0,
        "average_episode_duration": 0,
        "genres": [],
        "status": "finished_airing",
    }
    monkeypatch.setattr(
        mal_client,
        "fetch_anime_details",
        lambda *a, **kw: sparse_mal,
    )
    show = await add_show(client, anilistId=12345, malId=99999)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    # poster fills, but synopsis/episodes/duration stay NULL
    assert data["show"]["posterUrl"] == "https://cdn.myanimelist.net/poster.jpg"
    assert data["show"]["synopsis"] is None
    assert data["show"]["totalEpisodes"] is None
    assert data["show"]["durationMinutes"] is None


async def test_mal_fallback_skips_shared_mal_id(client, monkeypatch):
    """When >1 LCARS show shares the same MAL id (AniList split entries),
    the fallback skips rather than writing potentially-wrong data."""
    config.set_current(config.Config(mal_client_id="cid"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    # Create two shows with different MAL ids initially
    show1 = await add_show(client, anilistId=11111, malId=88888, titleRomaji="Part 1")
    show2 = await add_show(client, anilistId=22222, malId=77777, titleRomaji="Part 2")

    # Simulate AniList's split-entry pattern: both shows actually share
    # the same idMal upstream.  Insert a second external_id row pointing
    # show2 at show1's MAL id (88888), mimicking what a backfill or
    # relation-stub promotion would produce.
    conn = db.get_connection()
    conn.execute("UPDATE season SET mal_id = 88888 WHERE show_id = ?", (show2["id"],))
    conn.commit()

    # Now AniList goes down
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("403 Forbidden")),
    )
    fetch_called = []
    monkeypatch.setattr(
        mal_client,
        "fetch_anime_details",
        lambda *a, **kw: fetch_called.append(1) or FAKE_MAL_DETAILS,
    )

    # Refresh show1 which has mal_id 88888 (shared) — should skip
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { posterUrl } }",
        {"id": show1["id"]},
        headers=auth_headers(),
    )
    assert fetch_called == [], "MAL should not be called when mal_id is shared"


async def test_mal_fallback_double_outage_still_opens_pending_review(client, monkeypatch):
    """When both AniList and MAL are down, the AniList pending_review still
    opens — the MAL failure is logged but doesn't suppress the AniList error."""
    config.set_current(config.Config(mal_client_id="cid"))
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("403 Forbidden")),
    )
    monkeypatch.setattr(
        mal_client,
        "fetch_anime_details",
        lambda *a, **kw: (_ for _ in ()).throw(mal_client.MALError("Connection refused")),
    )
    show = await add_show(client, anilistId=12345, malId=99999)

    reviews = await _pending_reviews_for(client, show["id"])
    assert len(reviews) == 1
    assert reviews[0]["source"] == "anilist"


# --- MAL browse fallback (2026-09-05 — AniList→MAL seasonal + search) -------
#
# When AniList's seasonal or search API is unreachable, LCARS falls back to
# MAL's public API. These tests verify the fallback path, field mapping,
# cross-reference by MAL ID, and the search fallback.

BROWSE_SEASONAL_QUERY = """
  query($season: AnimeSeason!, $year: Int!, $page: Int) {
    browseSeasonalAnime(season: $season, year: $year, page: $page) {
      items {
        anilistId malId
        titleRomaji titleEnglish titleNative
        coverImageUrl description
        genres format episodes duration status
        studioNames startDate
        lcarsShowId lcarsStatus
      }
      currentPage lastPage total hasNextPage source
    }
  }
"""

FAKE_MAL_SEASONAL_RESPONSE = {
    "data": [
        {
            "node": {
                "id": 55555,
                "title": "Konosuba S3",
                "main_picture": {"large": "https://cdn.myanimelist.net/seasonal.jpg"},
                "synopsis": "Another season of adventures.",
                "num_episodes": 12,
                "average_episode_duration": 1440,
                "genres": [{"id": 1, "name": "Comedy"}, {"id": 2, "name": "Fantasy"}],
                "media_type": "tv",
                "status": "currently_airing",
                "start_date": "2026-07-01",
                "studios": [{"id": 1, "name": "Drive"}],
                "alternative_titles": {"en": "Konosuba S3 English", "ja": "このすば3"},
            }
        }
    ],
    "paging": {"next": "https://api.myanimelist.net/v2/anime/season/2026/summer?offset=50"},
}


async def test_browse_mal_fallback_returns_items(client, monkeypatch):
    """When AniList is down, MAL seasonal fetch returns items with
    source='MAL' and null anilistId."""
    from lcars import browse

    config.set_current(config.Config(mal_client_id="cid"))
    monkeypatch.setattr(
        anilist_client,
        "fetch_seasonal_page",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("503")),
    )
    monkeypatch.setattr(
        "lcars.mal_client.fetch_seasonal_anime",
        lambda *a, **kw: FAKE_MAL_SEASONAL_RESPONSE,
    )
    # Clear browse cache
    browse._cache.clear()

    data = await gql(
        client, BROWSE_SEASONAL_QUERY,
        {"season": "SUMMER", "year": 2026},
        headers=auth_headers(),
    )
    result = data["browseSeasonalAnime"]
    assert result["source"] == "MAL"
    assert result["hasNextPage"] is True
    assert len(result["items"]) == 1

    item = result["items"][0]
    assert item["anilistId"] is None
    assert item["malId"] == 55555
    assert item["titleEnglish"] == "Konosuba S3 English"
    assert item["titleRomaji"] == "Konosuba S3"  # MAL's title field is the romaji
    assert item["coverImageUrl"] == "https://cdn.myanimelist.net/seasonal.jpg"
    assert item["description"] == "Another season of adventures."
    assert item["genres"] == ["Comedy", "Fantasy"]
    assert item["format"] == "TV"
    assert item["episodes"] == 12
    assert item["duration"] == 24  # 1440s / 60
    assert item["status"] == "RELEASING"
    assert item["studioNames"] == ["Drive"]
    assert item["startDate"] == "2026-07-01"


async def test_browse_mal_fallback_cross_references_by_mal_id(client, monkeypatch):
    """MAL browse results are cross-referenced against LCARS shows by
    MAL ID, so tracked shows show their LCARS status."""
    from lcars import browse

    config.set_current(config.Config(mal_client_id="cid"))
    # Stub AniList fetch_media (called by addShow's metadata fetch)
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda *a, **kw: None,
    )
    # Add a show with mal_id=55555
    show = await add_show(client, malId=55555, titleRomaji="Konosuba S3")

    # Now stub browse to fail AniList, succeed MAL
    monkeypatch.setattr(
        anilist_client,
        "fetch_seasonal_page",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("503")),
    )
    monkeypatch.setattr(
        "lcars.mal_client.fetch_seasonal_anime",
        lambda *a, **kw: FAKE_MAL_SEASONAL_RESPONSE,
    )
    browse._cache.clear()

    data = await gql(
        client, BROWSE_SEASONAL_QUERY,
        {"season": "SUMMER", "year": 2026},
        headers=auth_headers(),
    )
    item = data["browseSeasonalAnime"]["items"][0]
    assert item["lcarsShowId"] == show["id"]
    assert item["lcarsStatus"].lower() == "planned"


async def test_browse_anilist_normal_has_source_anilist(client, monkeypatch):
    """When AniList is working, source='ANILIST' is returned."""
    from lcars import browse

    monkeypatch.setattr(
        anilist_client,
        "fetch_seasonal_page",
        lambda *a, **kw: {
            "pageInfo": {"currentPage": 1, "lastPage": 1, "total": 1, "hasNextPage": False},
            "media": [{
                "id": 111,
                "idMal": 222,
                "title": {"romaji": "Test", "english": "Test En", "native": "テスト"},
                "coverImage": {"large": "https://img.test/cover.jpg"},
                "description": "A test show.",
                "genres": ["Action"],
                "format": "TV",
                "episodes": 12,
                "duration": 24,
                "status": "RELEASING",
                "studios": {"nodes": [{"name": "Studio A"}]},
                "startDate": {"year": 2026, "month": 7, "day": 1},
            }],
        },
    )
    browse._cache.clear()

    data = await gql(
        client, BROWSE_SEASONAL_QUERY,
        {"season": "SUMMER", "year": 2026},
        headers=auth_headers(),
    )
    result = data["browseSeasonalAnime"]
    assert result["source"] == "ANILIST"
    assert result["items"][0]["anilistId"] == 111


SEARCH_ANILIST_QUERY = """
  query($title: String!) {
    searchAniList(title: $title) {
      anilistId malId titleRomaji titleEnglish format episodes coverImageUrl year
    }
  }
"""


async def test_search_anilist_mal_fallback(client, monkeypatch):
    """When AniList search is unreachable, MAL search results are returned
    with anilistId=null."""
    config.set_current(config.Config(mal_client_id="cid"))
    monkeypatch.setattr(
        anilist_client,
        "search_media",
        lambda *a, **kw: (_ for _ in ()).throw(anilist_client.AniListError("503")),
    )
    monkeypatch.setattr(
        "lcars.mal_client.search_anime",
        lambda *a, **kw: [
            {
                "id": 77777,
                "title": "Some Anime",
                "main_picture": {"large": "https://cdn.myanimelist.net/search.jpg"},
                "synopsis": "Some synopsis.",
                "num_episodes": 24,
                "average_episode_duration": 1440,
                "genres": [{"id": 1, "name": "Action"}],
                "media_type": "tv",
                "status": "finished_airing",
                "start_date": "2025-01-15",
                "studios": [{"id": 1, "name": "Bones"}],
                "alternative_titles": {"en": "Some Anime EN", "ja": "あるアニメ"},
            }
        ],
    )

    data = await gql(
        client, SEARCH_ANILIST_QUERY,
        {"title": "some anime"},
        headers=auth_headers(),
    )
    results = data["searchAniList"]
    assert len(results) == 1
    assert results[0]["anilistId"] is None
    assert results[0]["malId"] == 77777
    assert results[0]["titleEnglish"] == "Some Anime EN"
    assert results[0]["year"] == 2025


# --- TMDB duration fetch (A.19, §5.1 duration_minutes gap) -------------------
#
# Default fixture config has no tmdb_api_key, so every test above this
# section never touches this path — same "not configured = no-op" gate
# Sonarr/Radarr already use. These explicitly set tmdb_api_key to exercise it.


async def test_add_show_tmdb_fetch_populates_movie_duration(client, monkeypatch):
    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(movie_runtime=112)
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)
    show = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", tmdbId=555)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["durationMinutes"] == 112
    assert fake.calls == [("movie_runtime", 555), ("movie_images", 555)]  # already had a tmdb id


async def test_add_show_tmdb_fetch_resolves_tvdb_bridge_for_episodic_show(client, monkeypatch):
    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(tvdb_to_tmdb={67890: 42}, tv_runtime=22)
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            durationMinutes
            externalIds { edges { node { service externalId url } } }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["durationMinutes"] == 22
    assert fake.calls == [("find_by_tvdb_id", 67890), ("tv_episode_runtime", 42), ("tv_images", 42)]

    external_ids = {e["node"]["service"]: e["node"] for e in data["show"]["externalIds"]["edges"]}
    assert external_ids["tmdb"]["externalId"] == "42"
    assert external_ids["tmdb"]["url"] == "https://www.themoviedb.org/tv/42"


async def test_add_show_tmdb_fetch_no_op_when_tvdb_has_no_tmdb_match(client, monkeypatch):
    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(tvdb_to_tmdb={})  # no match
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["durationMinutes"] is None
    assert fake.calls == [("find_by_tvdb_id", 67890)]  # never got to tv_episode_runtime


async def test_add_show_tmdb_fetch_fills_poster_when_sonarr_has_none(client, monkeypatch):
    # 2026-09-19 — faster list-page cover art: TMDB is an eager fallback
    # poster source for every non-anime show now, same reasoning AniList
    # already gets for anime (mandatory link + MAL fallback).
    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(
        movie_runtime=112,
        movie_images={"posters": [{"file_path": "/poster123.jpg"}], "backdrops": []},
    )
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)
    show = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", tmdbId=555)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["posterUrl"] == "https://image.tmdb.org/t/p/original/poster123.jpg"


async def test_radarr_poster_wins_over_tmdb_fallback_when_both_have_one(client, monkeypatch):
    # fetch_and_populate runs TMDB's fetch before Radarr's (metadata.py's
    # own ordering) — confirms Radarr's own COALESCE write still wins
    # when it has a poster too, matching this new fallback's own
    # docstring claim ("Sonarr/Radarr... still wins when they do").
    config.set_current(config.Config(
        tmdb_api_key="key", radarr_url="http://radarr:7878", radarr_api_key="key",
    ))
    fake_tmdb = _FakeTmdbClient(
        movie_runtime=112,
        movie_images={"posters": [{"file_path": "/tmdb-poster.jpg"}], "backdrops": []},
    )
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake_tmdb)
    fake_radarr = _FakeRadarrClient(movie={
        "id": 1, "images": [{"coverType": "poster", "remoteUrl": "https://radarr.example/poster.jpg"}],
    })
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake_radarr)
    show = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", tmdbId=555)

    data = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["posterUrl"] == "https://radarr.example/poster.jpg"


async def test_add_show_tmdb_fetch_skipped_for_anime(client, monkeypatch):
    """AniList already covers duration for anime — TMDB should never be
    called at all for a tracking_space=anime show, regardless of
    media_shape (an anime movie still goes through AniList, §5.1)."""
    config.set_current(config.Config(tmdb_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    fake = _FakeTmdbClient(movie_runtime=112)
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)
    await add_show(client, anilistId=12345)
    assert fake.calls == []


BACKFILL_SHOW_POSTERS = """
    mutation { backfillShowPosters { showsChecked postersFilled failed } }
"""


async def test_backfill_show_posters_returns_zero_with_nothing_to_fill(client):
    data = await gql(client, BACKFILL_SHOW_POSTERS, headers=auth_headers())
    assert data["backfillShowPosters"] == {"showsChecked": 0, "postersFilled": 0, "failed": 0}


async def test_backfill_show_posters_fills_a_missing_poster(client, monkeypatch):
    # Created with no tmdb_api_key configured so add-time's own eager
    # fallback (this session's other change) never fires — isolates the
    # backfill's own behavior from the add-time one.
    show = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", tmdbId=555)
    conn = db.get_connection()
    conn.execute("UPDATE show SET tracked = 1, poster_url = NULL WHERE id = ?", (show["id"],))
    conn.commit()

    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(
        movie_images={"posters": [{"file_path": "/backfilled.jpg"}], "backdrops": []},
    )
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)

    data = await gql(client, BACKFILL_SHOW_POSTERS, headers=auth_headers())
    assert data["backfillShowPosters"] == {"showsChecked": 1, "postersFilled": 1, "failed": 0}

    check = await gql(client, SHOW_METADATA_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert check["show"]["posterUrl"] == "https://image.tmdb.org/t/p/original/backfilled.jpg"


async def test_backfill_show_posters_skips_a_show_that_already_has_one(client):
    show = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", tmdbId=555)
    conn = db.get_connection()
    conn.execute(
        "UPDATE show SET tracked = 1, poster_url = 'https://existing.example/p.jpg' WHERE id = ?",
        (show["id"],),
    )
    conn.commit()

    data = await gql(client, BACKFILL_SHOW_POSTERS, headers=auth_headers())
    assert data["backfillShowPosters"] == {"showsChecked": 0, "postersFilled": 0, "failed": 0}


async def test_backfill_show_posters_one_failure_does_not_abort_the_batch(client, monkeypatch):
    show_a = await add_show(
        client, mediaShape="MOVIE", trackingSpace="TV", tmdbId=111, titleRomaji="A"
    )
    show_b = await add_show(
        client, mediaShape="MOVIE", trackingSpace="TV", tmdbId=222, titleRomaji="B"
    )
    conn = db.get_connection()
    conn.execute(
        "UPDATE show SET tracked = 1, poster_url = NULL WHERE id IN (?, ?)",
        (show_a["id"], show_b["id"]),
    )
    conn.commit()

    from lcars import metadata as metadata_module

    real_fetch_show_art = metadata_module.fetch_show_art
    calls = []

    def flaky_fetch_show_art(conn, show_id):
        calls.append(show_id)
        if show_id == show_a["id"]:
            raise RuntimeError("boom")
        return real_fetch_show_art(conn, show_id)

    monkeypatch.setattr(metadata_module, "fetch_show_art", flaky_fetch_show_art)
    monkeypatch.setattr(metadata_module, "BACKFILL_POSTER_PACE_SECONDS", 0)

    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(
        movie_images={"posters": [{"file_path": "/b.jpg"}], "backdrops": []},
    )
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)

    data = await gql(client, BACKFILL_SHOW_POSTERS, headers=auth_headers())
    assert data["backfillShowPosters"] == {"showsChecked": 2, "postersFilled": 1, "failed": 1}
    assert calls == [show_a["id"], show_b["id"]]  # both attempted, in order


# --- AniList airingSchedule reconciliation (§5.2/§6.7, B.4) -----------------
# Rides the exact same daily/on-demand cadence as the rest of metadata.py's
# fetch_and_populate — no new mutation/due-query, so these are exercised
# through the same addShow/refreshShowMetadata paths as everything above.


async def test_anilist_air_date_reconciliation_corrects_a_sonarr_seeded_date(client, monkeypatch):
    from lcars import air_sources

    # these fixtures use fixed dates: treat them as recent (history protection is tested apart)
    monkeypatch.setattr(air_sources, "HISTORY_DAYS", 10**5)
    monkeypatch.setattr(air_sources, "FINISHED_GRACE_DAYS", 10**5)
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            "nodes": [{"episode": 1, "airingAt": 1735689600}],
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2020-01-01T00:00:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, anilistId=12345, tvdbId=67890)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { episodes { edges { node { id episode airDateUtc airDateSource } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep = data["show"]["episodes"]["edges"][0]["node"]
    assert ep["airDateUtc"] == "2025-01-01T00:00:00Z"  # AniList's own value, not Sonarr's
    assert ep["airDateSource"] == "ANILIST"
    # airdate_priority redesign (2026-09-22): `sonarr` is a "weak" source
    # (a raw TVDB placeholder, not a real competing broadcast) — any
    # other source may correct it in either direction, silently, no
    # pending_review. This fixture's AniList date (2025) is actually
    # *later* than Sonarr's placeholder (2020), which would be rejected
    # between two normal sources — it applies here specifically because
    # the existing source is the weak one. See airdate_priority.py.
    reviews = await _pending_reviews_for(client, ep["id"])
    reviews = [r for r in reviews if r["field"] == "air_date_utc"]
    assert len(reviews) == 0


async def test_a_provisional_episode_does_not_make_the_season_skip_the_anilist_dates(
    client, monkeypatch
):
    """10-06: the count check (LCARS holds more episodes than the AniList entry covers) counted a
    provisional episode (made from Syoboi until TVDB has it), so K-ON! S2 and Love, Chunibyo S2
    quietly lost the AniList air dates. A real extra episode still skips, a provisional one does
    not."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 1,
            "nodes": [{"episode": 1, "airingAt": 1735689600}],
        },
    )
    ep = {"seasonNumber": 1, "episodeNumber": 1, "airDateUtc": "2020-01-01T00:00:00Z",
          "runtime": 24}
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[ep])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, anilistId=12345, tvdbId=67890)

    conn = db.get_connection()
    from lcars import ids

    def put_extra(provisional):
        conn.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, state, provisional,"
            " season_id, created_at, updated_at) SELECT ?, show_id, season, 2, kind, state, ?,"
            " season_id, created_at, updated_at FROM episode WHERE show_id = ? AND episode = 1",
            (ids.generate_id(conn, "e"), provisional, show["id"]))
        conn.execute("UPDATE episode SET air_date_utc = '2030-01-01T00:00:00Z',"
                     " air_date_source = 'sonarr' WHERE show_id = ? AND episode = 1", (show["id"],))
        conn.commit()

    async def first_episode_source():
        await gql(client, "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
                  {"id": show["id"]}, headers=auth_headers())
        data = await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { episode airDateUtc"
            " airDateSource } } } } }", {"id": show["id"]}, headers=auth_headers())
        node = [e["node"] for e in data["show"]["episodes"]["edges"] if e["node"]["episode"] == 1]
        return node[0]["airDateSource"]

    put_extra(1)  # provisional episode 2: AniList (1 episode) still dates episode 1
    assert await first_episode_source() == "ANILIST"
    conn.execute("DELETE FROM episode WHERE show_id = ? AND episode = 2", (show["id"],))
    put_extra(0)  # a real second episode: the entry does not cover the season, skipped
    assert await first_episode_source() == "SONARR"


async def test_refresh_show_metadata_schedules_only_updates_the_dates_and_adds_nothing(
    client, monkeypatch
):
    """R1.0c (user 10-07): the daily pass for a planned show re-reads its schedules only — Sonarr's
    new date for an episode LCARS holds follows into the calendar, an episode LCARS has not got
    is not added, nothing else moves."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))

    def _ep(number, date):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": date, "runtime": 24}

    from lcars import air_sources

    monkeypatch.setattr(air_sources, "HISTORY_DAYS", 10**5)  # fixed October dates: airing
    monkeypatch.setattr(air_sources, "FINISHED_GRACE_DAYS", 10**5)
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1, "2026-10-04T20:00:00Z")])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, tvdbId=67890)  # PLANNED; the inline fetch holds episode 1
    # Sonarr now moves episode 1 by a week and lists a second episode
    fake._episodes = [_ep(1, "2026-10-11T20:00:00Z"), _ep(2, "2026-10-18T20:00:00Z")]
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id, schedulesOnly: true) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { episode airDateUtc"
        " airDateSource airChange { other } } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    nodes = [e["node"] for e in data["show"]["episodes"]["edges"]]
    assert [n["episode"] for n in nodes] == [1]                  # episode 2 not added
    assert nodes[0]["airDateUtc"] == "2026-10-11T20:00:00Z"      # the new Sonarr date followed
    assert nodes[0]["airDateSource"] == "SONARR"
    assert nodes[0]["airChange"] == {"other": True}               # Sonarr moved it a week


async def test_anilist_is_not_called_and_nothing_changes_for_a_season_that_has_aired_fully(
    client, monkeypatch
):
    """R1.0b (user 10-07): a season whose every episode has aired (the last over 14 days ago) is
    history — no AniList call is spent on it and its dates never change."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    calls = []
    schedule = {"episodes": 12, "nodes": [{"episode": 1, "airingAt": 1700000000}]}
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule",
                        lambda anilist_id, *a, **kw: (calls.append(anilist_id), schedule)[1])
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[{
        "seasonNumber": 1, "episodeNumber": 1, "airDateUtc": "2023-11-15T14:30:00Z",
        "runtime": 24, "title": "Episode 1"}])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, tvdbId=67890)
    await gql(client, "mutation($id: ID!) { setSeasonMapping(showId: $id, seasonNumber: 1,"
                      " anilistId: 12345) { id } }", {"id": show["id"]}, headers=auth_headers())
    conn = db.get_connection()          # watched it long ago: the season is not planned any more
    conn.execute("UPDATE season SET status = 'completed' WHERE show_id = ?", (show["id"],))
    conn.commit()
    calls.clear()
    await gql(client, "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
              {"id": show["id"]}, headers=auth_headers())
    data = await gql(client, "query($id: ID!) { show(id: $id) { episodes { edges { node {"
                             " airDateUtc airDateSource } } } } }", {"id": show["id"]},
                     headers=auth_headers())
    ep = data["show"]["episodes"]["edges"][0]["node"]
    assert (ep["airDateUtc"], ep["airDateSource"]) == ("2023-11-15T14:30:00Z", "SONARR")
    assert calls == []


async def test_anilist_air_date_reconciliation_does_not_overwrite_a_downloaded_episode_later(
    client, monkeypatch
):
    """Real bug, user-caught 2026-08-15: "Draw This, Then Die!" episode
    7. AniList's `airingSchedule` reflected an overseas-only delay while
    the real Japan broadcast (and Sonarr's own real download) landed on
    the original date — this function had no way to tell that apart
    from an ordinary schedule correction and always trusted AniList,
    silently overwriting a date a real downloaded file had already
    proven correct. A later AniList date for an episode Sonarr already
    has a file for is flagged, not applied."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            # 2026-08-21T14:30:00Z — later than the episode's own current
            # (real, already-downloaded) date below.
            "nodes": [{"episode": 1, "airingAt": 1787322600}],
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2026-08-14T14:30:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    # No anilistId on add_show — the whole point is controlling exactly
    # when the *first* AniList reconciliation attempt happens, after
    # availability is set, not racing add_show's own inline fetch.
    show = await add_show(client, tvdbId=67890)
    episode_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"][0]["node"]["id"]

    # A real file already landed for this episode at its current date —
    # same signal B.5.1's own webhook path/pollFileAvailability write.
    conn = db.get_connection()
    conn.execute(
        "UPDATE episode SET available_via_sonarr = 'available' WHERE id = ?", (episode_id,)
    )
    conn.commit()

    await gql(
        client,
        "mutation($id: ID!) { setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 12345)"
        " { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(
        client,
        "query($id: ID!) {"
        " show(id: $id) { episodes { edges { node { airDateUtc airDateSource } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep = data["show"]["episodes"]["edges"][0]["node"]
    assert ep["airDateUtc"] == "2026-08-14T14:30:00Z"  # unchanged — the real, downloaded date
    assert ep["airDateSource"] == "SONARR"  # never flipped to ANILIST

    # No review any more (10-05): the downloaded date stands and nothing needs answering.
    reviews = [
        r for r in await _pending_reviews_for(client, episode_id) if r["field"] == "air_date_utc"
    ]
    assert reviews == []


async def test_anilist_a_minute_off_an_already_downloaded_episode_changes_and_flags_nothing(
    client, monkeypatch
):
    """10-05: AniList 14:31 vs Sonarr 14:30 on a downloaded episode used to open a "delay" review
    each time. Within the tolerance (airdate_priority) the sources agree: no change, no review."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            # 2026-08-14T14:31:00Z — one minute after the episode's stored 14:30
            "nodes": [{"episode": 1, "airingAt": 1786717860}],
        },
    )

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number,
                "airDateUtc": "2026-08-14T14:30:00Z", "runtime": 24}

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, tvdbId=67891)
    episode_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"][0]["node"]["id"]
    conn = db.get_connection()
    conn.execute(
        "UPDATE episode SET available_via_sonarr = 'available' WHERE id = ?", (episode_id,)
    )
    conn.commit()
    await gql(
        client,
        "mutation($id: ID!) { setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 12345)"
        " { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    row = db.get_connection().execute(
        "SELECT air_date_utc, air_date_source FROM episode WHERE id = ?", (episode_id,)
    ).fetchone()
    assert (row["air_date_utc"], row["air_date_source"]) == ("2026-08-14T14:30:00Z", "sonarr")
    reviews = [
        r for r in await _pending_reviews_for(client, episode_id) if r["field"] == "air_date_utc"
    ]
    assert reviews == []


async def test_anilist_air_date_reconciliation_still_applies_an_earlier_date_despite_a_download(
    client, monkeypatch
):
    """The opposite direction — Frontier Lord's own real case (a show
    streaming a full week early, AniList's date legitimately *earlier*
    than Sonarr's) — must still apply normally. "Aired and downloaded"
    can never legitimately become "hasn't aired yet" (the guard above),
    but AniList correctly knowing about an earlier legitimate release
    is exactly the case B.4 exists for; the guard must not block it."""
    from lcars import air_sources

    # these fixtures use fixed dates: treat them as recent (history protection is tested apart)
    monkeypatch.setattr(air_sources, "HISTORY_DAYS", 10**5)
    monkeypatch.setattr(air_sources, "FINISHED_GRACE_DAYS", 10**5)
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            "nodes": [{"episode": 1, "airingAt": 1735689600}],  # 2025-01-01 — earlier
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2026-08-14T14:30:00Z",  # later than AniList's own date
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, tvdbId=67890)
    episode_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"][0]["node"]["id"]
    conn = db.get_connection()
    conn.execute(
        "UPDATE episode SET available_via_sonarr = 'available' WHERE id = ?", (episode_id,)
    )
    conn.commit()

    await gql(
        client,
        "mutation($id: ID!) { setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 12345)"
        " { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(
        client,
        "query($id: ID!) {"
        " show(id: $id) { episodes { edges { node { airDateUtc airDateSource } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep = data["show"]["episodes"]["edges"][0]["node"]
    assert ep["airDateUtc"] == "2025-01-01T00:00:00Z"  # AniList's earlier date applied normally
    assert ep["airDateSource"] == "ANILIST"


async def test_anilist_air_date_reconciliation_never_overwrites_a_manual_date(client, monkeypatch):
    """Revised 2026-08-09, directly on the user's own reasoning: only a
    genuine reschedule signal (animeschedule.net, B.5, not built yet)
    should override a date the user deliberately set — AniList/Sonarr
    repeatedly re-asserting stale data over an already-fixed value is
    the "stubborn weekly rewrite" failure mode the user flagged.
    Manual gets the same hard-gate protection season.manual_override
    already gives season mapping (§3 principle 6) — no write, no
    pending_review at all, not just logged for later review."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            "nodes": [{"episode": 1, "airingAt": 1735689600}],
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2020-01-01T00:00:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, anilistId=12345, tvdbId=67890)
    episode_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"][0]["node"]["id"]
    await gql(
        client,
        "mutation($id: ID!, $d: DateTime!) {"
        " setEpisodeAirDate(episodeId: $id, airDateUtc: $d) { airDateSource } }",
        {"id": episode_id, "d": "2030-06-01T00:00:00Z"},
        headers=auth_headers(),
    )
    # addShow's own inline fetch already reconciled sonarr -> anilist once
    # (correctly — the episode was still 'sonarr'-sourced at that point) —
    # capture the chain length *after* the manual override, so the
    # assertion below only checks nothing *new* got added on top of it.
    before = [
        r for r in await _pending_reviews_for(client, episode_id) if r["field"] == "air_date_utc"
    ]

    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) {"
        " show(id: $id) { episodes { edges { node { airDateUtc airDateSource } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep = data["show"]["episodes"]["edges"][0]["node"]
    assert ep["airDateUtc"] == "2030-06-01T00:00:00Z"  # the manual value survives, untouched
    assert ep["airDateSource"] == "MANUAL"
    after = [
        r for r in await _pending_reviews_for(client, episode_id) if r["field"] == "air_date_utc"
    ]
    assert after == before  # refreshShowMetadata added nothing new


async def test_season_split_guard_opens_no_review_when_lcars_has_more_episodes(client, monkeypatch):
    """§5.2/§6.7, B.4's own "season-split guard" — a season's anilist_id
    covers fewer episodes than LCARS actually has locally (a cour-split
    the season model can't represent), so per-episode sync is skipped
    and a season-level pending_review is opened instead.

    Season 2, not 1 — deliberately: season 1's own anilist_id, if any,
    always gets seeded via `_upsert_season` (either from addShow's own
    `anilistId` input or `_ensure_anilist_link`'s Fribb resolution),
    which unconditionally sets `manual_override = 1` (see its own
    docstring — a caller/Fribb-resolved show-level link is treated as
    already-human-confirmed). Season 2+ is the only way to reach this
    guard's *non*-manual path in a test, since it's only ever reconciled
    via `season_mapping.reconcile_season()` (real Fribb match, which
    leaves `manual_override = 0`, A.4's own INSERT shape)."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(
        monkeypatch, [{"tvdb_id": 67890, "anilist_id": 999, "mal_id": None, "season": {"tvdb": 2}}]
    )
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {"episodes": 1, "nodes": [{"episode": 1, "airingAt": 1}]},
    )

    def _ep(number):
        return {
            "seasonNumber": 2,
            "episodeNumber": number,
            "airDateUtc": "2020-01-01T00:00:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1), _ep(2)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, tvdbId=67890)  # no anilistId — see docstring

    season_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { seasons { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["seasons"]["edges"][0]["node"]["id"]
    # R1.11w (10-06): a count difference is no review any more — nothing on a review could fix it
    reviews = [
        r for r in await _pending_reviews_for(client, season_id) if r["field"] == "anilist_id"
    ]
    assert reviews == []


async def test_season_split_guard_closes_the_old_count_review_and_leaves_the_drift_one(
    client, monkeypatch
):
    """10-06: reviews the count check opened before it stopped opening them are closed by the
    next pass that meets the mismatch; the schedule-drift review shares their entity, field and
    source and is not touched."""
    from lcars import air_sources

    monkeypatch.setattr(air_sources, "FINISHED_GRACE_DAYS", 10**5)  # fixed old dates: airing
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    _patch_fribb_dataset(
        monkeypatch, [{"tvdb_id": 67890, "anilist_id": 999, "mal_id": None, "season": {"tvdb": 2}}]
    )
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {"episodes": 1, "nodes": [{"episode": 1, "airingAt": 1}]},
    )

    def _ep(number):
        return {
            "seasonNumber": 2,
            "episodeNumber": number,
            "airDateUtc": "2020-01-01T00:00:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1), _ep(2)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, tvdbId=67890)
    season_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { seasons { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["seasons"]["edges"][0]["node"]["id"]

    width = ("season 2 has 2 episode(s) in LCARS but AniList media 999 only covers 1 — likely "
             "spans multiple AniList entries; air-date reconciliation skipped for this season")
    drift = ("season 2: AniList media 999's airing schedule is ~5451 days from Sonarr's own dates"
             " for the same episodes — likely linked to the wrong AniList entry; air-date "
             "reconciliation skipped for this season")
    conn = db.get_connection()

    async def open_chain(*messages):
        for m in messages:
            pending_review.open_or_extend(conn, "season", season_id, "anilist_id", "anilist",
                                          None, m)
        conn.commit()
        await gql(
            client,
            "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
        return [r for r in await _pending_reviews_for(client, season_id)
                if r["field"] == "anilist_id"]

    assert await open_chain(width) == []  # the count finding is closed, none is opened again
    still_open = await open_chain(width, drift)  # its latest finding is the drift: untouched
    assert len(still_open) == 1
    assert "wrong AniList entry" in still_open[0]["proposedValueChain"][-1]


async def test_anilist_air_date_reconciliation_never_overwrites_an_animeschedule_date_later(
    client, monkeypatch
):
    """airdate_priority redesign, 2026-09-22: there's no fixed hierarchy
    any more (see airdate_priority.py) — a *different* source only wins
    by proposing an *earlier* real date. AniList's fixed fixture date
    here (2025-01-01) is later than the stored animeschedule value, so
    it must NOT apply — animeschedule survives, same outcome the old
    fixed-priority design gave, but for a date-based reason now."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            "nodes": [{"episode": 1, "airingAt": 1735689600}],  # 2025-01-01
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2020-01-01T00:00:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, anilistId=12345, tvdbId=67890)
    episode_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"][0]["node"]["id"]

    conn = db.get_connection()
    conn.execute(
        # Earlier than AniList's 2025-01-01 fixture date — AniList's
        # candidate is the *later* one here, so it must not apply.
        "UPDATE episode SET air_date_utc = ?, air_date_source = 'animeschedule' WHERE id = ?",
        ("2020-06-01T00:00:00Z", episode_id),
    )
    conn.commit()
    before = [
        r for r in await _pending_reviews_for(client, episode_id) if r["field"] == "air_date_utc"
    ]

    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) {"
        " show(id: $id) { episodes { edges { node { airDateUtc airDateSource } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep = data["show"]["episodes"]["edges"][0]["node"]
    assert ep["airDateUtc"] == "2020-06-01T00:00:00Z"  # the animeschedule value survives
    assert ep["airDateSource"] == "ANIMESCHEDULE"
    after = [
        r for r in await _pending_reviews_for(client, episode_id) if r["field"] == "air_date_utc"
    ]
    assert after == before  # refreshShowMetadata added nothing new


async def test_anilist_air_date_reconciliation_corrects_an_animeschedule_date_earlier(
    client, monkeypatch
):
    """The other direction of the redesign above: an earlier AniList
    date IS allowed to correct a stale animeschedule one — there's no
    "animeschedule always outranks AniList" rule any more, only
    "whichever real date is earlier wins" between two different
    sources. AniList's fixture date (2025-01-01) is earlier than the
    stored animeschedule value here, so it must apply."""
    from lcars import air_sources

    # these fixtures use fixed dates: treat them as recent (history protection is tested apart)
    monkeypatch.setattr(air_sources, "HISTORY_DAYS", 10**5)
    monkeypatch.setattr(air_sources, "FINISHED_GRACE_DAYS", 10**5)
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            "nodes": [{"episode": 1, "airingAt": 1735689600}],  # 2025-01-01
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2020-01-01T00:00:00Z",
            "runtime": 24,
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, anilistId=12345, tvdbId=67890)
    episode_id = (
        await gql(
            client,
            "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    )["show"]["episodes"]["edges"][0]["node"]["id"]

    conn = db.get_connection()
    conn.execute(
        # Later than AniList's 2025-01-01 fixture date — should get corrected.
        "UPDATE episode SET air_date_utc = ?, air_date_source = 'animeschedule' WHERE id = ?",
        ("2026-06-01T00:00:00Z", episode_id),
    )
    conn.commit()

    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) {"
        " show(id: $id) { episodes { edges { node { airDateUtc airDateSource } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep = data["show"]["episodes"]["edges"][0]["node"]
    assert ep["airDateUtc"] == "2025-01-01T00:00:00Z"  # AniList's earlier date applied
    assert ep["airDateSource"] == "ANILIST"


async def test_anilist_air_date_reconciliation_is_a_no_op_when_unchanged(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            "nodes": [{"episode": 1, "airingAt": 1735689600}],
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2025-01-01T00:00:00Z",
            "runtime": 24,  # already AniList's own value
        }

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, anilistId=12345, tvdbId=67890)
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { episodes { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    episode_id = data["show"]["episodes"]["edges"][0]["node"]["id"]

    all_reviews = await _pending_reviews_for(client, episode_id)
    reviews = [r for r in all_reviews if r["field"] == "air_date_utc"]
    assert reviews == []


async def test_anilist_air_date_reconciliation_skips_a_season_with_no_anilist_id(
    client, monkeypatch
):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    # No AniList id anywhere (TV show, tvdb only) — no season carries one,
    # so the reconciliation loop has nothing to iterate;
    # fetch_airing_schedule must never even be called.
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda *a, **kw: calls.append(1) or [],
    )

    def _ep(number):
        return {"seasonNumber": 1, "episodeNumber": number, "airDateUtc": None, "runtime": 24}

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(1)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    await add_show(client, trackingSpace="TV", tvdbId=555)
    assert calls == []


async def test_anilist_air_date_reconciliation_skips_a_season_that_spans_multiple_anilist_entries(
    client, monkeypatch
):
    """Real, confirmed-live scenario, not hypothetical: Attack on
    Titan's own Season 3 is one 22-episode TVDB season split across two
    separate AniList Media entries (12 + 10 episodes). season.anilist_id
    can only point at one of them, so if LCARS's own episode count for
    the season exceeds that entry's own reported total, per-episode
    matching is unsafe — skip the whole season, open a pending_review
    on the *season* (not each episode) instead of silently writing
    dates from the wrong cour."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 10,  # this Media entry only covers 10 episodes...
            "nodes": [{"episode": n, "airingAt": 1735689600 + n * 86400} for n in range(1, 11)],
        },
    )

    def _ep(number):
        return {
            "seasonNumber": 1,
            "episodeNumber": number,
            "airDateUtc": "2020-01-01T00:00:00Z",
            "runtime": 24,
        }

    # ...but LCARS has 22 episodes for this season (the real, full TVDB split).
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(n) for n in range(1, 23)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, anilistId=12345, tvdbId=67890)

    data = await gql(
        client,
        "query($id: ID!) {"
        " show(id: $id) { episodes { edges { node { episode airDateUtc airDateSource } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # None of the 22 episodes were touched — no partial/wrong-cour writes.
    for edge in data["show"]["episodes"]["edges"]:
        assert edge["node"]["airDateUtc"] == "2020-01-01T00:00:00Z"
        assert edge["node"]["airDateSource"] == "SONARR"
    seasons = await gql(
        client,
        "query($id: ID!) { show(id: $id) { seasons { edges { node { id seasonNumber } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    season_id = seasons["show"]["seasons"]["edges"][0]["node"]["id"]
    all_reviews = await _pending_reviews_for(client, season_id)
    reviews = [r for r in all_reviews if r["field"] == "anilist_id"]
    assert reviews == []  # R1.11w (10-06): the count difference is information, not a review


async def test_anilist_air_date_reconciliation_skips_an_unfetched_episode(client, monkeypatch):
    """AniList reports an episode LCARS has no row for at all (Sonarr
    hasn't fetched it yet) — skipped gracefully, not an error."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(
        anilist_client,
        "fetch_airing_schedule",
        lambda anilist_id, *a, **kw: {
            "episodes": 12,
            "nodes": [{"episode": 99, "airingAt": 1735689600}],
        },
    )
    fake = _FakeSonarrClient(series={"id": 42}, episodes=[])  # Sonarr has nothing yet
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    await add_show(client, anilistId=12345, tvdbId=67890)  # must not raise
    # No episode row exists at all here, so there's no entity id to filter
    # pending_review by — check globally instead that no episode-level
    # air_date_utc entry got created from anything at all.
    reviews = await gql(
        client,
        "query { pendingReviews { edges { node { entityType field } } } }",
        headers=auth_headers(),
    )
    air_date_reviews = [
        r["node"]
        for r in reviews["pendingReviews"]["edges"]
        if r["node"]["entityType"] == "episode" and r["node"]["field"] == "air_date_utc"
    ]
    assert air_date_reviews == []


async def test_add_show_tmdb_fetch_skips_silently_when_not_configured(client):
    """Default fixture: no tmdb_api_key at all — confirms this is
    treated the same as "not linked", not a failure worth a
    pending_review, same as Sonarr/Radarr's own equivalent test."""
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)
    reviews = await _pending_reviews_for(client, show["id"])
    assert reviews == []


async def test_add_show_tmdb_fetch_failure_logs_pending_review(client, monkeypatch):
    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(error=tmdb_client.TmdbError("TMDB returned a malformed response"))
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67890)

    reviews = await _pending_reviews_for(client, show["id"])
    assert len(reviews) == 1
    assert reviews[0]["source"] == "tmdb"
    assert reviews[0]["proposedValueChain"] == ["TMDB returned a malformed response"]


async def test_add_show_tmdb_network_blip_opens_no_review(client, monkeypatch):
    """10-05: 'Could not connect' / 'HTTP 429' are retried by the next pass — logged, never a
    review (nine of them sat on the page long after an outage had cleared)."""
    config.set_current(config.Config(tmdb_api_key="key"))
    fake = _FakeTmdbClient(error=tmdb_client.TmdbError("Could not connect to TMDB"))
    monkeypatch.setattr(tmdb_client, "TmdbClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=67891)
    assert await _pending_reviews_for(client, show["id"]) == []


@pytest.mark.parametrize(
    ("media_shape", "expected_url"),
    [
        ("MOVIE", "https://www.themoviedb.org/movie/555"),
        ("EPISODIC", "https://www.themoviedb.org/tv/555"),
    ],
)
async def test_tmdb_url_depends_on_media_shape(client, media_shape, expected_url):
    """Audit-pass fix: a single tmdb URL template would have produced a
    wrong link for whichever media_shape it wasn't written for — §5.4
    itself notes both movies and episodic shows can carry a TMDB id."""
    show = await add_show_without_tvdb(client, mediaShape=media_shape, tmdbId=555)
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { externalIds { edges { node { url } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    urls = [e["node"]["url"] for e in data["show"]["externalIds"]["edges"]]
    assert urls == [expected_url]


# --- setStatus / setScore / setTracked + history --------------------------


async def test_set_status_updates_and_records_history(client):
    show = await add_show(client)
    data = await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { id status } }",
        {"id": show["id"]},
        headers=auth_headers("holodeck"),
    )
    assert data["setStatus"]["status"] == "WATCHING"

    history = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            statusHistory {
              edges { node { previousStatus newStatus changedBy show { id } } }
            }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    entries = history["show"]["statusHistory"]["edges"]
    assert len(entries) == 1
    assert entries[0]["node"]["previousStatus"] == "PLANNED"
    assert entries[0]["node"]["newStatus"] == "WATCHING"
    assert entries[0]["node"]["changedBy"] == "holodeck"
    # StatusChange.show found unbound in the 2026-08-08 audit pass — no
    # earlier test had ever requested it, only the scalar fields above.
    assert entries[0]["node"]["show"]["id"] == show["id"]


@pytest.mark.parametrize(
    ("input_score", "expected"),
    [
        (15.1, 15.0),  # rounds to nearest quarter-point
        (15.13, 15.25),
        (-5.0, 0.0),  # clamps below range
        (25.0, 20.0),  # clamps above range
    ],
)
async def test_set_score_clamps_and_rounds_silently(client, input_score, expected):
    show = await add_show(client)
    data = await gql(
        client,
        "mutation($id: ID!, $s: Float!) { setScore(showId: $id, score: $s) { score } }",
        {"id": show["id"], "s": input_score},
        headers=auth_headers(),
    )
    assert data["setScore"]["score"] == expected


# --- AniList score/status push (§6.1/§6.8, A.9) -----------------------------
#
# Default fixture config has no anilist_access_token, so every push is a
# silent no-op there — these tests explicitly configure one to exercise the
# real push path, mocking anilist_client.save_media_list_entry throughout
# (no real network calls).


async def _link_season_anilist(client, show_id, season_number, anilist_id):
    data = await gql(
        client,
        """
        mutation($id: ID!, $season: Int!, $anilistId: Int!) {
          setSeasonMapping(showId: $id, seasonNumber: $season, anilistId: $anilistId) { id }
        }
        """,
        {"id": show_id, "season": season_number, "anilistId": anilist_id},
        headers=auth_headers(),
    )
    return data["setSeasonMapping"]["id"]


def _authenticated_config():
    return config.Config(anilist_access_token="tok-123", list_intake_enabled=True)


async def test_set_score_pushes_show_score_to_every_linked_season(client, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((token, anilist_id, kw)),
    )
    show = await add_show(client)
    await _link_season_anilist(client, show["id"], 1, 111)
    await _link_season_anilist(client, show["id"], 2, 222)

    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert len(calls) == 2
    pushed_ids = {c[1] for c in calls}
    assert pushed_ids == {111, 222}
    for token, _anilist_id, kw in calls:
        assert token == "tok-123"
        assert kw == {"score": 85.0}  # ×5, §6.1


async def test_set_score_no_push_when_not_authenticated(client, monkeypatch):
    called = []
    monkeypatch.setattr(
        anilist_client, "save_media_list_entry", lambda *a, **kw: called.append(True)
    )
    show = await add_show(client)
    await _link_season_anilist(client, show["id"], 1, 111)
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert called == []


async def test_set_season_score_pushes_only_that_season(client, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    season1 = await _link_season_anilist(client, show["id"], 1, 111)
    await _link_season_anilist(client, show["id"], 2, 222)

    data = await gql(
        client,
        "mutation($id: ID!, $s: Float!) { setSeasonScore(seasonId: $id, score: $s) { score } }",
        {"id": season1, "s": 18.0},
        headers=auth_headers(),
    )
    assert data["setSeasonScore"]["score"] == 18.0
    assert calls == [(111, {"score": 90.0})]  # only season 1, not season 2


async def test_set_season_score_overrides_show_score_fallback(client, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    season1 = await _link_season_anilist(client, show["id"], 1, 111)
    await _link_season_anilist(client, show["id"], 2, 222)  # no own score — falls back

    await gql(
        client,
        "mutation($id: ID!, $s: Float!) { setSeasonScore(seasonId: $id, score: $s) { score } }",
        {"id": season1, "s": 12.0},
        headers=auth_headers(),
    )
    calls.clear()

    # show-level score push: season 1 keeps its own 12.0 (-> 60.0), season 2
    # has no own score so falls back to the new show-level value (-> 100.0)
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 20) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    pushed = dict(calls)
    assert pushed[111] == {"score": 60.0}
    assert pushed[222] == {"score": 100.0}


async def test_set_status_pushes_to_every_linked_season(client, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _link_season_anilist(client, show["id"], 1, 111)

    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # This single season is also setStatus's own highest-linked-season, so it
    # gets a second, separate completed_at push too (own dedicated coverage:
    # test_set_status_completed_pushes_completed_at_for_the_highest_linked_season) —
    # filtered out here since this test is only about the status push itself.
    status_calls = [c for c in calls if "status" in c[1]]
    assert status_calls == [(111, {"status": "COMPLETED"})]


async def test_anilist_push_failure_logs_pending_review_against_season(client, monkeypatch):
    config.set_current(_authenticated_config())

    def _raise(*a, **kw):
        raise anilist_client.AniListError("Timed out talking to AniList")

    monkeypatch.setattr(anilist_client, "save_media_list_entry", _raise)
    show = await add_show(client)
    season_id = await _link_season_anilist(client, show["id"], 1, 111)

    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    reviews = await _pending_reviews_for(client, season_id)
    assert len(reviews) == 1
    assert reviews[0]["entityType"] == "season"
    assert reviews[0]["field"] == "anilist_push"
    assert reviews[0]["source"] == "anilist"


# --- MAL score/status push (§6.1/§6.9, B.10) --------------------------------
#
# Same shape as the AniList push tests directly above — default fixture
# config has no mal_access_token, so every push is a silent no-op there;
# these explicitly configure one and mock mal_client.update_my_list_status
# throughout (no real network calls).


async def _link_season_mal(client, show_id, season_number, mal_id):
    data = await gql(
        client,
        """
        mutation($id: ID!, $season: Int!, $malId: Int!) {
          setSeasonMapping(showId: $id, seasonNumber: $season, malId: $malId) { id }
        }
        """,
        {"id": show_id, "season": season_number, "malId": mal_id},
        headers=auth_headers(),
    )
    return data["setSeasonMapping"]["id"]


def _mal_authenticated_config():
    return config.Config(mal_access_token="mal-tok-123", list_intake_enabled=True)


async def test_set_score_pushes_show_score_to_every_mal_linked_season(client, monkeypatch):
    config.set_current(_mal_authenticated_config())
    calls = []
    monkeypatch.setattr(
        mal_client,
        "update_my_list_status",
        lambda token, mal_id, **kw: calls.append((token, mal_id, kw)),
    )
    show = await add_show(client)
    await _link_season_mal(client, show["id"], 1, 111)
    await _link_season_mal(client, show["id"], 2, 222)

    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert len(calls) == 2
    pushed_ids = {c[1] for c in calls}
    assert pushed_ids == {111, 222}
    for token, _mal_id, kw in calls:
        assert token == "mal-tok-123"
        # 17 ÷ 2 = 8.5 -> round() to 8 (Python's round-half-to-even — same
        # plain round() convention setScore's own quarter-point clamp
        # already uses, §6.1, not a new rounding rule introduced here).
        assert kw == {"score": 8}


async def test_set_score_no_mal_push_when_not_authenticated(client, monkeypatch):
    called = []
    monkeypatch.setattr(mal_client, "update_my_list_status", lambda *a, **kw: called.append(True))
    show = await add_show(client)
    await _link_season_mal(client, show["id"], 1, 111)
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert called == []


async def test_set_season_score_pushes_only_that_season_to_mal(client, monkeypatch):
    config.set_current(_mal_authenticated_config())
    calls = []
    monkeypatch.setattr(
        mal_client, "update_my_list_status", lambda token, mal_id, **kw: calls.append((mal_id, kw))
    )
    show = await add_show(client)
    season1 = await _link_season_mal(client, show["id"], 1, 111)
    await _link_season_mal(client, show["id"], 2, 222)

    await gql(
        client,
        "mutation($id: ID!, $s: Float!) { setSeasonScore(seasonId: $id, score: $s) { score } }",
        {"id": season1, "s": 18.0},
        headers=auth_headers(),
    )
    assert calls == [(111, {"score": 9})]  # 18 ÷ 2 = 9 exactly, only season 1


async def test_set_status_pushes_to_every_mal_linked_season(client, monkeypatch):
    config.set_current(_mal_authenticated_config())
    calls = []
    monkeypatch.setattr(
        mal_client, "update_my_list_status", lambda token, mal_id, **kw: calls.append((mal_id, kw))
    )
    show = await add_show(client)
    await _link_season_mal(client, show["id"], 1, 111)

    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert calls.pop(0)[1].keys() == {"finish_date"}  # MAL gets the day too (2027-01-01)
    assert calls == [(111, {"status": "completed"})]


async def test_set_status_never_pushes_is_rewatching_or_num_times_rewatched_to_mal(
    client, monkeypatch
):
    # §6.8/§6.9 — rewatching never auto-toggles either MAL field; setStatus's
    # own push call simply never has a way to send them at all.
    config.set_current(_mal_authenticated_config())
    calls = []
    monkeypatch.setattr(
        mal_client, "update_my_list_status", lambda token, mal_id, **kw: calls.append(kw)
    )
    show = await add_show(client)
    await _link_season_mal(client, show["id"], 1, 111)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert "is_rewatching" not in calls[0]
    assert "num_times_rewatched" not in calls[0]


async def test_set_status_maps_every_real_show_status_value_to_mal_without_crashing(
    client, monkeypatch
):
    # Every show.status CHECK-constraint value must have a _STATUS_TO_MAL
    # entry — a bare dict lookup would KeyError and lose the local write
    # otherwise (caught in review before commit, not hypothetical).
    config.set_current(_mal_authenticated_config())
    calls = []
    monkeypatch.setattr(
        mal_client, "update_my_list_status", lambda token, mal_id, **kw: calls.append(kw)
    )
    show = await add_show(client)
    await _link_season_mal(client, show["id"], 1, 111)
    for status in ("WATCHING", "PLANNED", "PAUSED", "COMPLETED", "DROPPED"):
        data = await gql(
            client,
            "mutation($id: ID!, $s: ShowStatus!) { setStatus(showId: $id, status: $s) { status } }",
            {"id": show["id"], "s": status},
            headers=auth_headers(),
        )
        assert data["setStatus"]["status"] == status  # the local write always succeeds
    # DROPPED comes after COMPLETED: the season stays completed and the show reads dropped
    # (RULEBOOK R2.13c), so there is no fifth write to MAL.
    assert [c["status"] for c in calls if "status" in c] == [
        "watching", "plan_to_watch", "on_hold", "completed"]


async def test_mal_push_failure_logs_pending_review_against_season(client, monkeypatch):
    config.set_current(_mal_authenticated_config())

    def _raise(*a, **kw):
        raise mal_client.MALError("Timed out talking to MyAnimeList")

    monkeypatch.setattr(mal_client, "update_my_list_status", _raise)
    show = await add_show(client)
    season_id = await _link_season_mal(client, show["id"], 1, 111)

    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    reviews = await _pending_reviews_for(client, season_id)
    assert len(reviews) == 1
    assert reviews[0]["entityType"] == "season"
    assert reviews[0]["field"] == "mal_push"
    assert reviews[0]["source"] == "mal"


# --- refreshMalTokenIfDue (§6.9, B.10) ----------------------------------------


REFRESH_MAL_TOKEN_IF_DUE = "mutation { refreshMalTokenIfDue { refreshed } }"


async def test_refresh_mal_token_if_due_no_op_when_not_configured(client):
    data = await gql(client, REFRESH_MAL_TOKEN_IF_DUE, headers=auth_headers())
    assert data["refreshMalTokenIfDue"] == {"refreshed": False}


async def test_refresh_mal_token_if_due_no_op_when_not_yet_due(client, monkeypatch):
    config.set_current(
        config.Config(
            mal_client_id="cid",
            mal_refresh_token="ref-1",
            mal_token_refreshed_at=util.now_utc_iso(),  # just refreshed
        )
    )
    called = []
    monkeypatch.setattr(mal_client, "refresh_access_token", lambda *a, **kw: called.append(True))
    data = await gql(client, REFRESH_MAL_TOKEN_IF_DUE, headers=auth_headers())
    assert data["refreshMalTokenIfDue"] == {"refreshed": False}
    assert called == []


async def test_refresh_mal_token_if_due_refreshes_and_persists_when_stale(client, monkeypatch):
    cfg = config.Config(
        mal_client_id="cid",
        mal_client_secret="csecret",
        mal_refresh_token="stale-ref",
        mal_token_refreshed_at=util.utc_iso_offset(-8),  # 8 days ago, past the 7-day gate
    )
    config.set_current(cfg)
    monkeypatch.setattr(
        mal_client,
        "refresh_access_token",
        lambda client_id, client_secret, refresh_token: ("new-acc", "new-ref"),
    )
    saved = []
    monkeypatch.setattr(
        config, "save_mal_tokens", lambda access, refresh: saved.append((access, refresh))
    )
    data = await gql(client, REFRESH_MAL_TOKEN_IF_DUE, headers=auth_headers())
    assert data["refreshMalTokenIfDue"] == {"refreshed": True}
    assert saved == [("new-acc", "new-ref")]
    # the live in-memory singleton is updated too, not just persisted via
    # save_mal_tokens() — the exact bug this mutation's own docstring flags
    # and fixes deliberately (config.get_current() is a process-wide
    # singleton; a later push this same process makes must see the new
    # token immediately, not after a restart).
    assert cfg.mal_access_token == "new-acc"
    assert cfg.mal_refresh_token == "new-ref"


async def test_refresh_mal_token_if_due_failure_records_service_health(client, monkeypatch):
    config.set_current(
        config.Config(
            mal_client_id="cid",
            mal_refresh_token="ref-1",
            mal_token_refreshed_at=util.utc_iso_offset(-8),
        )
    )

    def _raise(*a, **kw):
        raise mal_client.MALAuthError("refresh_token expired")

    monkeypatch.setattr(mal_client, "refresh_access_token", _raise)
    data = await gql(client, REFRESH_MAL_TOKEN_IF_DUE, headers=auth_headers())
    assert data["refreshMalTokenIfDue"] == {"refreshed": False}
    health = await gql(client, SERVICE_HEALTH_QUERY, headers=auth_headers())
    mal_health = next(e for e in health["serviceHealth"] if e["service"] == "MAL")
    assert mal_health["status"] == "UNREACHABLE"


# --- paced/catch-up mode (§6.2, A.10) ----------------------------------------
#
# Reuses _insert_episode_with_air_date, defined once further down in this
# file (originally for the episodesAiringSoon tests) — same helper, same
# (migrated_db, episode_id, show_id, air_date_utc) signature.

# GraphQL argument defaults (cadenceDays: Int = 7, schema.graphql) only
# apply when the argument is entirely omitted from the query document —
# NOT when a variable resolves to null (that sends an explicit null, which
# overrides the default). So ENABLE_PACED_MODE_DEFAULT omits the argument
# outright, and ENABLE_PACED_MODE_WITH_CADENCE always supplies a real value.
ENABLE_PACED_MODE_DEFAULT = """
    mutation($id: ID!) {
      enablePacedMode(showId: $id) { id pacedCadenceDays pacedNextDate }
    }
"""

ENABLE_PACED_MODE_WITH_CADENCE = """
    mutation($id: ID!, $cadence: Int!) {
      enablePacedMode(showId: $id, cadenceDays: $cadence) {
        id pacedCadenceDays pacedNextDate
      }
    }
"""

DISABLE_PACED_MODE = """
    mutation($id: ID!) {
      disablePacedMode(showId: $id) { id pacedCadenceDays pacedNextDate }
    }
"""

SHOW_PACED_MODE_QUERY = """
    query($id: ID!) { show(id: $id) { id pacedCadenceDays pacedNextDate } }
"""


async def test_enable_paced_mode_defaults_cadence_to_seven(client):
    show = await add_show(client)  # no episodes at all — non-airing
    data = await gql(client, ENABLE_PACED_MODE_DEFAULT, {"id": show["id"]}, headers=auth_headers())
    assert data["enablePacedMode"]["pacedCadenceDays"] == 7


async def test_enable_paced_mode_with_custom_cadence(client):
    show = await add_show(client)
    data = await gql(
        client,
        ENABLE_PACED_MODE_WITH_CADENCE,
        {"id": show["id"], "cadence": 3},
        headers=auth_headers(),
    )
    assert data["enablePacedMode"]["pacedCadenceDays"] == 3


async def test_enable_paced_mode_rejects_a_show_with_no_air_date_yet(client, migrated_db):
    show = await add_show(client)
    _insert_episode_with_air_date(migrated_db, "e-airng1", show["id"], None)
    resp = await client.post(
        "/",
        json={"query": ENABLE_PACED_MODE_DEFAULT, "variables": {"id": show["id"]}},
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "unreleased episodes" in body["errors"][0]["message"]


async def test_enable_paced_mode_rejects_a_show_with_a_future_episode(client, migrated_db):
    show = await add_show(client)
    _insert_episode_with_air_date(migrated_db, "e-airng2", show["id"], "2099-01-01T00:00:00Z")
    resp = await client.post(
        "/",
        json={"query": ENABLE_PACED_MODE_DEFAULT, "variables": {"id": show["id"]}},
        headers=auth_headers(),
    )
    assert "errors" in resp.json()


async def test_enable_paced_mode_allows_a_fully_aired_show(client, migrated_db):
    show = await add_show(client)
    _insert_episode_with_air_date(migrated_db, "e-past01", show["id"], "2020-01-01T00:00:00Z")
    data = await gql(client, ENABLE_PACED_MODE_DEFAULT, {"id": show["id"]}, headers=auth_headers())
    assert data["enablePacedMode"]["pacedCadenceDays"] == 7


async def test_disable_paced_mode_clears_cadence(client):
    show = await add_show(client)
    await gql(client, ENABLE_PACED_MODE_DEFAULT, {"id": show["id"]}, headers=auth_headers())
    data = await gql(client, DISABLE_PACED_MODE, {"id": show["id"]}, headers=auth_headers())
    assert data["disablePacedMode"]["pacedCadenceDays"] is None
    assert data["disablePacedMode"]["pacedNextDate"] is None


async def test_paced_next_date_is_null_without_a_watch_event(client):
    show = await add_show(client)
    data = await gql(client, ENABLE_PACED_MODE_DEFAULT, {"id": show["id"]}, headers=auth_headers())
    assert data["enablePacedMode"]["pacedNextDate"] is None


async def test_paced_next_date_is_null_when_not_in_paced_mode(client, migrated_db):
    show = await add_show(client)
    _insert_episode_with_air_date(migrated_db, "e-past02", show["id"], "2020-01-01T00:00:00Z")
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, SHOW_PACED_MODE_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["pacedNextDate"] is None


async def test_paced_next_date_is_latest_watch_event_plus_cadence(client, migrated_db):
    show = await add_show(client)
    _insert_episode_with_air_date(migrated_db, "e-past03", show["id"], "2020-01-01T00:00:00Z")
    _insert_episode_with_air_date(
        migrated_db, "e-past04", show["id"], "2020-01-08T00:00:00Z", episode=2
    )
    await gql(
        client,
        ENABLE_PACED_MODE_WITH_CADENCE,
        {"id": show["id"], "cadence": 7},
        headers=auth_headers(),
    )
    await gql(
        client,
        """
        mutation($id: ID!, $watchedAt: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 1, watchedAt: $watchedAt) { id }
        }
        """,
        {"id": show["id"], "watchedAt": "2026-01-01T00:00:00Z"},
        headers=auth_headers(),
    )
    data = await gql(client, SHOW_PACED_MODE_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data["show"]["pacedNextDate"] == "2026-01-08T00:00:00Z"

    # a second, later watch recomputes from that new latest watch — adaptive,
    # not pre-baked (§6.2)
    await gql(
        client,
        """
        mutation($id: ID!, $watchedAt: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 2, watchedAt: $watchedAt) { id }
        }
        """,
        {"id": show["id"], "watchedAt": "2026-01-10T00:00:00Z"},
        headers=auth_headers(),
    )
    data2 = await gql(client, SHOW_PACED_MODE_QUERY, {"id": show["id"]}, headers=auth_headers())
    assert data2["show"]["pacedNextDate"] == "2026-01-17T00:00:00Z"


# --- cross-show next-up (§6.4, A.11) -----------------------------------------


def _insert_next_up_episode(
    migrated_db,
    episode_id,
    show_id,
    *,
    season=1,
    episode=1,
    state="unwatched",
    air_date_utc="2026-01-01T00:00:00Z",
    available=True,
):
    conn = db.get_connection()
    conn.execute(
        """
        INSERT INTO episode
            (id, show_id, season, episode, kind, state, air_date_utc,
             available_via_sonarr, created_at, updated_at)
        VALUES (?, ?, ?, ?, 'regular', ?, ?, ?, '2026-08-08T00:00:00Z', '2026-08-08T00:00:00Z')
        """,
        (
            episode_id,
            show_id,
            season,
            episode,
            state,
            air_date_utc,
            # B.3 — available_via_sonarr is now 3-state, not boolean.
            "available" if available else "unavailable",
        ),
    )
    conn.commit()


NEXT_UP_QUERY = """
    query {
      nextUp {
        edges { node { show { id displayTitle } episode { id season episode } } }
      }
    }
"""


async def _add_watching_show(client, **overrides) -> dict:
    """addShow always creates a PLANNED show (resolve_add_show's own
    hardcoded initial status) — nextUp's default candidate set is
    WATCHING-status shows, so most of these tests need one explicitly
    marked as such."""
    show = await add_show(client, **overrides)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    return show


async def test_next_up_includes_watching_show_with_available_episode(client, migrated_db):
    show = await _add_watching_show(client, titleRomaji="Watching Show")
    _insert_next_up_episode(migrated_db, "e-nu0001", show["id"])
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    show_ids = {e["node"]["show"]["id"] for e in data["nextUp"]["edges"]}
    assert show["id"] in show_ids


async def test_next_up_excludes_a_show_with_no_unwatched_available_episode(client, migrated_db):
    show = await add_show(client, titleRomaji="Nothing To Watch")
    # watched already — shouldn't count
    _insert_next_up_episode(migrated_db, "e-nu0002", show["id"], state="watched")
    # not locally available — shouldn't count either
    _insert_next_up_episode(migrated_db, "e-nu0003", show["id"], episode=2, available=False)
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    show_ids = {e["node"]["show"]["id"] for e in data["nextUp"]["edges"]}
    assert show["id"] not in show_ids


async def test_next_up_excludes_a_planned_show(client, migrated_db):
    show = await add_show(client, titleRomaji="Just Planned")
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: PLANNED) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    _insert_next_up_episode(migrated_db, "e-nu0004", show["id"])
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    show_ids = {e["node"]["show"]["id"] for e in data["nextUp"]["edges"]}
    assert show["id"] not in show_ids


async def test_next_up_includes_a_paced_show_regardless_of_status(client, migrated_db):
    show = await add_show(client, titleRomaji="Paced Show")
    _insert_next_up_episode(
        migrated_db, "e-nu0005", show["id"], air_date_utc="2020-01-01T00:00:00Z"
    )
    await gql(
        client,
        "mutation($id: ID!) { enablePacedMode(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    show_ids = {e["node"]["show"]["id"] for e in data["nextUp"]["edges"]}
    assert show["id"] in show_ids


async def test_next_up_defaults_to_soonest_available_first(client, migrated_db):
    show_a = await _add_watching_show(client, titleRomaji="Airs Later")
    show_b = await _add_watching_show(client, titleRomaji="Airs Sooner")
    _insert_next_up_episode(
        migrated_db, "e-nu0006", show_a["id"], air_date_utc="2026-06-01T00:00:00Z"
    )
    _insert_next_up_episode(
        migrated_db, "e-nu0007", show_b["id"], air_date_utc="2026-01-01T00:00:00Z"
    )
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    order = [e["node"]["show"]["id"] for e in data["nextUp"]["edges"]]
    assert order.index(show_b["id"]) < order.index(show_a["id"])


async def test_next_up_manual_override_wins_over_the_default_order(client, migrated_db):
    show_a = await _add_watching_show(client, titleRomaji="Airs Sooner")
    show_b = await _add_watching_show(client, titleRomaji="Airs Later, But Pinned")
    _insert_next_up_episode(
        migrated_db, "e-nu0008", show_a["id"], air_date_utc="2026-01-01T00:00:00Z"
    )
    _insert_next_up_episode(
        migrated_db, "e-nu0009", show_b["id"], air_date_utc="2026-06-01T00:00:00Z"
    )
    await gql(
        client,
        "mutation($id: ID!) { setNextUpOrder(showId: $id, sortOrder: 1) { sortOrder } }",
        {"id": show_b["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    order = [e["node"]["show"]["id"] for e in data["nextUp"]["edges"]]
    assert order.index(show_b["id"]) < order.index(show_a["id"])


async def test_next_up_picks_the_earliest_unwatched_episode_per_show(client, migrated_db):
    show = await _add_watching_show(client, titleRomaji="Multi Episode")
    _insert_next_up_episode(migrated_db, "e-nu0010", show["id"], episode=1, state="watched")
    _insert_next_up_episode(migrated_db, "e-nu0011", show["id"], episode=2)
    _insert_next_up_episode(migrated_db, "e-nu0012", show["id"], episode=3)
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    entries = data["nextUp"]["edges"]
    entry = next(e["node"] for e in entries if e["node"]["show"]["id"] == show["id"])
    assert entry["episode"]["episode"] == 2


async def test_next_up_picks_by_air_date_not_season_number(client, migrated_db):
    """§6.4 states one default — soonest-available-first — and it governs
    the intra-show pick too. A.11 used `season ASC, episode ASC` there,
    which imported Sonarr/TVDB's season-0-is-specials filing convention
    into internal behavior: a special outranked the actual premiere.
    Internal air date is the source of truth; how a source platform
    files an episode has no bearing on what to watch next."""
    show = await _add_watching_show(client, titleRomaji="Has Specials")
    # A season-0 special that aired *after* the premiere, and the premiere.
    _insert_next_up_episode(
        migrated_db,
        "e-nu0100",
        show["id"],
        season=0,
        episode=1,
        air_date_utc="2026-03-01T00:00:00Z",
    )
    _insert_next_up_episode(
        migrated_db,
        "e-nu0101",
        show["id"],
        season=1,
        episode=1,
        air_date_utc="2026-01-01T00:00:00Z",
    )
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    entry = next(
        e["node"] for e in data["nextUp"]["edges"] if e["node"]["show"]["id"] == show["id"]
    )
    assert entry["episode"]["id"] == "e-nu0101"  # the premiere, not the special


async def test_next_up_offers_a_special_when_it_genuinely_aired_first(client, migrated_db):
    """The converse, and why air-date order needs no `kind` taxonomy: a
    pre-air special really is next when it really aired first."""
    show = await _add_watching_show(client, titleRomaji="Pre-air Special")
    _insert_next_up_episode(
        migrated_db,
        "e-nu0102",
        show["id"],
        season=0,
        episode=1,
        air_date_utc="2025-12-01T00:00:00Z",
    )
    _insert_next_up_episode(
        migrated_db,
        "e-nu0103",
        show["id"],
        season=1,
        episode=1,
        air_date_utc="2026-01-01T00:00:00Z",
    )
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    entry = next(
        e["node"] for e in data["nextUp"]["edges"] if e["node"]["show"]["id"] == show["id"]
    )
    assert entry["episode"]["id"] == "e-nu0102"


async def test_next_up_unknown_air_date_sorts_after_known_ones(client, migrated_db):
    show = await _add_watching_show(client, titleRomaji="Unknown Date")
    _insert_next_up_episode(
        migrated_db,
        "e-nu0104",
        show["id"],
        season=1,
        episode=1,
        air_date_utc=None,
    )
    _insert_next_up_episode(
        migrated_db,
        "e-nu0105",
        show["id"],
        season=2,
        episode=1,
        air_date_utc="2026-01-01T00:00:00Z",
    )
    data = await gql(client, NEXT_UP_QUERY, headers=auth_headers())
    entry = next(
        e["node"] for e in data["nextUp"]["edges"] if e["node"]["show"]["id"] == show["id"]
    )
    assert entry["episode"]["id"] == "e-nu0105"  # known date wins over unknown


async def test_next_up_is_paginated(client, migrated_db):
    show_a = await _add_watching_show(client, titleRomaji="Show A")
    show_b = await _add_watching_show(client, titleRomaji="Show B")
    _insert_next_up_episode(
        migrated_db, "e-nu0013", show_a["id"], air_date_utc="2026-01-01T00:00:00Z"
    )
    _insert_next_up_episode(
        migrated_db, "e-nu0014", show_b["id"], air_date_utc="2026-02-01T00:00:00Z"
    )
    data = await gql(
        client,
        "query { nextUp(first: 1) { edges { node { show { id } } } pageInfo { hasNextPage } } }",
        headers=auth_headers(),
    )
    assert len(data["nextUp"]["edges"]) == 1
    assert data["nextUp"]["pageInfo"]["hasNextPage"] is True


# --- dueForMetadataRefresh (§6.7, B.1) --------------------------------------

DUE_FOR_METADATA_REFRESH_QUERY = """
    query { dueForMetadataRefresh { edges { node { id } } } }
"""

SHOW_METADATA_REFRESH_QUERY = """
    query($id: ID!) { show(id: $id) { id metadataLastRefreshedAt } }
"""


def _set_metadata_last_refreshed_at(migrated_db: Path, show_id: str, value: str | None) -> None:
    conn = db.get_connection()
    conn.execute("UPDATE show SET metadata_last_refreshed_at = ? WHERE id = ?", (value, show_id))
    conn.commit()


async def test_due_for_metadata_refresh_excludes_a_non_watching_show(client, migrated_db):
    show = await add_show(client, titleRomaji="Just Planned")  # addShow default: PLANNED
    _insert_episode_with_air_date(migrated_db, "e-due001", show["id"], None)  # airing
    data = await gql(client, DUE_FOR_METADATA_REFRESH_QUERY, headers=auth_headers())
    ids_ = {e["node"]["id"] for e in data["dueForMetadataRefresh"]["edges"]}
    assert show["id"] not in ids_


async def test_due_for_metadata_refresh_excludes_a_fully_aired_watching_show(client, migrated_db):
    show = await _add_watching_show(client, titleRomaji="Fully Aired")
    _insert_episode_with_air_date(migrated_db, "e-due002", show["id"], "2020-01-01T00:00:00Z")
    # Isolate the airing check from the "already refreshed today" one — addShow's own
    # inline fetch already stamped this at creation, above.
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    data = await gql(client, DUE_FOR_METADATA_REFRESH_QUERY, headers=auth_headers())
    ids_ = {e["node"]["id"] for e in data["dueForMetadataRefresh"]["edges"]}
    assert show["id"] not in ids_


async def test_due_for_metadata_refresh_excludes_a_show_already_refreshed_today(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Refreshed Today")
    _insert_episode_with_air_date(migrated_db, "e-due003", show["id"], None)  # airing
    _set_metadata_last_refreshed_at(migrated_db, show["id"], util.now_utc_iso())
    data = await gql(client, DUE_FOR_METADATA_REFRESH_QUERY, headers=auth_headers())
    ids_ = {e["node"]["id"] for e in data["dueForMetadataRefresh"]["edges"]}
    assert show["id"] not in ids_


async def test_due_for_metadata_refresh_includes_a_never_refreshed_watching_airing_show(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Never Refreshed")
    _insert_episode_with_air_date(migrated_db, "e-due004", show["id"], None)  # airing
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    data = await gql(client, DUE_FOR_METADATA_REFRESH_QUERY, headers=auth_headers())
    ids_ = {e["node"]["id"] for e in data["dueForMetadataRefresh"]["edges"]}
    assert show["id"] in ids_


async def test_due_for_metadata_refresh_includes_a_show_refreshed_yesterday(client, migrated_db):
    show = await _add_watching_show(client, titleRomaji="Refreshed Yesterday")
    _insert_episode_with_air_date(migrated_db, "e-due005", show["id"], "2099-01-01T00:00:00Z")
    yesterday = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _set_metadata_last_refreshed_at(migrated_db, show["id"], yesterday)
    data = await gql(client, DUE_FOR_METADATA_REFRESH_QUERY, headers=auth_headers())
    ids_ = {e["node"]["id"] for e in data["dueForMetadataRefresh"]["edges"]}
    assert show["id"] in ids_


async def test_due_for_metadata_refresh_excludes_a_watching_movie(client, migrated_db):
    # Deliberate, documented consequence of reusing _show_is_airing (A.10)
    # verbatim (SCOPE.md §11.2's B.1 note): a movie has no episode rows at
    # all, so it's always "non-airing" — a watching movie therefore never
    # qualifies for the daily background pass, regardless of status or how
    # long ago (or never) it was refreshed.
    movie = await add_show(
        client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="A Watched Film"
    )
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { id } }",
        {"id": movie["id"]},
        headers=auth_headers(),
    )
    _set_metadata_last_refreshed_at(migrated_db, movie["id"], None)  # never refreshed either
    data = await gql(client, DUE_FOR_METADATA_REFRESH_QUERY, headers=auth_headers())
    ids_ = {e["node"]["id"] for e in data["dueForMetadataRefresh"]["edges"]}
    assert movie["id"] not in ids_


async def test_refresh_show_metadata_stamps_metadata_last_refreshed_at(client, migrated_db):
    show = await add_show(client)
    before = await gql(
        client, SHOW_METADATA_REFRESH_QUERY, {"id": show["id"]}, headers=auth_headers()
    )
    assert before["show"]["metadataLastRefreshedAt"] is not None  # addShow's own inline fetch
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    after = await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert after["refreshShowMetadata"]["id"] == show["id"]
    data = await gql(
        client, SHOW_METADATA_REFRESH_QUERY, {"id": show["id"]}, headers=auth_headers()
    )
    assert data["show"]["metadataLastRefreshedAt"] is not None


# --- dueForSeasonReconciliation (§5.5, B.2) ---------------------------------

DUE_FOR_SEASON_RECONCILIATION_QUERY = """
    query {
      dueForSeasonReconciliation {
        edges { node { id seasonNumber show { id } } }
      }
    }
"""


def _insert_season(
    migrated_db: Path,
    season_id: str,
    show_id: str,
    season_number: int,
    last_reconciled_at: str | None = None,
) -> None:
    conn = db.get_connection()
    conn.execute(
        """
        INSERT INTO season
            (id, show_id, season_number, source, matched, manual_override,
             last_reconciled_at, created_at, updated_at)
        VALUES (?, ?, ?, 'unmatched', 0, 0, ?, '2026-08-09T00:00:00Z', '2026-08-09T00:00:00Z')
        """,
        (season_id, show_id, season_number, last_reconciled_at),
    )
    conn.commit()


async def test_due_for_season_reconciliation_excludes_a_non_watching_shows_season(
    client, migrated_db
):
    show = await add_show(client, titleRomaji="Just Planned")  # addShow default: PLANNED
    _insert_episode_with_air_date(migrated_db, "e-dsr001", show["id"], None)  # airing
    _insert_season(migrated_db, "z-dsr001", show["id"], 1)
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    show_ids = {e["node"]["show"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert show["id"] not in show_ids


async def test_due_for_season_reconciliation_excludes_a_fully_aired_watching_shows_season(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Fully Aired")
    _insert_episode_with_air_date(migrated_db, "e-dsr002", show["id"], "2020-01-01T00:00:00Z")
    _insert_season(migrated_db, "z-dsr002", show["id"], 1)
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    show_ids = {e["node"]["show"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert show["id"] not in show_ids


async def test_due_for_season_reconciliation_excludes_a_season_reconciled_this_week(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Reconciled Recently")
    _insert_episode_with_air_date(migrated_db, "e-dsr003", show["id"], None)  # airing
    recent = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _insert_season(migrated_db, "z-dsr003", show["id"], 1, last_reconciled_at=recent)
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    season_ids = {e["node"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert "z-dsr003" not in season_ids


async def test_due_for_season_reconciliation_includes_a_never_reconciled_season(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Never Reconciled")
    _insert_episode_with_air_date(migrated_db, "e-dsr004", show["id"], None)  # airing
    _insert_season(migrated_db, "z-dsr004", show["id"], 1, last_reconciled_at=None)
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    season_ids = {e["node"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert "z-dsr004" in season_ids


async def test_due_for_season_reconciliation_excludes_a_tv_shows_season(client, migrated_db):
    """Found live 2026-08-12: without this filter, every watching+airing tv
    show's never-reconciled season was fed into the weekly sweep too, which
    (via season_mapping.reconcile_season's own Fribb lookup) can never
    produce a candidate for a non-anime show — pure noise. tracking_space
    is filtered server-side here, matching show_merge.py's/animeschedule.py's
    own anime-only filters, alongside the real fix in reconcile_season()."""
    show = await _add_watching_show(
        client, titleRomaji="Watching TV Show", mediaShape="EPISODIC", trackingSpace="TV"
    )
    _insert_episode_with_air_date(migrated_db, "e-dsrxtv", show["id"], None)  # airing
    _insert_season(migrated_db, "z-dsrxtv", show["id"], 1, last_reconciled_at=None)
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    season_ids = {e["node"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert "z-dsrxtv" not in season_ids


async def test_due_for_season_reconciliation_includes_a_season_reconciled_eight_days_ago(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Stale Reconciliation")
    _insert_episode_with_air_date(migrated_db, "e-dsr005", show["id"], None)  # airing
    stale = (datetime.now(UTC) - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _insert_season(migrated_db, "z-dsr005", show["id"], 1, last_reconciled_at=stale)
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    season_ids = {e["node"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert "z-dsr005" in season_ids


async def test_due_for_season_reconciliation_includes_every_season_of_an_airing_show(
    client, migrated_db
):
    # Confirmed directly, 2026-08-09: "whole show airing -> all its seasons
    # weekly" — an already-finished earlier season of a still-airing show is
    # included too, not just the specific season currently airing.
    show = await _add_watching_show(client, titleRomaji="Multi-Season Airing Show")
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,"
        " created_at, updated_at)"
        " VALUES ('e-dsr006', ?, 2, 1, 'regular', NULL, 'unwatched',"
        " '2026-08-09T00:00:00Z', '2026-08-09T00:00:00Z')",
        (show["id"],),
    )
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,"
        " created_at, updated_at)"
        " VALUES ('e-dsr007', ?, 1, 1, 'regular', '2020-01-01T00:00:00Z', 'unwatched',"
        " '2026-08-09T00:00:00Z', '2026-08-09T00:00:00Z')",
        (show["id"],),
    )
    conn.commit()
    _insert_season(migrated_db, "z-dsr006", show["id"], 1, last_reconciled_at=None)
    _insert_season(migrated_db, "z-dsr007", show["id"], 2, last_reconciled_at=None)
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    season_ids = {e["node"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert "z-dsr006" in season_ids  # season 1, already finished, still swept
    assert "z-dsr007" in season_ids  # season 2, the one actually airing


# --- full-text search (§6.5, A.12) -------------------------------------------

SEARCH_QUERY = """
    query($q: String!) {
      search(query: $q) { edges { node { id displayTitle } } }
    }
"""


async def test_search_matches_romaji_title(client):
    show = await add_show(client, titleRomaji="Golden Kamuy")
    await add_show(client, titleRomaji="Unrelated Show")
    data = await gql(client, SEARCH_QUERY, {"q": "Kamuy"}, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["search"]["edges"]}
    assert ids == {show["id"]}


async def test_search_matches_english_and_native_title_variants(client):
    show = await add_show(
        client,
        titleRomaji="Kimi no Na wa",
        titleEnglish="Your Name",
        titleNative="君の名は",
    )
    data_en = await gql(client, SEARCH_QUERY, {"q": "Your Name"}, headers=auth_headers())
    assert {e["node"]["id"] for e in data_en["search"]["edges"]} == {show["id"]}

    data_native = await gql(client, SEARCH_QUERY, {"q": "君の名は"}, headers=auth_headers())
    assert {e["node"]["id"] for e in data_native["search"]["edges"]} == {show["id"]}


async def test_search_matches_synopsis(client, migrated_db):
    show = await add_show(client, titleRomaji="Mystery Show")
    conn = db.get_connection()
    conn.execute(
        "UPDATE show SET synopsis = ? WHERE id = ?",
        ("A gold rush story in Hokkaido.", show["id"]),
    )
    conn.commit()
    data = await gql(client, SEARCH_QUERY, {"q": "Hokkaido"}, headers=auth_headers())
    assert {e["node"]["id"] for e in data["search"]["edges"]} == {show["id"]}


async def test_search_is_case_insensitive(client):
    show = await add_show(client, titleRomaji="Golden Kamuy")
    data = await gql(client, SEARCH_QUERY, {"q": "golden kamuy"}, headers=auth_headers())
    assert {e["node"]["id"] for e in data["search"]["edges"]} == {show["id"]}


async def test_search_no_match_returns_empty(client):
    await add_show(client, titleRomaji="Golden Kamuy")
    data = await gql(client, SEARCH_QUERY, {"q": "Nonexistent Title Xyz"}, headers=auth_headers())
    assert data["search"]["edges"] == []


async def test_search_is_paginated(client):
    await add_show(client, titleRomaji="Search Match One")
    await add_show(client, titleRomaji="Search Match Two")
    data = await gql(
        client,
        'query { search(query: "Search Match", first: 1) { edges { node { id } } '
        "pageInfo { hasNextPage } } }",
        headers=auth_headers(),
    )
    assert len(data["search"]["edges"]) == 1
    assert data["search"]["pageInfo"]["hasNextPage"] is True


# --- stats (§6.6, A.13) -------------------------------------------------------
#
# show.duration_minutes has no mutation to set it anywhere in the API yet (a
# real, pre-existing gap — see BUILD_PLAN.md's A.13 entry) — set directly via
# SQL for these tests, same as any other not-yet-mutable column this session.

STATS_QUERY = """
    query {
      stats {
        totalShows totalEpisodesWatched hoursWatched
        scoreDistribution { score count }
      }
    }
"""


async def test_stats_total_shows_counts_only_tracked(client):
    await add_show(client, titleRomaji="Tracked Show")
    untracked = await add_show(client, titleRomaji="Untracked Show")
    await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { id } }",
        {"id": untracked["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, STATS_QUERY, headers=auth_headers())
    assert data["stats"]["totalShows"] == 1


async def test_stats_total_episodes_watched(client, migrated_db):
    show = await add_show(client)
    _insert_next_up_episode(migrated_db, "e-st0001", show["id"], episode=1, state="unwatched")
    _insert_next_up_episode(migrated_db, "e-st0002", show["id"], episode=2, state="unwatched")
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, STATS_QUERY, headers=auth_headers())
    assert data["stats"]["totalEpisodesWatched"] == 1


async def test_stats_hours_watched_uses_episode_override_or_show_default(client, migrated_db):
    conn = db.get_connection()
    show_a = await add_show(client, titleRomaji="Has Show Default")
    conn.execute("UPDATE show SET duration_minutes = 24 WHERE id = ?", (show_a["id"],))
    conn.commit()
    _insert_next_up_episode(migrated_db, "e-st0003", show_a["id"], state="unwatched")
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show_a["id"]},
        headers=auth_headers(),
    )

    show_b = await add_show(client, titleRomaji="Has Episode Override")
    _insert_next_up_episode(migrated_db, "e-st0004", show_b["id"], state="unwatched")
    await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeRuntimeOverride(episodeId: $id, runtimeMinutes: 90) { id }
        }
        """,
        {"id": "e-st0004"},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show_b["id"]},
        headers=auth_headers(),
    )

    data = await gql(client, STATS_QUERY, headers=auth_headers())
    # 24 (show_a's fallback) + 90 (show_b's own override) = 114 minutes = 1.9 hours
    assert data["stats"]["hoursWatched"] == pytest.approx(114 / 60)


async def test_stats_hours_watched_includes_movies(client, migrated_db):
    conn = db.get_connection()
    movie = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="A Movie")
    conn.execute("UPDATE show SET duration_minutes = 120 WHERE id = ?", (movie["id"],))
    conn.commit()
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id) { id } }",
        {"id": movie["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, STATS_QUERY, headers=auth_headers())
    assert data["stats"]["hoursWatched"] == pytest.approx(2.0)


async def test_stats_score_distribution_excludes_null_and_groups_by_value(client):
    show_a = await add_show(client, titleRomaji="Score A")
    show_b = await add_show(client, titleRomaji="Score B")
    await add_show(client, titleRomaji="Unscored")  # no score set — excluded
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show_a["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 17) { score } }",
        {"id": show_b["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, STATS_QUERY, headers=auth_headers())
    buckets = {b["score"]: b["count"] for b in data["stats"]["scoreDistribution"]}
    assert buckets == {17.0: 2}


async def test_stats_lifetime_metrics_survive_untracking(client, migrated_db):
    show = await add_show(client, titleRomaji="Will Be Untracked")
    _insert_next_up_episode(migrated_db, "e-st0005", show["id"], state="unwatched")
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 15) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(client, STATS_QUERY, headers=auth_headers())
    assert data["stats"]["totalShows"] == 0  # no longer counted as a current show
    assert data["stats"]["totalEpisodesWatched"] == 1  # watching it already happened
    buckets = {b["score"]: b["count"] for b in data["stats"]["scoreDistribution"]}
    assert buckets == {15.0: 1}  # scoring it already happened too


# --- deletion policy (§6.11, A.14) -------------------------------------------


async def test_soft_delete_sets_tracked_false_and_status_stays(client):
    show = await add_show(client)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "mutation($id: ID!) { softDeleteShow(showId: $id) { tracked status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["softDeleteShow"]["tracked"] is False
    assert data["softDeleteShow"]["status"] == "COMPLETED"  # untouched

    history = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { trackedHistory { edges { node { newTracked } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert history["show"]["trackedHistory"]["edges"][-1]["node"]["newTracked"] is False


async def test_request_hard_delete_requires_soft_delete_first(client):
    show = await add_show(client)  # still tracked
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { requestHardDelete(showId: $id) { id } }",
            "variables": {"id": show["id"]},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "soft-deleted first" in body["errors"][0]["message"]


async def test_request_then_cancel_hard_delete(client):
    show = await add_show(client)
    await gql(
        client,
        "mutation($id: ID!) { softDeleteShow(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    requested = await gql(
        client,
        "mutation($id: ID!) { requestHardDelete(showId: $id) { hardDeleteRequestedAt } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert requested["requestHardDelete"]["hardDeleteRequestedAt"] is not None

    cancelled = await gql(
        client,
        "mutation($id: ID!) { cancelHardDelete(showId: $id) { hardDeleteRequestedAt tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert cancelled["cancelHardDelete"]["hardDeleteRequestedAt"] is None
    assert cancelled["cancelHardDelete"]["tracked"] is False  # only the timer is reversed


async def test_confirm_hard_delete_rejects_before_delay_elapses(client):
    show = await add_show(client)
    await gql(
        client,
        "mutation($id: ID!) { softDeleteShow(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { requestHardDelete(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    resp = await client.post(
        "/",
        json={
            "query": (
                "mutation($id: ID!, $t: String!) "
                "{ confirmHardDelete(showId: $id, retypedTitle: $t) }"
            ),
            "variables": {"id": show["id"], "t": show["displayTitle"]},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "24-hour delay" in body["errors"][0]["message"]


async def test_confirm_hard_delete_rejects_without_a_pending_request(client):
    show = await add_show(client)
    await gql(
        client,
        "mutation($id: ID!) { softDeleteShow(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    resp = await client.post(
        "/",
        json={
            "query": (
                "mutation($id: ID!, $t: String!) "
                "{ confirmHardDelete(showId: $id, retypedTitle: $t) }"
            ),
            "variables": {"id": show["id"], "t": show["displayTitle"]},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "no pending hard-delete request" in body["errors"][0]["message"]


async def _soft_delete_request_and_backdate(client, migrated_db, show_id):
    await gql(
        client,
        "mutation($id: ID!) { softDeleteShow(showId: $id) { id } }",
        {"id": show_id},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { requestHardDelete(showId: $id) { id } }",
        {"id": show_id},
        headers=auth_headers(),
    )
    conn = db.get_connection()
    conn.execute(
        "UPDATE show SET hard_delete_requested_at = '2020-01-01T00:00:00Z' WHERE id = ?",
        (show_id,),
    )
    conn.commit()


async def test_confirm_hard_delete_rejects_wrong_retyped_title(client, migrated_db):
    show = await add_show(client, titleRomaji="Exact Title")
    await _soft_delete_request_and_backdate(client, migrated_db, show["id"])
    resp = await client.post(
        "/",
        json={
            "query": (
                "mutation($id: ID!, $t: String!) "
                "{ confirmHardDelete(showId: $id, retypedTitle: $t) }"
            ),
            "variables": {"id": show["id"], "t": "Wrong Title"},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "doesn't match" in body["errors"][0]["message"]


async def test_confirm_hard_delete_cascades_across_every_related_table(client, migrated_db):
    conn = db.get_connection()
    show = await add_show(client, titleRomaji="Doomed Show", anilistId=999, tvdbId=888)

    _insert_next_up_episode(migrated_db, "e-hd0001", show["id"], episode=1, state="unwatched")
    _insert_next_up_episode(migrated_db, "e-hd0002", show["id"], episode=2, state="unwatched")
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 15) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeAirDate(episodeId: $id, airDateUtc: "2026-01-01T00:00:00Z") { id }
        }
        """,
        {"id": "e-hd0002"},
        headers=auth_headers(),
    )
    await gql(
        client,
        """
        mutation($id: ID!) {
          setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 111) { id }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeNumberingScheme(showId: $id, scheme: SEASON_EPISODE) { id }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        """
        mutation($id: ID!) {
          refreshShowServicePresence(
            showId: $id, service: "sonarr", candidateTitles: ["Doomed Show"]
          ) {
            id
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    tag = await gql(
        client, 'mutation { createTag(name: "hd-test-tag") { id } }', headers=auth_headers()
    )
    await gql(
        client,
        "mutation($s: ID!, $t: ID!) { addShowTag(showId: $s, tagId: $t) { id } }",
        {"s": show["id"], "t": tag["createTag"]["id"]},
        headers=auth_headers(),
    )
    conn.execute("INSERT INTO franchise (id, name) VALUES ('f-hdtest', 'HD Test Franchise')")
    conn.commit()
    await gql(
        client,
        """
        mutation($f: ID!, $s: ID!) {
          setFranchiseMemberOrder(franchiseId: $f, showId: $s, sortOrder: 1) { show { id } }
        }
        """,
        {"f": "f-hdtest", "s": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setNextUpOrder(showId: $id, sortOrder: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    other_show = await add_show(client, titleRomaji="Related Show")
    conn.execute(
        "INSERT INTO show_relation (show_id, related_show_id, created_at)"
        " VALUES (?, ?, '2026-08-08T00:00:00Z')",
        (show["id"], other_show["id"]),
    )
    conn.execute(
        "INSERT INTO show_relation (show_id, related_show_id, created_at)"
        " VALUES (?, ?, '2026-08-08T00:00:00Z')",
        (other_show["id"], show["id"]),
    )
    conn.commit()

    movie_show = await add_show(
        client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="Linked Movie"
    )
    await gql(
        client,
        "mutation($e: ID!, $m: ID!) { setEpisodeMovieLink(episodeId: $e, movieShowId: $m) { id } }",
        {"e": "e-hd0002", "m": movie_show["id"]},
        headers=auth_headers(),
    )

    other_episodic = await add_show(client, titleRomaji="Other Episodic")
    _insert_next_up_episode(
        migrated_db, "e-hd0003", other_episodic["id"], episode=1, state="unwatched"
    )
    await gql(
        client,
        "mutation($e: ID!, $m: ID!) { setEpisodeMovieLink(episodeId: $e, movieShowId: $m) { id } }",
        {"e": "e-hd0003", "m": show["id"]},
        headers=auth_headers(),
    )

    conn.execute(
        "INSERT INTO pending_review"
        " (id, entity_type, entity_id, field, proposed_value_chain, source, created_at)"
        " VALUES ('r-hdtst1', 'show', ?, 'metadata_fetch', '[\"err\"]', 'anilist',"
        " '2026-08-08T00:00:00Z')",
        (show["id"],),
    )
    season_row = conn.execute("SELECT id FROM season WHERE show_id = ?", (show["id"],)).fetchone()
    conn.execute(
        "INSERT INTO pending_review"
        " (id, entity_type, entity_id, field, proposed_value_chain, source, created_at)"
        " VALUES ('r-hdtst2', 'season', ?, 'anilist_push', '[\"err\"]', 'anilist',"
        " '2026-08-08T00:00:00Z')",
        (season_row["id"],),
    )
    conn.commit()

    await _soft_delete_request_and_backdate(client, migrated_db, show["id"])
    result = await gql(
        client,
        "mutation($id: ID!, $t: String!) { confirmHardDelete(showId: $id, retypedTitle: $t) }",
        {"id": show["id"], "t": "Doomed Show"},
        headers=auth_headers(),
    )
    assert result["confirmHardDelete"] is True

    assert conn.execute("SELECT 1 FROM show WHERE id = ?", (show["id"],)).fetchone() is None
    for table, column in [
        ("episode", "show_id"),
        ("watch_event", "show_id"),
        ("season", "show_id"),
        ("show_external_id", "show_id"),
        ("show_service_presence", "show_id"),
        ("episode_numbering_mapping", "show_id"),
        ("status_change", "show_id"),
        ("score_change", "show_id"),
        ("tracked_change", "show_id"),
        ("show_tag", "show_id"),
        ("franchise_member", "show_id"),
        ("next_up_override", "show_id"),
    ]:
        row = conn.execute(f"SELECT 1 FROM {table} WHERE {column} = ?", (show["id"],)).fetchone()
        assert row is None, f"{table} still has a row for the deleted show"

    assert (
        conn.execute(
            "SELECT 1 FROM show_relation WHERE show_id = ? OR related_show_id = ?",
            (show["id"], show["id"]),
        ).fetchone()
        is None
    )
    assert (
        conn.execute("SELECT 1 FROM episode_movie_link WHERE episode_id = 'e-hd0002'").fetchone()
        is None
    )
    other_link = conn.execute(
        "SELECT movie_show_id FROM episode_movie_link WHERE episode_id = 'e-hd0003'"
    ).fetchone()
    assert other_link is not None
    assert other_link["movie_show_id"] is None
    assert (
        conn.execute("SELECT 1 FROM pending_review WHERE id IN ('r-hdtst1', 'r-hdtst2')").fetchone()
        is None
    )
    assert conn.execute("SELECT 1 FROM show WHERE id = ?", (other_show["id"],)).fetchone()
    assert conn.execute("SELECT 1 FROM show WHERE id = ?", (movie_show["id"],)).fetchone()
    assert conn.execute("SELECT 1 FROM show WHERE id = ?", (other_episodic["id"],)).fetchone()
    assert (
        conn.execute("SELECT 1 FROM tag WHERE id = ?", (tag["createTag"]["id"],)).fetchone()
        is not None
    )
    assert conn.execute("SELECT 1 FROM franchise WHERE id = 'f-hdtest'").fetchone() is not None


# --- AniList delete-from-list mirror (write-mirror gap #4, todo.md 2026-08-16) ---
#
# Same "no token configured -> silent no-op" default as the score/status/progress
# push tests above — these explicitly configure one and mock both
# anilist_client.fetch_my_list_entry_id and anilist_client.delete_media_list_entry.


async def test_confirm_hard_delete_removes_every_linked_season_from_anilist(
    client, migrated_db, monkeypatch
):
    config.set_current(_authenticated_config())
    entry_ids_by_media = {111: 5001, 222: 5002}
    lookups, deletes = [], []
    def _entry_id(token, anilist_id, **kw):
        lookups.append(anilist_id)
        return entry_ids_by_media[anilist_id]

    monkeypatch.setattr(anilist_client, "fetch_my_list_entry_id", _entry_id)
    monkeypatch.setattr(
        anilist_client,
        "delete_media_list_entry",
        lambda token, entry_id, **kw: deletes.append(entry_id) or True,
    )
    show = await add_show(client, titleRomaji="Split Cour Show")
    await _link_season_anilist(client, show["id"], 1, 111)
    await _link_season_anilist(client, show["id"], 2, 222)
    await _soft_delete_request_and_backdate(client, migrated_db, show["id"])

    result = await gql(
        client,
        "mutation($id: ID!, $t: String!) { confirmHardDelete(showId: $id, retypedTitle: $t) }",
        {"id": show["id"], "t": "Split Cour Show"},
        headers=auth_headers(),
    )
    assert result["confirmHardDelete"] is True
    assert sorted(lookups) == [111, 222]
    assert sorted(deletes) == [5001, 5002]
    assert db.get_connection().execute(
        "SELECT 1 FROM show WHERE id = ?", (show["id"],)
    ).fetchone() is None


async def test_confirm_hard_delete_aborts_before_purge_on_anilist_failure(
    client, migrated_db, monkeypatch
):
    """Two linked seasons, first delete succeeds, second raises — the show
    must still exist afterward and nothing should have been purged, unlike
    every other push in this file (best-effort, never blocks the local
    write): confirmHardDelete is retry-safe, so it aborts wholesale instead."""
    config.set_current(_authenticated_config())
    calls = []

    def _entry_id(token, anilist_id, **kw):
        return 111 if anilist_id == 111 else 222

    def _delete(token, entry_id, **kw):
        calls.append(entry_id)
        if entry_id == 222:
            raise anilist_client.AniListError("AniList unreachable")
        return True

    monkeypatch.setattr(anilist_client, "fetch_my_list_entry_id", _entry_id)
    monkeypatch.setattr(anilist_client, "delete_media_list_entry", _delete)
    show = await add_show(client, titleRomaji="Partial Failure Show")
    await _link_season_anilist(client, show["id"], 1, 111)
    await _link_season_anilist(client, show["id"], 2, 222)
    await _soft_delete_request_and_backdate(client, migrated_db, show["id"])

    resp = await client.post(
        "/",
        json={
            "query": (
                "mutation($id: ID!, $t: String!) "
                "{ confirmHardDelete(showId: $id, retypedTitle: $t) }"
            ),
            "variables": {"id": show["id"], "t": "Partial Failure Show"},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert len(calls) == 2  # both were attempted; the second is the one that failed
    conn = db.get_connection()
    assert conn.execute("SELECT 1 FROM show WHERE id = ?", (show["id"],)).fetchone() is not None
    remaining = conn.execute(
        "SELECT COUNT(*) AS n FROM season WHERE show_id = ?", (show["id"],)
    ).fetchone()
    assert remaining["n"] == 2


async def test_confirm_hard_delete_skips_season_with_no_anilist_list_entry(
    client, migrated_db, monkeypatch
):
    """fetch_my_list_entry_id returning None (linked on AniList's media id but
    never actually added to the viewer's own list) is a no-op, not an error —
    nothing to delete."""
    config.set_current(_authenticated_config())
    deletes = []
    monkeypatch.setattr(anilist_client, "fetch_my_list_entry_id", lambda *a, **kw: None)
    monkeypatch.setattr(
        anilist_client, "delete_media_list_entry", lambda *a, **kw: deletes.append(True)
    )
    show = await add_show(client, titleRomaji="Never Added Show")
    await _link_season_anilist(client, show["id"], 1, 111)
    await _soft_delete_request_and_backdate(client, migrated_db, show["id"])

    result = await gql(
        client,
        "mutation($id: ID!, $t: String!) { confirmHardDelete(showId: $id, retypedTitle: $t) }",
        {"id": show["id"], "t": "Never Added Show"},
        headers=auth_headers(),
    )
    assert result["confirmHardDelete"] is True
    assert deletes == []


async def test_confirm_hard_delete_no_anilist_call_without_token(client, migrated_db, monkeypatch):
    called = []
    monkeypatch.setattr(
        anilist_client, "fetch_my_list_entry_id", lambda *a, **kw: called.append(True)
    )
    show = await add_show(client, titleRomaji="No Token Show")
    await _link_season_anilist(client, show["id"], 1, 111)
    await _soft_delete_request_and_backdate(client, migrated_db, show["id"])

    result = await gql(
        client,
        "mutation($id: ID!, $t: String!) { confirmHardDelete(showId: $id, retypedTitle: $t) }",
        {"id": show["id"], "t": "No Token Show"},
        headers=auth_headers(),
    )
    assert result["confirmHardDelete"] is True
    assert called == []


# --- AniList rewatch/REPEATING push (write-mirror function set, todo.md 2026-08-16) ---


async def test_mark_season_rewatch_pushes_repeating_status_and_count(client, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    season_id = await _link_season_anilist(client, show["id"], 1, 111)

    data = await gql(
        client,
        "mutation($id: ID!, $n: Int!) { markSeasonRewatch(seasonId: $id, repeatCount: $n) { id } }",
        {"id": season_id, "n": 2},
        headers=auth_headers(),
    )
    assert data["markSeasonRewatch"]["id"] == season_id
    assert calls == [(111, {"status": "REPEATING", "repeat": 2})]


async def test_mark_season_rewatch_no_push_when_unlinked(client, monkeypatch):
    config.set_current(_authenticated_config())
    called = []
    monkeypatch.setattr(
        anilist_client, "save_media_list_entry", lambda *a, **kw: called.append(True)
    )
    show = await add_show(client)
    season_id = await _link_season_anilist(client, show["id"], 1, 111)
    # unlink it again — setSeasonMapping with null anilistId clears the link
    await gql(
        client,
        "mutation($id: ID!, $s: Int!) { setSeasonMapping(showId: $id, seasonNumber: $s) { id } }",
        {"id": show["id"], "s": 1},
        headers=auth_headers(),
    )
    called.clear()

    await gql(
        client,
        "mutation($id: ID!, $n: Int!) { markSeasonRewatch(seasonId: $id, repeatCount: $n) { id } }",
        {"id": season_id, "n": 1},
        headers=auth_headers(),
    )
    assert called == []


async def test_mark_season_rewatch_no_push_without_token(client, monkeypatch):
    called = []
    monkeypatch.setattr(
        anilist_client, "save_media_list_entry", lambda *a, **kw: called.append(True)
    )
    show = await add_show(client)
    season_id = await _link_season_anilist(client, show["id"], 1, 111)

    await gql(
        client,
        "mutation($id: ID!, $n: Int!) { markSeasonRewatch(seasonId: $id, repeatCount: $n) { id } }",
        {"id": season_id, "n": 1},
        headers=auth_headers(),
    )
    assert called == []


# --- season.startedAt / season.completedAt (write-mirror function set, todo.md 2026-08-16) ---
#
# Pure local LCARS capture, no AniList involved — no config.set_current(_authenticated_config())
# needed for any test in this section.


async def _season_dates(client, season_id: str) -> dict:
    data = await gql(
        client,
        "query($id: ID!) { season(id: $id) { startedAt completedAt } }",
        {"id": season_id},
        headers=auth_headers(),
    )
    return data["season"]


def _episode_total(anilist_id: int, total: int) -> None:
    """R2.15a: AniList's episode total for the level's entry — the count is confirmed."""
    conn = db.get_connection()
    conn.execute("UPDATE season SET episode_total = ? WHERE anilist_id = ?", (total, anilist_id))
    conn.commit()


def _series_ended(show_id: str) -> None:
    """R2.15a: a level with no list entry completes by itself only once its count is
    confirmed — here, by its series having ended."""
    conn = db.get_connection()
    conn.execute("UPDATE show SET series_status = 'ended' WHERE id = ?", (show_id,))
    conn.commit()


async def _create_season(client, show_id: str, season_number: int) -> str:
    """No mutation creates a bare, unlinked season row on its own — reuse
    setSeasonMapping with no anilistId/malId, same upsert-creates-the-row
    behavior test_mark_season_rewatch_no_push_when_unlinked already relies
    on to clear a link, used here to establish one in the first place."""
    data = await gql(
        client,
        "mutation($id: ID!, $s: Int!) { setSeasonMapping(showId: $id, seasonNumber: $s) { id } }",
        {"id": show_id, "s": season_number},
        headers=auth_headers(),
    )
    return data["setSeasonMapping"]["id"]


async def test_add_watch_event_sets_started_at_on_first_watch(client, migrated_db):
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"])
    season_id = await _create_season(client, show["id"], 1)
    assert (await _season_dates(client, season_id))["startedAt"] is None

    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 1, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season_id))["startedAt"] == "2026-08-16T09:00:00Z"


async def test_started_at_never_moves_after_the_first_watch(client, migrated_db):
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 3))
    season_id = await _create_season(client, show["id"], 1)
    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 1, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 2, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-17T09:00:00Z"},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season_id))["startedAt"] == "2026-08-16T09:00:00Z"


async def test_mark_season_watched_sets_started_at(client, migrated_db):
    show = await add_show(client)
    # A real past air date — markSeasonWatched only marks aired episodes.
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 3))
    season_id = await _create_season(client, show["id"], 1)
    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          markSeasonWatched(showId: $id, season: 1, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season_id))["startedAt"] == "2026-08-16T09:00:00Z"


async def test_mark_episode_range_watched_sets_started_at(client, migrated_db):
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 6))
    season_id = await _create_season(client, show["id"], 1)
    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          markEpisodeRangeWatched(
            showId: $id, season: 1, fromEpisode: 2, toEpisode: 4, watchedAt: $t
          ) {
            episode
          }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season_id))["startedAt"] == "2026-08-16T09:00:00Z"


async def test_add_watch_event_for_movie_does_not_crash_on_started_at(client):
    """season is None for a movie watch event — _stamp_season_started_at
    must no-op cleanly, not raise."""
    show = await add_show(
        client, mediaShape="MOVIE", titleRomaji="A Standalone Film", primaryTitle="ROMAJI"
    )
    data = await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["addWatchEvent"]["id"] is not None


async def test_set_status_completed_stamps_the_highest_season_only(client, migrated_db):
    show = await add_show(client)
    season1 = await _link_season_anilist(client, show["id"], 1, 111)
    season2 = await _link_season_anilist(client, show["id"], 2, 222)

    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season2))["completedAt"] is not None
    assert (await _season_dates(client, season1))["completedAt"] is None


async def test_set_status_non_completed_does_not_stamp_completed_at(client):
    show = await add_show(client)
    season1 = await _link_season_anilist(client, show["id"], 1, 111)

    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season1))["completedAt"] is None


async def test_completed_at_never_moves_once_set(client):
    show = await add_show(client)
    season1 = await _link_season_anilist(client, show["id"], 1, 111)
    db.get_connection().execute(
        "UPDATE season SET completed_at = '2020-01-01T00:00:00Z' WHERE id = ?", (season1,)
    )
    db.get_connection().commit()

    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season1))["completedAt"] == "2020-01-01T00:00:00Z"


# --- AniList push for startedAt/completedAt (archive/todo.md:1013 — the
# FuzzyDateInput gap the section above's own comment flagged is now closed:
# _push_season_started_at/_push_season_completed_at, anilist_client.py's
# save_media_list_entry extended with started_at/completed_at). Same
# authenticated-config/monkeyed-save_media_list_entry harness as the
# setScore/setStatus push tests further up.


async def test_add_watch_event_pushes_started_at_to_anilist(client, migrated_db, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"])
    await _link_season_anilist(client, show["id"], 1, 111)

    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 1, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    # addWatchEvent also pushes recomputed progress (_push_show_episode_progress,
    # already-wired territory) to the same season — filtered out, this test is
    # only about the started_at push.
    started_at_calls = [c for c in calls if "started_at" in c[1]]
    assert started_at_calls == [(111, {"started_at": "2026-08-16"})]


async def test_started_at_push_does_not_repeat_on_a_later_watch(client, migrated_db, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 3))
    await _link_season_anilist(client, show["id"], 1, 111)
    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 1, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 2, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-17T09:00:00Z"},
        headers=auth_headers(),
    )
    started_at_calls = [c for c in calls if "started_at" in c[1]]
    assert started_at_calls == [(111, {"started_at": "2026-08-16"})]  # not pushed twice


async def test_started_at_no_push_when_season_unlinked(client, migrated_db, monkeypatch):
    config.set_current(_authenticated_config())
    called = []
    monkeypatch.setattr(
        anilist_client, "save_media_list_entry", lambda *a, **kw: called.append(True)
    )
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"])
    await _create_season(client, show["id"], 1)  # no anilistId

    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          addWatchEvent(showId: $id, season: 1, episode: 1, watchedAt: $t) { id }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    assert called == []


async def test_set_status_completed_pushes_completed_at_for_the_highest_linked_season(
    client, migrated_db, monkeypatch
):
    """Mirrors test_set_status_completed_stamps_the_highest_season_only
    above — same highest-season-only scope, now also asserting the push."""
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _link_season_anilist(client, show["id"], 1, 111)
    season2 = await _link_season_anilist(client, show["id"], 2, 222)

    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # setStatus also pushes the status itself to both linked seasons
    # (already-wired territory, own coverage above) — filtered out here.
    completed_at_calls = [c for c in calls if "completed_at" in c[1]]
    assert len(completed_at_calls) == 1
    anilist_id, kw = completed_at_calls[0]
    assert anilist_id == 222
    assert kw["completed_at"] == (await _season_dates(client, season2))["completedAt"][:10]


async def test_forward_auto_complete_pushes_completed_at_to_anilist(
    client, migrated_db, monkeypatch
):
    """The *other* completion trigger — a season completing because its
    own episodes were all watched (_try_complete_season, not setStatus)
    — pushes too, mirroring
    test_last_episode_watched_auto_completes_season_and_show above."""
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    _series_ended(show["id"])
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 4))
    await _link_season_anilist(client, show["id"], 1, 111)
    _episode_total(111, 3)

    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          markEpisodeRangeWatched(
            showId: $id, season: 1, fromEpisode: 1, toEpisode: 2, watchedAt: $t
          ) {
            episode
          }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    # This first watch legitimately pushes progress and started_at (both
    # already-wired/covered territory) — only completed_at must stay absent
    # until the season is actually done.
    assert [c for c in calls if "completed_at" in c[1]] == []  # not complete yet

    await gql(
        client,
        "mutation($id: ID!, $t: DateTime!) {"
        " addWatchEvent(showId: $id, season: 1, episode: 3, watchedAt: $t) { id } }",
        {"id": show["id"], "t": "2026-08-16T10:00:00Z"},
        headers=auth_headers(),
    )
    completed_calls = [c for c in calls if "completed_at" in c[1]]
    assert completed_calls == [(111, {"completed_at": "2026-08-16"})]


# --- bidirectional completion auto-sync (write-mirror, todo.md 2026-08-16) ---
#
# User's own rule, verbatim: "season are marked complete when all episodes are
# watched, same for show, complete when all seasons are marked watched, if a
# new season is added then move back to watching" / skip counts as watched
# for this purpose / a still-airing show gets a warning, not a silent block.


async def _insert_aired_episode_range(
    migrated_db,
    show_id: str,
    season: int,
    episodes: range,
    air_date_utc: str = "2020-01-01T00:00:00Z",
) -> None:
    """Like _insert_episode_range, but with a real *past* air date on every
    episode — required for any completion test: NULL air_date_utc reads as
    "still airing" (_show_is_airing's own predicate), so a plain
    _insert_episode_range episode can never legitimately complete."""
    conn = db.get_connection()
    for n in episodes:
        conn.execute(
            """
            INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, state,
                created_at, updated_at)
            VALUES (?, ?, ?, ?, 'regular', ?, 'unwatched', '2026-08-08T00:00:00Z',
                '2026-08-08T00:00:00Z')
            """,
            (f"e-s{season}e{n:03d}", show_id, season, n, air_date_utc),
        )
    conn.commit()


async def _show_status(client, show_id: str) -> str:
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { status } }",
        {"id": show_id},
        headers=auth_headers(),
    )
    return data["show"]["status"]


async def test_last_episode_watched_auto_completes_season_and_show(client, migrated_db):
    show = await add_show(client)
    _series_ended(show["id"])
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 4))
    season_id = await _create_season(client, show["id"], 1)
    await gql(
        client,
        """
        mutation($id: ID!, $t: DateTime!) {
          markEpisodeRangeWatched(
            showId: $id, season: 1, fromEpisode: 1, toEpisode: 2, watchedAt: $t
          ) {
            episode
          }
        }
        """,
        {"id": show["id"], "t": "2026-08-16T09:00:00Z"},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season_id))["completedAt"] is None
    assert (await _show_status(client, show["id"])) == "WATCHING"  # R2.14

    await gql(
        client,
        "mutation($id: ID!, $t: DateTime!) {"
        " addWatchEvent(showId: $id, season: 1, episode: 3, watchedAt: $t) { id } }",
        {"id": show["id"], "t": "2026-08-16T10:00:00Z"},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season_id))["completedAt"] == "2026-08-16T10:00:00Z"
    assert (await _show_status(client, show["id"])) == "COMPLETED"

    change = db.get_connection().execute(
        "SELECT changed_by, previous_status, new_status FROM status_change"
        " WHERE show_id = ? ORDER BY rowid DESC LIMIT 1",
        (show["id"],),
    ).fetchone()
    assert dict(change) == {
        "changed_by": "auto_complete",
        "previous_status": "watching",
        "new_status": "completed",
    }


async def test_every_episode_watched_completes_even_an_undated_one(client, migrated_db):
    # RULEBOOK R2.15 (phase 4): all episodes of the level watched → completed.
    show = await add_show(client)
    _series_ended(show["id"])
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 3))
    # episode 3 has no air date at all — "still airing" per _show_is_airing
    db.get_connection().execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)"
        " VALUES ('e-s1e003', ?, 1, 3, 'regular', 'unwatched', 'x', 'x')",
        (show["id"],),
    )
    db.get_connection().commit()
    season_id = await _create_season(client, show["id"], 1)

    await gql(
        client,
        "mutation($id: ID!) { markSeasonWatched(showId: $id, season: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # episode 3 (no air date) is untouched by markSeasonWatched's own
    # aired-only guard (2026-08-16) — stays unwatched, not watched.
    ep3 = db.get_connection().execute(
        "SELECT state FROM episode WHERE id = 'e-s1e003'"
    ).fetchone()
    assert ep3["state"] == "unwatched"

    # Mark it watched anyway via addWatchEvent — that mutation deliberately
    # keeps no aired-only guard (an explicit, single-episode action, unlike
    # markSeasonWatched's bulk one) — so every episode in the season really
    # is 'watched' now, isolating _season_still_airing's own contribution
    # rather than a plain still-unwatched-episode outcome.
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 3) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season_id))["completedAt"] is not None
    assert (await _show_status(client, show["id"])) == "COMPLETED"


async def test_multi_season_show_only_completes_once_every_season_is_done(client, migrated_db):
    show = await add_show(client)
    _series_ended(show["id"])
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 3))
    await _insert_aired_episode_range(migrated_db, show["id"], 2, range(1, 3))
    season1 = await _create_season(client, show["id"], 1)
    season2 = await _create_season(client, show["id"], 2)

    await gql(
        client,
        "mutation($id: ID!) { markSeasonWatched(showId: $id, season: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season1))["completedAt"] is not None
    # R2.13 (phase 4): the show follows its last season, still planned.
    assert (await _show_status(client, show["id"])) == "PLANNED"

    await gql(
        client,
        "mutation($id: ID!) { markSeasonWatched(showId: $id, season: 2) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _season_dates(client, season2))["completedAt"] is not None
    assert (await _show_status(client, show["id"])) == "COMPLETED"


async def test_delete_watch_event_does_not_reverse_auto_completion(client, migrated_db):
    """Simplest defensible answer, per design: unwatching one episode of an
    already-completed show doesn't un-stamp completed_at or flip status back
    — same never-moves-once-set posture completed_at already has."""
    show = await add_show(client)
    _series_ended(show["id"])
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 2))
    season_id = await _create_season(client, show["id"], 1)
    added = await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _show_status(client, show["id"])) == "COMPLETED"

    await gql(
        client,
        "mutation($id: ID!) { deleteWatchEvent(watchEventId: $id) }",
        {"id": added["addWatchEvent"]["id"]},
        headers=auth_headers(),
    )
    assert (await _show_status(client, show["id"])) == "COMPLETED"
    assert (await _season_dates(client, season_id))["completedAt"] is not None


async def test_set_status_completed_warns_when_still_airing_without_confirmation(
    client, migrated_db
):
    show = await add_show(client)
    await _create_season(client, show["id"], 1)
    db.get_connection().execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)"
        " VALUES ('e-wrn001', ?, 1, 1, 'regular', 'unwatched', 'x', 'x')",
        (show["id"],),
    )
    db.get_connection().commit()

    resp = await client.post(
        "/",
        json={
            "query": (
                "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }"
            ),
            "variables": {"id": show["id"]},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "confirmed" in body["errors"][0]["message"]
    assert (await _show_status(client, show["id"])) == "PLANNED"  # unchanged


async def test_set_status_completed_confirmed_marks_every_episode(client, migrated_db):
    # RULEBOOK R2.7 (phase 4): a level set completed → all its episodes
    # watched, unaired included (after the R3.4 warning).
    show = await add_show(client)
    await _create_season(client, show["id"], 1)
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 3))  # aired, past
    db.get_connection().execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)"
        " VALUES ('e-noair1', ?, 1, 3, 'regular', 'unwatched', 'x', 'x')",  # no air date
        (show["id"],),
    )
    db.get_connection().commit()

    await gql(
        client,
        "mutation($id: ID!) {"
        " setStatus(showId: $id, status: COMPLETED, confirmed: true) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    conn = db.get_connection()
    ep1 = conn.execute("SELECT state FROM episode WHERE id = 'e-s1e001'").fetchone()
    ep2 = conn.execute("SELECT state FROM episode WHERE id = 'e-s1e002'").fetchone()
    assert ep1["state"] == "watched"
    assert ep2["state"] == "watched"
    assert conn.execute("SELECT state FROM episode WHERE id = 'e-noair1'").fetchone()["state"] == (
        "watched"
    )


async def test_bulk_mark_all_aired_stamps_started_at_locally_but_does_not_push_it(
    client, migrated_db, monkeypatch
):
    """setStatus(COMPLETED)'s reverse-direction bulk-mark path
    (_bulk_mark_all_aired_episodes_watched) uses a synthesized "now" as
    started_at, not a real historical watch date — pushing that to
    AniList would silently overwrite a genuine startedAt there with
    today's date. LCARS still captures its own local value either way;
    only the AniList push is suppressed (`push=False`).

    Two linked seasons, deliberately — the real risk this guards is
    setStatus's own completion loop pushing a *second* season's
    completed_at (season 1's, via _try_complete_season, run right after
    this bulk-mark) as well as the highest season's own (via
    _stamp_completed_at_if_highest_season, run before it): unlike
    started_at, completed_at genuinely is "now" here (see
    _bulk_mark_all_aired_episodes_watched's own docstring for why that's
    not the same kind of guess), so both of those pushes are expected —
    only started_at must stay silent, for either season."""
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 2))
    await _insert_aired_episode_range(migrated_db, show["id"], 2, range(1, 2))
    season1 = await _link_season_anilist(client, show["id"], 1, 111)
    season2 = await _link_season_anilist(client, show["id"], 2, 222)

    await gql(
        client,
        "mutation($id: ID!) {"
        " setStatus(showId: $id, status: COMPLETED, confirmed: true) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # R2.13a (phase 4): the show's status goes on its last season only.
    assert (await _season_dates(client, season1))["startedAt"] is None
    assert (await _season_dates(client, season2))["startedAt"] is not None
    # started_at is never pushed from a synthesized "now"...
    assert [c for c in calls if "started_at" in c[1]] == []
    # ...completed_at is (it really is now).
    completed_at_ids = {c[0] for c in calls if "completed_at" in c[1]}
    assert completed_at_ids == {222}


async def test_set_season_mapping_new_season_reopens_a_completed_show(client, migrated_db):
    show = await add_show(client)
    await _create_season(client, show["id"], 1)  # season 1 must exist first (2.2 gap validation)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _show_status(client, show["id"])) == "COMPLETED"

    await _create_season(client, show["id"], 2)  # a genuinely new season row
    assert (await _show_status(client, show["id"])) == "PLANNED"  # R2.17

    change = db.get_connection().execute(
        "SELECT previous_status, new_status FROM status_change"
        " WHERE show_id = ? ORDER BY rowid DESC LIMIT 1",
        (show["id"],),
    ).fetchone()
    assert dict(change) == {"previous_status": "completed", "new_status": "planned"}


async def test_set_season_mapping_update_of_existing_season_does_not_reopen(client, migrated_db):
    show = await add_show(client)
    await _create_season(client, show["id"], 1)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _show_status(client, show["id"])) == "COMPLETED"

    await gql(
        client,
        "mutation($id: ID!, $s: Int!, $a: Int!) {"
        " setSeasonMapping(showId: $id, seasonNumber: $s, anilistId: $a) { id } }",
        {"id": show["id"], "s": 1, "a": 999},
        headers=auth_headers(),
    )
    assert (await _show_status(client, show["id"])) == "COMPLETED"  # unchanged — not a new season


async def test_set_season_mapping_gap_validation_rejects_missing_predecessors(
    client, migrated_db
):
    """2.2 — adding season N without seasons 1..N-1 errors."""
    show = await add_show(client)
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!, $s: Int!) {"
            " setSeasonMapping(showId: $id, seasonNumber: $s) { id } }",
            "variables": {"id": show["id"], "s": 3},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "Cannot add Season 3" in body["errors"][0]["message"]
    assert "Seasons 1, 2 do not exist" in body["errors"][0]["message"]


async def test_set_season_mapping_gap_validation_allows_season_1(client, migrated_db):
    """Season 1 never has predecessors to check."""
    show = await add_show(client)
    data = await gql(
        client,
        "mutation($id: ID!, $s: Int!) {"
        " setSeasonMapping(showId: $id, seasonNumber: $s) { id } }",
        {"id": show["id"], "s": 1},
        headers=auth_headers(),
    )
    assert data["setSeasonMapping"]["id"]


async def test_set_season_mapping_inherits_dropped_status(client, migrated_db):
    """W7: new season on a dropped show inherits 'dropped', not 'planned'."""
    show = await add_show(client)
    await _create_season(client, show["id"], 1)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: DROPPED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _show_status(client, show["id"])) == "DROPPED"

    data = await gql(
        client,
        "mutation($id: ID!, $s: Int!) {"
        " setSeasonMapping(showId: $id, seasonNumber: $s) { id status } }",
        {"id": show["id"], "s": 2},
        headers=auth_headers(),
    )
    assert data["setSeasonMapping"]["status"] == "DROPPED"


async def test_set_season_status_completion_guard_blocks_airing_season(
    client, migrated_db
):
    """2.3 — setting COMPLETED on a still-airing season requires
    confirmed: true."""
    show = await add_show(client)
    season_id = await _create_season(client, show["id"], 1)
    # Insert an unaired episode (air date in the future)
    db.get_connection().execute(
        "INSERT INTO episode"
        " (id, show_id, season, episode, kind, state, air_date_utc,"
        "  created_at, updated_at)"
        " VALUES (?, ?, 1, 1, 'regular', 'unwatched', '2099-01-01T00:00:00Z',"
        "  '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        ("e-futr01", show["id"]),
    )
    db.get_connection().commit()
    # Without confirmed: should fail
    resp = await client.post(
        "/",
        json={
            "query": "mutation($sid: ID!) {"
            " setSeasonStatus(seasonId: $sid, status: COMPLETED) { id } }",
            "variables": {"sid": season_id},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "unaired" in body["errors"][0]["message"]  # R3.4 warning (phase 4)
    assert "confirmed: true" in body["errors"][0]["message"]
    # With confirmed: true — should succeed
    data = await gql(
        client,
        "mutation($sid: ID!) {"
        " setSeasonStatus(seasonId: $sid, status: COMPLETED, confirmed: true)"
        " { id status } }",
        {"sid": season_id},
        headers=auth_headers(),
    )
    assert data["setSeasonStatus"]["status"] == "COMPLETED"


async def test_season_set_completed_marks_its_aired_unwatched_episodes_watched(
    client, migrated_db
):
    """2026-09-20 fix, live-caught: `setSeasonStatus`'s own completion guard
    (`_season_still_airing`) only blocks a *future/undated* episode — it has
    no opinion on an episode that has already aired and simply hasn't been
    watched yet, so marking a season COMPLETED there was never blocked. That
    season status then fed straight into `_compute_show_status`'s Rule 2
    (highest season's status governs), deriving show.status='completed' with
    a real programming gap still sitting there — and worse, that triggers
    `_bulk_mark_all_aired_episodes_watched`, fabricating a watch_event for an
    episode nobody watched. Confirmed live via anilist_reconcile/
    mal_reconcile repeatedly writing exactly this "completed" over a real
    gap for two shows in production."""
    show = await add_show(client)
    season_id = await _create_season(client, show["id"], 1)
    # A real, already-aired, unwatched episode — not future/undated, so
    # _season_still_airing (setSeasonStatus's own guard) does not object.
    db.get_connection().execute(
        "INSERT INTO episode"
        " (id, show_id, season, episode, kind, state, air_date_utc,"
        "  created_at, updated_at)"
        " VALUES (?, ?, 1, 1, 'regular', 'unwatched', '2020-01-01T00:00:00Z',"
        "  '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        ("e-air001", show["id"]),
    )
    db.get_connection().commit()

    data = await gql(
        client,
        "mutation($sid: ID!) {"
        " setSeasonStatus(seasonId: $sid, status: COMPLETED) { id status } }",
        {"sid": season_id},
        headers=auth_headers(),
    )
    # The season's own status is exactly what was asked for — reconcile
    # jobs are supposed to mirror the remote at this level.
    assert data["setSeasonStatus"]["status"] == "COMPLETED"

    # Phase 4, RULEBOOK R2.7: you set it completed, so every episode of the
    # season is watched and the show follows its last season (R2.13).
    # (A list flipping a season to completed by itself is guarded in
    # watch_reconcile instead.)
    assert (await _show_status(client, show["id"])) == "COMPLETED"
    assert (
        db.get_connection()
        .execute("SELECT state FROM episode WHERE id = 'e-air001'")
        .fetchone()["state"]
        == "watched"
    )


async def test_reconcile_watch_progress_is_a_no_op_right_after_auto_completing(
    client, migrated_db, monkeypatch
):
    """Advisor-flagged feedback loop: auto-complete pushes COMPLETED (and
    the real progress high-water mark) to AniList; B.5.3's poll reads both
    back via reconcile_watch_progress. Confirms that round-trip is a genuine
    no-op when LCARS and AniList already agree — not a hypothetical."""
    config.set_current(_authenticated_config())
    monkeypatch.setattr(anilist_client, "save_media_list_entry", lambda *a, **kw: {"id": 1})
    show = await add_show(client)
    _series_ended(show["id"])
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 3))
    await _link_season_anilist(client, show["id"], 1, 777)
    _episode_total(777, 2)

    await gql(
        client,
        "mutation($id: ID!) { markSeasonWatched(showId: $id, season: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert (await _show_status(client, show["id"])) == "COMPLETED"

    monkeypatch.setattr(
        anilist_client,
        "fetch_my_anime_list",
        lambda token: [
            {"anilist_id": 777, "status": "COMPLETED", "progress": 2, "format": "TV", "title": "x"}
        ],
    )
    data = await gql(client, RECONCILE_WATCH_PROGRESS, headers=auth_headers())
    assert data["reconcileWatchProgress"]["showsStatusUpdated"] == 0
    assert data["reconcileWatchProgress"]["episodesBackfilled"] == 0


# --- data export/import (§6.12, A.15) ----------------------------------------
#
# The actual data-movement logic (24-table round trip, dependency ordering,
# generated-column exclusion, rollback-on-failure) is covered thoroughly in
# tests/test_export_import.py against two real separate databases — this
# file only confirms exportData/importData are wired correctly through
# GraphQL itself (string in/out, error wrapping).


async def test_export_data_returns_valid_json_with_all_tables(client):
    await add_show(client, titleRomaji="Exportable Show")
    data = await gql(client, "{ exportData }", headers=auth_headers())
    payload = json.loads(data["exportData"])
    assert payload["schema_version"] == export_import.SCHEMA_VERSION
    assert set(payload["tables"]) == set(export_import.EXPORT_IMPORT_TABLES)
    assert len(payload["tables"]["show"]) == 1


async def test_import_data_rejects_schema_version_mismatch(client):
    bad_export = json.dumps({"schema_version": 999, "tables": {}})
    resp = await client.post(
        "/",
        json={
            "query": "mutation($j: String!) { importData(json: $j) { schemaVersion } }",
            "variables": {"j": bad_export},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "schema_version mismatch" in body["errors"][0]["message"]


async def test_set_tracked_records_history(client):
    show = await add_show(client)
    data = await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["setTracked"]["tracked"] is False

    history = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            trackedHistory {
              edges { node { previousTracked newTracked show { id } } }
            }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    entries = history["show"]["trackedHistory"]["edges"]
    assert len(entries) == 1
    assert entries[0]["node"]["previousTracked"] is True
    assert entries[0]["node"]["newTracked"] is False
    # TrackedChange.show found unbound in the same audit pass as StatusChange.show.
    assert entries[0]["node"]["show"]["id"] == show["id"]


async def test_set_tracking_space_reclassifies_the_show(client):
    # 2026-08-18 — the real gap "The Frontier Lord Begins with Zero
    # Subjects" hit: trackingSpace used to be set-once at creation, no
    # mutation existed to correct a wrong initial classification.
    show = await add_show(client, trackingSpace="TV")
    data = await gql(
        client,
        "mutation($id: ID!) { setTrackingSpace(showId: $id, trackingSpace: ANIME)"
        " { id trackingSpace } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["setTrackingSpace"]["trackingSpace"] == "ANIME"

    # Persisted, not just returned in the mutation's own response.
    confirm = await gql(
        client,
        "query($id: ID!) { show(id: $id) { trackingSpace } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert confirm["show"]["trackingSpace"] == "ANIME"


async def test_set_tracking_space_rejects_unknown_show(client):
    resp = await client.post(
        "/",
        json={
            "query": (
                'mutation { setTrackingSpace(showId: "s-nope000", trackingSpace: ANIME)'
                " { id } }"
            ),
        },
        headers=auth_headers(),
    )
    assert "no such show" in resp.text


# --- B.21 — auto-unmonitor-on-drop -------------------------------------------


async def test_set_tracked_false_unmonitors_in_sonarr_at_both_levels(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    seasons = [
        {"seasonNumber": 1, "monitored": True},
        {"seasonNumber": 2, "monitored": True},
    ]
    fake = _FakeSonarrClient(series={"id": 4, "monitored": True, "seasons": seasons})
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    update_calls = [c for c in fake.calls if c[0] == "update_series"]
    assert len(update_calls) == 1
    updated_series = update_calls[0][1]
    assert updated_series["monitored"] is False
    assert all(s["monitored"] is False for s in updated_series["seasons"])


async def test_soft_delete_show_unmonitors_in_sonarr(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    fake = _FakeSonarrClient(series={"id": 4, "monitored": True, "seasons": []})
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    await gql(
        client,
        "mutation($id: ID!) { softDeleteShow(showId: $id) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    update_calls = [c for c in fake.calls if c[0] == "update_series"]
    assert len(update_calls) == 1
    assert update_calls[0][1]["monitored"] is False


@pytest.mark.parametrize("status", ["PAUSED", "DROPPED"])
async def test_set_status_paused_or_dropped_unmonitors_in_sonarr(client, monkeypatch, status):
    """Phase 6 (R5.8): the status goes on the last season (R2.13a), which is
    unmonitored in Sonarr with every later one — not the whole series."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client)
    await _create_season(client, show["id"], 1)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    seasons = [{"seasonNumber": 1, "monitored": True}]
    fake = _FakeSonarrClient(series={"id": 4, "monitored": True, "seasons": seasons})
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        "mutation($id: ID!, $s: ShowStatus!) { setStatus(showId: $id, status: $s) { status } }",
        {"id": show["id"], "s": status},
        headers=auth_headers(),
    )
    assert data["setStatus"]["status"] == status
    update_calls = [c for c in fake.calls if c[0] == "update_series"]
    assert len(update_calls) == 1
    assert all(s["monitored"] is False for s in update_calls[0][1]["seasons"])


async def test_set_status_watching_does_not_unmonitor(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    fake = _FakeSonarrClient(series={"id": 4, "monitored": True, "seasons": []})
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert fake.calls == []


async def test_set_tracked_false_unmonitors_in_radarr(client, monkeypatch):
    config.set_current(config.Config(radarr_url="http://radarr:7878", radarr_api_key="key"))
    show = await add_show(client, mediaShape="MOVIE", titleRomaji="A Movie", primaryTitle="ROMAJI")
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID,
        {"id": show["id"], "externalId": "9323", "url": "https://themoviedb.org/x"},
        headers=auth_headers(),
    )
    fake = _FakeRadarrClient(movie={"id": 4, "monitored": True})
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)

    await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    update_calls = [c for c in fake.calls if c[0] == "update_movie"]
    assert len(update_calls) == 1
    assert update_calls[0][1]["monitored"] is False


async def test_set_tracked_false_does_not_re_put_on_a_repeat_call(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    fake = _FakeSonarrClient(series={"id": 4, "monitored": True, "seasons": []})
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    for _ in range(2):
        await gql(
            client,
            "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { tracked } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    assert len([c for c in fake.calls if c[0] == "update_series"]) == 1


async def test_set_tracked_true_does_not_remonitor(client, monkeypatch):
    """setTracked(true) deliberately does not re-monitor — a separate,
    explicit decision, not inferred from re-tracking."""
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    fake = _FakeSonarrClient(series={"id": 4, "monitored": False, "seasons": []})
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: true) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert fake.calls == []


async def test_set_tracked_false_unmonitor_failure_is_best_effort(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    fake = _FakeSonarrClient(
        series={"id": 4, "monitored": True, "seasons": []},
        error=sonarr_client.SonarrError("boom"),
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["setTracked"]["tracked"] is False  # the drop itself still succeeded

    reviews = await _pending_reviews_for(client, show["id"])
    unmonitor_reviews = [r for r in reviews if r["field"] == "sonarr_unmonitor"]
    assert len(unmonitor_reviews) == 1
    assert unmonitor_reviews[0]["source"] == "sonarr"


async def test_set_tracked_false_no_arr_call_when_not_linked(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show_without_tvdb(client)
    called = []
    monkeypatch.setattr(
        sonarr_client, "SonarrClient", lambda *a, **kw: called.append(True) or _FakeSonarrClient()
    )

    await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert called == []


async def test_set_tracked_false_no_arr_call_when_not_configured(client, monkeypatch):
    show = await add_show(client)
    await gql(
        client,
        LINK_SHOW_EXTERNAL_ID_TVDB,
        {"id": show["id"], "externalId": "421855", "url": "https://thetvdb.com/x"},
        headers=auth_headers(),
    )
    called = []
    monkeypatch.setattr(
        sonarr_client, "SonarrClient", lambda *a, **kw: called.append(True) or _FakeSonarrClient()
    )

    await gql(
        client,
        "mutation($id: ID!) { setTracked(showId: $id, tracked: false) { tracked } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert called == []


async def test_score_history_includes_show(client):
    show = await add_show(client)
    await gql(
        client,
        "mutation($id: ID!) { setScore(showId: $id, score: 15) { score } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    history = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { scoreHistory { edges { node { newScore show { id } } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    entries = history["show"]["scoreHistory"]["edges"]
    assert len(entries) == 1
    assert entries[0]["node"]["newScore"] == 15
    # ScoreChange.show found unbound in the same audit pass as StatusChange.show.
    assert entries[0]["node"]["show"]["id"] == show["id"]


# --- addWatchEvent ---------------------------------------------------


async def _insert_episode(
    migrated_db: Path, show_id: str, episode_id: str = "e-tst001", kind: str = "regular"
) -> str:
    """No direct "add one episode" mutation exists (A.8's on-demand
    fetch populates episodes from Sonarr, not a manual single-episode
    mutation) — insert directly for this test's purposes."""
    conn = db.get_connection()
    conn.execute(
        """
        INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)
        VALUES (
            ?, ?, 1, 1, ?, 'unwatched',
            '2026-08-08T00:00:00Z', '2026-08-08T00:00:00Z'
        )
        """,
        (episode_id, show_id, kind),
    )
    conn.commit()
    return episode_id


async def test_add_watch_event_marks_episode_watched(client, migrated_db):
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"])

    data = await gql(
        client,
        """
        mutation($id: ID!) {
          addWatchEvent(showId: $id, season: 1, episode: 1) { id season episode }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["addWatchEvent"]["season"] == 1

    episode_state = (
        db.get_connection().execute("SELECT state FROM episode WHERE id = 'e-tst001'").fetchone()
    )
    assert episode_state["state"] == "watched"


async def test_add_watch_event_for_movie_has_null_season_episode(client):
    show = await add_show(
        client, mediaShape="MOVIE", titleRomaji="A Standalone Film", primaryTitle="ROMAJI"
    )
    data = await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id) { id season episode } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["addWatchEvent"]["season"] is None
    assert data["addWatchEvent"]["episode"] is None


async def _insert_episode_range(migrated_db: Path, show_id: str, season: int, episodes: range):
    conn = db.get_connection()
    for n in episodes:
        conn.execute(
            """
            INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)
            VALUES (
                ?, ?, ?, ?, 'regular', 'unwatched',
                '2026-08-08T00:00:00Z', '2026-08-08T00:00:00Z'
            )
            """,
            (f"e-s{season}e{n:03d}", show_id, season, n),
        )
    conn.commit()


async def test_delete_watch_event_reverts_episode_state_when_last_one(client, migrated_db):
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"])
    added = await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    watch_event_id = added["addWatchEvent"]["id"]

    result = await gql(
        client,
        "mutation($id: ID!) { deleteWatchEvent(watchEventId: $id) }",
        {"id": watch_event_id},
        headers=auth_headers(),
    )
    assert result["deleteWatchEvent"] is True

    episode_state = (
        db.get_connection().execute("SELECT state FROM episode WHERE id = 'e-tst001'").fetchone()
    )
    assert episode_state["state"] == "unwatched"


async def test_delete_watch_event_keeps_state_watched_if_rewatch_remains(client, migrated_db):
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"])
    first = await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    await gql(
        client,
        "mutation($id: ID!) { deleteWatchEvent(watchEventId: $id) }",
        {"id": first["addWatchEvent"]["id"]},
        headers=auth_headers(),
    )

    episode_state = (
        db.get_connection().execute("SELECT state FROM episode WHERE id = 'e-tst001'").fetchone()
    )
    assert episode_state["state"] == "watched"


@pytest.mark.parametrize("before, platform, after, by", [
    ("PLANNED", None, "COMPLETED", "auto_complete"),
    ("WATCHING", "jellyfin", "COMPLETED", "jellyfin"),
    ("SKIPPED", None, "SKIPPED", None),
    ("COMPLETED", None, "COMPLETED", None),
])
async def test_a_film_watched_to_the_end_is_completed(client, before, platform, after, by):
    film = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="A Film")
    conn = db.get_connection()
    conn.execute("UPDATE show SET status = ? WHERE id = ?", (before.lower(), film["id"]))
    conn.execute("DELETE FROM status_change WHERE show_id = ?", (film["id"],))
    conn.commit()
    await gql(client, "mutation($id: ID!, $p: String) { addWatchEvent(showId: $id, platform: $p)"
              " { id } }", {"id": film["id"], "p": platform}, headers=auth_headers())
    data = await gql(client, "query($id: ID!) { show(id: $id) { status } }", {"id": film["id"]},
                     headers=auth_headers())
    assert data["show"]["status"] == after
    changes = conn.execute("SELECT new_status, changed_by FROM status_change WHERE show_id = ?",
                           (film["id"],)).fetchall()
    assert [tuple(c) for c in changes] == ([("completed", by)] if by else [])


async def test_delete_watch_event_for_movie_has_no_episode_to_revert(client):
    show = await add_show(
        client, mediaShape="MOVIE", titleRomaji="A Standalone Film", primaryTitle="ROMAJI"
    )
    added = await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    result = await gql(
        client,
        "mutation($id: ID!) { deleteWatchEvent(watchEventId: $id) }",
        {"id": added["addWatchEvent"]["id"]},
        headers=auth_headers(),
    )
    assert result["deleteWatchEvent"] is True


async def test_mark_season_watched_creates_one_watch_event_per_episode(client, migrated_db):
    show = await add_show(client)
    # A real past air date on every episode — 2026-08-16, markSeasonWatched
    # only marks episodes that have actually aired.
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 4))

    data = await gql(
        client,
        """
        mutation($id: ID!) {
          markSeasonWatched(showId: $id, season: 1) { season episode }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    watched = sorted(e["episode"] for e in data["markSeasonWatched"])
    assert watched == [1, 2, 3]

    states = (
        db.get_connection()
        .execute("SELECT state FROM episode WHERE show_id = ? AND season = 1", (show["id"],))
        .fetchall()
    )
    assert all(s["state"] == "watched" for s in states)


async def test_mark_episode_range_watched(client, migrated_db):
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 6))

    data = await gql(
        client,
        """
        mutation($id: ID!) {
          markEpisodeRangeWatched(showId: $id, season: 1, fromEpisode: 2, toEpisode: 4) {
            episode
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    watched = sorted(e["episode"] for e in data["markEpisodeRangeWatched"])
    assert watched == [2, 3, 4]

    rows = (
        db.get_connection()
        .execute(
            "SELECT episode, state FROM episode WHERE show_id = ? AND season = 1", (show["id"],)
        )
        .fetchall()
    )
    states = {row["episode"]: row["state"] for row in rows}
    assert states == {1: "unwatched", 2: "watched", 3: "watched", 4: "watched", 5: "unwatched"}


# --- AniList episode-progress push (write-mirror gaps #2/#3, todo.md 2026-08-15/16) -----
#
# Same "no token configured -> silent no-op" default as the score/status push tests
# further up — these explicitly configure one and mock anilist_client.save_media_list_entry.


async def test_add_watch_event_pushes_contiguous_progress(client, migrated_db, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 6))
    await _link_season_anilist(client, show["id"], 1, 111)
    calls.clear()  # setSeasonMapping's own resolve pass doesn't push; clear defensively anyway

    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # This is also the season's first-ever watch, so it pushes started_at too
    # (own dedicated coverage above) — filtered out, this test is progress-only.
    progress_calls = [c for c in calls if "progress" in c[1]]
    assert progress_calls == [(111, {"progress": 1})]


async def test_progress_push_reports_furthest_watched_even_with_a_gap(
    client, migrated_db, monkeypatch
):
    """Episodes 1 and 3 watched, 2 still unwatched — AniList's progress
    reports 3 (the furthest watched episode, matching AniList's own
    data model, which has no way to represent the gap at all), not 1.
    User's own explicit call, 2026-08-16, after confirming AniList has
    no per-episode field to lose fidelity to — see
    _compute_season_episode_progress's own docstring for the accepted
    read-back trade-off."""
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 4))
    await _link_season_anilist(client, show["id"], 1, 111)
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    calls.clear()

    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 3) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert calls == [(111, {"progress": 3})]


async def test_delete_watch_event_pushes_reduced_progress(client, migrated_db, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 3))
    await _link_season_anilist(client, show["id"], 1, 111)
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    second = await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 2) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    calls.clear()

    await gql(
        client,
        "mutation($id: ID!) { deleteWatchEvent(watchEventId: $id) }",
        {"id": second["addWatchEvent"]["id"]},
        headers=auth_headers(),
    )
    assert calls == [(111, {"progress": 1})]


async def test_mark_episode_range_watched_pushes_progress(client, migrated_db, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    show = await add_show(client)
    await _insert_episode_range(migrated_db, show["id"], season=1, episodes=range(1, 6))
    await _link_season_anilist(client, show["id"], 1, 111)
    calls.clear()

    await gql(
        client,
        """
        mutation($id: ID!) {
          markEpisodeRangeWatched(showId: $id, season: 1, fromEpisode: 1, toEpisode: 3) {
            episode
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # Also the season's first-ever watch, so started_at gets pushed too (own
    # dedicated coverage above) — filtered out, this test is progress-only.
    progress_calls = [c for c in calls if "progress" in c[1]]
    assert progress_calls == [(111, {"progress": 3})]


async def test_add_watch_event_no_push_for_unlinked_season(client, migrated_db, monkeypatch):
    config.set_current(_authenticated_config())
    called = []
    monkeypatch.setattr(
        anilist_client, "save_media_list_entry", lambda *a, **kw: called.append(True)
    )
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"])  # season 1 never linked to AniList

    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert called == []


async def test_add_show_pushes_status_at_creation(client, monkeypatch):
    config.set_current(_authenticated_config())
    calls = []
    monkeypatch.setattr(
        anilist_client,
        "save_media_list_entry",
        lambda token, anilist_id, **kw: calls.append((anilist_id, kw)),
    )
    # The `client` fixture stubs fetch_media to a no-op (None) by default, so
    # the inline A.8 fetch would never attach season 1's own anilist_id —
    # override it here, same pattern the on-demand-fetch test section uses.
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    show = await add_show(client, anilistId=999)
    assert show["status"] == "PLANNED"  # LCARS's own enum value
    assert calls == [(999, {"status": "PLANNING", "progress": 0})]  # phase 7: per season


async def test_add_show_no_status_push_without_anilist_link(client, monkeypatch):
    config.set_current(_authenticated_config())
    called = []
    monkeypatch.setattr(
        anilist_client, "save_media_list_entry", lambda *a, **kw: called.append(True)
    )
    await add_show(client)  # no anilistId at all
    assert called == []


# --- episode field overrides (§5.2) -----------------------------------------


async def test_set_episode_air_date_records_history(client, migrated_db):
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])

    data = await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeAirDate(episodeId: $id, airDateUtc: "2026-09-01T12:00:00Z") {
            airDateUtc airDateSource
          }
        }
        """,
        {"id": episode_id},
        headers=auth_headers("captains_log"),
    )
    assert data["setEpisodeAirDate"]["airDateUtc"] == "2026-09-01T12:00:00Z"
    assert data["setEpisodeAirDate"]["airDateSource"] == "MANUAL"

    history = await gql(
        client,
        """
        query($id: ID!) {
          episode(id: $id) {
            airDateHistory {
              edges { node { newAirDateUtc newSource changedBy episode { id } } }
            }
          }
        }
        """,
        {"id": episode_id},
        headers=auth_headers(),
    )
    entries = history["episode"]["airDateHistory"]["edges"]
    assert len(entries) == 1
    assert entries[0]["node"]["newAirDateUtc"] == "2026-09-01T12:00:00Z"
    assert entries[0]["node"]["newSource"] == "MANUAL"
    assert entries[0]["node"]["changedBy"] == "captains_log"
    # AirDateChange.episode found unbound in the same audit pass as
    # StatusChange.show (Query.episode was needed to even reach it here).
    assert entries[0]["node"]["episode"]["id"] == episode_id


async def test_set_episode_air_date_requires_client_header(client, migrated_db):
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])
    resp = await client.post(
        "/",
        json={
            "query": (
                "mutation($id: ID!) { setEpisodeAirDate(episodeId: $id, "
                'airDateUtc: "2026-09-01T12:00:00Z") { id } }'
            ),
            "variables": {"id": episode_id},
        },
        headers=auth_headers(client_name=None),
    )
    assert "errors" in resp.json()


# --- setEpisodeNumber (archive/todo.md:1209, 2026-08-25) --------------------


async def test_set_episode_number_updates_season_and_episode(client, migrated_db):
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])  # season 1, episode 1
    data = await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeNumber(episodeId: $id, season: 1, episode: 6) { season episode }
        }
        """,
        {"id": episode_id},
        headers=auth_headers(),
    )
    assert data["setEpisodeNumber"] == {"season": 1, "episode": 6}


async def test_set_episode_number_is_a_no_op_when_unchanged(client, migrated_db):
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])  # season 1, episode 1
    data = await gql(
        client,
        "mutation($id: ID!) { setEpisodeNumber(episodeId: $id, season: 1, episode: 1)"
        " { season episode } }",
        {"id": episode_id},
        headers=auth_headers(),
    )
    assert data["setEpisodeNumber"] == {"season": 1, "episode": 1}


async def test_set_episode_number_rejects_a_conflicting_slot(client, migrated_db):
    show = await add_show(client)
    await _insert_episode(migrated_db, show["id"], episode_id="e-tst001")
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)"
        " VALUES ('e-tst002', ?, 1, 2, 'regular', 'unwatched', 'x', 'x')",
        (show["id"],),
    )
    conn.commit()

    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { setEpisodeNumber(episodeId: $id, season: 1, episode: 2)"
            " { id } }",
            "variables": {"id": "e-tst001"},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "already occupied by episode e-tst002" in body["errors"][0]["message"]
    # Refused, not silently swapped — e-tst001 stays exactly where it was.
    row = conn.execute("SELECT season, episode FROM episode WHERE id = 'e-tst001'").fetchone()
    assert (row["season"], row["episode"]) == (1, 1)


async def test_set_episode_number_repoints_an_existing_watch_event(client, migrated_db):
    """The composite watch_event FK (show_id, season, episode) — §5.3 —
    is the exact reason PRAGMA defer_foreign_keys is needed in the
    resolver: this must not raise, and the watch_event must end up
    pointing at the new slot, not orphaned at the old one."""
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])  # season 1, episode 1
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    await gql(
        client,
        "mutation($id: ID!) { setEpisodeNumber(episodeId: $id, season: 1, episode: 6)"
        " { season episode } }",
        {"id": episode_id},
        headers=auth_headers(),
    )

    conn = db.get_connection()
    events = conn.execute(
        "SELECT season, episode FROM watch_event WHERE show_id = ?", (show["id"],)
    ).fetchall()
    assert [(e["season"], e["episode"]) for e in events] == [(1, 6)]


async def test_set_episode_number_leaves_season_entity_unmatched_with_no_season_row(
    client, migrated_db
):
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])  # season 1, episode 1
    data = await gql(
        client,
        "mutation($id: ID!) { setEpisodeNumber(episodeId: $id, season: 2, episode: 1)"
        " { seasonEntity { id } } }",
        {"id": episode_id},
        headers=auth_headers(),
    )
    assert data["setEpisodeNumber"]["seasonEntity"] is None


async def test_set_episode_number_matches_an_existing_season_row(client, migrated_db):
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])  # season 1, episode 1
    await _create_season(client, show["id"], 1)  # season 1 must exist first (2.2 gap validation)
    season2_id = await gql(
        client,
        "mutation($id: ID!, $s: Int!) { setSeasonMapping(showId: $id, seasonNumber: $s) { id } }",
        {"id": show["id"], "s": 2},
        headers=auth_headers(),
    )
    season2_id = season2_id["setSeasonMapping"]["id"]

    data = await gql(
        client,
        "mutation($id: ID!) { setEpisodeNumber(episodeId: $id, season: 2, episode: 1)"
        " { seasonEntity { id } } }",
        {"id": episode_id},
        headers=auth_headers(),
    )
    assert data["setEpisodeNumber"]["seasonEntity"]["id"] == season2_id


async def test_set_episode_number_rejects_unknown_episode(client):
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { setEpisodeNumber(episodeId: $id, season: 1, episode: 1)"
            " { id } }",
            "variables": {"id": "e-nope001"},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "no such episode" in body["errors"][0]["message"]


async def test_set_episode_runtime_override(client, migrated_db):
    show = await add_show(client)
    episode_id = await _insert_episode(migrated_db, show["id"])
    data = await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeRuntimeOverride(episodeId: $id, runtimeMinutes: 45) { runtimeMinutes }
        }
        """,
        {"id": episode_id},
        headers=auth_headers(),
    )
    assert data["setEpisodeRuntimeOverride"]["runtimeMinutes"] == 45


# --- external link management (§5.4) ----------------------------------------


LINK_SHOW_EXTERNAL_ID = """
    mutation($id: ID!, $externalId: String!, $url: String!) {
      linkShowExternalId(showId: $id, service: "tmdb", externalId: $externalId, url: $url) {
        service externalId url
      }
    }
"""

LINK_SHOW_EXTERNAL_ID_TVDB = """
    mutation($id: ID!, $externalId: String!, $url: String!) {
      linkShowExternalId(showId: $id, service: "tvdb", externalId: $externalId, url: $url) {
        service externalId url
      }
    }
"""


async def test_link_and_unlink_show_external_id(client):
    show = await add_show_without_tvdb(client)

    linked = await gql(
        client,
        LINK_SHOW_EXTERNAL_ID,
        {"id": show["id"], "externalId": "999", "url": "https://example/999"},
        headers=auth_headers(),
    )
    assert linked["linkShowExternalId"]["externalId"] == "999"

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { externalIds { edges { node { show { id } } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # ShowExternalId.show found unbound in the 2026-08-08 audit pass — no
    # earlier test had ever requested it.
    assert data["show"]["externalIds"]["edges"][0]["node"]["show"]["id"] == show["id"]

    # calling again with the same service upserts, not duplicates
    relinked = await gql(
        client,
        LINK_SHOW_EXTERNAL_ID,
        {"id": show["id"], "externalId": "1000", "url": "https://example/1000"},
        headers=auth_headers(),
    )
    assert relinked["linkShowExternalId"]["externalId"] == "1000"

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { externalIds { edges { node { service } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert len(data["show"]["externalIds"]["edges"]) == 1

    unlinked = await gql(
        client,
        'mutation($id: ID!) { unlinkShowExternalId(showId: $id, service: "tmdb") }',
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert unlinked["unlinkShowExternalId"] is True

    after = await gql(
        client,
        "query($id: ID!) { show(id: $id) { externalIds { edges { node { service } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert after["show"]["externalIds"]["edges"] == []


# --- show_service_presence fuzzy matching (§5.4, A.7) -----------------------
#
# fuzzy.best_match's own algorithm is covered in tests/test_fuzzy.py; this
# file covers refreshShowServicePresence's wiring (upsert, which title
# variants get compared, present flag written correctly).

REFRESH_SERVICE_PRESENCE = """
    mutation($id: ID!, $service: String!, $titles: [String!]!) {
      refreshShowServicePresence(showId: $id, service: $service, candidateTitles: $titles) {
        id show { id } service present checkedAt
      }
    }
"""


async def test_refresh_show_service_presence_creates_then_updates(client):
    show = await add_show(client, titleRomaji="Golden Kamuy")

    found = await gql(
        client,
        REFRESH_SERVICE_PRESENCE,
        {"id": show["id"], "service": "sonarr", "titles": ["Golden Kamuy", "Other Show"]},
        headers=auth_headers(),
    )
    presence = found["refreshShowServicePresence"]
    assert presence["present"] is True
    assert presence["service"] == "sonarr"
    assert presence["show"]["id"] == show["id"]

    # a later call with no matching candidate flips it back to absent —
    # passive/self-healing, same row (upsert on show_id+service), not a
    # second one
    absent = await gql(
        client,
        REFRESH_SERVICE_PRESENCE,
        {"id": show["id"], "service": "sonarr", "titles": ["Completely Different Title"]},
        headers=auth_headers(),
    )
    assert absent["refreshShowServicePresence"]["id"] == presence["id"]
    assert absent["refreshShowServicePresence"]["present"] is False


async def test_refresh_show_service_presence_no_candidates_is_absent(client):
    show = await add_show(client, titleRomaji="Golden Kamuy")
    data = await gql(
        client,
        REFRESH_SERVICE_PRESENCE,
        {"id": show["id"], "service": "radarr", "titles": []},
        headers=auth_headers(),
    )
    assert data["refreshShowServicePresence"]["present"] is False


async def test_refresh_show_service_presence_independent_per_service(client):
    show = await add_show(client, titleRomaji="Golden Kamuy")
    await gql(
        client,
        REFRESH_SERVICE_PRESENCE,
        {"id": show["id"], "service": "sonarr", "titles": ["Golden Kamuy"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        REFRESH_SERVICE_PRESENCE,
        {"id": show["id"], "service": "radarr", "titles": []},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { servicePresence { edges { node { service present } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    by_service = {
        e["node"]["service"]: e["node"]["present"] for e in data["show"]["servicePresence"]["edges"]
    }
    assert by_service == {"sonarr": True, "radarr": False}


# --- pagination wiring (logic itself is tested in test_pagination.py) -----


async def test_shows_by_status_filters_and_paginates(client):
    for i in range(3):
        await add_show(client, titleRomaji=f"Watching Show {i}")
    show = await add_show(client, titleRomaji="Dropped Show")
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: DROPPED) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(
        client,
        "query { showsByStatus(statuses: [PLANNED]) { edges { node { displayTitle } } } }",
        headers=auth_headers(),
    )
    titles = {e["node"]["displayTitle"] for e in data["showsByStatus"]["edges"]}
    assert titles == {"Watching Show 0", "Watching Show 1", "Watching Show 2"}


# --- id-mapper manual overrides (§5.5) --------------------------------------


async def test_set_season_mapping_creates_then_updates(client):
    """§5.5/A.4: replaces the old show_id_mapping test. Also exercises
    the exact scenario the season entity exists for — two seasons of
    the same show resolving to two different AniList ids, which the
    old show-scoped mapping couldn't represent at all."""
    show = await add_show(client)

    season1 = await gql(
        client,
        """
        mutation($id: ID!) {
          setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 111, malId: 211) {
            id seasonNumber anilistId malId source matched manualOverride show { id }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    mapping = season1["setSeasonMapping"]
    assert mapping["seasonNumber"] == 1
    assert mapping["anilistId"] == 111
    assert mapping["malId"] == 211
    assert mapping["source"] == "MANUAL"
    assert mapping["matched"] is True
    assert mapping["manualOverride"] is True
    assert mapping["show"]["id"] == show["id"]

    # a second season of the SAME show, a DIFFERENT AniList id — the
    # exact case a single show-level anilist_id column couldn't hold
    season2 = await gql(
        client,
        """
        mutation($id: ID!) {
          setSeasonMapping(showId: $id, seasonNumber: 2, anilistId: 222, malId: 222) {
            seasonNumber anilistId
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert season2["setSeasonMapping"]["seasonNumber"] == 2
    assert season2["setSeasonMapping"]["anilistId"] == 222

    updated = await gql(
        client,
        """
        mutation($id: ID!) {
          setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 999, malId: 211) {
            id anilistId
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # same underlying row (upsert), not a second one
    assert updated["setSeasonMapping"]["id"] == mapping["id"]
    assert updated["setSeasonMapping"]["anilistId"] == 999

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { seasons { edges { node { seasonNumber anilistId } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    seasons = {
        e["node"]["seasonNumber"]: e["node"]["anilistId"] for e in data["show"]["seasons"]["edges"]
    }
    assert seasons == {1: 999, 2: 222}


async def test_episode_season_entity_link(client, migrated_db):
    show = await add_show(client)
    season = await gql(
        client,
        """
        mutation($id: ID!) {
          setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 111, malId: 211) { id }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    season_id = season["setSeasonMapping"]["id"]

    # episodes aren't addable via the API yet (A.8) — link one directly,
    # same convention as every other episode fixture in this file
    conn = db.get_connection()
    conn.execute(
        """
        INSERT INTO episode
            (id, show_id, season, season_id, episode, kind, state, created_at, updated_at)
        VALUES (
            'e-season', ?, 1, ?, 1, 'regular', 'unwatched',
            '2026-08-08T00:00:00Z', '2026-08-08T00:00:00Z'
        )
        """,
        (show["id"], season_id),
    )
    conn.commit()

    data = await gql(
        client,
        "query($id: ID!) { episode(id: $id) { seasonEntity { id anilistId } } }",
        {"id": "e-season"},
        headers=auth_headers(),
    )
    assert data["episode"]["seasonEntity"]["id"] == season_id
    assert data["episode"]["seasonEntity"]["anilistId"] == 111


# --- automatic id-mapper reconciliation (§5.5, A.4) -------------------------
#
# fribb.load_dataset is monkeypatched throughout so these tests never make a
# real network call — the download/cache mechanics themselves are covered by
# tests/test_fribb.py; this file covers reconcileSeasonMapping's own logic
# (tvdb lookup, apply-immediately, manual_override protection, pending_review
# open/skip behavior).

FAKE_FRIBB_DATASET = [
    {"tvdb_id": 555, "anilist_id": 111, "mal_id": 211, "season": {"tvdb": 1}},
    {"tvdb_id": 555, "anilist_id": 222, "mal_id": 222, "season": {"tvdb": 2}},
]


def _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET):
    monkeypatch.setattr(fribb, "load_dataset", lambda: dataset)


async def _link_tvdb(client, show_id, tvdb_id):
    await gql(
        client,
        """
        mutation($id: ID!, $externalId: String!) {
          linkShowExternalId(showId: $id, service: "tvdb", externalId: $externalId, url: "https://x")
            { service }
        }
        """,
        {"id": show_id, "externalId": str(tvdb_id)},
        headers=auth_headers(),
    )


async def _pending_reviews_for(client, entity_id, include_resolved=False):
    reviews = await gql(
        client,
        """
        query($includeResolved: Boolean!) {
          pendingReviews(includeResolved: $includeResolved) {
            edges {
              node {
                id entityType entityId field source previousValue proposedValueChain
                resolvedAt resolvedByClient resolutionNote
              }
            }
          }
        }
        """,
        {"includeResolved": include_resolved},
        headers=auth_headers(),
    )
    return [
        e["node"] for e in reviews["pendingReviews"]["edges"] if e["node"]["entityId"] == entity_id
    ]


RECONCILE_SEASON_MAPPING = """
    mutation($id: ID!, $season: Int!) {
      reconcileSeasonMapping(showId: $id, seasonNumber: $season) {
        id anilistId malId source matched manualOverride
      }
    }
"""


async def _reconcile(client, show_id, season_number):
    data = await gql(
        client,
        RECONCILE_SEASON_MAPPING,
        {"id": show_id, "season": season_number},
        headers=auth_headers(),
    )
    return data["reconcileSeasonMapping"]


async def test_reconcile_season_mapping_no_tvdb_link_is_unmatched_no_review(client, monkeypatch):
    _patch_fribb_dataset(monkeypatch)
    show = await add_show(client)

    season = await _reconcile(client, show["id"], 1)
    assert season["matched"] is False
    assert season["source"] == "UNMATCHED"
    assert season["anilistId"] is None
    assert season["malId"] is None

    # No review since 10-05: a season Fribb has no AniList entry for is normal (1,315 of them).
    assert await _pending_reviews_for(client, season["id"]) == []


async def test_reconcile_season_mapping_matches_via_linked_tvdb_id(client, monkeypatch):
    _patch_fribb_dataset(monkeypatch)
    show = await add_show(client)
    await _link_tvdb(client, show["id"], 555)

    season = await _reconcile(client, show["id"], 1)
    assert season["anilistId"] == 111
    assert season["malId"] == 211
    assert season["source"] == "FRIBB"
    assert season["matched"] is True
    assert season["manualOverride"] is False
    assert await _pending_reviews_for(client, season["id"]) == []

    # a second season of the same show resolves independently, via the same
    # tvdb_id disambiguated by season_number — the exact scenario A.4 exists
    # for (the retired show_id_mapping table couldn't hold both at once)
    season2 = await _reconcile(client, show["id"], 2)
    assert season2["anilistId"] == 222

    # re-running the first season against an unchanged dataset is a clean
    # match, not a discrepancy — confirms unchanged re-checks stay silent
    await _reconcile(client, show["id"], 1)
    assert await _pending_reviews_for(client, season["id"]) == []


async def test_reconcile_season_mapping_discrepancy_applies_immediately_and_logs(
    client, monkeypatch
):
    show = await add_show(client)
    await _link_tvdb(client, show["id"], 555)

    _patch_fribb_dataset(
        monkeypatch, [{"tvdb_id": 555, "anilist_id": 111, "mal_id": 211, "season": {"tvdb": 1}}]
    )
    first = await _reconcile(client, show["id"], 1)
    season_id = first["id"]
    assert first["anilistId"] == 111

    # the dataset later disagrees with what's already stored — §3 principle
    # 1: applied immediately, logged for after-the-fact awareness
    _patch_fribb_dataset(
        monkeypatch, [{"tvdb_id": 555, "anilist_id": 999, "mal_id": 211, "season": {"tvdb": 1}}]
    )
    second = await _reconcile(client, show["id"], 1)
    assert second["id"] == season_id
    assert second["anilistId"] == 999

    all_reviews = await _pending_reviews_for(client, season_id)
    reviews = [r for r in all_reviews if r["field"] == "anilist_id"]
    assert len(reviews) == 1
    assert reviews[0]["previousValue"] == "111"
    assert reviews[0]["proposedValueChain"] == [
        "Fribb changed this season's AniList ID from 111 to 999"]

    # a THIRD disagreement before the first is ever resolved extends the
    # same entry's value chain rather than opening a duplicate (§5.6)
    _patch_fribb_dataset(
        monkeypatch, [{"tvdb_id": 555, "anilist_id": 777, "mal_id": 211, "season": {"tvdb": 1}}]
    )
    await _reconcile(client, show["id"], 1)
    all_reviews = await _pending_reviews_for(client, season_id)
    reviews = [r for r in all_reviews if r["field"] == "anilist_id"]
    assert len(reviews) == 1  # still one entry, not two
    assert reviews[0]["previousValue"] == "111"  # unchanged — value before the FIRST change
    assert reviews[0]["proposedValueChain"] == [
        "Fribb changed this season's AniList ID from 111 to 999",
        "Fribb changed this season's AniList ID from 999 to 777",
    ]


async def test_season_query_resolves_by_id(client, monkeypatch):
    """B.17 — added so a generic pending_review consumer can resolve a
    season-entity review's entityId to a real (show, seasonNumber) label
    without a wider query; mirrors show(id:)/episode(id:)."""
    _patch_fribb_dataset(monkeypatch)
    show = await add_show(client)
    season = await _reconcile(client, show["id"], 1)

    data = await gql(
        client,
        "query($id: ID!) { season(id: $id) { id seasonNumber show { id } } }",
        {"id": season["id"]},
        headers=auth_headers(),
    )
    result = data["season"]
    assert result["id"] == season["id"]
    assert result["seasonNumber"] == 1
    assert result["show"]["id"] == show["id"]


async def test_season_query_returns_null_for_an_unknown_id(client):
    data = await gql(
        client,
        "query($id: ID!) { season(id: $id) { id } }",
        {"id": "z-nope00"},
        headers=auth_headers(),
    )
    assert data["season"] is None


async def test_reconcile_season_mapping_skips_tv_shows_without_opening_a_review(
    client, monkeypatch
):
    """Found live 2026-08-12: 318 of 344 open season.anilist_id reviews
    belonged to tracking_space='tv' shows — every new season of every tv
    show was silently generating a permanently-unresolvable review, since
    Fribb only ever maps anime. A tv show's season must stay unmatched
    (matched=False, no anilist/mal id) but WITHOUT the review noise, same
    spirit as the pre-existing season-0 skip."""
    _patch_fribb_dataset(monkeypatch)
    show = await add_show(client, mediaShape="EPISODIC", trackingSpace="TV")
    await _link_tvdb(client, show["id"], 555)  # even with a real tvdb link + a real dataset hit

    season = await _reconcile(client, show["id"], 1)
    assert season["matched"] is False
    assert season["source"] == "UNMATCHED"
    assert season["anilistId"] is None
    assert season["malId"] is None
    assert await _pending_reviews_for(client, season["id"]) == []

    # re-running (the Sonarr-fetch-triggered re-check path) stays silent too
    await _reconcile(client, show["id"], 1)
    assert await _pending_reviews_for(client, season["id"]) == []


async def test_reconcile_season_mapping_never_overwrites_manual_override(client, monkeypatch):
    show = await add_show(client)
    await _link_tvdb(client, show["id"], 555)
    manual = await gql(
        client,
        """
        mutation($id: ID!) {
          setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: 42, malId: 42) { id }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    season_id = manual["setSeasonMapping"]["id"]

    _patch_fribb_dataset(
        monkeypatch, [{"tvdb_id": 555, "anilist_id": 999, "mal_id": 999, "season": {"tvdb": 1}}]
    )
    data = await gql(
        client, RECONCILE_SEASON_MAPPING, {"id": show["id"], "season": 1}, headers=auth_headers()
    )
    season = data["reconcileSeasonMapping"]
    assert season["id"] == season_id
    assert season["anilistId"] == 42  # untouched — manual wins (§3 principle 6)
    assert season["malId"] == 42
    assert season["manualOverride"] is True

    # no review noise for a disagreement against something already manually
    # decided (asked/confirmed 2026-08-08, A.4)
    assert await _pending_reviews_for(client, season_id) == []


async def test_set_episode_numbering_scheme(client):
    show = await add_show(client)
    data = await gql(
        client,
        """
        mutation($id: ID!) {
          setEpisodeNumberingScheme(showId: $id, scheme: ABSOLUTE) { scheme source }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["setEpisodeNumberingScheme"]["scheme"] == "ABSOLUTE"
    assert data["setEpisodeNumberingScheme"]["source"] == "MANUAL"


async def test_set_episode_movie_link_both_directions_queryable(client, migrated_db):
    tv_show = await add_show(client, titleRomaji="Some Series")
    movie_show = await add_show(client, mediaShape="MOVIE", titleRomaji="Some Series: The Movie")
    bonus_episode_id = await _insert_episode(
        migrated_db, tv_show["id"], episode_id="e-bmovi1", kind="bonus_movie"
    )

    data = await gql(
        client,
        """
        mutation($e: ID!, $s: ID!) {
          setEpisodeMovieLink(episodeId: $e, movieShowId: $s) { matched source }
        }
        """,
        {"e": bonus_episode_id, "s": movie_show["id"]},
        headers=auth_headers(),
    )
    assert data["setEpisodeMovieLink"]["matched"] is True

    forward = await gql(
        client,
        "query($id: ID!) { episode(id: $id) { linkedMovieShow { id } } }",
        {"id": bonus_episode_id},
        headers=auth_headers(),
    )
    assert forward["episode"]["linkedMovieShow"]["id"] == movie_show["id"]

    backward = await gql(
        client,
        "query($id: ID!) { show(id: $id) { linkedFromEpisode { id } } }",
        {"id": movie_show["id"]},
        headers=auth_headers(),
    )
    assert backward["show"]["linkedFromEpisode"]["id"] == bonus_episode_id


# --- pending_review (§5.6) ---------------------------------------------------


async def _insert_pending_review(migrated_db: Path) -> str:
    """reconcileSeasonMapping (A.4) is the one mutation that creates
    pending_review rows today, and only for season-mapping discrepancies
    — inserting directly here keeps these resolve/query tests about a
    generic row, not coupled to season's own specifics."""
    conn = db.get_connection()
    conn.execute(
        """
        INSERT INTO pending_review
            (id, entity_type, entity_id, field, proposed_value_chain, source, created_at)
        VALUES ('r-test01', 'show', 's-doesnt-matter', 'status', '["watching"]',
                'sonarr_sync', '2026-08-08T00:00:00Z')
        """
    )
    conn.commit()
    return "r-test01"


async def test_resolve_pending_review(client, migrated_db):
    review_id = await _insert_pending_review(migrated_db)
    data = await gql(
        client,
        """
        mutation($id: ID!) {
          resolvePendingReview(id: $id, resolutionNote: "looks right") {
            resolvedByClient resolutionNote resolvedAt
          }
        }
        """,
        {"id": review_id},
        headers=auth_headers("captains_log"),
    )
    result = data["resolvePendingReview"]
    assert result["resolvedByClient"] == "CAPTAINS_LOG"
    assert result["resolutionNote"] == "looks right"
    assert result["resolvedAt"] is not None


async def test_resolve_pending_review_rejects_non_interactive_client(client, migrated_db):
    review_id = await _insert_pending_review(migrated_db)
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { resolvePendingReview(id: $id) { id } }",
            "variables": {"id": review_id},
        },
        headers=auth_headers("sonarr_sync"),
    )
    body = resp.json()
    assert "errors" in body
    assert "cannot resolve" in body["errors"][0]["message"]


async def test_pending_reviews_query_defaults_to_unresolved_only(client, migrated_db):
    review_id = await _insert_pending_review(migrated_db)

    before = await gql(
        client, "{ pendingReviews { edges { node { id } } } }", headers=auth_headers()
    )
    assert [e["node"]["id"] for e in before["pendingReviews"]["edges"]] == [review_id]

    await gql(
        client,
        "mutation($id: ID!) { resolvePendingReview(id: $id) { id } }",
        {"id": review_id},
        headers=auth_headers("data"),
    )

    after_default = await gql(
        client, "{ pendingReviews { edges { node { id } } } }", headers=auth_headers()
    )
    assert after_default["pendingReviews"]["edges"] == []

    after_all = await gql(
        client,
        "{ pendingReviews(includeResolved: true) { edges { node { id } } } }",
        headers=auth_headers(),
    )
    assert [e["node"]["id"] for e in after_all["pendingReviews"]["edges"]] == [review_id]


# --- audit-pass fix: show.hardDeleteRequestedAt (§6.11) --------------------
#
# Confirms the column this field depends on actually exists — caught missing
# during a full audit pass despite BUILD_PLAN.md having claimed it was
# already added; see migration 4509892cd91b.


async def test_hard_delete_requested_at_field_resolves(client):
    show = await add_show(client)
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { hardDeleteRequestedAt } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["hardDeleteRequestedAt"] is None


# --- ShowServicePresence / Person / Studio / CastCredit / StudioCredit (§5.4/§5.8) --
#
# No mutations exist for any of these — externally-populated metadata
# (§5.8), not client-created. Rows are inserted directly here, the same way
# episodes are elsewhere in this file, standing in for the on-demand-fetch/
# background-poll machinery that doesn't exist yet (A.8/Phase B).


def _insert_show_service_presence(show_id: str, service: str, present: bool) -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_service_presence (id, show_id, service, present, checked_at)"
        " VALUES (?, ?, ?, ?, '2026-08-08T00:00:00Z')",
        (f"a-{service[:6]:0<6}", show_id, service, int(present)),
    )
    conn.commit()


def _insert_person(person_id: str, name: str) -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO person (id, name, created_at) VALUES (?, ?, '2026-08-08T00:00:00Z')",
        (person_id, name),
    )
    conn.commit()


def _insert_studio(studio_id: str, name: str) -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO studio (id, name, created_at) VALUES (?, ?, '2026-08-08T00:00:00Z')",
        (studio_id, name),
    )
    conn.commit()


def _insert_cast_credit(show_id: str, person_id: str, role_type: str, character_name=None):
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_person (show_id, person_id, role_type, character_name)"
        " VALUES (?, ?, ?, ?)",
        (show_id, person_id, role_type, character_name),
    )
    conn.commit()


def _insert_studio_credit(show_id: str, studio_id: str, role_type: str):
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_studio (show_id, studio_id, role_type) VALUES (?, ?, ?)",
        (show_id, studio_id, role_type),
    )
    conn.commit()


async def test_show_service_presence(client):
    show = await add_show(client)
    _insert_show_service_presence(show["id"], "radarr", True)
    _insert_show_service_presence(show["id"], "sonarr", False)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            servicePresence { edges { node { service present show { id } } } }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    presence = {e["node"]["service"]: e["node"] for e in data["show"]["servicePresence"]["edges"]}
    assert presence["radarr"]["present"] is True
    assert presence["sonarr"]["present"] is False
    assert presence["radarr"]["show"]["id"] == show["id"]


async def test_cast_credit_both_directions(client):
    show = await add_show(client, titleRomaji="Konosuba")
    _insert_person("p-actor1", "Jane Voice")
    _insert_cast_credit(show["id"], "p-actor1", "voice_actor", character_name="Megumin")

    from_show = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            cast { edges { node { roleType characterName person { id name } } } }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    credit = from_show["show"]["cast"]["edges"][0]["node"]
    assert credit["roleType"] == "VOICE_ACTOR"
    assert credit["characterName"] == "Megumin"
    assert credit["person"]["name"] == "Jane Voice"

    from_person = await gql(
        client,
        """
        query($id: ID!) {
          person(id: $id) {
            name
            credits { edges { node { characterName show { id } } } }
          }
        }
        """,
        {"id": "p-actor1"},
        headers=auth_headers(),
    )
    reverse_credit = from_person["person"]["credits"]["edges"][0]["node"]
    assert reverse_credit["characterName"] == "Megumin"
    assert reverse_credit["show"]["id"] == show["id"]


async def test_studio_credit_both_directions(client):
    show = await add_show(client)
    _insert_studio("d-studio", "Great Animation Studio")
    _insert_studio_credit(show["id"], "d-studio", "studio")

    from_show = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) {
            studioCredits { edges { node { roleType studio { id name } } } }
          }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    credit = from_show["show"]["studioCredits"]["edges"][0]["node"]
    assert credit["roleType"] == "STUDIO"
    assert credit["studio"]["name"] == "Great Animation Studio"

    from_studio = await gql(
        client,
        """
        query($id: ID!) {
          studio(id: $id) {
            name
            credits { edges { node { roleType show { id } } } }
          }
        }
        """,
        {"id": "d-studio"},
        headers=auth_headers(),
    )
    reverse_credit = from_studio["studio"]["credits"]["edges"][0]["node"]
    assert reverse_credit["roleType"] == "STUDIO"
    assert reverse_credit["show"]["id"] == show["id"]


async def test_people_and_studios_top_level_queries(client):
    _insert_person("p-listme", "Someone")
    _insert_studio("d-listme", "Some Studio")

    people = await gql(client, "{ people { edges { node { id name } } } }", headers=auth_headers())
    assert any(e["node"]["id"] == "p-listme" for e in people["people"]["edges"])

    studios = await gql(
        client, "{ studios { edges { node { id name } } } }", headers=auth_headers()
    )
    assert any(e["node"]["id"] == "d-listme" for e in studios["studios"]["edges"])


# --- show_relation / franchise / franchise_member / next_up_override (§5.9) --
#
# show_relation and franchise itself have no mutations (auto-derived, not
# client-created, same as person/studio) — inserted directly here.
# franchise_member and next_up_override DO have manual-override mutations.


def _insert_show_relation(show_id: str, related_show_id: str) -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_relation (show_id, related_show_id, created_at)"
        " VALUES (?, ?, '2026-08-08T00:00:00Z')",
        (show_id, related_show_id),
    )
    conn.commit()


def _insert_franchise(franchise_id: str, name: str) -> None:
    conn = db.get_connection()
    conn.execute("INSERT INTO franchise (id, name) VALUES (?, ?)", (franchise_id, name))
    conn.commit()


async def test_related_shows_reads_both_directions(client):
    show_a = await add_show(client, titleRomaji="Show A")
    show_b = await add_show(client, titleRomaji="Show B")
    show_c = await add_show(client, titleRomaji="Show C")
    # A -> B (A is the source), C -> A (A is the target) — both should
    # surface in A's relatedShows despite being opposite directions.
    _insert_show_relation(show_a["id"], show_b["id"])
    _insert_show_relation(show_c["id"], show_a["id"])

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { relatedShows { edges { node { id } } } } }",
        {"id": show_a["id"]},
        headers=auth_headers(),
    )
    related_ids = {e["node"]["id"] for e in data["show"]["relatedShows"]["edges"]}
    assert related_ids == {show_b["id"], show_c["id"]}


async def test_franchise_member_order_create_then_update(client):
    show = await add_show(client)
    _insert_franchise("f-testfr", "Test Franchise")

    created = await gql(
        client,
        """
        mutation($f: ID!, $s: ID!) {
          setFranchiseMemberOrder(franchiseId: $f, showId: $s, sortOrder: 1) {
            sortOrder franchise { id name } show { id }
          }
        }
        """,
        {"f": "f-testfr", "s": show["id"]},
        headers=auth_headers(),
    )
    entry = created["setFranchiseMemberOrder"]
    assert entry["sortOrder"] == 1
    assert entry["franchise"]["name"] == "Test Franchise"
    assert entry["show"]["id"] == show["id"]

    updated = await gql(
        client,
        """
        mutation($f: ID!, $s: ID!) {
          setFranchiseMemberOrder(franchiseId: $f, showId: $s, sortOrder: 2) { sortOrder }
        }
        """,
        {"f": "f-testfr", "s": show["id"]},
        headers=auth_headers(),
    )
    assert updated["setFranchiseMemberOrder"]["sortOrder"] == 2

    # confirms upsert, not a duplicate row
    members = await gql(
        client,
        "query($id: ID!) { franchise(id: $id) { members { edges { node { sortOrder } } } } }",
        {"id": "f-testfr"},
        headers=auth_headers(),
    )
    assert len(members["franchise"]["members"]["edges"]) == 1
    assert members["franchise"]["members"]["edges"][0]["node"]["sortOrder"] == 2

    from_show = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { franchiseMemberships { edges { node { sortOrder } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert from_show["show"]["franchiseMemberships"]["edges"][0]["node"]["sortOrder"] == 2


async def test_franchise_member_order_requires_existing_franchise_and_show(client):
    show = await add_show(client)
    resp = await client.post(
        "/",
        json={
            "query": (
                'mutation($s: ID!) { setFranchiseMemberOrder(franchiseId: "f-nosuch", '
                "showId: $s, sortOrder: 1) { sortOrder } }"
            ),
            "variables": {"s": show["id"]},
        },
        headers=auth_headers(),
    )
    assert "errors" in resp.json()


async def test_next_up_order_create_then_update(client):
    show = await add_show(client)

    created = await gql(
        client,
        """
        mutation($id: ID!) {
          setNextUpOrder(showId: $id, sortOrder: 5) { sortOrder show { id } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert created["setNextUpOrder"]["sortOrder"] == 5
    assert created["setNextUpOrder"]["show"]["id"] == show["id"]

    updated = await gql(
        client,
        "mutation($id: ID!) { setNextUpOrder(showId: $id, sortOrder: 9) { sortOrder } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert updated["setNextUpOrder"]["sortOrder"] == 9

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { nextUpOverride { sortOrder } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # confirms upsert, not a duplicate row
    assert data["show"]["nextUpOverride"]["sortOrder"] == 9


# --- custom tags (§5.1) — the only user-created entity in this slice --------


async def test_create_tag_rejects_duplicate_name(client):
    created = await gql(
        client,
        'mutation { createTag(name: "favorites") { id name } }',
        headers=auth_headers(),
    )
    assert created["createTag"]["name"] == "favorites"

    resp = await client.post(
        "/",
        json={"query": 'mutation { createTag(name: "favorites") { id } }'},
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "already exists" in body["errors"][0]["message"]


async def test_add_and_remove_show_tag_both_directions_queryable(client):
    show = await add_show(client)
    tag = await gql(
        client, 'mutation { createTag(name: "must-rewatch") { id } }', headers=auth_headers()
    )
    tag_id = tag["createTag"]["id"]

    await gql(
        client,
        "mutation($s: ID!, $t: ID!) { addShowTag(showId: $s, tagId: $t) { id } }",
        {"s": show["id"], "t": tag_id},
        headers=auth_headers(),
    )

    from_show = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tags { edges { node { id name } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert [e["node"]["name"] for e in from_show["show"]["tags"]["edges"]] == ["must-rewatch"]

    from_tag = await gql(
        client,
        "query($id: ID!) { tag(id: $id) { shows { edges { node { id } } } } }",
        {"id": tag_id},
        headers=auth_headers(),
    )
    assert [e["node"]["id"] for e in from_tag["tag"]["shows"]["edges"]] == [show["id"]]

    # adding the same tag twice doesn't duplicate the association
    await gql(
        client,
        "mutation($s: ID!, $t: ID!) { addShowTag(showId: $s, tagId: $t) { id } }",
        {"s": show["id"], "t": tag_id},
        headers=auth_headers(),
    )
    again = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tags { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert len(again["show"]["tags"]["edges"]) == 1

    await gql(
        client,
        "mutation($s: ID!, $t: ID!) { removeShowTag(showId: $s, tagId: $t) { id } }",
        {"s": show["id"], "t": tag_id},
        headers=auth_headers(),
    )
    after_remove = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tags { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert after_remove["show"]["tags"]["edges"] == []


async def test_delete_tag_cascades_from_shows(client):
    show = await add_show(client)
    tag = await gql(
        client, 'mutation { createTag(name: "temp-tag") { id } }', headers=auth_headers()
    )
    tag_id = tag["createTag"]["id"]
    await gql(
        client,
        "mutation($s: ID!, $t: ID!) { addShowTag(showId: $s, tagId: $t) { id } }",
        {"s": show["id"], "t": tag_id},
        headers=auth_headers(),
    )

    result = await gql(
        client,
        "mutation($id: ID!) { deleteTag(tagId: $id) }",
        {"id": tag_id},
        headers=auth_headers(),
    )
    assert result["deleteTag"] is True

    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tags { edges { node { id } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["tags"]["edges"] == []

    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { deleteTag(tagId: $id) }",
            "variables": {"id": tag_id},
        },
        headers=auth_headers(),
    )
    assert "errors" in resp.json()


async def test_tags_top_level_query(client):
    await gql(client, 'mutation { createTag(name: "list-me") { id } }', headers=auth_headers())
    data = await gql(client, "{ tags { edges { node { name } } } }", headers=auth_headers())
    assert "list-me" in [e["node"]["name"] for e in data["tags"]["edges"]]


# --- saved filter presets (§5.10) — the last table in §5's document order ---


async def test_create_filter_preset(client):
    created = await gql(
        client,
        """
        mutation {
          createFilterPreset(name: "Watching Anime", filterJson: "{\\"status\\":\\"WATCHING\\"}") {
            id name filterJson
          }
        }
        """,
        headers=auth_headers(),
    )
    preset = created["createFilterPreset"]
    assert preset["name"] == "Watching Anime"
    assert preset["filterJson"] == '{"status":"WATCHING"}'

    fetched = await gql(
        client,
        "query($id: ID!) { filterPreset(id: $id) { name } }",
        {"id": preset["id"]},
        headers=auth_headers(),
    )
    assert fetched["filterPreset"]["name"] == "Watching Anime"


async def test_create_filter_preset_does_not_require_unique_name(client):
    """Unlike tag.name, filter_preset.name has no UNIQUE constraint
    (migration 7196ca889757) — freely editable, not fixed (§5.10)."""
    first = await gql(
        client,
        'mutation { createFilterPreset(name: "Dup", filterJson: "{}") { id } }',
        headers=auth_headers(),
    )
    second = await gql(
        client,
        'mutation { createFilterPreset(name: "Dup", filterJson: "{}") { id } }',
        headers=auth_headers(),
    )
    assert first["createFilterPreset"]["id"] != second["createFilterPreset"]["id"]


async def test_update_filter_preset_is_a_partial_update(client):
    created = await gql(
        client,
        'mutation { createFilterPreset(name: "Original", filterJson: "{\\"a\\":1}") { id } }',
        headers=auth_headers(),
    )
    preset_id = created["createFilterPreset"]["id"]

    # updating just the name leaves filterJson untouched
    renamed = await gql(
        client,
        """
        mutation($id: ID!) {
          updateFilterPreset(id: $id, name: "Renamed") { name filterJson }
        }
        """,
        {"id": preset_id},
        headers=auth_headers(),
    )
    assert renamed["updateFilterPreset"]["name"] == "Renamed"
    assert renamed["updateFilterPreset"]["filterJson"] == '{"a":1}'

    # updating just filterJson leaves the (already-renamed) name untouched
    rejsoned = await gql(
        client,
        """
        mutation($id: ID!) {
          updateFilterPreset(id: $id, filterJson: "{\\"b\\":2}") { name filterJson }
        }
        """,
        {"id": preset_id},
        headers=auth_headers(),
    )
    assert rejsoned["updateFilterPreset"]["name"] == "Renamed"
    assert rejsoned["updateFilterPreset"]["filterJson"] == '{"b":2}'


async def test_update_filter_preset_requires_existing_id(client):
    resp = await client.post(
        "/",
        json={"query": ('mutation { updateFilterPreset(id: "q-nosuch", name: "X") { id } }')},
        headers=auth_headers(),
    )
    assert "errors" in resp.json()


async def test_delete_filter_preset(client):
    created = await gql(
        client,
        'mutation { createFilterPreset(name: "Temp", filterJson: "{}") { id } }',
        headers=auth_headers(),
    )
    preset_id = created["createFilterPreset"]["id"]

    result = await gql(
        client,
        "mutation($id: ID!) { deleteFilterPreset(id: $id) }",
        {"id": preset_id},
        headers=auth_headers(),
    )
    assert result["deleteFilterPreset"] is True

    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { deleteFilterPreset(id: $id) }",
            "variables": {"id": preset_id},
        },
        headers=auth_headers(),
    )
    assert "errors" in resp.json()


async def test_filter_presets_top_level_query(client):
    await gql(
        client,
        'mutation { createFilterPreset(name: "List Me", filterJson: "{}") { id } }',
        headers=auth_headers(),
    )
    data = await gql(
        client, "{ filterPresets { edges { node { name } } } }", headers=auth_headers()
    )
    assert "List Me" in [e["node"]["name"] for e in data["filterPresets"]["edges"]]


# --- episodesAiringSoon (§8) — the last piece genuinely scoped to A.3 -------
#
# search/stats/nextUp/deletion/export-import each have their own dedicated,
# separately-numbered BUILD_PLAN.md steps (A.11-A.15); backlog is Phase B's
# own step (B.9, matching §6.3's "(Phase B)" label). episodesAiringSoon has
# neither a later dedicated step nor a phase-B data dependency, so it's the
# one remaining piece that was actually A.3's job.


def _iso(offset_days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=offset_days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert_episode_with_air_date(
    migrated_db: Path, episode_id: str, show_id: str, air_date_utc: str | None, episode: int = 1
) -> None:
    conn = db.get_connection()
    conn.execute(
        """
        INSERT INTO episode
            (id, show_id, season, episode, kind, air_date_utc, state, created_at, updated_at)
        VALUES (
            ?, ?, 1, ?, 'regular', ?, 'unwatched',
            '2026-08-08T00:00:00Z', '2026-08-08T00:00:00Z'
        )
        """,
        (episode_id, show_id, episode, air_date_utc),
    )
    conn.commit()


async def test_episodes_airing_soon_filters_by_date_window(client, migrated_db):
    show_a = await add_show(client, titleRomaji="Show A")
    show_b = await add_show(client, titleRomaji="Show B")
    show_c = await add_show(client, titleRomaji="Show C")
    show_d = await add_show(client, titleRomaji="Show D")

    _insert_episode_with_air_date(migrated_db, "e-past01", show_a["id"], _iso(-1))  # already aired
    _insert_episode_with_air_date(migrated_db, "e-soon01", show_b["id"], _iso(2))  # within window
    _insert_episode_with_air_date(migrated_db, "e-later1", show_c["id"], _iso(10))  # outside window
    _insert_episode_with_air_date(migrated_db, "e-nodate", show_d["id"], None)  # unknown air date

    data = await gql(
        client,
        "{ episodesAiringSoon(days: 3) { edges { node { id } } } }",
        headers=auth_headers(),
    )
    ids = {e["node"]["id"] for e in data["episodesAiringSoon"]["edges"]}
    assert ids == {"e-soon01"}


# --- episodesInRange (§8, B.11c) --------------------------------------------
#
# Unlike episodesAiringSoon (future-only, relative to server "now"),
# built for Data's own calendar render path (B.11f) — a client-side
# calendar with no floor on how far back it can page.


async def test_episodes_in_range_filters_by_explicit_window(client, migrated_db):
    show_a = await add_show(client, titleRomaji="Show A")
    show_b = await add_show(client, titleRomaji="Show B")
    show_c = await add_show(client, titleRomaji="Show C")
    show_d = await add_show(client, titleRomaji="Show D")

    _insert_episode_with_air_date(migrated_db, "e-before", show_a["id"], _iso(-10))  # before window
    _insert_episode_with_air_date(migrated_db, "e-inside", show_b["id"], _iso(-1))  # inside window
    _insert_episode_with_air_date(migrated_db, "e-after0", show_c["id"], _iso(10))  # after window
    _insert_episode_with_air_date(migrated_db, "e-nodate", show_d["id"], None)  # unknown air date

    start = _iso(-3)
    end = _iso(3)
    data = await gql(
        client,
        "query($start: DateTime!, $end: DateTime!) {"
        " episodesInRange(start: $start, end: $end) { edges { node { id } } } }",
        variables={"start": start, "end": end},
        headers=auth_headers(),
    )
    ids = {e["node"]["id"] for e in data["episodesInRange"]["edges"]}
    assert ids == {"e-inside"}


async def test_episodes_in_range_can_query_purely_in_the_past_windows(client, migrated_db):
    # No "now" floor at all — episodesAiringSoon can't do this, exactly
    # the gap episodesInRange exists to close (Data's calendar_nav
    # step_back() has no floor either).
    show = await add_show(client, titleRomaji="Old Show")
    _insert_episode_with_air_date(migrated_db, "e-oldold", show["id"], _iso(-100))

    data = await gql(
        client,
        "query($start: DateTime!, $end: DateTime!) {"
        " episodesInRange(start: $start, end: $end) { edges { node { id } } } }",
        variables={"start": _iso(-101), "end": _iso(-99)},
        headers=auth_headers(),
    )
    ids = {e["node"]["id"] for e in data["episodesInRange"]["edges"]}
    assert ids == {"e-oldold"}


async def test_a_date_only_episode_is_in_the_window_of_its_own_local_day_for_any_zone(
    client, migrated_db
):
    # R1.0e: a date-only episode is a calendar day, not an instant — a viewer in Tokyo (UTC+9) and
    # one in Los Angeles (UTC-8) both find it on the 5th, though it is stored as the 5th 00:00Z
    show = await add_show(client, titleRomaji="Day Show")
    _insert_episode_with_air_date(migrated_db, "e-dayo01", show["id"], "2026-10-05T00:00:00Z")
    conn = db.get_connection()
    conn.execute(
        "UPDATE episode SET air_precision = 'date', air_local_date = '2026-10-05',"
        " air_aired_at = '2026-10-06T08:00:00Z' WHERE id = 'e-dayo01'"
    )
    conn.commit()
    query = ("query($start: DateTime!, $end: DateTime!) {"
             " episodesInRange(start: $start, end: $end) { edges { node {"
             "   id airPrecision airLocalDate airedAt airChange { other } } } } }")
    windows = {
        "tokyo": ("2026-10-04T15:00:00Z", "2026-10-05T15:00:00Z"),       # the 5th in Tokyo
        "los_angeles": ("2026-10-05T07:00:00Z", "2026-10-06T07:00:00Z"),  # the 5th in LA (UTC-7)
        "dublin": ("2026-10-04T23:00:00Z", "2026-10-05T23:00:00Z"),
    }
    for _zone, (start, end) in windows.items():
        data = await gql(client, query, variables={"start": start, "end": end},
                         headers=auth_headers())
        [edge] = data["episodesInRange"]["edges"]
        assert edge["node"]["id"] == "e-dayo01"
        node = edge["node"]
        assert node["airPrecision"] == "DATE" and node["airLocalDate"] == "2026-10-05"
        assert node["airedAt"] == "2026-10-06T08:00:00Z" and node["airChange"] is None
    # the previous and the next local day do not show it
    for start, end in (("2026-10-03T15:00:00Z", "2026-10-04T15:00:00Z"),
                       ("2026-10-05T15:00:00Z", "2026-10-06T15:00:00Z")):
        data = await gql(client, query, variables={"start": start, "end": end},
                         headers=auth_headers())
        assert data["episodesInRange"]["edges"] == []


async def test_air_change_is_exposed_on_the_episode(client, migrated_db):
    show = await add_show(client, titleRomaji="Moved Show")
    _insert_episode_with_air_date(migrated_db, "e-mvd001", show["id"], _iso(-1))
    from lcars import air_sources

    conn = db.get_connection()
    air_sources.record_candidate(conn, "e-mvd001", "syoboi", "7", "2026-10-12T15:00:00Z")
    air_sources.record_candidate(conn, "e-mvd001", "syoboi", "7", "2026-10-19T15:00:00Z")
    conn.commit()
    data = await gql(
        client,
        "query($id: ID!) { episode(id: $id) { airPrecision airChange { other chosen"
        " details { label hours followed previousAirDateUtc currentAirDateUtc } } } }",
        variables={"id": "e-mvd001"}, headers=auth_headers(),
    )
    change = data["episode"]["airChange"]
    assert data["episode"]["airPrecision"] == "TIME"
    assert change["other"] is True and change["chosen"] is False
    assert change["details"][0]["hours"] == 168.0 and change["details"][0]["followed"] is False


async def test_episodes_in_range_end_bound_is_exclusive(client, migrated_db):
    # Half-open [start, end) — matches Data's own calendar_nav
    # CalendarState.date_range() convention (start <= local.date() < end).
    show = await add_show(client, titleRomaji="Edge Show")
    boundary = _iso(3)
    _insert_episode_with_air_date(migrated_db, "e-bound1", show["id"], boundary)

    data = await gql(
        client,
        "query($start: DateTime!, $end: DateTime!) {"
        " episodesInRange(start: $start, end: $end) { edges { node { id } } } }",
        variables={"start": _iso(0), "end": boundary},
        headers=auth_headers(),
    )
    assert data["episodesInRange"]["edges"] == []


async def test_episodes_in_range_is_empty_with_no_matching_episodes(client, migrated_db):
    # pageInfo too, not just edges — same regression class B.9's own
    # backlog test locked in (pagination.py's own docstring documents a
    # real bug where pageInfo went silently null with no end-to-end test
    # ever having queried a pageInfo sub-field).
    data = await gql(
        client,
        "query($start: DateTime!, $end: DateTime!) {"
        " episodesInRange(start: $start, end: $end) {"
        " edges { node { id } } pageInfo { hasNextPage startCursor } } }",
        variables={"start": _iso(0), "end": _iso(1)},
        headers=auth_headers(),
    )
    assert data["episodesInRange"]["edges"] == []
    assert data["episodesInRange"]["pageInfo"]["hasNextPage"] is False


# --- backlog (§6.3, B.9) -----------------------------------------------------
#
# LCARS-side scope only, confirmed with the user 2026-08-09: Query.backlog
# (this section) binds now; the Data-side calendar-native counter line and
# mark-watched-clears-oldest interaction are deferred to B.11, when Data's
# calendar switches to LCARS-backed reads generally, rather than building
# them against Data's current local computation (its own CLAUDE.md) and
# redoing them then.


def _insert_backlog_episode(
    migrated_db: Path,
    episode_id: str,
    show_id: str,
    air_date_utc: str | None,
    episode: int = 1,
    state: str = "unwatched",
    available_via_sonarr: str = "unavailable",
) -> None:
    conn = db.get_connection()
    conn.execute(
        """
        INSERT INTO episode
            (id, show_id, season, episode, kind, air_date_utc, state,
             available_via_sonarr, created_at, updated_at)
        VALUES (
            ?, ?, 1, ?, 'regular', ?, ?, ?,
            '2026-08-08T00:00:00Z', '2026-08-08T00:00:00Z'
        )
        """,
        (episode_id, show_id, episode, air_date_utc, state, available_via_sonarr),
    )
    conn.commit()


async def _watching_show(client, **overrides) -> dict:
    show = await add_show(client, **overrides)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    return show


BACKLOG_QUERY = "{ backlog { edges { node { id } } } }"


async def test_backlog_includes_an_unwatched_available_episode_of_a_watching_airing_show(
    client, migrated_db
):
    show = await _watching_show(client, titleRomaji="Airing Show")
    # airing: one aired episode (backlog candidate) plus one still in the future
    _insert_backlog_episode(
        migrated_db, "e-bl0001", show["id"], _iso(-1), episode=1, available_via_sonarr="available"
    )
    _insert_backlog_episode(migrated_db, "e-bl0002", show["id"], _iso(3), episode=2)

    data = await gql(client, BACKLOG_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert ids == {"e-bl0001"}


async def test_backlog_excludes_a_watched_episode(client, migrated_db):
    show = await _watching_show(client, titleRomaji="Airing Show")
    _insert_backlog_episode(
        migrated_db,
        "e-bl0003",
        show["id"],
        _iso(-1),
        episode=1,
        state="watched",
        available_via_sonarr="available",
    )
    _insert_backlog_episode(
        migrated_db, "e-bl0004", show["id"], _iso(3), episode=2
    )  # keeps it airing

    data = await gql(client, BACKLOG_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0003" not in ids


async def test_backlog_excludes_a_downloading_not_yet_available_episode(client, migrated_db):
    show = await _watching_show(client, titleRomaji="Airing Show")
    _insert_backlog_episode(
        migrated_db,
        "e-bl0005",
        show["id"],
        _iso(-1),
        episode=1,
        available_via_sonarr="downloading",
    )
    _insert_backlog_episode(migrated_db, "e-bl0006", show["id"], _iso(3), episode=2)

    data = await gql(client, BACKLOG_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0005" not in ids


async def test_backlog_excludes_episodes_of_a_non_watching_show(client, migrated_db):
    show = await add_show(client, titleRomaji="Planned Show")  # default status: planned
    _insert_backlog_episode(
        migrated_db, "e-bl0007", show["id"], _iso(-1), episode=1, available_via_sonarr="available"
    )
    _insert_backlog_episode(migrated_db, "e-bl0008", show["id"], _iso(3), episode=2)

    data = await gql(client, BACKLOG_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0007" not in ids


async def test_backlog_includes_fully_released_watching_show(client, migrated_db):
    # A watching show where every episode already aired (no future/null air
    # dates) should still appear in the backlog if it has unwatched available
    # episodes — e.g. a weekly show where you fell one episode behind after
    # the finale aired.
    show = await _watching_show(client, titleRomaji="Fully Released Show")
    _insert_backlog_episode(
        migrated_db, "e-bl0009", show["id"], _iso(-10), episode=1, available_via_sonarr="available"
    )

    data = await gql(client, BACKLOG_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0009" in ids


async def test_backlog_is_empty_with_no_watching_shows(client, migrated_db):
    # No watching shows at all — only a planned show with no episodes.
    await add_show(client, titleRomaji="Planned Show")  # planned, no episodes at all
    data = await gql(
        client,
        "{ backlog { edges { node { id } } pageInfo { hasNextPage startCursor } } }",
        headers=auth_headers(),
    )
    assert data["backlog"]["edges"] == []
    assert data["backlog"]["pageInfo"]["hasNextPage"] is False


BACKLOG_INCLUDE_PLANNED_QUERY = (
    "{ backlog(includePlanned: true) { edges { node { id } } } }"
)


async def test_backlog_include_planned_includes_a_started_planning_show(client, migrated_db):
    # Android app auto-download (2026-09-20, user request): a planning show
    # whose first episode already aired should be treated like a watching
    # show when includePlanned is set — "started" in every practical sense.
    show = await add_show(client, titleRomaji="Started Planned Show")  # status: planned
    _insert_backlog_episode(
        migrated_db, "e-bl0010", show["id"], _iso(-1), episode=1, available_via_sonarr="available"
    )

    data = await gql(client, BACKLOG_INCLUDE_PLANNED_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0010" in ids

    # Default (includePlanned omitted) keeps excluding it — no behavior
    # change for the web Backlog page or any other existing caller.
    data = await gql(client, BACKLOG_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0010" not in ids


async def test_backlog_include_planned_includes_an_episode_available_before_its_air_date(
    client, migrated_db
):
    # User follow-up (2026-09-20): "more frequent than I'd like" — a leak,
    # a wrong/missing recorded air date, whatever the cause, an episode
    # that's genuinely available (a real Sonarr/Radarr grab) shouldn't be
    # excluded just because its air_date_utc is still in the future.
    # "started" is defined by availability, the same way it already is for
    # watching shows (no air-date check there either) — deliberately not
    # air-date-gated for planning shows either, even though the air date
    # itself looks like it hasn't happened yet.
    show = await add_show(client, titleRomaji="Early Leak Planned Show")
    _insert_backlog_episode(
        migrated_db, "e-bl0011", show["id"], _iso(3), episode=1, available_via_sonarr="available"
    )

    data = await gql(client, BACKLOG_INCLUDE_PLANNED_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0011" in ids


async def test_backlog_include_planned_excludes_a_planning_show_with_nothing_available(
    client, migrated_db
):
    # The real gate is availability, not air date or status alone — a
    # planning show with no available episode at all still doesn't
    # qualify, regardless of includePlanned.
    show = await add_show(client, titleRomaji="Nothing Available Planned Show")
    _insert_backlog_episode(migrated_db, "e-bl0012", show["id"], _iso(-1), episode=1)

    data = await gql(client, BACKLOG_INCLUDE_PLANNED_QUERY, headers=auth_headers())
    ids = {e["node"]["id"] for e in data["backlog"]["edges"]}
    assert "e-bl0012" not in ids


# --- absolute_number synthesis (§5.2, A.25) ---------------------------------


async def test_numbering_gives_specials_between_seasons_decimals(client, monkeypatch):
    """RULEBOOK R1.8d (phase 3.2): specials airing between two seasons take
    decimals after the season before; the next season keeps its number."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    eps = [
        {
            "seasonNumber": 1,
            "episodeNumber": 12,
            "absoluteEpisodeNumber": 12,
            "airDateUtc": "2026-01-01T00:00:00Z",
            "runtime": None,
        },
        {
            "seasonNumber": 0,
            "episodeNumber": 1,
            "airDateUtc": "2026-01-05T00:00:00Z",
            "runtime": None,
        },
        {
            "seasonNumber": 0,
            "episodeNumber": 2,
            "airDateUtc": "2026-01-09T00:00:00Z",
            "runtime": None,
        },
        {
            "seasonNumber": 2,
            "episodeNumber": 1,
            "absoluteEpisodeNumber": 13,
            "airDateUtc": "2026-02-01T00:00:00Z",
            "runtime": None,
        },
    ]
    fake = _FakeSonarrClient(series={"id": 42, "seriesType": "anime"}, episodes=eps)
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { episodes { edges { node { season episode absoluteNumber } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    got = {
        (e["node"]["season"], e["node"]["episode"]): e["node"]["absoluteNumber"]
        for e in data["show"]["episodes"]["edges"]
    }
    assert got[(1, 12)] == 1  # LCARS's own numbering (R1.2a)
    assert got[(0, 1)] == 1.1
    assert got[(0, 2)] == 1.2
    assert got[(2, 1)] == 2


async def test_numbering_recomputes_when_a_special_is_inserted(client, monkeypatch):
    """A newly-discovered special that aired earlier renumbers the later one
    (reconciliation, R1.2d)."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])
    base = [
        {
            "seasonNumber": 1,
            "episodeNumber": 1,
            "absoluteEpisodeNumber": 1,
            "airDateUtc": "2026-01-01T00:00:00Z",
            "runtime": None,
        },
        {
            "seasonNumber": 0,
            "episodeNumber": 9,
            "airDateUtc": "2026-01-20T00:00:00Z",
            "runtime": None,
        },
    ]
    fake = _FakeSonarrClient(series={"id": 42}, episodes=base)
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    # A special that aired *earlier* shows up on a later fetch.
    fake._episodes = base + [
        {
            "seasonNumber": 0,
            "episodeNumber": 8,
            "airDateUtc": "2026-01-10T00:00:00Z",
            "runtime": None,
        },
    ]
    await gql(
        client,
        "mutation($i:ID!){ refreshShowMetadata(showId:$i){ id } }",
        {"i": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { episodes { edges { node { season episode absoluteNumber } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    got = {
        (e["node"]["season"], e["node"]["episode"]): e["node"]["absoluteNumber"]
        for e in data["show"]["episodes"]["edges"]
    }
    assert got[(1, 1)] == 1
    assert got[(0, 8)] == 1.1  # the earlier-airing special takes the first slot
    assert got[(0, 9)] == 1.2  # the pre-existing one renumbered behind it


# --- file availability polling (§5.2/§6.7, B.3) — GraphQL wiring only; the ---
# --- actual poll/reconcile logic has its own dedicated test_availability.py --

POLL_FILE_AVAILABILITY = """
    mutation { pollFileAvailability { episodesUpdated showsUpdated } }
"""

BACKFILL_FILE_AVAILABILITY = """
    mutation { backfillFileAvailability { episodesUpdated showsUpdated } }
"""

AUDIT_LOCAL_FILES = """
    mutation {
      auditLocalFiles {
        episodesCorrected
        showsCorrected
        orphanFiles { showId path parsedSeason parsedEpisode }
        untrackedShows { service title externalId path }
      }
    }
"""

AUDIT_LOCAL_FILES_FOR_SHOW = """
    mutation($id: ID!) {
      auditLocalFilesForShow(showId: $id) {
        episodesCorrected
        showsCorrected
        orphanFiles { showId path parsedSeason parsedEpisode }
        untrackedShows { service title externalId path }
      }
    }
"""

RECOMMENDED_INTERVAL_QUERY = """
    query { recommendedAvailabilityPollIntervalSeconds }
"""

POLL_ANIME_SCHEDULE = """
    mutation { pollAnimeSchedule { episodesUpdated flagged } }
"""

POLL_LOCAL_SERVICE_PRESENCE = """
    mutation { pollLocalServicePresence { showsUpdated } }
"""

POLL_CATALOG_SERVICE_PRESENCE = """
    mutation { pollCatalogServicePresence { showsUpdated } }
"""

RECONCILE_EPISODE_MOVIE_LINKS = """
    mutation {
      reconcileEpisodeMovieLinks { matched flagged unmatched availabilitySynced }
    }
"""

BACKFILL_TVDB_IDS = """
    mutation { backfillTvdbIds { showsUpdated } }
"""


async def test_poll_file_availability_returns_zero_with_nothing_configured(client):
    # No Sonarr/Radarr credentials in the client fixture's default config (§4.9's
    # own "not configured, same as not linked" guard) — a clean no-op, not an error.
    data = await gql(client, POLL_FILE_AVAILABILITY, headers=auth_headers())
    assert data["pollFileAvailability"] == {"episodesUpdated": 0, "showsUpdated": 0}


async def test_backfill_file_availability_wiring_returns_zero_with_nothing_configured(client):
    # Same not-configured no-op guard applies to the manual backfill mutation —
    # its own event-processing/checkpoint-ignoring logic is test_availability.py's
    # job (test_backfill_sonarr_ignores_an_existing_checkpoint_and_walks_full_history
    # et al.); this only locks in that the mutation is wired to availability.py's
    # backfill_file_availability(), not poll_file_availability().
    data = await gql(client, BACKFILL_FILE_AVAILABILITY, headers=auth_headers())
    assert data["backfillFileAvailability"] == {"episodesUpdated": 0, "showsUpdated": 0}


async def test_poll_local_service_presence_returns_zero_with_no_tracked_shows(client):
    # Actual rollup logic is test_service_presence.py's job; this only locks
    # in that the mutation is wired to service_presence.refresh_local_presence().
    data = await gql(client, POLL_LOCAL_SERVICE_PRESENCE, headers=auth_headers())
    assert data["pollLocalServicePresence"] == {"showsUpdated": 0}


async def test_poll_catalog_service_presence_returns_zero_with_nothing_configured(client):
    # Same not-configured no-op guard as pollFileAvailability — actual
    # catalog-matching logic is test_service_presence.py's job.
    data = await gql(client, POLL_CATALOG_SERVICE_PRESENCE, headers=auth_headers())
    assert data["pollCatalogServicePresence"] == {"showsUpdated": 0}


async def test_backfill_tvdb_ids_returns_zero_with_no_candidates(client):
    # Actual Fribb reverse-lookup logic is test_tvdb_backfill.py's job;
    # this only locks in that the mutation is wired to
    # tvdb_backfill.backfill_tvdb_ids().
    data = await gql(client, BACKFILL_TVDB_IDS, headers=auth_headers())
    assert data["backfillTvdbIds"] == {"showsUpdated": 0}


async def test_backfill_tvdb_ids_asks_you_end_to_end(client, monkeypatch):
    """Fribb alone is one source (R1.14a, R3.7e, 2026-09-30): the id is a review, not a link;
    your "yes" links it."""
    from lcars import fribb, reviews

    show = await add_show_without_tvdb(client, titleRomaji="Akame ga Kill!", anilistId=20613)
    monkeypatch.setattr(
        fribb, "load_dataset", lambda: [{"anilist_id": 20613, "tvdb_id": 279328}]
    )
    data = await gql(client, BACKFILL_TVDB_IDS, headers=auth_headers())
    assert data["backfillTvdbIds"] == {"showsUpdated": 0}
    assert await _external_id_url(client, show["id"], "tvdb") is None
    conn = db.get_connection()
    review = conn.execute("SELECT id FROM pending_review WHERE entity_id = ? AND field ="
                          " 'tvdb_candidate'", (show["id"],)).fetchone()
    reviews.resolve_choice(conn, review["id"], "link_tvdb", "data", None)
    assert await _external_id_url(client, show["id"], "tvdb") == (
        "https://thetvdb.com/dereferrer/series/279328"
    )


async def test_reconcile_episode_movie_links_returns_zero_with_no_bonus_movie_episodes(client):
    # Actual derivation/availability-sync logic is test_episode_movie_link.py's
    # job; this only locks in that the mutation is wired to
    # episode_movie_link.reconcile_episode_movie_links() with the right shape.
    data = await gql(client, RECONCILE_EPISODE_MOVIE_LINKS, headers=auth_headers())
    assert data["reconcileEpisodeMovieLinks"] == {
        "matched": 0,
        "flagged": 0,
        "unmatched": 0,
        "availabilitySynced": 0,
    }


async def test_audit_local_files_wiring_returns_empty_with_nothing_configured(client):
    # Same not-configured no-op guard — the actual reconciliation/discovery logic
    # (including the filesystem-reading orphan pass) is test_local_audit.py's job;
    # this only locks in that the mutation is wired to local_audit.audit_local_files()
    # and that its nested OrphanFile/UntrackedRemoteShow types resolve through real
    # GraphQL with correct camelCase field names.
    data = await gql(client, AUDIT_LOCAL_FILES, headers=auth_headers())
    assert data["auditLocalFiles"] == {
        "episodesCorrected": 0,
        "showsCorrected": 0,
        "orphanFiles": [],
        "untrackedShows": [],
    }


async def test_audit_local_files_for_show_wiring_returns_empty_with_nothing_configured(client):
    # Same not-configured no-op guard as auditLocalFiles above — the actual
    # per-show reconciliation logic is test_local_audit.py's job
    # (audit_local_files_for_show); this only locks in that the mutation is
    # wired through with the right showId arg and result shape.
    show = await add_show(client)
    data = await gql(
        client, AUDIT_LOCAL_FILES_FOR_SHOW, {"id": show["id"]}, headers=auth_headers()
    )
    assert data["auditLocalFilesForShow"] == {
        "episodesCorrected": 0,
        "showsCorrected": 0,
        "orphanFiles": [],
        "untrackedShows": [],
    }


async def test_audit_local_files_for_show_raises_for_an_unknown_show(client):
    resp = await client.post(
        "/",
        json={"query": AUDIT_LOCAL_FILES_FOR_SHOW, "variables": {"id": "s-nope"}},
        headers=auth_headers(),
    )
    body = resp.json()
    assert "no such show" in body["errors"][0]["message"]


RECONCILE_ARR_STATE = """
    mutation {
      reconcileArrState {
        episodesCorrected showsCorrected showsCreated showsCreateFailed
        pausedShowIds resumedShowIds
      }
    }
"""


async def test_reconcile_arr_state_wiring_returns_zero_with_nothing_configured(client):
    # Same not-configured no-op guard as auditLocalFiles above — the actual
    # untracked-create/correction/monitored-reconcile logic is
    # test_local_audit.py's job (reconcile_arr_state); this only locks in
    # that the mutation is wired through with the right result shape.
    data = await gql(client, RECONCILE_ARR_STATE, headers=auth_headers())
    assert data["reconcileArrState"] == {
        "episodesCorrected": 0,
        "showsCorrected": 0,
        "showsCreated": 0,
        "showsCreateFailed": 0,
        "pausedShowIds": [],
        "resumedShowIds": [],
    }


async def test_reconcile_arr_state_pause_then_resume_remonitors_in_sonarr(client, monkeypatch):
    # Phase 6 (R5.6, R5.8): pausing unmonitors the show's last season in
    # Sonarr; resuming (watching) monitors that season's future episodes
    # again — per season, through the real setStatus mutation.
    show = await add_show(client, titleRomaji="Reconcile Test")
    await _create_season(client, show["id"], 1)
    await gql(
        client,
        'mutation($id: ID!) { linkShowExternalId(showId: $id, service: "tvdb",'
        ' externalId: "457078", url: "https://x") { service } }',
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    cfg = config.get_current()
    cfg.sonarr_url = "http://sonarr.test"
    cfg.sonarr_api_key = "test-key"

    updates = []

    class _FakeSonarrClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            pass

        def series_by_tvdb_id(self, tvdb_id):
            return {"id": 1, "tvdbId": 457078, "monitored": True,
                    "seasons": [{"seasonNumber": 1, "monitored": True}]}

        def episodes(self, series_id):
            return []

        def monitor_episodes(self, ids, monitored):
            pass

        def update_series(self, series):
            updates.append(dict(series))

    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: _FakeSonarrClient())

    # Pause — unmonitors in Sonarr.
    data = await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: PAUSED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["setStatus"]["status"] == "PAUSED"
    assert updates[-1]["seasons"][0]["monitored"] is False

    # Resume — reconcile-style: back to WATCHING, must re-monitor in Sonarr.
    data = await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["setStatus"]["status"] == "WATCHING"
    assert updates[-1]["seasons"][0]["monitored"] is True


RECENT_GRABS = """
    query($service: String!) {
      recentGrabs(service: $service) {
        service title releaseTitle date quality
        seasonNumber episodeNumber airDate filePath showId episodeId
      }
    }
"""


async def test_recent_grabs_returns_empty_with_nothing_configured(client):
    data = await gql(client, RECENT_GRABS, {"service": "sonarr"}, headers=auth_headers())
    assert data["recentGrabs"] == []


async def test_recent_grabs_resolves_show_id_and_file_path(client, monkeypatch):
    # 2026-09-19 — showId added alongside filePath so the mpv watched-status
    # flow can report from the Grabs page, not just the calendar/show page.
    show = await add_show(
        client, mediaShape="EPISODIC", trackingSpace="TV", titleRomaji="Grab Test"
    )
    await gql(
        client,
        'mutation($id: ID!) { linkShowExternalId(showId: $id, service: "tvdb",'
        ' externalId: "457078", url: "https://x") { service } }',
        {"id": show["id"]},
        headers=auth_headers(),
    )
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state,"
        " sonarr_season, sonarr_episode, file_path_sonarr, created_at, updated_at)"
        " VALUES ('e-grab01', ?, 1, 1, 'regular', 'unwatched', 1, 1,"
        " '/data/show/s01e01.mkv', 'x', 'x')",
        (show["id"],),
    )
    conn.commit()

    cfg = config.get_current()
    cfg.sonarr_url = "http://sonarr.test"
    cfg.sonarr_api_key = "test-key"

    fake = _FakeSonarrClient(history_page_result={
        "records": [{
            "eventType": "grabbed",
            "series": {"title": "Grab Test", "tvdbId": 457078},
            "sourceTitle": "Grab.Test.S01E01.mkv",
            "date": "2026-09-19T00:00:00Z",
            "quality": {"quality": {"name": "Bluray-1080p"}},
            "episode": {
                "seasonNumber": 1, "episodeNumber": 1, "airDateUtc": "2026-09-18T00:00:00Z",
            },
        }],
    })
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(client, RECENT_GRABS, {"service": "sonarr"}, headers=auth_headers())
    assert len(data["recentGrabs"]) == 1
    grab = data["recentGrabs"][0]
    assert grab["showId"] == show["id"]
    assert grab["filePath"] == "/data/show/s01e01.mkv"
    assert grab["episodeId"] == "e-grab01"  # the app marks / plays a grab stored on the device
    assert fake.history_event_type == 1  # grabs only: a purge must not crowd them out


async def _backlog_grab_setup(client, monkeypatch, grab_date):
    show = await add_show(
        client, mediaShape="EPISODIC", trackingSpace="TV", titleRomaji="Window Test"
    )
    await gql(
        client,
        'mutation($id: ID!) { linkShowExternalId(showId: $id, service: "tvdb",'
        ' externalId: "557078", url: "https://x") { service } }',
        {"id": show["id"]},
        headers=auth_headers(),
    )
    conn = db.get_connection()
    conn.execute("UPDATE show SET status = 'watching' WHERE id = ?", (show["id"],))
    for n in (1, 2):
        conn.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, state, available_via_sonarr,"
            " sonarr_season, sonarr_episode, file_path_sonarr, created_at, updated_at)"
            " VALUES (?, ?, 1, ?, 'regular', 'unwatched', 'available', 1, ?,"
            " '/data/w/x.mkv', 'x', 'x')",
            (f"e-win00{n}", show["id"], n, n),
        )
    conn.commit()
    cfg = config.get_current()
    cfg.sonarr_url = "http://sonarr.test"
    cfg.sonarr_api_key = "test-key"
    fake = _FakeSonarrClient(history_page_result={
        "records": [{
            "eventType": "grabbed",
            "series": {"title": "Window Test", "tvdbId": 557078},
            "date": grab_date,
            "episode": {"seasonNumber": 1, "episodeNumber": 2},
        }],
    })
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)


BACKLOG_WINDOW = (
    "{ backlog(grabbedWithinDays: 3) { edges { node { id } } } }"
)


async def test_backlog_grabbed_within_days_keeps_only_recent_grabs(client, monkeypatch):
    import datetime as _dt

    # Sonarr's form with a 7-digit fraction must parse too
    recent = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.1234567Z"
    )
    await _backlog_grab_setup(client, monkeypatch, recent)
    data = await gql(client, BACKLOG_WINDOW, headers=auth_headers())
    assert [e["node"]["id"] for e in data["backlog"]["edges"]] == ["e-win002"]


async def test_backlog_grabbed_within_days_ignores_old_grabs(client, monkeypatch):
    import datetime as _dt

    old = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(days=10)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    await _backlog_grab_setup(client, monkeypatch, old)
    data = await gql(client, BACKLOG_WINDOW, headers=auth_headers())
    assert data["backlog"]["edges"] == []


async def test_backlog_grabbed_within_days_sonarr_unconfigured_gives_nothing(client, monkeypatch):
    import datetime as _dt

    recent = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    await _backlog_grab_setup(client, monkeypatch, recent)
    config.get_current().sonarr_url = ""
    data = await gql(client, BACKLOG_WINDOW, headers=auth_headers())
    assert data["backlog"]["edges"] == []
    # without the window the same two episodes are the whole backlog (unchanged behaviour)
    data = await gql(client, "{ backlog { edges { node { id } } } }", headers=auth_headers())
    assert len(data["backlog"]["edges"]) == 2


PREVIEW_SHOW_BACKFILL = """
    query {
      previewShowBackfill { service title externalId trackingSpace mediaShape }
    }
"""

BACKFILL_UNTRACKED_SHOWS = """
    mutation {
      backfillUntrackedShows {
        created { showId service title }
        promoted { showId service title }
        failed { service title error }
      }
    }
"""


async def test_preview_show_backfill_wiring_returns_empty_with_nothing_configured(client):
    # Same not-configured no-op guard as auditLocalFiles — the actual
    # classification/computation logic is test_show_backfill.py's job; this
    # only locks in that the query is wired to show_backfill.preview_backfill()
    # and that BackfillPreviewItem resolves through real GraphQL with correct
    # camelCase field names/enum types.
    data = await gql(client, PREVIEW_SHOW_BACKFILL, headers=auth_headers())
    assert data["previewShowBackfill"] == []


async def test_backfill_untracked_shows_wiring_returns_empty_with_nothing_configured(client):
    # Same guard — actual creation/throttle/status-seed logic is
    # test_show_backfill.py's job; this only locks in that the mutation is
    # wired to show_backfill.backfill_untracked_shows() with the right shape.
    data = await gql(client, BACKFILL_UNTRACKED_SHOWS, headers=auth_headers())
    assert data["backfillUntrackedShows"] == {"created": [], "promoted": [], "failed": []}


POLL_UNTRACKED_SHOWS = """
    mutation { pollUntrackedShows { found newFindings resolvedFindings } }
"""

UNTRACKED_SHOW_FINDINGS = """
    query {
      untrackedShowFindings(first: 10) {
        edges {
          node {
            id service title externalId path trackingSpace mediaShape
            firstSeenAt lastSeenAt
          }
        }
      }
    }
"""


async def test_poll_untracked_shows_wiring_is_a_clean_no_op_with_nothing_configured(client):
    # Same guard as previewShowBackfill/backfillUntrackedShows above — the
    # actual reconciliation logic is test_untracked_sweep.py's job; this
    # only locks in that the mutation is wired to
    # untracked_sweep.sweep_untracked_shows() with the right shape.
    data = await gql(client, POLL_UNTRACKED_SHOWS, headers=auth_headers())
    assert data["pollUntrackedShows"] == {"found": 0, "newFindings": 0, "resolvedFindings": 0}

    findings = await gql(client, UNTRACKED_SHOW_FINDINGS, headers=auth_headers())
    assert findings["untrackedShowFindings"]["edges"] == []


async def test_untracked_show_findings_resolves_a_persisted_row_through_real_graphql(client):
    # Inserted directly (not via pollUntrackedShows) — this is purely
    # about UntrackedShowFindingConnection's own wiring (enum typing,
    # camelCase, nullable path), not the sweep's reconciliation logic.
    db.get_connection().execute(
        "INSERT INTO untracked_show_finding"
        " (id, service, external_id, title, path, tracking_space, media_shape,"
        "  first_seen_at, last_seen_at, created_at, updated_at)"
        " VALUES ('u-abc123', 'sonarr', '111', 'Found Show', '/data/anime/Found Show',"
        "  'anime', 'episodic', '2026-08-10T00:00:00Z', '2026-08-10T00:00:00Z',"
        "  '2026-08-10T00:00:00Z', '2026-08-10T00:00:00Z')"
    )
    db.get_connection().commit()

    data = await gql(client, UNTRACKED_SHOW_FINDINGS, headers=auth_headers())
    nodes = [e["node"] for e in data["untrackedShowFindings"]["edges"]]
    assert nodes == [
        {
            "id": "u-abc123",
            "service": "sonarr",
            "title": "Found Show",
            "externalId": "111",
            "path": "/data/anime/Found Show",
            "trackingSpace": "ANIME",
            "mediaShape": "EPISODIC",
            "firstSeenAt": "2026-08-10T00:00:00Z",
            "lastSeenAt": "2026-08-10T00:00:00Z",
        }
    ]


async def test_poll_anime_schedule_returns_zero_with_no_candidate_shows(client):
    # No watching+actively-airing anime shows in this fresh DB — candidates
    # is empty, so poll_anime_schedule() returns early without ever calling
    # animeschedule_client.fetch_raw_feed() (no real network call here). The
    # actual matching/reconciliation logic is test_animeschedule.py's job;
    # this only locks in that the mutation is wired to
    # animeschedule.poll_anime_schedule() with correct camelCase field names.
    data = await gql(client, POLL_ANIME_SCHEDULE, headers=auth_headers())
    assert data["pollAnimeSchedule"] == {"episodesUpdated": 0, "flagged": 0}


async def test_recommended_availability_poll_interval_defaults_to_baseline(client):
    data = await gql(client, RECOMMENDED_INTERVAL_QUERY, headers=auth_headers())
    assert data["recommendedAvailabilityPollIntervalSeconds"] == 3600


# --- per-integration service-health tracking (§6.7, B.6) ---------------------

SERVICE_HEALTH_QUERY = """
    query {
      serviceHealth {
        service status lastCheckedAt lastSuccessAt lastErrorMessage
      }
    }
"""


async def test_service_health_returns_unknown_for_every_tracked_service_by_default(client):
    # A fresh DB, nothing ever contacted — one entry per TrackedService,
    # not an empty list, all UNKNOWN.
    data = await gql(client, SERVICE_HEALTH_QUERY, headers=auth_headers())
    entries = data["serviceHealth"]
    assert {e["service"] for e in entries} == {
        "SONARR",
        "RADARR",
        "ANILIST",
        "ANIMESCHEDULE",
        "MAL",
    }
    assert all(e["status"] == "UNKNOWN" for e in entries)
    assert all(e["lastCheckedAt"] is None for e in entries)


async def test_episode_availability_fields_resolve_through_real_graphql(client, migrated_db):
    # Locks in the AvailabilityStatus enum's own DB<->GraphQL value mapping
    # (resolvers.py's ENUMS list) — a real gap class this project has hit before
    # (a missing _enum() registration is invisible to schema validation, only
    # surfaces at actual query time).
    show = await add_show(client, titleRomaji="Availability Fields")
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state,"
        " available_via_sonarr, file_path_sonarr, created_at, updated_at)"
        " VALUES ('e-avf001', ?, 1, 1, 'regular', 'unwatched', 'available', '/data/x.mkv',"
        " '2026-08-09T00:00:00Z', '2026-08-09T00:00:00Z')",
        (show["id"],),
    )
    conn.commit()
    data = await gql(
        client,
        """
        query($id: ID!) {
          episode(id: $id) {
            availableViaSonarr availableViaRadarr filePathSonarr filePathRadarr availableLocally
          }
        }
        """,
        {"id": "e-avf001"},
        headers=auth_headers(),
    )
    assert data["episode"]["availableViaSonarr"] == "AVAILABLE"
    assert data["episode"]["availableViaRadarr"] == "UNAVAILABLE"
    assert data["episode"]["filePathSonarr"] == "/data/x.mkv"
    assert data["episode"]["filePathRadarr"] is None
    assert data["episode"]["availableLocally"] is True


# --- B.14 cross-service show-merge (pollShowMerges: discovery only, 2026-08-12) --

POLL_SHOW_MERGES = """
    mutation { pollShowMerges { candidatesFound reviewsOpened } }
"""

SHOW_MERGES = """
    query {
      showMerges(first: 10) {
        edges {
          node {
            id matchedOn manifest mergedAt reversedAt reversedByClient
            winnerShow { id primaryTitle tracked }
            loserShow { id primaryTitle tracked }
          }
        }
      }
    }
"""

APPLY_SHOW_MERGE = """
    mutation($winnerId: ID!, $loserId: ID!, $matchedOn: String!) {
      applyShowMerge(winnerId: $winnerId, loserId: $loserId, matchedOn: $matchedOn) {
        id matchedOn mergedAt
        winnerShow { id tracked }
        loserShow { id tracked }
      }
    }
"""


async def test_poll_show_merges_wiring_is_a_clean_no_op_with_nothing_to_review(client):
    # Actual detection logic is test_show_merge.py's job — this only locks
    # in that the mutation is wired to show_merge.sweep_show_merges() with
    # the right shape.
    data = await gql(client, POLL_SHOW_MERGES, headers=auth_headers())
    assert data["pollShowMerges"] == {"candidatesFound": 0, "reviewsOpened": 0}

    merges = await gql(client, SHOW_MERGES, headers=auth_headers())
    assert merges["showMerges"]["edges"] == []


async def test_poll_show_merges_opens_a_review_rather_than_merging(client, migrated_db):
    # 2026-08-12 — real false positives found live before this mutation
    # ever ran against production (see show_merge.py's own module
    # docstring): pollShowMerges no longer merges anything itself, only
    # opens a pending_review entry for a human to act on separately.
    winner = await add_show_without_tvdb(client, titleRomaji="Mebius Dust", trackingSpace="ANIME")
    loser = await add_show_without_tvdb(
        client, titleRomaji="Mebius Dust", trackingSpace="TV", mediaShape="EPISODIC"
    )
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'anilist', '108992', 'https://x', 'x')",
        (winner["id"],),
    )
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'tvdb', '111', 'https://x', 'x')",
        (loser["id"],),
    )
    conn.commit()

    poll_data = await gql(client, POLL_SHOW_MERGES, headers=auth_headers())
    assert poll_data["pollShowMerges"] == {"candidatesFound": 1, "reviewsOpened": 1}

    # Nothing merged — both shows untouched, showMerges log still empty.
    merges = await gql(client, SHOW_MERGES, headers=auth_headers())
    assert merges["showMerges"]["edges"] == []
    loser_data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tracked } }",
        {"id": loser["id"]},
        headers=auth_headers(),
    )
    assert loser_data["show"]["tracked"] is True

    reviews = await _pending_reviews_for(client, loser["id"])
    assert len(reviews) == 1
    assert reviews[0]["field"] == "cross_service_merge"
    assert winner["id"] in reviews[0]["proposedValueChain"]


async def test_apply_show_merge_requires_a_resolving_client(client, migrated_db):
    winner = await add_show_without_tvdb(client, titleRomaji="Apply Auth", trackingSpace="ANIME")
    loser = await add_show_without_tvdb(
        client, titleRomaji="Apply Auth", trackingSpace="TV", mediaShape="EPISODIC"
    )
    resp = await client.post(
        "/",
        json={
            "query": APPLY_SHOW_MERGE,
            "variables": {"winnerId": winner["id"], "loserId": loser["id"], "matchedOn": "test"},
        },
        headers=auth_headers(client_name="sonarr_sync"),
    )
    body = resp.json()
    assert "errors" in body
    assert "cannot apply a show merge" in body["errors"][0]["message"]
    show_data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tracked } }",
        {"id": loser["id"]},
        headers=auth_headers(),
    )
    assert show_data["show"]["tracked"] is True  # untouched


async def test_apply_show_merge_performs_the_merge_and_resolves_the_review_through_real_graphql(
    client, migrated_db
):
    winner = await add_show_without_tvdb(client, titleRomaji="Mebius Dust", trackingSpace="ANIME")
    loser = await add_show_without_tvdb(
        client, titleRomaji="Mebius Dust", trackingSpace="TV", mediaShape="EPISODIC"
    )
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'anilist', '108992', 'https://x', 'x')",
        (winner["id"],),
    )
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'tvdb', '111', 'https://x', 'x')",
        (loser["id"],),
    )
    conn.commit()
    await gql(client, POLL_SHOW_MERGES, headers=auth_headers())  # opens the review

    data = await gql(
        client,
        APPLY_SHOW_MERGE,
        {"winnerId": winner["id"], "loserId": loser["id"], "matchedOn": "Mebius Dust"},
        headers=auth_headers("data"),
    )
    node = data["applyShowMerge"]
    assert node["winnerShow"]["id"] == winner["id"]
    assert node["winnerShow"]["tracked"] is True
    assert node["loserShow"]["id"] == loser["id"]
    assert node["loserShow"]["tracked"] is False
    assert node["mergedAt"] is not None

    merges = await gql(client, SHOW_MERGES, headers=auth_headers())
    assert len(merges["showMerges"]["edges"]) == 1

    # Resolved, so the default (unresolved-only) query no longer lists it —
    # the includeResolved:true query below is the one that still can.
    reviews = await _pending_reviews_for(client, loser["id"])
    assert reviews == []
    resolved = await gql(
        client,
        "query { pendingReviews(includeResolved: true) {"
        " edges { node { entityId resolvedAt resolvedByClient } } } }",
        headers=auth_headers(),
    )
    row = next(
        e["node"]
        for e in resolved["pendingReviews"]["edges"]
        if e["node"]["entityId"] == loser["id"]
    )
    assert row["resolvedAt"] is not None
    assert row["resolvedByClient"] == "DATA"


async def test_apply_show_merge_succeeds_when_winner_already_absorbed_a_different_loser(
    client, migrated_db
):
    """merge_shows handles service overlap by skipping duplicates, so
    absorbing a second loser with the same service works."""
    winner = await add_show_without_tvdb(client, titleRomaji="Twice Claimed", trackingSpace="ANIME")
    loser_a = await add_show_without_tvdb(
        client, titleRomaji="Twice Claimed", trackingSpace="TV", mediaShape="EPISODIC"
    )
    loser_b = await add_show_without_tvdb(
        client, titleRomaji="Twice Claimed Too", trackingSpace="TV", mediaShape="EPISODIC"
    )
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'anilist', '108992', 'https://x', 'x')",
        (winner["id"],),
    )
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'tvdb', '111', 'https://x', 'x')",
        (loser_a["id"],),
    )
    conn.execute(
        "INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'tvdb', '222', 'https://x', 'x')",
        (loser_b["id"],),
    )
    conn.commit()
    await gql(
        client,
        APPLY_SHOW_MERGE,
        {"winnerId": winner["id"], "loserId": loser_a["id"], "matchedOn": "test"},
        headers=auth_headers("data"),
    )

    data = await gql(
        client,
        APPLY_SHOW_MERGE,
        {"winnerId": winner["id"], "loserId": loser_b["id"], "matchedOn": "test"},
        headers=auth_headers("data"),
    )
    assert data["applyShowMerge"]["id"] is not None
    show_data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tracked } }",
        {"id": loser_b["id"]},
        headers=auth_headers(),
    )
    assert show_data["show"]["tracked"] is False  # demoted by merge


async def test_reverse_show_merge_requires_a_client_header(client, migrated_db):
    winner = await add_show_without_tvdb(client, titleRomaji="Reverse Me", trackingSpace="ANIME")
    loser = await add_show_without_tvdb(
        client, titleRomaji="Reverse Me", trackingSpace="TV", mediaShape="EPISODIC"
    )
    from lcars import show_merge

    merge_id = show_merge.merge_shows(db.get_connection(), winner["id"], loser["id"], "test")
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { reverseShowMerge(id: $id) { id } }",
            "variables": {"id": merge_id},
        },
        headers=auth_headers(client_name=None),
    )
    assert resp.status_code == 400
    body = resp.json()
    assert "errors" in body
    assert "X-LCARS-Client" in body["errors"][0]["message"]


async def test_reverse_show_merge_rejects_an_unknown_id(client):
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!) { reverseShowMerge(id: $id) { id } }",
            "variables": {"id": "y-ghost1"},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "no such show_merge" in body["errors"][0]["message"]


async def test_reverse_show_merge_restores_the_loser_through_real_graphql(client, migrated_db):
    winner = await add_show_without_tvdb(client, titleRomaji="Restore Me", trackingSpace="ANIME")
    loser = await add_show_without_tvdb(
        client, titleRomaji="Restore Me", trackingSpace="TV", mediaShape="EPISODIC"
    )
    from lcars import show_merge

    merge_id = show_merge.merge_shows(db.get_connection(), winner["id"], loser["id"], "test")

    data = await gql(
        client,
        "mutation($id: ID!) { reverseShowMerge(id: $id) { id reversedAt reversedByClient } }",
        {"id": merge_id},
        headers=auth_headers("data"),
    )
    result = data["reverseShowMerge"]
    assert result["id"] == merge_id
    assert result["reversedAt"] is not None
    assert result["reversedByClient"] == "data"

    show_data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { tracked } }",
        {"id": loser["id"]},
        headers=auth_headers(),
    )
    assert show_data["show"]["tracked"] is True


async def test_show_availability_fields_resolve_through_real_graphql(client, migrated_db):
    show = await add_show(
        client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="Availability Movie"
    )
    conn = db.get_connection()
    conn.execute("UPDATE show SET available_via_radarr = 'downloading' WHERE id = ?", (show["id"],))
    conn.commit()
    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { availableViaRadarr filePathRadarr availableLocally }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["availableViaRadarr"] == "DOWNLOADING"
    assert data["show"]["filePathRadarr"] is None
    assert data["show"]["availableLocally"] is False


# --- reconcileWatchProgress (B.15, live-caught 2026-08-12) --------------------

RECONCILE_WATCH_PROGRESS = """
mutation {
  reconcileWatchProgress {
    seasonsChecked
    notMatchedOnAnilist
    showsStatusUpdated
    episodesBackfilled
    ambiguousAnilistIdConflicts
  }
}
"""


async def test_reconcile_watch_progress_no_op_when_anilist_not_configured(client):
    data = await gql(client, RECONCILE_WATCH_PROGRESS, headers=auth_headers())
    assert data["reconcileWatchProgress"] == {
        "seasonsChecked": 0,
        "notMatchedOnAnilist": 0,
        "showsStatusUpdated": 0,
        "episodesBackfilled": 0,
        "ambiguousAnilistIdConflicts": 0,
    }


async def test_reconcile_watch_progress_backfills_and_corrects_status_through_real_graphql(
    client, monkeypatch
):
    _seed_list_baselines()  # steady state: a list value with no baseline is an edit
    # The actual live-caught scenario: a show LCARS thinks is COMPLETED with
    # every episode UNWATCHED, while AniList's own real list says CURRENT
    # with real progress — reconciling should fix both, end to end, through
    # the real mutation and resolvers, not called as a bare Python function.
    show = await add_show(
        client, mediaShape="EPISODIC", trackingSpace="ANIME", titleRomaji="Reconcile Me"
    )
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # Season inserted directly (not via setSeasonMapping/_link_season_anilist)
    # deliberately — setSeasonMapping's own new-season branch now runs the
    # auto-sync "new season added -> reopen a completed show" rule
    # (todo.md, 2026-08-16), which would flip status back to WATCHING right
    # here and make this test's own reconcileWatchProgress call redundant
    # for the status half. This test is specifically about
    # reconcileWatchProgress's own status-correction path, so its setup
    # stays isolated from that other mechanism.
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO season"
        " (id, show_id, season_number, anilist_id, source, matched, manual_override,"
        "  created_at, updated_at)"
        " VALUES ('z-recon1', ?, 1, 555, 'manual', 1, 1, 'x', 'x')",
        (show["id"],),
    )
    # S3: _apply_remote_list now reads from season_external_id, not season.anilist_id
    conn.execute(
        "INSERT INTO season_external_id (season_id, service, external_id, created_at)"
        " VALUES ('z-recon1', 'anilist', 555, 'x')"
    )
    for ep in (1, 2, 3):
        conn.execute(
            "INSERT INTO episode"
            " (id, show_id, season, episode, kind, air_date_utc, created_at, updated_at)"
            " VALUES (?, ?, 1, ?, 'regular', '2020-01-01T00:00:00Z', 'x', 'x')",
            (f"e-recon{ep}", show["id"], ep),
        )
    conn.commit()

    config.set_current(_authenticated_config())
    monkeypatch.setattr(
        anilist_client,
        "fetch_my_anime_list",
        lambda token: [
            {"anilist_id": 555, "status": "CURRENT", "progress": 2, "format": "TV", "title": "x"}
        ],
    )

    data = await gql(client, RECONCILE_WATCH_PROGRESS, headers=auth_headers())
    assert data["reconcileWatchProgress"] == {
        "seasonsChecked": 1,
        "notMatchedOnAnilist": 0,
        "showsStatusUpdated": 1,
        "episodesBackfilled": 2,
        "ambiguousAnilistIdConflicts": 0,
    }

    show_data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert show_data["show"]["status"] == "WATCHING"

    ep_data = await gql(
        client,
        "query($id: ID!) { episode(id: $id) { state } }",
        {"id": "e-recon1"},
        headers=auth_headers(),
    )
    assert ep_data["episode"]["state"] == "WATCHED"
    ep3_data = await gql(
        client,
        "query($id: ID!) { episode(id: $id) { state } }",
        {"id": "e-recon3"},
        headers=auth_headers(),
    )
    assert ep3_data["episode"]["state"] == "UNWATCHED"  # beyond progress=2, untouched


async def test_reconcile_watch_progress_never_marks_an_unaired_episode_watched(client, monkeypatch):
    _seed_list_baselines()  # steady state: a list value with no baseline is an edit
    # Fix 3, 2026-08-19 — the real Ascendance of a Bookworm bug: AniList's
    # own progress/status can be ahead of an episode's real air date (a
    # premature total-episode count, a stray click). Episode 3 here has a
    # real, future air_date_utc; AniList reports progress=3 and COMPLETED
    # anyway. Reconcile must leave episode 3 unwatched, the show WATCHING
    # (not COMPLETED), and episodes 1-2 (already aired) genuinely backfilled.
    show = await add_show(
        client, mediaShape="EPISODIC", trackingSpace="ANIME", titleRomaji="Still Airing"
    )
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO season"
        " (id, show_id, season_number, anilist_id, source, matched, manual_override,"
        "  created_at, updated_at)"
        " VALUES ('z-recon2', ?, 1, 556, 'manual', 1, 1, 'x', 'x')",
        (show["id"],),
    )
    # S3: _apply_remote_list now reads from season_external_id, not season.anilist_id
    conn.execute(
        "INSERT INTO season_external_id (season_id, service, external_id, created_at)"
        " VALUES ('z-recon2', 'anilist', 556, 'x')"
    )
    future = (datetime.now(UTC) + timedelta(days=7)).isoformat()
    for ep, air_date in ((1, "2020-01-01T00:00:00Z"), (2, None), (3, future)):
        conn.execute(
            "INSERT INTO episode"
            " (id, show_id, season, episode, kind, air_date_utc, created_at, updated_at)"
            " VALUES (?, ?, 1, ?, 'regular', ?, 'x', 'x')",
            (f"e-rcn2-{ep}", show["id"], ep, air_date),
        )
    conn.commit()

    config.set_current(_authenticated_config())
    monkeypatch.setattr(
        anilist_client,
        "fetch_my_anime_list",
        lambda token: [
            {"anilist_id": 556, "status": "COMPLETED", "progress": 3, "format": "TV", "title": "x"}
        ],
    )

    data = await gql(client, RECONCILE_WATCH_PROGRESS, headers=auth_headers())
    assert data["reconcileWatchProgress"]["episodesBackfilled"] == 2  # not ep 3

    show_data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert show_data["show"]["status"] == "WATCHING"  # never COMPLETED off an unaired episode

    ep3_data = await gql(
        client,
        "query($id: ID!) { episode(id: $id) { state } }",
        {"id": "e-rcn2-3"},
        headers=auth_headers(),
    )
    assert ep3_data["episode"]["state"] == "UNWATCHED"


# --- B.5.1: Sonarr/Radarr webhook routes --------------------------------
#
# Route-level: auth, routing (GraphQL at "/" still works alongside the two
# new routes), and the "unconfigured secret = closed route" default. The
# apply logic itself (episodes list, Test-event handling, checkpoint
# isolation) is covered directly in test_availability.py — these confirm
# the transport layer wires it up correctly, not re-derive that coverage.


def _sonarr_grab_payload(tvdb_id):
    return {
        "eventType": "Grab",
        "series": {"id": 1, "title": "Test Show", "tvdbId": tvdb_id},
        "episodes": [{"id": 1, "seasonNumber": 1, "episodeNumber": 1}],
    }


def _radarr_grab_payload(tmdb_id):
    return {
        "eventType": "Grab",
        "movie": {"id": 1, "title": "Test Movie", "tmdbId": tmdb_id},
    }


async def test_sonarr_webhook_route_rejects_missing_secret(webhook_client):
    resp = await webhook_client.post("/webhooks/sonarr", json=_sonarr_grab_payload(1))
    assert resp.status_code == 401


async def test_sonarr_webhook_route_rejects_wrong_secret(webhook_client):
    resp = await webhook_client.post(
        "/webhooks/sonarr",
        json=_sonarr_grab_payload(1),
        headers={"X-Lcars-Webhook-Secret": "not-the-real-secret"},
    )
    assert resp.status_code == 401


async def test_sonarr_webhook_route_unconfigured_secret_stays_closed(client):
    """The plain `client` fixture (BEARER_TOKEN only, no webhook secrets)
    — confirms an unconfigured route rejects everything, same as
    BearerTokenMiddleware's own `secret is None` guard, rather than
    accepting any request once no secret is set."""
    resp = await client.post(
        "/webhooks/sonarr",
        json=_sonarr_grab_payload(1),
        headers={"X-Lcars-Webhook-Secret": ""},
    )
    assert resp.status_code == 401


async def test_sonarr_webhook_route_applies_with_correct_secret(webhook_client, migrated_db):
    show = await add_show(webhook_client, trackingSpace="TV", tvdbId=12345)
    _insert_next_up_episode(
        migrated_db, "e-whkr01", show["id"], season=1, episode=1, available=False
    )

    resp = await webhook_client.post(
        "/webhooks/sonarr",
        json=_sonarr_grab_payload(12345),
        headers={"X-Lcars-Webhook-Secret": SONARR_WEBHOOK_SECRET},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "episodes_updated": 1}

    data = await gql(
        webhook_client,
        "query($id: ID!) { episode(id: $id) { availableViaSonarr } }",
        {"id": "e-whkr01"},
        headers=auth_headers(),
    )
    assert data["episode"]["availableViaSonarr"] == "DOWNLOADING"


async def test_sonarr_webhook_route_test_event_returns_200_with_no_side_effect(webhook_client):
    """The real requirement this route exists to satisfy: Sonarr won't
    save a webhook connection whose Test click doesn't get a success
    response back."""
    resp = await webhook_client.post(
        "/webhooks/sonarr",
        json={
            "eventType": "Test",
            "series": {"id": 1, "title": "Test Title", "tvdbId": 1234},
            "episodes": [{"id": 123, "seasonNumber": 1, "episodeNumber": 1}],
        },
        headers={"X-Lcars-Webhook-Secret": SONARR_WEBHOOK_SECRET},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "episodes_updated": 0}


async def test_sonarr_webhook_route_malformed_body_returns_200_not_500(webhook_client):
    resp = await webhook_client.post(
        "/webhooks/sonarr",
        content=b"not json",
        headers={
            "X-Lcars-Webhook-Secret": SONARR_WEBHOOK_SECRET,
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200


async def test_sonarr_webhook_route_apply_failure_rolls_back_and_does_not_poison_the_connection(
    webhook_client, monkeypatch
):
    """A real risk found before deploy, not guessed at: `db.py` hands out
    one shared connection to the whole app. If `apply_sonarr_webhook`
    raises mid-write with no rollback, the dangling uncommitted write
    would ride along on the *next* unrelated `conn.commit()` anywhere
    else in the process — confirmed here by making a genuinely unrelated
    GraphQL mutation right after the failure and checking its own write
    is the only thing that landed."""
    show = await add_show(webhook_client, trackingSpace="TV", tvdbId=55555)

    def _boom(conn, payload):
        conn.execute("UPDATE show SET title_romaji = 'poisoned' WHERE id = ?", (show["id"],))
        raise RuntimeError("simulated mid-apply failure")

    monkeypatch.setattr(availability, "apply_sonarr_webhook", _boom)
    resp = await webhook_client.post(
        "/webhooks/sonarr",
        json=_sonarr_grab_payload(55555),
        headers={"X-Lcars-Webhook-Secret": SONARR_WEBHOOK_SECRET},
    )
    assert resp.status_code == 200

    # An unrelated mutation, right after — if the dangling write wasn't
    # rolled back, this commit would carry it along too.
    await gql(
        webhook_client,
        "mutation($id: ID!) { setStatus(showId: $id, status: WATCHING) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )

    data = await gql(
        webhook_client,
        "query($id: ID!) { show(id: $id) { titleRomaji status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["titleRomaji"] != "poisoned"
    assert data["show"]["status"] == "WATCHING"


async def test_radarr_webhook_route_applies_with_correct_secret(webhook_client):
    show = await add_show(
        webhook_client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="A Movie", tmdbId=54321
    )

    resp = await webhook_client.post(
        "/webhooks/radarr",
        json=_radarr_grab_payload(54321),
        headers={"X-Lcars-Webhook-Secret": RADARR_WEBHOOK_SECRET},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "shows_updated": 1}

    data = await gql(
        webhook_client,
        "query($id: ID!) { show(id: $id) { availableViaRadarr } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["availableViaRadarr"] == "DOWNLOADING"


async def test_radarr_webhook_route_wrong_secret_does_not_authorize_sonarrs_route(webhook_client):
    """Each service's secret is genuinely its own — Sonarr's secret must
    not double as Radarr's, or a leak of one compromises both routes."""
    resp = await webhook_client.post(
        "/webhooks/radarr",
        json=_radarr_grab_payload(1),
        headers={"X-Lcars-Webhook-Secret": SONARR_WEBHOOK_SECRET},
    )
    assert resp.status_code == 401


async def test_graphql_still_answers_at_root_alongside_webhook_routes(webhook_client):
    """Routing sanity: adding the two webhook routes must not shadow or
    break GraphQL's own existing root path."""
    resp = await webhook_client.post(
        "/", json={"query": "{ shows { edges { node { id } } } }"}, headers=auth_headers()
    )
    assert resp.status_code == 200


async def test_graphql_get_explorer_still_works_through_the_new_router(webhook_client):
    """`Mount("/", ...)` rewrites the ASGI scope before delegating to
    Ariadne's own app — GET (the playground/explorer) is a real, separate
    code path from POST (query execution) inside Ariadne, and nothing
    else in this file exercises it. Confirms the B.5.1 routing rework
    didn't silently break it."""
    resp = await webhook_client.get("/", headers=auth_headers())
    assert resp.status_code == 200
    assert "graphql" in resp.text.lower()


async def test_webhook_route_never_accepts_the_graphql_bearer_token(webhook_client):
    """The bearer token and the webhook secrets are deliberately different
    credentials — confirms BearerTokenMiddleware's own token doesn't
    accidentally satisfy the webhook route's header check."""
    resp = await webhook_client.post(
        "/webhooks/sonarr",
        json=_sonarr_grab_payload(1),
        headers={"X-Lcars-Webhook-Secret": BEARER_TOKEN},
    )
    assert resp.status_code == 401


# --- pollAnilistActivity (B.5.3, 2026-08-13) -----------------------------

POLL_ANILIST_ACTIVITY = """
mutation {
  pollAnilistActivity {
    activitiesSeen
    reconcileResult {
      seasonsChecked
      notMatchedOnAnilist
      showsStatusUpdated
      episodesBackfilled
      ambiguousAnilistIdConflicts
    }
  }
}
"""


async def test_poll_anilist_activity_no_op_when_anilist_not_configured(client):
    data = await gql(client, POLL_ANILIST_ACTIVITY, headers=auth_headers())
    assert data["pollAnilistActivity"] == {"activitiesSeen": 0, "reconcileResult": None}


async def test_poll_anilist_activity_first_call_seeds_without_reconciling(client, monkeypatch):
    config.set_current(config.Config(anilist_access_token="tok-123", list_intake_enabled=True))
    monkeypatch.setattr(anilist_client, "fetch_viewer_id", lambda token: 24011)
    monkeypatch.setattr(
        anilist_client, "fetch_latest_activity_marker", lambda token, uid: (999, 1700000000)
    )
    data = await gql(client, POLL_ANILIST_ACTIVITY, headers=auth_headers())
    assert data["pollAnilistActivity"] == {"activitiesSeen": 0, "reconcileResult": None}


async def test_poll_anilist_activity_new_activity_returns_nested_reconcile_result(
    client, monkeypatch
):
    _seed_list_baselines()  # steady state: a list value with no baseline is an edit
    show = await add_show(client, anilistId=100, titleRomaji="Poll Test")
    await _link_season_anilist(client, show["id"], 1, 100)
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: COMPLETED) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    config.set_current(config.Config(anilist_access_token="tok-123", list_intake_enabled=True))
    monkeypatch.setattr(anilist_client, "fetch_viewer_id", lambda token: 24011)
    # A checkpoint already exists (the "not first call" path) — seed it
    # directly rather than via a second mutation round-trip.
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO anilist_activity_checkpoint"
        " (id, last_activity_id, last_activity_created_at, updated_at)"
        " VALUES (1, 500, 1700000000, 'x')"
    )
    conn.commit()
    monkeypatch.setattr(
        anilist_client,
        "fetch_activity_feed",
        lambda token, uid, since_id, since_created_at: [{"id": 501, "created_at": 1700000100}],
    )
    monkeypatch.setattr(
        anilist_client,
        "fetch_my_anime_list",
        lambda token: [{"anilist_id": 100, "status": "CURRENT", "progress": 0, "format": "TV"}],
    )

    data = await gql(client, POLL_ANILIST_ACTIVITY, headers=auth_headers())

    assert data["pollAnilistActivity"]["activitiesSeen"] == 1
    assert data["pollAnilistActivity"]["reconcileResult"]["showsStatusUpdated"] == 1

    show_data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert show_data["show"]["status"] == "WATCHING"


# --- AniList synonyms + display-title override (2026-08-26) --------------------


def _insert_synonym(show_id: str, synonym: str) -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO show_synonym (show_id, synonym, created_at)"
        " VALUES (?, ?, '2026-08-26T00:00:00Z')",
        (show_id, synonym),
    )
    conn.commit()


_MEDIA_WITH_SYNONYMS = {
    "title": {"romaji": "Urusei Yatsura", "english": "Urusei Yatsura", "native": "うる星やつら"},
    "synonyms": ["Lamu", "Lum the Invader Girl", "Those Obnoxious Aliens", "  ", "Lamu"],
    "coverImage": {"large": None},
    "bannerImage": None,
    "description": None,
    "genres": ["Comedy"],
    "episodes": 195,
    "duration": 24,
    "idMal": 1293,
    "studios": {"nodes": []},
    "characters": {"edges": []},
    "relations": {"edges": []},
}


async def test_synonyms_synced_from_anilist_deduped_and_blank_stripped(client, monkeypatch):
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: _MEDIA_WITH_SYNONYMS)
    show = await add_show(client, titleRomaji="Urusei Yatsura", anilistId=1293)
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { synonyms } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # blank stripped, "Lamu" deduped, insert order preserved
    assert data["show"]["synonyms"] == [
        "Lamu",
        "Lum the Invader Girl",
        "Those Obnoxious Aliens",
    ]


async def test_synonyms_resync_is_idempotent_and_replaces(client, monkeypatch):
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: _MEDIA_WITH_SYNONYMS)
    show = await add_show(client, titleRomaji="Urusei Yatsura", anilistId=1293)
    # AniList later drops one synonym and adds another
    monkeypatch.setattr(
        anilist_client,
        "fetch_media",
        lambda *a, **kw: {**_MEDIA_WITH_SYNONYMS, "synonyms": ["Lamu", "Lamù"]},
    )
    await gql(
        client,
        "mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { synonyms } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["show"]["synonyms"] == ["Lamu", "Lamù"]  # replaced, not appended/duplicated


async def test_display_title_override_takes_precedence_then_clears(client):
    show = await add_show(client, titleRomaji="Urusei Yatsura", primaryTitle="ROMAJI")
    # default: the primaryTitle field
    assert show["displayTitle"] == "Urusei Yatsura"

    async def _display(**vars_):
        return await gql(
            client,
            "mutation($id: ID!, $t: String) { setDisplayTitle(showId: $id, title: $t)"
            " { displayTitle displayTitleOverride } }",
            {"id": show["id"], **vars_},
            headers=auth_headers(),
        )

    set_ = await _display(t="Lamu")
    assert set_["setDisplayTitle"]["displayTitle"] == "Lamu"
    assert set_["setDisplayTitle"]["displayTitleOverride"] == "Lamu"

    # all-whitespace clears it (falls back to the primaryTitle default)
    cleared = await _display(t="   ")
    assert cleared["setDisplayTitle"]["displayTitle"] == "Urusei Yatsura"
    assert cleared["setDisplayTitle"]["displayTitleOverride"] is None

    # explicit null also clears
    set_again = await _display(t="Lamu")
    assert set_again["setDisplayTitle"]["displayTitleOverride"] == "Lamu"
    nulled = await _display(t=None)
    assert nulled["setDisplayTitle"]["displayTitleOverride"] is None


async def test_search_matches_a_synonym(client):
    show = await add_show(client, titleRomaji="Urusei Yatsura")
    _insert_synonym(show["id"], "Lamu")
    data = await gql(
        client,
        "query($q: String!) { search(query: $q) { edges { node { id } } } }",
        {"q": "Lamu"},
        headers=auth_headers(),
    )
    ids_found = {e["node"]["id"] for e in data["search"]["edges"]}
    assert show["id"] in ids_found


async def test_confirm_hard_delete_matches_the_overridden_display_title(client, monkeypatch):
    show = await add_show(client, titleRomaji="Urusei Yatsura", primaryTitle="ROMAJI")
    await gql(
        client,
        "mutation($id: ID!) { setDisplayTitle(showId: $id, title: \"Lamu\") { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { softDeleteShow(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    await gql(
        client,
        "mutation($id: ID!) { requestHardDelete(showId: $id) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    conn = db.get_connection()
    conn.execute(
        "UPDATE show SET hard_delete_requested_at = '2000-01-01T00:00:00Z' WHERE id = ?",
        (show["id"],),
    )
    conn.commit()
    # the old romaji title must NOT satisfy the confirm — the override is the display title now
    resp = await client.post(
        "/",
        json={
            "query": "mutation($id: ID!, $t: String!)"
            " { confirmHardDelete(showId: $id, retypedTitle: $t) }",
            "variables": {"id": show["id"], "t": "Urusei Yatsura"},
        },
        headers=auth_headers(),
    )
    assert "doesn't match" in resp.json()["errors"][0]["message"]
    # the override string does
    data = await gql(
        client,
        "mutation($id: ID!, $t: String!)"
        " { confirmHardDelete(showId: $id, retypedTitle: $t) }",
        {"id": show["id"], "t": "Lamu"},
        headers=auth_headers(),
    )
    assert data["confirmHardDelete"] is True


# --- MAL episode-progress forward push + pollMalList (2026-08-26) --------------


async def test_add_watch_event_pushes_episode_progress_to_mal(client, monkeypatch):
    config.set_current(_mal_authenticated_config())
    calls = []
    monkeypatch.setattr(
        mal_client, "update_my_list_status", lambda token, mal_id, **kw: calls.append((mal_id, kw))
    )
    show = await add_show(client)
    await _link_season_mal(client, show["id"], 1, 111)
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, state, created_at, updated_at)"
        " VALUES ('e-malpr1', ?, 1, 1, 'regular', 'unwatched', 'x', 'x')",
        (show["id"],),
    )
    conn.commit()
    await gql(
        client,
        "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1) { id } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    # episode progress mirrored to MAL as num_watched_episodes (high-water = 1)
    assert (111, {"num_watched_episodes": 1}) in calls


async def test_poll_mal_list_applies_and_returns_result(client, monkeypatch):
    _seed_list_baselines()  # steady state: a list value with no baseline is an edit
    config.set_current(_mal_authenticated_config())
    show = await add_show(client)  # created 'planned' by default
    await _link_season_mal(client, show["id"], 1, 111)
    monkeypatch.setattr(
        mal_client,
        "fetch_my_list",
        lambda token: [{"mal_id": 111, "status": "watching", "num_watched_episodes": 0}],
    )
    data = await gql(
        client,
        "mutation { pollMalList { seasonsChecked showsStatusUpdated episodesBackfilled"
        " notMatchedOnMal ambiguousMalIdConflicts } }",
        headers=auth_headers(),
    )
    result = data["pollMalList"]
    assert result["seasonsChecked"] == 1
    assert result["showsStatusUpdated"] == 1  # planned -> watching from MAL
    row = await gql(
        client,
        "query($id: ID!) { show(id: $id) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert row["show"]["status"] == "WATCHING"


async def test_poll_mal_list_no_op_when_mal_not_authenticated(client, monkeypatch):
    monkeypatch.setattr(
        mal_client, "fetch_my_list", lambda token: (_ for _ in ()).throw(AssertionError("called"))
    )
    data = await gql(client, "mutation { pollMalList { seasonsChecked } }", headers=auth_headers())
    assert data["pollMalList"]["seasonsChecked"] == 0


# --- splitSeason (S6, 2026-09-03) ------------------------------------------


async def _setup_show_for_split(client, monkeypatch, *, n_seasons=1, eps_per_season=6):
    """Create a show with n_seasons, each having eps_per_season episodes with
    absolute numbers, abs ranges set, and AniList IDs mapped."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=[])

    episodes = []
    abs_num = 1
    for sn in range(1, n_seasons + 1):
        for ep in range(1, eps_per_season + 1):
            episodes.append({
                "seasonNumber": sn,
                "episodeNumber": ep,
                "absoluteEpisodeNumber": abs_num,
                "airDateUtc": None,
                "runtime": 24,
            })
            abs_num += 1

    fake = _FakeSonarrClient(series={"id": 42, "seriesType": "anime"}, episodes=episodes)
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="ANIME", tvdbId=555)

    # Set season mappings with AniList IDs and fill abs ranges
    for sn in range(1, n_seasons + 1):
        al_id = 100000 + sn
        await gql(
            client,
            "mutation($id: ID!, $sn: Int!, $al: Int!) {"
            " setSeasonMapping(showId: $id, seasonNumber: $sn, anilistId: $al) { id } }",
            {"id": show["id"], "sn": sn, "al": al_id},
            headers=auth_headers(),
        )

    # Fill abs ranges via direct DB write (simulates backfill)
    conn = db.get_connection()
    abs_num = 1
    for sn in range(1, n_seasons + 1):
        conn.execute(
            "UPDATE season SET abs_start = ?, abs_end = ? WHERE show_id = ? AND season_number = ?",
            (abs_num, abs_num + eps_per_season - 1, show["id"], sn),
        )
        abs_num += eps_per_season
    conn.commit()

    return show


SPLIT_MUTATION = (
    "mutation($id: ID!, $sn: Int!, $after: Int!, $al: Int, $mal: Int) {"
    " splitSeason(showId: $id, seasonNumber: $sn, afterEpisode: $after,"
    "   newAnilistId: $al, newMalId: $mal) {"
    "   lower { seasonNumber absStart absEnd anilistId }"
    "   upper { seasonNumber absStart absEnd anilistId }"
    "   seasonsShifted"
    " }"
    "}"
)


async def test_split_season_basic_no_cascade(client, monkeypatch):
    """Split the only season — no subsequent seasons to shift."""
    show = await _setup_show_for_split(client, monkeypatch, n_seasons=1, eps_per_season=6)

    data = await gql(
        client, SPLIT_MUTATION,
        {"id": show["id"], "sn": 1, "after": 3, "al": 200001, "mal": None},
        headers=auth_headers(),
    )
    result = data["splitSeason"]
    assert result["seasonsShifted"] == 0
    # Lower half: eps 1-3, abs 1-3, keeps original AL id
    assert result["lower"]["seasonNumber"] == 1
    assert result["lower"]["absStart"] == 1
    assert result["lower"]["absEnd"] == 3
    assert result["lower"]["anilistId"] == 100001  # original
    # Upper half: eps 4-6 → renumbered E1-E3, abs 4-6, new AL id
    assert result["upper"]["seasonNumber"] == 2
    assert result["upper"]["absStart"] == 4
    assert result["upper"]["absEnd"] == 6
    assert result["upper"]["anilistId"] == 200001

    # Verify episodes actually moved and renumbered
    eps = await gql(
        client,
        "query($id: ID!) { show(id: $id) {"
        " episodes { edges { node { season episode absoluteNumber } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    by_key = {(e["node"]["season"], e["node"]["episode"]): e["node"]
              for e in eps["show"]["episodes"]["edges"]}
    # Lower: S1E1..S1E3 unchanged
    assert by_key[(1, 1)]["absoluteNumber"] == 1
    assert by_key[(1, 3)]["absoluteNumber"] == 3
    # Upper: S2E1..S2E3 (was S1E4..S1E6)
    assert by_key[(2, 1)]["absoluteNumber"] == 4
    assert by_key[(2, 3)]["absoluteNumber"] == 6
    assert (1, 4) not in by_key  # moved away


async def test_split_season_with_cascade(client, monkeypatch):
    """Split S1 when S2 and S3 exist — they should shift to S3 and S4."""
    show = await _setup_show_for_split(client, monkeypatch, n_seasons=3, eps_per_season=4)

    data = await gql(
        client, SPLIT_MUTATION,
        {"id": show["id"], "sn": 1, "after": 2, "al": 200001, "mal": None},
        headers=auth_headers(),
    )
    result = data["splitSeason"]
    assert result["seasonsShifted"] == 2
    assert result["lower"]["seasonNumber"] == 1
    assert result["lower"]["absEnd"] == 2
    assert result["upper"]["seasonNumber"] == 2
    assert result["upper"]["absStart"] == 3
    assert result["upper"]["absEnd"] == 4

    # Verify the shifted seasons kept their abs ranges and AniList IDs
    seasons = await gql(
        client,
        "query($id: ID!) { show(id: $id) {"
        " seasons(first: 10) { edges { node { seasonNumber absStart absEnd anilistId } } } } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    by_sn = {s["node"]["seasonNumber"]: s["node"]
             for s in seasons["show"]["seasons"]["edges"]}
    # S3 (was S2): abs 5-8, AL 100002
    assert by_sn[3]["absStart"] == 5
    assert by_sn[3]["absEnd"] == 8
    assert by_sn[3]["anilistId"] == 100002
    # S4 (was S3): abs 9-12, AL 100003
    assert by_sn[4]["absStart"] == 9
    assert by_sn[4]["absEnd"] == 12
    assert by_sn[4]["anilistId"] == 100003


async def test_split_season_external_id_wired(client, monkeypatch):
    """The new season's AniList ID is written to season_external_id."""
    show = await _setup_show_for_split(client, monkeypatch, n_seasons=1, eps_per_season=4)

    await gql(
        client, SPLIT_MUTATION,
        {"id": show["id"], "sn": 1, "after": 2, "al": 200001, "mal": None},
        headers=auth_headers(),
    )
    conn = db.get_connection()
    new_season = conn.execute(
        "SELECT id FROM season WHERE show_id = ? AND season_number = 2",
        (show["id"],),
    ).fetchone()
    ext = conn.execute(
        "SELECT external_id FROM season_external_id WHERE season_id = ? AND service = 'anilist'",
        (new_season["id"],),
    ).fetchone()
    assert ext is not None
    assert str(ext["external_id"]) == "200001"


async def test_split_season_resolves_subdivision_review(client, monkeypatch):
    """An open season_subdivision review on the split season is auto-resolved."""
    show = await _setup_show_for_split(client, monkeypatch, n_seasons=1, eps_per_season=4)

    # Create a pending review manually
    conn = db.get_connection()
    season_id = conn.execute(
        "SELECT id FROM season WHERE show_id = ? AND season_number = 1",
        (show["id"],),
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO pending_review"
        " (id, entity_type, entity_id, field, proposed_value_chain,"
        "  source, created_at)"
        " VALUES ('r-test01', 'season', ?, 'season_subdivision',"
        "  'anilist=4,range_width=6', 'test', '2026-01-01')",
        (season_id,),
    )
    conn.commit()

    await gql(
        client, SPLIT_MUTATION,
        {"id": show["id"], "sn": 1, "after": 2, "al": 200001, "mal": None},
        headers=auth_headers(),
    )
    review = conn.execute(
        "SELECT resolved_at, resolution_note FROM pending_review WHERE id = 'r-test01'",
    ).fetchone()
    assert review["resolved_at"] is not None
    assert "splitSeason" in review["resolution_note"]


async def test_split_season_rejects_invalid_boundary(client, monkeypatch):
    """afterEpisode at the last ep or before the first ep is rejected."""
    show = await _setup_show_for_split(client, monkeypatch, n_seasons=1, eps_per_season=4)

    # afterEpisode = max episode (nothing in upper half)
    resp = await client.post(
        "/",
        json={
            "query": SPLIT_MUTATION,
            "variables": {"id": show["id"], "sn": 1, "after": 4, "al": None, "mal": None},
        },
        headers=auth_headers(),
    )
    body = resp.json()
    assert "errors" in body
    assert "strictly inside" in body["errors"][0]["message"]


async def test_split_season_watch_events_follow_episodes(client, monkeypatch):
    """Watch events on moved episodes are updated to the new season/episode."""
    show = await _setup_show_for_split(client, monkeypatch, n_seasons=1, eps_per_season=4)

    # Add a watch event on S1E3 (will become S2E1 after split at ep 2)
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO watch_event (id, show_id, season, episode, watched_at, created_at)"
        " VALUES ('w-test', ?, 1, 3, '2026-01-01', '2026-01-01')",
        (show["id"],),
    )
    conn.commit()

    await gql(
        client, SPLIT_MUTATION,
        {"id": show["id"], "sn": 1, "after": 2, "al": 200001, "mal": None},
        headers=auth_headers(),
    )

    # The watch event should now point to S2E1
    conn = db.get_connection()
    we = conn.execute(
        "SELECT season, episode FROM watch_event WHERE show_id = ?",
        (show["id"],),
    ).fetchone()
    assert we["season"] == 2
    assert we["episode"] == 1


# ---------------------------------------------------------------------------
# Art-fetch negative cache + staged fetch — GraphQL wiring
# (NEXT_UP.md "Art-fetch negative cache + throttle")
# ---------------------------------------------------------------------------


async def _add_anime_show_with_season_anilist(client, anilist_id=900001):
    show = await add_show(client, titleRomaji="Staged Art Show")
    await gql(
        client,
        """
        mutation($id: ID!, $al: Int!) {
          setSeasonMapping(showId: $id, seasonNumber: 1, anilistId: $al, malId: null) { id }
        }
        """,
        {"id": show["id"], "al": anilist_id},
        headers=auth_headers(),
    )
    data = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { seasons(first: 10) { edges { node { id anilistId } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    season_id = data["show"]["seasons"]["edges"][0]["node"]["id"]
    return show, season_id


async def test_fetch_show_art_for_seasons_wired_end_to_end(client, monkeypatch):
    show, season_id = await _add_anime_show_with_season_anilist(client)
    monkeypatch.setattr(
        anilist_client, "fetch_media",
        lambda *a, **kw: {
            "coverImage": {"large": "https://cdn/p.jpg", "extraLarge": None},
            "bannerImage": "https://cdn/b.jpg",
        },
    )

    data = await gql(
        client,
        """
        mutation($id: ID!, $seasonIds: [ID!]!) {
          fetchShowArtForSeasons(showId: $id, seasonIds: $seasonIds) {
            id artAssets { kind source url seasonId selected }
          }
        }
        """,
        {"id": show["id"], "seasonIds": [season_id]},
        headers=auth_headers(),
    )
    assets = data["fetchShowArtForSeasons"]["artAssets"]
    assert any(a["url"] == "https://cdn/p.jpg" and a["seasonId"] == season_id for a in assets)


async def test_fetch_show_art_for_seasons_skips_when_manual_priority_pending(client, monkeypatch):
    show, season_id = await _add_anime_show_with_season_anilist(client)
    called = []
    monkeypatch.setattr(
        anilist_client, "fetch_media",
        lambda *a, **kw: called.append(1) or {
            "coverImage": {"large": "https://cdn/p.jpg", "extraLarge": None},
            "bannerImage": None,
        },
    )

    with anilist_client.manual_priority():
        data = await gql(
            client,
            """
            mutation($id: ID!, $seasonIds: [ID!]!) {
              fetchShowArtForSeasons(showId: $id, seasonIds: $seasonIds) {
                id artAssets { url }
              }
            }
            """,
            {"id": show["id"], "seasonIds": [season_id]},
            headers=auth_headers(),
        )
    assert called == []
    assert data["fetchShowArtForSeasons"]["artAssets"] == []


async def test_fetch_show_art_show_level_skips_when_manual_priority_pending(client, monkeypatch):
    show = await add_show(client, titleRomaji="Staged Art Show 2", anilistId=None)
    called = []
    monkeypatch.setattr(
        anilist_client, "fetch_media",
        lambda *a, **kw: called.append(1) or None,
    )

    with anilist_client.manual_priority():
        await gql(
            client,
            "mutation($id: ID!) { fetchShowArtShowLevel(showId: $id) { id } }",
            {"id": show["id"]},
            headers=auth_headers(),
        )
    assert called == []


async def test_add_manual_art_url_selects_immediately(client):
    show = await add_show(client, titleRomaji="Manual Art Show")

    data = await gql(
        client,
        """
        mutation($id: ID!, $url: String!) {
          addManualArtUrl(showId: $id, kind: POSTER, url: $url) {
            id kind source url selected seasonId
          }
        }
        """,
        {"id": show["id"], "url": "https://cdn/manual-poster.jpg"},
        headers=auth_headers(),
    )
    asset = data["addManualArtUrl"]
    assert asset["source"] == "manual"
    assert asset["selected"] is True
    assert asset["seasonId"] is None

    refreshed = await gql(
        client, "query($id: ID!) { show(id: $id) { posterUrl posterArtNotFoundAt } }",
        {"id": show["id"]}, headers=auth_headers(),
    )
    assert refreshed["show"]["posterUrl"] == "https://cdn/manual-poster.jpg"
    assert refreshed["show"]["posterArtNotFoundAt"] is None


async def test_add_manual_art_url_with_episode_kind_does_not_touch_regular_poster(client):
    """episode_kind (2026-09-22) — a distinct cover for all of a show's
    SPECIAL/OVA/BONUS_MOVIE episodes, shared rather than per-episode.
    Setting one must never affect the show's own regular posterUrl."""
    show = await add_show(client, titleRomaji="Special Cover Show")
    await gql(
        client,
        """
        mutation($id: ID!, $url: String!) {
          addManualArtUrl(showId: $id, kind: POSTER, url: $url) { id }
        }
        """,
        {"id": show["id"], "url": "https://cdn/regular-poster.jpg"},
        headers=auth_headers(),
    )

    data = await gql(
        client,
        """
        mutation($id: ID!, $url: String!) {
          addManualArtUrl(showId: $id, kind: POSTER, url: $url, episodeKind: SPECIAL) {
            id source url selected episodeKind
          }
        }
        """,
        {"id": show["id"], "url": "https://cdn/special-poster.jpg"},
        headers=auth_headers(),
    )
    asset = data["addManualArtUrl"]
    assert asset["selected"] is True
    assert asset["episodeKind"] == "SPECIAL"

    refreshed = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { posterUrl specialPosterUrl ovaPosterUrl bonusMoviePosterUrl }
        }
        """,
        {"id": show["id"]}, headers=auth_headers(),
    )
    assert refreshed["show"]["posterUrl"] == "https://cdn/regular-poster.jpg"
    assert refreshed["show"]["specialPosterUrl"] == "https://cdn/special-poster.jpg"
    assert refreshed["show"]["ovaPosterUrl"] is None
    assert refreshed["show"]["bonusMoviePosterUrl"] is None


async def test_delete_special_art_asset_does_not_clear_regular_poster(client):
    show = await add_show(client, titleRomaji="Delete Special Art Show")
    await gql(
        client,
        """
        mutation($id: ID!, $url: String!) {
          addManualArtUrl(showId: $id, kind: POSTER, url: $url) { id }
        }
        """,
        {"id": show["id"], "url": "https://cdn/regular-poster.jpg"},
        headers=auth_headers(),
    )
    special = await gql(
        client,
        """
        mutation($id: ID!, $url: String!) {
          addManualArtUrl(showId: $id, kind: POSTER, url: $url, episodeKind: SPECIAL) { id }
        }
        """,
        {"id": show["id"], "url": "https://cdn/special-poster.jpg"},
        headers=auth_headers(),
    )

    await gql(
        client, "mutation($id: ID!) { deleteArtAsset(id: $id) }",
        {"id": special["addManualArtUrl"]["id"]}, headers=auth_headers(),
    )

    refreshed = await gql(
        client, "query($id: ID!) { show(id: $id) { posterUrl specialPosterUrl } }",
        {"id": show["id"]}, headers=auth_headers(),
    )
    assert refreshed["show"]["posterUrl"] == "https://cdn/regular-poster.jpg"
    assert refreshed["show"]["specialPosterUrl"] is None


async def test_delete_art_asset_removes_it(client):
    show = await add_show(client, titleRomaji="Delete Art Show")
    added = await gql(
        client,
        """
        mutation($id: ID!, $url: String!) {
          addManualArtUrl(showId: $id, kind: POSTER, url: $url) { id }
        }
        """,
        {"id": show["id"], "url": "https://cdn/to-delete.jpg"},
        headers=auth_headers(),
    )
    asset_id = added["addManualArtUrl"]["id"]

    data = await gql(
        client, "mutation($id: ID!) { deleteArtAsset(id: $id) }",
        {"id": asset_id}, headers=auth_headers(),
    )
    assert data["deleteArtAsset"] is True

    refreshed = await gql(
        client, "query($id: ID!) { show(id: $id) { artAssets { id } posterUrl } }",
        {"id": show["id"]}, headers=auth_headers(),
    )
    assert refreshed["show"]["artAssets"] == []
    assert refreshed["show"]["posterUrl"] is None


# ---------------------------------------------------------------------------
# amendShowArrLink — correcting a wrong TVDB id (2026-09-22)
# ---------------------------------------------------------------------------
# Real bug, user-caught: the resolver's parameters were camelCase
# (showId, newExternalId, deleteFiles), but Ariadne's convert_names_case
# passes snake_case kwargs to every resolver — this mutation raised
# "unexpected keyword argument 'show_id'" on every real call and had no
# test at any level to catch it.


class _FakeAmendSonarrClient:
    """Distinguishes the pre-add existence check (old tvdb id, for the
    delete step) from the post-lookup existence check (new tvdb id,
    inside _ensure_in_arr) by argument, so a single fake covers the
    whole amend_show_arr_link flow without needing real quality-profile/
    root-folder config (the "already in Sonarr's library" branch of
    _ensure_in_arr skips add_series entirely)."""

    def __init__(self, old_tvdb_id, new_tvdb_id, new_title="Correct Show"):
        self.old_tvdb_id = old_tvdb_id
        self.new_tvdb_id = new_tvdb_id
        self.new_title = new_title
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def lookup_series(self, term):
        self.calls.append(("lookup_series", term))
        return [{"tvdbId": self.new_tvdb_id, "title": self.new_title, "titleSlug": "correct-show"}]

    def series_by_tvdb_id(self, tvdb_id):
        self.calls.append(("series_by_tvdb_id", tvdb_id))
        if tvdb_id == self.old_tvdb_id:
            return {"id": 5, "tvdbId": self.old_tvdb_id, "title": "Wrong Show"}
        if tvdb_id == self.new_tvdb_id:
            return {
                "tvdbId": self.new_tvdb_id, "title": self.new_title, "titleSlug": "correct-show",
            }
        return None

    def delete_series(self, series_id, delete_files=False):
        self.calls.append(("delete_series", series_id, delete_files))


async def test_amend_show_arr_link_corrects_a_wrong_tvdb_id(client, monkeypatch):
    config.set_current(config.Config(sonarr_url="http://sonarr:8989", sonarr_api_key="key"))
    show = await add_show(client, tvdbId=111)
    fake = _FakeAmendSonarrClient(old_tvdb_id=111, new_tvdb_id=222)
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)

    data = await gql(
        client,
        """
        mutation($id: ID!, $newId: String!) {
          amendShowArrLink(showId: $id, service: "tvdb", newExternalId: $newId) {
            success oldExternalId newExternalId resolvedTitle arrDeleted arrAdded message
          }
        }
        """,
        {"id": show["id"], "newId": "222"},
        headers=auth_headers(),
    )
    result = data["amendShowArrLink"]
    assert result["success"] is True
    assert result["oldExternalId"] == "111"
    assert result["newExternalId"] == "222"
    assert result["resolvedTitle"] == "Correct Show"
    assert result["arrDeleted"] is True
    assert ("delete_series", 5, False) in fake.calls

    refreshed = await gql(
        client,
        """
        query($id: ID!) {
          show(id: $id) { externalIds { edges { node { service externalId } } } }
        }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    links = {
        e["node"]["service"]: e["node"]["externalId"]
        for e in refreshed["show"]["externalIds"]["edges"]
    }
    assert links["tvdb"] == "222"


async def test_poll_score_sync_returns_its_counts(client):
    """2026-09-23 — the resolver returned camelCase keys, which
    convert_names_case resolved to null: every call errored ("Cannot
    return null for non-nullable field anilistChecked") after the sweep
    had already run. No tokens configured here, so both halves no-op."""
    data = await gql(
        client,
        "mutation { pollScoreSync { anilistChecked anilistFlagged malChecked malFlagged } }",
        headers=auth_headers(),
    )
    assert data["pollScoreSync"] == {
        "anilistChecked": 0,
        "anilistFlagged": 0,
        "malChecked": 0,
        "malFlagged": 0,
    }


# --- setSeasonMapping: MAL mirrors AniList (2026-09-23) ---

_MIRROR_FRIBB = [
    {"anilist_id": 158927, "mal_id": 53887, "tvdb_id": 405920, "type": "TV",
     "season": {"tvdb": 2}},
    {"anilist_id": 177937, "mal_id": 59027, "tvdb_id": 405920, "type": "TV",
     "season": {"tvdb": 3}},
    {"anilist_id": 9338, "mal_id": 9338, "tvdb_id": 1, "type": "OVA", "season": {"tvdb": 1}},
]


async def _set_mapping(client, show_id, season, anilist_id, mal_id):
    data = await gql(
        client,
        "mutation($s: ID!, $n: Int!, $a: Int, $m: Int) {"
        " setSeasonMapping(showId: $s, seasonNumber: $n, anilistId: $a, malId: $m)"
        " { anilistId malId } }",
        {"s": show_id, "n": season, "a": anilist_id, "m": mal_id},
        headers=auth_headers(),
    )
    return data["setSeasonMapping"]


async def test_set_season_mapping_mal_follows_a_corrected_anilist_id(client, monkeypatch):
    """SPY×FAMILY S3 shape: the editor pre-fills the current (Season 3)
    MAL id; correcting only AniList must not re-save it."""
    _patch_fribb_dataset(monkeypatch, _MIRROR_FRIBB)
    show = await add_show(client)
    await _set_mapping(client, show["id"], 1, 177937, 59027)
    fixed = await _set_mapping(client, show["id"], 1, 158927, 59027)  # MAL left pre-filled
    assert fixed == {"anilistId": 158927, "malId": 53887}


async def test_set_season_mapping_mal_derived_when_omitted(client, monkeypatch):
    _patch_fribb_dataset(monkeypatch, _MIRROR_FRIBB)
    show = await add_show(client)
    assert await _set_mapping(client, show["id"], 1, 177937, None) == {
        "anilistId": 177937, "malId": 59027}


async def test_set_season_mapping_respects_a_deliberately_changed_mal_id(client, monkeypatch):
    _patch_fribb_dataset(monkeypatch, _MIRROR_FRIBB)
    show = await add_show(client)
    await _set_mapping(client, show["id"], 1, 158927, 53887)
    assert await _set_mapping(client, show["id"], 1, 158927, 11111) == {
        "anilistId": 158927, "malId": 11111}


async def test_set_season_mapping_clears_a_stale_mal_id_owned_by_another_entry(
    client, monkeypatch
):
    # AniList id Fribb has no MAL pairing for; the kept MAL id is known to
    # belong to a different AniList entry -> cleared, not left pointing there.
    _patch_fribb_dataset(monkeypatch, _MIRROR_FRIBB)
    show = await add_show(client)
    await _set_mapping(client, show["id"], 1, 9338, 9338)
    assert await _set_mapping(client, show["id"], 1, 188546, 9338) == {
        "anilistId": 188546, "malId": None}


# --- ops_tier_checkpoint (2026-09-23) ---


async def test_ops_monthly_tier_is_not_due_right_after_the_migration_seeds_it(client):
    data = await gql(
        client,
        'query { opsTierDue(tier: "monthly", intervalSeconds: 2592000) }',
        headers=auth_headers(),
    )
    assert data["opsTierDue"] is False


async def test_ops_tier_due_tracks_completion(client):
    due = 'query { opsTierDue(tier: "other", intervalSeconds: 60) }'
    assert (await gql(client, due, headers=auth_headers()))["opsTierDue"] is True
    await gql(client, 'mutation { markOpsTierCompleted(tier: "other") }', headers=auth_headers())
    assert (await gql(client, due, headers=auth_headers()))["opsTierDue"] is False
    zero = 'query { opsTierDue(tier: "other", intervalSeconds: 0) }'
    assert (await gql(client, zero, headers=auth_headers()))["opsTierDue"] is True


async def test_add_show_with_arr_never_guesses_a_sonarr_series_by_title(client, monkeypatch):
    """2026-09-23 — with no tvdbId and nothing in the ID crosswalk, the add
    must not take Sonarr's first title-search hit (that's how "Kaketa Tsuki
    no Mercedes" got linked to the telenovela Maria Mercedes). PLAN-CODE 8.4
    (R3.2): with no AniList/MAL id either, nothing is added at all and
    nothing touches Sonarr."""
    config.set_current(_sonarr_configured_config())
    _patch_fribb_dataset(monkeypatch, [])
    fake = _FakeSonarrClient(
        series=None,
        lookup_results=[
            {"tvdbId": 276151, "title": "Maria Mercedes", "titleSlug": "maria-mercedes"}
        ],
        add_series_result={"id": 9, "tvdbId": 276151, "title": "Maria Mercedes"},
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    resp = await client.post("/", json={"query": ADD_SHOW_WITH_ARR, "variables": {
        "input": {"mediaShape": "EPISODIC", "trackingSpace": "ANIME",
                  "titleRomaji": "Kaketa Tsuki no Mercedes", "primaryTitle": "ROMAJI"}}},
        headers=auth_headers())
    assert "no TVDB id" in resp.json()["errors"][0]["message"]
    assert [c for c in fake.calls if c[0] in ("lookup_series", "add_series")] == []
    assert db.get_connection().execute("SELECT COUNT(*) FROM show").fetchone()[0] == 0


async def test_add_without_a_tvdb_id_becomes_an_individual_season(client, monkeypatch):
    """PLAN-CODE 8.4, R3.2/R3.6c: an AniList entry TVDB doesn't have yet is
    added as an individual season — never a show without a TVDB id."""
    _patch_fribb_dataset(monkeypatch, [])
    resp = await client.post("/", json={"query": ADD_SHOW_WITH_ARR, "variables": {
        "input": {"mediaShape": "EPISODIC", "trackingSpace": "ANIME", "anilistId": 190001,
                  "titleRomaji": "Brand New Anime", "primaryTitle": "ROMAJI"}}},
        headers=auth_headers())
    message = resp.json()["errors"][0]["message"]
    assert message.startswith("individual_season:")
    season_id = json.loads(message[len("individual_season:"):])["seasonId"]
    conn = db.get_connection()
    row = conn.execute("SELECT kind, show_id, status FROM season WHERE id = ?",
                       (season_id,)).fetchone()
    assert tuple(row) == ("individual_season", None, "planned")
    assert conn.execute("SELECT COUNT(*) FROM show").fetchone()[0] == 0
    again = await client.post("/", json={"query": ADD_SHOW_WITH_ARR, "variables": {
        "input": {"mediaShape": "EPISODIC", "trackingSpace": "ANIME", "anilistId": 190001,
                  "titleRomaji": "Brand New Anime", "primaryTitle": "ROMAJI"}}},
        headers=auth_headers())
    payload = json.loads(again.json()["errors"][0]["message"][len("individual_season:"):])
    assert payload == {"seasonId": season_id, "title": None, "existing": True}
    listed = await gql(client, "{ individualSeasons { id label status anilistId show { id } } }",
                       headers=auth_headers())
    assert listed["individualSeasons"] == [{"id": season_id, "label": "Brand New Anime",
                                            "status": "PLANNED", "anilistId": 190001,
                                            "show": None}]


async def test_add_show_with_arr_resolves_tvdb_through_the_crosswalk(client, monkeypatch):
    """No tvdbId given, but Fribb maps the AniList id to one: Sonarr is
    looked up by that exact id, never by title."""
    config.set_current(_sonarr_configured_config())
    _patch_fribb_dataset(monkeypatch, [
        {"anilist_id": 151807, "mal_id": 52347, "tvdb_id": 421855, "season": {"tvdb": 1}},
    ])
    monkeypatch.setattr(shows, "_try_load_fribb_dataset", lambda: fribb.load_dataset())
    fake = _FakeSonarrClient(
        series=None,
        lookup_results=[{"tvdbId": 421855, "title": "Shangri-La Frontier", "titleSlug": "x"}],
        add_series_result={"id": 4, "tvdbId": 421855, "title": "Shangri-La Frontier"},
    )
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    data = await gql(
        client,
        ADD_SHOW_WITH_ARR,
        {"input": {"mediaShape": "EPISODIC", "trackingSpace": "ANIME", "anilistId": 151807,
                   "titleRomaji": "Shangri-La Frontier", "primaryTitle": "ROMAJI"}},
        headers=auth_headers(),
    )
    assert data["addShowWithArr"]["matchedTvdbId"] == 421855
    lookups = [c for c in fake.calls if c[0] == "lookup_series"]
    assert lookups and all(c[1] == "tvdb:421855" for c in lookups)


# --- Automation freeze (user order 2026-09-26) ---------------------------------

def test_frozen_is_the_default(monkeypatch):
    monkeypatch.delenv("LCARS_AUTOMATION_FROZEN", raising=False)
    assert freeze.frozen() is True
    monkeypatch.setenv("LCARS_AUTOMATION_FROZEN", "0")
    assert freeze.frozen() is False


@pytest.fixture
def frozen(monkeypatch):
    monkeypatch.setenv("LCARS_AUTOMATION_FROZEN", "1")


def _frozen_boom(*a, **kw):
    raise AssertionError("no outbound call allowed while frozen")


async def test_frozen_add_show_fetches_nothing(client, monkeypatch, frozen):
    monkeypatch.setattr(anilist_client, "fetch_media", _frozen_boom)
    show = await add_show(client, anilistId=111)
    conn = db.get_connection()
    assert conn.execute("SELECT COUNT(*) FROM show").fetchone()[0] == 1  # no stubs
    assert conn.execute(
        "SELECT metadata_last_refreshed_at FROM show WHERE id = ?", (show["id"],)
    ).fetchone()[0] is None


async def test_frozen_show_status_change_does_not_cascade(client, monkeypatch):
    monkeypatch.setattr(anilist_client, "fetch_media", lambda *a, **kw: FAKE_ANILIST_MEDIA)
    monkeypatch.setattr(anilist_client, "fetch_airing_schedule", lambda *a, **kw: None)
    show = await add_show(client, anilistId=111)
    conn = db.get_connection()
    seasons_before = conn.execute(
        "SELECT season_number, status FROM season WHERE show_id = ? ORDER BY 1", (show["id"],)
    ).fetchall()
    monkeypatch.setenv("LCARS_AUTOMATION_FROZEN", "1")
    monkeypatch.setattr("lcars.list_baseline.anilist_save", _frozen_boom)
    monkeypatch.setattr("lcars.list_baseline.mal_save", _frozen_boom)
    data = await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: DROPPED) { status } }",
        {"id": show["id"]},
        headers=auth_headers(),
    )
    assert data["setStatus"]["status"] == "DROPPED"
    assert conn.execute(
        "SELECT season_number, status FROM season WHERE show_id = ? ORDER BY 1", (show["id"],)
    ).fetchall() == seasons_before
    assert conn.execute(
        "SELECT new_status FROM status_change WHERE show_id = ? ORDER BY changed_at DESC LIMIT 1",
        (show["id"],),
    ).fetchone()[0] == "dropped"


# -- season status history (PLAN-CODE 0.2) ----------------------------------


def _season_status_log(season_id: str) -> list[tuple]:
    return [
        tuple(r)
        for r in db.get_connection().execute(
            "SELECT previous_status, new_status, changed_by FROM season_status_change"
            " WHERE season_id = ? ORDER BY changed_at, rowid",
            (season_id,),
        ).fetchall()
    ]


async def test_set_season_status_is_logged_with_its_client(client, migrated_db):
    show = await add_show(client)
    season_id = await _create_season(client, show["id"], 1)
    before = db.get_connection().execute(
        "SELECT status FROM season WHERE id = ?", (season_id,)
    ).fetchone()["status"]
    mutation = (
        "mutation($sid: ID!) { setSeasonStatus(seasonId: $sid, status: DROPPED) { id } }"
    )
    await gql(client, mutation, {"sid": season_id}, headers=auth_headers("holodeck"))
    await gql(client, mutation, {"sid": season_id}, headers=auth_headers("holodeck"))
    # the second, identical set changes nothing and logs nothing
    assert _season_status_log(season_id) == [(before, "dropped", "holodeck")]


async def test_show_status_fanout_to_last_season_is_logged(client, migrated_db):
    show = await add_show(client)
    await _create_season(client, show["id"], 1)
    s2 = await _create_season(client, show["id"], 2)
    before = db.get_connection().execute(
        "SELECT status FROM season WHERE id = ?", (s2,)
    ).fetchone()["status"]
    await gql(
        client,
        "mutation($id: ID!) { setStatus(showId: $id, status: PAUSED) { status } }",
        {"id": show["id"]},
        headers=auth_headers("data"),
    )
    assert _season_status_log(s2) == [(before, "paused", "data")]


async def test_season_episode_ids_follow_the_level_spans(client, monkeypatch):
    """PLAN-CODE 8.1: each level lists exactly its own episodes (R1.11), so
    the show page needn't guess splits — the special's level holds the S0
    episode, the TVDB season its own."""
    config.set_current(config.Config(sonarr_url="http://s:8989", sonarr_api_key="k"))
    _patch_fribb_dataset(monkeypatch, dataset=FAKE_FRIBB_DATASET)

    def _ep(season, number):
        return {"seasonNumber": season, "episodeNumber": number,
                "airDateUtc": None, "runtime": None}

    fake = _FakeSonarrClient(series={"id": 42}, episodes=[_ep(0, 1), _ep(1, 1), _ep(1, 2)])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    show = await add_show(client, trackingSpace="TV", tvdbId=555)

    data = await gql(
        client,
        """
        query($id: ID!) { show(id: $id) {
            levels { edges { node { kind episodeIds source } } }
            episodes { edges { node { id season episode } } }
        } }
        """,
        {"id": show["id"]},
        headers=auth_headers(),
    )
    ep_id = {(e["node"]["season"], e["node"]["episode"]): e["node"]["id"]
             for e in data["show"]["episodes"]["edges"]}
    by_kind = {e["node"]["kind"]: e["node"]["episodeIds"]
               for e in data["show"]["levels"]["edges"]}
    assert by_kind["special"] == [ep_id[(0, 1)]]
    # a level LCARS created itself reads source AUTO (it once broke the whole page)
    sources = {e["node"]["kind"]: e["node"]["source"] for e in data["show"]["levels"]["edges"]}
    assert sources["special"] == "AUTO"
    assert sorted(by_kind["tvdb_season"]) == sorted([ep_id[(1, 1)], ep_id[(1, 2)]])


# --- PLAN-CODE 8.8: TVDB links nothing confirmed (R3.7) -----------------------

_FRIEREN_LOOKUP = {
    "tvdbId": 424536, "title": "Frieren: Beyond Journey's End", "year": 2023,
    "originalLanguage": {"id": 8, "name": "Japanese"},
    "genres": ["Adventure", "Animation", "Anime"], "network": "Nippon TV",
    "seasons": [{"seasonNumber": 0}, {"seasonNumber": 1}], "titleSlug": "frieren",
}
_MARIA_LOOKUP = {
    "tvdbId": 276151, "title": "Maria Mercedes", "year": 1992,
    "originalLanguage": {"id": 3, "name": "Spanish"}, "genres": ["Drama", "Romance", "Soap"],
    "network": "Las Estrellas", "seasons": [{"seasonNumber": 1}], "titleSlug": "maria-mercedes",
}


def _vetting_env(monkeypatch, *, lookup=None, in_library=False, fribb=(), facts=None):
    """Sonarr answers `lookup` for any tvdb: term; AniList facts are `facts`."""
    config.set_current(_sonarr_configured_config())
    fake = _FakeSonarrClient(series={"id": 5, "title": "x", "tvdbId": (lookup or {}).get("tvdbId"),
                                     "titleSlug": "x"} if in_library else None,
                             lookup_results=[lookup] if lookup else [])
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    monkeypatch.setattr(shows, "_try_load_fribb_dataset", lambda: list(fribb))
    _patch_fribb_dataset(monkeypatch, list(fribb))
    monkeypatch.setattr(anilist_client, "fetch_media_facts", lambda anilist_id: facts)
    return fake


_FRIEREN_FACTS = {"title": {"english": "Frieren: Beyond Journey's End",
                            "romaji": "Sousou no Frieren", "native": None},
                  "synonyms": [], "startDate": {"year": 2023}, "countryOfOrigin": "JP",
                  "format": "TV", "episodes": 28, "coverImage": {"large": None}}


async def _add_raw(client, **input_):
    base = {"mediaShape": "EPISODIC", "trackingSpace": "ANIME", "primaryTitle": "ROMAJI",
            "titleRomaji": "Sousou no Frieren"}
    resp = await client.post("/", json={"query": ADD_SHOW_WITH_ARR,
                                        "variables": {"input": {**base, **input_}}},
                             headers=auth_headers())
    return resp.json()


def _open_link_review():
    return db.get_connection().execute(
        "SELECT * FROM pending_review WHERE field = 'tvdb_link' AND resolved_at IS NULL"
    ).fetchone()


async def test_a_guess_loses_to_fribb(client, monkeypatch):
    _vetting_env(monkeypatch, fribb=[{"anilist_id": 154587, "tvdb_id": 424536,
                                      "season": {"tvdb": 1}}])
    config.set_current(config.Config())  # no Sonarr: nothing to look up or add
    body = await _add_raw(client, anilistId=154587, tvdbCandidateId=276151)
    show_id = body["data"]["addShowWithArr"]["show"]["id"]
    assert await _external_id_url(client, show_id, "tvdb") == (
        "https://thetvdb.com/dereferrer/series/424536")


async def test_a_guess_in_your_sonarr_library_with_matching_titles_is_taken(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, in_library=True, facts=_FRIEREN_FACTS)
    body = await _add_raw(client, anilistId=154587, tvdbCandidateId=424536)
    assert "errors" not in body, body
    assert body["data"]["addShowWithArr"]["show"]["tracked"] is True
    assert _open_link_review() is None


async def test_an_unconfirmed_guess_becomes_an_individual_season_with_a_review(client, monkeypatch):
    fake = _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, facts=_FRIEREN_FACTS)
    body = await _add_raw(client, anilistId=154587, tvdbCandidateId=424536)
    assert body["errors"][0]["message"].startswith("individual_season:")
    assert not [c for c in fake.calls if c[0] == "add_series"]  # Sonarr untouched
    review = _open_link_review()
    assert [c["id"] for c in json.loads(review["choices"])] == [
        "link_tvdb", "link_other_tvdb", "keep_individual"]
    assert json.loads(review["payload"])["tvdbId"] == 424536


async def test_maria_mercedes_is_only_linkable_despite_its_mismatches(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_MARIA_LOOKUP, facts={
        **_FRIEREN_FACTS, "title": {"romaji": "Kaketa Tsuki no Mercedes"}})
    body = await _add_raw(client, anilistId=180000, titleRomaji="Kaketa Tsuki no Mercedes",
                          tvdbCandidateId=276151)
    assert body["errors"][0]["message"].startswith("individual_season:")
    review = _open_link_review()
    assert [c["id"] for c in json.loads(review["choices"])][0] == "link_tvdb_despite"
    mismatches = json.loads(review["payload"])["mismatches"]
    assert any("isn't animation" in m for m in mismatches)
    assert any("1992" in m for m in mismatches)
    # the plain link is refused by the server, not just hidden by a page
    resp = await client.post("/", json={
        "query": "mutation($id: ID!) { resolveReviewChoice(id: $id, choice: \"link_tvdb\")"
                 " { id } }", "variables": {"id": review["id"]}}, headers=auth_headers())
    assert "errors" in resp.json()


async def test_your_own_tvdb_id_still_meets_the_hard_stops(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_MARIA_LOOKUP, facts=_FRIEREN_FACTS)
    body = await _add_raw(client, anilistId=154587, tvdbId=276151)
    assert body["errors"][0]["message"].startswith("individual_season:")
    assert _open_link_review() is not None


async def test_you_can_add_despite_the_mismatches_when_you_say_so(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_MARIA_LOOKUP, facts=_FRIEREN_FACTS)
    config.set_current(config.Config())  # the facts are checked; nothing added to Sonarr
    monkeypatch.setattr(shows, "_lookup_arr", lambda conn, shape, term: [_MARIA_LOOKUP])
    body = await _add_raw(client, anilistId=154587, tvdbId=276151,
                          tvdbMismatchAcknowledged=True)
    assert "errors" not in body, body


async def test_with_no_list_id_an_unconfirmed_guess_is_asked_about(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_MARIA_LOOKUP, facts=None)
    body = await _add_raw(client, trackingSpace="TV", titleRomaji="Mercedes",
                          tvdbCandidateId=276151)
    message = body["errors"][0]["message"]
    assert message.startswith("tvdb_check:")
    assert json.loads(message[len("tvdb_check:"):])["tvdb"]["title"] == "Maria Mercedes"
    assert db.get_connection().execute("SELECT COUNT(*) FROM show").fetchone()[0] == 0


async def _resolve(client, review_id, choice, note=None):
    return (await client.post("/", json={
        "query": "mutation($id: ID!, $c: String!, $n: String) {"
                 " resolveReviewChoice(id: $id, choice: $c, note: $n) { id resolvedAt } }",
        "variables": {"id": review_id, "c": choice, "n": note}}, headers=auth_headers())).json()


async def test_linking_joins_the_individual_season_to_a_new_show(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, facts=_FRIEREN_FACTS)
    body = await _add_raw(client, anilistId=154587, tvdbCandidateId=424536)
    season_id = json.loads(body["errors"][0]["message"][len("individual_season:"):])["seasonId"]
    await gql(client, "mutation($id: ID!) { setSeasonStatus(seasonId: $id, status: WATCHING)"
                      " { id } }", {"id": season_id}, headers=auth_headers())
    config.set_current(config.Config())  # the join itself: no Sonarr in this test
    review = _open_link_review()
    result = await _resolve(client, review["id"], "link_tvdb")
    assert "errors" not in result, result
    conn = db.get_connection()
    assert conn.execute("SELECT COUNT(*) FROM season WHERE id = ?", (season_id,)).fetchone()[0] == 0
    level = conn.execute(
        "SELECT s.* FROM season s JOIN season_external_id x ON x.season_id = s.id"
        " WHERE x.service = 'anilist' AND x.external_id = '154587'").fetchall()
    assert len(level) == 1
    assert (level[0]["kind"], level[0]["season_number"], level[0]["status"]) == (
        "tvdb_season", 1, "watching")
    assert level[0]["show_id"] is not None
    history = conn.execute("SELECT COUNT(*) FROM season_status_change WHERE season_id = ?",
                           (level[0]["id"],)).fetchone()[0]
    assert history >= 1  # your status history came along


async def test_linking_to_a_tracked_show_adds_another_cour_to_a_held_season(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, facts=_FRIEREN_FACTS)
    show = await add_show(client, tvdbId=424536, anilistId=154587)
    await _link_season_anilist(client, show["id"], 1, 154587)
    body = await _add_raw(client, anilistId=182255, titleRomaji="Sousou no Frieren 2nd Season",
                          tvdbId=None, tvdbCandidateId=424536)
    assert body["errors"][0]["message"].startswith("individual_season:")
    review = _open_link_review()
    result = await _resolve(client, review["id"], "link_tvdb", "season 1")
    assert "errors" not in result, result
    conn = db.get_connection()
    row = conn.execute(
        "SELECT s.kind, s.show_id FROM season s JOIN season_external_id x ON x.season_id = s.id"
        " WHERE x.service = 'anilist' AND x.external_id = '182255'").fetchone()
    assert tuple(row) == ("part", show["id"])


async def test_another_tvdb_id_that_does_not_fit_becomes_the_reviews_candidate(
    client, monkeypatch,
):
    _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, facts=_FRIEREN_FACTS)
    await _add_raw(client, anilistId=154587, tvdbCandidateId=424536)
    review = _open_link_review()
    monkeypatch.setattr(shows, "_lookup_arr", lambda conn, shape, term: [_MARIA_LOOKUP])
    result = await _resolve(client, review["id"], "link_other_tvdb", "276151")
    assert "doesn't fit" in result["errors"][0]["message"]
    still = _open_link_review()
    assert still["id"] == review["id"]
    assert json.loads(still["payload"])["tvdbId"] == 276151
    assert json.loads(still["choices"])[0]["id"] == "link_tvdb_despite"


async def _link_individual(client, season_id, tvdb_id, season=None, despite=False):
    return (await client.post("/", json={
        "query": "mutation($s: ID!, $t: Int!, $n: Int, $d: Boolean) {"
                 " linkIndividualSeason(seasonId: $s, tvdbId: $t, seasonNumber: $n, despite: $d)"
                 " { id kind show { id } } }",
        "variables": {"s": season_id, "t": tvdb_id, "n": season, "d": despite}},
        headers=auth_headers())).json()


async def test_an_individual_season_with_no_review_gets_its_show_from_a_typed_tvdb_id(
    client, monkeypatch,
):
    # the Mercedes case: added without a TVDB id, so no show page and no review; you have the id
    _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, facts=_FRIEREN_FACTS)
    body = await _add_raw(client, anilistId=154587, tvdbCandidateId=424536)
    season_id = json.loads(body["errors"][0]["message"][len("individual_season:"):])["seasonId"]
    conn = db.get_connection()
    conn.execute("DELETE FROM pending_review")  # no review open for it
    conn.commit()
    config.set_current(config.Config())  # no Sonarr in this test
    result = await _link_individual(client, season_id, 424536)
    assert "errors" not in result, result
    assert result["data"]["linkIndividualSeason"]["show"]["id"] is not None
    assert result["data"]["linkIndividualSeason"]["kind"] == "tvdb_season"
    assert conn.execute("SELECT COUNT(*) FROM season WHERE id = ?", (season_id,)).fetchone()[0] == 0


async def test_a_typed_tvdb_id_that_does_not_fit_is_refused_unless_despite(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, facts=_FRIEREN_FACTS)
    body = await _add_raw(client, anilistId=154587, tvdbCandidateId=424536)
    season_id = json.loads(body["errors"][0]["message"][len("individual_season:"):])["seasonId"]
    monkeypatch.setattr(shows, "_lookup_arr", lambda conn, shape, term: [_MARIA_LOOKUP])
    config.set_current(config.Config())
    refused = await _link_individual(client, season_id, 276151)
    assert "doesn't fit" in refused["errors"][0]["message"]
    conn = db.get_connection()
    assert conn.execute("SELECT kind FROM season WHERE id = ?", (season_id,)).fetchone()[0] \
        == "individual_season"  # nothing changed
    ok = await _link_individual(client, season_id, 276151, despite=True)
    assert "errors" not in ok, ok


async def test_a_tvdb_link_review_cannot_be_dismissed_without_a_choice(client, monkeypatch):
    _vetting_env(monkeypatch, lookup=_FRIEREN_LOOKUP, facts=_FRIEREN_FACTS)
    await _add_raw(client, anilistId=154587, tvdbCandidateId=424536)
    review = _open_link_review()
    resp = await client.post("/", json={
        "query": "mutation($id: ID!) { resolvePendingReview(id: $id) { id } }",
        "variables": {"id": review["id"]}}, headers=auth_headers())
    assert "resolved by one of its choices" in resp.json()["errors"][0]["message"]
    assert _open_link_review() is not None


# --- dueForMetadataRefresh: a show still running with every known episode aired --------


def _set_series_status(migrated_db: Path, show_id: str, value: str | None) -> None:
    conn = db.get_connection()
    conn.execute("UPDATE show SET series_status = ? WHERE id = ?", (value, show_id))
    conn.commit()


async def _due_ids(client) -> set[str]:
    data = await gql(client, DUE_FOR_METADATA_REFRESH_QUERY, headers=auth_headers())
    return {e["node"]["id"] for e in data["dueForMetadataRefresh"]["edges"]}


async def test_due_for_metadata_refresh_includes_a_continuing_show_whose_known_episodes_aired(
    client, migrated_db
):
    # A Tale of the Secret Saint: created with E1 only, E1 aired and watched — no known
    # future episode, but Sonarr says the series is continuing, so E2.. are still to fetch.
    show = await _add_watching_show(client, titleRomaji="Continuing One Known")
    _insert_episode_with_air_date(migrated_db, "e-due010", show["id"], "2020-01-01T00:00:00Z")
    _set_series_status(migrated_db, show["id"], "continuing")
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] in await _due_ids(client)


async def test_due_for_metadata_refresh_includes_an_upcoming_show(client, migrated_db):
    show = await _add_watching_show(client, titleRomaji="Upcoming One Known")
    _insert_episode_with_air_date(migrated_db, "e-due011", show["id"], "2020-01-01T00:00:00Z")
    _set_series_status(migrated_db, show["id"], "Upcoming")  # case-insensitive
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] in await _due_ids(client)


async def test_due_for_metadata_refresh_excludes_an_ended_show_with_old_episodes(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Ended Long Ago")
    _insert_episode_with_air_date(migrated_db, "e-due012", show["id"], "2020-01-01T00:00:00Z")
    _set_series_status(migrated_db, show["id"], "ended")
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] not in await _due_ids(client)


async def test_due_for_metadata_refresh_includes_a_show_whose_newest_episode_aired_recently(
    client, migrated_db
):
    # No series status at all (never fetched / not in Sonarr): a recent episode still
    # means more may follow — covers a double premiere or a show Sonarr can't classify.
    show = await _add_watching_show(client, titleRomaji="Aired Last Week")
    last_week = (datetime.now(UTC) - timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _insert_episode_with_air_date(migrated_db, "e-due013", show["id"], last_week)
    _set_series_status(migrated_db, show["id"], None)
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] in await _due_ids(client)


async def test_due_for_metadata_refresh_excludes_a_show_whose_newest_episode_is_a_month_old(
    client, migrated_db
):
    show = await _add_watching_show(client, titleRomaji="Aired Last Month")
    last_month = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _insert_episode_with_air_date(migrated_db, "e-due014", show["id"], last_month)
    _set_series_status(migrated_db, show["id"], None)
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] not in await _due_ids(client)


async def test_due_for_metadata_refresh_still_excludes_a_continuing_dropped_show(
    client, migrated_db
):
    show = await add_show(client, titleRomaji="Continuing But Dropped")
    conn = db.get_connection()
    conn.execute("UPDATE show SET status = 'dropped' WHERE id = ?", (show["id"],))
    conn.commit()
    _insert_episode_with_air_date(migrated_db, "e-due015", show["id"], "2020-01-01T00:00:00Z")
    _set_series_status(migrated_db, show["id"], "continuing")
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] not in await _due_ids(client)


async def test_due_for_metadata_refresh_skips_a_planned_show_whose_seasons_have_all_aired(
    client, migrated_db
):
    # user 10-07: no API call is spent on a show that has aired fully, even when Sonarr still
    # calls the series continuing
    show = await add_show(client, titleRomaji="Planned And Finished")  # PLANNED
    _insert_episode_with_air_date(migrated_db, "e-due020", show["id"], "2020-01-01T00:00:00Z")
    conn = db.get_connection()
    conn.execute("UPDATE episode SET title = 'Episode 1' WHERE id = 'e-due020'")  # aired, titled
    conn.commit()
    _set_series_status(migrated_db, show["id"], "continuing")
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] not in await _due_ids(client)
    # the same planned show with an episode still to come is due
    _insert_episode_with_air_date(migrated_db, "e-due021", show["id"], _iso(3), episode=2)
    assert show["id"] in await _due_ids(client)


async def test_due_for_metadata_refresh_includes_a_running_planned_show(client, migrated_db):
    # R1.0c (user 10-07): a planned show's schedules are refreshed daily too (schedulesOnly)
    show = await add_show(client, titleRomaji="Running And Planned")  # PLANNED
    _insert_episode_with_air_date(migrated_db, "e-due016", show["id"], _iso(3))  # still airing
    _set_series_status(migrated_db, show["id"], "continuing")
    _set_metadata_last_refreshed_at(migrated_db, show["id"], None)
    assert show["id"] in await _due_ids(client)


# --- air-date schedules: airSchedules / setSeasonAirSchedule / clearSeasonAirSchedule / ----
# --- refreshShowData (air_sources.py, show_refresh.py, 2026-10-04) ----------------------

AIR_SCHEDULES_QUERY = """
    query($id: ID!) {
      airSchedules(showId: $id) {
        seasonId seasonNumber currentSource chosenSource chosenChannel
        options { source channel label episodeCount inUse chosen dateOnly
                  episodes { episodeId airDateUtc currentAirDateUtc } }
      }
    }
"""


async def _show_with_two_schedules(client):
    show = await add_show(client, titleRomaji="Two Schedules")
    conn = db.get_connection()
    _insert_season(None, "z-sch001", show["id"], 1)
    conn.execute("UPDATE season SET kind = 'tvdb_season' WHERE id = 'z-sch001'")
    conn.execute(
        "INSERT INTO episode (id, show_id, season, episode, kind, air_date_utc, air_date_source,"
        " season_id, created_at, updated_at)"
        " VALUES ('e-sch001', ?, 1, 1, 'regular', '2026-10-04T14:45:00Z', 'sonarr', 'z-sch001',"
        " '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z')",
        (show["id"],),
    )
    for source, channel, date in [("tvmaze", "", "2026-10-04T14:50:00Z"),
                                   ("syoboi", "20", "2026-10-05T12:00:00Z")]:
        conn.execute(
            "INSERT INTO episode_air_candidate (episode_id, source, channel, air_date_utc,"
            " fetched_at) VALUES ('e-sch001', ?, ?, ?, '2026-10-01T00:00:00Z')",
            (source, channel, date),
        )
    conn.commit()
    return show


async def test_air_schedules_lists_every_option_of_a_season(client, migrated_db):
    show = await _show_with_two_schedules(client)
    data = await gql(client, AIR_SCHEDULES_QUERY, {"id": show["id"]}, headers=auth_headers())
    [season] = data["airSchedules"]
    assert season["seasonId"] == "z-sch001" and season["chosenSource"] is None
    assert {(o["source"], o["channel"]) for o in season["options"]} == {
        ("tvmaze", ""), ("syoboi", "20")}


async def test_set_season_air_schedule_applies_it_and_clear_releases_it(client, migrated_db):
    show = await _show_with_two_schedules(client)
    data = await gql(
        client,
        """mutation($s: ID!) { setSeasonAirSchedule(seasonId: $s, source: "syoboi", channel: "20")
           { chosenSource chosenChannel options { source chosen inUse } } }""",
        {"s": "z-sch001"}, headers=auth_headers(),
    )
    chosen = data["setSeasonAirSchedule"]
    assert (chosen["chosenSource"], chosen["chosenChannel"]) == ("syoboi", "20")
    assert [o["source"] for o in chosen["options"] if o["chosen"]] == ["syoboi"]
    assert [o["source"] for o in chosen["options"] if o["inUse"]] == ["syoboi"]
    stored = db.get_connection().execute(
        "SELECT air_date_utc, air_date_source FROM episode WHERE id = 'e-sch001'").fetchone()
    assert tuple(stored) == ("2026-10-05T12:00:00Z", "syoboi")

    cleared = await gql(
        client,
        "mutation($s: ID!) { clearSeasonAirSchedule(seasonId: $s) { chosenSource } }",
        {"s": "z-sch001"}, headers=auth_headers(),
    )
    assert cleared["clearSeasonAirSchedule"]["chosenSource"] is None
    assert show["id"]


async def test_set_season_air_schedule_for_an_unknown_schedule_is_an_error(client, migrated_db):
    await _show_with_two_schedules(client)
    resp = await client.post(
        "/",
        json={"query": 'mutation { setSeasonAirSchedule(seasonId: "z-sch001", source: "anidb")'
                       " { chosenSource } }"},
        headers=auth_headers(),
    )
    assert "no anidb schedule" in resp.json()["errors"][0]["message"]


async def test_set_season_air_schedule_needs_the_client_header(client, migrated_db):
    await _show_with_two_schedules(client)
    resp = await client.post(
        "/",
        json={"query": 'mutation { setSeasonAirSchedule(seasonId: "z-sch001", source: "tvmaze")'
                       " { chosenSource } }"},
        headers=auth_headers(client_name=None),
    )
    assert "X-LCARS-Client" in resp.json()["errors"][0]["message"]


async def test_refresh_show_data_reports_each_step_and_lists_the_schedules(client, migrated_db):
    show = await _show_with_two_schedules(client)
    data = await gql(
        client,
        """mutation($id: ID!) { refreshShowData(showId: $id)
           { candidates steps { name ok detail } show { id } } }""",
        {"id": show["id"]}, headers=auth_headers(),
    )
    result = data["refreshShowData"]
    steps = {s["name"]: s for s in result["steps"]}
    assert result["show"]["id"] == show["id"]
    assert steps["Metadata and episodes"]["ok"] is True
    assert steps["Schedules"]["ok"] is True
    assert steps["AniDB"]["ok"] is False  # an anime with no AniDB id: said, not silently skipped


async def test_refresh_show_data_does_nothing_while_automation_is_frozen(
    client, migrated_db, monkeypatch
):
    monkeypatch.setenv("LCARS_AUTOMATION_FROZEN", "1")
    show = await _show_with_two_schedules(client)
    data = await gql(
        client,
        "mutation($id: ID!) { refreshShowData(showId: $id) { steps { name ok detail } } }",
        {"id": show["id"]}, headers=auth_headers(),
    )
    [only] = data["refreshShowData"]["steps"]
    assert only["ok"] is False and "frozen" in only["detail"]


async def test_due_for_season_reconciliation_excludes_a_level_with_no_season_number(
    client, migrated_db
):
    # A special has no season number; reconcileSeasonMapping takes one, so asking for it failed
    # on every hourly tick (382 times in 48 h on prod, 10-04).
    show = await _add_watching_show(client, titleRomaji="Has A Special")
    _insert_episode_with_air_date(migrated_db, "e-dsr090", show["id"], None)  # airing
    _insert_season(migrated_db, "z-dsr090", show["id"], 1, last_reconciled_at=None)
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO season (id, show_id, season_number, source, matched, manual_override,"
        " kind, created_at, updated_at)"
        " VALUES ('z-dsr091', ?, NULL, 'unmatched', 0, 0, 'special',"
        " '2026-08-09T00:00:00Z', '2026-08-09T00:00:00Z')",
        (show["id"],),
    )
    conn.commit()
    data = await gql(client, DUE_FOR_SEASON_RECONCILIATION_QUERY, headers=auth_headers())
    season_ids = {e["node"]["id"] for e in data["dueForSeasonReconciliation"]["edges"]}
    assert "z-dsr090" in season_ids and "z-dsr091" not in season_ids


# --- the `keep` tag (arr_tags): Show.keep and setShowKeep -------------------


async def test_show_keep_and_set_show_keep_follow_arr_tags(client, monkeypatch):
    from lcars import arr_tags

    show = await add_show(client, titleRomaji="Kept Show")
    calls = []
    monkeypatch.setattr(arr_tags, "keep_state", lambda conn, show_id: True)
    monkeypatch.setattr(arr_tags, "set_keep", lambda conn, show_id, keep: calls.append(keep))
    data = await gql(client, "query($id: ID!) { show(id: $id) { keep } }", {"id": show["id"]},
                     headers=auth_headers())
    assert data["show"]["keep"] is True
    data = await gql(
        client,
        "mutation($id: ID!) { setShowKeep(showId: $id, keep: false) { id keep } }",
        {"id": show["id"]}, headers=auth_headers())
    assert calls == [False] and data["setShowKeep"]["id"] == show["id"]


async def test_set_show_keep_refusal_is_a_graphql_error(client, monkeypatch):
    from lcars import arr_tags

    show = await add_show(client, titleRomaji="Dropped Show")

    def refuse(conn, show_id, keep):
        raise arr_tags.ArrTagError("a dropped show is purged and purge wins over keep")

    monkeypatch.setattr(arr_tags, "set_keep", refuse)
    response = await client.post(
        "/",
        json={"query": "mutation($id: ID!) { setShowKeep(showId: $id, keep: true) { id } }",
              "variables": {"id": show["id"]}},
        headers=auth_headers())
    assert "purge wins over keep" in response.json()["errors"][0]["message"]


async def test_sync_jellyfin_watched_mutation_passes_its_arguments(client, monkeypatch):
    from lcars import jellyfin_sync

    seen = {}

    def fake_steps(conn, *, dry_run, limit, show_id, import_since):
        yield "a show"
        seen.update(dry_run=dry_run, limit=limit, show_id=show_id, import_since=import_since)
        return {"configured": True, "dry_run": dry_run, "shows_checked": 3, "episodes_matched": 9,
                "marked_played": 2, "marked_unplayed": 1, "movies_marked": 0, "agreed": 6,
                "unmatched": ["Show: 1 watched episode(s) not in Jellyfin"], "capped": False,
                "failed": False, "imported": 4, "older_plays": 7}

    monkeypatch.setattr(jellyfin_sync, "run_steps", fake_steps)
    data = await gql(
        client,
        "mutation { syncJellyfinWatched(showId: \"s-abcdef\", limit: 10,"
        " importSince: \"2026-10-10T12:00:00Z\") { configured dryRun showsChecked markedPlayed"
        " markedUnplayed agreed unmatched capped failed imported olderPlays } }",
        headers=auth_headers())
    assert seen == {"dry_run": True, "limit": 10, "show_id": "s-abcdef",
                    "import_since": "2026-10-10T12:00:00Z"}  # dry run by default
    assert data["syncJellyfinWatched"]["imported"] == 4
    assert data["syncJellyfinWatched"]["olderPlays"] == 7
    assert data["syncJellyfinWatched"]["markedPlayed"] == 2
    unmatched = data["syncJellyfinWatched"]["unmatched"]
    assert unmatched == ["Show: 1 watched episode(s) not in Jellyfin"]


async def test_jellyfin_url_on_episode_and_show(client, migrated_db, monkeypatch):
    show = await add_show(client, titleRomaji="Linked Show")
    _insert_next_up_episode(migrated_db, "e-jl0001", show["id"], episode=1, state="unwatched")
    _insert_next_up_episode(migrated_db, "e-jl0002", show["id"], episode=2, state="unwatched")
    conn = db.get_connection()
    conn.execute("INSERT INTO jellyfin_item VALUES ('show', ?, 'J-SHOW', 'x')", (show["id"],))
    conn.execute("INSERT INTO jellyfin_item VALUES ('episode', 'e-jl0001', 'J-EP1', 'x')")
    conn.commit()
    config.set_current(config.Config(jellyfin_url="http://jf:8096", bearer_token=BEARER_TOKEN))
    data = await gql(
        client,
        "query($id: ID!) { show(id: $id) { jellyfinUrl episodes(first: 10) { edges { node {"
        " episode jellyfinUrl } } } } }", {"id": show["id"]}, headers=auth_headers())
    edges = data["show"]["episodes"]["edges"]
    urls = {e["node"]["episode"]: e["node"]["jellyfinUrl"] for e in edges}
    assert data["show"]["jellyfinUrl"] == "http://jf:8096/web/#/details?id=J-SHOW"
    assert urls == {1: "http://jf:8096/web/#/details?id=J-EP1",   # its own page
                    2: None}  # not in Jellyfin: no link (the icon shows only when mpv can play)


# ── grabbedMovies: the app's auto-download, films (user 2026-11-11) ────────────────────────────


class _FakeRadarrHistory:
    def __init__(self, records):
        self.records = records

    def history_page(self, page=1, page_size=250, event_type=None):
        return {"records": self.records if page == 1 else []}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


async def _movie_grab_setup(client, monkeypatch, grab_date, status="planned"):
    show = await add_show(client, mediaShape="MOVIE", trackingSpace="TV", titleRomaji="Film Test")
    await gql(
        client,
        'mutation($id: ID!) { linkShowExternalId(showId: $id, service: "tmdb",'
        ' externalId: "77001", url: "https://x") { service } }',
        {"id": show["id"]},
        headers=auth_headers(),
    )
    conn = db.get_connection()
    conn.execute(
        "UPDATE show SET status = ?, available_via_radarr = 'available',"
        " file_path_radarr = '/data/movies/film.mkv' WHERE id = ?",
        (status, show["id"]),
    )
    conn.commit()
    cfg = config.get_current()
    cfg.radarr_url = "http://radarr.test"
    cfg.radarr_api_key = "test-key"
    fake = _FakeRadarrHistory([{
        "eventType": "grabbed", "movie": {"title": "Film Test", "tmdbId": 77001}, "date": grab_date,
    }])
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **kw: fake)
    return show


GRABBED_MOVIES = "{ grabbedMovies(withinDays: 3) { id filePathRadarr } }"


async def test_grabbed_movies_takes_a_film_grabbed_in_the_window(client, monkeypatch):
    import datetime as _dt

    recent = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.1234567Z"
    )
    show = await _movie_grab_setup(client, monkeypatch, recent)
    data = await gql(client, GRABBED_MOVIES, headers=auth_headers())
    assert data["grabbedMovies"] == [{"id": show["id"], "filePathRadarr": "/data/movies/film.mkv"}]


async def test_grabbed_movies_ignores_a_grab_outside_the_window(client, monkeypatch):
    import datetime as _dt

    old = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await _movie_grab_setup(client, monkeypatch, old)
    assert (await gql(client, GRABBED_MOVIES, headers=auth_headers()))["grabbedMovies"] == []


async def test_grabbed_movies_skips_a_watched_film(client, monkeypatch):
    import datetime as _dt

    recent = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    show = await _movie_grab_setup(client, monkeypatch, recent)
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO watch_event (id, show_id, watched_at, created_at)"
        " VALUES ('w-film1', ?, 'x', 'x')",
        (show["id"],),
    )
    conn.commit()
    assert (await gql(client, GRABBED_MOVIES, headers=auth_headers()))["grabbedMovies"] == []


async def test_grabbed_movies_radarr_unconfigured_or_dropped_gives_nothing(client, monkeypatch):
    import datetime as _dt

    recent = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    await _movie_grab_setup(client, monkeypatch, recent, status="dropped")
    assert (await gql(client, GRABBED_MOVIES, headers=auth_headers()))["grabbedMovies"] == []
    conn = db.get_connection()
    conn.execute("UPDATE show SET status = 'planned'")
    conn.commit()
    config.get_current().radarr_url = ""
    assert (await gql(client, GRABBED_MOVIES, headers=auth_headers()))["grabbedMovies"] == []


async def test_a_watch_of_something_lcars_does_not_have_is_refused_by_name(
    client, migrated_db, caplog
):
    show = await add_show(client)
    _insert_episode_with_air_date(migrated_db, "e-known1", show["id"], "2020-01-01T00:00:00Z")
    watch = """
        mutation($id: ID!, $season: Int, $episode: Int) {
          addWatchEvent(showId: $id, season: $season, episode: $episode, platform: "android-vlc") {
            id
          }
        }
    """
    for variables, name in (
        ({"id": show["id"], "season": 1, "episode": 99}, f"({show['id']}) S01E99"),
        ({"id": "s-gone01", "season": 2, "episode": 3}, "show s-gone01 S02E03"),
        ({"id": "s-gone01"}, "show s-gone01"),  # a film that was removed
    ):
        caplog.clear()
        response = await client.post(
            "/", json={"query": watch, "variables": variables}, headers=auth_headers())
        error = response.json()["errors"][0]
        assert name in error["message"]
        assert error["extensions"]["code"] == "WATCH_NOT_IN_LCARS"  # the Android app reads it
        assert "watch refused" in caplog.text and name in caplog.text
    count = db.get_connection().execute("SELECT count(*) FROM watch_event").fetchone()[0]
    assert count == 0
    await gql(client, watch, {"id": show["id"], "season": 1, "episode": 1}, headers=auth_headers())


async def test_a_mistaken_mark_taken_back_does_not_leave_the_last_season_watching(
    client, migrated_db
):
    """Banshee, 2026-12-30, through the API; and skipLater on setSeasonStatus."""
    show = await add_show(client)
    ids_ = []
    for n in (1, 2, 3):
        await _insert_aired_episode_range(migrated_db, show["id"], n, range(1, 3))
        ids_.append(await _create_season(client, show["id"], n))
    conn = db.get_connection()
    conn.execute("UPDATE season SET status = 'planned', status_set_manually = 0")
    conn.commit()

    async def statuses():
        return [r[0] for r in db.get_connection().execute(
            "SELECT status FROM season WHERE show_id = ? ORDER BY season_number", (show["id"],))]

    add = ("mutation($id: ID!, $s: Int!)"
           " { addWatchEvent(showId: $id, season: $s, episode: 1) { id } }")
    w = await gql(client, add, {"id": show["id"], "s": 3}, headers=auth_headers())
    assert await statuses() == ["planned", "planned", "watching"]
    await gql(client, "mutation($id: ID!) { deleteWatchEvent(watchEventId: $id) }",
              {"id": w["addWatchEvent"]["id"]}, headers=auth_headers())
    assert await statuses() == ["planned"] * 3
    await gql(client, add, {"id": show["id"], "s": 1}, headers=auth_headers())
    assert await statuses() == ["watching", "planned", "planned"]
    assert (await _show_status(client, show["id"])) == "WATCHING"
    await gql(client, "mutation($id: ID!) { setSeasonStatus(seasonId: $id, status: SKIPPED,"
              " confirmed: true, skipLater: false) { id } }", {"id": ids_[1]},
              headers=auth_headers())
    assert await statuses() == ["watching", "skipped", "planned"]


@pytest.mark.parametrize("before", ["planned", "skipped"])
async def test_a_mark_taken_back_is_taken_back_on_the_lists_too(
    client, migrated_db, monkeypatch, before
):
    show = await add_show(client)
    await _insert_aired_episode_range(migrated_db, show["id"], 1, range(1, 4))
    season_id = await _create_season(client, show["id"], 1)
    conn = db.get_connection()
    conn.execute("UPDATE season SET status = ?, status_set_manually = 1, anilist_id = 501,"
                 " mal_id = 502 WHERE id = ?", (before, season_id))
    conn.commit()
    config.set_current(config.Config(anilist_access_token="tok", mal_access_token="tok"))
    entry = {"anilist": {}, "mal": {}}  # what each list holds, None once deleted

    def save(service):
        def write(token, ext, **fields):
            entry[service] = {**(entry[service] or {}), **fields}
            return fields
        return write

    monkeypatch.setattr(anilist_client, "save_media_list_entry", save("anilist"))
    monkeypatch.setattr(mal_client, "update_my_list_status", save("mal"))
    monkeypatch.setattr(anilist_client, "fetch_my_list_entry_id", lambda *a: 9)
    monkeypatch.setattr(anilist_client, "delete_media_list_entry",
                        lambda *a, **kw: entry.update(anilist=None))
    monkeypatch.setattr(mal_client, "delete_my_list_status", lambda *a: entry.update(mal=None))
    w = await gql(client, "mutation($id: ID!) { addWatchEvent(showId: $id, season: 1, episode: 1)"
                  " { id } }", {"id": show["id"]}, headers=auth_headers())
    assert entry["anilist"]["status"] == "CURRENT" and entry["anilist"]["progress"] == 1
    assert entry["mal"]["status"] == "watching"
    await gql(client, "mutation($id: ID!) { deleteWatchEvent(watchEventId: $id) }",
              {"id": w["addWatchEvent"]["id"]}, headers=auth_headers())
    if before == "skipped":
        assert entry == {"anilist": None, "mal": None}
    else:
        assert (entry["anilist"]["status"], entry["anilist"]["progress"]) == ("PLANNING", 0)
        assert (entry["mal"]["status"], entry["mal"]["num_watched_episodes"]) == (
            "plan_to_watch", 0)
