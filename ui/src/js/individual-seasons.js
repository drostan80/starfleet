/** The List page's "Individual seasons" block: AniList entries with no TVDB show yet (R3.6c). */
import { gql, setSeasonStatus } from './api.js?v=37';
import { showBanner, hideBanner } from './calendar.js?v=79';
import {
  buildStatusBtn, refreshStatusBtn, withConfirmation, STATUSES_6, STATUS_LABELS,
} from './status-picker.js?v=2';
import { openRemoval } from './remove.js?v=2';

// An individual season has no show, so no show page: this is where its TVDB id goes in.
function buildTvdbLinkForm(s) {
  const box = document.createElement('div');
  box.className = 'indiv-link';
  const lead = document.createElement('span');
  lead.textContent = 'No TVDB id, so no show page yet. If you have it:';
  const id = document.createElement('input');
  id.placeholder = 'TVDB id'; id.inputMode = 'numeric'; id.setAttribute('aria-label', 'TVDB id');
  const sn = document.createElement('input');
  sn.className = 'season'; sn.placeholder = 'season'; sn.inputMode = 'numeric';
  sn.title = 'Which TVDB season it is (only needed when the show has several)';
  sn.setAttribute('aria-label', 'TVDB season');
  const go = document.createElement('button');
  go.textContent = 'Create the show from this TVDB id';
  const msg = document.createElement('span');
  msg.className = 'indiv-msg';
  const anyway = document.createElement('button');
  anyway.textContent = 'Link anyway'; anyway.hidden = true;
  async function run(despite) {
    const tvdbId = parseInt(id.value, 10);
    if (!tvdbId) { msg.className = 'indiv-msg error'; msg.textContent = 'Enter the TVDB id (a number).'; return; }
    go.disabled = anyway.disabled = true; anyway.hidden = true;
    msg.className = 'indiv-msg'; msg.textContent = 'Creating the show…';
    try {
      const seasonNumber = sn.value.trim() ? parseInt(sn.value, 10) : null;
      const data = await gql(
        `mutation($sid: ID!, $tvdb: Int!, $sn: Int, $d: Boolean) {
           linkIndividualSeason(seasonId: $sid, tvdbId: $tvdb, seasonNumber: $sn, despite: $d) { id show { id } }
         }`, { sid: s.id, tvdb: tvdbId, sn: seasonNumber, d: despite });
      const showId = data.linkIndividualSeason.show?.id;
      msg.replaceChildren();
      msg.append('Show created. ');
      if (showId) {
        const a = document.createElement('a');
        a.href = `show.html?id=${encodeURIComponent(showId)}`; a.textContent = 'Open the show page →';
        msg.appendChild(a);
      }
      box.querySelectorAll('input,button').forEach(el => el.hidden = true);
      lead.hidden = true;
    } catch (err) {
      msg.className = 'indiv-msg error'; msg.textContent = err.message;
      anyway.hidden = !/doesn't fit/.test(err.message);
      go.disabled = anyway.disabled = false;
    }
  }
  go.addEventListener('click', () => run(false));
  anyway.addEventListener('click', () => run(true));
  box.append(lead, id, sn, go, anyway, msg);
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
            link.textContent = name;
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
      row.appendChild(buildTvdbLinkForm(s));
      list.appendChild(row);
    }
  } catch (err) {
    console.warn('Individual seasons failed to load:', err);
  }
}
