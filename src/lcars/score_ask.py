"""What you finished in the last days (`Query.toScore`, 2026-12-23): the card that asks for its
score, shows the score it has, and says when its files are deleted (2026-12-24).

Read from the status history, so it also catches what was finished in a player or in Jellyfin,
not only what was ticked on a page. A series is scored by season, a film as a whole. A title is
asked for until its card is answered (`answer`), on any device; finishing it again asks again.
"""

import datetime

from lcars import list_page, util

DAYS = 3
MOST = 20  # more than this at once is an import or a clean-up, not an evening

# Maintainerr's rules on tiny (read 2026-12-24). A season: nothing before 10 days after its last
# episode aired, then unmonitored, and deleted 15 days later. A film: 20 days after it was watched.
AIRED_DAYS, SEASON_DAYS, FILM_DAYS = 10, 15, 20

_SEASONS = (
    "(SELECT COUNT(*) FROM season o WHERE o.show_id = s.id AND o.kind = 'tvdb_season'"
    " AND o.season_number > 0)"
)


def build(conn) -> list[dict]:
    since = util.utc_iso_offset(-DAYS)
    rows = conn.execute(
        "SELECT s.*, z.id AS season_id, z.season_number AS n, z.score AS season_score,"
        f" {_SEASONS} AS seasons, MAX(c.changed_at) AS at"
        " FROM season_status_change c JOIN season z ON z.id = c.season_id"
        " JOIN show s ON s.id = z.show_id"
        " WHERE c.new_status = 'completed' AND c.previous_status IS NOT 'completed'"
        " AND c.changed_at >= ? AND z.status = 'completed' AND z.kind = 'tvdb_season'"
        " AND z.season_number > 0 AND s.tracked = 1 GROUP BY z.id"
        " UNION ALL"
        " SELECT s.*, NULL, NULL, NULL, 0, MAX(c.changed_at) FROM status_change c"
        " JOIN show s ON s.id = c.show_id WHERE c.new_status = 'completed'"
        " AND c.previous_status IS NOT 'completed'"
        " AND c.changed_at >= ? AND s.media_shape = 'movie' AND s.status = 'completed'"
        " AND s.tracked = 1 GROUP BY s.id",
        (since, since)).fetchall()
    answered = dict(conn.execute("SELECT target, answered_at FROM finish_answered").fetchall())
    rows = [r for r in rows if answered.get(r["season_id"] or r["id"], "") < r["at"]]
    if len(rows) > MOST:
        return []
    return [_card(conn, r) for r in sorted(rows, key=lambda r: r["at"], reverse=True)]


def scored_as_show(season_score, show_score, seasons: int) -> bool:
    """One season, scored as a show: the pages show that score, so that is the one to change."""
    return season_score is None and show_score is not None and seasons == 1


def _card(conn, r) -> dict:
    as_show = r["season_id"] is None or scored_as_show(r["season_score"], r["score"], r["seasons"])
    return {"show": r["id"], "season": r["season_id"], "n": r["n"], "at": r["at"],
            "title": list_page.title_of(r), "poster": r["poster_url"], "asShow": as_show,
            "score": r["score"] if as_show else r["season_score"], **_files(conn, r)}


def _files(conn, r) -> dict:
    """files: is it on the server; gone: about when it is deleted unless kept, None while the show
    is not finished as a whole (its files stay until then)."""
    if r["season_id"] is None:
        files = bool(r["available_locally"])
        return {"files": files, "gone": _day(r["at"], FILM_DAYS) if files else None}
    files, aired = conn.execute(
        "SELECT MAX(available_locally), MAX(air_date_utc) FROM episode"
        " WHERE show_id = ? AND season = ?", (r["id"], r["n"])).fetchone()
    if not files or r["status"] != "completed":
        return {"files": bool(files), "gone": None}
    done = conn.execute("SELECT MAX(changed_at) FROM status_change WHERE show_id = ?"
                        " AND new_status = 'completed'", (r["id"],)).fetchone()[0]
    start = max(_day(r["at"]), _day(done or r["at"]), _day(aired or r["at"], AIRED_DAYS))
    return {"files": True, "gone": _day(start, SEASON_DAYS)}


def _day(at: str, days: int = 0) -> str:
    return str(datetime.date.fromisoformat(at[:10]) + datetime.timedelta(days=days))


def answer(conn, targets: list[str]) -> None:
    """The card was answered: with a score, without, or closed."""
    now = util.now_utc_iso()
    conn.executemany(
        "INSERT INTO finish_answered (target, answered_at) VALUES (?, ?)"
        " ON CONFLICT (target) DO UPDATE SET answered_at = excluded.answered_at",
        [(t, now) for t in targets])
