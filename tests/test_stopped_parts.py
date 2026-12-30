"""A season in parts stays stopped (Bungo Stray Dogs, 2026-12-28)."""

import pytest
from test_status_rules import (  # noqa: F401
    _eps,
    _season,
    _show,
    _span,
    _status,
    _watch,
    conn,
)

from lcars import status_rules


def _split(conn, n, status, parts):  # noqa: F811
    _season(conn, f"z-s{n}0000", n, status)
    for i, st in enumerate(parts, 1):
        _season(conn, f"z-q{n}{i}000", n, st, kind="part", parent=f"z-s{n}0000", part=i)


@pytest.mark.parametrize("pick", ["skipped", "dropped"])
def test_a_later_season_in_parts_stays_skipped(conn, pick):  # noqa: F811
    """Bungo Stray Dogs, 2026-12-28: skipped twice, planned again in the same second."""
    _season(conn, "z-s10000", 1, "completed")
    _split(conn, 2, "planned", ["planned", "planned"])
    fx = status_rules.set_show_status(conn, "s-stat01", pick, "web", confirmed=True)
    assert [_status(conn, z) for z in ("z-s20000", "z-q21000", "z-q22000")] == ["skipped"] * 3
    assert _show(conn) == "dropped"
    assert "planned" not in [new for _, _, new in fx.seasons]
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert _status(conn, "z-s20000") == "skipped"


def test_a_later_season_in_parts_is_skipped_with_the_one_you_drop(conn):  # noqa: F811
    _season(conn, "z-s10000", 1, "watching")
    _split(conn, 2, "planned", ["planned", "planned"])
    status_rules.set_level_status(conn, "z-s10000", "dropped", "web")
    assert [_status(conn, z) for z in ("z-s20000", "z-q21000")] == ["skipped", "skipped"]


def test_watching_an_episode_of_a_skipped_season_in_parts_follows_that_part(conn):  # noqa: F811
    _split(conn, 1, "skipped", ["skipped", "skipped"])
    _eps(conn, 1, 4, start_abs=1)
    for z, a, b in (("z-s10000", 1, 4), ("z-q11000", 1, 2), ("z-q12000", 3, 4)):
        _span(conn, z, a, b)
    _watch(conn, 1, 1)
    status_rules.watched_in_skipped_season(conn, "s-stat01", 1, "web")
    status_rules.after_episodes_changed(conn, "s-stat01")
    assert [_status(conn, z) for z in ("z-s10000", "z-q11000", "z-q12000")] == [
        "watching", "watching", "skipped"]
