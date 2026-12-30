"""Is every service in step with LCARS? — the Sync part of the Reviews page and of the show page
(user, 2026-12-28), with what the "Update" button does.

One row per thing a service can hold differently: a level's entry on AniList and on MAL, a TVDB
season in Sonarr, a show's played marks in Jellyfin. Each says what LCARS has, what the service
has, and when that was read.

What the lists hold is read from them on demand (`read_lists`) and kept in memory only. It is NEVER
written into `list_baseline`: that table is what both sides last *agreed* on, and an edit made on
the list recorded there would look like LCARS's own change at the next reconcile, and be lost.
Without a fresh reading the baseline is what is shown, as "last sync".

What counts as a difference is what an update would change:
- the status, except of an entry that covers several seasons (the list's own to say, R4.5);
- the progress of a level that has episodes, up to the entry's own count. A completed level whose
  list is further is no difference: old watches LCARS never had, and lowering a finished entry would
  only lose them. A level without episodes of its own (a film, a list-only entry) has none to say.
"""

from __future__ import annotations

import asyncio
import time

from lcars import (
    anilist_client,
    config,
    external_writes,
    ids,
    jellyfin_client,
    jellyfin_sync,
    list_baseline,
    list_queue,
    list_sync,
    mal_client,
    pieces,
    radarr_client,
    reviews,
    service_health,
    sonarr_client,
    sonarr_sync,
    status_rules,
    util,
)

NAMES = {"anilist": "AniList", "mal": "MAL", "sonarr": "Sonarr", "radarr": "Radarr",
         "jellyfin": "Jellyfin"}
LISTS = ("anilist", "mal")
FRESH_SECONDS = 300  # a reading of the lists this young is used again
SEND_WAIT_SECONDS = 25.0  # how long "Update" waits for the answer of a list
LIST_REVIEWS = ("list_entry_removed", "list_readback_differs", "remote_progress_lower",
                "remote_completed_early", "anilist_push", "mal_push")

_read: dict[str, dict] = {}  # service -> {at, mono, entries}
_sonarr: dict = {}  # {at, mono, series}
_TITLE = ("COALESCE(sh.display_title_override, sh.title_english, sh.title_romaji, sh.title_native,"
          " z.label, '?')")


class SyncError(ValueError):
    """The update cannot be done (the message says why)."""


# ── when a service was last compared (written by the reconciles) ─────────


def note_run(conn, service: str, ok: bool, detail: str | None = None) -> None:
    now = util.now_utc_iso()
    conn.execute(
        "INSERT INTO sync_run (service, ran_at, ok, last_ok_at, detail) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (service) DO UPDATE SET ran_at = excluded.ran_at, ok = excluded.ok,"
        " last_ok_at = COALESCE(excluded.last_ok_at, last_ok_at), detail = excluded.detail",
        (service, now, int(ok), now if ok else None, detail))


# ── readings ─────────────────────────────────────────────────────────────


def _token(service: str) -> str | None:
    cfg = config.get_current()
    return cfg.anilist_access_token if service == "anilist" else cfg.mal_access_token


def _can_write(service: str) -> bool:
    """The test server has no tokens and sends nothing: its button only shows how it works."""
    return bool(_token(service)) or external_writes.capturing()


def _fetch(service: str, token: str) -> dict[int, dict]:
    if service == "anilist":
        return {e["anilist_id"]: {
            "status": list_baseline.ANILIST_TO_STATUS.get(e["status"]),
            "progress": e.get("progress") or 0, "total": e.get("episodes"),
            "updated_at": e.get("updated_at")} for e in anilist_client.fetch_my_anime_list(token)}
    return {e["mal_id"]: {
        "status": list_baseline.MAL_TO_STATUS.get(e["status"]),
        "progress": e.get("num_watched_episodes") or 0, "total": e.get("episodes"),
        "unaired": e.get("unaired", False),
        "updated_at": e.get("updated_at")} for e in mal_client.fetch_my_list(token)}


async def read_lists(force: bool = False) -> dict[str, str]:
    """Reads both lists, in threads, unless they were read a moment ago. {service: what went
    wrong}: a list that cannot be read keeps its older reading."""

    async def one(service: str):
        token = _token(service)
        if not token:
            return "not connected on this server"
        held = _read.get(service)
        if held and not force and time.monotonic() - held["mono"] < FRESH_SECONDS:
            return None
        at = util.now_utc_iso()  # before the call: a write made meanwhile is newer than it
        try:
            entries = await asyncio.to_thread(_fetch, service, token)
        except (anilist_client.AniListError, mal_client.MALError) as e:
            return str(e)
        _read[service] = {"at": at, "mono": time.monotonic(), "entries": entries}
        return None

    wrong = await asyncio.gather(*(one(s) for s in LISTS))
    return {s: w for s, w in zip(LISTS, wrong, strict=True) if w}


def _held(conn, service: str, ext: int, base: dict | None) -> tuple[dict | None, str | None, bool]:
    """(what the list holds, or None when it has no such entry; when that was read, or None when
    it never was; whether it comes from a reading of the list itself)."""
    live = _read.get(service)
    if live and not (base and (base["written_at"] or "") >= live["at"]):
        return live["entries"].get(ext), live["at"], True
    if base is None or (base["status"] is None and base["progress"] is None):
        return None, None, False
    total = (live["entries"].get(ext) or {}).get("total") if live else None
    return ({"status": base["status"], "progress": base["progress"], "total": total,
             "updated_at": base["remote_updated_at"]}, _agreed_at(conn, service, ext), False)


def _agreed_at(conn, service: str, ext: int) -> str:
    return conn.execute("SELECT updated_at FROM list_baseline WHERE service = ?"
                        " AND external_id = ?", (service, ext)).fetchone()[0]


# ── the rows of the lists ────────────────────────────────────────────────


def _count(progress, total) -> str:
    return f"{progress} of {total}" if total else f"{progress} watched"


def _says(status, progress, total) -> str:
    parts = [status.capitalize()] if status else []
    if progress is not None:
        # a special's entry may count two where we hold seventy minis
        parts.append(_count(min(progress, total) if total else progress, total))
    return " · ".join(parts) or "nothing"


def _level_name(level, group) -> str | None:
    if len(group) > 1:
        numbers = [g["season_number"] for g in group if g["season_number"] is not None]
        if numbers:
            return f"Seasons {min(numbers)}–{max(numbers)}, one entry"
    if level["show_id"] is None:
        return None
    if level["kind"] == "part":
        return f"Season {level['season_number']} part {level['part_number']}"
    if level["kind"] == "tvdb_season":
        return f"Season {level['season_number']}"
    return level["label"] or "Special"


def _url(service: str, ext: int) -> str:
    return (f"https://anilist.co/anime/{ext}" if service == "anilist"
            else f"https://myanimelist.net/anime/{ext}")


def _wants(conn, level, group, held: dict | None) -> tuple[bool, int | None, int | None]:
    """What an update writes: (the status, the progress or None), and LCARS's own count (None
    for a level without episodes)."""
    eps = list_sync.level_episodes_ordered(conn, level)
    if not eps:
        return len(group) == 1, None, None
    count = max((i for i, e in enumerate(eps, start=1) if e["state"] == "watched"), default=0)
    there = (held or {}).get("progress")
    if level["status"] == "completed" and there is not None and there > count:
        return len(group) == 1, None, count
    return len(group) == 1, count, count


def _list_row(conn, level, service: str, ext: int, title: str, film: bool, queue: dict,
              open_reviews: dict) -> dict:
    group = list_sync.group_levels(conn, level)
    base = list_baseline.get(conn, service, ext)
    held, at, live = _held(conn, service, ext, base)
    status, progress, count = _wants(conn, level, group, held)
    name = NAMES[service]
    total = (held or {}).get("total") or level["episode_total"]
    row = {
        "key": f"{service}:{level['id']}", "service": service, "season_id": level["id"],
        "show_id": level["show_id"], "title": title,
        "level": "Film" if film else _level_name(level, group),
        "here": _says(level["status"] if status else None, count, level["episode_total"]),
        "there": None, "url": _url(service, ext), "read_at": at, "live": live,
        "note": None, "warning": None, "can_update": False, "can_follow": False,
    }
    if held is not None:
        row["there"] = _says(held["status"], None if film else held["progress"], total)
    notes = []
    if len(group) > 1:
        notes.append(f"One {name} entry covers these seasons: its status is set on {name}.")
    waiting = queue.get((level["id"], service))
    review = open_reviews.get((level["id"], service))
    if not list_sync.pushable(conn, level) and not waiting:
        why = "Skipped" if level["status"] == "skipped" else "Not followed"
        row.update(state="off", note=f"{why}: not sent to {name}.")
        return row
    if at is None:
        state = "unknown"
        notes.append(f"{name} has not been read yet.")
    elif held is None:
        state, row["there"] = "missing", "Not on your list"
    else:
        expected = min(progress, total) if progress is not None and total else progress
        there = held["progress"]
        there = min(there, total) if there is not None and total else there
        differs = (status and held["status"] not in (None, level["status"])) or (
            expected is not None and there not in (None, expected))
        if differs and held.get("unaired") and held["status"] == "planned" and not expected:
            differs = False  # an update is accepted and changes nothing (2026-12-30)
            notes.append(f"{name} keeps a show on Planned until it airs.")
        state = "different" if differs else "same"
        warn = []
        if differs and expected is not None and (there or 0) > expected:
            warn.append(f"This takes {name} back from {held['progress']} to {expected} episodes.")
        if differs and live and base and base["remote_updated_at"] and \
                held["updated_at"] not in (None, base["remote_updated_at"]):
            notes.append(f"Changed on {name} since the last sync; Starfleet reads such a change"
                         " by itself at the next one.")
            warn.append(f"It was changed on {name} since the last sync: that change is lost.")
        row["warning"] = " ".join(warn) or None
    if waiting:
        state = "waiting"
        notes.append(f"Not sent yet: {waiting['error']}" if waiting["error"] else "Being sent.")
    if review and review["field"] == "list_entry_removed":
        row["warning"] = f"It was taken off your {name} list. This adds it again."
    if review:
        notes.append("There is a review about it.")
    row.update(state=state, note=" ".join(notes) or None,
               can_update=state in ("different", "missing", "waiting") and _can_write(service),
               can_follow=state == "different" and _following(conn, level, group, held) is not None)
    return row


def _following(conn, level, group, held) -> dict | None:
    """What LCARS would take over from this entry, or None when that changes nothing:
    {status (None: stays), covers (the seasons the entry goes on over), target, eps, count}."""
    if held["status"] == level["status"] == "completed":
        return None  # finished on both: only their counting differs
    eps = list_sync.level_episodes_ordered(conn, level)
    count = max((i for i, e in enumerate(eps, start=1) if e["state"] == "watched"), default=0)
    there, covers = held["progress"], []
    status = held["status"] if len(group) == 1 else None
    if status == "planned" and there:
        status = "watching"  # R2.14: a planned season with an episode watched is watching
    total = held.get("total") or level["episode_total"]
    if eps and len(group) == 1 and total and total > len(eps):
        covers = _goes_on_over(conn, level, total - len(eps))
        for z in covers:
            eps = eps + list_sync.level_episodes_ordered(conn, z)
    if held["status"] == "completed":
        there = len(eps)  # R4.8a, whatever count the entry was left at
    target = count if there is None or not eps else min(there, len(eps))
    if status == level["status"]:
        status = None
    if status is None and target == count and not covers:
        return None
    return {"status": status, "covers": covers, "target": target, "eps": eps, "count": count}


def _goes_on_over(conn, level, missing: int) -> list:
    """An entry longer than its season: the next seasons, when they have no entry of their own and
    together hold exactly the episodes that are missing (Hunter x Hunter: 148 = 58 + 78 + 12)."""
    if level["kind"] != "tvdb_season":
        return []
    out = []
    for z in conn.execute(
            "SELECT * FROM season WHERE show_id = ? AND kind = 'tvdb_season' AND season_number > ?"
            " ORDER BY season_number", (level["show_id"], level["season_number"])):
        parts = conn.execute("SELECT 1 FROM season WHERE parent_id = ? AND kind = 'part'",
                             (z["id"],)).fetchone()
        if parts or list_sync.list_ids(conn, z["id"]):
            return []
        out.append(z)
        missing -= len(list_sync.level_episodes_ordered(conn, z))
        if missing <= 0:
            return out if missing == 0 else []
    return []


def _queue(conn) -> dict:
    return {(r[0], r[1]): {"error": r[2]} for r in conn.execute(
        "SELECT season_id, service, MAX(last_error) FROM list_queue GROUP BY season_id, service")}


def _reviews(conn) -> dict:
    marks = ",".join("?" * len(LIST_REVIEWS))
    out: dict = {}
    for r in conn.execute(
        "SELECT id, entity_id, field, source, json_extract(payload, '$.service') AS service"
        " FROM pending_review WHERE entity_type = 'season' AND resolved_at IS NULL"
        f" AND field IN ({marks})", LIST_REVIEWS):
        service = r["service"] or r["source"].split("_")[0]
        if r["field"] == "list_entry_removed" or (r["entity_id"], service) not in out:
            out[r["entity_id"], service] = dict(r)
    return out


def _levels(conn, where: str, args: tuple = ()) -> list:
    return conn.execute(
        f"SELECT z.*, {_TITLE} AS show_title, sh.media_shape FROM season z LEFT JOIN show sh"
        f" ON sh.id = z.show_id WHERE {where}"
        " ORDER BY COALESCE(z.season_number, z.decimal_season_number, 9999), z.part_number, z.id",
        args).fetchall()


def _rows_of(conn, level, queue, open_reviews) -> list[dict]:
    if not list_sync.is_group_representative(conn, level):
        return []  # its shared entry is shown once, on the last season it covers
    return [_list_row(conn, level, service, ext, level["show_title"],
                      level["media_shape"] == "movie", queue, open_reviews)
            for service, ext in sorted(list_sync.list_ids(conn, level["id"]).items())]


def list_differences(conn):
    """Every level whose entry differs or waits, one bite at a time (pieces.py)."""
    queue, open_reviews, rows = _queue(conn), _reviews(conn), []
    levels = _levels(conn, "z.status IS NOT NULL AND (z.status != 'skipped' OR z.id IN"
                           " (SELECT season_id FROM list_queue)) AND (sh.tracked = 1 OR"
                           " z.show_id IS NULL)")
    for i, level in enumerate(levels):
        if i % 100 == 99:
            yield "lists"
        rows += [r for r in _rows_of(conn, level, queue, open_reviews)
                 if r["state"] in ("different", "missing", "waiting")]
    return rows


# ── Sonarr, Radarr ───────────────────────────────────────────────────────


def _tvdb_id(conn, show_id: str) -> int | None:
    row = conn.execute("SELECT external_id FROM show_external_id WHERE show_id = ? AND"
                       " service = 'tvdb'", (show_id,)).fetchone()
    return int(row[0]) if row and str(row[0]).isdigit() else None


def _sonarr_url(cfg, slug: str | None) -> str | None:
    base = (cfg.sonarr_public_url or cfg.sonarr_url or "").rstrip("/")
    return f"{base}/series/{slug}" if base and slug else base or None


def _sonarr_row(show_id, title, number, season_id, **kw) -> dict:
    return {"key": f"sonarr:{show_id}:{number}", "service": "sonarr", "season_id": season_id,
            "show_id": show_id, "title": title, "level": f"Season {number}" if number else None,
            "here": None, "there": None, "url": None, "read_at": util.now_utc_iso(), "live": True,
            "note": None, "warning": None, "can_update": False, "can_follow": False,
            "state": "same", **kw}


def _episodes(n: int) -> str:
    return f"{n} episode{'' if n == 1 else 's'}"


def _want_text(want: bool | None) -> str | None:
    return {True: "coming episodes monitored", False: "not monitored", None: None}[want]


async def _sonarr_rows(conn, show) -> list[dict]:
    cfg, tvdb = config.get_current(), _tvdb_id(conn, show["id"])
    if not (cfg.sonarr_url and cfg.sonarr_api_key and tvdb):
        return []
    try:
        found = await asyncio.to_thread(sonarr_sync.look, cfg, tvdb)
    except sonarr_client.SonarrError as e:
        return [_sonarr_row(show["id"], show["title"], None, None, state="unknown",
                            there="No answer", note=str(e), url=_sonarr_url(cfg, None))]
    if found is None:
        base = _sonarr_url(cfg, None)
        return [_sonarr_row(show["id"], show["title"], None, None, state="off",
                            there="Not in Sonarr", url=f"{base}/add/new?term=tvdb:{tvdb}")]
    wanted, rows = sonarr_sync.wanted(conn, show["id"]), []
    mine = dict(conn.execute(
        "SELECT COALESCE(sonarr_season, season), COUNT(*) FROM episode WHERE show_id = ?"
        " GROUP BY 1", (show["id"],)).fetchall())
    # an announced season may be known here first (its dates come from AniList too)
    begun = {r[0] for r in conn.execute(
        "SELECT DISTINCT COALESCE(sonarr_season, season) FROM episode WHERE show_id = ?"
        " AND air_date_utc <= ?", (show["id"], util.now_utc_iso()))}
    for z in conn.execute(
        "SELECT id, season_number, status FROM season WHERE show_id = ? AND kind = 'tvdb_season'"
        " AND season_number > 0 ORDER BY season_number", (show["id"],)).fetchall():
        n, want = z["season_number"], wanted.get(z["season_number"])
        here = " · ".join(filter(None, [
            (z["status"] or "").capitalize(), _episodes(mine.get(n, 0)), _want_text(want)]))
        s = found["seasons"].get(n)
        if s is None:
            rows.append(_sonarr_row(show["id"], show["title"], n, z["id"], here=here,
                                    there="No such season", state="missing" if n in begun
                                    else "off", url=_sonarr_url(cfg, found["slug"])))
            continue
        there = [_episodes(s["episodes"]), f"{s['files']} on the server"]
        if s["coming"]:
            there.append(f"{s['coming_monitored']} of {s['coming']} coming monitored")
        differs = sonarr_sync.out_of_step(s, want, found["monitored"])
        count = n in begun and s["episodes"] != mine.get(n, 0)
        rows.append(_sonarr_row(
            show["id"], show["title"], n, z["id"], here=here, there=" · ".join(there),
            url=_sonarr_url(cfg, found["slug"]), can_update=differs,
            state="different" if differs or count else "same",
            note="The episode counts differ: ↻ at the top of the page reads them again."
            if count else None))
    return rows


async def _radarr_rows(conn, show) -> list[dict]:
    cfg = config.get_current()
    row = conn.execute("SELECT external_id FROM show_external_id WHERE show_id = ? AND"
                       " service = 'tmdb'", (show["id"],)).fetchone()
    if not (cfg.radarr_url and cfg.radarr_api_key and row and str(row[0]).isdigit()):
        return []

    def look():
        with radarr_client.RadarrClient(cfg.radarr_url, cfg.radarr_api_key) as client:
            return client.movie_by_tmdb_id(int(row[0]))

    base = (cfg.radarr_public_url or cfg.radarr_url).rstrip("/")
    out = {**_sonarr_row(show["id"], show["title"], None, None), "service": "radarr",
           "key": f"radarr:{show['id']}", "level": "Film",
           "here": (show["status"] or "").capitalize() or None}
    try:
        movie = await asyncio.to_thread(look)
    except radarr_client.RadarrError as e:
        return [{**out, "state": "unknown", "there": "No answer", "note": str(e), "url": base}]
    if movie is None:
        return [{**out, "state": "off", "there": "Not in Radarr",
                 "url": f"{base}/add/new?term=tmdb:{row[0]}"}]
    there = ["On the server" if movie.get("hasFile") else "No file",
             "monitored" if movie.get("monitored") else "not monitored"]
    return [{**out, "there": " · ".join(there), "url": f"{base}/movie/{row[0]}"}]


async def read_sonarr(conn, force: bool = False) -> str | None:
    """Sonarr's list of series, for the page of differences. What went wrong, or None."""
    cfg = config.get_current()
    if not (cfg.sonarr_url and cfg.sonarr_api_key):
        return "not connected on this server"
    if _sonarr and not force and time.monotonic() - _sonarr["mono"] < FRESH_SECONDS:
        return None

    def look():
        with sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key) as client:
            return client.all_series()

    at = util.now_utc_iso()
    try:
        series = await asyncio.to_thread(look)
    except sonarr_client.SonarrError as e:
        service_health.record_failure(conn, "sonarr", str(e))
        conn.commit()
        return str(e)
    service_health.record_success(conn, "sonarr")
    conn.commit()
    _sonarr.update(at=at, mono=time.monotonic(), series={s.get("tvdbId"): s for s in series})
    return None


def sonarr_differences(conn):
    """Seasons Sonarr would fetch against your status, or would miss: from its list of series
    alone (one call), so only what its season switch shows. The show page looks closer."""
    if not _sonarr:
        return []
    cfg, rows, now = config.get_current(), [], util.now_utc_iso()
    shows = conn.execute(
        "SELECT sh.id, x.external_id AS tvdb, COALESCE(sh.display_title_override,"
        " sh.title_english, sh.title_romaji, sh.title_native, '?') AS title FROM show sh"
        " JOIN show_external_id x ON x.show_id = sh.id AND x.service = 'tvdb'"
        " WHERE sh.tracked = 1").fetchall()
    for i, show in enumerate(shows):
        if i % 50 == 49:
            yield "Sonarr"
        series = _sonarr["series"].get(int(show["tvdb"]) if str(show["tvdb"]).isdigit() else None)
        if series is None:
            continue
        coming = {r[0] for r in conn.execute(
            "SELECT DISTINCT COALESCE(sonarr_season, season) FROM episode WHERE show_id = ?"
            " AND air_date_utc > ?", (show["id"], now))}
        seasons = {s.get("seasonNumber"): s for s in series.get("seasons", [])}
        for n, want in sonarr_sync.wanted(conn, show["id"]).items():
            s = seasons.get(n)
            if s is None:
                continue
            stats = s.get("statistics") or {}
            on = bool(s.get("monitored") and series.get("monitored"))
            missing = (stats.get("episodeCount") or 0) - (stats.get("episodeFileCount") or 0)
            if want and n in coming and not on:
                there = "not monitored: coming episodes are not fetched"
            elif not want and on and (n in coming or missing > 0):
                there = "monitored: still fetched"
            else:
                continue
            z = conn.execute("SELECT id, status FROM season WHERE show_id = ? AND season_number"
                             " = ? AND kind = 'tvdb_season'", (show["id"], n)).fetchone()
            rows.append(_sonarr_row(
                show["id"], show["title"], n, z["id"] if z else None, state="different",
                here=f"{(z['status'] if z else '').capitalize()} · {_want_text(want)}",
                there=there, read_at=_sonarr["at"], can_update=True,
                url=_sonarr_url(cfg, series.get("titleSlug"))))
    return rows


# ── Jellyfin ─────────────────────────────────────────────────────────────


async def _jellyfin_rows(conn, show) -> list[dict]:
    cfg = config.get_current()
    if not (cfg.jellyfin_url and cfg.jellyfin_api_key and cfg.jellyfin_user):
        return []
    item = conn.execute("SELECT jellyfin_item_id FROM jellyfin_item WHERE kind = 'show' AND"
                        " entity_id = ?", (show["id"],)).fetchone()
    if item is None:
        return []  # not there, or not met yet: nothing to compare
    row = {**_sonarr_row(show["id"], show["title"], None, None), "service": "jellyfin",
           "key": f"jellyfin:{show['id']}", "url": jellyfin_sync.link_for(conn, show["id"])}
    film = show["media_shape"] == "movie"

    def look():
        with jellyfin_client.JellyfinClient(cfg.jellyfin_url, cfg.jellyfin_api_key) as client:
            user = client.user_id(cfg.jellyfin_user)
            if film:
                return [m for m in client.all_movies(user) if m["Id"] == item[0]]
            return client.series_episodes(item[0], user)

    try:
        items = await asyncio.to_thread(look)
    except jellyfin_client.JellyfinError as e:
        return [{**row, "state": "unknown", "there": "No answer", "note": str(e)}]
    played = {i["Id"]: bool((i.get("UserData") or {}).get("Played")) for i in items}
    if film:
        done = show["status"] == "completed"
        there = played.get(item[0], False)
        agreed = jellyfin_sync._agreed_played(conn, "movie", [show["id"]])
        differs = (done and not there) or (not done and there and agreed)
        return [{**row, "level": "Film", "here": "Watched" if done else "Not watched",
                 "there": "Played" if there else "Not played", "can_update": differs,
                 "state": "different" if differs else "same",
                 "note": None if differs or done == there else
                 "Played in Jellyfin only: an old play, not taken over."}]
    mine: dict[str, list] = {}
    for e in conn.execute(
        "SELECT e.id, e.state, j.jellyfin_item_id AS item FROM episode e JOIN jellyfin_item j"
        " ON j.kind = 'episode' AND j.entity_id = e.id WHERE e.show_id = ?", (show["id"],)):
        mine.setdefault(e["item"], []).append(e)
    counts = {"watched": 0, "played": 0, "all": 0, "send": 0, "only": 0}
    for item_id, eps in mine.items():
        if item_id not in played:
            continue
        seen, there = [e["state"] == "watched" for e in eps], played[item_id]
        counts["all"] += len(eps)
        counts["watched"] += sum(seen)
        counts["played"] += len(eps) if there else 0
        if all(seen) and not there:
            counts["send"] += 1
        elif there and not all(seen):
            if not any(seen) and jellyfin_sync._agreed_played(
                    conn, "episode", [e["id"] for e in eps]):
                counts["send"] += 1
            else:
                counts["only"] += 1
    return [{**row, "here": f"{counts['watched']} of {counts['all']} watched",
             "there": f"{counts['played']} of {counts['all']} played",
             "state": "different" if counts["send"] else "same", "can_update": bool(counts["send"]),
             "note": f"{counts['only']} played in Jellyfin only (old plays are not taken over)."
             if counts["only"] else None}]


# ── the two pages ────────────────────────────────────────────────────────


def _show(conn, show_id: str):
    return conn.execute(
        "SELECT sh.id, sh.status, sh.media_shape, COALESCE(sh.display_title_override,"
        " sh.title_english, sh.title_romaji, sh.title_native, '?') AS title"
        " FROM show sh WHERE sh.id = ?", (show_id,)).fetchone()


async def for_show(conn, show_id: str, refresh: bool = False) -> list[dict]:
    show = _show(conn, show_id)
    if show is None:
        raise SyncError("no such show")
    film = show["media_shape"] == "movie"
    wrong, arr, jellyfin = await asyncio.gather(
        read_lists(refresh), (_radarr_rows if film else _sonarr_rows)(conn, show),
        _jellyfin_rows(conn, show))
    queue, open_reviews, rows = _queue(conn), _reviews(conn), []
    for level in _levels(conn, "z.show_id = ?", (show_id,)):
        rows += _rows_of(conn, level, queue, open_reviews)
    for r in rows:
        if (why := wrong.get(r["service"])) and _token(r["service"]):
            r["note"] = " ".join(filter(None, [r["note"], f"Not read now: {why}"]))
    return rows + arr + jellyfin


def _services(conn, wrong: dict, rows: list[dict]) -> list[dict]:
    cfg = config.get_current()
    runs = {r["service"]: r for r in conn.execute("SELECT * FROM sync_run")}
    health = {h["service"]: h for h in service_health.get_all(conn)}
    out = []
    for service, url, on in (
        ("anilist", "https://anilist.co/home", bool(_token("anilist"))),
        ("mal", "https://myanimelist.net/animelist", bool(_token("mal"))),
        ("sonarr", cfg.sonarr_public_url or cfg.sonarr_url,
         bool(cfg.sonarr_url and cfg.sonarr_api_key)),
        ("radarr", cfg.radarr_public_url or cfg.radarr_url,
         bool(cfg.radarr_url and cfg.radarr_api_key)),
        ("jellyfin", cfg.jellyfin_public_url or cfg.jellyfin_url,
         bool(cfg.jellyfin_url and cfg.jellyfin_api_key and cfg.jellyfin_user)),
    ):
        run, seen = runs.get(service), health.get(service) or {}
        if service in ("sonarr", "radarr"):
            ran, last_ok = seen.get("last_checked_at"), seen.get("last_success_at")
            ok, detail = seen.get("status") != "unreachable", seen.get("last_error_message")
        else:
            ran, last_ok = (run["ran_at"], run["last_ok_at"]) if run else (None, None)
            ok, detail = (bool(run["ok"]), run["detail"]) if run else (True, None)
        if on and wrong.get(service):
            ok, detail = False, wrong[service]
        mine = [r for r in rows if r["service"] == service]
        out.append({
            "service": service, "name": NAMES[service], "connected": on, "ok": ok,
            "ran_at": ran, "last_ok_at": last_ok, "detail": detail, "url": url,
            "waiting": sum(r["state"] == "waiting" for r in mine),
            "different": sum(r["state"] in ("different", "missing") for r in mine),
        })
    return out


async def _in_bites(steps) -> list[dict]:
    """The others are answered between two bites. Reading only, so it does not wait for the
    background jobs (`pieces.run` lets one at a time through)."""
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value
        await asyncio.sleep(0)


async def overview(conn, refresh: bool = False) -> dict:
    """The Reviews page: the services, and everything that differs or waits. Reads the services
    only when asked (`refresh`): opening the page shows what the last sync left."""
    wrong: dict = {}
    if refresh:
        wrong, sonarr = await asyncio.gather(read_lists(True), read_sonarr(conn, True))
        if sonarr:
            wrong["sonarr"] = sonarr
    rows = await _in_bites(list_differences(conn)) + await _in_bites(sonarr_differences(conn))
    rows.sort(key=lambda r: (r["state"] != "waiting", (r["title"] or "").lower(), r["key"]))
    return {"services": _services(conn, wrong, rows), "rows": rows}


# ── the Update button ────────────────────────────────────────────────────


def _result(ok: bool, message: str) -> dict:
    return {"ok": ok, "message": message}


def _recorded() -> dict:
    return _result(True, "Test server: nothing was sent.")


async def update_list(conn, season_id: str, service: str, client: str) -> dict:
    """Writes LCARS's status and progress of one level to one list, and waits for its answer."""
    levels = _levels(conn, "z.id = ?", (season_id,))
    rows = [r for r in (_rows_of(conn, levels[0], _queue(conn), _reviews(conn)) if levels else [])
            if r["service"] == service]
    name = NAMES[service]
    if not rows:
        raise SyncError(f"this season has no {name} entry")
    if not _can_write(service):
        raise SyncError(f"{name} is not connected on this server")
    row, level = rows[0], levels[0]
    if row["state"] == "same":
        return _result(True, f"{name} already has this.")
    if not row["can_update"]:
        raise SyncError(row["note"] or f"nothing to send to {name}")
    if not _token(service):
        return _recorded()
    before = (list_baseline.get(conn, service, list_sync.list_ids(conn, season_id)[service])
              or {}).get("written_at")
    since = util.now_utc_iso()
    review = _reviews(conn).get((season_id, service))
    if review and review["field"] == "list_entry_removed":
        reviews.resolve_choice(conn, review["id"], "re_add", client, None)
    else:
        list_queue.retry(conn, season_id, service)
        if list_sync.pushable(conn, level):
            base = list_baseline.get(conn, service, list_sync.list_ids(conn, season_id)[service])
            held = _held(conn, service, list_sync.list_ids(conn, season_id)[service], base)[0]
            status, progress, _ = _wants(conn, level, list_sync.group_levels(conn, level), held)
            list_sync.push(conn, season_id, status=status, progress=progress is not None,
                           services=(service,))
    conn.commit()
    return await _answer(conn, season_id, service, before, since)


async def _answer(conn, season_id: str, service: str, before: str | None, since: str) -> dict:
    name, until = NAMES[service], time.monotonic() + SEND_WAIT_SECONDS
    while True:
        lines = conn.execute(
            "SELECT last_error FROM list_queue WHERE season_id = ? AND service = ?",
            (season_id, service)).fetchall()
        error = next((x[0] for x in lines if x[0]), None)
        if error:
            return _result(False, f"{name} did not take it: {error}. It is tried again by itself.")
        if not lines:
            break
        if time.monotonic() > until:
            return _result(False, f"Still on its way to {name}: it goes by itself.")
        await asyncio.sleep(0.1)
    if external_writes.capturing():
        return _recorded()
    refused = conn.execute(
        "SELECT json_extract(proposed_value_chain, '$[#-1]') FROM pending_review WHERE"
        " entity_type = 'season' AND entity_id = ? AND field = ? AND resolved_at IS NULL",
        (season_id, f"{service}_push")).fetchone()
    ext = list_sync.list_ids(conn, season_id).get(service)
    after = (list_baseline.get(conn, service, ext) or {}).get("written_at") if ext else None
    if refused and (after is None or after == before or after < since):
        return _result(False, f"{name} refused it: {refused[0]}")
    return _result(True, f"{name} is up to date.")


# ── the other way: what a list holds is taken over ───────────────────────


async def follow_list(conn, season_id: str, service: str, client: str, confirmed: bool) -> dict:
    """LCARS takes one entry's status and progress over. Unconfirmed, it is tried and rolled back,
    and what would change is told (`question`)."""
    await read_lists()  # what the list holds now, not what it held at the last sync
    levels, name = _levels(conn, "z.id = ?", (season_id,)), NAMES[service]
    level = levels[0] if levels else None
    ext = list_sync.list_ids(conn, season_id).get(service) if level else None
    if ext is None or not list_sync.is_group_representative(conn, level):
        raise SyncError(f"this season has no {name} entry")
    held = _held(conn, service, ext, list_baseline.get(conn, service, ext))[0]
    if held is None:
        raise SyncError(f"{name} does not have this")
    plan = _following(conn, level, list_sync.group_levels(conn, level), held)
    if plan is None:
        return _result(True, f"Starfleet already has what {name} has.")
    conn.execute("SAVEPOINT follow_list")
    try:
        fx, unwatched = _take(conn, level, plan, held, service, ext, client)
        after = _levels(conn, "z.id = ?", (plan["covers"][-1]["id"] if plan["covers"]
                                             else season_id,))[0]
        rows = _rows_of(conn, after, {}, {})
        now = _says(after["status"], list_sync.level_progress(conn, after) if plan["eps"] else None,
                    len(plan["eps"]) or after["episode_total"])
        if not confirmed:
            return {**_result(False, ""), "danger": bool(unwatched),
                    "question": _told(level, plan, held, fx, unwatched, rows, service, now)}
    finally:
        if not confirmed:
            conn.execute("ROLLBACK TO follow_list")
        conn.execute("RELEASE follow_list")
    _spread(conn, level["show_id"], after["id"], fx, held["updated_at"])
    conn.commit()
    until = time.monotonic() + 8  # so the page read again next does not show it on its way
    while time.monotonic() < until and conn.execute(
            "SELECT 1 FROM list_queue WHERE last_error IS NULL AND season_id IN"
            " (SELECT id FROM season WHERE id = ? OR show_id = ?)",
            (after["id"], level["show_id"])).fetchone():
        await asyncio.sleep(0.1)
    return _result(True, f"Starfleet now has: {now}.")


def _take(conn, level, plan: dict, held: dict, service: str, ext: int, client: str):
    """The database part: (the engine's effects, how many watches were removed)."""
    now, source, show_id = util.now_utc_iso(), f"{service}_reconcile", level["show_id"]
    when = min(held["updated_at"] or now, now)  # they were seen by then at the latest
    fx, done = status_rules.Effects(), held["status"] == "completed"
    ids_of = list_sync.list_ids(conn, level["id"])
    for z in plan["covers"]:
        conn.execute(
            "UPDATE season SET anilist_id = ?, mal_id = ?, source = 'manual', matched = 1,"
            " manual_override = 1, episode_total = ?, updated_at = ? WHERE id = ?",
            (ids_of.get("anilist"), ids_of.get("mal"), len(plan["eps"]), now, z["id"]))
        for s, x in ids_of.items():
            conn.execute("INSERT INTO season_external_id (season_id, service, external_id,"
                         " created_at) VALUES (?, ?, ?, ?)", (z["id"], s, str(x), now))
    dates = {r[0]: r[1] for r in conn.execute(
        "SELECT id, COALESCE(air_aired_at, air_date_utc) FROM episode WHERE show_id = ?",
        (show_id,))}
    unwatched = 0
    for i, e in enumerate(plan["eps"], start=1):
        if i <= plan["target"] and e["state"] == "unwatched":
            if not done and (dates[e["id"]] or "") > now:
                continue  # not aired yet: a list may be ahead, LCARS is not (R4.8a)
            conn.execute(
                "INSERT INTO watch_event (id, show_id, season, episode, watched_at, platform,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ids.generate_id(conn, "w"), show_id, e["season"], e["episode"], when, source, now))
            conn.execute("UPDATE episode SET state = 'watched', updated_at = ? WHERE id = ?",
                         (now, e["id"]))
            fx.watched.append((e["season"], e["episode"]))
        elif i > plan["target"] and e["state"] == "watched":
            conn.execute("DELETE FROM watch_event WHERE show_id = ? AND season = ? AND episode = ?",
                         (show_id, e["season"], e["episode"]))
            conn.execute("UPDATE episode SET state = 'unwatched', updated_at = ? WHERE id = ?",
                         (now, e["id"]))
            unwatched += 1
    before = conn.execute("SELECT status FROM show WHERE id = ?", (show_id,)).fetchone()
    status = held["status"]
    if plan["status"]:
        fx.merge(status_rules.set_level_status(conn, level["id"], plan["status"], client,
                                               confirmed=True))
    for z in plan["covers"]:
        if status and z["status"] != status:
            fx.merge(status_rules.set_level_status(conn, z["id"], status, client, confirmed=True))
    if show_id:
        fx.merge(status_rules.after_episodes_changed(conn, show_id, client))
        if status == before["status"] == "dropped" and conn.execute(
                "SELECT status FROM show WHERE id = ?", (show_id,)).fetchone()[0] == "completed":
            # its last season is seen to the end: completed, and the show stays dropped (R2.13c)
            fx.merge(status_rules.set_show_status(conn, show_id, "dropped", client, confirmed=True))
    return fx, unwatched


def _told(level, plan, held, fx, unwatched: int, rows: list, service: str,
          now: str) -> str:
    name = NAMES[service]
    had = _says(level["status"], plan["count"] if plan["eps"] else None,
                len(plan["eps"]) or level["episode_total"])
    out = [f"Starfleet has: {had}", f"It becomes: {now}"]
    if plan["covers"]:
        numbers = [z["season_number"] for z in plan["covers"]]
        which = (f"season {numbers[0]} is" if len(numbers) == 1 else
                 f"seasons {', '.join(map(str, numbers[:-1]))} and {numbers[-1]} are")
        out.append(f"The {name} entry has {len(plan['eps'])} episodes, more than this season:"
                   f" {which} linked to it too, and {held['status'] or 'followed'}.")
    if fx.watched:
        n = len(fx.watched)
        out.append(f"{n} episode{'s are' if n > 1 else ' is'} marked watched.")
    if unwatched:
        out.append(f"{unwatched} episode{'s are' if unwatched > 1 else ' is'} marked not watched:"
                   " when you watched them is forgotten.")
    final = next((new for z, _old, new in reversed(fx.seasons) if z == level["id"]), None)
    if final == "completed" and held["status"] != "completed":
        out.append("Every episode is then watched, so the season becomes completed,"
                   f" on {name} too.")
    others = [NAMES[r["service"]] for r in rows
              if r["service"] != service and r["state"] == "different"]
    if others:
        out.append(f"{' and '.join(others)} is updated to the same.")
    return "\n".join(out)


def _spread(conn, show_id: str | None, season_id: str, fx, at: str | None) -> None:
    """What was taken over reaches the lists and Sonarr, like any change made here."""
    from lcars import resolvers

    resolvers._apply_status_effects(conn, show_id, fx, push=False, at=at)
    for changed, old, new in fx.seasons:
        if new == "skipped":
            list_sync.delete_if_auto_skipped(conn, changed, old)
        else:
            list_sync.push(conn, changed, progress=False)
    if show_id:
        list_sync.push_progress_for_show(conn, show_id)
    sonarr_sync.apply(conn, fx.seasons)


async def update_sonarr(conn, show_id: str) -> dict:
    """Sonarr's monitoring of every season of the show as its status says. Nothing is searched."""
    cfg, tvdb = config.get_current(), _tvdb_id(conn, show_id)
    if not (cfg.sonarr_url and cfg.sonarr_api_key and tvdb):
        raise SyncError("this show has no link to Sonarr")
    wanted = sonarr_sync.wanted(conn, show_id)
    try:
        if external_writes.capturing():  # recorded in the database: not from a thread
            changed = sonarr_sync.resync(cfg, tvdb, wanted)
        else:
            changed = await asyncio.to_thread(sonarr_sync.resync, cfg, tvdb, wanted)
    except sonarr_client.SonarrError as e:
        service_health.record_failure(conn, "sonarr", str(e))
        conn.commit()
        return _result(False, str(e))
    service_health.record_success(conn, "sonarr")
    conn.commit()
    _sonarr.clear()  # read again by the next look
    if external_writes.capturing() and changed:
        return _recorded()
    if not changed:
        return _result(True, "Sonarr already has this.")
    return _result(True, "Sonarr's monitoring is set for season "
                   + ", ".join(map(str, changed)) + ".")


async def update_jellyfin(conn, show_id: str) -> dict:
    done = await pieces.run(conn, "Jellyfin, one show",
                            jellyfin_sync.run_steps(conn, dry_run=False, show_id=show_id))
    if not done["configured"]:
        raise SyncError("Jellyfin is not connected on this server")
    if done["failed"]:
        return _result(False, "Jellyfin did not answer.")
    if external_writes.capturing():
        return _recorded()
    parts = [f"{n} {what}" for n, what in (
        (done["marked_played"] + done["movies_marked"], "marked in Jellyfin"),
        (done["marked_unplayed"], "un-marked in Jellyfin"),
        (done["imported"], "recent Jellyfin plays added to Starfleet")) if n]
    return _result(True, (", ".join(parts) + ".") if parts else "Jellyfin already has this.")
