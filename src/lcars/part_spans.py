"""Part spans stay right as episodes arrive (R1.10, R1.11, R1.12).

A TVDB season split into parts (AniList/MAL cours) keeps its episodes on the parent; each part
is only a span of absolute numbers. Spans were written when a part was made (and by the
rebuild), so a part made without one, or an airing last cour whose episodes arrived later, kept
a wrong span: the entry then counted too few episodes, and the watches (which sit in the
parent, with no list id) never reached the lists (Romeria Senki: parts without spans;
Chitose Is in the Ramune Bottle: cour 2 stuck at abs 14–15 while its season grew to 25).

`repair_all` runs in the nightly pass after the numbering and the level reconcile:

- a part with no span takes the next `episode_total` (its AniList count) uncovered episodes
  after the part before it;
- the last part, whose span stops short of its AniList count, is extended over the uncovered
  episodes that follow it, up to its count;
- nothing is derived without that count; a part placed by hand (`manual_override`) is never
  moved; a season that holds a list entry itself is left alone (R1.22). What is left is for
  `rulecheck` R1.11c to show.

Episodes no part can take stay unplaced and are reported, never guessed.
"""

import logging
import sqlite3

from lcars import util

log = logging.getLogger(__name__)


def _runs(nums: list, every: list) -> list[tuple]:
    from lcars.rebuild import _runs as runs

    return runs(nums, every)


def _held(spans, eps) -> list:
    return [n for n in eps if any(a <= n <= b for a, b in spans)]


def plan_parent(conn: sqlite3.Connection, parent) -> dict[str, list[tuple]]:
    """{part id -> new spans} for the parts of one TVDB season that need them."""
    eps = [r[0] for r in conn.execute(
        "SELECT absolute_number FROM episode WHERE show_id = ? AND season = ?"
        " AND kind = 'regular' AND absolute_number IS NOT NULL ORDER BY absolute_number",
        (parent["show_id"], parent["season_number"]))]
    if not eps or parent["anilist_id"] is not None or parent["mal_id"] is not None:
        return {}  # a season holding its own list entry has parts that are not its cours (R1.22)
    every = sorted(r[0] for r in conn.execute(
        "SELECT absolute_number FROM episode WHERE show_id = ? AND absolute_number IS NOT NULL",
        (parent["show_id"],)))
    parts = conn.execute(
        "SELECT * FROM season WHERE parent_id = ? AND kind = 'part'", (parent["id"],)).fetchall()
    spans = {p["id"]: [tuple(r) for r in conn.execute(
        "SELECT abs_from, abs_to FROM season_span WHERE season_id = ? ORDER BY abs_from",
        (p["id"],))] for p in parts}
    # part numbers follow the order of the spans (R1.10b)
    parts = sorted(parts, key=lambda p: p["part_number"])
    new: dict[str, list[tuple]] = {}
    mine: dict[str, list] = {p["id"]: _held(spans[p["id"]], eps) for p in parts}

    def covered() -> set:
        return {n for held in mine.values() for n in held}

    for i, part in enumerate(parts):
        total = part["episode_total"]
        if part["manual_override"] or not total:
            continue  # by hand, or no AniList count to divide by: never guessed
        held = mine[part["id"]]
        if not held:
            # the next uncovered episodes after the part before it, as many as its entry has
            before = parts[i - 1] if i else None
            floor = max(mine[before["id"]], default=None) if before else None
            take = [n for n in eps if n not in covered() and (floor is None or n > floor)]
            take = take[:total]
        elif i == len(parts) - 1 and len(held) < total:
            # the last cour grew since its span was written: on to its count
            more = [n for n in eps if n not in covered() and n > held[-1]]
            take = held + more[:total - len(held)]
        else:
            continue
        if not take or take == held:
            continue
        mine[part["id"]] = take
        new[part["id"]] = _runs(take, every)
    return new


def repair_all(conn: sqlite3.Connection) -> dict:
    """The nightly pass. The caller commits. Returns {'parts': n, 'shows': [ids that changed]}."""
    now = util.now_utc_iso()
    out: dict = {"parts": 0, "shows": []}
    for parent in conn.execute(
            "SELECT DISTINCT p.* FROM season p JOIN season c ON c.parent_id = p.id"
            " AND c.kind = 'part' JOIN show sh ON sh.id = p.show_id AND sh.tracked = 1"
            " WHERE p.kind = 'tvdb_season' AND p.season_number > 0").fetchall():
        try:
            plan = plan_parent(conn, parent)
        except Exception:
            log.exception("part spans: planning show=%s S%s failed", parent["show_id"],
                          parent["season_number"])
            continue
        for part_id, spans in plan.items():
            conn.execute("DELETE FROM season_span WHERE season_id = ?", (part_id,))
            conn.executemany(
                "INSERT INTO season_span (season_id, abs_from, abs_to) VALUES (?, ?, ?)",
                [(part_id, a, b) for a, b in spans])
            conn.execute(
                "UPDATE season SET abs_start = ?, abs_end = ?, updated_at = ? WHERE id = ?",
                (min(a for a, _ in spans), max(b for _, b in spans), now, part_id))
            out["parts"] += 1
            log.info("part spans: %s S%s part %s -> %s", parent["show_id"],
                     parent["season_number"], part_id, spans)
        if plan and parent["show_id"] not in out["shows"]:
            out["shows"].append(parent["show_id"])
    return out
