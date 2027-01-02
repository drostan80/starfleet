/**
 * Spotlight — the calendar view with one episode in full and every episode in order beside it
 * (user, 2026-12-27).
 *
 * Left: the show's background art over the whole pane (one at random each time; never a
 * banner or a poster) and on it the episode, the show, and a band with the season's other episodes.
 * Right: every episode by date, as banners, with no last day; the past loads as you scroll up.
 * The days are set apart, today always among them, and it opens on today (user, 2026-12-30): the
 * three weeks before and after are shown first, the rest is read behind them.
 * calendar.js owns the filters and the helpers (`H`).
 *
 * Choosing a picture here never touches the art LCARS has selected: there, a background and the
 * show's banner are one choice, so it would replace the banner on every page.
 */
import { gql, fetchEpisodesInRange, setScore, setSeasonScore } from './api.js?v=52';
import { badgeRow, credit, lookUp, smallBadges } from './badges.js?v=3';
import { buildBar } from './cards-v2.js?v=26';
import { minutesOf } from './minutes.js?v=1';
import { getKeep, setKeep } from './keep.js?v=24';
import { parseScore, wheelScore } from './score-input.js?v=1';
import { plainText } from './plain-text.js?v=1';

const DAY = 86_400_000;
const FAR = '2100-01-01T00:00:00Z';   // later than any known air date
const FLOOR = Date.UTC(1950, 0, 1);   // earlier than any
const NEXT_DAYS = 60;                 // the next one to watch aired within this many days: older files
                                      // are shows put aside, not what you follow now
const AROUND = 21;                    // shown first: this many days before and after today
const BACK = 60;                      // days of past read each time you scroll up

const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

const AIR = 'airDateUtc airPrecision airLocalDate airedAt airDateSource runtimeMinutes';
const SHOW_QUERY = `
  query Spotlight($id: ID!, $after: String) {
    show(id: $id) {
      id displayTitle titleEnglish status score mediaShape trackingSpace durationMinutes
      watchedEpisodeCount totalEpisodes synopsis genresRaw
      contentUnknown contentBadges { key label pale byHand validated reasons { reason level spoiler sources } }
      studioCredits(first: 5) { edges { node { studio { name } } } }
      artAssets { id seasonId kind url language }
      externalIds(first: 20) { edges { node { service externalId url } } }
      episodes(first: 200, after: $after) {
        edges { node {
          id season episode kind title synopsis isSeasonFinale state ${AIR}
          availableViaSonarr availableViaRadarr availableLocally filePathSonarr filePathRadarr jellyfinUrl
          seasonEntity { id parentId malId status score } listEntry { anilistId malId }
          watchEvents(last: 1) { edges { node { id } } }
        } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }`;
const FETCH_ART = `
  mutation SpotlightArt($id: ID!) {
    fetchShowBackgrounds(showId: $id) { id artAssets { id seasonId kind url language } }
  }`;

async function fetchDetail(id) {
  let show = null;
  const episodes = [];
  for (let after = null; ;) {
    const page = (await gql(SHOW_QUERY, { id, after })).show;
    if (!page) return null;
    show = show || page;
    episodes.push(...page.episodes.edges.map((e) => e.node));
    if (!page.episodes.pageInfo.hasNextPage) break;
    after = page.episodes.pageInfo.endCursor;
  }
  const { episodes: _, ...info } = show;
  for (const ep of episodes) ep.show = info;
  return { show: info, episodes };
}

const isMovie = (ep) => ep.show.mediaShape === 'MOVIE';
const english = (show) => show.titleEnglish || show.displayTitle;
const fileOf = (ep) => (ep.availableLocally && (isMovie(ep) ? ep.filePathRadarr : ep.filePathSonarr)) || null;

const TMDB = 'image.tmdb.org/t/p/original/';
/** The size the pane needs, on a sharp screen too. */
const sized = (url, width) => (width > 1500 ? url : url.replace(TMDB, 'image.tmdb.org/t/p/w1280/'));
const thumb = (url) => url.replace(TMDB, 'image.tmdb.org/t/p/w300/').replace('assets.fanart.tv/fanart/', 'assets.fanart.tv/preview/')
  .replace(/(artworks\.thetvdb\.com\/.+)(\.\w+)$/, '$1_t$2');

export function createSpotlight(H) {
  /** Where an episode stands in time (a date-only one: its local day). */
  const timeOf = (ep) => (H.isDateOnly(ep) ? new Date(`${ep.airLocalDate}T00:00:00`).getTime()
    : ep.airDateUtc ? new Date(ep.airDateUtc).getTime() : null);
  const day = (ms) => `${H.fmtDayName(new Date(ms))} ${H.fmtShortDate(new Date(ms))}`;
  const when = (ep) => {
    const t = timeOf(ep);
    if (t === null) return 'No date yet';
    if (H.isDateOnly(ep)) return day(t);
    return `${day(t)}, ${new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  };

  let root, pane, stage, tools, body;  // the view's own elements: the pane, its art, the art's buttons,
  let list, earlier;                   // what is written over it; the list and its first button
  let loaded = new Map();              // episode id → episode, everything read so far
  let from = null;                     // the past is read back to here (ms); null: nothing read yet
  let filling = null;                  // the promise of what is read behind the first weeks
  let refreshing = false, again = false; // one refresh at a time; `again`: something changed meanwhile
  let rows = [];                       // [{ key, day, eps }] as drawn; `day`: its local midnight (ms)
  let sel = null;                      // { showId, epId }
  let detail = null;                   // fetchDetail() of the selected show
  let art = { showId: null, url: null, bad: new Set() };
  let bandSeason = null;               // the season the band shows (null: the episode's own)
  let drawn = null;                    // signature() of the pane as drawn
  let turn = 0;                        // a slow answer for a show you left is dropped
  let readingBack = null;              // the promise of the past being read
  let unfolded = null;                 // the show whose long description is open
  let loadingArt = null;               // the picture on its way
  let dogs = null;                     // the credit over the list, when its icons need one
  const asked = new Set();             // shows whose content was looked up in this visit
  let sizes = null;                    // watches how high the menu and the list's bar are
  const lastArt = new Map();           // show id → the picture it had last time
  const keeps = new Map();             // show id → kept or not (null: not in Sonarr/Radarr)

  /* ── The list ── */

  /** The midnight that starts the day this many days ago (by the calendar: a day can have 23 hours). */
  const near = (days) => { const d = new Date(); d.setHours(0, 0, 0, 0); d.setDate(d.getDate() - days); return d.getTime(); };

  const midnight = (ms) => new Date(ms).setHours(0, 0, 0, 0);
  /** "Today, Wed 30 Dec": the heading over a day's episodes. */
  function dayName(ms) {
    const away = Math.round((ms - near(0)) / DAY); // rounded: a day has 23 or 25 hours twice a year
    const word = { '-1': 'Yesterday', 0: 'Today', 1: 'Tomorrow' }[away];
    return `${word ? `${word}, ` : ''}${day(ms)}`;
  }
  function buildDay(ms) {
    const today = ms === near(0), h = el('h3', `spot-day${today ? ' today' : ''}`, dayName(ms));
    h.dataset.day = ms;
    return h;
  }
  /** The headings and the banners in order. Today has its place even with nothing in it. */
  function buildItems() {
    const items = [], today = near(0);
    let last = null, placed = false;
    const empty = () => { placed = true; items.push(buildDay(today), el('p', 'spot-none', 'Nothing today.')); };
    for (const row of rows) {
      if (!placed && row.day > today) empty();
      if (row.day !== last) { last = row.day; items.push(buildDay(last)); placed = placed || last === today; }
      items.push(buildRow(row));
    }
    if (rows.length && !placed) empty();
    return items;
  }

  async function read(start, end) {
    return fetchEpisodesInRange(new Date(start).toISOString(), end === FAR ? FAR : new Date(end).toISOString());
  }

  /** Reads a stretch and puts it in place of what was held for it, also when you left the view meanwhile. */
  async function take(start, end) {
    const got = await read(start, end), to = end === FAR ? Infinity : end;
    for (const [id, ep] of loaded) { const t = timeOf(ep) ?? 0; if (t >= start && t < to) loaded.delete(id); }
    for (const ep of got) loaded.set(ep.id, ep);
    return got.length;
  }

  /** The shown episodes in order; one show's episodes airing at the same moment share a banner. */
  function arrange() {
    const eps = [...loaded.values()].filter((ep) => timeOf(ep) !== null && H.isShown(ep));
    eps.sort((a, b) => timeOf(a) - timeOf(b) || english(a.show).localeCompare(english(b.show))
      || a.season - b.season || a.episode - b.episode);
    rows = [];
    for (const ep of eps) {
      const last = rows.at(-1)?.eps[0];
      if (last && last.show.id === ep.show.id && last.season === ep.season && timeOf(last) === timeOf(ep)
          && H.isDateOnly(last) === H.isDateOnly(ep)) rows.at(-1).eps.push(ep);
      else rows.push({ key: ep.id, day: midnight(timeOf(ep)), eps: [ep] });
    }
  }

  function numberText(eps) {
    const [a, z] = [eps[0], eps.at(-1)];
    if (isMovie(a)) return 'Film';
    const e = (ep) => (ep.episode >= 5000 ? 'E?' : `E${ep.episode}`);
    const season = a.season === 0 ? 'Special ' : a.season > 1 ? `S${a.season} ` : '';
    return season + (eps.length > 1 ? `${e(a)} to ${e(z)}` : e(a)) + (z.isSeasonFinale ? ', finale' : '');
  }

  const unwatched = (ep) => ep.state === 'UNWATCHED';
  /** The episode a banner stands for: the first you can watch, else the first unseen, else the first. */
  const mainOf = (row) => row.eps.find((ep) => unwatched(ep) && fileOf(ep)) || row.eps.find(unwatched) || row.eps[0];

  function buildRow(row) {
    const ep = row.eps[0], main = mainOf(row);
    const r = el('div', 'spot-row');
    r.dataset.key = row.key;
    const pick = el('button', 'spot-pick');   // covers the row, under the play triangle
    pick.type = 'button';
    pick.setAttribute('aria-label', `${english(ep.show)}, ${numberText(row.eps)}, ${when(ep)}`);
    const top = el('div', 'spot-when');
    // the day is in the heading above
    const clock = H.isDateOnly(ep) ? 'No time yet' : new Date(timeOf(ep)).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    top.append(el('span', null, clock), el('span', null, numberText(row.eps)));
    const change = H.airChangeBadge(ep);
    if (change) top.firstChild.append(' ', change);
    const shot = el('div', 'spot-shot');
    // `bn-banner` + the show id: a wide picture found later on TMDB is put here (patchBannerRows)
    const box = el('div', 'spot-banner bn-banner');
    box.dataset.showId = ep.show.id;
    const url = H.bannerFor(ep);
    // far from today: its picture is loaded once you scroll there
    if (url) H.setBannerImage(box, url, H.cfg(), ep.show, Math.abs(row.day - near(0)) > 3 * DAY);
    shot.append(box);
    const ready = fileOf(main) ? main : row.eps.find(fileOf);
    if (ready) {
      r.dataset.episodeId = ready.id;         // stored on this device: blue (downloads.js, main.css)
      const play = el('button', 'mt-play spot-play', '▶');
      play.type = 'button';
      play.title = row.eps.length > 1 ? `Play ${numberText([ready])}` : 'Play';
      play.setAttribute('aria-label', `Play ${english(ep.show)}, ${numberText([ready])}`);
      play.addEventListener('click', (e) => {
        e.stopPropagation();
        H.launchMpv(fileOf(ready), H.cfg(), H.episodeCtx(ready));
      });
      shot.append(play);
    }
    const name = el('div', 'spot-name'), content = smallBadges(ep.show);
    name.append(el('div', 'spot-title', english(ep.show)));
    if (content) name.append(content);
    r.append(pick, top, shot, name);
    r.classList.toggle('seen', row.eps.every((x) => x.state === 'WATCHED'));
    r.addEventListener('click', () => select(main, true));
    return r;
  }

  // A show with no banner at all: its wide picture is asked for once its row comes into view.
  const seen = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      seen.unobserve(e.target);
      const show = loaded.get(e.target.dataset.key)?.show;
      const key = H.cfg()?.tmdb_api_key;
      if (show && key && !e.target.querySelector('.has-img')) H.fetchTmdbBackdrop(show, key);
    }
  });

  /** Draws the list again; what you were looking at stays where it is. What is left out now cannot be
   *  held on to: then the nearest one still there, today among them. `filtered`: you changed what is
   *  shown, and today, when it was in view, is put in the middle again (user, 2027-01-01). */
  function drawList(filtered = false) {
    if (!root) return;
    const box = list.getBoundingClientRect(), now = todayBox();
    const inView = now && now.top < box.bottom && now.top + now.height > box.top;
    const before = [...list.querySelectorAll('.spot-row')].map((r) => ({ key: r.dataset.key, rect: r.getBoundingClientRect() }))
      .map(({ key, rect }) => ({ key, y: rect.top, away: rect.bottom > box.top ? Math.max(0, rect.top - box.top) : box.top - rect.bottom + 1 }));
    const focused = list.contains(document.activeElement) ? document.activeElement.closest('.spot-row')?.dataset.key : null;
    arrange();
    seen.disconnect();
    list.replaceChildren(earlier, ...buildItems());
    if (!rows.length) list.append(el('p', 'spot-none', filling ? 'Loading…' : 'Nothing here with these filters.'));
    earlier.hidden = from <= FLOOR;
    earlier.textContent = `Earlier than ${H.fmtShortDate(new Date(from))}`;
    list.querySelectorAll('.spot-row').forEach((r) => seen.observe(r));
    dogs.hidden = !list.querySelector('.cb-small[data-ddd="1"]');
    mark();
    if (filtered && inView) centre(todayBox);
    else {
      const there = new Map([...list.querySelectorAll('.spot-row')].map((r) => [r.dataset.key, r]));
      const near = before.filter((b) => there.has(b.key)).reduce((a, b) => (a && a.away <= b.away ? a : b), null);
      const today = now && todayBox();
      if (today && (!near || Math.abs(now.top - box.top) < near.away)) list.scrollTop += today.top - now.top;
      else if (near) list.scrollTop += there.get(near.key).getBoundingClientRect().top - near.y;
    }
    if (focused) rowEl(focused)?.querySelector('.spot-pick').focus({ preventScroll: true });
  }

  const rowEl = (key) => list.querySelector(`.spot-row[data-key="${CSS.escape(key)}"]`);
  const rowOf = (epId) => rows.find((r) => r.eps.some((ep) => ep.id === epId));

  function mark() {
    const key = sel && rowOf(sel.epId)?.key;
    list.querySelectorAll('.spot-row').forEach((r) => {
      const on = r.dataset.key === key, pick = r.querySelector('.spot-pick');
      r.classList.toggle('on', on);
      if (on) pick.setAttribute('aria-current', 'true');
      else pick.removeAttribute('aria-current');
    });
  }

  function scrollToRow(key, onlyIfHidden = false) {
    const r = rowEl(key);
    if (!r) return;
    const a = r.getBoundingClientRect(), box = list.getBoundingClientRect();
    const under = box.top + (list.querySelector('.spot-day')?.offsetHeight ?? 0); // the day's heading stays on top
    if (onlyIfHidden && a.top >= under && a.bottom <= box.bottom) return;
    list.scrollTop += a.top - under - 4;
  }

  /** Where today starts and ends in the list: its heading and what follows, up to the next one. */
  function todayBox() {
    const h = list.querySelector(`.spot-day[data-day="${near(0)}"]`);
    if (!h) return null;
    let end = h;
    while (end.nextElementSibling && !end.nextElementSibling.matches('.spot-day')) end = end.nextElementSibling;
    // the heading sticks to the top while its day is on screen: measured from what follows it
    const first = h.nextElementSibling?.getBoundingClientRect().top ?? h.getBoundingClientRect().bottom;
    const top = first - h.offsetHeight, bottom = end.getBoundingClientRect().bottom;
    return { top, height: bottom - top };
  }

  /** Puts a banner, or today (`find`), in the middle of the list; reads more of the past when there
   *  is none above it. A day longer than the list starts at its top. */
  async function centre(find) {
    const offset = () => {
      const r = find(), box = list.getBoundingClientRect();
      if (!r) return 0;
      return r.height > box.height ? r.top - box.top : r.top + r.height / 2 - (box.top + box.height / 2);
    };
    if (list.scrollTop + offset() < 0) {
      const here = root, mine = turn;
      await readBack();
      if (here !== root || mine !== turn) return; // you went elsewhere meanwhile
    }
    list.scrollTop += offset();
  }

  /** The past, a stretch at a time. An empty stretch is followed by a longer one. */
  function readBack() {
    if (filling) return filling; // more of the past is on its way
    if (!readingBack && from > FLOOR) readingBack = readStretch().finally(() => { readingBack = null; });
    return readingBack;
  }

  async function readStretch() {
    const here = root;
    earlier.disabled = true;
    try {
      const before = rows.length;
      for (let days = BACK, tries = 0; from > FLOOR && rows.length === before && tries < 4; tries++) {
        const start = Math.max(FLOOR, midnight(from - days * DAY));
        const got = await take(start, from);
        from = start;
        if (here !== root) return;
        if (!got) days *= 6;
        drawList();
      }
    } catch (err) {
      H.showBanner(`Failed to load: ${err.message}`, 'error');
    } finally {
      earlier.disabled = false;
    }
  }

  /* ── The details ── */

  /** The backgrounds that fit: the season's own and the show's; another season's when that is all. */
  function backgrounds(ep) {
    const own = [ep.seasonEntity?.id, ep.seasonEntity?.parentId].filter(Boolean);
    const any = (detail?.show.artAssets || []).filter((a) => a.kind === 'BACKGROUND' && !art.bad.has(a.url));
    const fits = any.filter((a) => !a.seasonId || own.includes(a.seasonId));
    return [...new Set((fits.length ? fits : any).sort((a, b) => !!a.language - !!b.language).map((a) => a.url))];
  }
  /** Those to go through: without text on them, when there are any. */
  function rotation(ep) {
    const text = new Set((detail?.show.artAssets || []).filter((a) => a.language).map((a) => a.url));
    const all = backgrounds(ep), plain = all.filter((url) => !text.has(url));
    return plain.length ? plain : all;
  }

  /** One at random: not the same as last time. */
  function pickArt(ep) {
    const all = rotation(ep), others = all.filter((url) => url !== lastArt.get(ep.show.id));
    const pool = others.length ? others : all;
    return pool.length ? pool[Math.floor(Math.random() * pool.length)] : null;
  }

  /** An episode of the list or the band. `fresh`: picked in the list, so a new picture too. */
  async function select(ep, fresh = false) {
    const mine = ++turn;
    const known = detail?.show.id === ep.show.id;
    sel = { showId: ep.show.id, epId: ep.id };
    bandSeason = null;
    if (fresh || !known) art = { showId: ep.show.id, url: null, bad: new Set() };
    if (!known) detail = null;
    if (known && !art.url) art.url = pickArt(ep);
    mark();
    drawDetail();
    if (fresh) body.scrollTop = 0;
    if (fresh || !known) readKeep(ep.show.id);
    if (known) { findArt(ep, mine); return; }
    try {
      const got = await fetchDetail(ep.show.id);
      if (mine !== turn || !got) return;
      detail = got;
      art.url = pickArt(current() || ep);
      drawDetail();
      findArt(ep, mine);
    } catch (err) {
      if (mine === turn) H.showBanner(`Failed to load: ${err.message}`, 'error');
    }
  }

  /** A show with no background stored: LCARS asks the art sources, and keeps what they have. */
  async function findArt(ep, mine) {
    if (art.url || !detail || detail.show.artAssets.some((a) => a.kind === 'BACKGROUND')) return;
    try {
      const { fetchShowBackgrounds: got } = await gql(FETCH_ART, { id: ep.show.id });
      if (detail?.show.id !== got.id) return;
      detail.show.artAssets = got.artAssets;
      if (mine !== turn && sel.showId !== got.id) return;
      art.url = pickArt(current() || ep);
      if (art.url) drawArt();
    } catch (err) {
      console.warn('Spotlight art:', err); // the plain colour stays
    }
  }

  /** The selected episode, with its synopsis once the show's details are here. */
  function current() {
    return detail?.episodes.find((e) => e.id === sel?.epId) || loaded.get(sel?.epId) || null;
  }

  /** The picture behind everything. The one before stays until the new one is there. */
  function drawArt() {
    const url = art.url;
    if (stage.dataset.of !== art.showId) { stage.replaceChildren(); stage.dataset.of = art.showId; }
    drawTools();
    if (!url) { stage.replaceChildren(); loadingArt = null; return; }
    lastArt.set(art.showId, url);
    if (stage.firstChild?.dataset.url === url) { loadingArt = null; return; }
    if (loadingArt === url) return;
    loadingArt = url;
    const img = el('img'), into = stage;
    img.alt = '';
    img.dataset.url = url;
    img.onload = () => {
      if (loadingArt !== url || into !== stage) return;
      loadingArt = null;
      stage.replaceChildren(img);
    };
    img.onerror = () => {
      if (loadingArt !== url || into !== stage) return;
      loadingArt = null;
      art.bad.add(url);
      const ep = current();
      art.url = ep && pickArt(ep);
      drawArt();
    };
    img.src = sized(url, pane.clientWidth * (window.devicePixelRatio || 1));
  }

  /** ‹ Art 3 of 18 › : the one before, all of them, the next. Nothing when there is only one. */
  function drawTools() {
    const ep = current();
    const all = ep && detail ? rotation(ep) : [];
    tools.hidden = !ep || !detail || backgrounds(ep).length < 2;
    const at = all.indexOf(art.url);
    tools.children[1].textContent = at < 0 ? 'Art' : `Art ${at + 1} of ${all.length}`;
    tools.children[0].hidden = tools.children[2].hidden = all.length < 2;
  }

  function stepArt(step) {
    const ep = current(), all = ep ? rotation(ep) : [];
    if (all.length < 2) return;
    const at = all.indexOf(art.url);
    art.url = all[at < 0 ? 0 : (at + step + all.length) % all.length];
    drawArt();
  }

  /** All the show's backgrounds, to pick one for now: the next time it is a random one again. */
  function openArt() {
    const ep = current();
    if (!ep || !detail) return;
    const box = el('dialog', 'rm-dialog spot-chooser');
    const title = el('h2', null, `Art for ${english(ep.show)}`);
    title.id = 'spot-chooser-title';
    box.setAttribute('aria-labelledby', title.id);
    const close = el('button', 'spot-btn', 'Close');
    close.type = 'button';
    close.addEventListener('click', () => box.close());
    const head = el('div', 'spot-chooser-head');
    head.append(title, close);
    const grid = el('div', 'spot-chooser-grid');
    backgrounds(ep).forEach((url, i) => {
      const b = el('button', 'spot-pic'), img = el('img');
      b.type = 'button';
      b.setAttribute('aria-label', `Show picture ${i + 1}`);
      b.setAttribute('aria-pressed', String(url === art.url));
      b.addEventListener('click', () => {
        art.url = url;
        drawArt();
        box.close();
      });
      img.alt = '';
      img.loading = 'lazy';
      img.onerror = () => { if (img.src !== url) img.src = url; else b.remove(); };
      img.src = thumb(url);
      b.append(img);
      grid.append(b);
    });
    box.append(head, grid);
    box.addEventListener('click', (e) => { if (e.target === box) box.close(); });
    box.addEventListener('keydown', (e) => e.stopPropagation()); // the page's own keys rest meanwhile
    box.addEventListener('close', () => { box.remove(); tools.children[1].focus(); });
    document.body.append(box);
    box.showModal();
  }

  const STATE = { ready: 'Ready to play', downloading: 'Downloading', airing: 'On air now', missing: 'Aired, no file yet', future: 'Not aired yet' };

  function episodeLine(ep) {
    const out = [];
    if (isMovie(ep)) out.push('Film');
    else if (ep.season === 0) out.push('Special');
    else {
      const n = detail ? detail.episodes.filter((e) => e.season === ep.season).length : 0;
      out.push(`Season ${ep.season}, episode ${ep.episode >= 5000 ? '?' : ep.episode}${n >= ep.episode ? ` of ${n}` : ''}`);
    }
    const minutes = minutesOf(ep);
    if (minutes) out.push(minutes);
    out.push(ep.state === 'WATCHED' ? 'Watched' : STATE[H.availState(ep)]);
    return out.join(' · ');
  }

  function drawDetail() {
    const ep = current();
    const band = body.querySelector('.spot-band');
    const left = band?.dataset.of === bandKey(ep) ? band.scrollLeft : null;
    if (!ep) {
      body.replaceChildren(el('p', 'spot-none', 'Pick an episode in the list.'));
      stage.replaceChildren();
      tools.hidden = true;
      return;
    }

    drawn = signature(detail);
    const head = el('div', 'spot-head');
    head.append(el('p', 'spot-date', when(ep)),
      el('h1', null, ep.title || (isMovie(ep) ? english(ep.show) : ep.episode >= 5000 ? english(ep.show) : `Episode ${ep.episode}`)),
      el('p', 'spot-line', episodeLine(ep)));

    const text = el('div', 'spot-text');
    const about = el('section');
    if (ep.synopsis) about.append(el('p', null, plainText(ep.synopsis)));
    about.append(actions(ep), links(ep));
    text.append(about, showInfo(ep));
    body.replaceChildren(head, text);
    trimMore();
    drawArt();
    const others = detail && buildBand(ep);
    if (others) {
      body.append(others);
      const strip = others.querySelector('.spot-band');
      if (left !== null) strip.scrollLeft = left;
      else {
        const on = strip.querySelector('[aria-current]');
        if (on) strip.scrollLeft = on.offsetLeft - strip.offsetLeft - (strip.clientWidth - on.offsetWidth) / 2;
      }
    }
  }

  function actions(ep) {
    const box = el('div', 'spot-actions');
    const file = fileOf(ep);
    if (file) {
      const play = el('button', 'spot-btn main', 'Play');
      play.type = 'button';
      play.addEventListener('click', () => H.launchMpv(file, H.cfg(), H.episodeCtx(ep)));
      box.append(play);
    }
    const seenIt = ep.state === 'WATCHED';
    if (seenIt || H.hasAired(ep)) {
      const w = el('button', 'spot-btn', seenIt ? 'Watched ✓' : 'Mark watched');
      w.type = 'button';
      w.title = seenIt ? 'Watched — click to unmark' : 'Mark as watched';
      w.dataset.state = ep.state;
      w.dataset.watchEventId = ep.watchEvents?.edges?.[0]?.node.id || '';
      w.addEventListener('click', async () => {
        await H.onWatchToggle(w, ep);
        if (w.dataset.state === ep.state) return; // refused, or you said no
        const events = { edges: w.dataset.watchEventId ? [{ node: { id: w.dataset.watchEventId } }] : [] };
        for (const e of [ep, loaded.get(ep.id)]) if (e) { e.state = w.dataset.state; e.watchEvents = events; }
        drawList();
        if (sel.epId === ep.id) drawDetail();
        render(true);
      });
      box.append(w);
    }
    const open = el('a', `spot-btn${file ? '' : ' main'}`, 'Open the show');
    open.href = `show.html?id=${encodeURIComponent(ep.show.id)}`;
    box.append(open, keepButton(ep.show.id));
    if (detail) box.append(scoreButton(ep));
    return box;
  }

  /** The links of the calendar's cards (AniList, TVDB, Sonarr, Jellyfin…, and the download), without
   *  their mpv one: Play is just above. */
  function links(ep) {
    const { strip } = buildBar(ep, H.cfg(), true);
    strip.classList.add('spot-links');
    strip.dataset.episodeId = ep.id;   // stored on this device: a green download (main.css)
    strip.querySelector('.svc-player')?.remove();
    strip.querySelectorAll('a').forEach((a) => { if (a.title) a.setAttribute('aria-label', a.title); });
    return strip;
  }

  /* Keep: the switch of the show page (keep.js). Not shown for a show Sonarr/Radarr does not have. */

  function keepButton(showId) {
    const b = el('button', 'spot-btn spot-keep');
    b.type = 'button';
    b.dataset.of = showId;
    b.addEventListener('click', async () => {
      const kept = !keeps.get(showId);
      b.disabled = true;
      try {
        await setKeep(showId, kept); // tells every switch on the page, this one too
        H.showBanner(kept ? 'Kept: it will not be cleaned off the server.' : 'No longer kept.', 'info');
        setTimeout(H.hideBanner, 2500);
      } catch (err) {
        H.showBanner(`Keep failed: ${err.message}`, 'error');
      } finally {
        b.disabled = false;
      }
    });
    paintKeep(b);
    return b;
  }

  function paintKeep(b = body?.querySelector('.spot-keep')) {
    if (!b) return;
    const kept = keeps.get(b.dataset.of);
    b.hidden = kept == null;
    b.textContent = kept ? '★ Kept' : '☆ Keep';
    b.setAttribute('aria-pressed', String(!!kept));
    b.title = kept ? 'Kept: it will not be cleaned off the server. Click to stop keeping it.'
      : 'Not kept: its files are cleaned off the server after you finish it. Click to keep it.';
  }

  async function readKeep(showId) {
    try { keeps.set(showId, await getKeep(showId)); } catch { return; } // the last known answer stays
    paintKeep();
  }
  window.addEventListener('starfleet:kept', (e) => { keeps.set(e.detail.show, e.detail.keep); paintKeep(); });

  /** What a score given here is for, as on the card of a finished title (score_ask.py): the season;
   *  the show for a film, and for a show with one season that was scored as a show. */
  function scoreOf(ep) {
    const season = ep.seasonEntity, show = detail.show;
    const many = new Set(detail.episodes.filter((e) => e.season > 0).map((e) => e.season)).size > 1;
    const asShow = isMovie(ep) || !season || (!many && season.score == null && show.score != null);
    const name = asShow ? (many ? 'Show score' : 'Score') : season.parentId ? 'Score for this part'
      : ep.season === 0 ? 'Specials score' : many ? `Season ${ep.season} score` : 'Score';
    return { name, value: asShow ? show.score : season.score, season: asShow ? null : season.id };
  }

  function scoreButton(ep) {
    const { name, value, season } = scoreOf(ep), showId = ep.show.id;
    const b = el('button', 'spot-btn spot-score', value == null ? 'Score' : String(value));
    b.type = 'button';
    b.title = value == null ? `${name}: none yet. Click to give one` : `${name}: ${value} out of 20. Click to change it`;
    b.setAttribute('aria-label', b.title);
    b.addEventListener('click', () => {
      const form = el('form', 'spot-score-form'), box = el('input');
      form.noValidate = true;
      Object.assign(box, { type: 'text', inputMode: 'decimal', autocomplete: 'off', placeholder: '–', value: value ?? '' });
      box.setAttribute('aria-label', `${name}, 0 to 20`);
      wheelScore(box);
      const save = el('button', 'spot-btn main', 'Save'), cancel = el('button', 'spot-btn', 'Cancel');
      cancel.type = 'button';
      const back = () => { form.replaceWith(b); b.focus(); };
      cancel.addEventListener('click', back);
      form.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.preventDefault(); back(); } });
      box.addEventListener('input', () => box.setCustomValidity(''));
      form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const v = parseScore(box);
        if (v === null || v === value) { back(); return; }
        if (Number.isNaN(v)) { box.setCustomValidity('Use a number from 0 to 20.'); box.reportValidity(); return; }
        save.disabled = cancel.disabled = true;
        try {
          await (season ? setSeasonScore(season, v) : setScore(showId, v));
        } catch (err) {
          save.disabled = cancel.disabled = false;
          H.showBanner(`Score not saved: ${err.message}`, 'error');
          return;
        }
        H.showBanner(`${name} set to ${v}`, 'info');
        setTimeout(H.hideBanner, 2000);
        if (detail?.show.id !== showId) return;
        if (!season) detail.show.score = v;
        else for (const x of detail.episodes) if (x.seasonEntity?.id === season) x.seasonEntity.score = v;
        form.remove();
        drawDetail();
        body.querySelector('.spot-score')?.focus({ preventScroll: true });
      });
      form.append(box, el('span', null, '/ 20'), save, cancel);
      b.replaceWith(form);
      box.focus();
      box.select();
    });
    return b;
  }

  function showInfo(ep) {
    const show = detail?.show || ep.show;
    const box = el('section', 'spot-show');
    box.append(el('h2', null, english(show)));
    const status = ep.seasonEntity?.status || show.status;
    const one = [H.STATUS_LABELS[status] || status];
    if (!isMovie(ep) && show.watchedEpisodeCount != null) {
      one.push(show.totalEpisodes ? `${show.watchedEpisodeCount} of ${show.totalEpisodes} seen` : `${show.watchedEpisodeCount} seen`);
    }
    if (show.score != null) one.push(`score ${show.score}`);
    box.append(el('p', 'spot-line', one.join(' · ')));
    if (!detail) return box;
    const two = [isMovie(ep) ? 'Film' : show.trackingSpace === 'ANIME' ? 'Anime' : 'TV'];
    if (show.genresRaw?.length) two.push(show.genresRaw.join(', '));
    const studios = [...new Set(show.studioCredits.edges.map((e) => e.node.studio.name))];
    if (studios.length) two.push(studios.join(', '));
    const first = Math.min(...detail.episodes.filter((e) => e.season > 0 || isMovie(ep)).map((e) => timeOf(e) ?? Infinity));
    if (Number.isFinite(first)) two.push(`${first <= Date.now() ? 'started' : 'starts'} ${H.fmtShortDate(new Date(first))}`);
    box.append(el('p', 'spot-line', two.join(' · ')), badgeRow(show, () => drawDetail()));
    if (show.contentUnknown && !asked.has(show.id)) { // once per visit
      asked.add(show.id);
      lookUp(show).then((changed) => { if (changed && detail?.show === show) drawDetail(); });
    }
    if (show.synopsis) {
      const text = el('p', 'spot-synopsis', plainText(show.synopsis)), more = el('button', 'spot-more');
      more.type = 'button';
      const paint = () => {
        const open = unfolded === show.id;
        text.classList.toggle('short', !open);
        more.textContent = open ? 'Less' : 'More';
        more.setAttribute('aria-expanded', String(open));
      };
      more.addEventListener('click', () => { unfolded = unfolded === show.id ? null : show.id; paint(); });
      paint();
      box.append(text, more);
    }
    return box;
  }

  /** "More" only under a text that is cut. */
  function trimMore() {
    const text = body.querySelector('.spot-synopsis.short');
    if (text) text.nextSibling.hidden = text.scrollHeight <= text.clientHeight + 2;
  }

  const bandKey = (ep) => (ep ? `${ep.show.id}:${bandSeason ?? ep.season}` : '');

  /** The season's episodes; another season can be picked when there are several. */
  function buildBand(ep) {
    const all = detail.episodes.filter((e) => e.seasonEntity?.status !== 'SKIPPED' || e.id === ep.id);
    if (all.length < 2) return null;
    const seasons = [...new Set(all.map((e) => e.season))].sort((a, b) => (a || 1e9) - (b || 1e9));
    const season = bandSeason ?? ep.season;
    const name = (n) => (n === 0 ? 'Specials' : `Season ${n}`);
    const box = el('section', 'spot-others');
    const head = el('div', 'spot-others-head');
    head.append(el('h2', null, 'Other episodes'));
    if (seasons.length > 1) {
      const pick = el('select');
      pick.id = 'spot-season';
      pick.setAttribute('aria-label', 'Season');
      for (const n of seasons) pick.append(new Option(name(n), n, false, n === season));
      pick.addEventListener('change', () => {
        bandSeason = Number(pick.value);
        drawDetail();
        body.querySelector('#spot-season')?.focus();
      });
      head.append(pick);
    }
    const strip = el('div', 'spot-band');
    strip.dataset.of = bandKey(ep);
    for (const e of all.filter((x) => x.season === season).sort((a, b) => a.episode - b.episode)) {
      const b = el('button', 'spot-ep');
      b.type = 'button';
      if (e.id === ep.id) b.setAttribute('aria-current', 'true');
      const state = H.availState(e), t = timeOf(e);
      const note = e.state === 'WATCHED' ? 'seen' : state === 'ready' ? 'ready' : t === null ? 'no date' : H.fmtShortDate(new Date(t));
      const top = el('span', 'spot-ep-top');
      top.append(el('span', null, e.episode >= 5000 ? 'E?' : `E${e.episode}`), el('span', null, note));
      b.append(top, el('span', 'spot-ep-title', e.title || 'No title yet'));
      b.classList.toggle('seen', e.state === 'WATCHED');
      b.addEventListener('click', () => {
        select(e);
        body.querySelector('.spot-ep[aria-current]')?.focus({ preventScroll: true });
      });
      strip.append(b);
    }
    box.append(head, strip);
    return box;
  }

  /* ── The view ── */

  function mount(container) {
    if (root?.isConnected) return;
    root = el('div', 'spotlight');
    pane = el('main', 'spot-pane');
    stage = el('div', 'spot-art');
    body = el('div', 'spot-body');
    tools = el('div', 'spot-tools');
    tools.hidden = true;
    for (const [text, name, act] of [['‹', 'Previous picture', () => stepArt(-1)],
      ['Art', 'Choose the picture', openArt], ['›', 'Next picture', () => stepArt(1)]]) {
      const b = el('button', 'spot-btn', text);
      b.type = 'button';
      b.title = name;
      if (text !== 'Art') b.setAttribute('aria-label', name);
      b.addEventListener('click', act);
      tools.append(b);
    }
    pane.append(stage, body, tools);
    loadingArt = null;
    const side = el('aside', 'spot-side');
    side.setAttribute('aria-label', 'Episodes in order');
    const head = el('div', 'spot-side-head');
    const now = el('button', 'spot-btn', 'Today');
    now.type = 'button';
    now.addEventListener('click', () => { goNow(); showPane(); });
    const next = el('button', 'spot-btn', 'Next to watch');
    next.type = 'button';
    next.addEventListener('click', async () => { await goNext(); showPane(); });
    const jump = el('div', 'spot-jump');
    jump.append(next, now);
    head.append(el('h2', null, 'In order'), jump);
    list = el('div', 'spot-list');
    earlier = el('button', 'spot-earlier');
    earlier.type = 'button';
    earlier.addEventListener('click', readBack);
    list.addEventListener('scroll', () => { if (list.scrollTop < 300) readBack(); }, { passive: true });
    dogs = credit([{ reasons: [{ sources: ['ddd'] }] }]);
    dogs.hidden = true;
    side.append(head, dogs, list);
    root.append(pane, side);
    container.replaceChildren(root);
    // one above the other, the bar with these buttons stays under the menu: how high both are
    const nav = document.querySelector('.top-nav');
    const measure = () => {
      root?.style.setProperty('--spot-top', `${Math.round(nav.offsetHeight + (parseFloat(getComputedStyle(nav).top) || 0))}px`);
      root?.style.setProperty('--spot-bar', `${head.offsetHeight}px`);
    };
    sizes?.disconnect();
    sizes = new ResizeObserver(measure);
    sizes.observe(nav);
    sizes.observe(head);
    measure();
  }

  /** On a narrow screen the episode is above the list: what was picked has to be seen. */
  function showPane() {
    if (root?.isConnected && matchMedia('(max-width: 900px)').matches) window.scrollTo({ top: 0 });
  }

  /** The next one to watch: the earliest unseen episode with a file, of what you are watching (the last
   *  NEXT_DAYS days). In the middle of the list. None: the next to air. */
  async function goNext() {
    if (filling) {  // it may be older than the weeks shown so far
      const here = root, mine = turn;
      H.showBanner('Loading…', 'loading');
      await filling;
      H.hideBanner();
      if (here !== root || mine !== turn) return; // you went elsewhere meanwhile
    }
    const since = near(NEXT_DAYS);
    const fits = (ep) => unwatched(ep) && fileOf(ep) && timeOf(ep) >= since && (ep.season !== 0 || isMovie(ep))
      && (ep.seasonEntity?.status || ep.show.status) === 'WATCHING';
    const row = rows.find((r) => r.eps.some(fits));
    if (!row) { goNow(); return; }
    select(row.eps.find(fits), true);
    centre(() => rowEl(row.key)?.getBoundingClientRect());
  }

  /** Today in the middle of the list. In full: today's first one you can watch, else the next to air. */
  function goNow() {
    const today = rows.filter((r) => r.day === near(0)), can = (ep) => unwatched(ep) && fileOf(ep);
    const coming = (ep) => !H.hasAired(ep);
    const fresh = (ep) => coming(ep) && ep.state !== 'WATCHED';
    const next = today.find((r) => r.eps.some(can)) || today.find((r) => r.eps.some(fresh))
      || rows.find((r) => r.eps.some(fresh)) || rows.find((r) => r.eps.some(coming)) || rows.at(-1);
    if (!next) { sel = null; drawDetail(); return; }
    select((next.day === near(0) && next.eps.find(can)) || next.eps.find(fresh) || next.eps.find(coming) || next.eps.at(-1), true);
    centre(todayBox);
  }

  /** Reads and draws; `silent` keeps everything you were looking at. True once it is shown.
   *  At first the weeks around today, then the rest. Coming back to the view: what it held, at once,
   *  then what changed. */
  async function render(silent = false) {
    const opening = !root?.isConnected;
    if (refreshing && !opening) { again = true; return false; }
    if (opening) {
      mount(document.getElementById('calendar'));
      sel = null;
      detail = null;
      // only the days a refresh reads again are kept
      for (const [id, ep] of loaded) if ((timeOf(ep) ?? 0) < near(NEXT_DAYS)) loaded.delete(id);
      if (from !== null) from = Math.max(from, near(NEXT_DAYS));
    }
    const here = root, gone = () => here !== root || !here.isConnected; // another view was picked meanwhile
    const start = near(AROUND), end = near(-AROUND), back = near(NEXT_DAYS);
    const first = from === null;
    refreshing = true;
    again = false;
    try {
      if (first) {
        H.showBanner('Loading…', 'loading');
        await take(start, end);
        from = start;
        if (gone()) return false;
        H.hideBanner();
      }
      const rest = first ? Promise.all([take(back, start), take(end, FAR)]) : take(back, FAR);
      const read = rest.then(() => { from = Math.min(from, back); });
      if (first) {
        filling = read.then(() => { filling = null; if (!gone()) drawList(); }, () => { filling = null; });
      }
      if (opening) { drawList(); goNow(); }
      await read;
      if (first) await filling;
      if (gone()) return false;
      if (!first) drawList();
      if (!sel) goNow();
      else if (!opening) await refreshDetail();
      return true;
    } catch (err) {
      if (!gone()) H.showBanner(`Failed to load: ${err.message}`, 'error');
      return false;
    } finally {
      if (here === root) {
        refreshing = false;
        if (again && here?.isConnected) render(true);
      }
    }
  }

  /** What the pane shows, the clock included: an episode that airs meanwhile is drawn again. */
  function signature(d) {
    return d && JSON.stringify([d.show, d.episodes.map(({ show, ...e }) => e), d.episodes.map(H.availState)]);
  }

  async function refreshDetail() {
    const mine = turn, id = sel.showId;
    const got = await fetchDetail(id);
    if (mine !== turn || !got || !root.isConnected) return;
    if (drawn === signature(got)) return;
    const focus = pane.contains(document.activeElement) ? document.activeElement : null;
    // a list perhaps open, a score being typed: the next refresh does it
    if (focus?.tagName === 'SELECT' || body.querySelector('.spot-score-form')) return;
    detail = got;
    const y = body.scrollTop;
    const button = body.contains(focus) ? [...body.querySelectorAll('button, a')].indexOf(focus) : -1;
    drawDetail();
    body.scrollTop = y;
    if (button >= 0) body.querySelectorAll('button, a')[button]?.focus({ preventScroll: true });
  }

  /** The previous / next banner in the list. */
  function move(step) {
    const i = rows.findIndex((r) => r.eps.some((ep) => ep.id === sel?.epId));
    const row = rows[i < 0 ? 0 : i + step];
    if (!row) return;
    select(mainOf(row), true);
    scrollToRow(row.key, true);
  }

  return { render, drawList, goNow, goNext, move, close: () => { turn++; root = null; refreshing = false; } };
}
