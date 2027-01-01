"""Length and genres of the TV shows and films that have none (2026-12-23, for the statistics).

Anime have both from AniList; Sonarr knows only the series it still holds, so most finished TV
shows had neither. TMDB answers both in one call. Only empty fields are filled, never replaced.

One show per step (pieces.py), a batch per hour. What TMDB does not know is asked again after
RECHECK_DAYS: `release_checked_at` remembers when for a series; for a film that column belongs to
film_dates.py, so `_asked` does, until the next restart.
"""

import json
import logging
import statistics
import time

from lcars import config, tmdb_client, util

log = logging.getLogger(__name__)

BATCH = 40
RECHECK_DAYS = 90
_asked: dict[str, float] = {}


def _due(conn) -> list:
    rows = conn.execute(
        "SELECT s.id, s.media_shape, x.external_id AS tmdb FROM show s"
        " JOIN show_external_id x ON x.show_id = s.id AND x.service = 'tmdb'"
        " WHERE s.tracked = 1 AND s.status <> 'skipped' AND s.tracking_space = 'tv'"
        " AND (s.duration_minutes IS NULL OR COALESCE(s.genres_raw, '[]') = '[]')"
        " AND (s.media_shape = 'movie' OR s.release_checked_at IS NULL OR s.release_checked_at < ?)"
        " ORDER BY s.status <> 'completed', s.id",
        (util.utc_iso_offset(-RECHECK_DAYS),)).fetchall()
    again = time.time() - RECHECK_DAYS * 86400
    return [r for r in rows if _asked.get(r["id"], 0) < again]


def facts(client: tmdb_client.TmdbClient, tmdb_id: int, movie: bool) -> tuple[int | None, list]:
    """(minutes, genres). A series: the middle length of its first season's episodes, as one long
    finale would mislead."""
    data = client.details(tmdb_id, movie=movie) or {}
    if movie:
        minutes = data.get("runtime") or None
    else:
        known = [e["runtime"] for e in (data.get("season/1") or {}).get("episodes") or []
                 if e.get("runtime")] or data.get("episode_run_time") or []
        minutes = round(statistics.median(known)) if known else None
    # as TMDB says it: its "Sci-Fi & Fantasy" does not tell which of the two
    return minutes, [g["name"] for g in data.get("genres") or []]


def usual_minutes(conn, show_id: str | None = None):
    """How long an episode (or the film) is: the show's own length, else the middle one of its
    episodes. None: not known. Without `show_id`: {show: minutes} of every show that has one."""
    one, args = (" AND s.id = ?", (show_id,)) if show_id else ("", ())
    out = dict(conn.execute("SELECT s.id, s.duration_minutes FROM show s"
                            f" WHERE s.duration_minutes > 0{one}", args).fetchall())
    eps: dict[str, list] = {}
    if not (show_id and out):
        for sid, minutes in conn.execute(
            "SELECT e.show_id, e.runtime_minutes FROM show s JOIN episode e ON e.show_id = s.id"
            " WHERE COALESCE(s.duration_minutes, 0) = 0 AND e.runtime_minutes > 0"
            f" AND e.season > 0{one}", args):
            eps.setdefault(sid, []).append(minutes)
    out |= {sid: round(statistics.median(m)) for sid, m in eps.items()}
    return out.get(show_id) if show_id else out


def fill_steps(conn, limit: int = BATCH):
    due = _due(conn)
    key = config.get_current().tmdb_api_key
    if not due or not key:
        return {"filled": 0, "remaining": len(due)}
    filled = asked = 0
    with tmdb_client.TmdbClient(key) as client:
        for show in due[:limit]:
            yield "a show"
            try:
                minutes, genres = facts(client, int(show["tmdb"]), show["media_shape"] == "movie")
            except tmdb_client.TmdbError as e:
                log.warning("show facts: stopped at %s: %s", show["id"], e)
                break  # TMDB is not answering: the next hour goes on from here
            asked += 1
            _asked[show["id"]] = time.time()
            filled += bool(minutes or genres)
            conn.execute(
                "UPDATE show SET duration_minutes = COALESCE(duration_minutes, ?),"
                " genres_raw = CASE WHEN COALESCE(genres_raw, '[]') = '[]' THEN ?"
                "              ELSE genres_raw END,"
                " release_checked_at = CASE WHEN media_shape = 'episodic' THEN ?"
                "                      ELSE release_checked_at END WHERE id = ?",
                (minutes, json.dumps(genres) if genres else None, util.now_utc_iso(), show["id"]))
    conn.commit()
    return {"filled": filled, "remaining": len(due) - asked}
