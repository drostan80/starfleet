/** "24 min", "1 h 30"; '' when not known (Sonarr stores 0 then). */
export function fmtMinutes(n) {
  const m = Math.round(Number(n) || 0);
  if (m <= 0) return '';
  if (m < 60) return `${m} min`;
  return m % 60 ? `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')}` : `${m / 60} h`;
}
/** An episode's own length, else what an episode of its show usually lasts. */
export const minutesOf = (ep, show = ep.show) => fmtMinutes(ep.runtimeMinutes || show?.durationMinutes);
