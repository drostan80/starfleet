"""The real places of a show or film (user 2027-01-01).

Anime: Anitabi, the spots fans found, by episode and second, with a picture (CC BY-NC-SA 4.0; each
names its origin, to be shown and linked beside it). It knows a title by its Bangumi id, which
bangumi-data gives from the AniList or MAL id. Films and TV: Wikidata's filming locations (P915),
for the title as a whole. Where a story is set (P840) is left out: it holds Tatooine and the Moon.

"Seen": the place's episode is watched. Anitabi counts episodes as AniList does, within the entry.
A place without an episode is seen when the whole entry is; a filming place once anything of the
show is, since nobody says which episode it was for.
"""

import json
import logging
import re
import time
from functools import partial
from pathlib import Path

import httpx

from lcars import content_badges, list_page, util

log = logging.getLogger(__name__)

BANGUMI_URL = "https://unpkg.com/bangumi-data@0.3/dist/data.json"
BANGUMI_CACHE = Path.home() / ".local" / "share" / "starfleet" / "lcars" / "bangumi-ids.json"
ANITABI = "https://api.anitabi.cn/bangumi/{}/points/detail"
PICTURES = "https://image.anitabi.cn/"
SPARQL = "https://query.wikidata.org/sparql"
HEADERS = {"User-Agent": "media-library/1.0"}
WEEK = 7 * 86400
BATCH = 25  # an hour: about 40 quick requests and it refuses for a while
AGAIN_DAYS = 28
OLD_DAYS, OLD_BATCH = 182, 2  # finished shows with no places: again after; how many an hour


# ── AniList / MAL id → Bangumi id ──────────────────────────────────────────────

_ids: dict | None = None
_ids_tried = 0.0


def bangumi_due() -> bool:
    fresh = BANGUMI_CACHE.exists() and time.time() - BANGUMI_CACHE.stat().st_mtime < WEEK
    return not fresh and time.time() - _ids_tried > 6 * 3600


def fetch_bangumi() -> None:
    """Keeps the ids only, of its 8 MB. Call it in a thread."""
    global _ids, _ids_tried
    _ids_tried = time.time()
    r = httpx.get(BANGUMI_URL, timeout=60.0, headers=HEADERS, follow_redirects=True)
    r.raise_for_status()
    ids: dict = {"anilist": {}, "mal": {}}
    for item in r.json()["items"]:
        sites = {s["site"]: s.get("id") for s in item["sites"]}
        if sites.get("bangumi"):
            for site, kind in (("aniList", "anilist"), ("mal", "mal")):
                if sites.get(site):
                    ids[kind][str(sites[site])] = int(sites["bangumi"])
    if not ids["anilist"]:
        raise ValueError("no ids in it")
    BANGUMI_CACHE.parent.mkdir(parents=True, exist_ok=True)
    BANGUMI_CACHE.write_text(json.dumps(ids))
    _ids = ids


def _bangumi() -> dict:
    global _ids
    if _ids is None:
        try:
            _ids = json.loads(BANGUMI_CACHE.read_text())
        except (OSError, ValueError):
            return {"anilist": {}, "mal": {}}
    return _ids


# ── Reading the answers ────────────────────────────────────────────────────────


def _link(url) -> str | None:
    return url if isinstance(url, str) and re.match(r"https?://", url) else None


def _spot(lat, lon) -> tuple[float, float] | None:
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon) else None


def _whole(value) -> int | None:
    """4, "4" or "EP4" → 4; "OP" or "4.5" → None."""
    m = re.fullmatch(r"(?:EP)?\s*0*(\d{1,4})", str(value).strip(), re.I)
    return int(m[1]) if m else None


def read_anitabi(points: list) -> list[dict]:
    out = []
    for p in points:
        geo = p.get("geo") or []
        spot = _spot(*geo) if len(geo) == 2 else None  # [lat, lon]
        if not spot or not p.get("id") or not p.get("name"):
            continue
        image = p.get("image") or ""
        out.append({"ref": str(p["id"]), "name": str(p["name"]), "lat": spot[0], "lon": spot[1],
                    "number": _whole(p.get("ep")), "second": _whole(p.get("s")),
                    "image": image.split("?")[0] if image.startswith(PICTURES) else None,
                    "origin": p.get("origin"),
                    "origin_url": _link(p.get("originURL")) or _link(p.get("originLink"))})
    return out


_QUERY = """SELECT ?imdb ?place ?placeLabel ?coord ?area ?c ?r WHERE {
 VALUES ?imdb { %s } ?f wdt:P345 ?imdb ; wdt:P915 ?place .
 OPTIONAL { ?place wdt:P625 ?coord } OPTIONAL { ?place wdt:P297 ?c } OPTIONAL { ?place wdt:P300 ?r }
 OPTIONAL { ?place p:P2046/psn:P2046/wikibase:quantityAmount ?area }
 SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul" } }"""


def _broad(area: float | None, code: bool) -> bool:
    """A country or region, whose middle says nothing. `code`: it has an ISO country or region
    code, as Kerry does but also Bangkok. Sydney, the widest city met, is 12,145 km²."""
    return area is not None and area > (3_000e6 if code else 12_200e6)


def read_wikidata(rows: list) -> dict[str, list[dict]]:
    """{IMDb id: places}."""
    out: dict[str, dict] = {}
    for r in rows:
        v = {k: b["value"] for k, b in r.items()}
        ref = v["place"].rsplit("/", 1)[-1]
        name = v.get("placeLabel") or ref
        if name == ref or not re.fullmatch(r"Q\d+", ref):  # it has no name in English
            continue
        m = re.fullmatch(r"Point\((\S+) (\S+)\)", v.get("coord", ""))  # lon first
        spot = _spot(m[2], m[1]) if m else None
        broad = _broad(float(v["area"]) if "area" in v else None, "c" in v or "r" in v)
        out.setdefault(v["imdb"], {}).setdefault(ref, {
            "ref": ref, "name": name, "lat": spot and spot[0], "lon": spot and spot[1],
            "broad": int(broad), "origin": "Wikidata",
            "origin_url": f"https://www.wikidata.org/wiki/{ref}"})
    return {imdb: list(places.values()) for imdb, places in out.items()}


# ── Keeping ────────────────────────────────────────────────────────────────────

_COLUMNS = ("ref", "name", "lat", "lon", "broad", "number", "second", "image", "origin",
            "origin_url")


def store(conn, show_id: str, source: str, entry: int, places: list[dict]) -> None:
    key = (show_id, source, entry)
    if not conn.execute("SELECT 1 FROM show WHERE id = ?", (show_id,)).fetchone():
        return  # removed while the source was being asked
    conn.execute("DELETE FROM place WHERE show_id = ? AND source = ? AND entry = ?", key)
    conn.executemany(
        f"INSERT OR IGNORE INTO place (show_id, source, entry, {', '.join(_COLUMNS)})"
        f" VALUES (?, ?, ?{', ?' * len(_COLUMNS)})",
        [(*key, *(p.get(c, 0 if c == "broad" else None) for c in _COLUMNS)) for p in places])
    conn.execute("INSERT OR REPLACE INTO place_check VALUES (?, ?, ?, ?)",
                 (*key, util.now_utc_iso()))


def _anime(conn, show_id: str | None = None) -> list[tuple[str, str, int, int]]:
    """(show, status, entry, Bangumi id) of every anime entry Anitabi could know."""
    ids = _bangumi()
    one, args = (" AND s.id = ?", (show_id,)) if show_id else ("", ())
    found = {}
    for sid, status, anilist, mal in conn.execute(
            "SELECT s.id, s.status, z.anilist_id, z.mal_id FROM show s JOIN season z"
            " ON z.show_id = s.id WHERE s.tracked = 1 AND s.status <> 'skipped'"
            f" AND (z.anilist_id IS NOT NULL OR z.mal_id IS NOT NULL){one}"
            " UNION SELECT s.id, s.status, (SELECT CAST(external_id AS INTEGER) FROM"
            " show_external_id x WHERE x.show_id = s.id AND service = 'anilist'),"
            " (SELECT CAST(external_id AS INTEGER) FROM show_external_id x WHERE x.show_id = s.id"
            " AND service = 'mal') FROM show s WHERE s.tracked = 1 AND s.status <> 'skipped'"
            f" AND s.media_shape = 'movie' AND s.tracking_space = 'anime'{one}",
            args * 2).fetchall():
        bangumi = ids["anilist"].get(str(anilist)) or ids["mal"].get(str(mal))
        entry = anilist or -(mal or 0)
        if bangumi:
            found[(sid, entry)] = (sid, status, entry, bangumi)
    return list(found.values())


def _asked(conn) -> dict:
    return {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT show_id, entry, checked_at FROM place_check WHERE source = 'anitabi'")}


def _anime_due(conn) -> list[tuple[str, int, int]]:
    """(show, entry, Bangumi id): what airs now, what is being watched, then watched, then the
    rest. What is still to watch is asked again every four weeks, since spots come as it airs. When
    nothing waits, a few an hour of the finished ones: those with places every four weeks, people
    go on adding to them; those with none after half a year (user 2027-01-02)."""
    asked, old, half_year = _asked(conn), *(util.utc_iso_offset(-d) for d in (AGAIN_DAYS, OLD_DAYS))
    order = {"watching": 0, "completed": 1, "paused": 2, "planned": 3}
    now, due, again = content_badges.airing(conn), [], []
    some = {tuple(r) for r in conn.execute(
        "SELECT DISTINCT show_id, entry FROM place WHERE source = 'anitabi'")}
    for show_id, status, entry, bangumi in _anime(conn):
        at = asked.get((show_id, entry))
        row = (at or "", show_id, entry, bangumi)
        if at is None or (at < old and status in ("watching", "planned")):
            due.append((-1 if show_id in now else order.get(status, 4), *row))
        elif at < (old if (show_id, entry) in some else half_year):
            again.append((0, *row))
    return [r[2:] for r in sorted(due) or sorted(again)[:OLD_BATCH]]


def _fetch(client: httpx.Client, bangumi: int) -> list[dict]:
    r = client.get(ANITABI.format(bangumi))
    if r.status_code == 404:  # it has none
        return []
    r.raise_for_status()
    if not isinstance(points := r.json(), list):
        raise ValueError("not a list")
    return read_anitabi(points)


def wanted(conn, show_id: str, hours: float = 24) -> dict:
    """What the refresh button asks about one show: what was not asked in the last hours."""
    old, asked = util.utc_iso_offset(-hours / 24), _asked(conn)
    row = conn.execute(
        "SELECT external_id FROM show_external_id x WHERE show_id = ? AND service = 'imdb'"
        " AND NOT EXISTS (SELECT 1 FROM place_check c WHERE c.show_id = x.show_id"
        " AND c.source = 'wikidata' AND c.checked_at >= ?)", (show_id, old)).fetchone()
    return {"anitabi": [(entry, bangumi) for _, _, entry, bangumi in _anime(conn, show_id)
                        if asked.get((show_id, entry), "") < old][:12],
            "imdb": row and row[0]}


def ask(want: dict) -> list[tuple[str, int, list[dict]]]:
    """Its network half: no database. → what to store: (source, entry, places)."""
    out: list = []
    try:
        if want["imdb"]:
            out.append(("wikidata", 0, _from_wikidata([want["imdb"]]).get(want["imdb"], [])))
        if want["anitabi"]:
            with httpx.Client(timeout=15.0, headers=HEADERS) as client:
                for entry, bangumi in want["anitabi"]:
                    out.append(("anitabi", entry, _fetch(client, bangumi)))
    except (httpx.HTTPError, ValueError, AttributeError, KeyError) as e:
        log.warning("places: %s", e)
        if not out:
            raise ValueError(f"no answer: {e}") from e
    return out


def fill_steps(conn):
    """One hour's share of Anitabi. It stops at the first refusal, until the next hour."""
    due, filled = _anime_due(conn), 0
    if due:
        with httpx.Client(timeout=15.0, headers=HEADERS) as client:
            for show_id, entry, bangumi in due[:BATCH]:
                try:
                    places = yield partial(_fetch, client, bangumi)
                except (httpx.HTTPError, ValueError, AttributeError) as e:
                    log.warning("places: Anitabi: %s", e)
                    break
                store(conn, show_id, "anitabi", entry, places)
                filled += 1
    conn.commit()
    return {"filled": filled, "remaining": len(due) - filled}


_wikidata_asked = 0.0


def wikidata_due(conn) -> list[str]:
    """The IMDb ids never asked about, with all the others when the oldest answer is four weeks
    old; once a day at most."""
    if time.time() - _wikidata_asked < 86400:
        return []
    rows = conn.execute(
        "SELECT x.external_id, c.checked_at FROM show s JOIN show_external_id x ON x.show_id = s.id"
        " AND x.service = 'imdb' LEFT JOIN place_check c ON c.show_id = s.id"
        " AND c.source = 'wikidata' WHERE s.tracked = 1").fetchall()
    old = util.utc_iso_offset(-AGAIN_DAYS)
    if any(at and at < old for _, at in rows):
        return [r[0] for r in rows]
    return [r[0] for r in rows if r[1] is None]


def fetch_wikidata(imdb: list[str]) -> dict[str, list[dict]]:
    """Call it in a thread: some 8 s for the whole library."""
    global _wikidata_asked
    _wikidata_asked = time.time()
    return _from_wikidata(imdb)


def _from_wikidata(imdb: list[str]) -> dict[str, list[dict]]:
    ids, rows = [i for i in imdb if re.fullmatch(r"tt\d+", i)], []
    with httpx.Client(timeout=60.0, headers={**HEADERS,
                                             "Accept": "application/sparql-results+json"}) as c:
        for n in range(0, len(ids), 250):
            r = c.post(SPARQL, data={
                "query": _QUERY % " ".join(f'"{i}"' for i in ids[n:n + 250])})
            r.raise_for_status()
            rows += r.json()["results"]["bindings"]
    return read_wikidata(rows)


def store_wikidata(conn, asked: list[str], found: dict[str, list[dict]]) -> None:
    asked = set(asked)
    for show_id, imdb in conn.execute(
            "SELECT s.id, x.external_id FROM show s JOIN show_external_id x ON x.show_id = s.id"
            " AND x.service = 'imdb' WHERE s.tracked = 1").fetchall():
        if imdb in asked:
            store(conn, show_id, "wikidata", 0, found.get(imdb, []))
    conn.commit()


# ── Showing ────────────────────────────────────────────────────────────────────


def _episodes(conn, show_id: str, entry: int) -> list:
    """The episodes of an entry in its own order: its first is number 1. As skip_times.list_entry,
    the other way round: a part before its season, and a season without what its parts hold."""
    column, value = ("anilist_id", entry) if entry > 0 else ("mal_id", -entry)
    rows = conn.execute(
        f"SELECT * FROM season WHERE show_id = ? AND {column} = ?"
        " ORDER BY season_number, part_number", (show_id, value)).fetchall()
    parts = [r for r in rows if r["kind"] in ("part", "special")]
    out = []
    for z in parts or rows:
        if z["kind"] in ("part", "special"):
            out += conn.execute(
                "SELECT DISTINCT e.season, e.episode, e.state, e.absolute_number FROM episode e"
                " JOIN season_span p ON p.season_id = ? AND e.absolute_number BETWEEN p.abs_from"
                " AND p.abs_to WHERE e.show_id = ? ORDER BY e.absolute_number",
                (z["id"], show_id)).fetchall()
        else:
            out += conn.execute(
                "SELECT season, episode, state FROM episode e WHERE season_id = ?"
                " AND kind = 'regular' AND NOT EXISTS (SELECT 1 FROM season p JOIN season_span a"
                " ON a.season_id = p.id WHERE p.show_id = e.show_id AND p.kind = 'part'"
                " AND (p.anilist_id IS NOT NULL OR p.mal_id IS NOT NULL)"
                " AND e.absolute_number BETWEEN a.abs_from AND a.abs_to) ORDER BY episode",
                (z["id"],)).fetchall()
    return out


def of_show(conn, show_id: str) -> list[dict]:
    """Its places with the episode as the library numbers it, and whether it was seen."""
    rows = conn.execute("SELECT * FROM place WHERE show_id = ?", (show_id,)).fetchall()
    if not rows:
        return []
    show = conn.execute("SELECT media_shape, status FROM show WHERE id = ?", (show_id,)).fetchone()
    film = show["media_shape"] == "movie"
    any_seen = (film and show["status"] == "completed") or conn.execute(
        "SELECT 1 FROM watch_event WHERE show_id = ? LIMIT 1", (show_id,)).fetchone() is not None
    entries: dict = {}
    out = []
    for r in rows:
        p = {**dict(r), "broad": bool(r["broad"]), "season": None, "episode": None}
        if r["source"] == "wikidata" or film:
            p["seen"] = any_seen
        else:
            if r["entry"] not in entries:
                entries[r["entry"]] = _episodes(conn, show_id, r["entry"])
            eps, n = entries[r["entry"]], r["number"]
            if n is None:
                p["seen"] = bool(eps) and all(e["state"] == "watched" for e in eps)
            elif 1 <= n <= len(eps):
                p["season"], p["episode"] = eps[n - 1]["season"], eps[n - 1]["episode"]
                p["seen"] = eps[n - 1]["state"] == "watched"
            else:
                p["seen"] = False
        out.append(p)
    none = 10 ** 6
    return sorted(out, key=lambda p: (
        p["season"] if p["season"] is not None else none,
        p["episode"] if p["episode"] is not None else none, p["second"] or 0, p["name"]))


def count(conn, show_id: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM place WHERE show_id = ?", (show_id,)).fetchone()[0]


def seen(conn) -> dict:
    """Every pinned place of what was watched, small: {shows: [[id, title, type]], points:
    [[place, lat, lon, index in shows]]}. The rest is asked for on a click (`one`)."""
    shows, points = [], []
    for s in conn.execute("SELECT * FROM show WHERE tracked = 1 AND id IN"
                          " (SELECT show_id FROM place WHERE lat IS NOT NULL AND NOT broad)"
                          ).fetchall():
        mine = [p for p in of_show(conn, s["id"])
                if p["seen"] and p["lat"] is not None and not p["broad"]]
        if mine:
            kind = ("movie" if s["media_shape"] == "movie"
                    else "anime" if s["tracking_space"] == "anime" else "tv")
            points += [[p["id"], round(p["lat"], 5), round(p["lon"], 5), len(shows)] for p in mine]
            shows.append([s["id"], list_page.title_of(s), kind])
    return {"shows": shows, "points": points}


def one(conn, place_id: int) -> dict | None:
    row = conn.execute("SELECT show_id FROM place WHERE id = ?", (place_id,)).fetchone()
    return next((p for p in of_show(conn, row[0]) if p["id"] == place_id), None) if row else None
