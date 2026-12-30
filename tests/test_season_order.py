"""The show page's order and open cards (user 2026-12-30): season-order.js, run with node."""

import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parent.parent / "ui" / "src" / "js" / "season-order.js"


def _plan(show, target=None):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    module = "data:text/javascript;base64," + base64.b64encode(UI.read_bytes()).decode()
    src = (f"import {{ planCards }} from {json.dumps(module)};\n"
           f"const p = planCards({json.dumps(show)}, {json.dumps(target)});\n"
           "console.log(JSON.stringify(p.cards.map(c => [c.level.id, c.eps.map(e => e.id), c.open,"
           " c.split ?? null, c.range ?? null])));")
    out = subprocess.run([node, "--input-type=module", "-e", src], check=True, text=True,
                         capture_output=True)
    return json.loads(out.stdout)


def _show(*levels, shape="EPISODIC"):
    """levels: (id, status, {episode absolute: watched}, extra)."""
    eps, out = {}, []
    for lid, status, numbers, extra in levels:
        for a, w in numbers.items():
            eps[a] = {"id": f"e{a}", "episode": int(a), "absoluteNumber": a,
                      "state": "WATCHED" if w else "UNWATCHED"}
        out.append({"id": lid, "status": status, "kind": "tvdb_season", "parentId": None,
                    "episodeIds": [f"e{a}" for a in numbers], **extra})
    return {"mediaShape": shape, "episodes": list(eps.values()), "levels": out}


def _s(n, status, numbers, **extra):
    return (f"S{n}", status, numbers, {"seasonNumber": n, "decimalSeasonNumber": n, **extra})


def _sub(lid, status, numbers, parent, kind="special", **extra):
    return (lid, status, numbers, {"kind": kind, "parentId": parent, **extra})


def _opened(cards):
    return [c[0] for c in cards if c[2]]


def test_old_to_new_with_the_unplaced_last():
    cards = _plan(_show(
        ("?", "PLANNED", {900: 0}, {"kind": "special", "decimalSeasonNumber": None}),
        _s(0, "PLANNED", {0.1: 0}), _s(3, "PLANNED", {5: 0, 6: 0}),
        _s(1, "COMPLETED", {2: 1, 1: 1}),
        ("film", "PLANNED", {2.5: 0}, {"kind": "special", "decimalSeasonNumber": 1.5}),
        _s(2, "WATCHING", {3: 1, 4: 0})))
    assert [c[0] for c in cards] == ["S1", "film", "S2", "S3", "S0", "?"]
    assert cards[0][1] == ["e1", "e2"]
    assert _opened(cards) == ["S2"]


def test_a_film_splits_its_season_and_minis_follow_as_one_block():
    cards = _plan(_show(
        _s(1, "WATCHING", {1: 1, 2: 1, 2.5: 0, 3: 0, 4: 0, 1.1: 0, 2.1: 0}),
        _sub("film", "PLANNED", {2.5: 0}, "S1", label="The Movie"),
        _sub("minis", "SKIPPED", {1.1: 0, 2.1: 0}, "S1", label="Season 1 minis")))
    assert [(c[0], c[1], c[3], c[4]) for c in cards] == [
        ("S1", ["e1", "e2"], 0, "(ep 1–2)"), ("minis", ["e1.1", "e2.1"], None, None),
        ("film", ["e2.5"], None, None), ("S1", ["e3", "e4"], 1, "(ep 3–4)")]
    assert [c[2] for c in cards] == [False, False, False, True]  # the seen half is closed


def test_a_special_filed_under_a_mini_group_is_shown_with_its_season():
    cards = _plan(_show(
        _s(1, "WATCHING", {1: 1, 2: 0}), _s(2, "PLANNED", {3: 0}),
        _sub("minis", "PLANNED", {1.1: 0}, "S1", label="Season 1 minis"),
        _sub("deep", "PLANNED", {1.2: 0}, "minis", label="S00E63 TBA"),
        _sub("listed", "PLANNED", {1.1: 0}, "minis", label="S00E01")))
    assert [c[0] for c in cards] == ["S1", "minis", "deep", "S2"]


def test_parts_a_finished_one_is_closed_and_the_season_card_stays_on_top():
    whole = {1: 1, 2: 1, 3: 1, 4: 0}
    cards = _plan(_show(
        _s(1, "WATCHING", whole),
        _sub("p2", "WATCHING", {3: 1, 4: 0}, "S1", "part", partNumber=2),
        _sub("p1", "COMPLETED", {1: 1, 2: 1}, "S1", "part", partNumber=1)))
    assert [c[0] for c in cards] == ["S1", "p1", "p2"]
    assert _opened(cards) == ["p2"]


@pytest.mark.parametrize("levels, target, opened", [
    ([_s(1, "PLANNED", {1: 0}), _s(2, "PLANNED", {2: 0})], None, ["S1"]),
    ([_s(1, "COMPLETED", {1: 1}), _s(2, "PLANNED", {2: 0}), _s(3, "PLANNED", {3: 0})], None,
     ["S2"]),
    ([_s(1, "SKIPPED", {1: 0}), _s(2, "PLANNED", {2: 0})], None, ["S2"]),
    ([_s(1, "COMPLETED", {1: 1}), _s(2, "COMPLETED", {2: 1})], None, []),
    ([_s(1, "WATCHING", {1: 1, 2: 0}), _s(2, "WATCHING", {3: 0})], None, ["S1"]),
    ([_s(1, "WATCHING", {1: 1, 2: 0}), _s(2, "COMPLETED", {3: 1})], 2, ["S1", "S2"]),
])
def test_which_seasons_start_open(levels, target, opened):
    assert _opened(_plan(_show(*levels), target)) == opened


def test_a_film_is_open_even_when_seen():
    assert _opened(_plan(_show(_s(1, "COMPLETED", {1: 1}), shape="MOVIE"))) == ["S1"]
