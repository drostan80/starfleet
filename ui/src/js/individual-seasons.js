/** The List page's "Individual seasons" block: AniList entries with no TVDB show yet (R3.6c). */
import { gql, setSeasonStatus, placeSeason, fetchWaitingSeasons, fetchTvdbPreview } from './api.js?v=50';
import { showBanner, hideBanner } from './calendar.js?v=105';
import {
  buildStatusBtn, refreshStatusBtn, withConfirmation, STATUSES_6, STATUS_LABELS,
} from './status-picker.js?v=4';
import { searchLink, showPart } from './ext-search.js?v=3';
import { openRemoval } from './remove.js?v=15';

const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text) n.textContent = text; return n; };

/** Joined to a show: the row says so and stays, so the next row does not jump under the pointer. */
function joined(row, text, showId) {
  const done = el('div', 'indiv-msg', `${text} `);
  if (showId) {
    const a = el('a', '', 'Open the show page →');
    a.href = `show.html?id=${encodeURIComponent(showId)}`;
    done.appendChild(a);
  }
  row.querySelectorAll('.indiv-place, .indiv-link, .indiv-del, .status-btn-wrap').forEach(n => n.remove());
  row.appendChild(done);
}

const placeWords = (p) => (p.kind === 'special' ? `a special of ${p.showTitle}`
  : `${p.kind === 'part' ? 'another part of ' : ''}season ${p.season} of ${p.showTitle}`);

/** What the entry seems to continue, with one button that puts it there. */
function buildPlace(s, p, row) {
  const box = el('div', 'indiv-place');
  if (p.kind === 'wait') {
    box.append(el('span', '', `Continues ${p.showTitle}, which you ${(p.stoppedStatus || 'skipped').toLowerCase()}.`));
    return box;
  }
  const say = el('span', '', `Looks like ${placeWords(p)}${p.stoppedStatus ? `, which you ${p.stoppedStatus.toLowerCase()}` : ''}.`);
  const go = el('button', 'yes', `Add it as ${p.kind === 'special' ? 'a special' : `${p.kind === 'part' ? 'a part of ' : ''}season ${p.season}`}`);
  const why = el('span', 'indiv-why', `Why: ${p.why}.${p.moves ? ` ${p.moves}` : ''}`);
  const msg = el('span', 'indiv-msg error');
  go.addEventListener('click', async () => {
    go.disabled = true; msg.textContent = '';
    try {
      const z = await placeSeason({ waitingSeasonId: s.id, showId: p.showId, kind: p.kind, seasonNumber: p.season });
      joined(row, `Added as ${placeWords(p)}.`, z.show?.id);
    } catch (err) { msg.textContent = err.message; go.disabled = false; }
  });
  box.append(say, go, why, msg);
  return box;
}

/** TVDB's own search page, for the show this entry belongs to. */
function searchTvdbFor(a, title) {
  a.href = searchLink('tvdb', { displayTitle: showPart(title) });
  a.title = `Looks for “${showPart(title)}” on TheTVDB`;
  a.hidden = false;
}

// An individual season has no show, so no show page: this is where its TVDB id goes in. The first
// button only looks (title, and what would happen); the second one does it.
function buildTvdbLinkForm(s, row) {
  const box = el('div', 'indiv-link');
  const lead = el('span', '', 'Know its TVDB id?');
  const find = el('a', 'indiv-find', 'Search TVDB ↗');
  find.target = '_blank'; find.rel = 'noopener';
  if (s.label) searchTvdbFor(find, s.label); else find.hidden = true;
  const id = el('input');
  id.placeholder = 'TVDB id'; id.inputMode = 'numeric'; id.setAttribute('aria-label', 'TVDB id');
  const sn = el('input', 'season');
  sn.placeholder = 'season'; sn.inputMode = 'numeric';
  sn.title = 'The season number only: 2 for “season 2 part 2” too. A taken season is split into parts.';
  sn.setAttribute('aria-label', 'TVDB season');
  const look = el('button', '', 'Check this id');
  const go = el('button', 'yes', 'Yes, add it');
  const anyway = el('button', '', 'It is the right show, add it anyway');
  const msg = el('span', 'indiv-msg');
  go.hidden = anyway.hidden = true;
  const say = (text, bad) => { msg.className = `indiv-msg${bad ? ' error' : ''}`; msg.textContent = text; };
  const values = () => [parseInt(id.value, 10), sn.value.trim() ? parseInt(sn.value, 10) : null];
  const busy = (on) => { look.disabled = go.disabled = anyway.disabled = on; };
  for (const i of [id, sn]) {
    i.addEventListener('input', () => { go.hidden = anyway.hidden = true; say(''); });
    i.addEventListener('keydown', (e) => { if (e.key === 'Enter') look.click(); });
  }
  look.addEventListener('click', async () => {
    const [tvdbId, season] = values();
    if (!tvdbId) return say('Enter the TVDB id (a number).', true);
    busy(true); go.hidden = anyway.hidden = true; say('Looking it up…');
    try {
      const v = await fetchTvdbPreview(s.id, tvdbId, season);
      say(`${v.title}: ${v.ok ? 'this entry ' : ''}${v.effect}.`, !v.ok);
      go.hidden = !v.ok;
    } catch (err) { say(err.message, true); } finally { busy(false); }
  });
  async function run(despite) {
    const [tvdbId, season] = values();
    busy(true); say('Adding…');
    try {
      const data = await gql(
        `mutation($sid: ID!, $tvdb: Int!, $sn: Int, $d: Boolean) {
           linkIndividualSeason(seasonId: $sid, tvdbId: $tvdb, seasonNumber: $sn, despite: $d) { id show { id } }
         }`, { sid: s.id, tvdb: tvdbId, sn: season, d: despite });
      joined(row, 'Added.', data.linkIndividualSeason.show?.id);
    } catch (err) {
      say(err.message, true);
      go.hidden = true;
      anyway.hidden = !/doesn't fit/.test(err.message);
      busy(false);
    }
  }
  go.addEventListener('click', () => run(false));
  anyway.addEventListener('click', () => run(true));
  box.append(lead, find, id, sn, look, go, anyway, msg);
  return box;
}

/* ── Individual seasons (R3.6c: no TVDB show yet — no show page lists them) ── */
let drawn = '';
export async function loadIndividualSeasons() {
  const box = document.getElementById('individual-seasons');
  try {
    const { individualSeasons } = await gql(
      '{ individualSeasons { id label status anilistId malId } }');
    const key = JSON.stringify(individualSeasons);
    if (key === drawn) return;  // nothing new: leave a half-typed TVDB id alone
    drawn = key;
    box.replaceChildren();
    box.hidden = !individualSeasons.length;
    if (!individualSeasons.length) return;
    const sum = document.createElement('summary');
    sum.innerHTML = 'Individual seasons — waiting for TVDB <span class="indiv-count"></span>';
    sum.querySelector('.indiv-count').textContent = individualSeasons.length;
    box.appendChild(sum);
    const list = document.createElement('div');
    list.className = 'indiv-list';
    box.appendChild(list);
    const rows = new Map();
    if (location.hash === '#individual-seasons') { box.open = true; box.scrollIntoView(); }
    for (const s of individualSeasons) {
      const row = document.createElement('div');
      row.className = 'indiv-row';
      const status = s.status || 'PLANNED';
      row.appendChild(buildStatusBtn({
        id: s.id, currentStatus: status, statuses: STATUSES_6,
        onPick: async (wrap, id, next) => {
          try {
            await withConfirmation((c) => setSeasonStatus(s.id, next, c));
            refreshStatusBtn(wrap, next, STATUSES_6);
            showBanner(`${s.label || 'Season'} → ${STATUS_LABELS[next]}`, 'ok');
          } catch (err) {
            showBanner(`Status error: ${err.message}`, 'error');
          }
        },
      }));
      // The name links to the season's show page in LCARS when a show exists for its AniList id
      // (an individual season belongs to no show itself — R3.6c — so many have none yet).
      const title = document.createElement('span');
      title.className = 'indiv-title';
      const name = s.label || `AniList ${s.anilistId ?? '?'}`;
      title.textContent = name;
      row.appendChild(title);
      if (s.anilistId) {
        gql('query($id: String!) { showByExternalId(service: "anilist", externalId: $id) { id } }',
            { id: String(s.anilistId) }).then(({ showByExternalId }) => {
          if (showByExternalId?.id) {
            const link = document.createElement('a');
            link.className = 'indiv-title';
            link.href = `show.html?id=${encodeURIComponent(showByExternalId.id)}`;
            link.textContent = title.textContent;
            title.replaceWith(link);
          } else {
            title.title = 'No show in LCARS for this entry yet';
          }
        }).catch(() => {});
      }
      if (s.anilistId) {
        const a = document.createElement('a');
        a.href = `https://anilist.co/anime/${s.anilistId}`;
        a.target = '_blank'; a.rel = 'noopener';
        a.textContent = `AniList ${s.anilistId}`;
        row.appendChild(a);
      }
      const del = document.createElement('button');
      del.className = 'indiv-del'; del.textContent = 'Delete…'; del.title = 'Added by mistake? Take it off this list';
      del.addEventListener('click', () => openRemoval({
        seasonId: s.id,
        onDone: (gone) => { showBanner(`Deleted: ${gone}`, 'ok'); setTimeout(hideBanner, 3500); loadIndividualSeasons(); },
      }));
      row.appendChild(del);
      row.appendChild(buildTvdbLinkForm(s, row));
      list.appendChild(row);
      rows.set(s.id, { s, row, name });
    }
    // AniList is asked for these, so they come after the list, and only once it is open.
    const suggest = async () => {
      try {
        for (const w of await fetchWaitingSeasons()) {
          const r = rows.get(w.seasonId);
          if (!r || !r.row.querySelector('.indiv-link')) continue;
          const t = r.row.querySelector('.indiv-title');
          if (w.title && w.title !== r.name && t) { t.textContent = w.title; t.title = r.name; }
          if (w.title) searchTvdbFor(r.row.querySelector('.indiv-find'), w.title); // the English title
          if (w.place) r.row.insertBefore(buildPlace(r.s, w.place, r.row), r.row.querySelector('.indiv-link'));
        }
      } catch (err) { console.warn('No suggestions for the waiting seasons:', err); }
    };
    if (box.open) suggest();
    else box.addEventListener('toggle', suggest, { once: true });
  } catch (err) {
    console.warn('Individual seasons failed to load:', err);
  }
}
