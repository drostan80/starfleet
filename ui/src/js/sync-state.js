/**
 * "Waiting to sync": a small mark in the bar while AniList or MAL do not have a change yet
 * (LCARS saves at once and tells them in the background, list_queue.py). Nothing shows when
 * a change goes through within a few seconds, which is the normal case.
 */
import { gql } from './api.js?v=48';

const WHAT = { status: 'status', progress: 'episodes watched', score: 'score', started_at: 'start date', completed_at: 'end date', delete: 'removal', repeat: 'rewatch' };
const NAME = { anilist: 'AniList', mal: 'MAL' };
const FIRST_MS = 6000, AGAIN_MS = 15_000;
let timer = null, button = null, list = [];

function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
const both = (a) => a.join(' and ');

function details() {
  const dlg = el('dialog', 'rm-dialog sf-dialog'), ul = el('ul', 'sync-list');
  for (const w of list) {
    const li = el('li'), name = w.seasonNumber ? `${w.title} · season ${w.seasonNumber}` : w.title;
    if (w.showId) { const a = el('a', '', name); a.href = `show.html?id=${encodeURIComponent(w.showId)}`; li.append(a); } else li.append(el('b', '', name));
    li.append(el('small', '', `${w.what.map((k) => WHAT[k] ?? k).join(', ')} → ${both(w.services.map((s) => NAME[s] ?? s))}`));
    if (w.error) li.append(el('small', '', `Last try: ${w.error}`));
    ul.append(li);
  }
  const close = el('button', 'btn-secondary', 'Close'), row = el('div', 'sf-dialog-row'); close.addEventListener('click', () => dlg.close());
  const all = el('a', 'btn-secondary', 'See all of it'); all.href = 'reviews.html#sync'; all.addEventListener('click', () => dlg.close()); row.append(close, all);
  dlg.append(el('h2', '', 'Waiting to sync'), el('p', '', 'Saved in Starfleet. These are sent by themselves as soon as the site answers.'), ul, row);
  dlg.addEventListener('click', (e) => { if (e.target === dlg) dlg.close(); });
  dlg.addEventListener('close', () => dlg.remove());
  document.body.append(dlg); dlg.showModal();
}

function paint() {
  if (!list.length) { button?.remove(); button = null; return; }
  if (!button) {
    const at = document.querySelector('.top-nav .nav-icon-btn'); if (!at) return;
    button = el('button', 'sync-wait'); button.type = 'button'; button.addEventListener('click', details); at.before(button);
  }
  button.textContent = `⇅ ${list.length}`;
  const say = `${list.length} change${list.length === 1 ? '' : 's'} waiting to sync with AniList or MAL`;
  button.title = say; button.setAttribute('aria-label', say);
}

async function check() {
  timer = null;
  if (document.hidden) { look(AGAIN_MS); return; }
  try { list = (await gql('{ listQueue { showId title seasonNumber services what error } }')).listQueue; } catch { list = []; }
  paint();
  if (list.length) look(AGAIN_MS);
}
function look(ms) { if (!timer) timer = setTimeout(check, ms); }

window.addEventListener('starfleet:changed', () => look(FIRST_MS)); // api.js, after every change
look(3000);
