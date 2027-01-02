"""Ops's own GraphQL client for LCARS — B.1, SCOPE.md §11.2's "Resolved
2026-08-09 (B.1)" note. Ops holds no database connection at all; every
responsibility it has acts through LCARS's own API, same as Data/
Holodeck/Captain's Log (§3 principle 8's peer-client framing).

Close port of Data's own real, working `lcars_client.py`
(`~/repos/data/src/data/lcars_client.py`) — same bearer-token +
`X-LCARS-Client` header shape, `httpx.AsyncClient`, the same
401-vs-network-vs-GraphQL-error split. `X-LCARS-Client: ops` here
instead of `"data"` — a free-text value, not constrained by the
`ResolvedByClient` GraphQL enum (that enum is specific to
`resolvePendingReview`, §5.6, a human-facing action Ops doesn't
perform) — §5.7 already names `sonarr_sync`/`anilist_sync`-shaped
process actors as legitimate `changed_by` values distinct from the
four human-facing clients, so "ops" fits the same, already-anticipated
shape.
"""

import httpx


class LcarsError(Exception):
    pass


class LcarsAuthError(LcarsError):
    """Specifically a 401 — the bearer token is missing/wrong, as
    opposed to a network blip or a GraphQL validation error."""


class LcarsClient:
    def __init__(
        self,
        base_url: str,
        bearer_token: str,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {bearer_token}", "X-LCARS-Client": "ops"},
            timeout=timeout,
            transport=transport,
        )

    async def __aenter__(self) -> "LcarsClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _query(self, query: str, variables: dict | None = None,
                     timeout: float | None = None) -> dict:
        try:
            response = await self._client.post(
                "/", json={"query": query, "variables": variables or {}},
                timeout=timeout,
            )
        except httpx.ConnectError as e:
            raise LcarsError("Could not connect to LCARS") from e
        except httpx.TimeoutException as e:
            raise LcarsError("Timed out talking to LCARS") from e

        try:
            payload = response.json()
        except ValueError:
            payload = None

        if response.status_code == 401:
            raise LcarsAuthError("LCARS rejected the bearer token (401 Unauthorized)")
        if payload and payload.get("errors"):
            messages = "; ".join(e.get("message", "unknown error") for e in payload["errors"])
            raise LcarsError(f"LCARS GraphQL error: {messages}")
        if response.status_code >= 400:
            raise LcarsError(f"LCARS returned an error: HTTP {response.status_code}")
        # A malformed 200 (non-JSON body, or JSON with neither "data" nor
        # "errors") — checked explicitly rather than left to raise a raw
        # TypeError/KeyError below. Ops is an unattended daemon
        # (scheduler.py's run_forever), not Data's TUI — an uncaught
        # non-LcarsError here would silently kill the whole process rather
        # than being caught by run_once/run_forever's own LcarsError
        # handling, exactly the failure mode this client exists to guard
        # against. Data's own real lcars_client.py has this same gap
        # (unfixed here — a different repo, out of this step's scope).
        if not payload or "data" not in payload:
            raise LcarsError(f"LCARS returned an unexpected response: {response.text!r}")

        return payload["data"]

    async def _walk_connection(
        self, query: str, field_name: str, variables: dict | None = None
    ) -> list[dict]:
        """Generic Relay-cursor page walker — every flat top-level
        `dueForX`/`shows` query shares this exact shape (B.1/B.2); the
        nested `show { seasons }` walk in all_seasons() below needs its
        own inline loop instead, since its connection lives one level
        deeper than `data[field_name]`."""
        variables = dict(variables or {})
        items: list[dict] = []
        after = None
        while True:
            variables["after"] = after
            data = await self._query(query, variables)
            connection = data[field_name]
            items.extend(edge["node"] for edge in connection["edges"])
            if not connection["pageInfo"]["hasNextPage"]:
                break
            after = connection["pageInfo"]["endCursor"]
        return items

    async def due_for_art_refresh(self, limit: int) -> list[str]:
        data = await self._query(
            "query($limit: Int!) { dueForArtRefresh(limit: $limit) }", {"limit": limit},
            timeout=120.0)
        return data["dueForArtRefresh"]

    async def refresh_show_art(self, show_id: str) -> None:
        await self._query(
            "mutation($id: ID!) { refreshShowArt(showId: $id) { id } }", {"id": show_id},
            timeout=300.0)

    async def due_for_metadata_refresh(self) -> list[dict]:
        """§6.7/B.1 — every show the daily pass owes a refresh, walked
        across every page (Query.dueForMetadataRefresh, itself already
        filtered server-side to watching-status + actively-airing +
        not-yet-refreshed-today — Ops does no filtering of its own)."""
        query = """
        query($after: String) {
          dueForMetadataRefresh(first: 50, after: $after) {
            edges { node { id displayTitle status } }
            pageInfo { hasNextPage endCursor }
          }
        }
        """
        return await self._walk_connection(query, "dueForMetadataRefresh")

    async def due_for_season_reconciliation(self) -> list[dict]:
        """§5.5/B.2 — the weekly tier: every season of a watching+
        actively-airing show not Fribb-reconciled in the last 7 days
        (Query.dueForSeasonReconciliation, already filtered server-side
        — self-gating, so Ops can check this as often as convenient)."""
        query = """
        query($after: String) {
          dueForSeasonReconciliation(first: 50, after: $after) {
            edges { node { id seasonNumber show { id } } }
            pageInfo { hasNextPage endCursor }
          }
        }
        """
        return await self._walk_connection(query, "dueForSeasonReconciliation")

    async def all_seasons(self) -> list[dict]:
        """§5.5/B.2 — the monthly tier: every season of every show,
        unconditional. No due-query exists for this tier (SCOPE.md
        §5.5's B.2 note: Ops's own monthly timer is the correctness
        boundary, not a stored ceiling) — walks the full library
        directly: every show, then every one of its seasons."""
        shows_query = """
        query($after: String) {
          shows(first: 50, after: $after) {
            edges { node { id } }
            pageInfo { hasNextPage endCursor }
          }
        }
        """
        seasons_query = """
        query($id: ID!, $after: String) {
          show(id: $id) {
            seasons(first: 50, after: $after) {
              edges { node { id seasonNumber show { id } } }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """
        shows = await self._walk_connection(shows_query, "shows")
        seasons: list[dict] = []
        for show in shows:
            after = None
            while True:
                data = await self._query(seasons_query, {"id": show["id"], "after": after})
                connection = data["show"]["seasons"]
                seasons.extend(edge["node"] for edge in connection["edges"])
                if not connection["pageInfo"]["hasNextPage"]:
                    break
                after = connection["pageInfo"]["endCursor"]
        return seasons

    async def refresh_show_metadata(self, show_id: str, schedules_only: bool = False) -> dict:
        """The exact same manual-retry mutation A.8 built
        (`refreshShowMetadata`) — Ops's daily pass and a client's own
        on-open trigger both call this one mutation, no Ops-specific
        variant (SCOPE.md §11.2's B.1 note)."""
        if schedules_only:  # a planned show: only its schedules (R1.0c)
            query = """
            mutation($id: ID!) { refreshShowMetadata(showId: $id, schedulesOnly: true) { id } }
            """
        else:
            query = """
            mutation($id: ID!) { refreshShowMetadata(showId: $id) { id } }
            """
        data = await self._query(query, {"id": show_id})
        return data["refreshShowMetadata"]

    async def reconcile_season_mapping(self, show_id: str, season_number: int) -> dict:
        """The exact same mutation A.4 built (`reconcileSeasonMapping`)
        — both B.2 tiers (weekly and monthly) call this one mutation, no
        Ops-specific variant, same precedent refresh_show_metadata()
        above already established."""
        query = """
        mutation($id: ID!, $season: Int!) {
          reconcileSeasonMapping(showId: $id, seasonNumber: $season) { id }
        }
        """
        data = await self._query(query, {"id": show_id, "season": season_number})
        return data["reconcileSeasonMapping"]

    async def poll_file_availability(self) -> dict:
        """§5.2/§6.7, B.3 — the global availability sweep
        (pollFileAvailability): no per-item argument, since one call
        covers every tracked show at once (LCARS's own checkpoint state
        keeps repeat calls cheap, not Ops filtering anything itself)."""
        query = """
        mutation { pollFileAvailability { episodesUpdated showsUpdated } }
        """
        data = await self._query(query)
        return data["pollFileAvailability"]

    async def poll_anilist_activity(self) -> dict:
        """B.5.3 — the AniList activity-feed poll (pollAnilistActivity):
        no per-item argument, one call covers the whole account
        (LCARS's own checkpoint state, not Ops, keeps repeat calls
        cheap) — same shape poll_file_availability() above already
        uses. reconcileResult is null on a quiet poll (nothing new
        since the checkpoint), populated only when activitiesSeen > 0,
        so the caller (scheduler.py) can tell "checked, nothing new"
        apart from "checked and fixed something" without a second call."""
        query = """
        mutation {
          pollAnilistActivity {
            activitiesSeen
            reconcileResult {
              seasonsChecked
              notMatchedOnAnilist
              showsStatusUpdated
              episodesBackfilled
              ambiguousAnilistIdConflicts
            }
          }
        }
        """
        data = await self._query(query)
        return data["pollAnilistActivity"]

    async def poll_mal_list(self) -> dict:
        """MAL → LCARS reverse sync (2026-08-26, pollMalList): one call
        covers the whole account, same shape as poll_anilist_activity()
        above — but MAL has no activity feed, so LCARS diffs the full
        list every call rather than a cheap checkpoint pre-check, which
        is why Ops runs this on a slower loop of its own."""
        query = """
        mutation {
          pollMalList {
            seasonsChecked
            notMatchedOnMal
            showsStatusUpdated
            episodesBackfilled
            ambiguousMalIdConflicts
          }
        }
        """
        data = await self._query(query)
        return data["pollMalList"]

    async def poll_memory_alpha(self) -> dict:
        """Memory Alpha cross-reference pipeline (pollMemoryAlpha): one
        call runs the full 8-step pipeline — dataset refresh, ID
        propagation, AniDB/TVmaze/Syoboi drip-fetch, title/airdate gap
        fill. Drip-paced internally (5 shows/tick, 1 req/2s AniDB rate
        limit), so frequent calls are cheap — the pipeline self-gates
        on dataset staleness and remaining work."""
        query = """
        mutation {
          pollMemoryAlpha {
            datasetsRefreshed
            animeListEntries
            anidbTitles
            anidbIdsSeeded
            episodesMapped
            idsPropagated
            dripFetched
            dripEpisodesStored
            titleGapsFilled
            tvmazeDripFetched
            tvmazeEpisodesStored
            syoboiTidsSeeded
            syoboiProgramsFetched
            syoboiAirdatesRewired
            airdateGapsFilled
          }
        }
        """
        # pollMemoryAlpha does sync drip-fetching (AniDB 5×2s + TVmaze
        # 5×0.5s + Syoboi batches + dataset downloads on first run) —
        # easily exceeds the default 10s client timeout.
        # 300 s (was 120): one pass legitimately runs ~100 s today (AniDB pacing, numbering of
        # every show) and LCARS finishes it either way — a client-side timeout only logged a
        # failure while the work carried on.
        data = await self._query(query, timeout=300.0)
        return data["pollMemoryAlpha"]

    async def backfill_file_availability(self) -> dict:
        """§5.2/§6.7, B.3 — the manual, one-time counterpart to
        poll_file_availability() above: walks each configured service's
        entire history, ignoring any existing checkpoint. Never called
        by scheduler.py's own automatic loop — only by the explicit
        `ops backfill-availability` CLI command (cli.py), run
        deliberately by a human, since it blocks LCARS's single
        request-handling thread for real seconds-to-minutes while it
        runs (schema.graphql's own backfillFileAvailability docstring
        has the full rationale)."""
        query = """
        mutation { backfillFileAvailability { episodesUpdated showsUpdated } }
        """
        data = await self._query(query)
        return data["backfillFileAvailability"]

    async def audit_local_files(self) -> dict:
        """§5.2/§6.10, B.3b — the local file audit: two passes per
        configured service (a pure-API current-state reconciliation,
        plus a filesystem-reading orphan/untracked-show discovery pass
        — see schema.graphql's auditLocalFiles docstring for the full
        rationale). Never called by scheduler.py's own automatic loop —
        only by the explicit `ops audit-local-files` CLI command
        (cli.py), run deliberately by a human."""
        query = """
        mutation {
          auditLocalFiles {
            episodesCorrected
            showsCorrected
            orphanFiles { showId path parsedSeason parsedEpisode }
            untrackedShows { service title externalId path }
          }
        }
        """
        data = await self._query(query)
        return data["auditLocalFiles"]

    async def reconcile_arr_state(self) -> dict:
        """NEXT_UP.md follow-up (2026-09-19) — the lighter-weight,
        scheduled counterpart to audit_local_files above: no filesystem
        orphan walk, so unlike that one, THIS is called by scheduler.py's
        own automatic loop (riding the availability-poll loop's own
        cadence). Untracked-show auto-create, availability correction,
        and monitored<->status reconcile in one call — see
        schema.graphql's own reconcileArrState docstring for the full
        rationale."""
        query = """
        mutation {
          reconcileArrState {
            episodesCorrected showsCorrected showsCreated showsCreateFailed
            pausedShowIds resumedShowIds
          }
        }
        """
        data = await self._query(query, timeout=300.0)
        return data["reconcileArrState"]

    async def backfill_show_posters(self) -> dict:
        """NEXT_UP.md, 2026-09-19 — "faster list-page cover art": runs
        the full art fetch for every tracked show with no posterUrl.
        Real outbound calls per show (can be a few hundred), so — same
        reasoning as audit_local_files above — never called by
        scheduler.py's own automatic loop, only the explicit `ops
        backfill-posters` CLI command (cli.py), run deliberately by a
        human."""
        query = """
        mutation { backfillShowPosters { showsChecked postersFilled failed } }
        """
        data = await self._query(query)
        return data["backfillShowPosters"]

    async def preview_show_backfill(self) -> list[dict]:
        """§5.1/§5.2, B.11d — dry-run, no writes: exactly what
        backfill_untracked_shows() below would create right now. Always
        called first — the explicit `ops preview-show-backfill` CLI
        command (cli.py)."""
        query = """
        { previewShowBackfill { service title externalId trackingSpace mediaShape } }
        """
        data = await self._query(query)
        return data["previewShowBackfill"]

    async def backfill_untracked_shows(self) -> dict:
        """§5.1/§5.2, B.11d — the real run: one addShow-equivalent per
        untracked Sonarr/Radarr item, throttled between anime-
        classified adds — see schema.graphql's backfillUntrackedShows
        docstring for the full rationale. Never called by scheduler.py's
        own automatic loop — only by the explicit `ops backfill-shows`
        CLI command (cli.py), run deliberately by a human, always after
        `ops preview-show-backfill`."""
        query = """
        mutation {
          backfillUntrackedShows {
            created { showId service title }
            promoted { showId service title }
            failed { service title error }
          }
        }
        """
        data = await self._query(query)
        return data["backfillUntrackedShows"]

    async def poll_untracked_shows(self) -> dict:
        """§5.2, B.11e — the ongoing untracked-show sweep
        (pollUntrackedShows): recomputes previewShowBackfill's own
        combined Sonarr/Radarr/AniList-sweep list and persists it to
        untracked_show_finding, so a show added directly in Sonarr/
        AniList after B.11d's one-time backfill doesn't silently fall
        out of sync. Called by scheduler.py's own automatic loop, riding
        the same hourly tick as run_daily_and_weekly_once — cheap (a
        handful of global calls, not per-show), same reasoning
        poll_anime_schedule/poll_local_service_presence above already
        share that tick for."""
        query = """
        mutation { pollUntrackedShows { found newFindings resolvedFindings } }
        """
        data = await self._query(query)
        return data["pollUntrackedShows"]

    async def poll_anime_schedule(self) -> dict:
        """§6.7, B.5 — the global animeschedule.net RSS sweep
        (pollAnimeSchedule): no per-item argument, one call matches the
        whole feed against every watching+airing anime show at once.
        Called by scheduler.py's own automatic loop, riding the same
        hourly tick as run_daily_and_weekly_once — the feed's own
        rolling window rotates faster than a day (animeschedule.py's
        own docstring), so it can't wait for B.1/B.4's daily cadence."""
        query = """
        mutation { pollAnimeSchedule { episodesUpdated flagged } }
        """
        data = await self._query(query)
        return data["pollAnimeSchedule"]

    async def poll_season_subdivision(self) -> dict:
        """S5 — the global AniList width sweep (pollSeasonSubdivision):
        no per-item argument, one call checks every ranged season at
        once. Rides the same hourly tick as pollAnimeSchedule — a
        ranged season count change on AniList between ticks is rare,
        and the flag is for human confirmation anyway."""
        query = """
        mutation { pollSeasonSubdivision { checked flagged } }
        """
        data = await self._query(query)
        return data["pollSeasonSubdivision"]

    async def poll_score_sync(self) -> dict:
        """2026-08-27 — the AniList score drift sweep (pollScoreSync):
        batch-fetches the viewer's full AniList list and flags seasons
        where the external score diverged from what LCARS pushed.
        Rides the same hourly tick as pollSeasonSubdivision — one
        full-list AniList call, same negligible-relative-to-daily cost
        reasoning.  Returns {anilistChecked, anilistFlagged}."""
        query = """
        mutation { pollScoreSync { anilistChecked anilistFlagged } }
        """
        data = await self._query(query, timeout=300.0)
        return data["pollScoreSync"]

    async def poll_identity_mismatch(self) -> dict:
        """2026-09-21 — the AniList-ID-vs-Fribb identity mismatch sweep
        (pollIdentityMismatch), found via the real Tantei/Milky-Holmes
        incident. Fribb's dataset is local/cached, no live network call
        per season — cheap enough to ride the same hourly tick as
        pollScoreSync. Returns {checked, flagged}."""
        query = """
        mutation { pollIdentityMismatch { checked flagged } }
        """
        data = await self._query(query)
        return data["pollIdentityMismatch"]

    async def poll_local_service_presence(self) -> dict:
        """§5.4/§6.7, B.7 — the `local` pseudo-service rollup
        (pollLocalServicePresence): pure SQL aggregate, no external
        dependency, negligible cost. Rides the same hourly tick as
        run_daily_and_weekly_once, unlike poll_catalog_service_presence
        below."""
        query = """
        mutation { pollLocalServicePresence { showsUpdated } }
        """
        data = await self._query(query)
        return data["pollLocalServicePresence"]

    async def poll_catalog_service_presence(self) -> dict:
        """§5.4/§6.7, B.7 — the Sonarr/Radarr catalog-matching sweep
        (pollCatalogServicePresence): real N×M cost, confirmed with the
        user — rides B.2's own monthly cadence instead of the hourly
        tick, no new interval."""
        query = """
        mutation { pollCatalogServicePresence { showsUpdated } }
        """
        data = await self._query(query)
        return data["pollCatalogServicePresence"]

    async def backfill_tvdb_ids(self) -> dict:
        """2026-08-18 — the Fribb reverse-lookup tvdb_id backfill
        (backfillTvdbIds): a plain-SQL candidate query plus an
        already-cached dataset lookup, no live outbound Sonarr/Radarr
        call at all (unlike poll_catalog_service_presence above) — rides
        the hourly tick (run_daily_and_weekly_once, scheduler.py), not
        the real-N×M-cost monthly one, same reasoning
        reconcile_episode_movie_links already gets."""
        query = """
        mutation { backfillTvdbIds { showsUpdated } }
        """
        # phase 10: the pass also asks Sonarr whether a series was deleted on TheTVDB and, in
        # `auto` mode, may refresh one (up to 90 s) — the default 10 s would log a failure
        data = await self._query(query, timeout=300.0)
        return data["backfillTvdbIds"]

    async def fill_film_dates(self) -> dict:
        """Release dates of films without one (fillFilmDates), a few per call."""
        data = await self._query(
            "mutation { fillFilmDates { filled remaining } }", timeout=120.0)
        return data["fillFilmDates"]

    async def fill_show_facts(self) -> dict:
        """Lengths and genres of TV shows and films without (fillShowFacts), a batch per call."""
        data = await self._query(
            "mutation { fillShowFacts { filled remaining } }", timeout=300.0)
        return data["fillShowFacts"]

    async def fill_content_badges(self) -> dict:
        """What is in the shows and films (fillContentBadges), an hour's share per call."""
        data = await self._query(
            "mutation { fillContentBadges { filled remaining } }", timeout=300.0)
        return data["fillContentBadges"]

    async def fill_places(self) -> dict:
        """The real places of the shows and films (fillPlaces), an hour's share per call."""
        data = await self._request(
            "mutation { fillPlaces { filled remaining } }", timeout=300.0)
        return data["fillPlaces"]

    async def poll_show_merges(self) -> dict:
        """§5.0, B.14 — the cross-service show-duplicate *discovery*
        sweep (pollShowMerges): fuzzy title match every tracked
        tvdb-only show against every tracked anilist-only anime show.
        Same real N×M cost as poll_catalog_service_presence above
        (confirmed with the user) — rides the same monthly cadence, not
        the hourly tick. 2026-08-12: no longer merges anything itself —
        real false positives found live before this ever ran against
        production (show_merge.py's own module docstring has the full
        story) — only opens pending_review entries now; a human applies
        a specific reviewed pair via applyShowMerge separately."""
        query = """
        mutation { pollShowMerges { candidatesFound reviewsOpened } }
        """
        data = await self._query(query)
        return data["pollShowMerges"]

    async def reconcile_episode_movie_links(self) -> dict:
        """§5.1/§6.7, B.8b — episode_movie_link.py's own automatic
        tmdb_match derivation: no external HTTP call anywhere in the
        sweep (pure internal SQL reconciliation), so it rides the same
        hourly tick as run_daily_and_weekly_once, alongside
        poll_local_service_presence above."""
        query = """
        mutation {
          reconcileEpisodeMovieLinks {
            matched
            flagged
            unmatched
            availabilitySynced
          }
        }
        """
        data = await self._query(query)
        return data["reconcileEpisodeMovieLinks"]

    async def refresh_mal_token_if_due(self) -> dict:
        """§6.9, B.10 — the proactive weekly-ish MAL refresh-token
        renewal job: no external HTTP call unless LCARS's own internal
        7-day checkpoint says it's due, so this rides the same hourly
        tick as poll_local_service_presence/reconcile_episode_movie_
        links above rather than needing its own interval."""
        query = """
        mutation { refreshMalTokenIfDue { refreshed } }
        """
        data = await self._query(query)
        return data["refreshMalTokenIfDue"]

    async def ops_tier_due(self, tier: str, interval_seconds: int) -> bool:
        """2026-09-23 — LCARS-persisted cadence for a slow tier (see
        schema.graphql's opsTierDue): survives Ops restarts, which an
        in-process sleep can't."""
        query = """
        query($tier: String!, $interval: Int!) {
          opsTierDue(tier: $tier, intervalSeconds: $interval)
        }
        """
        data = await self._query(query, {"tier": tier, "interval": interval_seconds})
        return data["opsTierDue"]

    async def mark_ops_tier_completed(self, tier: str) -> None:
        query = """
        mutation($tier: String!) { markOpsTierCompleted(tier: $tier) }
        """
        await self._query(query, {"tier": tier})

    async def recommended_availability_poll_interval_seconds(self) -> int:
        """§5.2/§6.7, B.3 — LCARS computes Ops's own adaptive cadence
        (300s/900s/3600s) server-side, from data only it holds (watching
        shows' episode air dates) — Ops just asks and acts on the
        answer, same "server decides, client acts" split B.1/B.2's own
        dueForX queries already established."""
        query = """
        query { recommendedAvailabilityPollIntervalSeconds }
        """
        data = await self._query(query)
        return data["recommendedAvailabilityPollIntervalSeconds"]
