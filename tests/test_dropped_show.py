"""R2.13d, 2026-12-30: nothing of a dropped or skipped show stays open."""

import pytest
from test_status_rules import (  # noqa: F401
    _all,
    _four,
    _season,
    _show,
    _status,
    conn,
)

from lcars import status_rules


@pytest.mark.parametrize("pick, before, after, show", [
    ("dropped", ["planned", "planned"], ["skipped", "dropped"], "dropped"),
    ("skipped", ["planned", "planned"], ["skipped", "skipped"], "skipped"),
    ("dropped", ["planned", "dropped"], ["skipped", "dropped"], "dropped"),
    ("skipped", ["planned", "dropped"], ["skipped", "dropped"], "dropped"),
    ("dropped", ["planned", "watching", "planned"], ["skipped", "dropped", "skipped"], "dropped"),
    ("dropped", ["completed", "planned", "completed", "planned"],
     ["completed", "skipped", "completed", "skipped"], "dropped"),
    ("dropped", ["paused", "completed"], ["paused", "completed"], "dropped"),
    ("dropped", ["watching", "watching"], ["dropped", "dropped"], "dropped"),
    ("paused", ["planned", "watching"], ["planned", "paused"], "paused"),  # not a stop for good
])
def test_nothing_of_a_dropped_show_stays_planned(conn, pick, before, after, show):  # noqa: F811
    _four(conn, *before)
    conn.execute("UPDATE season SET episode_total = 9")
    status_rules.set_show_status(conn, "s-stat01", pick, "web", confirmed=True)
    assert (_all(conn), _show(conn)) == (after, show)


def test_a_special_partly_seen_is_dropped_with_its_show(conn):  # noqa: F811
    """Attack on Titan and Durarara!!, 2026-12-30."""
    _season(conn, "z-s10000", 1, "completed")
    _season(conn, "z-m10000", None, "watching", kind="special")
    _season(conn, "z-m20000", None, "watching", kind="special", part=2, manual=1)  # yours
    status_rules.set_show_status(conn, "s-stat01", "dropped", "web", confirmed=True)
    assert [_status(conn, z) for z in ("z-m10000", "z-m20000")] == ["dropped", "watching"]
