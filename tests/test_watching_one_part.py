"""R2.18, 2026-12-30: watching set on a season in parts goes to one part."""

import pytest
from test_status_rules import (  # noqa: F401
    _season,
    _show,
    _status,
    conn,
)

from lcars import status_rules


@pytest.mark.parametrize("season, before, after", [
    ("planned", ["planned", "planned", "planned"], ["watching", "planned", "planned"]),
    ("watching", ["completed", "planned", "planned"], ["completed", "watching", "planned"]),
    ("planned", ["planned", "watching", "planned"], ["planned", "watching", "planned"]),
    ("planned", ["skipped", "planned", "planned"], ["skipped", "watching", "planned"]),
    ("dropped", ["completed", "dropped", "dropped"], ["completed", "watching", "planned"]),
    ("skipped", ["skipped", "skipped", "skipped"], ["watching", "planned", "planned"]),
])
def test_watching_set_on_a_season_goes_to_one_part(conn, season, before, after):  # noqa: F811
    _season(conn, "z-s10000", 1, season)
    for n, st in enumerate(before, 1):
        _season(conn, f"z-p{n}0000", 1, st, kind="part", parent="z-s10000", part=n)
    status_rules.set_level_status(conn, "z-s10000", "watching", "web")
    assert [_status(conn, f"z-p{n}0000") for n in (1, 2, 3)] == after
    assert (_status(conn, "z-s10000"), _show(conn)) == ("watching", "watching")
