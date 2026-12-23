#!/usr/bin/env python3
"""The four R1.11c shows (user 2026-12-23: "yes, snapshot first then make all four fixes").
Dry run by default; refuses when anything differs from what was looked at.

1. Apothecary Diaries S3: the film (S00E63, 93 min) took abs 61, so S3E13-24 are 62-73, but the
   hand-placed part 2 still spanned 61-72: AniList's dates landed one episode early (the film got
   2027-04-02, S3E13-23 a week late). Part 2 -> 62-73; dates back to Sonarr's own (they equal
   AniList's schedule on the right episodes). Part 1 (12/12, finished) -> completed.
2. Mushoku Tensei S3: its own entry (178789) becomes part 1 (abs 48-61), completed.
3. Chitose S1 part 2 (11/11, finished) -> completed.
   Both parts' spans also held the skipped minis between their episodes: cut around them.
4. Attack on Titan S4: The Final Chapters 1 and 2 (abs 95, 96) -> parts 3 and 4.

    docker exec -i lcars python - [--apply] < part_fixes_20261223.py
"""

import os
import sys

from lcars import (
    air_sources,
    config,
    db,
    level_parts,
    resolvers,
    season_status_log,
    status_rules,
    util,
)

DB = os.environ.get("LCARS_FIX_DB", "/db/lcars.db")
APPLY = "--apply" in sys.argv
BY = "fix-20261223"
APOTH, MUSHOKU, CHITOSE, AOT = "s-hhbjpn", "s-rb9hgw", "s-1tbhng", "s-cdv9jq"


def row(conn, season_id):
    r = conn.execute("SELECT * FROM season WHERE id = ?", (season_id,)).fetchone()
    if r is None:
        raise SystemExit(f"REFUSED: {season_id} is gone")
    return r


def spans(conn, season_id):
    return [tuple(r) for r in conn.execute(
        "SELECT abs_from, abs_to FROM season_span WHERE season_id = ? ORDER BY 1", (season_id,))]


def need(ok, what):
    if not ok:
        raise SystemExit(f"REFUSED, changed since the look: {what}")


def last_watch(conn, season_id):
    """When the level's last episode was first watched."""
    eps = status_rules.level_episodes(conn, row(conn, season_id))
    need(eps and all(e["state"] == "watched" for e in eps), f"{season_id} is not fully watched")
    return max(conn.execute(
        "SELECT MIN(watched_at) FROM watch_event WHERE show_id = ? AND season = ? AND episode = ?",
        (row(conn, season_id)["show_id"], e["season"], e["episode"])).fetchone()[0] for e in eps)


def recut(conn, season_id, first, last):
    """The part's span cut along its season's own gaps, so the minis between two episodes (49.5,
    skipped) are not the part's: they kept it from completing, and completing it would have
    marked them watched."""
    parent = row(conn, row(conn, season_id)["parent_id"])
    eps = [e for e in level_parts.parent_episodes(conn, parent)
           if first <= e["absolute_number"] <= last]
    need(len(eps) == last - first + 1, f"{season_id} episodes {first}-{last}")
    conn.execute("DELETE FROM season_span WHERE season_id = ?", (season_id,))
    conn.executemany("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, ?, ?)",
                     [(season_id, a, b) for a, b in
                      level_parts._spans_for(eps, spans(conn, parent["id"]))])


def apothecary(conn):
    part2, now = "z-1dt89q", util.now_utc_iso()
    need(spans(conn, part2) == [(61, 72)] and row(conn, part2)["anilist_id"] == 200927,
         "Apothecary S3 part 2")
    eps = conn.execute(
        "SELECT * FROM episode WHERE show_id = ? AND ((season = 3 AND episode BETWEEN 13 AND 24)"
        " OR (season = 0 AND episode = 63)) ORDER BY absolute_number", (APOTH,)).fetchall()
    need([e["absolute_number"] for e in eps] == list(range(61, 74)) and eps[0]["season"] == 0
         and all(e["air_date_raw_sonarr"] for e in eps), "Apothecary numbers")
    conn.execute("DELETE FROM season_span WHERE season_id = ?", (part2,))
    conn.execute("INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, 62, 73)",
                 (part2,))
    conn.execute("UPDATE season SET abs_start = 62, abs_end = 73, updated_at = ? WHERE id = ?",
                 (now, part2))
    for e in eps:
        # AniList's date for the episode before/after this one: refetched for the right one
        conn.execute("DELETE FROM episode_air_candidate WHERE episode_id = ? AND source ="
                     " 'anilist'", (e["id"],))
        if e["air_date_utc"] != e["air_date_raw_sonarr"]:
            air_sources._write_date(conn, e["id"], True, "sonarr", e["air_date_raw_sonarr"],
                                    "time", None, BY, now)


def mushoku(conn):
    s3 = row(conn, "z-daq8dm")
    need(s3["anilist_id"] == 178789 and s3["mal_id"] == 59193 and spans(conn, s3["id"]) ==
         [(48, 61)] and spans(conn, "z-4fb849") == [], "Mushoku Tensei S3")
    plan = level_parts.plan(conn, s3, [{"anilist_id": 178789, "mal_id": 59193, "count": 14,
                                       "start_abs": 48, "row": s3, "total": 14}])
    part = level_parts.apply(conn, plan)[0]
    conn.execute("UPDATE season SET part_number = 1, manual_override = 1, list_sync = 1"
                 " WHERE id = ?", (part,))
    conn.execute("UPDATE season_external_id SET season_id = ? WHERE season_id = ?"
                 " AND service = 'syoboi'", (part, s3["id"]))
    return part


def titan(conn):
    s4 = row(conn, "z-vrwavb")
    need(s4["anilist_id"] is None and conn.execute(
        "SELECT COUNT(*) FROM season WHERE parent_id = ? AND kind = 'part'",
        (s4["id"],)).fetchone()[0] == 2 and not conn.execute(
        "SELECT 1 FROM season WHERE anilist_id IN (146984, 162314)").fetchone(), "AoT S4")
    # MAL keeps both films as one entry (51535): held once, by the first
    made = level_parts.apply(conn, level_parts.plan(conn, s4, [
        {"anilist_id": 146984, "mal_id": 51535, "count": 1, "start_abs": 95, "total": 1},
        {"anilist_id": 162314, "mal_id": None, "count": 1, "start_abs": 96, "total": 1}]))
    for n, part in enumerate(made, 1):
        conn.execute("UPDATE season SET manual_override = 1, label = ? WHERE id = ?",
                     (f"The Final Chapters: Special {n}", part))


def complete(conn, show_id, part, keep_open=None):
    """Through the status rules, dated on the last watch, pushed like a click on the page."""
    before = conn.execute("SELECT COUNT(*) FROM watch_event").fetchone()[0]
    at = last_watch(conn, part)
    conn.execute("UPDATE season SET completed_at = NULL, list_sync = 1 WHERE id = ?", (part,))
    fx = status_rules.set_level_status(conn, part, "completed", BY)
    need(not fx.watched and conn.execute("SELECT COUNT(*) FROM watch_event").fetchone()[0] ==
         before, "a watch would be invented")
    if keep_open:  # its season has an episode still to come (Chitose S1E25, 12-29; R2.7)
        need(conn.execute("SELECT COUNT(*) FROM episode WHERE show_id = ? AND season = 1 AND"
                          " state != 'watched'", (show_id,)).fetchone()[0] == 1, "Chitose E25")
        season_status_log.set_status(conn, keep_open, "watching", BY)
        status_rules.recompute_show(conn, show_id, BY)
        fx.seasons = [c for c in fx.seasons if c[0] != keep_open]
        fx.show = None
    print("  ", show_id, part, "completed", at, "| seasons", fx.seasons, "| show", fx.show)
    if APPLY:
        conn.commit()
        resolvers._apply_status_effects(conn, show_id, fx, at=at)
        conn.commit()


def report(conn, label):
    print("--", label)
    for s in (APOTH, MUSHOKU, CHITOSE, AOT):
        print(s, conn.execute("SELECT status FROM show WHERE id = ?", (s,)).fetchone()[0])
        for z in conn.execute(
                "SELECT * FROM season WHERE show_id = ? AND season_number >= 1 AND kind IN"
                " ('part', 'tvdb_season') AND (season_number > 2 OR show_id = ?)"
                " ORDER BY season_number, kind DESC, part_number", (s, CHITOSE)):
            print("  ", z["id"], z["kind"], z["season_number"], z["part_number"], z["status"],
                  z["anilist_id"], z["mal_id"], "sync", z["list_sync"], z["abs_start"],
                  z["abs_end"], z["completed_at"])
    for e in conn.execute("SELECT season, episode, air_date_utc, air_date_source FROM episode WHERE"
                          " show_id = ? AND absolute_number BETWEEN 60 AND 73 ORDER BY"
                          " absolute_number", (APOTH,)):
        print("  ", tuple(e))
    print("watch events", conn.execute("SELECT COUNT(*) FROM watch_event").fetchone()[0])


def main():
    config.set_current(config.load_config())
    conn = db.connect(DB)
    conn.execute("PRAGMA busy_timeout = 60000")
    print("APPLY" if APPLY else "DRY RUN", "on", DB)
    report(conn, "before")
    apothecary(conn)
    part1 = mushoku(conn)
    titan(conn)
    recut(conn, "z-kfeb91", 49, 60)
    recut(conn, "z-mmpn0j", 14, 24)
    if APPLY:
        conn.commit()
    complete(conn, APOTH, "z-kfeb91")
    complete(conn, MUSHOKU, part1)
    complete(conn, CHITOSE, "z-mmpn0j", keep_open="z-nd86sf")
    report(conn, "after" if APPLY else "after (not saved)")
    if APPLY:
        print("foreign keys:", [tuple(r) for r in conn.execute("PRAGMA foreign_key_check")])
        for r in conn.execute("SELECT service, external_id, status, progress FROM list_baseline"
                              " WHERE external_id IN (195516, 61987, 178789, 59193, 198727, 62484)"
                              " ORDER BY 2"):
            print("list", tuple(r))
        print("open reviews", conn.execute("SELECT COUNT(*) FROM pending_review WHERE resolved_at"
                                           " IS NULL").fetchone()[0])
    else:
        conn.rollback()


main()
