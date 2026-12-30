"""R2.13a, 2026-12-30: a pick on the show goes to the season in progress."""

import pytest
from test_status_rules import (  # noqa: F401
    _all,
    _four,
    _show,
    conn,
)

from lcars import status_rules


@pytest.mark.parametrize("pick, before, after, show", [
    ("completed", ["watching", "planned", "planned"], ["completed", "planned", "planned"],
     "planned"),
    ("completed", ["completed", "paused", "skipped"], ["completed", "completed", "skipped"],
     "completed"),
    ("paused", ["watching", "planned", "planned"], ["paused", "skipped", "skipped"], "paused"),
    ("dropped", ["completed", "watching", "planned"], ["completed", "dropped", "skipped"],
     "dropped"),
    # none in progress: the last one, as before
    ("completed", ["planned", "planned"], ["planned", "completed"], "completed"),
    ("paused", ["watching", "completed"], ["watching", "paused"], "paused"),
])
def test_a_pick_on_the_show_goes_to_the_season_in_progress(conn, pick, before, after, show):  # noqa: F811
    _four(conn, *before)
    conn.execute("UPDATE season SET episode_total = 9")  # R2.15 completes none by itself
    status_rules.set_show_status(conn, "s-stat01", pick, "web", confirmed=True)
    assert (_all(conn), _show(conn)) == (after, show)
    later = conn.execute("SELECT COUNT(*) FROM episode WHERE state = 'watched' AND season > ?",
                         (after.index("completed") + 1 if pick == "completed" else 9,)).fetchone()
    assert later[0] == 0 or before == ["completed", "paused", "skipped"]
