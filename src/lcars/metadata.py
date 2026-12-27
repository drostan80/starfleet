"""On-demand external metadata fetch — SCOPE.md §4 Phase A / §5.1/§5.2/
§5.4/§5.5/§5.8, BUILD_PLAN.md A.8.

Orchestrates the "immediate one-shot metadata fetch (poster, synopsis,
cast, episode list, external ids) on show creation" Phase A's own intro
text describes. Per the user's explicit direction (2026-08-08, asked
directly rather than assuming A.4/A.7's original "client fetches, LCARS
reconciles" framing carried over): LCARS itself makes these calls —
that framing was only ever a Data-shaped transitional stage, not the
end state ("ultimately all compute and fetch will be handled on the
server by lcars, so might as well built it this way now"). Data keeps
its own separate, pre-existing Sonarr/AniList access for now (A.17,
its own repo) — this module doesn't change that, it's a second,
independent path other clients (or Data itself, later) can also use.

Best-effort throughout (confirmed 2026-08-08): a service being
unreachable never blocks show creation, and a failure in one source
branch (AniList/Sonarr/Radarr) doesn't stop the others from still
running. Each branch's whole body runs under `_guarded` — deliberately
catching bare `Exception`, not just each client's own error class: a
malformed/unexpected API response should never crash addShow either,
only skip that one branch. Failures are never silent: each one opens/
extends a pending_review entry (entity_type='show', reusing §5.6's
existing value-chain-accumulation mechanism rather than inventing a
second "something needs attention" channel) so a human can see it via
the same pendingReviews surface as everything else — and retry, by
simply calling fetch_and_populate() again (exposed as its own
standalone `refreshShowMetadata` mutation, resolvers.py), the same
function addShow already calls inline. "No silent fail... manual fix
by user is also an option" (the user's own words) is satisfied by this
pairing: visible via pending_review, retriable via the mutation. Every
write here is upsert-shaped specifically so a retry after a partial
failure is always safe to just re-run in full.

`season`'s auto-creation here (season_number=1, manual_override=True)
is confirmed in the same round: the anilistId/malId used came from
whatever the caller already supplied on addShow's input — the same
class of "a human already confirmed this" information setSeasonMapping
treats as manual_override. No franchise auto-creation (confirmed
separately, same round): franchise stays a deliberately-created
grouping (§5.9), never a universal per-show wrapper — "no auto
franchise if the system can still confirm ... mapping change first" —
satisfied as-is, since franchise_member (§5.9) already links to
existing show/season/episode rows without needing them restructured;
nothing here needs to change for a later franchise relationship to be
recorded.
"""

import json
import logging
import statistics
import time
from collections.abc import Callable
from datetime import datetime

from lcars import (
    add_check,
    air_sources,
    air_time,
    airdate_priority,
    anilist_client,
    art,
    db,
    fanart_client,
    freeze,
    fribb,
    ids,
    mal_client,
    numbering,
    pending_review,
    radarr_client,
    reviews,
    season_mapping,
    season_ranges,
    service_health,
    sonarr_client,
    sonarr_match,
    status_rules,
    tmdb_client,
    tvmaze,
    util,
)
from lcars.config import get_current

log = logging.getLogger(__name__)

# A.19 — mirrors shows.py's own _EXTERNAL_ID_URL_TEMPLATES/
# _TMDB_URL_TEMPLATES exactly (migration 7196ca889757's show_external_id
# shape; moved there from resolvers.py at B.11d), duplicated here
# rather than imported: shows.py imports this module (create_show()
# calls fetch_and_populate() inline), so the reverse import would be
# circular.
_TMDB_TV_URL_TEMPLATE = "https://www.themoviedb.org/tv/{id}"


# A show's poster/banner column is what the calendar and lists display. A source refresh
# (AniList) must not replace it while an art asset is selected for that slot: the selection
# is the user's (or the cascade's) choice and the column mirrors it (art.sync_show_art_columns).
_KEEP_SELECTED_POSTER = (
    "CASE WHEN EXISTS (SELECT 1 FROM art_asset a WHERE a.show_id = show.id"
    " AND a.season_id IS NULL AND a.episode_kind = 'regular' AND a.kind = 'poster'"
    " AND a.selected = 1) THEN poster_url ELSE "
)
_KEEP_SELECTED_BANNER = (
    "CASE WHEN EXISTS (SELECT 1 FROM art_asset a WHERE a.show_id = show.id"
    " AND a.season_id IS NULL AND a.episode_kind = 'regular'"
    " AND a.kind IN ('banner', 'background') AND a.selected = 1) THEN banner_url ELSE "
)


def fetch_and_populate(conn, show_id: str) -> None:
    """Best-effort, never raises — see module docstring. Call once
    inline from addShow (creation) or any time after (retry/refresh)."""
    row = conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone()
    if row is None:
        raise ValueError(f"no such show: {show_id}")
    if freeze.frozen():
        log.warning("automation frozen: metadata fetch skipped for %s", show_id)
        return
    show = dict(row)

    if show["tracking_space"] == "anime":
        # A.24 (2026-08-09) — identity BEFORE metadata. §5.1 mandates an
        # AniList link for every anime show, but nothing enforced it and
        # `_fetch_anilist` below silently no-ops without one. Data's own
        # bridge (A.17) never sends an anilistId ("data's own add flow
        # often doesn't [have it]", its lcars_client.py) — so every anime
        # show it added landed permanently bare: no synopsis, poster,
        # cast, studio or duration, and no pending_review either, because
        # the missing link was treated as caller input rather than a
        # failure. A.20 made this sharper still: Fribb already resolves
        # the right AniList id into the *season* row moments later, one
        # table away from the code that needed it. This closes the loop
        # by resolving the show-level link first, from the same dataset,
        # so the fetch below just works on this run rather than never.
        _guarded(conn, show, "anilist", _ensure_anilist_link)
        show = dict(conn.execute("SELECT * FROM show WHERE id = ?", (show["id"],)).fetchone())
        _guarded(conn, show, "anilist", _fetch_anilist)
    else:
        # A.19 — AniList already covers duration for anime (its own
        # `duration` field, above); everything else gets it from TMDB.
        _guarded(conn, show, "tmdb", _fetch_tmdb_duration)
    if show["media_shape"] == "episodic":
        _guarded(conn, show, "sonarr", _fetch_sonarr)
    elif show["media_shape"] == "movie":
        _guarded(conn, show, "radarr", _fetch_radarr)
    if show["tracking_space"] == "anime":
        # B.4 — deliberately its own guarded call *after* the Sonarr fetch
        # above, not alongside _fetch_anilist earlier: on a show's very
        # first fetch (addShow), episode rows don't exist yet until
        # _fetch_sonarr just ran — reconciling air dates any earlier would
        # find nothing to match against on every first-ever fetch, only
        # correcting on the *next* refresh cycle a full day later. A
        # per-season loop against each season's own anilist_id besides, a
        # genuinely different id than _fetch_anilist's single show-level
        # one (see _reconcile_air_dates's own docstring).
        _guarded(conn, show, "anilist", _reconcile_air_dates)
    if show["media_shape"] == "episodic":
        # every source's schedule, refreshed and brought up to date (user 10-07)
        _guarded(conn, show, "tvmaze", _refresh_tvmaze)
        _guarded(conn, show, "schedule", _refresh_schedules)

    # B.1, §6.7/§11.2 — stamped unconditionally, regardless of which (if
    # any) branch above actually succeeded: this is an "attempt" marker,
    # not a "succeeded" one, matching every _guarded branch's own
    # best-effort/never-blocks philosophy. A genuine failure is already
    # visible via pending_review and retriable any time via
    # refreshShowMetadata — this stamp only prevents Ops's own daily pass
    # (Query.dueForMetadataRefresh) from re-attempting a show that was
    # just fetched, addShow's own inline call included, so a show created
    # today isn't immediately re-fetched by Ops's next poll the same day.
    conn.execute(
        "UPDATE show SET metadata_last_refreshed_at = ? WHERE id = ?",
        (util.now_utc_iso(), show_id),
    )


def _refresh_tvmaze(conn, show: dict) -> None:
    """TVmaze's episodes of a TV show (not anime: Syoboi/AniDB number those), re-read on every
    refresh — its schedule is one of the sources the calendar follows, and it changes (user
    10-07: the drip fetched each show once and never again). Best effort: no TVmaze id, or no
    answer, leaves what is stored."""
    if show["tracking_space"] == "anime":
        return
    tvmaze_id = _external_id(conn, show["id"], "tvmaze")
    if tvmaze_id in (None, "-1") or not str(tvmaze_id).isdigit():
        return
    episodes = tvmaze.fetch_episodes(int(tvmaze_id), specials=True)
    if not episodes:
        return
    now = util.now_utc_iso()
    tvmaze.ingest_episodes(conn, int(tvmaze_id), episodes, now, store_specials=True)
    tvmaze.mark_specials_fetched(conn, int(tvmaze_id), now)


def _refresh_schedules(conn, show: dict) -> None:
    air_sources.refresh_show_schedules(conn, show["id"])


def refresh_schedules_only(conn, show_id: str) -> None:
    """The daily refresh of a show the full pass is not owed to (a **planned** show, R1.0c):
    only its schedules — Sonarr's dates for the episodes already held, TVmaze (TV), AniList's
    airing schedule (anime) — and the rule applied to them. No episodes are added, nothing is
    renumbered, no status moves, no AniList link is resolved."""
    row = conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone()
    if row is None:
        raise ValueError(f"no such show: {show_id}")
    if freeze.frozen():
        log.warning("automation frozen: schedule refresh skipped for %s", show_id)
        return
    show = dict(row)
    if show["media_shape"] != "episodic":
        return
    if not air_sources.has_airing_season(conn, show_id):
        # every season has aired fully: nothing to refresh, no API call (user 10-07)
        conn.execute("UPDATE show SET metadata_last_refreshed_at = ? WHERE id = ?",
                     (util.now_utc_iso(), show_id))
        return
    _guarded(conn, show, "sonarr", _refresh_sonarr_dates)
    if show["tracking_space"] == "anime":
        _guarded(conn, show, "anilist", _reconcile_air_dates)
    _guarded(conn, show, "tvmaze", _refresh_tvmaze)
    _guarded(conn, show, "schedule", _refresh_schedules)
    conn.execute(
        "UPDATE show SET metadata_last_refreshed_at = ? WHERE id = ?",
        (util.now_utc_iso(), show_id),
    )


def _guarded(conn, show: dict, service: str, fn: Callable[[object, dict], None]) -> None:
    """Runs `fn(conn, show)`, catching anything at all — a malformed
    response should skip this one branch, never crash addShow or block
    the other branches. Deliberately broad (bare Exception), not just
    each client's own *Error class — see module docstring.

    **Deliberately NOT B.6's service-health choke point** — tried that
    first, reverted before commit: every one of this function's callers
    (`_ensure_anilist_link`/`_fetch_anilist`/`_reconcile_air_dates`/
    `_fetch_sonarr`/`_fetch_radarr`) has its own legitimate no-HTTP
    early-return path (missing external id, service not configured, no
    season carries an `anilist_id` yet...), so "`fn` returned without
    raising" does not mean "a request completed" — recording success
    here would have logged a false `ok` for a service never actually
    contacted this call, caught by a real, reproduced test failure
    (`test_add_show_fetch_failure_logs_pending_review_and_refresh_retries`:
    a genuine `_fetch_anilist` failure got silently overwritten back to
    `ok` by the very next `_guarded` call, `_reconcile_air_dates`,
    whose own no-mapped-season early return trivially "succeeded").
    §6.7's health tracking instead hooks each function's own actual
    client call directly — see `_fetch_anilist`/`_reconcile_air_dates`/
    `_fetch_sonarr`/`_fetch_radarr`'s own docstrings/comments."""
    try:
        with db.undo_on_error(conn):
            fn(conn, show)
    except Exception as e:
        # The step's own partial writes are gone (undo_on_error); its
        # service_health failure was committed before it raised.
        if pending_review.is_transient_error(e):
            log.warning("metadata fetch (%s) for %s failed, retried next pass: %s",
                        service, show["id"], e)
            return
        pending_review.open_or_extend(
            conn, "show", show["id"], "metadata_fetch", service, None, str(e)
        )


def _external_id(conn, show_id: str, service: str) -> str | None:
    if service in ("anilist", "mal"):
        return season_ranges.show_list_id(conn, show_id, service)  # R1.23
    row = conn.execute(
        "SELECT external_id FROM show_external_id WHERE show_id = ? AND service = ?",
        (show_id, service),
    ).fetchone()
    return row["external_id"] if row else None


# --- AniList (tracking_space = anime) ---------------------------------------


def _ensure_anilist_link(conn, show: dict) -> None:
    """§5.1's "anime **mandates** an AniList link, no exceptions" — made
    true rather than aspirational, A.24 (2026-08-09). Resolves the
    show-level `anilist` `show_external_id` from the show's tvdb id via
    the Fribb dataset when it's missing, using season 1 (the same
    convention `addShow`'s own `anilistId` input and `_upsert_season`
    already assume for "the show's" AniList entry).

    Never overwrites an existing link — a caller-supplied id is a human
    saying so, and outranks a dataset lookup (§3 principle 6). When the
    show has no tvdb id either, or Fribb has no match, a `pending_review`
    is opened rather than an error raised: hard-rejecting would break
    Data's bridge on every anime add, and §3 principle 1's "apply, then
    flag, never gate" governs here as everywhere else.
    """
    if _external_id(conn, show["id"], "anilist") is not None:
        return
    tvdb_id_str = _external_id(conn, show["id"], "tvdb")
    if tvdb_id_str is None:
        pending_review.open_or_extend(
            conn,
            "show",
            show["id"],
            "anilist_id",
            "anilist",
            None,
            "anime show has neither an AniList nor a tvdb id — cannot resolve (§5.1)",
        )
        conn.commit()
        return

    dataset = fribb.load_dataset()
    index = fribb.build_tvdb_index(dataset)
    candidate = fribb.resolve_season_candidate(index, int(tvdb_id_str), 1)
    anilist_id, _mal_id = fribb.extract_ids(candidate)
    # R1.23: the id goes on the season Fribb places it in, not "season 1".
    season_number = ((candidate or {}).get("season") or {}).get("tvdb") or 1
    if anilist_id is None:
        # No review: AniList ids live on seasons now (R1.23) and a TVDB show without an AniList
        # entry is normal — information, not something to answer (10-05).
        return

    _upsert_season(conn, show["id"], season_number, anilist_id, _mal_id, source="fribb")
    conn.commit()


def _sync_synonyms(conn, show_id: str, synonyms: list, now: str) -> None:
    """AniList's `Media.synonyms` -> the `show_synonym` child table,
    delete-then-insert so a re-fetch stays idempotent and picks up any
    synonyms AniList has since added (unlike the write-once title
    columns, this list legitimately grows). Deduplicated and blank-
    stripped here; `UNIQUE(show_id, synonym)` is the backstop. Only ever
    touches this one show's own rows — never another show's, and never a
    manual `display_title_override` (a separate `show` column)."""
    conn.execute("DELETE FROM show_synonym WHERE show_id = ?", (show_id,))
    seen: set[str] = set()
    for raw in synonyms:
        synonym = (raw or "").strip()
        if not synonym or synonym in seen:
            continue
        seen.add(synonym)
        conn.execute(
            "INSERT INTO show_synonym (show_id, synonym, created_at) VALUES (?, ?, ?)",
            (show_id, synonym, now),
        )


def _fetch_anilist(conn, show: dict) -> None:
    anilist_id_str = _external_id(conn, show["id"], "anilist")
    if anilist_id_str is None:
        # tracking_space = anime mandates an AniList link (§5.1) — the
        # caller should have supplied anilistId on addShow's input.
        # Nothing to fetch without it; this is a caller-input gap, not
        # an unreachable-service failure, so no pending_review entry.
        return
    # §6.7, B.6 — hooked right here, not in _guarded (that function's own
    # docstring has the full "no-HTTP early-return" reasoning): this is
    # the actual outbound call, the only point that can honestly say
    # "AniList was/wasn't reachable" this call.
    try:
        media = anilist_client.fetch_media(int(anilist_id_str))
    except anilist_client.AniListError as e:
        service_health.record_failure(conn, "anilist", str(e))
        conn.commit()
        # Source failover (2026-09-05): AniList is unreachable — try MAL
        # for scalar metadata (poster, synopsis, total_episodes, duration).
        # Deliberately fires only on the raise path, never on None (a
        # genuinely-nonexistent AniList id triggering a MAL fetch against a
        # possibly-stale mal_id mapping would overwrite good data with a
        # different show's). Skips studios, characters, relations, sequel
        # proposals — those carry AniList-namespaced IDs that MAL can't
        # provide without cross-namespace corruption.
        #
        # Still re-raises the AniListError after the fallback attempt:
        # _guarded logs a pending_review for the AniList failure so the
        # user knows to retry later for full metadata (studios, cast,
        # relations, banner, genres — everything MAL can't fill). The
        # fallback is best-effort gap-fill, not a full substitute.
        try:
            _fetch_mal_fallback(conn, show)
            # Kept on purpose: committed so _guarded's undo of this failed
            # step doesn't discard the gap-fill.
            conn.commit()
        except Exception:
            log.exception("MAL fallback also failed during AniList outage")
        raise
    service_health.record_success(conn, "anilist")
    conn.commit()
    if media is None:
        return

    now = util.now_utc_iso()
    genres = media.get("genres")
    conn.execute(
        "UPDATE show SET"
        f"  poster_url = {_KEEP_SELECTED_POSTER}COALESCE(?, poster_url) END,"
        f"  banner_url = {_KEEP_SELECTED_BANNER}COALESCE(?, banner_url) END,"
        "  synopsis = COALESCE(?, synopsis),"
        "  genres_raw = COALESCE(?, genres_raw),"
        "  total_episodes = COALESCE(?, total_episodes),"
        "  duration_minutes = COALESCE(?, duration_minutes),"
        "  updated_at = ?"
        " WHERE id = ?",
        (
            (media.get("coverImage") or {}).get("large"),
            media.get("bannerImage"),
            media.get("description"),
            json.dumps(genres) if genres else None,
            media.get("episodes"),
            media.get("duration"),
            now,
            show["id"],
        ),
    )

    # Store AniList cover/banner as art assets
    cover_img = media.get("coverImage") or {}
    art.store_anilist_art(
        conn, show["id"], None,
        cover_img.get("large"), cover_img.get("extraLarge"),
        media.get("bannerImage"),
    )

    _sync_synonyms(conn, show["id"], media.get("synonyms") or [], now)

    # Only promote S1 to manual on the *initial* addShow fetch — not on
    # refresh, where _upsert_season would silently convert every fribb-
    # matched S1 to manual (batch 4.1 bug, 2026-09-02).
    # metadata_last_refreshed_at is stamped at the end of
    # fetch_and_populate, so it's still NULL on the very first call
    # (addShow's own inline fetch) and set on every subsequent refresh.
    if show.get("metadata_last_refreshed_at") is None:
        # Prefer an already-recorded show-level mal_id (addShow's own
        # explicit `malId` input, written directly to show_external_id
        # by create_show before this fetch ever runs) over AniList's own
        # fetched idMal. Found live, 2026-09-22: these two could silently
        # disagree — a human's explicit malId at add time never actually
        # reached season 1, which took whatever AniList's fetch reported
        # instead, a real desync invisible until season_ranges.
        # upsert_season_external_id started mirroring season 1's own id
        # back onto show_external_id and it overwrote the human's choice.
        s1_mal_id = _external_id(conn, show["id"], "mal")
        s1_mal_id = int(s1_mal_id) if s1_mal_id is not None else media.get("idMal")
        _upsert_season(
            conn, show["id"], 1, int(anilist_id_str), s1_mal_id,
        )

    for studio in (media.get("studios") or {}).get("nodes") or []:
        if studio.get("id") is not None and studio.get("name"):
            _link_studio(conn, show["id"], studio, "studio")

    for edge in (media.get("characters") or {}).get("edges") or []:
        character_name = ((edge.get("node") or {}).get("name") or {}).get("full")
        voice_actors = edge.get("voiceActors") or []
        if voice_actors and (voice_actors[0].get("name") or {}).get("full"):
            _link_person(conn, show["id"], voice_actors[0], "voice_actor", character_name)

    for edge in (media.get("relations") or {}).get("edges") or []:
        node = edge.get("node") or {}
        is_trackable = node.get("format") in anilist_client.ANIME_RELATION_FORMATS
        if node.get("id") is not None and is_trackable:
            _link_relation(conn, show["id"], node, edge.get("relationType"))
            if show.get("tracked"):
                _add_related(conn, int(anilist_id_str), node, edge.get("relationType"))


def _fetch_mal_fallback(conn, show: dict) -> None:
    """AniList→MAL source failover (2026-09-05) — scalars only.

    Called from `_fetch_anilist`'s AniListError handler when the primary
    source is unreachable. Writes **only into NULL columns**, never
    overwrites an existing AniList-sourced value — so one outage can't
    permanently degrade a show's metadata; a later AniList refresh fills
    authoritatively when it's back.

    Deliberately skips:
    - **Studios/characters/relations/sequel proposals** — those tables
      carry AniList-namespaced IDs. MAL IDs in the same columns would
      silently corrupt cross-show lookups and sequel detection.
    - **banner_url** — MAL has no banner equivalent; substituting the
      poster would break layouts that expect a wide banner.
    - **genres_raw** — MAL's genre vocabulary differs from AniList's
      (e.g. MAL has "Shounen"/"Shoujo" demographics mixed with genres);
      mixing vocabularies makes browse-by-genre inconsistent.
    - **Synonyms** — MAL's `alternative_titles.synonyms` is a different,
      usually shorter list; mixing sources would need dedup logic that
      isn't worth it for a fallback path.
    - **Art assets** — `art.store_anilist_art` assumes AniList CDN URLs;
      MAL CDN URLs have different path conventions and lifetimes.
    - **Season upsert** — `_upsert_season` is only safe on the initial
      addShow fetch (metadata_last_refreshed_at IS NULL guard), and a
      fallback during an outage is definitionally a refresh, not a first
      fetch.

    - **total_episodes** — MAL's merged-parent `num_episodes` is the sum
      across all parts; for a split entry only one part gets tracked,
      `dueForMetadataRefresh` only revisits watching+airing shows, so a
      wrong count on a completed part is permanent. Poster/synopsis/
      duration degrade gracefully (approximately right for a part);
      total_episodes doesn't — a wrong progress denominator is worse
      than NULL.

    Uses `mal_client.fetch_anime_details` (public API, client_id only,
    no user OAuth token needed). Deliberately does **not** record
    `service_health` for MAL: the public API and the OAuth push path
    are independent failure domains — a public-API hiccup shouldn't
    flip the MAL status bar to "unreachable" when token-based sync is
    fine. If MAL is also unreachable, the caller logs the exception
    and re-raises the original AniListError so `_guarded` still opens
    a pending_review.

    Commit note: the UPDATEs below are not explicitly committed here —
    they ride the caller's commit (`shows.create_show` line 248 /
    `resolve_refresh_show_metadata` line 2207), same as `_guarded`'s
    own `pending_review.open_or_extend`.
    """
    mal_id_str = _external_id(conn, show["id"], "mal")
    if mal_id_str is None:
        log.info("MAL fallback skipped for %s: no MAL external id", show["id"])
        return

    # Guard: AniList sometimes splits what MAL keeps as one entry into
    # several Media entries (Ao Haru Ride PAGE.13/unwritten, Summer
    # Pockets chapters, etc. — see _existing_related_show's docstring).
    # When >1 LCARS show shares the same mal external_id, writing the
    # merged MAL entry's data would put wrong values (especially
    # num_episodes, which is the total across all parts) into each split
    # part's columns.  Skip instead — the data is ambiguous.
    (shared_count,) = conn.execute(
        "SELECT COUNT(DISTINCT show_id) FROM ("
        " SELECT show_id FROM show_external_id WHERE service = 'mal' AND external_id = ?"
        " UNION SELECT show_id FROM season WHERE mal_id = ?)",  # R1.23: season level too
        (mal_id_str, int(mal_id_str)),
    ).fetchone()
    if shared_count > 1:
        log.info(
            "MAL fallback skipped for %s: mal_id %s is shared by %d shows",
            show["id"], mal_id_str, shared_count,
        )
        return

    cfg = get_current()
    if not cfg.mal_client_id:
        log.info("MAL fallback skipped: mal_client_id not configured")
        return

    try:
        details = mal_client.fetch_anime_details(int(mal_id_str), cfg.mal_client_id)
    except mal_client.MALError as e:
        log.warning("MAL fallback also failed for %s: %s", show["id"], e)
        raise
    if details is None:
        log.info("MAL fallback: mal_id %s returned 404", mal_id_str)
        return

    poster = (details.get("main_picture") or {}).get("large")
    synopsis = details.get("synopsis")
    # MAL's average_episode_duration is in seconds; LCARS stores minutes
    duration_seconds = details.get("average_episode_duration")
    duration_minutes = round(duration_seconds / 60) if duration_seconds else None

    now = util.now_utc_iso()
    # Key difference from _fetch_anilist's COALESCE pattern: this uses
    # "WHERE ... AND column IS NULL" guards so MAL data ONLY fills empty
    # columns, never overwrites an AniList-sourced value that's already
    # there. _fetch_anilist uses COALESCE(new, old) which lets the new
    # value win — that's correct for the primary source, wrong for a
    # fallback that should never degrade existing data.
    if poster:
        conn.execute(
            "UPDATE show SET poster_url = ?, updated_at = ?"
            " WHERE id = ? AND poster_url IS NULL",
            (poster, now, show["id"]),
        )
    if synopsis:
        conn.execute(
            "UPDATE show SET synopsis = ?, updated_at = ?"
            " WHERE id = ? AND synopsis IS NULL",
            (synopsis, now, show["id"]),
        )
    if duration_minutes:
        conn.execute(
            "UPDATE show SET duration_minutes = ?, updated_at = ?"
            " WHERE id = ? AND duration_minutes IS NULL",
            (duration_minutes, now, show["id"]),
        )

    log.info(
        "MAL fallback filled metadata for %s (mal_id=%s): "
        "poster=%s synopsis=%s duration=%s",
        show["id"],
        mal_id_str,
        poster is not None,
        synopsis is not None,
        duration_minutes,
    )


def _reconcile_air_dates(conn, show: dict) -> None:
    """§5.2/§6.7, B.4 — AniList `airingSchedule` air-date reconciliation.
    A separate pass from `_fetch_anilist` above, its own `_guarded()`
    call in `fetch_and_populate` below, deliberately: that function's
    single `fetch_media()` call is scoped to the show-level AniList id
    (season 1's, by `_upsert_season`'s own convention); this one needs
    a *different* AniList id per season (`season.anilist_id`, B.2's own
    Fribb-resolved crosswalk — a split-cour sequel is a wholly separate
    AniList Media entry from its first cour), so it's a real per-season
    loop, not a single call.

    Rides the exact same cadence `_fetch_anilist` does — no new
    due-query/mutation (confirmed with the user, B.4): Ops's daily pass
    already selects watching+actively-airing shows only
    (`dueForMetadataRefresh`), the same set B.4 needs, so a dedicated
    poll would only duplicate that filter for no benefit.

    Fetches the *full* airingSchedule (not `notYetAired`-filtered) so
    an already-aired episode's date gets reconciled too, not just
    upcoming ones (confirmed with the user) — matching §6.7's own
    "reconciliation" framing rather than a lookahead.

    **Manual dates are protected, revised 2026-08-09 after this
    function's first draft shipped** — the user's own reasoning: only
    a genuine reschedule signal (animeschedule.net, B.5) should
    override a value they've deliberately corrected; AniList/Sonarr
    repeatedly re-asserting stale or wrong data over an already-fixed
    value is exactly the "stubborn weekly rewrite" the user flagged as
    the failure mode to avoid. So this function skips outright (no
    write, no `pending_review`) whenever the existing `air_date_source`
    is already `'manual'` — the same hard-gate shape
    `season_mapping.py`'s own `reconcile_season()` already gives
    `season.manual_override` (§3 principle 6), extended here to
    per-episode manual air dates specifically for AniList/Sonarr.
    `SCOPE.md` §6.7's own text is corrected to match.

    **Also skips `'animeschedule'`, added 2026-08-09 (B.8) — closing a
    real gap B.5 exposed**: B.5 shipped animeschedule.net as a genuine
    reconciliation source, ranked *above* AniList in §6.7's priority
    order (`Manual > animeschedule.net > AniList > Sonarr raw`). This
    function predates B.5 and only ever guarded against `'manual'`, so
    an animeschedule-sourced date survived only until this same daily
    pass next ran and silently overwrote it — a live violation of that
    priority order in already-shipped code, not a hypothetical. Same
    treatment as the manual case: skip outright, no write, no
    `pending_review` (there's nothing to flag — a lower-priority source
    correctly declining to overwrite a higher-priority one is expected
    behavior, the same reasoning the manual-date skip above already
    uses).

    **Season-split guard, same date, real and confirmed live** (not
    hypothetical) — a single TVDB season can span *multiple* separate
    AniList Media entries (Attack on Titan's own Season 3: one
    22-episode TVDB season, two AniList entries of 12 and 10 episodes
    each). `season.anilist_id` can only point at one of them, so if
    LCARS's own episode count for a season exceeds that Media entry's
    own reported `episodes` count, per-episode matching is unsafe —
    skipped entirely, with a `pending_review` opened on the *season*
    (not each individual episode) so a human can investigate and fix
    the underlying season/anilist_id mapping. The fuller fix — letting
    a human resolve that review by specifying an actual episode-range
    split (episodes X-Y are Media A, P-Q are Media B) — needs a real,
    structured way to store that mapping that doesn't exist yet
    (`pending_review`'s own resolution is free-text only); flagged as
    a genuine follow-up, deliberately not built as part of B.4.

    **Real bug found and fixed 2026-08-12**, driving the pending_review
    backlog toward zero: open_or_extend (SS5.6) only re-extends an
    *unresolved* entry -- once a human resolves one of these, the very
    next daily pass (this function rides dueForMetadataRefresh's own
    cadence, see above) finds the exact same episode-count mismatch
    again and opens a brand new entry, since nothing here remembered a
    resolved decision. Confirmed live for two real shows (Tonbo!,
    Chitose Is in the Ramune Bottle) whose season.anilist_id happens to
    carry manual_override = 1 (set via ordinary addShow/link-time
    linking, not a deliberate "yes, I accept this exact mismatch"
    review action) -- manual_override alone is NOT a safe gate here
    (tried first, reverted: it broke this file's own
    test_anilist_air_date_reconciliation_skips_a_season_that_spans_
    multiple_anilist_entries, whose Attack-on-Titan-shaped season is
    ALSO manual_override = 1 via the exact same addShow(anilistId=...)
    path, and legitimately must still get flagged -- manual_override
    there only ever means "this is confirmed to be the right AniList
    entry," never "the human has seen and accepted this specific
    episode-count gap"). The real fix instead: skip opening a *new*
    review only when a review carrying this exact message was already
    resolved (pending_review.already_resolved_with) -- the same
    "unchanged re-check stays silent" principle reconcile_season()'s
    own existing["anilist_id"] != anilist_id comparison already gives
    Fribb matches, just expressed against a resolved chain instead of
    a stored column, since this branch's "value" is a computed message,
    not a single field. A genuinely new mismatch (the counts on either
    side actually changed) produces different text and opens for real.

    **Redesigned 2026-09-22** — the fixed "manual > animeschedule >
    syoboi" skip-tuple above described a real hierarchy that existed at
    the time, but a *fixed* hierarchy has its own failure mode: a
    higher-ranked source can be tracking a genuinely different, later
    real broadcast than a lower-ranked source's already-correct,
    already-aired date, and nothing could ever correct it (confirmed
    live: "The World Is Dancing" episode 13 — a stale future Syoboi
    date for a Thursday TV slot outranked AniDB's correct date for the
    actual Monday release that had already been grabbed and watched).
    The skip-tuple is gone; every candidate now goes through
    `airdate_priority.should_apply()` — same source re-asserting a
    changed value always applies (a genuine reschedule can move
    later); a *different* source only wins by proposing an *earlier*
    real date, never a later one. `manual` stays absolute either way.
    The specific "already-downloaded + a later date" flag below is
    kept as a visibility case on top of that general rule, not as the
    only thing preventing the overwrite — it would already be rejected
    silently by `should_apply()`, but a confirmed-real episode having
    its date disputed backward-incompatibly is worth a human glance,
    unlike ordinary pre-air schedule churn.
    """
    seasons = conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND anilist_id IS NOT NULL",
        (show["id"],),
    ).fetchall()
    now = util.now_utc_iso()
    finished = air_sources.finished_seasons(conn, show["id"])
    # What the entries say together, judged after the loop (a season and its parts may each hold
    # an entry): episodes a whole schedule covers, episodes some entry lists, and episodes of an
    # entry whose answer can't be judged.
    covered: set[str] = set()
    listed: set[str] = set()
    unjudged: set[str] = set()
    for season in seasons:
        if season["season_number"] in finished:
            continue  # a season that has aired fully: no API call, its dates never change (10-07)
        if conn.execute(
            "SELECT 1 FROM season o WHERE o.show_id = ? AND o.id != ? AND o.anilist_id = ?"
            " AND o.status != 'skipped' LIMIT 1",
            (show["id"], season["id"], season["anilist_id"]),
        ).fetchone():
            # R1.22: an AniList entry belongs to one level (an entry over several seasons,
            # R1.22b, numbers its episodes across them, not per season): its schedule is not
            # written onto this level's episodes, which would number it from 1 again
            unjudged |= set(_anilist_episode_ids(conn, show["id"], season).values())
            continue
        # §6.7, B.6 — hooked at the actual call, same reasoning
        # _fetch_anilist gives (not _guarded, which wraps this whole
        # function and would record "ok" even for a show with zero
        # seasons carrying an anilist_id — a real, no-HTTP-at-all
        # case `_guarded`'s own docstring has the full story on).
        # One call per season in this loop: the last season checked
        # this pass is what service_health ends up showing — accepted
        # as "is it reachable right now," not changed here.
        try:
            result = anilist_client.fetch_airing_schedule(season["anilist_id"])
        except anilist_client.AniListError as e:
            service_health.record_failure(conn, "anilist", str(e))
            conn.commit()
            raise
        service_health.record_success(conn, "anilist")
        conn.commit()
        # AniList's episode N -> the LCARS episode: for a TVDB season its own episode N; for a
        # part (one cour of a TVDB season, its own AniList entry) the N-th episode of the part.
        by_number = _anilist_episode_ids(conn, show["id"], season)
        level_ids = set(by_number.values())
        if not result:
            unjudged |= level_ids  # AniList knows no such entry: it says nothing about them
            continue
        if result.get("complete"):
            covered |= level_ids
        else:
            unjudged |= level_ids
        if not result["nodes"]:
            continue  # announced, no episode dated (yet, or any more)

        first_node = min((n["airingAt"] for n in result["nodes"]), default=None)
        if first_node is not None and air_sources.starts_before_previous_season_ended(
            conn, show["id"], season["season_number"], util.unix_to_iso(first_node)
        ):
            # R1.6: this entry's schedule begins before the season before it ended — it is
            # that season's (or another entry's) schedule, not this one's: no dates, no candidate
            unjudged |= level_ids
            continue

        listed |= {by_number[n["episode"]] for n in result["nodes"] if n["episode"] in by_number}
        anilist_episode_count = result["episodes"]
        lcars_episode_count = _real_episode_count(conn, by_number)
        if anilist_episode_count is not None and lcars_episode_count > anilist_episode_count:
            # R1.11w: a count difference is information (`lcars rulecheck` lists it), not a review —
            # nothing on a review can fix it from there (user, 10-06: the ids are right; what
            # resolves it is a different span, a mini/special in the plan, or an extra date for a
            # schedule change). The air-date reconciliation still skips this season, and the
            # reviews this check opened before are closed.
            pending_review.close_obsolete(
                conn, "season", season["id"], "anilist_id",
                "a count difference is no longer a review (R1.11w)", source="anilist",
                reason_like=_WIDTH_REVIEW_MARK,
            )
            continue

        # Every read of AniList's schedule is kept as a candidate (air_sources) — before the
        # wrong-entry guard below, so a schedule the guard distrusts can still be seen and chosen
        # in the schedule chooser (user 10-07). The width guard above already skipped a season
        # whose episodes the entry does not cover one-to-one.
        for node in result["nodes"]:
            candidate_episode = by_number.get(node["episode"])
            if candidate_episode is not None:
                air_sources.record_candidate(
                    conn, candidate_episode, "anilist", "", util.unix_to_iso(node["airingAt"])
                )

        # A season that follows a schedule the user chose takes no AniList dates (nothing below
        # writes to it), so a guard about whether AniList's link is right has nothing to protect
        # (user 10-07: Kanojo no Tomodachi's stale review, a Syoboi schedule chosen).
        if conn.execute(
            "SELECT 1 FROM season_air_choice WHERE season_id = ?", (season["id"],)
        ).fetchone():
            pending_review.close_obsolete(
                conn, "season", season["id"], "anilist_id",
                "the season follows a schedule you chose", source="anilist",
            )
            continue

        # 2026-09-23 — wrong-entry guard. Slime's LCARS S4 (the 2024
        # season) carried the 2026 season's AniList id; its episode count
        # matched (24 = 24), so the guard above passed, and this pass
        # wrote the 2026 schedule over every S4 date. Sonarr's own raw
        # date for the same episode is independent of the AniList link:
        # if AniList's schedule sits months away from it, the link — not
        # the date — is what's wrong. Flag the season, write nothing.
        drift_days = _anilist_schedule_drift_days(conn, by_number, result["nodes"])
        if drift_days is not None and drift_days > _ANILIST_SCHEDULE_MAX_DRIFT_DAYS:
            unjudged |= level_ids
            reason = (
                f"season {season['season_number']}: AniList media {season['anilist_id']}'s "
                f"airing schedule is ~{int(drift_days)} days from Sonarr's own dates for "
                "the same episodes — likely linked to the wrong AniList entry; air-date "
                "reconciliation skipped for this season"
            )
            if not pending_review.already_resolved_with(
                conn, "season", season["id"], "anilist_id", reason
            ):
                # R4.8b: a review always offers a way to resolve it (user 10-07: this one had none)
                reviews.open_review(
                    conn, "season", season["id"], "anilist_id", "anilist", reason, ["link_ok"],
                    {"season_id": season["id"], "anilist_id": season["anilist_id"]},
                    show_id=show["id"],
                )
            continue

        # both guards passed: an earlier "wrong entry / spans several entries" review is obsolete
        pending_review.close_obsolete(
            conn, "season", season["id"], "anilist_id",
            "the AniList schedule now agrees with the episodes", source="anilist",
        )
        history_cutoff = util.utc_iso_offset(-air_sources.HISTORY_DAYS)
        for node in result["nodes"]:
            episode_id = by_number.get(node["episode"])
            episode_row = None if episode_id is None else conn.execute(
                "SELECT id, air_date_utc, air_date_source, air_precision, air_aired_at,"
                " available_via_sonarr FROM episode WHERE id = ?", (episode_id,),
            ).fetchone()
            if episode_row is None:
                continue  # not yet fetched into LCARS — A.8's Sonarr fetch's job, not this one's
            current_source = episode_row["air_date_source"]
            current_date = episode_row["air_date_utc"]
            new_air_date = util.unix_to_iso(node["airingAt"])
            if current_date == new_air_date or airdate_priority.within_tolerance(
                current_date, new_air_date
            ):
                continue  # the same time to within a few minutes: no change, no review
            if air_sources.episode_is_locked(conn, episode_row["id"]):
                continue  # the season follows a schedule the user chose (air_sources)
            if current_date is not None and (
                episode_row["air_aired_at"] or current_date
            ) < history_cutoff:
                # long aired (R1.0b): the file, not a schedule, is the truth; the candidate above
                # stays visible, but history is not rewritten
                continue

            # 2026-08-15 — real, user-caught bug: "Draw This, Then Die!"
            # episode 7. AniList's `airingSchedule` is one global value
            # that can reflect an overseas-only delay while the real
            # Japan broadcast (and the real, already-imported file)
            # landed on the original date. Generalized 2026-09-22 from
            # "source == sonarr" to any different source — the point was
            # never specifically about Sonarr, it's "a confirmed-real,
            # already-downloaded episode having its date disputed
            # *later* is worth a human glance," regardless of which
            # source currently holds it. Excludes AniList re-asserting
            # its own value (current_source == "anilist") — that's a
            # same-source reschedule, not a dispute; should_apply()
            # below already lets it through, and it's not the "a
            # different source is second-guessing reality" case this
            # flag exists for.
            if (
                episode_row["available_via_sonarr"] == "available"
                and current_source != "anilist"
                and current_date is not None
                and new_air_date > current_date
            ):
                # Not applied (the downloaded file proves the current date), and no review any
                # more (10-05: it was always "keep the downloaded date" — pure noise); AniList's
                # date stays visible as a candidate in the schedule chooser (air_sources).
                continue

            if not airdate_priority.should_apply(
                "anilist", new_air_date, current_source, current_date,
                existing_precision=episode_row["air_precision"] or "time",
            ) or not status_rules.episode_followed(conn, episode_row["id"]):  # R2.10
                continue  # see airdate_priority.py: same-source updates, else earliest wins

            conn.execute(
                "UPDATE episode SET air_date_utc = ?, air_date_source = 'anilist',"
                " air_precision = NULL, air_local_date = NULL, air_aired_at = NULL,"
                " updated_at = ? WHERE id = ?",
                (new_air_date, now, episode_row["id"]),
            )

    # Reached only when every entry answered (an error leaves this function above). The schedules
    # step that follows fills an emptied date from another source, if one has it.
    air_sources.withdraw_candidates(conn, show["id"], "anilist", covered - listed - unjudged)


_ANILIST_SCHEDULE_MAX_DRIFT_DAYS = 60
# the text of the width reviews opened until v0.4.5 (closed, never opened again); the drift review
# shares their entity, field and source, so the text is what tells them apart
_WIDTH_REVIEW_MARK = "likely spans multiple AniList entries"
_ANILIST_SCHEDULE_DRIFT_MIN_SAMPLE = 3


def _real_episode_count(conn, by_number: dict[int, str]) -> int:
    """The episodes of the level TVDB/Sonarr really lists: a provisional episode (R1.2g, made from
    Syoboi's broadcast list until TVDB has it) is no evidence the entry spans another one — it was
    what made K-ON! S2 and Love, Chunibyo S2 skip the AniList dates (user 10-06)."""
    if not by_number:
        return 0
    marks = ",".join("?" for _ in by_number)
    provisional = conn.execute(
        f"SELECT COUNT(*) FROM episode WHERE provisional = 1 AND id IN ({marks})",
        list(by_number.values())).fetchone()[0]
    return len(by_number) - provisional


def _anilist_episode_ids(conn, show_id: str, season) -> dict[int, str]:
    """{AniList episode number: LCARS episode id} for one level that holds an AniList id."""
    if season["kind"] == "part":
        from lcars import list_sync

        return {n: e["id"] for n, e in enumerate(list_sync.level_episodes_ordered(conn, season), 1)}
    return {
        r["episode"]: r["id"]
        for r in conn.execute(
            "SELECT id, episode FROM episode WHERE show_id = ? AND season = ?",
            (show_id, season["season_number"]),
        )
    }


def _anilist_schedule_drift_days(conn, by_number: dict[int, str], nodes) -> float | None:
    """Median absolute gap, in days, between AniList's airing schedule and
    Sonarr's raw air date for the same LCARS episodes (None when no
    episode has both). Median, so one genuinely delayed episode can't
    trip it — only a whole schedule from a different broadcast can."""
    gaps = []
    for node in nodes:
        episode_id = by_number.get(node["episode"])
        row = None if episode_id is None else conn.execute(
            "SELECT air_date_raw_sonarr FROM episode WHERE id = ?", (episode_id,)
        ).fetchone()
        if row is None or not row["air_date_raw_sonarr"]:
            continue
        raw = datetime.fromisoformat(row["air_date_raw_sonarr"].replace("Z", "+00:00"))
        anilist = datetime.fromisoformat(
            util.unix_to_iso(node["airingAt"]).replace("Z", "+00:00")
        )
        gaps.append(abs((anilist - raw).total_seconds()) / 86400.0)
    if len(gaps) < _ANILIST_SCHEDULE_DRIFT_MIN_SAMPLE:
        return None  # too few paired dates to call the whole link wrong
    return statistics.median(gaps)


def _existing_related_show(conn, anilist_id: str, mal_id) -> str | None:
    """Checks `show_external_id` for either id — B.11d/B.11e follow-up,
    a real bug found live in the second deployed backfill run: AniList
    sometimes splits what MAL keeps as *one* entry into several
    separate Media entries (real cases found: "Ao Haru Ride PAGE.13"/
    "Ao Haru Ride: unwritten", Saint Seiya's own two-part split, a
    SYNDUALITY short, all four Summer Pockets chapter entries — each a
    genuinely distinct `anilist_id`, all sharing one `idMal`). Each one
    independently passed the old anilist_id-only check below as "no
    existing show", so each got its own stub — 4 real collision groups,
    6 excess rows, confirmed live: `SELECT service, external_id,
    COUNT(DISTINCT show_id) ... HAVING c > 1` came back non-empty for
    `mal` even after the B.11e promotion fix, which only ever guarded
    `shows.create_show()`'s own top-level entry point, not this
    module's separate `_link_relation`/`_create_relation_stub` path.

    Mirrors `shows.find_existing_show()`'s own multi-id check, not
    imported directly — `shows.py` already imports this module, so the
    reverse would be circular; kept as its own small local check
    instead, same "metadata.py keeps its own copy" precedent this
    module's `_EXTERNAL_ID_URL_TEMPLATES` already established (see
    `shows.py`'s own module docstring). A live SELECT on the same
    connection sees an uncommitted INSERT from earlier in the same
    request (SQLite's own read-your-own-writes), so this self-heals
    within one relation walk too — two edges on the same parent
    show's own relations list resolve to one stub, not two, the same
    write-time-not-snapshot shape the B.11e fix already established."""
    season = add_check._season_by_list_id(conn, int(anilist_id), mal_id)  # R1.23
    if season is not None and season["show_id"] is not None:
        return season["show_id"]
    row = conn.execute(
        "SELECT show_id FROM show_external_id WHERE service = 'anilist' AND external_id = ?",
        (anilist_id,),
    ).fetchone()
    if row is not None:
        return row["show_id"]
    if mal_id is not None:
        row = conn.execute(
            "SELECT show_id FROM show_external_id WHERE service = 'mal' AND external_id = ?",
            (str(mal_id),),
        ).fetchone()
        if row is not None:
            return row["show_id"]
    return None


def _link_relation(
    conn, show_id: str, related_media: dict, relation_type: str | None = None,
) -> None:
    """§5.9 — `show_relation` is directed, written whenever a show's
    AniList data reports a relation, one row for this direction only;
    the other show's own fetch (if/when it happens) writes its own
    direction independently. `related_show_id` is a real, non-nullable
    FK (§5.9's own table definition), so a related show LCARS has never
    seen before needs a real row to point at — resolved 2026-08-09
    (A.21, asked directly): auto-create it as a `tracked = false` stub,
    the same promotion-target shape §5.1's own "Show-row promotion
    paths" already describes ("a bare tracked = false relation/
    franchise stub becomes a real tracked show by flipping tracked =
    true"). No franchise auto-creation here either way (A.8's own "no
    auto franchise" precedent, §5.9 — a relation edge is not a
    franchise membership, `franchise_member` stays a deliberate,
    separate action)."""
    related_anilist_id = str(related_media["id"])
    related_show_id = _existing_related_show(conn, related_anilist_id, related_media.get("idMal"))
    if related_show_id is None:
        # Phase 5.2 (R3.5a): no untracked stub for a related entry any more;
        # whether it's added is the add check's call (`_add_related`).
        return

    now = util.now_utc_iso()
    conn.execute(
        "INSERT INTO show_relation (show_id, related_show_id, relation_type, created_at)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT(show_id, related_show_id) DO UPDATE"
        " SET relation_type = excluded.relation_type"
        " WHERE excluded.relation_type IS NOT NULL",
        (show_id, related_show_id, relation_type, now),
    )


def _add_related(conn, anilist_id: int, node: dict, relation_type: str | None) -> None:
    """Phase 5 (R3.4, R3.5, R3.5a): a related entry goes through the add
    check. Relation type decides nothing; it's added automatically only when
    it belongs to a tracked show by TVDB id; a link LCARS derives itself
    goes to you (R3.7a)."""
    title = node.get("title") or {}
    candidate = add_check.Candidate(
        add_check.RELATION,
        anilist_id=node["id"],
        mal_id=node.get("idMal"),
        titles=[t for t in (title.get("english"), title.get("romaji")) if t],
        media_type=node.get("format"),
        prequel_anilist_ids=[anilist_id] if relation_type == "SEQUEL" else [],
    )
    try:
        decision = add_check.classify(conn, candidate, fribb.load_dataset())
    except Exception:  # no Fribb dataset (network, no cache): tried on the next fetch
        log.warning("add check skipped for AniList %s: no Fribb dataset", node["id"])
        return
    if decision.kind in add_check.AUTOMATIC:
        add_check.apply_decision(conn, decision, candidate)
    elif decision.kind == "needs_user":
        add_check.review(conn, f"anilist:{node['id']}", decision, "anilist_relation", candidate)


def _upsert_season(
    conn, show_id: str, season_number: int, anilist_id: int | None, mal_id: int | None,
    *, source: str = "manual",
) -> None:
    """A caller-supplied id at addShow time is the same class of
    "a human already confirmed this" information setSeasonMapping
    treats as manual_override — see module docstring. Deliberately
    does NOT touch an already-manual_override row (§3 principle 6),
    same protection reconcileSeasonMapping (A.4) gives it."""
    now = util.now_utc_iso()
    existing = conn.execute(
        "SELECT id, manual_override FROM season WHERE show_id = ? AND season_number = ?"
        " AND kind = 'tvdb_season'",
        (show_id, season_number),
    ).fetchone()
    if existing is not None:
        if existing["manual_override"] or source != "manual":
            # Yours (or a dataset's guess): never overwritten, only an id it
            # lacks is filled in.
            conn.execute(
                "UPDATE season SET anilist_id = COALESCE(anilist_id, ?),"
                " mal_id = COALESCE(mal_id, ?), updated_at = ? WHERE id = ?",
                (anilist_id, mal_id, now, existing["id"]),
            )
            row = conn.execute(
                "SELECT anilist_id, mal_id FROM season WHERE id = ?", (existing["id"],)
            ).fetchone()
            season_ranges.upsert_season_external_id(
                conn, existing["id"], row["anilist_id"], row["mal_id"], now
            )
            return
        conn.execute(
            "UPDATE season SET anilist_id = ?, mal_id = ?, source = 'manual',"
            "     matched = 1, manual_override = 1, updated_at = ?"
            " WHERE id = ?",
            (anilist_id, mal_id, now, existing["id"]),
        )
        # S2 dual-write (see season_ranges.py)
        season_ranges.upsert_season_external_id(conn, existing["id"], anilist_id, mal_id, now)
        return
    season_id = ids.generate_id(conn, "z")
    manual = 1 if source == "manual" else 0
    conn.execute(
        "INSERT INTO season"
        " (id, show_id, season_number, status, anilist_id, mal_id, source, matched,"
        "  manual_override, created_at, updated_at)"
        " VALUES (?, ?, ?, 'planned', ?, ?, ?, 1, ?, ?, ?)",
        (season_id, show_id, season_number, anilist_id, mal_id, source, manual, now, now),
    )
    # S2 dual-write (see season_ranges.py)
    season_ranges.upsert_season_external_id(conn, season_id, anilist_id, mal_id, now)


def _link_studio(conn, show_id: str, studio: dict, role_type: str) -> None:
    """Upsert-by-AniList-id so the same real-world studio isn't
    duplicated across shows that share one (§5.8's external_service/
    external_id columns exist for exactly this)."""
    now = util.now_utc_iso()
    anilist_id = str(studio["id"])
    existing = conn.execute(
        "SELECT id FROM studio WHERE external_service = 'anilist' AND external_id = ?",
        (anilist_id,),
    ).fetchone()
    if existing is not None:
        studio_id = existing["id"]
    else:
        studio_id = ids.generate_id(conn, "d")
        conn.execute(
            "INSERT INTO studio (id, name, external_service, external_id, external_url, created_at)"
            " VALUES (?, ?, 'anilist', ?, ?, ?)",
            (studio_id, studio["name"], anilist_id, f"https://anilist.co/staff/{anilist_id}", now),
        )
    conn.execute(
        "INSERT OR IGNORE INTO show_studio (show_id, studio_id, role_type) VALUES (?, ?, ?)",
        (show_id, studio_id, role_type),
    )


def _link_person(conn, show_id: str, voice_actor: dict, role_type: str, character_name) -> None:
    """Upsert-by-AniList-id, same reasoning as _link_studio. The
    show_person guard checks (show_id, person_id, character_name)
    together, not just (show_id, person_id) like show_studio's plain
    `INSERT OR IGNORE` — a person can voice more than one character in
    the same show (§5.8's own "no composite natural-key PK" note), so
    collapsing on person alone would silently drop a second real role;
    keying on the full triple still makes a retry after a prior
    failure safe to just re-run without duplicating any one row."""
    now = util.now_utc_iso()
    anilist_id = str(voice_actor["id"])
    name = voice_actor["name"]["full"]
    existing = conn.execute(
        "SELECT id FROM person WHERE external_service = 'anilist' AND external_id = ?",
        (anilist_id,),
    ).fetchone()
    if existing is not None:
        person_id = existing["id"]
    else:
        person_id = ids.generate_id(conn, "p")
        conn.execute(
            "INSERT INTO person (id, name, external_service, external_id, external_url, created_at)"
            " VALUES (?, ?, 'anilist', ?, ?, ?)",
            (person_id, name, anilist_id, f"https://anilist.co/staff/{anilist_id}", now),
        )
    already_linked = conn.execute(
        "SELECT 1 FROM show_person WHERE show_id = ? AND person_id = ? AND character_name IS ?",
        (show_id, person_id, character_name),
    ).fetchone()
    if already_linked is None:
        conn.execute(
            "INSERT INTO show_person (show_id, person_id, role_type, character_name)"
            " VALUES (?, ?, ?, ?)",
            (show_id, person_id, role_type, character_name),
        )


# --- TMDB (everything except tracking_space = anime) — A.19 -----------------


def _fetch_tmdb_duration(conn, show: dict) -> None:
    """Fills `show.duration_minutes` for every non-anime show, movie or
    TV — AniList already covers anime via its own `duration` field
    (see `_fetch_anilist` above). A movie's tmdb id usually already
    exists (§5.4: movies key primarily on TMDB, native to Radarr); a
    non-anime TV show usually only carries a tvdb id (native to
    Sonarr), so this resolves TMDB's id via `find_by_tvdb_id` first and
    persists the result as a real `show_external_id` row (same
    upsert-by-show_id+service shape `linkShowExternalId` itself uses,
    resolvers.py) — a retry/refresh afterward reads it straight back,
    no need to re-resolve.

    2026-09-19 — also opportunistically fills `poster_url` (NEXT_UP.md,
    "faster list-page cover art"): `_fetch_sonarr`/`_fetch_radarr` only
    ever get a poster from their own service's *own* bundled image list,
    which is None whenever the show isn't (yet) actually added to
    Sonarr/Radarr, or that service's own image list happens to lack a
    poster entry — unlike anime, which always gets one eagerly from
    AniList (mandatory link) with a MAL fallback. This closes that gap
    the same way, via TMDB directly, for every non-anime show — same
    COALESCE-write shape as _fetch_sonarr/_fetch_radarr's own poster
    write, so whichever of the three (this one, Sonarr's, Radarr's) has
    already set a value is left alone by the ones that run after it,
    and Sonarr/Radarr (the more source-specific fetch, running later in
    fetch_and_populate) still wins when they do have their own poster."""
    cfg = get_current()
    if not cfg.tmdb_api_key:
        return  # not configured — same as "not linked", not a failure to report

    tmdb_id_str = _external_id(conn, show["id"], "tmdb")
    with tmdb_client.TmdbClient(cfg.tmdb_api_key) as client:
        if tmdb_id_str is None:
            tmdb_id_str = _resolve_and_store_tmdb_id(conn, show, client)
            if tmdb_id_str is None:
                return
        tmdb_id = int(tmdb_id_str)
        if show["media_shape"] == "movie":
            runtime = client.movie_runtime(tmdb_id)
            images = client.movie_images(tmdb_id)
        else:
            runtime = client.tv_episode_runtime(tmdb_id)
            images = client.tv_images(tmdb_id)

    poster_path = next(
        (p.get("file_path") for p in images.get("posters") or [] if p.get("file_path")), None
    )
    poster_url = art.TMDB_IMAGE_BASE + poster_path if poster_path else None

    if runtime or poster_url:
        conn.execute(
            "UPDATE show SET"
            "  duration_minutes = COALESCE(?, duration_minutes),"
            "  poster_url = COALESCE(?, poster_url),"
            "  updated_at = ?"
            " WHERE id = ?",
            (runtime, poster_url, util.now_utc_iso(), show["id"]),
        )


def _resolve_and_store_tmdb_id(conn, show: dict, client: "tmdb_client.TmdbClient") -> str | None:
    """Only the episodic (TV) side has a bridge to resolve through — a
    movie with no tmdb id at all has nothing this function can do
    about it (no title-search feature exists, out of A.19's own
    scope); `_fetch_tmdb_duration` above already no-ops for that case
    the same way every other "nothing to look up" branch in this file
    does."""
    if show["media_shape"] != "episodic":
        return None
    tvdb_id_str = _external_id(conn, show["id"], "tvdb")
    if tvdb_id_str is None:
        return None
    tmdb_id = client.find_by_tvdb_id(int(tvdb_id_str))
    if tmdb_id is None:
        return None
    now = util.now_utc_iso()
    conn.execute(
        "INSERT OR IGNORE INTO show_external_id (show_id, service, external_id, url, created_at)"
        " VALUES (?, 'tmdb', ?, ?, ?)",
        (show["id"], str(tmdb_id), _TMDB_TV_URL_TEMPLATE.format(id=tmdb_id), now),
    )
    return str(tmdb_id)


# --- Sonarr (media_shape = episodic) ----------------------------------------


def _availability_from_sonarr_episode(ep: dict) -> tuple[str, str | None]:
    """2026-08-15 — real bug found live: a freshly-Sonarr-linked show
    whose real import history predates the link showed every episode
    "missing" even with real files on disk. `_fetch_sonarr`'s own
    `INSERT INTO episode` never touched `available_via_sonarr`/
    `file_path_sonarr` at all, so they silently took the schema default
    (`'unavailable'`) — and the regular availability poller
    (`availability.py`'s `poll_file_availability`, checkpoint-based on
    Sonarr's own `/history` log) can never retroactively discover an
    import that happened before the show was linked at all, so nothing
    ever self-healed it either.

    The fix needs no second API call: `client.episodes(...,
    include_episode_file=True)` (already built for B.3b's
    `auditLocalFiles`, `local_audit.py` — same `hasFile`/`episodeFile`
    derivation reused here, not reinvented) embeds Sonarr's own
    *current* file state directly on the exact same response this
    function already fetches to create the episode rows in the first
    place."""
    if ep.get("hasFile") and ep.get("episodeFile"):
        return "available", ep["episodeFile"]["path"]
    return "unavailable", None


def _read_sonarr(conn, show: dict):
    """Sonarr's series and episode list for a show, or None when there is nothing to read (no TVDB
    id, Sonarr not configured, not in Sonarr's library). Records Sonarr's health at the call."""
    tvdb_id_str = _external_id(conn, show["id"], "tvdb")
    if tvdb_id_str is None:
        return None  # §5.1 — Sonarr's link is optional; nothing to fetch without it
    cfg = get_current()
    if not cfg.sonarr_url or not cfg.sonarr_api_key:
        return None  # not configured — same as "not linked", not a failure to report

    # §6.7, B.6 — hooked at the actual outbound call, not _guarded (see
    # that function's own docstring): the two early returns above never
    # touch the network at all, so recording there would misreport them
    # as a successful Sonarr contact.
    try:
        with sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key) as client:
            series = client.series_by_tvdb_id(int(tvdb_id_str))
            if series is not None:
                episodes = client.episodes(series["id"], include_episode_file=True)
    except sonarr_client.SonarrError as e:
        service_health.record_failure(conn, "sonarr", str(e))
        conn.commit()
        raise
    service_health.record_success(conn, "sonarr")
    conn.commit()
    if series is None:
        return None  # not (yet) in Sonarr's own library — not an error, §5.1
    return series, episodes


def _sonarr_air_fields(
    series: dict, ep: dict, anime: bool = False
) -> tuple[str | None, str, str | None]:
    """(raw UTC, precision, local date) of one Sonarr episode's air date. Sonarr's time is real
    only when TVDB gives the *series* an air time; without one the date is a calendar day in the
    network's zone (R1.0e) — `airDate`, the local date Sonarr itself keeps. A TV series (not
    anime) whose air time is exactly 00:00 has none either: that is what a streaming release
    that drops all at once is filed as (Last Seen on Apple TV: its files land at about 01:20Z, not
    Sonarr's 04:00Z), while the weekly drops carry a real time (Reacher, Strange New Worlds: files
    land 0.2–0.5 h after Sonarr's 03:00 ET). Midnight is a real time for anime (a 24:00 JST
    slot)."""
    raw = ep.get("airDateUtc") or None
    local = ep.get("airDate") or (raw[:10] if raw else None)
    air = (series.get("airTime") or "").strip()
    has_time = bool(air) and (anime or air != "00:00")
    return raw, (air_time.TIME if has_time else air_time.DATE), local


def _refresh_sonarr_dates(conn, show: dict) -> None:
    """Only Sonarr's schedule for the episodes LCARS already holds (the daily refresh of a planned
    show, R1.0c): the raw date, its precision and local date are re-read — Sonarr's candidate
    is then current — and nothing else is touched."""
    read = _read_sonarr(conn, show)
    if read is None:
        return
    series, episodes = read
    finished = air_sources.finished_seasons(conn, show["id"])
    for ep in episodes:
        if ep.get("seasonNumber") is None or ep.get("episodeNumber") is None:
            continue
        existing = sonarr_match.find_episode(conn, [show["id"]], ep)
        if existing is None or existing["season"] in finished:
            continue
        raw, precision, local = _sonarr_air_fields(
            series, ep, show["tracking_space"] == "anime")
        conn.execute(
            "UPDATE episode SET air_date_raw_sonarr = ?, air_raw_sonarr_precision = ?,"
            " air_raw_sonarr_local_date = ? WHERE id = ?",
            (raw, precision if raw else None, local, existing["id"]),
        )


def _fetch_sonarr(conn, show: dict, derive: bool = True) -> None:
    read = _read_sonarr(conn, show)
    if read is None:
        return
    series, episodes = read
    tvdb_id_str = _external_id(conn, show["id"], "tvdb")

    # Save poster URL from Sonarr's own image list (same COALESCE pattern as
    # _fetch_radarr: keeps any URL already set by AniList; fills the gap for
    # TV shows that have no AniList link and would otherwise need a TMDB lookup
    # from the browser on every page load).  Sonarr returns remoteUrl pointing
    # at TVDB's image CDN which is publicly accessible with no auth — same as
    # the AniList CDN links anime shows already use.
    poster = next(
        (
            img.get("remoteUrl")
            for img in series.get("images") or []
            if img.get("coverType") == "poster"
        ),
        None,
    )
    if poster:
        conn.execute(
            "UPDATE show SET poster_url = COALESCE(?, poster_url), updated_at = ? WHERE id = ?",
            (poster, util.now_utc_iso(), show["id"]),
        )

    # RULEBOOK R1.14: one show per TVDB id. The old routing of one Sonarr
    # series into several LCARS shows (Bookworm, 2026-08-15) is gone with
    # phase 3.1; a TVDB id held by several shows is a rulecheck violation
    # to consolidate, and nothing is filed until then.
    sibling_ids = sonarr_match.sibling_show_ids_for_tvdb(conn, tvdb_id_str)
    if len(sibling_ids) > 1:
        log.warning(
            "tvdb %s is held by %d shows (R1.14) — Sonarr episodes not filed",
            tvdb_id_str, len(sibling_ids),
        )
        return

    # 2026-09-23 — identity by absolute order, not by season number.
    # Every Sonarr episode is first matched to its LCARS row through
    # `sonarr_match.find_episode` (captured raw coordinates, then
    # absoluteEpisodeNumber, then — only where absolute order can't
    # decide and nothing shows divergence — display numbering), which
    # also captures `sonarr_season`/`sonarr_episode` on the row. A new
    # episode is routed onto its LCARS season by absolute range
    # (`route_new_episode`). Before this, the fallback matched Sonarr's
    # raw season/episode against LCARS's display season/episode: once
    # LCARS subdivided a season (Slime, TVDB S2 -> LCARS S2+S3), every
    # later season was off by one, and a coincidental match would stamp
    # the wrong Sonarr identity on the row (the migration-36bbe45d39f3
    # boundary this comment used to warn about).
    #
    # A.20 (2026-08-09) — the season rows for every LCARS season seen here
    # are reconciled on demand (`_ensure_seasons`), now keyed on the
    # *routed* LCARS season number, with the real TVDB coordinates
    # passed along so season identity is derived from them, never from
    # the LCARS number itself.
    # TVDB takes over: a provisional episode (made from Syoboi's broadcast list while TVDB lagged)
    # whose number Sonarr now lists becomes that episode, a watched mark and all.
    from lcars import provisional_episodes

    provisional_episodes.adopt(conn, show["id"], episodes)
    routed = []
    for ep in episodes:
        if ep.get("seasonNumber") is None or ep.get("episodeNumber") is None:
            continue
        existing = sonarr_match.find_episode(conn, [show["id"]], ep)
        if existing is not None:
            routed.append((ep, existing, existing["season"], existing["episode"]))
        else:
            lcars_season, lcars_episode = sonarr_match.route_new_episode(conn, show["id"], ep)
            routed.append((ep, None, lcars_season, lcars_episode))
    tvdb_coords_by_season: dict[int, set] = {}
    for ep, _existing, lcars_season, _lcars_episode in routed:
        tvdb_coords_by_season.setdefault(lcars_season, set()).add(
            (ep["seasonNumber"], ep["episodeNumber"])
        )
    season_ids_by_number = _ensure_seasons(
        conn, show["id"], set(tvdb_coords_by_season), tvdb_coords_by_season
    )

    now = util.now_utc_iso()
    finished_seasons = air_sources.finished_seasons(conn, show["id"])
    for ep, existing, season_number, episode_number in routed:
        season_id = season_ids_by_number.get(season_number)
        if existing is not None:
            # A.20 — backfill season_id on a pre-existing row that predates
            # this fix (or was inserted before its season was reconciled).
            # A.25 — same for absolute_number, which no code ever wrote
            # before. Both are pure source-fact capture on a column that is
            # still empty; neither touches any state a human may have set,
            # so "never overwrite an already-tracked episode" still holds.
            conn.execute(
                "UPDATE episode SET season_id = ? WHERE id = ? AND season_id IS NULL",
                (season_id, existing["id"]),
            )
            # 2026-08-15 — same pure source-fact capture as season_id/
            # absolute_number above, gated the same way: only ever fills
            # a row that's never been checked at all (available_checked_at
            # IS NULL), never overwrites state the regular checkpoint-
            # based poller (availability.py) or a real webhook (B.5.1)
            # has already established — those are more authoritative for
            # an episode already being tracked, this is strictly for the
            # gap where neither has ever run against this row yet.
            availability_status, availability_path = _availability_from_sonarr_episode(ep)
            conn.execute(
                "UPDATE episode SET available_via_sonarr = ?, file_path_sonarr = ?,"
                " available_checked_at = ? WHERE id = ? AND available_checked_at IS NULL",
                (availability_status, availability_path, now, existing["id"]),
            )
            # 2026-08-16 — same pure source-fact capture as availability above:
            # only ever fills a row whose title has never been captured at all.
            if ep.get("title") is not None:
                conn.execute(
                    "UPDATE episode SET title = ? WHERE id = ? AND title IS NULL",
                    (ep["title"], existing["id"]),
                )
            # Phase 3.1 (R1.2a): TVDB's absolute number, a mapping only —
            # Sonarr's current value, refreshed every read.
            conn.execute(
                "UPDATE episode SET tvdb_absolute = ? WHERE id = ?",
                (ep.get("absoluteEpisodeNumber"), existing["id"]),
            )
            # R1.0b (user 10-07): Sonarr's own schedule, re-read on every fetch — its candidate in
            # `episode_air_candidate` is current, and what the other sources are held against.
            # Only the raw capture: whether the stored date follows it is `air_sources`' rule.
            if existing["season"] not in finished_seasons:  # a season aired fully: history
                raw, precision, local = _sonarr_air_fields(
                    series, ep, show["tracking_space"] == "anime")
                conn.execute(
                    "UPDATE episode SET air_date_raw_sonarr = ?, air_raw_sonarr_precision = ?,"
                    " air_raw_sonarr_local_date = ? WHERE id = ?",
                    (raw, precision if raw else None, local, existing["id"]),
                )
            continue
        episode_id = ids.generate_id(conn, "e")
        availability_status, availability_path = _availability_from_sonarr_episode(ep)
        raw_air, air_precision, local_day = _sonarr_air_fields(
            series, ep, show["tracking_space"] == "anime")
        date_only = bool(raw_air) and air_precision == air_time.DATE and local_day is not None
        conn.execute(
            "INSERT INTO episode"
            " (id, show_id, season, season_id, episode, sonarr_season, sonarr_episode, kind,"
            "  absolute_number, tvdb_absolute, air_date_utc, air_date_source,"
            "  air_date_raw_sonarr, runtime_minutes, available_via_sonarr, file_path_sonarr,"
            "  available_checked_at, title, created_at, updated_at,"
            "  air_precision, air_local_date, air_aired_at,"
            "  air_raw_sonarr_precision, air_raw_sonarr_local_date)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sonarr', ?, ?, ?, ?, ?, ?, ?, ?,"
            "  ?, ?, ?, ?, ?)",
            (
                episode_id,
                show["id"],
                season_number,
                season_id,
                episode_number,
                # NEXT_UP.md, 2026-08-25 — the immutable raw-numbering
                # capture setEpisodeNumber's own resync-safety depends on.
                # Always Sonarr's own raw numbers; the display season/
                # episode above are the routed LCARS ones (identical for
                # an ordinary show, different once LCARS has subdivided).
                ep["seasonNumber"],
                ep["episodeNumber"],
                # A.25 — capture what the source actually says. §5.2's `kind`
                # records how the source files an episode; season 0 is
                # Sonarr/TVDB's specials bucket. Deliberately NOT a behavior
                # input: nothing reads `kind` to decide anything, and
                # `nextUp` orders by air date precisely so an external
                # platform's filing convention can't drive watch order.
                "special" if season_number == 0 else "regular",
                None,  # absolute_number: Memory Alpha sets it below (R1.2c)
                ep.get("absoluteEpisodeNumber"),  # tvdb_absolute (phase 3.1)
                air_time.date_instant(local_day) if date_only else raw_air,
                raw_air,
                ep.get("runtime"),
                availability_status,
                availability_path,
                # 2026-08-15 — real bug: an episode row created here with
                # no availability check recorded at all left
                # available_checked_at NULL forever unless some other
                # poll happened to reach it, which is exactly the gap
                # this whole fix closes. Stamped now precisely because a
                # real check (this one) just happened, same as every
                # other poll in this codebase already stamps it.
                now,
                ep.get("title"),  # 2026-08-16 — Data thin-client swap's own last gap
                now,
                now,
                air_time.DATE if date_only else None,
                local_day if date_only else None,
                (air_time.aired_at(local_day, show["tracking_space"] == "anime")
                 if date_only else None),
                air_precision if raw_air else None,
                local_day,
            ),
        )

    # A.22 — episode-numbering-scheme automatic derivation. Deferred at
    # A.4 for lack of real data to derive from; A.8's own Sonarr fetch
    # (this function) is exactly that data, so it's the natural place to
    # attempt it, the same "on-demand, immediately" pattern as everything
    # else here — not a separate background pass.
    _derive_episode_numbering(conn, show["id"], series, episodes)
    # Phase 3.2 (R1.2c): Memory Alpha numbers the show and sets its seasons'
    # spans — never Sonarr's absolute number (a mapping, `tvdb_absolute`).
    numbering.renumber_show(conn, show["id"])
    # R2.15a: Sonarr's series status (continuing / ended) is one of the ways an episode
    # count is confirmed; a series that has ended can complete levels already fully watched.
    conn.execute("UPDATE show SET series_status = ? WHERE id = ?",
                 ((series.get("status") or "").lower() or None, show["id"]))
    # R2.17 (phase 4): a new season found here moves the show's derived
    # status (e.g. completed → planned). Local only: nothing is pushed. `derive` off (the
    # rebuild's read stage): the levels' statuses are derived later, in their own stage.
    if derive:
        status_rules.after_episodes_changed(conn, show["id"], status_rules.AUTO)
    else:
        status_rules.recompute_show(conn, show["id"], status_rules.AUTO)


def _ensure_seasons(
    conn, show_id: str, season_numbers: set, tvdb_coords_by_season: dict | None = None
) -> dict:
    """Reconciles a `season` row (§5.5) for every distinct season number
    just seen in a Sonarr fetch, creating one via `season_mapping.
    reconcile_season()` (A.4/A.20) for any number with no existing row
    yet. Returns {season_number: season_id}, including already-existing
    seasons untouched by this call, for the caller to attach to episode
    rows. Each reconciliation attempt is individually guarded (unlike
    the rest of this module's branch-level `_guarded`) — a Fribb dataset
    hiccup (§5.5, `fribb.load_dataset` can raise with no cache and no
    network) must not abort the Sonarr episode import itself, which is
    this function's actual point; on that failure the season row still
    gets created, just left unmatched, with its own pending_review entry
    for the failure specifically (distinct from a genuine "no candidate
    found" review — same field name, different source, so both remain
    individually traceable)."""
    result = {}
    # Season 0 is Sonarr/TVDB's specials bucket (§5.2), not a season with
    # a cross-service identity — AniList has no "season 0" entry to map
    # to, so Fribb can never match one. A.20 originally reconciled it
    # like any other number, which created one permanently unresolvable
    # pending_review per show with specials (found in the 2026-08-09
    # audit): pure noise in the queue this project routes all human
    # attention through. Skipped entirely now — `episode.season_id` stays
    # NULL for specials, which is the honest answer and exactly what that
    # nullable column is for.
    for season_number in sorted(n for n in season_numbers if n is not None and n > 0):
        row = conn.execute(
            "SELECT id FROM season WHERE show_id = ? AND season_number = ?"
            " AND kind = 'tvdb_season'",
            (show_id, season_number),
        ).fetchone()
        if row is not None:
            result[season_number] = row["id"]
            continue
        try:
            season = season_mapping.reconcile_season(
                conn,
                show_id,
                season_number,
                tvdb_coords=(tvdb_coords_by_season or {}).get(season_number),
            )
            result[season_number] = season["id"]
        except Exception as e:
            season_id = ids.generate_id(conn, "z")
            now = util.now_utc_iso()
            status, list_sync = season_ranges.auto_season_fields(conn, show_id, season_number)
            conn.execute(
                "INSERT INTO season"
                " (id, show_id, season_number, status, source, matched, manual_override,"
                "  created_at, updated_at, list_sync)"
                " VALUES (?, ?, ?, ?, 'unmatched', 0, 0, ?, ?, ?)",
                (season_id, show_id, season_number, status, now, now, list_sync),
            )
            pending_review.open_or_extend(
                conn, "season", season_id, "anilist_id", "fribb", None, str(e)
            )
            conn.commit()
            result[season_number] = season_id
    return result


def _derive_episode_numbering(conn, show_id: str, series: dict, episodes: list[dict]) -> None:
    """Automatic numbering-scheme derivation (§5.5), deferred at A.4 for
    lack of data, built here at A.22 once A.8's own Sonarr fetch supplies
    it. Heuristic, deliberately simple (personal-tracker scale, same
    reasoning §6.5's plain-LIKE search already leans on): Sonarr's own
    `seriesType = 'anime'` flag, or any episode actually carrying a
    populated `absoluteEpisodeNumber`, is a direct, reliable signal this
    show uses absolute numbering in Sonarr's own data (the "Sonarr
    absolute-order info" §5.5 names) — anything else defaults to
    ordinary season+episode numbering, Sonarr's own standard convention.
    AniList episode counts (§5.5's other named signal) aren't used here:
    AniList has no numbering-scheme concept of its own to cross-check
    against (each AniList entry is already one season, §5.5) — its
    episode *count* only matters for validating a scheme already derived
    from Sonarr, not for deriving one from nothing, so a not-linked/
    not-configured Sonarr leaves this table unmatched rather than
    guessing off AniList alone, same "no real data, stays honestly
    unmapped" treatment as `season`. Never touches a `manual_override`
    row (§3 principle 6) — same protection `setEpisodeNumberingScheme`
    already gives it.
    """
    existing = conn.execute(
        "SELECT * FROM episode_numbering_mapping WHERE show_id = ?", (show_id,)
    ).fetchone()
    if existing is not None and existing["manual_override"]:
        return

    is_absolute = series.get("seriesType") == "anime" or any(
        ep.get("absoluteEpisodeNumber") is not None for ep in episodes
    )
    scheme = "absolute" if is_absolute else "season_episode"
    now = util.now_utc_iso()

    if existing is not None:
        # (no review when the scheme changes: LCARS owns its numbering, R1.2a — Memory Alpha)
        conn.execute(
            "UPDATE episode_numbering_mapping"
            " SET scheme = ?, source = 'sonarr', matched = 1, updated_at = ?"
            " WHERE id = ?",
            (scheme, now, existing["id"]),
        )
    else:
        mapping_id = ids.generate_id(conn, "n")
        conn.execute(
            "INSERT INTO episode_numbering_mapping"
            " (id, show_id, scheme, source, matched, manual_override, created_at, updated_at)"
            " VALUES (?, ?, ?, 'sonarr', 1, 0, ?, ?)",
            (mapping_id, show_id, scheme, now, now),
        )
    conn.commit()


# --- Radarr (media_shape = movie) -------------------------------------------


def _fetch_radarr(conn, show: dict) -> None:
    tmdb_id_str = _external_id(conn, show["id"], "tmdb")
    if tmdb_id_str is None:
        return  # nothing to look up without a tmdb id
    cfg = get_current()
    if not cfg.radarr_url or not cfg.radarr_api_key:
        return  # not configured — same as "not linked", not a failure to report

    # §6.7, B.6 — hooked at the actual outbound call, same reasoning
    # _fetch_sonarr's own comment gives.
    try:
        with radarr_client.RadarrClient(cfg.radarr_url, cfg.radarr_api_key) as client:
            movie = client.movie_by_tmdb_id(int(tmdb_id_str))
    except radarr_client.RadarrError as e:
        service_health.record_failure(conn, "radarr", str(e))
        conn.commit()
        raise
    service_health.record_success(conn, "radarr")
    conn.commit()
    if movie is None:
        return  # not (yet) in Radarr's own library — not an error, §5.1

    now = util.now_utc_iso()
    poster = next(
        (
            img.get("remoteUrl")
            for img in movie.get("images") or []
            if img.get("coverType") == "poster"
        ),
        None,
    )
    genres = movie.get("genres")
    conn.execute(
        "UPDATE show SET"
        "  poster_url = COALESCE(?, poster_url),"
        "  synopsis = COALESCE(?, synopsis),"
        "  genres_raw = COALESCE(?, genres_raw),"
        "  updated_at = ?"
        " WHERE id = ?",
        (poster, movie.get("overview"), json.dumps(genres) if genres else None, now, show["id"]),
    )


# ---------------------------------------------------------------------------
# Art asset fetch — TVDB artwork
# ---------------------------------------------------------------------------

def update_art_negative_cache(conn, show_id: str) -> None:
    """Stamp/clear ``show.poster_art_not_found_at``/``banner_art_not_
    found_at`` based on whether a *selected show-level* (season_id IS
    NULL) asset of that kind currently exists — the same slot
    ``art.select_asset`` denormalises onto ``show.poster_url``/
    ``banner_url``, and the same one ``renderHero``/``renderBanner``
    (show.js) actually display. Self-healing: called after every art
    fetch (full or staged), so a later source fix, a manual add, or a
    fetch that finally succeeds clears the flag on its own — no separate
    "unmark" step. Migration 45c08e4d9cff, NEXT_UP.md "Art-fetch
    negative cache + throttle"."""
    now = util.now_utc_iso()
    # episode_kind='regular' explicitly (2026-09-22, added alongside the
    # column) — a selected special/OVA/bonus-movie cover must never
    # satisfy the *regular* poster/banner check, or a show missing its
    # real poster would wrongly look "found" here.
    has_poster = conn.execute(
        "SELECT 1 FROM art_asset WHERE show_id = ? AND season_id IS NULL"
        "  AND kind = 'poster' AND episode_kind = 'regular' AND selected = 1",
        (show_id,),
    ).fetchone() is not None
    has_banner = conn.execute(
        "SELECT 1 FROM art_asset WHERE show_id = ? AND season_id IS NULL"
        "  AND kind IN ('banner', 'background') AND episode_kind = 'regular'"
        "  AND selected = 1",
        (show_id,),
    ).fetchone() is not None
    conn.execute(
        "UPDATE show SET poster_art_not_found_at = ? WHERE id = ?",
        (None if has_poster else now, show_id),
    )
    conn.execute(
        "UPDATE show SET banner_art_not_found_at = ? WHERE id = ?",
        (None if has_banner else now, show_id),
    )


def fetch_show_art_for_seasons(
    conn, show_id: str, season_ids: list[str], *, banners_only: bool = False,
) -> int:
    """Per-season AniList art only, scoped to ``season_ids`` — the
    staged auto-fetch's stage 1 (current/highest season) and stage 3
    (other seasons still missing art), split out of the full cascade so
    a show with many AniList-linked seasons doesn't pay every season's
    2.1s-throttled call in one request (the confirmed production-freeze
    cause this whole feature exists to fix).

    Deliberately does not check ``anilist_client.manual_request_pending``
    itself — this same function is also how the manual/full
    ``fetch_show_art`` fetches every season, and that path *sets* the
    pending flag around its own call, so a self-check here would skip
    its own work. The staged auto-fetch's resolver (not this function)
    checks the flag before calling in for the background case; this
    stays a plain, always-does-the-work function either way."""
    if not season_ids:
        return 0
    count = 0
    placeholders = ",".join("?" for _ in season_ids)
    seasons = conn.execute(
        f"SELECT id, anilist_id FROM season"
        f" WHERE show_id = ? AND id IN ({placeholders})",
        (show_id, *season_ids),
    ).fetchall()
    for sn_row in seasons:
        al_id = sn_row["anilist_id"]
        if al_id is None:
            continue
        try:
            media = anilist_client.fetch_media(al_id)
        except Exception:
            continue
        if not media:
            continue
        cover = media.get("coverImage") or {}
        art.store_anilist_art(
            conn, show_id, sn_row["id"],
            cover.get("large"), cover.get("extraLarge"),
            media.get("bannerImage"),
        )
        count += 2  # approximate

    art.auto_select_best(conn, show_id, banners_only=banners_only)
    update_art_negative_cache(conn, show_id)
    conn.commit()
    return count


def fetch_show_art_show_level(conn, show_id: str, *, banners_only: bool = False) -> int:
    """The non-per-season half of the art cascade — show-level AniList
    fallback (only when no season carries an anilist_id at all), TVDB,
    TVmaze, TMDB, MAL. None of these are the throttled-per-season cost
    ``fetch_show_art_for_seasons`` exists to stage around: TVDB/TVmaze/
    TMDB/MAL are each a single call for the whole show regardless of
    season count, and the AniList fallback branch is at most one call.
    Staged auto-fetch's stage 2 ("main show-level art, after a beat")."""
    from lcars import tvdb_client as tvdb_mod
    from lcars import tvmaze

    cfg = get_current()
    show = dict(conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone())
    count = 0

    seasons = conn.execute(
        "SELECT id, season_number, anilist_id FROM season WHERE show_id = ?",
        (show_id,),
    ).fetchall()
    any_season_anilist = any(sn["anilist_id"] is not None for sn in seasons)

    # -- Show-level AniList art fallback -----------------------------------------
    # No season carries an anilist_id (untracked stub, or a show added without
    # season-level mapping) but the show itself may still have a show-level
    # AniList link — same season_id=None pattern the MAL block below already
    # uses for show-level art. Same "no self-check" reasoning as
    # fetch_show_art_for_seasons's own docstring — the manual-priority gate
    # lives in the staged resolver, not in this always-does-the-work function.
    if not any_season_anilist:
        show_al_id = _external_id(conn, show_id, "anilist")
        if show_al_id:
            try:
                media = anilist_client.fetch_media(int(show_al_id))
            except Exception:
                media = None
            if media:
                cover = media.get("coverImage") or {}
                art.store_anilist_art(
                    conn, show_id, None,
                    cover.get("large"), cover.get("extraLarge"),
                    media.get("bannerImage"),
                )
                count += 2  # approximate

    # -- TVDB art ---------------------------------------------------------------
    if cfg.tvdb_api_key:
        tvdb_id_row = conn.execute(
            "SELECT external_id FROM show_external_id"
            " WHERE show_id = ? AND service = 'tvdb'",
            (show_id,),
        ).fetchone()
        if tvdb_id_row:
            try:
                tvdb_id = int(tvdb_id_row["external_id"])
            except (TypeError, ValueError):
                tvdb_id = None
            if tvdb_id is not None:
                client = tvdb_mod.TvdbClient(cfg.tvdb_api_key)
                try:
                    if show["media_shape"] == "movie":
                        artworks = client.movie_artworks(tvdb_id)
                    else:
                        artworks = client.series_artworks(tvdb_id)
                except Exception:
                    artworks = []
                finally:
                    client.close()

                season_map = {}
                for sn_row in seasons:
                    season_map[sn_row["season_number"]] = sn_row["id"]

                count += art.store_tvdb_art(conn, show_id, artworks, season_map)

    # -- TVmaze art (poster + banner + background) ------------------------------
    tvmaze_id_row = conn.execute(
        "SELECT external_id FROM show_external_id"
        " WHERE show_id = ? AND service = 'tvmaze'",
        (show_id,),
    ).fetchone()
    if tvmaze_id_row:
        try:
            tvmaze_id = int(tvmaze_id_row["external_id"])
        except (TypeError, ValueError):
            tvmaze_id = None
        if tvmaze_id is not None:
            try:
                images = tvmaze.fetch_show_images(tvmaze_id)
            except Exception:
                images = None
            if images:
                count += art.store_tvmaze_images(conn, show_id, images)

    # -- TMDB art (poster + backdrop) -------------------------------------------
    if cfg.tmdb_api_key:
        tmdb_id_str = _external_id(conn, show_id, "tmdb")
        if tmdb_id_str:
            try:
                tmdb_id = int(tmdb_id_str)
            except (TypeError, ValueError):
                tmdb_id = None
            if tmdb_id is not None:
                with tmdb_client.TmdbClient(cfg.tmdb_api_key) as client:
                    try:
                        if show["media_shape"] == "movie":
                            images_data = client.movie_images(tmdb_id)
                        else:
                            images_data = client.tv_images(tmdb_id)
                    except Exception:
                        images_data = {"posters": [], "backdrops": []}
                count += art.store_tmdb_art(conn, show_id, images_data)

    # -- MAL art (poster only) ----------------------------------------------------
    if cfg.mal_client_id:
        mal_id_str = _external_id(conn, show_id, "mal")
        if mal_id_str:
            try:
                mal_data = mal_client.fetch_anime_details(
                    int(mal_id_str), cfg.mal_client_id,
                )
            except Exception:
                mal_data = None
            if mal_data:
                art.store_mal_art(conn, show_id, None, mal_data)
                count += 1

    # -- fanart.tv (banner + background, show and season) ------------------------
    if cfg.fanart_api_key:
        movie = show["media_shape"] == "movie"
        if movie:
            fanart_id = _external_id(conn, show_id, "tmdb") or _external_id(conn, show_id, "imdb")
        else:
            fanart_id = _external_id(conn, show_id, "tvdb")
        if fanart_id and fanart_id != "-1":
            try:
                found = fanart_client.fetch(cfg.fanart_api_key, fanart_id, movie=movie)
            except fanart_client.FanartError as e:
                log.warning("fanart.tv for %s: %s", show_id, e)
                found = []
            count += art.store_fanart_art(conn, show_id, found)

    # Auto-select best candidates for slots that don't have one yet
    art.auto_select_best(conn, show_id, banners_only=banners_only)
    update_art_negative_cache(conn, show_id)
    conn.commit()
    return count


def fetch_show_art(conn, show_id: str) -> int:
    """Fetch artwork from *all* available sources for a show in one go
    — per-season AniList, then the show-level cascade (see
    ``fetch_show_art_for_seasons``/``fetch_show_art_show_level``, which
    this just calls in sequence). Unstaged and unaffected by the
    negative cache: this is the manual, user-waited "Fetch Art from
    Sources" path (`resolve_fetch_show_art`, wrapped in
    ``anilist_client.manual_priority()``) and the batch
    ``backfill_show_posters`` below — a deliberate action should always
    run the full cascade regardless of any prior "not found" stamp; the
    negative cache only ever suppresses the *automatic* per-page-load
    trigger (show.js), never a caller that reached this function
    directly. Returns total assets stored (approximate)."""
    seasons = conn.execute(
        "SELECT id FROM season WHERE show_id = ?", (show_id,),
    ).fetchall()
    count = fetch_show_art_for_seasons(conn, show_id, [sn["id"] for sn in seasons])
    count += fetch_show_art_show_level(conn, show_id)
    return count


# An open show's art is looked at again this often (new seasons get art as they near).
ART_REFRESH_DAYS = 3


def _art_show_is_open(conn, show) -> bool:
    """Can this show still gain art: airing or planned seasons, a source that says it runs,
    an announced season with no episodes yet, or a film not yet watched."""
    if show["status"] in ("dropped", "skipped"):
        return False
    if show["media_shape"] == "movie":
        return show["status"] in ("watching", "planned")
    if (show["series_status"] or "").lower() in ("continuing", "upcoming"):
        return True
    if air_sources.has_airing_season(conn, show["id"]):
        return True
    return conn.execute(
        "SELECT 1 FROM season s WHERE s.show_id = ? AND s.status IN ('watching', 'planned')"
        " AND NOT EXISTS (SELECT 1 FROM episode e WHERE e.season_id = s.id) LIMIT 1",
        (show["id"],),
    ).fetchone() is not None


def due_for_art_refresh(conn, limit: int) -> list[dict]:
    """The shows the art refresh owes a visit: open shows not looked at for
    ``ART_REFRESH_DAYS`` (first, so a coming season is not queued behind the backfill), then
    every show with no banner that was never visited (the backfill, whatever its status)."""
    if freeze.frozen():
        return []
    cutoff = util.utc_iso_offset(-ART_REFRESH_DAYS)
    open_due, backfill = [], []
    for row in conn.execute(
        "SELECT * FROM show WHERE tracked = 1 AND status != 'skipped'"
        " AND (art_checked_at IS NULL OR art_checked_at < ?)"
        " ORDER BY art_checked_at IS NOT NULL, art_checked_at, created_at DESC",
        (cutoff,),
    ).fetchall():
        if _art_show_is_open(conn, row):
            open_due.append(dict(row))
        elif row["art_checked_at"] is None and not row["banner_url"]:
            backfill.append(dict(row))
    return (open_due + backfill)[:limit]


def refresh_show_art(conn, show_id: str) -> int:
    """One show's scheduled art fetch. A closed show (the backfill) only gets a banner
    selected; an open one also gets art selected for seasons that have none."""
    if freeze.frozen():
        return 0
    show = conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone()
    is_open = _art_show_is_open(conn, show)
    seasons = [r["id"] for r in conn.execute(
        "SELECT id FROM season s WHERE show_id = ? AND anilist_id IS NOT NULL"
        " AND (status IN ('watching', 'planned') OR NOT EXISTS"
        "  (SELECT 1 FROM art_asset a WHERE a.season_id = s.id AND a.source = 'anilist'))",
        (show_id,))] if is_open else []
    count = 0
    try:
        count += fetch_show_art_for_seasons(conn, show_id, seasons)
        count += fetch_show_art_show_level(conn, show_id, banners_only=not is_open)
    finally:
        # stamped whatever happened: a show that always fails must not block the queue
        conn.execute("UPDATE show SET art_checked_at = ? WHERE id = ?",
                     (util.now_utc_iso(), show_id))
        conn.commit()
    return count


# Pacing between shows in backfill_show_posters below — each show already
# makes up to 4 sequential external calls (TVDB/TVmaze/TMDB/MAL) inside
# fetch_show_art itself; this is just a light extra margin against
# hammering those services back-to-back over what could be a few hundred
# shows in one run, same "be considerate of external rate limits" concern
# `ops backfill-shows` already established for AniList.
BACKFILL_POSTER_PACE_SECONDS = 0.3


def backfill_show_posters(conn) -> dict:
    """One-time (or safely re-runnable) catch-up pass — NEXT_UP.md
    "faster list-page cover art", 2026-09-19. The eager TMDB fallback
    added to `_fetch_tmdb_duration` only runs at add-time going
    forward; this is the counterpart for shows already in the library
    before that existed. Manual trigger only (`ops backfill-posters`),
    same reasoning `audit_local_files`/`reconcile_arr_state` already
    established for "makes real outbound calls per show, too much cost
    to run on Ops's own automatic loop over a large library."

    Scoped to `tracked = 1 AND poster_url IS NULL` — safe to re-run: a
    show `fetch_show_art` couldn't find a poster for stays NULL and is
    picked up again next run (no network call at all for a show that
    already has one). Per-show failure never aborts the batch —
    `fetch_show_art`'s own per-source try/excepts already make it safe
    to call directly; this only guards against something unexpected (a
    show deleted mid-run, a DB-level error), same shape as this
    session's other "one bad entry doesn't abort the batch" work
    (e.g. local_audit.py's `_create_from_untracked_entry`)."""
    show_ids = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM show WHERE tracked = 1 AND poster_url IS NULL"
        ).fetchall()
    ]
    checked = 0
    filled = 0
    failed = 0
    for i, show_id in enumerate(show_ids):
        checked += 1
        try:
            fetch_show_art(conn, show_id)
        except Exception:
            log.exception("backfill_show_posters: fetch_show_art failed for %s", show_id)
            failed += 1
            continue
        row = conn.execute("SELECT poster_url FROM show WHERE id = ?", (show_id,)).fetchone()
        if row and row["poster_url"]:
            filled += 1
        if i < len(show_ids) - 1:
            time.sleep(BACKFILL_POSTER_PACE_SECONDS)
    return {"shows_checked": checked, "posters_filled": filled, "failed": failed}


# --- Episode synopses (lazy-fetch) -------------------------------------------


def fetch_episode_synopses(conn, show_id: str) -> int:
    """Lazy-fetch episode synopses (and show synopsis if missing) from
    external sources.  Tries TVDB first, falls back to TMDB.  Only
    fetches for episodes that don't already have a synopsis.  Returns
    the number of episodes updated.

    Also fills the show-level synopsis from TVDB/TMDB if it's NULL
    (anime shows already get theirs from AniList via _fetch_anilist).
    """
    from lcars import tvdb_client as tvdb_mod

    cfg = get_current()
    show = dict(conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone())
    now = util.now_utc_iso()

    # Gather episodes missing synopses: {(season, episode): row_id}
    missing = {}
    for row in conn.execute(
        "SELECT id, season, episode FROM episode"
        " WHERE show_id = ? AND synopsis IS NULL",
        (show_id,),
    ).fetchall():
        missing[(row["season"], row["episode"])] = row["id"]

    need_show_synopsis = show["synopsis"] is None
    if not missing and not need_show_synopsis:
        return 0  # nothing to do

    # Collect synopses: {(season, episode): text}
    synopses: dict[tuple[int, int], str] = {}
    show_synopsis: str | None = None

    # --- Try TVDB first -------------------------------------------------------
    tvdb_id_str = _external_id(conn, show_id, "tvdb")
    if tvdb_id_str and cfg.tvdb_api_key:
        try:
            tvdb_id = int(tvdb_id_str)
            client = tvdb_mod.TvdbClient(cfg.tvdb_api_key)
            try:
                if missing:
                    for ep_data in client.series_episode_synopses(tvdb_id):
                        key = (ep_data["season"], ep_data["episode"])
                        if key in missing and key not in synopses:
                            synopses[key] = ep_data["overview"]
                if need_show_synopsis:
                    show_synopsis = client.series_synopsis(tvdb_id)
            finally:
                client.close()
        except Exception:
            pass  # fall through to TMDB

    # --- Fall back to TMDB for anything still missing -------------------------
    still_missing = {k for k in missing if k not in synopses}
    need_tmdb = bool(still_missing) or (need_show_synopsis and show_synopsis is None)

    if need_tmdb and cfg.tmdb_api_key:
        tmdb_id_str = _external_id(conn, show_id, "tmdb")
        try:
            with tmdb_client.TmdbClient(cfg.tmdb_api_key) as client:
                # Resolve TMDB id if needed
                if tmdb_id_str is None:
                    tmdb_id_str = _resolve_and_store_tmdb_id(conn, show, client)
                if tmdb_id_str is not None:
                    tmdb_id = int(tmdb_id_str)
                    if still_missing:
                        # Group by season to minimize API calls
                        seasons_needed = {s for s, _ in still_missing}
                        for sn in sorted(seasons_needed):
                            for ep_data in client.tv_season_synopses(tmdb_id, sn):
                                key = (ep_data["season"], ep_data["episode"])
                                if key in still_missing and key not in synopses:
                                    synopses[key] = ep_data["overview"]
                    if need_show_synopsis and show_synopsis is None:
                        show_synopsis = client.tv_synopsis(tmdb_id)
        except Exception:
            pass  # best-effort

    # --- Persist to DB --------------------------------------------------------
    updated = 0
    for key, text in synopses.items():
        ep_id = missing.get(key)
        if ep_id:
            conn.execute(
                "UPDATE episode SET synopsis = ?, updated_at = ? WHERE id = ?",
                (text, now, ep_id),
            )
            updated += 1

    if show_synopsis and need_show_synopsis:
        conn.execute(
            "UPDATE show SET synopsis = ?, updated_at = ? WHERE id = ?",
            (show_synopsis, now, show_id),
        )

    if updated or show_synopsis:
        conn.commit()
    return updated


# --- Synopsis candidates (read-only fetch for comparison) -------------------


def fetch_synopsis_candidates(
    conn, show_id: str, episode_id: str | None = None,
) -> list[dict]:
    """Fetch synopses from all configured external sources WITHOUT saving.

    Returns a list of {"source": str, "text": str|None} dicts for
    side-by-side comparison in the UI.

    When episode_id is None: fetches show-level synopsis from AniList
    (via show-level 'anilist' external ID), TVDB, and TMDB.

    When episode_id is given: fetches that episode's synopsis from TVDB
    and TMDB only (AniList has no per-episode descriptions).
    """
    from lcars import tvdb_client as tvdb_mod

    cfg = get_current()
    show = dict(conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone())
    candidates: list[dict] = []

    if episode_id is not None:
        # --- Episode-level candidates ---
        ep = conn.execute(
            "SELECT season, episode FROM episode WHERE id = ?",
            (episode_id,),
        ).fetchone()
        if ep is None:
            return candidates
        ep_season, ep_number = ep["season"], ep["episode"]

        # TVDB
        tvdb_id_str = _external_id(conn, show_id, "tvdb")
        if tvdb_id_str and cfg.tvdb_api_key:
            text = None
            try:
                client = tvdb_mod.TvdbClient(cfg.tvdb_api_key)
                try:
                    for ep_data in client.series_episode_synopses(int(tvdb_id_str)):
                        if ep_data["season"] == ep_season and ep_data["episode"] == ep_number:
                            text = ep_data["overview"]
                            break
                finally:
                    client.close()
            except Exception:
                pass
            candidates.append({"source": "tvdb", "text": text})

        # TMDB
        if cfg.tmdb_api_key:
            tmdb_id_str = _external_id(conn, show_id, "tmdb")
            text = None
            try:
                with tmdb_client.TmdbClient(cfg.tmdb_api_key) as client:
                    if tmdb_id_str is None:
                        tmdb_id_str = _resolve_and_store_tmdb_id(conn, show, client)
                    if tmdb_id_str is not None:
                        for ep_data in client.tv_season_synopses(int(tmdb_id_str), ep_season):
                            if ep_data["season"] == ep_season and ep_data["episode"] == ep_number:
                                text = ep_data["overview"]
                                break
            except Exception:
                pass
            candidates.append({"source": "tmdb", "text": text})

    else:
        # --- Show-level candidates ---
        # AniList (anime shows have an anilist external ID)
        al_id_str = _external_id(conn, show_id, "anilist")
        if al_id_str:
            text = None
            try:
                media = anilist_client.fetch_media(int(al_id_str))
                if media:
                    text = media.get("description")
            except Exception:
                pass
            candidates.append({"source": "anilist", "text": text})

        # TVDB
        tvdb_id_str = _external_id(conn, show_id, "tvdb")
        if tvdb_id_str and cfg.tvdb_api_key:
            text = None
            try:
                client = tvdb_mod.TvdbClient(cfg.tvdb_api_key)
                try:
                    text = client.series_synopsis(int(tvdb_id_str))
                finally:
                    client.close()
            except Exception:
                pass
            candidates.append({"source": "tvdb", "text": text})

        # TMDB
        if cfg.tmdb_api_key:
            tmdb_id_str = _external_id(conn, show_id, "tmdb")
            text = None
            try:
                with tmdb_client.TmdbClient(cfg.tmdb_api_key) as client:
                    if tmdb_id_str is None:
                        tmdb_id_str = _resolve_and_store_tmdb_id(conn, show, client)
                    if tmdb_id_str is not None:
                        text = client.tv_synopsis(int(tmdb_id_str))
            except Exception:
                pass
            candidates.append({"source": "tmdb", "text": text})

    return candidates
