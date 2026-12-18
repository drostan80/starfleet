"""Art asset storage and retrieval (2026-08-30).

Manages the ``art_asset`` table: inserting candidates from external
sources (AniList, TVDB, TVmaze), querying by show/season, and selecting/
deselecting art for display.

The "selected" art for a (show, season, kind) slot is what resolvers
surface as ``Show.posterUrl``, ``Season.posterUrl``, etc.  When no
selected asset exists, resolvers fall back to the existing
``show.poster_url`` / ``show.banner_url`` columns (legacy data that
predates this table).
"""

from __future__ import annotations

import logging

from lcars import ids, util

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------

def upsert_asset(
    conn,
    show_id: str,
    season_id: str | None,
    kind: str,
    source: str,
    url: str,
    *,
    width: int | None = None,
    height: int | None = None,
    language: str | None = None,
    source_score: int | None = None,
    episode_kind: str = "regular",
) -> str:
    """Insert or update an art asset row.  Returns the asset id.

    Uniqueness is on (show_id, season_id, kind, source, url,
    episode_kind) — a second call with the same key updates width/
    height/language/score but never touches the ``selected`` flag.

    ``episode_kind`` (migration df50e70a1faa, 2026-09-22) — a distinct
    cover shared by every special/OVA/bonus-movie episode of a show,
    same "kind" values as ``episode.kind``. Manual-only feature: no
    automated fetch source has a concept of "the cover for specials",
    every non-'regular' row here comes from ``addManualArtUrl``.
    """
    now = util.now_utc_iso()
    existing = conn.execute(
        "SELECT id FROM art_asset"
        " WHERE show_id = ? AND season_id IS ? AND kind = ? AND source = ? AND url = ?"
        "   AND episode_kind = ?",
        (show_id, season_id, kind, source, url, episode_kind),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE art_asset SET width = ?, height = ?, language = ?,"
            "  source_score = ? WHERE id = ?",
            (width, height, language, source_score, existing["id"]),
        )
        return existing["id"]

    asset_id = ids.generate_id(conn, "h")
    conn.execute(
        "INSERT INTO art_asset"
        " (id, show_id, season_id, kind, source, url,"
        "  width, height, language, source_score, selected, episode_kind, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (asset_id, show_id, season_id, kind, source, url,
         width, height, language, source_score, episode_kind, now),
    )
    return asset_id


_KIND_TO_SHOW_COLUMN: dict[str, str] = {
    "banner": "banner_url",
    "background": "banner_url",   # banner slot shows both kinds
    "poster": "poster_url",
}


# The banner slot shows both kinds, so a show has ONE selected banner/background
# at the show level (a second one is what let the column and the picker disagree).
_BANNER_KINDS = ("banner", "background")


def _slot_kinds(kind: str) -> tuple[str, ...]:
    return _BANNER_KINDS if kind in _BANNER_KINDS else (kind,)


def sync_show_art_columns(conn, show_id: str, *, clear: bool = True) -> None:
    """Make ``show.banner_url`` / ``show.poster_url`` say what is selected at the
    show level (regular slot): the URL of the selected asset, NULL when nothing is.
    The calendar, backlog and lists read these columns instead of art_asset, so they
    must never drift from the selection (user 2026-10-22: a picked banner reverted
    on other views). Several selected banner/background assets (older data): the one
    already in the column, else the 'banner' kind, else the first. `clear=False` leaves a
    column alone when nothing is selected for it (the repair pass: a show whose art never
    went through art_asset keeps the poster Sonarr/AniList gave it)."""
    for column, kinds in (("banner_url", _BANNER_KINDS), ("poster_url", ("poster",))):
        marks = ",".join("?" for _ in kinds)
        rows = conn.execute(
            f"SELECT kind, url FROM art_asset WHERE show_id = ? AND season_id IS NULL"
            f" AND episode_kind = 'regular' AND selected = 1 AND kind IN ({marks})"
            f" ORDER BY created_at, id",
            (show_id, *kinds),
        ).fetchall()
        current = conn.execute(
            f"SELECT {column} FROM show WHERE id = ?", (show_id,)
        ).fetchone()
        if current is None:
            return
        if not rows and not clear:
            continue
        url = None
        if rows:
            urls = [r["url"] for r in rows]
            if current[0] in urls:
                url = current[0]
            else:
                url = next((r["url"] for r in rows if r["kind"] == "banner"), urls[0])
        if url != current[0]:
            conn.execute(f"UPDATE show SET {column} = ? WHERE id = ?", (url, show_id))


def sync_all_show_art_columns(conn) -> int:
    """One repair pass over every show (after the sync was missing): returns how many
    shows had a column changed. Only shows with a selection are touched."""
    changed = 0
    for row in conn.execute("SELECT id, banner_url, poster_url FROM show").fetchall():
        sync_show_art_columns(conn, row["id"], clear=False)
        after = conn.execute(
            "SELECT banner_url, poster_url FROM show WHERE id = ?", (row["id"],)).fetchone()
        if (after["banner_url"], after["poster_url"]) != (row["banner_url"], row["poster_url"]):
            changed += 1
    conn.commit()
    return changed


def select_asset(conn, asset_id: str) -> dict:
    """Mark an asset as the selected art for its (show, season, kind,
    episode_kind) slot, deselecting whatever was previously selected in
    that slot. At the show level the banner slot is one slot for both
    'banner' and 'background' (see _BANNER_KINDS). Selecting an asset that is
    already selected is fine: it just re-writes the columns.

    For show-level assets (season_id IS NULL) with episode_kind='regular'
    only, also writes the URL back to the corresponding ``show`` column
    (``banner_url`` / ``poster_url``) so that fast-path resolvers
    (calendar, lists) return the correct value without an ``art_asset``
    lookup (``sync_show_art_columns``). A non-'regular' episode_kind has no
    denormalised column — it's a manual-only, rarer feature; resolvers query
    art_asset directly for it (see ``resolve_show_special_poster_url`` etc.).

    Returns the updated asset row.
    """
    asset = conn.execute("SELECT * FROM art_asset WHERE id = ?", (asset_id,)).fetchone()
    if not asset:
        raise ValueError(f"Art asset {asset_id} not found")
    asset = dict(asset)

    # Deselect any existing selection in the same slot
    if asset["season_id"] is None:
        regular = asset["episode_kind"] == "regular"
        kinds = _slot_kinds(asset["kind"]) if regular else (asset["kind"],)
        marks = ",".join("?" for _ in kinds)
        conn.execute(
            f"UPDATE art_asset SET selected = 0"
            f" WHERE show_id = ? AND season_id IS NULL AND kind IN ({marks}) AND episode_kind = ?"
            f"   AND selected = 1",
            (asset["show_id"], *kinds, asset["episode_kind"]),
        )
    else:
        kinds = _slot_kinds(asset["kind"])
        marks = ",".join("?" for _ in kinds)
        conn.execute(
            f"UPDATE art_asset SET selected = 0"
            f" WHERE show_id = ? AND season_id = ? AND kind IN ({marks}) AND episode_kind = ?"
            f"   AND selected = 1",
            (asset["show_id"], asset["season_id"], *kinds, asset["episode_kind"]),
        )

    conn.execute("UPDATE art_asset SET selected = 1 WHERE id = ?", (asset_id,))

    # Denormalise: write URL back to the show row so calendar/list
    # resolvers (which skip the art_asset table) return the right art.
    if asset["season_id"] is None and asset["episode_kind"] == "regular":
        # the asset just chosen wins over any column value
        col = _KIND_TO_SHOW_COLUMN.get(asset["kind"])
        if col:
            conn.execute(
                f"UPDATE show SET {col} = ? WHERE id = ?", (asset["url"], asset["show_id"]))

    conn.commit()
    asset["selected"] = 1
    return asset


def delete_asset(conn, asset_id: str) -> None:
    """Permanently remove a stored art asset — for a stale/404'd URL a
    source no longer serves. If it's currently selected, deselect first
    (reverts to fallback, same as ``deselect_asset``) so the denormalised
    ``show`` column doesn't keep pointing at a row that no longer exists.

    Deliberately does not touch any negative-cache marker (see
    ``metadata.py``'s ``update_art_negative_cache``) — deleting one
    stale candidate says nothing about whether the source it came from
    still has *other*, good art; a manual re-fetch afterward is expected
    to just find it again if it's still findable.
    """
    asset = conn.execute("SELECT * FROM art_asset WHERE id = ?", (asset_id,)).fetchone()
    if not asset:
        raise ValueError(f"Art asset {asset_id} not found")
    if asset["selected"]:
        deselect_asset(conn, asset_id)
    conn.execute("DELETE FROM art_asset WHERE id = ?", (asset_id,))
    conn.commit()


def deselect_asset(conn, asset_id: str) -> dict:
    """Clear the selected flag on an asset.

    For show-level assets with episode_kind='regular', also re-derives the
    corresponding ``show`` column (``banner_url`` / ``poster_url``) from the
    remaining selection so the fast-path resolvers don't keep serving the old
    art. A non-
    'regular' episode_kind has no denormalised column to clear (see
    ``select_asset``'s own docstring) — deselecting one must NOT touch
    the show's regular poster/banner column, which is a real bug this
    guard fixes (2026-09-22, added alongside episode_kind itself).

    Returns the updated row.
    """
    asset = conn.execute("SELECT * FROM art_asset WHERE id = ?", (asset_id,)).fetchone()
    if not asset:
        raise ValueError(f"Art asset {asset_id} not found")
    conn.execute("UPDATE art_asset SET selected = 0 WHERE id = ?", (asset_id,))

    # Re-derive the denormalised show column from what is still selected (NULL when
    # nothing is) — never blindly NULL it: another banner/background may still be selected.
    asset = dict(asset)
    if asset["season_id"] is None and asset["episode_kind"] == "regular":
        sync_show_art_columns(conn, asset["show_id"])

    conn.commit()
    asset["selected"] = 0
    return asset


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

def get_art_assets_for_show(conn, show_id: str) -> list[dict]:
    """All art assets for a show (both show-level and season-level)."""
    rows = conn.execute(
        "SELECT * FROM art_asset WHERE show_id = ? ORDER BY kind, source_score DESC, created_at",
        (show_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_art_assets_for_season(conn, season_id: str) -> list[dict]:
    """Art assets scoped to a specific season."""
    rows = conn.execute(
        "SELECT * FROM art_asset WHERE season_id = ? ORDER BY kind, source_score DESC, created_at",
        (season_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_selected_url(
    conn, show_id: str, season_id: str | None, kind: str, episode_kind: str = "regular",
) -> str | None:
    """Return the URL of the selected art asset for a slot, or None."""
    if season_id is None:
        row = conn.execute(
            "SELECT url FROM art_asset"
            " WHERE show_id = ? AND season_id IS NULL AND kind = ? AND episode_kind = ?"
            "   AND selected = 1",
            (show_id, kind, episode_kind),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT url FROM art_asset"
            " WHERE show_id = ? AND season_id = ? AND kind = ? AND episode_kind = ?"
            "   AND selected = 1",
            (show_id, season_id, kind, episode_kind),
        ).fetchone()
    return row["url"] if row else None


# ---------------------------------------------------------------------------
# Populate from sources
# ---------------------------------------------------------------------------

def store_anilist_art(
    conn,
    show_id: str,
    season_id: str | None,
    cover_large: str | None,
    cover_extra_large: str | None,
    banner_image: str | None,
) -> None:
    """Store AniList cover/banner images as art assets.

    Called during metadata fetch — each AniList entry (per-season or
    show-level) provides a cover image and optionally a banner.
    """
    if cover_extra_large:
        upsert_asset(conn, show_id, season_id, "poster", "anilist",
                      cover_extra_large)
    if cover_large and cover_large != cover_extra_large:
        upsert_asset(conn, show_id, season_id, "poster", "anilist",
                      cover_large)
    if banner_image:
        upsert_asset(conn, show_id, season_id, "banner", "anilist",
                      banner_image)


def store_tvdb_art(
    conn,
    show_id: str,
    artworks: list[dict],
    season_map: dict[int, str],
) -> int:
    """Store TVDB artwork as art assets.

    ``artworks`` is the normalized list from ``TvdbClient.series_artworks``
    or ``movie_artworks``.  ``season_map`` maps season_number → LCARS
    season_id (for season-scoped art).

    Returns the number of new assets inserted.
    """
    count = 0
    for art in artworks:
        season_id = None
        sn = art.get("season_number")
        if sn is not None:
            season_id = season_map.get(sn)
            if season_id is None:
                continue  # no matching LCARS season — skip

        upsert_asset(
            conn, show_id, season_id,
            art["kind"], "tvdb", art["url"],
            width=art.get("width"),
            height=art.get("height"),
            language=art.get("language"),
            source_score=art.get("source_score"),
        )
        count += 1
    return count


def store_tvmaze_art(
    conn,
    show_id: str,
    show_data: dict,
) -> None:
    """Store TVmaze poster image from the show lookup payload.

    TVmaze's show lookup returns ``image.medium`` and ``image.original``
    — poster-type only.  Called during ``tvmaze.drip_fetch_episodes``
    which already has ``show_data`` in hand (no extra API call).

    For banner/background, use ``store_tvmaze_images`` with the
    ``/shows/{id}/images`` endpoint response.
    """
    images = show_data.get("image") or {}
    original = images.get("original")
    medium = images.get("medium")

    if original:
        upsert_asset(conn, show_id, None, "poster", "tvmaze", original)
    if medium and medium != original:
        upsert_asset(conn, show_id, None, "poster", "tvmaze", medium)


def store_mal_art(
    conn,
    show_id: str,
    season_id: str | None,
    mal_data: dict,
) -> None:
    """Store MAL poster image as an art asset.

    ``mal_data`` is the response from ``mal_client.fetch_anime_details``.
    MAL provides ``main_picture.large`` and ``main_picture.medium``
    (poster only — no banner equivalent).
    """
    pics = mal_data.get("main_picture") or {}
    large = pics.get("large")
    medium = pics.get("medium")
    if large:
        upsert_asset(conn, show_id, season_id, "poster", "mal", large)
    if medium and medium != large:
        upsert_asset(conn, show_id, season_id, "poster", "mal", medium)


_TVMAZE_TYPE_MAP = {"poster": "poster", "banner": "banner", "background": "background"}


def store_tvmaze_images(
    conn,
    show_id: str,
    images: list[dict],
) -> int:
    """Store TVmaze images from the ``/shows/{id}/images`` endpoint.

    Each image dict has ``type`` (poster/banner/background/typography)
    and ``resolutions.original.url`` / width / height.
    Returns count of assets stored.
    """
    count = 0
    for img in images:
        kind = _TVMAZE_TYPE_MAP.get(img.get("type"))
        if kind is None:
            continue
        resolutions = img.get("resolutions") or {}
        original = resolutions.get("original") or {}
        url = original.get("url")
        if not url:
            continue
        upsert_asset(
            conn, show_id, None, kind, "tvmaze", url,
            width=original.get("width"),
            height=original.get("height"),
        )
        count += 1
    return count


TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/original"


def store_tmdb_art(
    conn,
    show_id: str,
    images_data: dict,
) -> int:
    """Store TMDB images (posters + backdrops) as art assets.

    ``images_data`` is the response from ``TmdbClient.tv_images`` or
    ``movie_images`` — contains ``posters`` and ``backdrops`` lists,
    each entry having ``file_path``, ``width``, ``height``,
    ``iso_639_1`` (language), ``vote_average`` (score).

    TMDB returns file paths (e.g. ``/abc123.jpg``), not full URLs —
    we prefix with the TMDB image base URL.
    """
    count = 0
    for poster in images_data.get("posters") or []:
        path = poster.get("file_path")
        if not path:
            continue
        upsert_asset(
            conn, show_id, None, "poster", "tmdb",
            TMDB_IMAGE_BASE + path,
            width=poster.get("width"),
            height=poster.get("height"),
            language=poster.get("iso_639_1"),
            source_score=int((poster.get("vote_average") or 0) * 10),
        )
        count += 1
    for backdrop in images_data.get("backdrops") or []:
        path = backdrop.get("file_path")
        if not path:
            continue
        upsert_asset(
            conn, show_id, None, "background", "tmdb",
            TMDB_IMAGE_BASE + path,
            width=backdrop.get("width"),
            height=backdrop.get("height"),
            language=backdrop.get("iso_639_1"),
            source_score=int((backdrop.get("vote_average") or 0) * 10),
        )
        count += 1
    return count


# Which source wins the banner slot (user 2026-12-18): TheTVDB, AniList, TVmaze, fanart.tv.
# (MAL has no banners, only a poster.) Applies to empty slots only; a shown banner stays.
_BANNER_SOURCE_RANK = "CASE source WHEN 'tvdb' THEN 0 WHEN 'anilist' THEN 1" \
    " WHEN 'tvmaze' THEN 2 WHEN 'fanart' THEN 3 ELSE 4 END"


def auto_select_best(conn, show_id: str, *, banners_only: bool = False) -> None:
    """For each (show, season, kind, episode_kind) slot that has no selection yet, select the
    best candidate. Called after an art fetch; never overrides a choice.

    It never changes what is already on screen: a show-level slot whose ``show`` column is
    already filled only selects the asset with that same URL (if there is one). A real banner
    goes before a background (the slot is shared); a season never gets a background by itself.
    ``banners_only`` leaves every poster slot alone (the banner backfill).

    Posters: AniList first, then ``source_score``.
    """
    unselected = conn.execute(
        """
        SELECT show_id, season_id, kind, episode_kind
        FROM art_asset
        WHERE show_id = ?
        GROUP BY show_id, season_id, kind, episode_kind
        HAVING SUM(selected) = 0
        ORDER BY CASE kind WHEN 'banner' THEN 0 ELSE 1 END
        """,
        (show_id,),
    ).fetchall()

    for slot in unselected:
        kind, season_id = slot["kind"], slot["season_id"]
        is_banner = kind in _BANNER_KINDS
        if banners_only and not is_banner:
            continue
        if season_id is not None and kind == "background":
            continue
        show_slot = season_id is None and slot["episode_kind"] == "regular"
        column = _KIND_TO_SHOW_COLUMN.get(kind) if show_slot else None
        if is_banner and conn.execute(
            "SELECT 1 FROM art_asset WHERE show_id = ? AND season_id IS ? AND episode_kind = ?"
            " AND kind IN ('banner', 'background') AND selected = 1 LIMIT 1",
            (show_id, season_id, slot["episode_kind"]),
        ).fetchone():
            continue  # one banner slot: a selected banner OR background already fills it
        shown = None
        if column:
            shown = conn.execute(
                f"SELECT {column} FROM show WHERE id = ?", (show_id,)).fetchone()[0]
        if shown:
            best = conn.execute(
                "SELECT id, url FROM art_asset WHERE show_id = ? AND season_id IS NULL"
                " AND kind = ? AND episode_kind = 'regular' AND url = ? LIMIT 1",
                (show_id, kind, shown),
            ).fetchone()
        else:
            rank = _BANNER_SOURCE_RANK if is_banner else \
                "CASE source WHEN 'anilist' THEN 0 ELSE 1 END"
            best = conn.execute(
                f"""
                SELECT id, url FROM art_asset
                WHERE show_id = ? AND season_id IS ? AND kind = ? AND episode_kind = ?
                ORDER BY {rank}, COALESCE(source_score, 0) DESC, created_at ASC
                LIMIT 1
                """,
                (show_id, season_id, kind, slot["episode_kind"]),
            ).fetchone()
        if best:
            conn.execute("UPDATE art_asset SET selected = 1 WHERE id = ?", (best["id"],))
            if column and not shown:
                conn.execute(
                    f"UPDATE show SET {column} = ? WHERE id = ?", (best["url"], show_id))

    conn.commit()


def store_fanart_art(conn, show_id: str, artworks: list[dict]) -> int:
    """Store fanart.tv images (``fanart_client.parse``). A season image goes on the TVDB
    season of that number (fanart.tv numbers seasons as TVDB does); none → skipped."""
    season_map = {
        r["season_number"]: r["id"] for r in conn.execute(
            "SELECT id, season_number FROM season WHERE show_id = ? AND kind = 'tvdb_season'"
            " ORDER BY part_number DESC", (show_id,))
    }
    count = 0
    for art in artworks:
        season_id = None
        if art["season_number"] is not None:
            season_id = season_map.get(art["season_number"])
            if season_id is None:
                continue
        upsert_asset(
            conn, show_id, season_id, art["kind"], "fanart", art["url"],
            width=art["width"], height=art["height"], language=art["language"],
            source_score=art["source_score"],
        )
        count += 1
    return count


def get_season_banner_url(conn, season_id: str) -> str | None:
    """The season's selected banner/background; a part without one takes its TVDB season's."""
    row = conn.execute("SELECT id, parent_id FROM season WHERE id = ?", (season_id,)).fetchone()
    for sid in (row["id"], row["parent_id"]) if row else ():
        if sid is None:
            continue
        found = conn.execute(
            "SELECT url FROM art_asset WHERE season_id = ? AND episode_kind = 'regular'"
            " AND kind IN ('banner', 'background') AND selected = 1"
            " ORDER BY CASE kind WHEN 'banner' THEN 0 ELSE 1 END LIMIT 1", (sid,),
        ).fetchone()
        if found:
            return found["url"]
    return None
