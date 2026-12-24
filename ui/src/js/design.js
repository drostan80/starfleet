/* Design switcher: six dark designs, Slab by default (user 2026-12-23: all kept, with the switcher).
 *
 * A classic script in <head>, not a module: the design must be set before the first paint.
 * <html data-design="…"> selects css/designs/<id>.css; no attribute = Midnight, the original look
 * (main.css alone).
 * Which one: this device's own choice (the switcher, localStorage) if it has one, else the default
 * design (Settings page, kept on the server for every device; cached here so the first paint has it).
 * Picking the default in the switcher = following the default again. `?design=glass` works like the switcher.
 * To drop a design: delete its line here and its CSS file. */
(function () {
  var V = '10';
  var KEY = 'starfleet_design';             // this device's own choice; absent = follow the default
  var DEFAULT_KEY = 'starfleet_design_default'; // cached copy of the server's default
  var DESIGNS = [
    { id: 'slab', name: 'Slab', note: 'Neo-brutalist blocks', sw: ['#1e1c19', '#ffe066', '#66e8c0'],
      fonts: 'family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;700;800' },
    { id: 'midnight', name: 'Midnight', note: 'The original look', sw: ['#0d0f14', '#1b2030', '#5b8cff'] },
    { id: 'glass', name: 'Glass', note: 'Frosted panes over colour', sw: ['#1a1840', '#7a6cf0', '#5fd0e6'],
      fonts: 'family=Manrope:wght@400;500;600;700;800&family=Geist+Mono:wght@400;500;600' },
    { id: 'modern', name: 'Modern', note: 'Sidebar, indigo, posters', sw: ['#111827', '#374151', '#6366f1'],
      fonts: 'family=Inter:wght@400;500;600;700;800' },
    { id: 'lcars', name: 'LCARS', note: 'Starfleet console', sw: ['#000000', '#ff9c5b', '#cc99cc'],
      fonts: 'family=Antonio:wght@400;500;600;700&family=Barlow:wght@400;500;600' },
    { id: 'cinema', name: 'Cinema', note: 'Black, posters only', sw: ['#000000', '#1a1a1a', '#f4f4f4'],
      fonts: 'family=Big+Shoulders+Display:wght@600;700;800;900&family=Barlow:wght@400;500;600&family=Barlow+Condensed:wght@500;600;700' }
  ];
  var RENAMED = { current: 'midnight', seer: 'modern' }; // names used during the trial
  var root = document.documentElement;
  var byId = function (id) { return DESIGNS.filter(function (d) { return d.id === id; })[0]; };

  function hrefs(d) {
    var out = ['css/designs/shared.css?v=' + V];
    if (d.id !== 'midnight') out.push('css/designs/' + d.id + '.css?v=' + V);
    if (d.fonts) out.push('https://fonts.googleapis.com/css2?' + d.fonts + '&display=swap');
    return out;
  }
  function setAttrs(d) {
    root.setAttribute('data-theme', 'dark'); // every design is dark, whatever the system prefers
    if (d.id === 'midnight') root.removeAttribute('data-design');
    else root.setAttribute('data-design', d.id);
  }

  function read(key) {
    try { var v = localStorage.getItem(key); return byId(RENAMED[v] || v); } catch (e) { return undefined; }
  }
  function write(key, d) { // d null = forget
    try { if (d) localStorage.setItem(key, d.id); else localStorage.removeItem(key); } catch (e) { /* this page only */ }
  }
  var def = read(DEFAULT_KEY) || DESIGNS[0];
  var own = byId(new URLSearchParams(location.search).get('design')) || read(KEY);
  function choose(d) { own = d === def ? null : d; write(KEY, own); }
  if (own) choose(own);
  var now = own || def;
  setAttrs(now);
  // document.write keeps these stylesheets render-blocking (no flash of the old look)
  document.write(hrefs(now).map(function (h) {
    return '<link rel="stylesheet" href="' + h.replace(/&/g, '&amp;') + '">';
  }).join(''));

  /** Switch without a reload: load the design's CSS, then turn it on. */
  function use(d) {
    now = d;
    var missing = hrefs(d).filter(function (h) { return !document.querySelector('link[href="' + h + '"]'); });
    var left = missing.length;
    var done = function () { if (--left <= 0 && now === d) { setAttrs(d); paint(); } };
    if (!left) { left = 1; done(); return; }
    missing.forEach(function (h) {
      var l = document.createElement('link');
      l.rel = 'stylesheet';
      l.href = h;
      l.onload = l.onerror = done;
      document.head.appendChild(l);
    });
  }

  function setDef(d) { def = d; write(DEFAULT_KEY, d); }

  /** Read the default from the server; a device without its own choice follows it at once. */
  function sync() {
    return fetch('/auth/settings').then(function (r) { return r.ok ? r.json() : null; }).then(function (s) {
      if (!s) return; // not signed in
      var d = byId(s.default_design) || DESIGNS[0];
      if (d === def) return;
      setDef(d);
      if (own) choose(own);
      if (!own && now !== d) use(d); else paint();
    }).catch(function () { /* offline: the cached default */ });
  }
  window.starfleetDesign = { sync: sync }; // login.html: have the default before the first page

  /** Settings page: save the default for every device, and use it here too. */
  function saveDefault(d, msg) {
    msg.textContent = '';
    fetch('/auth/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ default_design: d.id })
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      setDef(d);
      choose(d);
      use(d);
      msg.textContent = '✓ ' + d.name + ' is now your default';
    }).catch(function () { msg.textContent = 'Could not save the default design.'; });
  }

  var btn, panel, defaults, device;
  function options(box, pick) {
    box.setAttribute('role', 'radiogroup');
    DESIGNS.forEach(function (d) {
      var o = document.createElement('button');
      o.type = 'button';
      o.className = 'dz-opt';
      o.dataset.id = d.id;
      o.setAttribute('role', 'radio');
      o.innerHTML = '<span class="dz-sw">' + d.sw.map(function (c) {
        return '<i style="background:' + c + '"></i>';
      }).join('') + '</span><span><b>' + d.name + '</b><small>' + d.note + '</small></span>' +
        '<em class="dz-tag">Default</em>';
      o.addEventListener('click', function () { pick(d); });
      box.appendChild(o);
    });
  }
  function mark(box, d) {
    if (box) box.querySelectorAll('.dz-opt').forEach(function (o) {
      o.setAttribute('aria-checked', String(o.dataset.id === d.id));
      o.querySelector('.dz-tag').hidden = o.dataset.id !== def.id;
    });
  }
  function paint() {
    if (!btn) return; // before the page is built; build() paints
    btn.querySelector('.dz-name').textContent = now.name;
    mark(panel, now);
    mark(device, now);
    mark(defaults, def);
  }
  function open(on) {
    panel.hidden = !on;
    btn.setAttribute('aria-expanded', String(on));
  }
  function build() {
    var wrap = document.createElement('div');
    wrap.className = 'dz';
    wrap.innerHTML =
      '<div class="dz-panel" aria-label="Design on this device" hidden></div>' +
      '<button type="button" class="dz-btn" aria-expanded="false" title="Switch design">' +
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3a9 9 0 1 0 0 18c1.4 0 2-.9 2-1.9 0-1.4-1-1.6-1-2.7 0-.8.7-1.4 1.6-1.4H17a4 4 0 0 0 4-4C21 6.6 17 3 12 3Z"/><circle cx="7.5" cy="12" r="1"/><circle cx="9.5" cy="8" r="1"/><circle cx="14" cy="7.3" r="1"/></svg>' +
      '<span class="dz-name"></span></button>';
    btn = wrap.querySelector('.dz-btn');
    panel = wrap.querySelector('.dz-panel');
    options(panel, function (d) { choose(d); use(d); });
    device = document.getElementById('device-design');
    if (device) options(device, function (d) { choose(d); use(d); });
    defaults = document.getElementById('default-design');
    if (defaults) {
      var msg = document.getElementById('default-design-msg');
      options(defaults, function (d) { saveDefault(d, msg); });
    }
    btn.addEventListener('click', function () { open(panel.hidden); });
    document.addEventListener('click', function (e) { if (!wrap.contains(e.target)) open(false); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') open(false); });
    document.body.appendChild(wrap);
    paint();
    if (!/login\.html$/.test(location.pathname)) sync();
  }
  if (document.body) build();
  else document.addEventListener('DOMContentLoaded', build, { once: true });
})();
