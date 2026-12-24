/* "Added recently": the latest Sonarr and Radarr grabs, side by side, with a play button. Also what
 * Starfleet does not track. Drawn from the grabs the List page already asked for. */
import { launchMpv } from './calendar.js?v=85';

const AR_LIMIT = 30;           // items shown
const AR_BATCH_SECONDS = 120;  // grabs of one season this close together are one batch (a season pack)

function agoText(iso) {
  const mins = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000));
  if (mins < 60) return `${mins || 1} min ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 48) return `${hrs} h ago`;
  return `${Math.round(hrs / 24)} d ago`;
}

/** `found`: every grab, any order. `posterOf(showId)`: its poster, or nothing. False: nothing to show. */
export function drawAddedRecently(strip, found, posterOf, cfg) {
  const seen = new Set();
  const grabs = found
    .filter(g => g.date)
    .sort((a, b) => new Date(b.date) - new Date(a.date))
    // the same episode / film grabbed more than once: only the latest grab shows
    .filter(g => {
      const key = `${g.service}|${g.showId || g.title}|${g.seasonNumber ?? ''}|${g.episodeNumber ?? ''}`;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  // a batch (a season pack grabbed in one go) is one card: S01E37–E60
  const batches = [];
  for (const g of grabs) {
    const t = new Date(g.date).getTime();
    const batch = g.episodeNumber == null ? null : batches.find(b =>
      b.service === g.service && b.key === `${g.showId || g.title}|${g.seasonNumber}`
      && Math.abs(b.oldest - t) <= AR_BATCH_SECONDS * 1000);
    if (batch) {
      batch.members.push(g);
      batch.oldest = Math.min(batch.oldest, t);
    } else {
      batches.push({ service: g.service, key: `${g.showId || g.title}|${g.seasonNumber}`,
                     oldest: t, members: [g] });
    }
  }
  const cards = batches.slice(0, AR_LIMIT).map(b => {
    // the card is the newest grab; a batch plays from its first episode
    const eps = b.members.map(m => m.episodeNumber).filter(n => n != null).sort((x, y) => x - y);
    const first = b.members.reduce((a, m) => (m.episodeNumber ?? 1e9) < (a.episodeNumber ?? 1e9) ? m : a);
    return { ...b.members[0], filePath: first.filePath, playEpisode: first.episodeNumber,
             episodeId: first.episodeId,
             first: eps[0], last: eps[eps.length - 1], count: eps.length };
  });
  strip.replaceChildren();
  if (!cards.length) return false;

  for (const g of cards) {
    const item = document.createElement('div');
    item.className = 'ar-item';
    if (g.episodeId) item.dataset.dlEp = g.episodeId;  // downloads.js: on-device colours

    const art = document.createElement('div');
    art.className = 'ar-art';
    const poster = g.showId ? posterOf(g.showId) : null;
    if (poster) {
      const img = document.createElement('img');
      img.src = poster;
      img.alt = g.title;
      img.onerror = () => img.remove();
      art.appendChild(img);
    } else {
      const none = document.createElement('div');
      none.className = 'ar-noart';
      none.textContent = g.title;
      art.appendChild(none);
    }
    const badge = document.createElement('span');
    badge.className = `ar-badge ${g.service}`;
    badge.textContent = g.service === 'radarr' ? 'Radarr' : 'Sonarr';
    art.appendChild(badge);
    if (g.filePath) {
      const play = document.createElement('button');
      play.className = 'ar-play';
      play.title = 'Play in mpv';
      play.textContent = '▶';
      play.addEventListener('click', () => launchMpv(g.filePath, cfg,
        g.showId ? { showId: g.showId, season: g.seasonNumber ?? null, episode: g.playEpisode ?? g.episodeNumber ?? null,
                     episodeId: g.episodeId ?? null } : null));
      art.appendChild(play);
    }
    item.appendChild(art);

    const title = document.createElement(g.showId ? 'a' : 'span');
    title.className = 'ar-title-link';
    if (g.showId) title.href = `show.html?id=${encodeURIComponent(g.showId)}`;
    title.textContent = g.title;
    title.title = g.releaseTitle || g.title;
    item.appendChild(title);

    const meta = document.createElement('div');
    meta.className = 'ar-meta';
    const pad = n => String(n).padStart(2, '0');
    const ep = (g.seasonNumber != null && g.episodeNumber != null)
      ? (g.count > 1 ? `S${pad(g.seasonNumber)}E${pad(g.first)}–E${pad(g.last)}`
                     : `S${pad(g.seasonNumber)}E${pad(g.episodeNumber)}`) : 'Film';
    const left = document.createElement('span');
    left.textContent = ep;
    const right = document.createElement('span');
    right.textContent = agoText(g.date);
    right.title = new Date(g.date).toLocaleString();
    meta.append(left, right);
    item.appendChild(meta);
    strip.appendChild(item);
  }
  return true;
}
