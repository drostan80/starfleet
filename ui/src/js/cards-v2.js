/**
 * cards-v2.js — the episode cards (user 2026-10-22); the only design since 2026-11-11 (the Classic
 * cards and the Settings switch were retired at the user's word).
 *
 *  - card:   art only, the left link bar (download button included), a status indicator circle,
 *            a small status-colour tab bottom right (hover → the flower picker); hovering the card
 *            adds a frosted title / SxxExx / air time.
 *  - tile:   a banner alone (Month, 3D / week planner); its details and links open in a panel beside it.
 *  - row:    the 1D planner: the regular card on the left of its banner, the details over the banner on hover.
 *
 * calendar.js hands its helpers over with registerHelpers() (no import cycle).
 */

import { minutesOf } from './minutes.js?v=1';
import { buildStatusBtn } from './status-picker.js?v=4';

let H = null;
export function registerHelpers(helpers) { H = helpers; }

/**
 * The first episode of a season (green) and its last one (orange-red) stand out in every calendar and
 * planner view (user 2026-12-23; Month only since 2026-10-22). A collapsed run of episodes is marked
 * for what it holds; a whole season on one day counts as a first episode.
 */
export function markSeasonEnds(root, episodes) {
  const regular = episodes.filter((e) => e.kind === 'REGULAR' && e.season > 0);
  if (regular.some((e) => e.episode === 1)) root.classList.add('ep-first');
  else if (regular.some((e) => e.isSeasonFinale)) root.classList.add('ep-last');
}

/* ── Pieces ──────────────────────────────────────────────── */

const CLOCK = '<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8.5"/><path d="M10 5.5V10l3 2"/></svg>';
const DOT = '<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8.5"/><circle class="fill" cx="10" cy="10" r="3.8"/></svg>';
const TICK = '<svg viewBox="0 0 20 20"><circle class="ring" cx="10" cy="10" r="8.5"/><path d="M6 10.4l2.7 2.7L14 7.6"/></svg>';

function el(tag, className) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  return e;
}

/**
 * The airing / viewing indicator: grey clock circle (not aired), blinking blue dot (airing now),
 * grey tick (aired, not watched), blue ticked circle (watched). A button — it marks / unmarks
 * watched like the classic ✓ did (onWatchToggle keeps the `watched` class and data-state).
 */
function buildIndicator(ep) {
  const watched = ep.state === 'WATCHED';
  let phase = 'aired';
  if (H.isEpisodeAiringNow(ep)) phase = 'airing';
  else if (!H.hasAired(ep)) phase = 'future';

  const btn = el('button', `ind ind-${phase}${watched ? ' watched' : ''}`);
  btn.dataset.state = ep.state;
  btn.innerHTML = `<span class="g g-clock">${CLOCK}</span><span class="g g-dot">${DOT}</span>`
    + `<span class="g g-tick">${TICK}</span>`;
  const phaseText = { future: 'Not yet aired', airing: 'Airing now', aired: {
    ready: 'Available — not watched', downloading: 'Downloading — not watched',
  }[H.availState(ep)] || 'Aired — not available' }[phase];
  const apply = () => {
    btn.title = btn.classList.contains('watched') ? 'Watched — click to unmark'
      : `${phaseText} — click to mark watched`;
  };
  apply();
  const wid = ep.watchEvents?.edges?.[0]?.node?.id;
  if (wid) btn.dataset.watchEventId = wid;
  btn.addEventListener('click', async (e) => {
    e.stopPropagation();
    await H.onWatchToggle(btn, ep);
    apply();
    btn.closest('.mt')?.classList.toggle('mt-watched', btn.classList.contains('watched'));
  });
  return btn;
}

/** The status marker: a small square in the status colour (a folder tab); hover → the flower. */
function buildStatusTab(ep) {
  const status = ep.seasonEntity?.status || ep.show.status || 'WATCHING';
  const wrap = buildStatusBtn({ id: ep.show.id, currentStatus: status, onPick: H.onStatusChange });
  wrap.classList.add('status-tab');
  return wrap;
}

/** The left link bar of a card, with the download button added at its foot. */
/**
 * The show's links, but AniList and MAL open the entry this episode belongs to: the show's own are
 * its first season's. No entry known for this season: no icon, rather than another season's page.
 */
function linksOf(ep) {
  const links = ep.show.externalIds?.edges?.map((e) => e.node) || [];
  if (ep.show.mediaShape === 'MOVIE' || !ep.seasonEntity) return links;
  const { anilistId, malId } = ep.listEntry || {};
  return [...links.filter((l) => l.service !== 'anilist' && l.service !== 'mal'),
    ...(anilistId ? [{ service: 'anilist', url: `https://anilist.co/anime/${anilistId}` }] : []),
    ...(malId ? [{ service: 'mal', url: `https://myanimelist.net/anime/${malId}` }] : [])];
}

export function buildBar(ep, cfg, horizontal = false) {
  const filePath = ep.show.mediaShape === 'MOVIE' ? ep.filePathRadarr : ep.filePathSonarr;
  const strip = H.buildSvcStrip(linksOf(ep), null, filePath,
    ep.availableLocally, cfg, H.episodeCtx(ep), ep.jellyfinUrl);
  if (horizontal) strip.classList.add('h');
  if (ep.availableLocally && filePath) {
    const dl = el('a', 'svc svc-dl on');
    dl.title = 'Download';
    dl.innerHTML = H.downloadSvg;
    dl.href = '#';
    dl.addEventListener('click', (e) => {
      e.preventDefault();
      H.startDownload({
        showTitle: ep.show.displayTitle,
        label: H.fmtEpBadge(ep) + (ep.title ? ` — ${ep.title}` : ''),
        filePath,
        episodeId: ep.id,
        showId: ep.show.id,
        season: ep.season ?? null,
        episode: ep.episode ?? null,
      });
      dl.classList.add('triggered');
      setTimeout(() => dl.classList.remove('triggered'), 1200);
    });
    strip.appendChild(dl);
  }
  return { strip, filePath };
}

function airTimeText(ep, withZone = true) {
  if (H.isDateOnly(ep)) return 'all day';
  return withZone ? H.fmtAirTime(ep.airDateUtc) : H.fmtTimeOnly(ep.airDateUtc);
}

/* ── Showing the hover band without a mouse ─────────────── */

/**
 * Is the pointer in use a mouse (or a pen) or a finger? On <html> for the hover rules of the cards:
 * `@media (hover)` describes the machine, and says "touch" for a mouse on some of them, which showed
 * the details with their buttons switched off (user 2026-12-24).
 */
const setPointer = (kind) => { document.documentElement.dataset.ptr = kind; };
setPointer(window.matchMedia('(hover: hover)').matches ? 'mouse' : 'touch');
for (const type of ['pointerover', 'pointerdown']) {
  window.addEventListener(type, (e) => setPointer(e.pointerType === 'touch' ? 'touch' : 'mouse'), { capture: true, passive: true });
}

let _infoDismissWired = false;

/**
 * Show / hide a card's details (class `info-on`; an `info-change` event {on, x, y} lets a tile open its
 * popup where the press happened).
 */
function setInfo(root, on, pt = {}) {
  root.classList.toggle('info-on', on);
  root.dispatchEvent?.(new CustomEvent('info-change', { detail: { on, x: pt.x, y: pt.y } }));
}

/** A tap anywhere outside a card that shows its band hides it again. */
function wireInfoDismiss() {
  if (_infoDismissWired) return;
  _infoDismissWired = true;
  document.addEventListener('touchstart', (e) => {
    document.querySelectorAll('.info-on').forEach((n) => {
      if (!n.contains(e.target)) setInfo(n, false);
    });
  }, { passive: true });
}

/**
 * Touchscreens have no hover (user 2026-10-23): a long press on the card shows its band / panel (the
 * press that ends the hold neither plays the episode nor opens the browser's menu); a tap elsewhere
 * hides it.
 */
export function attachInfo(root) {
  wireInfoDismiss();
  let timer = null;
  let held = false;
  let sx = 0;
  let sy = 0;
  const cancel = () => clearTimeout(timer);
  root.addEventListener('touchstart', (e) => {
    held = false;  // whatever is touched: a tap on a button after the hold must count
    // a.ln-open and .ln-big cover a List poster: a press on them is a press on the card
    if (e.target.closest?.('button:not(.ln-big), a:not(.ln-open)')) return;
    const t = e.touches[0];
    sx = t.clientX;
    sy = t.clientY;
    cancel();
    timer = setTimeout(() => {
      held = true;
      setInfo(root, true, { x: sx, y: sy });
      navigator.vibrate?.(15);
    }, 450);
  }, { passive: true });
  root.addEventListener('touchmove', (e) => {
    const t = e.touches[0];
    if (Math.hypot(t.clientX - sx, t.clientY - sy) > 10) cancel();
  }, { passive: true });
  root.addEventListener('touchend', cancel);
  root.addEventListener('touchcancel', cancel);
  // capture: the click that ends a long press must not reach the art's play handler
  root.addEventListener('click', (e) => {
    if (held) {
      held = false;
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);
  root.addEventListener('contextmenu', (e) => {
    if (held || root.classList.contains('info-on')) e.preventDefault();
  });
}

/* ── The card ────────────────────────────────────────────── */

/**
 * The cover-art picker (top left of a card): picks for the slot the card shows — the shared cover of
 * a special / OVA / bonus movie, else the episode's season — and updates every card sharing it.
 */
function buildPosterPicker(ep) {
  const pick = el('button', 'card2-art-btn');
  pick.title = 'Choose cover art';
  pick.textContent = '🖼';
  pick.addEventListener('click', async (e) => {
    e.stopPropagation();
    pick.disabled = true;
    const key = H.artKey(ep);
    const kindSlot = key.startsWith('kind:') ? ep.kind : 'REGULAR';
    const seasonId = key.startsWith('season:') ? ep.seasonEntity.id : null;
    try {
      const result = await H.getShowArtAssets(ep.show.id);
      H.openArtPicker({ id: ep.show.id, artAssets: result.artAssets || [] }, seasonId, 'poster', null, (url) => {
        if (kindSlot === 'SPECIAL') ep.show.specialPosterUrl = url;
        else if (kindSlot === 'OVA') ep.show.ovaPosterUrl = url;
        else if (kindSlot === 'BONUS_MOVIE') ep.show.bonusMoviePosterUrl = url;
        else if (seasonId) ep.seasonEntity.posterUrl = url;
        else ep.show.posterUrl = url;
        if (!seasonId && kindSlot === 'REGULAR') H.posterCache.set(ep.show.id, url);
        document.querySelectorAll(`.card-art[data-art-key="${key}"]`).forEach((art) => {
          let img = art.querySelector('img');
          if (!img) {
            img = document.createElement('img');
            art.prepend(img);
          }
          if (url) img.src = url;
          else img.remove();  // deselected: the next page load shows the fallback
        });
      }, (msg) => H.showBanner(msg, 'error'), kindSlot);
    } catch {
      /* the picker reports its own errors; nothing to undo */
    }
    pick.disabled = false;
  });
  return pick;
}

/** `plain`: only the bar and the art (the 1D row puts its own indicator, info and status tab). */
export function buildCardV2(ep, cfg, { plain = false } = {}) {
  const card = el('article', plain ? 'show-card card2 card2-plain' : 'show-card card2');
  card.dataset.episodeId = ep.id;
  card.dataset.showId = ep.show.id;

  const { strip, filePath } = buildBar(ep, cfg);
  card.appendChild(strip);

  const art = el('div', 'card-art card2-art');
  art.dataset.showId = ep.show.id;
  art.dataset.artKey = H.artKey(ep);
  if (ep.availableLocally) {
    art.classList.add('art-playable');
    art.addEventListener('click', () => H.launchMpv(filePath, cfg, H.episodeCtx(ep)));
  }
  const posterUrl = H.coverFor(ep) || H.posterCache.get(ep.show.id) || null;
  if (posterUrl) {
    const img = document.createElement('img');
    img.src = posterUrl;
    img.alt = ep.show.displayTitle;
    if (cfg.tmdb_api_key) {
      img.onerror = () => {
        img.remove();
        H.posterCache.delete(ep.show.id);
        H.fetchTmdbPoster(ep.show, cfg.tmdb_api_key);
      };
    }
    art.appendChild(img);
  } else if (cfg.tmdb_api_key) {
    H.fetchTmdbPoster(ep.show, cfg.tmdb_api_key);
  }

  art.appendChild(buildPosterPicker(ep));
  if (plain) {
    card.appendChild(art);
    attachInfo(card);  // its links
    return card;
  }
  markSeasonEnds(card, [ep]);
  art.appendChild(buildIndicator(ep));

  // Hover, on frosted glass: the title centred on top; under it the air time (left) and SxxExx (right).
  const frost = el('div', 'card2-frost');
  const title = el('a', 'card2-title');
  title.href = `show.html?id=${encodeURIComponent(ep.show.id)}`;
  title.textContent = ep.show.displayTitle;
  title.title = ep.show.displayTitle;
  title.addEventListener('click', (e) => e.stopPropagation());
  const badge = el('span', 'card2-badge');
  badge.textContent = H.fmtEpBadge(ep);
  const time = el('span', 'card2-time');
  time.textContent = airTimeText(ep);
  const change = H.airChangeBadge(ep);
  if (change) time.appendChild(change);
  H.airEditable(time, ep);
  const line = el('div', 'card2-line');
  line.append(time, badge);
  const top = el('div', 'card2-top');
  top.append(title, line);
  const mins = minutesOf(ep);
  if (mins) { const m = el('div', 'card2-mins'); m.textContent = mins; top.append(m); }
  frost.append(top);
  art.appendChild(frost);
  attachInfo(card);

  card.appendChild(art);
  card.appendChild(buildStatusTab(ep));
  return card;
}

/* ── The banner row (1D planner) ────────────────────── */

export function setBannerImage(box, url, cfg, show, lazy = false) {
  box.querySelector('img.bn-img')?.remove();
  const img = document.createElement('img');
  img.className = 'bn-img';
  img.alt = '';
  if (lazy) img.loading = 'lazy';
  img.src = url;
  img.onerror = () => {
    img.remove();
    box.classList.remove('has-img');
    if (cfg?.tmdb_api_key && show) H.fetchTmdbBackdrop(show, cfg.tmdb_api_key);
  };
  box.prepend(img);
  box.classList.add('has-img');
}

/** A banner found later (TMDB) is put on every banner row of that show that has none. */
export function patchBannerRows(showId, url) {
  document.querySelectorAll(`.bn-banner[data-show-id="${showId}"]:not(.has-img)`)
    .forEach((box) => setBannerImage(box, url, null, null));
}

/** A banner shows the season's own art when it has some, else the show's. */
export function bannerFor(ep) {
  return ep.seasonEntity?.bannerUrl || ep.show.bannerUrl || H.backdropCache.get(ep.show.id) || null;
}

/** Banners with the same key show the same picture (a pick updates them all). */
function bannerKey(ep) {
  return ep.seasonEntity?.id ? `season:${ep.seasonEntity.id}` : `show:${ep.show.id}`;
}

/** The banner-art picker (top left of a banner): picks for the episode's season (else the show). */
function buildBannerPicker(ep, cfg) {
  const pick = el('button', 'bn-art');
  pick.title = 'Choose banner art';
  pick.textContent = '🖼';
  pick.addEventListener('click', async () => {
    pick.disabled = true;
    try {
      const result = await H.getShowArtAssets(ep.show.id);
      const seasonId = ep.seasonEntity?.id || null;
      const key = bannerKey(ep);
      H.openArtPicker({ id: ep.show.id, artAssets: result.artAssets || [] }, seasonId, 'banner', null, (url) => {
        if (seasonId) ep.seasonEntity.bannerUrl = url;
        else {
          ep.show.bannerUrl = url;
          H.backdropCache.set(ep.show.id, url);
        }
        const shown = bannerFor(ep);
        if (shown) {
          document.querySelectorAll(`.bn-banner[data-banner-key="${key}"]`)
            .forEach((b) => setBannerImage(b, shown, cfg, ep.show));
        }
      }, (msg) => H.showBanner(msg, 'error'));
    } catch {
      /* the picker reports its own errors; nothing to undo */
    }
    pick.disabled = false;
  });
  return pick;
}

/** The 1D row: the regular card on the left, its banner beside it; the details lie over the banner on hover. */
export function buildBannerRow(ep, cfg) {
  const row = el('article', 'banner-row with-card');
  row.dataset.episodeId = ep.id;
  row.dataset.showId = ep.show.id;
  markSeasonEnds(row, [ep]);
  row.appendChild(buildCardV2(ep, cfg, { plain: true }));

  const box = el('div', 'bn-banner');
  box.dataset.showId = ep.show.id;
  box.dataset.bannerKey = bannerKey(ep);
  const bannerSrc = bannerFor(ep);
  if (bannerSrc) setBannerImage(box, bannerSrc, cfg, ep.show);
  else if (cfg.tmdb_api_key) H.fetchTmdbBackdrop(ep.show, cfg.tmdb_api_key);

  box.appendChild(el('div', 'bn-scrim'));

  const info = el('div', 'bn-info');
  const title = el('a', 'bn-title');
  title.href = `show.html?id=${encodeURIComponent(ep.show.id)}`;
  title.textContent = ep.show.displayTitle;
  title.title = ep.show.displayTitle;
  info.appendChild(title);
  const line = el('div', 'bn-line');
  const badge = el('span', 'bn-badge');
  badge.textContent = H.fmtEpBadge(ep);
  line.appendChild(badge);
  const time = el('span', 'bn-time');
  time.textContent = airTimeText(ep, false);
  const change = H.airChangeBadge(ep);
  if (change) time.appendChild(change);
  H.airEditable(time, ep);
  line.appendChild(time);
  const mins = minutesOf(ep);
  if (mins) { const m = el('span', 'bn-mins'); m.textContent = mins; line.appendChild(m); }
  info.appendChild(line);
  if (ep.title) {
    const epTitle = el('div', 'bn-ep-title');
    epTitle.textContent = ep.title;
    info.appendChild(epTitle);
  }
  box.appendChild(info);

  box.appendChild(buildIndicator(ep));

  box.appendChild(buildBannerPicker(ep, cfg));
  attachInfo(box);

  row.appendChild(box);
  row.appendChild(buildStatusTab(ep));
  return row;
}

/** A collapsed run of episodes (1D, tiles): a banner row like the others, the count in place of the episode line. */
export function buildBannerGroup(showGroup, cfg, onExpand) {
  const { show, episodes } = showGroup;
  const row = el('article', 'banner-row group-row');
  row.dataset.showId = show.id;
  markSeasonEnds(row, episodes);

  const box = el('div', 'bn-banner');
  box.dataset.showId = show.id;
  box.dataset.bannerKey = bannerKey(episodes[0]);
  const bannerSrc = bannerFor(episodes[0]);
  if (bannerSrc) setBannerImage(box, bannerSrc, cfg, show);
  else if (cfg.tmdb_api_key) H.fetchTmdbBackdrop(show, cfg.tmdb_api_key);
  box.appendChild(el('div', 'bn-scrim'));

  const info = el('div', 'bn-info');
  const title = el('span', 'bn-title');
  title.textContent = show.displayTitle;
  title.title = show.displayTitle;
  info.appendChild(title);
  const line = el('div', 'bn-line');
  const count = el('span', 'bn-badge');
  count.textContent = `${episodes.length} EPISODES`;
  line.appendChild(count);
  info.appendChild(line);
  const first = episodes[0];
  const last = episodes[episodes.length - 1];
  const sxx = `S${String(first.season ?? 0).padStart(2, '0')}`;
  const range = el('div', 'bn-ep-title');
  range.textContent = `${sxx}E${String(first.episode ?? 0).padStart(2, '0')}–E${String(last.episode ?? 0).padStart(2, '0')} · click to expand`;
  info.appendChild(range);
  box.appendChild(info);

  row.appendChild(box);
  row.addEventListener('click', onExpand);
  return row;
}

/* ── The details panel of a banner tile ──────────────────── */

const PANEL_DELAY_MS = 120;  // crossing a tile on the way to another does not open its panel
const FLOWER_DELAY_MS = 220;
let _panel = null;           // the open one
let _panelTimer = 0;
let _panelWired = false;

/** A banner's details are being looked at: the calendar must not redraw under them. */
export function detailsOpen() { return Boolean(_panel?.isConnected); }

function closePanel() {
  clearTimeout(_panelTimer);
  if (!_panel) return;
  if (_panel.isConnected) _panel.hidePopover?.();
  _panel.classList.remove('show');
  _panel = null;
}

/** Beside the tile, so the next tiles of the column stay free; under it where there is no room (a phone). */
function placePanel(panel, tile) {
  const r = tile.getBoundingClientRect();
  const w = panel.offsetWidth;
  const h = panel.offsetHeight;
  const edge = 8;
  const lap = 3;  // over the tile's edge: the pointer never crosses a gap
  let left = r.right - lap;
  let top = r.top;
  if (left + w > window.innerWidth - edge) left = r.left - w + lap;
  if (left < edge) {
    left = Math.max(edge, Math.min(r.left, window.innerWidth - w - edge));
    top = r.bottom + h > window.innerHeight - edge ? r.top - h + lap : r.bottom - lap;
  }
  panel.style.left = `${left}px`;
  panel.style.top = `${Math.max(edge, Math.min(top, window.innerHeight - h - edge))}px`;
}

function buildPanel(ep, cfg) {
  const panel = el('div', 'mt-tip');
  panel.popover = 'manual';  // the top layer: no scrolling box cuts it off
  const head = el('a', 'mt-tip-head');
  head.href = `show.html?id=${encodeURIComponent(ep.show.id)}`;
  head.textContent = `${ep.show.displayTitle} - ${H.fmtEpBadge(ep)}`;
  panel.appendChild(head);
  if (ep.title) {
    const name = el('div', 'mt-tip-ep');
    name.textContent = ep.title;
    panel.appendChild(name);
  }
  const time = el('div', 'mt-tip-time');
  time.textContent = [airTimeText(ep), minutesOf(ep)].filter(Boolean).join(' · ');
  const change = H.airChangeBadge(ep);
  if (change) time.appendChild(change);
  H.airEditable(time, ep);
  panel.append(time, buildBar(ep, cfg, true).strip);
  return panel;
}

/** Title, SxxExx, episode name, air time and links on hover, on a long press or with the keyboard. */
function attachPanel(tile, ep, cfg) {
  if (!_panelWired) {
    _panelWired = true;
    window.addEventListener('scroll', closePanel, { passive: true, capture: true });
  }
  let panel = null;
  const open = () => {
    clearTimeout(_panelTimer);
    if (!tile.isConnected || (panel && _panel === panel)) return;
    closePanel();
    if (!panel) {
      panel = buildPanel(ep, cfg);
      tile.appendChild(panel);
    }
    _panel = panel;
    panel.classList.add('show');
    panel.showPopover?.();
    placePanel(panel, tile);
  };
  tile.addEventListener('pointerover', (e) => {
    if (e.pointerType !== 'mouse') return;
    clearTimeout(_panelTimer);
    // Resting on the status corner makes room for its flower; crossing it on the way to the panel does not.
    if (e.target.closest('.status-btn-wrap')) _panelTimer = setTimeout(closePanel, FLOWER_DELAY_MS);
    else _panelTimer = setTimeout(open, PANEL_DELAY_MS);
  });
  tile.addEventListener('pointerleave', (e) => { if (e.pointerType === 'mouse') closePanel(); });
  tile.addEventListener('focusin', (e) => {
    if (e.target.matches(':focus-visible') && !e.target.closest('.status-btn-wrap')) open();
  });
  tile.addEventListener('focusout', (e) => { if (!tile.contains(e.relatedTarget)) closePanel(); });
  tile.addEventListener('info-change', (e) => (e.detail.on ? open() : closePanel()));
  attachInfo(tile);
}

/* ── The banner tile (Month, and the 3D / week planner) ──── */

/**
 * One episode as its banner alone, like the posters (user 2026-12-23): the play triangle when it is
 * available, the indicator and the status tab; everything else is in the panel. A click on the banner
 * opens the show.
 */
export function buildBannerTile(ep, cfg) {
  const tile = el('article', 'mt');
  tile.dataset.episodeId = ep.id;
  tile.dataset.showId = ep.show.id;
  markSeasonEnds(tile, [ep]);

  const box = el('div', 'bn-banner mt-banner');
  box.dataset.showId = ep.show.id;
  box.dataset.bannerKey = bannerKey(ep);
  const bannerSrc = bannerFor(ep);
  if (bannerSrc) setBannerImage(box, bannerSrc, cfg, ep.show);
  else if (cfg.tmdb_api_key) H.fetchTmdbBackdrop(ep.show, cfg.tmdb_api_key);
  const fallback = el('div', 'mt-fallback');  // until a banner is found
  fallback.textContent = ep.show.displayTitle;
  box.appendChild(fallback);

  if (ep.availableLocally) {
    const filePath = ep.show.mediaShape === 'MOVIE' ? ep.filePathRadarr : ep.filePathSonarr;
    const play = el('button', 'mt-play');
    play.title = 'Play in mpv';
    play.textContent = '▶';
    play.addEventListener('click', () => H.launchMpv(filePath, cfg, H.episodeCtx(ep)));
    box.appendChild(play);
  }
  box.append(buildBannerPicker(ep, cfg), buildIndicator(ep));
  box.addEventListener('click', (e) => {
    if (e.target.closest('button, a')) return;
    window.location.href = `show.html?id=${encodeURIComponent(ep.show.id)}`;
  });

  tile.append(box, buildStatusTab(ep));
  attachPanel(tile, ep, cfg);
  return tile;
}
