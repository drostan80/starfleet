/* The card for a season or a film you just finished: ticked here, or watched in a player or in
 * Jellyfin (LCARS knows from its status history). It asks for the score, or shows the one it has to
 * change it, says when the files are deleted, and offers to keep them. One title at a time; LCARS
 * remembers which cards were answered, so no other device asks again.
 * Imported for its effect by the pages that use calendar.js. */
import { gql, setScore, setSeasonScore } from './api.js?v=41';
import { getKeep, setKeep } from './keep.js?v=13';
import { parseScore, wheelScore } from './score-input.js?v=1';

const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const answered = new Set(); // in this tab: also while LCARS is still being told
const idOf = (t) => `${t.season ?? t.show}@${t.at}`;
function answer(list) {
  for (const t of list) answered.add(idOf(t));
  gql('mutation($t: [ID!]!) { answerFinished(targets: $t) }', { t: list.map((t) => t.season ?? t.show) }).catch(() => { /* asked again on the next page */ });
}
const day = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'long' });
let card = null, asking = false;
const close = () => { card?.remove(); card = null; };

async function look() {
  if (asking || card || document.hidden) return;
  asking = true;
  try {
    const list = (await gql('{ toScore }')).toScore.filter((t) => !answered.has(idOf(t)));
    if (list.length && !card) show(list);
  } catch { /* not worth a message: it asks again at the next refresh */ } finally { asking = false; }
}
function show(list) {
  close();
  const t = list[0], rest = list.slice(1), next = () => (rest.length ? show(rest) : close());
  card = el('aside', 'ask'); card.setAttribute('aria-label', 'What you finished');
  if (t.poster) { const img = el('img'); img.src = t.poster.replace('image.tmdb.org/t/p/original', 'image.tmdb.org/t/p/w185'); img.alt = ''; img.onerror = () => img.remove(); card.append(img); }
  const right = el('div', 'ask-in'), row = el('form', 'ask-row'), box = el('input'), bad = el('p', 'ask-bad'); bad.hidden = true;
  const name = el('a', 'ask-title', t.title); name.href = `show.html?id=${encodeURIComponent(t.show)}`;
  Object.assign(box, { type: 'text', inputMode: 'decimal', autocomplete: 'off', placeholder: '–', value: t.score ?? '' }); box.setAttribute('aria-label', 'Score, 0 to 20'); wheelScore(box);
  const save = el('button', 'btn-primary', 'Save'), skip = el('button', 'btn-secondary', t.score == null ? 'No score' : 'Leave it'), x = el('button', 'ask-x', '×');
  skip.type = x.type = 'button'; x.title = rest.length ? 'Close, and do not ask for any of these' : 'Close';
  row.append(box, el('span', 'ask-max', '/ 20'), save, skip);
  const files = el('div', 'ask-keep'); files.hidden = true; fileLine(files, t);
  right.append(el('p', 'ask-what', `Finished${t.n ? ` · Season ${t.n}` : ''}${rest.length ? ` · ${rest.length} more` : ''}`), name, row, bad);
  card.append(right, files, x); document.body.append(card);
  skip.addEventListener('click', () => { answer([t]); next(); });
  x.addEventListener('click', () => { answer(list); close(); });
  row.addEventListener('submit', async (e) => {
    e.preventDefault();
    const v = parseScore(box);
    if (v === null) { box.focus(); return; }
    if (Number.isNaN(v)) { bad.textContent = 'Use a number from 0 to 20.'; bad.hidden = false; box.select(); return; }
    if (v === t.score) { answer([t]); next(); return; }
    save.disabled = skip.disabled = true;
    try {
      await (t.asShow ? setScore(t.show, v) : setSeasonScore(t.season, v));
      answer([t]);
      window.dispatchEvent(new CustomEvent('starfleet:scored', { detail: { show: t.show, season: t.asShow ? null : t.season, score: v } }));
      next();
    } catch (err) { save.disabled = skip.disabled = false; bad.textContent = `Not saved: ${err.message}`; bad.hidden = false; }
  });
}
/** When the files go, and the switch that keeps them. Nothing when the show is not in Sonarr/Radarr. */
async function fileLine(box, t) {
  let kept;
  try { kept = await getKeep(t.show); } catch { return; }
  if (kept == null) return;
  const text = el('p'), btn = el('button', 'btn-secondary'); btn.type = 'button';
  const paint = () => {
    text.textContent = kept ? 'Kept: its files stay on the server.'
      : !t.files ? 'Not kept. No file on the server now.'
      : t.gone ? `Its files are deleted around ${day(t.gone)}, unless you keep them.`
      : 'Its files stay until the whole show is completed, then they are deleted unless you keep them.';
    btn.textContent = kept ? 'Stop keeping' : t.season ? '★ Keep the show' : '★ Keep it';
    box.classList.toggle('warn', !kept && !!t.gone);
  };
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    try { kept = await setKeep(t.show, !kept); paint(); } catch (err) { text.textContent = `Not changed: ${err.message}`; }
    btn.disabled = false;
  });
  paint(); box.append(text, btn); box.hidden = false;
}
let soon;
const lookSoon = () => { clearTimeout(soon); soon = setTimeout(look, 900); };
for (const name of ['starfleet:refresh-after-watch', 'starfleet:auto-refresh', 'starfleet:completed']) window.addEventListener(name, lookSoon);
setTimeout(look, 3000); // after the page's own requests
