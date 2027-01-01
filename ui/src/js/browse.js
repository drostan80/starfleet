/**
 * browse.js — Seasonal anime + TV/Movies browse module for the Add page.
 *
 * Two browse modes:
 *   - Anime: seasonal (AniList) — season+year picker
 *   - TV/Movies: monthly (TMDB) — month+year picker
 *
 * Two views of them: "Discover" shows only what you have not decided on yet, as posters with Plan
 * and Skip; "Everything" is the full list with every status.
 *
 * Manages navigation, status filtering, card rendering, pagination,
 * and add-to-LCARS flows. Wired from add.html's mode toggle.
 */

import { plainText } from './plain-text.js?v=1';
import {
  browseSeasonalAnime, browseStudio, searchStudios, browseTmdb,
  searchArrCandidates, addShowWithArr, addShow, skipShow,
  setStatus, setSeasonStatus, setSeasonMapping, placeSeason, fetchShow, fetchAllShows, resolveReviewChoice,
} from './api.js?v=49';
import { showBanner } from './calendar.js?v=104';
import { fmtMinutes } from './minutes.js?v=1';
import {
  buildStatusBtn, refreshStatusBtn,
  STATUSES_6, STATUS_LABELS as PICKER_LABELS, STATUS_ICON_CLASS, withConfirmation,
} from './status-picker.js?v=4';
import { remindKeep } from './keep.js?v=21';
import { _anilistSvg, _malSvg, _tvdbSvg, _imdbSvg, _tmdbMarkSvg, _tvmazeMarkSvg, _anidbMarkSvg, _syoboiSvg } from './icons.js?v=18';

// ── Constants ────────────────────────────────────────────

const SEASONS = ['WINTER', 'SPRING', 'SUMMER', 'FALL'];
const SEASON_LABELS = { WINTER: 'Winter', SPRING: 'Spring', SUMMER: 'Summer', FALL: 'Fall' };

const MONTH_LABELS = [
  '', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
];
const MONTH_FULL = [
  '', 'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
];

const STATUSES = ['PLANNED', 'WATCHING', 'PAUSED', 'COMPLETED', 'DROPPED', 'SKIPPED'];
const STATUS_LABELS = { PLANNED: 'Plan', WATCHING: 'Watch', PAUSED: 'Pause', COMPLETED: 'Done', DROPPED: 'Drop', SKIPPED: 'Skip' };

// ── Browse card service link definitions ────────────────
const BROWSE_SVC_DEFS = [
  { key: 'anilist', cls: 'svc-al',   svg: _anilistSvg, label: 'AniList', urlTpl: 'https://anilist.co/anime/{id}',              preview: false },
  { key: 'mal',     cls: 'svc-mal',  svg: _malSvg,     label: 'MAL',     urlTpl: 'https://myanimelist.net/anime/{id}',          preview: false },
  { key: 'tvdb',    cls: 'svc-tvdb', svg: _tvdbSvg,    label: 'TheTVDB', urlTpl: 'https://thetvdb.com/dereferrer/series/{id}',  preview: true },
  { key: 'imdb',    cls: 'svc-imdb', svg: _imdbSvg,    label: 'IMDb',    urlTpl: 'https://www.imdb.com/title/{id}/',            preview: true },
  { key: 'tmdb',    cls: 'svc-tmdb', svg: _tmdbMarkSvg, label: 'TMDB',   urlTpl: 'https://www.themoviedb.org/tv/{id}',          preview: true },
  { key: 'anidb',   cls: 'svc-anidb',  svg: _anidbMarkSvg, label: 'AniDB',  urlTpl: 'https://anidb.net/anime/{id}',              preview: false },
  { key: 'syoboi',  cls: 'svc-syoboi', svg: _syoboiSvg, label: 'Syoboi', urlTpl: 'https://cal.syoboi.jp/tid/{id}',        preview: false },
  { key: 'tvmaze',  cls: 'svc-tvmaze', svg: _tvmazeMarkSvg, label: 'TVmaze', urlTpl: 'https://www.tvmaze.com/shows/{id}',     preview: true },
];

// ── State ────────────────────────────────────────────────

let resultsEl = null;
let controlsEl = null;
// Browse type: 'anime' | 'all' | 'tv' | 'movie'
let browseType = 'anime';

// Anime state (season-based)
let currentSeason = '';
let currentYear = 0;

// TMDB state (month-based)
let currentMonth = 0;
let tmdbYear = 0;

let currentPage = 1;
let items = [];          // all loaded items (accumulates across pages)
let hasNextPage = false;
let activeFilters = new Set();  // active status filters (empty = show all)
let loading = false;
let fetchNo = 0;               // a newer request makes the answer of an older one worthless
const VIEW_KEY = 'starfleet_browse_view';
let view = 'discover';
try { if (localStorage.getItem(VIEW_KEY) === 'all') view = 'all'; } catch { /* the default */ }

// One studio's work instead of a season: { id, name }, and the view to go back to
let studio = null;
let viewBefore = null;

// ── Sequel / title helpers ──────────────────────────────

/**
 * Strip common season suffixes from a title for a broader Sonarr search.
 * "Sasaki and Peeps Season 2"  → "Sasaki and Peeps"
 * "Solo Leveling: Season 2"    → "Solo Leveling"
 * "Bookworm Part 3"            → "Bookworm"
 * "Medalist 2nd Season"        → "Medalist"
 */
function stripSeasonSuffix(title) {
  return title
    .replace(/[:\s]*\b(?:Season|Part)\s+\d+\s*$/i, '')
    .replace(/\s+\d+(?:st|nd|rd|th)\s+Season\s*$/i, '')
    .replace(/\s+S\d+\s*$/i, '')
    .trim();
}

function normalizeTitle(t) {
  return (t || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
}

/**
 * Sørensen–Dice bigram similarity, 0..1 — dependency-free fuzzy match
 * used to guard against searchArrCandidates' top result being an
 * unrelated show for odd/obscure titles (Sonarr/Radarr rank by their
 * own relevance score, not title similarity). Mirrors the backend guard
 * in browse.py's `_title_similarity` (same threshold, different but
 * comparably strict algorithm — GraphQL's ArrCandidate only exposes
 * `title`, not alternate titles, so this can't match the backend's
 * alternate-title check).
 */
function titleSimilarity(a, b) {
  const na = normalizeTitle(a);
  const nb = normalizeTitle(b);
  if (!na || !nb) return 0;
  if (na === nb) return 1;
  const bigrams = s => {
    const m = new Map();
    for (let i = 0; i < s.length - 1; i++) {
      const bg = s.slice(i, i + 2);
      m.set(bg, (m.get(bg) || 0) + 1);
    }
    return m;
  };
  const ba = bigrams(na);
  const bb = bigrams(nb);
  let overlap = 0;
  for (const [bg, count] of ba) {
    if (bb.has(bg)) overlap += Math.min(count, bb.get(bg));
  }
  let total = 0;
  for (const c of ba.values()) total += c;
  for (const c of bb.values()) total += c;
  return total ? (2 * overlap) / total : 0;
}

const TITLE_SIMILARITY_THRESHOLD = 0.5;

/**
 * Guard against blindly trusting candidates[0] — returns the first
 * candidate whose title resembles the query closely enough, scanning
 * past results[0] if needed. Returns null (same as "no candidates")
 * when nothing resembles the query.
 */
function bestMatchingCandidate(query, candidates) {
  for (const c of candidates) {
    if (titleSimilarity(query, c.title) >= TITLE_SIMILARITY_THRESHOLD) return c;
  }
  return null;
}

/**
 * Parse a "sequel_of:{json}" error from the server into structured data.
 * Returns null if the error isn't a sequel detection.
 */
/** PLAN-CODE 8.4: an add with no TVDB id came back as an individual season
 * (already saved, R3.2/R3.6c). Returns {seasonId, title} or null. */
export function parseIndividualSeason(msg) {
  if (!msg?.startsWith('individual_season:')) return null;
  try {
    return JSON.parse(msg.slice('individual_season:'.length));
  } catch {
    return null;
  }
}

export function parseSequelError(msg) {
  if (!msg.startsWith('sequel_of:')) return null;
  try {
    return JSON.parse(msg.slice('sequel_of:'.length));
  } catch {
    return null;
  }
}

/**
 * Show a modal confirmation for attaching a sequel as a new season.
 * Returns a Promise<'attach'|'separate'|'wrong_parent'|'cancel'>.
 *
 * 'wrong_parent' (2026-09-22) — the detection found A sequel relation,
 * but not the right one (e.g. it picked a loosely-related show instead
 * of the true parent). Distinct from 'separate' (genuinely not a
 * sequel of anything tracked): here the caller should offer a picker
 * (pickCorrectParent) so the human can point at the actual parent show
 * directly, rather than being stuck choosing between "attach to the
 * wrong show" and "lose the season relationship entirely."
 */
/** PLAN-CODE 8.8: "tvdb_check:{json}" — a TVDB link nothing confirmed,
 * on an add with no AniList/MAL id. Returns the evidence or null. */
export function parseTvdbCheck(msg) {
  if (!msg?.startsWith('tvdb_check:')) return null;
  try {
    return JSON.parse(msg.slice('tvdb_check:'.length));
  } catch {
    return null;
  }
}

const _esc = (s) => String(s ?? '').replace(/[&<>"']/g,
  c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/**
 * PLAN-CODE 8.8 (R3.7): show what the TVDB show is before it's linked —
 * title, year, language, genres, network — next to what you're adding.
 * With mismatches, "Link" stays disabled until you tick that you know
 * they differ. Resolves true (link it) or false.
 */
export function confirmTvdbCheck(ev) {
  return new Promise(resolve => {
    const t = ev.tvdb || {};
    const e = ev.entry || {};
    const mism = ev.mismatches || [];
    const overlay = document.createElement('div');
    overlay.className = 'sequel-confirm-overlay';
    overlay.innerHTML = `
      <div class="sequel-confirm-dialog tvdb-check-dialog">
        <p><strong>Is this the right TVDB show?</strong><br>
           <span style="color:var(--muted)">${_esc(ev.reason)}</span></p>
        <table class="tvdb-check-table">
          <tr><th></th><th>TVDB ${_esc(ev.tvdbId)}</th><th>You're adding</th></tr>
          <tr><td>Title</td><td>${_esc(t.title || 'unknown')}</td><td>${_esc((e.titles || [])[0] || '')}</td></tr>
          <tr><td>First aired</td><td>${_esc(t.year || 'unknown')}</td><td>${_esc(e.year || 'unknown')}</td></tr>
          <tr><td>Language</td><td>${_esc(t.language || 'unknown')}</td><td>${_esc(e.country || '')}</td></tr>
          <tr><td>Genres</td><td>${_esc((t.genres || []).join(', ') || 'unknown')}</td><td></td></tr>
          <tr><td>Network</td><td>${_esc(t.network || 'unknown')}</td><td></td></tr>
        </table>
        ${mism.length ? `<ul class="tvdb-check-mismatches">${mism.map(m => `<li>${_esc(m)}</li>`).join('')}</ul>
          <label class="tvdb-check-ack"><input type="checkbox"> Yes, I know they differ — it's the right show</label>` : ''}
        <div class="sequel-confirm-btns">
          <button class="btn-confirm"${mism.length ? ' disabled' : ''}>Link TVDB ${_esc(ev.tvdbId)}</button>
          <button class="btn-cancel">Cancel</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    const ok = overlay.querySelector('.btn-confirm');
    const ack = overlay.querySelector('.tvdb-check-ack input');
    if (ack) ack.onchange = () => { ok.disabled = !ack.checked; };
    ok.onclick = () => { overlay.remove(); resolve(true); };
    overlay.querySelector('.btn-cancel').onclick = () => { overlay.remove(); resolve(false); };
  });
}

/** "season 2 of X", "another part of season 2 of X"… */
export function placeText(p) {
  const show = `<em>${_esc(p.showTitle)}</em>`;
  if (p.kind === 'special') return `a special of ${show}`;
  if (p.kind === 'part') return `another part of <strong>season ${p.season}</strong> of ${show}`;
  return `<strong>season ${p.season}</strong> of ${show}`;
}

/**
 * Where does this entry go? Shows LCARS's proposal and why, lets the user correct it.
 * Resolves { choice: 'place', kind, season } | { choice: 'wait' | 'skip' | 'other' | 'cancel' }.
 */
function askPlace(p, name) {
  return new Promise(resolve => {
    const wait = p.kind === 'wait';
    const overlay = document.createElement('div');
    overlay.className = 'sequel-confirm-overlay';
    overlay.innerHTML = `
      <div class="sequel-confirm-dialog place-dialog" role="dialog" aria-modal="true" aria-label="Where does it go?">
        <p class="place-name">${_esc(name)}</p>
        <p>${wait ? `This continues <em>${_esc(p.showTitle)}</em>, which you <strong>skipped</strong>.`
    : `This looks like ${placeText(p)}.`}</p>
        <p class="place-why">Why: ${_esc(p.why)}.</p>
        ${p.unsure ? `<p class="place-moves">${_esc(p.unsure)}</p>` : ''}
        ${p.moves ? `<p class="place-moves">${_esc(p.moves)}</p>` : ''}
        ${wait ? '' : `<div class="place-form">
          <label>Add it as <select>
            <option value="season">season</option>
            <option value="part">another part of season</option>
            <option value="special">a special</option></select></label>
          <input type="number" min="1" step="1" inputmode="numeric" aria-label="Season number" value="${p.season ?? ''}">
        </div>`}
        <div class="sequel-confirm-btns">
          ${wait ? '<button data-c="skip" class="btn-confirm">Skip this one too</button><button data-c="wait">Plan it anyway</button>'
    : '<button data-c="place" class="btn-confirm">Add it there</button>'}
          <button data-c="cancel" class="btn-cancel">Cancel</button>
        </div>
        ${wait ? '' : `<p class="sequel-confirm-separate">Not right?
          <button data-c="other">It continues another show…</button>
          <button data-c="wait">Keep it waiting for TVDB</button></p>`}
      </div>`;
    document.body.appendChild(overlay);
    const kind = overlay.querySelector('select');
    const num = overlay.querySelector('input');
    if (kind) {
      kind.value = p.kind;
      kind.onchange = () => { num.hidden = kind.value === 'special'; };
      kind.onchange();
    }
    const done = (answer) => { document.removeEventListener('keydown', esc); overlay.remove(); resolve(answer); };
    const esc = (e) => { if (e.key === 'Escape') done({ choice: 'cancel' }); };
    document.addEventListener('keydown', esc);
    overlay.querySelectorAll('[data-c]').forEach(b => {
      b.onclick = () => {
        if (b.dataset.c !== 'place') return done({ choice: b.dataset.c });
        const season = parseInt(num.value, 10);
        if (kind.value !== 'special' && !(season > 0)) { num.focus(); return; }
        done({ choice: 'place', kind: kind.value, season: kind.value === 'special' ? null : season });
      };
    });
    overlay.querySelector('.btn-confirm').focus();
  });
}

/** It continues something the user dropped or skipped: the same question as in Reviews, where it stays
 * when this is closed without an answer. Resolves a review choice id, or null. */
function askStopped(p) {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'sequel-confirm-overlay';
    const yes = p.kind === 'wait' ? 'Yes, add it (it waits for TVDB)'
      : `Yes, add it as ${p.kind === 'special' ? 'a special' : `${p.kind === 'part' ? 'a part of ' : ''}season ${p.season}`}`;
    overlay.innerHTML = `
      <div class="sequel-confirm-dialog place-dialog" role="dialog" aria-modal="true" aria-label="Are you sure?">
        <p class="place-name">Are you sure?</p>
        <p>${_esc(p.question)}</p>
        <p class="place-why">Why: ${_esc(p.why)}.</p>
        ${p.unsure ? `<p class="place-moves">${_esc(p.unsure)}</p>` : ''}
        <div class="place-choices">
          <button data-c="no_skip_entry" class="main">No, skip it</button>
          <button data-c="yes_add_season">${_esc(yes)}</button>
          <button data-c="add_as_other_show">Wrong match: it is a different show, add it separately</button>
          <button data-c="remove_entry">Remove it, keep nothing</button>
        </div>
        <p class="sequel-confirm-separate"><button data-c="">Decide later (it stays in Reviews)</button></p>
      </div>`;
    document.body.appendChild(overlay);
    const done = (v) => { document.removeEventListener('keydown', esc); overlay.remove(); resolve(v || null); };
    const esc = (e) => { if (e.key === 'Escape') done(null); };
    document.addEventListener('keydown', esc);
    overlay.querySelectorAll('[data-c]').forEach(b => { b.onclick = () => done(b.dataset.c); });
    overlay.querySelector('.main').focus();
  });
}

/**
 * An entry that continues a show LCARS knows: ask where it goes, then save the answer whatever it is.
 * The status picked is the new season's, never the whole show's.
 * Returns { seasonId, showId, status, message }, { later } or { removed } with a message, or null
 * when cancelled.
 */
export async function settlePlace(sequel, { name, status, skipInput, onBusy = () => {} }) {
  let p = sequel.place;
  const entry = { anilistId: sequel.sequelAnilistId, malId: sequel.sequelMalId, title: name };
  if (p.reviewId) {
    onBusy(false);
    const choice = await askStopped(p);
    if (!choice) return { later: true, message: 'Waiting for your answer in Reviews' };
    onBusy(true);
    const r = await resolveReviewChoice(p.reviewId, choice);
    if (choice === 'remove_entry') return { removed: true, message: 'Removed: nothing was kept' };
    return {
      seasonId: null, showId: null, status: choice === 'no_skip_entry' ? 'SKIPPED' : status,
      message: r.resolutionNote,
    };
  }
  for (;;) {
    onBusy(false);
    const a = await askPlace(p, name);
    if (a.choice === 'cancel') return null;
    if (a.choice === 'other') {
      const chosen = await pickCorrectParent();
      if (!chosen) continue;
      const show = await fetchShow(chosen.id);
      const next = Math.max(0, ...show.seasons.filter(s => s.anilistId || s.malId).map(s => s.seasonNumber || 0)) + 1;
      p = { showId: chosen.id, showTitle: chosen.title, kind: 'season', season: next, why: 'you chose this show; the number is its next season' };
      continue;
    }
    onBusy(true);
    if (a.choice === 'skip') {
      const { wantedStatus, tvdbCandidateId, unmonitored, ...skip } = skipInput;
      const show = await skipShow(skip);
      return { seasonId: null, showId: show.id, status: 'SKIPPED', message: 'Skipped' };
    }
    const vars = a.choice === 'wait' ? { ...entry, kind: 'wait', status }
      : { ...entry, showId: p.showId, kind: a.kind, seasonNumber: a.season, status };
    let season;
    try {
      await withConfirmation(async (confirmed) => { season = await placeSeason({ ...vars, confirmed }); });
    } catch (err) { // e.g. that season is taken: say so and ask again, nothing was changed
      showBanner(err.message, 'error');
      continue;
    }
    const where = a.kind === 'special' ? 'a special' : `${a.kind === 'part' ? 'a part of ' : ''}season ${a.season}`;
    return {
      seasonId: season.id, showId: season.show?.id || null, status,
      message: a.choice === 'wait' ? 'Kept in the List’s “waiting for TVDB” section'
        : `Added as ${where} of ${p.showTitle}`,
    };
  }
}

export function confirmSequelAttach(sequel) {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'sequel-confirm-overlay';
    overlay.innerHTML = `
      <div class="sequel-confirm-dialog">
        <p>This looks like <strong>Season ${sequel.nextSeason}</strong>
           of <em>${sequel.parentTitle}</em>.</p>
        <p>Attach as a new season?</p>
        <div class="sequel-confirm-btns">
          <button class="btn-confirm">Attach as Season ${sequel.nextSeason}</button>
          <button class="btn-cancel">Cancel</button>
        </div>
        <p class="sequel-confirm-separate">
          It isn't — <a href="#" class="sequel-confirm-separate-link">add as new show</a>
        </p>
        <p class="sequel-confirm-separate">
          Wrong show — <a href="#" class="sequel-confirm-wrong-parent-link">it's a sequel of a different show</a>
        </p>
      </div>
    `;
    document.body.appendChild(overlay);
    overlay.querySelector('.btn-confirm').onclick = () => {
      overlay.remove();
      resolve('attach');
    };
    overlay.querySelector('.btn-cancel').onclick = () => {
      overlay.remove();
      resolve('cancel');
    };
    overlay.querySelector('.sequel-confirm-separate-link').onclick = (e) => {
      e.preventDefault();
      overlay.remove();
      resolve('separate');
    };
    overlay.querySelector('.sequel-confirm-wrong-parent-link').onclick = (e) => {
      e.preventDefault();
      overlay.remove();
      resolve('wrong_parent');
    };
  });
}

/**
 * Modal picker letting the user search tracked shows and pick the real
 * parent, when auto-detection pointed at the wrong one. Returns
 * Promise<{id, title} | null> (null on cancel).
 */
export async function pickCorrectParent() {
  const allShows = await fetchAllShows();
  const candidates = allShows.filter(s => s.tracked && s.trackingSpace === 'anime');

  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'sequel-confirm-overlay';
    overlay.innerHTML = `
      <div class="sequel-confirm-dialog parent-picker-dialog">
        <p>Which show is this actually a sequel of?</p>
        <input type="text" class="parent-picker-search" placeholder="Search tracked shows…" autocomplete="off">
        <div class="parent-picker-results"></div>
        <div class="sequel-confirm-btns">
          <button class="btn-cancel">Cancel</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    const input = overlay.querySelector('.parent-picker-search');
    const results = overlay.querySelector('.parent-picker-results');

    function renderResults(query) {
      const q = query.trim().toLowerCase();
      const matches = q
        ? candidates.filter(s => (s.displayTitle || '').toLowerCase().includes(q)).slice(0, 25)
        : [];
      results.innerHTML = matches.map(s =>
        `<div class="parent-picker-row" data-show-id="${s.id}">${s.displayTitle}</div>`
      ).join('');
      results.querySelectorAll('.parent-picker-row').forEach(row => {
        row.onclick = () => {
          const show = candidates.find(s => s.id === row.dataset.showId);
          overlay.remove();
          resolve(show ? { id: show.id, title: show.displayTitle } : null);
        };
      });
    }
    input.oninput = () => renderResults(input.value);
    input.focus();
    overlay.querySelector('.btn-cancel').onclick = () => {
      overlay.remove();
      resolve(null);
    };
  });
}

/**
 * Attach a sequel to a show the user picked directly (bypassing
 * whatever the auto-detector originally proposed). Computes the next
 * season number from the chosen show's own current seasons, then uses
 * the same setSeasonMapping path attachSequel already uses.
 */
export async function attachSequelToChosenParent(parentShowId, anilistId, malId) {
  const parent = await fetchShow(parentShowId);
  const nextSeason = Math.max(0, ...parent.seasons.map(s => s.seasonNumber || 0)) + 1;
  await setSeasonMapping(parentShowId, nextSeason, anilistId, malId);
  return { parentShowId, parentTitle: parent.displayTitle, nextSeason };
}

/**
 * Parse a "later_season:{json}" error — S2+ of an untracked franchise.
 * Returns null if not a later-season error.
 */
export function parseLaterSeasonError(msg) {
  if (!msg.startsWith('later_season:')) return null;
  try {
    return JSON.parse(msg.slice('later_season:'.length));
  } catch {
    return null;
  }
}

/**
 * Show a modal asking the user whether to add S1 instead.
 * Returns a Promise<boolean>.
 */
export function confirmAddSeason1(info) {
  const title = info.s1TitleEnglish || info.s1TitleRomaji || 'this franchise';
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'sequel-confirm-overlay';
    overlay.innerHTML = `
      <div class="sequel-confirm-dialog">
        <p>This appears to be <strong>Season ${info.seasonNumber}</strong>
           of <em>${title}</em> (not tracked).</p>
        <p>Add Season 1 instead?</p>
        <div class="sequel-confirm-btns">
          <button class="btn-confirm">Add Season 1</button>
          <button class="btn-cancel">Cancel</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    overlay.querySelector('.btn-confirm').onclick = () => {
      overlay.remove();
      resolve(true);
    };
    overlay.querySelector('.btn-cancel').onclick = () => {
      overlay.remove();
      resolve(false);
    };
  });
}

/**
 * Handle a confirmed sequel attach: call setSeasonMapping, then refresh.
 */
export async function attachSequel(sequel) {
  await setSeasonMapping(
    sequel.parentShowId,
    sequel.nextSeason,
    sequel.sequelAnilistId,
    sequel.sequelMalId,
  );
}

// ── Season math (anime) ─────────────────────────────────

function currentSeasonYear() {
  const now = new Date();
  const m = now.getMonth() + 1;
  let season, year = now.getFullYear();
  if (m <= 3)      season = 'WINTER';
  else if (m <= 6) season = 'SPRING';
  else if (m <= 9) season = 'SUMMER';
  else             season = 'FALL';
  return { season, year };
}

/** Default to the upcoming season (one ahead of current). */
function defaultSeasonYear() {
  const { season, year } = currentSeasonYear();
  const idx = SEASONS.indexOf(season);
  if (idx === 3) return { season: 'WINTER', year: year + 1 };
  return { season: SEASONS[idx + 1], year };
}

function prevSeason() {
  const idx = SEASONS.indexOf(currentSeason);
  if (idx === 0) {
    currentSeason = 'FALL';
    currentYear -= 1;
  } else {
    currentSeason = SEASONS[idx - 1];
  }
}

function nextSeason() {
  const idx = SEASONS.indexOf(currentSeason);
  if (idx === 3) {
    currentSeason = 'WINTER';
    currentYear += 1;
  } else {
    currentSeason = SEASONS[idx + 1];
  }
}

function canGoNextSeason() {
  const maxYear = new Date().getFullYear() + 2;
  if (currentYear > maxYear) return false;
  if (currentYear === maxYear && currentSeason === 'FALL') return false;
  return true;
}

// ── Month math (TMDB) ───────────────────────────────────

function currentMonthYear() {
  const now = new Date();
  return { month: now.getMonth() + 1, year: now.getFullYear() };
}

function prevMonth() {
  if (currentMonth === 1) {
    currentMonth = 12;
    tmdbYear -= 1;
  } else {
    currentMonth -= 1;
  }
}

function nextMonth() {
  if (currentMonth === 12) {
    currentMonth = 1;
    tmdbYear += 1;
  } else {
    currentMonth += 1;
  }
}

function canGoNextMonth() {
  const maxYear = new Date().getFullYear() + 2;
  if (tmdbYear > maxYear) return false;
  if (tmdbYear === maxYear && currentMonth === 12) return false;
  return true;
}

// ── Effective status ─────────────────────────────────────

/** Compute the single display status for filtering/highlighting. */
function effectiveStatus(item) {
  // Anime items have season-level match; TMDB items are show-level only
  return item.lcarsSeasonStatus ?? item.lcarsStatus ?? 'NOT_IN_LCARS';
}

// ── Data fetching ────────────────────────────────────────

async function fetchPage(page) {
  const no = ++fetchNo;
  loading = true;
  updateLoadingState();
  try {
    let result;
    const of = studio, season = currentSeason, year = currentYear;
    const ask = () => (of ? browseStudio(of.id, page) : browseSeasonalAnime(season, year, page));
    if (browseType === 'anime') {
      result = await ask();
    } else {
      const mediaType = browseType === 'tv' ? 'TV' : browseType === 'movie' ? 'MOVIE' : 'ALL';
      result = await browseTmdb(tmdbYear, currentMonth, mediaType, page);
    }
    if (no !== fetchNo) return;
    if (page === 1) {
      items = result.items;
    } else {
      items = items.concat(result.items);
    }
    currentPage = result.currentPage;
    hasNextPage = result.hasNextPage;
    // Show/hide degraded-service banner for MAL fallback
    _showSourceBanner(result.source);
    if (view === 'discover') renderDiscover(result.items, page === 1); else renderCards();
    if (browseType === 'anime') laterLinks(result.items, ask);
  } catch (err) {
    if (no !== fetchNo) return;
    if (page > 1) { hasNextPage = false; showBanner(`Could not load more: ${err.message}`, 'error'); return; }
    resultsEl.innerHTML = '<div class="add-empty"></div>';
    resultsEl.firstElementChild.textContent = `Browse failed: ${err.message}`;
  } finally {
    if (no === fetchNo) {
      loading = false;
      updateLoadingState();
      loadMoreIfSeen();
    }
  }
}

const linksOf = new WeakMap(); // item → the service icons on its card

/** The TVDB icons take the server a while: the page does not wait for them, they are put on after. */
async function laterLinks(shown, ask) {
  for (const wait of [3000, 9000]) {
    const lacking = shown.filter((i) => !i.tvdbId && linksOf.has(i));
    if (!lacking.length) return;
    await new Promise((done) => setTimeout(done, wait));
    if (!items.includes(shown[0]) || resultsEl.hidden) return; // another season meanwhile
    let found;
    try { found = (await ask()).items; } catch { return; }
    for (const item of lacking) {
      const id = found.find((f) => (item.anilistId ? f.anilistId === item.anilistId : f.malId === item.malId))?.tvdbId;
      if (!id) continue;
      item.tvdbId = id;
      const old = linksOf.get(item), links = animeLinks(item);
      old?.replaceWith(links);
    }
  }
}
function animeLinks(item) {
  const links = buildBrowseLinks({ anilist: item.anilistId, mal: item.malId, tvdb: item.tvdbId, imdb: item.imdbId, tmdb: item.tmdbId });
  linksOf.set(item, links);
  return links;
}

// ── Discover: what you have not decided on yet ───────────

let seenEnd = null;     // watches the end of the page: more is loaded when it comes near
let endInView = false;
let ownPages = 0;       // pages loaded by itself since you last scrolled; stops at 5

/** Not decided on, and not something that continues a show or season you dropped or skipped. */
const undecided = (i) => effectiveStatus(i) === 'NOT_IN_LCARS' && !i.followsStopped && !i.inReview;

function renderDiscover(fresh, first) {
  if (first) { resultsEl.innerHTML = ''; ownPages = 0; }
  resultsEl.querySelector('.disc-end')?.remove();
  for (const item of fresh) {
    if (undecided(item)) resultsEl.appendChild(createDiscoverCard(item));
  }
  const end = document.createElement('div');
  end.className = 'disc-end';
  resultsEl.appendChild(end);
  seenEnd?.disconnect();
  endInView = false;
  seenEnd = new IntersectionObserver((e) => { endInView = e.at(-1).isIntersecting; loadMoreIfSeen(); }, { rootMargin: '500px' });
  seenEnd.observe(end);
  countDiscover();
}

function countDiscover() {
  const el = document.getElementById('disc-count');
  const end = resultsEl?.querySelector('.disc-end');
  if (view !== 'discover' || !end) return;
  const left = items.filter(undecided).length;
  if (el) el.textContent = `${left} to decide${hasNextPage ? ' so far' : ''} · ${items.length - left} already decided`;
  end.replaceChildren();
  if (hasNextPage) {
    const more = document.createElement('button');
    more.className = 'browse-load-more';
    more.textContent = 'Load more';
    more.addEventListener('click', () => { ownPages = 0; if (!loading) fetchPage(currentPage + 1); });
    end.appendChild(more);
  } else {
    const what = studio ? 'from this studio' : 'for this period';
    end.textContent = left ? `That is everything ${what}.` : `Nothing left to decide ${what}.`;
  }
}

function loadMoreIfSeen() {
  if (view !== 'discover' || !endInView || loading || !hasNextPage || ownPages >= 5 || resultsEl.hidden) return;
  ownPages += 1;
  fetchPage(currentPage + 1);
}
window.addEventListener('scroll', () => { ownPages = 0; loadMoreIfSeen(); }, { passive: true });

/** AniList descriptions carry some HTML; only their words are wanted. */
const plain = (html) => (html ? new DOMParser().parseFromString(html, 'text/html').body.textContent.trim() : '');

function createDiscoverCard(item) {
  const make = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text) n.textContent = text; return n; };
  const anime = browseType === 'anime';
  const name = anime ? item.titleEnglish || item.titleRomaji || item.titleNative || '(Untitled)' : item.title;
  const decide = anime ? onAnimeChipClick : onTmdbChipClick;
  const card = make('div', 'disc-card');
  card.dataset.effectiveStatus = effectiveStatus(item);

  const art = make('div', 'disc-art');
  const src = anime ? item.coverImageUrl : item.posterUrl;
  art.appendChild(make('div', 'disc-none', name));
  if (src) { const img = make('img'); img.src = src; img.alt = ''; img.loading = 'lazy'; img.onerror = () => img.remove(); art.appendChild(img); }
  const facts = anime
    ? [item.format && formatLabel(item.format), item.episodes && `${item.episodes} ep`, fmtMinutes(item.duration), item.startDate, item.studioNames?.[0] && studioLink(item.studioNames[0])]
    : [item.mediaType === 'MOVIE' ? 'Film' : 'TV', item.releaseDate || (item.firstAirDate && `since ${item.firstAirDate}`), item.voteAverage && `★ ${item.voteAverage.toFixed(1)}`];
  const open = make('button', 'disc-open');
  open.type = 'button';
  open.setAttribute('aria-expanded', 'false');
  open.setAttribute('aria-label', `About ${name}`);
  const about = make('div', 'disc-about');
  about.append(make('p', 'disc-genres', item.genres?.join(', ')), make('p', '', plain(item.description || item.overview) || 'No description yet.'));
  const links = anime ? animeLinks(item) : buildBrowseLinks({ tvdb: item.tvdbId, imdb: item.imdbId });
  if (!anime) {
    const a = make('a', 'disc-link', 'Open on TMDB');
    a.href = `https://www.themoviedb.org/${item.mediaType === 'MOVIE' ? 'movie' : 'tv'}/${item.tmdbId}`; a.target = '_blank'; a.rel = 'noopener noreferrer';
    links.appendChild(a);
  }
  about.appendChild(links);
  open.addEventListener('click', () => open.setAttribute('aria-expanded', card.classList.toggle('open')));
  art.append(open, about);

  const title = make('div', 'disc-title', name);
  title.title = [name, item.titleRomaji, item.originalTitle].filter((t, i, a) => t && a.indexOf(t) === i).join('\n');
  const acts = make('div', 'disc-acts');
  for (const [st, label] of [['PLANNED', 'Plan'], ['SKIPPED', 'Skip']]) {
    const b = make('button', `disc-act ${label.toLowerCase()}`, label);
    b.type = 'button';
    b.setAttribute('aria-label', `${label}: ${name}`);
    b.addEventListener('click', () => decide(card, item, st));
    acts.appendChild(b);
  }
  const picker = buildStatusBtn({
    id: String(item.anilistId || item.malId || item.tmdbId),
    currentStatus: 'UNTRACKED', statuses: STATUSES_6,
    onPick: (_wrap, _id, st) => decide(card, item, st),
  });
  const cover = make('div', 'disc-cover'); // outside the art, which cuts off what sticks out: the status flower does
  cover.append(art, picker);
  const follows = make('div', 'disc-follows');
  if (item.followsTitle) {
    const st = (item.followsStatus || '').toLowerCase();
    follows.textContent = `Continues ${item.followsTitle}`;
    if (st) follows.append(' · ', make('b', `st-${st}`, st));
    follows.title = follows.textContent;
  }
  card.append(cover, title, fillFacts(make('div', 'disc-facts'), facts), follows, acts, make('p', 'disc-done'), make('div', 'cand-spinner'));
  return card;
}

function _showSourceBanner(source) {
  let banner = document.getElementById('source-fallback-banner');
  if (source === 'MAL') {
    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'source-fallback-banner';
      banner.className = 'source-fallback-banner';
      banner.textContent = 'AniList is unavailable — showing MyAnimeList data (some fields may differ)';
      resultsEl.parentElement.insertBefore(banner, resultsEl);
    }
    banner.hidden = false;
  } else if (banner) {
    banner.hidden = true;
  }
}

function updateLoadingState() {
  const bar = document.getElementById('loading-bar');
  if (bar) bar.classList.toggle('active', loading);
}

// ── Controls UI ─────────────────────────────────────────

/** Discover or Everything; remembered. Before initBrowse it only says what to open on. */
export function setView(v) {
  if (v === view) return;
  view = v;
  if (!studio) try { localStorage.setItem(VIEW_KEY, v); } catch { /* this visit only */ }
  if (!controlsEl) return;
  activeFilters.clear();
  renderControls();
  loadFresh();
}

function renderControls() {
  controlsEl.innerHTML = '';
  resultsEl.classList.toggle('discover', view === 'discover');

  const views = document.createElement('div');
  views.className = 'view-modes';
  views.setAttribute('role', 'group');
  views.setAttribute('aria-label', 'What to show');
  for (const [v, label] of [['discover', 'Discover'], ['all', 'Everything']]) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = `view-mode${v === view ? ' active' : ''}`;
    b.setAttribute('aria-pressed', v === view);
    b.textContent = label;
    b.title = v === 'discover' ? 'Only what you have not decided on yet' : 'Every title, with its status';
    b.addEventListener('click', () => setView(v));
    views.appendChild(b);
  }
  controlsEl.appendChild(views);

  if (browseType === 'anime') {
    if (studio) renderStudioName(); else { renderSeasonNav(); renderStudioSearch(); }
  } else {  // 'all', 'tv', 'movie'
    renderMonthNav();
  }

  if (view === 'all') { renderFilterBar(); return; }
  const count = document.createElement('span');
  count.id = 'disc-count';
  count.className = 'disc-count';
  controlsEl.appendChild(count);
}

// ── One studio ───────────────────────────────────────────

/** A studio's name on a card: opens what it made. */
function studioLink(name) {
  const b = document.createElement('button');
  b.type = 'button'; b.className = 'browse-studio-link'; b.textContent = name;
  b.title = `Everything by ${name}`;
  b.addEventListener('click', (e) => { e.stopPropagation(); findStudio(name); });
  return b;
}

/** `parts` joined by dots; a part may be an element. */
function fillFacts(el, parts) {
  parts.filter(Boolean).forEach((p, i) => el.append(i ? ' · ' : '', p));
  return el;
}

let studioNo = 0; // only the last studio asked for opens
async function findStudio(name, list = null) {
  if (!name.trim()) return;
  const mine = ++studioNo;
  try {
    const found = await searchStudios(name.trim());
    if (mine !== studioNo) return; // you went on to something else
    const same = found.find((s) => s.name.toLowerCase() === name.trim().toLowerCase());
    if (same || (found.length === 1 && list)) { openStudio(same || found[0]); return; }
    if (!found.length || !list) { showBanner(`AniList has no studio called “${name.trim()}”`, 'info'); return; }
    list.replaceChildren(...found.map((s) => {
      const b = document.createElement('button');
      b.type = 'button'; b.textContent = s.name;
      b.addEventListener('click', () => openStudio(s));
      return b;
    }));
    list.hidden = false;
  } catch (err) { if (mine === studioNo) showBanner(`Studio search failed: ${err.message}`, 'error'); }
}

function openStudio(s) {
  if (!studio) viewBefore = view;
  studio = s;
  view = 'all'; // with what you already have, or the studio would look half empty
  activeFilters.clear();
  renderControls();
  loadFresh();
  window.scrollTo(0, 0);
}

/** Back to the season. */
export function leaveStudio() {
  studioNo += 1;
  if (!studio) return;
  studio = null;
  view = viewBefore;
  activeFilters.clear();
  renderControls();
  loadFresh();
}

function renderStudioName() {
  const box = document.createElement('div'), back = document.createElement('button'), name = document.createElement('strong');
  box.className = 'browse-studio';
  back.type = 'button'; back.className = 'browse-nav-btn'; back.textContent = '◀ Seasons';
  back.addEventListener('click', leaveStudio);
  name.textContent = studio.name;
  box.append(back, name);
  controlsEl.appendChild(box);
}

function renderStudioSearch() {
  const form = document.createElement('form'), input = document.createElement('input'), list = document.createElement('div');
  form.className = 'browse-studio';
  input.type = 'search'; input.className = 'browse-season-select'; input.placeholder = 'Studio…';
  input.setAttribute('aria-label', 'Browse by studio'); input.autocomplete = 'off';
  list.className = 'browse-studio-list'; list.hidden = true;
  form.addEventListener('submit', (e) => { e.preventDefault(); findStudio(input.value, list); });
  input.addEventListener('input', () => { list.hidden = true; });
  form.addEventListener('keydown', (e) => { if (e.key === 'Escape') { list.hidden = true; input.blur(); } });
  form.append(input, list);
  controlsEl.appendChild(form);
}

function renderSeasonNav() {
  const nav = document.createElement('div');
  nav.className = 'browse-season-nav';

  const prevBtn = document.createElement('button');
  prevBtn.className = 'browse-nav-btn';
  prevBtn.textContent = '◀';
  prevBtn.addEventListener('click', () => {
    prevSeason();
    updateSeasonSelect();
    loadFresh();
  });

  const select = document.createElement('select');
  select.className = 'browse-season-select';
  select.id = 'browse-season-select';
  populateSeasonOptions(select);
  select.addEventListener('change', () => {
    const [s, y] = select.value.split(':');
    currentSeason = s;
    currentYear = parseInt(y);
    loadFresh();
  });

  const nextBtn = document.createElement('button');
  nextBtn.className = 'browse-nav-btn';
  nextBtn.id = 'browse-next-btn';
  nextBtn.disabled = !canGoNextSeason();
  nextBtn.textContent = '▶';
  nextBtn.addEventListener('click', () => {
    if (!canGoNextSeason()) return;
    nextSeason();
    updateSeasonSelect();
    loadFresh();
  });

  nav.append(prevBtn, select, nextBtn);
  controlsEl.appendChild(nav);
}

function renderMonthNav() {
  const nav = document.createElement('div');
  nav.className = 'browse-season-nav';

  const prevBtn = document.createElement('button');
  prevBtn.className = 'browse-nav-btn';
  prevBtn.textContent = '◀';
  prevBtn.addEventListener('click', () => {
    prevMonth();
    updateMonthSelect();
    loadFresh();
  });

  const select = document.createElement('select');
  select.className = 'browse-season-select';
  select.id = 'browse-month-select';
  populateMonthOptions(select);
  select.addEventListener('change', () => {
    const [m, y] = select.value.split(':');
    currentMonth = parseInt(m);
    tmdbYear = parseInt(y);
    loadFresh();
  });

  const nextBtn = document.createElement('button');
  nextBtn.className = 'browse-nav-btn';
  nextBtn.id = 'browse-next-btn';
  nextBtn.disabled = !canGoNextMonth();
  nextBtn.textContent = '▶';
  nextBtn.addEventListener('click', () => {
    if (!canGoNextMonth()) return;
    nextMonth();
    updateMonthSelect();
    loadFresh();
  });

  nav.append(prevBtn, select, nextBtn);
  controlsEl.appendChild(nav);
}

function renderFilterBar() {
  const filterBar = document.createElement('div');
  filterBar.className = 'browse-filter-bar';

  // "Not in LCARS" pill
  const nilPill = createFilterPill('NOT_IN_LCARS', 'Not in LCARS', 'var(--faint)');
  filterBar.appendChild(nilPill);

  // Status pills
  const statusColors = {
    WATCHING: 'var(--st-watching)',
    PLANNED: 'var(--st-planning)',
    PAUSED: 'var(--st-paused)',
    COMPLETED: 'var(--st-completed)',
    DROPPED: 'var(--st-dropped)',
    SKIPPED: 'var(--faint)',
  };
  for (const st of STATUSES) {
    const pill = createFilterPill(st, STATUS_LABELS[st] || st, statusColors[st]);
    filterBar.appendChild(pill);
  }

  controlsEl.appendChild(filterBar);
}

function createFilterPill(value, label, color) {
  const pill = document.createElement('button');
  pill.className = 'bf-pill';
  pill.dataset.status = value;
  if (activeFilters.has(value)) pill.classList.add('active');
  pill.style.setProperty('--pill-color', color);

  const dot = document.createElement('span');
  dot.className = 'bf-dot';
  dot.style.background = color;
  pill.append(dot, label);

  pill.addEventListener('click', () => {
    if (activeFilters.has(value)) {
      activeFilters.delete(value);
    } else {
      activeFilters.add(value);
    }
    pill.classList.toggle('active', activeFilters.has(value));
    applyFilters();
  });

  return pill;
}

function populateSeasonOptions(select) {
  const maxYear = new Date().getFullYear() + 2;
  const minYear = 2020;
  const opts = [];
  for (let y = maxYear; y >= minYear; y--) {
    for (let s = SEASONS.length - 1; s >= 0; s--) {
      const season = SEASONS[s];
      const val = `${season}:${y}`;
      const label = `${SEASON_LABELS[season]} ${y}`;
      opts.push({ val, label });
    }
  }
  for (const o of opts) {
    const opt = document.createElement('option');
    opt.value = o.val;
    opt.textContent = o.label;
    select.appendChild(opt);
  }
  select.value = `${currentSeason}:${currentYear}`;
}

function populateMonthOptions(select) {
  const maxYear = new Date().getFullYear() + 2;
  const minYear = 2020;
  const opts = [];
  for (let y = maxYear; y >= minYear; y--) {
    for (let m = 12; m >= 1; m--) {
      const val = `${m}:${y}`;
      const label = `${MONTH_FULL[m]} ${y}`;
      opts.push({ val, label });
    }
  }
  for (const o of opts) {
    const opt = document.createElement('option');
    opt.value = o.val;
    opt.textContent = o.label;
    select.appendChild(opt);
  }
  select.value = `${currentMonth}:${tmdbYear}`;
}

function updateSeasonSelect() {
  const select = document.getElementById('browse-season-select');
  if (select) select.value = `${currentSeason}:${currentYear}`;
  const nextBtn = document.getElementById('browse-next-btn');
  if (nextBtn) nextBtn.disabled = !canGoNextSeason();
}

function updateMonthSelect() {
  const select = document.getElementById('browse-month-select');
  if (select) select.value = `${currentMonth}:${tmdbYear}`;
  const nextBtn = document.getElementById('browse-next-btn');
  if (nextBtn) nextBtn.disabled = !canGoNextMonth();
}

function loadFresh() {
  studioNo += 1;
  currentPage = 1;
  items = [];
  hasNextPage = false;
  resultsEl.innerHTML = '';
  fetchPage(1);
}

// ── Card rendering ───────────────────────────────────────

function renderCards() {
  resultsEl.innerHTML = '';

  if (!items.length && !hasNextPage) {
    const emptyLabel = studio ? 'AniList lists nothing by this studio' : browseType === 'anime'
      ? 'No anime found for this season'
      : `No ${browseType === 'tv' ? 'TV shows' : browseType === 'movie' ? 'movies' : 'TV shows or movies'} found for this month`;
    resultsEl.innerHTML = `<div class="add-empty">${emptyLabel}</div>`;
    return;
  }

  for (const item of items) {
    const card = browseType === 'anime'
      ? createAnimeCard(item)
      : createTmdbCard(item);  // 'all', 'tv', 'movie' all use TMDB cards
    resultsEl.appendChild(card);
  }

  // Load more button
  if (hasNextPage) {
    const moreBtn = document.createElement('button');
    moreBtn.className = 'browse-load-more';
    moreBtn.textContent = 'Load more';
    moreBtn.addEventListener('click', () => {
      if (!loading) fetchPage(currentPage + 1);
    });
    resultsEl.appendChild(moreBtn);
  }

  applyFilters();
}

// ── Service link strip for browse cards ──────────────────

/**
 * Build a horizontal row of service-logo links for a browse card.
 * ids: { anilist, mal, tvdb, tmdb } — values are string/number IDs or falsy.
 * Returns a DOM element.
 */
function buildBrowseLinks(ids) {
  const strip = document.createElement('div');
  strip.className = 'browse-links';

  for (const def of BROWSE_SVC_DEFS) {
    const id = ids[def.key];
    if (!id) continue;
    const url = def.urlTpl.replace('{id}', id);

    const a = document.createElement('a');
    a.className = `svc ${def.cls} on`;
    a.href = url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    if (def.svg) {
      a.innerHTML = def.svg;
    } else {
      a.textContent = def.label.slice(0, 3).toUpperCase();
      a.style.fontSize = '9px';
      a.style.fontWeight = '700';
      a.style.lineHeight = '1';
      a.style.display = 'inline-flex';
      a.style.alignItems = 'center';
      a.style.justifyContent = 'center';
    }

    a.dataset.svcLabel = def.label;
    a.dataset.svcId = String(id);
    a.dataset.svcUrl = url;
    a.dataset.svcPreview = def.preview ? '1' : '';

    // Hover: small tooltip with label + id
    a.addEventListener('mouseenter', showLinkTooltip);
    a.addEventListener('mouseleave', hideLinkTooltip);

    // Click: if previewable, open the preview pane instead of navigating
    if (def.preview) {
      a.addEventListener('click', openPreviewPane);
    }

    strip.appendChild(a);
  }
  return strip;
}

// ── Tooltip (small, on hover) ────────────────────────────
let _linkTip = null;

function showLinkTooltip(e) {
  const anchor = e.currentTarget;
  if (!_linkTip) {
    _linkTip = document.createElement('div');
    _linkTip.className = 'browse-link-tip';
    document.body.appendChild(_linkTip);
  }
  const canPreview = anchor.dataset.svcPreview;
  _linkTip.innerHTML = `
    <strong>${anchor.dataset.svcLabel}</strong>
    <span class="tip-id">${anchor.dataset.svcId}</span>
    <span class="tip-hint">${canPreview ? 'Click to preview' : 'Opens in new tab'}</span>
  `;
  _linkTip.hidden = false;

  const rect = anchor.getBoundingClientRect();
  _linkTip.style.left = `${rect.left + rect.width / 2}px`;
  _linkTip.style.top = `${rect.bottom + 6}px`;
}

function hideLinkTooltip() {
  if (_linkTip) _linkTip.hidden = true;
}

// ── Preview pane (iframe, for TVDB/IMDB/TMDB) ───────────
let _previewPane = null;

function _ensurePreviewPane() {
  if (_previewPane) return _previewPane;
  const pane = document.createElement('div');
  pane.className = 'browse-preview-pane';
  pane.hidden = true;
  pane.innerHTML = `
    <div class="preview-header">
      <span class="preview-title"></span>
      <a class="preview-open" target="_blank" rel="noopener noreferrer" title="Open in new tab">↗</a>
      <button class="preview-close" title="Close">✕</button>
    </div>
    <iframe class="preview-frame" sandbox="allow-scripts allow-same-origin" referrerpolicy="no-referrer"></iframe>
  `;
  pane.querySelector('.preview-close').addEventListener('click', closePreviewPane);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closePreviewPane();
  });
  document.body.appendChild(pane);
  _previewPane = pane;
  return pane;
}

function openPreviewPane(e) {
  e.preventDefault();
  e.stopPropagation();
  hideLinkTooltip();

  const anchor = e.currentTarget;
  const url = anchor.dataset.svcUrl;
  const label = anchor.dataset.svcLabel;
  const id = anchor.dataset.svcId;

  const pane = _ensurePreviewPane();
  pane.querySelector('.preview-title').textContent = `${label} · ${id}`;
  pane.querySelector('.preview-open').href = url;
  const iframe = pane.querySelector('.preview-frame');
  iframe.src = url;
  pane.hidden = false;
}

function closePreviewPane() {
  if (!_previewPane) return;
  _previewPane.hidden = true;
  // Stop loading / free resources
  _previewPane.querySelector('.preview-frame').src = 'about:blank';
}

// ── Anime card (AniList data) ────────────────────────────

function createAnimeCard(item) {
  const card = document.createElement('div');
  card.className = 'browse-card';
  card.dataset.anilistId = item.anilistId || '';
  card.dataset.malId = item.malId || '';

  const eff = effectiveStatus(item);
  card.dataset.effectiveStatus = eff;
  if (eff !== 'NOT_IN_LCARS') {
    card.classList.add('tracked');
    card.style.setProperty('--tracked-color', statusColor(eff));
  }

  // Auto-added unconfirmed badge
  if (item.lcarsSeasonSource && !item.lcarsSeasonMatched) {
    const badge = document.createElement('div');
    badge.className = 'browse-auto-badge';
    badge.textContent = 'auto-added';
    if (item.lcarsShowId) {
      badge.title = 'This season was auto-detected — confirm or correct the mapping on the show page';
    } else {
      // no TVDB id, so no show and no show page yet: the TVDB id goes in on the Lists page
      badge.title = 'Added without a TVDB id, so it has no show page yet — click to enter its TVDB id on the Lists page';
      badge.style.cursor = 'pointer';
      badge.addEventListener('click', (e) => {
        e.stopPropagation();
        location.href = 'list.html#individual-seasons';
      });
    }
    card.appendChild(badge);
  }

  // Cover art
  const cover = document.createElement('div');
  cover.className = 'browse-cover';
  if (item.coverImageUrl) {
    cover.style.backgroundImage = `url(${item.coverImageUrl})`;
  }
  card.appendChild(cover);

  // Body
  const body = document.createElement('div');
  body.className = 'browse-body';

  // Title
  const title = document.createElement('div');
  title.className = 'browse-title';
  title.textContent = item.titleEnglish || item.titleRomaji || item.titleNative || '(Untitled)';
  if (item.titleRomaji && item.titleEnglish && item.titleRomaji !== item.titleEnglish) {
    title.title = item.titleRomaji;
  }
  body.appendChild(title);

  // Meta line: format · episodes · studio · start date
  const meta = document.createElement('div');
  meta.className = 'browse-meta';
  const metaParts = [];
  if (item.format) metaParts.push(formatLabel(item.format));
  if (item.episodes) metaParts.push(`${item.episodes} ep`);
  if (item.duration) metaParts.push(fmtMinutes(item.duration));
  if (item.studioNames?.length) metaParts.push(studioLink(item.studioNames[0]));
  if (item.startDate) metaParts.push(item.startDate);
  fillFacts(meta, metaParts);
  body.appendChild(meta);

  // Genres
  if (item.genres?.length) {
    const genres = document.createElement('div');
    genres.className = 'browse-genres';
    genres.textContent = item.genres.join(', ');
    body.appendChild(genres);
  }

  // Synopsis (scrollable)
  if (item.description) {
    const synopsis = document.createElement('div');
    synopsis.className = 'browse-synopsis';
    synopsis.textContent = plainText(item.description);
    body.appendChild(synopsis);
  }

  // Service links (AniList, MAL, TVDB, IMDB, TMDB)
  const links = animeLinks(item);
  body.appendChild(links);

  // Radial status picker on cover
  const picker = buildStatusBtn({
    id: item.anilistId || `mal-${item.malId}`,
    currentStatus: eff === 'NOT_IN_LCARS' ? 'UNTRACKED' : eff,
    statuses: STATUSES_6,
    onPick: (_wrap, _id, st) => onAnimeChipClick(card, item, st),
  });
  card.style.position = 'relative';
  card.appendChild(picker);

  // Spinner
  const spinner = document.createElement('div');
  spinner.className = 'cand-spinner';
  card.appendChild(spinner);

  itemLink(body, item);
  card.appendChild(body);
  return card;
}

// ── TMDB card (TV/Movie data) ────────────────────────────

function createTmdbCard(item) {
  const card = document.createElement('div');
  card.className = 'browse-card';
  card.dataset.tmdbId = item.tmdbId;

  const eff = effectiveStatus(item);
  card.dataset.effectiveStatus = eff;
  if (eff !== 'NOT_IN_LCARS') {
    card.classList.add('tracked');
    card.style.setProperty('--tracked-color', statusColor(eff));
  }

  // Poster
  const cover = document.createElement('div');
  cover.className = 'browse-cover';
  if (item.posterUrl) {
    cover.style.backgroundImage = `url(${item.posterUrl})`;
  }
  card.appendChild(cover);

  // Body
  const body = document.createElement('div');
  body.className = 'browse-body';

  // Title
  const title = document.createElement('div');
  title.className = 'browse-title';
  title.textContent = item.title;
  if (item.originalTitle && item.originalTitle !== item.title) {
    title.title = item.originalTitle;
  }
  body.appendChild(title);

  // Meta line
  const meta = document.createElement('div');
  meta.className = 'browse-meta';
  const metaParts = [];
  metaParts.push(item.mediaType === 'MOVIE' ? 'Movie' : 'TV');
  if (item.releaseDate) metaParts.push(item.releaseDate);
  if (item.firstAirDate) metaParts.push(`Since ${item.firstAirDate}`);
  if (item.voteAverage) metaParts.push(`★ ${item.voteAverage.toFixed(1)}`);
  meta.textContent = metaParts.join(' · ');
  body.appendChild(meta);

  // Overview
  if (item.overview) {
    const synopsis = document.createElement('div');
    synopsis.className = 'browse-synopsis';
    synopsis.textContent = plainText(item.overview);
    body.appendChild(synopsis);
  }

  // Service links (TMDB)
  const tmdbUrlBase = item.mediaType === 'MOVIE'
    ? 'https://www.themoviedb.org/movie/'
    : 'https://www.themoviedb.org/tv/';
  const links = buildBrowseLinks({
    tmdb: item.tmdbId,
  });
  // Fix TMDB URL for movies (the default template uses /tv/)
  if (item.mediaType === 'MOVIE') {
    const tmdbLink = links.querySelector('.svc-tmdb');
    if (tmdbLink) {
      const movieUrl = `${tmdbUrlBase}${item.tmdbId}`;
      tmdbLink.href = movieUrl;
      tmdbLink.dataset.svcUrl = movieUrl;
    }
  }
  body.appendChild(links);

  // Radial status picker on cover
  const picker = buildStatusBtn({
    id: String(item.tmdbId),
    currentStatus: eff === 'NOT_IN_LCARS' ? 'UNTRACKED' : eff,
    statuses: STATUSES_6,
    onPick: (_wrap, _id, st) => onTmdbChipClick(card, item, st),
  });
  card.style.position = 'relative';
  card.appendChild(picker);

  // Spinner
  const spinner = document.createElement('div');
  spinner.className = 'cand-spinner';
  card.appendChild(spinner);

  itemLink(body, item);
  card.appendChild(body);
  return card;
}

function formatLabel(fmt) {
  const labels = {
    TV: 'TV', TV_SHORT: 'Short', MOVIE: 'Movie',
    SPECIAL: 'Special', OVA: 'OVA', ONA: 'ONA',
  };
  return labels[fmt] || fmt;
}

function statusColor(status) {
  const colors = {
    WATCHING: 'var(--st-watching)',
    PLANNED: 'var(--st-planning)',
    PAUSED: 'var(--st-paused)',
    COMPLETED: 'var(--st-completed)',
    DROPPED: 'var(--st-dropped)',
    SKIPPED: 'var(--faint)',
  };
  return colors[status] || 'var(--accent)';
}

// ── Filtering ────────────────────────────────────────────

function applyFilters() {
  if (!resultsEl) return;
  const cards = resultsEl.querySelectorAll('.browse-card');
  for (const card of cards) {
    if (activeFilters.size === 0) {
      card.hidden = false;
    } else {
      card.hidden = !activeFilters.has(card.dataset.effectiveStatus);
    }
  }
}

// ── Anime chip click (add / status change) ───────────────

async function onAnimeChipClick(card, item, status) {
  if (loading && view === 'all') return; // that view redraws its cards; Discover only adds some

  const eff = effectiveStatus(item);
  if (eff === status) return;

  // Season-level match: change season status
  if (item.lcarsSeasonId) {
    card.classList.add('loading');
    try {
      await withConfirmation((c, later) => setSeasonStatus(item.lcarsSeasonId, status, c, later));
      item.lcarsSeasonStatus = status;
      refreshCard(card, item);
      showBanner(`Season status → ${STATUS_LABELS[status]}`, 'ok');
    } catch (err) {
      showBanner(`Status change failed: ${err.message}`, 'error');
    } finally {
      card.classList.remove('loading');
    }
    return;
  }

  if (item.settled) {
    showBanner('Just decided: reload the page to change it', 'info');
    return;
  }

  // Show-level match: change show status. An entry that is only recorded as skipped is in no list:
  // un-skipping it adds it, below.
  if (item.lcarsShowId && item.lcarsStatus !== 'SKIPPED') {
    card.classList.add('loading');
    try {
      await withConfirmation((c) => setStatus(item.lcarsShowId, status, c));
      item.lcarsStatus = status;
      refreshCard(card, item);
      showBanner(`Status → ${STATUS_LABELS[status]}`, 'ok');
    } catch (err) {
      showBanner(`Status change failed: ${err.message}`, 'error');
    } finally {
      card.classList.remove('loading');
    }
    return;
  }

  // Not in LCARS — add it (or skip it)
  card.classList.add('loading');
  try {
    const mediaShape = item.format === 'MOVIE' ? 'MOVIE' : 'EPISODIC';
    const input = {
      mediaShape,
      trackingSpace: 'ANIME',
      primaryTitle: item.titleEnglish ? 'ENGLISH' : 'ROMAJI',
      titleEnglish: item.titleEnglish || undefined,
      titleRomaji: item.titleRomaji || undefined,
      titleNative: item.titleNative || undefined,
      anilistId: item.anilistId || undefined,
      malId: item.malId || undefined,
    };

    let show;
    if (status !== 'SKIPPED') input.wantedStatus = status;

    if (status === 'SKIPPED') {
      show = await skipShow(input);
      item.lcarsShowId = show.id;
      item.lcarsStatus = (show.status || 'SKIPPED').toUpperCase();
      refreshCard(card, item);
      showBanner(show.status === 'skipped' ? 'Skipped' : `Already ${STATUS_LABELS[item.lcarsStatus] || show.status}`, 'ok');
      card.classList.remove('loading');
      return;
    }

    if (status === 'COMPLETED' || status === 'DROPPED') {
      try {
        show = await addShow(input);
      } catch (err) {
        const handled = await handleAddError(err, card, item, input, status);
        if (handled) return;
        throw err;
      }
      if (show.status !== status) {
        await withConfirmation((c) => setStatus(show.id, status, c));
        show.status = status;
      }
    } else {
      const title = item.titleEnglish || item.titleRomaji;
      let arrInput = { ...input };
      if (status === 'PAUSED') arrInput.unmonitored = true;

      // Sonarr/Radarr candidate search — try exact title first, then
      // strip season suffixes ("Sasaki and Peeps Season 2" → base title)
      // since Sonarr indexes the series under the base name.
      try {
        let match = bestMatchingCandidate(title, await searchArrCandidates(mediaShape, title));
        const base = stripSeasonSuffix(title);
        if (!match && base !== title) {
          match = bestMatchingCandidate(title, await searchArrCandidates(mediaShape, base));
        }
        if (match) {
          // A title-search hit is a guess (R3.7): LCARS confirms it or asks you.
          if (match.tvdbId) arrInput.tvdbCandidateId = match.tvdbId;
          if (match.tmdbId) arrInput.tmdbId = match.tmdbId;
        }
      } catch {
        // Sonarr/Radarr search failed — proceed without external IDs
      }

      try {
        const result = await addShowWithArr(arrInput);
        show = result.show;
      } catch (err) {
        const handled = await handleAddError(err, card, item, arrInput, status);
        if (handled) return;
        throw err;
      }

      if (show.status !== status && status !== 'PLANNED') {
        await withConfirmation((c) => setStatus(show.id, status, c));
        show.status = status;
      }
    }

    item.lcarsShowId = show.id;
    item.lcarsStatus = show.status || status;
    refreshCard(card, item);
    remindKeep(show.id);  // an already-aired show may be auto-cleaned: offer the keep tag
    showBanner(`Added: ${show.displayTitle} [${STATUS_LABELS[status]}]`, 'ok');

  } catch (err) {
    showBanner(`Add failed: ${err.message}`, 'error');
  } finally {
    card.classList.remove('loading');
  }
}

/**
 * Shared error handler for addShow / addShowWithArr errors.
 * Returns true if the error was handled (caller should return),
 * false if the error should be re-thrown.
 */
async function handleAddError(err, card, item, input, status) {
  // PLAN-CODE 8.8: a TVDB link nothing confirmed — you look, then it's yours.
  const check = parseTvdbCheck(err.message);
  if (check) {
    card.classList.remove('loading');
    if (!(await confirmTvdbCheck(check))) {
      showBanner('Not added', 'info');
      return true;
    }
    card.classList.add('loading');
    const { tvdbCandidateId, ...rest } = input;
    const retry = { ...rest, tvdbId: check.tvdbId };
    if (check.mismatches?.length) retry.tvdbMismatchAcknowledged = true;
    const result = await addShowWithArr(retry);
    const show = result.show;
    if (show.status !== status && status !== 'PLANNED') {
      await withConfirmation((c) => setStatus(show.id, status, c));
    }
    item.lcarsShowId = show.id;
    item.lcarsStatus = status;
    refreshCard(card, item);
    showBanner(`Added: ${show.displayTitle} [${STATUS_LABELS[status]}]`, 'ok');
    card.classList.remove('loading');
    return true;
  }
  // No TVDB id yet → saved as an individual season: a success.
  const indiv = parseIndividualSeason(err.message);
  if (indiv) {
    if (status !== 'PLANNED' || indiv.existing) {
      await withConfirmation((c) => setSeasonStatus(indiv.seasonId, status, c));
    }
    item.lcarsSeasonId = indiv.seasonId;
    item.lcarsSeasonStatus = status;
    refreshCard(card, item);
    showBanner(indiv.existing ? 'Already an individual season'
      : 'Added as an individual season — TVDB doesn\'t have it yet', 'ok');
    card.classList.remove('loading');
    return true;
  }
  // Already tracked — not an error: show the status it really has.
  const tracked = err.message.match(/already tracked \(show ([^)]+)\)/);
  if (tracked) {
    item.lcarsShowId = tracked[1];
    item.lcarsStatus = (await fetchShow(tracked[1])).status;
    refreshCard(card, item);
    showBanner('Already tracked', 'info');
    card.classList.remove('loading');
    return true;
  }

  // Sequel detected — ask user to confirm season attach.
  const sequel = parseSequelError(err.message);
  if (sequel?.place) {
    const placed = await settlePlace(sequel, {
      name: item.titleEnglish || item.titleRomaji || item.titleNative, status, skipInput: input,
      onBusy: (on) => card.classList.toggle('loading', on),
    });
    if (placed?.later || placed?.removed) {
      item.inReview = !!placed.later;
      item.removed = !!placed.removed;
      refreshCard(card, item);
      showBanner(placed.message, 'info');
    } else if (placed) {
      item.lcarsSeasonId = placed.seasonId;
      item.lcarsSeasonStatus = placed.seasonId ? placed.status : null;
      item.lcarsShowId = placed.showId;
      item.lcarsStatus = placed.status;
      item.settled = !placed.seasonId;
      refreshCard(card, item);
      showBanner(placed.message, 'ok');
    } else {
      showBanner('Cancelled: nothing was changed', 'info');
    }
    card.classList.remove('loading');
    return true;
  }
  if (sequel) {
    const choice = await confirmSequelAttach(sequel);
    if (choice === 'attach') {
      await attachSequel(sequel);
      if (status !== 'PLANNED') {
        await withConfirmation((c) => setStatus(sequel.parentShowId, status, c));
      }
      showBanner(
        `Attached as Season ${sequel.nextSeason} of ${sequel.parentTitle}`,
        'ok',
      );
      item.lcarsShowId = sequel.parentShowId;
      item.lcarsStatus = status;
      refreshCard(card, item);
    } else if (choice === 'separate') {
      // Genuinely a different show — input is already AniList+MAL only
      // (no tvdbId/tmdbId in the anime add path), so no field stripping
      // needed. skipSequelCheck (2026-09-22): a human already said no
      // to this exact detection once — resubmitting without it used to
      // hit the same check again and loop back into the same dialog
      // instead of actually adding as a separate show.
      const show = await addShow({ ...input, skipSequelCheck: true });
      if (show.status !== status && status !== 'PLANNED') {
        await withConfirmation((c) => setStatus(show.id, status, c));
        show.status = status;
      }
      item.lcarsShowId = show.id;
      item.lcarsStatus = show.status || status;
      refreshCard(card, item);
      showBanner(`Added: ${show.displayTitle} as separate show [${STATUS_LABELS[status]}]`, 'ok');
    } else if (choice === 'wrong_parent') {
      // Auto-detection found A relation, just not the right one — let
      // the human point at the actual parent directly instead of
      // forcing "attach to the wrong show" vs "lose the relationship."
      const chosen = await pickCorrectParent();
      if (chosen) {
        const attached = await attachSequelToChosenParent(
          chosen.id, sequel.sequelAnilistId, sequel.sequelMalId,
        );
        if (status !== 'PLANNED') {
          await withConfirmation((c) => setStatus(attached.parentShowId, status, c));
        }
        showBanner(
          `Attached as Season ${attached.nextSeason} of ${attached.parentTitle}`,
          'ok',
        );
        item.lcarsShowId = attached.parentShowId;
        item.lcarsStatus = status;
        refreshCard(card, item);
      } else {
        showBanner('Cancelled', 'info');
      }
    } else {
      showBanner('Cancelled', 'info');
    }
    card.classList.remove('loading');
    return true;
  }

  // Later season of untracked franchise — offer to add S1.
  const laterSeason = parseLaterSeasonError(err.message);
  if (laterSeason) {
    const ok = await confirmAddSeason1(laterSeason);
    if (ok) {
      const s1Input = {
        mediaShape: input.mediaShape,
        trackingSpace: input.trackingSpace,
        primaryTitle: laterSeason.s1TitleEnglish ? 'ENGLISH' : 'ROMAJI',
        titleEnglish: laterSeason.s1TitleEnglish || undefined,
        titleRomaji: laterSeason.s1TitleRomaji || undefined,
        anilistId: laterSeason.s1AnilistId,
        malId: laterSeason.s1MalId || undefined,
      };
      const show = await addShow(s1Input);
      if (show.status !== status && status !== 'PLANNED') {
        await withConfirmation((c) => setStatus(show.id, status, c));
        show.status = status;
      }
      item.lcarsShowId = show.id;
      item.lcarsStatus = show.status || status;
      refreshCard(card, item);
      const title = laterSeason.s1TitleEnglish || laterSeason.s1TitleRomaji;
      showBanner(`Added: ${title} [${STATUS_LABELS[status]}]`, 'ok');
    } else {
      showBanner('Cancelled', 'info');
    }
    card.classList.remove('loading');
    return true;
  }

  return false;
}

// ── TMDB chip click (add / status change) ────────────────

async function onTmdbChipClick(card, item, status) {
  if (loading && view === 'all') return; // that view redraws its cards; Discover only adds some

  const eff = effectiveStatus(item);
  if (eff === status) return;

  // Already tracked: change show status (only recorded as skipped: un-skipping it adds it, below)
  if (item.lcarsShowId && item.lcarsStatus !== 'SKIPPED') {
    card.classList.add('loading');
    try {
      await withConfirmation((c) => setStatus(item.lcarsShowId, status, c));
      item.lcarsStatus = status;
      refreshCard(card, item);
      showBanner(`Status → ${STATUS_LABELS[status]}`, 'ok');
    } catch (err) {
      showBanner(`Status change failed: ${err.message}`, 'error');
    } finally {
      card.classList.remove('loading');
    }
    return;
  }

  // Not in LCARS — add it (or skip it)
  card.classList.add('loading');
  try {
    const mediaShape = item.mediaType === 'MOVIE' ? 'MOVIE' : 'EPISODIC';
    const input = {
      mediaShape,
      trackingSpace: 'TV',
      primaryTitle: 'ENGLISH',
      titleEnglish: item.title,
      tmdbId: item.tmdbId,
    };

    let show;

    if (status === 'SKIPPED') {
      show = await skipShow(input);
      item.lcarsShowId = show.id;
      item.lcarsStatus = (show.status || 'SKIPPED').toUpperCase();
      refreshCard(card, item);
      showBanner(show.status === 'skipped' ? 'Skipped' : `Already ${STATUS_LABELS[item.lcarsStatus] || show.status}`, 'ok');
      card.classList.remove('loading');
      return;
    }

    if (status === 'COMPLETED' || status === 'DROPPED') {
      try {
        show = await addShow(input);
      } catch (err) {
        const handled = await handleAddError(err, card, item, input, status);
        if (handled) return;
        throw err;
      }
      if (show.status !== status) {
        await withConfirmation((c) => setStatus(show.id, status, c));
        show.status = status;
      }
    } else {
      let arrInput = { ...input };
      if (status === 'PAUSED') arrInput.unmonitored = true;

      // For TV shows, search arr for tvdbId since Sonarr needs it
      if (mediaShape === 'EPISODIC') {
        try {
          let candidates = await searchArrCandidates(mediaShape, item.title);
          if (!candidates.length) {
            const base = stripSeasonSuffix(item.title);
            if (base !== item.title) {
              candidates = await searchArrCandidates(mediaShape, base);
            }
          }
          const match = bestMatchingCandidate(item.title, candidates);
          if (match) {
            // A title-search hit is a guess (R3.7): LCARS confirms it or asks you.
            if (match.tvdbId) arrInput.tvdbCandidateId = match.tvdbId;
            if (match.tmdbId) arrInput.tmdbId = match.tmdbId;
          }
        } catch {
          // Sonarr search failed
        }
      }

      try {
        const result = await addShowWithArr(arrInput);
        show = result.show;
      } catch (err) {
        const handled = await handleAddError(err, card, item, arrInput, status);
        if (handled) return;
        throw err;
      }

      if (show.status !== status && status !== 'PLANNED') {
        await withConfirmation((c) => setStatus(show.id, status, c));
        show.status = status;
      }
    }

    item.lcarsShowId = show.id;
    item.lcarsStatus = show.status || status;
    refreshCard(card, item);
    remindKeep(show.id);  // an already-aired show may be auto-cleaned: offer the keep tag
    showBanner(`Added: ${show.displayTitle} [${STATUS_LABELS[status]}]`, 'ok');

  } catch (err) {
    showBanner(`Add failed: ${err.message}`, 'error');
  } finally {
    card.classList.remove('loading');
  }
}

/** "Open in Starfleet" on a card, once the show is there (user 2026-12-30); without one, none. An entry
 *  TheTVDB does not have yet has no show page: `waiting` opens its place on the List page (user 2026-12-31). */
export function showPageLink(host, showId, waiting = false) {
  host.querySelector('.sf-open')?.remove();
  if (!showId && !waiting) return;
  const a = document.createElement('a');
  a.className = 'sf-open';
  a.href = showId ? `show.html?id=${encodeURIComponent(showId)}` : 'list.html#individual-seasons';
  if (!showId) a.title = 'TheTVDB does not have it yet, so it has no page of its own: this opens the list of what is waiting';
  a.textContent = 'Open in Starfleet →';
  a.addEventListener('click', (e) => e.stopPropagation());
  host.appendChild(a);
}
/** The link on an item's card: its show, or the waiting list for a season with no show. */
function itemLink(host, item) {
  const here = !item.removed && effectiveStatus(item) !== 'NOT_IN_LCARS';
  showPageLink(host, here ? item.lcarsShowId : null, here && !!item.lcarsSeasonId);
}

function refreshCard(card, item) {
  const eff = effectiveStatus(item);
  card.dataset.effectiveStatus = eff;
  card.classList.toggle('tracked', eff !== 'NOT_IN_LCARS');
  if (eff !== 'NOT_IN_LCARS') {
    card.style.setProperty('--tracked-color', statusColor(eff));
  }
  // Update radial picker
  const wrap = card.querySelector('.status-btn-wrap');
  if (wrap) {
    refreshStatusBtn(wrap, eff === 'NOT_IN_LCARS' ? 'PLANNED' : eff, STATUSES_6);
    wrap.style.opacity = eff === 'NOT_IN_LCARS' ? '0.5' : '';
  }
  const done = card.querySelector('.disc-done');
  if (done) {
    done.textContent = item.removed ? 'Removed' : item.inReview ? 'Waiting in Reviews' : PICKER_LABELS[eff] || '';
    if (item.inReview || item.removed) card.classList.add('tracked');
    countDiscover();
  }
  itemLink(card.querySelector('.browse-body') || card, item);
  // Re-apply filters in case status changed visibility
  applyFilters();
}

// ── Public API ───────────────────────────────────────────

/**
 * Set the browse type and refresh. Called when type buttons
 * are clicked in browse mode.
 * @param {'anime'|'tv'|'movie'} type
 */
export function setBrowseType(type) {
  if (type === browseType) return;
  browseType = type;
  studioNo += 1;
  if (studio) { studio = null; view = viewBefore; }

  // Reset navigation state
  if (type === 'anime') {
    const def = defaultSeasonYear();
    currentSeason = def.season;
    currentYear = def.year;
  } else {  // 'all', 'tv', 'movie'
    const def = currentMonthYear();
    currentMonth = def.month;
    tmdbYear = def.year;
  }

  currentPage = 1;
  items = [];
  hasNextPage = false;
  activeFilters.clear();

  renderControls();
  fetchPage(1);
}

/**
 * Initialize browse mode. Called when user switches to Browse tab.
 * @param {HTMLElement} results - the #browse-results container
 * @param {HTMLElement} controls - the .browse-controls container
 * @param {'anime'|'all'|'tv'|'movie'} [type] - initial browse type
 */
export function initBrowse(results, controls, type) {
  resultsEl = results;
  controlsEl = controls;

  browseType = type || 'anime';

  if (browseType === 'anime') {
    const def = defaultSeasonYear();
    currentSeason = def.season;
    currentYear = def.year;
  } else {  // 'all', 'tv', 'movie'
    const def = currentMonthYear();
    currentMonth = def.month;
    tmdbYear = def.year;
  }

  currentPage = 1;
  items = [];
  hasNextPage = false;
  activeFilters.clear();

  renderControls();
  fetchPage(1);
}

/**
 * Tear down browse mode. Called when user switches away from Browse tab.
 */
export function teardownBrowse() {
  fetchNo += 1;
  loading = false;
  seenEnd?.disconnect();
  if (resultsEl) resultsEl.innerHTML = '';
  if (controlsEl) controlsEl.innerHTML = '';
  items = [];
  activeFilters.clear();
}
