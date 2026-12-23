"""Deleting a wrongly added show, film or individual season (removal.py)."""

import pytest

from lcars import anilist_client, config, db, mal_client, radarr_client, removal, sonarr_client

A, B, FILM, IND = "s-aaaaaa", "s-bbbbbb", "s-film01", "z-indiv1"


@pytest.fixture
def conn(tmp_path):
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "migrations")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path / 't.db'}")
    command.upgrade(cfg, "head")
    c = db.connect(tmp_path / "t.db")
    for sid, shape, tvdb in ((A, "episodic", "11"), (B, "episodic", "22"), (FILM, "movie", "33")):
        c.execute("INSERT INTO show (id, media_shape, tracking_space, title_english, primary_title,"
                  " status, tracked, created_at, updated_at)"
                  " VALUES (?, ?, 'anime', ?, 'english', 'planned', 1, 'a', 'a')",
                  (sid, shape, f"Show {sid}"))
        c.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                  " VALUES (?, ?, ?, '', 'a')", (sid, "tmdb" if shape == "movie" else "tvdb", tvdb))
    for zid, sid, n, kind, al, mal, status in (
        ("z-aaaaa1", A, 1, "tvdb_season", 101, 201, "planned"),
        ("z-aaaaa2", A, 2, "tvdb_season", 102, 202, "skipped"),
        ("z-bbbbb1", B, 1, "tvdb_season", 301, None, "watching"),
        (IND, None, None, "individual_season", 401, 501, "planned"),
    ):
        c.execute("INSERT INTO season (id, show_id, season_number, kind, anilist_id, mal_id, label,"
                  " source, status, list_sync, created_at, updated_at)"
                  " VALUES (?, ?, ?, ?, ?, ?, 'Lone one', 'manual', ?, 1, 'a', 'a')",
                  (zid, sid, n, kind, al, mal, status))
    c.execute("INSERT INTO episode (id, show_id, season, episode, kind, state, season_id,"
              " created_at, updated_at) VALUES"
              " ('e-aaaaa1', ?, 1, 1, 'regular', 'unwatched', 'z-aaaaa1', 'a', 'a')", (A,))
    c.execute("INSERT INTO jellyfin_item VALUES ('episode', 'e-aaaaa1', 'J', 'a')")
    c.execute("INSERT INTO show_relation (show_id, related_show_id, relation_type, created_at)"
              " VALUES (?, ?, 'sequel', 'a')", (B, A))
    c.commit()
    yield c
    c.close()


class Arr:
    """Sonarr and Radarr at once."""

    def __init__(self, entry=None, error=None):
        self.entry, self.error, self.deleted = entry, error, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def series_by_tvdb_id(self, _id):
        if self.error:
            raise self.error
        return self.entry

    movie_by_tmdb_id = series_by_tvdb_id

    def delete_series(self, entry_id, *, delete_files=False):
        self.deleted.append((entry_id, delete_files))

    delete_movie = delete_series


@pytest.fixture
def world(monkeypatch):
    """Everything outside LCARS, faked; `gone` is what was deleted from the lists."""
    monkeypatch.setattr(config, "_current", config.Config(
        db_path="", bearer_token="t", sonarr_url="http://s", sonarr_api_key="k",
        radarr_url="http://r", radarr_api_key="k", anilist_access_token="a", mal_access_token="m"))
    arr = Arr({"id": 7, "title": "In Sonarr", "sizeOnDisk": 0,
               "statistics": {"episodeFileCount": 3, "sizeOnDisk": 5_000}})
    arr.gone = []
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **k: arr)
    monkeypatch.setattr(radarr_client, "RadarrClient", lambda *a, **k: arr)
    monkeypatch.setattr(anilist_client, "fetch_my_list_entry_id", lambda _t, media: media * 10)
    monkeypatch.setattr(anilist_client, "delete_media_list_entry",
                        lambda _t, _e, anilist_id: arr.gone.append(("anilist", anilist_id)))
    monkeypatch.setattr(mal_client, "delete_my_list_status",
                        lambda _t, mal: arr.gone.append(("mal", mal)))
    return arr


def _ids(conn, table="show"):
    return {r[0] for r in conn.execute(f"SELECT id FROM {table}")}


def test_preview_tells_what_will_happen(conn, world):
    p = removal.preview(conn, A)
    assert (p["arr"], p["arr_title"], p["files"], p["bytes"]) == ("sonarr", "In Sonarr", 3, 5000)
    assert p["watches"] == 0 and p["arr_shared_with"] is None
    # the skipped season is not mirrored, so its entry is not LCARS's to remove
    assert {(e["service"], e["id"]) for e in p["lists"]} == {("anilist", 101), ("mal", 201)}
    assert _ids(conn) == {A, B, FILM} and world.deleted == [] and world.gone == []


def test_a_show_leaves_sonarr_the_lists_and_lcars(conn, world):
    removal.remove_show(conn, A, confirm="DELETE", from_lists=True)
    assert world.deleted == [(7, False)]  # its files stay
    assert set(world.gone) == {("anilist", 101), ("mal", 201)}
    assert _ids(conn) == {B, FILM} and _ids(conn, "season") == {"z-bbbbb1", IND}
    assert _ids(conn, "episode") == set()
    assert conn.execute("SELECT COUNT(*) FROM jellyfin_item").fetchone()[0] == 0
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_the_lists_are_left_alone_unless_asked(conn, world):
    removal.remove_show(conn, A, confirm="DELETE", from_lists=False)
    assert world.gone == [] and A not in _ids(conn)


def test_an_entry_or_series_another_show_uses_stays(conn, world):
    conn.execute("UPDATE season SET anilist_id = 101 WHERE id = 'z-bbbbb1'")
    conn.execute("UPDATE show_external_id SET external_id = '11' WHERE show_id = ?", (B,))
    p = removal.preview(conn, A)
    assert p["arr_shared_with"] == f"Show {B}"
    assert {e["id"]: e["shared_with"] for e in p["lists"]} == {101: f"Show {B}", 201: None}
    removal.remove_show(conn, A, confirm="DELETE", from_lists=True)
    assert world.deleted == [] and world.gone == [("mal", 201)]


@pytest.mark.parametrize("watched, files", [(True, False), (False, True)])
def test_history_or_files_need_the_title_typed(conn, world, watched, files):
    if watched:
        conn.execute("INSERT INTO watch_event (id, show_id, season, episode, watched_at,"
                     " created_at) VALUES ('w-000001', ?, 1, 1, 'a', 'a')", (A,))
        conn.commit()
    for typed in (None, "show"):
        with pytest.raises(removal.RemovalError, match="title"):
            removal.remove_show(conn, A, confirm="DELETE", from_lists=True,
                                delete_files=files, typed_title=typed)
    assert A in _ids(conn) and world.deleted == [] and world.gone == []
    removal.remove_show(conn, A, confirm="DELETE", from_lists=True, delete_files=files,
                        typed_title=f"Show {A}")
    assert A not in _ids(conn) and world.deleted == [(7, files)]


@pytest.mark.parametrize("word", [None, "", "delete", "DELET", "yes"])
def test_nothing_goes_without_the_word_delete(conn, world, word):
    with pytest.raises(removal.RemovalError, match="DELETE"):
        removal.remove_show(conn, A, confirm=word, from_lists=True, typed_title=f"Show {A}")
    with pytest.raises(removal.RemovalError, match="DELETE"):
        removal.remove_individual_season(conn, IND, confirm=word, from_lists=True)
    assert _ids(conn) == {A, B, FILM} and IND in _ids(conn, "season")
    assert world.deleted == [] and world.gone == []


def test_a_finished_or_scored_one_needs_the_title_too(conn, world):
    assert removal.preview(conn, A)["in_use"] is False
    conn.execute("UPDATE show SET status = 'completed' WHERE id = ?", (A,))
    conn.commit()
    assert removal.preview(conn, A)["in_use"] is True
    with pytest.raises(removal.RemovalError, match="title"):
        removal.remove_show(conn, A, confirm="DELETE", from_lists=False)
    assert A in _ids(conn) and world.deleted == []


def test_sonarr_unreachable_removes_nothing(conn, world):
    world.error = sonarr_client.SonarrError("no answer")
    assert removal.preview(conn, A)["arr_error"] == "no answer"
    with pytest.raises(removal.RemovalError, match="Nothing was removed"):
        removal.remove_show(conn, A, confirm="DELETE", from_lists=True)
    assert A in _ids(conn) and world.gone == []


def test_a_list_failure_keeps_the_page_and_a_second_try_works(conn, world, monkeypatch):
    def fail(*_):
        raise mal_client.MALError("down")

    works = mal_client.delete_my_list_status
    monkeypatch.setattr(mal_client, "delete_my_list_status", fail)
    with pytest.raises(removal.RemovalError, match="still in Starfleet"):
        removal.remove_show(conn, A, confirm="DELETE", from_lists=True)
    assert A in _ids(conn)
    world.entry = None  # Sonarr no longer has it
    monkeypatch.setattr(mal_client, "delete_my_list_status", works)
    removal.remove_show(conn, A, confirm="DELETE", from_lists=True)
    assert A not in _ids(conn)


def test_a_film_leaves_radarr_and_the_episode_linked_to_it_stays(conn, world):
    world.entry = {"id": 9, "title": "Film", "hasFile": True, "sizeOnDisk": 42}
    conn.execute("INSERT INTO episode_movie_link (id, episode_id, movie_show_id, source,"
                 " created_at, updated_at) VALUES ('m-000001', 'e-aaaaa1', ?, 'manual', 'a', 'a')",
                 (FILM,))
    conn.commit()
    p = removal.preview(conn, FILM)
    assert (p["arr"], p["files"], p["bytes"]) == ("radarr", 1, 42)
    removal.remove_show(conn, FILM, confirm="DELETE", from_lists=True)
    assert world.deleted == [(9, False)] and _ids(conn) == {A, B}
    assert conn.execute("SELECT movie_show_id FROM episode_movie_link").fetchall()[0][0] is None


def test_an_individual_season(conn, world):
    p = removal.preview(conn, season_id=IND)
    assert p["title"] == "Lone one" and p["arr"] is None and len(p["lists"]) == 2
    removal.remove_individual_season(conn, IND, confirm="DELETE", from_lists=True)
    assert set(world.gone) == {("anilist", 401), ("mal", 501)}
    assert IND not in _ids(conn, "season") and _ids(conn) == {A, B, FILM}
    with pytest.raises(removal.RemovalError):  # a real season cannot go this way
        removal.remove_individual_season(conn, "z-bbbbb1", confirm="DELETE", from_lists=False)
