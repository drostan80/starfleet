/**
 * Starfleet's own question window, in place of the browser's confirm() and prompt().
 *
 *   if (!await ask('Remove the link?', { yes: 'Remove' })) return;
 *   const n = await askFor('Which season?', { label: 'Season', yes: 'Move it' });   // null = cancelled
 *
 * Enter answers yes, Escape no. Text is never read as HTML.
 */

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

function open(text, { title = '', yes = 'OK', other = '', no = 'Cancel', danger = false, fields = [] } = {}) {
  return new Promise((resolve) => {
    const dlg = el('dialog', 'rm-dialog sf-dialog'), form = el('form');
    form.method = 'dialog';
    if (title) { const h = el('h2', '', title); h.id = 'sf-dialog-title'; form.append(h); dlg.setAttribute('aria-labelledby', h.id); }
    for (const line of String(text).split(/\n+/)) if (line.trim()) form.append(el('p', '', line));
    const inputs = fields.map((f) => {
      const label = el('label', 'sf-dialog-field'), input = el('input');
      Object.assign(input, { type: 'text', autocomplete: 'off' }, f.input);
      label.append(el('span', '', f.label), input); form.append(label);
      return input;
    });
    const row = el('div', 'sf-dialog-row'), ok = el('button', danger ? 'rm-go' : 'btn-primary', yes), cancel = el('button', 'btn-secondary', no);
    ok.type = 'submit'; ok.value = 'yes'; cancel.type = 'button';
    cancel.addEventListener('click', () => dlg.close());
    row.append(ok);
    if (other) { const b = el('button', 'btn-secondary', other); b.type = 'button'; b.addEventListener('click', () => dlg.close('other')); row.append(b); }
    row.append(cancel); form.append(row); dlg.append(form); document.body.append(dlg);
    dlg.addEventListener('click', (e) => { e.stopPropagation(); if (e.target === dlg) dlg.close(); });
    dlg.addEventListener('keydown', (e) => e.stopPropagation()); // the page's own keys rest meanwhile
    dlg.addEventListener('close', () => { dlg.remove(); resolve(dlg.returnValue === 'other' ? 'other' : dlg.returnValue === 'yes' ? inputs.map((i) => i.value.trim()) : null); });
    dlg.showModal();
    (inputs[0] ?? ok).focus(); inputs[0]?.select();
  });
}

export const ask = async (text, opts) => (await open(text, opts)) !== null;
/** Two answers and Cancel: 'yes', 'other', or null. */
export const askWhich = async (text, opts) => { const r = await open(text, opts); return r === 'other' ? r : r && 'yes'; };
export const askFor = async (text, { label = '', value = '', ...opts } = {}) =>
  (await open(text, { ...opts, fields: [{ label, input: { value } }] }))?.[0] ?? null;
/** Several fields at once: [{label, input: {type, value, min…}}] → their values, or null. */
export const askFields = (text, fields, opts) => open(text, { ...opts, fields });
