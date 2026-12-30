/* The sums behind the "Set manually" schedule window (air-edit.js): no page, no network.
 * An episode here: { id, episode, ms, day, done } — `ms` its air time (null: none, or a day only),
 * `day` its 'YYYY-MM-DD' when only the day is known, `done` when it has aired or been watched,
 * `seen` when it has been watched. */

const DAY = 86400000;
const pad = (n) => String(n).padStart(2, '0');

/** Milliseconds → the viewer's own { date: 'YYYY-MM-DD', time: 'HH:MM' }. */
export function toLocal(ms) {
  const d = new Date(ms);
  return { date: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`, time: `${pad(d.getHours())}:${pad(d.getMinutes())}` };
}

/** The viewer's own date and time → milliseconds; null when either is missing or wrong. */
export function fromLocal(date, time) {
  const d = /^(\d{4})-(\d\d)-(\d\d)$/.exec(date || ''), t = /^(\d\d):(\d\d)/.exec(time || '');
  if (!d || !t || +d[1] < 1900) return null;
  const ms = new Date(+d[1], d[2] - 1, +d[3], +t[1], +t[2]).getTime();
  return Number.isNaN(ms) ? null : ms;
}

/** The viewer's clock at `ms`, as a plain number that knows no summer time. */
const wall = (ms) => { const d = new Date(ms); return Date.UTC(d.getFullYear(), d.getMonth(), d.getDate(), d.getHours(), d.getMinutes(), d.getSeconds()); };
/** `ms` moved by `delta` on the viewer's own clock: 12:30 a week later is 12:30, also when summer
 * time starts in between. */
export function moveLocal(ms, delta) {
  const w = new Date(wall(ms) + delta);
  return new Date(w.getUTCFullYear(), w.getUTCMonth(), w.getUTCDate(), w.getUTCHours(), w.getUTCMinutes(), w.getUTCSeconds()).getTime();
}

const dayNumber = (date) => Date.parse(`${date}T00:00:00Z`) / DAY;
export const addDays = (date, n) => new Date((dayNumber(date) + n) * DAY).toISOString().slice(0, 10);
/** 0 = Sunday … 6 = Saturday, for a 'YYYY-MM-DD'. */
export const weekdayOf = (date) => new Date(dayNumber(date) * DAY).getUTCDay();
/** The first `weekday` on or after `date`. */
export const nextWeekday = (date, weekday) => addDays(date, (weekday - weekdayOf(date) + 7) % 7);

/** "7 days earlier", "6 days, 23 h 30 min earlier", "30 min later", "no change". */
export function describeShift(ms) {
  let left = Math.round(Math.abs(ms) / 60000);
  if (!left) return 'no change';
  const d = Math.floor(left / 1440); left -= d * 1440;
  const h = Math.floor(left / 60), m = left - h * 60;
  const clock = [h && `${h} h`, m && `${m} min`].filter(Boolean).join(' ');
  return `${[d && `${d} day${d === 1 ? '' : 's'}`, clock].filter(Boolean).join(', ')} ${ms < 0 ? 'earlier' : 'later'}`;
}

/** One episode moves to `ms`; with `later`, those after it that you have not watched move by as
 * much, aired or not (an old show can be given a schedule: Escaflowne, 2026-12-30). → Map(id → ms). A day-only date has no time to move: it takes the time given. */
export function shiftPlan(eps, id, ms, later) {
  const at = eps.findIndex((e) => e.id === id), base = eps[at], plan = new Map([[id, ms]]);
  if (!later || (base.ms == null && !base.day)) return plan;
  const to = toLocal(ms);
  const days = dayNumber(to.date) - dayNumber(base.ms != null ? toLocal(base.ms).date : base.day);
  for (const e of eps.slice(at + 1)) {
    if (e.seen) continue;
    if (e.ms != null && base.ms != null) plan.set(e.id, moveLocal(e.ms, wall(ms) - wall(base.ms)));
    else if (e.ms != null || e.day) plan.set(e.id, fromLocal(addDays(e.ms != null ? toLocal(e.ms).date : e.day, days), to.time));
  }
  return plan;
}

/** One episode a week from `ms`, starting with episode `id`, always at the same time on the viewer's
 * own clock (user 2026-12-30), anime too. Later ones already watched keep their date (and their
 * week); aired but not watched, they are in the schedule. */
export function weeklyPlan(eps, id, ms) {
  const at = eps.findIndex((e) => e.id === id), plan = new Map(), { date, time } = toLocal(ms);
  eps.slice(at).forEach((e, week) => {
    if (week && e.seen) return;
    plan.set(e.id, fromLocal(addDays(date, week * 7), time));
  });
  return plan;
}

/** What looks like a slip, in words, for a plan about to be saved. */
export function warnings(eps, plan, now = Date.now()) {
  const out = [], name = (e) => `episode ${e.episode}`;
  const startOf = (e) => plan.get(e.id) ?? e.ms ?? (e.day ? fromLocal(e.day, '00:00') : null);
  const endOf = (e) => plan.get(e.id) ?? e.ms ?? (e.day ? fromLocal(e.day, '23:59') : null);
  let before = null;
  for (const e of eps) {
    if (startOf(e) == null) continue;
    if (before && endOf(e) < startOf(before) && (plan.has(e.id) || plan.has(before.id))) {
      out.push(`${name(e)} would air before ${name(before)}.`);
    }
    before = e;
  }
  const past = eps.filter((e) => plan.has(e.id) && !e.done && plan.get(e.id) <= now);
  if (past.length) out.push(`${past.map(name).join(', ')} would count as already aired.`);
  const far = eps.find((e) => plan.has(e.id) && e.ms != null && Math.abs(plan.get(e.id) - e.ms) > 60 * DAY);
  if (far) out.push(`${name(far)} would move by more than 60 days.`);
  return out.map((s) => s[0].toUpperCase() + s.slice(1));
}
