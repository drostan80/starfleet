"""fanart.tv, banner selection, and the scheduled art refresh."""

import httpx
import pytest

from lcars import art, db, fanart_client, metadata, util

SHOW = "s-fan001"


@pytest.fixture
def conn(tmp_path):
    from alembic import command
    from alembic.config import Config

    path = tmp_path / "t.db"
    # no ini file: env.py would fileConfig() it and disable other loggers for later tests
    cfg = Config()
    cfg.set_main_option("script_location", "migrations")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(cfg, "head")
    c = db.connect(path)
    yield c
    db.close()


def _show(conn, show_id=SHOW, status="watching", shape="episodic", banner=None, series=None):
    conn.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_english, primary_title,"
        " status, banner_url, series_status, created_at, updated_at)"
        " VALUES (?, ?, 'tv', 'x', 'english', ?, ?, ?, 'a', 'a')",
        (show_id, shape, status, banner, series))


def _season(conn, sid, number, part=1, kind="tvdb_season", parent=None):
    conn.execute(
        "INSERT INTO season (id, show_id, season_number, part_number, kind, parent_id, source,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'manual', 'a', 'a')",
        (sid, SHOW, number, part, kind, parent))


def _asset(conn, kind, source, url, season=None, score=None):
    art.upsert_asset(conn, SHOW, season, kind, source, url, source_score=score)


def _column(conn):
    return conn.execute("SELECT banner_url FROM show WHERE id = ?", (SHOW,)).fetchone()[0]


def test_parse_reads_banners_backgrounds_and_seasons():
    found = fanart_client.parse({
        "tvbanner": [{"url": "b", "lang": "de", "likes": "9"}],
        "showbackground": [{"url": "g", "lang": "", "likes": "1", "width": "1920"}],
        "seasonbanner": [{"url": "s1", "season": "01", "lang": "en", "likes": "0"},
                         {"url": "all", "season": "all", "lang": "00", "likes": "0"},
                         {"url": "sp", "season": "0", "lang": "en", "likes": "0"}],
        "tvposter": [{"url": "ignored"}],
    }, movie=False)
    by_url = {a["url"]: a for a in found}
    assert set(by_url) == {"b", "g", "s1", "all"}
    assert by_url["s1"]["season_number"] == 1
    assert by_url["all"]["season_number"] is None
    assert by_url["g"]["width"] == 1920
    assert by_url["g"]["source_score"] > by_url["b"]["source_score"]  # textless beats German


def test_unknown_show_is_no_art_and_other_errors_raise():
    def client(code):
        return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(code, json={})))

    assert fanart_client.fetch("k", "1", movie=False, client=client(404)) == []
    with pytest.raises(fanart_client.FanartError):
        fanart_client.fetch("k", "1", movie=False, client=client(401))


def test_a_banner_beats_a_background(conn):
    _show(conn)
    _asset(conn, "background", "tvdb", "bg", score=90)
    _asset(conn, "banner", "fanart", "fanart", score=3)
    art.auto_select_best(conn, SHOW)
    assert _column(conn) == "fanart"


@pytest.mark.parametrize("sources,winner", [
    (["fanart", "tvmaze", "anilist", "tvdb"], "tvdb"),
    (["fanart", "tvmaze", "anilist"], "anilist"),
    (["fanart", "tvmaze"], "tvmaze"),
    (["fanart"], "fanart"),
])
def test_banner_source_order_is_tvdb_anilist_tvmaze_fanart(conn, sources, winner):
    _show(conn)
    for i, src in enumerate(sources):
        _asset(conn, "banner", src, src, score=1000 - i)  # score must not outrank the order
    art.auto_select_best(conn, SHOW)
    assert _column(conn) == winner


def test_a_shown_banner_is_never_replaced(conn):
    _show(conn, banner="shown")
    _asset(conn, "banner", "fanart", "fanart")
    _asset(conn, "background", "tmdb", "bg")
    art.auto_select_best(conn, SHOW)
    assert _column(conn) == "shown"
    assert art.get_selected_url(conn, SHOW, None, "banner") is None


def test_banners_only_leaves_posters_alone(conn):
    _show(conn)
    _asset(conn, "poster", "tvdb", "poster")
    _asset(conn, "banner", "fanart", "banner")
    art.auto_select_best(conn, SHOW, banners_only=True)
    assert art.get_selected_url(conn, SHOW, None, "poster") is None
    assert _column(conn) == "banner"


def test_season_banners_go_on_the_tvdb_season_and_its_parts_use_it(conn):
    _show(conn)
    _season(conn, "z-fan001", 1)
    _season(conn, "z-fan002", 1, part=2, kind="part", parent="z-fan001")
    art.store_fanart_art(conn, SHOW, fanart_client.parse(
        {"seasonbanner": [{"url": "s1", "season": "1", "lang": "en", "likes": "1"},
                          {"url": "s9", "season": "9", "lang": "en", "likes": "1"}]}, movie=False))
    art.auto_select_best(conn, SHOW)
    assert art.get_season_banner_url(conn, "z-fan001") == "s1"
    assert art.get_season_banner_url(conn, "z-fan002") == "s1"
    assert _column(conn) is None  # a season's banner is not the show's
    assert conn.execute("SELECT COUNT(*) FROM art_asset").fetchone()[0] == 1


def test_due_open_shows_first_then_the_backfill(conn):
    _show(conn, "s-open01", status="watching", series="continuing", banner="has")
    _show(conn, "s-done01", status="completed", series="ended")
    _show(conn, "s-done02", status="completed", series="ended", banner="has")
    _show(conn, "s-skip01", status="skipped")
    assert [s["id"] for s in metadata.due_for_art_refresh(conn, 100)] == ["s-open01", "s-done01"]
    conn.execute("UPDATE show SET art_checked_at = ?", (util.now_utc_iso(),))
    assert metadata.due_for_art_refresh(conn, 100) == []
    conn.execute("UPDATE show SET art_checked_at = ?", (util.utc_iso_offset(-4),))
    assert [s["id"] for s in metadata.due_for_art_refresh(conn, 100)] == ["s-open01"]


def test_refresh_stamps_the_show_even_when_a_source_fails(conn, monkeypatch):
    _show(conn, status="completed", series="ended")

    def boom(*a, **k):
        raise RuntimeError("source down")

    monkeypatch.setattr(metadata, "fetch_show_art_show_level", boom)
    with pytest.raises(RuntimeError):
        metadata.refresh_show_art(conn, SHOW)
    assert metadata.due_for_art_refresh(conn, 100) == []


def _due_ids(conn):
    from lcars import config, resolvers

    config.set_current(config.Config())
    out = resolvers.resolve_due_for_metadata_refresh(None, None)
    return {e["node"]["id"] for e in out["edges"]}


def test_a_completed_show_sonarr_calls_continuing_is_refreshed_weekly(conn):
    """User 2026-12-18: a new season found on a completed show moves it to planned (R2.17)."""
    _show(conn, "s-comp01", status="completed", series="continuing")
    _show(conn, "s-comp02", status="completed", series="ended")
    _show(conn, "s-comp03", status="completed", series=None)
    _show(conn, "s-comp04", status="completed", series="upcoming")
    _show(conn, "s-drop01", status="dropped", series="continuing")
    assert _due_ids(conn) == {"s-comp01", "s-comp04"}
    conn.execute("UPDATE show SET metadata_last_refreshed_at = ?", (util.utc_iso_offset(-2),))
    assert _due_ids(conn) == set()  # looked at two days ago: not before a week
    conn.execute("UPDATE show SET metadata_last_refreshed_at = ?", (util.utc_iso_offset(-8),))
    assert _due_ids(conn) == {"s-comp01", "s-comp04"}
