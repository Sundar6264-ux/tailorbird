/* Flockara page script. Injected on demand, after the person presses the toolbar button, into the page
 * and its frames. Reads the form, fills what it is sure about, and shows what it did in a small panel.
 * It never presses Submit or any other button on the page, holds no credential (the background worker
 * fetches everything), and keeps its panel in a closed shadow root so the page cannot read it. */
(function () {
  'use strict';
  var VERSION = '1.0.0';
  var M = globalThis.FlockaraMatcher;
  var prev = window.__flockara;
  if (prev && prev.version === VERSION && prev.alive()) { window.__flockaraRun = prev.run; window.__flockaraOffer = prev.offer; return; }
  if (prev && prev.destroy) { try { prev.destroy(); } catch (e) {} }
  var isTop = window.top === window;

  function alive() { try { return !!(chrome.runtime && chrome.runtime.id); } catch (e) { return false; } }
  function ask(msg) {
    return new Promise(function (res) {
      if (!alive()) { res({ error: 'reloaded' }); return; }
      var done = false, t = setTimeout(function () { if (!done) { done = true; res({ error: 'unreachable' }); } }, 45000);
      try {
        chrome.runtime.sendMessage(msg, function (r) {
          if (done) return; done = true; clearTimeout(t);
          res(chrome.runtime.lastError ? { error: /context invalidated|receiving end/i.test(chrome.runtime.lastError.message || '') ? 'reloaded' : 'unreachable' } : (r || { error: 'unreachable' }));
        });
      } catch (e) { done = true; clearTimeout(t); res({ error: /invalidated/i.test(String(e)) ? 'reloaded' : 'unreachable' }); }
    });
  }
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  // ------------------------------------------------------------------ panel -----------------------------
  var host = document.createElement('div');
  host.setAttribute('data-flockara-panel', '');
  var shadow = host.attachShadow({ mode: 'closed' });
  var CSS_TEXT = [
    ':host{all:initial}',
    '.p{position:fixed;top:12px;right:12px;width:min(370px,calc(100vw - 24px));max-height:calc(100vh - 24px);overflow:auto;z-index:2147483647;',
    'background:#111828;color:#F4F6FB;font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;border:1px solid #3a4560;border-radius:14px;padding:14px;box-shadow:0 8px 30px rgba(0,0,0,.5);box-sizing:border-box}',
    '.p.left{right:auto;left:12px}.p.min{width:auto;padding:8px 12px;cursor:pointer}',
    '.bar{display:flex;align-items:center;gap:8px;justify-content:space-between;margin:0 0 6px}',
    '.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:15px}',
    '.mark{width:22px;height:22px;border-radius:6px;background:#FF7B8E;color:#1A0A10;font:italic 800 14px/22px Arial,sans-serif;text-align:center}',
    '.tools button{min-height:28px;padding:0 8px;margin:0 0 0 4px;font-size:12px}',
    'h3{margin:12px 0 4px;font-size:12px;color:#aab3c8;text-transform:uppercase;letter-spacing:.05em}',
    'p{margin:4px 0}ul{margin:4px 0;padding-left:18px}li{margin:2px 0}',
    'button,a.btn{font:inherit;min-height:36px;padding:0 12px;margin:4px 6px 4px 0;border-radius:10px;border:1px solid #5a6688;background:#1b2338;color:#F4F6FB;cursor:pointer;display:inline-flex;align-items:center;text-decoration:none}',
    'button.primary,a.btn.primary{background:#FF6F86;border-color:#FF6F86;color:#1A0A10;font-weight:700}',
    'button:focus-visible,a:focus-visible{outline:2px solid #FFB3BF;outline-offset:2px}',
    '.muted{color:#aab3c8;font-size:12px}.bad{color:#FF9E9E}.ok{color:#7BEBC0}.warn{color:#F0C987}',
    'a{color:#FF9EAE}'
  ].join('');
  try { var sheet = new CSSStyleSheet(); sheet.replaceSync(CSS_TEXT); shadow.adoptedStyleSheets = [sheet]; }
  catch (e) { var st = document.createElement('style'); st.textContent = CSS_TEXT; shadow.appendChild(st); }
  var panel = document.createElement('section');
  panel.className = 'p';
  panel.setAttribute('role', 'region');
  panel.setAttribute('aria-label', 'Flockara apply assistant');
  shadow.appendChild(panel);
  var minimized = false, onLeft = false;

  function el(tag, text, cls) { var n = document.createElement(tag); if (text) n.textContent = text; if (cls) n.className = cls; return n; }
  // Panel buttons act only on a real press by the person, never on a click a page script fakes.
  function button(text, fn, primary) {
    var b = el('button', text, primary ? 'primary' : ''); b.type = 'button';
    b.addEventListener('click', function (e) { if (!e.isTrusted) return; e.stopPropagation(); fn(e); });
    return b;
  }
  function mount() { if (!host.isConnected) (document.body || document.documentElement).appendChild(host); }
  function brandBar() {
    var bar = el('div', '', 'bar'), b = el('div', '', 'brand'); b.appendChild(el('span', 'F', 'mark')); b.appendChild(el('span', 'Flockara'));
    var tools = el('div', '', 'tools');
    tools.appendChild(button(onLeft ? 'Move right' : 'Move left', function () { onLeft = !onLeft; panel.classList.toggle('left', onLeft); last && view(last); }));
    tools.appendChild(button('Minimize', function () { setMin(true); }));
    tools.appendChild(button('Close', destroy));
    bar.appendChild(b); bar.appendChild(tools); return bar;
  }
  var last = null;
  function view(parts) {
    last = parts; mount(); panel.textContent = '';
    if (minimized) { panel.appendChild(el('span', 'Flockara (open)')); return; }
    panel.appendChild(brandBar());
    parts.forEach(function (p) { if (p) panel.appendChild(p); });
  }
  function setMin(v) { minimized = v; panel.classList.toggle('min', v); view(last || []); }
  panel.addEventListener('click', function (e) { if (minimized && e.isTrusted) setMin(false); });
  panel.addEventListener('keydown', function (e) { if (e.key === 'Escape') setMin(true); });
  function status(text, cls) { var p = el('p', text, cls); p.setAttribute('role', 'status'); p.setAttribute('aria-live', 'polite'); return p; }
  function flockaraLink(text, path) {
    return button(text, function () { ask({ type: 'flockara.open', path: path }); });
  }

  var MESSAGES = {
    expired: 'This session ended. Go back to Flockara and press Continue on the employer site again.',
    access_changed: 'Your Flockara access changed. Nothing was filled.',
    not_ready: 'This application is not ready yet. Review it in Flockara first.',
    unreachable: 'Could not reach Flockara. Check your connection and press the button again.',
    reloaded: 'Flockara was just updated or restarted. Reload this page, then press the Flockara button again.',
    disabled: 'Flockara has paused the assistant for now. Use the application package page in Flockara instead.',
    rate_limited: 'Too many requests in a short time. Wait a minute and try again.',
    host_add_failed: 'This page could not be added to the application. Nothing was filled.'
  };
  function errorView(code, extra) {
    var parts = [status(MESSAGES[code] || extra || 'Something went wrong. Nothing was filled.', 'bad')];
    if (code !== 'reloaded') parts.push(flockaraLink('Open Flockara', '/workspace/applications'));
    view(parts);
  }

  // ------------------------------------------------------------------ helpers ---------------------------
  function highlight(node, conf) {
    try { node.style.outline = conf === 'high' ? '2px solid #5FE0AE' : '2px dashed #F0C987'; node.style.outlineOffset = '2px'; } catch (e) {}
    node.setAttribute('data-flockara-filled', conf);
  }
  function mark(node, color) { try { node.style.outline = '2px dotted ' + color; node.style.outlineOffset = '2px'; } catch (e) {} }
  function b64ToFile(b64, name) {
    var bin = atob(b64), bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return new File([bytes], name, { type: 'application/pdf', lastModified: Date.now() });
  }
  function nameParts(full) { var p = String(full || '').trim().split(/\s+/); return { first: p[0] || '', last: p.length > 1 ? p.slice(1).join(' ') : '' }; }
  function label(pkg, key) {
    var it = pkg.items.filter(function (i) { return i.key === key; })[0];
    var t = it ? it.label : key.replace(/_/g, ' ');
    return t.charAt(0).toUpperCase() + t.slice(1);
  }

  async function attachResume(questions, pkg, R, links) {
    if (!pkg.resume) return 'skipped';
    var target = M.fileTarget(questions, R);
    var r = await ask({ type: 'flockara.resume' });
    if (r.error || !r.base64) return 'not_found';
    var file = b64ToFile(r.base64, r.filename || pkg.resume.filename || 'resume.pdf');
    var a = document.createElement('a');   // a real link the person presses themselves
    a.href = URL.createObjectURL(file); a.download = file.name; a.rel = 'noopener'; a.textContent = 'Download resume (' + file.name + ')';
    links.push(a);
    if (!target) return 'not_found';
    if (target.el.files && target.el.files.length) return 'has_value';
    try {
      var dt = new DataTransfer(); dt.items.add(file);
      target.el.files = dt.files;
      target.el.dispatchEvent(new Event('input', { bubbles: true })); target.el.dispatchEvent(new Event('change', { bubbles: true }));
      if (target.el.files && target.el.files.length === 1) { highlight(target.el.closest('[class*=upload i],[class*=file i],div') || target.el, 'high'); return 'attached'; }
    } catch (e) { /* fall through to the download link */ }
    mark(target.el.parentElement || target.el, '#FF6F86');
    return 'blocked';
  }

  // ------------------------------------------------------------------ run --------------------------------
  var state = { R: null, pkg: null, values: null, kinds: null, done: new WeakSet(), observer: null, learned: {} };

  async function setup() {
    var cfg = await ask({ type: 'flockara.config' });
    if (cfg.error) return cfg;
    var R = M.compile(cfg.rules) || M.compile(cfg.bundled);
    if (!R) return { error: 'unreachable' };
    if (cfg.disabled) return { error: 'disabled' };
    state.R = R; state.messages = cfg.messages || {};
    return { ok: true, profileLinked: !!cfg.profile_linked };
  }

  // Any form control here, including inside open shadow roots (web component forms).
  function hasForm() {
    var sel = 'input:not([type=hidden]),textarea,select,[role=combobox]';
    if (document.querySelector(sel)) return true;
    var all = document.querySelectorAll('*');
    for (var i = 0; i < all.length; i++) if (all[i].shadowRoot && all[i].shadowRoot.querySelector(sel)) return true;
    return false;
  }

  async function run() {
    if (!isTop && !hasForm()) return;                 // a frame with no form stays quiet
    minimized = false; panel.classList.remove('min');
    view([status('Reading this page...')]);
    var s = await setup();
    if (s.error) { errorView(s.error); return; }
    var pkg = await ask({ type: 'flockara.pkg' });
    if (pkg.error === 'host_not_allowed') { return hostView(pkg); }
    if (pkg.error === 'no_session') { return notConnectedView(s.profileLinked); }
    if (pkg.error) { errorView(pkg.error); return; }
    state.pkg = pkg;
    // A top page whose only fields are cookie or consent boxes, with the form in a frame (iCIMS, 2026-09-30:
    // "Send this page's questions" sent 30 cookie checkboxes and none of the form): treat it as an embedded form.
    if (isTop && (!hasForm() || (document.querySelector('iframe[src]') && !M.collect(document, state.R).some(function (q) { return q.kind !== 'skipped'; })))) return framesView();
    await fillAll(false);
  }

  function buildValues(pkg, R) {
    var values = {}, kinds = {};
    pkg.items.forEach(function (i) { if (!(i.key in values) && i.value !== '' && i.value != null) { values[i.key] = i.value; kinds[i.key] = i.kind; } });
    Object.keys(R.keys).forEach(function (k) {
      var d = R.keys[k].derived;
      if (d && !values[k] && values[d.from]) { var n = nameParts(values[d.from]); if (n[d.part]) { values[k] = n[d.part]; kinds[k] = kinds[d.from]; } }
    });
    // Answers built from saved ones ("Location" from city and state). It takes the least shareable kind of
    // its parts, so a part kept for review never ends up filled through a composed answer.
    var rank = { stable: 0, role: 1, review: 2 };
    Object.keys(R.keys).forEach(function (k) {
      var t = R.keys[k].compose; if (values[k] || !t || !t.length) return;
      var v = M.compose(t, values); if (!v) return;
      var parts = (t.join(' ').match(/\{([a-z0-9_]+)\}/g) || []).map(function (x) { return x.slice(1, -1); }).filter(function (p) { return values[p] && v.indexOf(String(values[p]).trim()) !== -1; });
      var kind = parts.map(function (p) { return kinds[p]; }).sort(function (a, b) { return (rank[b] || 0) - (rank[a] || 0); })[0];
      if (kind) { values[k] = v; kinds[k] = kind; }
    });
    return { values: values, kinds: kinds };
  }

  function serverFieldAssignments(questions, fields) {
    var assigned = [], used = new Set();
    function matchesId(q, id) {
      var wanted = String(id || '').trim().toLowerCase();
      if (!wanted || wanted.length > 100) return false;
      var escaped = wanted.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      var boundary = new RegExp('(^|[^a-z0-9])' + escaped + '([^a-z0-9]|$)', 'i');
      var el = q.el, names = [el && el.id, el && el.name].filter(Boolean).map(function (x) { return String(x).toLowerCase(); });
      return names.some(function (x) { return x === wanted || boundary.test(x); });
    }
    (Array.isArray(fields) ? fields : []).slice(0, 200).forEach(function (f) {
      if (!f || typeof f.id !== 'string' || !f.id || f.value == null || f.value === '' || !f.key) return;
      var expected = M.clean(f.label || '');
      var hits = questions.filter(function (q) {
        return q.kind !== 'skipped' && q.kind !== 'file' && matchesId(q, f.id) && expected && M.clean(q.label || '') === expected;
      });
      if (hits.length !== 1 || used.has(hits[0].el)) return;
      used.add(hits[0].el);
      assigned.push({ field: hits[0], key: f.key, value: f.value, answer: f.answer || 'text', confidence: 'high', server: true });
    });
    return { assigned: assigned, used: used };
  }

  async function fillAll(onlyNew) {
    var R = state.R, pkg = state.pkg;
    var vk = buildValues(pkg, R); state.values = vk.values; state.kinds = vk.kinds;
    var keys = Object.keys(R.keys).filter(function (k) { return state.values[k] != null && state.values[k] !== ''; });
    state.learned = {}; (pkg.learned || []).forEach(function (l) { state.learned[l.question_hash] = l.answer_key; });
    var links = [], resume = 'skipped';
    if (!onlyNew) {
      view([status('Attaching your resume...')]);
      resume = await attachResume(M.collect(document, R), pkg, R, links);
      if (resume === 'attached') await wait(1200);     // many forms read the resume and fill fields from it
    }
    view([status('Filling what Flockara is sure about...')]);
    var questions = M.collect(document, R).filter(function (q) { return !onlyNew || !state.done.has(q.el); });
    var server = serverFieldAssignments(questions, pkg.server_fields);
    var normalQuestions = questions.filter(function (q) { return !server.used.has(q.el); });
    var res = M.match(normalQuestions, keys, R, state.learned);
    var assignments = server.assigned.concat(res.assigned);
    var filled = [], check = [], had = [], suggest = [], reportFilled = [];
    for (var i = 0; i < assignments.length; i++) {
      var a = assignments[i];
      state.done.add(a.field.el);
      var value = a.server ? a.value : state.values[a.key];
      var kind = a.server ? 'field' : state.kinds[a.key];
      if ((pkg.fill_kinds || []).indexOf(kind) === -1) { suggest.push(a); continue; }
      var out = 'unsupported';
      try { out = await M.fill(a.field, value, a.key, R, a.server ? a.answer : undefined, state.values); } catch (e) { out = 'unsupported'; }
      if (out === 'filled' || out === 'filled_partial') {
        var conf = out === 'filled_partial' ? 'medium' : a.confidence;
        highlight(a.field.kind === 'radio' ? (a.field.el.closest('fieldset,[role=radiogroup],div') || a.field.el) : a.field.el, conf);
        filled.push({ key: a.key, confidence: conf }); reportFilled.push({ key: a.key, confidence: conf });
      } else if (out === 'has_value') had.push(a);
      else if (out === 'left_unchecked') filled.push({ key: a.key, confidence: 'high', note: 'left unchecked, your answer is no' });
      else { check.push({ key: a.key, field: a.field, why: out === 'no_option' ? 'None of the choices matched your answer exactly.' : out === 'too_long' ? 'Your answer is longer than this field allows.' : 'Fill this one yourself.' }); mark(a.field.el, '#FF9E9E'); }
    }
    res.uncertain.forEach(function (u) { state.done.add(u.field.el); check.push({ key: u.key, field: u.field, why: 'Only a weak match, so it was left empty.' }); });
    res.ambiguous.forEach(function (x) { state.done.add(x.field.el); });
    questions.forEach(function (q) { if (q.kind !== 'skipped') state.done.add(q.el); });
    var skippedCounts = {}; res.skipped.forEach(function (q) { skippedCounts[q.reason] = (skippedCounts[q.reason] || 0) + 1; });
    var matchedEls = new Set(assignments.concat(res.uncertain).map(function (x) { return x.field; }));
    var unmatched = questions.filter(function (q) { return q.kind !== 'skipped' && q.kind !== 'file' && !matchedEls.has(q); });
    // Same topic as a saved answer but worded unlike anything the rules know: offered, not filled.
    // Every topic competes, saved or not, so "home metro and visa" is not read as location just because no
    // visa answer is saved; only a topic with a saved answer is offered.
    M.related(unmatched, Object.keys(R.keys), R).filter(function (x) { return keys.indexOf(x.key) !== -1; })
      .forEach(function (x) { state.done.add(x.field.el); suggest.push({ field: x.field, key: x.key, related: true }); });
    var required = unmatched.filter(function (q) { return q.required; }).length;
    ask({ type: 'flockara.report', report: { kind: 'fill_report', filled: reportFilled, uncertain: check.map(function (c) { return c.key; }),
      unmatched: unmatched.length, resume: resume, ambiguous: res.ambiguous.length, had_value: had.length, required_left: required,
      rules_version: R.version, frame: isTop ? 'top' : 'frame', mode: pkg.mode || 'application' } });
    state.lastQuestions = questions;
    render(filled, check, had, suggest, res, skippedCounts, resume, links, required, onlyNew);
    watch();
  }

  function render(filled, check, had, suggest, res, skipped, resume, links, required, onlyNew) {
    var pkg = state.pkg, parts = [];
    parts.push(el('p', (pkg.mode === 'profile' ? 'From your Flockara profile. ' : '') + 'Filled ' + filled.length + ' field' + (filled.length === 1 ? '' : 's') + (onlyNew ? ' on this step' : '') + '.', 'ok'));
    parts.push(status('Check everything, then press the employer\'s own Submit button. Flockara never submits.'));
    if (filled.length) { parts.push(el('h3', 'Filled')); var ul = el('ul'); filled.forEach(function (f) { ul.appendChild(el('li', label(pkg, f.key) + (f.confidence === 'medium' ? ' (check this one)' : '') + (f.note ? ' (' + f.note + ')' : ''))); }); parts.push(ul); }
    if (check.length) { parts.push(el('h3', 'Check these yourself')); var u2 = el('ul'); check.forEach(function (c) { u2.appendChild(el('li', label(pkg, c.key) + ': ' + c.why)); }); parts.push(u2); }
    if (had.length) parts.push(el('p', had.length + ' field' + (had.length === 1 ? ' already had' : 's already had') + ' a value, left as it was.', 'muted'));
    if (res.ambiguous.length) {
      parts.push(el('h3', 'Which field is it?'));
      res.ambiguous.slice(0, 5).forEach(function (a) {
        var key = a.keys[0], alts = a.alternatives || [a.field];
        if (a.keys.length > 1) { parts.push(el('p', 'A question fits more than one of your answers (' + a.keys.map(function (k) { return label(pkg, k); }).join(', ') + '). Fill it yourself.', 'muted')); return; }
        parts.push(el('p', 'More than one field could be "' + label(pkg, key) + '". Pick the right one:'));
        alts.slice(0, 4).forEach(function (f, i) {
          parts.push(button('Show ' + (i + 1) + (f.label ? ': ' + f.label.slice(0, 28) : ''), function () { f.el.scrollIntoView({ block: 'center' }); mark(f.el, '#FF6F86'); }));
          parts.push(button('Use ' + (i + 1), async function () {
            var out = await M.fill(f, state.values[key], key, state.R, undefined, state.values);
            if (out === 'filled' || out === 'filled_partial') { highlight(f.el, 'high'); if (f.label) ask({ type: 'flockara.report', report: { kind: 'mapping_saved', mapping: { question_hash: M.hash16(f.label), key: key } } }); }
          }));
        });
      });
    }
    if (suggest.length) {
      parts.push(el('h3', 'Suggestions, your call'));
      suggest.forEach(function (s) {
        var it = pkg.items.filter(function (i) { return i.key === s.key; })[0] || { label: s.key, value: s.server ? s.value : state.values[s.key] };
        var value = s.server ? s.value : state.values[s.key];
        parts.push(el('p', (s.related ? '"' + s.field.label.slice(0, 80) + '" looks like your ' + label(pkg, s.key).toLowerCase() : label(pkg, s.key)) + (it.stale ? ' (saved a while ago, check it)' : '') + ': ' + value));
        if (s.related) parts.push(button('Show it', function () { s.field.el.scrollIntoView({ block: 'center' }); mark(s.field.el, '#FFD27A'); }));
        parts.push(button('Fill this field', async function () {
          var o = await M.fill(s.field, value, s.key, state.R, s.server ? s.answer : undefined, state.values);
          if (o === 'filled' || o === 'filled_partial') {
            highlight(s.field.el, 'medium');
            // Pressing it on a related question teaches this host that wording, as a "Use" press does.
            if (s.related && s.field.label) ask({ type: 'flockara.report', report: { kind: 'mapping_saved', mapping: { question_hash: M.hash16(s.field.label), key: s.key } } });
          }
        }));
      });
    }
    if (pkg.resume || resume !== 'skipped') {
      parts.push(el('h3', 'Resume'));
      parts.push(el('p', resume === 'attached' ? 'Attached to the upload field.' : resume === 'has_value' ? 'A file was already chosen, left as it was.' : resume === 'blocked' ? 'This page did not accept an automatic upload. Use Download, then choose the file yourself.' : resume === 'not_found' ? 'No resume upload field on this step.' : '', resume === 'attached' ? 'ok' : ''));
      links.forEach(function (l) { parts.push(l); });
    }
    if (required) parts.push(el('p', required + ' required question' + (required === 1 ? ' is' : 's are') + ' left for you.', 'warn'));
    var sk = Object.keys(skipped).filter(function (k) { return /sensitive|protected|password|consent/.test(k); });
    if (sk.length) parts.push(el('p', 'Never filled by Flockara: passwords, captchas, consent boxes and voluntary demographic questions. Those are yours to answer.', 'muted'));
    parts.push(button('Fill this step again', function () { fillAll(false); }, true));
    parts.push(button('Check for a confirmation', checkConfirmation));
    parts.push(button('Send this page\'s questions to Flockara', sendOutline));
    parts.push(button('Open by itself on application sites', function () { ask({ type: 'flockara.options' }); }));
    view(parts);
  }

  // Multi step forms and questions that appear after an answer: offer to fill what is new.
  function watch() {
    if (state.observer || !document.body) return;
    var timer = null;
    state.observer = new MutationObserver(function () {
      clearTimeout(timer);
      timer = setTimeout(function () {
        if (!state.R || !state.pkg) return;
        var fresh = M.collect(document, state.R).filter(function (q) { return q.kind !== 'skipped' && q.kind !== 'file' && !state.done.has(q.el); });
        if (!fresh.length) return;
        var keys = Object.keys(state.R.keys).filter(function (k) { return state.values[k] != null; });
        var hits = M.match(fresh, keys, state.R, state.learned).assigned.length;
        if (!hits) { fresh.forEach(function (q) { state.done.add(q.el); }); return; }
        var n = el('p', hits + ' new question' + (hits === 1 ? '' : 's') + ' appeared that Flockara can fill.', 'warn');
        view([n, button('Fill the new questions', function () { fillAll(true); }, true), button('Not now', function () { fresh.forEach(function (q) { state.done.add(q.el); }); setMin(true); })]);
      }, 900);
    });
    state.observer.observe(document.body, { childList: true, subtree: true });
  }

  function hostView(pkg) {
    var where = location.hostname;
    view([el('p', 'This page (' + where + ') is not linked to your ' + (pkg.employer || 'application') + ' application yet.'),
      el('p', 'Use it only if this is where that employer takes your application. Flockara will then fill it with your prepared answers.', 'muted'),
      button('Use this page for ' + (pkg.employer || 'this application'), async function () {
        view([status('Linking this page...')]);
        var r = await ask({ type: 'flockara.addHost' });
        if (r.error) { errorView(r.error === 'too_many_hosts' ? 'host_add_failed' : r.error); return; }
        run();
      }, true),
      flockaraLink('Open Flockara', '/workspace/applications')]);
  }

  function notConnectedView(profileLinked) {
    var parts = [el('p', 'No Flockara application is connected to this tab.')];
    parts.push(el('p', 'In Flockara, open the application and press Continue on the employer site. Or fill this page from your saved profile answers.', 'muted'));
    if (profileLinked) parts.push(button('Fill from my Flockara profile', async function () {
      view([status('Reading this page...')]);
      var pkg = await ask({ type: 'flockara.profile' });
      if (pkg.error) { errorView(pkg.error); return; }
      state.pkg = pkg; await fillAll(false);
    }, true));
    else parts.push(flockaraLink('Connect this browser to Flockara', '/workspace/extension'));
    parts.push(flockaraLink('Open my applications', '/workspace/applications'));
    view(parts);
  }

  function framesView() {
    var frames = Array.prototype.slice.call(document.querySelectorAll('iframe[src]')).map(function (f) { try { return new URL(f.src, location.href); } catch (e) { return null; } })
      .filter(function (u) { return u && u.protocol === 'https:' && u.hostname !== location.hostname; });
    var known = frames.filter(function (u) { return state.R.embed.some(function (r) { return r.test(u.hostname); }); });
    var pick = (known.length ? known : frames).map(function (u) { return u.hostname; }).filter(function (h, i, a) { return a.indexOf(h) === i; }).slice(0, 3);
    if (!pick.length) { view([el('p', 'No form was found on this page. Open the application form itself, then press the Flockara button again.')]); return; }
    ask({ type: 'flockara.frames', hosts: pick });
    view([el('p', 'The application form is inside an embedded frame from ' + pick[0] + '.'),
      el('p', 'Press the Flockara button in the toolbar once more. Chrome will ask to allow Flockara on that form; allowing it is needed to fill it.', 'muted')]);
  }

  async function checkConfirmation() {
    var c = M.detectConfirmation(location.hostname, document.body ? document.body.innerText : '', state.R);
    if (!c) { view([el('p', 'No confirmation on this page yet.'), button('Back', function () { fillAll(true); })]); return; }
    ask({ type: 'flockara.report', report: { kind: 'confirmation_detected', confirmation: c } });
    view([status(c.reliable ? 'The employer page shows a confirmation' + (c.confirmation_id ? ' (' + c.confirmation_id + ')' : '') + '. Go back to Flockara and confirm that you applied.' : 'This looks like a confirmation, but Flockara cannot be sure. Check the employer\'s email, then confirm in Flockara.', c.reliable ? 'ok' : 'warn'),
      flockaraLink('Open Flockara', '/workspace/applications')]);
  }

  async function sendOutline() {
    var qs = M.collect(document, state.R);
    // Details that identify the person, including names split from the legal name: scrubbed out, never sent.
    // Common answers ("Yes", a country) are left alone: they are also the employer's own choice wording,
    // which is what the capture is for.
    var PERSONAL = ['legal_name', 'preferred_name', 'first_name', 'last_name', 'email', 'phone', 'city', 'state_region', 'postal_code',
                    'linkedin', 'portfolio', 'github', 'twitter', 'current_company', 'current_title', 'current_salary', 'salary_expectation'];
    var vals = state.values || {};
    var mine = PERSONAL.map(function (k) { return vals[k]; })
      .concat(((state.pkg && state.pkg.items) || []).filter(function (i) { return PERSONAL.indexOf(i.key) !== -1; }).map(function (i) { return i.value; }));
    var r = await ask({ type: 'flockara.report', report: { kind: 'page_outline', outline: M.outline(qs, mine), page: M.pageFacts(document, mine),
                                                          rules_version: state.R.version } });
    view([status(r.error ? 'Could not send it.' : 'Sent. Only the questions and field types were sent, never your answers.', r.error ? 'bad' : 'ok'), button('Back', function () { fillAll(true); })]);
  }

  function destroy() {
    try { if (state.observer) state.observer.disconnect(); } catch (e) {}
    host.remove(); if (window.__flockara === api) window.__flockara = null;
  }

  /* Shown by autostart.js on application sites when the person turned that on. Only an offer: nothing is read
   * from Flockara and nothing is filled until "Fill this application" is pressed (a real press, see button()).
   * Waits for the form on sites that draw it after load; a page with no real form (a job description with a
   * search box) gets nothing. */
  function looksLikeForm() {
    return document.querySelectorAll('input[type=email],input[type=tel],input[type=text]:not([role=search]),input:not([type]),textarea,select,[role=combobox]').length >= 3;
  }
  var offered = false;
  function offer() {
    if (offered || host.isConnected) return;
    function show() {
      if (offered || host.isConnected) return; offered = true;
      view([el('p', 'Flockara can fill this application.'), button('Fill this application', function () { run(); }, true),
            button('Not now', function () { setMin(true); })]);
    }
    if (looksLikeForm()) return show();
    var mo = new MutationObserver(function () { if (looksLikeForm()) { mo.disconnect(); show(); } });
    mo.observe(document.documentElement, { childList: true, subtree: true });
    setTimeout(function () { mo.disconnect(); }, 60000);
  }

  var api = { version: VERSION, alive: alive, run: run, destroy: destroy, offer: offer };
  window.__flockara = api;
  window.__flockaraRun = run;
  window.__flockaraOffer = offer;
})();
