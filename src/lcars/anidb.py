"""AniDB data — titles dump parser and HTTP API client.

The titles dump (anime-titles.dat.gz) is a free daily export of all
AniDB anime entries with titles in every available language. No API
registration required.

The HTTP API (client=memalpha) returns per-episode data: titles in
all languages, airdates (date-only), and lengths. Rate-limited to
1 request per 2 seconds; errors arrive as <error> XML with HTTP 200.

Format (titles dump): one line per title, tab-separated:
  aid|type|language|title
  type: 1=primary, 2=synonym, 3=short, 4=official, 5=kana reading
  language: x-jat=romaji, ja=Japanese, en=English, etc.
  Lines starting with # are comments.
"""

import datetime
import gzip
import logging
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

from lcars import air_time, db, fribb, pieces, sonarr_match, util

log = logging.getLogger(__name__)

TITLES_DUMP_URL = "https://anidb.net/api/anime-titles.dat.gz"

TITLES_CACHE_PATH = (
    Path.home()
    / ".local"
    / "share"
    / "starfleet"
    / "lcars"
    / "anime-titles.dat.gz"
)

# Daily dump, but we only refresh weekly (same cadence as Fribb).
TITLES_MAX_AGE_SECONDS = 7 * 24 * 3600

# Title type codes from the dump format.
TITLE_PRIMARY = 1
TITLE_SYNONYM = 2
TITLE_SHORT = 3
TITLE_OFFICIAL = 4
TITLE_KANA = 5


def _dataset_is_stale(path: Path, max_age: float) -> bool:
    return not path.exists() or time.time() - path.stat().st_mtime > max_age


def load_titles(
    *,
    cache_path: Path = TITLES_CACHE_PATH,
    max_age: float = TITLES_MAX_AGE_SECONDS,
    client: httpx.Client | None = None,
) -> list[dict]:
    """Download (or use cached) the AniDB titles dump.

    Returns a list of dicts:
      {"anidb_id": int, "title_type": int, "lang": str, "title": str}
    """
    if not _dataset_is_stale(cache_path, max_age):
        return _parse_dump(cache_path)

    owns_client = client is None
    client = client or httpx.Client(timeout=60.0)
    try:
        response = client.get(TITLES_DUMP_URL)
        response.raise_for_status()
        raw_gz = response.content
    except httpx.HTTPError:
        if cache_path.exists():
            return _parse_dump(cache_path)
        raise
    finally:
        if owns_client:
            client.close()

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(raw_gz)
    return _parse_dump(cache_path)


def _parse_dump(cache_path: Path) -> list[dict]:
    """Parse the gzipped titles dump into a list of title dicts."""
    titles = []
    with gzip.open(cache_path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            parts = line.split("|")
            if len(parts) != 4:
                continue
            try:
                anidb_id = int(parts[0])
                title_type = int(parts[1])
            except ValueError:
                continue
            titles.append(
                {
                    "anidb_id": anidb_id,
                    "title_type": title_type,
                    "lang": parts[2],
                    "title": parts[3],
                }
            )
    return titles


def extract_anime_entries(titles: list[dict]) -> list[dict]:
    """Derive unique anime entries from the titles list.

    Returns one dict per anidb_id with the primary (type=1) title as
    main_title. If no primary title exists, uses the first official
    English title, then falls back to the first title found.
    """
    by_id: dict[int, list[dict]] = {}
    for t in titles:
        by_id.setdefault(t["anidb_id"], []).append(t)

    entries = []
    for anidb_id, id_titles in by_id.items():
        # Pick main title: primary (1) > official en (4+en) > first
        main = None
        for t in id_titles:
            if t["title_type"] == TITLE_PRIMARY:
                main = t["title"]
                break
        if main is None:
            for t in id_titles:
                if t["title_type"] == TITLE_OFFICIAL and t["lang"] == "en":
                    main = t["title"]
                    break
        if main is None:
            main = id_titles[0]["title"]

        entries.append({"anidb_id": anidb_id, "main_title": main})

    return entries


def ingest_to_db(conn, titles: list[dict], anime_entries: list[dict],
                 fetched_at: str) -> dict:
    """Write AniDB anime entries and titles into the database.

    Returns {"anime_count": n, "title_count": n} counts.
    """
    # Batch-insert anime entries
    anime_count = 0
    for entry in anime_entries:
        conn.execute(
            """INSERT INTO anidb_anime (anidb_id, main_title, fetched_at)
               VALUES (?, ?, ?)
               ON CONFLICT (anidb_id) DO UPDATE SET
                 main_title = excluded.main_title,
                 fetched_at = excluded.fetched_at""",
            (entry["anidb_id"], entry["main_title"], fetched_at),
        )
        anime_count += 1

    # Clear and re-insert all titles (simpler than diffing ~500k rows)
    conn.execute("DELETE FROM anidb_title")
    title_count = 0
    batch = []
    for t in titles:
        batch.append(
            (t["anidb_id"], t["title"], t["lang"], t["title_type"])
        )
        if len(batch) >= 5000:
            conn.executemany(
                """INSERT OR IGNORE INTO anidb_title
                   (anidb_id, title, lang, title_type)
                   VALUES (?, ?, ?, ?)""",
                batch,
            )
            title_count += len(batch)
            batch = []
    if batch:
        conn.executemany(
            """INSERT OR IGNORE INTO anidb_title
               (anidb_id, title, lang, title_type)
               VALUES (?, ?, ?, ?)""",
            batch,
        )
        title_count += len(batch)

    conn.commit()
    return {"anime_count": anime_count, "title_count": title_count}


def seed_anidb_external_ids(conn, fribb_dataset: list[dict]) -> int:
    """Populate show_external_id with service='anidb' from Fribb bridge.

    Uses Fribb's anilist_id → anidb_id mapping to link tracked shows.
    Returns the number of new rows inserted.
    """
    # Build anilist→anidb map from Fribb
    al_to_anidb = {}
    for entry in fribb_dataset:
        al_id = entry.get("anilist_id")
        adb_id = entry.get("anidb_id")
        if al_id and adb_id:
            al_to_anidb[al_id] = adb_id

    # Get tracked shows with AniList IDs but no AniDB external ID
    rows = conn.execute(
        """SELECT sei.show_id, sei.external_id
           FROM show_external_id sei
           JOIN show s ON sei.show_id = s.id
           WHERE sei.service = 'anilist'
             AND s.tracked = 1
             AND s.tracking_space = 'anime'
             AND NOT EXISTS (
               SELECT 1 FROM show_external_id sei2
               WHERE sei2.show_id = sei.show_id
                 AND sei2.service = 'anidb'
             )"""
    ).fetchall()

    inserted = 0
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for show_id, anilist_id_str in rows:
        anilist_id = int(anilist_id_str)
        anidb_id = al_to_anidb.get(anilist_id)
        if anidb_id is None:
            continue
        try:
            conn.execute(
                """INSERT INTO show_external_id
                   (show_id, service, external_id, url, created_at)
                   VALUES (?, 'anidb', ?, ?, ?)""",
                (
                    show_id,
                    str(anidb_id),
                    f"https://anidb.net/anime/{anidb_id}",
                    now,
                ),
            )
            inserted += 1
        except Exception:
            # UNIQUE constraint violation — already exists somehow
            log.debug("anidb external_id already exists for %s", show_id)
            continue

    conn.commit()
    return inserted


def propagate_cross_ids(conn, fribb_dataset: list[dict],
                        wikidata_dataset: list[dict] | None = None) -> dict:
    """Propagate known cross-database IDs into show_external_id.

    Full-graph propagation — every database has at least one path to
    every other.  The edges, in execution order:

    ── Anime (tracking_space = 'anime') ──

    Phase 1 — TVDB→AniDB (anime_list_entry reverse):
      For shows that enter via Sonarr with only a TVDB ID, reverse-
      lookup anime_list_entry.tvdb_id → anidb_id.  This seeds the
      AniDB row so phase 2 can cascade through Fribb.

    Phase 2a — AniList→MAL/TMDB/IMDB (Fribb, keyed by anilist_id):
      The primary path for anime already in the system.

    Phase 2b — AniDB→AniList/MAL/TMDB/IMDB (Fribb, keyed by anidb_id):
      Fallback for anime with AniDB but no AniList (e.g. after phase 1
      seeded AniDB from TVDB).  Catches the Sonarr-add scenario.

    Phase 3 — AniDB→TVDB/TMDB/IMDB (anime_list_entry):
      TVDB: existing edge.  TMDB/IMDB: new — anime-lists carries
      tmdb_tv and imdb_id alongside the TVDB mapping.

    ── TV/Movie (tracking_space != 'anime') ──

    Phase 4 — TMDB/IMDB→TVDB (Wikidata SPARQL bridge):
      Existing edge for non-anime shows.

    ── Cross-phase cascade ──

    TVmaze is intentionally NOT a source/target here — TVmaze externals
    aren't stored locally, so propagation from TVmaze requires a live API
    call, which the tvmaze drip-fetch already does at lookup time
    (backfilling TVDB/IMDB/TMDB from TVmaze's externals dict). The
    bidirectional loop closes via pipeline ordering: this function fills
    TVDB/IMDB → next tick's drip finds shows by those IDs → TVmaze
    lookup backfills the reverse direction.

    Strictly insert-only — never overwrites existing rows, so manual
    corrections via amendShowArrLink are preserved.

    Returns counts per service of newly inserted rows.
    """
    import sqlite3

    from lcars import fribb as fribb_mod
    from lcars import tvdb_guard

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    counts = {"anidb": 0, "anilist": 0, "mal": 0,
              "tvdb": 0, "tmdb": 0, "imdb": 0}

    def _insert(show_id, service, ext_id, url):
        try:
            conn.execute(
                """INSERT INTO show_external_id
                   (show_id, service, external_id, url, created_at)
                   SELECT ?, ?, ?, ?, ?
                   WHERE NOT EXISTS (
                     SELECT 1 FROM show_external_id
                     WHERE show_id = ? AND service = ?
                   )""",
                (show_id, service, str(ext_id), url, now,
                 show_id, service),
            )
            return conn.total_changes
        except sqlite3.IntegrityError:
            return 0

    # ── Build Fribb indexes ──
    al_index: dict[int, dict] = {}
    for entry in fribb_dataset:
        al_id = entry.get("anilist_id")
        if al_id:
            al_index[al_id] = entry

    anidb_index = fribb_mod.build_anidb_index(fribb_dataset)

    # ── Phase 1: TVDB→AniDB (anime_list_entry reverse) ──
    # Anime shows with TVDB but no AniDB — the Sonarr-add scenario.
    tvdb_only_anime = conn.execute(
        """SELECT s.id, tvdb.external_id AS tvdb_id
           FROM show s
           JOIN show_external_id tvdb
             ON tvdb.show_id = s.id AND tvdb.service = 'tvdb'
           WHERE s.tracked = 1 AND s.tracking_space = 'anime'
             AND NOT EXISTS (
               SELECT 1 FROM show_external_id t
               WHERE t.show_id = s.id AND t.service = 'anidb'
             )"""
    ).fetchall()

    for show_id, tvdb_id_str in tvdb_only_anime:
        # One TVDB can map to many AniDB entries (season splits).
        # "Never guess" discipline: only seed when exactly one distinct
        # anidb_id exists for this TVDB — ambiguous mappings are skipped
        # rather than risk cascading a wrong ID through Fribb.
        ale_rows = conn.execute(
            """SELECT DISTINCT anidb_id FROM anime_list_entry
               WHERE tvdb_id = ?""",
            (tvdb_id_str,),
        ).fetchall()
        if len(ale_rows) == 1 and ale_rows[0][0]:
            anidb_id = ale_rows[0][0]
            before = conn.total_changes
            _insert(show_id, "anidb", anidb_id,
                    f"https://anidb.net/anime/{anidb_id}")
            if conn.total_changes > before:
                counts["anidb"] += 1

    # ── Phase 2: Fribb-based propagation for all anime ──
    # Re-query to pick up any AniDB rows just seeded in phase 1.
    shows = conn.execute(
        """SELECT s.id, s.media_shape,
                  al.external_id AS anilist_id,
                  adb.external_id AS anidb_id
           FROM show s
           LEFT JOIN show_external_id al
             ON al.show_id = s.id AND al.service = 'anilist'
           LEFT JOIN show_external_id adb
             ON adb.show_id = s.id AND adb.service = 'anidb'
           WHERE s.tracked = 1 AND s.tracking_space = 'anime'
             AND (al.external_id IS NOT NULL
                  OR adb.external_id IS NOT NULL)"""
    ).fetchall()

    for show_id, media_shape, anilist_id_str, anidb_id_str in shows:
        # Phase 2a: AniList-rooted Fribb lookup (primary path)
        fribb = None
        if anilist_id_str:
            anilist_id = int(anilist_id_str)
            fribb = al_index.get(anilist_id)

        if fribb:
            # MAL is never written on the show: AniList/MAL ids are season level (R1.23).

            # ── TMDB ──
            if fribb.get("themoviedb_id"):
                tmdb = fribb["themoviedb_id"]
                tmdb_id = (fribb_mod.tmdb_scalar(tmdb.get("tv"))
                           or fribb_mod.tmdb_scalar(tmdb.get("movie")))
                kind = "tv" if tmdb.get("tv") else "movie"
                if tmdb_id and not (media_shape == "movie" and kind == "tv"):  # R3.2a
                    url = f"https://www.themoviedb.org/{kind}/{tmdb_id}"
                    before = conn.total_changes
                    _insert(show_id, "tmdb", tmdb_id, url)
                    if conn.total_changes > before:
                        counts["tmdb"] += 1

            # ── IMDB ──
            imdb_ids = fribb.get("imdb_id") or []
            if isinstance(imdb_ids, list) and imdb_ids:
                imdb_id = imdb_ids[0]
                before = conn.total_changes
                _insert(show_id, "imdb", imdb_id,
                        f"https://www.imdb.com/title/{imdb_id}/")
                if conn.total_changes > before:
                    counts["imdb"] += 1

        # Phase 2b: AniDB-rooted Fribb gap-fill (runs alongside 2a, not
        # as a fallback — _insert is insert-only, so running both is safe
        # and catches cases where 2a's Fribb entry is sparse or missing
        # some IDs that the AniDB-keyed entry has).
        if anidb_id_str:
            resolved = fribb_mod.resolve_ids_for_anidb(
                anidb_index, int(anidb_id_str))

            # AniList/MAL are never written on the show (R1.23, user 2026-09-30).

            # a film takes its film TMDB id, never its series' (R3.2a)
            if resolved["tmdb_id"] and not (media_shape == "movie"
                                            and resolved["tmdb_kind"] != "movie"):
                kind = resolved["tmdb_kind"] or "tv"
                before = conn.total_changes
                _insert(show_id, "tmdb", resolved["tmdb_id"],
                        f"https://www.themoviedb.org/{kind}/{resolved['tmdb_id']}")
                if conn.total_changes > before:
                    counts["tmdb"] += 1

            if resolved["imdb_id"]:
                before = conn.total_changes
                _insert(show_id, "imdb", resolved["imdb_id"],
                        f"https://www.imdb.com/title/{resolved['imdb_id']}/")
                if conn.total_changes > before:
                    counts["imdb"] += 1

        # ── Phase 3: anime_list_entry → TVDB / TMDB / IMDB ──
        if anidb_id_str:
            ale_row = conn.execute(
                """SELECT tvdb_id, tmdb_tv, imdb_id FROM anime_list_entry
                   WHERE anidb_id = ?""",
                (int(anidb_id_str),),
            ).fetchone()
            if ale_row:
                ale_tvdb, ale_tmdb, ale_imdb = ale_row

                # TVDB
                if ale_tvdb and str(ale_tvdb).isdigit():
                    # one source only: a review, never a blind link (R1.14a, R3.7e)
                    outcome = tvdb_guard.offer(conn, show_id, ale_tvdb, "anime-lists")
                    if outcome == tvdb_guard.WRITTEN:
                        counts["tvdb"] += 1

                # TMDB (from anime-lists tmdb_tv) — a series id, never on a film (R3.2a)
                if ale_tmdb and media_shape != "movie":
                    before = conn.total_changes
                    _insert(show_id, "tmdb", ale_tmdb,
                            f"https://www.themoviedb.org/tv/{ale_tmdb}")
                    if conn.total_changes > before:
                        counts["tmdb"] += 1

                # IMDB (from anime-lists imdb_id)
                if ale_imdb and str(ale_imdb).strip():
                    before = conn.total_changes
                    _insert(show_id, "imdb", ale_imdb,
                            f"https://www.imdb.com/title/{ale_imdb}/")
                    if conn.total_changes > before:
                        counts["imdb"] += 1

    # ── Phase 4: TV/movie TVDB propagation (from Wikidata bridge) ──
    if wikidata_dataset:
        from lcars import wikidata
        tmdb_to_tvdb = wikidata.build_tmdb_to_tvdb_index(wikidata_dataset)
        imdb_to_tvdb = wikidata.build_imdb_to_tvdb_index(wikidata_dataset)

        tv_shows = conn.execute(
            """SELECT s.id,
                      tmdb.external_id AS tmdb_id,
                      imdb.external_id AS imdb_id
               FROM show s
               LEFT JOIN show_external_id tmdb
                 ON tmdb.show_id = s.id AND tmdb.service = 'tmdb'
               LEFT JOIN show_external_id imdb
                 ON imdb.show_id = s.id AND imdb.service = 'imdb'
               WHERE s.tracked = 1
                 AND s.tracking_space != 'anime'
                 AND NOT EXISTS (
                   SELECT 1 FROM show_external_id t
                   WHERE t.show_id = s.id AND t.service = 'tvdb'
                 )
                 AND (tmdb.external_id IS NOT NULL
                      OR imdb.external_id IS NOT NULL)"""
        ).fetchall()

        for show_id, tmdb_id, imdb_id in tv_shows:
            tvdb_id = None
            if tmdb_id:
                tvdb_id = tmdb_to_tvdb.get(tmdb_id)
            if tvdb_id is None and imdb_id:
                tvdb_id = imdb_to_tvdb.get(imdb_id)
            # one source only: a review (R1.14a, R3.7e)
            if tvdb_id and (tvdb_guard.offer(conn, show_id, tvdb_id, "wikidata")
                            == tvdb_guard.WRITTEN):
                counts["tvdb"] += 1

    conn.commit()
    return counts


# ---------------------------------------------------------------------------
# Title-matching search — find AniDB IDs for shows not in Fribb/Anime-Lists
# ---------------------------------------------------------------------------

def search_by_title(conn, query: str, *, limit: int = 10) -> list[dict]:
    """Search anidb_title for anime matching a title query.

    Searches across all languages and title types. Returns matches
    ranked by relevance:
      1. Exact match (case-insensitive)
      2. Starts-with match
      3. Contains match

    Each result includes the anidb_id, main_title, matched title/lang,
    whether an anime_list_entry exists, and a verification URL.
    """
    query_lower = query.lower().strip()
    if not query_lower:
        return []

    # Single query: LIKE is good enough for ~100k rows on SQLite
    rows = conn.execute(
        """SELECT DISTINCT t.anidb_id, t.title, t.lang, t.title_type,
                  a.main_title,
                  (SELECT 1 FROM anime_list_entry ale
                   WHERE ale.anidb_id = t.anidb_id) AS has_mapping
           FROM anidb_title t
           JOIN anidb_anime a ON t.anidb_id = a.anidb_id
           WHERE t.title LIKE ?
           LIMIT 200""",
        (f"%{query_lower}%",),
    ).fetchall()

    # Rank results
    scored = []
    seen_ids = set()
    for anidb_id, title, lang, title_type, main_title, has_mapping in rows:
        title_lower = title.lower()
        if title_lower == query_lower:
            score = 0  # exact
        elif title_lower.startswith(query_lower):
            score = 1  # starts-with
        else:
            score = 2  # contains

        # Prefer primary/official titles over synonyms/short
        if title_type in (TITLE_PRIMARY, TITLE_OFFICIAL):
            score -= 0.1

        # Prefer English/romaji matches
        if lang in ("en", "x-jat"):
            score -= 0.05

        # Deduplicate by anidb_id — keep best match
        if anidb_id in seen_ids:
            continue
        seen_ids.add(anidb_id)

        scored.append({
            "anidb_id": anidb_id,
            "main_title": main_title,
            "matched_title": title,
            "matched_lang": lang,
            "has_tvdb_mapping": bool(has_mapping),
            "url": f"https://anidb.net/anime/{anidb_id}",
            "search_url": f"https://anidb.net/anime/?adb.search={query}",
        })

    scored.sort(key=lambda x: (
        x["anidb_id"] not in seen_ids,  # always False, just for type
        0 if x["matched_title"].lower() == query_lower else
        1 if x["matched_title"].lower().startswith(query_lower) else 2,
    ))

    return scored[:limit]


def suggest_anidb_id(conn, show_id: str) -> list[dict]:
    """Suggest AniDB IDs for a show by matching its titles.

    Tries romaji, English, and native titles from the show row, plus
    any synonyms. Also tries base titles (before colon/subtitle) for
    better matching on sequels and specials. Returns deduplicated
    candidates from search_by_title.
    """
    show = conn.execute(
        """SELECT title_romaji, title_english, title_native
           FROM show WHERE id = ?""",
        (show_id,),
    ).fetchone()
    if not show:
        return []

    # Also check synonyms
    synonyms = conn.execute(
        "SELECT synonym FROM show_synonym WHERE show_id = ?",
        (show_id,),
    ).fetchall()

    # Build list of titles to try, including base titles (before colon)
    titles_to_try = []
    raw_titles = [t for t in show if t]
    raw_titles.extend(row[0] for row in synonyms if row[0])

    for title in raw_titles:
        titles_to_try.append(title)
        # Also try base title before colon/subtitle
        for sep in (":", " - "):
            if sep in title:
                base = title.split(sep)[0].strip()
                if len(base) >= 3 and base not in titles_to_try:
                    titles_to_try.append(base)

    # Search with each title variant, collect unique results
    candidates = {}
    for title in titles_to_try:
        results = search_by_title(conn, title, limit=5)
        for r in results:
            if r["anidb_id"] not in candidates:
                candidates[r["anidb_id"]] = r

    return list(candidates.values())[:10]


def link_anidb_manual(conn, show_id: str, anidb_id: int,
                      *, tvdb_id: str | None = None,
                      default_tvdb_season: int | None = None,
                      episode_offset: int = 0) -> dict:
    """Manually link a show to an AniDB ID.

    Creates:
      - show_external_id row (service='anidb')
      - anime_list_entry row (source='manual') if tvdb mapping provided

    Returns the created/updated records summary.
    """
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    result = {"external_id": False, "anime_list_entry": False}

    # Add show_external_id
    existing = conn.execute(
        """SELECT 1 FROM show_external_id
           WHERE show_id = ? AND service = 'anidb'""",
        (show_id,),
    ).fetchone()

    if not existing:
        conn.execute(
            """INSERT INTO show_external_id
               (show_id, service, external_id, url, created_at)
               VALUES (?, 'anidb', ?, ?, ?)""",
            (show_id, str(anidb_id),
             f"https://anidb.net/anime/{anidb_id}", now),
        )
        result["external_id"] = True
    else:
        conn.execute(
            """UPDATE show_external_id
               SET external_id = ?, url = ?
               WHERE show_id = ? AND service = 'anidb'""",
            (str(anidb_id), f"https://anidb.net/anime/{anidb_id}",
             show_id),
        )
        result["external_id"] = True

    # Add anime_list_entry if TVDB mapping provided
    if tvdb_id is not None:
        existing_entry = conn.execute(
            "SELECT id FROM anime_list_entry WHERE anidb_id = ?",
            (anidb_id,),
        ).fetchone()

        if existing_entry:
            conn.execute(
                """UPDATE anime_list_entry
                   SET tvdb_id = ?, default_tvdb_season = ?,
                       episode_offset = ?, source = 'manual',
                       fetched_at = ?
                   WHERE anidb_id = ?""",
                (tvdb_id, default_tvdb_season, episode_offset,
                 now, anidb_id),
            )
        else:
            # Get anime name from anidb_anime if available
            name_row = conn.execute(
                "SELECT main_title FROM anidb_anime WHERE anidb_id = ?",
                (anidb_id,),
            ).fetchone()
            name = name_row[0] if name_row else None

            conn.execute(
                """INSERT INTO anime_list_entry
                   (anidb_id, tvdb_id, default_tvdb_season,
                    episode_offset, name, source, fetched_at)
                   VALUES (?, ?, ?, ?, ?, 'manual', ?)""",
                (anidb_id, tvdb_id, default_tvdb_season,
                 episode_offset, name, now),
            )
        result["anime_list_entry"] = True

    conn.commit()
    return result


# ---------------------------------------------------------------------------
# Episode offset derivation — compute AniDB absolute episode numbers
# ---------------------------------------------------------------------------

def _parse_episode_map(text: str) -> list[tuple[int, int]]:
    """Parse ';anidb_ep-tvdb_ep;...' into [(anidb_ep, tvdb_ep), ...].

    Pairs where tvdb_ep is 0 mean "unmapped" — we skip those.
    """
    pairs = []
    if not text:
        return pairs
    for chunk in text.strip().strip(";").split(";"):
        chunk = chunk.strip()
        if not chunk or "-" not in chunk:
            continue
        parts = chunk.split("-", 1)
        try:
            anidb_ep = int(parts[0])
            tvdb_ep = int(parts[1])
        except ValueError:
            continue
        if tvdb_ep != 0:  # 0 means unmapped/absent on TVDB
            pairs.append((anidb_ep, tvdb_ep))
    return pairs


def _air_date_arbiter(
    conn, anidb_anime_id: int, air_date_utc: str | None, cache: dict[int, list],
    air_day: datetime.date | None = None,
) -> tuple[int, int] | None:
    """Match an LCARS episode to a real AniDB episode by broadcast date,
    within the anime the community mapping already picked. See
    derive_episode_mappings' own call-site comment for the full "why."

    Confident only on a same-day-or-adjacent-day match against exactly
    one AniDB *regular* (anidb_season=1) episode for that anime — no
    date, no match within the window, or more than one regular episode
    landing in it all return None rather than guess, same "never guess"
    convention this module uses everywhere else. Deliberately date-only
    (not time-of-day): AniDB's own `airdate` is a bare date, and
    TVDB/Sonarr frequently stamps a fixed same-day broadcast time that
    doesn't correspond to anything AniDB records, so comparing times
    would only ever produce false non-matches.

    **±1 day, not exact-only** (2026-09-22, found live on HUNTER×HUNTER):
    LCARS's own stored dates ran a consistent one calendar day *earlier*
    than AniDB's real dates across an entire show — a JST/UTC
    date-boundary normalization difference between how Sonarr/TVDB and
    AniDB each record the same real broadcast, not a wrong date on
    either side. An exact-day-only match left an already-correct
    mapping permanently unlocked. The window is still narrow enough
    (a single day either side) that it only ever absorbs this exact
    known class of skew — a real week-scale schedule slip still won't
    accidentally match, and the "must be exactly one candidate" rule
    still refuses to guess between two real episodes that happen to
    land close together.
    """
    if not air_date_utc:
        return None
    # AniDB's `airdate` is the calendar day in Japan (R1.0e): the episode's day there, never the
    # UTC date of the instant — a 25:00 JST broadcast is the day before in UTC.
    date_part = (air_day or air_time.jst_date(air_date_utc)).isoformat()
    if anidb_anime_id not in cache:
        cache[anidb_anime_id] = conn.execute(
            "SELECT anidb_season, anidb_epno, airdate FROM anidb_episode"
            " WHERE anidb_anime_id = ?",
            (anidb_anime_id,),
        ).fetchall()
    try:
        target = datetime.date.fromisoformat(date_part)
    except ValueError:
        return None
    window = {
        (target + datetime.timedelta(days=delta)).isoformat() for delta in (-1, 0, 1)
    }
    candidates = [
        r for r in cache[anidb_anime_id]
        if r["airdate"] in window and r["anidb_season"] == 1
    ]
    if len(candidates) != 1:
        return None
    return (candidates[0]["anidb_season"], candidates[0]["anidb_epno"])


class _SeasonResolver:
    """Resolves TVDB episodes → AniDB episode numbers for one TVDB show.

    Built from all anime_list_entries sharing a TVDB ID. Handles:
      - Individual episode maps (highest priority)
      - Range-based mapping overrides
      - Default entry-level offset (fallback)
    """

    def __init__(self, entries: list[dict]):
        # entries: list of {anidb_id, default_tvdb_season, episode_offset,
        #                    mappings: [{anidb_season, tvdb_season, start,
        #                                end, offset, episode_map}]}

        # Index entries by tvdb_season → list of entries
        self._season_entries: dict[int, list[dict]] = {}
        for e in entries:
            s = e.get("default_tvdb_season")
            if s is not None:
                self._season_entries.setdefault(s, []).append(e)

        # Detect ambiguous seasons (multiple entries, same season,
        # with overlapping offset=0 — can't tell which entry owns which ep)
        self._ambiguous_seasons: set[int] = set()
        for s, elist in self._season_entries.items():
            if len(elist) <= 1:
                continue
            offsets = {e["episode_offset"] for e in elist}
            if len(offsets) < len(elist):
                # Two entries with same offset on same season → ambiguous
                self._ambiguous_seasons.add(s)

        # Pre-parse episode maps and range mappings.
        # Episode maps are indexed globally (by tvdb_season) because a
        # mapping's tvdb_season can differ from the entry's default season
        # (e.g., regular eps mapped into specials or vice versa).
        # Ranges are indexed per-entry since they apply within the entry's
        # season context.
        # Global ep_map: (tvdb_season, tvdb_ep) → (anidb_id, anidb_season, anidb_epno)
        # First-write-wins: if two entries claim the same (tvdb_s, tvdb_ep),
        # keep the first and log a collision rather than silently overwriting.
        self._global_ep_map: dict[
            tuple[int, int], tuple[int, int, int]
        ] = {}
        self._ep_map_collisions: list[tuple] = []
        self._entry_ranges: dict[int, list[tuple]] = {}
        for e in entries:
            aid = e["anidb_id"]
            ranges = []
            for m in e.get("mappings", []):
                tvdb_s = m.get("tvdb_season")
                if tvdb_s is None:
                    continue
                anidb_s = m.get("anidb_season", 1)
                if m.get("episode_map"):
                    for anidb_ep, tvdb_ep in _parse_episode_map(
                        m["episode_map"]
                    ):
                        key = (tvdb_s, tvdb_ep)
                        if key in self._global_ep_map:
                            self._ep_map_collisions.append(
                                (key, self._global_ep_map[key],
                                 (aid, anidb_s, anidb_ep))
                            )
                        else:
                            self._global_ep_map[key] = (
                                aid, anidb_s, anidb_ep,
                            )
                if m.get("start") is not None and m.get("offset") is not None:
                    # Range in AniDB space → TVDB space
                    tvdb_start = m["start"] + m["offset"]
                    tvdb_end = m["end"] + m["offset"]
                    ranges.append((tvdb_s, tvdb_start, tvdb_end, m["offset"],
                                   aid, anidb_s))
            self._entry_ranges[aid] = ranges

    def resolve(
        self, tvdb_season: int, tvdb_ep: int
    ) -> tuple[int, int, int] | None:
        """Return (anidb_anime_id, anidb_season, anidb_epno) or None.

        anidb_season distinguishes regular episodes (1) from specials (0).
        """
        # Priority 1: individual episode maps (checked globally)
        hit = self._global_ep_map.get((tvdb_season, tvdb_ep))
        if hit is not None:
            return hit

        if tvdb_season in self._ambiguous_seasons:
            return None

        entries = self._season_entries.get(tvdb_season, [])
        if not entries:
            return None

        # Priority 2: range-based mappings
        for e in entries:
            for r_tvdb_s, r_start, r_end, r_offset, r_aid, r_as in (
                self._entry_ranges.get(e["anidb_id"], [])
            ):
                if r_tvdb_s == tvdb_season and r_start <= tvdb_ep <= r_end:
                    return (r_aid, r_as, tvdb_ep - r_offset)

        # Priority 3: default offset — pick the entry whose season matches
        if len(entries) == 1:
            e = entries[0]
            return (e["anidb_id"], 1, tvdb_ep - e["episode_offset"])

        # Multiple entries on same season with different offsets:
        # the offset partitions the range. Entry with offset O covers
        # TVDB eps > O (relative to previous entry's boundary).
        # Sort by offset ascending and pick the last one whose offset
        # boundary allows this episode.
        sorted_entries = sorted(entries, key=lambda x: x["episode_offset"])
        for e in reversed(sorted_entries):
            # Episode must be > offset (offset episodes belong to prev entry)
            if tvdb_ep > e["episode_offset"]:
                return (e["anidb_id"], 1, tvdb_ep - e["episode_offset"])

        # Fallback to first entry
        e = sorted_entries[0]
        return (e["anidb_id"], 1, tvdb_ep - e["episode_offset"])


def derive_episode_mappings(conn) -> dict:
    """Derive AniDB episode numbers for all tracked anime episodes.

    Walks every tracked anime show with an AniDB external ID, finds the
    matching Anime-Lists entry, resolves each regular episode to its AniDB
    absolute episode number, and writes the result to episode_anidb_mapping.

    **2026-09-21**: `stats["mismatches"]`/`["mismatch_details"]` compare
    against the existing (Sonarr-derived) `absolute_number` and go
    nowhere downstream — tried wiring this to `pending_review`
    (`field='absolute_number_anidb'`) the same way `identity_mismatch.py`
    does, dry-ran it against the real production snapshot first, and it
    would have flagged 1147 episodes on the first run. Investigated why:
    `existing_abs` (Sonarr's own absolute count) and `anidb_epno`
    (AniDB's own, independent absolute count) are two different
    numbering schemes that are *supposed* to differ whenever a show has
    any split-cour offset or special-episode interleaving — confirmed by
    this module's own Chobits unit-test fixture, hand-verified *correct*
    data whose own episodes still "mismatch" 16 of 24 times. This was
    never a valid "is this wrong" signal, not just a noisy one, so the
    wiring was reverted rather than shipped with a bad threshold — see
    NEXT_UP.md for the full note. A real version of this check would
    need to flag an implausible *derived* value (negative/zero/out-of-
    range), not a difference from Sonarr's own number.

    Returns stats: {mapped, skipped, mismatches, shows_processed,
                    shows_skipped_no_entry}.
    """
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    stats = {
        "mapped": 0,
        "skipped": 0,
        "mismatches": 0,
        "shows_processed": 0,
        "shows_skipped_no_entry": 0,
        "mismatch_details": [],
    }

    # Get tracked anime shows with AniDB external IDs
    shows = conn.execute(
        """SELECT s.id, sei.external_id
           FROM show s
           JOIN show_external_id sei ON sei.show_id = s.id
             AND sei.service = 'anidb'
           WHERE s.tracked = 1 AND s.tracking_space = 'anime'"""
    ).fetchall()

    # Cache: tvdb_id → list of anime_list_entry dicts (with mappings)
    _tvdb_cache: dict[str, list[dict]] = {}
    # Cache: anidb_anime_id → its own real anidb_episode rows (for the
    # air-date arbiter below).
    _anidb_ep_cache: dict[int, list] = {}

    for show_id, anidb_id_str in shows:
        anidb_id = int(anidb_id_str)

        # Get the primary anime_list_entry for this anidb_id
        entry_row = conn.execute(
            """SELECT id, anidb_id, tvdb_id, default_tvdb_season,
                      episode_offset
               FROM anime_list_entry WHERE anidb_id = ?""",
            (anidb_id,),
        ).fetchone()
        if not entry_row:
            stats["shows_skipped_no_entry"] += 1
            continue

        tvdb_id = entry_row[2]
        if not tvdb_id or not tvdb_id.isdigit():
            stats["shows_skipped_no_entry"] += 1
            continue

        # Get all entries for this TVDB ID (for multi-season resolution)
        if tvdb_id not in _tvdb_cache:
            _tvdb_cache[tvdb_id] = _load_entries_for_tvdb(conn, tvdb_id)

        resolver = _SeasonResolver(_tvdb_cache[tvdb_id])

        # Get all regular episodes for this show
        # 2026-09-23 — Anime-Lists is keyed on *TVDB* coordinates, so the
        # resolver gets Sonarr's raw season/episode (captured by
        # sonarr_match), never LCARS's display numbering: once LCARS
        # subdivides a season those differ (Slime: TVDB S2 -> LCARS S2+S3
        # put every later LCARS season one ahead, and LCARS S4 — the 2024
        # season — was mapped to AniDB's 2026 entry). Display numbering is
        # only a fallback for a row never captured on a show whose
        # numbering nothing shows has diverged.
        #
        # The air-date arbiter gets an *independent* date only: Sonarr's
        # raw one, else a stored date whose source doesn't itself follow
        # this mapping. An AniList-sourced date comes from
        # `season.anilist_id`, derived from this very mapping, so locking
        # against it is circular — that is exactly how Slime S4's wrong
        # AniDB entry got locked as 'air_date_confirmed' (AniList had
        # already written the 2026 dates onto it). A date set by hand is no
        # evidence either: it may be an early streaming date (2026-12-29).
        diverged = sonarr_match.show_numbering_diverged(conn, show_id)
        manual_anidb = _manual_season_anidb_ids(conn, show_id)

        def other_seasons_anidb(season_number, _m=manual_anidb):
            return {aid for n, aid in _m.items() if n != season_number}

        episodes = conn.execute(
            """SELECT id, season, episode, absolute_number,
                      sonarr_season, sonarr_episode,
                      COALESCE(air_date_raw_sonarr,
                               CASE WHEN air_date_source IN ('anilist', 'anidb', 'manual')
                                    THEN NULL ELSE air_date_utc END),
                      CASE WHEN air_date_raw_sonarr IS NOT NULL
                           THEN air_raw_sonarr_precision ELSE air_precision END,
                      CASE WHEN air_date_raw_sonarr IS NOT NULL
                           THEN air_raw_sonarr_local_date ELSE air_local_date END
               FROM episode
               WHERE show_id = ? AND kind = 'regular'""",
            (show_id,),
        ).fetchall()

        for (ep_id, lcars_season, lcars_ep, existing_abs, sonarr_season,
             sonarr_episode, air_date_utc, air_precision, air_local) in episodes:
            if sonarr_season is not None and sonarr_episode is not None:
                season, ep_num = sonarr_season, sonarr_episode
            elif diverged:
                stats["skipped"] += 1
                continue
            else:
                season, ep_num = lcars_season, lcars_ep
            # A row already locked by a previous air-date arbitration is
            # never revisited -- "lock those as confirmed, no further
            # changes" (2026-09-22). Checked before doing any resolution
            # work, not just before the write, so a locked row costs
            # nothing extra on repeat ticks.
            already_locked = conn.execute(
                "SELECT 1 FROM episode_anidb_mapping"
                " WHERE episode_id = ? AND confidence = 'air_date_confirmed'",
                (ep_id,),
            ).fetchone()
            if already_locked is not None:
                stats["mapped"] += 1
                continue

            result = resolver.resolve(season, ep_num)
            if result is None:
                stats["skipped"] += 1
                continue

            anidb_anime_id, anidb_season, anidb_epno = result

            # 2026-09-23 — a human-confirmed season link beats a stale
            # community list. Chitose S2: TVDB/Anime-Lists still file the
            # 2026 season as S1 episodes 14-15, so the resolver put LCARS
            # S2's episodes on AniDB 18811 — the entry LCARS S1's own
            # manual link owns — while S2's manual link (AniList 198727)
            # is AniDB 20240. Only fires on that exact contradiction (the
            # resolver's entry belongs to a *different* manually-linked
            # season); a genuine split-cour season spanning two entries,
            # neither owned by another season, is left alone.
            own_anidb = manual_anidb.get(lcars_season)
            if (
                own_anidb is not None
                and anidb_season == 1
                and anidb_anime_id != own_anidb
                and anidb_anime_id in other_seasons_anidb(lcars_season)
            ):
                anidb_anime_id, anidb_epno = own_anidb, lcars_ep

            # Air-date arbiter (2026-09-22, per the user's own standing
            # rule since Memory Alpha's inception: when there's a real
            # conflict in episode ordering, the true broadcast/release
            # date wins). Found live: Bakemonogatari's own community
            # episode_map derived nonsense values (402-409) for a
            # release AniDB itself only has 2 real episodes for — TVDB
            # had split the same 2-day compilation release into more,
            # finer-grained episodes than AniDB tracks. Matching by
            # real air date instead correctly collapses LCARS's several
            # same-day episodes onto AniDB's one real episode for that
            # day, rather than trusting an offset/episode_map that
            # wasn't built for this split. Confident only on an exact,
            # unambiguous same-day match against a REGULAR AniDB
            # episode — anything else (no data, multiple candidates on
            # the same day) makes no claim and falls back to the
            # community-mapping result, never guesses.
            confidence = "auto"
            air_date_result = _air_date_arbiter(
                conn, anidb_anime_id, air_date_utc, _anidb_ep_cache,
                air_day=air_time.day_in_japan(air_date_utc, air_precision, air_local),
            )
            if air_date_result is not None:
                anidb_season, anidb_epno = air_date_result
                confidence = "air_date_confirmed"

            # Write to mapping table. A locked row is excluded above, so
            # this ON CONFLICT only ever touches still-'auto' rows.
            conn.execute(
                """INSERT INTO episode_anidb_mapping
                   (episode_id, anidb_anime_id, anidb_season, anidb_epno,
                    confidence, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (episode_id) DO UPDATE SET
                     anidb_anime_id = excluded.anidb_anime_id,
                     anidb_season = excluded.anidb_season,
                     anidb_epno = excluded.anidb_epno,
                     confidence = excluded.confidence""",
                (ep_id, anidb_anime_id, anidb_season, anidb_epno,
                 confidence, now),
            )
            stats["mapped"] += 1

            # Compare with existing absolute_number (regulars only)
            if (
                anidb_season == 1
                and existing_abs is not None
                and int(existing_abs) != anidb_epno
            ):
                stats["mismatches"] += 1
                if len(stats["mismatch_details"]) < 50:
                    stats["mismatch_details"].append({
                        "show_id": show_id,
                        "episode_id": ep_id,
                        "season": lcars_season,
                        "episode": lcars_ep,
                        "existing_abs": existing_abs,
                        "derived_anidb": anidb_epno,
                        "anidb_anime_id": anidb_anime_id,
                    })

        # 2026-09-23 — never two episodes on one AniDB episode when one of
        # them is date-confirmed: a TVDB-only extra (Bookworm's 08-28 slot,
        # which AniDB doesn't list) fell back to the community offset and
        # landed on the same AniDB episode the next week's real broadcast
        # is confirmed to. The confirmed row wins; the guess makes no claim.
        conn.execute(
            """DELETE FROM episode_anidb_mapping
               WHERE confidence = 'auto'
                 AND episode_id IN (SELECT id FROM episode WHERE show_id = ?)
                 AND EXISTS (
                   SELECT 1 FROM episode_anidb_mapping c
                   JOIN episode ce ON ce.id = c.episode_id
                   WHERE ce.show_id = ? AND c.confidence = 'air_date_confirmed'
                     AND c.episode_id <> episode_anidb_mapping.episode_id
                     AND c.anidb_anime_id = episode_anidb_mapping.anidb_anime_id
                     AND c.anidb_season = episode_anidb_mapping.anidb_season
                     AND c.anidb_epno = episode_anidb_mapping.anidb_epno)""",
            (show_id, show_id),
        )

        stats["shows_processed"] += 1

    conn.commit()
    return stats


def _manual_season_anidb_ids(conn, show_id: str) -> dict[int, int]:
    """{LCARS season_number: AniDB id} for this show's manual_override
    seasons, resolved from their AniList id through Fribb. A season whose
    AniList id maps to no single AniDB id is simply absent."""
    rows = conn.execute(
        "SELECT season_number, anilist_id FROM season"
        " WHERE show_id = ? AND manual_override = 1 AND season_number > 0"
        "   AND anilist_id IS NOT NULL",
        (show_id,),
    ).fetchall()
    if not rows:
        return {}
    try:
        index = fribb.build_anilist_index(fribb.load_dataset())
    except Exception:
        log.warning("Fribb dataset unavailable; manual season links not applied this pass")
        return {}
    result = {}
    for season_number, anilist_id in rows:
        anidb_ids = {
            c["anidb_id"] for c in index.get(anilist_id, []) if c.get("anidb_id")
        }
        if len(anidb_ids) == 1:
            result[season_number] = anidb_ids.pop()
    return result


def anidb_ids_for_tvdb_coords(conn, tvdb_id, coords) -> set[int]:
    """The distinct AniDB anime ids Anime-Lists resolves a set of real
    TVDB `(season, episode)` coordinates to (regular episodes only).
    Used by `season_mapping.reconcile_season` to derive a season's
    identity from Memory Alpha (TVDB coords -> AniDB -> Fribb) instead
    of assuming LCARS's season number is TVDB's."""
    resolver = _SeasonResolver(_load_entries_for_tvdb(conn, str(tvdb_id)))
    found: set[int] = set()
    for tvdb_season, tvdb_ep in coords:
        if not tvdb_season:
            continue
        result = resolver.resolve(tvdb_season, tvdb_ep)
        if result is not None and result[1] == 1:
            found.add(result[0])
    return found


def _load_entries_for_tvdb(conn, tvdb_id: str) -> list[dict]:
    """Load all anime_list_entries for a TVDB ID, with their mappings."""
    entry_rows = conn.execute(
        """SELECT id, anidb_id, tvdb_id, default_tvdb_season, episode_offset
           FROM anime_list_entry WHERE tvdb_id = ?""",
        (tvdb_id,),
    ).fetchall()

    entries = []
    for eid, aid, _tvdb, dts, eo in entry_rows:
        mapping_rows = conn.execute(
            """SELECT anidb_season, tvdb_season, start, "end", offset,
                      episode_map
               FROM anime_list_mapping WHERE entry_id = ?""",
            (eid,),
        ).fetchall()
        mappings = [
            {
                "anidb_season": r[0],
                "tvdb_season": r[1],
                "start": r[2],
                "end": r[3],
                "offset": r[4],
                "episode_map": r[5],
            }
            for r in mapping_rows
        ]
        entries.append({
            "anidb_id": aid,
            "default_tvdb_season": dts,
            "episode_offset": eo,
            "mappings": mappings,
        })

    return entries


# ---------------------------------------------------------------------------
# AniDB HTTP API — per-anime episode fetch (client=memalpha)
# ---------------------------------------------------------------------------

ANIDB_API_URL = "http://api.anidb.net:9001/httpapi"
ANIDB_CLIENT = "memalpha"
ANIDB_CLIENT_VER = 1
ANIDB_RATE_LIMIT_SECONDS = 4.0  # AniDB asks >= 2 s; 4 s stays well clear (user 09-30)
ANIDB_REFRESH_DAYS = 7  # a watching/planned anime is re-fetched about once in this many days
ANIDB_REFRESH_FLOOR_DAYS = 6  # ...and never sooner than this: AniDB is strict on request volume
ANIDB_BAN_BACKOFF_SECONDS = 24 * 3600
_banned_until: float = 0.0  # in-process: a restart forgets it (one request, then back off)
ANIDB_DAILY_CAP = 200  # anime per UTC day (user, 2026-09-28)
ANIDB_REFRESH_MAX_PER_CLICK = 5  # the per-show refresh button: one click, at most this many anime

# Module-level timestamp for rate limiting across calls within one tick.
_last_api_call: float = 0.0


def _anidb_api_params(anidb_id: int) -> dict:
    return {
        "request": "anime",
        "client": ANIDB_CLIENT,
        "clientver": str(ANIDB_CLIENT_VER),
        "protover": "1",
        "aid": str(anidb_id),
    }


# AniDB epno type → our anidb_season convention
_EPNO_TYPE_TO_SEASON = {
    1: 1,  # regular
    2: 0,  # special
}


def fetch_anime_episodes(
    anidb_id: int, *, client: httpx.Client | None = None
) -> list[dict] | str | None:
    """Fetch per-episode data from the AniDB HTTP API.

    Returns:
      - list[dict]: episodes on success (may be empty if anime has
        only credits/trailers)
      - "BANNED": ban/client error — caller must abort remaining shows
      - "NOT_FOUND": AniDB returned a non-ban error (anime missing,
        deleted, etc.) — safe to tombstone, won't resolve on retry
      - None: transport/parse error — DO NOT tombstone, retry next tick
    """
    global _last_api_call

    # Rate limiting
    elapsed = time.time() - _last_api_call
    if elapsed < ANIDB_RATE_LIMIT_SECONDS:
        time.sleep(ANIDB_RATE_LIMIT_SECONDS - elapsed)

    owns_client = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        response = client.get(
            ANIDB_API_URL, params=_anidb_api_params(anidb_id)
        )
        _last_api_call = time.time()
        response.raise_for_status()
    except httpx.HTTPError as e:
        _last_api_call = time.time()
        log.warning("AniDB HTTP error for aid=%d: %s", anidb_id, e)
        return None  # transport error — retry next tick
    finally:
        if owns_client:
            client.close()

    # AniDB returns errors as XML <error> with HTTP 200
    body = response.text
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        log.warning("AniDB unparseable response for aid=%d", anidb_id)
        return None  # parse error — retry next tick

    if root.tag == "error":
        error_text = (root.text or "").strip().lower()
        if "banned" in error_text or "client" in error_text:
            log.error("AniDB ban/client error: %s", root.text)
            return "BANNED"
        log.info("AniDB error for aid=%d: %s", anidb_id, root.text)
        return "NOT_FOUND"  # permanent — safe to tombstone

    return _parse_episodes_xml(root)


def _parse_episodes_xml(root: ET.Element) -> list[dict]:
    """Extract episode data from the <anime> XML response."""
    episodes = []
    eps_el = root.find("episodes")
    if eps_el is None:
        return episodes

    for ep_el in eps_el.findall("episode"):
        epno_el = ep_el.find("epno")
        if epno_el is None:
            continue

        epno_type = int(epno_el.get("type", "1"))
        anidb_season = _EPNO_TYPE_TO_SEASON.get(epno_type)
        if anidb_season is None:
            # Skip credits (type 3), trailers (type 4), etc.
            continue

        epno_text = (epno_el.text or "").strip()
        # Strip letter prefix: S1→1, C1→1, T1→1
        epno_digits = epno_text.lstrip("SCTscto")
        try:
            epno = int(epno_digits)
        except ValueError:
            continue

        # Titles
        title_en = None
        title_ja = None
        title_romaji = None
        for title_el in ep_el.findall("title"):
            lang = title_el.get("{http://www.w3.org/XML/1998/namespace}lang",
                                title_el.get("lang", ""))
            text = (title_el.text or "").strip()
            if not text:
                continue
            if lang == "en" and title_en is None:
                title_en = text
            elif lang == "ja" and title_ja is None:
                title_ja = text
            elif lang == "x-jat" and title_romaji is None:
                title_romaji = text

        # Airdate and length
        airdate_el = ep_el.find("airdate")
        airdate = (airdate_el.text.strip()
                   if airdate_el is not None and airdate_el.text else None)

        length_el = ep_el.find("length")
        length = None
        if length_el is not None and length_el.text:
            try:
                length = int(length_el.text.strip())
            except ValueError:
                pass

        episodes.append({
            "anidb_season": anidb_season,
            "anidb_epno": epno,
            "title_en": title_en,
            "title_ja": title_ja,
            "title_romaji": title_romaji,
            "airdate": airdate,
            "length_minutes": length,
        })

    return episodes


def ingest_anime_episodes(
    conn, anidb_anime_id: int, episodes: list[dict], fetched_at: str
) -> int:
    """Write parsed AniDB episodes into the anidb_episode table.

    Returns number of rows written.
    """
    count = 0
    for ep in episodes:
        conn.execute(
            """INSERT INTO anidb_episode
               (anidb_anime_id, anidb_season, anidb_epno,
                title_en, title_ja, title_romaji,
                airdate, length_minutes, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (anidb_anime_id, anidb_season, anidb_epno)
               DO UPDATE SET
                 title_en = excluded.title_en,
                 title_ja = excluded.title_ja,
                 title_romaji = excluded.title_romaji,
                 airdate = excluded.airdate,
                 length_minutes = excluded.length_minutes,
                 fetched_at = excluded.fetched_at""",
            (
                anidb_anime_id,
                ep["anidb_season"],
                ep["anidb_epno"],
                ep["title_en"],
                ep["title_ja"],
                ep["title_romaji"],
                ep["airdate"],
                ep["length_minutes"],
                fetched_at,
            ),
        )
        count += 1
    conn.commit()
    return count


def _write_tombstone(conn, anidb_anime_id: int, fetched_at: str):
    """Insert a placeholder row so the NOT EXISTS check skips this anime."""
    conn.execute(
        """INSERT INTO anidb_episode
           (anidb_anime_id, anidb_season, anidb_epno, fetched_at)
           VALUES (?, 1, 0, ?)
           ON CONFLICT (anidb_anime_id, anidb_season, anidb_epno)
           DO UPDATE SET fetched_at = excluded.fetched_at""",
        (anidb_anime_id, fetched_at),
    )
    conn.commit()


_WANTED_SQL = """WITH wanted AS (
              SELECT ale.anidb_id AS aid, {rank} AS rk
              FROM show sh
              JOIN show_external_id x ON x.show_id = sh.id AND x.service = 'tvdb'
              JOIN anime_list_entry ale ON ale.tvdb_id = x.external_id
              WHERE sh.tracked = 1 AND sh.tracking_space = 'anime'
              UNION ALL
              SELECT CAST(x.external_id AS INTEGER), {rank}
              FROM show sh JOIN show_external_id x ON x.show_id = sh.id AND x.service = 'anidb'
              WHERE sh.tracked = 1 AND sh.tracking_space = 'anime'),
            best AS (SELECT aid, MIN(rk) AS rk FROM wanted WHERE aid > 0 GROUP BY aid)"""
_RANK_SQL = "CASE sh.status WHEN 'watching' THEN 0 WHEN 'planned' THEN 1 ELSE 2 END"


def refresh_target(conn) -> int:
    """How many anime to refresh per day: the watching/planned anime spread evenly over
    ANIDB_REFRESH_DAYS (423 → 61, 500 → 72). Recomputed on every call, so adding or finishing
    shows moves the target by itself and the refreshes never bunch up (user 2026-10-11)."""
    n = conn.execute(
        _WANTED_SQL.format(rank=_RANK_SQL) + " SELECT COUNT(*) FROM best WHERE rk <= 1"
    ).fetchone()[0]
    return -(-n // ANIDB_REFRESH_DAYS)


def drip_queue(conn, limit: int, now: str, refresh_room: int | None = None) -> list[int]:
    """The AniDB anime to fetch next (user order 2026-09-28/30): every AniDB id behind a tracked
    anime show (TVDB → anime-lists, or an AniDB id the show holds). First the ones with no
    data — watching shows, then planned, then the rest; then refreshes — anime of watching or
    planned shows whose data is older than ANIDB_REFRESH_FLOOR_DAYS, watching before planned,
    oldest first within each. `refresh_room` caps the refreshes (the day's target minus what
    was already fetched today); None = no cap. Backlog fetches use the room too."""
    if limit <= 0:
        return []
    cutoff = util.add_days(now, -ANIDB_REFRESH_FLOOR_DAYS)
    rows = conn.execute(
        _WANTED_SQL.format(rank=_RANK_SQL) + """,
            have AS (SELECT anidb_anime_id AS aid, MAX(fetched_at) AS at FROM anidb_episode
                     GROUP BY anidb_anime_id)
            SELECT b.aid, h.aid IS NOT NULL FROM best b LEFT JOIN have h ON h.aid = b.aid
            WHERE h.aid IS NULL OR (b.rk <= 1 AND h.at < ?)
            ORDER BY h.aid IS NOT NULL, b.rk, h.at, b.aid""",
        (cutoff,),
    ).fetchall()
    backlog = [r[0] for r in rows if not r[1]][:limit]
    refreshes = [r[0] for r in rows if r[1]]
    if refresh_room is not None:
        refreshes = refreshes[:max(0, refresh_room - len(backlog))]
    return (backlog + refreshes)[:limit]


def _fetch_and_store_anime(conn, client, anidb_id: int, now: str, stats: dict) -> bool:
    """One AniDB anime: fetch, then store (or tombstone, or leave for a retry). Shared by the
    drip and the per-show refresh so both follow exactly the same ban/tombstone rules.
    Returns True when AniDB banned us — the caller must stop asking."""
    global _banned_until
    from lcars import service_health

    result = fetch_anime_episodes(anidb_id, client=client)

    if result == "BANNED":
        stats["banned"] = True
        _banned_until = time.time() + ANIDB_BAN_BACKOFF_SECONDS
        service_health.record_failure(conn, "anidb", "client banned")
        conn.commit()
        log.error("AniDB ban detected, aborting drip fetch")
        return True

    if result is None:
        # Transport/parse error — don't tombstone, retry next tick
        stats["skipped"] += 1
        return False

    if result == "NOT_FOUND":
        # Permanent error — tombstone so we don't retry
        stats["skipped"] += 1
        _write_tombstone(conn, anidb_id, now)
        return False

    if not result:
        # Empty list (all credits/trailers) — tombstone too
        stats["skipped"] += 1
        _write_tombstone(conn, anidb_id, now)
        return False

    count = ingest_anime_episodes(conn, anidb_id, result, now)
    stats["fetched"] += 1
    stats["episodes_stored"] += count
    log.info("AniDB drip: aid=%d → %d episodes stored", anidb_id, count)
    return False


def drip_fetch_episodes(conn, *, limit: int = 5) -> dict:
    return pieces.all_at_once(drip_steps(conn, limit=limit))


def drip_steps(conn, *, limit: int = 5):
    """Fetch AniDB episodes for up to `limit` anime from `drip_queue`: the backlog first, then
    refreshes of watching/planned shows, at most `refresh_target` anime per UTC day so the
    weekly refreshes are spread evenly. At most ANIDB_DAILY_CAP anime per UTC day in all
    (refreshes count); after a ban, nothing is asked for ANIDB_BAN_BACKOFF_SECONDS.
    Returns stats: {fetched, episodes_stored, skipped, banned}.
    """
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    stats = {"fetched": 0, "episodes_stored": 0, "skipped": 0,
             "banned": False}
    if time.time() < _banned_until:
        return stats  # banned recently: asking again only extends the ban
    # AniDB bans an IP after ~250 requests (2026-09-28, twice): at most
    # ANIDB_DAILY_CAP anime per UTC day, counted from what was stored today.
    fetched_today = conn.execute(
        "SELECT COUNT(DISTINCT anidb_anime_id) FROM anidb_episode WHERE fetched_at >= ?",
        (now[:10],),
    ).fetchone()[0]
    refresh_room = max(0, refresh_target(conn) - fetched_today)
    limit = min(limit, max(0, ANIDB_DAILY_CAP - fetched_today))
    rows = [(aid,) for aid in drip_queue(conn, limit, now, refresh_room)]
    if not rows:
        return stats

    client = httpx.Client(timeout=30.0)
    try:
        for (anidb_id,) in rows:
            yield "AniDB drip"
            if conn.execute(
                "SELECT 1 FROM anidb_episode WHERE anidb_anime_id = ? AND fetched_at >= ? LIMIT 1",
                (anidb_id, now),
            ).fetchone():
                continue  # the show page's refresh button fetched it in between
            if time.time() < _banned_until:
                break
            if _fetch_and_store_anime(conn, client, anidb_id, now, stats):
                break
    finally:
        client.close()

    return stats


def anidb_ids_for_show(conn, show_id: str) -> list[int]:
    """The AniDB anime behind one show: TVDB → anime-lists, plus an AniDB id the show holds
    (the same two routes `drip_queue` uses for every tracked anime show)."""
    rows = conn.execute(
        """SELECT ale.anidb_id AS aid
           FROM show_external_id x JOIN anime_list_entry ale ON ale.tvdb_id = x.external_id
           WHERE x.show_id = ? AND x.service = 'tvdb'
           UNION
           SELECT CAST(x.external_id AS INTEGER) FROM show_external_id x
           WHERE x.show_id = ? AND x.service = 'anidb'""",
        (show_id, show_id),
    ).fetchall()
    return sorted({r[0] for r in rows if r[0] and r[0] > 0})


def refresh_anime_now(conn, anidb_ids: list[int]) -> dict:
    """The per-show refresh button's AniDB step. Same limits as the drip, because it shares its
    state: nothing during the ban back-off, nothing past ANIDB_DAILY_CAP anime today, and
    nothing for an anime fetched in the last 24 h (AniDB asks not to re-request the same
    anime) — and at most ANIDB_REFRESH_MAX_PER_CLICK anime per call. Returns the drip's stats
    plus `refused` (why anything was held back), `recent` (skipped as fetched in the last 24 h)
    and `left` (not fetched this time because of the per-click limit)."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    stats = {"fetched": 0, "episodes_stored": 0, "skipped": 0, "banned": False,
             "recent": 0, "left": 0, "refused": None}
    if not anidb_ids:
        return stats
    if time.time() < _banned_until:
        stats["refused"] = "AniDB banned this server recently — not asking again for 24 h"
        return stats
    fetched_today = conn.execute(
        "SELECT COUNT(DISTINCT anidb_anime_id) FROM anidb_episode WHERE fetched_at >= ?",
        (now[:10],),
    ).fetchone()[0]
    room = max(0, ANIDB_DAILY_CAP - fetched_today)
    day_ago = util.add_days(now, -1)
    todo = []
    for aid in anidb_ids:
        last = conn.execute(
            "SELECT MAX(fetched_at) FROM anidb_episode WHERE anidb_anime_id = ?", (aid,)
        ).fetchone()[0]
        if last is not None and last >= day_ago:
            stats["recent"] += 1
        else:
            todo.append((last or "", aid))  # never fetched sorts first, then the oldest
    todo = [aid for _last, aid in sorted(todo)]
    # One click never holds the (single-threaded) server for a franchise's worth of 4 s calls
    # (Pokémon has 65 AniDB entries): the drip's batch size, the rest on the next click or the drip.
    stats["left"] = max(0, len(todo) - ANIDB_REFRESH_MAX_PER_CLICK)
    todo = todo[:ANIDB_REFRESH_MAX_PER_CLICK]
    if len(todo) > room:
        stats["refused"] = (
            f"AniDB's daily limit ({ANIDB_DAILY_CAP}) is used up for today"
            if room == 0 else f"only {room} AniDB request(s) left today"
        )
        todo = todo[:room]
    if not todo:
        return stats
    client = httpx.Client(timeout=30.0)
    try:
        for aid in todo:
            if _fetch_and_store_anime(conn, client, aid, now, stats):
                break
    finally:
        client.close()
    return stats


def fill_title_gaps(conn) -> int:
    """Fill episode.title IS NULL from AniDB English titles via mapping.

    Same NULL-only guard as metadata.py's Sonarr title write — never
    overwrites an existing title.
    """
    cursor = conn.execute(
        """UPDATE episode SET title = ae.title_en
           FROM episode_anidb_mapping m
           JOIN anidb_episode ae
             ON ae.anidb_anime_id = m.anidb_anime_id
             AND ae.anidb_season = m.anidb_season
             AND ae.anidb_epno = m.anidb_epno
           WHERE episode.id = m.episode_id
             AND episode.title IS NULL
             AND ae.title_en IS NOT NULL
             AND ae.title_en != ''"""
    )
    filled = cursor.rowcount
    conn.commit()  # unconditional: a no-op write still holds the lock
    if filled:
        log.info("Filled %d episode title gaps from AniDB", filled)
    return filled


def fill_airdate_gaps_anidb(conn) -> int:
    """Fill episode.air_date_utc IS NULL from AniDB episode airdates.

    Joins through episode_anidb_mapping → anidb_episode.  NULL-only —
    never overwrites existing airdates.  Stamps air_date_source = 'anidb'.
    """
    # Same FROM shape as fill_title_gaps — episode_anidb_mapping JOIN
    # anidb_episode, filtered to episode.id = m.episode_id.
    # AniDB's date is the Japanese calendar day: a date, not an instant (R1.0e)
    cursor = conn.execute(
        f"""UPDATE episode SET
             air_date_utc = ae.airdate || 'T00:00:00Z',
             air_date_source = 'anidb',
             air_precision = 'date',
             air_local_date = ae.airdate,
             air_aired_at = {air_time.aired_at_from_date_sql('ae.airdate')}
           FROM episode_anidb_mapping m, anidb_episode ae
           WHERE ae.anidb_anime_id = m.anidb_anime_id
             AND ae.anidb_season = m.anidb_season
             AND ae.anidb_epno = m.anidb_epno
             AND episode.id = m.episode_id
             AND episode.air_date_utc IS NULL
             AND NOT {air_time.LOCKED_SQL}
             AND ae.airdate IS NOT NULL
             AND ae.airdate != ''"""
    )
    filled = cursor.rowcount
    conn.commit()  # unconditional: a no-op write still holds the lock
    if filled:
        log.info("Filled %d episode airdate gaps from AniDB", filled)
    return filled


def poll_memory_alpha(conn) -> dict:
    """The whole Memory Alpha pass without a stop (the server runs it in pieces)."""
    return pieces.all_at_once(memory_alpha_steps(conn))


def memory_alpha_steps(conn):
    """Ops loop entry point — refresh datasets if stale, re-derive
    mappings if data changed, drip-fetch episode data from AniDB API.
    A generator (pieces.py): each `yield` names the step that just ended.

    Returns combined result for the GraphQL mutation.
    """
    from lcars import anime_lists, arm, fribb, syoboi, tvmaze, wikidata

    result = {
        "datasets_refreshed": False,
        "anime_list_entries": 0,
        "anidb_titles": 0,
        "anidb_ids_seeded": 0,
        "episodes_mapped": 0,
        "ids_propagated": 0,
        "season_rows_created": 0,
        "episode_season_ids_linked": 0,
        "drip_fetched": 0,
        "drip_episodes_stored": 0,
        "title_gaps_filled": 0,
        "tvmaze_drip_fetched": 0,
        "tvmaze_episodes_stored": 0,
        "syoboi_tids_seeded": 0,
        "syoboi_programs_fetched": 0,
        "syoboi_airdates_rewired": 0,
        "airdate_gaps_filled": 0,
        "same_tvdb_duplicates_found": 0,
        "same_tvdb_consolidations_performed": 0,
    }

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # ── 1. Refresh datasets only if stale ──
    al_stale = anime_lists._dataset_is_stale(
        anime_lists.DATASET_CACHE_PATH, anime_lists.DATASET_MAX_AGE_SECONDS
    )
    titles_stale = _dataset_is_stale(
        TITLES_CACHE_PATH, TITLES_MAX_AGE_SECONDS
    )
    wd_stale = wikidata._dataset_is_stale(
        wikidata.CACHE_PATH, wikidata.MAX_AGE_SECONDS
    )
    arm_stale = arm._dataset_is_stale()

    if al_stale or titles_stale or wd_stale or arm_stale:
        try:
            with db.undo_on_error(conn):
                result["datasets_refreshed"] = True

                # Anime-Lists XML
                al_root = anime_lists.load_xml()
                al_entries = anime_lists.parse_entries(al_root)
                al_stats = anime_lists.ingest_to_db(conn, al_entries, now)
                result["anime_list_entries"] = (
                    al_stats["inserted"] + al_stats["updated"]
                )
                yield "anime-lists"

                # AniDB titles dump
                titles = load_titles()
                anime_entries = extract_anime_entries(titles)
                t_stats = ingest_to_db(conn, titles, anime_entries, now)
                result["anidb_titles"] = t_stats["title_count"]
                yield "AniDB titles"

                # Seed AniDB IDs from Fribb
                fribb_data = fribb.load_dataset()
                result["anidb_ids_seeded"] = seed_anidb_external_ids(
                    conn, fribb_data
                )
                yield "AniDB ids"

                # Re-derive episode mappings
                mapping_stats = derive_episode_mappings(conn)
                result["episodes_mapped"] = mapping_stats["mapped"]
                yield "episode mappings"

                # Wikidata TV bridge
                if wd_stale:
                    wd_data = wikidata.load_dataset()
                    yield "Wikidata"
                    log.info("Wikidata TV bridge: %d records", len(wd_data))

                # ARM dataset (AniList↔Syoboi bridge)
                if arm_stale:
                    arm_data = arm.load_dataset()
                    log.info("ARM: %d entries", len(arm_data))
        except Exception:
            log.exception("Memory Alpha dataset refresh failed")
            # Continue to drip-fetch and title-fill regardless

    yield "before 2"
    # ── 2. Propagate cross-database IDs (every tick) ──
    # fribb.load_dataset() / wikidata.load_dataset() / arm.load_dataset()
    # use cached files, cheap
    try:
        with db.undo_on_error(conn):
            fribb_data = fribb.load_dataset()
            try:
                wd_data = wikidata.load_dataset()
            except Exception:
                wd_data = None
                log.warning("Wikidata load failed, skipping TV/movie ID propagation")
            id_counts = propagate_cross_ids(conn, fribb_data, wd_data)
            result["ids_propagated"] = sum(id_counts.values())
    except Exception:
        log.exception("Memory Alpha ID propagation failed")

    yield "before 2b"
    # ── 2b. Seed Syoboi TIDs from ARM (every tick, idempotent) ──
    try:
        with db.undo_on_error(conn):
            arm_data = arm.load_dataset()
            result["syoboi_tids_seeded"] = arm.seed_syoboi_external_ids(
                conn, arm_data
            )
            from lcars import syoboi_levels  # a Syoboi run per level (syoboi_levels.py)
            result["syoboi_tids_seeded"] += syoboi_levels.seed_level_ids(
                conn, arm.build_anilist_to_syoboi_index(arm_data)
            )
    except Exception:
        log.exception("ARM Syoboi TID seeding failed")

    yield "before 2b2"
    # ── 2b2. A link on every external id (external_urls.py, user 10-05) ──
    try:
        with db.undo_on_error(conn):
            from lcars import external_urls
            result["external_urls_filled"] = external_urls.fill_missing(conn)
            conn.commit()
    except Exception:
        log.exception("External id links failed")

    yield "before 2c"
    # ── 2c. Ensure season rows + backfill episode.season_id ──
    # Creates missing season rows from episode.season values (TV: direct,
    # anime: through reconcile_season with Fribb). Then links episodes to
    # their season rows via NULL-only season_id backfill. Idempotent —
    # runs every tick, catches newly imported shows and the historical
    # backlog alike. Must run before drip-fetch so that new season rows
    # exist before episode-level data gets attached.
    try:
        with db.undo_on_error(conn):
            from lcars import season_ranges
            result["season_rows_created"] = season_ranges.ensure_all_season_rows(conn)
            result["episode_season_ids_linked"] = season_ranges.backfill_episode_season_id(conn)
    except Exception:
        log.exception("Season row / episode.season_id backfill failed")

    yield "before 2d"
    # ── 2d. Seed episode_external_id ──
    # Populates per-episode cross-database coordinates from AniDB mappings,
    # Sonarr TVDB coords, and AniList/MAL season links.  Idempotent —
    # INSERT OR IGNORE, safe every tick.  Must run after 2c (needs
    # episode.season_id set) and after AniDB mapping derivation.
    try:
        with db.undo_on_error(conn):
            from lcars import season_ranges as _sr
            ext_ids = _sr.seed_episode_external_ids(conn)
            result["episode_ext_ids"] = ext_ids
    except Exception:
        log.exception("episode_external_id seeding failed")

    yield "before 2e"
    # ── 2e. Backfill season names ──
    # Fills NULL season_external_id.name from anidb_title (anime) or
    # show.primary_title (single-season fallback).  Idempotent.
    try:
        with db.undo_on_error(conn):
            from lcars import season_ranges as _sr2
            result["season_names_filled"] = _sr2.backfill_season_names(conn)
    except Exception:
        log.exception("season_external_id name backfill failed")

    yield "before 2e2"
    # ── 2e2. List-only films get their episode (film_levels.py, user 2026-10-05) ──
    # Before the numbering below, so the film is numbered in the same pass.
    try:
        with db.undo_on_error(conn):
            from lcars import film_levels
            result["film_episodes_created"] = film_levels.create_film_episodes(conn)["created"]
    except Exception:
        log.exception("List-only film episodes failed")

    yield "before 2e3"
    # ── 2e3. Provisional episodes from Syoboi (provisional_episodes.py, user 2026-10-05) ──
    # A running anime whose TVDB list lags gets the next few episodes from Syoboi's numbered
    # broadcasts until TVDB takes over. Before the numbering so they are numbered this pass.
    try:
        with db.undo_on_error(conn):
            from lcars import provisional_episodes
            result["provisional_episodes"] = provisional_episodes.run_all(conn)["created"]
    except Exception:
        log.exception("Provisional episodes failed")

    yield "before 2f"
    # ── 2f. Numbering (phase 3.2, R1.2c/R1.2d) ──
    # Memory Alpha renumbers every tracked show: TVDB order + air date
    # first, reconciled with AniDB/TVmaze as their data comes in.
    try:
        with db.undo_on_error(conn):
            from lcars import numbering
            result["shows_numbered"] = (yield from numbering.renumber_steps(conn))["shows"]
            yield "numbering"
            # R2.17 (phase 4): seasons created above move the derived show
            # status. Local only: nothing is pushed.
            from lcars import status_rules
            for (show_id,) in conn.execute(
                "SELECT id FROM show WHERE tracked = 1"
            ).fetchall():
                status_rules.recompute_show(conn, show_id, status_rules.AUTO)
            conn.commit()
    except Exception:
        log.exception("Numbering pass failed")

    yield "before 2f2"
    # ── 2f2. Levels follow the episodes (level_reconcile.py, user 2026-10-05) ──
    # After the numbering, which gives every TVDB season its spans: an AniList/MAL entry no level
    # places yet becomes a part of the TVDB season its episodes sit in, or — TVDB doesn't have
    # them yet — a season level only. Settled shows cost no AniList call.
    try:
        with db.undo_on_error(conn):
            from lcars import level_reconcile
            r = yield from level_reconcile.reconcile_steps(conn)
            result["level_parts_made"] = r["parts_made"] + r["linked"]
            result["season_rows_created"] += r["future_levels"]
            from lcars import status_rules as _status_rules
            for show_id in r["changed"]:  # R2.14/R2.15/R2.17 on the new levels; local, no push
                _status_rules.after_episodes_changed(conn, show_id, _status_rules.AUTO)
            conn.commit()
    except Exception:
        log.exception("Level reconcile failed")

    yield "before 2f2b"
    # ── 2f2b. Part spans follow the episodes (part_spans.py, R1.10–R1.12) ──
    # A part made without a span, or an airing last cour whose episodes arrived after its span
    # was written, is re-spanned here, so its list entry counts the watches. Local, no push.
    try:
        with db.undo_on_error(conn):
            from lcars import part_spans
            from lcars import status_rules as _status_rules2
            r = part_spans.repair_all(conn)
            result["part_spans_repaired"] = r["parts"]
            for show_id in r["shows"]:
                _status_rules2.after_episodes_changed(conn, show_id, _status_rules2.AUTO)
            conn.commit()
    except Exception:
        log.exception("Part spans repair failed")

    yield "before 2f3"
    # ── 2f3. Every source's schedule as a choice (air_sources.collect_for_airing, 10-05) ──
    try:
        with db.undo_on_error(conn):
            from lcars import air_sources
            result["air_candidates"] = air_sources.collect_for_airing(conn)["candidates"]
    except Exception:
        log.exception("Air-date candidates failed")

    yield "before 2g"
    # ── 2g. Same-TVDB shows: to review, never merged automatically ──
    # Phase 5.3 (R1.14): one show per TVDB id. Shows sharing one are listed
    # for you (the merge itself is resolveTvdbConsolidation, on your yes).
    try:
        with db.undo_on_error(conn):
            from lcars import pending_review as _pr
            from lcars import reviews as _rv
            groups = conn.execute(
                "SELECT x.external_id AS tvdb_id, GROUP_CONCAT(x.show_id) AS show_ids"
                " FROM show_external_id x JOIN show sh ON sh.id = x.show_id"
                " WHERE x.service = 'tvdb' AND sh.tracked = 1"
                " GROUP BY x.external_id HAVING COUNT(*) > 1"
            ).fetchall()
            for group in groups:
                value = f"shows {group['show_ids']} share TVDB {group['tvdb_id']} — merge?"
                key = f"tvdb:{group['tvdb_id']}"
                if not _pr.already_resolved_with(conn, "show", key, "same_tvdb_show", value):
                    _rv.open_review(
                        conn, "show", key, "same_tvdb_show", "memory_alpha", value,
                        ["merge", "not_same"], {"tvdb_id": group["tvdb_id"]},
                        show_id=group["show_ids"].split(",")[0],
                    )
            result["same_tvdb_duplicates_found"] = len(groups)
            conn.commit()
    except Exception:
        log.exception("Same-TVDB show check failed")

    yield "before 3"
    # ── 3. Drip-fetch episode data from AniDB API ──
    drip = yield from drip_steps(conn, limit=5)
    result["drip_fetched"] = drip["fetched"]
    result["drip_episodes_stored"] = drip["episodes_stored"]

    yield "before 4"
    # ── 4. Fill title gaps ──
    result["title_gaps_filled"] = fill_title_gaps(conn)

    yield "before 5"
    # ── 5. TVmaze drip-fetch (TV/movies, 5 shows/tick) ──
    try:
        with db.undo_on_error(conn):
            tvmaze_drip = yield from tvmaze.drip_steps(conn, limit=5)
            result["tvmaze_drip_fetched"] = tvmaze_drip["fetched"]
            result["tvmaze_episodes_stored"] = tvmaze_drip["episodes_stored"]
    except Exception:
        log.exception("TVmaze drip fetch failed")

    yield "before 6"
    # ── 6. Syoboi change-driven sync (proginfo.xml pulse + LastUpdate) ──
    try:
        with db.undo_on_error(conn):
            sync = yield from syoboi.sync_steps(conn)
            result["syoboi_programs_fetched"] = sync["programs_stored"]
    except Exception:
        log.exception("Syoboi incremental sync failed")

    yield "before 7"
    # ── 7. Fill airdate gaps from AniDB + TVmaze + Syoboi ──
    try:
        with db.undo_on_error(conn):
            anidb_dates = fill_airdate_gaps_anidb(conn)
            tvmaze_dates = tvmaze.fill_airdate_gaps(conn)
            syoboi_dates = syoboi.fill_airdate_gaps(conn)
            from lcars import syoboi_levels  # levels whose Syoboi run is not the show's id
            syoboi_dates += syoboi_levels.fill_gaps(conn)
            result["airdate_gaps_filled"] = anidb_dates + tvmaze_dates + syoboi_dates
    except Exception:
        log.exception("Airdate gap fill failed")

    yield "before 8"
    # ── 8. Rewire anime airdates to Syoboi (idempotent) ──
    try:
        with db.undo_on_error(conn):
            rw = syoboi.rewire_airdates(conn, only_airing=True)
            result["syoboi_airdates_rewired"] = rw["updated"]
    except Exception:
        log.exception("Syoboi airdate rewire failed")

    # Every step's writes are meant to stay; commit them here so this
    # request never ends with a transaction open (the 09-26 leak).
    conn.commit()
    return result


# _syoboi_incremental_fetch removed 2026-09-08 — replaced by
# syoboi.incremental_sync() which uses proginfo.xml pulse +
# ProgLookup LastUpdate for change-driven sync (catches reschedules
# on existing shows, not just new TIDs).
