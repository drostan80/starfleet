"""TVDB v4 API client — artwork retrieval (2026-08-30).

Fetches poster, banner, and background artwork for series and movies
from the TVDB v4 API.  Auth is JWT-based: ``POST /v4/login`` with the
API key mints a token (exp ~1 month); the client caches it in-process
and re-authenticates on 401.

Artwork and episode-synopsis endpoints, plus (2026-09-29, R1.2e) the
aired-order episode list for shows Sonarr doesn't hold.  Other
episode/series metadata comes from AniList and Sonarr/Radarr.

TVDB artwork type IDs (from ``/v4/artwork/types``):
  Series: 1=banner, 2=poster, 3=background, 5=icon, 22=clearart, 23=clearlogo
  Season: 6=banner, 7=poster, 8=background, 10=icon
  Movie:  14=poster, 15=background, 16=banner, 18=icon
"""

from __future__ import annotations

import httpx

BASE_URL = "https://api4.thetvdb.com/v4"

# Map TVDB artwork type IDs to our art_asset.kind values.
_SERIES_TYPE_MAP = {1: "banner", 2: "poster", 3: "background"}
_SEASON_TYPE_MAP = {6: "banner", 7: "poster", 8: "background"}
_MOVIE_TYPE_MAP  = {14: "poster", 15: "background", 16: "banner"}


class TvdbError(Exception):
    pass


class TvdbClient:
    def __init__(
        self,
        api_key: str,
        timeout: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        self._token: str | None = None
        self._client = client or httpx.Client(base_url=BASE_URL, timeout=timeout)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> TvdbClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- auth ---------------------------------------------------------------

    def _authenticate(self) -> None:
        """Obtain a JWT from TVDB.  Called once, then on 401 retry."""
        try:
            resp = self._client.post("/login", json={"apikey": self._api_key})
        except httpx.ConnectError as e:
            raise TvdbError("Could not connect to TVDB") from e
        except httpx.TimeoutException as e:
            raise TvdbError("Timed out talking to TVDB") from e
        if resp.status_code == 401:
            raise TvdbError("TVDB rejected the API key (401 Unauthorized)")
        if resp.status_code >= 400:
            raise TvdbError(f"TVDB login error: HTTP {resp.status_code}")
        data = resp.json()
        self._token = data.get("data", {}).get("token")
        if not self._token:
            raise TvdbError("TVDB login returned no token")

    def _get(self, path: str, params: dict | None = None) -> dict | None:
        """GET with automatic auth and single-retry on 401."""
        if self._token is None:
            self._authenticate()

        for attempt in range(2):
            try:
                resp = self._client.get(
                    path,
                    params=params,
                    headers={"Authorization": f"Bearer {self._token}"},
                )
            except httpx.ConnectError as e:
                raise TvdbError("Could not connect to TVDB") from e
            except httpx.TimeoutException as e:
                raise TvdbError("Timed out talking to TVDB") from e

            if resp.status_code == 401 and attempt == 0:
                self._authenticate()
                continue
            if resp.status_code == 404:
                return None
            if resp.status_code >= 400:
                raise TvdbError(f"TVDB error: HTTP {resp.status_code}")
            return resp.json()

        raise TvdbError("TVDB auth failed after retry")  # unreachable in practice

    # -- public API ---------------------------------------------------------

    def search_series(self, title: str, limit: int = 10) -> list[dict]:
        """TheTVDB's own search, best match first, in the shape of Sonarr's lookup:
        ``[{title, year, tvdbId, overview, alternateTitles: [{title}]}]``, English where it has
        it. It knows other languages and new shows Sonarr's search may miss."""
        data = self._get("/search", {"query": title, "type": "series", "limit": limit}) or {}
        out = []
        for r in data.get("data") or []:
            if not str(r.get("tvdb_id") or "").isdigit():
                continue
            english = (r.get("translations") or {}).get("eng")
            year = str(r.get("year") or "")
            names = [r.get("name"), *(r.get("aliases") or [])]
            out.append({
                "title": english or r.get("name") or "?",
                "year": int(year) if year.isdigit() else None,
                "tvdbId": int(r["tvdb_id"]),
                "overview": (r.get("overviews") or {}).get("eng") or r.get("overview"),
                "alternateTitles": [{"title": n} for n in names if n],
                "remotePoster": r.get("image_url"),
                "foundBy": "tvdb",
            })
        return out

    def series_artworks(self, tvdb_id: int) -> list[dict]:
        """Fetch all artwork for a series, returning normalized dicts.

        Each dict: ``{kind, url, width, height, language, source_score,
        season_number}`` — ``season_number`` is non-null only for
        season-scoped art (type 7/6/8).

        The season mapping (tvdb seasonId → season number) is resolved
        from the series' extended info in the same request batch.
        """
        # 1. Get season mapping: tvdb seasonId → season number
        extended = self._get(f"/series/{tvdb_id}/extended")
        if not extended:
            return []
        season_map: dict[int, int] = {}
        for s in (extended.get("data") or {}).get("seasons") or []:
            stype = (s.get("type") or {}).get("name") or ""
            # Only "Aired Order" seasons — ignore "Absolute Order" etc.
            if "aired" in stype.lower() or stype == "":
                sid = s.get("id")
                snum = s.get("number")
                if sid is not None and snum is not None:
                    season_map[sid] = snum

        # 2. Get artworks
        art_resp = self._get(f"/series/{tvdb_id}/artworks")
        if not art_resp:
            return []
        raw_arts = (art_resp.get("data") or {}).get("artworks") or []

        results = []
        for art in raw_arts:
            art_type = art.get("type")
            url = art.get("image")
            if not url or art_type is None:
                continue

            kind = _SERIES_TYPE_MAP.get(art_type) or _SEASON_TYPE_MAP.get(art_type)
            if kind is None:
                continue  # icon, clearart, clearlogo, cinemagraph — skip

            season_number = None
            if art_type in _SEASON_TYPE_MAP:
                season_tvdb_id = art.get("seasonId")
                if season_tvdb_id is not None:
                    season_number = season_map.get(season_tvdb_id)
                    # Can't map to an LCARS season — skip rather than guess
                    if season_number is None:
                        continue

            results.append({
                "kind": kind,
                "url": url,
                "width": art.get("width"),
                "height": art.get("height"),
                "language": art.get("language"),
                "source_score": art.get("score"),
                "season_number": season_number,
            })

        return results

    def series_episode_synopses(self, tvdb_id: int, lang: str = "eng") -> list[dict]:
        """Fetch episode overviews for a series.

        Returns list of ``{season, episode, overview}`` dicts for episodes
        that have a non-empty ``overview``.  Uses the default (aired-order)
        season type; paginates until exhausted.

        ``lang`` selects the translation language (TVDB v4 3-letter code,
        e.g. ``eng``, ``jpn``).  Defaults to English so anime shows get
        English overviews instead of the series' primary language.
        """
        results = []
        page = 0
        while True:
            data = self._get(
                f"/series/{tvdb_id}/episodes/default/{lang}",
                params={"page": page},
            )
            if not data:
                break
            episodes = (data.get("data") or {}).get("episodes") or []
            if not episodes:
                break
            for ep in episodes:
                overview = (ep.get("overview") or "").strip()
                if overview:
                    results.append({
                        "season": ep.get("seasonNumber"),
                        "episode": ep.get("number"),
                        "overview": overview,
                    })
            # No more pages?
            links = data.get("links") or {}
            if page >= (links.get("total_items", 0) // max(len(episodes), 1)):
                # TVDB v4 pagination: check if next page exists
                next_url = links.get("next")
                if not next_url:
                    break
            page += 1
            if page > 50:  # safety cap
                break
        return results

    def series_episodes(self, tvdb_id: int, lang: str = "eng") -> list[dict] | None:
        """The aired-order episode list of a series, straight from TVDB
        (RULEBOOK R1.2e — Sonarr is only a proxy for this).

        Returns ``[{season, episode, aired, title, absolute, runtime}]`` for
        every episode with a season and an episode number (season 0 included);
        ``aired`` is TVDB's date-only ``YYYY-MM-DD`` or None, ``absolute`` is
        TVDB's absolute number or None.  ``None`` (not ``[]``) when TVDB has no
        such series.  Read-only; paginates until the last page.  ``lang`` picks the
        title translation (English, like Sonarr's titles; TVDB falls back to the
        original where there is none).
        """
        results: list[dict] = []
        page = 0
        while True:
            data = self._get(f"/series/{tvdb_id}/episodes/default/{lang}", params={"page": page})
            if not data:
                return results if page else None
            episodes = (data.get("data") or {}).get("episodes") or []
            for ep in episodes:
                season, number = ep.get("seasonNumber"), ep.get("number")
                if season is None or number is None:
                    continue
                results.append({
                    "season": season,
                    "episode": number,
                    "aired": (ep.get("aired") or "").strip() or None,
                    "title": (ep.get("name") or "").strip() or None,
                    "absolute": ep.get("absoluteNumber"),
                    "runtime": ep.get("runtime"),
                })
            if not episodes or not (data.get("links") or {}).get("next"):
                return results
            page += 1
            if page > 100:  # safety cap
                return results

    def series_synopsis(self, tvdb_id: int, lang: str = "eng") -> str | None:
        """Fetch the series-level overview from TVDB.

        Uses the ``/series/{id}/translations/{lang}`` endpoint to get
        the overview in the requested language (default English).
        Falls back to the untranslated overview if the translation
        endpoint returns nothing.
        """
        # Try translated overview first
        data = self._get(f"/series/{tvdb_id}/translations/{lang}")
        if data:
            overview = ((data.get("data") or {}).get("overview") or "").strip()
            if overview:
                return overview
        # Fall back to default (may be non-English)
        data = self._get(f"/series/{tvdb_id}")
        if not data:
            return None
        return ((data.get("data") or {}).get("overview") or "").strip() or None

    def movie_artworks(self, tvdb_id: int) -> list[dict]:
        """Fetch all artwork for a movie, returning normalized dicts.

        Each dict: ``{kind, url, width, height, language, source_score}``.
        No season_number (movies have no seasons).
        """
        art_resp = self._get(f"/movies/{tvdb_id}/extended")
        if not art_resp:
            return []
        raw_arts = (art_resp.get("data") or {}).get("artworks") or []

        results = []
        for art in raw_arts:
            art_type = art.get("type")
            url = art.get("image")
            if not url or art_type is None:
                continue

            kind = _MOVIE_TYPE_MAP.get(art_type)
            if kind is None:
                continue

            results.append({
                "kind": kind,
                "url": url,
                "width": art.get("width"),
                "height": art.get("height"),
                "language": art.get("language"),
                "source_score": art.get("score"),
                "season_number": None,
            })

        return results
