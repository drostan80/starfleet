/**
 * Page shortcuts, the same on every page: l the list, + the Add page with its search ready,
 * d the Discover view. Imported for its effect (search.js brings it to every page with a search).
 * The Add page answers + and d itself when it is already open ('starfleet:add-view').
 */

const GO = { l: 'list.html', '+': 'add.html#search', d: 'add.html#discover' };

document.addEventListener('keydown', (e) => {
  const to = Object.hasOwn(GO, e.key) ? GO[e.key] : null;
  if (!to || e.defaultPrevented || e.repeat || e.ctrlKey || e.metaKey || e.altKey) return;
  const at = document.activeElement;
  if (at && (['INPUT', 'TEXTAREA', 'SELECT'].includes(at.tagName) || at.isContentEditable)) return; // typing
  if (document.querySelector('dialog[open]')) return; // a question is waiting for its answer
  e.preventDefault();
  const [page, what] = to.split('#');
  if (location.pathname.endsWith(`/${page}`)) {
    if (what) window.dispatchEvent(new CustomEvent('starfleet:add-view', { detail: what }));
    return; // already there
  }
  location.href = to;
});
