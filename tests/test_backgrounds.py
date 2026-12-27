"""Spotlight's background art: stored, never selected (backgrounds.py)."""

import pytest

from lcars import backgrounds, config, db

SHOW = "s-bg0001"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config

    path = tmp_path / "t.db"
    cfg = Config()
    cfg.set_main_option("script_location", "migrations")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(cfg, "head")
    c = db.connect(path)
    c.execute(
        "INSERT INTO show (id, media_shape, tracking_space, title_english, primary_title, status,"
        " banner_url, created_at, updated_at) VALUES (?, 'episodic', 'tv', 'x', 'english',"
        " 'watching', NULL, 'a', 'a')", (SHOW,))
    for service, xid in (("tvdb", "42"), ("tmdb", "7")):
        c.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                  " VALUES (?, ?, ?, '', 'a')", (SHOW, service, xid))
    c.execute("INSERT INTO season (id, show_id, season_number, part_number, kind, source,"
              " created_at, updated_at) VALUES ('z-bg0001', ?, 2, 1, 'tvdb_season', 'manual',"
              " 'a', 'a')", (SHOW,))
    c.execute("INSERT INTO season (id, show_id, season_number, part_number, kind, parent_id,"
              " source, created_at, updated_at) VALUES ('z-bg0002', ?, 2, 2, 'part', 'z-bg0001',"
              " 'manual', 'a', 'a')", (SHOW,))
    c.commit()
    config.set_current(config.Config(tvdb_api_key="k", tmdb_api_key="k", fanart_api_key="k"))
    backgrounds._not_before.clear()
    yield c
    config.set_current(config.Config())
    db.close()


def _sources(monkeypatch, tvdb=(), tmdb=(), fanart=()):
    asked = []

    def source(name, answer):
        def ask(key, external_id, movie):
            asked.append((name, external_id, movie))
            if isinstance(answer, Exception):
                raise answer
            return [{"source": name, "url": u, "season_number": n} for u, n in answer]
        ask.__name__ = f"_from_{name}"
        monkeypatch.setattr(backgrounds, ask.__name__, ask)
    source("tvdb", tvdb)
    source("tmdb", tmdb)
    source("fanart", fanart)
    return asked


def _art(conn):
    return {(r["season_id"], r["kind"], r["url"], r["selected"])
            for r in conn.execute("SELECT * FROM art_asset")}


async def test_backgrounds_are_stored_and_nothing_else_changes(conn, monkeypatch):
    asked = _sources(monkeypatch, tvdb=[("a", None), ("b", 2), ("c", 9)], fanart=[("d", None)])
    before = dict(conn.execute("SELECT * FROM show").fetchone())
    assert await backgrounds.fetch(conn, SHOW) == 3
    # a season's own art goes on the TVDB season (not its part); a season LCARS lacks is left out
    assert _art(conn) == {(None, "background", "a", 0), ("z-bg0001", "background", "b", 0),
                          (None, "background", "d", 0)}
    assert dict(conn.execute("SELECT * FROM show").fetchone()) == before
    assert asked == [("tvdb", "42", False), ("tmdb", "7", False), ("fanart", "42", False)]


async def test_a_show_that_has_one_is_not_asked_about(conn, monkeypatch):
    asked = _sources(monkeypatch, tvdb=[("a", None)])
    await backgrounds.fetch(conn, SHOW)
    asked.clear()
    assert await backgrounds.fetch(conn, SHOW) == 0
    assert asked == []


async def test_nothing_found_is_remembered(conn, monkeypatch):
    asked = _sources(monkeypatch)
    await backgrounds.fetch(conn, SHOW)
    await backgrounds.fetch(conn, SHOW)
    assert len(asked) == 3


async def test_one_source_down_keeps_the_others_and_is_asked_again_sooner(conn, monkeypatch):
    _sources(monkeypatch, tvdb=RuntimeError("down"), tmdb=[("t", None)])
    assert await backgrounds.fetch(conn, SHOW) == 1
    conn.execute("DELETE FROM art_asset")
    _sources(monkeypatch, tvdb=RuntimeError("down"))
    monkeypatch.setattr(backgrounds.time, "monotonic", lambda: 1000.0)
    await backgrounds.fetch(conn, SHOW)
    assert backgrounds._not_before[SHOW] == 1000.0 + backgrounds._FAILED_SECONDS


def test_only_backgrounds_are_kept_from_each_source(monkeypatch):
    class Client:
        def __init__(self, key): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def close(self): pass
        def series_artworks(self, i):
            return [{"kind": "banner", "url": "x"}, {"kind": "background", "url": "y"}]
        def tv_images(self, i):
            return {"posters": [{"file_path": "/p.jpg"}],
                    "backdrops": [{"file_path": "/b.jpg", "iso_639_1": None}]}
    monkeypatch.setattr(backgrounds.tvdb_client, "TvdbClient", Client)
    monkeypatch.setattr(backgrounds.tmdb_client, "TmdbClient", Client)
    monkeypatch.setattr(backgrounds.fanart_client, "fetch", lambda *a, **k: [
        {"kind": "banner", "url": "x"}, {"kind": "background", "url": "z"}])
    assert [a["url"] for a in backgrounds._from_tvdb("k", "1", False)] == ["y"]
    assert [a["url"] for a in backgrounds._from_tmdb("k", "1", False)] == [
        "https://image.tmdb.org/t/p/original/b.jpg"]
    assert [a["url"] for a in backgrounds._from_fanart("k", "1", False)] == ["z"]
