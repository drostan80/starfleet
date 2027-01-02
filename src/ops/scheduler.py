"""The polling loops themselves — B.1 (daily metadata refresh), B.2
(Fribb reconciliation, two tiers: weekly + monthly), B.3 (file
availability, one adaptive-cadence loop), B.5 (animeschedule.net RSS
sweep, riding B.1's own hourly tick), B.7 (show_service_presence
refresh, split across two cadences — the `local` rollup rides the
hourly tick, Sonarr/Radarr catalog matching rides B.2's monthly one),
B.8b (episode_movie_link automatic tmdb_match derivation, also riding
the hourly tick — pure internal SQL, no external HTTP call at all),
B.10 (proactive MAL refresh-token renewal, self-gating on its own
7-day checkpoint so it too rides the hourly tick cheaply), B.11e
(ongoing untracked-show sweep, also riding the hourly tick — a handful
of global calls, not per-show), B.14 (cross-service show-duplicate
merge sweep, riding the monthly tier alongside B.7's own catalog
matching — same real N×M cost), B.5.3 (AniList activity-feed
poll, its own fourth loop at a much faster fixed interval — the
whole point is catching a watch-status change sooner than the
hourly tier would, wired 2026-08-15), the 2026-08-18 Fribb tvdb_id
backfill (reverse anilist->tvdb lookup against the same cached
dataset B.2 already uses — no live outbound call, rides the hourly
tick like B.7's local rollup and B.8b's reconciliation do).

Each `run_*_once()` is the real, testable unit — one full sweep,
exercised directly by a test with no infinite loop or real sleep
involved. `run_forever()` composes them into the actual long-running
process `ops run` (cli.py) awaits.
"""

import asyncio
import functools
import logging
import time

from ops.lcars_client import LcarsClient, LcarsError

logger = logging.getLogger("ops.scheduler")


async def run_once(client: LcarsClient) -> int:
    """§6.7/B.1 — one sweep: fetch every show the daily pass owes a
    refresh, refresh each. A single show's failure (network blip, a real
    LCARS-side error) is logged and skipped, never aborts the rest of
    the batch — the same best-effort, one-branch-failing-doesn't-block-
    the-others philosophy `metadata.fetch_and_populate()` (A.8) already
    applies show-internally, applied here one level up, across shows.
    Returns the count actually refreshed, for the caller to log."""
    shows = await client.due_for_metadata_refresh()
    refreshed = 0
    for show in shows:
        try:
            if show.get("status") == "PLANNED":
                # R1.0c: a planned show is owed its schedules, not the full pass
                await client.refresh_show_metadata(show["id"], schedules_only=True)
            else:
                await client.refresh_show_metadata(show["id"])
            refreshed += 1
        except LcarsError:
            logger.exception(
                "refreshShowMetadata failed for %s (%s)", show["id"], show.get("displayTitle")
            )
    return refreshed


async def run_weekly_once(client: LcarsClient) -> int:
    """§5.5/B.2 — the weekly tier: every season of a watching+actively-
    airing show not Fribb-reconciled in the last 7 days
    (dueForSeasonReconciliation, already filtered server-side). Same
    per-item error isolation as run_once() above."""
    seasons = await client.due_for_season_reconciliation()
    reconciled = 0
    for season in seasons:
        try:
            await client.reconcile_season_mapping(season["show"]["id"], season["seasonNumber"])
            reconciled += 1
        except LcarsError:
            logger.exception(
                "reconcileSeasonMapping failed for season %s (show %s, season %s)",
                season["id"],
                season["show"]["id"],
                season["seasonNumber"],
            )
    return reconciled


async def run_season_reconciliation_once(client: LcarsClient) -> int:
    """§5.5/B.2 — the monthly tier's own season-reconciliation half:
    every season of every show, unconditional — no due-query for this
    tier, Ops's own monthly timer is the correctness boundary
    (SCOPE.md §5.5's B.2 note). Same per-item error isolation as the
    other tiers. Renamed from run_monthly_once (B.7) now that a second,
    unrelated sweep (catalog service-presence) shares this same
    cadence — see run_monthly_once below, the actual unit the loop
    calls each tick."""
    seasons = await client.all_seasons()
    reconciled = 0
    for season in seasons:
        try:
            await client.reconcile_season_mapping(season["show"]["id"], season["seasonNumber"])
            reconciled += 1
        except LcarsError:
            logger.exception(
                "reconcileSeasonMapping failed for season %s (show %s, season %s)",
                season["id"],
                season["show"]["id"],
                season["seasonNumber"],
            )
    return reconciled


async def run_catalog_presence_once(client: LcarsClient) -> int:
    """§5.4/§6.7, B.7 — the Sonarr/Radarr catalog-matching sweep
    (pollCatalogServicePresence): no per-item loop, the mutation itself
    covers every tracked show of the matching mediaShape in one call —
    same shape run_availability_once/run_animeschedule_once already
    use. Rides B.2's own monthly cadence (run_monthly_once below), not
    the hourly tick — real N×M cost, confirmed with the user
    (service_presence.py's own module docstring has the full
    reasoning)."""
    result = await client.poll_catalog_service_presence()
    return result["showsUpdated"]


async def run_show_merge_once(client: LcarsClient) -> int:
    """§5.0, B.14 — the cross-service show-duplicate *discovery* sweep
    (pollShowMerges): no per-item loop, the mutation itself covers the
    whole candidate pool in one call, same shape run_catalog_presence_
    once above already uses. Real N×M cost (fuzzy title match every
    tvdb-only show against every anilist-only anime show), confirmed
    with the user — rides this same monthly tier rather than the hourly
    one, not a fourth interval.

    2026-08-12: no longer merges anything itself (real false positives
    found live before this ever ran against production — show_merge.py's
    own module docstring has the full story) — returns reviewsOpened
    now, real pending_review entries opened this pass, not a merge
    count. A human applies a specific reviewed pair separately via
    applyShowMerge; this tier's own job is just keeping the review
    queue current."""
    result = await client.poll_show_merges()
    return result["reviewsOpened"]


async def run_monthly_if_due(client: LcarsClient, monthly_interval_seconds: int) -> int:
    """2026-09-23 — the monthly tier, gated on LCARS's persisted checkpoint
    (`opsTierDue("monthly")`) instead of an in-process 30-day sleep. Ops is
    stateless: the sleep restarted with every container, so the pass either
    never ran (first tick lost to the startup race, then a month's sleep)
    or — once Ops waited for LCARS — ran on every deploy. Checked on the
    hourly cadence; runs `run_monthly_once` only when a month has really
    passed since the last completed run, then records completion. A
    failed pass isn't recorded, so the next hourly check retries it."""
    if not await client.ops_tier_due("monthly", monthly_interval_seconds):
        return 0
    count = await run_monthly_once(client)
    await client.mark_ops_tier_completed("monthly")
    return count


async def run_monthly_once(client: LcarsClient) -> int:
    """B.2's season-reconciliation tier, B.7's catalog
    service-presence sweep, and B.14's cross-service show-merge
    *discovery* sweep share one loop/interval — same "no new interval
    unless a real technical constraint forces one" precedent
    B.1/B.4/B.5's own cadence decisions already established, applied
    here to the monthly tier instead of the hourly one. Returns the
    combined count, for the caller to log — the show-merge component
    is reviews opened (2026-08-12), not merges performed, since this
    sweep no longer merges anything itself."""
    reconciled = await run_season_reconciliation_once(client)
    presence = await run_catalog_presence_once(client)
    merge_reviews_opened = await run_show_merge_once(client)
    return reconciled + presence + merge_reviews_opened


async def run_availability_once(client: LcarsClient) -> int:
    """§5.2/§6.7, B.3 — one global availability sweep
    (pollFileAvailability): no per-item loop here at all, unlike the
    other tiers — the mutation itself covers every tracked show in one
    call (LCARS's own checkpoint state, not Ops, is what keeps repeat
    calls cheap). Returns the combined episodes+shows-updated count.

    Also runs reconcileArrState (NEXT_UP.md follow-up, 2026-09-19) on
    the same tick — untracked-show auto-create, availability
    correction, and monitored<->status reconcile, all lighter-weight
    than auditLocalFiles (no filesystem walk) so unlike that one, this
    rides the automatic loop rather than needing a manual `ops`
    invocation. A reconcile failure is logged and skipped, never lets
    the poll's own already-succeeded count go unreported — same
    "one branch failing doesn't block the rest" shape this whole
    module already uses throughout."""
    result = await client.poll_file_availability()
    count = result["episodesUpdated"] + result["showsUpdated"]
    try:
        reconcile = await client.reconcile_arr_state()
        logger.info(
            "reconcile: %d created, %d paused, %d resumed, %d episodes/%d shows corrected",
            reconcile["showsCreated"], len(reconcile["pausedShowIds"]),
            len(reconcile["resumedShowIds"]), reconcile["episodesCorrected"],
            reconcile["showsCorrected"],
        )
        count += (
            reconcile["showsCreated"]
            + len(reconcile["pausedShowIds"])
            + len(reconcile["resumedShowIds"])
        )
    except Exception:
        logger.exception("reconcile: sweep failed, will retry next availability tick")
    return count


async def run_animeschedule_once(client: LcarsClient) -> int:
    """§6.7, B.5 — one global animeschedule.net RSS sweep
    (pollAnimeSchedule): same "no per-item loop, the mutation itself
    covers everything" shape as run_availability_once above. Returns
    the combined episodes-updated+flagged count."""
    result = await client.poll_anime_schedule()
    return result["episodesUpdated"] + result["flagged"]


async def run_season_subdivision_once(client: LcarsClient) -> int:
    """S5 — one global AniList width sweep (pollSeasonSubdivision):
    same "no per-item loop, the mutation itself covers everything"
    shape as run_animeschedule_once above. Returns the combined
    checked+flagged count — checked is the more meaningful signal on a
    quiet tick (confirmed ranges, no mismatch), flagged is the alert
    signal when a pending_review was opened or extended."""
    result = await client.poll_season_subdivision()
    return result["checked"] + result["flagged"]


async def run_score_sync_once(client: LcarsClient) -> int:
    """2026-08-27 — one full AniList score drift sweep (pollScoreSync):
    same "one mutation covers everything" shape as run_season_
    subdivision_once above.  Returns the combined anilistChecked +
    anilistFlagged count — anilistChecked is the quiet-tick signal
    (compared and clean), anilistFlagged is the alert when a
    pending_review was opened or extended."""
    result = await client.poll_score_sync()
    return result["anilistChecked"] + result["anilistFlagged"]


async def run_identity_mismatch_once(client: LcarsClient) -> int:
    """2026-09-21 — one full identity-mismatch sweep (pollIdentityMismatch):
    same "one mutation covers everything" shape as run_score_sync_once
    above. Returns the combined checked + flagged count.

    **Re-enabled in run_daily_and_weekly_once, 2026-09-22.** Shipped,
    wired in, pulled the same night (2026-09-21) after a real run
    flagged 34 mismatches, the large majority false positives — root
    cause was LCARS's own sequential `season.season_number` not being
    the same numbering scheme as Fribb's raw `season.tvdb` tag once a
    franchise is split into cours/parts. Actually fixed since then, not
    patched around: `season_ranges.ensure_fribb_season_rows` (new,
    runs every `poll_memory_alpha` tick) proactively creates any season
    row a franchise gap would otherwise leave missing, and `fribb.
    enumerate_real_seasons` is now the one shared ordering both that
    function and this module's own `_resolve_by_position` use — no way
    left for the two to disagree. The real backlog this surfaced (31
    disagreements against live production data, re-checked after the
    fix) was manually reviewed against real AniList data and resolved
    2026-09-22 (see NEXT_UP.md for the full case-by-case record). From
    here this sweep only ever flags genuinely new disagreements."""
    result = await client.poll_identity_mismatch()
    return result["checked"] + result["flagged"]


async def run_local_presence_once(client: LcarsClient) -> int:
    """§5.4/§6.7, B.7 — the `local` pseudo-service rollup
    (pollLocalServicePresence): pure SQL aggregate, no external
    dependency, negligible cost — rides the hourly tick, unlike B.7's
    other half (run_catalog_presence_once, which rides the monthly one
    instead — service_presence.py's own module docstring has the cost
    reasoning)."""
    result = await client.poll_local_service_presence()
    return result["showsUpdated"]


async def run_episode_movie_link_reconciliation_once(client: LcarsClient) -> int:
    """§5.1/§6.7, B.8b — episode_movie_link's own automatic tmdb_match
    derivation (reconcileEpisodeMovieLinks): no per-item loop, the
    mutation itself covers every bonus_movie-kind episode in one call,
    same shape run_local_presence_once above already uses. No external
    HTTP call in the sweep at all, so it shares that same hourly tick
    rather than needing its own interval. Returns the combined
    matched+flagged+unmatched+availabilitySynced count."""
    result = await client.reconcile_episode_movie_links()
    return (
        result["matched"] + result["flagged"] + result["unmatched"] + result["availabilitySynced"]
    )


async def run_untracked_shows_once(client: LcarsClient) -> int:
    """§5.2, B.11e — the ongoing untracked-show sweep
    (pollUntrackedShows): no per-item loop, the mutation itself
    recomputes and reconciles the whole persisted list in one call, same
    shape run_animeschedule_once/run_local_presence_once above already
    use. Returns the combined new+resolved count — "found" (the total
    current list) isn't a *change*, so it's not part of this count,
    matching the "count real changes" convention every other tier
    already follows."""
    result = await client.poll_untracked_shows()
    return result["newFindings"] + result["resolvedFindings"]


async def run_mal_token_refresh_once(client: LcarsClient) -> int:
    """§6.9, B.10 — the proactive weekly-ish MAL refresh-token renewal
    (refreshMalTokenIfDue): self-gating on LCARS's own internal 7-day
    checkpoint, so an outbound HTTP call to MAL only actually happens
    on the rare tick it's due — same "cheap no-op almost every call"
    shape run_local_presence_once/run_episode_movie_link_reconciliation_
    once already ride the hourly tick with. Returns 1 if a refresh
    genuinely happened this call, else 0 — same "count real changes"
    convention as every other tier, just boolean-shaped here since
    there's only ever one credential to refresh, not a list."""
    result = await client.refresh_mal_token_if_due()
    return 1 if result["refreshed"] else 0


async def run_daily_and_weekly_once(client: LcarsClient) -> int:
    """B.1's daily tier, B.2's weekly tier, B.5's animeschedule sweep,
    B.7's local-presence rollup, B.8b's episode_movie_link
    reconciliation, B.10's MAL token refresh check, B.11e's
    untracked-show sweep, the 2026-08-18 Fribb tvdb_id backfill, S5's
    AniList width sweep, and the 2026-08-27 score drift sweep share one
    loop/interval (run_forever's own docstring explains why the weekly
    tier doesn't need its own timer; B.5's own module docstring explains
    why animeschedule can't wait for a daily one; B.7's local rollup and
    B.8b's reconciliation are both negligible-cost, no-external-HTTP SQL;
    B.10's refresh check self-gates on its own 7-day checkpoint, so an
    hourly tick just means "checked cheaply, acted rarely"; B.11e's sweep
    is a handful of global calls (Sonarr/Radarr catalog listings, one
    AniList list fetch), not per-show, cheap enough to share too; the
    tvdb backfill is the same shape again — one SQL query plus an
    already-cached dataset lookup, no live outbound call — no reason at
    all not to share this tick; S5's width check is a single batched
    AniList call over all ranged seasons; the score drift sweep is one
    full AniList list fetch — same negligible-relative-to-the-daily-tier
    cost; the 2026-09-21 identity-mismatch sweep was wired in here,
    pulled same-night over a false-positive flood, then re-enabled
    2026-09-22 once the actual root cause (season-row creation gaps,
    not the resolver) was fixed — see run_identity_mismatch_once's own
    docstring) — this is the single unit that loop actually
    calls each tick. Returns the combined count, for the caller to log."""
    daily = await run_once(client)
    weekly = await run_weekly_once(client)
    animeschedule = await run_animeschedule_once(client)
    local_presence = await run_local_presence_once(client)
    episode_movie_links = await run_episode_movie_link_reconciliation_once(client)
    mal_token_refresh = await run_mal_token_refresh_once(client)
    untracked_shows = await run_untracked_shows_once(client)
    tvdb_backfill = await run_tvdb_backfill_once(client)
    film_dates = await run_film_dates_once(client)
    show_facts = await run_show_facts_once(client)
    content_badges = await run_content_badges_once(client)
    places = await run_places_once(client)
    # pollSeasonSubdivision left this tick 2026-12-23: it asked AniList about every season (66 s,
    # the site frozen meanwhile) for a count nothing reads since 10-05 (`lcars rulecheck` R1.11w).
    # score_sync re-enabled 2026-09-20 — was paused 2026-09-12 over a false-
    # positive flood (~238 noise reviews) from comparing AniList/MAL's real
    # per-season score against LCARS's show-level fallback for seasons that
    # were never individually scored. score_sync.py now skips a season
    # entirely when it has no explicit score of its own — see its module
    # docstring / the two check_*_score_drift functions for detail.
    score_sync = await run_score_sync_once(client)
    # identity_mismatch RE-ENABLED 2026-09-22 — disabled same-night,
    # 2026-09-21, after a real run flagged 34 "mismatches" that were
    # almost all false positives: LCARS's own sequential season_number
    # didn't equal Fribb's raw season.tvdb tag once a franchise was
    # split into cours/parts. Root cause fixed properly since then, not
    # patched around: `fribb.enumerate_real_seasons` is now the single
    # shared ordering both `identity_mismatch._resolve_by_position` and
    # `season_ranges.ensure_fribb_season_rows` use, and the latter
    # proactively creates any season row that was silently missing
    # instead of leaving position-counting to misalign on a gap. The
    # full backlog this surfaced (31 real disagreements against current
    # production data) was manually reviewed against real AniList data
    # and resolved 2026-09-22 — see NEXT_UP.md. From here the sweep only
    # ever flags genuinely new disagreements going forward.
    identity_mismatch = await run_identity_mismatch_once(client)
    return (
        daily
        + weekly
        + animeschedule
        + local_presence
        + episode_movie_links
        + mal_token_refresh
        + untracked_shows
        + tvdb_backfill
        + film_dates
        + show_facts
        + content_badges
        + places
        + score_sync
        + identity_mismatch
    )


async def run_tvdb_backfill_once(client: LcarsClient) -> int:
    """2026-08-18 — the Fribb reverse-lookup tvdb_id backfill
    (backfillTvdbIds): no per-item loop, the mutation itself covers
    every candidate in one call, same shape run_local_presence_once/
    run_episode_movie_link_reconciliation_once above already use. No
    live outbound Sonarr/Radarr call and no real per-call network cost
    (fribb's own dataset is already downloaded/cached for the forward
    direction, A.4/B.2) — shares the hourly tick rather than B.7's own
    real-N×M-cost monthly one."""
    result = await client.backfill_tvdb_ids()
    return result["showsUpdated"]


async def run_film_dates_once(client: LcarsClient) -> int:
    """One batch of film release dates. Its own try: a new, optional fill must not stop the
    jobs after it in the hourly tick."""
    try:
        return (await client.fill_film_dates())["filled"]
    except Exception:
        logger.exception("film_dates: failed, will retry next tick")
        return 0


async def run_show_facts_once(client: LcarsClient) -> int:
    """One batch of lengths and genres, same as the film dates above."""
    try:
        return (await client.fill_show_facts())["filled"]
    except Exception:
        logger.exception("show_facts: failed, will retry next tick")
        return 0


async def run_content_badges_once(client: LcarsClient) -> int:
    """One batch of content badges, same as the film dates above."""
    try:
        return (await client.fill_content_badges())["filled"]
    except Exception:
        logger.exception("content_badges: failed, will retry next tick")
        return 0


async def run_places_once(client: LcarsClient) -> int:
    """One batch of real places, same as the content badges above."""
    try:
        return (await client.fill_places())["filled"]
    except Exception:
        logger.exception("places: failed, will retry next tick")
        return 0


async def run_anilist_activity_once(client: LcarsClient) -> int:
    """B.5.3 — one AniList activity-feed check (pollAnilistActivity): no
    per-item loop, the mutation itself covers the whole account in one
    call, same shape run_availability_once/run_animeschedule_once above
    already use. Its own loop/interval (run_forever below), not riding
    the hourly tick — the whole point is catching a watch-status change
    sooner than hourly, and a quiet poll is one cheap call (confirmed
    live 2026-08-15 by reading watch_reconcile.poll_anilist_activity
    and anilist_client.fetch_my_anime_list/fetch_activity_feed before
    picking this shape, not assumed). Returns activitiesSeen — 0 on
    every quiet tick, so the caller sees "checked, nothing new" in the
    same "count real changes" shape every other tier's log line uses,
    even though 0 here means "no-op" rather than "found nothing to
    fix". Logs the reconcile breakdown itself (not just this int) when
    one actually ran — B.5.4's own "prove B.5.1-B.5.3 stable" judgment
    needs to be able to tell an ordinary backfill apart from something
    that looks wrong from the log alone, without a manual DB check
    every time (real gap found live 2026-08-15, first genuine tick:
    _loop's own generic "processed %d item(s)" line alone couldn't
    distinguish a harmless 7-activity poll from one that started
    backfilling episodes incorrectly)."""
    result = await client.poll_anilist_activity()
    reconcile = result["reconcileResult"]
    if reconcile is not None:
        logger.info(
            "anilist_activity: reconcile ran — seasonsChecked=%d notMatchedOnAnilist=%d "
            "showsStatusUpdated=%d episodesBackfilled=%d ambiguousAnilistIdConflicts=%d",
            reconcile["seasonsChecked"],
            reconcile["notMatchedOnAnilist"],
            reconcile["showsStatusUpdated"],
            reconcile["episodesBackfilled"],
            reconcile["ambiguousAnilistIdConflicts"],
        )
    return result["activitiesSeen"]


async def run_mal_reconcile_once(client: LcarsClient) -> int:
    """MAL → LCARS reverse sync (2026-08-26, pollMalList): one call
    covers the whole account, same shape as run_anilist_activity_once
    above — but MAL has no activity feed, so every tick fetches and
    diffs the full list (LCARS side), which is why this rides its own
    slower loop rather than the fast AniList-activity one. Returns
    showsStatusUpdated + episodesBackfilled (real corrections actually
    applied) so a quiet tick logs 0 in the same "count real changes"
    shape every other tier uses; logs the full breakdown when anything
    changed."""
    result = await client.poll_mal_list()
    changed = result["showsStatusUpdated"] + result["episodesBackfilled"]
    if changed or result["ambiguousMalIdConflicts"]:
        logger.info(
            "mal_reconcile: seasonsChecked=%d notMatchedOnMal=%d showsStatusUpdated=%d "
            "episodesBackfilled=%d ambiguousMalIdConflicts=%d",
            result["seasonsChecked"],
            result["notMatchedOnMal"],
            result["showsStatusUpdated"],
            result["episodesBackfilled"],
            result["ambiguousMalIdConflicts"],
        )
    return changed


class ListHubState:
    """When MAL's check is next due (monotonic seconds); due at the first tick, as the separate MAL
    loop was."""

    def __init__(self, mal_interval_seconds: int, clock=time.monotonic):
        self.mal_interval_seconds = mal_interval_seconds
        self.clock = clock
        self.mal_due_at = 0.0


async def run_list_hub_once(client: LcarsClient, *, state: ListHubState) -> int:
    """RULEBOOK R4.9 / PLAN-CODE 7.5 — the AniList and MAL checks as ONE ordered task: the AniList
    check (with its propagation, inside `pollAnilistActivity`) first, then MAL's (inside
    `pollMalList`) when its own interval is due, never two polls at once (they used to be two
    loops that could overlap). A change found by one is propagated before the other is checked;
    a check that fails is logged and does not stop the other (R4.10: a blocked check never holds
    back the propagation of the next). The log lines keep their old names (`anilist_activity:`,
    `mal_reconcile:`). Returns the number of changes the two reported."""
    total = 0
    try:
        count = await run_anilist_activity_once(client)
        logger.info("anilist_activity: processed %d item(s)", count)
        total += count
    except Exception:
        logger.exception("anilist_activity: sweep failed, will retry next interval")
    if state.clock() >= state.mal_due_at:
        try:
            count = await run_mal_reconcile_once(client)
            logger.info("mal_reconcile: processed %d item(s)", count)
            total += count
        except Exception:
            logger.exception("mal_reconcile: sweep failed, will retry next interval")
        state.mal_due_at = state.clock() + state.mal_interval_seconds
    return total


async def run_memory_alpha_once(client: LcarsClient) -> int:
    """Memory Alpha cross-reference pipeline — drip-paced, self-gating.
    Runs the full 8-step pipeline (dataset refresh, ID propagation,
    AniDB/TVmaze/Syoboi drip-fetch, title/airdate gap fill) via one
    GraphQL mutation. Returns the sum of items processed."""
    result = await client.poll_memory_alpha()
    total = sum(
        result[k] if isinstance(result[k], int) else (1 if result[k] else 0)
        for k in result
    )
    # Log only when something actually happened
    interesting = {k: v for k, v in result.items()
                   if (isinstance(v, int) and v > 0) or (isinstance(v, bool) and v)}
    if interesting:
        logger.info("memory_alpha: %s", interesting)
    return total


_ART_BATCH = 100  # shows per run
_ART_PAUSE_SECONDS = 3  # between shows: each request holds LCARS up while it fetches
_ART_BACKLOG_PAUSE_SECONDS = 60  # between full runs (a backlog is being worked off)


async def run_art_refresh_once(client: LcarsClient) -> int:
    """One run of the art refresh: the banner backfill and the open shows' new art. One show per
    request. Returns how many shows were due (a full batch = more are waiting)."""
    due = await client.due_for_art_refresh(_ART_BATCH)
    for show_id in due:
        try:
            await client.refresh_show_art(show_id)
        except LcarsError:
            logger.exception("refreshShowArt failed for %s", show_id)
        await asyncio.sleep(_ART_PAUSE_SECONDS)
    return len(due)


async def _art_loop(client: LcarsClient, interval_seconds: int) -> None:
    while True:
        count = 0
        try:
            count = await run_art_refresh_once(client)
            logger.info("art_refresh: processed %d item(s)", count)
        except Exception:
            logger.exception("art_refresh: sweep failed, will retry next interval")
        await asyncio.sleep(
            _ART_BACKLOG_PAUSE_SECONDS if count >= _ART_BATCH else interval_seconds)


async def _loop(coro_fn, client: LcarsClient, interval_seconds: int, label: str) -> None:
    """Shared while-loop shape for both timers below — never returns
    under normal operation. Catches bare Exception, not just LcarsError
    — deliberately broad, same reasoning metadata._guarded (A.8) already
    uses for the identical "never let one bad response crash the
    long-running process" concern: LcarsClient._query already turns
    every failure mode it knows about into LcarsError, but Ops is an
    unattended daemon, not Data's TUI, so a genuinely unanticipated
    exception here should still be logged and retried next interval
    rather than kill the process."""
    while True:
        try:
            count = await coro_fn(client)
            logger.info("%s: processed %d item(s)", label, count)
        except Exception:
            logger.exception("%s: sweep failed, will retry next interval", label)
        await asyncio.sleep(interval_seconds)


_AVAILABILITY_RETRY_AFTER_FAILURE_SECONDS = 60


async def _availability_loop(client: LcarsClient) -> None:
    """§5.2/§6.7, B.3 — the one loop with a genuinely dynamic interval,
    unlike every other tier's flat one: after each sweep, asks LCARS for
    the next interval (300s/900s/900s baseline 3600s, computed
    server-side from watching shows' own episode air dates — see
    recommendedAvailabilityPollIntervalSeconds's own docstring) rather
    than sleeping a fixed amount. Same broad-except/log-and-continue
    shape as _loop() above, for the same reason."""
    while True:
        try:
            count = await run_availability_once(client)
            logger.info("availability: processed %d item(s)", count)
        except Exception:
            logger.exception("availability: sweep failed, will retry")
        try:
            interval = await client.recommended_availability_poll_interval_seconds()
        except Exception:
            # 2026-09-23 — was a 3600s fallback. On every deploy ops starts
            # before LCARS answers, this check fails, and the backup file-
            # availability poll then went blind for a full hour. A failed
            # check means "couldn't ask", not "nothing's airing": retry soon.
            logger.exception(
                "availability: interval check failed, retrying in %ds",
                _AVAILABILITY_RETRY_AFTER_FAILURE_SECONDS,
            )
            interval = _AVAILABILITY_RETRY_AFTER_FAILURE_SECONDS
        await asyncio.sleep(interval)


_LCARS_STARTUP_WAIT_SECONDS = 300
_LCARS_STARTUP_POLL_SECONDS = 2


async def _wait_for_lcars(client: LcarsClient) -> bool:
    """Block until LCARS answers a cheap query, up to
    `_LCARS_STARTUP_WAIT_SECONDS`, then start the loops either way.

    2026-09-23 — on every deploy ops and lcars start together, ops wins
    the race, and every loop's first tick failed with "Could not connect
    to LCARS" and then slept its *full* interval: the hourly tier, MAL
    reconcile and the availability poll each went an hour without
    running. Waiting a few seconds for LCARS here means the first tick
    of every loop actually runs. Never waits forever: a genuinely down
    LCARS still gets the loops' own log-and-retry behavior."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LCARS_STARTUP_WAIT_SECONDS
    warned = False
    while True:
        try:
            await client.recommended_availability_poll_interval_seconds()
            if warned:
                logger.info("startup: LCARS is answering, starting loops")
            return True
        except Exception:
            if loop.time() >= deadline:
                logger.warning(
                    "startup: LCARS still not answering after %ds, starting loops anyway",
                    _LCARS_STARTUP_WAIT_SECONDS,
                )
                return False
            if not warned:
                logger.info("startup: waiting for LCARS to answer before starting loops")
                warned = True
            await asyncio.sleep(_LCARS_STARTUP_POLL_SECONDS)


async def run_forever(
    client: LcarsClient,
    interval_seconds: int,
    monthly_interval_seconds: int,
    anilist_activity_interval_seconds: int = 240,
    mal_reconcile_interval_seconds: int = 3600,
    memory_alpha_interval_seconds: int = 1200,
) -> None:
    """(2026-10-06: the AniList and MAL polls below are now ONE ordered task, `run_list_hub_once`,
    on the AniList interval, MAL's check when its own interval is due; the paragraphs that follow
    describe them as the separate loops they were.)

    Four concurrent loops, not one shared cadence — B.2's own
    weekly tier is self-gating (dueForSeasonReconciliation only ever
    returns a season once it's genuinely 7+ days stale, regardless of
    how often it's checked), so it rides the same cadence as B.1's daily
    tier rather than needing its own interval. B.5's animeschedule sweep
    rides that identical tick too — no per-item due-gating to be
    self-limiting about, it just needs "more often than daily" (its own
    module docstring has the rolling-window reasoning), and hourly
    already satisfies that with no extra loop needed. B.7's `local`
    presence rollup rides it too — negligible SQL-only cost, no reason
    not to share. B.8b's episode_movie_link reconciliation shares it for
    the identical reason — no external HTTP call in that sweep either.
    B.10's MAL token refresh check shares it too — a real outbound call
    to MAL, but self-gated on its own 7-day checkpoint, so an hourly
    check is cheap even though the actual refresh itself is rare. B.11e's
    untracked-show sweep shares it too — a handful of global calls
    (Sonarr/Radarr catalog listings, one AniList list fetch), not
    per-show, cheap enough that "checked hourly" costs nothing extra
    even though a new untracked show showing up is a rare event.
    The monthly tier is unconditional/not self-limiting,
    so it gets its own, much-longer-period loop (SCOPE.md §5.5's B.2
    note, BUILD_PLAN.md's B.2 entry); B.7's own Sonarr/Radarr catalog
    matching shares *that* tier instead — real N×M cost, confirmed with
    the user, the same "unconditional sweep, the tier itself is the
    correctness boundary" shape B.2's own reconciliation already uses,
    reused rather than adding a new interval. B.14's cross-service
    show-merge sweep shares that same tier for the identical reason —
    also real N×M cost, confirmed with the user, no extra interval
    added for it either. B.3's availability loop is its own third,
    dynamic-interval loop — it can't share either of the other two:
    faster than the hourly one when urgent, but not on a fixed cadence
    at all. B.5.3's AniList activity poll is its own fourth loop, own
    fixed interval (default 240s/4min — ops/config.py's own
    anilist_activity_poll_interval_seconds docstring has the real-cost
    reasoning for why this can run far more often than the hourly
    tier): it can't ride the hourly one either, for the opposite reason
    B.3 can't — the whole point is catching a watch-status change
    sooner than hourly would, not less urgently. Wired 2026-08-15 —
    B.5.3 was code-complete and once-tested by hand since 2026-08-13
    but had never run on any automatic cadence until this loop.

    The MAL reverse sync (2026-08-26, pollMalList) is its own fifth loop
    — like B.5.3 it can't ride the hourly tier (the point is catching a
    MAL-side change and mirroring it onward to AniList reasonably
    promptly), but unlike B.5.3 it has no cheap activity-feed pre-check
    (MAL has none), so it fetches and diffs the whole list each tick;
    that per-tick cost is why its default (3600s) is far slower than the
    AniList activity poll's 240s rather than sharing it.

    The Memory Alpha cross-reference pipeline (2026-09-12,
    pollMemoryAlpha) is its own sixth loop — drip-paced internally (5
    shows/tick for AniDB and TVmaze lookups, 1 req/2s AniDB rate limit),
    with dataset refresh self-gated on weekly staleness. It can't ride
    the hourly tier because the drip-fetch rate-limiting means a faster
    cadence (20 min default) clears the AniDB/TVmaze backlog in hours
    rather than days, and each tick is cheap when there's nothing to do."""
    await _wait_for_lcars(client)
    await asyncio.gather(
        _loop(
            run_daily_and_weekly_once,
            client,
            interval_seconds,
            "daily+weekly+animeschedule+local_presence+episode_movie_links"
            "+mal_token_refresh+untracked_shows+tvdb_backfill",
        ),
        _loop(
            functools.partial(
                run_monthly_if_due, monthly_interval_seconds=monthly_interval_seconds
            ),
            client,
            interval_seconds,
            "monthly+catalog_presence+show_merge",
        ),
        _availability_loop(client),
        _art_loop(client, interval_seconds),
        _loop(  # R4.9 / 7.5: AniList, then MAL when its interval is due: one ordered task
            functools.partial(
                run_list_hub_once, state=ListHubState(mal_reconcile_interval_seconds)
            ),
            client,
            anilist_activity_interval_seconds,
            "list_hub",
        ),
        _loop(
            run_memory_alpha_once,
            client,
            memory_alpha_interval_seconds,
            "memory_alpha",
        ),
    )
