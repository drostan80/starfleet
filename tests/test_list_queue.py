"""Changes sent to AniList and MAL in the background (list_queue.py), and failed changes undone."""

import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest

from lcars import (
    anilist_client,
    config,
    db,
    list_queue,
    list_sync,
    mal_client,
    resolvers,
    search,
    server,
)

NOW = "2026-01-01T00:00:00Z"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    path = tmp_path / "q.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "LCARS_DATABASE_URL": f"sqlite:///{path}"},
        check=True, capture_output=True,
    )
    c = db.connect(path)
    c.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_romaji, primary_title, status,"
        " created_at, updated_at) VALUES ('s-queue1', 'episodic', 'anime', 'Q', 'romaji',"
        " 'watching', ?, ?)", (NOW, NOW))
    c.execute("INSERT INTO season (id, show_id, season_number, source, status, anilist_id, mal_id,"
              " created_at, updated_at)"
              " VALUES ('z-queue1', 's-queue1', 1, 'manual', 'watching', 11, 22, ?, ?)", (NOW, NOW))
    for e in (1, 2, 3):
        c.execute(
            "INSERT INTO episode (id, show_id, season, episode, kind, absolute_number, state,"
            " air_date_utc, created_at, updated_at) VALUES (?, 's-queue1', 1, ?, 'regular', ?,"
            " 'unwatched', '2020-01-01T00:00:00Z', ?, ?)", (f"e-queue{e}", e, e, NOW, NOW))
    c.commit()
    config.set_current(config.Config(anilist_access_token="a", mal_access_token="m"))
    monkeypatch.setattr(list_queue, "SETTLE_SECONDS", 0.02)
    yield c
    config.set_current(config.Config())
    db.close()


@pytest.fixture
def lists(monkeypatch):
    """Both lists: what they were sent, and what they answer (`fail` raises instead)."""
    class Lists:
        sent: list = []
        threads: set = set()
        fail: Exception | None = None
        held: dict = {}

    box = Lists()
    box.sent, box.threads, box.held = [], set(), {}

    def anilist(token, ext, **f):
        box.threads.add(threading.get_ident())
        if box.fail:
            raise box.fail
        box.sent.append(("anilist", ext, f))
        return {"status": f.get("status"), "progress": f.get("progress"), **box.held}

    def mal(token, ext, **f):
        if box.fail:
            raise box.fail
        box.sent.append(("mal", ext, f))
        return {"status": f.get("status"), "num_episodes_watched": f.get("num_watched_episodes")}

    monkeypatch.setattr(anilist_client, "save_media_list_entry", anilist)
    monkeypatch.setattr(mal_client, "update_my_list_status", mal)
    return box


async def _ask(app, query):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as c:
        r = await c.post("/", json={"query": query}, headers={
            "Authorization": "Bearer t", "X-LCARS-Client": "data"})
        return r.json()


def _left(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT service, what, tries FROM list_queue ORDER BY id")]


async def _until(check):
    for _ in range(150):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("never happened")


async def test_a_watch_is_answered_before_the_lists_are_told_then_sent_in_a_thread(conn, lists):
    app = server.build_app("t")
    async with list_queue.running(conn):
        out = await _ask(app, 'mutation { addWatchEvent(showId: "s-queue1", season: 1, episode: 1)'
                              ' { id } }')
        assert "errors" not in out
        assert lists.sent == []  # saved and answered; nothing went out yet
        assert ("anilist", "progress", 0) in _left(conn)
        await _until(lambda: not _left(conn))
    sent = {s: f for s, _, f in lists.sent}
    assert sent["anilist"]["progress"] == 1 and sent["mal"].pop("start_date")
    assert sent["mal"] == {"num_watched_episodes": 1}
    assert threading.get_ident() not in lists.threads
    assert conn.execute("SELECT lcars_progress FROM list_baseline WHERE service = 'anilist'"
                        ).fetchone()[0] == 1


async def test_what_is_sent_is_what_lcars_says_at_that_moment_in_one_call(conn, lists):
    app = server.build_app("t")
    async with list_queue.running(conn):
        for score in (12, 15):
            await _ask(app, f'mutation {{ setSeasonScore(seasonId: "z-queue1", score: {score})'
                            ' { id } }')
        await _ask(app, 'mutation { setSeasonStatus(seasonId: "z-queue1", status: PAUSED)'
                        ' { id } }')
        await _until(lambda: not _left(conn))
    assert lists.sent.count(("anilist", 11, {"status": "PAUSED", "score": 75.0})) == 1
    assert [s for s in lists.sent if s[0] == "anilist"] == [
        ("anilist", 11, {"status": "PAUSED", "score": 75.0})]
    assert ("mal", 22, {"status": "on_hold", "score": 8}) in lists.sent


async def test_an_outage_keeps_the_change_and_says_so(conn, lists):
    app = server.build_app("t")
    lists.fail = anilist_client.AniListError("Could not connect to AniList")
    async with list_queue.running(conn):
        await _ask(app, 'mutation { setSeasonScore(seasonId: "z-queue1", score: 10) { id } }')
        await _until(lambda: all(r[2] for r in _left(conn)))
        out = await _ask(app, "{ listQueue { title services what tries error } }")
        assert out["data"]["listQueue"][0]["title"] == "Q"
        assert set(out["data"]["listQueue"][0]["services"]) == {"anilist", "mal"}
        assert "connect" in out["data"]["listQueue"][0]["error"]
        assert conn.execute("SELECT COUNT(*) FROM pending_review").fetchone()[0] == 0
        lists.fail = None  # back again: the next try goes through
        conn.execute("UPDATE list_queue SET next_try_at = '2020-01-01T00:00:00Z'")
        conn.commit()
        list_queue._wake.set()
        await _until(lambda: not _left(conn))
    assert ("anilist", 11, {"score": 50.0}) in lists.sent


async def test_a_refusal_becomes_a_review_and_does_not_stop_the_others(conn, lists):
    app = server.build_app("t")
    lists.fail = anilist_client.AniListError("Invalid token")
    async with list_queue.running(conn):
        await _ask(app, 'mutation { setSeasonScore(seasonId: "z-queue1", score: 10) { id } }')
        await _until(lambda: not _left(conn))
    assert conn.execute("SELECT field FROM pending_review ORDER BY field").fetchall()[0][0] \
        == "anilist_push"


async def test_a_season_skipped_meanwhile_is_not_sent(conn, lists):
    app = server.build_app("t")
    lists.fail = anilist_client.AniListError("Could not connect to AniList")
    async with list_queue.running(conn):
        await _ask(app, 'mutation { setSeasonScore(seasonId: "z-queue1", score: 10) { id } }')
        await _until(lambda: all(r[2] for r in _left(conn)))
        conn.execute("UPDATE season SET status = 'skipped'")
        conn.execute("UPDATE list_queue SET next_try_at = NULL")
        conn.commit()
        lists.fail = None
        list_queue._wake.set()
        await _until(lambda: not _left(conn))
    assert lists.sent == []


async def test_a_status_the_list_moved_itself_is_put_right(conn, lists):
    app = server.build_app("t")
    lists.held = {"status": "COMPLETED"}  # AniList completes an entry on its last episode
    async with list_queue.running(conn):
        await _ask(app, 'mutation { addWatchEvent(showId: "s-queue1", season: 1, episode: 2)'
                        ' { id } }')
        await _until(lambda: not _left(conn))
    assert ("anilist", 11, {"status": "CURRENT"}) in lists.sent


def test_nothing_is_queued_without_the_running_server(conn, lists):
    resolvers._push_season_score(conn, resolvers.season_mapping.get_season(conn, "z-queue1"), 10)
    assert lists.sent and _left(conn) == []


async def test_the_comparison_with_the_lists_sends_at_once(conn, lists):
    async with list_queue.running(conn):
        with list_queue.direct():
            assert not list_queue.defer(conn, "z-queue1", "anilist", "score")
        assert list_queue.defer(conn, "z-queue1", "anilist", "score")
        conn.rollback()


# ── a change that failed is not kept ────────────────────────────────────


async def test_a_failed_change_is_undone_with_its_queue_lines(conn, lists, monkeypatch):
    def broken(*_a):
        raise RuntimeError("boom")

    monkeypatch.setattr(resolvers, "_push_mal_show_score", broken)
    app = server.build_app("t")
    async with list_queue.running(conn):
        out = await _ask(app, 'mutation { setScore(showId: "s-queue1", score: 15) { id } }')
        assert "boom" in out["errors"][0]["message"]
        assert _left(conn) == []
    assert conn.execute("SELECT score FROM show").fetchone()[0] is None
    assert conn.execute("SELECT COUNT(*) FROM score_change").fetchone()[0] == 0
    assert lists.sent == []


async def test_a_cut_connection_is_tried_again():
    def cut(request):
        raise httpx.ReadError("dropped", request=request)

    client = httpx.Client(transport=httpx.MockTransport(cut))
    with pytest.raises(anilist_client.AniListError, match="connect"):
        anilist_client._graphql_request("{x}", {}, "t", client)


# ── search ──────────────────────────────────────────────────────────────


def _add(conn, sid, english, synopsis=None):
    conn.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_romaji, title_english,"
        " primary_title, status, synopsis, created_at, updated_at)"
        " VALUES (?, 'episodic', 'anime', ?, ?, 'english', 'planned', ?, ?, ?)",
        (sid, english, english, synopsis, NOW, NOW))


def test_search_puts_titles_before_synopses_and_forgives_accents_and_signs(conn):
    for n in range(14):
        _add(conn, f"s-other{n:x}", f"Other {n}", "By the author of Naruto.")
    _add(conn, "s-naruto", "Naruto")
    _add(conn, "s-shippu", "Naruto Shippuden")
    _add(conn, "s-pokemn", "Pokémon")
    _add(conn, "s-rezero", "Re:ZERO -Starting Life in Another World-")
    found = [s["id"] for s in search.shows(conn, "naruto")]
    assert found[:2] == ["s-naruto", "s-shippu"] and len(found) == 16
    assert [s["id"] for s in search.shows(conn, "pokemon")] == ["s-pokemn"]
    for q in ("re zero", "rezero", "RE:zero"):
        assert [s["id"] for s in search.shows(conn, q)][0] == "s-rezero"
    assert search.shows(conn, " !? ") == []


async def test_the_change_stamp_moves_with_a_write_only(conn):
    app = server.build_app("t")
    one = await _ask(app, "{ changeStamp }")
    assert one == await _ask(app, "{ changeStamp }")
    await _ask(app, 'mutation { setScore(showId: "s-queue1", score: 3) { id } }')
    assert one != await _ask(app, "{ changeStamp }")


async def test_a_range_marks_only_what_was_not_watched(conn):
    app = server.build_app("t")
    q = ('mutation { markEpisodeRangeWatched(showId: "s-queue1", season: 1, fromEpisode: 1,'
         ' toEpisode: %d, onlyUnwatched: true) { id } }')
    assert len((await _ask(app, q % 1))["data"]["markEpisodeRangeWatched"]) == 1
    assert len((await _ask(app, q % 3))["data"]["markEpisodeRangeWatched"]) == 2


async def test_taking_a_watch_back_says_what_it_leaves(conn):
    """R2.6: LCARS moves nothing by itself; the page asks with this."""
    ask = lambda w: resolvers.resolve_before_unwatch(None, None, w)  # noqa: E731
    for w, e in (("w-1", 1), ("w-2", 2), ("w-3", 3), ("w-3b", 3)):
        conn.execute("INSERT INTO watch_event (id, show_id, season, episode, watched_at,"
                     " created_at) VALUES (?, 's-queue1', 1, ?, ?, ?)", (w, e, NOW, NOW))
    assert ask("w-1") == {"other_watches": 0, "completed_season": None}  # still being watched
    conn.execute("UPDATE season SET status = 'completed'")
    assert ask("w-1")["completed_season"] == {"id": "z-queue1", "name": "Q, season 1"}
    assert ask("w-3") == {"other_watches": 1, "completed_season": None}  # seen twice: stays watched


async def test_export_is_read_beside_the_site(conn):
    blob = await resolvers.resolve_export_data(None, None)
    assert '"s-queue1"' in blob and "access_token" not in blob


async def test_a_rewatch_stays_in_lcars(conn, lists):
    """R4.6a: a second viewing changes no status, no date, and neither list."""
    conn.execute("UPDATE episode SET state = 'watched'")
    conn.execute("UPDATE season SET status = 'completed', started_at = '2020-01-01',"
                 " completed_at = '2020-02-01'")
    conn.execute("UPDATE show SET status = 'completed'")
    for e in (1, 2, 3):
        conn.execute("INSERT INTO watch_event (id, show_id, season, episode, watched_at,"
                     " created_at) VALUES (?, 's-queue1', 1, ?, ?, ?)", (f"w-{e}", e, NOW, NOW))
    list_sync.push(conn, "z-queue1")  # both lists already say completed, 3 of 3
    conn.commit()
    lists.sent.clear()
    before = tuple(conn.execute("SELECT status, started_at, completed_at FROM season").fetchone())
    app = server.build_app("t")
    async with list_queue.running(conn):
        out = await _ask(app, 'mutation { markEpisodeRangeWatched(showId: "s-queue1", season: 1,'
                              ' fromEpisode: 1, toEpisode: 3) { id } }')
        assert len(out["data"]["markEpisodeRangeWatched"]) == 3
        await _until(lambda: not _left(conn))
        await asyncio.sleep(0.1)
    assert lists.sent == []
    assert tuple(conn.execute(
        "SELECT status, started_at, completed_at FROM season").fetchone()) == before
    assert conn.execute("SELECT COUNT(*) FROM watch_event").fetchone()[0] == 6
