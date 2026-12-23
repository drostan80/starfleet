"""The Statistics page's data in one answer (`Query.statsPage`, 2026-12-23).

The page draws and re-draws in the browser (by type, by titles, hours or score), so this sends one
row per show and the watch history added up per day. Same library, counts and scores as the List
page (list_page.py): the two must agree.

What was watched WHEN is only known for part of the history. An import wrote thousands of watches
at once, so those days say nothing (list_page.BULK_WATCH_DAY) and are counted as `undated`. So do
episodes of one show marked at the very same second (AT_ONCE): that is a season ticked as a whole.
"""

import datetime
from collections import defaultdict
from zoneinfo import ZoneInfo

from lcars import config, list_page, status_rules

AT_ONCE = 8  # up to 7 at a time come from AniList ("watched episode 4 - 10"): that day is real


def _type(media_shape: str, tracking_space: str) -> str:
    return "movie" if media_shape == "movie" else "anime" if tracking_space == "anime" else "tv"


def _minutes(conn) -> dict:
    """{show: minutes watched, watched episodes of known length, minutes not watched yet}."""
    return {r["show_id"]: r for r in conn.execute(
        "SELECT e.show_id, SUM(CASE WHEN state = 'watched' THEN mins ELSE 0 END) AS seen,"
        " SUM(state = 'watched' AND mins > 0) AS known,"
        " SUM(CASE WHEN state = 'unwatched' THEN mins ELSE 0 END) AS left"
        " FROM (SELECT episode.*, COALESCE(NULLIF(runtime_minutes, 0),"
        "       (SELECT duration_minutes FROM show WHERE show.id = episode.show_id), 0) AS mins"
        "       FROM episode WHERE kind = 'regular' AND season > 0) e"
        f" WHERE {status_rules.followed_sql('e')} GROUP BY e.show_id")}


def _history(conn, scores: dict) -> dict:
    zone = ZoneInfo(config.get_current().home_timezone)
    bulk = list_page.bulk_days(conn)
    days: dict = defaultdict(lambda: [0, 0])
    years: dict = defaultdict(lambda: [0, 0])
    clock = {t: [0] * 168 for t in ("anime", "tv", "movie")}
    at_once = {(r[0], r[1]) for r in conn.execute(
        "SELECT show_id, watched_at FROM watch_event GROUP BY 1, 2 HAVING COUNT(*) >= ?",
        (AT_ONCE,))}
    seen: set = set()
    dated: dict = defaultdict(set)
    whole: dict = defaultdict(set)
    for r in conn.execute(
        "SELECT w.show_id, w.season, w.episode, w.watched_at, w.platform, s.media_shape,"
        " s.tracking_space, COALESCE(NULLIF(e.runtime_minutes, 0), s.duration_minutes, 0) AS mins"
        " FROM watch_event w JOIN show s ON s.id = w.show_id LEFT JOIN episode e"
        " ON e.show_id = w.show_id AND e.season = w.season AND e.episode = w.episode"
    ):
        kind = _type(r["media_shape"], r["tracking_space"])
        what = (r["show_id"], r["season"], r["episode"])
        whole[kind].add(what)
        if (r["platform"] == "trakt_import" or r["watched_at"][:10] in bulk
                or (r["show_id"], r["watched_at"]) in at_once):
            continue
        at = datetime.datetime.fromisoformat(r["watched_at"]).astimezone(zone)
        day = at.date().isoformat()
        if (what, day) in seen:
            continue  # the same watch, reported by two places
        seen.add((what, day))
        dated[kind].add(what)
        for box in (days[day, kind], years[day[:4], kind, r["show_id"]]):
            box[0] += 1
            box[1] += r["mins"]
        if not r["watched_at"][10:].startswith("T00:00:00"):  # a date without a time
            clock[kind][at.weekday() * 24 + at.hour] += 1
    return {
        "days": [[d, k, n, m] for (d, k), (n, m) in sorted(days.items())],
        "years": [[int(y), k, s, n, m, scores.get(s)]
                  for (y, k, s), (n, m) in sorted(years.items())],
        "clock": clock,
        "undated": {k: len(whole[k] - dated[k]) for k in clock},
        "today": datetime.datetime.now(zone).date().isoformat(),
    }


def build(conn) -> dict:
    minutes = _minutes(conn)
    shows, scores = [], {}
    for s in list_page.build(conn)["shows"]:
        rated = [z["score"] for z in s["seasons"] if z["score"] is not None]
        score = s["score"]
        if score is None and rated:
            score = sum(rated) / len(rated)
        scores[s["id"]] = score
        m, film = minutes.get(s["id"]), s["type"] == "movie"
        length = s["mins"] or 0
        shows.append({
            "id": s["id"], "title": s["title"], "type": s["type"], "status": s["status"],
            "score": score, "genres": s["genres"], "studios": s["studios"],
            "year": int(s["first"][:4]) if s["first"] else None,
            "total": s["total"], "watched": s["watched"],
            "known": int(bool(s["watched"] and length)) if film else (m["known"] if m else 0),
            "mins": length * s["watched"] if film else (m["seen"] if m else 0),
            "left": length * (1 - s["watched"]) if film else (m["left"] if m else 0),
        })
    return {"shows": shows, **_history(conn, scores)}
