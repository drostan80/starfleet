/**
 * Reviews, the Badges tab (user 2027-01-02): every badge two weeks old, to keep for good. Only the
 * wrong ones are clicked; "Keep" settles all the others shown. What is kept never changes again.
 */
import { gql } from './api.js?v=52';
import { LABELS, badgeIcon, credit } from './badges.js?v=3';

const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};
const plural = (n, one) => `${n.toLocaleString()} ${one}${n === 1 ? '' : 's'}`;
const TYPES = [['all', 'All'], ['anime', 'Anime'], ['tv', 'TV'], ['movie', 'Films']];

export function badgeTab(mount, counted = () => {}) {
  let data = null, type = 'all';
  const wrong = new Map(); // show id → the badges clicked as wrong
  const top = el('div', 'br-top'), body = el('div');
  mount.replaceChildren(top, body);

  const isWrong = (id, key) => wrong.get(id)?.has(key) ?? false;

  function title(t) {
    const row = el('div', 'br-title'), name = el('a', null, t.title), icons = el('span', 'cb-row cb-icons');
    name.href = `show.html?id=${encodeURIComponent(t.id)}`;
    name.target = '_blank';
    for (const b of t.badges) {
      const label = b.pale ? `${LABELS[b.key]}, only implied` : LABELS[b.key];
      const n = el('button', `cb cb-${b.key}${b.pale ? ' pale' : ''}`);
      n.type = 'button';
      n.append(badgeIcon(b.key));
      const mark = () => {
        const off = isWrong(t.id, b.key);
        n.classList.toggle('br-wrong', off);
        n.setAttribute('aria-pressed', String(off));
        n.title = off ? `${label}: wrong, it will be taken off` : label;
        n.setAttribute('aria-label', n.title);
      };
      n.addEventListener('click', () => {
        const mine = wrong.get(t.id) || new Set();
        if (!mine.delete(b.key)) mine.add(b.key);
        wrong.set(t.id, mine);
        mark();
      });
      mark();
      icons.append(n);
    }
    row.append(name, icons);
    return row;
  }

  function keep(titles, text) {
    const n = el('button', 'btn-primary', text);
    n.type = 'button';
    n.addEventListener('click', async () => {
      n.disabled = true;
      n.textContent = 'Saving…';
      try {
        await gql('mutation ValidateBadges($titles: [ValidatedTitle!]!) { validateBadges(titles: $titles) }', {
          titles: titles.map((t) => ({ id: t.id, badges: t.badges.map((b) => b.key).filter((k) => !isWrong(t.id, k)), wrong: t.badges.map((b) => b.key).filter((k) => isWrong(t.id, k)) })),
        });
        titles.forEach((t) => wrong.delete(t.id));
        await load();
      } catch (e) {
        n.disabled = false;
        n.textContent = text;
        n.after(el('p', 'cb-error', `Not saved: ${e.message}`));
      }
    });
    return n;
  }

  function paint() {
    const shown = data.titles.filter((t) => type === 'all' || t.type === type);
    const pick = el('div', 'view-modes');
    for (const [v, name] of TYPES) {
      const b = el('button', `view-mode${v === type ? ' active' : ''}`, name);
      b.type = 'button';
      b.setAttribute('aria-pressed', String(v === type));
      b.addEventListener('click', () => { type = v; paint(); });
      pick.append(b);
    }
    top.replaceChildren(el('p', null, 'Click what is wrong, then keep the rest. What you keep never changes by itself; new badges come here two weeks after they are found.'));
    if (data.titles.length) top.append(pick);
    const parts = [];
    if (!shown.length) parts.push(el('p', 'sy-empty', data.younger ? `Nothing to validate yet. ${plural(data.younger, 'badge')} will come here once two weeks old.` : 'Nothing to validate.'));
    const groups = new Map(); // by the heaviest badge of each
    for (const t of shown) groups.set(t.badges[0].key, [...(groups.get(t.badges[0].key) || []), t]);
    if (groups.size > 1) parts.push(keep(shown, `Keep everything below (${plural(shown.length, 'title')})`));
    for (const [key, titles] of groups) {
      const part = el('section', 'br-group'), head = el('h2', null);
      const mark = el('span', `cb cb-${key}`);
      mark.append(badgeIcon(key));
      head.append(mark, `${LABELS[key]} (${titles.length})`);
      const list = el('div', 'br-list');
      list.append(...titles.map(title));
      part.append(head, list, keep(titles, `Keep these ${plural(titles.length, 'title')}`));
      parts.push(part);
    }
    if (shown.some((t) => t.badges.some((b) => b.ddd))) parts.push(credit([{ reasons: [{ sources: ['ddd'] }] }]));
    body.replaceChildren(...parts);
  }

  async function load() {
    if (!data) body.replaceChildren(el('p', 'sy-empty', 'Loading…'));
    try {
      data = (await gql('{ badgeReview }')).badgeReview;
      counted(data.titles.length);
      paint();
    } catch (e) { body.replaceChildren(el('p', 'sy-empty', `Could not read this: ${e.message}`)); }
  }
  return load;
}
