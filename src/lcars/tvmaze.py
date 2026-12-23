"""TVmaze API client — TV/movie episode data for Memory Alpha.

Free, no API key.  Rate limit: 20 calls/10s (we pace at 0.5s).
Lookup by TVDB or IMDB ID → TVmaze show → all episodes.
Each show response carries TVDB + IMDB external IDs.
Episode data: airdate (YYYY-MM-DD), airtime, runtime, season/episode.

CC BY-SA 4.0 license.
"""

import logging
import time

import httpx

from lcars import air_time, pieces

log = logging.getLogger(__name__)

BASE_URL = "https://api.tvmaze.com"
RATE_LIMIT_SECONDS = 0.55  # slightly above 0.5s to stay safe

_last_api_call: float = 0.0


def _normalize_airstamp(stamp: str | None) -> str | None:
    """Normalize TVmaze airstamp to Z-suffix UTC for consistency.

    TVmaze returns '+00:00'; our air_date_utc uses 'Z'.
    """
    if stamp is None:
        return None
    if stamp.endswith("+00:00"):
        return stamp[:-6] + "Z"
    return stamp


def _rate_limit():
    """Enforce minimum spacing between API calls."""
    global _last_api_call
    elapsed = time.time() - _last_api_call
    if elapsed < RATE_LIMIT_SECONDS:
        time.sleep(RATE_LIMIT_SECONDS - elapsed)
    _last_api_call = time.time()


def lookup_show_by_tvdb(
    tvdb_id: str, *, client: httpx.Client | None = None
) -> dict | None:
    """Lookup a TVmaze show by TVDB ID.  Returns the show dict or None."""
    return _lookup_show(f"thetvdb={tvdb_id}", client=client)


def lookup_show_by_imdb(
    imdb_id: str, *, client: httpx.Client | None = None
) -> dict | None:
    """Lookup a TVmaze show by IMDB ID.  Returns the show dict or None."""
    return _lookup_show(f"imdb={imdb_id}", client=client)


def _lookup_show(
    query_param: str, *, client: httpx.Client | None = None
) -> dict | None:
    """Internal: lookup show by query string."""
    _rate_limit()
    owns_client = client is None
    client = client or httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        resp = client.get(f"{BASE_URL}/lookup/shows?{query_param}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        if data is None:
            return None
        return data
    except httpx.HTTPError as e:
        log.warning("TVmaze lookup failed (%s): %s", query_param, e)
        return None
    finally:
        if owns_client:
            client.close()


def fetch_show_images(
    tvmaze_id: int, *, client: httpx.Client | None = None
) -> list[dict] | None:
    """Fetch all images for a TVmaze show via /shows/{id}/images.

    Returns list of image dicts with keys: type (poster/banner/background),
    resolutions.original.url, resolutions.original.width/height.
    Returns None on 404, empty list on error.
    """
    _rate_limit()
    owns_client = client is None
    client = client or httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        resp = client.get(f"{BASE_URL}/shows/{tvmaze_id}/images")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPError as e:
        log.warning("TVmaze images failed (id=%d): %s", tvmaze_id, e)
        return []
    finally:
        if owns_client:
            client.close()


def fetch_episodes(
    tvmaze_id: int, *, client: httpx.Client | None = None, specials: bool = False
) -> list[dict] | None:
    """Fetch all episodes for a TVmaze show.  Returns episode list or None.

    `specials=True` adds TVmaze's specials (`?specials=1`): they come with
    `number = null` and the season they aired in (RULEBOOK R1.8)."""
    _rate_limit()
    owns_client = client is None
    client = client or httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        query = "?specials=1" if specials else ""
        resp = client.get(f"{BASE_URL}/shows/{tvmaze_id}/episodes{query}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPError as e:
        log.warning("TVmaze episodes failed (id=%d): %s", tvmaze_id, e)
        return None
    finally:
        if owns_client:
            client.close()


def ingest_episodes(conn, tvmaze_show_id: int, episodes: list[dict],
                    fetched_at: str, *, store_specials: bool = False) -> int:
    """Write TVmaze episodes into tvmaze_episode table.

    Specials (null numbering) are skipped, or written to `tvmaze_special`
    when `store_specials` is set (a `?specials=1` fetch). Returns number of
    rows written.
    """
    count = 0
    for ep in episodes:
        season = ep.get("season")
        number = ep.get("number")
        if number is None and store_specials and ep.get("id") is not None:
            _ingest_special(conn, tvmaze_show_id, ep, fetched_at)
            count += 1
            continue
        if season is None or number is None:
            continue  # skip specials with null numbering
        conn.execute(
            """INSERT INTO tvmaze_episode
               (tvmaze_show_id, season, episode, title,
                airdate, airstamp, airtime, runtime_minutes, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (tvmaze_show_id, season, episode)
               DO UPDATE SET
                 title = excluded.title,
                 airdate = excluded.airdate,
                 airstamp = excluded.airstamp,
                 airtime = excluded.airtime,
                 runtime_minutes = excluded.runtime_minutes,
                 fetched_at = excluded.fetched_at""",
            (
                tvmaze_show_id,
                season,
                number,
                ep.get("name"),
                ep.get("airdate"),  # "YYYY-MM-DD" or ""
                _normalize_airstamp(ep.get("airstamp")),  # → "2013-06-25T02:00:00Z"
                ep.get("airtime"),  # "HH:MM" or ""
                ep.get("runtime"),
                fetched_at,
            ),
        )
        count += 1
    conn.commit()
    return count


def _ingest_special(conn, tvmaze_show_id: int, ep: dict, fetched_at: str) -> None:
    conn.execute(
        """INSERT INTO tvmaze_special
           (tvmaze_episode_id, tvmaze_show_id, season, type, title,
            airdate, airstamp, airtime, runtime_minutes, fetched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (tvmaze_episode_id) DO UPDATE SET
             tvmaze_show_id = excluded.tvmaze_show_id,
             season = excluded.season,
             type = excluded.type,
             title = excluded.title,
             airdate = excluded.airdate,
             airstamp = excluded.airstamp,
             airtime = excluded.airtime,
             runtime_minutes = excluded.runtime_minutes,
             fetched_at = excluded.fetched_at""",
        (
            ep["id"],
            tvmaze_show_id,
            ep.get("season"),
            ep.get("type"),
            ep.get("name"),
            ep.get("airdate"),
            _normalize_airstamp(ep.get("airstamp")),
            ep.get("airtime"),
            ep.get("runtime"),
            fetched_at,
        ),
    )


def mark_specials_fetched(conn, tvmaze_show_id: int, fetched_at: str) -> None:
    """Record that this show's specials were fetched (even if it has none)."""
    conn.execute(
        """INSERT INTO tvmaze_special_fetch (tvmaze_show_id, fetched_at)
           VALUES (?, ?)
           ON CONFLICT (tvmaze_show_id) DO UPDATE SET fetched_at = excluded.fetched_at""",
        (tvmaze_show_id, fetched_at),
    )
    conn.commit()


def drip_fetch_episodes(conn, *, limit: int = 5) -> dict:
    return pieces.all_at_once(drip_steps(conn, limit=limit))


def drip_steps(conn, *, limit: int = 5):
    """Fetch TVmaze episodes for up to `limit` TV shows that need them.

    Picks non-anime tracked shows that have a TVDB or IMDB ID but no
    tvmaze_episode rows yet (via show_external_id service='tvmaze').
    When a show has no TVmaze external ID yet, looks it up by TVDB/IMDB,
    stores the TVmaze ID, then fetches episodes.

    Returns stats: {fetched, episodes_stored, skipped, shows_without_tvmaze}.
    """
    import sqlite3

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    stats = {"fetched": 0, "episodes_stored": 0, "skipped": 0,
             "shows_without_tvmaze": 0, "anime_id_only": 0, "specials_refetched": 0}

    # Find tracked shows that need TVmaze work.
    # Strategy: shows with a tvmaze external_id but no tvmaze_episode rows,
    # OR shows without a tvmaze external_id (need lookup first).
    #
    # Phase 1: shows that need TVmaze lookup (no tvmaze external_id).
    # Covers ALL tracking spaces — TVmaze has anime too, and the ID
    # itself is useful for cross-referencing even when we don't use
    # TVmaze episode data for anime airdate fill.
    needs_lookup = conn.execute(
        """SELECT s.id,
                  tvdb.external_id AS tvdb_id,
                  imdb.external_id AS imdb_id
           FROM show s
           LEFT JOIN show_external_id tvdb
             ON tvdb.show_id = s.id AND tvdb.service = 'tvdb'
           LEFT JOIN show_external_id imdb
             ON imdb.show_id = s.id AND imdb.service = 'imdb'
           WHERE s.tracked = 1
             AND NOT EXISTS (
               SELECT 1 FROM show_external_id tm
               WHERE tm.show_id = s.id AND tm.service = 'tvmaze'
             )
             AND (tvdb.external_id IS NOT NULL OR imdb.external_id IS NOT NULL)
           LIMIT ?""",
        (limit,),
    ).fetchall()

    # Phase 2: shows that have tvmaze ID but no episodes fetched.
    # Non-anime only — anime airdate fill uses Syoboi/AniDB numbering,
    # not TVmaze's TVDB-compatible (season, episode) pairs, so fetching
    # TVmaze episodes for anime would risk join mismatches in
    # fill_airdate_gaps (which is already restricted to non-anime).
    has_id_needs_eps = conn.execute(
        """SELECT s.id, tm.external_id AS tvmaze_id
           FROM show s
           JOIN show_external_id tm
             ON tm.show_id = s.id AND tm.service = 'tvmaze'
           WHERE s.tracked = 1
             AND s.tracking_space != 'anime'
             AND tm.external_id != '-1'
             AND NOT EXISTS (
               SELECT 1 FROM tvmaze_episode te
               WHERE te.tvmaze_show_id = CAST(tm.external_id AS INTEGER)
             )
           LIMIT ?""",
        (limit,),
    ).fetchall()

    # Phase 3: shows whose episodes were fetched before specials were
    # (PLAN-CODE 0.1) — one re-fetch each with ?specials=1. Tombstoned
    # shows (the (0, 0) placeholder) had nothing to fetch and are skipped.
    needs_specials = conn.execute(
        """SELECT s.id, tm.external_id AS tvmaze_id
           FROM show s
           JOIN show_external_id tm
             ON tm.show_id = s.id AND tm.service = 'tvmaze'
           WHERE s.tracked = 1
             AND s.tracking_space != 'anime'
             AND tm.external_id != '-1'
             AND EXISTS (
               SELECT 1 FROM tvmaze_episode te
               WHERE te.tvmaze_show_id = CAST(tm.external_id AS INTEGER)
             )
             AND NOT EXISTS (
               SELECT 1 FROM tvmaze_episode te
               WHERE te.tvmaze_show_id = CAST(tm.external_id AS INTEGER)
                 AND te.season = 0 AND te.episode = 0
             )
             AND NOT EXISTS (
               SELECT 1 FROM tvmaze_special_fetch f
               WHERE f.tvmaze_show_id = CAST(tm.external_id AS INTEGER)
             )
           LIMIT ?""",
        (limit,),
    ).fetchall()

    # Build a lookup for anime shows so we can skip episode fetch for them.
    # Covers both query results — if phase 2's filter is later widened to
    # include anime, this guard still works.
    all_show_ids = [row[0] for row in needs_lookup] + [row[0] for row in has_id_needs_eps]
    anime_show_ids = set()
    if all_show_ids:
        anime_rows = conn.execute(
            """SELECT id FROM show WHERE tracking_space = 'anime'
               AND id IN ({})""".format(",".join("?" for _ in all_show_ids)),
            all_show_ids,
        ).fetchall()
        anime_show_ids = {row[0] for row in anime_rows}

    # Merge — phase 1 first (establishes IDs), then phase 2
    work_items: list[tuple[str, int | None, str | None, str | None]] = []
    seen = set()

    for show_id, tvdb_id, imdb_id in needs_lookup:
        if show_id not in seen and len(work_items) < limit:
            work_items.append((show_id, None, tvdb_id, imdb_id))
            seen.add(show_id)

    for show_id, tvmaze_id_str in has_id_needs_eps:
        if show_id not in seen and len(work_items) < limit:
            work_items.append((show_id, int(tvmaze_id_str), None, None))
            seen.add(show_id)

    for show_id, tvmaze_id_str in needs_specials:
        if show_id not in seen and len(work_items) < limit:
            work_items.append((show_id, int(tvmaze_id_str), None, None))
            seen.add(show_id)
            stats["specials_refetched"] += 1

    if not work_items:
        return stats

    client = httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        for show_id, tvmaze_id, tvdb_id, imdb_id in work_items:
            yield "TVmaze drip"
            # Step 1: resolve TVmaze ID if needed
            if tvmaze_id is None:
                show_data = None
                # Try IMDB first (99% coverage), then TVDB (70%)
                if imdb_id:
                    show_data = lookup_show_by_imdb(imdb_id, client=client)
                if show_data is None and tvdb_id:
                    show_data = lookup_show_by_tvdb(tvdb_id, client=client)

                if show_data is None:
                    stats["shows_without_tvmaze"] += 1
                    # Mark as "not found" so the show doesn't block a slot forever.
                    # external_id='-1' satisfies the NOT EXISTS gate without
                    # colliding with any real tvmaze_show_id.
                    try:
                        conn.execute(
                            """INSERT INTO show_external_id
                               (show_id, service, external_id, url, created_at)
                               SELECT ?, 'tvmaze', '-1', '', ?
                               WHERE NOT EXISTS (
                                 SELECT 1 FROM show_external_id
                                 WHERE show_id = ? AND service = 'tvmaze'
                               )""",
                            (show_id, now, show_id),
                        )
                        conn.commit()
                    except sqlite3.IntegrityError:
                        pass
                    continue

                tvmaze_id = show_data["id"]
                # Store TVmaze ID
                try:
                    conn.execute(
                        """INSERT INTO show_external_id
                           (show_id, service, external_id, url, created_at)
                           SELECT ?, 'tvmaze', ?, ?, ?
                           WHERE NOT EXISTS (
                             SELECT 1 FROM show_external_id
                             WHERE show_id = ? AND service = 'tvmaze'
                           )""",
                        (show_id, str(tvmaze_id),
                         f"https://www.tvmaze.com/shows/{tvmaze_id}",
                         now, show_id),
                    )
                    conn.commit()
                except sqlite3.IntegrityError:
                    pass

                # Also backfill TVDB/IMDB/TMDB from TVmaze if we're missing them
                externals = show_data.get("externals", {})
                if externals.get("thetvdb"):  # one source only: a review (R1.14a, R3.7e)
                    from lcars import tvdb_guard

                    tvdb_guard.offer(conn, show_id, externals["thetvdb"], "tvmaze")
                    conn.commit()
                _backfill_id(conn, show_id, "imdb", externals.get("imdb"),
                             "https://www.imdb.com/title/{}/", now)
                # TVmaze carries TMDB IDs under "themoviedb" in externals
                tmdb_id = externals.get("themoviedb")
                if tmdb_id:
                    # TVmaze doesn't distinguish tv vs movie in its
                    # externals key; default to /tv/ since drip-fetch
                    # primarily covers series
                    _backfill_id(conn, show_id, "tmdb", tmdb_id,
                                 "https://www.themoviedb.org/tv/{}", now)

                # Store TVmaze poster art (no extra API call — show_data
                # already has image.medium / image.original in hand).
                from lcars import art
                art.store_tvmaze_art(conn, show_id, show_data)

            # Step 2: fetch episodes (non-anime only — anime uses
            # Syoboi/AniDB numbering, not TVmaze's TVDB-style pairs)
            if show_id in anime_show_ids:
                stats["anime_id_only"] += 1
                continue
            episodes = fetch_episodes(tvmaze_id, client=client, specials=True)
            if episodes is None:
                stats["skipped"] += 1
                # Write a tombstone so we don't retry
                _write_tvmaze_tombstone(conn, tvmaze_id, now)
                continue

            if not episodes:
                stats["skipped"] += 1
                _write_tvmaze_tombstone(conn, tvmaze_id, now)
                continue

            count = ingest_episodes(conn, tvmaze_id, episodes, now, store_specials=True)
            mark_specials_fetched(conn, tvmaze_id, now)
            stats["fetched"] += 1
            stats["episodes_stored"] += count
            log.info("TVmaze drip: show_id=%s, tvmaze=%d → %d episodes",
                     show_id, tvmaze_id, count)
    finally:
        client.close()

    return stats


def _backfill_id(conn, show_id: str, service: str,
                 ext_id, url_template: str, now: str):
    """Insert a missing external ID if we got it from TVmaze."""
    import sqlite3

    if not ext_id:
        return
    ext_id_str = str(ext_id)
    try:
        conn.execute(
            """INSERT INTO show_external_id
               (show_id, service, external_id, url, created_at)
               SELECT ?, ?, ?, ?, ?
               WHERE NOT EXISTS (
                 SELECT 1 FROM show_external_id
                 WHERE show_id = ? AND service = ?
               )""",
            (show_id, service, ext_id_str,
             url_template.format(ext_id_str), now,
             show_id, service),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        pass


def _write_tvmaze_tombstone(conn, tvmaze_show_id: int, fetched_at: str):
    """Insert a placeholder so NOT EXISTS skips this show."""
    conn.execute(
        """INSERT INTO tvmaze_episode
           (tvmaze_show_id, season, episode, fetched_at)
           VALUES (?, 0, 0, ?)
           ON CONFLICT DO NOTHING""",
        (tvmaze_show_id, fetched_at),
    )
    conn.commit()


def fill_airdate_gaps(conn) -> int:
    """Fill episode.air_date_utc IS NULL from TVmaze episodes.

    Joins on sonarr_season/sonarr_episode (TVDB-compatible numbering)
    via the show's tvmaze external_id.  NULL-only — never overwrites
    existing airdates, and skips a season that follows a chosen schedule (its own rule fills it,
    `air_sources.apply_choice`).  Stamps air_date_source = 'tvmaze'.  An episode TVmaze gives no
    air time is a date (its airstamp is then a noon placeholder): `air_precision = 'date'`.
    """
    # SQLite UPDATE...FROM: the target table (episode) is implicit in
    # the SET/WHERE clauses; the FROM builds the joined source rows.
    no_time = "(te.airtime IS NULL OR te.airtime = '' OR te.airstamp IS NULL OR te.airstamp = '')"
    day = "COALESCE(NULLIF(te.airdate, ''), substr(te.airstamp, 1, 10))"
    cursor = conn.execute(
        f"""UPDATE episode SET
             air_date_utc = CASE WHEN {no_time} THEN {day} || 'T00:00:00Z' ELSE te.airstamp END,
             air_date_source = 'tvmaze',
             air_precision = CASE WHEN {no_time} THEN 'date' END,
             air_local_date = CASE WHEN {no_time} THEN {day} END,
             air_aired_at = CASE WHEN {no_time}
                                 THEN {air_time.aired_at_from_date_sql(day)} END
           FROM show_external_id tm, tvmaze_episode te
           WHERE tm.show_id = episode.show_id
             AND tm.service = 'tvmaze'
             AND te.tvmaze_show_id = CAST(tm.external_id AS INTEGER)
             AND te.season = episode.sonarr_season
             AND te.episode = episode.sonarr_episode
             AND episode.air_date_utc IS NULL
             AND episode.kind = 'regular'
             AND NOT {air_time.LOCKED_SQL}
             AND (te.airstamp IS NOT NULL OR (te.airdate IS NOT NULL AND te.airdate != ''))"""
    )
    filled = cursor.rowcount
    conn.commit()  # unconditional: a no-op write still holds the lock
    if filled:
        log.info("Filled %d episode airdate gaps from TVmaze", filled)
    return filled
