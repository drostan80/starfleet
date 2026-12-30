"""The "set manually" schedule window (user 2026-12-29): several dates typed by hand at once, the
way back to automatic, and the sums its window makes (ui/src/js/air-math.js, run with node)."""

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_air_sources import NOW, _episode, _row, _season, _show, conn  # noqa: F401

from lcars import air_sources

UI = Path(__file__).resolve().parent.parent / "ui" / "src" / "js" / "air-math.js"
E1, E2, E3 = "2027-01-09T12:00:00Z", "2027-01-16T12:00:00Z", "2027-01-23T12:00:00Z"


@pytest.fixture
def season(conn):  # noqa: F811
    show = _show(conn)
    z = _season(conn, show)
    eps = [_episode(conn, show, z, n, d, "anilist") for n, d in enumerate((E1, E2, E3), 1)]
    for eid, d in zip(eps, (E1, E2, E3), strict=True):
        air_sources.record_candidate(conn, eid, "anilist", "", d)
    return conn, show, z, eps


def _history(c, eid):
    return [tuple(r) for r in c.execute(
        "SELECT previous_air_date_utc, new_air_date_utc, new_source, changed_by"
        " FROM air_date_change WHERE episode_id = ? ORDER BY rowid", (eid,))]


def test_dates_are_written_as_manual_in_utc_and_logged(season):
    c, _, _, eps = season
    n = air_sources.set_manual_dates(
        c, [(eps[0], "2027-01-02T21:30:00.000+09:00"), (eps[1], "2027-01-09T12:30:00Z")], "web")
    assert n == 2
    assert _row(c, eps[0])["air_date_utc"] == "2027-01-02T12:30:00Z"
    assert _row(c, eps[0])["air_date_source"] == "manual"
    assert _row(c, eps[2])["air_date_source"] == "anilist"
    assert _history(c, eps[0]) == [(E1, "2027-01-02T12:30:00Z", "manual", "web")]
    again = [(eps[0], "2027-01-02T12:30:00Z")]
    assert air_sources.set_manual_dates(c, again, "web") == 0


def test_a_day_only_date_becomes_a_time(season):
    c, _, _, eps = season
    c.execute("UPDATE episode SET air_precision = 'date', air_local_date = '2027-01-09',"
              " air_aired_at = '2027-01-09T15:00:00Z' WHERE id = ?", (eps[0],))
    air_sources.set_manual_dates(c, [(eps[0], E1)], "web")
    row = c.execute("SELECT air_precision, air_local_date, air_aired_at FROM episode"
                    " WHERE id = ?", (eps[0],)).fetchone()
    assert tuple(row) == (None, None, None)


def test_a_bad_list_writes_nothing(season):
    c, _, _, eps = season
    other = _show(c, "s-air002")
    oz = _season(c, other, "z-air002")
    foreign = _episode(c, other, oz, 9, E1, "anilist")
    for bad in ([], [(eps[0], E2), ("e-none00", E2)], [(eps[0], E2), (eps[0], E3)],
                [(eps[0], E2), (foreign, E2)]):
        with pytest.raises(ValueError):
            air_sources.set_manual_dates(c, bad, "web")
    assert _row(c, eps[0])["air_date_utc"] == E1


def test_a_source_does_not_change_it_and_undo_takes_the_newest_automatic_date(season):
    c, show, _, eps = season
    air_sources.set_manual_dates(c, [(eps[0], "2027-01-02T12:30:00Z")], "web")
    event = air_sources.record_candidate(c, eps[0], "anilist", "", "2027-01-10T12:00:00Z")
    air_sources.auto_apply(c, show, [event])
    assert _row(c, eps[0])["air_date_utc"] == "2027-01-02T12:30:00Z"
    assert air_sources.release_manual_dates(c, eps, "web") == {
        "released": 1, "kept": 0, "removed": 0}
    assert _row(c, eps[0])["air_date_utc"] == "2027-01-10T12:00:00Z"
    assert _row(c, eps[0])["air_date_source"] == "anilist"


def test_undo_follows_the_schedule_the_season_was_given(season):
    c, _, z, eps = season
    later = "2027-01-11T14:00:00Z"
    air_sources.record_candidate(c, eps[0], "syoboi", "19", later)
    air_sources.set_choice(c, z, "syoboi", "19")
    air_sources.set_manual_dates(c, [(eps[0], NOW)], "web")
    air_sources.release_manual_dates(c, [eps[0]], "web")
    assert _row(c, eps[0])["air_date_utc"] == later


def test_undo_without_a_source_restores_the_date_before_or_keeps_the_manual_one(season):
    c, show, z, eps = season
    c.execute("DELETE FROM episode_air_candidate")
    air_sources.set_manual_dates(c, [(eps[0], E2)], "web")
    air_sources.set_manual_dates(c, [(eps[0], E3)], "web")  # twice: the automatic one comes back
    new = _episode(c, show, z, 4)
    air_sources.set_manual_dates(c, [(new, E3)], "web")
    stats = air_sources.release_manual_dates(c, [eps[0], new], "web")
    assert stats == {"released": 1, "kept": 1, "removed": 0}
    assert (_row(c, eps[0])["air_date_utc"], _row(c, eps[0])["air_date_source"]) == (E1, "anilist")
    assert (_row(c, new)["air_date_utc"], _row(c, new)["air_date_source"]) == (E3, "manual")


def _js(code, zone):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    # a data: address, as node would read a bare .js file as CommonJS
    module = "data:text/javascript;base64," + base64.b64encode(UI.read_bytes()).decode()
    src = f"import * as m from {json.dumps(module)};\nconst u = Date.parse;\n" \
          "const iso = (p) => [...p].map(([k, v]) => k + ' ' + new Date(v).toISOString());\n" + code
    out = subprocess.run([node, "--input-type=module", "-e", src], check=True, text=True,
                         capture_output=True, env={**os.environ, "TZ": zone})
    return json.loads(out.stdout)


EPS = """const eps = [
  {id:'a',episode:1,ms:u('2027-03-13T12:00Z'),day:null,done:false,seen:false},
  {id:'b',episode:2,ms:u('2027-03-20T12:00Z'),day:null,done:true,seen:true},
  {id:'c',episode:3,ms:u('2027-03-27T12:00Z'),day:null,done:false,seen:false},
  {id:'d',episode:4,ms:null,day:'2027-04-03',done:false,seen:false},
  {id:'e',episode:5,ms:null,day:null,done:false,seen:false}];
"""


def test_a_shift_moves_later_episodes_but_not_aired_or_undated_ones():
    r = _js(EPS + """const to = u('2027-03-06T12:30Z');
      console.log(JSON.stringify([
        iso(m.shiftPlan(eps,'a',to,false)), iso(m.shiftPlan(eps,'a',to,true)),
        m.describeShift(to - eps[0].ms)]))""", "Europe/Paris")
    assert r[0] == ["a 2027-03-06T12:30:00.000Z"]
    assert r[1] == ["a 2027-03-06T12:30:00.000Z", "c 2027-03-20T12:30:00.000Z",
                    "d 2027-03-27T12:30:00.000Z"]  # day only: takes the time typed (13:30 in Paris)
    assert r[2] == "6 days, 23 h 30 min earlier"


def test_a_weekly_season_keeps_the_viewers_time_anime_too():
    # Paris goes to summer time on 2027-03-28; 13:00 there stays 13:00 (user 2026-12-30)
    r = _js(EPS + """console.log(JSON.stringify(
        iso(m.weeklyPlan(eps,'a',u('2027-03-13T12:00Z')))))""", "Europe/Paris")
    assert r == ["a 2027-03-13T12:00:00.000Z", "c 2027-03-27T12:00:00.000Z",
                 "d 2027-04-03T11:00:00.000Z", "e 2027-04-10T11:00:00.000Z"]


def test_an_old_show_gets_a_schedule_from_the_first_episode_not_watched():
    """Escaflowne, aired in 1996, 6 of 26 watched: every Tuesday 12:30 from episode 7."""
    r = _js("""const eps = Array.from({length: 26}, (_, i) => ({id: 'e' + (i + 1), episode: i + 1,
        ms: null, day: m.addDays('1996-04-02', 7 * i), done: true, seen: i < 6}));
      const s = m.fromLocal('2027-01-05', '12:30');
      const p = m.weeklyPlan(eps, 'e7', s), q = m.shiftPlan(eps, 'e7', s, true);
      const at = (x) => [...x].map(([k, v]) => [k, m.toLocal(v).date, m.toLocal(v).time]);
      console.log(JSON.stringify([at(p), at(q)]))""", "Europe/Dublin")
    for plan in r:
        assert [e for e, _, _ in plan] == [f"e{n}" for n in range(7, 27)]
        assert {t for _, _, t in plan} == {"12:30"}
        assert (plan[0][1], plan[1][1], plan[-1][1]) == ("2027-01-05", "2027-01-12", "2027-05-18")


def test_a_shift_keeps_the_viewers_time_over_the_clock_change():
    r = _js("""const e = (id, at) => (
        {id, episode: 1, ms: u(at), day: null, done: false, seen: false});
      const eps = [e('a', '2027-03-16T12:30Z'), e('b', '2027-03-23T12:30Z')];
      console.log(JSON.stringify([iso(m.shiftPlan(eps, 'a', u('2027-03-23T12:30Z'), true)),
        m.toLocal(m.moveLocal(eps[1].ms, 7 * 86400000)).time]))""", "Europe/Dublin")
    assert r == [["a 2027-03-23T12:30:00.000Z", "b 2027-03-30T11:30:00.000Z"], "12:30"]


def test_slips_are_named_and_dates_are_read_in_local_time():
    r = _js(EPS + """const now = u('2027-03-01T00:00Z');
      const p = m.shiftPlan(eps,'c',u('2027-02-20T12:00Z'),false);
      const q = m.shiftPlan(eps,'a',u('2027-03-06T12:30Z'),true);
      console.log(JSON.stringify([m.warnings(eps,p,now), m.warnings(eps,q,now),
        m.fromLocal('2027-01-02','14:30'), m.fromLocal('2027-01-02',''),
        m.nextWeekday('2027-01-02',0), m.weekdayOf('2027-01-02')]))""",
            "Europe/Paris")
    assert r[0] == ["Episode 3 would air before episode 2.",
                    "Episode 3 would count as already aired."]
    assert r[1] == []
    assert r[2:] == [1798896600000, None, "2027-01-03", 6]
