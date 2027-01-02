/* "Set manually": the window that dates episodes by hand (user 2026-12-29). Either one episode (a new
 * date and time, or a shift; the episodes after it can follow) or the whole season, one a week.
 * Everything is in the viewer's own time. Nothing is saved before the list below says what will be. */
import { gql } from './api.js?v=52';
import { showBanner } from './calendar.js?v=107';
import {
  toLocal, fromLocal, weekdayOf, nextWeekday, describeShift, shiftPlan, weeklyPlan, warnings, moveLocal,
} from './air-math.js?v=2';

const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const UNITS = { minutes: 60000, hours: 3600000, days: 86400000, weeks: 604800000 };
const iso = (ms) => new Date(ms).toISOString().replace(/\.\d+Z$/, 'Z');
const show = (ms) => new Date(ms).toLocaleString([], { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const showDay = (day) => `${new Date(`${day}T00:00:00Z`).toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })}, no time`;
const current = (e) => (e.ms != null ? show(e.ms) : e.day ? showDay(e.day) : 'no date');

function select(options, value) {
  const s = el('select');
  for (const [v, text] of options) { const o = el('option', '', text); o.value = v; s.append(o); }
  s.value = String(value);
  return s;
}
function input(type, label, attrs = {}) {
  const i = el('input'); i.type = type; i.setAttribute('aria-label', label);
  return Object.assign(i, attrs);
}
const line = (...parts) => { const p = el('div', 'ae-line'); p.append(...parts); return p; };

async function load(showId, season, ids) {
  const s = (await gql(`query($id: ID!) { show(id: $id) { displayTitle episodes { edges { node {
    id season episode kind airDateUtc airDateSource airPrecision airLocalDate airedAt state provisional } } } } }`, { id: showId })).show;
  const now = Date.now();
  const nodes = s.episodes.edges.map((x) => x.node);
  const eps = nodes
    .filter((e) => (ids ? ids.includes(e.id) : e.season === season))
    .sort((a, b) => a.season - b.season || a.episode - b.episode)
    .map((e) => {
      const dayOnly = e.airPrecision === 'DATE' && e.airLocalDate;
      return {
        id: e.id, season: e.season, episode: e.episode, manual: e.airDateSource === 'MANUAL', provisional: e.provisional,
        ms: e.airDateUtc && !dayOnly ? Date.parse(e.airDateUtc) : null, day: dayOnly ? e.airLocalDate : null,
        seen: e.state !== 'UNWATCHED',
        done: e.state !== 'UNWATCHED' || (!!e.airDateUtc && Date.parse(e.airedAt || e.airDateUtc) <= now),
      };
    });
  // the number after the season's last: it can be added here before TVDB lists it
  const end = eps[eps.length - 1], n = end?.season;
  const last = Math.max(...nodes.filter((e) => e.season === n && e.kind === 'REGULAR').map((e) => e.episode));
  const next = n > 0 && end.episode === last
    ? { id: 'new', season: n, episode: last + 1, manual: false, ms: null, day: null, done: false, seen: false } : null;
  return { title: s.displayTitle, eps, next };
}

/** `episodeId`: opened from that episode's date. `episodeIds`: only those (a season card's own);
 * without them, every episode of `season`. `onSaved` runs once the dates have changed. */
export async function openAirEditor({ showId, season, episodeId = null, episodeIds = null, onSaved = () => {} }) {
  const dlg = el('dialog', 'rm-dialog air-edit');
  const body = el('div'), bad = el('p', 'rm-bad'); bad.hidden = true;
  const cancel = el('button', 'btn-secondary', 'Cancel'); cancel.type = 'button';
  cancel.addEventListener('click', () => dlg.close());
  let working = false;
  dlg.addEventListener('cancel', (e) => { if (working) e.preventDefault(); });
  dlg.addEventListener('close', () => dlg.remove());
  dlg.addEventListener('click', (e) => e.stopPropagation());
  dlg.addEventListener('keydown', (e) => e.stopPropagation()); // the page's own keys rest meanwhile
  const row = el('div', 'rm-row'); row.append(cancel);
  body.append(el('p', '', 'Loading the episodes…'));
  dlg.append(body, bad, row); document.body.append(dlg); dlg.showModal();
  const fail = (err) => { bad.textContent = err.message; bad.hidden = false; };

  let data;
  try {
    data = await load(showId, season, episodeIds);
    if (!data.eps.length) throw new Error('This season has no episodes in Starfleet yet, so there is nothing to date.');
  } catch (err) { body.replaceChildren(); fail(err); return; }
  const { title, eps, next } = data;
  const nextUp = eps.find((e) => !e.done) || eps.find((e) => !e.seen) || eps[eps.length - 1];
  const byId = (id) => (id === 'new' ? next : eps.find((e) => e.id === id));
  const epOptions = eps.map((e) => [e.id, `Episode ${e.episode}`]);

  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'this device';
  const head = [el('h2', '', `${title} · ${eps[0].season ? `Season ${eps[0].season}` : 'Specials'}`),
    el('p', 'rm-dim', `All times are your local time (${zone.replace(/_/g, ' ')}).`)];

  let mode = 'one';
  const tabs = el('div', 'ae-tabs');
  const tab = (m, text) => { const b = el('button', '', text); b.type = 'button'; b.addEventListener('click', () => { mode = m; draw(); }); tabs.append(b); return b; };
  const tabOf = { one: tab('one', 'One episode'), all: tab('all', 'Whole season') };

  /* One episode: date and time on one side, the shift on the other; typing in one fills the other. */
  const which = select(next ? [...epOptions, ['new', `+ Add episode ${next.episode}`]] : epOptions, byId(episodeId) ? episodeId : nextUp.id);
  const was = el('span', 'rm-dim');
  const date = input('date', 'New date'), time = input('time', 'New time');
  const amount = input('number', 'Shift by', { step: 1, className: 'ae-num' });
  const unit = select(Object.keys(UNITS).map((u) => [u, u]), 'days');
  const direction = select([['-1', 'earlier'], ['1', 'later']], '-1');
  const means = el('p', 'ae-means');
  const shiftLine = line(el('span', '', 'or move it'), amount, unit, direction);
  const later = el('fieldset', 'ae-later'); later.append(el('legend', '', 'Move the later episodes by as much?'));
  const answer = (value, text) => { const l = el('label'), i = input('radio', text, { name: 'ae-later', value }); i.addEventListener('change', draw); l.append(i, el('span', '', text)); later.append(l); return i; };
  const yes = answer('yes', 'Yes, all later episodes, also those added later'), no = answer('no', 'No, only this one');
  const one = el('div');
  one.append(line(which, was), line(el('span', '', 'New date and time'), date, time), shiftLine, means, later);

  const pickEpisode = () => {
    const e = byId(which.value), at = e.ms != null ? toLocal(e.ms) : { date: e.day || '', time: '' };
    date.value = at.date; time.value = at.time; amount.value = ''; yes.checked = no.checked = false;
    was.textContent = e === next ? 'not in Starfleet yet: it is added with this date' : `now ${current(e)}`;
    shiftLine.hidden = e.ms == null; // nothing to move from: a date and a time are asked for
  };
  which.addEventListener('change', () => { pickEpisode(); draw(); });
  for (const i of [date, time]) i.addEventListener('input', () => { amount.value = ''; draw(); });
  for (const i of [amount, unit, direction]) {
    i.addEventListener('input', () => {
      if (amount.value === '') return;
      const to = toLocal(moveLocal(byId(which.value).ms, Number(amount.value) * direction.value * UNITS[unit.value]));
      date.value = to.date; time.value = to.time; draw();
    });
  }

  /* Whole season: every [day] at [time], starting [date] with [episode]. */
  const first = nextUp.ms != null ? toLocal(nextUp.ms) : { date: nextUp.day || toLocal(Date.now()).date, time: '' };
  const weekday = select(DAYS.map((d, i) => [i, d]), weekdayOf(first.date));
  const at = input('time', 'Time', { value: first.time }), from = input('date', 'Starting on', { value: first.date });
  const firstEp = select(epOptions, nextUp.id);
  weekday.addEventListener('change', () => { if (from.value) from.value = nextWeekday(from.value, Number(weekday.value)); draw(); });
  from.addEventListener('input', () => { if (fromLocal(from.value, '00:00') != null) weekday.value = String(weekdayOf(from.value)); draw(); });
  at.addEventListener('input', draw); firstEp.addEventListener('change', draw);
  const all = el('div');
  all.append(line(el('span', '', 'Every'), weekday, el('span', '', 'at'), at),
    line(el('span', '', 'starting on'), from, el('span', '', 'with'), firstEp));

  const list = el('div', 'ae-list'), warn = el('ul', 'ae-warn'), hint = el('p', 'ae-hint');
  body.replaceChildren(...head, tabs, one, all, el('h3', '', 'What it changes'), list, warn);
  const save = el('button', 'btn-primary', 'Save'); save.type = 'button';
  const undo = el('button', 'btn-secondary ae-undo'); undo.type = 'button';
  row.before(hint); row.replaceChildren(save, cancel, undo);

  let plan = new Map();
  const adding = () => mode === 'one' && which.value === 'new';
  const rows = () => (adding() ? [...eps, next] : eps);
  function work() { // → what is still missing, or '' when it can be saved
    plan = new Map();
    if (mode === 'all') {
      const ms = fromLocal(from.value, at.value);
      if (ms == null) return from.value ? 'Enter a time.' : 'Enter the date it starts.';
      plan = weeklyPlan(eps, firstEp.value, ms);
      return '';
    }
    const e = byId(which.value), ms = fromLocal(date.value, time.value);
    const movable = (e.ms != null || e.day) && eps.slice(eps.indexOf(e) + 1).some((x) => !x.seen && (x.ms != null || x.day));
    const moved = ms != null && ms !== e.ms;
    later.hidden = !movable || !moved;
    means.textContent = moved && e.ms != null ? `That is ${describeShift(ms - e.ms)}.` : '';
    if (ms == null) return date.value ? 'Enter a time.' : 'Enter a date and a time.';
    if (!moved) return 'Change the date or the time.';
    plan = shiftPlan(rows(), e.id, ms, movable && yes.checked);
    return movable && !yes.checked && !no.checked ? 'Say whether the later episodes move too.' : '';
  }

  function draw() {
    tabOf.one.setAttribute('aria-pressed', mode === 'one'); tabOf.all.setAttribute('aria-pressed', mode === 'all');
    one.hidden = mode !== 'one'; all.hidden = mode !== 'all';
    const missing = work();
    for (const [id, ms] of plan) if (byId(id).ms === ms) plan.delete(id); // already so
    list.replaceChildren(...rows().map((e) => {
      const r = el('div', `ae-ep${plan.has(e.id) ? ' on' : ''}`);
      r.append(el('span', 'ae-n', `E${e.episode}`), el('span', 'ae-was', e === next ? 'new' : current(e)));
      if (plan.has(e.id)) r.append(el('span', 'ae-new', `→ ${show(plan.get(e.id))}`));
      else if (e.manual) r.append(el('span', 'rm-dim', '✎ set by hand'));
      else if (e.done) r.append(el('span', 'rm-dim', e.seen ? 'watched' : 'aired'));
      return r;
    }));
    list.querySelector('.on')?.scrollIntoView({ block: 'nearest' });
    const slips = missing ? [] : warnings(rows(), plan);
    warn.replaceChildren(...slips.map((s) => el('li', '', s))); warn.hidden = !slips.length;
    hint.textContent = missing || (plan.size ? '' : 'These are the dates it already has.'); hint.hidden = !hint.textContent;
    save.disabled = working || !!missing || !plan.size;
    save.textContent = slips.length ? 'Save anyway' : adding() ? `Add episode ${next.episode}` : `Save${plan.size > 1 ? ` ${plan.size} dates` : ''}`;
    const mine = undoable();
    undo.hidden = !mine.length; undo.disabled = working;
    undo.textContent = mode === 'one' ? `Episode ${byId(which.value).episode}: ${byId(which.value).provisional ? 'undo' : 'back to automatic'}` : 'Whole season: back to automatic';
  }
  const undoable = () => (mode === 'one' ? [byId(which.value)] : eps).filter((e) => e.manual).map((e) => e.id);

  async function run(job) {
    working = true; bad.hidden = true; save.disabled = undo.disabled = cancel.disabled = true;
    try {
      const said = await job();
      dlg.close(); showBanner(said, 'ok'); onSaved();
    } catch (err) { working = false; cancel.disabled = false; draw(); fail(err); }
  }
  save.addEventListener('click', () => run(async () => {
    if (adding()) {
      await gql('mutation($s: ID!, $n: Int!, $e: Int!, $d: DateTime!) { addEpisodeByHand(showId: $s, season: $n, episode: $e, airDateUtc: $d) { id } }',
        { s: showId, n: next.season, e: next.episode, d: iso(plan.get('new')) });
      return `Episode ${next.episode} added. TVDB's own takes its place once it is listed.`;
    }
    const dates = [...plan].map(([id, ms]) => ({ episodeId: id, airDateUtc: iso(ms) }));
    const n = (await gql('mutation($d: [EpisodeAirDateInput!]!) { setEpisodeAirDates(dates: $d) }', { d: dates })).setEpisodeAirDates;
    return `${n} air date${n === 1 ? '' : 's'} set by hand.`;
  }));
  undo.addEventListener('click', () => run(async () => {
    const r = (await gql('mutation($ids: [ID!]!) { clearManualAirDates(episodeIds: $ids) { released kept removed } }', { ids: undoable() })).clearManualAirDates;
    if (!r.released && !r.removed) throw new Error('No source has a date for this, so the date set by hand stays.');
    const gone = r.removed ? `${r.removed} added episode${r.removed === 1 ? '' : 's'} removed` : '';
    if (!r.released) return `${gone}.`;
    return `${r.released} air date${r.released === 1 ? '' : 's'} back to automatic${gone && `; ${gone}`}${r.kept ? `; ${r.kept} kept, as no source has a date` : ''}.`;
  }));

  pickEpisode(); draw(); date.focus();
}

/** Makes an air date or time on a page open the window for its episode. */
export function airEditable(node, ep, opts) {
  node.classList.add('air-editable');
  node.setAttribute('role', 'button'); node.tabIndex = 0;
  node.title = [node.title, 'Click to change the air date'].filter(Boolean).join('\n');
  const go = (e) => { e.preventDefault(); e.stopPropagation(); openAirEditor({ season: ep.season, episodeId: ep.id, ...opts }); };
  node.addEventListener('click', go);
  node.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') go(e); });
}
