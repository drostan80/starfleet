"""How far the badges and places fills are, airing shows apart. Reads only.

    ssh tiny@192.168.1.77 'docker exec -i lcars python -' < scripts/backfill_progress.py
"""

import sqlite3

from lcars import config, util
from lcars import content_badges as cb

config.set_current(config.load_config())
c = sqlite3.connect("file:/db/lcars.db?mode=ro", uri=True, timeout=20)
c.row_factory = sqlite3.Row
airing = {r[0] for r in c.execute(
    "SELECT DISTINCT s.id FROM show s JOIN episode e ON e.show_id = s.id WHERE s.tracked = 1"
    " AND s.status IN ('watching', 'planned') AND e.season > 0 AND e.air_date_utc BETWEEN ? AND ?",
    (util.utc_iso_offset(-14), util.utc_iso_offset(14)))}
status = dict(c.execute("SELECT id, status FROM show").fetchall())
done: dict = {}
for r in c.execute("SELECT show_id, entry, source FROM content_badge_check"):
    done.setdefault(r["source"], set()).add((r["show_id"], r["entry"]))


def line(name, wanted, have):
    groups = {"airing": [], "to watch": [], "the rest": []}
    for x in set(wanted):
        groups["airing" if x[0] in airing else "to watch" if status[x[0]] in (
            "watching", "planned") else "the rest"].append(x)
    print(f"{name:18}", *(f"{k} {sum(x in have for x in g)}/{len(g)}"
                          for k, g in groups.items() if g), sep=" | ")


entries = cb._entries(c)
TITLES = getattr(cb, "_TITLES", None) or cb._TV  # v0.4.78 and before: films and TV only
for source, column in (("anilist", "anilist_id"), ("mal", "mal_id")):
    line(f"badges {source}", [(r["show_id"], r[column]) for r in entries if r[column]],
         done.get(source, set()))
line("badges ddd", [(r["id"], 0) for r in c.execute(
    TITLES + " AND s.status IN ('watching', 'planned')") if r["imdb"] or r["tmdb"]],
    done.get("ddd", set()))
line("badges tmdb films", [(r[0], 0) for r in c.execute(
    "SELECT s.id FROM show s JOIN show_external_id x ON x.show_id = s.id AND x.service = 'tmdb'"
    " WHERE s.tracked = 1 AND s.media_shape = 'movie' AND s.status <> 'skipped'")],
    done.get("tmdb", set()))
print("last asked", dict(c.execute(
    "SELECT source, MAX(checked_at) FROM content_badge_check GROUP BY 1").fetchall()))
if c.execute("SELECT 1 FROM sqlite_master WHERE name = 'place_check'").fetchone():
    from lcars import places

    have = {(r[0], r[1]) for r in c.execute(
        "SELECT show_id, entry FROM place_check WHERE source = 'anitabi'")}
    line("places anitabi", have | {d[:2] for d in places._anime_due(c)}, have)
    print("places", [tuple(r) for r in c.execute(
        "SELECT source, COUNT(*), COUNT(DISTINCT show_id) FROM place GROUP BY 1")], "last asked",
        c.execute("SELECT MAX(checked_at) FROM place_check").fetchone()[0])
