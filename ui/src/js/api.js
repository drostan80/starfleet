import { broadcastWatched } from './auto-refresh.js?v=1';
/**
 * GraphQL HTTP client.
 *
 * WebSocket subscriptions (episodeAvailabilityChanged / showCreated) are
 * NOT implemented here — LCARS's BearerTokenMiddleware reads the bearer
 * token from the HTTP upgrade request headers, which browsers cannot set
 * on WebSocket connections. Phase 1 uses polling instead.
 *
 * TODO (future): LCARS could be extended to also validate the bearer token
 * from the graphql-transport-ws connection_init payload, which browsers
 * CAN set. Once that lands, implement subscriptions here.
 */

import { getConfig, syncConfig } from './config.js?v=7';

// A change still on its way when you leave the page must arrive: `keepalive` lets it.
let leaving = false;
window.addEventListener('pagehide', () => { leaving = true; }, true);
window.addEventListener('pageshow', () => { leaving = false; });
const finished = (status) => { if (status === 'COMPLETED') window.dispatchEvent(new CustomEvent('starfleet:completed')); };

/**
 * Execute a GraphQL query or mutation against LCARS.
 * @param {string} query - GraphQL document
 * @param {object} variables - Variables map
 * @returns {Promise<object>} data portion of the response
 * @throws {Error} on HTTP error or GraphQL errors
 */
export async function gql(query, variables = {}, { signal } = {}) {
  const cfg = getConfig();
  if (!cfg) throw new Error('Not configured');

  // LCARS answers at / (not /graphql — confirmed from TUI client's _query).
  // A0 — same-origin fetch, not cfg.lcars_url (removed): works unchanged on
  // LAN vs Tailscale, no derived-vs-stale-stored-value risk.
  const send = (token) => fetch('/', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${token}`,
      'X-LCARS-Client': 'holodeck',
    },
    body: JSON.stringify({ query, variables }),
    keepalive: leaving,
    signal,
  });
  let res = await send(cfg.lcars_token);

  // 401: the cached token is stale (LCARS was given a new one — a key rotation, a test server
  // restart). The server hands the current one to a logged-in session (A0): fetch it once and
  // retry, instead of leaving every page on "LCARS HTTP 401" until the site data is cleared.
  if (res.status === 401) {
    const fresh = await syncConfig();
    if (fresh?.lcars_token && fresh.lcars_token !== cfg.lcars_token) {
      res = await send(fresh.lcars_token);
    } else if (!fresh) {
      // no session either (a restarted test server forgets them; an expired one): log in again
      window.location.href = '/ui/login.html?next=' + encodeURIComponent(location.pathname + location.search);
      return;
    }
  }

  // Expired session: nginx 302 → login.html, fetch follows → HTML 200.
  if (res.redirected && res.url.includes('login.html')) {
    window.location.href = '/ui/login.html';
    return;
  }

  // Always try to parse JSON — LCARS returns GraphQL errors with 400 status
  const json = await res.json().catch(() => null);

  if (json?.errors?.length) {
    throw new Error(json.errors.map(e => e.message).join('; '));
  }
  if (!res.ok) {
    throw new Error(`LCARS HTTP ${res.status} ${res.statusText}`);
  }
  if (/^\s*mutation\b/.test(query)) window.dispatchEvent(new CustomEvent('starfleet:changed'));
  return json.data;
}

/* ── Queries ──────────────────────────────────────────────── */

/** R1.0e — what an air date is, and the change icons (! another source moved, ? the followed one). */
const AIR_FIELDS = `
  airPrecision airLocalDate airedAt airDateSource
  airChange { other chosen details { label hours previousAirDateUtc currentAirDateUtc followed } }
`;

const EPISODES_IN_RANGE_QUERY = `
  query CalendarRange($start: DateTime!, $end: DateTime!, $after: String) {
    episodesInRange(start: $start, end: $end, first: 200, after: $after) {
      edges { node {
        id
        season episode title absoluteNumber kind isSeasonFinale
        airDateUtc runtimeMinutes
        ${AIR_FIELDS}
        availableViaSonarr availableViaRadarr availableLocally
        filePathSonarr filePathRadarr jellyfinUrl
        state
        seasonEntity { id malId status posterUrl bannerUrl }
        listEntry { anilistId malId }
        watchEvents(last: 1) { edges { node { id } } }
        show { id }
      }}
      pageInfo { hasNextPage endCursor }
    }
  }
`;

/** The shows of those episodes, each asked for once: they were most of the wait (2026-12-30). */
const CALENDAR_SHOWS_QUERY = `
  query CalendarShows($ids: [ID!]!) {
    showsById(ids: $ids) {
      id displayTitle titleEnglish status score mediaShape trackingSpace tracked
      totalEpisodes posterUrl bannerUrl watchedEpisodeCount availableEpisodeCount
      durationMinutes
      contentBadges { key label pale reasons { sources } }
      specialPosterUrl ovaPosterUrl bonusMoviePosterUrl
      externalIds(first: 20) {
        edges { node { service externalId url } }
      }
    }
  }
`;

/**
 * Fetch all episodes in a UTC date range, following pagination cursors.
 * @param {string} start - ISO 8601 UTC string (inclusive)
 * @param {string} end   - ISO 8601 UTC string (exclusive)
 * @returns {Promise<object[]>} flat array of episode nodes
 */
export async function fetchEpisodesInRange(start, end) {
  const episodes = [];
  let after = null;

  while (true) {
    const data = await gql(EPISODES_IN_RANGE_QUERY, { start, end, after });
    const connection = data.episodesInRange;
    for (const edge of connection.edges) {
      episodes.push(edge.node);
    }
    if (!connection.pageInfo.hasNextPage) break;
    after = connection.pageInfo.endCursor;
  }

  if (!episodes.length) return episodes;
  const ids = [...new Set(episodes.map((ep) => ep.show.id))];
  const { showsById } = await gql(CALENDAR_SHOWS_QUERY, { ids });
  const shows = new Map(showsById.map((show) => [show.id, show]));
  for (const ep of episodes) ep.show = shows.get(ep.show.id);
  return episodes.filter((ep) => ep.show); // one removed in between
}

/* ── Mutations ────────────────────────────────────────────── */

/**
 * Mark an episode as watched. Returns the new WatchEvent id.
 * watchedAt defaults to now on the server if null.
 */
export async function addWatchEvent(showId, season, episode) {
  const data = await gql(`
    mutation AddWatch($showId: ID!, $season: Int!, $episode: Int!, $watchedAt: DateTime) {
      addWatchEvent(showId: $showId, season: $season, episode: $episode, watchedAt: $watchedAt) {
        id
      }
    }
  `, { showId, season, episode, watchedAt: new Date().toISOString() });
  broadcastWatched(); // other open pages refresh (auto-refresh.js)
  return data.addWatchEvent.id;
}

/**
 * Delete a watch event (unmark watched). Returns true on success.
 */
export async function deleteWatchEvent(watchEventId) {
  const data = await gql(`
    mutation DeleteWatch($id: ID!) {
      deleteWatchEvent(watchEventId: $id)
    }
  `, { id: watchEventId });
  broadcastWatched();
  return data.deleteWatchEvent;
}

/** Marks episodes `from` to `to` of a season; a rewatch (`onlyUnwatched` false) adds a second watch. */
export async function markEpisodeRange(showId, season, from, to, onlyUnwatched) {
  const data = await gql(`
    mutation MarkRange($s: ID!, $n: Int!, $a: Int!, $b: Int!, $only: Boolean) {
      markEpisodeRangeWatched(showId: $s, season: $n, fromEpisode: $a, toEpisode: $b, onlyUnwatched: $only) { id }
    }
  `, { s: showId, n: season, a: from, b: to, only: onlyUnwatched });
  broadcastWatched();
  return data.markEpisodeRangeWatched;
}

/**
 * Change the status of a show.
 * status: 'WATCHING' | 'COMPLETED' | 'PLANNED' | 'PAUSED' | 'DROPPED'
 */
export async function setStatus(showId, status, confirmed = false) {
  const vars = { showId, status };
  if (confirmed) vars.confirmed = true;
  const data = await gql(`
    mutation SetStatus($showId: ID!, $status: ShowStatus!, $confirmed: Boolean) {
      setStatus(showId: $showId, status: $status, confirmed: $confirmed) {
        id status
      }
    }
  `, vars);
  finished(status);
  return data.setStatus;
}

/**
 * Set a numeric score for a show (LCARS scale 0–20, quarter-point).
 */
export async function setScore(showId, score) {
  const data = await gql(`
    mutation SetScore($showId: ID!, $score: Float!) {
      setScore(showId: $showId, score: $score) {
        id score
      }
    }
  `, { showId, score });
  return data.setScore;
}

/**
 * Set a numeric score for a season (LCARS scale 0–20, quarter-point).
 */
export async function setSeasonScore(seasonId, score) {
  const data = await gql(`
    mutation SetSeasonScore($seasonId: ID!, $score: Float!) {
      setSeasonScore(seasonId: $seasonId, score: $score) {
        id score
      }
    }
  `, { seasonId, score });
  return data.setSeasonScore;
}

const SEASON_DOWNLOAD = 'inSonarr added missing here coming';

/** What Sonarr has of a TVDB season. Changes nothing. */
export const seasonDownload = async (seasonId) => (await gql(
  `query SeasonDownload($id: ID!) { seasonDownload(seasonId: $id) { ${SEASON_DOWNLOAD} } }`, { id: seasonId })).seasonDownload;

/** Asks Sonarr for the whole season (`add`: the show too, when Sonarr lacks it). */
export const downloadSeason = async (seasonId, add) => (await gql(
  `mutation DownloadSeason($id: ID!, $add: Boolean) { downloadSeason(seasonId: $id, addToSonarr: $add) { ${SEASON_DOWNLOAD} } }`,
  { id: seasonId, add })).downloadSeason;

export async function setSeasonStatus(seasonId, status, confirmed = false, skipLater = undefined) {
  const vars = { seasonId, status, skipLater };
  if (confirmed) vars.confirmed = true;
  const data = await gql(`
    mutation SetSeasonStatus($seasonId: ID!, $status: ShowStatus, $confirmed: Boolean, $skipLater: Boolean) {
      setSeasonStatus(seasonId: $seasonId, status: $status, confirmed: $confirmed, skipLater: $skipLater) {
        id status
      }
    }
  `, vars);
  finished(status);
  return data.setSeasonStatus;
}

/**
 * Link (upsert) a show's external ID for a given service.
 * Identity is (showId, service) — calling with an existing service overwrites.
 */
export async function linkShowExternalId(showId, service, externalId, url) {
  const data = await gql(`
    mutation LinkExternalId($showId: ID!, $service: String!, $externalId: String!, $url: String!) {
      linkShowExternalId(showId: $showId, service: $service, externalId: $externalId, url: $url) {
        service externalId url
      }
    }
  `, { showId, service, externalId, url });
  return data.linkShowExternalId;
}

/**
 * Remove a show's external ID for a given service.
 */
export async function unlinkShowExternalId(showId, service) {
  const data = await gql(`
    mutation UnlinkExternalId($showId: ID!, $service: String!) {
      unlinkShowExternalId(showId: $showId, service: $service)
    }
  `, { showId, service });
  return data.unlinkShowExternalId;
}

/**
 * Resolve a tvdb_consolidation_season_collision pending review.
 * action: "confirm" (merge into correctParentId/chain parent as correctSeason)
 * or "reject" (no merge; optionally correctedTvdbId/correctedAnilistId so
 * the collision doesn't recur).
 */
export async function resolveTvdbConsolidation(reviewId, action, opts = {}) {
  const { correctParentId, correctSeason, correctedTvdbId, correctedAnilistId } = opts;
  const data = await gql(`
    mutation ResolveTvdbConsolidation($reviewId: ID!, $action: String!, $correctParentId: ID, $correctSeason: Int, $correctedTvdbId: String, $correctedAnilistId: Int) {
      resolveTvdbConsolidation(reviewId: $reviewId, action: $action, correctParentId: $correctParentId, correctSeason: $correctSeason, correctedTvdbId: $correctedTvdbId, correctedAnilistId: $correctedAnilistId) {
        id
      }
    }
  `, { reviewId, action, correctParentId, correctSeason, correctedTvdbId, correctedAnilistId });
  return data.resolveTvdbConsolidation;
}

/**
 * Manually link a show to an AniDB ID (Memory Alpha). Unlike
 * linkShowExternalId, this can also seed an `anime_list_entry` TVDB
 * season/episode-offset mapping when tvdbId is given — needed for the
 * AniDB↔TVDB episode-numbering bridge, not just the crosswalk row.
 */
export async function linkAniDb(showId, anidbId, tvdbId, defaultTvdbSeason, episodeOffset) {
  const data = await gql(`
    mutation LinkAniDb($showId: ID!, $anidbId: Int!, $tvdbId: String, $defaultTvdbSeason: Int, $episodeOffset: Int) {
      linkAniDb(showId: $showId, anidbId: $anidbId, tvdbId: $tvdbId, defaultTvdbSeason: $defaultTvdbSeason, episodeOffset: $episodeOffset)
    }
  `, { showId, anidbId, tvdbId, defaultTvdbSeason, episodeOffset });
  return data.linkAniDb;
}

/**
 * Set (or create) a season mapping's AniList/MAL IDs.
 * Upserts by (showId, seasonNumber). Pass null to clear a field.
 */
export async function setSeasonMapping(showId, seasonNumber, anilistId, malId) {
  const data = await gql(`
    mutation SetSeasonMapping($showId: ID!, $seasonNumber: Int!, $anilistId: Int, $malId: Int) {
      setSeasonMapping(showId: $showId, seasonNumber: $seasonNumber, anilistId: $anilistId, malId: $malId) {
        id seasonNumber anilistId malId score
        startedAt completedAt absStart absEnd source
      }
    }
  `, { showId, seasonNumber, anilistId, malId });
  return data.setSeasonMapping;
}

/* ── Show detail query ────────────────────────────────────── */

const SHOW_DETAIL_QUERY = `
  query ShowDetail($id: ID!, $epAfter: String) {
    show(id: $id) {
      id displayTitle displayTitleOverride
      titleRomaji titleEnglish titleNative synonyms
      status score totalEpisodes mediaShape trackingSpace tracked
      watchedEpisodeCount availableEpisodeCount
      posterUrl bannerUrl synopsis genresRaw durationMinutes
      placeCount contentUnknown contentBadges { key label pale byHand validated reasons { reason level spoiler sources } }
      posterArtNotFoundAt bannerArtNotFoundAt
      specialPosterUrl ovaPosterUrl bonusMoviePosterUrl
      availableViaRadarr filePathRadarr jellyfinUrl
      studioCredits(first: 5) {
        edges { node { roleType studio { name } } }
      }
      artAssets { id seasonId kind source url width height selected episodeKind }
      seasons(first: 100) {
        edges { node {
          id seasonNumber anilistId malId status score posterUrl
          startedAt completedAt absStart absEnd source
          externalIds { service externalId name }
        }}
      }
      levels(first: 500) {
        edges { node {
          id seasonNumber decimalSeasonNumber kind parentId label partNumber
          anilistId malId status score posterUrl startedAt completedAt source
          externalIds { service externalId name }
          episodeIds
        }}
      }
      externalIds(first: 20) {
        edges { node { service externalId url source } }
      }
      watchEvents(last: 1) {
        edges { node { id watchedAt } }
      }
      episodes(first: 200, after: $epAfter) {
        edges { node {
          id season episode absoluteNumber kind title synopsis provisional
          airDateUtc runtimeMinutes state
          ${AIR_FIELDS}
          availableViaSonarr availableViaRadarr availableLocally
          filePathSonarr filePathRadarr jellyfinUrl
          seasonEntity { malId status }
          linkedMovieShow { id posterUrl displayTitle }
          anidbMapping {
            anidbAnimeId anidbSeason anidbEpno
            titleEn titleJa titleRomaji airdate
          }
          externalIds { service externalId seasonNumber episodeNumber }
          watchEvents(last: 1) { edges { node { id } } }
        }}
        pageInfo { hasNextPage endCursor }
      }
    }
  }
`;

/**
 * Fetch a single show with all seasons and episodes (paginated).
 * @param {string} id - Show id
 * @returns {Promise<object>} show node with flat episodes array
 */
export async function fetchShow(id) {
  let show = null;
  const episodes = [];
  let epAfter = null;

  while (true) {
    const data = await gql(SHOW_DETAIL_QUERY, { id, epAfter });
    const s = data.show;
    if (!s) throw new Error('Show not found');
    if (!show) {
      show = { ...s };
    }
    for (const edge of s.episodes.edges) {
      episodes.push(edge.node);
    }
    if (!s.episodes.pageInfo.hasNextPage) break;
    epAfter = s.episodes.pageInfo.endCursor;
  }

  // Flatten relay connections
  show.episodes = episodes;
  show.seasons = (show.seasons?.edges || []).map(e => e.node);
  show.levels = (show.levels?.edges || []).map(e => e.node);  // RULEBOOK R1.10–R1.13b
  show.externalIds = (show.externalIds?.edges || []).map(e => e.node);
  show.studioCredits = (show.studioCredits?.edges || []).map(e => e.node);
  show.watchEvents = (show.watchEvents?.edges || []).map(e => e.node);
  return show;
}

/**
 * Trigger lazy-fetch of episode synopses from TVDB/TMDB.
 * @param {string} showId
 * @returns {Promise<object>} updated show
 */
export async function fetchEpisodeSynopses(showId) {
  const data = await gql(`
    mutation FetchEpisodeSynopses($showId: ID!) {
      fetchEpisodeSynopses(showId: $showId) { id }
    }
  `, { showId });
  return data.fetchEpisodeSynopses;
}

/**
 * Set (overwrite) a show's synopsis text.
 */
export async function setShowSynopsis(showId, synopsis) {
  const data = await gql(`
    mutation SetShowSynopsis($showId: ID!, $synopsis: String!) {
      setShowSynopsis(showId: $showId, synopsis: $synopsis) { id synopsis }
    }
  `, { showId, synopsis });
  return data.setShowSynopsis;
}

/**
 * Set (overwrite) an episode's synopsis text.
 */
export async function setEpisodeSynopsis(episodeId, synopsis) {
  const data = await gql(`
    mutation SetEpisodeSynopsis($episodeId: ID!, $synopsis: String!) {
      setEpisodeSynopsis(episodeId: $episodeId, synopsis: $synopsis) { id synopsis }
    }
  `, { episodeId, synopsis });
  return data.setEpisodeSynopsis;
}

/**
 * Fetch synopsis candidates from external sources (read-only, no DB writes).
 * @param {string} showId
 * @param {string|null} episodeId - pass for episode-level candidates
 * @returns {Promise<{source: string, text: string|null}[]>}
 */
export async function fetchSynopsisCandidates(showId, episodeId = null) {
  const data = await gql(`
    mutation FetchSynopsisCandidates($showId: ID!, $episodeId: ID) {
      fetchSynopsisCandidates(showId: $showId, episodeId: $episodeId) {
        source text
      }
    }
  `, { showId, episodeId });
  return data.fetchSynopsisCandidates;
}

/**
 * Run Fribb reconciliation for a season mapping.
 * Returns the updated Season with reconciliation result.
 * @param {string} showId
 * @param {number} seasonNumber
 * @returns {Promise<object>} Season node
 */
export async function reconcileSeasonMapping(showId, seasonNumber) {
  const data = await gql(`
    mutation Reconcile($showId: ID!, $seasonNumber: Int!) {
      reconcileSeasonMapping(showId: $showId, seasonNumber: $seasonNumber) {
        id seasonNumber anilistId malId score
        startedAt completedAt absStart absEnd source
      }
    }
  `, { showId, seasonNumber });
  return data.reconcileSeasonMapping;
}

/* ── List / Phase 2 queries ───────────────────────────────── */

/**
 * Fetch all tracked shows, following pagination cursors.
 * @returns {Promise<object[]>} flat array of Show nodes
 */
export async function fetchAllShows() {
  const shows = [];
  let after = null;
  const QUERY = `
    query AllShows($first: Int, $after: String) {
      shows(first: $first, after: $after) {
        edges { node {
          id displayTitle status score mediaShape trackingSpace tracked
          totalEpisodes posterUrl
          externalIds(first: 20) {
            edges { node { service externalId url } }
          }
        }}
        pageInfo { hasNextPage endCursor }
      }
    }
  `;
  while (true) {
    const data = await gql(QUERY, { first: 100, after });
    for (const edge of data.shows.edges) shows.push(edge.node);
    if (!data.shows.pageInfo.hasNextPage) break;
    after = data.shows.pageInfo.endCursor;
  }
  return shows;
}

/**
 * Fetch recent grab events for a service ('sonarr' | 'radarr').
 * @param {string} service - 'sonarr' or 'radarr'
 * @param {number} page - 1-based page number
 * @param {number} pageSize - items per page
 * @returns {Promise<object[]>} array of GrabEvent objects
 */
export async function fetchRecentGrabs(service, page = 1, pageSize = 20) {
  const data = await gql(`
    query RecentGrabs($service: String!, $page: Int, $pageSize: Int) {
      recentGrabs(service: $service, page: $page, pageSize: $pageSize) {
        service title releaseTitle date quality
        seasonNumber episodeNumber airDate filePath showId episodeId
      }
    }
  `, { service, page, pageSize });
  return data.recentGrabs;
}

/**
 * Fetch all available-but-unwatched episodes (backlog).
 * Follows pagination cursors.
 * @returns {Promise<object[]>} flat array of Episode nodes
 */
export async function fetchBacklog(first = 100) {
  const episodes = [];
  let after = null;

  // Re-use the same fragment shape as episodesInRange so backlog.js can
  // share the card rendering logic from calendar.js.
  const BACKLOG_QUERY = `
    query Backlog($first: Int, $after: String) {
      backlog(first: $first, after: $after) {
        edges { node {
          id
          season episode title absoluteNumber kind
          airDateUtc
          ${AIR_FIELDS}
          availableViaSonarr availableViaRadarr availableLocally
          filePathSonarr filePathRadarr jellyfinUrl
          state
          seasonEntity { id malId status posterUrl bannerUrl }
          listEntry { anilistId malId }
          watchEvents(last: 1) { edges { node { id } } }
          show {
            id displayTitle status score mediaShape trackingSpace tracked
            totalEpisodes posterUrl specialPosterUrl ovaPosterUrl bonusMoviePosterUrl
            externalIds(first: 20) {
              edges { node { service externalId url } }
            }
          }
        }}
        pageInfo { hasNextPage endCursor }
      }
    }
  `;

  while (true) {
    const data = await gql(BACKLOG_QUERY, { first, after });
    const conn = data.backlog;
    for (const edge of conn.edges) episodes.push(edge.node);
    if (!conn.pageInfo.hasNextPage) break;
    after = conn.pageInfo.endCursor;
  }

  return episodes;
}

/**
 * Fetch pending reviews queue.
 * @param {boolean} includeResolved - include already-resolved reviews
 * @param {number} first - page size
 * @param {string|null} after - pagination cursor
 * @returns {Promise<{nodes: object[], pageInfo: object}>}
 */
export async function fetchPendingReviews(includeResolved = false, first = 50, after = null) {
  const data = await gql(`
    query PendingReviews($includeResolved: Boolean, $first: Int, $after: String) {
      pendingReviews(includeResolved: $includeResolved, first: $first, after: $after) {
        edges { node {
          id entityType entityId field
          previousValue proposedValueChain
          source createdAt resolvedAt resolvedByClient resolutionNote
          choices { id label } showId payload
          links { service label id url }
        }}
        pageInfo { hasNextPage endCursor }
      }
    }
  `, { includeResolved, first, after });
  return {
    nodes: data.pendingReviews.edges.map(e => e.node),
    pageInfo: data.pendingReviews.pageInfo,
  };
}

/**
 * RULEBOOK R4.8b: resolve a review by one of its own choices — LCARS
 * applies what the choice means, then closes the review.
 */
export async function resolveReviewChoice(id, choice, note = null) {
  const data = await gql(`
    mutation ResolveChoice($id: ID!, $choice: String!, $note: String) {
      resolveReviewChoice(id: $id, choice: $choice, note: $note) {
        id resolvedAt resolutionNote resolvedByClient
      }
    }
  `, { id, choice, note });
  return data.resolveReviewChoice;
}

/**
 * Resolve a pending review (mark as acknowledged/applied).
 * @param {string} id - PendingReview id
 * @param {string} resolutionNote - optional note
 * @returns {Promise<object>} the resolved PendingReview
 */
export async function resolvePendingReview(id, resolutionNote = '') {
  const data = await gql(`
    mutation Resolve($id: ID!, $resolutionNote: String) {
      resolvePendingReview(id: $id, resolutionNote: $resolutionNote) {
        id resolvedAt resolutionNote resolvedByClient
      }
    }
  `, { id, resolutionNote: resolutionNote || null });
  return data.resolvePendingReview;
}

/**
 * Read-only query for a show's existing art assets (no external fetch).
 */
export async function getShowArtAssets(showId) {
  const data = await gql(`
    query ShowArt($id: ID!) {
      show(id: $id) {
        id artAssets { id seasonId kind source url width height selected episodeKind }
      }
    }
  `, { id: showId });
  return data.show;
}

/**
 * Fetch artwork from all sources (AniList per-season, TVDB) for a show.
 */
export async function fetchShowArt(showId) {
  const data = await gql(`
    mutation FetchArt($showId: ID!) {
      fetchShowArt(showId: $showId) {
        id artAssets { id seasonId kind source url width height selected episodeKind }
      }
    }
  `, { showId });
  return data.fetchShowArt;
}

/**
 * Select an art asset as the active choice for its slot.
 */
export async function selectArtAsset(id) {
  const data = await gql(`
    mutation Select($id: ID!) {
      selectArtAsset(id: $id) { id selected }
    }
  `, { id });
  return data.selectArtAsset;
}

/**
 * Deselect an art asset, reverting to fallback.
 */
export async function deselectArtAsset(id) {
  const data = await gql(`
    mutation Deselect($id: ID!) {
      deselectArtAsset(id: $id) { id selected }
    }
  `, { id });
  return data.deselectArtAsset;
}

/**
 * Staged auto-fetch stage 1/3 — per-season AniList art only, scoped to
 * seasonIds. Background-only: a no-op while a manual fetchShowArt call
 * is in flight elsewhere.
 */
export async function fetchShowArtForSeasons(showId, seasonIds) {
  const data = await gql(`
    mutation FetchArtForSeasons($showId: ID!, $seasonIds: [ID!]!) {
      fetchShowArtForSeasons(showId: $showId, seasonIds: $seasonIds) {
        id posterUrl bannerUrl
        artAssets { id seasonId kind source url width height selected episodeKind }
        posterArtNotFoundAt bannerArtNotFoundAt
      }
    }
  `, { showId, seasonIds });
  return data.fetchShowArtForSeasons;
}

/**
 * Staged auto-fetch stage 2 — TVDB/TVmaze/TMDB/MAL + AniList show-level
 * fallback. Background-only, same manual-priority skip as above.
 */
export async function fetchShowArtShowLevel(showId) {
  const data = await gql(`
    mutation FetchArtShowLevel($showId: ID!) {
      fetchShowArtShowLevel(showId: $showId) {
        id posterUrl bannerUrl
        artAssets { id seasonId kind source url width height selected episodeKind }
        posterArtNotFoundAt bannerArtNotFoundAt
      }
    }
  `, { showId });
  return data.fetchShowArtShowLevel;
}

/**
 * Add a manually-pasted art URL as a new candidate and select it
 * immediately.
 */
export async function addManualArtUrl(showId, seasonId, kind, url, episodeKind = null) {
  const data = await gql(`
    mutation AddManualArtUrl(
      $showId: ID!, $seasonId: ID, $kind: ArtKind!, $url: String!, $episodeKind: EpisodeKind
    ) {
      addManualArtUrl(
        showId: $showId, seasonId: $seasonId, kind: $kind, url: $url, episodeKind: $episodeKind
      ) {
        id seasonId kind source url width height selected episodeKind
      }
    }
  `, { showId, seasonId, kind, url, episodeKind });
  return data.addManualArtUrl;
}

/**
 * Permanently delete a stored art asset.
 */
export async function deleteArtAsset(id) {
  const data = await gql(`
    mutation DeleteArtAsset($id: ID!) {
      deleteArtAsset(id: $id)
    }
  `, { id });
  return data.deleteArtAsset;
}

/**
 * Resolve entity labels for pending reviews in a single batched query.
 * Uses GraphQL aliases to fetch show/episode/season by entityId in one round trip.
 * @param {object[]} reviews - array of {entityType, entityId}
 * @returns {Promise<Map<string, object>>} keyed by entityId → {label, context}
 */
export async function resolveReviewLabels(reviews) {
  if (!reviews.length) return new Map();

  // Group by entityType, deduplicate entityIds
  const byType = { show: new Set(), episode: new Set(), season: new Set() };
  for (const r of reviews) {
    if (byType[r.entityType]) byType[r.entityType].add(r.entityId);
  }

  // Build aliased query fragments
  const parts = [];
  const showIds = [...byType.show];
  const episodeIds = [...byType.episode];
  const seasonIds = [...byType.season];

  showIds.forEach((id, i) => {
    parts.push(`s${i}: show(id: "${id}") { id displayTitle posterUrl }`);
  });
  episodeIds.forEach((id, i) => {
    parts.push(`e${i}: episode(id: "${id}") { id season episode title airDateUtc show { id displayTitle posterUrl } }`);
  });
  seasonIds.forEach((id, i) => {
    parts.push(`z${i}: season(id: "${id}") { id seasonNumber anilistId malId show { id displayTitle posterUrl } }`);
  });

  if (!parts.length) return new Map();

  const data = await gql(`query ResolveLabels { ${parts.join('\n')} }`);
  const result = new Map();

  showIds.forEach((id, i) => {
    const s = data[`s${i}`];
    if (s) result.set(id, { label: s.displayTitle, posterUrl: s.posterUrl, showId: s.id });
  });
  episodeIds.forEach((id, i) => {
    const e = data[`e${i}`];
    if (e) {
      const ctx = `S${String(e.season).padStart(2, '0')}E${String(e.episode).padStart(2, '0')}`;
      result.set(id, {
        label: `${e.show.displayTitle} — ${ctx}`,
        showTitle: e.show.displayTitle,
        episodeCtx: ctx,
        episodeTitle: e.title,
        airDateUtc: e.airDateUtc,
        posterUrl: e.show.posterUrl,
        showId: e.show.id,
        season: e.season,
        episode: e.episode,
      });
    }
  });
  seasonIds.forEach((id, i) => {
    const z = data[`z${i}`];
    if (z) {
      result.set(id, {
        label: `${z.show.displayTitle} — Season ${z.seasonNumber}`,
        showTitle: z.show.displayTitle,
        seasonNumber: z.seasonNumber,
        anilistId: z.anilistId,
        malId: z.malId,
        posterUrl: z.show.posterUrl,
        showId: z.show.id,
      });
    }
  });

  return result;
}

/**
 * Set an episode's air date (sets air_date_source = MANUAL).
 * @param {string} episodeId
 * @param {string} airDateUtc - ISO 8601 DateTime
 * @returns {Promise<object>} updated Episode
 */
export async function setEpisodeAirDate(episodeId, airDateUtc) {
  const data = await gql(`
    mutation SetAirDate($episodeId: ID!, $airDateUtc: DateTime!) {
      setEpisodeAirDate(episodeId: $episodeId, airDateUtc: $airDateUtc) {
        id airDateUtc airDateSource
      }
    }
  `, { episodeId, airDateUtc });
  return data.setEpisodeAirDate;
}

/**
 * Reassign an episode to a different season/episode slot.
 * Rejects if the target slot is already occupied by a different episode.
 * Ensure the target season row exists first (via setSeasonMapping) to
 * prevent seasonEntity reverting on the next Sonarr sync.
 * @param {string} episodeId
 * @param {number} season - target season number
 * @param {number} episode - target episode number
 * @returns {Promise<object>} updated Episode
 */
export async function setEpisodeNumber(episodeId, season, episode) {
  const data = await gql(`
    mutation SetEpNum($episodeId: ID!, $season: Int!, $episode: Int!) {
      setEpisodeNumber(episodeId: $episodeId, season: $season, episode: $episode) {
        id season episode absoluteNumber
      }
    }
  `, { episodeId, season, episode });
  return data.setEpisodeNumber;
}

/**
 * Split a season into two at the given episode boundary. Episodes 1..afterEpisode
 * stay; the rest move to a new season at seasonNumber+1 (renumbered from E1).
 * Subsequent seasons are shifted up.
 * @param {string} showId
 * @param {number} seasonNumber
 * @param {number} afterEpisode - last episode that stays in the lower half
 * @param {number|null} newAnilistId - AniList id for the new (upper) season
 * @param {number|null} newMalId - MAL id for the new (upper) season
 * @returns {Promise<{lower: object, upper: object, seasonsShifted: number}>}
 */
export async function splitSeason(showId, seasonNumber, afterEpisode, newAnilistId, newMalId) {
  const data = await gql(`
    mutation SplitSeason($showId: ID!, $sn: Int!, $after: Int!, $alId: Int, $malId: Int) {
      splitSeason(showId: $showId, seasonNumber: $sn, afterEpisode: $after, newAnilistId: $alId, newMalId: $malId) {
        lower { id seasonNumber anilistId malId absStart absEnd source }
        upper { id seasonNumber anilistId malId absStart absEnd source }
        seasonsShifted
      }
    }
  `, { showId, sn: seasonNumber, after: afterEpisode, alId: newAnilistId || null, malId: newMalId || null });
  return data.splitSeason;
}

/* ── Add-show queries & mutations ────────────────────────── */

/**
 * Search Sonarr/Radarr for candidates by title (read-only, no DB writes).
 * EPISODIC → Sonarr (returns tvdbId), MOVIE → Radarr (returns tmdbId).
 * @param {'EPISODIC'|'MOVIE'} mediaShape
 * @param {string} title - search term
 * @returns {Promise<object[]>} array of ArrCandidate {title, year, tvdbId, tmdbId, overview}
 */
export async function searchArrCandidates(mediaShape, title) {
  const data = await gql(`
    query SearchArr($mediaShape: MediaShape!, $title: String!) {
      searchArrCandidates(mediaShape: $mediaShape, title: $title) {
        title year tvdbId tmdbId overview runtimeMinutes posterUrl foundOn foundBy
      }
    }
  `, { mediaShape, title });
  return data.searchArrCandidates;
}

/**
 * Search AniList by title — returns up to 10 AniListCandidate results.
 * Each carries anilistId + malId so the season mapping editor can fill both.
 */
export async function searchAniList(title) {
  const data = await gql(`
    query SearchAL($title: String!) {
      searchAniList(title: $title) {
        anilistId malId titleRomaji titleEnglish titleNative
        format episodes coverImageUrl year
      }
    }
  `, { title });
  return data.searchAniList;
}

/**
 * Add a show via arr (Sonarr/Radarr) — creates in LCARS and adds to arr.
 * Pass tvdbId/tmdbId from the chosen ArrCandidate to bypass arr's own
 * auto-pick-first-result behavior.
 * @param {object} input - AddShowWithArrInput fields
 * @returns {Promise<object>} AddShowResult {show, sonarrSeriesCreated, radarrMovieCreated, matchedTitle, matchedTvdbId, matchedTmdbId}
 */
export async function addShowWithArr(input) {
  const data = await gql(`
    mutation AddShowWithArr($input: AddShowWithArrInput!) {
      addShowWithArr(input: $input) {
        show {
          id displayTitle status score mediaShape trackingSpace tracked
          posterUrl
          externalIds(first: 20) { edges { node { service externalId url } } }
        }
        sonarrSeriesCreated radarrMovieCreated
        matchedTitle matchedTvdbId matchedTmdbId
      }
    }
  `, { input });
  return data.addShowWithArr;
}

/**
 * Add a show directly (no arr interaction).
 * Used for COMPLETED/DROPPED where arr is not wanted.
 * @param {object} input - AddShowInput fields
 * @returns {Promise<object>} Show node
 */
export async function addShow(input) {
  const data = await gql(`
    mutation AddShow($input: AddShowInput!) {
      addShow(input: $input) {
        id displayTitle status score mediaShape trackingSpace tracked
        posterUrl
        externalIds(first: 20) { edges { node { service externalId url } } }
      }
    }
  `, { input });
  return data.addShow;
}

/**
 * Skip a show from browse — lightweight tombstone (tracked=0, status=SKIPPED).
 * @param {object} input - AddShowInput
 * @returns {Promise<object>} the skipped Show
 */
export async function skipShow(input) {
  const data = await gql(`
    mutation SkipShow($input: AddShowInput!) {
      skipShow(input: $input) {
        id displayTitle status score mediaShape trackingSpace tracked
        posterUrl
      }
    }
  `, { input });
  return data.skipShow;
}

/**
 * Soft-delete a show (sets tracked=0, unmonitors in arr).
 * @param {string} showId
 * @returns {Promise<object>} the soft-deleted Show
 */
export async function softDeleteShow(showId) {
  const data = await gql(`
    mutation SoftDelete($showId: ID!) {
      softDeleteShow(showId: $showId) {
        id displayTitle tracked
      }
    }
  `, { showId });
  return data.softDeleteShow;
}

/**
 * Re-run on-demand metadata fetch for a show (retry after failure).
 * @param {string} showId
 * @returns {Promise<object>} refreshed Show
 */
export async function refreshShowMetadata(showId) {
  const data = await gql(`
    mutation RefreshMeta($showId: ID!) {
      refreshShowMetadata(showId: $showId) {
        id displayTitle posterUrl bannerUrl metadataLastRefreshedAt
        externalIds { edges { node { service externalId url } } }
      }
    }
  `, { showId });
  return data.refreshShowMetadata;
}

/**
 * The show page's refresh button: metadata, then TVmaze (TV) or AniDB + Syoboi (anime) for this
 * one show, then every schedule listed. Resolves to { steps: [{name, ok, detail}], candidates }.
 */
export async function refreshShowData(showId) {
  const data = await gql(`
    mutation RefreshShowData($showId: ID!) {
      refreshShowData(showId: $showId) {
        candidates
        steps { name ok detail }
      }
    }
  `, { showId });
  return data.refreshShowData;
}

/** Make a level that holds an AniList entry a PART of TVDB season N of its show (R1.10). */
export async function makeSeasonPart(seasonId, parentSeasonNumber) {
  const data = await gql(`
    mutation MakeSeasonPart($seasonId: ID!, $parentSeasonNumber: Int!) {
      makeSeasonPart(seasonId: $seasonId, parentSeasonNumber: $parentSeasonNumber) { id }
    }
  `, { seasonId, parentSeasonNumber });
  return data.makeSeasonPart;
}

const AIR_SCHEDULES_FIELDS = `
  seasonId seasonNumber partNumber episodeCount currentSource chosenSource chosenChannel
  options {
    source channel label episodeCount firstAirDateUtc lastAirDateUtc dateOnly inUse chosen
    episodes { episodeId season episode airDateUtc currentAirDateUtc }
  }
`;

/** Every known schedule per season of a show (one option per source, per station for Syoboi). */
export async function fetchAirSchedules(showId) {
  const data = await gql(`
    query AirSchedules($showId: ID!) { airSchedules(showId: $showId) { ${AIR_SCHEDULES_FIELDS} } }
  `, { showId });
  return data.airSchedules;
}

/** Make a season follow one source's schedule (channel = Syoboi station id, '' otherwise). */
export async function setSeasonAirSchedule(seasonId, source, channel = '') {
  const data = await gql(`
    mutation SetAirSchedule($seasonId: ID!, $source: String!, $channel: String) {
      setSeasonAirSchedule(seasonId: $seasonId, source: $source, channel: $channel) {
        ${AIR_SCHEDULES_FIELDS}
      }
    }
  `, { seasonId, source, channel });
  return data.setSeasonAirSchedule;
}

/** Stop following a chosen schedule (dates stay; the automatic rule resumes). */
export async function clearSeasonAirSchedule(seasonId) {
  const data = await gql(`
    mutation ClearAirSchedule($seasonId: ID!) {
      clearSeasonAirSchedule(seasonId: $seasonId) { ${AIR_SCHEDULES_FIELDS} }
    }
  `, { seasonId });
  return data.clearSeasonAirSchedule;
}

/**
 * Correct a wrong TVDB/TMDB external ID: validates, deletes old arr entry,
 * adds correct one, updates LCARS link.
 */
export async function amendShowArrLink(showId, service, newExternalId, deleteFiles = false) {
  const data = await gql(`
    mutation AmendArr($showId: ID!, $service: String!, $newExternalId: String!, $deleteFiles: Boolean) {
      amendShowArrLink(showId: $showId, service: $service, newExternalId: $newExternalId, deleteFiles: $deleteFiles) {
        success oldExternalId newExternalId resolvedTitle arrDeleted arrAdded message
      }
    }
  `, { showId, service, newExternalId, deleteFiles });
  return data.amendShowArrLink;
}

/**
 * Set or clear the display title override.
 * @param {string} showId
 * @param {string|null} title - null clears the override
 */
export async function setDisplayTitle(showId, title) {
  const data = await gql(`
    mutation SetDisplayTitle($showId: ID!, $title: String) {
      setDisplayTitle(showId: $showId, title: $title) {
        id displayTitle displayTitleOverride
      }
    }
  `, { showId, title });
  return data.setDisplayTitle;
}

/**
 * Batch-check an array of search candidates against LCARS's
 * showByExternalId query, using aliased fields to send one request.
 * Returns a Map of candidate index → { showId, displayTitle } for
 * candidates that are already tracked.
 *
 * @param {Array<{tvdbId?: number, tmdbId?: number}>} candidates
 * @returns {Promise<Map<number, {showId: string, displayTitle: string}>>}
 */
export async function batchCheckTracked(candidates) {
  const parts = [];
  const mapping = []; // [{idx, alias}]

  candidates.forEach((c, i) => {
    if (c.tvdbId) {
      const alias = `t${i}`;
      parts.push(`${alias}: showByExternalId(service: "tvdb", externalId: "${c.tvdbId}") { id displayTitle }`);
      mapping.push({ idx: i, alias });
    } else if (c.tmdbId) {
      const alias = `m${i}`;
      parts.push(`${alias}: showByExternalId(service: "tmdb", externalId: "${c.tmdbId}") { id displayTitle }`);
      mapping.push({ idx: i, alias });
    }
  });

  if (!parts.length) return new Map();

  const data = await gql(`query CheckTracked { ${parts.join('\n')} }`);
  const result = new Map();

  for (const { idx, alias } of mapping) {
    const show = data[alias];
    if (show) {
      result.set(idx, { showId: show.id, displayTitle: show.displayTitle });
    }
  }

  return result;
}

/* ── Seasonal browse ───────────────────────────────────── */

/**
 * Browse AniList's seasonal anime catalog, cross-referenced against LCARS.
 * @param {string} season - AnimeSeason enum: WINTER, SPRING, SUMMER, FALL
 * @param {number} year
 * @param {number} [page=1]
 * @returns {Promise<object>} SeasonalBrowseResult
 */
export async function browseTmdb(year, month, mediaType = 'ALL', page = 1) {
  const data = await gql(`
    query BrowseTmdb($year: Int!, $month: Int!, $mediaType: String, $page: Int) {
      browseTmdb(year: $year, month: $month, mediaType: $mediaType, page: $page) {
        items {
          tmdbId mediaType title originalTitle
          overview posterUrl backdropUrl
          firstAirDate releaseDate
          popularity voteAverage genreIds
          lcarsShowId lcarsStatus
        }
        currentPage totalPages totalResults hasNextPage
      }
    }
  `, { year, month, mediaType, page });
  return data.browseTmdb;
}

/** Puts an AniList/MAL entry where the user said (kind: season | part | special | wait). */
export async function placeSeason(vars) {
  const data = await gql(`
    mutation PlaceSeason($showId: ID, $kind: String!, $seasonNumber: Int, $anilistId: Int, $malId: Int,
        $title: String, $waitingSeasonId: ID, $status: ShowStatus, $confirmed: Boolean) {
      placeSeason(showId: $showId, kind: $kind, seasonNumber: $seasonNumber, anilistId: $anilistId, malId: $malId,
        title: $title, waitingSeasonId: $waitingSeasonId, status: $status, confirmed: $confirmed) {
        id status show { id displayTitle }
      }
    }`, vars);
  return data.placeSeason;
}

/** What each waiting season seems to continue. Asks AniList, so it is loaded after the list itself. */
export async function fetchWaitingSeasons() {
  return (await gql(`{ waitingSeasons { seasonId title
    place { showId showTitle kind season why moves followsStatus stoppedStatus } } }`)).waitingSeasons;
}

export async function fetchTvdbPreview(seasonId, tvdbId, seasonNumber) {
  return (await gql(`query($s: ID!, $t: Int!, $n: Int) {
    tvdbPreview(seasonId: $s, tvdbId: $t, seasonNumber: $n) { title effect ok } }`,
  { s: seasonId, t: tvdbId, n: seasonNumber })).tvdbPreview;
}

const BROWSE_ITEM = `
          anilistId malId tvdbId imdbId tmdbId
          titleRomaji titleEnglish titleNative
          coverImageUrl description
          genres format episodes duration status
          studioNames startDate
          lcarsShowId lcarsStatus
          lcarsSeasonId lcarsSeasonStatus lcarsSeasonSource lcarsSeasonMatched
          followsShowId followsTitle followsStatus followsStopped inReview`;

/** Animation studios by name: [{ id, name }]. */
export async function searchStudios(name) {
  return (await gql('query S($n: String!) { searchStudios(name: $n) { id name } }', { n: name })).searchStudios;
}

/** What a studio made, newest first; the same items as browseSeasonalAnime. */
export async function browseStudio(id, page = 1) {
  return (await gql(`query B($id: Int!, $page: Int) { browseStudio(studioId: $id, page: $page) {
    items { ${BROWSE_ITEM} } currentPage hasNextPage source } }`, { id, page })).browseStudio;
}

export async function browseSeasonalAnime(season, year, page = 1) {
  const data = await gql(`
    query BrowseSeasonal($season: AnimeSeason!, $year: Int!, $page: Int) {
      browseSeasonalAnime(season: $season, year: $year, page: $page) {
        items {
          ${BROWSE_ITEM}
        }
        currentPage lastPage total hasNextPage source
      }
    }
  `, { season, year, page });
  return data.browseSeasonalAnime;
}
