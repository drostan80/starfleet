#!/usr/bin/env python3
"""Follow-up to part_fixes_20261223.py: the film's corrected date (11 Dec) sorts it before
S3E12, so the next numbering gave the film abs 60 and E12 abs 61, and part 1 (49-60) held the film
instead of E12: AniList went to 11/12. Part 1 -> its twelve episodes, 49-59 and 61; 12/12 pushed.

    docker exec -i lcars python - [--apply] < apothecary_part1_20261223.py
"""

import os
import sys

from lcars import config, db, list_sync, numbering, rebuild, util

APPLY = "--apply" in sys.argv
PART = "z-kfeb91"

config.set_current(config.load_config())
conn = db.connect(os.environ.get("LCARS_FIX_DB", "/db/lcars.db"))
conn.execute("PRAGMA busy_timeout = 60000")
show = conn.execute("SELECT show_id FROM season WHERE id = ?", (PART,)).fetchone()[0]
eps = conn.execute(
    "SELECT absolute_number, state FROM episode WHERE show_id = ? AND season = 3"
    " AND episode BETWEEN 1 AND 12 ORDER BY episode", (show,)).fetchall()
nums = [e[0] for e in eps]
if nums != [*range(49, 60), 61] or any(e[1] != "watched" for e in eps):
    raise SystemExit(f"REFUSED, changed since the look: {nums}")
every = sorted(r[0] for r in conn.execute(
    "SELECT absolute_number FROM episode WHERE show_id = ? AND absolute_number IS NOT NULL",
    (show,)))
numbering._write_spans(conn, PART, rebuild._runs(nums, every), util.now_utc_iso())
season = conn.execute("SELECT * FROM season WHERE id = ?", (PART,)).fetchone()
count = list_sync.level_progress(conn, season)
print("APPLY" if APPLY else "DRY RUN", "part 1 progress", count, "status", season["status"])
if count != 12:
    raise SystemExit("REFUSED: not 12")
if APPLY:
    conn.commit()
    list_sync.push(conn, PART, status=False)
    conn.commit()
    for r in conn.execute("SELECT service, status, progress FROM list_baseline"
                          " WHERE external_id IN (195516, 61987)"):
        print(tuple(r))
else:
    conn.rollback()
