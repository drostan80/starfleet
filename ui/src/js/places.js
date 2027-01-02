/**
 * The real places of a show or film (lcars places.py, user 2027-01-01): on the show page, and on
 * the Statistics page a map of everything watched.
 *
 * Map: Leaflet (vendor/leaflet), loaded the first time one is drawn. Tiles: OpenStreetMap's own
 * server. Its policy: credit in view, no fetching ahead, the page's address sent along.
 * Anitabi's pictures are CC BY-NC-SA: the origin stands linked beside each.
 */
import { gql } from './api.js?v=51';

const TILES = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
const OSM = '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors';
const LICENCE = 'https://creativecommons.org/licenses/by-nc-sa/4.0/';

const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};
function link(text, href, cls) {
  const a = el('a', cls, text);
  return Object.assign(a, { href, target: '_blank', rel: 'noopener' });
}
function button(text, cls, act) {
  const b = el('button', cls, text);
  b.type = 'button';
  b.addEventListener('click', act);
  return b;
}

let library = null;
function leaflet() {
  const add = (tag, props) => new Promise((done, failed) => {
    const n = Object.assign(document.createElement(tag), props, { onload: done, onerror: () => failed(new Error('the map did not load')) });
    document.head.append(n);
  });
  library ??= (async () => {
    await Promise.all([add('link', { rel: 'stylesheet', href: 'vendor/leaflet/leaflet.css?v=1.9.4' }), add('script', { src: 'vendor/leaflet/leaflet.js?v=1.9.4' })]);
    await add('script', { src: 'vendor/leaflet/leaflet.markercluster.js?v=1.5.3' });
    return window.L;
  })().catch((e) => { library = null; throw e; });
  return library;
}

/** A map in `box` with one pin per point {lat, lon}; `tell(point)` fills the window of a pin. */
async function draw(box, tell) {
  const L = await leaflet();
  // the page scrolls over it: two fingers, or the buttons, zoom
  const map = L.map(box, { scrollWheelZoom: false, worldCopyJump: true, minZoom: 1 });
  map.attributionControl.setPrefix(false);
  L.tileLayer(TILES, { maxZoom: 19, attribution: OSM }).addTo(map);
  map.on('focus', () => map.scrollWheelZoom.enable());
  map.on('blur', () => map.scrollWheelZoom.disable());
  const pins = L.markerClusterGroup({
    showCoverageOnHover: false, maxClusterRadius: 46, chunkedLoading: true,
    iconCreateFunction: (c) => L.divIcon({ className: 'pl-many', html: `<span>${short(c.getChildCount())}</span>`, iconSize: [38, 38] }),
  });
  map.addLayer(pins);
  const markers = new Map();
  return {
    map,
    set(points, { fit = true } = {}) {
      pins.clearLayers();
      markers.clear();
      for (const p of points) {
        const m = L.marker([p.lat, p.lon], { icon: L.divIcon({ className: 'pl-pin', iconSize: [22, 22] }), title: p.name || '' });
        m.bindPopup(() => tell(p), { maxWidth: 270, minWidth: 210, className: 'pl-popup' });
        markers.set(String(p.id), m);
      }
      pins.addLayers([...markers.values()]);
      if (fit && points.length) map.fitBounds(L.latLngBounds(points.map((p) => [p.lat, p.lon])), { padding: [34, 34], maxZoom: 14 });
      else if (!points.length) map.setView([25, 10], 2);
    },
    open(id) {
      const m = markers.get(String(id));
      if (m) pins.zoomToShowLayer(m, () => m.openPopup());
    },
  };
}

const short = (n) => (n < 1000 ? n : `${(n / 1000).toFixed(1)}k`);
const clock = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
function moment(p) {
  const out = [];
  if (p.episode != null) out.push(p.season === 1 || p.season == null ? `Episode ${p.episode}` : `Season ${p.season}, episode ${p.episode}`);
  if (p.second) out.push(`at ${clock(p.second)}`);
  return out.join(' ');
}

/** What a pin or a line of the list says: picture, name, when, where from, and maps to go there with. */
function describe(p, title) {
  const box = el('div', 'pl-card');
  if (p.image) {
    const pic = el('img');
    Object.assign(pic, { src: `${p.image}?plan=h360`, alt: '', loading: 'lazy' });
    pic.addEventListener('error', () => pic.remove());
    box.append(pic);
  }
  if (title) box.append(title);
  box.append(el('strong', null, p.name));
  const when = p.source === 'wikidata' ? 'Filmed here' : moment(p);
  if (when) box.append(el('span', null, when));
  const go = el('span', 'pl-links');
  if (p.lat != null) go.append(link('Google Maps', `https://www.google.com/maps/search/?api=1&query=${p.lat},${p.lon}`));
  if (p.origin) go.append(p.originUrl ? link(`From ${p.origin}`, p.originUrl) : el('span', null, `From ${p.origin}`));
  box.append(go);
  return box;
}

function credits(places) {
  const p = el('p', 'pl-credit');
  if (places.some((x) => x.source === 'anitabi')) p.append('Anime spots: ', link('Anitabi', 'https://anitabi.cn/map'), ' and its contributors, ', link('CC BY-NC-SA 4.0', LICENCE), '. ');
  if (places.some((x) => x.source === 'wikidata')) p.append('Filming places: ', link('Wikidata', 'https://www.wikidata.org'), '.');
  return p;
}

const FIELDS = 'id name lat lon broad source season episode second image origin originUrl seen';

/** The show page's part: a button with the count; the list and the map come when it is opened. */
export function placesPart(show) {
  if (!show.placeCount) return null;
  const part = el('section', 'pl-part');
  const head = button(`${show.placeCount} real ${show.placeCount === 1 ? 'place' : 'places'}`, 'btn-secondary pl-toggle', toggle);
  head.setAttribute('aria-expanded', 'false');
  const body = el('div', 'pl-body');
  body.hidden = true;
  part.append(head, body);
  let loaded = false;
  async function toggle() {
    body.hidden = !body.hidden;
    head.setAttribute('aria-expanded', String(!body.hidden));
    if (body.hidden || loaded) return;
    loaded = true;
    body.replaceChildren(el('p', 'pl-note', 'Loading…'));
    try {
      const { showPlaces } = await gql(`query ShowPlaces($id: ID!) { showPlaces(showId: $id) { ${FIELDS} } }`, { id: show.id });
      fill(showPlaces);
    } catch (e) {
      loaded = false;
      body.replaceChildren(el('p', 'pl-note', `The places did not load: ${e.message}`));
    }
  }
  function fill(places) {
    // a spot tells what happens where: those of episodes not watched yet wait for a click
    const ahead = places.filter((p) => p.source === 'anitabi' && !p.seen);
    let shown = places.filter((p) => !ahead.includes(p));
    const pinned = () => shown.filter((p) => p.lat != null && !p.broad);
    const box = el('div', 'pl-map'), list = el('ul', 'pl-list'), note = el('p', 'pl-note');
    let map = null;
    const paint = async () => {
      list.replaceChildren(...shown.map((p) => {
        const li = el('li'), canPin = p.lat != null && !p.broad;
        const name = canPin ? button(p.name, 'pl-name', () => { box.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); map?.open(p.id); }) : el('span', 'pl-name', p.name);
        const when = p.source === 'wikidata' ? (canPin ? 'filmed here' : 'filmed here, no exact spot') : moment(p);
        li.append(name, el('span', 'pl-when', when));
        return li;
      }));
      box.hidden = !pinned().length;
      if (box.hidden) return;
      try {
        map ??= await draw(box, (p) => describe(p));
        map.map.invalidateSize();
        map.set(pinned());
      } catch (e) { box.hidden = true; note.textContent = `No map: ${e.message}.`; }
    };
    const more = ahead.length ? button(`${ahead.length} from episodes you have not watched: show`, 'btn-secondary pl-ahead', () => { more.remove(); shown = places; paint(); }) : '';
    body.replaceChildren(box, note, list, more, credits(places));
    paint();
  }
  return part;
}

/** The Statistics page: the places of everything watched, drawn when it comes into view. */
export function seenMap(section) {
  const card = el('div', 'st-card'), head = el('header'), note = el('p', 'st-note'), box = el('div', 'pl-map pl-world');
  head.append(el('h2', null, 'Places you have seen'));
  card.append(head, note, box);
  section.replaceChildren(card);
  let type = 'all', data = null, map = null;
  const tell = (p) => {
    const at = el('div', 'pl-card', 'Loading…');
    const [id, title] = data.shows[p.show];
    const name = el('a', 'pl-show', title);
    name.href = `show.html?id=${encodeURIComponent(id)}`;
    gql(`query Place($id: ID!) { place(id: $id) { ${FIELDS} } }`, { id: p.id })
      .then(({ place }) => at.replaceChildren(place ? describe(place, name) : 'It is gone: reload the page.'))
      .catch((e) => { at.textContent = `Not loaded: ${e.message}`; });
    return at;
  };
  const paint = () => {
    if (!map) return;
    const points = data.points.filter(([, , , s]) => type === 'all' || data.shows[s][2] === type).map(([id, lat, lon, show]) => ({ id, lat, lon, show, name: data.shows[show][1] }));
    const titles = new Set(points.map((p) => p.show)).size;
    note.textContent = points.length
      ? `${points.length.toLocaleString()} ${points.length === 1 ? 'place' : 'places'} from ${titles} ${titles === 1 ? 'title' : 'titles'}. Anime: the spots of the episodes you watched. Films and TV: where they were filmed, countries and regions left out.`
      : 'None known yet for this type.';
    map.set(points);
  };
  const start = async () => {
    try {
      data = (await gql('{ placesSeen }')).placesSeen;
      map = await draw(box, tell);
      paint();
      card.append(credits([{ source: 'anitabi' }, { source: 'wikidata' }]));
    } catch (e) { box.hidden = true; note.textContent = `The map did not load: ${e.message}`; }
  };
  const eye = new IntersectionObserver((seen) => { if (seen.some((s) => s.isIntersecting)) { eye.disconnect(); start(); } }, { rootMargin: '200px' });
  eye.observe(section);
  return { type(t) { type = t; paint(); } };
}
