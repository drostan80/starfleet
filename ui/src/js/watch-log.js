/* What was watched and when, in a small window beside what was clicked: a day of the Stats page's
 * calendar, or a title of the List page. Each date can be corrected there. A click outside, or
 * Escape, closes it. */
import { gql } from './api.js?v=51';
import { broadcastWatched } from './auto-refresh.js?v=1';

const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const button = (text, cls, fn) => { const b = el('button', cls, text); b.type = 'button'; b.addEventListener('click', fn); return b; };
const two = (n) => String(n).padStart(2, '0');
const code = (w) => (w.season == null ? '' : `S${two(w.season)}E${two(w.episode)}`);
const clock = (w) => (w.timed ? new Date(w.at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) : 'no time');
const shortDay = (w) => new Date(w.timed ? w.at : `${w.at.slice(0, 10)}T12:00:00`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });
const longDay = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
const forField = (d) => `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}T${two(d.getHours())}:${two(d.getMinutes())}`;

let box = null, anchor = null, turn = 0;

export function closeWatchLog() { box?.remove(); box = null; turn++; }
document.addEventListener('pointerdown', (e) => { if (box && !box.contains(e.target)) closeWatchLog(); }, true);
document.addEventListener('keydown', (e) => { if (box && e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); closeWatchLog(); } }, true);
addEventListener('resize', () => { if (box && !box.contains(document.activeElement)) closeWatchLog(); }); // a phone's keyboard resizes the page too

function place() {
  const w = box.offsetWidth, h = box.offsetHeight, a = anchor;
  box.style.left = `${Math.max(8, Math.min(innerWidth - w - 8, a.left + a.width / 2 - w / 2))}px`;
  box.style.top = `${a.bottom + 8 + h <= innerHeight - 8 ? a.bottom + 8 : Math.max(8, a.top - h - 8)}px`;
}

/** `at`: the element clicked. `{day, types, head}` for a day, `{showId, season, head}` for a title. */
export async function openWatchLog(at, what) {
  closeWatchLog();
  const mine = turn;
  anchor = at.getBoundingClientRect();
  box = el('section', 'wl'); box.setAttribute('role', 'dialog'); box.setAttribute('aria-label', 'What was watched');
  box.append(el('p', 'wl-none', 'Looking…')); document.body.append(box); place();
  await fill(what, mine);
}

async function fill(what, mine, said = '') {
  let rows;
  try {
    rows = (await gql('query($day: String, $showId: ID, $season: Int) { watchLog(day: $day, showId: $showId, season: $season) }',
      { day: what.day, showId: what.showId, season: what.season })).watchLog;
  } catch (err) { if (mine === turn) { box.replaceChildren(el('p', 'wl-none', `It did not load: ${err.message}`)); place(); } return; }
  if (mine !== turn) return; // closed, or another one opened meanwhile
  if (what.types) rows = rows.filter((w) => what.types(w.type));
  const head = el('header'), mins = rows.reduce((t, w) => t + w.mins, 0);
  head.append(el('h3', '', what.day ? longDay(what.day) : what.head),
    el('span', '', `${rows.length} watched${what.day && mins ? `, ${(mins / 60).toFixed(1)} h` : ''}`));
  const list = el('ul'); for (const w of rows) list.append(row(w, what, mine));
  box.replaceChildren(head, ...(said ? [el('p', 'wl-said', said)] : []),
    rows.length ? list : el('p', 'wl-none', what.day ? 'Nothing left on this day.' : 'No viewing with a date. Mark an episode watched on its show page, then correct its date here.'));
  place();
}

function row(w, what, mine) {
  const li = el('li'), name = el('a', '', w.title), line = el('div', 'wl-what'); name.href = `show.html?id=${encodeURIComponent(w.show)}`;
  const sub = [code(w), w.name && w.name !== 'TBA' ? w.name : ''].filter(Boolean).join(' · ');
  if (what.day) line.append(name, sub ? el('small', '', sub) : ''); else line.append(el('span', '', sub || w.title));
  if (w.batch) line.append(el('small', 'wl-batch', 'marked in one go, not counted as this day'));
  const when = button('', 'wl-when', () => edit(li, w, what, mine)); when.title = 'Correct the date and time';
  when.append(el('span', '', what.day ? clock(w) : `${shortDay(w)}, ${clock(w)}`), el('i', '', '✎'));
  li.append(line, when); return li;
}

function edit(li, w, what, mine) {
  const form = el('form', 'wl-edit'), field = el('input'), error = el('p', 'wl-error'), was = new Date(w.at);
  field.type = 'datetime-local'; field.required = true; field.value = forField(was); field.max = forField(new Date()); field.setAttribute('aria-label', 'Watched on');
  const save = el('button', 'btn-primary', 'Save'); save.type = 'submit';
  form.append(field, save, button('Cancel', 'btn-secondary', () => li.replaceWith(row(w, what, mine))), error);
  form.addEventListener('submit', async (e) => {
    e.preventDefault(); if (field.value === forField(was)) { li.replaceWith(row(w, what, mine)); return; }
    save.disabled = true;
    try {
      const to = new Date(field.value);
      await gql('mutation($ids: [ID!]!, $at: DateTime!) { updateWatchEvents(ids: $ids, watchedAt: $at) }', { ids: w.ids, at: to.toISOString() });
      broadcastWatched(); window.dispatchEvent(new CustomEvent('starfleet:refresh-after-watch'));
      if (mine === turn) await fill(what, mine, `${code(w) || w.title}: now ${to.toLocaleString('en-GB', { day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit' })}.`);
    } catch (err) { error.textContent = err.message; save.disabled = false; place(); }
  });
  li.querySelector('.wl-when').replaceWith(form); field.focus(); place();
}
