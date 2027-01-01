/* The List page: every tracked show and season from one query (`listPage`), filtered, sorted and
 * counted here. Views of your own are kept on the server (filter presets); the last filters, per browser. */
import { ask } from './dialog.js?v=2';
import { bootstrapConfig, getConfig, applyAppName } from './config.js?v=7';
import { initSearch } from './search.js?v=27';
import { gql, setStatus, setSeasonStatus, setScore, setSeasonScore, fetchBacklog, fetchRecentGrabs } from './api.js?v=49';
import { buildSvcStrip, fetchTmdbPoster, showBanner, hideBanner, launchMpv, episodeCtx, onWatchToggle } from './calendar.js?v=104';
import { parseScore, wheelScore } from './score-input.js?v=1';
import { attachInfo } from './cards-v2.js?v=26';
import { buildStatusBtn, refreshStatusBtn, withConfirmation, STATUS_LABELS, STATUS_COLOR } from './status-picker.js?v=4';
import { loadIndividualSeasons } from './individual-seasons.js?v=29';
import { startDownload } from './downloads.js?v=7';
import { fmtMinutes } from './minutes.js?v=1';
import { openWatchLog } from './watch-log.js?v=2';
import { _downloadSvg } from './icons.js?v=18';

applyAppName();
await bootstrapConfig();
initSearch();

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const cfg = getConfig() || {};
const LIVE = ['WATCHING', 'COMPLETED', 'PLANNED', 'PAUSED'];
const ALL = [...LIVE, 'DROPPED'];
const TYPES = ['anime', 'tv', 'movie'];
const TYPE_LABEL = { anime: 'Anime', tv: 'TV', movie: 'Film' };
const PAGE = 90;

/* ── Data ── */
const norm = (t) => t.toLowerCase().normalize('NFKD').replace(/[\u0300-\u036f]/g, '').replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
const avg = (a) => (a.length ? a.reduce((x, y) => x + y, 0) / a.length : null);
const range = (a, b) => { const r = []; for (let y = a; y <= b; y++) r.push(y); return r; };
const asLink = ([service, externalId, url]) => ({ service, externalId, url });
const seasonal = (e) => e.service === 'anilist' || e.service === 'mal';
let shows = [], ITEMS = { show: [], season: [] }, grabs = new Map(), grabsLoaded = false;
let YEARS = [], GENRES = [], STUDIOS = [];

const showItem = (s) => ({ key: s.id, show: s, season: null, title: s.title, status: s.status, ext: s.ext,
  score: s.score ?? avg(s.seasons.map((x) => x.score).filter((x) => x != null)),
  poster: s.poster, first: s.first, last: s.last, years: s.years, total: s.total, watched: s.watched, here: s.here, ready: s.ready, due: s.due, next: s.next, lw: s.lw, done: s.done, added: s.added, airing: s.airing });
const seasonItem = (s, x) => ({ key: x.id, show: s, season: x, title: s.title, sub: `Season ${x.n}`, status: x.status,
  ext: [...s.ext.filter((e) => !seasonal(e)), ...x.ext], // AniList and MAL: this season's own entry
  score: x.score, poster: x.poster || s.poster, first: x.first, last: x.last, years: x.first ? range(+x.first.slice(0, 4), +x.last.slice(0, 4)) : [],
  total: x.total, watched: x.watched, here: x.here, ready: x.ready, due: x.due, next: x.next, lw: x.lw, done: x.done, added: x.added, airing: x.airing });

let raw = '';
/** Takes a `listPage` answer; false when nothing changed since the last one. */
function take(data) {
  const text = JSON.stringify(data);
  if (text === raw) return false;
  raw = text; shows = data.shows;
  for (const s of shows) {
    s.ext = s.ext.map(asLink); for (const x of s.seasons) x.ext = x.ext.map(asLink);
    s.find = [s.title, ...s.alt].map(norm);
  }
  ITEMS = { show: shows.map(showItem), season: shows.flatMap((s) => (s.seasons.length ? s.seasons.map((x) => seasonItem(s, x)) : [showItem(s)])) };
  const all = (get) => [...new Set(shows.flatMap(get))];
  YEARS = all((s) => s.years).sort((a, b) => b - a).map(String); GENRES = all((s) => s.genres).sort(); STUDIOS = all((s) => s.studios).sort((a, b) => a.localeCompare(b));
  return true;
}
const grabOf = (i) => grabs.get(i.show.id);
/** What Sonarr and Radarr grabbed lately. Asked after the page is up: they can be slow, or off. */
const GRABS_EVERY = 10 * 60_000; let grabsAt = 0;
const grabsShown = () => f.special === 'grabs' || f.sort === 'grab-desc';
async function loadGrabs() {
  // LCARS asks both services live and answers nobody else meanwhile: not on every refresh
  if (grabsAt && (busy() || Date.now() - grabsAt < (grabsShown() ? 60_000 : GRABS_EVERY))) return;
  grabsAt = Date.now();
  const got = await Promise.allSettled(['sonarr', 'radarr'].map((s) => fetchRecentGrabs(s, 1, 100)));
  const next = new Map(), found = got.flatMap((r) => r.value ?? []);
  for (const g of found) if (g.showId && g.date > (next.get(g.showId)?.date ?? '')) next.set(g.showId, g);
  const changed = !grabsLoaded || JSON.stringify([...next]) !== JSON.stringify([...grabs]);
  grabs = next; grabsLoaded = true;
  if (changed && !busy()) { if (grabsShown()) render({ keep: true }); else paintPresets(); }
}

/* ── What needs attention ── */
const REASONS = {
  poster: ['No poster', (i) => !i.poster],
  date: ['No air date', (i) => !i.first],
  score: ['Completed, no score', (i) => i.status === 'COMPLETED' && i.score == null],
};
const todoOf = (i) => i.show.todo.filter((e) => !i.season || e[0] === i.season.n); // [season, episodes, newest]
const todoCount = (i) => todoOf(i).reduce((n, e) => n + e[1], 0);
const SPECIAL = {
  backlog: (i) => todoOf(i).length > 0,
  ready: (i) => i.ready > 0,
  grabs: (i) => { const g = grabOf(i); return !!g && (!i.season || g.seasonNumber === i.season.n); },
  // something aired is left: being up to date with a season announced is not "unfinished" (user, 2026-12-28)
  started: (i) => i.show.type !== 'movie' && i.watched > 0 && i.due > 0,
  unscored: (i) => i.score == null,
  attention: (i) => Object.entries(REASONS).some(([k, r]) => (!f.reason || f.reason === k) && r[1](i)),
};

/* ── Sorting ── */
const by = (get, dir) => (a, b) => {
  const x = get(a), y = get(b);
  if (x == null || x === '') return y == null || y === '' ? 0 : 1; // no value: always last
  if (y == null || y === '') return -1;
  return (x < y ? -1 : x > y ? 1 : 0) * dir;
};
const byTitle = (a, b) => a.title.localeCompare(b.title) || (a.season?.n ?? 0) - (b.season?.n ?? 0);
const SORTS = {
  'title-asc': ['Title A → Z', byTitle], 'title-desc': ['Title Z → A', (a, b) => byTitle(b, a)],
  'air-desc': ['Air date, newest', by((i) => i.last, -1)], 'air-asc': ['Air date, oldest', by((i) => i.first, 1)],
  'added-desc': ['Recently added', by((i) => i.added, -1)], 'added-asc': ['Added longest ago', by((i) => i.added, 1)],
  'lw-desc': ['Recently watched', by((i) => i.lw, -1)], 'lw-asc': ['Watched longest ago', by((i) => i.lw, 1)],
  'done-desc': ['Recently completed', by((i) => i.done, -1)], 'done-asc': ['Completed longest ago', by((i) => i.done, 1)],
  'score-desc': ['Score, highest', by((i) => i.score, -1)], 'score-asc': ['Score, lowest', by((i) => i.score, 1)],
  'left-asc': ['Fewest left to watch', by((i) => (i.total ? i.total - i.watched || null : null), 1)],
  'eps-desc': ['Most episodes', by((i) => i.total, -1)], 'eps-asc': ['Fewest episodes', by((i) => i.total, 1)],
  'grab-desc': ['Recently grabbed', by((i) => grabOf(i)?.date, -1)],
  'todo-desc': ['Newest to watch', by((i) => todoOf(i).map((e) => e[2] ?? '').sort().at(-1), -1)],
};

/* ── Views ── */
const BASE = { special: null, reason: null, types: TYPES, air: ['airing', 'aired'], here: false, statuses: LIVE, year: '', yearMode: 'any', genre: '', studio: '', sort: 'title-asc' };
const PRESETS = [ // the first one is what the page opens on
  { id: 'backlog', name: 'Backlog', f: { special: 'backlog', statuses: ALL, sort: 'todo-desc' } },
  { id: 'all', name: 'Everything', f: {} },
  { id: 'added', name: 'Latest adds', f: { statuses: ALL, sort: 'added-desc' } },
  { id: 'ready', name: 'Ready to start', f: { special: 'ready', statuses: ['PLANNED'], sort: 'air-desc' } },
  { id: 'watching', name: 'Watching', f: { statuses: ['WATCHING'], sort: 'lw-desc' } },
  { id: 'planned', name: 'Planned', f: { statuses: ['PLANNED'], sort: 'air-desc' } },
  { id: 'grabs', name: 'Recent grabs', f: { special: 'grabs', statuses: ALL, sort: 'grab-desc' } },
  { id: 'started', name: 'Started, not finished', f: { special: 'started', statuses: ['PLANNED', 'PAUSED'], sort: 'lw-desc' } },
  { id: 'unscored', name: 'Unscored', f: { special: 'unscored', statuses: ['COMPLETED'], sort: 'done-desc' } },
  { id: 'attention', name: 'Needs attention', f: { special: 'attention', statuses: LIVE } },
];
const STATE_KEY = 'starfleet_list'; // localStorage: the layout; sessionStorage: this tab's view and filters
const load = (where) => { try { return JSON.parse(where.getItem(STATE_KEY)) ?? {}; } catch { return {}; } };
function remember() {
  try { localStorage.setItem(STATE_KEY, JSON.stringify({ unit, view })); sessionStorage.setItem(STATE_KEY, JSON.stringify({ f, current })); } catch { /* this visit only */ }
}
let saved = []; // {id, name, own, f}, from the server
// The page opens on the Backlog; Back and reload return to where you were.
const returning = ['back_forward', 'reload'].includes(performance.getEntriesByType('navigation')[0]?.type);
const layout = load(localStorage), start = returning ? load(sessionStorage) : {};
let f = { ...BASE, ...(start.f ?? PRESETS[0].f) };
let current = start.current || PRESETS[0].id, unit = layout.unit || 'show', view = layout.view || 'cards', q = '';
const presets = () => [...PRESETS, ...saved];
const full = (p) => ({ ...BASE, ...p.f });
const same = (a, b) => Object.keys(BASE).every((k) => (Array.isArray(BASE[k]) ? [...a[k]].sort().join() === [...b[k]].sort().join() : a[k] === b[k]));

/* ── Filtering ── */
function passes(i, c) {
  if (c.special && !SPECIAL[c.special](i)) return false;
  if (!c.types.includes(i.show.type) || !c.statuses.includes(i.status)) return false;
  if (c.air.length < 2 && !(i.first && c.air.includes(i.airing ? 'airing' : 'aired'))) return false;
  if (c.here && !i.here) return false;
  if (c.year && !(c.yearMode === 'first' ? i.first?.slice(0, 4) === c.year : i.years.includes(+c.year))) return false;
  if (c.genre && !i.show.genres.includes(c.genre)) return false;
  if (c.studio && !i.show.studios.includes(c.studio)) return false;
  return true;
}
/** Letters in order, close together: the shortest stretch of `hay` holding them (Infinity: none, or too spread out). */
function stretch(needle, hay) {
  let best = Infinity;
  for (let from = hay.indexOf(needle[0]); from >= 0; from = hay.indexOf(needle[0], from + 1)) {
    let k = 0, at = from;
    for (; at < hay.length && k < needle.length; at++) if (hay[at] === needle[k]) k++;
    if (k < needle.length) break;
    best = Math.min(best, at - from);
  }
  return best <= needle.length * 2 ? best : Infinity;
}
function result() {
  let r = ITEMS[unit].filter((i) => passes(i, f)).sort((a, b) => SORTS[f.sort][1](a, b) || byTitle(a, b));
  const n = norm(q);
  if (n) {
    const words = n.split(' ');
    const rank = (i) => Math.min(...i.show.find.map((t) => (t.startsWith(n) ? 0 : words.every((w) => t.includes(w)) ? 1 : 9)));
    const hit = r.map((i) => [rank(i), i]).filter(([k]) => k < 9).sort((a, b) => a[0] - b[0]).map(([, i]) => i);
    const tight = n.replaceAll(' ', '');
    r = hit.length || tight.length < 3 ? hit
      : r.map((i) => [Math.min(...i.show.find.map((t) => stretch(tight, t))), i]).filter(([k]) => k < Infinity).sort((a, b) => a[0] - b[0]).map(([, i]) => i);
  }
  return r;
}

/* ── Changing things ── */
const say = (msg, kind = 'ok') => { showBanner(msg, kind); clearTimeout(say.t); if (kind === 'ok') say.t = setTimeout(hideBanner, 3500); };
const send = (i, status, confirmed, later) => (i.season ? setSeasonStatus(i.season.id, status, confirmed, later) : setStatus(i.show.id, status, confirmed));
const nameOf = (i) => (i.sub ? `${i.title} · ${i.sub}` : i.title);
/** After a change, everything is read again: a season's status moves its show's, and the other way round. */
let lastPick = null;
async function changeStatus(i, status, wrap = null) {
  const key = `status:${i.key}`, was = i.status, pick = lastPick = { key }, paint = (st) => { if (wrap?.isConnected) refreshStatusBtn(wrap, st); };
  takeBack(key); // the same title again within the seconds to undo: only the last choice counts
  paint(status);
  if (status === was) return;
  // Would LCARS ask something first (still airing, planned or skipped seasons…)? Then ask now, not when you have moved on
  const ask = await gql('query StatusQuestion($show: ID, $season: ID, $status: ShowStatus!) { statusQuestion(showId: $show, seasonId: $season, status: $status) }', { ...(i.season ? { season: i.season.id } : { show: i.show.id }), status }).then((d) => !!d.statusQuestion, () => true);
  if (pick !== lastPick && lastPick.key === key) return; // changed again meanwhile: that one counts
  if (ask || pick !== lastPick) { sendStatus(i, status, wrap); return; }
  hold(key, `${nameOf(i)} → ${STATUS_LABELS[status]}`, () => sendStatus(i, status, wrap), () => paint(was), 'Status');
}
async function sendStatus(i, status, wrap) {
  try {
    await withConfirmation((c, later) => send(i, status, c, later));
    await reload();
    const now = ITEMS[i.season ? 'season' : 'show'].find((x) => x.key === i.key)?.status ?? status;
    say(now === status ? `${nameOf(i)} → ${STATUS_LABELS[status]}` : `${nameOf(i)}: saved, but it reads ${STATUS_LABELS[now]} because of its other seasons`);
  } catch (err) { if (wrap?.isConnected) refreshStatusBtn(wrap, i.status); say(`Status: ${err.message}`, 'error'); }
}
const pickStatus = (i) => buildStatusBtn({ id: i.key, currentStatus: i.status, onPick: (w, _id, next) => changeStatus(i, next, w) });

/* ── Posters ── */
const small = (u) => u?.replace('image.tmdb.org/t/p/original', 'image.tmdb.org/t/p/w342');
const link = (i) => `show.html?id=${encodeURIComponent(i.show.id)}`;
const span = (i) => { const a = i.first?.slice(0, 4), b = i.last?.slice(0, 4); return !a ? 'no date' : a === b ? a : `${a}–${b}`; };
const count = (i) => (i.show.type === 'movie' ? (i.watched ? 'watched' : 'not watched') : i.total ? `${i.watched}/${i.total}` : 'no episodes');
/** What is on the server; said on every card and row while the Available filter is on. */
const hereNote = (i) => (f.special === 'ready' && i.show.type !== 'movie' ? `${i.ready} ready` : !f.here ? '' : i.show.type === 'movie' || i.here >= i.total ? 'Available' : `${i.here} of ${i.total} available`);
function ago(iso) { const h = (Date.now() - new Date(iso)) / 36e5; return h < 1 ? 'just now' : h < 48 ? `${Math.round(h)} h ago` : `${Math.round(h / 24)} d ago`; }
const epCode = (s, e) => (s == null ? '' : `S${String(s).padStart(2, '0')}E${String(e).padStart(2, '0')}`);

/** TMDB's own poster, for this visit only, when none is stored or the stored one is gone. */
function findPoster(i) {
  if (cfg.tmdb_api_key) fetchTmdbPoster({ id: i.show.id, displayTitle: i.title, mediaShape: i.show.type === 'movie' ? 'MOVIE' : 'EPISODIC', externalIds: { edges: i.show.ext.map((node) => ({ node })) } }, cfg.tmdb_api_key);
}
const grabNote = (i) => { const g = grabOf(i); return g ? [epCode(g.seasonNumber, g.episodeNumber), ago(g.date)].filter(Boolean).join(' · ') : ''; };

/* ▶ on a poster: the next unwatched episode, or the film. In these two views the whole poster plays;
 * elsewhere only the ▶ does, and the rest of the poster opens the show. */
const posterPlays = () => f.special === 'backlog' || f.special === 'ready';
function nextUp(i) {
  if (!i.next) return null;
  const [id, season, episode, file] = i.next, code = i.show.type === 'movie' ? '' : epCode(season, episode);
  const ctx = { showId: i.show.id, season, episode, episodeId: id, watched: false };
  return { id, season, episode, file, code, ctx, play: () => launchMpv(file, cfg, ctx) };
}
function downloadIcon(i, n) {
  const a = el('a', 'svc svc-dl on'); a.href = '#'; a.title = n.code ? `Download ${n.code}` : 'Download'; a.innerHTML = _downloadSvg;
  a.addEventListener('click', (e) => {
    e.preventDefault();
    startDownload({ showTitle: i.title, label: n.code || 'Film', filePath: n.file, episodeId: n.id, showId: i.show.id, season: n.season, episode: n.episode });
    say('Download started');
  });
  return a;
}

function buildCard(i) {
  const card = el('article', 'show-card card2'), n = nextUp(i);
  card.dataset.key = i.key;
  const strip = buildSvcStrip(i.ext, null, n?.file, !!n, cfg, n?.ctx, i.show.jf);
  if (n) { card.dataset.dlEp = n.id; strip.append(downloadIcon(i, n)); } // dlEp, downloads.js: blue when it is on this device
  card.append(strip);
  const art = el('div', 'card-art card2-art');
  art.dataset.showId = i.show.id;
  art.append(el('div', 'ln-none', i.title));
  if (i.poster) {
    const img = el('img'); img.loading = 'lazy'; img.alt = ''; img.src = small(i.poster); img.onerror = () => { img.remove(); findPoster(i); }; art.append(img);
  } else if (f.special !== 'attention') findPoster(i); // there, a missing poster should look missing
  const whole = n && posterPlays();
  if (!whole) { const open = el('a', 'ln-open'); open.href = link(i); open.setAttribute('aria-label', i.title); art.append(open); }
  if (n) {
    const play = el('button', 'ln-big'); play.type = 'button'; play.classList.toggle('whole', whole);
    play.title = `Play ${n.code || 'this film'}`; play.setAttribute('aria-label', `Play ${i.title} ${n.code}`.trim());
    const face = el('span', '', '▶'); if (n.code) face.append(el('small', '', n.code));
    play.append(face); play.addEventListener('click', n.play); art.append(play);
  }
  if (f.special === 'grabs') art.append(el('span', 'ln-tag', grabNote(i)));
  else if (SPECIAL.backlog(i)) {
    const t = el('button', 'ln-tag', `${todoCount(i)} to watch`); t.type = 'button'; t.addEventListener('click', () => backlogDialog(i)); art.append(t);
  }
  if (f.special === 'attention') { const w = el('div', 'ln-why'); for (const [, [name, test]] of Object.entries(REASONS)) if (test(i)) w.append(el('span', '', name)); art.append(w); }
  if (hereNote(i)) { const w = el('div', 'ln-why ln-here'); w.append(el('span', '', hereNote(i))); art.append(w); }
  if (i.total && i.watched) { const p = el('div', 'ln-prog'); const b = el('i'); b.style.width = `${Math.min(100, (100 * i.watched) / i.total)}%`; p.append(b); art.append(p); }
  const frost = el('div', 'card2-frost'), top = el('div', 'card2-top'), line = el('div', 'card2-line');
  const title = el('a', 'card2-title', i.sub ? `${i.title} · ${i.sub}` : i.title); title.href = link(i); title.title = i.title;
  line.append(el('span', 'card2-time', span(i)), el('span', 'card2-badge', count(i)));
  top.append(title, line); frost.append(top); art.append(frost, scoreButton(i, true), el('span', 'ln-check', '✓'));
  const st = pickStatus(i); st.classList.add('status-tab');
  card.append(art, st);
  card.classList.toggle('sel', selected.has(i.key));
  attachInfo(card); // touch: a long press shows the links and the details
  return card;
}

/* ── Table ── */
const day = (d) => (d ? new Date(d).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }) : '');
const COLS = [
  ['title', 'Title', 'title-asc', 'title-desc'], ['type', 'Type'], ['score num', 'Score', 'score-desc', 'score-asc'], ['eps num', 'Watched', 'left-asc', 'eps-desc'],
  ['year', 'Aired', 'air-desc', 'air-asc'], ['studio', 'Studio'], ['lw', 'Last watched', 'lw-desc', 'lw-asc'], ['done', 'Completed', 'done-desc', 'done-asc'],
];
function buildTable() {
  const t = el('table', 'ln-table'), h = el('thead'), tr = el('tr');
  tr.append(el('th', 'pick'), el('th', 'thumb'), el('th', 'stc'));
  for (const [cls, name, a, b] of COLS) {
    const th = el('th', cls.split(' ').map((c) => (c === 'num' ? c : `c-${c}`)).join(' '));
    if (!a) th.append(el('span', '', name));
    else {
      const on = f.sort === a || f.sort === b;
      const btn = el('button', '', name + (on ? (f.sort === a ? ' ↓' : ' ↑') : '')); btn.type = 'button'; btn.title = `${SORTS[a][0]} / ${SORTS[b][0]}`;
      btn.addEventListener('click', () => set({ sort: f.sort === a ? b : a })); th.classList.toggle('on', on); th.append(btn);
    }
    tr.append(th);
  }
  h.append(tr); t.append(h, el('tbody'));
  return t;
}
/* Scores, edited in place, on a poster or in the table: 0 to 20 in quarters, like on the show page. */
const ownScore = (i) => (i.season ?? i.show).score;
function scoreButton(i, star = false) {
  const own = ownScore(i), text = i.score == null ? '–' : String(+i.score.toFixed(2)), b = el('button', 'ln-score-btn', star ? `★ ${text}` : text);
  b.type = 'button'; b.classList.toggle('star', star); b.classList.toggle('none', i.score == null); b.classList.toggle('avg', own == null && i.score != null);
  b.title = own == null && i.score != null ? 'Average of its seasons. Click to give the show its own score' : 'Click to change the score (0 to 20): type it, or turn the mouse wheel over the box';
  b.setAttribute('aria-label', `Score of ${nameOf(i)}: ${i.score == null ? 'none' : text}. Change it`);
  b.addEventListener('click', (e) => { e.stopPropagation(); editScore(i, b, star); });
  return b;
}
function editScore(i, b, star) {
  const own = ownScore(i), box = el('input', star ? 'ln-score-in star' : 'ln-score-in'), row = b.closest('tr'); let over = false;
  Object.assign(box, { type: 'text', inputMode: 'decimal', autocomplete: 'off', value: own ?? '', placeholder: i.score == null ? '–' : String(+i.score.toFixed(2)) });
  box.setAttribute('aria-label', `Score of ${nameOf(i)}, 0 to 20`);
  wheelScore(box, i.score ?? 12);
  b.replaceWith(box); box.focus(); box.select();
  const close = () => { over = true; const fresh = scoreButton(i, star); box.replaceWith(fresh); return fresh; };
  /** False when what was typed cannot be a score; nothing changes when it is the same. */
  const save = () => {
    if (over) return true;
    const v = parseScore(box);
    if (Number.isNaN(v)) { say(`“${box.value.trim()}” is not a score: use a number from 0 to 20`, 'error'); return false; }
    over = true;
    if (v !== null && v !== own) { // left empty: no change, a score cannot be taken back
      const key = `score:${i.key}`, before = takeBack(key), first = before ? before.from : own;
      putScore(i, v);
      if (v !== first) hold(key, `${nameOf(i)}: ★ ${v}`, () => (i.season ? setSeasonScore(i.season.id, v) : setScore(i.show.id, v)), () => { putScore(i, first); paintScore(i); }, 'Score', first);
    }
    close(); paintScore(i); return true;
  };
  box.addEventListener('blur', () => { if (!save()) close(); });
  box.addEventListener('click', (e) => e.stopPropagation());
  box.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); close().focus(); return; }
    const step = { Enter: e.shiftKey ? -1 : 1, ArrowDown: 1, ArrowUp: -1 }[e.key]; if (!step) return;
    e.preventDefault(); if (!save() || !row) return;
    const next = step > 0 ? row.nextElementSibling : row.previousElementSibling; // straight on to the next one
    next?.scrollIntoView({ block: 'nearest' }); next?.querySelector('.ln-score-btn')?.click();
  });
}
/** Puts it in what the page holds, without moving the row: sorting waits for the next refresh. */
function putScore(i, v) {
  (i.season ?? i.show).score = v;
  for (const it of [...ITEMS.show, ...ITEMS.season]) if (it.show === i.show) it.score = it.season ? it.season.score : showItem(it.show).score;
  raw = ''; paintPresets();
}
function paintScore(i) {
  const n = $('list-grid').querySelector(`[data-key="${CSS.escape(i.key)}"]`); if (!n) return;
  const b = n.querySelector('.ln-score-btn'); b?.replaceWith(scoreButton(i, b.classList.contains('star')));
}

/* ── Undo: a single change waits a few seconds here before it is sent ──
 * Taking it back afterwards would not be the same: completing marks episodes watched, dropping
 * touches Sonarr, and a first score cannot be removed. The next change, or leaving, sends it at once. */
const HOLD_MS = 6000;
let held = null;
/** Drops a change of the same thing that was not sent yet, and gives it back. */
function takeBack(key) {
  const h = held; if (h?.key !== key) return null;
  clearTimeout(h.t); held = null; h.bar.remove(); return h;
}
function hold(key, text, send, revert, what, from) {
  flush();
  const bar = el('div', 'ln-undo'), undo = el('button', 'btn-primary', 'Undo'), me = { key, send, revert, what, bar, from }; undo.type = 'button';
  bar.setAttribute('role', 'status'); bar.style.setProperty('--ms', `${HOLD_MS}ms`);
  undo.addEventListener('click', () => { if (held !== me) return; clearTimeout(me.t); held = null; bar.remove(); revert(); });
  bar.append(el('span', '', text), undo, el('i')); document.body.append(bar);
  held = me; me.t = setTimeout(flush, HOLD_MS);
}
async function flush() {
  const h = held; if (!h) return;
  clearTimeout(h.t); held = null; h.bar.remove();
  try { await h.send(); } catch (err) { h.revert(); say(`${h.what} not saved: ${err.message}`, 'error'); }
}
window.addEventListener('pagehide', flush);
document.addEventListener('visibilitychange', () => { if (document.hidden) flush(); });
window.addEventListener('starfleet:scored', () => { reload(false).catch(() => {}); });

/** When it was last watched: a click shows every viewing, to correct a date. */
function whenButton(i) {
  if (!i.watched && !i.lw) return null;
  const b = el('button', 'ln-when', day(i.lw) || 'no date'); b.type = 'button'; b.title = 'What was watched when: correct a date';
  b.addEventListener('click', (e) => { e.stopPropagation(); openWatchLog(b, { showId: i.show.id, season: i.season?.n, head: [i.title, i.sub].filter(Boolean).join(', ') }); });
  return b;
}

function buildRow(i) {
  const tr = el('tr'); tr.dataset.key = i.key; tr.classList.toggle('sel', selected.has(i.key));
  const td = (cls, ...kids) => { const c = el('td', cls); c.append(...kids.filter((k) => k != null)); tr.append(c); };
  td('pick', el('span', 'ln-check', '✓'));
  const img = i.poster ? el('img') : el('div'); if (i.poster) { img.loading = 'lazy'; img.alt = ''; img.src = i.poster.replace('image.tmdb.org/t/p/original', 'image.tmdb.org/t/p/w92'); }
  td('thumb', img); td('stc', pickStatus(i));
  const a = el('a', '', i.title); a.href = link(i);
  const note = f.special === 'grabs' ? grabNote(i)
    : f.special === 'attention' ? Object.values(REASONS).filter((r) => r[1](i)).map((r) => r[0]).join(', ') : '';
  td('c-title', a, i.sub ? el('small', '', i.sub) : null, note ? el('small', '', note) : null, hereNote(i) ? el('small', '', hereNote(i)) : null);
  td('c-type dim', TYPE_LABEL[i.show.type]); td('c-score num', scoreButton(i));
  const bar = el('span', 'bar'), b = el('i'); b.style.width = i.total ? `${(100 * i.watched) / i.total}%` : '0'; bar.append(b);
  td('c-eps num', `${i.watched}/${i.total}`, bar);
  td('c-year dim', span(i) === 'no date' ? '–' : span(i)); td('c-studio dim st-t', i.show.studios.join(', '));
  td('c-lw dim', whenButton(i)); td('c-done dim', day(i.done));
  return tr;
}

/* ── Rendering, a piece at a time ── */
let list = [], drawn = 0, into = null;
const more = new IntersectionObserver((e) => { if (e.some((x) => x.isIntersecting)) draw(); }, { rootMargin: '1400px' });
const sentinel = el('div'); sentinel.style.height = '1px';
function draw() {
  if (!into || drawn >= list.length) return;
  const frag = document.createDocumentFragment();
  for (const i of list.slice(drawn, drawn + PAGE)) frag.append(view === 'table' ? buildRow(i) : buildCard(i));
  into.append(frag); drawn += PAGE;
  more.unobserve(sentinel); if (drawn < list.length) more.observe(sentinel); // observe again: it may still be in sight
}
/** `keep`: the data changed under the viewer; stay at the same place, with as much drawn. */
function render({ keep = false } = {}) {
  const y = scrollY, had = keep ? drawn : 0;
  list = result(); drawn = 0;
  const grid = $('list-grid'); grid.replaceChildren();
  const what = unit === 'season' ? ['season', 'seasons'] : ['show', 'shows'];
  $('ln-count').textContent = `${list.length.toLocaleString('en')} ${what[list.length === 1 ? 0 : 1]}`;
  if (!list.length) { into = null; grid.append(el('div', 'list-empty', q ? `Nothing matches “${q}” in this view.` : f.statuses.length ? 'Nothing matches these filters.' : 'Every status is switched off. Turn one on in the bar above.')); }
  else if (view === 'table') { const t = buildTable(); grid.append(t, sentinel); into = t.tBodies[0]; }
  else { into = el('div', 'card-row'); grid.append(into, sentinel); }
  do draw(); while (drawn < had && drawn < list.length);
  paintBar(); paintPresets(); paintBulk();
  if (keep) scrollTo(0, y); else if (y > 0) scrollTo(0, 0);
}
function set(change) { Object.assign(f, change); remember(); render(); }

/* ── The bars ── */
function options(sel, first, values, value) {
  sel.replaceChildren(new Option(first, ''), ...values.map((v) => new Option(v, v)));
  sel.value = value; sel.classList.toggle('set', !!value);
}
$('f-sort').replaceChildren(...Object.entries(SORTS).map(([k, [name]]) => new Option(name, k)));
function paintBar() {
  options($('f-year'), 'All years', YEARS, f.year); options($('f-genre'), 'All genres', GENRES, f.genre); options($('f-studio'), 'All studios', STUDIOS, f.studio);
  $('f-yearmode').hidden = !f.year; $('f-yearmode').value = f.yearMode; $('f-sort').value = f.sort;
  document.querySelectorAll('#fb-type .fb-btn').forEach((b) => b.classList.toggle('active', f.types.includes(b.dataset.type)));
  document.querySelectorAll('#fb-airing .fb-btn').forEach((b) => b.classList.toggle('active', f.air.includes(b.dataset.airing)));
  $('fb-here').classList.toggle('active', f.here); $('fb-here').setAttribute('aria-pressed', f.here);
  document.querySelectorAll('.sf-pill').forEach((b) => b.classList.toggle('active', f.statuses.includes(b.dataset.status)));
  for (const [id, v] of [['ln-unit', unit], ['ln-view', view]]) document.querySelectorAll(`#${id} .view-mode`).forEach((b) => { b.classList.toggle('active', b.dataset.v === v); b.setAttribute('aria-pressed', b.dataset.v === v); });
  const p = presets().find((x) => x.id === current), changed = !same(f, full(p));
  $('ln-reset').hidden = !changed && !q; $('ln-save').hidden = !changed;
}
function paintPresets() {
  const box = $('ln-presets'), x = box.scrollLeft;
  box.replaceChildren(...presets().map((p) => {
    const b = el('button', 'type-btn ln-chip', p.name); b.type = 'button'; b.classList.toggle('active', p.id === current); b.setAttribute('aria-pressed', p.id === current);
    b.append(el('span', 'n', withReason(null, () => ITEMS[unit].filter((i) => passes(i, full(p))).length).toLocaleString('en')));
    if (p.own) { const d = el('span', 'x', '×'); d.title = `Delete “${p.name}”`; d.addEventListener('click', (e) => { e.stopPropagation(); forget(p); }); b.append(d); }
    b.addEventListener('click', () => choose(p.id));
    return b;
  }));
  box.scrollLeft = x;
  const r = $('ln-reasons'); r.hidden = f.special !== 'attention';
  if (!r.hidden) r.replaceChildren(...[[null, ['All reasons']], ...Object.entries(REASONS)].map(([k, [name]]) => {
    const b = el('button', 'type-btn ln-chip', name); b.type = 'button'; b.classList.toggle('active', f.reason === k);
    b.append(el('span', 'n', withReason(k, () => ITEMS[unit].filter((i) => passes(i, f)).length).toLocaleString('en')));
    b.addEventListener('click', () => set({ reason: k })); return b;
  }));
}
async function forget(p) {
  if (!await ask(`Delete the view “${p.name}”?`, { yes: 'Delete', danger: true })) return;
  try { await gql('mutation($id: ID!) { deleteFilterPreset(id: $id) }', { id: p.id }); } catch (err) { say(`Not deleted: ${err.message}`, 'error'); return; }
  saved = saved.filter((x) => x !== p); if (current === p.id) choose(PRESETS[0].id); else paintPresets();
}
function withReason(k, fn) { const was = f.reason; f.reason = k; try { return fn(); } finally { f.reason = was; } }
function choose(id) { current = id; q = $('ln-search').value = ''; f = { ...full(presets().find((p) => p.id === id)) }; set({}); }

for (const [id, key] of [['f-year', 'year'], ['f-yearmode', 'yearMode'], ['f-genre', 'genre'], ['f-studio', 'studio'], ['f-sort', 'sort']]) $(id).addEventListener('change', (e) => set({ [key]: e.target.value }));
const flip = (a, v) => (a.includes(v) ? a.filter((x) => x !== v) : [...a, v]);
document.querySelectorAll('#fb-type .fb-btn').forEach((b) => b.addEventListener('click', () => set({ types: flip(f.types, b.dataset.type) })));
document.querySelectorAll('#fb-airing .fb-btn').forEach((b) => b.addEventListener('click', () => set({ air: flip(f.air, b.dataset.airing) })));
$('fb-here').addEventListener('click', () => set({ here: !f.here }));
document.querySelectorAll('.sf-pill').forEach((b) => b.addEventListener('click', () => set({ statuses: flip(f.statuses, b.dataset.status) })));
$('ln-unit').addEventListener('click', (e) => { const v = e.target.dataset?.v; if (v && v !== unit) { unit = v; selected.clear(); set({}); } });
$('ln-view').addEventListener('click', (e) => { const v = e.target.dataset?.v; if (v && v !== view) { view = v; set({}); } });
let typing; $('ln-search').addEventListener('input', (e) => { clearTimeout(typing); typing = setTimeout(() => { q = e.target.value.trim(); render(); }, 120); });
$('ln-search').addEventListener('keydown', (e) => { if (e.key === 'Escape' && q) { e.preventDefault(); e.target.value = q = ''; render(); } });
$('ln-reset').addEventListener('click', () => choose(current));

/* ── Dialogs ── */
const dlg = $('ln-dialog');
dlg.addEventListener('click', (e) => { if (e.target === dlg && !running) dlg.close(); });
function button(text, fn, main) { const b = el('button', main ? 'btn-primary' : 'btn-secondary', text); b.type = 'button'; b.addEventListener('click', fn); return b; }
function dialog(...kids) { dlg.replaceChildren(...kids); if (!dlg.open) dlg.showModal(); }
const rowOf = (...kids) => { const r = el('div', 'row'); r.append(...kids); return r; };

$('ln-save').addEventListener('click', () => {
  const name = el('input'); name.type = 'text'; name.maxLength = 40; name.placeholder = 'For example: Anime films to watch'; name.setAttribute('aria-label', 'Name of the view');
  const save = async () => {
    const n = name.value.trim(); if (!n) { name.focus(); return; }
    try {
      const { createFilterPreset: made } = await gql('mutation($n: String!, $j: String!) { createFilterPreset(name: $n, filterJson: $j) { id } }', { n, j: JSON.stringify({ page: 'list', f }) });
      saved.push({ id: made.id, name: n, own: true, f: { ...f } }); current = made.id; dlg.close(); set({});
    } catch (err) { say(`Not saved: ${err.message}`, 'error'); }
  };
  name.addEventListener('keydown', (e) => { if (e.key === 'Enter') save(); });
  dialog(el('h2', '', 'Save this view'), el('p', 'dim', 'Keeps the filters and the sorting, not the search text.'), name, rowOf(button('Save', save, true), button('Cancel', () => dlg.close())),
    el('p', 'ln-note', 'Kept on the server, so all your devices have it.'));
  name.focus();
});

function facts(i) { return [TYPE_LABEL[i.show.type], span(i), i.show.type === 'movie' ? '' : `${i.total} episodes`, fmtMinutes(i.show.mins), i.show.studios[0]].filter(Boolean).join(' · '); }
function withPoster(i, ...kids) {
  const two = el('div', 'two'), img = i.poster ? el('img') : el('div', 'ph'); if (i.poster) { img.src = small(i.poster); img.alt = ''; }
  const right = el('div'); right.append(...kids); two.append(img, right); return two;
}
function openLink(i) { const a = el('a', 'btn-secondary', 'Open its page'); a.href = link(i); return a; }
async function backlogDialog(i) {
  const ul = el('ul'), close = () => dlg.close();
  ul.append(el('li', 'dim', 'Loading…'));
  dialog(el('h2', '', i.title), el('p', 'dim', `${todoCount(i)} ready to watch`), ul, rowOf(openLink(i), button('Close', close)));
  let eps;
  try { eps = await fetchBacklog(); } catch (err) { ul.replaceChildren(el('li', 'ln-bad', err.message)); return; }
  ul.replaceChildren(...eps.filter((e) => e.show.id === i.show.id && (!i.season || e.season === i.season.n))
    .sort((a, b) => a.season - b.season || a.episode - b.episode).map((e) => {
      const li = el('li', 'ln-ep'), file = e.filePathSonarr || e.filePathRadarr;
      li.dataset.dlEp = e.id; // downloads.js: stored on this device → its colours
      li.append(el('code', '', epCode(e.season, e.episode)), el('span', '', e.title || 'No title yet'), el('code', '', day(e.airDateUtc)));
      const play = button('▶ Play', () => launchMpv(file, cfg, episodeCtx(e))); play.disabled = !file; play.classList.add('ln-play');
      const seen = button('✓', async () => { await onWatchToggle(seen, e); stale = true; }); seen.classList.add('ln-w'); seen.title = 'Mark as watched'; seen.dataset.state = e.state;
      const dl = button('⬇', () => { startDownload({ showTitle: i.title, label: `S${e.season ?? '?'} E${e.episode ?? '?'}${e.title ? ` — ${e.title}` : ''}`, filePath: file, episodeId: e.id, showId: i.show.id, season: e.season ?? null, episode: e.episode ?? null }); say('Download started'); });
      dl.classList.add('ln-dl'); dl.title = 'Download'; dl.disabled = !file;
      li.append(seen, dl, play);
      return li;
    }));
}
let onlyReady = false;
async function surprise() {
  const today = new Date().toISOString().slice(0, 10);
  const pool = ITEMS.show.filter((i) => i.status === 'PLANNED' && (onlyReady ? i.ready > 0 : i.first && i.first <= today) && f.types.includes(i.show.type) && (!f.genre || i.show.genres.includes(f.genre)) && (!f.studio || i.show.studios.includes(f.studio)) && (!f.year || i.years.includes(+f.year)));
  const here = el('label', 'ln-only'), tick = el('input'); tick.type = 'checkbox'; tick.checked = onlyReady; here.append(tick, 'Only what is on the server, ready to play');
  tick.addEventListener('change', () => { onlyReady = tick.checked; surprise(); });
  if (!pool.length) { dialog(el('h2', '', 'Nothing to pick from'), el('p', '', 'No planned show that has aired fits the type, year, genre and studio you chose.'), here, rowOf(button('Close', () => dlg.close()))); return; }
  const i = pool[Math.floor(Math.random() * pool.length)], syn = el('p', '', '…');
  dialog(withPoster(i, el('h2', '', i.title), el('p', 'dim', facts(i)), el('p', 'dim', i.show.genres.join(', ')), syn), here,
    rowOf(button('Another one', surprise, true), button('Start watching', () => { dlg.close(); changeStatus(i, 'WATCHING'); }), openLink(i), button('Close', () => dlg.close())),
    el('p', 'ln-note', `Picked from ${pool.length.toLocaleString('en')} planned ${onlyReady ? 'with files on the server' : 'that are already out'}.`));
  let text = '';
  try { text = ((await gql('query($id: ID!) { show(id: $id) { synopsis } }', { id: i.show.id })).show?.synopsis || '').replace(/<[^>]+>/g, ' ').trim(); } catch { /* the pick stands without it */ }
  syn.textContent = !text ? 'No synopsis.' : text.length > 420 ? `${text.slice(0, 420).replace(/\s+\S*$/, '')}…` : text;
}
$('ln-surprise').addEventListener('click', () => { onlyReady = f.special === 'ready' || f.here; surprise(); });

/* ── Selecting several ── */
const selected = new Set(); let selecting = false, anchor = null;
function paintSel() { document.querySelectorAll('#list-grid [data-key]').forEach((n) => n.classList.toggle('sel', selected.has(n.dataset.key))); paintBulk(); }
function selectMode(on) { selecting = on; selected.clear(); anchor = null; document.body.classList.toggle('selecting', on); paintSel(); }
function paintBulk() {
  const bar = $('ln-bulk'); bar.hidden = !selecting; $('ln-tools').hidden = selecting;
  if (!selecting) { measure(); return; }
  const n = selected.size, kids = [el('b', '', n ? `${n} selected` : 'Click what you want to change; shift-click selects a range'), button(`Select all ${list.length.toLocaleString('en')}`, () => { list.forEach((i) => selected.add(i.key)); paintSel(); }), el('span', 'ln-space')];
  for (const s of ALL) { const b = button('', () => confirmBulk(s)); b.classList.add('ln-st'); b.style.setProperty('--c', STATUS_COLOR[s]); b.append(el('i'), STATUS_LABELS[s]); b.disabled = !n; kids.push(b); }
  if (n) kids.push(button('Clear', () => { selected.clear(); paintSel(); }));
  kids.push(button('Done', () => selectMode(false)));
  kids.forEach((k) => k.tagName === 'BUTTON' && k.classList.add('ln-btn'));
  bar.replaceChildren(...kids); measure();
}
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
/** What the change really does, besides the status itself. */
function effects(s, items) {
  const online = items.filter((i) => i.ext.some(seasonal)).length, out = [];
  if (unit === 'show' && items.some((i) => i.show.type !== 'movie')) out.push('For a series, the status goes on its latest season that is not skipped.');
  if (s === 'COMPLETED') out.push('Their episodes are marked watched.');
  if (s === 'PAUSED') out.push('Sonarr and Radarr stop looking for new episodes.');
  if (s === 'DROPPED') out.push('Sonarr and Radarr stop looking for new episodes, and dropped shows are tagged for removal: Maintainerr deletes their files later.');
  if (online) out.push(`AniList and MAL change too, for ${online < items.length ? `${online} of them` : online === 1 ? 'it' : 'all of them'}.`);
  return out;
}
function confirmBulk(s) {
  const items = ITEMS[unit].filter((i) => selected.has(i.key) && i.status !== s);
  if (!items.length) { say(`They are all ${STATUS_LABELS[s]} already`); return; }
  dialog(el('h2', '', `Move ${plural(items.length, unit)} to ${STATUS_LABELS[s]}?`), el('p', '', items.slice(0, 6).map(nameOf).join(', ') + (items.length > 6 ? ` and ${items.length - 6} more` : '') + '.'),
    ...effects(s, items).map((t) => el('p', '', t)),
    rowOf(button(`Move to ${STATUS_LABELS[s]}`, () => runBulk(items, s), true), button('Cancel', () => dlg.close())));
}
let running = false;
dlg.addEventListener('cancel', (e) => { if (running) e.preventDefault(); });
/** One at a time: each change also goes to AniList, MAL and Sonarr. `ok`: you agreed to the warnings. */
async function runBulk(items, s, ok = false, before = 0) {
  const line = el('p', ''), asks = [], failed = []; let done = 0, stop = false;
  running = true;
  dialog(el('h2', '', `Moving to ${STATUS_LABELS[s]}`), line, rowOf(button('Stop', () => { stop = true; line.textContent = 'Stopping after this one…'; })));
  for (const [n, i] of items.entries()) {
    if (stop) break;
    line.textContent = `${n + 1} of ${items.length}: ${nameOf(i)}`;
    try { await send(i, s, ok); done++; } catch (err) {
      if (!ok && err.message?.includes('confirmed: true')) asks.push([i, err.message.replace(/\s*[—-]?\s*pass confirmed: true to proceed\.?/i, '')]);
      else failed.push([i, err.message]);
    }
  }
  running = false;
  await reload(true).catch(() => {});
  const total = before + done, left = items.length - done - asks.length - failed.length;
  const ul = (rows) => { const u = el('ul', 'ln-warn'); u.append(...rows.map(([i, why]) => { const li = el('li'); li.append(el('b', '', nameOf(i)), el('div', 'dim', why)); return li; })); return u; };
  if (!asks.length && !failed.length && !left) { dlg.close(); selectMode(false); say(`${plural(total, unit)} → ${STATUS_LABELS[s]}`); return; }
  const kids = [el('h2', '', `${total} changed`)], buttons = [];
  if (left) kids.push(el('p', '', `Stopped: ${plural(left, unit)} not touched.`));
  if (failed.length) kids.push(el('p', 'ln-bad', `${failed.length} could not be changed:`), ul(failed));
  if (asks.length) { kids.push(el('p', '', `${asks.length} need your OK first:`), ul(asks)); buttons.push(button('Change these too', () => runBulk(asks.map(([i]) => i), s, true, total), true)); }
  buttons.push(button(asks.length ? 'Leave them' : 'Close', () => { dlg.close(); selectMode(false); }));
  dialog(...kids, rowOf(...buttons));
}
$('ln-select').addEventListener('click', () => selectMode(true));
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && selecting && !dlg.open) selectMode(false); });
$('list-grid').addEventListener('click', (e) => {
  const n = e.target.closest('[data-key]'); if (!selecting || !n) return;
  e.preventDefault(); e.stopPropagation();
  const key = n.dataset.key, at = list.findIndex((i) => i.key === key);
  if (e.shiftKey && anchor != null) list.slice(Math.min(anchor, at), Math.max(anchor, at) + 1).forEach((i) => selected.add(i.key));
  else if (selected.has(key)) selected.delete(key); else selected.add(key);
  anchor = at; paintSel();
}, true);

/* ── Sticky offsets: the nav's height differs per design and width ── */
const nav = document.querySelector('.top-nav');
function measure() {
  const top = parseFloat(getComputedStyle(nav).top) || 0;
  document.documentElement.style.setProperty('--ln-top', `${nav.offsetHeight + top}px`);
  document.documentElement.style.setProperty('--ln-bar-h', `${$('ln-bar').offsetHeight}px`);
}
new ResizeObserver(measure).observe(nav); new ResizeObserver(measure).observe($('ln-bar'));

/* ── Loading, and staying up to date ── */
const LIST = '{ listPage }';
/** Read everything again and redraw in place. Waits while you are in the middle of something, unless `now`. */
let stale = false;
const busy = () => !!held || selecting || dlg.open || !!document.querySelector('.ln-score-in') || !!document.querySelector('.radial-open, #list-grid .info-on');
async function reload(now = true) {
  if (!now && busy()) { stale = true; return; }
  stale = false;
  if (take((await gql(LIST)).listPage)) render({ keep: true });
}
dlg.addEventListener('close', () => { if (stale) reload(false).catch(() => {}); });
for (const name of ['starfleet:refresh-after-watch', 'starfleet:auto-refresh']) {
  window.addEventListener(name, () => { reload(false).then(loadGrabs).catch((err) => say(err.message, 'error')); loadIndividualSeasons(); });
}

try {
  const first = await gql('{ listPage filterPresets(first: 200) { edges { node { id name filterJson } } } }');
  saved = first.filterPresets.edges.flatMap(({ node }) => {
    try { const p = JSON.parse(node.filterJson); return p.page === 'list' ? [{ id: node.id, name: node.name, own: true, f: p.f }] : []; } catch { return []; }
  });
  if (!presets().some((p) => p.id === current)) current = PRESETS[0].id;
  if (!SORTS[f.sort]) f.sort = BASE.sort;
  remember();
  take(first.listPage); render();
  loadIndividualSeasons(); loadGrabs();
} catch (err) {
  $('list-grid').replaceChildren(el('div', 'list-empty ln-bad', `The list did not load: ${err.message}`));
}
