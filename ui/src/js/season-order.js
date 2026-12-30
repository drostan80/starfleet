/**
 * The show page's cards, in the order they are drawn, and which start open (user 2026-12-30).
 *
 * Old to new, so every episode reads in order from top to bottom: seasons and side pieces by their
 * decimal number (RULEBOOK R1.13a), a season's parts and the films or specials aired inside it by
 * their first episode, splitting the season's own card where they fall. A mini group (R1.13b) stays
 * one block, after the card it starts in. Season 0 and pieces with no known place come last.
 *
 * Each level's episodes are exactly the ones its spans hold (Season.episodeIds): nothing is guessed.
 */

const PLACEHOLDER = 5000; // R1.0a: from here up an absolute number only means "no date yet"
const absOf = (ep) => ep?.absoluteNumber ?? Infinity;
const seen = (ep) => ep.state === 'WATCHED';

export function planCards(show, targetSeason = null) {
  const byId = new Map(show.episodes.map((ep) => [ep.id, ep]));
  const levels = show.levels || [];
  const children = new Map();
  const level = new Map(levels.map((lv) => [lv.id, lv]));
  const deep = new Set(); // a special filed under a mini group or a part: shown with that season
  for (const lv of levels) {
    let up = level.get(lv.parentId);
    if (!up) continue;
    if (up.parentId) {
      if ((lv.episodeIds || []).every((id) => up.episodeIds?.includes(id))) continue; // its group lists them
      deep.add(lv.id);
      for (let n = 0; n < 9 && level.has(up.parentId); n++) up = level.get(up.parentId);
    }
    if (!children.has(up.id)) children.set(up.id, []);
    children.get(up.id).push(lv);
  }
  const epsOf = (lv) => (lv.episodeIds || []).map((id) => byId.get(id)).filter(Boolean);
  const firstAbs = (lv) => Math.min(Infinity, ...epsOf(lv).map(absOf));
  const place = (lv) => (lv.seasonNumber === 0 || lv.decimalSeasonNumber == null ? Infinity : lv.decimalSeasonNumber);
  // Infinity - Infinity is NaN: two without a place are told apart by their first episode
  const by = (key) => (a, b) => (key(a) === key(b) ? 0 : key(a) - key(b));
  const top = levels.filter((lv) => !lv.parentId).sort((a, b) => by(place)(a, b) || by(firstAbs)(a, b));

  const cards = [], shown = new Set();
  for (const lv of top) {
    const subs = children.get(lv.id) || [];
    const isGroup = (c) => deep.has(c.id) || (c.kind !== 'part' && /minis$/i.test(c.label || ''));
    const groups = subs.filter(isGroup).sort(by(firstAbs));
    const inside = subs.filter((c) => !isGroup(c)).sort((a, b) => by(firstAbs)(a, b) || (a.partNumber ?? 0) - (b.partNumber ?? 0));
    const inSubs = new Set(subs.flatMap((c) => c.episodeIds || []));
    let rest = epsOf(lv).filter((ep) => !inSubs.has(ep.id)).sort(by(absOf)); // nothing listed twice
    const own = [], block = [];
    const season = (eps) => { const c = { level: lv, eps, nested: false, split: own.length }; own.push(c); block.push(c); };
    // a season in parts keeps its own card on top, even when the parts hold every episode
    if (inside.some((c) => c.kind === 'part') && !(rest.length && absOf(rest[0]) < firstAbs(inside[0]))) season([]);
    for (const c of inside) {
      const at = firstAbs(c), before = rest.filter((ep) => absOf(ep) < at);
      if (before.length) season(before);
      rest = rest.filter((ep) => absOf(ep) >= at);
      block.push({ level: c, eps: epsOf(c), nested: c.kind === 'part' });
    }
    if (rest.length || !own.length) season(rest);
    for (const c of own) if (own.filter((x) => x.eps.length).length > 1 && c.eps.length) c.range = `(ep ${c.eps[0].episode}–${c.eps.at(-1).episode})`;
    for (const g of groups) {
      const at = firstAbs(g);
      let i = block.length - 1; // after the last card that starts before the group does
      while (i > 0 && !(block[i].eps.length && Math.min(...block[i].eps.map(absOf)) <= at)) i--;
      if (at === Infinity || at >= PLACEHOLDER || !block[i].eps.length) i = block.length - 1;
      while (block[i + 1]?.group) i++;
      block.splice(i + 1, 0, { level: g, eps: epsOf(g), nested: true, group: true });
    }
    for (const c of block) c.season = lv;
    cards.push(...block);
    for (const x of [lv, ...subs]) for (const id of x.episodeIds || []) shown.add(id);
  }
  chooseOpen(show, cards, epsOf, targetSeason);
  return { cards, orphans: show.episodes.filter((ep) => !shown.has(ep.id)) };
}

/** Open: what you are in the middle of. Else the next season to watch; nothing when all is seen. */
function chooseOpen(show, cards, epsOf, targetSeason) {
  const left = (c) => c.eps.some((ep) => !seen(ep));
  const wanted = targetSeason == null ? [] : cards.filter((c) => c.season.kind === 'tvdb_season' && c.season.seasonNumber === targetSeason);
  for (const c of cards) c.open = c.level.status === 'WATCHING' && left(c) && epsOf(c.level).some(seen);
  if (wanted.length) for (const c of wanted) c.open = c.level.status !== 'SKIPPED' || c.level === c.season;
  if (show.mediaShape === 'MOVIE' && cards.length === 1) cards[0].open = true;
  if (cards.some((c) => c.open)) return;
  const next = cards.find((c) => c.season.kind === 'tvdb_season' && c.season.seasonNumber > 0
    && (c.level === c.season || c.level.kind === 'part') && left(c)
    && ['WATCHING', 'PLANNED', null, undefined].includes(c.level.status));
  if (next) next.open = true;
}
