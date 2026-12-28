/**
 * The message bar under the menu ("Added: …", "Status → …", errors): a × to close it, on every page
 * that has one, and Escape. The pages write their messages in several ways, so this watches the bar
 * itself. A "Loading…" message has no ×: it leaves when the work is done.
 */
const bar = document.getElementById('status-banner');
if (bar) {
  const x = document.createElement('button');
  x.type = 'button';
  x.className = 'status-close';
  x.textContent = '×';
  x.title = 'Close this message';
  x.setAttribute('aria-label', x.title);

  const open = () => !bar.classList.contains('hidden') && !bar.classList.contains('loading');
  const close = () => { bar.className = 'status-banner hidden'; };
  x.addEventListener('click', (e) => { e.stopPropagation(); close(); });

  // Writing a message empties the bar, the × included: put it back. (Moving it is seen here once
  // more, and then there is nothing left to do.)
  const place = () => {
    if (!open()) x.remove();
    else if (bar.lastChild !== x) bar.append(x);
  };
  new MutationObserver(place).observe(bar, { childList: true, attributes: true, attributeFilter: ['class'] });
  place();

  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || e.defaultPrevented || !open()) return;
    const at = document.activeElement;
    if (at && (['INPUT', 'TEXTAREA', 'SELECT'].includes(at.tagName) || at.isContentEditable)) return; // it leaves the field
    if (document.querySelector('dialog[open]')) return; // it closes the window in front
    close();
  });
}
