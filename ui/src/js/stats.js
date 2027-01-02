/* The Statistics page: everything drawn here from one query (`statsPage`). The type buttons at the
 * top apply to the whole page; each chart keeps its own "titles / hours / score" choice. */
import { bootstrapConfig, applyAppName } from './config.js?v=7';
import { initSearch } from './search.js?v=29';
import { gql } from './api.js?v=51';
import { seenMap } from './places.js?v=2';
import './score-ask.js?v=15';
import { openWatchLog } from './watch-log.js?v=4';

applyAppName();
await bootstrapConfig();
initSearch();

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const svg = (tag, at = {}, ...kids) => { const n = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const [k, v] of Object.entries(at)) if (v != null) n.setAttribute(k, v); n.append(...kids); return n; };
const TYPES = { anime: 'Anime', tv: 'TV', movie: 'Films' };
const HUE = { anime: 'var(--ch-1)', tv: 'var(--ch-2)', movie: 'var(--ch-3)' };
const STATUS = [['WATCHING', 'Watching', '--st-watching'], ['COMPLETED', 'Completed', '--st-completed'], ['PLANNED', 'Planned', '--st-planning'], ['PAUSED', 'Paused', '--st-paused'], ['DROPPED', 'Dropped', '--st-dropped']];
const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const n0 = (v) => Math.round(v).toLocaleString('en');
const n1 = (v) => (v >= 100 ? n0(v) : v.toLocaleString('en', { maximumFractionDigits: 1, minimumFractionDigits: v && v < 10 ? 1 : 0 }));
const sum = (a, f = (x) => x) => a.reduce((t, x) => t + f(x), 0);
const mean = (a) => (a.length ? sum(a) / a.length : null);
const plural = (n, w) => `${n0(n)} ${w}${Math.round(n) === 1 ? '' : 's'}`;
const niceDay = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });

let data = null, type = 'all', range = 'last';
const picked = {}; // chart → its metric
const inType = (t) => type === 'all' || t === type;

/* ── Tooltip: the number first, then what it is ── */
const tip = el('div', 'st-tip'); tip.hidden = true; document.body.append(tip);
function showTip(node, x, y) {
  const [strong, ...rest] = node.dataset.tip.split('|');
  tip.replaceChildren(el('b', '', strong), ...rest.map((t) => el('span', '', t))); tip.hidden = false;
  const w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = `${Math.max(8, Math.min(innerWidth - w - 8, x - w / 2))}px`; tip.style.top = `${y - h - 14 < 8 ? y + 18 : y - h - 14}px`;
}
document.addEventListener('pointermove', (e) => { const t = e.target.closest?.('[data-tip]'); if (t) showTip(t, e.clientX, e.clientY); else tip.hidden = true; });
document.addEventListener('pointerdown', (e) => { const t = e.target.closest?.('[data-tip]'); if (t) showTip(t, e.clientX, e.clientY); else tip.hidden = true; });
addEventListener('scroll', () => { tip.hidden = true; }, { passive: true });

/* ── The frame of a chart ── */
/** `draw(box, metric, width)` returns the rows of its numbers view: [[head…], [cells…]…]. */
function chart(id, title, { note = '', metrics = null, wide = false, side = null }, draw) {
  const card = el('section', `st-card${wide ? ' wide' : ''}`); card.id = `st-${id}`;
  const head = el('header'), h = el('h2', '', title), box = el('div', 'st-plot'); head.append(h);
  const metric = metrics ? picked[id] ?? metrics[0][0] : null;
  if (side) head.append(side);
  if (metrics) {
    const g = el('div', 'st-pick'); g.setAttribute('role', 'group');
    for (const [k, name] of metrics) { const b = el('button', '', name); b.type = 'button'; b.setAttribute('aria-pressed', k === metric); b.addEventListener('click', () => { picked[id] = k; const again = chart(id, title, { note, metrics, wide, side }, draw); card.replaceWith(again.card); again.paint(); again.card.querySelector(`.st-pick button[aria-pressed=true]`).focus(); }); g.append(b); }
    head.append(g);
  }
  const nums = el('button', 'st-nums', 'Numbers'); nums.type = 'button'; nums.setAttribute('aria-pressed', 'false'); head.append(nums);
  card.append(head); if (note) card.append(el('p', 'st-note', note)); card.append(box);
  let asTable = false;
  const paint = () => {
    const at = box.firstElementChild?.scrollLeft; box.replaceChildren();
    const rows = draw(box, metric, Math.max(260, box.clientWidth));
    if (asTable && rows) { const [cols, ...body] = rows, t = el('table'), tr = el('tr'); tr.append(...cols.map((c) => el('th', '', c))); t.append(tr, ...body.map((r) => { const x = el('tr'); x.append(...r.map((c) => el('td', '', c))); return x; })); const wrap = el('div', 'st-table'); wrap.append(t); box.replaceChildren(wrap); }
    else if (at) box.firstElementChild.scrollLeft = at;
  };
  nums.addEventListener('click', () => { asTable = !asTable; nums.setAttribute('aria-pressed', asTable); paint(); });
  return { card, paint };
}
const empty = (box, text = 'Nothing to show for this type yet.') => { box.append(el('p', 'st-none', text)); return null; };

/* ── Forms ── */
const ticks = (max) => { const raw = max / 3, p = 10 ** Math.floor(Math.log10(raw || 1)), s = [1, 2, 2.5, 5, 10].map((m) => m * p).find((v) => v >= raw) || 1; const out = []; for (let v = 0; v <= max * 1.001; v += s) out.push(v); return out; };
function frame(w, h, label) { return svg('svg', { width: w, height: h, viewBox: `0 0 ${w} ${h}`, role: 'img', 'aria-label': label }); }
const textAt = (x, y, t, cls, anchor = 'middle') => { const n = svg('text', { x, y, class: cls, 'text-anchor': anchor }); n.textContent = t; return n; };
const barPath = (x, y, w, h) => { const r = Math.min(4, h, w / 2); return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`; };

/** Columns: rows [{label, v, tip}]. */
function columns(box, rows, w, { fmt = n0, h = 230, every = 1, label = '' } = {}) {
  const max = Math.max(...rows.map((r) => r.v ?? 0), 0.0001), base = h - 26, top = 24, step = w / rows.length, bw = Math.max(3, Math.min(30, step * 0.62)), g = frame(w, h, label);
  for (const t of ticks(max).slice(1)) { const y = base - ((base - top) * t) / max; g.append(svg('line', { x1: 0, x2: w, y1: y, y2: y, class: 'st-grid' })); }
  g.append(svg('line', { x1: 0, x2: w, y1: base + 0.5, y2: base + 0.5, class: 'st-axis' }));
  rows.forEach((r, i) => {
    const x = i * step + step / 2, bh = r.v ? Math.max(2, ((base - top) * r.v) / max) : 0, hit = svg('g', { 'data-tip': r.tip, class: 'st-hit' });
    hit.append(svg('rect', { x: i * step, y: 0, width: step, height: base, fill: 'transparent' }));
    if (bh) hit.append(svg('path', { d: barPath(x - bw / 2, base - bh, bw, bh), class: 'st-bar' }));
    if (r.v && step > 24) hit.append(textAt(x, base - bh - 7, fmt(r.v), 'st-val'));
    g.append(hit); if (i % every === 0) g.append(textAt(x, h - 7, r.label, 'st-lab'));
  });
  box.append(g);
}
/** A smooth line that never overshoots its points (monotone cubic), with a wash under it. */
function line(box, rows, w, { fmt = n0, h = 230, label = '', dots = true, zero = true, ownLabels = false } = {}) {
  const vals = rows.map((r) => r.v).filter((v) => v != null), hi = Math.max(...vals, 0.0001), lo = zero ? 0 : Math.max(0, Math.min(...vals) - (hi - Math.min(...vals) || 1) * 0.35), base = h - 26, top = 28, pad = 22;
  const X = (i) => (rows.length < 2 ? w / 2 : pad + (i * (w - 2 * pad)) / (rows.length - 1)), Y = (v) => base - ((base - top) * (v - lo)) / (hi - lo || 1), g = frame(w, h, label);
  for (const t of ticks(hi).filter((t) => t > lo)) g.append(svg('line', { x1: 0, x2: w, y1: Y(t), y2: Y(t), class: 'st-grid' }));
  g.append(svg('line', { x1: 0, x2: w, y1: base + 0.5, y2: base + 0.5, class: 'st-axis' }));
  const p = rows.map((r, i) => (r.v == null ? null : [X(i), Y(r.v), i])).filter(Boolean);
  if (p.length > 1) {
    const d = p.slice(1).map((b, i) => (b[1] - p[i][1]) / (b[0] - p[i][0])), m = p.map((_, i) => (i === 0 ? d[0] : i === p.length - 1 ? d.at(-1) : d[i - 1] * d[i] <= 0 ? 0 : (2 * d[i - 1] * d[i]) / (d[i - 1] + d[i])));
    let path = `M${p[0][0]},${p[0][1]}`;
    for (let i = 1; i < p.length; i++) { const a = p[i - 1], b = p[i], k = (b[0] - a[0]) / 3; path += `C${a[0] + k},${a[1] + m[i - 1] * k} ${b[0] - k},${b[1] - m[i] * k} ${b[0]},${b[1]}`; }
    g.append(svg('path', { d: `${path}L${p.at(-1)[0]},${base}L${p[0][0]},${base}Z`, class: 'st-wash' }), svg('path', { d: path, class: 'st-line' }));
  }
  const step = rows.length < 2 ? w : (w - 2 * pad) / (rows.length - 1), every = Math.ceil(46 / step), room = step > 34, peak = Math.max(...vals);
  const rule = svg('line', { y1: top - 10, y2: base, class: 'st-rule' }); rule.style.display = 'none'; g.append(rule);
  rows.forEach((r, i) => {
    const hit = svg('g', { class: 'st-hit', 'data-tip': r.tip }), x = X(i);
    hit.append(svg('rect', { x: x - step / 2, y: 0, width: step, height: base, fill: 'transparent' }));
    if (r.v != null) {
      if (dots) hit.append(svg('circle', { cx: x, cy: Y(r.v), r: 4.5, class: 'st-dot' }));
      if (room || r.v === peak || i === rows.length - 1) { const falling = !room && i === rows.length - 1 && rows[i - 1]?.v > r.v; hit.append(textAt(x, falling && Y(r.v) < base - 24 ? Y(r.v) + 20 : Y(r.v) - 11, fmt(r.v), 'st-val')); }
    }
    hit.addEventListener('pointerenter', () => { rule.setAttribute('x1', x); rule.setAttribute('x2', x); rule.style.display = ''; });
    g.append(hit); if (ownLabels ? r.label : (rows.length - 1 - i) % every === 0) g.append(textAt(x, h - 7, r.label, 'st-lab'));
  });
  g.addEventListener('pointerleave', () => { rule.style.display = 'none'; });
  box.append(g);
}
/** A pie with its parts named beside it, as in the user's example. parts [{name, v, color}] */
function pie(box, parts, unit) {
  const all = sum(parts, (p) => p.v), R = 66, g = frame(140, 140, parts.map((p) => `${p.name} ${Math.round((100 * p.v) / all)}%`).join(', '));
  let a = -Math.PI / 2;
  for (const p of parts) {
    const b = a + (2 * Math.PI * p.v) / all, at = (t) => `${70 + R * Math.cos(t)},${70 + R * Math.sin(t)}`;
    g.append(parts.length === 1 ? svg('circle', { cx: 70, cy: 70, r: R, fill: p.color, 'data-tip': `${plural(p.v, unit)}|${p.name}` })
      : svg('path', { d: `M70,70L${at(a)}A${R},${R} 0 ${b - a > Math.PI ? 1 : 0} 1 ${at(b)}Z`, style: `fill:${p.color}`, class: 'st-slice', 'data-tip': `${plural(p.v, unit)}|${p.name}` }));
    a = b;
  }
  const ul = el('ul', 'st-legend');
  for (const p of parts) { const li = el('li'), pc = (100 * p.v) / all; li.style.setProperty('--c', p.color); li.dataset.tip = `${plural(p.v, unit)}|${p.name}`; li.append(el('i'), el('span', '', p.name), el('b', '', pc && pc < 1 ? '<1%' : `${Math.round(pc)}%`)); ul.append(li); }
  const two = el('div', 'st-pie'); two.append(g, ul); box.append(two);
  return [['', unit[0].toUpperCase() + unit.slice(1) + 's', 'Share'], ...parts.map((p) => [p.name, n0(p.v), `${((100 * p.v) / all).toFixed(1)}%`])];
}
function ranked(box, rows, fmt) {
  const max = Math.max(...rows.map((r) => r.v), 0.0001), ul = el('ul', 'st-ranked');
  for (const r of rows) { const li = el('li'), track = el('div', 'track'), b = el('i'); b.style.width = `${(100 * r.v) / max}%`; track.append(b); li.dataset.tip = r.tip; li.append(el('span', '', r.name), track, el('b', '', fmt(r.v))); ul.append(li); }
  box.append(ul);
}

/* ── Numbers behind the forms ── */
const shows = () => data.shows.filter((s) => inType(s.type));
const seen = () => shows().filter((s) => s.watched > 0);
const hours = (list) => sum(list, (s) => s.mins) / 60;
const scoreOf = (list) => mean(list.map((s) => s.score).filter((v) => v != null));
const METRICS = [['titles', 'Titles'], ['hours', 'Hours'], ['score', 'Mean score']];
const measure = (list, m) => (m === 'titles' ? list.length : m === 'hours' ? hours(list) : scoreOf(list));
const shown = (v, m) => (v == null ? '–' : m === 'score' ? v.toFixed(1) : m === 'hours' ? n1(v) : n0(v));
const said = (v, m) => (v == null ? 'no score' : m === 'titles' ? plural(v, 'title') : m === 'hours' ? `${n1(v)} hours` : `${v.toFixed(1)} mean score`);
/** Every metric of a group in its tooltip, the chosen one first. */
const allOf = (name, list, m) => [said(measure(list, m), m), name, ...METRICS.filter(([k]) => k !== m).map(([k]) => said(measure(list, k), k))].join('|');
const group = (list, keys) => { const by = new Map(); for (const s of list) for (const k of keys(s)) { if (!by.has(k)) by.set(k, []); by.get(k).push(s); } return by; };

/* ── The page ── */
function build() {
  $('st-page').toggleAttribute('data-all', type === 'all');
  const out = [], add = (c) => { out.push(c); return c; };
  add(activity()); add(milestones()); add(tiles());
  add(chart('score', 'Score', { metrics: METRICS.slice(0, 2), wide: true }, (box, m, w) => {
    const list = shows().filter((s) => s.score != null); if (!list.length) return empty(box, 'No scores for this type yet.');
    const by = group(list, (s) => [Math.round(s.score)]), rows = Array.from({ length: 21 }, (_, i) => { const l = by.get(i) ?? []; return { label: String(i), v: measure(l, m), tip: l.length ? `${said(measure(l, m), m)}|scored ${i}, to the nearest point` : `None|scored ${i}`, l }; });
    if (!rows[0].v) rows.shift();
    columns(box, rows, w, { fmt: (v) => shown(v, m), label: 'Titles per score, out of 20' });
    return [['Score', 'Titles', 'Hours'], ...rows.map((r) => [r.label, n0(r.l.length), n1(hours(r.l))])];
  }));
  if (type === 'all') add(chart('types', 'Types', {}, (box) => pie(box, Object.entries(TYPES).map(([k, name]) => ({ name, v: data.shows.filter((s) => s.type === k).length, color: HUE[k] })).filter((p) => p.v), 'title')));
  add(chart('status', 'Statuses', {}, (box) => { const l = shows(); return l.length ? pie(box, STATUS.map(([k, name, c]) => ({ name, v: l.filter((s) => s.status === k).length, color: `var(${c})` })).filter((p) => p.v), 'title') : empty(box); }));
  if (type !== 'movie') add(chart('length', 'Lengths', {}, (box) => {
    const BINS = [['Up to 6 episodes', 6], ['7 to 13', 13], ['14 to 26', 26], ['27 to 60', 60], ['More than 60', Infinity]], l = shows().filter((s) => s.type !== 'movie' && s.total);
    return l.length ? pie(box, BINS.map(([name, top], i) => ({ name, v: l.filter((s) => s.total <= top && s.total > (BINS[i - 1]?.[1] ?? 0)).length, color: `var(--ch-${i + 1})` })).filter((p) => p.v), 'title') : empty(box);
  }));
  add(genreStrip());
  add(chart('genres', 'Genres', { metrics: METRICS, wide: type === 'tv' || type === 'movie' }, (box, m) => top(box, group(seen(), (s) => s.genres), m, 12, 'genre')));
  if (type !== 'tv' && type !== 'movie') add(chart('studios', 'Studios', { metrics: METRICS, note: 'Known for anime only.' }, (box, m) => top(box, group(seen(), (s) => s.studios), m, 12, 'studio')));
  add(chart('released', 'Release year', { metrics: METRICS, wide: true }, (box, m, w) => {
    const l = seen().filter((s) => s.year); if (!l.length) return empty(box);
    const first = Math.max(Math.min(...l.map((s) => s.year)), w < 620 ? 2012 : 2000), last = Math.max(...l.map((s) => s.year)), rows = [];
    const old = l.filter((s) => s.year < first); 
    for (let y = first; y <= last; y++) rows.push({ label: String(y), name: `first aired in ${y}`, l: l.filter((s) => s.year === y) });
    line(box, rows.map((r) => ({ label: r.label, v: r.l.length || m !== 'score' ? measure(r.l, m) : null, tip: r.l.length ? allOf(r.name, r.l, m) : `None|${r.name}` })), w, { fmt: (v) => shown(v, m), zero: m !== 'score', label: 'By the year a title first aired' });
    if (old.length) { box.append(el('p', 'st-note', `Before ${first}: ${METRICS.map(([k]) => said(measure(old, k), k)).join(', ')}.`)); rows.unshift({ label: `Before ${first}`, l: old }); }
    return [['Year', 'Titles', 'Hours', 'Mean score'], ...rows.map((r) => [r.label, ...METRICS.map(([k]) => shown(measure(r.l, k), k))])];
  }));
  add(chart('months', 'Watched per month', { metrics: [['eps', 'Episodes'], ['hours', 'Hours']], wide: true, note: undatedNote() }, (box, m, w) => {
    const by = new Map(); for (const [d, k, c, mins] of data.days) if (inType(k)) { const r = by.get(d.slice(0, 7)) ?? [0, 0]; r[0] += c; r[1] += mins; by.set(d.slice(0, 7), r); }
    if (!by.size) return empty(box, 'No dated history for this type yet.');
    const rows = []; let [y, mo] = [...by.keys()].sort()[0].split('-').map(Number); const end = data.today.slice(0, 7);
    for (let k; (k = `${y}-${String(mo).padStart(2, '0')}`) <= end; mo === 12 ? (y++, mo = 1) : mo++) { const [c, mins] = by.get(k) ?? [0, 0]; rows.push({ label: mo === 1 ? String(y) : w > 760 && mo % 3 === 1 ? MONTHS[mo - 1] : '', full: `${MONTHS[mo - 1]} ${y}`, c, h: mins / 60 }); }
    line(box, rows.map((r) => ({ label: r.label, v: m === 'eps' ? r.c : r.h, tip: m === 'eps' ? `${plural(r.c, 'episode')}|${r.full}|${n1(r.h)} hours` : `${n1(r.h)} hours|${r.full}|${plural(r.c, 'episode')}` })), w, { fmt: m === 'eps' ? n0 : n1, label: 'Watched per month', ownLabels: true });
    return [['Month', 'Episodes', 'Hours'], ...rows.map((r) => [r.full, n0(r.c), n1(r.h)]).reverse()];
  }));
  add(chart('years', 'Watch year', { metrics: METRICS }, (box, m, w) => {
    const by = new Map(); for (const [y, k, , , mins, sc] of data.years) if (inType(k)) { const r = by.get(y) ?? []; r.push({ mins, score: sc }); by.set(y, r); }
    if (!by.size) return empty(box, 'No dated history for this type yet.');
    const rows = [...by].sort((a, b) => a[0] - b[0]);
    columns(box, rows.map(([y, l]) => ({ label: String(y), v: measure(l, m), tip: allOf(`watched in ${y}`, l, m) })), w, { fmt: (v) => shown(v, m), label: 'By the year you watched' });
    return [['Year', 'Titles', 'Hours', 'Mean score'], ...rows.map(([y, l]) => [String(y), ...METRICS.map(([k]) => shown(measure(l, k), k))])];
  }));
  add(chart('clock', 'When you watch', {}, clock));
  $('st-grid').replaceChildren(...out.map((c) => c.card)); out.forEach((c) => c.paint());
  paints = out;
}
let paints = [];
const places = seenMap($('st-places'));
function top(box, by, m, n, what) {
  let rows = [...by].filter(([, l]) => m !== 'score' || l.filter((s) => s.score != null).length >= 5).map(([name, l]) => ({ name, l, v: measure(l, m) })).filter((r) => r.v).sort((a, b) => b.v - a.v);
  if (!rows.length) return empty(box, `No ${what} known for this type yet.`);
  const all = rows; rows = rows.slice(0, n);
  ranked(box, rows.map((r) => ({ ...r, tip: allOf(r.name, r.l, m) })), (v) => shown(v, m));
  if (m === 'score') box.append(el('p', 'st-note', `Only a ${what} with at least 5 scored titles.`));
  return [[what[0].toUpperCase() + what.slice(1), 'Titles', 'Hours', 'Mean score'], ...all.slice(0, 60).map((r) => [r.name, ...METRICS.map(([k]) => shown(measure(r.l, k), k))])];
}
function undatedNote() {
  const n = sum(Object.entries(data.undated), ([k, v]) => (inType(k) ? v : 0));
  return n ? `${plural(n, type === 'movie' ? 'film' : 'episode')} ${n === 1 ? 'is' : 'are'} not in here: marked in one go, so the day ${n === 1 ? 'it was' : 'they were'} watched is not known.` : '';
}

/* Activity: a column per week, Monday at the top, Sunday at the bottom. */
function activity() {
  const years = [...new Set(data.days.filter(([, k]) => inType(k)).map(([d]) => d.slice(0, 4)))].sort().reverse(), sel = el('select', 'list-select'); sel.setAttribute('aria-label', 'Period');
  if (range !== 'last' && !years.includes(range)) range = 'last';
  sel.append(new Option('Last 12 months', 'last'), ...years.map((y) => new Option(y, y))); sel.value = range;
  sel.addEventListener('change', () => { range = sel.value; c.paint(); });
  const c = chart('activity', 'Activity', { wide: true, side: sel, note: undatedNote() }, (box, _m, w) => {
    const by = new Map(); for (const [d, k, count, mins] of data.days) if (inType(k)) { const r = by.get(d) ?? { n: 0, mins: 0 }; r.n += count; r.mins += mins; r[k] = count; by.set(d, r); }
    const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`, noon = (s) => new Date(`${s}T12:00:00`);
    const to = range === 'last' ? noon(data.today) : noon(`${range}-12-31`), from = range === 'last' ? noon(data.today) : noon(`${range}-01-01`); if (range === 'last') { from.setFullYear(from.getFullYear() - 1); from.setDate(from.getDate() + 1); }
    const start = new Date(from); start.setDate(start.getDate() - ((start.getDay() + 6) % 7));
    const weeks = Math.ceil((Math.round((to - start) / 864e5) + 1) / 7), left = 34, size = Math.max(13, Math.min(22, (w - left) / weeks)), cell = size - (size > 16 ? 4 : 3);
    const inRange = [...by].filter(([d]) => d >= iso(from) && d <= iso(to)), sorted = inRange.map(([, r]) => r.n).sort((a, b) => a - b), cap = Math.max(4, sorted[Math.floor(sorted.length * 0.9)] ?? 4); // one marathon must not wash out the rest
    const g = frame(left + weeks * size, 22 + 7 * size, `Activity: ${plural(sum(inRange, ([, r]) => r.n), 'episode')} on ${plural(inRange.length, 'day')}`);
    DAYS.forEach((d, i) => { if (i % 2 === 0) g.append(textAt(0, 22 + i * size + cell / 2 + 4, d, 'st-lab', 'start')); });
    let month = -1, lastX = -99;
    for (const d = new Date(start), i = { v: 0 }; d <= to; d.setDate(d.getDate() + 1), i.v++) {
      const wk = Math.floor(i.v / 7), row = i.v % 7, x = left + wk * size;
      if (d < from) continue;
      if (row === 0 && d.getMonth() !== month && x - lastX > 30) { month = d.getMonth(); lastX = x; g.append(textAt(x, 12, MONTHS[month], 'st-lab', 'start')); }
      const key = iso(d), r = by.get(key), lv = !r ? 0 : Math.min(4, Math.max(1, Math.ceil((4 * r.n) / cap)));
      const split = r && type === 'all' ? Object.keys(TYPES).filter((k) => r[k]).map((k) => `${TYPES[k]} ${r[k]}`).join(', ') : '';
      g.append(svg('rect', { x, y: 22 + row * size, width: cell, height: cell, rx: Math.min(4, cell / 4), class: `st-cell l${lv}`, 'data-day': r ? key : null, 'data-tip': [r ? `${plural(r.n, type === 'movie' ? 'film' : 'episode')}${r.mins ? `, ${n1(r.mins / 60)} h` : ''}` : 'Nothing', niceDay(key), split].filter(Boolean).join('|') }));
    }
    g.addEventListener('click', (e) => { const cell = e.target.closest('[data-day]'); if (!cell) return; tip.hidden = true; openWatchLog(cell, { day: cell.dataset.day, types: inType }); });
    const wrap = el('div', 'st-scroll'); wrap.append(g); box.append(wrap); wrap.scrollLeft = range === 'last' ? 1e5 : 0;
    let run = 0, best = 0; for (const d = new Date(from); d <= to; d.setDate(d.getDate() + 1)) { run = by.has(iso(d)) ? run + 1 : 0; best = Math.max(best, run); }
    const big = inRange.sort((a, b) => b[1].n - a[1].n)[0], foot = el('div', 'st-foot'), key = el('span', 'st-key', 'Less'); for (let l = 0; l < 5; l++) key.append(el('i', `l${l}`)); key.append('More');
    foot.append(...[`${n0(sum(inRange, ([, r]) => r.n))} watched`, `${inRange.length} days with something`, `${best} days in a row at best`, big && `${big[1].n} on the busiest day, ${niceDay(big[0]).replace(/^\w+ /, '')}`].filter(Boolean).map((t) => el('span', '', t)), key); box.append(foot);
    return [['Day', 'Watched', 'Hours'], ...inRange.sort((a, b) => (a[0] < b[0] ? 1 : -1)).map(([d, r]) => [d, n0(r.n), n1(r.mins / 60)])];
  });
  return c;
}

/* Milestones: one card per type, the next round number of days on a bar. */
function milestones() {
  const row = el('div', 'st-miles wide');
  for (const [k, name] of Object.entries(TYPES)) {
    if (!inType(k)) continue;
    const l = data.shows.filter((s) => s.type === k), days = sum(l, (s) => s.mins) / 1440, sc = scoreOf(l), card = el('section', 'st-mile'), nums = el('div', 'st-three');
    for (const [v, t] of [[n0(l.length), `Total ${k === 'movie' ? 'films' : name}`], [n1(days), 'Days watched'], [sc == null ? '–' : sc.toFixed(1), 'Mean score']]) { const d = el('div'); d.append(el('b', '', v), el('span', '', t)); nums.append(d); }
    const STEPS = [1, 2, 5, 10, 25, 50, 75, 100, 150, 200, 250, 300, 400, 500, 750, 1000, 1500, 2000, 3000], at = STEPS.findIndex((s) => s > days), three = STEPS.slice(Math.max(0, at - 2), Math.max(0, at - 2) + 3), end = three.at(-1) * 1.12, scale = el('div', 'st-scale'), bar = el('div', 'track'), fill = el('i');
    for (const s of three) { const t = el('span', '', n0(s)); t.style.left = `${(100 * s) / end}%`; scale.append(t); }
    fill.style.width = `${Math.min(100, (100 * days) / end)}%`; bar.append(fill); card.style.setProperty('--c', HUE[k]); card.dataset.tip = `${n1(days)} days watched|${name}|${n1(three.find((s) => s > days) - days)} days to ${n0(three.find((s) => s > days))}`;
    card.append(nums, scale, bar); row.append(card);
  }
  return { card: row, paint() {} };
}

/* Headline numbers, each with a small picture of its own. */
function tiles() {
  const row = el('div', 'st-tiles wide'), l = shows(), eps = sum(l, (s) => (s.type === 'movie' ? 0 : s.watched)), films = sum(l, (s) => (s.type === 'movie' ? s.watched : 0)), days = hours(l) / 24, left = sum(l.filter((s) => ['PLANNED', 'WATCHING', 'PAUSED'].includes(s.status)), (s) => s.left) / 1440;
  const sc = l.map((s) => s.score).filter((v) => v != null), avg = mean(sc), sd = avg == null ? null : Math.sqrt(mean(sc.map((v) => (v - avg) ** 2)));
  const tile = (v, name, tipText, pic) => { const t = el('section', 'st-tile'); t.dataset.tip = tipText; const p = el('div', 'st-mini'); if (pic) p.append(pic); t.append(el('b', '', v), el('span', '', name), p); row.append(t); };
  const parts = (get) => { const b = el('div', 'st-parts'); for (const k of Object.keys(TYPES)) { const v = sum(data.shows.filter((s) => s.type === k && inType(k)), get); if (v) { const i = el('i'); i.style.flex = v; i.style.background = HUE[k]; b.append(i); } } return b; };
  const spark = (of) => { const by = new Map(); for (const [d, k, c, m] of data.days) if (inType(k)) by.set(d.slice(0, 7), (by.get(d.slice(0, 7)) ?? 0) + (of === 'n' ? c : m)); const v = [...by].sort().slice(-24).map((x) => x[1]); if (v.length < 2) return null; const max = Math.max(...v), g = svg('svg', { viewBox: '0 0 100 26', preserveAspectRatio: 'none', 'aria-hidden': 'true' }); g.append(svg('polyline', { points: v.map((y, i) => `${(100 * i) / (v.length - 1)},${24 - (22 * y) / max}`).join(' '), class: 'st-line thin' })); return g; };
  const meter = (a, b) => { const m = el('div', 'st-parts'), i = el('i'), r = el('i', 'rest'); i.style.flex = a; r.style.flex = b; m.append(i, r); return m; };
  const dial = (lo, hi, at) => { const d = el('div', 'st-dial'), r = el('i'), p = el('u'); r.style.left = `${5 * lo}%`; r.style.width = `${5 * (hi - lo)}%`; p.style.left = `${5 * at}%`; d.append(r, p); return d; };
  const split = (get, f = n0) => Object.keys(TYPES).filter(inType).map((k) => `${TYPES[k]} ${f(sum(data.shows.filter((s) => s.type === k), get))}`);
  tile(n0(l.length), type === 'all' ? 'Titles' : type === 'movie' ? 'Films' : `${TYPES[type]} titles`, [`${n0(l.length)} in the library`, ...split(() => 1)].join('|'), parts(() => 1));
  if (type === 'movie') tile(n0(films), 'Films watched', `${n0(films)} of ${n0(l.length)} films watched`, meter(films, l.length - films));
  else tile(n0(eps), 'Episodes watched', [`${plural(eps, 'episode')} watched`, 'Line: per month, last 2 years'].join('|'), spark('n'));
  tile(n1(days), 'Days watched', [`${n1(days * 24)} hours`, ...split((s) => s.mins / 1440, (v) => `${n1(v)} days`)].join('|'), parts((s) => s.mins));
  tile(n1(left), 'Days left to watch', `${n1(left)} days|planned, watching and paused titles|against ${n1(days)} days already watched`, meter(left, days));
  tile(avg == null ? '–' : avg.toFixed(2), 'Mean score', avg == null ? 'No scores yet' : `${avg.toFixed(2)} out of 20|${plural(sc.length, 'scored title')}`, avg == null ? null : dial(0, avg, avg));
  tile(sd == null ? '–' : sd.toFixed(1), 'Standard deviation', sd == null ? 'No scores yet' : `${sd.toFixed(1)} points|most scores lie between ${Math.max(0, avg - sd).toFixed(1)} and ${Math.min(20, avg + sd).toFixed(1)}`, sd == null ? null : dial(Math.max(0, avg - sd), Math.min(20, avg + sd), avg));
  return { card: row, paint() {} };
}
function genreStrip() {
  const c = chart('genre-overview', 'Genre overview', { wide: true }, (box) => {
    const rows = [...group(shows(), (s) => s.genres)].map(([name, l]) => [name, l.length]).sort((a, b) => b[1] - a[1]), five = rows.slice(0, 5); if (!five.length) return empty(box, 'No genres known for this type yet.');
    const chips = el('div', 'st-chips'), bar = el('div', 'st-strip'), other = sum(rows.slice(5), (r) => r[1]);
    five.forEach(([name, n], i) => { const d = el('div'); d.style.setProperty('--c', `var(--ch-${i + 1})`); const b = el('b', '', name), s = el('span', '', ' titles'); s.prepend(el('strong', '', n0(n))); d.append(b, s); chips.append(d); });
    [...five, ['Other genres', other]].forEach(([name, n], i) => { if (!n) return; const s = el('i'); s.style.flex = n; s.style.background = i < 5 ? `var(--ch-${i + 1})` : 'var(--surface-3)'; s.dataset.tip = `${plural(n, 'title')}|${name}`; bar.append(s); });
    box.append(chips, bar); return [['Genre', 'Titles'], ...rows.map(([a, b]) => [a, n0(b)])];
  });
  return c;
}
/** Weekday by hour. */
function clock(box, _m, w) {
  const v = Array.from({ length: 168 }, (_, i) => sum(Object.keys(TYPES).filter(inType), (k) => data.clock[k][i])), max = Math.max(...v); if (!max) return empty(box, 'No dated history for this type yet.');
  const left = 34, sx = Math.max(11, (w - left) / 24), sy = 25, g = frame(left + 24 * sx, 7 * sy + 22, 'Watched per weekday and hour');
  for (let d = 0; d < 7; d++) { g.append(textAt(0, d * sy + 15, DAYS[d], 'st-lab', 'start')); for (let h = 0; h < 24; h++) { const n = v[d * 24 + h]; g.append(svg('rect', { x: left + h * sx, y: d * sy, width: sx - 2, height: sy - 3, rx: 3, class: `st-cell l${n ? Math.max(1, Math.ceil((4 * n) / max)) : 0}`, 'data-tip': `${n ? n0(n) : 'Nothing'}${n ? ' watched' : ''}|${DAYS[d]} between ${h}:00 and ${h + 1}:00` })); } }
  for (let h = 0; h < 24; h += w < 420 ? 6 : 3) g.append(textAt(left + h * sx, 7 * sy + 14, `${h}:00`, 'st-lab', 'start'));
  const wrap = el('div', 'st-scroll'); wrap.append(g); box.append(wrap);
  return [['', ...Array.from({ length: 24 }, (_, h) => String(h))], ...DAYS.map((d, i) => [d, ...v.slice(i * 24, i * 24 + 24).map(n0)])];
}

/* ── Start ── */
document.querySelectorAll('#st-type .view-mode').forEach((b) => b.addEventListener('click', () => {
  type = b.dataset.v; document.querySelectorAll('#st-type .view-mode').forEach((x) => { x.classList.toggle('active', x === b); x.setAttribute('aria-pressed', x === b); }); build(); note(); places.type(type);
}));
function note() {
  const l = shows(), unknown = sum(l, (s) => Math.max(0, s.watched - s.known));
  $('st-gap').textContent = unknown ? `Hours leave out ${type === 'all' ? `${n0(unknown)} episodes and films` : plural(unknown, type === 'movie' ? 'film' : 'episode')} whose length is not known yet.` : '';
}
let text = '';
async function load() {
  const got = (await gql('{ statsPage }')).statsPage, t = JSON.stringify(got); if (t === text) return;
  text = t; data = got; build(); note();
}
let width = innerWidth, wait;
addEventListener('resize', () => { if (innerWidth === width) return; width = innerWidth; clearTimeout(wait); wait = setTimeout(() => paints.forEach((c) => c.paint()), 150); });
window.addEventListener('starfleet:refresh-after-watch', () => load().catch(() => {}));
window.addEventListener('starfleet:scored', () => load().catch(() => {}));
try { await load(); document.fonts?.ready.then(() => paints.forEach((c) => c.paint())); } catch (err) { $('st-grid').replaceChildren(el('p', 'st-none', `The statistics did not load: ${err.message}`)); }
