"""Release dates of the films (`show.release_date`, 2026-12-23).

A film has no episodes, so nothing gave it a year. TMDB's release date is the one stored; Radarr
holds the same cinema date for its whole library in one answer, so it is asked first; a film
neither can date takes its AniList entry's start date.

A few films per call: LCARS answers one request at a time, so a long run would hold up the site.
A film whose date has passed is never looked up again; one without a date, or still to come, is
looked up again after a week.
"""

import logging

from lcars import anilist_client, config, radarr_client, season_ranges, tmdb_client, util

log = logging.getLogger(__name__)

BATCH = 5
RECHECK_DAYS = 7


def _due(conn, now: str) -> list:
    return conn.execute(
        "SELECT s.id, (SELECT external_id FROM show_external_id x WHERE x.show_id = s.id"
        " AND x.service = 'tmdb') AS tmdb FROM show s"
        " WHERE s.media_shape = 'movie' AND s.tracked = 1 AND s.status <> 'skipped'"
        " AND (s.release_date IS NULL OR s.release_date > ?)"
        " AND (s.release_checked_at IS NULL OR s.release_checked_at < ?)"
        " ORDER BY s.release_checked_at IS NOT NULL, s.release_checked_at, s.id",
        (now[:10], util.utc_iso_offset(-RECHECK_DAYS))).fetchall()


def _from_radarr(cfg) -> dict[str, str]:
    """{tmdb id: day in cinemas} of Radarr's library; empty when it does not answer."""
    if not cfg.radarr_url or not cfg.radarr_api_key:
        return {}
    try:
        with radarr_client.RadarrClient(cfg.radarr_url, cfg.radarr_api_key) as client:
            return {str(m["tmdbId"]): m["inCinemas"][:10] for m in client.all_movies()
                    if m.get("tmdbId") and m.get("inCinemas")}
    except radarr_client.RadarrError as e:
        log.warning("film dates: Radarr did not answer: %s", e)
        return {}


def _from_anilist(anilist_id: int) -> str | None:
    d = (anilist_client.fetch_media_facts(anilist_id) or {}).get("startDate") or {}
    if not (d.get("year") and d.get("month") and d.get("day")):
        return None
    return f"{d['year']:04d}-{d['month']:02d}-{d['day']:02d}"


def fill(conn, limit: int = BATCH) -> dict:
    """Look up the films due a date. Returns how many got one and how many are still due."""
    now = util.now_utc_iso()
    due = _due(conn, now)
    if not due:
        return {"filled": 0, "remaining": 0}
    cfg = config.get_current()
    radarr = _from_radarr(cfg)
    filled = lookups = done = failed = 0
    for film in due:
        day = radarr.get(str(film["tmdb"]))
        if day is None:
            if lookups >= limit or failed > 1:
                continue  # its turn comes at the next call (or the service is not answering)
            anilist_id = season_ranges.show_list_id(conn, film["id"], "anilist")
            ask_tmdb = film["tmdb"] and cfg.tmdb_api_key
            if not ask_tmdb and not anilist_id:
                continue  # nobody to ask: not a look-up, so not marked as one
            lookups += 1
            try:
                if ask_tmdb:
                    with tmdb_client.TmdbClient(cfg.tmdb_api_key) as client:
                        day = client.movie_release_date(int(film["tmdb"]))
                if day is None and anilist_id:
                    day = _from_anilist(int(anilist_id))
            except (tmdb_client.TmdbError, anilist_client.AniListError) as e:
                log.warning("film dates: %s: %s", film["id"], e)
                failed += 1
                continue
        # COALESCE: a source that has lost the date does not take a known one away
        conn.execute(
            "UPDATE show SET release_date = COALESCE(?, release_date), release_checked_at = ?"
            " WHERE id = ?", (day, now, film["id"]))
        done += 1
        filled += day is not None
    conn.commit()
    return {"filled": filled, "remaining": len(due) - done}
