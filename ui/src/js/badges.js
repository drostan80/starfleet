/**
 * What is in a show or film: rough icons, and the reasons behind them on a click (user 2027-01-02;
 * lcars content_badges.py). Wherever something comes from Does the Dog Die, credit() stands beside
 * it: their terms ask for those words, linked and in view, on every page that shows their data.
 */
import { gql } from './api.js?v=52';

const MASK = '<path d="M4 5c5-1.700 11-1.700 16 0v6c0 5-3.500 8.700-8 10.200C7.500 19.700 4 16 4 11z"/>';
const ICONS = {
  ecchi: '<path d="M12 20s-7.500-4.600-7.500-10A4.200 4.200 0 0 1 12 7.300 4.200 4.200 0 0 1 19.500 10c0 5.400-7.500 10-7.500 10z"/>',
  nudity: '<path d="M2.500 12S6 5.500 12 5.500 21.500 12 21.500 12 18 18.500 12 18.500 2.500 12 2.500 12z"/><circle cx="12" cy="12" r="3"/>',
  erotic: '<path d="M12 2.500c1 4 6 6 6 11.500a6 6 0 0 1-12 0c0-2.500 1.500-4 2.500-5.500.5 1.500 1.300 2.200 2 2.500C10.500 8 10.800 5 12 2.500z"/>',
  violence: '<path d="M4 3.500l12 12M20 3.500l-12 12M13.500 18l5-5M10.500 18l-5-5M17 16.500l3.500 3.500M7 16.500L3.500 20"/>',
  gore: '<path d="M9 2.500s-5 6-5 9.500a5 5 0 0 0 10 0C14 8.500 9 2.500 9 2.500z"/><path d="M18 12.500s-2.500 3-2.500 5a2.500 2.500 0 0 0 5 0c0-2-2.500-5-2.500-5z"/>',
  psychological: '<path d="M9 21.500v-3.500H7.500a2 2 0 0 1-2-2v-2.500L3.500 12.500 5.500 9a7.500 7.500 0 1 1 12.500 6v6.500"/><path d="M12.500 9.500a1 1 0 0 1 1 1 2 2 0 0 1-2.200 1.800 3 3 0 0 1-2.500-3.200 3.700 3.700 0 0 1 4-3.300 4 4 0 0 1 3.400 4"/>',
  // a raised hand: stop
  sexual_violence: '<path d="M7 12.500V6a1.500 1.500 0 0 1 3 0v5M10 10.500V4a1.500 1.500 0 0 1 3 0v6.500M13 10.500V5.500a1.500 1.500 0 0 1 3 0V12M16 12V8.500a1.500 1.500 0 0 1 3 0V15a6.500 6.500 0 0 1-6.500 6.500c-3 0-4.500-1.200-6-3.800L4 13.600a1.500 1.500 0 0 1 2.500-1.600L8 14"/>',
  flashing: '<path d="M13.500 2.500L5 13.500h6l-1 8 8.500-11h-6z"/>',
  // the two masks of the commedia dell'arte
  sad: `${MASK}<path d="M7 11.200c1.200.2 2.400-.3 3.200-1.300M17 11.200c-1.200.2-2.400-.3-3.200-1.300M9 16.800c1-1.900 5-1.900 6 0"/>`,
  happy: `${MASK}<path d="M7 10.800c.8-1.400 2.400-1.400 3.200 0M13.800 10.800c.8-1.400 2.400-1.400 3.200 0M8 14c1 3.300 7 3.300 8 0z"/>`,
  after_credits: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 9h7M7 12h4M14 12.500v4l3.500-2z"/>',
  bechdel: '<circle cx="8" cy="7" r="3.200"/><circle cx="16.500" cy="8" r="2.700"/><path d="M2.500 19.500c0-4 2.300-6.500 5.500-6.500s5.500 2.500 5.500 6.500M15 13.700c3.600-.9 6.500 1.300 6.500 5.800"/>',
};
/** As lcars content_badges.BADGES. */
export const LABELS = { sexual_violence: 'Sexual violence', porn: 'Porn', gore: 'Full gore', psychological: 'Psychological', erotic: 'Erotic',
  nudity: 'Nudity', violence: 'Violence', sad: 'Sad', happy: 'Happy', ecchi: 'Ecchi', flashing: 'Flashing lights', after_credits: 'After the credits',
  bechdel: 'Bechdel test' };
const SOURCES = { anilist: 'AniList', mal: 'MyAnimeList', ddd: 'Does the Dog Die', tmdb: 'TMDB', wikidata: 'Wikidata' };
const NOT_WARNINGS = new Set(['after_credits', 'bechdel']);

const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

export function badgeIcon(key) {
  const i = el('span', 'cb-icon', key === 'porn' ? '18+' : null);
  i.setAttribute('aria-hidden', 'true');
  if (key !== 'porn') i.innerHTML = `<svg viewBox="0 0 24 24">${ICONS[key] || ''}</svg>`;
  return i;
}

const fromDdd = (badges) => (badges || []).some((b) => b.reasons.some((r) => r.sources.includes('ddd')));

/** "Powered by DoesTheDogDie.com": these words and no others. Null when nothing here is theirs. */
export function credit(badges) {
  if (!fromDdd(badges)) return null;
  const a = el('a', 'cb-credit', 'Powered by DoesTheDogDie.com');
  Object.assign(a, { href: 'https://www.doesthedogdie.com', target: '_blank', rel: 'noopener' });
  return a;
}

/** Icons only, three at most, for a list; those only implied and the practical ones stay out.
 * "…" when the details have more to warn of (user 2027-01-02). */
export function smallBadges(show) {
  const all = (show.contentBadges || []).filter((b) => !NOT_WARNINGS.has(b.key));
  const some = all.filter((b) => !b.pale && b.key !== 'flashing').slice(0, 3);
  const more = all.filter((b) => !some.includes(b));
  if (!all.length) return null;
  const box = el('span', 'cb-small');
  box.dataset.ddd = fromDdd(all) ? '1' : '';
  for (const b of some) {
    const s = el('span', `cb cb-${b.key}`);
    s.title = b.label;
    s.setAttribute('role', 'img');
    s.setAttribute('aria-label', b.label);
    s.append(badgeIcon(b.key));
    box.append(s);
  }
  if (more.length) {
    const m = el('span', 'cb-more', '…');
    m.title = `Also: ${more.map((b) => b.label).join(', ')}`;
    m.setAttribute('role', 'img');
    m.setAttribute('aria-label', m.title);
    box.append(m);
  }
  return box;
}

/** Icons, each opening its name and reasons (no words beside them: user 2027-01-02). `onChange(show)` after one is put on or taken off. */
export function badgeRow(show, onChange) {
  const row = el('div', 'cb-row cb-icons');
  const badges = show.contentBadges || [];
  for (const b of badges) {
    const n = el('button', `cb cb-${b.key}${b.pale ? ' pale' : ''}`);
    n.type = 'button';
    n.append(badgeIcon(b.key));
    n.title = b.pale ? `${b.label}: only implied` : b.label;
    n.setAttribute('aria-label', n.title);
    n.setAttribute('aria-haspopup', 'dialog');
    n.addEventListener('click', () => openReasons(show, b, onChange));
    row.append(n);
  }
  if (!badges.length) row.append(el('span', 'cb-none', show.contentUnknown ? 'Content: not looked up yet' : 'Content: nothing known'));
  const add = el('button', 'cb-edit', '+');
  add.type = 'button';
  add.title = 'Add a badge';
  add.setAttribute('aria-label', 'Add a badge');
  add.addEventListener('click', () => openAdd(show, onChange));
  row.append(add);
  const c = credit(badges);
  if (c) row.append(c);
  return row;
}

function dialog(title) {
  const dlg = el('dialog', 'rm-dialog cb-dialog'), h = el('h2', null, title);
  h.id = 'cb-title';
  dlg.setAttribute('aria-labelledby', h.id);
  dlg.append(h);
  dlg.addEventListener('click', (e) => { e.stopPropagation(); if (e.target === dlg) dlg.close(); });
  dlg.addEventListener('keydown', (e) => e.stopPropagation()); // the page's own keys rest meanwhile
  dlg.addEventListener('close', () => dlg.remove());
  return dlg;
}

function button(text, cls, act) {
  const b = el('button', cls, text);
  b.type = 'button';
  b.addEventListener('click', act);
  return b;
}

const capital = (t) => t[0].toUpperCase() + t.slice(1);

function openReasons(show, badge, onChange) {
  const dlg = dialog(badge.label), list = el('ul', 'cb-reasons');
  for (const r of badge.reasons) {
    const li = el('li'), what = el('span', 'cb-what', capital(r.reason));
    if (r.level) what.append(el('span', 'cb-level', r.level));
    const from = el('span', 'cb-from', r.sources.map((s) => SOURCES[s] || s).join(', '));
    if (r.spoiler) {
      const show1 = button('May be a spoiler: show', 'cb-spoiler', () => { show1.replaceWith(what); });
      li.append(show1, from);
    } else li.append(what, from);
    list.append(li);
  }
  if (badge.reasons.length) dlg.append(list);
  if (badge.validated) dlg.append(el('p', null, badge.reasons.length ? 'Validated by you.' : 'Validated by you. The reasons are looked up when the page of the show opens.'));
  else if (badge.byHand) dlg.append(el('p', null, 'Put on by you.'));
  if (badge.pale) dlg.append(el('p', null, 'Only implied or mentioned, by what is known.'));
  const c = credit([badge]);
  if (c) dlg.append(c);
  const row = el('div', 'sf-dialog-row');
  row.append(button('Close', 'btn-primary', () => dlg.close()),
    button('Not right: take it off', 'btn-secondary', () => change(dlg, show, badge.key, badge.byHand && !badge.validated && !badge.reasons.length ? null : false, onChange)));
  dlg.append(row);
  document.body.append(dlg);
  dlg.showModal();
}

function openAdd(show, onChange) {
  const dlg = dialog('Add a badge'), has = new Set((show.contentBadges || []).map((b) => b.key)), box = el('div', 'cb-row');
  for (const [key, label] of Object.entries(LABELS)) {
    if (has.has(key)) continue;
    const b = button(null, `cb cb-${key}`, () => change(dlg, show, key, true, onChange));
    b.append(badgeIcon(key), el('span', null, label));
    box.append(b);
  }
  const row = el('div', 'sf-dialog-row');
  row.append(button('Cancel', 'btn-secondary', () => dlg.close()));
  dlg.append(el('p', null, 'What you choose stays, whatever the sources say.'), box, row);
  document.body.append(dlg);
  dlg.showModal();
}

const FIELDS = 'id contentUnknown contentBadges { key label pale byHand validated reasons { reason level spoiler sources } }';
export const BADGE_FIELDS = FIELDS.slice(3);

async function change(dlg, show, badge, shown, onChange) {
  try {
    const data = await gql(`mutation SetBadge($id: ID!, $badge: String!, $shown: Boolean) {
      setContentBadge(showId: $id, badge: $badge, shown: $shown) { ${FIELDS} } }`, { id: show.id, badge, shown });
    dlg.close();
    onChange(Object.assign(show, data.setContentBadge));
  } catch (e) {
    let p = dlg.querySelector('.cb-error');
    if (!p) dlg.append(p = el('p', 'cb-error'));
    p.textContent = `Not saved: ${e.message}`;
  }
}

/** Asks the sources when something is not known yet; true when the show changed. */
export async function lookUp(show) {
  if (!show.contentUnknown) return false;
  try {
    const data = await gql(`mutation LookUpBadges($id: ID!) { lookUpContentBadges(showId: $id) { ${FIELDS} } }`, { id: show.id });
    Object.assign(show, data.lookUpContentBadges);
    return true;
  } catch { return false; } // asked again the next time the page opens
}
