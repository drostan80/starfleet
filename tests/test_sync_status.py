"""sync_status: what each service holds next to LCARS, and the Update button."""

import asyncio

import pytest
from test_list_queue import NOW, conn, lists  # noqa: F401  (fixtures)

from lcars import (
    anilist_client,
    config,
    external_writes,
    list_baseline,
    list_queue,
    mal_client,
    reviews,
    server,
    sonarr_client,
    sonarr_sync,
    sync_status,
)


@pytest.fixture(autouse=True)
def nothing_read():
    sync_status._read.clear()
    sync_status._sonarr.clear()
    yield
    sync_status._read.clear()
    sync_status._sonarr.clear()


@pytest.fixture
def held(monkeypatch):
    """What the two lists hold: {id: (status, progress, total, updated_at)}."""
    class Held:
        anilist = {11: ("CURRENT", 2, 3, "2026-02-01T00:00:00Z")}
        mal = {22: ("watching", 2, 3, "2026-02-01T00:00:00Z")}
        fail = None
        calls = 0

    box = Held()

    def anilist(token):
        box.calls += 1
        if box.fail:
            raise box.fail
        return [{"anilist_id": i, "status": s, "progress": p, "episodes": t, "updated_at": u}
                for i, (s, p, t, u) in box.anilist.items()]

    monkeypatch.setattr(anilist_client, "fetch_my_anime_list", anilist)
    monkeypatch.setattr(mal_client, "fetch_my_list", lambda token: [
        {"mal_id": i, "status": s, "num_watched_episodes": p, "episodes": t, "updated_at": u}
        for i, (s, p, t, u) in box.mal.items()])
    return box


def _watch(c, *episodes):
    for e in episodes:
        c.execute("UPDATE episode SET state = 'watched' WHERE id = ?", (f"e-queue{e}",))
    c.commit()


def _rows(c, refresh=False):
    return {r["service"]: r for r in asyncio.run(sync_status.for_show(c, "s-queue1", refresh))}


def _update(c, service="anilist"):
    async def go():
        async with list_queue.running(c):
            return await sync_status.update_list(c, "z-queue1", service, "holodeck")
    return asyncio.run(go())


def test_it_says_what_each_list_holds_and_leaves_the_baseline_alone(conn, held):  # noqa: F811
    _watch(conn, 1, 2)
    for service, ext in (("anilist", 11), ("mal", 22)):
        list_baseline.record(conn, service, ext, status="watching", progress=1)
    held.mal[22] = ("on_hold", 1, 3, NOW)
    before = [tuple(r) for r in conn.execute("SELECT * FROM list_baseline")]
    rows = _rows(conn, refresh=True)
    a, m = rows["anilist"], rows["mal"]
    assert (a["state"], a["here"], a["there"]) == (
        "same", "Watching · 2 watched", "Watching · 2 of 3")
    assert (m["state"], m["there"], m["can_update"]) == ("different", "Paused · 1 of 3", True)
    assert a["live"] and a["url"] == "https://anilist.co/anime/11"
    # an edit found on a list is not what both agreed on (R4.10)
    assert [tuple(r) for r in conn.execute("SELECT * FROM list_baseline")] == before


def test_the_last_reading_is_used_again_and_a_failure_keeps_it(conn, held):  # noqa: F811
    _rows(conn)
    _rows(conn)
    assert held.calls == 1
    held.fail = anilist_client.AniListError("Could not connect to AniList")
    row = _rows(conn, refresh=True)["anilist"]
    assert row["there"] == "Watching · 2 of 3" and "Could not connect" in row["note"]


def test_a_finished_entry_is_never_taken_back(conn, held):  # noqa: F811
    _watch(conn, 1)
    conn.execute("UPDATE season SET status = 'completed'")
    held.anilist[11] = ("COMPLETED", 3, 3, NOW)
    assert _rows(conn)["anilist"]["state"] == "same"  # LCARS never had those old watches
    conn.execute("UPDATE season SET status = 'dropped'")
    held.anilist[11] = ("DROPPED", 3, 3, NOW)
    row = _rows(conn, refresh=True)["anilist"]
    assert row["state"] == "different" and "back from 3 to 1" in row["warning"]


def test_more_episodes_here_than_the_entry_has_is_no_difference(conn, held):  # noqa: F811
    _watch(conn, 1, 2, 3)
    held.anilist[11] = ("CURRENT", 2, 2, NOW)
    assert _rows(conn)["anilist"]["state"] == "same"


def test_a_level_without_episodes_compares_its_status_only(conn, held, lists):  # noqa: F811
    conn.execute("DELETE FROM episode")
    held.anilist[11] = ("PLANNING", 1, 1, NOW)
    row = _rows(conn)["anilist"]
    assert (row["state"], row["here"], row["warning"]) == ("different", "Watching", None)
    assert _update(conn)["ok"]
    assert lists.sent == [("anilist", 11, {"status": "CURRENT"})]  # never "0 episodes"


def test_an_entry_over_several_seasons_never_writes_its_status(conn, held, lists):  # noqa: F811
    conn.execute(
        "INSERT INTO season (id, show_id, season_number, source, status, anilist_id, created_at,"
        " updated_at) VALUES ('z-queue2', 's-queue1', 2, 'manual', 'planned', 11, ?, ?)",
        (NOW, NOW))
    _watch(conn, 1, 2, 3)
    row = _rows(conn)["anilist"]
    assert row["season_id"] == "z-queue2" and row["level"] == "Seasons 1–2, one entry"
    assert row["state"] == "different"  # the count, 3 against 2

    async def go():
        async with list_queue.running(conn):
            return await sync_status.update_list(conn, "z-queue2", "anilist", "holodeck")
    assert asyncio.run(go())["ok"]
    assert lists.sent == [("anilist", 11, {"progress": 3})]


def test_a_skipped_season_is_not_mirrored(conn, held, lists):  # noqa: F811
    conn.execute("UPDATE season SET status = 'skipped'")
    conn.commit()
    row = _rows(conn)["anilist"]
    assert (row["state"], row["can_update"]) == ("off", False) and "Skipped" in row["note"]
    with pytest.raises(sync_status.SyncError, match="Skipped"):
        _update(conn)
    assert lists.sent == []


def test_update_sends_and_says_what_came_of_it(conn, held, lists):  # noqa: F811
    _watch(conn, 1, 2, 3)
    assert _rows(conn)["anilist"]["state"] == "different"
    done = _update(conn)
    assert done == {"ok": True, "message": "AniList is up to date."}
    assert lists.sent == [("anilist", 11, {"status": "CURRENT", "progress": 3})]
    assert _rows(conn)["anilist"]["state"] == "same"  # the answer is newer than the reading


def test_update_with_the_list_away_says_so_and_keeps_it(conn, held, lists):  # noqa: F811
    _watch(conn, 1, 2, 3)
    _rows(conn)
    lists.fail = anilist_client.AniListError("Could not connect to AniList")
    done = _update(conn)
    assert not done["ok"] and "tried again by itself" in done["message"]
    row = _rows(conn)["anilist"]
    assert row["state"] == "waiting" and row["can_update"] and "Could not connect" in row["note"]
    lists.fail = None
    assert _update(conn)["ok"]  # does not wait for the next try
    assert conn.execute("SELECT COUNT(*) FROM list_queue").fetchone()[0] == 0


def test_a_refusal_is_told(conn, held, lists):  # noqa: F811
    _watch(conn, 1, 2, 3)
    _rows(conn)
    lists.fail = anilist_client.AniListError("AniList GraphQL error: validation")
    done = _update(conn)
    assert not done["ok"] and "refused it" in done["message"] and "validation" in done["message"]


def test_captured_writes_are_not_called_sent(conn, held, lists, monkeypatch):  # noqa: F811
    _watch(conn, 1, 2, 3)
    _rows(conn)
    monkeypatch.setattr(external_writes, "capturing", lambda: True)
    assert "nothing was sent" in _update(conn)["message"]
    config.set_current(config.Config())  # the test server has no tokens at all
    assert "nothing was sent" in _update(conn)["message"]


def test_an_entry_taken_off_the_list_asks_and_closes_its_review(conn, held, lists):  # noqa: F811
    list_baseline.record(conn, "anilist", 11, status="watching", progress=0)
    held.anilist.clear()
    reviews.open_review(conn, "season", "z-queue1", "list_entry_removed", "anilist_reconcile",
                        "gone", ["re_add", "stop_mirroring"],
                        {"season_id": "z-queue1", "service": "anilist"}, show_id="s-queue1")
    conn.commit()
    row = _rows(conn, refresh=True)["anilist"]
    assert row["state"] == "missing" and "adds it again" in row["warning"]
    assert _update(conn)["ok"] and lists.sent[0][2]["status"] == "CURRENT"
    assert conn.execute("SELECT COUNT(*) FROM pending_review WHERE resolved_at IS NULL"
                        ).fetchone()[0] == 0


def test_an_edit_on_the_list_is_told_before_it_is_overwritten(conn, held):  # noqa: F811
    list_baseline.record(conn, "anilist", 11, status="watching", progress=0,
                         remote_updated_at="2026-01-05T00:00:00Z")
    row = _rows(conn, refresh=True)["anilist"]
    assert row["state"] == "different" and "that change is lost" in row["warning"]


def test_the_page_over_graphql(conn, held):  # noqa: F811
    from ariadne import graphql

    _watch(conn, 1, 2)
    held.mal[22] = ("completed", 2, 3, NOW)
    sync_status.note_run(conn, "anilist", True)
    sync_status.note_run(conn, "anilist", False, "HTTP 500")
    conn.commit()
    schema = server.build_schema()
    ok, out = asyncio.run(graphql(schema, {"query": """{ syncOverview(refresh: true) {
        services { service connected ok ranAt lastOkAt detail waiting different }
        rows { key service level here there state canUpdate } } }"""},
        context_value={"client": "holodeck"}))
    assert ok and "errors" not in out, out
    page = out["data"]["syncOverview"]
    assert [r["key"] for r in page["rows"]] == ["mal:z-queue1"]
    s = {x["service"]: x for x in page["services"]}
    assert (s["anilist"]["ok"], s["anilist"]["detail"]) == (False, "HTTP 500")
    assert s["anilist"]["lastOkAt"] and s["mal"]["different"] == 1
    assert not s["sonarr"]["connected"]


# ── Sonarr ───────────────────────────────────────────────────────────────


class FakeSonarr:
    series = None
    eps: list = []
    calls: list = []

    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def series_by_tvdb_id(self, tvdb): return self.series
    def episodes(self, series_id): return self.eps

    def update_series(self, s):
        self.calls.append(("series", {x["seasonNumber"]: x["monitored"] for x in s["seasons"]}))

    def monitor_episodes(self, ids, on):
        self.calls.append((on, ids))


@pytest.fixture
def sonarr(monkeypatch):
    past, coming = "2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"

    def ep(i, season, at, monitored, file=False):
        return {"id": i, "seasonNumber": season, "airDateUtc": at, "monitored": monitored,
                "hasFile": file}

    FakeSonarr.calls = []
    FakeSonarr.series = {"id": 1, "titleSlug": "q", "monitored": True, "seasons": [
        {"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": False},
        {"seasonNumber": 3, "monitored": True}]}
    FakeSonarr.eps = [ep(1, 1, past, True), ep(2, 1, coming, True),
                      ep(3, 2, past, False), ep(4, 2, past, True), ep(5, 2, coming, False),
                      ep(6, 3, coming, True)]
    monkeypatch.setattr(sonarr_client, "SonarrClient", FakeSonarr)
    return FakeSonarr


CFG = config.Config(sonarr_url="http://sonarr", sonarr_api_key="k")


def test_sonarr_only_the_seasons_out_of_step_are_set(sonarr):
    # S1 dropped but fetched, S2 followed but off, S3 as it should be
    assert sonarr_sync.resync(CFG, 7, {1: False, 2: True, 3: True}) == [1, 2]
    assert sonarr.calls == [("series", {1: False, 2: True, 3: True}),
                            (True, [4, 5]),        # 4 was asked for by hand (R2.12a): it stays
                            (False, [1, 2, 3])]    # 3 aired, never asked for (R2.12)


def test_sonarr_in_step_or_completed_is_left_alone(sonarr):
    assert sonarr_sync.resync(CFG, 7, {1: True, 3: True}) == [] and sonarr.calls == []


def test_sonarr_on_the_show_page(conn, sonarr):  # noqa: F811
    config.set_current(CFG)
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url,"
                 " created_at) VALUES ('s-queue1', 'tvdb', '7', '', ?)", (NOW,))
    conn.execute("UPDATE season SET status = 'dropped'")
    conn.commit()
    row = _rows(conn)["sonarr"]
    assert row["there"] == "2 episodes · 0 on the server · 1 of 1 coming monitored"
    assert row["state"] == "different" and row["can_update"]
    assert "counts differ" in row["note"] and row["url"] == "http://sonarr/series/q"
    done = asyncio.run(sync_status.update_sonarr(conn, "s-queue1"))
    assert done == {"ok": True, "message": "Sonarr's monitoring is set for season 1."}


def test_a_count_never_exceeds_its_total():
    assert sync_status._says("completed", 70, 2) == "Completed · 2 of 2"
    assert sync_status._says("watching", 3, None) == "Watching · 3 watched"


# ── the other way: Starfleet follows a list ──────────────────────────────


def _follow(c, season="z-queue1", service="anilist", confirmed=True):
    async def go():
        async with list_queue.running(c):
            return await sync_status.follow_list(c, season, service, "holodeck", confirmed)
    return asyncio.run(go())


def _state(c):
    return ([r[0] for r in c.execute("SELECT state FROM episode ORDER BY absolute_number")],
            [r[0] for r in c.execute("SELECT status FROM season ORDER BY season_number")])


def test_following_a_list_asks_first_and_changes_nothing(conn, held, lists):  # noqa: F811
    held.anilist[11] = ("PAUSED", 2, 3, "2026-02-01T00:00:00Z")
    assert _rows(conn)["anilist"]["can_follow"]
    before = list(conn.iterdump())
    r = _follow(conn, confirmed=False)
    assert not r["ok"] and not r["danger"]
    assert r["question"].split("\n") == [
        "Starfleet has: Watching · 0 of 3", "It becomes: Paused · 2 of 3",
        "2 episodes are marked watched.", "MAL is updated to the same."]
    assert list(conn.iterdump()) == before and lists.sent == []


def test_following_a_list_forward(conn, held, lists):  # noqa: F811
    held.anilist[11] = ("PAUSED", 2, 3, "2026-02-01T00:00:00Z")
    assert "Paused · 2 of 3" in _follow(conn)["message"]
    assert _state(conn) == (["watched", "watched", "unwatched"], ["paused"])
    # seen by then at the latest; not "today"
    assert {tuple(r) for r in conn.execute("SELECT watched_at, platform FROM watch_event")} == {
        ("2026-02-01T00:00:00Z", "anilist_reconcile")}
    assert ("mal", 22) in {(s, i) for s, i, _ in lists.sent}  # the other list follows
    row = _rows(conn)["anilist"]
    assert row["state"] == "same" and not row["can_follow"]
    assert _follow(conn)["message"] == "Starfleet already has what AniList has."


def test_following_a_list_back_is_told_as_a_loss(conn, held, lists):  # noqa: F811
    _watch(conn, 1, 2, 3)
    held.mal[22] = ("watching", 1, 3, NOW)
    r = _follow(conn, service="mal", confirmed=False)
    assert r["danger"] and "2 episodes are marked not watched" in r["question"]
    assert _follow(conn, service="mal")["ok"]
    assert _state(conn)[0] == ["watched", "unwatched", "unwatched"]


def test_what_the_rules_undo_is_not_offered(conn, held):  # noqa: F811
    _watch(conn, 1)
    held.anilist[11] = ("PLANNING", 1, 3, NOW)  # watching here: R2.14 would bring it back
    held.mal[22] = ("completed", 0, 3, NOW)
    conn.execute("UPDATE season SET status = 'completed'")
    held.anilist[11] = ("COMPLETED", 0, 3, NOW)
    assert not _rows(conn, refresh=True)["anilist"]["can_follow"]  # finished on both
    held.anilist[11] = ("PLANNING", 1, 3, NOW)
    conn.execute("UPDATE season SET status = 'watching'")
    conn.commit()
    _rows(conn, refresh=True)
    conn.execute("UPDATE episode SET air_date_utc = '2099-01-01T00:00:00Z' WHERE episode = 3")
    rows = _rows(conn)
    assert rows["anilist"]["state"] == "different" and not rows["anilist"]["can_follow"]
    assert rows["mal"]["can_follow"]  # completed is every episode, whatever its count (R4.8a)
    held.mal[22] = ("watching", 3, 3, NOW)
    _follow(conn, service="mal") if _rows(conn, refresh=True)["mal"]["can_follow"] else None
    assert _state(conn)[0] == ["watched", "watched", "unwatched"]  # not one that has not aired


def test_an_entry_that_goes_on_over_the_next_seasons(conn, held, lists):  # noqa: F811
    conn.execute("UPDATE season SET status = 'dropped', episode_total = 6")
    conn.execute("UPDATE show SET status = 'dropped'")
    _watch(conn, 1, 2, 3)
    for n, eps in ((2, (4, 5)), (3, (6,))):
        conn.execute("INSERT INTO season (id, show_id, season_number, source, status, created_at,"
                     " updated_at) VALUES (?, 's-queue1', ?, 'unmatched', 'skipped', ?, ?)",
                     (f"z-queue{n}", n, NOW, NOW))
        for i, a in enumerate(eps, start=1):
            conn.execute(
                "INSERT INTO episode (id, show_id, season, episode, kind, absolute_number, state,"
                " air_date_utc, created_at, updated_at) VALUES (?, 's-queue1', ?, ?, 'regular', ?,"
                " 'unwatched', '2020-01-01T00:00:00Z', ?, ?)", (f"e-queue{a}", n, i, a, NOW, NOW))
    conn.commit()
    held.anilist[11] = ("DROPPED", 5, 6, NOW)
    held.mal[22] = ("dropped", 5, 6, NOW)
    r = _follow(conn, confirmed=False)
    assert "seasons 2 and 3 are linked to it too, and dropped" in r["question"]
    assert "It becomes: Dropped · 5 of 6" in r["question"]
    assert "2 episodes are marked watched." in r["question"] and "MAL" not in r["question"]
    assert _follow(conn)["ok"]
    assert _state(conn) == (["watched"] * 5 + ["unwatched"], ["dropped"] * 3)
    assert conn.execute("SELECT status FROM show").fetchone()[0] == "dropped"
    rows = _rows(conn)
    assert {r["state"] for r in rows.values()} == {"same"}
    assert rows["anilist"]["level"] == "Seasons 1–3, one entry"
    assert all("status" not in f for _s, _i, f in lists.sent)
    # seasons that do not add up to the entry are not guessed at
    conn.execute("UPDATE season SET anilist_id = NULL, mal_id = NULL WHERE season_number > 1")
    conn.execute("DELETE FROM season_external_id")
    conn.execute("UPDATE season SET episode_total = 7")
    held.anilist[11] = ("DROPPED", 5, 7, NOW)
    assert not _rows(conn, refresh=True)["anilist"]["can_follow"]


def test_a_dropped_show_seen_to_the_end_stays_dropped(conn, held, lists):  # noqa: F811
    conn.execute("UPDATE season SET status = 'dropped', episode_total = 3")
    conn.execute("UPDATE show SET status = 'dropped'")
    conn.commit()
    held.anilist[11] = ("DROPPED", 3, 3, NOW)
    held.mal[22] = ("dropped", 3, 3, NOW)
    assert "the season becomes completed, on AniList too" in _follow(conn, confirmed=False)[
        "question"]
    assert _follow(conn)["ok"]
    assert _state(conn) == (["watched"] * 3, ["completed"])
    assert conn.execute("SELECT status FROM show").fetchone()[0] == "dropped"


@pytest.mark.parametrize("unaired, watched, state", [
    (True, False, "same"), (False, False, "different"), (True, True, "different")])
def test_mal_keeps_an_unaired_show_on_planned(
    conn, held, monkeypatch, unaired, watched, state  # noqa: F811
):
    """Shouzen, dropped before it airs: MAL answers yes and still says plan to watch."""
    conn.execute("UPDATE season SET status = 'dropped' WHERE id = 'z-queue1'")
    if watched:
        _watch(conn, 1)
    conn.commit()
    monkeypatch.setattr(mal_client, "fetch_my_list", lambda token: [
        {"mal_id": 22, "status": "plan_to_watch", "num_watched_episodes": 0, "episodes": None,
         "updated_at": None, "unaired": unaired}])
    row = _rows(conn, refresh=True)["mal"]
    assert row["state"] == state
    assert ("until it airs" in (row["note"] or "")) == (state == "same")
