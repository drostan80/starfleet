/* Asks for a score when a season or a film was just finished: ticked here, or watched in a player or
 * in Jellyfin (LCARS knows from its status history). One small card, one title at a time.
 * Imported for its effect by the pages that use calendar.js. */
import { gql, setScore, setSeasonScore } from './api.js?v=41';
import { parseScore, wheelScore } from './score-input.js?v=1';

const KEY = 'starfleet_score_later'; // this browser: the finished titles you did not want to score
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const later = () => { try { return JSON.parse(localStorage.getItem(KEY)) ?? {}; } catch { return {}; } };
const idOf = (t) => `${t.season ?? t.show}@${t.at}`;
function put(list) {
  const old = Object.entries(later()).filter(([, at]) => Date.now() - at < 7 * 864e5); // LCARS asks for 3 days
  try { localStorage.setItem(KEY, JSON.stringify(Object.fromEntries([...old, ...list.map((t) => [idOf(t), Date.now()])]))); } catch { /* asked again next time */ }
}
let card = null, asking = false;
const close = () => { card?.remove(); card = null; };

async function look() {
  if (asking || card || document.hidden) return;
  asking = true;
  try {
    const no = later(), list = (await gql('{ toScore }')).toScore.filter((t) => !(idOf(t) in no));
    if (list.length && !card) show(list);
  } catch { /* not worth a message: it asks again at the next refresh */ } finally { asking = false; }
}
function show(list) {
  close();
  const t = list[0], rest = list.slice(1), next = () => (rest.length ? show(rest) : close());
  card = el('aside', 'ask'); card.setAttribute('aria-label', 'Score what you finished');
  if (t.poster) { const img = el('img'); img.src = t.poster.replace('image.tmdb.org/t/p/original', 'image.tmdb.org/t/p/w185'); img.alt = ''; img.onerror = () => img.remove(); card.append(img); }
  const right = el('div', 'ask-in'), row = el('form', 'ask-row'), box = el('input'), bad = el('p', 'ask-bad'); bad.hidden = true;
  const name = el('a', 'ask-title', t.title); name.href = `show.html?id=${encodeURIComponent(t.show)}`;
  Object.assign(box, { type: 'text', inputMode: 'decimal', autocomplete: 'off', placeholder: '–' }); box.setAttribute('aria-label', 'Score, 0 to 20'); wheelScore(box);
  const save = el('button', 'btn-primary', 'Save'), skip = el('button', 'btn-secondary', 'No score'), x = el('button', 'ask-x', '×');
  skip.type = x.type = 'button'; x.title = rest.length ? 'Close, and do not ask for any of these' : 'Close';
  row.append(box, el('span', 'ask-max', '/ 20'), save, skip);
  right.append(el('p', 'ask-what', `Finished${t.n ? ` · Season ${t.n}` : ''}${rest.length ? ` · ${rest.length} more` : ''}`), name, row, bad);
  card.append(right, x); document.body.append(card);
  skip.addEventListener('click', () => { put([t]); next(); });
  x.addEventListener('click', () => { put(list); close(); });
  row.addEventListener('submit', async (e) => {
    e.preventDefault();
    const v = parseScore(box);
    if (v === null) { box.focus(); return; }
    if (Number.isNaN(v)) { bad.textContent = 'Use a number from 0 to 20.'; bad.hidden = false; box.select(); return; }
    save.disabled = skip.disabled = true;
    try {
      await (t.season ? setSeasonScore(t.season, v) : setScore(t.show, v));
      window.dispatchEvent(new CustomEvent('starfleet:scored', { detail: { show: t.show, season: t.season, score: v } }));
      next();
    } catch (err) { save.disabled = skip.disabled = false; bad.textContent = `Not saved: ${err.message}`; bad.hidden = false; }
  });
}
let soon;
const lookSoon = () => { clearTimeout(soon); soon = setTimeout(look, 900); };
for (const name of ['starfleet:refresh-after-watch', 'starfleet:auto-refresh', 'starfleet:completed']) window.addEventListener(name, lookSoon);
setTimeout(look, 3000); // after the page's own requests
