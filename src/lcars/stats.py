"""The Statistics page's data in one answer (`Query.statsPage`, 2026-12-23).

The page draws and re-draws in the browser (by type, by titles, hours or score), so this sends one
row per show and the watch history added up per day. Same library, counts and scores as the List
page (list_page.py): the two must agree.

What was watched WHEN is only known for part of the history. An import wrote thousands of watches
at once, and a season ticked as a whole says nothing either: those are counted as `undated`
(list_page.undated_watches).
"""

import datetime
from collections import defaultdict
from zoneinfo import ZoneInfo

from lcars import config, list_page, status_rules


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


def _watches(conn, where: str = "", params: tuple = (), *, all_of_them: bool = False):
    """Every viewing with its day at home, oldest first. Two reports of one viewing (the player and
    a click, the same episode on the same day) are one, with both ids. Those without a real day are
    left out, or flagged with `all_of_them`."""
    zone = ZoneInfo(config.get_current().home_timezone)
    undated = list_page.undated_watches(conn)
    found: dict = {}
    for r in conn.execute(
        "SELECT w.id, w.show_id, w.season, w.episode, w.watched_at, s.media_shape,"
        " s.tracking_space, e.title AS episode_title,"
        " COALESCE(NULLIF(e.runtime_minutes, 0), s.duration_minutes, 0) AS mins"
        " FROM watch_event w JOIN show s ON s.id = w.show_id LEFT JOIN episode e"
        " ON e.show_id = w.show_id AND e.season = w.season AND e.episode = w.episode"
        f" {where} ORDER BY unixepoch(w.watched_at)", params
    ):
        if r["id"] in undated and not all_of_them:
            continue
        timed = not r["watched_at"][10:].startswith("T00:00:00")  # a date without a time
        at = datetime.datetime.fromisoformat(r["watched_at"]).astimezone(zone)
        day = at.date().isoformat() if timed else r["watched_at"][:10]
        key = (r["show_id"], r["season"], r["episode"], day, r["id"] in undated)
        if key in found:
            found[key]["ids"].append(r["id"])
            continue
        found[key] = {"ids": [r["id"]], "show": r["show_id"], "season": r["season"],
                      "episode": r["episode"], "name": r["episode_title"],
                      "type": _type(r["media_shape"], r["tracking_space"]), "mins": r["mins"],
                      "at": r["watched_at"], "local": at, "day": day, "timed": timed,
                      "batch": r["id"] in undated}
    return list(found.values())


def watch_log(conn, *, day: str | None = None, show_id: str | None = None,
              season: int | None = None) -> list[dict]:
    """The viewings of one day (as the page counts them), or of one show or season, with those that
    have no real day flagged `batch`; newest first then."""
    if show_id is not None:
        where, params = "WHERE w.show_id = ?", (show_id,)
        if season is not None:
            where, params = where + " AND w.season = ?", (show_id, season)
        rows = _watches(conn, where, params, all_of_them=True)[::-1]
    else:
        rows = [w for w in _watches(conn) if w["day"] == day]
    titles = {}
    for w in rows:
        if w["show"] not in titles:
            titles[w["show"]] = list_page.title_of(
                conn.execute("SELECT * FROM show WHERE id = ?", (w["show"],)).fetchone())
    return [{**{k: v for k, v in w.items() if k != "local"}, "title": titles[w["show"]]}
            for w in rows]


def _history(conn, scores: dict) -> dict:
    zone = ZoneInfo(config.get_current().home_timezone)
    days: dict = defaultdict(lambda: [0, 0])
    years: dict = defaultdict(lambda: [0, 0])
    clock = {t: [0] * 168 for t in ("anime", "tv", "movie")}
    dated: dict = defaultdict(set)
    whole: dict = defaultdict(set)
    for w in _watches(conn, all_of_them=True):
        kind, what, day = w["type"], (w["show"], w["season"], w["episode"]), w["day"]
        whole[kind].add(what)
        if w["batch"]:
            continue
        dated[kind].add(what)
        for box in (days[day, kind], years[day[:4], kind, w["show"]]):
            box[0] += 1
            box[1] += w["mins"]
        if w["timed"]:
            clock[kind][w["local"].weekday() * 24 + w["local"].hour] += 1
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
