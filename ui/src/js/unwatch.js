/**
 * Taking a watch back. When that leaves a completed season with an episode unwatched, it asks
 * whether the season goes back to watching (RULEBOOK R2.6: only you set that).
 */
import { deleteWatchEvent, gql, setSeasonStatus } from './api.js?v=50';
import { ask } from './dialog.js?v=2';
import { withConfirmation } from './status-picker.js?v=4';

export async function takeWatchBack(watchEventId) {
  const { beforeUnwatch: { otherWatches, completedSeason } } = await gql(
    'query($id: ID!) { beforeUnwatch(watchEventId: $id) { otherWatches completedSeason { id name } } }', { id: watchEventId });
  const done = await deleteWatchEvent(watchEventId);
  // after the click is done, so the tick changes at once
  if (otherWatches) {
    setTimeout(async () => {
      window.dispatchEvent(new CustomEvent('starfleet:refresh-after-watch'));
      (await import('./calendar.js?v=105')).showBanner(`Latest viewing removed. You watched it ${otherWatches === 1 ? 'once' : `${otherWatches} times`} before, so it stays watched.`, 'info');
    }, 0);
  } else if (completedSeason) setTimeout(() => backToWatching(completedSeason), 0);
  return done;
}

async function backToWatching(season) {
  if (!await ask(`${season.name} is marked completed, and now has an episode you have not watched.`,
    { title: 'Move it back to watching?', yes: 'Back to watching', no: 'Leave it completed' })) return;
  try {
    await withConfirmation((confirmed) => setSeasonStatus(season.id, 'WATCHING', confirmed));
    window.dispatchEvent(new CustomEvent('starfleet:refresh-after-watch'));
  } catch (err) {
    const { showBanner } = await import('./calendar.js?v=105');
    showBanner(`Status error: ${err.message}`, 'error');
  }
}
