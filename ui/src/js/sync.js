/**
 * Is every service in step with Starfleet? The Sync tab of the Reviews page (`syncTab`) and the
 * Sync part of a show page (`syncPart`). Every line says what Starfleet has and what the service
 * has, with a button that writes Starfleet's to it, one that takes over what it has (the lists), and
 * a link to change it there by hand.
 * The words come from the server (sync_status.py).
 */
import { gql } from './api.js?v=50';
import { rewriteHost } from './config.js?v=7';
import { SVC_ICONS, _jellyfinSvg } from './icons.js?v=18';
import { ask } from './dialog.js?v=2';

const ROW = 'key service seasonId showId title level here there state note warning url readAt live canUpdate canFollow';
const NAME = { anilist: 'AniList', mal: 'MAL', sonarr: 'Sonarr', radarr: 'Radarr', jellyfin: 'Jellyfin' };
const STATE = { same: 'In step', different: 'Different', missing: 'Missing', waiting: 'Waiting', off: 'Not sent', unknown: 'Not known' };
const AT_HOME = new Set(['sonarr', 'radarr', 'jellyfin']); // the host follows the one this page came from

function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }

function ago(iso) {
  const min = Math.round((Date.now() - new Date(iso)) / 60_000);
  if (min < 1) return 'just now';
  if (min < 60) return `${min} min ago`;
  if (min < 48 * 60) return `${Math.round(min / 60)} h ago`;
  return new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

function say(message, ok) {
  const b = document.getElementById('status-banner'); if (!b) return;
  b.className = `status-banner ${ok ? 'ok' : 'error'}`; b.textContent = message;
}

function icon(service) {
  const i = el('span', 'sy-icon'); i.innerHTML = service === 'jellyfin' ? _jellyfinSvg : (SVC_ICONS[service] ?? ''); i.setAttribute('aria-hidden', 'true');
  return i;
}

function goTo(service, url, text) {
  const a = el('a', 'sy-open', text); a.href = AT_HOME.has(service) ? rewriteHost(url, location.hostname) : url;
  a.target = '_blank'; a.rel = 'noopener noreferrer';
  return a;
}

/** One service of one season (or show). `changed` is called once an update went out. */
function line(row, changed) {
  const n = el('div', `sy-line is-${row.state}`), name = NAME[row.service];
  const who = el('span', 'sy-who'); who.append(icon(row.service), el('b', '', name));
  const has = el('div', 'sy-has');
  has.append(el('span', 'sy-there', row.there ?? 'Not read yet'));
  if (row.here) has.append(el('small', '', `Starfleet: ${row.here}`));
  if (row.note) has.append(el('small', 'sy-note', row.note));
  if (row.readAt && !row.live) has.append(el('small', 'sy-when', `As of ${ago(row.readAt)}`));
  const act = el('div', 'sy-act');
  if (row.canUpdate) {
    const go = el('button', 'btn-secondary sy-go', `Update ${name}`); go.type = 'button';
    go.title = `Write what Starfleet has to ${name}`;
    go.addEventListener('click', async () => {
      if (row.warning && !await ask(row.warning, { title: `Update ${name}?`, yes: 'Update', danger: true })) return;
      go.disabled = true; go.textContent = 'Updating…';
      try {
        const r = (await gql('mutation U($s: String!, $z: ID, $h: ID) { syncUpdate(service: $s, seasonId: $z, showId: $h) { ok message } }', { s: row.service, z: row.seasonId, h: row.showId })).syncUpdate;
        say(`${[row.title, row.level].filter(Boolean).join(', ')}: ${r.message}`, r.ok);
        await changed();
      } catch (e) { say(e.message, false); }
      if (go.isConnected) { go.disabled = false; go.textContent = `Update ${name}`; }
    });
    act.append(go);
  }
  if (row.canFollow) {
    const take = el('button', 'btn-secondary sy-go', 'Update Starfleet'); take.type = 'button';
    take.title = `Take over what ${name} has`;
    take.addEventListener('click', async () => {
      const follow = async (c) => (await gql('mutation F($s: String!, $z: ID!, $c: Boolean) { syncFollow(service: $s, seasonId: $z, confirmed: $c) { ok message question danger } }', { s: row.service, z: row.seasonId, c })).syncFollow;
      take.disabled = true;
      try {
        let r = await follow(false);
        if (r.question) {
          if (!await ask(r.question, { title: `Follow ${name}?`, yes: 'Update Starfleet', danger: !!r.danger })) return;
          take.textContent = 'Updating…'; r = await follow(true);
        }
        say(`${[row.title, row.level].filter(Boolean).join(', ')}: ${r.message}`, r.ok);
        await changed();
      } catch (e) { say(e.message, false); } finally {
        if (take.isConnected) { take.disabled = false; take.textContent = 'Update Starfleet'; }
      }
    });
    act.append(take);
  }
  if (row.url) act.append(goTo(row.service, row.url, `Open ${name}`));
  n.append(who, has, el('span', 'sy-state', STATE[row.state] ?? row.state), act);
  return n;
}

/** Lines of the same season together, under its name. */
function groups(rows, changed, withTitle) {
  const by = new Map();
  for (const r of rows) {
    const k = `${r.showId ?? r.seasonId}|${r.level ?? ''}`;
    if (!by.has(k)) by.set(k, []);
    by.get(k).push(r);
  }
  return [...by.values()].map((lines) => {
    const g = el('section', 'sy-group'), first = lines[0], h = el('h3', 'sy-name');
    if (withTitle) {
      if (first.showId) { const a = el('a', '', first.title); a.href = `show.html?id=${encodeURIComponent(first.showId)}`; h.append(a); } else h.append(first.title);
      if (first.level) h.append(el('small', '', first.level));
    } else h.append(first.level ?? 'Whole show');
    g.append(h, ...lines.map((r) => line(r, changed)));
    return g;
  });
}

/* ── The Reviews page ─────────────────────────────────────── */

const count = (n, one, many) => `${n} ${n === 1 ? one : many}`;

function service(s) {
  const c = el('article', `sy-svc${s.connected && !s.ok ? ' is-bad' : ''}`), h = el('h3', 'sy-who');
  h.append(icon(s.service), el('b', '', s.name)); c.append(h);
  const now = !s.connected ? 'Not connected' : !s.ok ? 'Last check failed'
    : [s.waiting && `${s.waiting} waiting`, s.different && `${s.different} different`].filter(Boolean).join(', ') || 'In step';
  c.append(el('p', 'sy-now', now));
  if (s.connected && s.detail) c.append(el('small', '', s.detail));
  if (s.connected && s.ranAt) c.append(el('small', '', `Last check ${ago(s.ranAt)}`));
  if (s.connected && !s.ok && s.lastOkAt) c.append(el('small', '', `Last good one ${ago(s.lastOkAt)}`));
  if (s.url) c.append(goTo(s.service, s.url, `Open ${s.name}`));
  return c;
}

/** Fills `mount`; `counted(n)` gets the number of lines to look at each time it is read. */
export function syncTab(mount, counted = () => {}) {
  const top = el('div', 'sy-top'), check = el('button', 'btn-secondary', 'Check now'), body = el('div');
  check.type = 'button'; check.title = 'Read AniList, MAL and Sonarr now';
  top.append(el('p', '', 'What each service holds, next to Starfleet. Changes go out by themselves; what is listed here did not arrive, or was changed there.'), check);
  mount.replaceChildren(top, body);

  async function load(refresh = false) {
    if (!body.childElementCount) body.append(el('p', 'sy-empty', 'Loading…'));
    check.disabled = true; if (refresh) check.textContent = 'Checking…';
    try {
      const { services, rows } = (await gql(`query O($r: Boolean) { syncOverview(refresh: $r) { services { service name connected ok ranAt lastOkAt detail url waiting different } rows { ${ROW} } } }`, { r: refresh })).syncOverview;
      const again = () => load(), waiting = rows.filter((r) => r.state === 'waiting'), rest = rows.filter((r) => r.state !== 'waiting');
      const cards = el('div', 'sy-svcs'); cards.append(...services.map(service));
      const parts = [cards];
      if (waiting.length) parts.push(el('h2', 'sy-h', `Waiting to be sent (${waiting.length})`), ...groups(waiting, again, true));
      if (rest.length) parts.push(el('h2', 'sy-h', `Different (${count(rest.length, 'entry', 'entries')})`), ...groups(rest, again, true));
      if (!rows.length) parts.push(el('p', 'sy-empty', 'Nothing differs and nothing is waiting.'));
      body.replaceChildren(...parts);
      counted(rows.length);
    } catch (e) { body.replaceChildren(el('p', 'sy-empty', `Could not read this: ${e.message}`)); }
    check.disabled = false; check.textContent = 'Check now';
  }
  check.addEventListener('click', () => load(true));
  return load;
}

/* ── The show page ────────────────────────────────────────── */

let held = { show: null, rows: null, open: false }; // the page is drawn again after a change

/** A closed part; opening it asks the services. */
export function syncPart(show) {
  if (held.show !== show.id) held = { show: show.id, rows: null, open: false };
  const box = el('details', 'sy-part'), sum = el('summary', 'sp-section-label', 'Sync'), body = el('div', 'sy-body');
  sum.append(el('small', '', 'What AniList, MAL, Sonarr and Jellyfin have'));
  box.append(sum, body);

  function draw() {
    const top = el('div', 'sy-top'), check = el('button', 'btn-secondary', 'Check again'); check.type = 'button';
    const off = held.rows.filter((r) => ['different', 'missing', 'waiting'].includes(r.state)).length;
    top.append(el('p', '', !held.rows.length ? 'No service holds this show.' : off ? `${count(off, 'line needs', 'lines need')} a look.` : 'Every service is in step.'), check);
    check.addEventListener('click', () => { check.disabled = true; check.textContent = 'Checking…'; load(true); });
    body.replaceChildren(top, ...groups(held.rows, () => load(), false));
  }
  async function load(refresh = false) {
    if (!held.rows) body.replaceChildren(el('p', 'sy-empty', 'Asking each service…'));
    try {
      const rows = (await gql(`query S($id: ID!, $r: Boolean) { showSync(showId: $id, refresh: $r) { ${ROW} } }`, { id: show.id, r: refresh })).showSync;
      if (held.show === show.id) { held.rows = rows; draw(); }
    } catch (e) {
      const again = el('button', 'btn-secondary', 'Try again'); again.type = 'button'; again.addEventListener('click', () => load(refresh));
      body.replaceChildren(el('p', 'sy-empty', `Could not read this: ${e.message}`), again);
    }
  }
  if (held.open) { box.open = true; if (held.rows) draw(); load(); }
  box.addEventListener('toggle', () => { if (box.isConnected && box.open !== held.open) { held.open = box.open; if (box.open) load(); } });
  return box;
}
