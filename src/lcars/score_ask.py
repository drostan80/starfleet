"""What you finished in the last days and have not scored (`Query.toScore`, 2026-12-23).

Read from the status history, so it also catches what was finished in a player or in Jellyfin,
not only what was ticked on a page. A series is scored by season, a film as a whole.
"""

from lcars import list_page, util

DAYS = 3
MOST = 20  # more than this at once is an import or a clean-up, not an evening


def build(conn) -> list[dict]:
    since = util.utc_iso_offset(-DAYS)
    rows = conn.execute(
        "SELECT s.*, z.id AS season_id, z.season_number AS n, MAX(c.changed_at) AS at"
        " FROM season_status_change c JOIN season z ON z.id = c.season_id"
        " JOIN show s ON s.id = z.show_id"
        " WHERE c.new_status = 'completed' AND c.previous_status IS NOT 'completed'"
        " AND c.changed_at >= ? AND z.status = 'completed' AND z.kind = 'tvdb_season'"
        " AND z.season_number > 0 AND z.score IS NULL AND s.tracked = 1"
        # one season, already scored as a show: nothing to ask
        " AND (s.score IS NULL OR (SELECT COUNT(*) FROM season o WHERE o.show_id = s.id"
        "      AND o.kind = 'tvdb_season' AND o.season_number > 0) > 1) GROUP BY z.id"
        " UNION ALL"
        " SELECT s.*, NULL, NULL, MAX(c.changed_at) FROM status_change c"
        " JOIN show s ON s.id = c.show_id WHERE c.new_status = 'completed'"
        " AND c.changed_at >= ? AND s.media_shape = 'movie' AND s.status = 'completed'"
        " AND s.score IS NULL AND s.tracked = 1 GROUP BY s.id",
        (since, since)).fetchall()
    if len(rows) > MOST:
        return []
    return [{"show": r["id"], "season": r["season_id"], "n": r["n"], "at": r["at"],
             "title": list_page.title_of(r), "poster": r["poster_url"]}
            for r in sorted(rows, key=lambda r: r["at"], reverse=True)]
