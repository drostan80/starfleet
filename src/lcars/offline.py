"""What a phone or tablet keeps with its downloads (`Query.downloadDetails`, 2027-01-01): length,
year, genres, synopsis, and what the offline page needs to know that a season is finished and which
score it has. The app stores each entry as it comes and hands it to its offline page, so a new
field here needs no new app."""

import html
import logging
import re
import time

from lcars import config, list_page, metadata, score_ask, show_facts, status_rules, tmdb_client

log = logging.getLogger(__name__)

ASK_AGAIN = 86400
_asked: dict[str, float] = {}  # shows no source has a synopsis for, until the next restart


def plain(text: str | None) -> str | None:
    """A synopsis without its HTML (as plain-text.js)."""
    text = re.sub(r"<br\s*/?>\n?", "\n", (text or "").replace("\r", ""), flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    text = html.unescape(re.sub(r"</?[a-z][^<>]*>", "", text, flags=re.I))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip() or None


def details(conn, ids: list[str]) -> dict:
    """{id: facts}, for episode ids, and show ids for films; one LCARS does not have is left out."""
    shows, out = {}, {}
    for wanted in dict.fromkeys(ids):
        ep = conn.execute("SELECT * FROM episode WHERE id = ?", (wanted,)).fetchone()
        show = conn.execute("SELECT * FROM show WHERE id = ?",
                            (ep["show_id"] if ep else wanted,)).fetchone()
        if show is None:
            continue
        if show["id"] not in shows:
            shows[show["id"]] = _show(conn, show)
        out[wanted] = {**shows[show["id"]], **_target(conn, show, ep),
                       "mins": (ep and ep["runtime_minutes"]) or shows[show["id"]]["usual"]}
    return out


def _show(conn, show) -> dict:
    film = show["media_shape"] == "movie"
    first = show["release_date"] if film else conn.execute(
        "SELECT MIN(air_date_utc) FROM episode WHERE show_id = ? AND season > 0",
        (show["id"],)).fetchone()[0]
    return {"show": show["id"], "title": list_page.title_of(show), "film": film,
            "year": int(first[:4]) if first else None, "genres": list_page.genres_of(show),
            "usual": show_facts.usual_minutes(conn, show["id"]),
            "synopsis": plain(show["synopsis"]),
            "ask": not show["synopsis"] and _asked.get(show["id"], 0) < time.time() - ASK_AGAIN}


def _target(conn, show, ep) -> dict:
    """What gets the score once it is finished, and the episodes still to watch until then.
    `left` None: LCARS cannot tell yet when this season is complete (R2.15a), or a special."""
    if show["media_shape"] == "movie":
        return {"target": show["id"], "asShow": True, "score": show["score"], "left": []}
    z = ep and ep["season"] and conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND kind = 'tvdb_season' AND season_number = ?",
        (show["id"], ep["season"])).fetchone()
    if not z:
        return {"target": None, "asShow": False, "score": None, "left": None}
    eps = conn.execute("SELECT id, state FROM episode WHERE show_id = ? AND season = ?"
                       " AND kind = 'regular'", (show["id"], ep["season"])).fetchall()
    sure = status_rules.episode_count_confirmed(conn, z, len(eps))
    seasons = conn.execute(f"SELECT {score_ask._SEASONS} FROM show s WHERE s.id = ?",
                           (show["id"],)).fetchone()[0]
    as_show = score_ask.scored_as_show(z["score"], show["score"], seasons)
    return {"target": z["id"], "asShow": as_show, "score": show["score"] if as_show else z["score"],
            "left": [e["id"] for e in eps if e["state"] != "watched"] if sure else None}


def synopsis_steps(conn, show_ids: list[str]):
    """Looks up the synopsis of the shows without one (pieces.py), each at most once a day."""
    filled = 0
    for sid in dict.fromkeys(show_ids):
        yield "a show"
        show = conn.execute("SELECT * FROM show WHERE id = ?", (sid,)).fetchone()
        if show is None or show["synopsis"] or _asked.get(sid, 0) > time.time() - ASK_AGAIN:
            continue
        if show["media_shape"] == "movie":
            _film_synopsis(conn, sid)
        else:
            metadata.fetch_episode_synopses(conn, sid)
        if conn.execute("SELECT synopsis FROM show WHERE id = ?", (sid,)).fetchone()[0]:
            filled += 1
        else:
            _asked[sid] = time.time()
    return filled


def _film_synopsis(conn, sid: str) -> None:
    key, tmdb = config.get_current().tmdb_api_key, metadata._external_id(conn, sid, "tmdb")
    if not key or not tmdb:
        return
    try:
        with tmdb_client.TmdbClient(key) as client:
            text = ((client.details(int(tmdb), movie=True) or {}).get("overview") or "").strip()
    except tmdb_client.TmdbError as e:
        log.warning("no synopsis for %s: %s", sid, e)
        return
    if text:
        conn.execute("UPDATE show SET synopsis = ? WHERE id = ? AND synopsis IS NULL", (text, sid))
