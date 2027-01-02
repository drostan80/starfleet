"""Where an episode's intro and outro are, from AniSkip (user 2027-01-02). The mpv helper asks when
it plays an episode, and offers to skip them on a key.

AniSkip counts as MAL does: a MAL entry and the episode's number in it, so a season in parts is
asked by its part. Its times were measured on one file: another release of the same episode may have
a cold open or sponsor card more. It answers for files up to about 20 s longer or shorter; only
those within SAME_LENGTH are used. Its "mixed" ones (credits over the story) are left out.
"""

import json
import logging

import httpx

from lcars import util

log = logging.getLogger(__name__)

URL = "https://api.aniskip.com/v2/skip-times"
SAME_LENGTH = 5.0
LONGEST = 300.0  # an intro or outro longer than this is a mistake
KNOWN_DAYS, UNKNOWN_DAYS = 30, 1  # asked again after; a new episode's times come in its first days
KINDS = {"op": "INTRO", "ed": "OUTRO"}


def list_entry(conn, ep):
    """The season row holding the AniList / MAL entry this very episode belongs to: its part (or
    special) when one holds its number, else its season. None when neither has one."""
    row = None
    if ep["absolute_number"] is not None:
        row = conn.execute(
            "SELECT z.* FROM season z JOIN season_span s ON s.season_id = z.id"
            " WHERE z.show_id = ? AND z.kind IN ('part', 'special')"
            " AND ? BETWEEN s.abs_from AND s.abs_to"
            " AND (z.anilist_id IS NOT NULL OR z.mal_id IS NOT NULL)"
            " ORDER BY s.abs_to - s.abs_from LIMIT 1",
            (ep["show_id"], ep["absolute_number"])).fetchone()
    if row is None and ep["season_id"] is not None:
        row = conn.execute("SELECT * FROM season WHERE id = ?", (ep["season_id"],)).fetchone()
    return row if row and (row["anilist_id"] or row["mal_id"]) else None


def mal_episode(conn, show_id: str, season: int | None, episode: int | None):
    """(MAL entry, the episode's number in it), or None when it is not certain. Without an
    episode: a film."""
    if episode is None:
        row = conn.execute("SELECT external_id FROM show_external_id x JOIN show s"
                           " ON s.id = x.show_id WHERE s.id = ? AND x.service = 'mal'"
                           " AND s.media_shape = 'movie'", (show_id,)).fetchone()
        return (int(row[0]), 1) if row else None
    ep = conn.execute("SELECT * FROM episode WHERE show_id = ? AND season = ? AND episode = ?",
                      (show_id, season, episode)).fetchone()
    entry = list_entry(conn, ep) if ep else None
    if entry is None or not entry["mal_id"]:
        return None
    if entry["kind"] == "tvdb_season":
        where, args = "", ()
    else:
        where = (" AND EXISTS (SELECT 1 FROM season_span s WHERE s.season_id = ?"
                 " AND absolute_number BETWEEN s.abs_from AND s.abs_to)")
        args = (entry["id"],)
    numbers = [r[0] for r in conn.execute(
        "SELECT episode FROM episode WHERE show_id = ? AND season = ? AND kind = ?" + where
        + " ORDER BY episode", (show_id, season, ep["kind"], *args))]
    if episode not in numbers:
        return None
    place = numbers.index(episode) + 1
    if episode - numbers[0] + 1 != place:
        return None  # one is missing before it
    if entry["episode_total"] and place > entry["episode_total"]:
        return None  # the entry ends before it: it is another's
    return entry["mal_id"], place


def read(answer: dict, length: float) -> list[dict]:
    """AniSkip's answer → [{kind, start, end}] that fit a file of `length` seconds."""
    out = {}
    for r in answer.get("results") or []:
        kind = KINDS.get(r.get("skipType"))
        try:
            start, end = float(r["interval"]["startTime"]), float(r["interval"]["endTime"])
            theirs = float(r["episodeLength"])
        except (KeyError, TypeError, ValueError):
            continue
        if (kind and abs(theirs - length) <= SAME_LENGTH and 0 <= start < length
                and 5 <= end - start <= LONGEST):
            out.setdefault(kind, {"kind": kind, "start": start, "end": min(end, length)})
    return sorted(out.values(), key=lambda t: t["start"])


async def times(conn, show_id: str, season: int | None, episode: int | None, length: float,
                client: httpx.AsyncClient | None = None) -> list[dict]:
    found = mal_episode(conn, show_id, season, episode) if 60 <= length <= 6 * 3600 else None
    if found is None:
        return []
    key = (*found, round(length))
    row = conn.execute("SELECT times, asked_at FROM skip_time"
                       " WHERE mal_id = ? AND episode = ? AND length = ?", key).fetchone()
    if row:
        known = json.loads(row["times"])
        if row["asked_at"] > util.utc_iso_offset(-(KNOWN_DAYS if known else UNKNOWN_DAYS)):
            return known
    mine = client is None
    client = client or httpx.AsyncClient(timeout=8.0)
    try:
        r = await client.get(f"{URL}/{key[0]}/{key[1]}",
                             params={"types": ["op", "ed"], "episodeLength": key[2]})
        if r.status_code not in (200, 404):  # 404: it knows none
            raise httpx.HTTPError(f"HTTP {r.status_code}")
        new = read(r.json(), length) if r.status_code == 200 else []
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        log.warning("skip times: no answer for MAL %s episode %s: %s", key[0], key[1], e)
        return json.loads(row["times"]) if row else []
    finally:
        if mine:
            await client.aclose()
    conn.execute("INSERT OR REPLACE INTO skip_time (mal_id, episode, length, times, asked_at)"
                 " VALUES (?, ?, ?, ?, ?)", (*key, json.dumps(new), util.now_utc_iso()))
    conn.commit()
    return new
