/**
 * Spotlight — the calendar view with one episode in full and every episode in order beside it
 * (user, 2026-12-27).
 *
 * Left: the show's background art (one at random, never a banner or a poster), the episode, the show,
 * and a band with the season's other episodes. Right: every episode by date, as banners, with no last
 * day; the past loads as you scroll up. calendar.js owns the filters and the helpers (`H`).
 */
import { gql, fetchEpisodesInRange } from './api.js?v=42';
import { plainText } from './plain-text.js?v=1';

const DAY = 86_400_000;
const FAR = '2100-01-01T00:00:00Z';   // later than any known air date
const FLOOR = Date.UTC(1950, 0, 1);   // earlier than any
const FIRST_BACK = 30, BACK = 60;     // days of past: at first, and each time you scroll up
const RECENT = 60;                    // a silent refresh reads again from this many days ago

const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

const AIR = 'airDateUtc airPrecision airLocalDate airedAt runtimeMinutes';
const SHOW_QUERY = `
  query Spotlight($id: ID!, $after: String) {
    show(id: $id) {
      id displayTitle titleEnglish status score mediaShape trackingSpace durationMinutes
      watchedEpisodeCount totalEpisodes synopsis genresRaw
      studioCredits(first: 5) { edges { node { studio { name } } } }
      artAssets { id seasonId kind url language }
      episodes(first: 200, after: $after) {
        edges { node {
          id season episode kind title synopsis isSeasonFinale state ${AIR}
          availableViaSonarr availableViaRadarr availableLocally filePathSonarr filePathRadarr
          seasonEntity { id parentId status score }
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

  let root, pane, list, earlier;       // the view's own elements
  let loaded = new Map();              // episode id → episode, everything read so far
  let from = 0;                        // the past is read back to here (ms)
  let rows = [];                       // [{ key, eps }] as drawn
  let sel = null;                      // { showId, epId }
  let detail = null;                   // fetchDetail() of the selected show
  let art = { showId: null, url: null, bad: new Set() };
  let bandSeason = null;               // the season the band shows (null: the episode's own)
  let drawn = null;                    // signature() of the pane as drawn
  let turn = 0;                        // a slow answer for a show you left is dropped
  let readingBack = false;

  /* ── The list ── */

  const near = (days) => { const d = new Date(); d.setHours(0, 0, 0, 0); return d.getTime() - days * DAY; };

  async function read(start, end) {
    return fetchEpisodesInRange(new Date(start).toISOString(), end === FAR ? FAR : new Date(end).toISOString());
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
      else rows.push({ key: ep.id, eps: [ep] });
    }
  }

  function numberText(eps) {
    const [a, z] = [eps[0], eps.at(-1)];
    if (isMovie(a)) return 'Film';
    const e = (ep) => (ep.episode >= 5000 ? 'E?' : `E${ep.episode}`);
    const season = a.season === 0 ? 'Special ' : a.season > 1 ? `S${a.season} ` : '';
    return season + (eps.length > 1 ? `${e(a)} to ${e(z)}` : e(a)) + (z.isSeasonFinale ? ', finale' : '');
  }

  function buildRow(row) {
    const ep = row.eps[0];
    const b = el('button', 'spot-row');
    b.type = 'button';
    b.dataset.key = row.key;
    const top = el('span', 'spot-when');
    top.append(el('span', null, when(ep)), el('span', null, numberText(row.eps)));
    const change = H.airChangeBadge(ep);
    if (change) top.firstChild.append(' ', change);
    // `bn-banner` + the show id: a wide picture found later on TMDB is put here (patchBannerRows)
    const box = el('span', 'spot-banner bn-banner');
    box.dataset.showId = ep.show.id;
    const url = H.bannerFor(ep);
    if (url) H.setBannerImage(box, url, H.cfg(), ep.show);
    b.append(top, box, el('span', 'spot-title', english(ep.show)));
    b.classList.toggle('seen', row.eps.every((x) => x.state === 'WATCHED'));
    b.addEventListener('click', () => select(ep, true));
    return b;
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

  /** Draws the list again; what you were looking at stays where it is. */
  function drawList() {
    if (!root) return;
    const top = list.getBoundingClientRect().top;
    const held = [...list.querySelectorAll('.spot-row')].find((r) => r.getBoundingClientRect().bottom > top);
    const at = held && { key: held.dataset.key, y: held.getBoundingClientRect().top };
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    arrange();
    seen.disconnect();
    list.replaceChildren(earlier, ...rows.map(buildRow));
    if (!rows.length) list.append(el('p', 'spot-none', 'Nothing here with these filters.'));
    earlier.hidden = from <= FLOOR;
    earlier.textContent = `Earlier than ${H.fmtShortDate(new Date(from))}`;
    list.querySelectorAll('.spot-row').forEach((r) => seen.observe(r));
    mark();
    const same = at && rowEl(at.key);
    if (same) list.scrollTop += same.getBoundingClientRect().top - at.y;
    if (focused) rowEl(focused)?.focus({ preventScroll: true });
  }

  const rowEl = (key) => list.querySelector(`.spot-row[data-key="${CSS.escape(key)}"]`);
  const rowOf = (epId) => rows.find((r) => r.eps.some((ep) => ep.id === epId));

  function mark() {
    const key = sel && rowOf(sel.epId)?.key;
    list.querySelectorAll('.spot-row').forEach((r) => {
      if (r.dataset.key === key) r.setAttribute('aria-current', 'true');
      else r.removeAttribute('aria-current');
    });
  }

  function scrollToRow(key, onlyIfHidden = false) {
    const r = rowEl(key);
    if (!r) return;
    const a = r.getBoundingClientRect(), box = list.getBoundingClientRect();
    if (onlyIfHidden && a.top >= box.top && a.bottom <= box.bottom) return;
    list.scrollTop += a.top - box.top - 4;
  }

  /** The past, a stretch at a time. An empty stretch is followed by a longer one. */
  async function readBack() {
    if (readingBack || from <= FLOOR) return;
    readingBack = true;
    earlier.disabled = true;
    try {
      const before = rows.length;
      for (let days = BACK, tries = 0; from > FLOOR && rows.length === before && tries < 4; tries++) {
        const start = Math.max(FLOOR, from - days * DAY);
        const got = await read(start, from);
        for (const ep of got) loaded.set(ep.id, ep);
        from = start;
        if (!got.length) days *= 6;
        drawList();
      }
    } catch (err) {
      H.showBanner(`Failed to load: ${err.message}`, 'error');
    } finally {
      readingBack = false;
      earlier.disabled = false;
    }
  }

  /* ── The details ── */

  /** One background at random: the season's own or the show's, without text when there is one. */
  function pickArt(ep) {
    const own = [ep.seasonEntity?.id, ep.seasonEntity?.parentId].filter(Boolean);
    const any = (detail?.show.artAssets || []).filter((a) => a.kind === 'BACKGROUND' && !art.bad.has(a.url));
    const fits = any.filter((a) => !a.seasonId || own.includes(a.seasonId));
    const all = fits.length ? fits : any; // only another season has one: better than none
    const plain = all.filter((a) => !a.language);
    const pool = plain.length ? plain : all;
    return pool.length ? pool[Math.floor(Math.random() * pool.length)].url : null;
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
    if (fresh) pane.scrollTop = 0;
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

  function drawArt() {
    const box = pane.querySelector('.spot-art');
    if (!box) return;
    box.querySelector('img')?.remove();
    if (!art.url) return;
    const img = el('img');
    img.alt = '';
    img.dataset.url = art.url;
    img.src = art.url.replace('image.tmdb.org/t/p/original/', 'image.tmdb.org/t/p/w1280/');
    img.onerror = () => {
      if (!img.isConnected) return;
      art.bad.add(art.url);
      const ep = current();
      art.url = ep && pickArt(ep);
      drawArt();
    };
    box.prepend(img);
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
    const minutes = ep.runtimeMinutes || ep.show.durationMinutes;
    if (minutes) out.push(`${minutes} min`);
    out.push(ep.state === 'WATCHED' ? 'Watched' : STATE[H.availState(ep)]);
    return out.join(' · ');
  }

  function drawDetail() {
    const ep = current();
    const band = pane.querySelector('.spot-band');
    const left = band?.dataset.of === bandKey(ep) ? band.scrollLeft : null;
    if (!ep) { pane.replaceChildren(el('p', 'spot-none', 'Pick an episode in the list.')); return; }

    drawn = signature(detail);
    const picture = pane.querySelector('.spot-art img');
    const hero = el('div', 'spot-art');
    const head = el('div', 'spot-head');
    head.append(el('p', 'spot-date', when(ep)),
      el('h1', null, ep.title || (isMovie(ep) ? english(ep.show) : ep.episode >= 5000 ? english(ep.show) : `Episode ${ep.episode}`)),
      el('p', 'spot-line', episodeLine(ep)));
    hero.append(head);

    const text = el('div', 'spot-text');
    const about = el('section');
    if (ep.synopsis) about.append(el('p', null, plainText(ep.synopsis)));
    about.append(actions(ep));
    text.append(about, showInfo(ep));
    pane.replaceChildren(hero, text);
    if (picture && picture.dataset.url === art.url) hero.prepend(picture); // the same one: no flicker
    else drawArt();
    const others = detail && buildBand(ep);
    if (others) {
      pane.append(others);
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
    box.append(open);
    return box;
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
    box.append(el('p', 'spot-line', two.join(' · ')));
    if (show.synopsis) box.append(el('p', null, plainText(show.synopsis)));
    return box;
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
        pane.querySelector('#spot-season')?.focus();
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
        pane.querySelector('.spot-ep[aria-current]')?.focus({ preventScroll: true });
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
    const side = el('aside', 'spot-side');
    side.setAttribute('aria-label', 'Episodes in order');
    const head = el('div', 'spot-side-head');
    const now = el('button', 'spot-btn', 'Now');
    now.type = 'button';
    now.addEventListener('click', goNow);
    head.append(el('h2', null, 'In order'), now);
    list = el('div', 'spot-list');
    earlier = el('button', 'spot-earlier');
    earlier.type = 'button';
    earlier.addEventListener('click', readBack);
    list.addEventListener('scroll', () => { if (list.scrollTop < 300) readBack(); }, { passive: true });
    side.append(head, list);
    root.append(pane, side);
    container.replaceChildren(root);
  }

  /** The next episode to air (not one you saw already), at the top of the list. */
  function goNow() {
    const coming = (ep) => !H.hasAired(ep);
    const fresh = (ep) => coming(ep) && ep.state !== 'WATCHED';
    const next = rows.find((r) => r.eps.some(fresh)) || rows.find((r) => r.eps.some(coming)) || rows.at(-1);
    if (!next) { sel = null; drawDetail(); return; }
    select(next.eps.find(fresh) || next.eps.find(coming) || next.eps.at(-1), true);
    scrollToRow(next.key);
  }

  /** Reads and draws; `silent` keeps everything you were looking at. True once it is shown. */
  async function render(silent = false) {
    const container = document.getElementById('calendar');
    const opening = !root?.isConnected;
    if (opening) {
      mount(container);
      loaded = new Map();
      sel = null;
      detail = null;
      from = near(FIRST_BACK);
    }
    const here = root;
    if (!silent) H.showBanner('Loading…', 'loading');
    try {
      const start = silent && !opening ? Math.max(from, near(RECENT)) : from;
      const got = await read(start, FAR);
      if (here !== root || !root.isConnected) return false; // another view was picked meanwhile
      for (const [id, ep] of loaded) if ((timeOf(ep) ?? 0) >= start) loaded.delete(id);
      for (const ep of got) loaded.set(ep.id, ep);
      if (!silent) H.hideBanner();
      drawList();
      if (!sel) goNow();
      else await refreshDetail();
      return true;
    } catch (err) {
      H.showBanner(`Failed to load: ${err.message}`, 'error');
      return false;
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
    if (focus?.tagName === 'SELECT') return; // perhaps open: the next refresh does it
    detail = got;
    const y = pane.scrollTop;
    const button = focus && [...pane.querySelectorAll('button, a')].indexOf(focus);
    drawDetail();
    pane.scrollTop = y;
    if (focus) pane.querySelectorAll('button, a')[button]?.focus({ preventScroll: true });
  }

  /** The previous / next banner in the list. */
  function move(step) {
    const i = rows.findIndex((r) => r.eps.some((ep) => ep.id === sel?.epId));
    const row = rows[i < 0 ? 0 : i + step];
    if (!row) return;
    select(row.eps[0], true);
    scrollToRow(row.key, true);
  }

  return { render, drawList, goNow, move, close: () => { turn++; root = null; } };
}
