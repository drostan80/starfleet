"""Background art for the calendar's Spotlight view (user, 2026-12-27).

Spotlight shows one of a show's wide backgrounds, picked at random. Most shows have none stored,
so opening one there asks TheTVDB, TMDB and fanart.tv once. Only `background` images are kept:
nothing is selected, and no poster, banner or art-refresh date changes.

The questions to the sources run in a thread (the site keeps answering); the database part does not.
"""

from __future__ import annotations

import asyncio
import logging
import time

from lcars import art, config, fanart_client, freeze, tmdb_client, tvdb_client

log = logging.getLogger(__name__)

# A show with no background anywhere is not asked about again for a day; one whose sources failed,
# for ten minutes. In memory: a restart may ask once more.
_NONE_SECONDS = 24 * 3600
_FAILED_SECONDS = 600
_not_before: dict[str, float] = {}


def _external_id(conn, show_id: str, service: str) -> str | None:
    row = conn.execute(
        "SELECT external_id FROM show_external_id WHERE show_id = ? AND service = ?"
        " AND external_id != '-1' LIMIT 1", (show_id, service)).fetchone()
    return row["external_id"] if row else None


def has_background(conn, show_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM art_asset WHERE show_id = ? AND kind = 'background' LIMIT 1", (show_id,)
    ).fetchone() is not None


def _from_tvdb(key: str, external_id: str, movie: bool) -> list[dict]:
    client = tvdb_client.TvdbClient(key)
    try:
        found = (client.movie_artworks if movie else client.series_artworks)(int(external_id))
    finally:
        client.close()
    return [{**a, "source": "tvdb"} for a in found if a["kind"] == "background"]


def _from_tmdb(key: str, external_id: str, movie: bool) -> list[dict]:
    with tmdb_client.TmdbClient(key) as client:
        data = (client.movie_images if movie else client.tv_images)(int(external_id))
    return [
        {"source": "tmdb", "url": art.TMDB_IMAGE_BASE + b["file_path"], "width": b.get("width"),
         "height": b.get("height"), "language": b.get("iso_639_1"),
         "source_score": int((b.get("vote_average") or 0) * 10)}
        for b in data.get("backdrops") or [] if b.get("file_path")
    ]


def _from_fanart(key: str, external_id: str, movie: bool) -> list[dict]:
    return [{**a, "source": "fanart"} for a in fanart_client.fetch(key, external_id, movie=movie)
            if a["kind"] == "background"]


def _jobs(conn, show) -> list[tuple]:
    """(source, key, id) of each source that is configured and knows the show."""
    cfg = config.get_current()
    movie = show["media_shape"] == "movie"
    tvdb, tmdb = (_external_id(conn, show["id"], s) for s in ("tvdb", "tmdb"))
    fanart = (tmdb or _external_id(conn, show["id"], "imdb")) if movie else tvdb
    return [(ask, key, external_id) for ask, key, external_id in (
        (_from_tvdb, cfg.tvdb_api_key, tvdb),
        (_from_tmdb, cfg.tmdb_api_key, tmdb),
        (_from_fanart, cfg.fanart_api_key, fanart),
    ) if key and external_id]


def _ask(jobs: list[tuple], movie: bool) -> tuple[list[dict], bool]:
    """Every source's backgrounds, and whether one of them failed. Touches no database."""
    found, failed = [], False
    for ask, key, external_id in jobs:
        try:
            found += ask(key, external_id, movie)
        except Exception as e:  # one source down never hides the others
            failed = True
            log.warning("background art, %s: %s", ask.__name__[6:], type(e).__name__)
    return found, failed


async def fetch(conn, show_id: str) -> int:
    """Stores the show's backgrounds when it has none yet; returns how many were found."""
    if freeze.frozen() or has_background(conn, show_id):
        return 0
    if time.monotonic() < _not_before.get(show_id, 0):
        return 0
    show = conn.execute("SELECT id, media_shape FROM show WHERE id = ?", (show_id,)).fetchone()
    found, failed = await asyncio.to_thread(
        _ask, _jobs(conn, show), show["media_shape"] == "movie")
    # TVDB numbers seasons as LCARS's TVDB seasons do; parts and minis share a number, never the art
    seasons = {r["season_number"]: r["id"] for r in conn.execute(
        "SELECT id, season_number FROM season WHERE show_id = ? AND kind = 'tvdb_season'",
        (show_id,))}
    count = 0
    for a in found:
        number = a.get("season_number")
        if number is not None and number not in seasons:
            continue
        art.upsert_asset(
            conn, show_id, seasons.get(number), "background", a["source"], a["url"],
            width=a.get("width"), height=a.get("height"), language=a.get("language"),
            source_score=a.get("source_score"))
        count += 1
    conn.commit()
    if not count:
        _not_before[show_id] = time.monotonic() + (_FAILED_SECONDS if failed else _NONE_SECONDS)
    return count
