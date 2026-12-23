"""Taking a wrongly added show, film or individual season out for good (user 2026-12-23).

Order: Sonarr/Radarr, then the online lists, then LCARS's own rows. The hourly reconcile adds back
whatever Sonarr or Radarr still holds, so a removed show always leaves them too (its files only
when asked). Any failure stops before LCARS's rows are touched, and trying again is safe.

What somebody else uses stays: a series another LCARS show has the same TVDB id as, and a list
entry another season holds (a wrong page often carries the AniList id of the right one). Entries
LCARS does not mirror (skipped, mirroring off, an untracked show) are never touched.
"""

import logging

from lcars import anilist_client, config, list_sync, mal_client, radarr_client, sonarr_client

logger = logging.getLogger(__name__)


CONFIRM_WORD = "DELETE"


class RemovalError(Exception):
    pass


def _require_word(confirm: str | None) -> None:
    """User 2026-12-23: a deletion must never be a mistake. Checked here, not only on the page."""
    if confirm != CONFIRM_WORD:
        raise RemovalError(f"Nothing was removed: type {CONFIRM_WORD} to confirm.")


def _title(show) -> str:
    return show["display_title_override"] or show[f"title_{show['primary_title']}"]


def _show(conn, show_id: str):
    row = conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone()
    if row is None:
        raise RemovalError(f"no such show: {show_id}")
    return row


def _individual_season(conn, season_id: str):
    row = conn.execute("SELECT * FROM season WHERE id = ? AND kind = 'individual_season'",
                       (season_id,)).fetchone()
    if row is None:
        raise RemovalError(f"no such individual season: {season_id}")
    return row


# ── What it touches elsewhere ────────────────────────────────────────────────


def _arr_id(conn, show) -> tuple[str, str] | None:
    """(service, its id for this show), or None: not configured, or no id."""
    cfg = config.get_current()
    movie = show["media_shape"] == "movie"
    if not ((cfg.radarr_url and cfg.radarr_api_key) if movie
            else (cfg.sonarr_url and cfg.sonarr_api_key)):
        return None
    row = conn.execute(
        "SELECT external_id FROM show_external_id WHERE show_id = ? AND service = ?",
        (show["id"], "tmdb" if movie else "tvdb")).fetchone()
    return ("radarr" if movie else "sonarr", row[0]) if row else None


def _arr_shared_with(conn, show) -> str | None:
    other = conn.execute(
        "SELECT o.* FROM show_external_id mine JOIN show_external_id x"
        " ON x.service = mine.service AND x.external_id = mine.external_id"
        " AND x.show_id <> mine.show_id JOIN show o ON o.id = x.show_id"
        " WHERE mine.show_id = ? AND mine.service = ? AND o.media_shape = ? LIMIT 1",
        (show["id"], "tmdb" if show["media_shape"] == "movie" else "tvdb", show["media_shape"]),
    ).fetchone()
    return _title(other) if other else None


def _arr_client(service: str):
    cfg = config.get_current()
    if service == "radarr":
        return radarr_client.RadarrClient(cfg.radarr_url, cfg.radarr_api_key)
    return sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key)


def _arr_entry(client, service: str, external_id: str) -> dict | None:
    if service == "radarr":
        return client.movie_by_tmdb_id(int(external_id))
    return client.series_by_tvdb_id(int(external_id))


def _list_entries(conn, seasons) -> list[dict]:
    """The AniList / MAL entries these seasons are mirrored to, each with who else uses it."""
    mine = {s["id"] for s in seasons}
    found: dict[tuple[str, int], dict] = {}
    for s in seasons:
        if not s["list_sync"] or not list_sync.pushable(conn, s):
            continue
        for service, ext in list_sync.list_ids(conn, s["id"]).items():
            found.setdefault((service, ext), {"service": service, "id": ext, "shared_with": None})
    for (service, ext), entry in found.items():
        for other in conn.execute(
            f"SELECT z.id, z.label, z.show_id FROM season z WHERE z.{service}_id = ? OR z.id IN"
            " (SELECT season_id FROM season_external_id WHERE service = ? AND external_id = ?)",
            (ext, service, str(ext)),
        ):
            if other["id"] not in mine:
                entry["shared_with"] = (_title(_show(conn, other["show_id"]))
                                        if other["show_id"] else other["label"] or "another season")
                break
    return list(found.values())


def _seasons(conn, show_id: str):
    return conn.execute("SELECT * FROM season WHERE show_id = ?", (show_id,)).fetchall()


def _watches(conn, show_id: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM watch_event WHERE show_id = ?",
                        (show_id,)).fetchone()[0]


def _used(row) -> bool:
    return row["status"] not in (None, "planned", "skipped") or row["score"] is not None


def _in_use(conn, show) -> bool:
    """You did something with it (watched, started, finished or scored it): not just a wrong add."""
    return (_used(show) or _watches(conn, show["id"]) > 0
            or any(_used(s) for s in _seasons(conn, show["id"])))


# ── Asking first ─────────────────────────────────────────────────────────────


def preview(conn, show_id: str | None = None, season_id: str | None = None) -> dict:
    """What a removal would do. Reads only."""
    out = {"title": "", "watches": 0, "in_use": False, "arr": None, "arr_title": None,
           "files": 0, "bytes": 0, "arr_shared_with": None, "arr_error": None, "lists": []}
    if season_id is not None:
        season = _individual_season(conn, season_id)
        return {**out, "title": season["label"] or f"AniList {season['anilist_id'] or '?'}",
                "in_use": _used(season),
                "lists": _list_entries(conn, [season])}
    if show_id is None:
        raise RemovalError("a show or an individual season is needed")
    show = _show(conn, show_id)
    out |= {"title": _title(show), "watches": _watches(conn, show_id),
            "in_use": _in_use(conn, show),
            "lists": _list_entries(conn, _seasons(conn, show_id))}
    held = _arr_id(conn, show)
    if held is None:
        return out
    service, external_id = held
    try:
        with _arr_client(service) as client:
            entry = _arr_entry(client, service, external_id)
    except (sonarr_client.SonarrError, radarr_client.RadarrError) as e:
        return {**out, "arr": service, "arr_error": str(e)}
    if entry is None:
        return out
    stats = entry.get("statistics") or {}
    return {**out, "arr": service, "arr_title": entry.get("title"),
            "files": int(entry.get("hasFile") or 0) if service == "radarr"
            else int(stats.get("episodeFileCount") or 0),
            "bytes": int(entry.get("sizeOnDisk") or stats.get("sizeOnDisk") or 0),
            "arr_shared_with": _arr_shared_with(conn, show)}


# ── Doing it ─────────────────────────────────────────────────────────────────


def _remove_from_arr(conn, show, delete_files: bool) -> None:
    held = _arr_id(conn, show)
    if held is None or _arr_shared_with(conn, show):
        return
    service, external_id = held
    try:
        with _arr_client(service) as client:
            entry = _arr_entry(client, service, external_id)
            if entry is None:
                return
            remove = client.delete_movie if service == "radarr" else client.delete_series
            remove(entry["id"], delete_files=delete_files)
    except (sonarr_client.SonarrError, radarr_client.RadarrError) as e:
        raise RemovalError(f"Nothing was removed from Starfleet: {e}") from e


def _remove_from_lists(entries: list[dict]) -> None:
    cfg = config.get_current()
    try:
        for e in entries:
            if e["shared_with"]:
                continue
            if e["service"] == "mal" and cfg.mal_access_token:
                mal_client.delete_my_list_status(cfg.mal_access_token, e["id"])
            elif e["service"] == "anilist" and cfg.anilist_access_token:
                entry_id = anilist_client.fetch_my_list_entry_id(cfg.anilist_access_token, e["id"])
                if entry_id is not None:
                    anilist_client.delete_media_list_entry(cfg.anilist_access_token, entry_id,
                                                           anilist_id=e["id"])
    except (anilist_client.AniListError, mal_client.MALError) as err:
        raise RemovalError(f"It is still in Starfleet: a list entry could not be removed ({err})."
                           " Try again.") from err


def _forget_baselines(conn, entries: list[dict]) -> None:
    for e in entries:
        if not e["shared_with"]:
            conn.execute("DELETE FROM list_baseline WHERE service = ? AND external_id = ?",
                         (e["service"], e["id"]))


def _purge_children(conn, parent: str, where: str, args: tuple) -> None:
    """Delete every row pointing at these `parent` rows, whatever table it is in: read from the
    database itself, so a table added later is not forgotten."""
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        if table in ("show", "season", "episode"):
            continue  # removed by their own statement
        for fk in conn.execute(f'PRAGMA foreign_key_list("{table}")').fetchall():
            if fk["table"] != parent or fk["to"] not in (None, "id"):
                continue
            mine = f'"{fk["from"]}" IN (SELECT id FROM {parent} WHERE {where})'
            if (table, fk["from"]) == ("episode_movie_link", "movie_show_id"):
                # another show's episode: it only loses the link to this film
                conn.execute(f"UPDATE {table} SET movie_show_id = NULL WHERE {mine}", args)
            else:
                conn.execute(f'DELETE FROM "{table}" WHERE {mine}', args)


def purge_show(conn, show_id: str) -> None:
    """Every local row of a show. The caller commits."""
    one = (show_id,)
    for kind in ("episode", "season"):
        conn.execute(f"DELETE FROM pending_review WHERE entity_type = '{kind}' AND entity_id IN"
                     f" (SELECT id FROM {kind} WHERE show_id = ?)", one)
    conn.execute("DELETE FROM pending_review WHERE show_id = ?"
                 " OR (entity_type = 'show' AND entity_id = ?)", (show_id, show_id))
    for table, kind in (("jellyfin_item", "kind"), ("jellyfin_watch_sync", "entity_kind")):
        conn.execute(f"DELETE FROM {table} WHERE entity_id = ? OR ({kind} = 'episode'"
                     " AND entity_id IN (SELECT id FROM episode WHERE show_id = ?))",
                     (show_id, show_id))
    conn.execute("DELETE FROM watch_event WHERE show_id = ?", one)
    _purge_children(conn, "episode", "show_id = ?", one)
    conn.execute("DELETE FROM episode WHERE show_id = ?", one)
    _purge_children(conn, "season", "show_id = ?", one)
    conn.execute("DELETE FROM season WHERE show_id = ?", one)
    _purge_children(conn, "show", "id = ?", one)
    conn.execute("DELETE FROM show WHERE id = ?", one)


def remove_show(conn, show_id: str, *, confirm: str | None, from_lists: bool,
                delete_files: bool = False, typed_title: str | None = None) -> None:
    _require_word(confirm)
    show = _show(conn, show_id)
    title = _title(show)
    if (delete_files or _in_use(conn, show)) and (typed_title or "").strip() != title.strip():
        raise RemovalError("The title you typed does not match.")
    entries = _list_entries(conn, _seasons(conn, show_id))
    _remove_from_arr(conn, show, delete_files)
    if from_lists:
        _remove_from_lists(entries)
    try:
        purge_show(conn, show_id)
        _forget_baselines(conn, entries)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    logger.info("removed show %s %r (files: %s, lists: %s)", show_id, title, delete_files,
                from_lists)


def remove_individual_season(conn, season_id: str, *, confirm: str | None,
                             from_lists: bool) -> None:
    _require_word(confirm)
    season = _individual_season(conn, season_id)
    entries = _list_entries(conn, [season])
    if from_lists:
        _remove_from_lists(entries)
    try:
        conn.execute("DELETE FROM pending_review WHERE entity_type = 'season' AND entity_id = ?",
                     (season_id,))
        _purge_children(conn, "season", "id = ?", (season_id,))
        conn.execute("DELETE FROM season WHERE id = ?", (season_id,))
        _forget_baselines(conn, entries)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    logger.info("removed individual season %s %r (lists: %s)", season_id, season["label"],
                from_lists)
