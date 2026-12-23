/* A score, typed or turned with the mouse wheel: 0 to 20 in quarters. Used by the List page and the
 * question asked when something is finished. */
export const readScore = (box) => box.value.trim().replace(',', '.');
/** null: nothing typed; NaN: not a score. */
export function parseScore(box) {
  const text = readScore(box), v = Number(text);
  if (!text) return null;
  return v >= 0 && v <= 20 ? Math.round(v * 4) / 4 : NaN;
}
/** The wheel over the open box only: scrolling a page must never change a score.
 *  `start`: what an empty box begins with (12: the middle of the usual scores). */
export function wheelScore(box, start = 12) {
  let roll = 0;
  box.addEventListener('wheel', (e) => {
    e.preventDefault();
    roll += (e.deltaY || e.deltaX) * (e.deltaMode ? 20 : 1); // Shift makes some browsers scroll sideways
    if (Math.abs(roll) < 40) return; // a touchpad sends many small ones
    const up = roll < 0, step = e.shiftKey ? 0.25 : 0.5, now = Number(readScore(box)); roll = 0;
    const v = readScore(box) && now >= 0 ? (up ? Math.floor(now / step + 1) : Math.ceil(now / step - 1)) * step : Math.round(start * 2) / 2;
    box.value = Math.min(20, Math.max(0, v)); box.select();
    box.dispatchEvent(new Event('input'));
  }, { passive: false });
}
