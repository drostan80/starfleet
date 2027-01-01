"""The List page's data in one answer (`Query.listPage`, 2026-12-23).

The page filters, sorts and counts in the browser, so it needs every tracked show and season at
once. LCARS answers one request at a time: walking `shows` with nested fields took seconds and
held up everything else. This reads each table once, grouped, and returns plain JSON.

Skipped shows and seasons are left out (RULEBOOK R2.10: they appear only in browse and add).
Counts are of regular episodes of followed seasons: a special or a skipped season must not make a
finished show look unfinished.
"""

import datetime
import json
from collections import Counter, defaultdict

from lcars import air_sources, air_time, config, show_facts, status_rules, util

# A day with more watches than this was an import, not an evening: it says nothing about when the
# show was watched, so "Recently watched" leaves it out.
BULK_WATCH_DAY = 100
# Episodes of one show marked one after the other: a season ticked as a whole, not an evening. Up to
# 7 at a time come from AniList ("watched episode 4 - 10"): that day is real. Left out before the
# days are counted, so that a real evening next to one is kept (2026-12-28). So is as much in one
# second over several shows: a repair or a list catching up.
BATCH, BATCH_GAP_SECONDS = 8, 10

_ARR_ADD = {"episodic": "sonarr", "movie": "radarr"}
_LIST_URL = {"anilist": "https://anilist.co/anime/{}", "mal": "https://myanimelist.net/anime/{}"}


def backlog_where(include_planned: bool = False) -> str:
    """The backlog (§6.3): unwatched episodes with a file, on shows being watched."""
    shows = "status = 'watching'" + (" OR status = 'planned'" if include_planned else "")
    return (
        "state = 'unwatched' AND available_locally = 1"
        f" AND show_id IN (SELECT id FROM show WHERE {shows})"
        f" AND {status_rules.followed_sql()}"
    )


# the sources name some genres differently; one name each
GENRE_NAMES = {"Science Fiction": "Sci-Fi", "Suspense": "Thriller"}


def undated_watches(conn) -> set[str]:
    """The watch events whose time says nothing about when it was watched: imports and batches."""
    out: set[str] = set()
    left: list = []
    run: list = []

    def close() -> None:
        if len({(r["season"], r["episode"]) for r in run}) >= BATCH:
            out.update(r["id"] for r in run)
        else:
            left.extend(run)
        run.clear()

    before = None
    for r in conn.execute(
        "SELECT id, show_id, season, episode, watched_at, platform, unixepoch(watched_at) AS t"
        " FROM watch_event ORDER BY show_id, t"
    ):
        if r["platform"] == "trakt_import":
            out.add(r["id"])
            continue
        if before and (r["show_id"] != before[0] or r["t"] - before[1] > BATCH_GAP_SECONDS):
            close()
        before = (r["show_id"], r["t"])
        run.append(r)
    close()
    second = Counter(r["t"] for r in left)
    out.update(r["id"] for r in left if second[r["t"]] >= BATCH)
    left = [r for r in left if r["id"] not in out]
    days = Counter(r["watched_at"][:10] for r in left)
    out.update(r["id"] for r in left if days[r["watched_at"][:10]] > BULK_WATCH_DAY)
    return out


def genres_of(show) -> list[str]:
    raw = json.loads(show["genres_raw"]) if show["genres_raw"] else []
    return list(dict.fromkeys(GENRE_NAMES.get(g, g) for g in raw))


def title_of(show) -> str:
    return show["display_title_override"] or show[f"title_{show['primary_title']}"]


def _seasons_episodes(conn) -> dict:
    """{(show, season): counts, first/last day, years, still airing}, regular followed episodes."""
    cutoff = util.utc_iso_offset(-air_sources.FINISHED_GRACE_DAYS)
    rows = conn.execute(
        "SELECT show_id, season, COUNT(*) AS total, SUM(state = 'watched') AS watched,"
        " SUM(available_locally = 1) AS here,"
        " SUM(available_locally = 1 AND state = 'unwatched') AS ready,"
        # what could be watched today: aired, or already here. An announced season has none
        " SUM(state = 'unwatched' AND (available_locally = 1"
        f"  OR COALESCE({air_time.aired_at_sql()} <= ?, 0))) AS due,"
        " MIN(day) AS first, MAX(day) AS last, GROUP_CONCAT(DISTINCT substr(day, 1, 4)) AS years,"
        # the same test as air_sources.season_states
        " MAX(air_date_utc IS NULL OR COALESCE(air_aired_at, air_date_utc) >= ?) AS airing"
        " FROM (SELECT *, CASE WHEN air_date_utc >= '1971' THEN substr(air_date_utc, 1, 10) END"
        "       AS day FROM episode WHERE kind = 'regular' AND season > 0) episode"
        f" WHERE {status_rules.followed_sql()} GROUP BY show_id, season",
        (util.now_utc_iso(), cutoff))
    return {(r["show_id"], r["season"]): r for r in rows}


def _last_watched(conn) -> tuple[dict, set]:
    """({(show, season or None): when}, shows with any watch). Imports and batches don't count."""
    undated = undated_watches(conn)
    last: dict = {}
    seen = set()
    for r in conn.execute(
        "SELECT id, show_id, season, watched_at AS at FROM watch_event"
    ):
        seen.add(r["show_id"])
        if r["id"] in undated:
            continue
        for key in ((r["show_id"], r["season"]), (r["show_id"], None)):
            if r["at"] > last.get(key, ""):
                last[key] = r["at"]
    return last, seen


def _next_to_play(conn) -> tuple[dict, dict]:
    """({show: next}, {(show, season): next}): the first unwatched episode with a file, as
    [episode id, season, episode, path]. Specials only when nothing else is left."""
    by_show: dict = {}
    by_season: dict = {}
    for r in conn.execute(
        "SELECT show_id, season, episode, id, COALESCE(file_path_sonarr, file_path_radarr) AS path"
        " FROM episode WHERE state = 'unwatched' AND available_locally = 1"
        " AND COALESCE(file_path_sonarr, file_path_radarr) IS NOT NULL"
        f" AND {status_rules.followed_sql()}"
        " ORDER BY kind <> 'regular' OR season IS NULL OR season = 0, season, episode"
    ):
        entry = [r["id"], r["season"], r["episode"], r["path"]]
        by_show.setdefault(r["show_id"], entry)
        by_season.setdefault((r["show_id"], r["season"]), entry)
    return by_show, by_season


def _season_list_links(conn) -> tuple[dict, set]:
    """({season: {service: [service, id, url]}}, the (season, service) pairs of the links table)
    for AniList and MAL, which live on the season; the older season columns fill the gaps."""
    links: dict = defaultdict(dict)
    for r in conn.execute(
        "SELECT season_id, service, external_id FROM season_external_id"
        " WHERE service IN ('anilist', 'mal')"
    ):
        links[r["season_id"]][r["service"]] = r["external_id"]
    own = {(sid, service) for sid, by in links.items() for service in by}
    for r in conn.execute("SELECT id, anilist_id, mal_id FROM season"):
        for service, value in (("anilist", r["anilist_id"]), ("mal", r["mal_id"])):
            if value is not None:
                links[r["id"]].setdefault(service, str(value))
    return {sid: {s: [s, v, _LIST_URL[s].format(v)] for s, v in by.items()}
            for sid, by in links.items()}, own


def build(conn) -> dict:
    cfg = config.get_current()
    shows = conn.execute(
        "SELECT * FROM show WHERE tracked = 1 AND status <> 'skipped'").fetchall()
    episodes = _seasons_episodes(conn)
    last, seen = _last_watched(conn)
    season_links, own = _season_list_links(conn)

    by_show = defaultdict(list)
    for r in conn.execute(
        "SELECT * FROM season WHERE show_id IS NOT NULL"
        " ORDER BY season_number IS NULL, season_number, part_number"
    ):
        by_show[r["show_id"]].append(r)
    per_show_episodes = defaultdict(list)
    for (show_id, _), r in episodes.items():
        per_show_episodes[show_id].append(r)

    links = defaultdict(list)
    for r in conn.execute(
        "SELECT show_id, service, external_id, url FROM show_external_id"
        " WHERE NOT (service = 'tvmaze' AND external_id = '-1') ORDER BY rowid"
    ):
        links[r["show_id"]].append([r["service"], r["external_id"], r["url"]])
    studios, synonyms = defaultdict(list), defaultdict(list)
    for r in conn.execute(
        "SELECT DISTINCT x.show_id, s.name FROM show_studio x JOIN studio s ON s.id = x.studio_id"
        " ORDER BY s.name"
    ):
        studios[r[0]].append(r[1])
    for r in conn.execute("SELECT show_id, synonym FROM show_synonym ORDER BY rowid"):
        synonyms[r[0]].append(r[1])
    posters = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT show_id, season_id, url FROM art_asset"
        " WHERE kind = 'poster' AND episode_kind = 'regular' AND selected = 1")}
    jellyfin_base = (cfg.jellyfin_public_url or cfg.jellyfin_url or "").rstrip("/")
    jellyfin = {} if not jellyfin_base else {r[0]: r[1] for r in conn.execute(
        "SELECT entity_id, jellyfin_item_id FROM jellyfin_item WHERE kind = 'show'")}
    todo = defaultdict(list)
    for r in conn.execute(
        "SELECT show_id, season, COUNT(*) AS n, MAX(substr(air_date_utc, 1, 10)) AS newest"
        f" FROM episode WHERE {backlog_where()} GROUP BY 1, 2"
    ):
        todo[r["show_id"]].append([r["season"], r["n"], r["newest"]])

    next_show, next_season = _next_to_play(conn)
    usual = show_facts.usual_minutes(conn)

    recent = (datetime.datetime.now(datetime.UTC).date()
              - datetime.timedelta(days=air_sources.FINISHED_GRACE_DAYS)).isoformat()
    out = []
    for s in shows:
        sid, movie = s["id"], s["media_shape"] == "movie"
        title = title_of(s)
        seasons = []
        for z in by_show[sid]:
            if z["kind"] != "tvdb_season" or not z["season_number"] or z["status"] == "skipped":
                continue
            e = episodes.get((sid, z["season_number"]))
            seasons.append({
                "id": z["id"], "n": z["season_number"],
                "status": (z["status"] or s["status"]).upper(), "score": z["score"],
                "total": e["total"] if e else 0, "watched": e["watched"] if e else 0,
                "here": e["here"] if e else 0, "ready": e["ready"] if e else 0,
                "due": e["due"] if e else 0,
                "first": e["first"] if e else None, "last": e["last"] if e else None,
                "airing": bool(e and e["airing"]),
                "poster": posters.get((sid, z["id"])) or posters.get((sid, None)),
                "done": (z["completed_at"] or "")[:10] or None, "added": z["created_at"],
                "lw": last.get((sid, z["season_number"])),
                "ext": list(season_links.get(z["id"], {}).values()),
                "next": next_season.get((sid, z["season_number"])),
            })
        eps = per_show_episodes[sid]
        first = min((e["first"] for e in eps if e["first"]), default=None)
        final = max((e["last"] for e in eps if e["last"]), default=None)
        years = {int(y) for e in eps if e["years"] for y in e["years"].split(",")}
        if movie:
            first = final = s["release_date"]
            years = {int(first[:4])} if first else set()
        ready_film = (movie and s["available_via_radarr"] == "available"
                      and not (s["status"] == "completed" or sid in seen))
        ext = list(links[sid])
        have = {x[0] for x in ext}
        for service in ("anilist", "mal"):  # as season_ranges.show_list_id: the earliest season's
            linked = [z["id"] for z in by_show[sid] if service in season_links.get(z["id"], {})]
            linked.sort(key=lambda z: (z, service) not in own)
            found = season_links[linked[0]][service] if linked else None
            if service not in have and found:
                ext.append(found)
        out.append({
            "id": sid, "title": title,
            "alt": list(dict.fromkeys(
                t for t in (s["title_romaji"], s["title_english"], s["title_native"],
                            *synonyms[sid]) if t and t != title)),
            "type": "movie" if movie else "anime" if s["tracking_space"] == "anime" else "tv",
            "status": s["status"].upper(), "score": s["score"], "poster": s["poster_url"],
            "genres": genres_of(s),
            "studios": studios[sid], "mins": usual.get(sid), "ext": ext,
            "jf": f"{jellyfin_base}/web/#/details?id={jellyfin[sid]}" if sid in jellyfin else None,
            "total": 1 if movie else sum(e["total"] for e in eps),
            # a film has no episodes: it is watched once completed, or once a watch is recorded
            "watched": int(s["status"] == "completed" or sid in seen) if movie
            else sum(e["watched"] for e in eps),
            # episodes (or the film) with a file on the server
            "here": int(s["available_via_radarr"] == "available") if movie
            else sum(e["here"] for e in eps),
            # of those, what is not watched yet
            "ready": int(ready_film) if movie else sum(e["ready"] for e in eps),
            # episodes not watched that aired already (or are here): 0 when you are up to date
            "due": 0 if movie else sum(e["due"] for e in eps),
            # what a click on ▶ plays; the app stores a film under its show's id
            "next": ([sid, None, None, s["file_path_radarr"]]
                     if ready_film and s["file_path_radarr"] else None) if movie
            else next_show.get(sid),
            "first": first, "last": final, "years": sorted(years), "added": s["created_at"],
            "airing": bool(first and first >= recent) if movie
            else any(e["airing"] for e in eps),
            "done": max((x["done"] for x in seasons if x["done"]), default=None),
            "lw": last.get((sid, None)), "todo": todo[sid], "seasons": seasons,
        })
    return {"shows": out}
