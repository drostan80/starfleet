/**
 * Calendar page — view state, data fetching, and rendering.
 *
 * View modes: Today | 1D | 3D | Week | Month | Spotlight (spotlight.js)
 * - Today: forces anchor = current day; prev/next disabled
 * - 1D:    prev/next step by 1 day
 * - 3D:    prev/next step by 3 days
 * - Week:  prev/next step by 7 days; range is Mon–Sun of anchor week
 * - Month: prev/next step by a month; the grid is whole Mon–Sun weeks around the month
 */

import './score-ask.js?v=16';
import { getConfig, requireConfig, bootstrapConfig, rewriteHost, applyAppName } from './config.js?v=7';
import { takeWatchBack } from './unwatch.js?v=23';
import { gql, fetchEpisodesInRange, addWatchEvent, setStatus, getShowArtAssets } from './api.js?v=52';
import { openArtPicker } from './art-picker.js?v=29';
import { airEditable } from './air-edit.js?v=15';
import {
  buildStatusBtn, refreshStatusBtn,
  STATUSES_5 as STATUSES, STATUS_LABELS, STATUS_CLASS, STATUS_COLOR,
  STATUS_ICONS, STATUS_ICON_CLASS, withConfirmation,
} from './status-picker.js?v=4';
import { arrIcon, _anilistSvg, _malSvg, _mpvSvg, _jellyfinSvg, _tvdbSvg, _imdbMarkSvg, _tmdbMarkSvg, _downloadSvg, _tvmazeMarkSvg, _anidbMarkSvg, _syoboiSvg, SVC_ICONS } from './icons.js?v=18';
import { startDownload, isOnDevice, playOffline } from './downloads.js?v=7';
import { buildWatchedToggle, loadShowWatched } from './watched-toggle.js?v=1';
import {
  registerHelpers, buildCardV2, buildBannerRow, buildBannerGroup, buildBannerTile, patchBannerRows,
  markSeasonEnds, detailsOpen, setBannerImage, bannerFor,
} from './cards-v2.js?v=26';
import { createSpotlight } from './spotlight.js?v=16';

/* ── Constants ────────────────────────────────────────────── */

const DAY_NAMES  = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
const DAY_NAMES_FULL = ['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
const MONTH_NAMES_FULL = ['January','February','March','April','May','June','July','August','September','October','November','December'];
const MON_NAMES  = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
/* Status constants imported from status-picker.js */

/** Refresh interval when WebSocket subscriptions are unavailable (ms). */
const POLL_INTERVAL_MS = 10_000;
const REDRAW_MS = 5 * 60_000; // an unchanged calendar is drawn again this often

const STATUS_FILTER_KEY = 'starfleet_status_filter';
const TMDB_IMAGE_BASE   = 'https://image.tmdb.org/t/p/w300';
const TMDB_BACKDROP_BASE = 'https://image.tmdb.org/t/p/w780';

/* ── TMDB poster cache ────────────────────────────────────── */

/** showId → poster URL string (or null if fetch failed / no result) */
const posterCache = new Map();
/** showId → backdrop/banner URL string (or null if unavailable) */
const backdropCache = new Map();

/**
 * Sequential TMDB request queue — prevents 429 rate-limit errors when many
 * shows need posters simultaneously. Each call waits 220ms before firing,
 * keeping throughput well under TMDB's 40 req/10s limit.
 */
let _tmdbChain = Promise.resolve();
const TMDB_INTERVAL_MS = 220;

/**
 * Fetch a TMDB poster URL for a show that has no posterUrl.
 * Updates posterCache and patches any rendered card art elements in the DOM.
 * Requests are queued and spaced to avoid rate-limiting.
 */
export function fetchTmdbPoster(show, apiKey) {
  if (posterCache.has(show.id)) return;
  posterCache.set(show.id, null); // mark as in-flight / prevent duplicate fetches

  if (!apiKey) return;

  // Chain onto the sequential queue with a fixed delay between requests
  _tmdbChain = _tmdbChain
    .then(() => new Promise(r => setTimeout(r, TMDB_INTERVAL_MS)))
    .then(() => _doTmdbFetch(show, apiKey));
}

async function _doTmdbFetch(show, apiKey) {
  // Skip if the result is already known (e.g. from a cache hit on a re-render)
  if (posterCache.get(show.id) !== null) return;

  const extIds = (show.externalIds?.edges ?? []).map(e => e.node);
  const tmdbExt = extIds.find(n => n.service === 'tmdb');
  const tvdbExt = extIds.find(n => n.service === 'tvdb');

  // TMDB supports two auth formats:
  //   v3 API key (short alphanumeric) → ?api_key=...
  //   Read Access Token (long JWT eyJ...) → Authorization: Bearer ...
  const isJwt = apiKey.startsWith('eyJ');
  const tmdbHeaders = isJwt ? { Authorization: `Bearer ${apiKey}` } : {};

  const tmdbFetch = (path, extraParams = {}) => {
    const params = new URLSearchParams(extraParams);
    if (!isJwt) params.set('api_key', apiKey);
    return fetch(`https://api.themoviedb.org/3${path}?${params}`, { headers: tmdbHeaders });
  };

  try {
    let posterPath = null;
    let backdropPath = null;

    if (tmdbExt) {
      // Direct TMDB lookup — movies use /movie/, series use /tv/
      const type = show.mediaShape === 'MOVIE' ? 'movie' : 'tv';
      const res = await tmdbFetch(`/${type}/${tmdbExt.externalId}`, {});
      if (res.ok) {
        const data = await res.json();
        posterPath = data.poster_path ?? null;
        backdropPath = data.backdrop_path ?? null;
      }
    }

    if (!posterPath && tvdbExt) {
      // Sonarr shows have TVDB IDs but no TMDB IDs in LCARS.
      // TMDB's /find endpoint cross-references external IDs.
      const res = await tmdbFetch(`/find/${tvdbExt.externalId}`, { external_source: 'tvdb_id' });
      if (res.ok) {
        const data = await res.json();
        const results = show.mediaShape === 'MOVIE'
          ? (data.movie_results ?? [])
          : (data.tv_results ?? []);
        posterPath = results[0]?.poster_path ?? null;
        backdropPath = results[0]?.backdrop_path ?? null;
      }
    }

    if (!posterPath) {
      // ID lookups found nothing — fall back to a TMDB title search.
      const type = show.mediaShape === 'MOVIE' ? 'movie' : 'tv';
      const res = await tmdbFetch(`/search/${type}`, { query: show.displayTitle, page: 1 });
      if (res.ok) {
        const data = await res.json();
        posterPath = data.results?.[0]?.poster_path ?? null;
        if (!backdropPath) backdropPath = data.results?.[0]?.backdrop_path ?? null;
      }
    }

    if (posterPath) {
      const url = TMDB_IMAGE_BASE + posterPath;
      posterCache.set(show.id, url);

      // Patch all rendered art divs for this show
      document.querySelectorAll(`.card-art[data-show-id="${show.id}"]`).forEach(art => {
        if (!art.querySelector('img')) {
          const img = document.createElement('img');
          img.src = url;
          img.alt = show.displayTitle;
          art.prepend(img);
        }
      });
      // Also patch planner-cover elements (img-based)
      document.querySelectorAll(`.planner-cover[data-show-id="${show.id}"]`).forEach(c => {
        if (!c.querySelector('img')) {
          const img = document.createElement('img');
          img.src = url;
          img.alt = show.displayTitle;
          c.appendChild(img);
        }
      });
    }

    // Cache backdrop and patch planner bodies missing a banner
    if (backdropPath) {
      const bdUrl = TMDB_BACKDROP_BASE + backdropPath;
      backdropCache.set(show.id, bdUrl);
      _patchPlannerBanners(show.id, bdUrl);
    }
  } catch {
    // Network error — leave null in cache, no retry this session
  }
}

/** Patch planner body elements that have no banner with a TMDB backdrop. */
function _patchPlannerBanners(showId, bdUrl) {
  patchBannerRows(showId, bdUrl);
  document.querySelectorAll(`.planner-body[data-show-id="${showId}"]:not(.has-banner)`).forEach(body => {
    body.classList.add('has-banner');
    body.style.setProperty('--banner-url', `url(${bdUrl})`);
  });
}

/**
 * Fetch a TMDB backdrop for a specific show (triggered by the art fetch button).
 * If already cached, patches immediately; otherwise queues behind the TMDB chain.
 */
function fetchTmdbBackdrop(show, apiKey) {
  // Already have a backdrop? Patch immediately.
  const cached = backdropCache.get(show.id);
  if (cached) { _patchPlannerBanners(show.id, cached); return; }

  // If a poster fetch is already queued it will capture the backdrop too.
  // But if the show already has a poster (from LCARS), no poster fetch was ever triggered,
  // so we need a dedicated backdrop-only fetch.
  if (posterCache.has(show.id) && posterCache.get(show.id) !== null) {
    // Poster is known — we need a backdrop-only TMDB call
    if (backdropCache.has(show.id)) return; // already tried
    backdropCache.set(show.id, null); // mark in-flight
    _tmdbChain = _tmdbChain
      .then(() => new Promise(r => setTimeout(r, TMDB_INTERVAL_MS)))
      .then(() => _doTmdbBackdropFetch(show, apiKey));
  } else {
    // No poster yet either — a full fetch will capture both
    fetchTmdbPoster(show, apiKey);
  }
}

/** Backdrop-only TMDB fetch for shows that already have a poster. */
async function _doTmdbBackdropFetch(show, apiKey) {
  if (backdropCache.get(show.id) !== null) return;

  const extIds = (show.externalIds?.edges ?? []).map(e => e.node);
  const tmdbExt = extIds.find(n => n.service === 'tmdb');
  const tvdbExt = extIds.find(n => n.service === 'tvdb');

  const isJwt = apiKey.startsWith('eyJ');
  const tmdbHeaders = isJwt ? { Authorization: `Bearer ${apiKey}` } : {};
  const tmdbFetch = (path, extraParams = {}) => {
    const params = new URLSearchParams(extraParams);
    if (!isJwt) params.set('api_key', apiKey);
    return fetch(`https://api.themoviedb.org/3${path}?${params}`, { headers: tmdbHeaders });
  };

  try {
    let backdropPath = null;

    if (tmdbExt) {
      const type = show.mediaShape === 'MOVIE' ? 'movie' : 'tv';
      const res = await tmdbFetch(`/${type}/${tmdbExt.externalId}`, {});
      if (res.ok) backdropPath = (await res.json()).backdrop_path ?? null;
    }

    if (!backdropPath && tvdbExt) {
      const res = await tmdbFetch(`/find/${tvdbExt.externalId}`, { external_source: 'tvdb_id' });
      if (res.ok) {
        const data = await res.json();
        const results = show.mediaShape === 'MOVIE' ? (data.movie_results ?? []) : (data.tv_results ?? []);
        backdropPath = results[0]?.backdrop_path ?? null;
      }
    }

    if (!backdropPath) {
      const type = show.mediaShape === 'MOVIE' ? 'movie' : 'tv';
      const res = await tmdbFetch(`/search/${type}`, { query: show.displayTitle, page: 1 });
      if (res.ok) backdropPath = (await res.json()).results?.[0]?.backdrop_path ?? null;
    }

    if (!backdropPath) return;

    const bdUrl = TMDB_BACKDROP_BASE + backdropPath;
    backdropCache.set(show.id, bdUrl);
    _patchPlannerBanners(show.id, bdUrl);
  } catch {
    // Network error — no retry
  }
}

/* ── View state ───────────────────────────────────────────── */

let state = {
  mode: 'month',    // 'today' | '1d' | '3d' | 'week' | 'month' | 'spotlight'
  layout: 'rows',   // 'rows' | 'planner'
  anchor: new Date(), // local-time reference day (time portion ignored)
};

/** The view last picked (Today, 1D, 3D, Week, Month, Spotlight) is the one the calendar opens on (per device). */
const MODE_KEY = 'starfleet_calendar_mode';
try {
  const saved = localStorage.getItem(MODE_KEY);
  if (['today', '1d', '3d', 'week', 'month', 'spotlight'].includes(saved)) state.mode = saved;
} catch {}
if (state.mode === 'week') state.anchor = isoWeekMon(new Date());

const LAYOUT_KEY = 'starfleet_calendar_layout';

/** The 3D and week planners show posters or banners, each remembering its own choice (per device). */
const PLANNER_ART_KEY = 'starfleet_planner_art';
const plannerArt = { '3d': 'banners', week: 'posters' };
try {
  const saved = JSON.parse(localStorage.getItem(PLANNER_ART_KEY)) || {};
  for (const mode of Object.keys(plannerArt)) {
    if (['posters', 'banners'].includes(saved[mode])) plannerArt[mode] = saved[mode];
  }
} catch {}

/* ── Status filter state ─────────────────────────────────── */

/** Set of status values currently visible. Persisted in localStorage. */
let activeStatuses = loadStatusFilter();

/** Whether season-0 specials are shown regardless of status (otherwise only those whose own
 *  season level is marked WATCHING). Persisted in localStorage. */
const SHOW_SPECIALS_KEY = 'starfleet_show_specials';
let _showSpecials = (() => { try { return localStorage.getItem(SHOW_SPECIALS_KEY) === '1'; } catch { return false; } })();

/** Whether watched episodes are visible. Persisted in localStorage. */
let _showWatched = loadShowWatched();

function loadStatusFilter() {
  try {
    const stored = localStorage.getItem(STATUS_FILTER_KEY);
    if (stored) {
      const parsed = JSON.parse(stored);
      if (Array.isArray(parsed)) return new Set(parsed);
    }
  } catch {}
  return new Set(STATUSES.filter(s => s !== 'DROPPED')); // default: all on except Dropped
}

function saveStatusFilter() {
  try {
    localStorage.setItem(STATUS_FILTER_KEY, JSON.stringify([...activeStatuses]));
  } catch {}
}

function toggleStatus(status) {
  if (activeStatuses.has(status)) {
    activeStatuses.delete(status);
  } else {
    activeStatuses.add(status);
  }
  saveStatusFilter();

  // Update pill appearance
  document.querySelectorAll('.sf-pill[data-status]').forEach(pill => {
    pill.classList.toggle('active', activeStatuses.has(pill.dataset.status));
  });

  // Re-render without refetching (filter is client-side)
  renderEpisodes(lastFetchedEpisodes, getConfig());
}

/** Episodes from the last successful fetch — kept so status filter can
 *  re-render without hitting the network. */
let lastFetchedEpisodes = [];

/** Normalize anchor to midnight local time. */
function dayOf(d) {
  const r = new Date(d);
  r.setHours(0, 0, 0, 0);
  return r;
}

function addDays(d, n) {
  const r = new Date(d);
  r.setDate(r.getDate() + n);
  return r;
}

/** Monday of the ISO week containing d. */
function isoWeekMon(d) {
  const r = dayOf(d);
  r.setDate(r.getDate() - (r.getDay() + 6) % 7);
  return r;
}

/**
 * Compute UTC ISO start and end strings for the current view state.
 * Returns a half-open interval [start, end) in UTC ISO format.
 */
function computeRange() {
  const anchor = dayOf(state.anchor);

  let startLocal, endLocal;
  switch (state.mode) {
    case 'today':
    case '1d':
      startLocal = anchor;
      endLocal   = addDays(anchor, 1);
      break;
    case '3d':
      startLocal = anchor;
      endLocal   = addDays(anchor, 3);
      break;
    case 'week':
      startLocal = anchor;
      endLocal   = addDays(anchor, 7);
      break;
    case 'month': {
      // whole Monday–Sunday weeks covering the anchor's month
      const first = new Date(anchor.getFullYear(), anchor.getMonth(), 1);
      const last  = new Date(anchor.getFullYear(), anchor.getMonth() + 1, 0);
      startLocal = isoWeekMon(first);
      endLocal   = addDays(isoWeekMon(last), 7);
      break;
    }
  }

  return {
    start: startLocal.toISOString(),
    end:   endLocal.toISOString(),
    startLocal,
    endLocal,
  };
}

/* ── Date formatting ─────────────────────────────────────── */

/** "22 Oct" — the year only when it is not the current one. */
function fmtShortDate(d) {
  const y = d.getFullYear() === new Date().getFullYear() ? '' : ` ${d.getFullYear()}`;
  return `${d.getDate()} ${MON_NAMES[d.getMonth()]}${y}`;
}

function fmtDayName(d) {
  return DAY_NAMES[d.getDay()];
}

/** Format for the date-range label in the controls bar. */
function fmtRangeLabel(startLocal, endLocal) {
  if (state.mode === 'month') {
    const y = state.anchor.getFullYear() === new Date().getFullYear() ? '' : ` ${state.anchor.getFullYear()}`;
    return `${MONTH_NAMES_FULL[state.anchor.getMonth()]}${y}`;
  }
  // endLocal is exclusive — the last visible day is endLocal - 1 day
  const lastDay = addDays(endLocal, -1);
  if (startLocal.toDateString() === lastDay.toDateString()) {
    // single day
    const isToday = startLocal.toDateString() === dayOf(new Date()).toDateString();
    if (isToday && state.mode === 'today') {
      return `Today · ${fmtShortDate(startLocal)}`;
    }
    return `${fmtDayName(startLocal)} ${fmtShortDate(startLocal)}`;
  }
  // "Thu 22 — Sat 24 Oct"; the month on both ends only when they differ (year only when not this year)
  if (startLocal.getMonth() === lastDay.getMonth() && startLocal.getFullYear() === lastDay.getFullYear()) {
    return `${fmtDayName(startLocal)} ${startLocal.getDate()} — ${fmtDayName(lastDay)} ${fmtShortDate(lastDay)}`;
  }
  return `${fmtDayName(startLocal)} ${fmtShortDate(startLocal)} — ${fmtDayName(lastDay)} ${fmtShortDate(lastDay)}`;
}

/** Format air time for display (e.g. "17:00 JST"). */
export function fmtAirTime(isoUtc) {
  if (!isoUtc) return '—';
  const d = new Date(isoUtc);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    + ' ' + (Intl.DateTimeFormat().resolvedOptions().timeZone?.split('/').pop()?.replace('_', ' ') || '');
}

/** R1.0e: a date-only episode is a calendar day (airLocalDate), not an instant. */
export function isDateOnly(ep) {
  return ep.airPrecision === 'DATE' && !!ep.airLocalDate;
}

/** When the episode counts as aired: its air time, or the end of its local day (date-only). */
export function airedAtMs(ep) {
  const iso = ep.airedAt || ep.airDateUtc;
  return iso ? new Date(iso).getTime() : null;
}

export function hasAired(ep) {
  const t = airedAtMs(ep);
  return t !== null && t <= Date.now();
}

/**
 * The calendar's change icons next to an air time: "!" when a source the season does not follow
 * moved its schedule by more than two hours, "?" when the schedule the season follows did.
 * Returns a span (or null) with the details in the tooltip.
 */
export function airChangeBadge(ep) {
  const change = ep.airChange || {}, byHand = ep.airDateSource === 'MANUAL';
  if (!byHand && !change.other && !change.chosen) return null;
  const wrap = document.createElement('span');
  wrap.className = 'air-change';
  const fmt = (iso) => new Date(iso).toLocaleString([], {
    weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
  });
  const lines = (change.details || []).map((d) =>
    `${d.followed ? 'Followed schedule' : 'Another source'} — ${d.label}: `
    + `${fmt(d.previousAirDateUtc)} → ${fmt(d.currentAirDateUtc)} (${d.hours.toFixed(1)} h)`);
  if (byHand) {
    lines.unshift('Air date set by hand: no source changes it');
    const m = document.createElement('span');
    m.className = 'air-change-manual';
    m.textContent = '✎';
    wrap.appendChild(m);
  }
  wrap.title = lines.join('\n');
  if (change.chosen) {
    const q = document.createElement('span');
    q.className = 'air-change-chosen';
    q.textContent = '?';
    wrap.appendChild(q);
  }
  if (change.other) {
    const b = document.createElement('span');
    b.className = 'air-change-other';
    b.textContent = '!';
    wrap.appendChild(b);
  }
  return wrap;
}

/** Episode badge string: S01E08 or absolute ep number fallback. */
export function fmtEpBadge(ep) {
  if (ep.season != null && ep.episode != null) {
    const s = String(ep.season).padStart(2, '0');
    const e = String(ep.episode).padStart(2, '0');
    return `S${s}E${e}`;
  }
  // R1.0a: 5000+ is a placeholder (no air date yet) — shown as x.
  if (ep.absoluteNumber != null) return ep.absoluteNumber >= 5000 ? '#x' : `#${ep.absoluteNumber}`;
  return '—';
}

/* ── Availability classification ─────────────────────────── */

/**
 * Returns 'ready' | 'downloading' | 'airing' | 'missing' | 'future' based
 * on availability.
 * - ready:       file imported and available
 * - downloading: Sonarr/Radarr has it queued or actively downloading
 * - airing:      broadcast window is open right now (client-only overlay —
 *                not a server-side status; see episodeAiringWindow below)
 * - missing:     aired but UNAVAILABLE and not downloading (nothing in the queue)
 * - future:      has not aired yet
 */
export function availState(ep) {
  const isMovie = ep.show.mediaShape === 'MOVIE';
  const status  = isMovie ? ep.availableViaRadarr : ep.availableViaSonarr;

  if (status === 'AVAILABLE')   return 'ready';
  if (status === 'DOWNLOADING') return 'downloading';

  // UNAVAILABLE — distinguish airing-now vs aired (missing) vs future
  if (!ep.airDateUtc) return 'future';
  if (isEpisodeAiringNow(ep)) return 'airing';
  return hasAired(ep) ? 'missing' : 'future';
}

/**
 * True when `now` falls inside the episode's broadcast window: airDateUtc
 * through airDateUtc + runtime. Computed client-side (not a server field)
 * so the window is evaluated against the viewer's own clock at render
 * time, not baked into a cached response as a moving target. Runtime
 * falls back show.durationMinutes when the episode has no override, and
 * to a conservative default when neither is known — an unknown runtime
 * shouldn't silently suppress the indicator for the whole broadcast day.
 */
// Found by testing (user, 2026-09-20): 24 was too short to be useful in
// practice — an episode with no stored runtime (common; TVDB/TMDB don't
// always have it) would show "airing" for barely 24 minutes total, easy
// to miss entirely by the time anyone checks the calendar. 60 covers the
// common TV-drama case exactly and anime (usually ~24min real runtime)
// only slightly over — better to overshoot than suppress the indicator.
const DEFAULT_RUNTIME_MINUTES = 60;

export function isEpisodeAiringNow(ep) {
  if (!ep.airDateUtc || isDateOnly(ep)) return false;  // a day has no broadcast window
  const start = new Date(ep.airDateUtc);
  // `||`, not `??`: found live (user, 2026-09-20) that Sonarr stores a
  // real 0 for an unknown episode runtime, not null — `0 ?? X` evaluates
  // to 0, not X, so the nullish-coalescing chain never actually fell
  // through to the default and the "airing" window was zero-width,
  // closing the instant it opened. No real episode has a genuine
  // 0-minute runtime, so treating a falsy value as "unknown" here is safe.
  const runtime = ep.runtimeMinutes || ep.show?.durationMinutes || DEFAULT_RUNTIME_MINUTES;
  const end = new Date(start.getTime() + runtime * 60000);
  const now = new Date();
  return now >= start && now < end;
}

/* ── Service strip helpers ───────────────────────────────── */


const SVC_DEFS = [
  { key: 'anilist', cls: 'svc-al',     title: 'AniList', rewrite: false, svg: _anilistSvg },
  { key: 'mal',     cls: 'svc-mal',    title: 'MAL',     rewrite: false, svg: _malSvg },
  { key: 'tvdb',    cls: 'svc-tvdb',   title: 'TVDB',    rewrite: false, svg: _tvdbSvg },
  { key: 'imdb',    cls: 'svc-imdb',   title: 'IMDb',    rewrite: false, svg: _imdbMarkSvg },
  { key: 'tmdb',    cls: 'svc-tmdb',   title: 'TMDB',    rewrite: false, svg: _tmdbMarkSvg },
  { key: 'anidb',   cls: 'svc-anidb',  title: 'AniDB',   rewrite: false, svg: _anidbMarkSvg },
  { key: 'syoboi',  cls: 'svc-syoboi', title: 'Syoboi',  rewrite: false, svg: _syoboiSvg },
  { key: 'tvmaze',  cls: 'svc-tvmaze', title: 'TVmaze',  rewrite: false, svg: _tvmazeMarkSvg },
  { key: 'sonarr',  cls: 'svc-sonarr', title: 'Sonarr',  rewrite: true,  svg: arrIcon('#00C8FF') },
  { key: 'radarr',  cls: 'svc-radarr', title: 'Radarr',  rewrite: true,  svg: arrIcon('#FFC230') },
];

/* ── mpv launcher ────────────────────────────────────────── */

/**
 * Build the {showId, season, episode} context launchMpv needs to report
 * watched status — null when the episode has no show id (shouldn't
 * happen for a calendar/planner ep, but keeps this call-site-safe).
 * Movies carry season/episode as null; addWatchEvent already treats
 * both as optional.
 */
export function episodeCtx(ep) {
  const showId = ep?.show?.id;
  if (!showId) return null;
  return {
    showId,
    season: ep.season ?? null,
    episode: ep.episode ?? null,
    episodeId: ep.id,
    watched: ep.state === 'WATCHED',
  };
}

/**
 * Launch a file in mpv via the local helper daemon.
 * filePath: server-side path (/data/media/…)
 * cfg: config object
 * ctx: optional {showId, season, episode} (episodeCtx(ep)) — when
 * present, the helper watches playback and reports watched status
 * (>=90% viewed, mirrors the Android VLC client's own threshold) back
 * to LCARS on its own, no client-side polling needed.
 */
export async function launchMpv(filePath, cfg, ctx = null) {
  if (!filePath) {
    showBanner('No file available for this episode', 'error');
    return;
  }

  // A1 step 20 — on Android, VlcPlugin streams straight from /files/ via a
  // native Intent; there's no mpv-helper daemon on a phone. Title is just
  // the release-group filename — cosmetic (VLC's title bar), not worth
  // threading a real title through every launchMpv() call site for.
  //
  // A4 step 37 — addWatchEvent is reported natively (VlcPlugin's own
  // onActivityResult), not from here: passing episodeId/showId/season/
  // episode through lets it do that without a second round trip back into
  // JS. Do NOT also call addWatchEvent here — that would double-report
  // the same viewing.
  if (window.Capacitor?.isNativePlatform?.()) {
    // Stored on this device (user 2026-11-11): play the local copy, offline; playOffline() fires
    // the same delayed refresh as below.
    if (ctx?.episodeId && isOnDevice(ctx.episodeId)) {
      try {
        if (await playOffline(ctx.episodeId, filePath.split('/').pop())) return;
      } catch { /* local file gone: stream it instead */ }
    }
    try {
      await window.Capacitor.Plugins.Vlc.play({
        path: filePath,
        title: filePath.split('/').pop(),
        episodeId: ctx?.episodeId,
        showId: ctx?.showId,
        season: ctx?.season,
        episode: ctx?.episode,
        // Found live (user, 2026-09-20): VLC's own resume-last-position
        // feature is great for continuing an in-progress episode, but it
        // means a re-watch of an already-watched episode starts (and
        // often instantly ends) right near the end, with no time to even
        // seek back — nowhere sensible to resume FROM once it's done.
        // Force from-start only for a deliberate re-watch; leave resume
        // alone for anything not yet marked watched.
        fromStart: ctx?.watched === true,
      });
      // 2026-09-20 (user request): native play() resolves as soon as VLC
      // returns control — well before the background addWatchEvent
      // network call (fired off separately and non-blocking, see
      // VlcPlugin.kt's reportWatched) has had a chance to complete.
      // Refreshing the page immediately would often still show the
      // stale pre-watch state; a short delay here (owned by launchMpv,
      // not by every caller) gives that call room to land first. Pages
      // that care listen for this event rather than polling.
      setTimeout(() => {
        window.dispatchEvent(new CustomEvent('starfleet:refresh-after-watch'));
      }, 2000);
    } catch (err) {
      showBanner(`VLC error: ${err.message || err}`, 'error');
    }
    return;
  }

  const helperUrl = (cfg.mpv_helper_url || 'http://localhost:19450').replace(/\/$/, '');

  // filePathSonarr/Radarr is the path inside the server container (/data/…).
  // nginx serves /data/ at /files/, so strip the /data prefix to form the URL.
  const mediaPath = filePath.startsWith('/data') ? filePath.slice('/data'.length) : filePath;
  // location.origin, not cfg.lcars_url (removed A0) — the mpv helper runs on
  // a different machine and needs an absolute URL.
  // Percent-encode each segment: filenames carry spaces, {}, [] and () which
  // mpv 0.42's URL parser rejects raw ("URL using bad/illegal format").
  const encodedPath = mediaPath.split('/').map(encodeURIComponent).join('/');
  const mediaUrl  = `${location.origin}/files${encodedPath}`;

  const playBody = { url: mediaUrl };
  if (ctx?.showId) {
    playBody.showId   = ctx.showId;
    playBody.season   = ctx.season;
    playBody.episode  = ctx.episode;
    playBody.token    = cfg.lcars_token;
    playBody.lcarsBase = location.origin;
  }

  try {
    const res = await fetch(`${helperUrl}/play`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify(playBody),
    });
    if (!res.ok) {
      // Helper returns 502 + JSON when mpv exits immediately (bad URL, auth, …)
      const body = await res.json().catch(() => ({}));
      if (body.error === 'origin') { // the helper plays only for the addresses it was installed from
        showBanner('The mpv helper does not know this address of Starfleet: run its install command from Settings here', 'error');
        return;
      }
      if (body.error === 'mpv_failed') {
        showBanner('No mpv output — try Jellyfin', 'error');
        return;
      }
      throw new Error(`helper returned ${res.status}`);
    }
    showBanner('▶ Launching mpv…', 'info');
    setTimeout(hideBanner, 2500);
    // No starfleet:refresh-after-watch dispatch here: this fetch resolves
    // as soon as mpv-helper *launches* mpv (see the mpv_failed check
    // above — that's the only signal this request ever carries), not
    // when playback ends. There's no return-to-app moment to hang a
    // refresh timer on for the desktop path the way there is for native
    // VLC below, where Vlc.play() itself doesn't resolve until VLC exits.
  } catch (err) {
    const isNetErr = err instanceof TypeError;
    showBanner(
      isNetErr
        ? 'The mpv helper is not running on this computer: see Settings, mpv Helper'
        : `mpv error: ${err.message}`,
      'error',
    );
  }
}

/**
 * Build the left service strip element for a card.
 * externalIds: array of { service, url } objects
 * malId: season-level MAL id (integer) — fallback when show has no mal externalId row
 * filePath: server-side file path (filePathSonarr or filePathRadarr), or null
 * availableLocally: bool
 * ctx: optional {showId, season, episode} (episodeCtx(ep)) for watched-status reporting
 * jellyfinUrl: where this episode is in Jellyfin (ep.jellyfinUrl), or null — a link next to mpv's
 */
export function buildSvcStrip(externalIds, malId, filePath, availableLocally, cfg, ctx = null,
                              jellyfinUrl = null) {
  const byService = {};
  for (const ei of externalIds) {
    // prefer the real link over the :add synthetic link
    if (!byService[ei.service] || ei.service.endsWith(':add') === false) {
      byService[ei.service] = ei;
    }
  }

  // MAL IDs live on the season, not the show — synthesise the link from
  // seasonEntity.malId when the show has no show-level 'mal' externalId row.
  if (!byService['mal'] && malId) {
    byService['mal'] = {
      service:    'mal',
      externalId: String(malId),
      url:        `https://myanimelist.net/anime/${malId}`,
    };
  }

  const strip = document.createElement('div');
  strip.className = 'svc-strip';

  // Only icons that lead somewhere are drawn (user 2026-10-11): no greyed-out Radarr on a TV
  // series, no anime databases on a western show, no mpv without a local file.
  for (const def of SVC_DEFS) {
    const realLink = byService[def.key];
    if (!realLink) continue;

    const a = document.createElement('a');
    a.className = `svc ${def.cls} on`;
    a.title = def.title;
    if (def.svg) {
      a.innerHTML = def.svg;
    } else {
      a.textContent = def.title.slice(0, 3).toUpperCase();
      a.style.fontSize = '8px';
      a.style.fontWeight = '700';
      a.style.lineHeight = '1';
    }

    a.href = def.rewrite ? rewriteHost(realLink.url, location.hostname) : realLink.url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    strip.appendChild(a);
  }

  // Player icon: only when the file is on disk
  if (availableLocally) {
    const playerA = document.createElement('a');
    playerA.className = 'svc svc-player on';
    playerA.title = 'Play in mpv';
    playerA.innerHTML = _mpvSvg;
    playerA.href = '#';
    playerA.addEventListener('click', async e => {
      e.preventDefault();
      playerA.style.opacity = '0.5';
      await launchMpv(filePath, cfg, ctx);
      playerA.style.opacity = '';
    });
    strip.appendChild(playerA);
  }

  // Jellyfin: the same episode, opened in Jellyfin's own web player (next to the mpv icon)
  if (jellyfinUrl) {
    const jf = document.createElement('a');
    jf.className = 'svc svc-jellyfin on';
    jf.title = 'Open in Jellyfin';
    jf.innerHTML = _jellyfinSvg;
    jf.href = rewriteHost(jellyfinUrl, location.hostname);
    jf.target = '_blank';
    jf.rel = 'noopener noreferrer';
    strip.appendChild(jf);
  }

  return strip;
}

/* ── The cover a card shows ───────────────────────────────── */

/**
 * The episode's own cover (user 2026-10-22): a special / OVA / bonus movie shows its shared cover;
 * any other episode shows its season's (selected season art → selected show art → the show's
 * column, as Season.posterUrl resolves it); the show's cover only when nothing more specific exists.
 */
export function coverFor(ep) {
  const show = ep.show;
  const byKind = { SPECIAL: show.specialPosterUrl, OVA: show.ovaPosterUrl,
                   BONUS_MOVIE: show.bonusMoviePosterUrl }[ep.kind];
  return byKind || ep.seasonEntity?.posterUrl || show.posterUrl || null;
}

/** Which cover slot a card shows — cards with the same key share a cover (a pick updates them all). */
export function artKey(ep) {
  if (ep.kind && ep.kind !== 'REGULAR'
      && { SPECIAL: ep.show.specialPosterUrl, OVA: ep.show.ovaPosterUrl,
           BONUS_MOVIE: ep.show.bonusMoviePosterUrl }[ep.kind]) {
    return `kind:${ep.show.id}:${ep.kind}`;
  }
  return ep.seasonEntity?.id ? `season:${ep.seasonEntity.id}` : `show:${ep.show.id}`;
}

/* ── Card rendering ──────────────────────────────────────── */

/** A single episode card (cards-v2.js; the Classic design was retired 2026-11-11, user). */
export function buildCard(ep, cfg) {
  return buildCardV2(ep, cfg);
}

/* ── Status icon button + radial picker ──────────────────── */

/* buildStatusBtn imported from status-picker.js — callers pass { id, currentStatus, onPick }. */

/* ── Interactions ────────────────────────────────────────── */

export async function onWatchToggle(btn, ep) {
  if (btn.classList.contains('loading')) return;
  btn.classList.add('loading');

  try {
    if (btn.dataset.state === 'WATCHED') {
      // watchEventId is pre-populated from the query (watchEvents(first:1))
      if (btn.dataset.watchEventId) {
        await takeWatchBack(btn.dataset.watchEventId);
        btn.classList.remove('watched');
        btn.dataset.state = 'UNWATCHED';
        btn.title = 'Mark as watched';
        btn.dataset.watchEventId = '';
      } else {
        // Fallback: no id stored — show error (should not normally happen)
        throw new Error('No watch event id — try refreshing the page');
      }
    } else {
      const wid = await addWatchEvent(ep.show.id, ep.season, ep.episode);
      btn.classList.add('watched');
      btn.dataset.state = 'WATCHED';
      btn.title = 'Watched — click to unmark';
      btn.dataset.watchEventId = wid;
    }
  } catch (err) {
    console.error('Watch toggle failed:', err);
    showBanner(`Watch error: ${err.message}`, 'error');
  } finally {
    btn.classList.remove('loading');
  }
}

export async function onStatusChange(wrap, showId, newStatus) {
  if (newStatus === wrap.dataset.status) return;
  try {
    await withConfirmation((confirmed) => setStatus(showId, newStatus, confirmed));

    // Update every status button for this show (multiple episodes may share it)
    document.querySelectorAll(`.status-btn-wrap[data-show-id="${showId}"]`).forEach(w => {
      refreshStatusBtn(w, newStatus);
    });

    // Dispatch custom event so show page can react (e.g. bulk-mark watched)
    wrap.dispatchEvent(new CustomEvent('status-confirmed', {
      bubbles: true, detail: { showId, status: newStatus }
    }));
  } catch (err) {
    console.error('Status change failed:', err);
    showBanner(`Status error: ${err.message}`, 'error');
  }
}

/* ── Banner ──────────────────────────────────────────────── */

export function showBanner(msg, type = 'info') {
  const banner = document.getElementById('status-banner');
  if (!banner) return;
  banner.className = `status-banner ${type}`;
  banner.textContent = msg;
  if (type === 'loading') banner.prepend(Object.assign(document.createElement('span'), { className: 'spinner' }));
}

export function hideBanner() {
  const banner = document.getElementById('status-banner');
  if (banner) banner.className = 'status-banner hidden';
}

/* ── Calendar rendering ──────────────────────────────────── */

function localDateStr(d) {
  return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
}

/** The Show filter, the Watched and Specials toggles: is this episode shown? */
function isShown(ep) {
  if (!ep.show.tracked) return false;                      // skip merged-away duplicates
  if (!activeStatuses.has(ep.seasonEntity?.status || ep.show.status)) return false;
  if (!_showWatched && ep.state === 'WATCHED') return false;
  // season 0 (specials/OVAs/bonus): hidden unless the toggle is on or the special's OWN level
  // is explicitly WATCHING (the inherited show status does not count)
  return ep.season !== 0 || _showSpecials || ep.seasonEntity?.status === 'WATCHING';
}

/**
 * Group episodes by local air date, applying tracked and status filters.
 * When `range` ({ startLocal, endLocal }) is given, every calendar day in
 * that half-open interval gets an entry (episodes: []) even if nothing
 * airs that day — so a day with nothing airing still renders as an empty
 * column/row instead of vanishing from the view.
 * Returns an array of { dateStr, localDate, episodes[] } sorted by date.
 */
function groupByDay(episodes, range) {
  const groups = {};

  if (range) {
    for (let d = new Date(range.startLocal); d < range.endLocal; d = addDays(d, 1)) {
      const dateStr = localDateStr(d);
      groups[dateStr] = { dateStr, localDate: new Date(d), episodes: [] };
    }
  }

  for (const ep of episodes) {
    if (!isShown(ep)) continue;

    // a date-only episode sits on its own local day, whatever zone the viewer is in
    const localDate = isDateOnly(ep) ? new Date(`${ep.airLocalDate}T00:00:00`)
                    : ep.airDateUtc ? new Date(ep.airDateUtc) : null;
    const dateStr   = localDate ? localDateStr(localDate) : 'unknown';

    if (!groups[dateStr]) groups[dateStr] = { dateStr, localDate, episodes: [] };
    groups[dateStr].episodes.push(ep);
  }

  return Object.values(groups).sort((a, b) => {
    if (!a.localDate) return 1;
    if (!b.localDate) return -1;
    return a.localDate - b.localDate;
  });
}

/** Render episodes into the calendar DOM (no network call). */
function renderEpisodes(episodes, cfg) {
  if (!cfg) return;
  if (state.mode === 'spotlight') { spotlight.drawList(true); return; } // it holds its own episodes
  _lastEpisodes = episodes;

  const calendar = document.getElementById('calendar');
  if (!calendar) return;
  calendar.innerHTML = '';
  calendar.classList.toggle('planner', state.layout === 'planner' && state.mode !== 'month');

  if (activeStatuses.size === 0) {
    const empty = document.createElement('div');
    empty.className = 'calendar-empty';
    empty.textContent = 'All statuses hidden — enable some in the Show filter.';
    calendar.appendChild(empty);
    return;
  }

  const dayGroups = groupByDay(episodes, computeRange());

  if (dayGroups.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'calendar-empty';
    empty.textContent = 'No episodes in this range.';
    calendar.appendChild(empty);
    return;
  }

  const todayStr  = (() => {
    const n = new Date();
    return `${n.getFullYear()}-${String(n.getMonth()+1).padStart(2,'0')}-${String(n.getDate()).padStart(2,'0')}`;
  })();

  if (state.mode === 'month') {
    renderMonth(dayGroups, todayStr, cfg);
  } else if (state.layout === 'planner') {
    renderPlanner(dayGroups, todayStr, cfg);
  } else {
    renderRows(dayGroups, todayStr, cfg);
  }
}

/* ── Show grouping (collapse 4+ episodes of the same show) ── */

const GROUP_THRESHOLD = 4;
const _expandedShows = new Set();

function groupByShow(episodes) {
  const byShow = new Map();
  for (const ep of episodes) {
    const sid = ep.show.id;
    if (!byShow.has(sid)) byShow.set(sid, { show: ep.show, episodes: [] });
    byShow.get(sid).episodes.push(ep);
  }
  return byShow;
}

function buildGroupCard(showGroup, cfg, cardBuilder) {
  const card = document.createElement('div');
  card.className = 'group-card';
  markSeasonEnds(card, showGroup.episodes);

  const artDiv = document.createElement('div');
  artDiv.className = 'group-art';
  const posterUrl = coverFor(showGroup.episodes[0]) || showGroup.show.posterUrl;
  if (posterUrl) {
    const img = document.createElement('img');
    img.src = posterUrl;
    img.alt = showGroup.show.displayTitle;
    if (cfg.tmdb_api_key) {
      img.onerror = () => { img.remove(); fetchTmdbPoster(showGroup.show, cfg.tmdb_api_key); };
    }
    artDiv.appendChild(img);
  }

  const overlay = document.createElement('div');
  overlay.className = 'group-overlay';
  const count = document.createElement('div');
  count.className = 'group-count';
  count.textContent = showGroup.episodes.length;
  overlay.appendChild(count);
  const label = document.createElement('div');
  label.className = 'group-label';
  label.textContent = 'episodes';
  overlay.appendChild(label);
  artDiv.appendChild(overlay);
  card.appendChild(artDiv);

  const footer = document.createElement('div');
  footer.className = 'group-footer';
  const title = document.createElement('div');
  title.className = 'group-title';
  title.textContent = showGroup.show.displayTitle;
  title.title = showGroup.show.displayTitle;
  footer.appendChild(title);

  const meta = document.createElement('div');
  meta.className = 'group-meta';
  const firstEp = showGroup.episodes[0];
  const lastEp = showGroup.episodes[showGroup.episodes.length - 1];
  const range = `S${String(firstEp.season ?? 0).padStart(2, '0')}E${String(firstEp.episode ?? 0).padStart(2, '0')}–E${String(lastEp.episode ?? 0).padStart(2, '0')}`;
  meta.textContent = `${range} · click to expand`;
  footer.appendChild(meta);
  card.appendChild(footer);

  card.addEventListener('click', () => {
    _expandedShows.add(showGroup.show.id);
    renderEpisodes(_lastEpisodes, cfg);
  });

  return card;
}

function buildExpandedGroup(showGroup, cfg, cardBuilder) {
  const wrapper = document.createElement('div');
  wrapper.className = 'group-expanded';

  const header = document.createElement('div');
  header.className = 'group-expanded-header';

  if (showGroup.show.posterUrl) {
    const img = document.createElement('img');
    img.src = showGroup.show.posterUrl;
    img.alt = '';
    img.onerror = () => { img.style.display = 'none'; };
    header.appendChild(img);
  }

  const info = document.createElement('div');
  info.className = 'group-expanded-info';
  const title = document.createElement('div');
  title.className = 'group-expanded-title';
  title.textContent = showGroup.show.displayTitle;
  info.appendChild(title);
  const meta = document.createElement('div');
  meta.className = 'group-expanded-meta';
  meta.textContent = `${showGroup.episodes.length} episodes`;
  info.appendChild(meta);
  header.appendChild(info);

  const collapseBtn = document.createElement('button');
  collapseBtn.className = 'group-expanded-collapse';
  collapseBtn.textContent = '▴ Collapse';
  header.appendChild(collapseBtn);

  header.addEventListener('click', () => {
    _expandedShows.delete(showGroup.show.id);
    renderEpisodes(_lastEpisodes, cfg);
  });
  wrapper.appendChild(header);

  const cardsDiv = document.createElement('div');
  cardsDiv.className = 'group-expanded-cards';
  for (const ep of showGroup.episodes) {
    cardsDiv.appendChild(cardBuilder(ep, cfg));
  }
  wrapper.appendChild(cardsDiv);

  return wrapper;
}

function appendGroupedEpisodes(container, episodes, cfg, cardBuilder, bannerGroups = false) {
  const byShow = groupByShow(episodes);
  for (const [, showGroup] of byShow) {
    const isExpanded = _expandedShows.has(showGroup.show.id);
    if (showGroup.episodes.length >= GROUP_THRESHOLD && !isExpanded) {
      container.appendChild(bannerGroups
        ? buildBannerGroup(showGroup, cfg, () => {
          _expandedShows.add(showGroup.show.id);
          renderEpisodes(_lastEpisodes, cfg);
        })
        : buildGroupCard(showGroup, cfg, cardBuilder));
    } else if (showGroup.episodes.length >= GROUP_THRESHOLD && isExpanded) {
      container.appendChild(buildExpandedGroup(showGroup, cfg, cardBuilder));
    } else {
      for (const ep of showGroup.episodes) {
        container.appendChild(cardBuilder(ep, cfg));
      }
    }
  }
}

let _lastEpisodes = [];

/** Rows layout — day header as left column, cards in right area. */
function renderRows(dayGroups, todayStr, cfg) {
  const calendar = document.getElementById('calendar');
  for (const group of dayGroups) {
    const isEmpty = group.episodes.length === 0;
    const section = document.createElement('section');
    section.className = `day-group${group.dateStr === todayStr ? ' day-today' : ''}${isEmpty ? ' day-empty' : ''}`;

    const header = document.createElement('div');
    header.className = 'day-label';
    header.innerHTML = group.localDate
      ? `<span class="day-date">${group.localDate.getDate()}</span>
         <span class="day-month">${MON_NAMES[group.localDate.getMonth()]}</span>
         <span class="day-name">${DAY_NAMES_FULL[group.localDate.getDay()]}</span>`
      : `<span class="day-name">?</span>`;
    section.appendChild(header);

    const row = document.createElement('div');
    row.className = 'card-row';

    if (isEmpty) {
      row.innerHTML = `<span class="day-empty-note">Nothing airing</span>`;
    } else {
      group.episodes.sort((a, b) => {
        if (!a.airDateUtc) return 1;
        if (!b.airDateUtc) return -1;
        return new Date(a.airDateUtc) - new Date(b.airDateUtc);
      });
      appendGroupedEpisodes(row, group.episodes, cfg, buildCard);
    }

    section.appendChild(row);
    calendar.appendChild(section);
  }
}

/** Planner layout — days as side-by-side columns. */
function renderPlanner(dayGroups, todayStr, cfg) {
  const calendar = document.getElementById('calendar');
  const container = document.createElement('div');
  container.className = 'planner-grid';
  const art = plannerArt[state.mode];  // undefined for one day: the card and its banner
  container.dataset.mode = state.mode;
  if (art) container.dataset.art = art;

  for (const group of dayGroups) {
    const isEmpty = group.episodes.length === 0;
    const col = document.createElement('div');
    col.className = `day-col${group.dateStr === todayStr ? ' day-today' : ''}${isEmpty ? ' day-empty' : ''}`;

    const header = document.createElement('div');
    header.className = 'day-col-header';
    header.innerHTML = group.localDate
      ? `${DAY_NAMES_FULL[group.localDate.getDay()].toUpperCase()} ${group.localDate.getDate()} ${MON_NAMES[group.localDate.getMonth()]}`
      : `?`;
    col.appendChild(header);

    if (isEmpty) {
      const note = document.createElement('div');
      note.className = 'day-empty-note';
      note.textContent = 'Nothing airing';
      col.appendChild(note);
    } else {
      group.episodes.sort((a, b) => {
        if (!a.airDateUtc) return 1;
        if (!b.airDateUtc) return -1;
        return new Date(a.airDateUtc) - new Date(b.airDateUtc);
      });
      const cardFn = { posters: buildCard, banners: buildBannerTile }[art] || buildBannerRow;
      appendGroupedEpisodes(col, group.episodes, cfg, cardFn, art !== 'posters');
    }

    container.appendChild(col);
  }

  calendar.appendChild(container);
}

/** Set when the Month view is opened (or Today is pressed in it): the next render scrolls this week's row to the middle. */
let _centerMonthOnToday = false;

/** Under the month: the month before and the month after, each opened at its top. */
function monthEndNav() {
  const nav = document.createElement('nav');
  nav.className = 'month-end-nav';
  nav.setAttribute('aria-label', 'Other months');
  for (const delta of [-1, 1]) {
    const to = new Date(state.anchor.getFullYear(), state.anchor.getMonth() + delta, 1);
    const year = to.getFullYear() === new Date().getFullYear() ? '' : ` ${to.getFullYear()}`;
    const name = `${MONTH_NAMES_FULL[to.getMonth()]}${year}`;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'today-btn';
    btn.textContent = delta < 0 ? `‹ ${name}` : `${name} ›`;
    btn.addEventListener('click', () => { window.scrollTo(0, 0); navigatePeriod(delta); });
    nav.appendChild(btn);
  }
  return nav;
}

/** Month layout — a grid of whole Monday–Sunday weeks, one banner tile per show airing a day. */
function renderMonth(dayGroups, todayStr, cfg) {
  const calendar = document.getElementById('calendar');
  const grid = document.createElement('div');
  grid.className = 'month-grid';
  const month = state.anchor.getMonth();

  for (const group of dayGroups) {
    if (!group.localDate) continue;  // an undated episode has no cell
    const d = group.localDate;
    const cell = document.createElement('section');
    cell.className = 'month-cell'
      + (group.dateStr === todayStr ? ' day-today' : '')
      + (d.getMonth() !== month ? ' month-out' : '');

    const head = document.createElement('div');
    head.className = 'month-head';
    const n = d.getDate();
    const suffix = (n % 10 === 1 && n !== 11) ? 'st' : (n % 10 === 2 && n !== 12) ? 'nd'
      : (n % 10 === 3 && n !== 13) ? 'rd' : 'th';
    head.innerHTML = `<span class="month-num">${n}</span><span class="month-ord">${suffix}</span>`
      + `<span class="month-dname">${DAY_NAMES_FULL[d.getDay()]}</span>`;
    cell.appendChild(head);

    const body = document.createElement('div');
    body.className = 'month-body';
    group.episodes.sort((a, b) => {
      if (!a.airDateUtc) return 1;
      if (!b.airDateUtc) return -1;
      return new Date(a.airDateUtc) - new Date(b.airDateUtc);
    });
    // 4+ episodes of one show on one day collapse into one tile, like the 1D / 3D views
    for (const [, sg] of groupByShow(group.episodes)) {
      const many = sg.episodes.length >= GROUP_THRESHOLD;
      if (many && !_expandedShows.has(sg.show.id)) {
        const tile = buildBannerGroup(sg, cfg, () => {
          _expandedShows.add(sg.show.id);
          renderEpisodes(_lastEpisodes, cfg);
        });
        tile.classList.add('mt-group');
        body.appendChild(tile);
        continue;
      }
      if (many) {
        const head = document.createElement('div');
        head.className = 'mt-group-head';
        head.innerHTML = '<span class="mt-group-title"></span><span class="mt-group-collapse">▴ Collapse</span>';
        head.querySelector('.mt-group-title').textContent = `${sg.show.displayTitle} · ${sg.episodes.length}`;
        head.addEventListener('click', () => {
          _expandedShows.delete(sg.show.id);
          renderEpisodes(_lastEpisodes, cfg);
        });
        body.appendChild(head);
      }
      for (const ep of sg.episodes) {
        const tile = buildBannerTile(ep, cfg);
        // watched tiles are dimmed like the days of the neighbouring months
        if (ep.state === 'WATCHED') tile.classList.add('mt-watched');
        body.appendChild(tile);
      }
    }
    cell.appendChild(body);
    grid.appendChild(cell);
  }
  calendar.append(grid, monthEndNav());

  if (_centerMonthOnToday) {
    _centerMonthOnToday = false;
    const today = grid.querySelector('.day-today');
    if (today) requestAnimationFrame(() => today.scrollIntoView({ block: 'center' }));
  }
}

/**
 * Format air time only (no date) for planner badge row.
 * Returns e.g. "17:00 London" or "—" if no airdate.
 */
function fmtTimeOnly(isoUtc) {
  if (!isoUtc) return '';
  const d = new Date(isoUtc);
  const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone?.split('/').pop()?.replace('_', ' ') || '';
  return `${time} ${tz}`.trim();
}

/**
 * Fetch episodes for the current range, then render.
 * @param {boolean} [silent=false] - If true, suppress the loading banner
 *   (used for background polls so the page doesn't visually shift).
 *   Errors are always shown regardless.
 */
/** True once the page shows what LCARS has; false when it could not, or was left alone. */
async function render(silent = false) {
  const cfg = requireConfig();
  if (!cfg) return false;
  if (state.mode === 'spotlight') return spotlight.render(silent);

  const mode = state.mode;
  const { start, end, startLocal, endLocal } = computeRange();

  const label = document.getElementById('date-range-label');
  if (label) label.textContent = fmtRangeLabel(startLocal, endLocal);

  ['prev-period-btn', 'prev-day-btn', 'next-day-btn', 'next-period-btn'].forEach(id => {
    const btn = document.getElementById(id);
    if (btn) btn.disabled = state.mode === 'today';
  });

  if (silent && detailsOpen()) return false;  // the next refresh will do
  if (!silent) showBanner('Loading…', 'loading');

  try {
    lastFetchedEpisodes = await fetchEpisodesInRange(start, end);
  } catch (err) {
    showBanner(`Failed to load: ${err.message}`, 'error');
    return false;
  }

  if (mode !== state.mode) return false;  // another view was picked meanwhile
  hideBanner();
  if (silent && detailsOpen()) return false;
  // Nothing new: the page stays as it is (but not for ever: "aired" and "airing" follow the clock).
  const seen = JSON.stringify([start, end, Math.floor(Date.now() / REDRAW_MS), lastFetchedEpisodes]);
  if (silent && seen === _drawn) return true;
  _drawn = seen;
  renderEpisodes(lastFetchedEpisodes, cfg);
  return true;
}

let _drawn = '', _stamp = null;
/** Is there anything new in LCARS? One small question, instead of reading the month again. */
async function poll() {
  if (document.hidden) return;
  try {
    const { changeStamp } = await gql('{ changeStamp }');
    const now = `${changeStamp} ${Math.floor(Date.now() / REDRAW_MS)}`;
    if (now !== _stamp && await render(true)) _stamp = now; // not shown yet: asked again next time
  } catch { /* the next one will tell */ }
}

/* ── Navigation ──────────────────────────────────────────── */

/** Navigate by one day (inner ‹/› buttons). */
function navigateDay(delta) {
  if (state.mode === 'spotlight') { spotlight.move(delta); return; }
  if (state.mode === 'today') return;
  if (state.mode === 'month') return navigatePeriod(delta);  // a month at a time
  state.anchor = addDays(dayOf(state.anchor), delta);
  render();
}

/** Navigate by one full period (outer «/» buttons). */
function navigatePeriod(delta) {
  if (state.mode === 'spotlight') { spotlight.move(delta); return; }
  if (state.mode === 'today') return;
  if (state.mode === 'month') {
    state.anchor = new Date(state.anchor.getFullYear(), state.anchor.getMonth() + delta, 1);
    render();
    return;
  }
  const steps = { today: 0, '1d': 1, '3d': 3, week: 7 };
  state.anchor = addDays(dayOf(state.anchor), delta * steps[state.mode]);
  render();
}

function setMode(mode) {
  if (mode === 'spotlight' && state.mode === mode) { spotlight.goNext(); return; }
  state.mode = mode;
  syncSpotlight();
  try { localStorage.setItem(MODE_KEY, mode); } catch {}
  if (mode === 'today') state.anchor = new Date();
  if (mode === 'week') state.anchor = isoWeekMon(new Date());
  if (mode === 'month') { state.anchor = new Date(); _centerMonthOnToday = true; }
  else window.scrollTo(0, 0);  // Month leaves the page far down

  document.querySelectorAll('.view-mode[data-mode]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.mode === mode);
  });
  syncLayoutBtn();

  render();
}

/* ── Keyboard navigation ─────────────────────────────────── */

const KEYBIND_HELP = [
  ['←  h',    'Previous day'],
  ['→',       'Next day'],
  ['⇧←  H',  'Previous period'],
  ['⇧→  L',  'Next period'],
  ['0',       'Jump to today'],
  ['1',       '1-day view'],
  ['3',       '3-day view'],
  ['7',       'Week view'],
  ['m',       'Month view'],
  ['s',       'Spotlight (there ← → is the previous / next episode, s the next to watch, 0 is now)'],
  ['p',       'Toggle planner view'],
  ['b',       'Posters / banners (3-day and week planner)'],
  ['r',       'Refresh now'],
  ['l',       'List'],
  ['+',       'Add'],
  ['d',       'Discover'],
  ['?',       'Show this help'],
].map(([k, d]) => `<b>${k}</b> — ${d}`).join('  ·  ');

/** Returns true when a key event should be ignored (focus inside editable). */
function isEditableFocused() {
  const el = document.activeElement;
  if (!el) return false;
  return el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable;
}

function initKeyboardNav() {
  console.debug('[starfleet] keyboard nav armed');
  document.addEventListener('keydown', e => {
    // Never fire when the user is typing in an input/textarea
    if (isEditableFocused()) return;
    // Never fire for modifier combos (ctrl/meta shortcuts are browser's)
    if (e.ctrlKey || e.metaKey || e.altKey) return;

    console.debug('[starfleet] key:', e.key, 'shift:', e.shiftKey, 'mode:', state.mode);
    switch (e.key) {
      case 'ArrowLeft':
        if (state.mode !== 'today') { e.preventDefault(); (e.shiftKey ? navigatePeriod : navigateDay)(-1); }
        break;
      case 'h':
        if (state.mode !== 'today') { e.preventDefault(); navigateDay(-1); }
        break;

      case 'ArrowRight':
        if (state.mode !== 'today') { e.preventDefault(); (e.shiftKey ? navigatePeriod : navigateDay)(+1); }
        break;

      case 'H':
        if (state.mode !== 'today') { e.preventDefault(); navigatePeriod(-1); }
        break;

      case 'L':
        if (state.mode !== 'today') { e.preventDefault(); navigatePeriod(+1); }
        break;

      case 's':
        e.preventDefault();
        setMode('spotlight');
        break;

      case 'p':
        e.preventDefault();
        if (state.mode === 'spotlight') break;  // it has one layout
        toggleLayout();
        break;

      case 'b':
        e.preventDefault();
        if (state.mode === 'spotlight') break;
        setPlannerArt(plannerArt[state.mode] === 'posters' ? 'banners' : 'posters');
        break;

      case '0':
        e.preventDefault();
        if (state.mode === 'spotlight') { spotlight.goNow(); break; }
        state.anchor = new Date();
        render();
        break;

      case '1':
        e.preventDefault();
        setMode('1d');
        break;

      case '3':
        e.preventDefault();
        setMode('3d');
        break;

      case '7':
        e.preventDefault();
        setMode('week');
        break;

      case 'm':
        e.preventDefault();
        setMode('month');
        break;

      case 'r':
        e.preventDefault();
        render();
        break;

      case '?':
        e.preventDefault();
        showBanner(KEYBIND_HELP, 'info');
        // Auto-dismiss after 6 s; clicking banner also hides it
        clearTimeout(initKeyboardNav._helpTimer);
        initKeyboardNav._helpTimer = setTimeout(hideBanner, 6_000);
        break;
    }
  });

  // Clicking the info banner dismisses it
  document.getElementById('status-banner')?.addEventListener('click', () => {
    hideBanner();
    clearTimeout(initKeyboardNav._helpTimer);
  });
}

/* ── Layout toggle ──────────────────────────────────────── */

function toggleLayout() {
  state.layout = state.layout === 'rows' ? 'planner' : 'rows';
  try { localStorage.setItem(LAYOUT_KEY, state.layout); } catch {}
  syncLayoutBtn();
  renderEpisodes(lastFetchedEpisodes, getConfig());
}

function syncLayoutBtn() {
  const btn = document.getElementById('planner-btn');
  if (btn) btn.classList.toggle('active', state.layout === 'planner');
  const art = plannerArt[state.mode];
  const box = document.getElementById('planner-art');
  if (!box) return;
  box.hidden = !art || state.layout !== 'planner';
  box.querySelectorAll('[data-art]').forEach((b) => {
    b.classList.toggle('active', b.dataset.art === art);
    b.setAttribute('aria-pressed', String(b.dataset.art === art));
  });
}

function setPlannerArt(art) {
  if (!plannerArt[state.mode] || state.layout !== 'planner' || plannerArt[state.mode] === art) return;
  plannerArt[state.mode] = art;
  try { localStorage.setItem(PLANNER_ART_KEY, JSON.stringify(plannerArt)); } catch {}
  syncLayoutBtn();
  renderEpisodes(lastFetchedEpisodes, getConfig());
}

/* ── Init ────────────────────────────────────────────────── */

registerHelpers({
  coverFor, artKey, isEpisodeAiringNow, hasAired, availState, fmtEpBadge, fmtAirTime, fmtTimeOnly, isDateOnly,
  airChangeBadge, buildSvcStrip, onWatchToggle, onStatusChange, launchMpv, episodeCtx,
  fetchTmdbPoster, fetchTmdbBackdrop, posterCache, backdropCache, startDownload,
  downloadSvg: _downloadSvg, getShowArtAssets, openArtPicker, showBanner,
  airEditable: (node, ep) => airEditable(node, ep, { showId: ep.show.id, onSaved: () => render(true) }),
});

const spotlight = createSpotlight({
  isShown, isDateOnly, hasAired, availState, airChangeBadge, fmtDayName, fmtShortDate, bannerFor, setBannerImage,
  fetchTmdbBackdrop, launchMpv, episodeCtx, onWatchToggle, showBanner, hideBanner, STATUS_LABELS, cfg: getConfig,
});

/** Spotlight has no dates to page through and one layout: those controls are put away (spotlight.css). */
function syncSpotlight() {
  const on = state.mode === 'spotlight';
  document.body.classList.toggle('spotlight-on', on);
  if (on) document.getElementById('calendar')?.classList.remove('planner');
  else spotlight.close();
}

/** Wire up controls and kick off first render. */
export async function init() {
  applyAppName();
  const cfg = await bootstrapConfig();
  if (!cfg) return;

  // View mode buttons (only those with data-mode, not the planner toggle)
  document.querySelectorAll('.view-mode[data-mode]').forEach(btn => {
    btn.addEventListener('click', () => setMode(btn.dataset.mode));
  });

  // Navigation buttons: << < period > >>
  const prevPeriod = document.getElementById('prev-period-btn');
  const prevDay    = document.getElementById('prev-day-btn');
  const nextDay    = document.getElementById('next-day-btn');
  const nextPeriod = document.getElementById('next-period-btn');
  if (prevPeriod) prevPeriod.addEventListener('click', () => navigatePeriod(-1));
  if (prevDay)    prevDay.addEventListener('click',    () => navigateDay(-1));
  if (nextDay)    nextDay.addEventListener('click',    () => navigateDay(+1));
  if (nextPeriod) nextPeriod.addEventListener('click', () => navigatePeriod(+1));

  // Planner layout toggle
  const plannerBtn = document.getElementById('planner-btn');
  if (plannerBtn) plannerBtn.addEventListener('click', () => toggleLayout());
  document.querySelectorAll('#planner-art [data-art]').forEach((btn) => {
    btn.addEventListener('click', () => setPlannerArt(btn.dataset.art));
  });
  // Restore persisted layout
  try {
    const saved = localStorage.getItem(LAYOUT_KEY);
    if (saved === 'planner') state.layout = 'planner';
  } catch {}
  syncLayoutBtn();
  syncSpotlight();

  // Today button
  const todayBtn = document.getElementById('today-btn');
  if (todayBtn) {
    todayBtn.addEventListener('click', () => {
      if (state.mode === 'spotlight') { spotlight.goNow(); return; }
      state.anchor = new Date();
      if (state.mode === 'month') _centerMonthOnToday = true;
      render();
    });
  }

  // The month view opens scrolled to today, like picking it from the bar
  if (state.mode === 'month') _centerMonthOnToday = true;

  // Set initial active mode button
  document.querySelectorAll('.view-mode[data-mode]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.mode === state.mode);
  });

  // Status filter pills — sync initial state from localStorage, wire clicks
  document.querySelectorAll('.sf-pill[data-status]').forEach(pill => {
    const status = pill.dataset.status;
    pill.classList.toggle('active', activeStatuses.has(status));
    pill.addEventListener('click', () => toggleStatus(status));
  });

  // Specials toggle
  const spPill = document.getElementById('sf-specials');
  if (spPill) {
    spPill.classList.toggle('active', _showSpecials);
    spPill.addEventListener('click', () => {
      _showSpecials = !_showSpecials;
      try { localStorage.setItem(SHOW_SPECIALS_KEY, _showSpecials ? '1' : '0'); } catch {}
      spPill.classList.toggle('active', _showSpecials);
      renderEpisodes(lastFetchedEpisodes, getConfig());
    });
  }

  // Watched toggle
  const wtMount = document.getElementById('watched-toggle-mount');
  if (wtMount) {
    wtMount.appendChild(buildWatchedToggle({
      onChange(on) {
        _showWatched = on;
        renderEpisodes(lastFetchedEpisodes, getConfig());
      },
    }));
  }

  // Keyboard navigation
  initKeyboardNav();

  // Initial render
  render();

  // A3 (DESIGN.md §8) — Android has a real WS subscription via LcarsWsPlugin
  // (native, since browsers can't set the Authorization header a WS upgrade
  // needs — see api.js for the desktop-side explanation); the poll interval
  // exists for every OTHER platform, this app included when run in a
  // desktop/mobile browser rather than as the packaged Android app.
  if (window.Capacitor?.isNativePlatform?.()) {
    window.Capacitor.Plugins.LcarsWs.addListener('episodeAvailabilityChanged', () => render(true));
    window.Capacitor.Plugins.LcarsWs.addListener('showCreated', () => render(true));
  } else {
    setInterval(poll, POLL_INTERVAL_MS);
  }

  // Fired by launchMpv()'s native branch a couple seconds after VLC
  // returns control to the app (i.e. after the watch), once the
  // background addWatchEvent report has had time to reach the server —
  // see launchMpv() for why this can't just refresh immediately on return.
  window.addEventListener('starfleet:refresh-after-watch', () => render(true));
  // The packaged app has no poll (it relies on the WebSocket events above): the shared
  // auto-refresh (every so often, on resume, after a watch elsewhere) covers it too.
  window.addEventListener('starfleet:auto-refresh', () => render(true));
}
