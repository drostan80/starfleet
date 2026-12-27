"""The "Download season" button (RULEBOOK R2.12a, R5.6a)."""

from types import SimpleNamespace

import pytest
from graphql import GraphQLError

from lcars import arr_tags, config, db, resolvers, season_download, sonarr_client, sonarr_sync

SHOW, OLD, FUTURE = "s-dl0001", "2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"
INFO = SimpleNamespace(context={"client": "holodeck"})


class FakeSonarr:
    """Sonarr's library, as far as the button uses it."""

    def __init__(self):
        self.library, self.log = None, []
        self.eps = [
            {"id": 11, "seasonNumber": 1, "airDateUtc": OLD, "hasFile": False},
            {"id": 21, "seasonNumber": 2, "airDateUtc": OLD, "hasFile": False},
            {"id": 22, "seasonNumber": 2, "airDateUtc": OLD, "hasFile": False},
            {"id": 23, "seasonNumber": 2, "airDateUtc": FUTURE, "hasFile": False},
            {"id": 31, "seasonNumber": 3, "airDateUtc": OLD, "hasFile": False},
            {"id": 32, "seasonNumber": 3, "airDateUtc": None, "hasFile": False},
        ]

    def series_dict(self, **more):
        return {"id": 7, "tvdbId": 42, "title": "S", "titleSlug": "s", "monitored": False,
                "seasons": [{"seasonNumber": n, "monitored": False} for n in range(4)], **more}

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def series_by_tvdb_id(self, i): return self.library
    def lookup_series(self, term): return [self.series_dict(id=0)]
    def episodes(self, i): return self.eps

    def add_series(self, payload):
        self.log.append(("add", payload["addOptions"]["monitor"], payload["rootFolderPath"]))
        self.library = self.series_dict(addOptions=payload["addOptions"])
        self.reads = 0
        return self.library

    def series(self, i):
        self.reads += 1
        if self.reads > 1:
            self.library.pop("addOptions", None)
        return self.library

    def update_series(self, s):
        assert "addOptions" not in s  # Sonarr would still undo it
        self.log.append(("seasons", s["monitored"],
                         [e["seasonNumber"] for e in s["seasons"] if e["monitored"]]))

    def monitor_episodes(self, ids, on): self.log.append(("monitor", sorted(ids), on))
    def search_season(self, i, n): self.log.append(("search season", n))
    def search_episodes(self, ids): self.log.append(("search", ids))


@pytest.fixture
def conn(tmp_path):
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
        " created_at, updated_at) VALUES (?, 'episodic', 'tv', 'x', 'english', 'watching', 'a',"
        " 'a')", (SHOW,))
    c.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
              " VALUES (?, 'tvdb', '42', '', 'a')", (SHOW,))
    for n, status in ((0, "planned"), (1, "completed"), (2, "planned"), (3, "watching")):
        c.execute("INSERT INTO season (id, show_id, season_number, kind, source, status,"
                  " created_at, updated_at) VALUES (?, ?, ?, 'tvdb_season', 'manual', ?, 'a', 'a')",
                  (f"z-dl000{n}", SHOW, n, status))
    c.commit()
    config.set_current(config.Config(
        sonarr_url="http://s", sonarr_api_key="k", sonarr_public_url="http://s",
        sonarr_tv_root_folder="/tv", sonarr_tv_quality_profile_id=4))
    yield c
    config.set_current(config.Config())
    db.close()


@pytest.fixture
def sonarr(monkeypatch):
    fake = FakeSonarr()
    monkeypatch.setattr(sonarr_client, "SonarrClient", lambda *a, **kw: fake)
    monkeypatch.setattr(season_download.time, "sleep", lambda s: None)
    monkeypatch.setattr(arr_tags, "sync_shows", lambda c, ids: fake.log.append(("tags", ids)))
    return fake


async def _press(add=False, season=2):
    return await resolvers.resolve_download_season(None, INFO, f"z-dl000{season}", add)


async def test_a_show_in_sonarr(conn, sonarr):
    sonarr.library = sonarr.series_dict()
    seen = await resolvers.resolve_season_download(None, INFO, "z-dl0002")
    assert seen == {"in_sonarr": True, "added": False, "missing": 2, "here": 0, "coming": 1}
    assert sonarr.log == []  # looking changes nothing
    done = await _press()
    assert (done["missing"], done["coming"], done["added"]) == (2, 1, False)
    # this season only: the others you follow stay as they are
    assert sonarr.log == [("seasons", True, [2]), ("monitor", [21, 22, 23], True),
                          ("search season", 2)]


async def test_only_what_is_missing_is_searched(conn, sonarr):
    sonarr.library = sonarr.series_dict()
    sonarr.eps[1]["hasFile"] = True
    await _press()
    assert sonarr.log[1:] == [("monitor", [22, 23], True), ("search", [22])]


async def test_a_season_that_has_not_aired_searches_nothing(conn, sonarr):
    sonarr.library = sonarr.series_dict()
    sonarr.eps = [e for e in sonarr.eps if e["id"] == 23]
    await _press()
    assert sonarr.log[1:] == [("monitor", [23], True)]


async def test_a_show_sonarr_lacks_is_added_only_when_you_said_so(conn, sonarr):
    assert (await resolvers.resolve_season_download(None, INFO, "z-dl0002"))["in_sonarr"] is False
    conn.execute("UPDATE season SET status = 'dropped' WHERE id = 'z-dl0002'")
    conn.commit()
    with pytest.raises(GraphQLError, match="not in Sonarr"):
        await _press()
    assert sonarr.log == []
    row = conn.execute("SELECT status FROM season WHERE id = 'z-dl0002'").fetchone()
    assert row["status"] == "dropped"  # refused: nothing changed


async def test_a_show_is_added_then_set_once_sonarr_has_read_it(conn, sonarr):
    done = await _press(add=True)
    assert done["added"] is True
    # the coming episodes of season 3, which you follow, too (R5.5); season 1 (completed) not
    assert sonarr.log == [("add", "none", "/tv"), ("seasons", True, [2, 3]),
                          ("monitor", [21, 22, 23, 32], True), ("monitor", [31], False),
                          ("search season", 2), ("tags", {SHOW})]
    assert conn.execute("SELECT external_id FROM show_external_id WHERE service = 'sonarr'"
                        ).fetchone()["external_id"] == "s"


async def test_a_paused_season_becomes_planned_before_the_download(conn, sonarr, monkeypatch):
    sonarr.library = sonarr.series_dict()
    conn.execute("UPDATE season SET status = 'paused' WHERE id = 'z-dl0002'")
    conn.commit()
    monkeypatch.setattr(sonarr_sync, "apply", lambda c, ch: sonarr.log.append(("status", ch)))
    await _press()
    assert sonarr.log[0] == ("status", [("z-dl0002", "paused", "planned")])
    assert sonarr.log[-1] == ("search season", 2)


@pytest.mark.parametrize("change, why", [
    ("UPDATE season SET kind = 'special' WHERE id = 'z-dl0002'", "only a TVDB season"),
    ("DELETE FROM show_external_id", "no TVDB id"),
])
async def test_what_cannot_be_downloaded(conn, sonarr, change, why):
    conn.execute(change)
    with pytest.raises(GraphQLError, match=why):
        await _press(add=True)
    with pytest.raises(GraphQLError, match="only a TVDB season"):
        await _press(add=True, season=0)
    assert sonarr.log == []


async def test_captured_writes_add_nothing_and_wait_for_nothing(conn, sonarr, monkeypatch):
    monkeypatch.setattr(sonarr, "add_series", lambda p: {**p, "id": None, "titleSlug": None})
    assert (await _press(add=True))["missing"] == 0
