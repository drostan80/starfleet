/**
 * Finding a show's page on another site, for the show page's ID editor (user 2026-12-30).
 *
 * `searchLink` is the site's own search, for every service. `findMatches` returns what the service
 * has under any of the show's titles, after the entry another ID of the show leads to (`exact`).
 * Nothing is chosen here and nothing is saved: every match carries its page, to open and compare,
 * and what tells two shows of one name apart (anime or live action, country, year).
 *
 * A match: { id, url, title, other, kind, country, year, exact, note }.
 */

const enc = encodeURIComponent;

/** The site's own search page. `native`: the Japanese title, where the site is in Japanese. */
const SEARCH_PAGES = {
  anilist: (q) => `https://anilist.co/search/anime?search=${enc(q)}`,
  mal: (q) => `https://myanimelist.net/anime.php?q=${enc(q)}&cat=anime`,
  tmdb: (q, film) => `https://www.themoviedb.org/search/${film ? 'movie' : 'tv'}?query=${enc(q)}`,
  tvdb: (q) => `https://thetvdb.com/search?query=${enc(q)}`,
  imdb: (q) => `https://www.imdb.com/find/?q=${enc(q)}&s=tt`,
  anidb: (q) => `https://anidb.net/anime/?adb.search=${enc(q)}&do.search=1`,
  syoboi: (q) => `https://cal.syoboi.jp/find?sd=0&kw=${enc(q)}`,
  tvmaze: (q) => `https://www.tvmaze.com/search?q=${enc(q)}`,
};
/** Services `findMatches` can ask; Syoboi refuses automated requests. */
export const SEARCHED = new Set(['tmdb', 'tvdb', 'imdb', 'anilist', 'mal', 'anidb', 'tvmaze']);

export function searchLink(service, show, native = show.titleNative) {
  const page = SEARCH_PAGES[service];
  return page ? page((service === 'syoboi' && native) || show.displayTitle, show.mediaShape === 'MOVIE') : null;
}

/** A season's own title without what says which season: TVDB lists the show. Never empty. */
export function showPart(title) {
  const nth = '(?:\\d+(?:st|nd|rd|th)?|[IVX]+)';
  const end = new RegExp(`[\\s:,–-]*\\(?\\b(?:(?:the\\s+)?(?:final|\\d+(?:st|nd|rd|th))\\s+(?:season|part|cour)|(?:season|part|cour)\\s+${nth})\\)?\\s*$`, 'i');
  let t = title.trim();
  for (let next; (next = t.replace(end, '').trim()) && next !== t;) t = next;
  return t;
}

const plain = (s) => (s || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');
/** The show's titles, each once: as shown, romaji, English, Japanese. */
export function titlesOf(show, native = null) {
  const seen = new Set();
  return [show.displayTitle, show.titleRomaji, show.titleEnglish, show.titleNative, native]
    .filter((t) => t && !seen.has(plain(t)) && seen.add(plain(t)));
}
const idOf = (show, service) => (show.externalIds || []).find((e) => e.service === service)?.externalId;
/** AniList and MAL ids belong to seasons: the first season's is the show's own page. */
function seasonId(show, field, service) {
  const first = [...(show.seasons || [])].filter((s) => s.seasonNumber > 0).sort((a, b) => a.seasonNumber - b.seasonNumber)[0];
  return Number(first?.[field] || idOf(show, service)) || null;
}
export function yearOf(show) {
  const days = (show.episodes || []).filter((e) => e.season > 0 && e.airDateUtc && e.airDateSource !== 'MANUAL').map((e) => e.airDateUtc).sort();
  return days.length ? Number(days[0].slice(0, 4)) : null;
}

/** Likeliest first: the same title, then the same year, then the right sort of show. A difference
 * only moves an entry down, it is never left out: the choice is the user's. */
export function rank(matches, show, native = null) {
  const names = new Set(titlesOf(show, native).map(plain)), year = yearOf(show), anime = show.trackingSpace === 'ANIME';
  const score = (m) => (m.exact ? 20 : 0) + ([m.title, m.other, m.also].some((t) => t && names.has(plain(t))) ? 4 : 0)
    + (year && m.year ? (m.year === year ? 3 : Math.abs(m.year - year) === 1 ? 1 : -1) : 0)
    + (m.animated == null ? 0 : m.animated === anime ? 2 : -2);
  const once = new Map();
  for (const m of matches) if (!once.has(String(m.id))) once.set(String(m.id), m);
  return [...once.values()].map((m, i) => [score(m), i, m]).sort((a, b) => b[0] - a[0] || a[1] - b[1]).map((x) => x[2]).slice(0, 5);
}

const COUNTRY = { JP: 'Japan', US: 'USA', GB: 'UK', KR: 'South Korea', CN: 'China', TW: 'Taiwan', FR: 'France', CA: 'Canada', IE: 'Ireland' };
const country = (code) => COUNTRY[code] || code || null;
const year = (day) => Number(String(day || '').slice(0, 4)) || null;

/* ── Each service ── */

export function finder(show, { tmdbKey, gql, urls, fetcher = (...a) => fetch(...a) }) {
  const film = show.mediaShape === 'MOVIE', type = film ? 'movie' : 'tv';
  const kept = new Map(); // one answer per question while the editor is open
  const once = (key, ask) => { if (!kept.has(key)) kept.set(key, ask().catch((e) => { kept.delete(key); throw e; })); return kept.get(key); };

  const json = (url, headers) => once(url, async () => {
    const r = await fetcher(url, headers ? { headers } : undefined);
    if (r.status === 404) return null;
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  });
  const tmdb = (path, params = {}) => {
    if (!tmdbKey) throw new Error('no TMDB key');
    const jwt = tmdbKey.startsWith('eyJ'), p = new URLSearchParams(jwt ? params : { ...params, api_key: tmdbKey });
    return json(`https://api.themoviedb.org/3${path}?${p}`, jwt ? { Authorization: `Bearer ${tmdbKey}` } : null);
  };
  /** Every question at once; what failed is left out, unless all did. */
  const all = async (jobs) => {
    const done = await Promise.allSettled(jobs);
    if (done.length && done.every((d) => d.status === 'rejected')) throw done[0].reason;
    return done.flatMap((d) => (d.status === 'fulfilled' ? d.value ?? [] : []));
  };

  const fromTmdb = (r, note = null) => {
    const animated = r.genre_ids ? r.genre_ids.includes(16) : null, original = r.original_name || r.original_title;
    return {
      id: String(r.id), url: urls.tmdb(r.id, show.mediaShape), title: r.name || r.title, other: original, animated,
      kind: animated == null ? null : animated ? 'Animation' : 'Live action',
      country: country(r.origin_country?.[0]) || (r.original_language === 'ja' ? 'Japan' : null),
      year: year(r.first_air_date || r.release_date), exact: !!note, note,
    };
  };
  /** The TMDB entry the show's own TVDB or IMDb id belongs to. */
  async function tmdbExact() {
    for (const [service, source, name] of [['tvdb', 'tvdb_id', 'TVDB'], ['imdb', 'imdb_id', 'IMDb']]) {
      const id = idOf(show, service);
      const hit = id && id !== '-1' && (await tmdb(`/find/${enc(id)}`, { external_source: source }))?.[film ? 'movie_results' : 'tv_results']?.[0];
      if (hit) return fromTmdb(hit, `has this show's ${name} ID`);
    }
    return null;
  }
  const tmdbByTitle = async (native) => rank((await all(titlesOf(show, native).map((q) => tmdb(`/search/${type}`, { query: q }))))
    .flatMap((r) => r.results || []).map((r) => fromTmdb(r)), show, native);

  /** TVDB's or IMDb's own id for TMDB entries: the show's own one first, else those its titles find. */
  async function throughTmdb(service, field) {
    const own = idOf(show, 'tmdb');
    // under TMDB's own title, never ours: a wrong link has to show
    const page = own && await tmdb(`/${type}/${enc(own)}`);
    const mine = page ? fromTmdb({ ...page, genre_ids: (page.genres || []).map((g) => g.id) }, "from this show's TMDB ID") : await tmdbExact();
    const others = (await tmdbByTitle(await nativeTitle())).filter((m) => m.id !== mine?.id).slice(0, mine ? 4 : 5);
    return (await all([...(mine ? [mine] : []), ...others].map(async (m) => {
      const id = (await tmdb(`/${type}/${m.id}/external_ids`))?.[field];
      return id ? [{ ...m, id: String(id), url: urls[service](id, show.mediaShape) }] : [];
    })));
  }

  const aniList = (title) => once(`al:${title}`, async () => (await gql(`query($t: String!) { searchAniList(title: $t) {
    anilistId malId titleRomaji titleEnglish titleNative format year } }`, { t: title })).searchAniList);
  const aniListAll = async () => all(titlesOf(show).map(aniList));
  /** The Japanese title: LCARS's, else the one its own AniList or TMDB entry has. */
  const nativeTitle = () => once('native', async () => {
    if (show.titleNative) return show.titleNative;
    const id = seasonId(show, 'anilistId', 'anilist');
    if (id && show.trackingSpace === 'ANIME') {
      const mine = (await aniListAll().catch(() => [])).find((r) => r.anilistId === id);
      if (mine?.titleNative) return mine.titleNative;
    }
    const entry = tmdbKey ? await tmdbExact().catch(() => null) : null;
    return entry?.country === 'Japan' ? entry.other : null;
  });

  async function animeList(service) {
    const [field, partner] = service === 'anilist' ? ['anilistId', 'malId'] : ['malId', 'anilistId'];
    const other = seasonId(show, partner, service === 'anilist' ? 'mal' : 'anilist');
    const found = (await aniListAll()).filter((r) => r[field]).map((r) => ({
      id: String(r[field]), url: urls[service](r[field]), title: r.titleRomaji || r.titleEnglish || r.titleNative,
      other: r.titleEnglish, also: r.titleNative, kind: `Anime${r.format ? `, ${r.format.replace(/_/g, ' ')}` : ''}`, country: null, year: r.year,
      exact: !!other && r[partner] === other, note: other && r[partner] === other ? `has this show's ${service === 'anilist' ? 'MAL' : 'AniList'} ID` : null,
    }));
    return rank(found, show);
  }

  const FIND = {
    tmdb: async () => { const e = await tmdbExact(); return [...(e ? [e] : []), ...(await tmdbByTitle(await nativeTitle())).filter((m) => m.id !== e?.id)].slice(0, 5); },
    imdb: () => throughTmdb('imdb', 'imdb_id'),
    async tvdb() {
      if (film) return []; // TVDB's film ids are another list: the search link
      const native = await nativeTitle();
      const known = await throughTmdb('tvdb', 'tvdb_id').catch(() => []);
      const more = await gql(`query($t: String!, $o: String) { searchArrCandidates(mediaShape: EPISODIC, title: $t, originalTitle: $o) {
        title year tvdbId overview } }`, { t: show.displayTitle, o: native }).then((d) => d.searchArrCandidates, (e) => { if (known.length) return []; throw e; });
      return rank([...known, ...more.filter((r) => r.tvdbId).map((r) => ({
        id: String(r.tvdbId), url: urls.tvdb(r.tvdbId), title: r.title, year: r.year, text: r.overview,
      }))], show, native);
    },
    anilist: () => animeList('anilist'),
    mal: () => animeList('mal'),
    async anidb() {
      const native = await nativeTitle();
      const got = await all([
        gql('query($id: ID!) { r: suggestAniDbId(showId: $id) { anidbId mainTitle matchedTitle url } }', { id: show.id }),
        ...(native && native !== show.titleNative ? [gql('query($t: String!) { r: searchAniDb(title: $t) { anidbId mainTitle matchedTitle url } }', { t: native })] : []),
      ]);
      return rank(got.flatMap((d) => d.r).map((r) => ({
        id: String(r.anidbId), url: r.url, title: r.mainTitle, other: r.matchedTitle, kind: 'Anime',
      })), show, native);
    },
    async tvmaze() {
      if (film) return [];
      const one = (r, note = null) => ({
        id: String(r.id), url: r.url, title: r.name, kind: r.type, animated: r.type ? r.type === 'Animation' : null, exact: !!note, note,
        country: country((r.network || r.webChannel)?.country?.code), year: year(r.premiered),
      });
      const mine = [];
      for (const [service, param, name] of [['tvdb', 'thetvdb', 'TVDB'], ['imdb', 'imdb', 'IMDb']]) {
        const id = idOf(show, service), hit = id && id !== '-1' && await json(`https://api.tvmaze.com/lookup/shows?${param}=${enc(id)}`);
        if (hit) { mine.push(one(hit, `has this show's ${name} ID`)); break; }
      }
      const native = await nativeTitle();
      return rank([...mine, ...(await all(titlesOf(show, native).map((q) => json(`https://api.tvmaze.com/search/shows?q=${enc(q)}`)))).map((r) => one(r.show))], show, native);
    },
  };
  return { nativeTitle, find: async (service) => (FIND[service] ? FIND[service]() : []) };
}
