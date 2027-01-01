"""Changes waiting to be sent to AniList and MAL.

A watch, a score or a status is saved at once, together with a line here saying what the lists
still have to be told; a failed change takes its lines back with it. One task sends them, in order,
with the network part in a thread, so nobody waits for AniList (2.1 s between two calls) and an
outage only delays a change. A line names *what* changed, not the value: what is sent is what LCARS
says at that moment. The lines of one season and service go out as one call.

Only the running server queues. Scripts, the command line and the background comparisons with the
lists (`direct`) send at once, as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import logging

from lcars import (
    anilist_client,
    config,
    external_writes,
    list_baseline,
    list_sync,
    mal_client,
    pending_review,
    util,
)

log = logging.getLogger("lcars.list_queue")

SETTLE_SECONDS = 0.5  # what belongs together (status, progress, dates) is queued together
RETRY_MINUTES = (1, 2, 5, 15, 30)  # then every 30 minutes

_wake: asyncio.Event | None = None  # set while the sending task runs
_direct: contextvars.ContextVar[bool] = contextvars.ContextVar("list_direct", default=False)


@contextlib.contextmanager
def direct():
    """For the comparisons with the lists: they write now, and compare what they wrote."""
    token = _direct.set(True)
    try:
        yield
    finally:
        _direct.reset(token)


def defer(conn, season_id: str, service: str, what: str, value=None) -> bool:
    """Queues one change; False when it must be sent now. Joins the caller's transaction."""
    if _wake is None or _direct.get():
        return False
    conn.execute(
        "INSERT INTO list_queue (season_id, service, what, value, queued_at)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (season_id, service, what) DO UPDATE SET value = excluded.value,"
        " rev = rev + 1, tries = 0, next_try_at = NULL, last_error = NULL",
        (season_id, service, what, None if value is None else str(value), util.now_utc_iso()),
    )
    _wake.set()
    return True


def retry(conn, season_id: str, service: str) -> None:
    """What waits for this season goes now, not at its next try."""
    conn.execute("UPDATE list_queue SET next_try_at = NULL, last_error = NULL WHERE season_id = ?"
                 " AND service = ?", (season_id, service))
    if _wake is not None:
        _wake.set()


def is_waiting(conn, season_id: str, service: str, what: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM list_queue WHERE season_id = ? AND service = ? AND what = ?",
        (season_id, service, what)).fetchone() is not None


# ── sending ─────────────────────────────────────────────────────────────


@contextlib.asynccontextmanager
async def running(conn):
    """The sending task, for as long as the server runs."""
    global _wake
    _wake = asyncio.Event()
    task = asyncio.create_task(_loop(conn))
    try:
        yield
    finally:
        _wake = None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _loop(conn) -> None:
    while True:
        wake = _wake
        if wake is None:
            return
        wake.clear()
        try:
            await asyncio.sleep(SETTLE_SECONDS)
            while conn.in_transaction:  # somebody's change is not saved (or taken back) yet
                await asyncio.sleep(0.1)
            while (due := _next(conn)) is not None:
                await send(conn, *due)
        except Exception:
            log.exception("sending to the lists failed")
            if conn.in_transaction:
                conn.rollback()
            await asyncio.sleep(60)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), 30)


def _next(conn):
    row = conn.execute(
        "SELECT season_id, service FROM list_queue WHERE next_try_at IS NULL OR next_try_at <= ?"
        " ORDER BY id LIMIT 1", (util.now_utc_iso(),)).fetchone()
    return tuple(row) if row else None


async def _call(function, *args, **kwargs):
    """One call to a list: in a thread, except when it is only recorded (that uses the database)."""
    if external_writes.capturing():
        return function(*args, **kwargs)
    return await asyncio.to_thread(function, *args, **kwargs)


async def send(conn, season_id: str, service: str) -> None:
    """Sends everything waiting for one season and service."""
    rows = conn.execute("SELECT * FROM list_queue WHERE season_id = ? AND service = ?",
                        (season_id, service)).fetchall()
    try:
        await _send(conn, season_id, service, {r["what"]: r["value"] for r in rows})
    except (anilist_client.AniListError, mal_client.MALError) as e:
        if pending_review.is_transient_error(e):
            _later(conn, service, rows, str(e))
            return
        pending_review.open_or_extend(conn, "season", season_id, f"{service}_push", service, None,
                                      str(e))
    except Exception as e:  # never seen: keep the change, and the queue going
        log.exception("%s: could not send season %s", service, season_id)
        if conn.in_transaction:
            conn.rollback()
        _later(conn, service, rows, f"{type(e).__name__}: {e}", all_of_it=False)
        return
    for r in rows:  # changed again meanwhile: that one still has to go
        conn.execute("DELETE FROM list_queue WHERE id = ? AND rev = ?", (r["id"], r["rev"]))
    conn.commit()


def _later(conn, service: str, rows, error: str, all_of_it: bool = True) -> None:
    tries = max(r["tries"] for r in rows)
    at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
        minutes=RETRY_MINUTES[min(tries, len(RETRY_MINUTES) - 1)])
    when = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = [r["id"] for r in rows]
    marks = ",".join("?" for _ in ids)
    conn.execute(f"UPDATE list_queue SET tries = tries + 1, next_try_at = ?, last_error = ?"
                 f" WHERE id IN ({marks})", (when, error, *ids))
    if all_of_it:  # the service is away: the others wait too, instead of failing one by one
        conn.execute("UPDATE list_queue SET next_try_at = ?, last_error = ?"
                     " WHERE service = ? AND next_try_at IS NULL", (when, error, service))
    conn.commit()
    log.info("%s: %s — trying again at %s", service, error, when)


async def _send(conn, season_id: str, service: str, what: dict) -> None:
    cfg = config.get_current()
    token = cfg.anilist_access_token if service == "anilist" else cfg.mal_access_token
    season = conn.execute("SELECT * FROM season WHERE id = ?", (season_id,)).fetchone()
    ext = list_sync.list_ids(conn, season_id).get(service)
    if season is None or ext is None or not token:
        return
    if season["status"] == "skipped":
        if "delete" in what:
            await _delete(conn, service, token, ext)
        return
    if not list_sync.pushable(conn, season):
        return
    count = list_sync.level_progress(conn, season) if "progress" in what else None
    fields = await _fields(conn, cfg, season, service, ext, what, count)
    if not fields:
        return
    await _save(conn, service, token, ext, fields)
    if count is None or external_writes.capturing():
        return
    # R4.10: what the list holds now is compared with what LCARS says (list_sync._read_back)
    season = conn.execute("SELECT * FROM season WHERE id = ?", (season_id,)).fetchone()
    if season is None:
        return
    check_status = not list_sync.is_shared_entry(conn, season)
    if check_status and (wanted := list_sync.moved_status(conn, season, service, ext)):
        await _save(conn, service, token, ext, {"status": wanted})
    if count == list_sync.level_progress(conn, season):  # else a later change is on its way
        list_sync.review_differences(conn, season, service, ext, count, check_status)


async def _fields(conn, cfg, season, service: str, ext: int, what: dict, count) -> dict:
    show = conn.execute("SELECT score FROM show WHERE id = ?", (season["show_id"],)).fetchone()
    score = season["score"] if season["score"] is not None else show["score"] if show else None
    fields: dict = {}
    if service == "anilist":
        if "status" in what and season["status"] in list_sync.STATUS_TO_ANILIST:
            fields["status"] = list_sync.STATUS_TO_ANILIST[season["status"]]
        if count is not None:
            fields["progress"] = count
        if "score" in what and score is not None:
            fields["score"] = score * 5
        for date in ("started_at", "completed_at"):
            if what.get(date):
                fields[date] = what[date]
        if what.get("repeat"):
            fields.update(status="REPEATING", repeat=int(what["repeat"]))
        return fields
    if "status" in what and season["status"] in list_sync.STATUS_TO_MAL:
        fields["status"] = list_sync.STATUS_TO_MAL[season["status"]]
        if season["status"] == "completed" and not count and cfg.mal_client_id:
            # MAL does not fill the progress on completion, and its entry has its own count
            try:
                details = await asyncio.to_thread(
                    mal_client.fetch_anime_details, ext, cfg.mal_client_id)
                if (details or {}).get("num_episodes"):
                    fields["num_watched_episodes"] = details["num_episodes"]
            except mal_client.MALError:
                pass
    if count is not None and "num_watched_episodes" not in fields:
        fields["num_watched_episodes"] = count
    if "score" in what and score is not None:
        fields["score"] = round(score / 2)
    for date, name in mal_client.DATE_FIELDS.items():
        if what.get(date):
            fields[name] = what[date]
    return fields


async def _save(conn, service: str, token: str, ext: int, fields: dict) -> None:
    if service == "anilist":
        saved = await _call(anilist_client.save_media_list_entry, token, ext, **fields)
        list_baseline.note_anilist(conn, ext, fields, saved or {})
    else:
        saved = await _call(mal_client.update_my_list_status, token, ext, **fields)
        list_baseline.note_mal(conn, ext, fields, saved or {})
        for name in mal_client.DATE_FIELDS.values():
            if name in fields and saved and saved.get(name) != fields[name]:
                log.warning("mal: %s of %s is %s, sent %s", name, ext, saved.get(name),
                            fields[name])
    conn.commit()


async def _delete(conn, service: str, token: str, ext: int) -> None:
    if service == "anilist":
        entry = await asyncio.to_thread(anilist_client.fetch_my_list_entry_id, token, ext)
        if entry is not None:
            await _call(anilist_client.delete_media_list_entry, token, entry, anilist_id=ext)
    else:
        await _call(mal_client.delete_my_list_status, token, ext)
    if not external_writes.capturing():
        conn.execute("DELETE FROM list_baseline WHERE service = ? AND external_id = ?",
                     (service, ext))
    conn.commit()


# ── what is waiting, for the pages ──────────────────────────────────────


def waiting(conn) -> list[dict]:
    """One line per season still to be sent, oldest first."""
    rows = conn.execute(
        "SELECT q.season_id, s.show_id, s.season_number, s.label,"
        " COALESCE(sh.display_title_override, sh.title_english, sh.title_romaji, sh.title_native,"
        "          s.label, '?') AS title,"
        " GROUP_CONCAT(DISTINCT q.service) AS services, GROUP_CONCAT(DISTINCT q.what) AS what,"
        " MIN(q.queued_at) AS since, MAX(q.tries) AS tries, MAX(q.last_error) AS error"
        " FROM list_queue q JOIN season s ON s.id = q.season_id LEFT JOIN show sh"
        " ON sh.id = s.show_id GROUP BY q.season_id ORDER BY MIN(q.id)").fetchall()
    return [{**dict(r), "services": r["services"].split(","), "what": r["what"].split(",")}
            for r in rows]
