/* Deleting a wrongly added show, film or individual season (user 2026-12-23): says first what will
 * happen in Sonarr / Radarr and on the lists, then does it. */
import { gql } from './api.js?v=38';

const NAMES = { sonarr: 'Sonarr', radarr: 'Radarr', anilist: 'AniList', mal: 'MAL' };
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const size = (b) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(b / 1e6))} MB`);
const many = (n, w) => `${n.toLocaleString('en')} ${w}${n === 1 ? '' : 's'}`;

function tick(text, checked) {
  const label = el('label', 'rm-tick'), box = el('input');
  box.type = 'checkbox'; box.checked = checked;
  label.append(box, el('span', '', text));
  return { label, box };
}

function field(hint) {
  const input = el('input');
  Object.assign(input, { type: 'text', autocomplete: 'off', spellcheck: false, placeholder: hint });
  return input;
}

/** `showId` or `seasonId` (an individual season); `onDone` runs once it is gone. */
export async function openRemoval({ showId = null, seasonId = null, onDone }) {
  const dlg = el('dialog', 'rm-dialog');
  let working = false;
  const fail = (err) => { note.textContent = err.message; note.hidden = false; };
  const note = el('p', 'rm-bad'); note.hidden = true;
  const cancel = el('button', 'btn-secondary', 'Cancel'); cancel.type = 'button';
  cancel.addEventListener('click', () => dlg.close());
  dlg.addEventListener('cancel', (e) => { if (working) e.preventDefault(); });
  dlg.addEventListener('close', () => dlg.remove());
  const row = el('div', 'rm-row'); row.append(cancel);
  const body = el('div'); body.append(el('p', '', 'Checking what this touches…'));
  dlg.append(body, note, row);
  document.body.append(dlg); dlg.showModal();

  let p;
  try {
    p = (await gql(`query($show: ID, $season: ID) { removalPreview(showId: $show, seasonId: $season) {
      title watches inUse arr arrTitle files bytes arrSharedWith arrError lists { service id sharedWith } } }`,
    { show: showId, season: seasonId })).removalPreview;
  } catch (err) { body.replaceChildren(); fail(err); return; }

  const kids = [el('h2', '', `Delete “${p.title}”?`)];
  kids.push(el('p', '', seasonId ? 'It leaves this list for good. This cannot be undone.'
    : `Its page, episodes and artwork leave Starfleet for good${p.watches ? `, with ${many(p.watches, 'watch record')}` : ''}. This cannot be undone.`));
  if (p.inUse && !p.watches) kids.push(el('p', '', 'You have started, finished or scored it.'));
  const arr = NAMES[p.arr];
  let files = null, lists = null;
  if (p.arrError) kids.push(el('p', 'rm-bad', `${arr} does not answer, so this cannot be done now: Starfleet would add it back later. (${p.arrError})`));
  else if (p.arrSharedWith) kids.push(el('p', '', `It stays in ${arr}: “${p.arrSharedWith}” uses the same entry.`));
  else if (arr) {
    kids.push(el('p', '', `It is also removed from ${arr}${p.arrTitle && p.arrTitle !== p.title ? ` (there: “${p.arrTitle}”)` : ''}, or Starfleet would add it back.`));
    if (p.files) { files = tick(`Also delete its ${many(p.files, 'file')} (${size(p.bytes)}) from the server. Otherwise they stay on the disk.`, false); kids.push(files.label); }
  }
  const own = p.lists.filter((e) => !e.sharedWith);
  if (own.length) {
    const where = [...new Set(own.map((e) => NAMES[e.service]))].join(' and ');
    lists = tick(`Also remove it from ${where}`, !p.inUse); // in use: keep the entry there unless you say so
    kids.push(lists.label);
  }
  for (const e of p.lists.filter((x) => x.sharedWith)) kids.push(el('p', 'rm-dim', `Its ${NAMES[e.service]} entry stays: “${e.sharedWith}” uses it too.`));

  const next = el('button', 'btn-danger rm-go', 'Continue'); next.type = 'button';
  const need = () => p.inUse || !!files?.box.checked;
  const ask = el('label', 'rm-type', 'Type the title to go on');
  const typed = field(p.title); ask.append(typed);
  const check = () => { ask.hidden = !need(); next.disabled = !!p.arrError || (need() && typed.value.trim() !== p.title.trim()); };
  typed.addEventListener('input', check); files?.box.addEventListener('change', check);
  if (!seasonId) kids.push(ask);
  body.replaceChildren(...kids); row.prepend(next); check(); cancel.focus();

  // Second check, on every deletion (user 2026-12-23: "deletion needs to never be a mistake").
  next.addEventListener('click', () => {
    const fromLists = !!lists?.box.checked, deleteFiles = !!files?.box.checked;
    const from = ['Starfleet'];
    if (arr && !p.arrSharedWith) from.push(arr);
    if (fromLists) from.push(...new Set(own.map((e) => NAMES[e.service])));
    const last = from.pop();
    const word = field(''); word.autocapitalize = 'characters';
    const label = el('label', 'rm-type', 'Type DELETE in the box below'); label.append(word);
    const go = el('button', 'btn-danger rm-go', 'Delete for good'); go.type = 'button'; go.disabled = true;
    const sure = [el('h2', '', 'Are you sure?'),
      el('p', '', `“${p.title}” will be deleted from ${from.length ? `${from.join(', ')} and ${last}` : last}.`)];
    if (deleteFiles) sure.push(el('p', 'rm-bad', `${many(p.files, 'file')} (${size(p.bytes)}) will be deleted from the server.`));
    sure.push(el('p', '', 'This cannot be undone.'), label);
    body.replaceChildren(...sure); next.replaceWith(go); word.focus();
    word.addEventListener('input', () => { go.disabled = working || word.value.trim() !== 'DELETE'; });

    go.addEventListener('click', async () => {
      working = true; note.hidden = true; go.textContent = 'Deleting…'; go.disabled = cancel.disabled = word.disabled = true;
      const confirm = word.value.trim();
      try {
        if (seasonId) await gql('mutation($id: ID!, $c: String!, $l: Boolean!) { removeIndividualSeason(seasonId: $id, confirm: $c, fromLists: $l) }', { id: seasonId, c: confirm, l: fromLists });
        else await gql('mutation($id: ID!, $c: String!, $l: Boolean!, $f: Boolean, $t: String) { removeShow(showId: $id, confirm: $c, fromLists: $l, deleteFiles: $f, typedTitle: $t) }', { id: showId, c: confirm, l: fromLists, f: deleteFiles, t: typed.value });
      } catch (err) { working = false; go.textContent = 'Delete for good'; go.disabled = cancel.disabled = word.disabled = false; fail(err); return; }
      working = false; dlg.close(); onDone(p.title);
    });
  });
}
