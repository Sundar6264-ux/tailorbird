/* Flockara form engine. Finds the questions on an application page, matches them to the person's
 * reviewed answers, and fills the ones it is sure about. Works on any site: it reads the web's own
 * standards (label, aria-labelledby, fieldset, role=combobox/radiogroup/listbox/option, autocomplete)
 * rather than a list of job boards. What it knows about wording lives in rules.json (data only), which
 * flockara.com can update without a new extension version.
 *
 * Safety, enforced here and by tests/test_assist.py:
 *   * never submits, never presses a button, link or anything that is not part of the field being filled
 *     (activate() is the only function that dispatches pointer events, and it refuses anything else);
 *   * never touches passwords, captchas, payment, hidden or honeypot fields, consent boxes, or sensitive
 *     (demographic, disability, veteran, criminal history) questions;
 *   * never overwrites a value that is already there, never guesses between two equally good fits. */
(function (root) {
  'use strict';
  var VERSION = '1.0.5';

  // ---------------------------------------------------------------- text ----------------------------------
  function normalize(t) {
    return String(t == null ? '' : t).toLowerCase().replace(/[\u2018\u2019]/g, "'").replace(/[\u201c\u201d]/g, '"')
      .replace(/[\u2010-\u2015]/g, '-').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
  }
  // Question text as the rules see it: lower case, required/optional markers gone, and a label that a
  // page rendered twice (label[for] plus aria-labelledby, a common React pattern) collapsed to once.
  function clean(t) {
    var s = normalize(t).replace(/[*\u2731\u2217\u2022]+/g, ' ').replace(/\((required|optional)\)/g, ' ')
      .replace(/\s+(required|optional)$/, '').replace(/[:?]+\s*$/, '').replace(/\s+/g, ' ').trim();
    var m = /^(.{2,}?)\s+\1$/.exec(s); if (m) s = m[1];
    return s.slice(0, 400);
  }
  // 64 bit FNV-1a as 16 hex characters: identifies a question pattern without storing its text.
  function hash16(text) {
    var s = clean(text), h1 = 0x811c9dc5, h2 = 0x01000193 ^ 0x9e3779b9;
    for (var i = 0; i < s.length; i++) {
      var c = s.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
      h2 = Math.imul(h2 ^ c, 0x85ebca6b) >>> 0;
    }
    return ('00000000' + h1.toString(16)).slice(-8) + ('00000000' + h2.toString(16)).slice(-8);
  }

  // ---------------------------------------------------------------- rules ---------------------------------
  var KINDS = ['text', 'email', 'tel', 'url', 'number', 'date', 'textarea', 'select', 'combobox', 'radio', 'checkbox'];
  var ANSWERS = ['text', 'url', 'phone', 'yesno', 'yesno_or_text', 'country', 'number_or_text', 'date_or_text', 'long'];

  function rx(list, out) {
    (Array.isArray(list) ? list : []).slice(0, 60).forEach(function (p) {
      if (typeof p !== 'string' || !p || p.length > 300) return;
      try { out.push(new RegExp(p, 'i')); } catch (e) { /* a bad pattern is dropped, never fatal */ }
    });
    return out;
  }
  function strs(list, max) { return (Array.isArray(list) ? list : []).filter(function (s) { return typeof s === 'string' && s.length <= (max || 200); }).slice(0, 200); }

  /* Validate and compile rules. Anything malformed is dropped piece by piece; a rules object that is not
   * usable at all returns null so the caller falls back to the rules shipped with the extension. */
  // Content words of a question, roughly stemmed, for finding a saved answer on the same topic.
  var STOP = /^(a|an|the|you|your|yours|are|is|was|were|do|does|did|have|has|had|be|been|of|to|in|on|at|for|with|or|and|any|this|that|these|what|which|who|how|when|why|please|if|we|our|us|it|its|as|by|from|will|would|can|could|should|may|currently|provide|enter|list|tell|describe|me|my|yes|no|not|here|there|than|more|about|also|other|such|own)$/;
  function stem(w) { return w.length > 4 ? w.replace(/(ies)$/, 'y').replace(/(ing|ed|es|s)$/, '') : w; }
  function termsOf(t) { return normalize(t).split(/[^a-z0-9'-]+/).filter(Boolean).map(stem); }
  function words(t) { return termsOf(t).filter(function (w) { return w.length > 1 && !STOP.test(w); }); }

  /* An answer built from saved ones: "{city}, {state_region}" for a "Location" question. The first template
   * whose parts are all saved wins; nothing is built from a part that is missing. */
  function compose(templates, values) {
    for (var i = 0; i < (templates || []).length; i++) {
      var ok = true, out = templates[i].replace(/\{([a-z0-9_]+)\}/g, function (m, k) { var v = values[k]; if (v == null || v === '' || typeof v === 'object') ok = false; return ok ? String(v).trim() : ''; });
      if (ok && out.trim()) return out.trim();
    }
    return null;
  }

  /* A question no rule matched, but on the same topic as one saved answer ("Where do you call home?" and
   * your location). Offered as a suggestion the person presses, never filled on its own. A question that
   * touches two saved answers equally is left alone. */
  function related(questions, keys, R) {
    var out = [];
    questions.forEach(function (q) {
      if (!q.label || q.kind === 'skipped' || q.kind === 'file' || q.label.length > 200) return;
      // Topic phrases match the question's own word order with its small words kept: "in person" is not "person".
      var qw = words(q.label), qs = ' ' + termsOf(q.label).join(' ') + ' ';
      if (!qw.length) return;
      var scored = keys.map(function (k) {
        var r = R.keys[k]; if (!r || !r.topic.length) return { key: k, score: 0 };
        if (r.kinds.indexOf(q.kind) === -1 && r.kinds.indexOf(KIND_CLASS[q.kind]) === -1) return { key: k, score: 0 };
        if (any(r.not, q.label)) return { key: k, score: 0 };
        var hits = r.topic.filter(function (t) { return qs.indexOf(' ' + t + ' ') !== -1; });
        return { key: k, score: hits.length };
      }).filter(function (x) { return x.score; }).sort(function (a, b) { return b.score - a.score; });
      if (!scored.length) return;
      // one topic word is enough in a short question ("Home base?"), a long one needs two
      var need = qw.length <= 4 ? 1 : 2;
      // A composed answer outranks its own parts ("home city" is the location, not a contest with city).
      var top = R.keys[scored[0].key], parts = (top.compose.join(' ').match(/\{([a-z0-9_]+)\}/g) || []).map(function (x) { return x.slice(1, -1); })
        .filter(function (p, i, a) { return a.indexOf(p) === i; });
      // Two topics in one question ("your home metro and visa situation"): not ours to guess. A composed
      // answer's own parts do not count as a second topic.
      var others = scored.filter(function (x, i) { return i > 0 && parts.indexOf(x.key) === -1; });
      if (others.length && others[0].score * 2 >= scored[0].score) return;
      if (parts.length) {
        // ...unless the question names exactly one of those parts ("the state I reside in" is the state),
        // counted on topic words alone: "city & state" names two parts even where a rule would exclude one.
        var named = parts.filter(function (p) { var pr = R.keys[p]; return pr && pr.topic.some(function (t) { return qs.indexOf(' ' + t + ' ') !== -1; }); })
          .map(function (p) { return scored.filter(function (x) { return x.key === p; })[0]; });
        if (named.length === 1) { if (named[0] && Math.max(named[0].score, scored[0].score) >= need) out.push({ field: q, key: named[0].key, score: named[0].score }); return; }
      }
      if (scored[0].score < need) return;
      out.push({ field: q, key: scored[0].key, score: scored[0].score });
    });
    return out;
  }

  function compile(rules) {
    if (!rules || typeof rules !== 'object' || rules.schema !== 1 || !rules.keys || typeof rules.keys !== 'object') return null;
    var keys = {};
    Object.keys(rules.keys).slice(0, 200).forEach(function (k) {
      var r = rules.keys[k]; if (!/^[a-z0-9_]{1,40}$/.test(k) || !r || typeof r !== 'object') return;
      keys[k] = {
        exact: rx(r.exact, []), label: rx(r.label, []), not: rx(r.not, []), name: rx(r.name, []),
        autocomplete: strs(r.autocomplete, 40), input_type: strs(r.input_type, 20),
        kinds: strs(r.kinds, 20).filter(function (x) { return KINDS.indexOf(x) !== -1; }),
        answer: ANSWERS.indexOf(r.answer) !== -1 ? r.answer : 'text',
        max_label: typeof r.max_label === 'number' && r.max_label > 10 ? r.max_label : 200,
        derived: r.derived && typeof r.derived.from === 'string' && /^(first|last)$/.test(r.derived.part) ? { from: r.derived.from, part: r.derived.part } : null,
        compose: strs(r.compose, 120).filter(function (t) { return /^(\{[a-z0-9_]{1,40}\}|[ ,\/-])+$/.test(t); }),
        topic: strs(r.topic, 40).map(function (t) { return termsOf(t).join(' '); }).filter(Boolean)
      };
      if (!keys[k].kinds.length) keys[k].kinds = ['text'];
    });
    var skip = rules.skip || {};
    var aliases = {};
    Object.keys(rules.country_aliases || {}).slice(0, 300).forEach(function (c) { aliases[normalize(c)] = strs(rules.country_aliases[c], 80).map(normalize); });
    // State and province names and their short forms, both ways: "california" <-> "ca".
    var regions = {};
    Object.keys(rules.region_aliases || {}).slice(0, 300).forEach(function (n) {
      var nn = normalize(n), ab = strs(rules.region_aliases[n], 20).map(normalize);
      regions[nn] = (regions[nn] || []).concat(ab); ab.forEach(function (a) { regions[a] = (regions[a] || []).concat([nn]); });
    });
    var containers = strs(skip.containers, 120).filter(function (sel) { try { document.createDocumentFragment().querySelector(sel); return true; } catch (e) { return false; } });
    var qc = strs(rules.question_containers, 120).filter(function (sel) { try { document.createDocumentFragment().querySelector(sel); return true; } catch (e) { return false; } });
    var confirm = (Array.isArray(rules.confirm) ? rules.confirm : []).slice(0, 50).map(function (c) {
      try { return { provider: String(c.provider || '').slice(0, 30), host: new RegExp(c.host, 'i'), text: new RegExp(c.text, 'i') }; } catch (e) { return null; }
    }).filter(Boolean);
    return {
      version: String(rules.version || '').slice(0, 40), keys: keys,
      yes: strs(rules.yes, 40).map(normalize), no: strs(rules.no, 40).map(normalize), aliases: aliases, regions: regions,
      sensitive: rx(skip.sensitive, []), attributes: rx(skip.attributes, []), honeypot: rx(skip.honeypot_labels, []), containers: containers,
      consent: rx((skip.consent_labels || []).map(function (s) { return typeof s === 'string' ? '^' + s + '|\\b' + s + '\\b' : ''; }), []),
      questionContainers: qc, resume: rx(rules.resume_labels, []), notResume: rx(rules.not_resume_labels, []),
      confirm: confirm, embed: rx(rules.embed_hosts, []), messages: rules.messages && typeof rules.messages === 'object' ? rules.messages : {}
    };
  }
  function any(list, s) { for (var i = 0; i < list.length; i++) if (list[i].test(s)) return list[i]; return null; }

  // ---------------------------------------------------------------- DOM reading ---------------------------
  var NOT_TEXT = 'script,style,noscript,template,svg,select,option,[role=listbox],[role=option],[role=menu],input,textarea,button,[data-flockara-panel]';

  function textOf(node, skip) {
    if (!node) return '';
    var out = [], n = 0;
    (function walk(x) {
      if (n > 600) return;
      if (x.nodeType === 3) { out.push(x.nodeValue); n += x.nodeValue.length; return; }
      if (x.nodeType !== 1 || (x !== node && x.matches && x.matches(NOT_TEXT)) || (skip && skip.indexOf(x) !== -1)) return;
      // A hidden message inside a label ("No location found", "Loading") is not part of the question.
      if (x !== node && x.offsetParent === null && x.ownerDocument.defaultView && x.ownerDocument.defaultView.getComputedStyle(x).display === 'none') return;
      for (var c = x.firstChild; c; c = c.nextSibling) walk(c);
    })(node);
    return out.join(' ').replace(/\s+/g, ' ').trim().slice(0, 500);
  }
  function rootOf(el) { var r = el.getRootNode ? el.getRootNode() : document; return r && r.querySelector ? r : document; }
  function byId(el, id) { var r = rootOf(el); try { return (r.getElementById ? r.getElementById(id) : r.querySelector('#' + CSS.escape(id))) || document.getElementById(id); } catch (e) { return null; } }
  var GENERIC = /^(attach|upload|browse|choose( a)? file|select( an? option)?|select\.*|search|please select|--|choose|pick one|type here|enter|none)$/;

  function ownLabel(el) {
    var parts = [];
    var lb = el.getAttribute('aria-labelledby');
    if (lb) lb.split(/\s+/).slice(0, 5).forEach(function (i) { var n = byId(el, i); if (n && n !== el) parts.push(textOf(n)); });
    if (el.id) { try { var l = rootOf(el).querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) parts.push(textOf(l)); } catch (e) {} }
    var wrap = el.closest && el.closest('label'); if (wrap) parts.push(textOf(wrap));
    var al = el.getAttribute('aria-label'); if (al) parts.push(al);
    var out = [];
    parts.map(clean).forEach(function (p) {
      if (!p || GENERIC.test(p)) return;
      for (var i = 0; i < out.length; i++) { if (out[i].indexOf(p) !== -1) return; if (p.indexOf(out[i]) !== -1) { out[i] = p; return; } }
      out.push(p);
    });
    return out.join(' ');
  }
  // The question around a control: its fieldset legend, a labelled group, or the nearest short text in a
  // question-sized container. Used when a control has no label of its own (radio groups, "Attach" buttons).
  function containerLabel(el, R, skipNodes) {
    var fs = el.closest && el.closest('fieldset'), lg = fs && fs.querySelector('legend');
    if (lg && clean(textOf(lg))) return clean(textOf(lg));
    var grp = el.closest && el.closest('[role=group],[role=radiogroup]');
    if (grp) {
      var gl = grp.getAttribute('aria-labelledby'), ga = grp.getAttribute('aria-label');
      if (gl) { var t = gl.split(/\s+/).map(function (i) { var n = byId(grp, i); return n ? textOf(n) : ''; }).join(' '); if (clean(t)) return clean(t); }
      if (ga && clean(ga)) return clean(ga);
    }
    var p = el.parentElement, hops = 0;
    while (p && hops < 6 && p !== document.body) {
      var isQ = R.questionContainers.some(function (sel) { try { return p.matches(sel); } catch (e) { return false; } });
      if (isQ || hops >= 2) {
        var t2 = clean(textOf(p, skipNodes));
        if (t2 && !GENERIC.test(t2) && t2.length <= 400) return t2;
      }
      var prev = p.previousElementSibling;
      if (prev && !prev.querySelector('input,select,textarea')) { var t3 = clean(textOf(prev)); if (t3 && t3.length <= 300 && !GENERIC.test(t3)) return t3; }
      p = p.parentElement; hops++;
    }
    return '';
  }
  function optionText(el) {
    var t = ownLabel(el);
    if (!t) { var n = el.nextSibling, s = ''; while (n && s.length < 80) { s += n.nodeType === 3 ? n.nodeValue : (n.nodeType === 1 && !n.matches('input') ? textOf(n) : ''); n = n.nextSibling; } t = clean(s); }
    return t || clean(el.value);
  }
  function visible(el) {
    if (!el.getBoundingClientRect) return true;
    var r = el.getBoundingClientRect();
    if (r.width < 1 && r.height < 1) return false;
    var cs = el.ownerDocument.defaultView.getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  }
  function shadowRoots(root, out) {
    out = out || [root];
    var all = root.querySelectorAll('*');
    for (var i = 0; i < all.length && out.length < 200; i++) if (all[i].shadowRoot) { out.push(all[i].shadowRoot); shadowRoots(all[i].shadowRoot, out); }
    return out;
  }

  // ---------------------------------------------------------------- collect ------------------------------
  /* Every question on the page, as { kind, el, label, name, ac, type, options, required }. kind is one of
   * text email tel url number date textarea select combobox radio checkbox file, or 'skipped' with a
   * reason. Radios become one question per group; a checkbox is a question only when it stands alone. */
  function collect(doc, R) {
    var out = [], radios = {}, seen = new Set();
    var ctrlSel = 'input, textarea, select, [role=combobox]:not(input), button[aria-haspopup=listbox], [aria-haspopup=listbox][role=button]';
    shadowRoots(doc).forEach(function (root) {
      root.querySelectorAll(ctrlSel).forEach(function (el) {
        if (seen.has(el)) return; seen.add(el);
        if (el.closest('[data-flockara-panel]')) return;
        if (R.containers.some(function (s) { try { return el.closest(s); } catch (e) { return false; } })) { out.push({ el: el, kind: 'skipped', reason: 'consent' }); return; }
        var tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || (tag === 'input' ? 'text' : '')).toLowerCase();
        var role = (el.getAttribute('role') || '').toLowerCase();
        if (tag === 'input' && /^(hidden|submit|button|image|reset|password|search|color|range)$/.test(type)) { out.push({ el: el, kind: 'skipped', reason: type === 'password' ? 'password' : 'type' }); return; }
        if (el.getAttribute('aria-hidden') === 'true' || el.closest('[aria-hidden=true]')) { out.push({ el: el, kind: 'skipped', reason: 'hidden' }); return; }
        if (el.disabled || el.readOnly && role !== 'combobox') { out.push({ el: el, kind: 'skipped', reason: 'disabled' }); return; }
        if (el.closest('[role=listbox],[role=dialog][aria-modal=true] [role=listbox]')) return;   // a search box inside another widget's popup
        // data-automation-id too: Workday names its bot-trap input "beecatcher" there and nowhere else (2026-10-01).
        var attrs = [el.name, el.id, typeof el.className === 'string' ? el.className : '', el.getAttribute('autocomplete'), el.getAttribute('aria-label'), el.getAttribute('placeholder'), el.getAttribute('data-automation-id')].join(' ');
        if (any(R.attributes, attrs) || el.getAttribute('autocomplete') === 'one-time-code' || /^cc-/.test(el.getAttribute('autocomplete') || '')) { out.push({ el: el, kind: 'skipped', reason: 'protected' }); return; }
        if (type === 'file') {
          var fl = ownLabel(el); if (!fl || GENERIC.test(fl) || fl.length < 3) fl = containerLabel(el, R) || fl;
          out.push({ el: el, kind: 'file', label: fl, name: normalize((el.name || '') + ' ' + (el.id || '')), accept: el.getAttribute('accept') || '' });
          return;
        }
        var invisibleOk = type === 'radio' || type === 'checkbox';
        if (!invisibleOk && !visible(el)) { out.push({ el: el, kind: 'skipped', reason: 'invisible' }); return; }
        if (type === 'radio') {
          var gk = el.name ? 'n:' + el.name : 'c:' + (containerKey(el));
          (radios[gk] = radios[gk] || []).push(el); return;
        }
        var kind = tag === 'textarea' ? 'textarea' : tag === 'select' ? 'select' : (role === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox') ? 'combobox'
          : type === 'checkbox' ? 'checkbox' : ['email', 'tel', 'url', 'number', 'date'].indexOf(type) !== -1 ? type : 'text';
        var label = ownLabel(el);
        if (!label || label.length < 2) label = containerLabel(el, R) || label;
        // A field whose own label says it is a bot trap ("This input is for robots only, do not enter if you're
        // human") is never filled: Workday's is named "website", which the portfolio rule would otherwise take.
        if (any(R.honeypot, label)) { out.push({ el: el, kind: 'skipped', reason: 'protected' }); return; }
        if (kind === 'checkbox') {
          var box = el.closest('fieldset,[role=group],ul,ol') || el.parentElement && el.parentElement.parentElement;
          var siblings = box ? box.querySelectorAll('input[type=checkbox]').length : 1;
          if (siblings > 2) { out.push({ el: el, kind: 'skipped', reason: 'choices' }); return; }
          if (any(R.consent, label)) { out.push({ el: el, kind: 'skipped', reason: 'consent' }); return; }
        }
        var q = { el: el, kind: kind, label: label, name: normalize((el.name || '') + ' ' + (el.id || '')), ph: clean(el.getAttribute('placeholder')),
                  ac: (el.getAttribute('autocomplete') || '').toLowerCase(), type: type, required: !!(el.required || el.getAttribute('aria-required') === 'true') };
        if (kind === 'select') { q.options = Array.prototype.slice.call(el.options || []).map(function (o) { return { el: o, text: clean(o.textContent), value: o.value }; }); q.multiple = !!el.multiple; }
        if (any(R.sensitive, label + ' ' + q.name)) { out.push({ el: el, kind: 'skipped', reason: 'sensitive', label: label }); return; }
        out.push(q);
      });
    });
    Object.keys(radios).forEach(function (k) {
      var group = radios[k], opts = group.map(function (r) { return { el: r, text: optionText(r), value: r.value }; });
      var labels = group.map(function (r) { var l = r.closest('label'); return l || byId(r, r.id) && rootOf(r).querySelector('label[for="' + CSS.escape(r.id) + '"]'); }).filter(Boolean);
      var label = containerLabel(group[0], R, labels.concat(group));
      var q = { el: group[0], kind: 'radio', label: label, name: normalize(group[0].name || ''), ph: '', ac: '', type: 'radio', options: opts,
                required: group.some(function (r) { return r.required; }) };
      if (any(R.sensitive, label)) { out.push({ el: group[0], kind: 'skipped', reason: 'sensitive', label: label }); return; }
      if (!group.some(visible) && !group.some(function (r) { var l = r.closest('label'); return l && visible(l); })) { out.push({ el: group[0], kind: 'skipped', reason: 'invisible' }); return; }
      out.push(q);
    });
    return out;
  }
  function containerKey(el) { var p = el.closest('fieldset,[role=radiogroup],[role=group]') || el.parentElement && el.parentElement.parentElement; if (!p) return 'x'; if (!p.__flockaraKey) p.__flockaraKey = 'k' + Math.random().toString(36).slice(2); return p.__flockaraKey; }

  // ---------------------------------------------------------------- matching -----------------------------
  var CONF = { 4: 'high', 3: 'high', 2: 'medium', 1: 'low' };
  var KIND_CLASS = { email: 'text', tel: 'text', url: 'text' };

  // 4 a correction the person saved for this question, 3 autocomplete / input type / the whole label,
  // 2 a phrase inside the label, 1 the field's name or placeholder only.
  function scoreQuestion(q, key, R, learned) {
    var r = R.keys[key]; if (!r) return 0;
    if (r.kinds.indexOf(q.kind) === -1 && r.kinds.indexOf(KIND_CLASS[q.kind]) === -1) return 0;
    if (learned && q.label && learned[hash16(q.label)] === key) return 4;
    if (q.label && any(r.not, q.label)) return 0;
    var s = 0;
    if (q.ac && r.autocomplete.indexOf(q.ac) !== -1) s = 3;
    else if (r.input_type.indexOf(q.type) !== -1) s = 3;
    else if (q.label && any(r.exact, q.label)) s = 3;
    else if (q.label && any(r.label, q.label)) s = 2;
    else if (any(r.name, q.name) || (q.ph && (any(r.exact, q.ph) || any(r.label, q.ph)))) s = 1;
    if (s >= 2 && q.label.length > r.max_label) s = 2;
    if (q.kind === 'textarea' && r.answer !== 'long' && r.answer !== 'number_or_text' && q.label.length > 60) s = Math.min(s, 1);
    return s;
  }
  function kindRank(q, key) { return key === 'phone' && q.kind === 'tel' ? 1 : 0; }

  /* Questions to answer keys. A question that fits two keys equally, or a key that fits two different
   * questions equally, is left empty and listed. The same key on several questions with the same wording
   * (a form that repeats "LinkedIn profile") fills all of them. */
  function match(questions, keys, R, learned) {
    var cands = questions.filter(function (q) { return q.kind !== 'skipped' && q.kind !== 'file'; });
    var byKey = {}, ambiguous = [], assigned = [], uncertain = [];
    cands.forEach(function (q) {
      var scored = keys.map(function (k) { return { key: k, score: scoreQuestion(q, k, R, learned) }; }).filter(function (x) { return x.score; })
        .sort(function (a, b) { return b.score - a.score; });
      if (!scored.length) return;
      var top = scored[0], tie = scored.filter(function (x) { return x.score === top.score; });
      if (tie.length > 1) {
        // first/last name and full name never compete: a split name form has no single "name" field
        tie = tie.filter(function (x) { return !(x.key === 'legal_name' && tie.some(function (y) { return y.key === 'first_name' || y.key === 'last_name'; })); });
      }
      if (tie.length > 1) { ambiguous.push({ field: q, keys: tie.map(function (x) { return x.key; }) }); return; }
      (byKey[top.key] = byKey[top.key] || []).push({ q: q, score: top.score });
    });
    Object.keys(byKey).forEach(function (k) {
      var list = byKey[k].sort(function (a, b) { return (b.score - a.score) || (kindRank(b.q, k) - kindRank(a.q, k)); });
      var best = list[0], same = list.filter(function (x) { return x.score === best.score && kindRank(x.q, k) === kindRank(best.q, k); });
      var targets = [best];
      // A yes/no answer asked twice in different words (a dropdown and a statement checkbox, say) is the same
      // fact both times: every clear match gets it. So is any answer asked twice as a choice ("do you have a
      // clearance" Yes/No, then "what level" with N/A): each still has to find its own option or is listed.
      // A typed answer still has to pick one field.
      var r = R.keys[k], choice = function (x) { return x.q.kind === 'radio' || x.q.kind === 'select' || x.q.kind === 'combobox'; };
      if (r && list.length > 1 && (/^yesno/.test(r.answer) || list.every(choice))) { targets = list.filter(function (x) { return x.score >= 2; }); same = [best]; }
      if (same.length > 1) {
        var labels = same.map(function (x) { return x.q.label; });
        if (labels.every(function (l) { return l && l === labels[0]; })) targets = same;
        else { ambiguous.push({ field: best.q, keys: [k], alternatives: same.map(function (x) { return x.q; }) }); return; }
      }
      targets.forEach(function (t) {
        var conf = CONF[t.score];
        (conf === 'low' ? uncertain : assigned).push({ field: t.q, key: k, confidence: conf });
      });
    });
    return { assigned: assigned, ambiguous: ambiguous, uncertain: uncertain,
             skipped: questions.filter(function (q) { return q.kind === 'skipped'; }) };
  }

  // ---------------------------------------------------------------- answers ------------------------------
  function yesNo(value, R) {
    if (value === true) return 'yes'; if (value === false) return 'no';
    var v = normalize(value).replace(/[.!,;:].*$/, '').trim();
    if (!v) return null;
    for (var i = 0; i < R.no.length; i++) if (v === R.no[i] || v.indexOf(R.no[i] + ' ') === 0) return 'no';
    for (var j = 0; j < R.yes.length; j++) if (v === R.yes[j] || v.indexOf(R.yes[j] + ' ') === 0) return 'yes';
    return null;
  }
  function optionPolarity(text, R) { return yesNo(text, R); }
  function countryNames(value, R) {
    var v = normalize(value), names = [v];
    Object.keys(R.aliases).forEach(function (c) { if (c === v || R.aliases[c].indexOf(v) !== -1) names = names.concat([c], R.aliases[c]); });
    return names.filter(function (x, i, a) { return x && a.indexOf(x) === i; });
  }
  function firstNumber(value) {
    var m = /(\d[\d,]*(?:\.\d+)?)\s*(k\b)?/i.exec(String(value || '')); if (!m) return null;
    var n = Number(m[1].replace(/,/g, '')); if (m[2]) n *= 1000; return isFinite(n) ? String(Math.round(n)) : null;
  }
  function isoDate(value) {
    var s = String(value || '').trim(), m;
    if ((m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s))) return s;
    if ((m = /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec(s))) return m[3] + '-' + ('0' + m[1]).slice(-2) + '-' + ('0' + m[2]).slice(-2);
    return null;
  }
  // Which option of a select / radio group / dropdown the answer means. Returns the option or null.
  // Exact wording first; then yes/no polarity; then aliases (countries); then a single containing match.
  var NONE = /^(none|n\/a|na|not applicable|no clearance|i do not have (one|a clearance))$/;
  function chooseOption(options, value, answer, R, context) {
    var opts = options.filter(function (o) { return o.text && !/^(select|choose|please select|--|- ?select ?-)/.test(o.text); });
    var want = clean(value);
    var exact = opts.filter(function (o) { return o.text === want || clean(o.value) === want; });
    if (exact.length === 1) return { option: exact[0], exact: true };
    // A state list may use short forms: "California" is the option "CA", and the other way round.
    var region = (R.regions && R.regions[want]) || [];
    if (region.length) { var rg = opts.filter(function (o) { return region.indexOf(o.text) !== -1; }); if (rg.length === 1) return { option: rg[0], exact: true }; }
    // "None" for a clearance or licence: the "N/A" option, or "No" when the question is a yes/no one.
    if (NONE.test(want)) {
      var na = opts.filter(function (o) { return NONE.test(o.text); }); if (na.length === 1) return { option: na[0], exact: true };
      if (opts.length && opts.every(function (o) { return optionPolarity(o.text, R); })) {
        var no = opts.filter(function (o) { return optionPolarity(o.text, R) === 'no'; }); if (no.length === 1) return { option: no[0], exact: true };
      }
    }
    if (/^yesno/.test(answer) || answer === 'yesno') {
      var pol = yesNo(value, R);
      if (pol) { var pm = opts.filter(function (o) { return optionPolarity(o.text, R) === pol; }); if (pm.length === 1) return { option: pm[0], exact: true }; }
    }
    if (answer === 'country') {
      var names = countryNames(value, R);
      // Option text often carries a flag, a dial code or a parenthesis: "United States +1", "Canada (CA)".
      var bare = function (t) { return t.replace(/\s*\+\s?\d[\d\s-]*$/, '').replace(/\s*\(.*\)$/, '').trim(); };
      var cm = opts.filter(function (o) { return names.indexOf(o.text) !== -1 || names.indexOf(clean(o.value)) !== -1 || names.indexOf(bare(o.text)) !== -1; });
      if (cm.length === 1) return { option: cm[0], exact: true };
      if (cm.length > 1) { var cx = cm.filter(function (o) { return o.text === names[0] || o.text === names[1]; }); if (cx.length === 1) return { option: cx[0], exact: true }; }
    }
    if (want.length >= 3) {
      var cont = opts.filter(function (o) { return o.text.indexOf(want) !== -1 || (o.text.length >= 3 && want.indexOf(o.text) !== -1); });
      if (cont.length === 1) return { option: cont[0], exact: false };
      // Several places share a name ("San Francisco, California" and "San Francisco, Cebu"): the one that
      // starts with the answer and also names the person's own state or country.
      var ctx = (context || []).map(clean).filter(function (c) { return c.length >= 2; });
      if (cont.length > 1 && ctx.length) {
        var starts = cont.filter(function (o) { return o.text.indexOf(want + ',') === 0; });
        var inCtx = starts.filter(function (o) { return o.text.split(/\s*,\s*/).slice(1).some(function (part) { return ctx.indexOf(part) !== -1; }); });
        if (inCtx.length === 1) return { option: inCtx[0], exact: false };
      }
    }
    return null;
  }
  function textValue(q, value, answer, R) {
    if (answer === 'yesno' || answer === 'yesno_or_text') { var p = yesNo(value, R); if (answer === 'yesno') return p ? (p === 'yes' ? 'Yes' : 'No') : String(value || ''); }
    if (q.kind === 'number') return firstNumber(value);
    if (q.kind === 'date') return isoDate(value);
    // A text box that shows its date format ("MM/DD/YYYY") and masks anything else gets the date in that format.
    var iso = /date/.test(answer) && isoDate(value), fmt = iso && q.el && /\b(mm\/dd\/yyyy|dd\/mm\/yyyy)\b/i.exec(q.el.getAttribute('placeholder') || '');
    if (fmt) { var y = iso.slice(0, 4), m = iso.slice(5, 7), d = iso.slice(8, 10); return /^mm/i.test(fmt[1]) ? m + '/' + d + '/' + y : d + '/' + m + '/' + y; }
    if (q.type === 'tel' || answer === 'phone') return String(value || '').trim();
    return String(value == null ? '' : value);
  }

  // ---------------------------------------------------------------- writing ------------------------------
  function fire(el, type) { el.dispatchEvent(new Event(type, { bubbles: true })); }
  function focusEvents(el, on) { try { el.dispatchEvent(new FocusEvent(on ? 'focus' : 'blur')); el.dispatchEvent(new FocusEvent(on ? 'focusin' : 'focusout', { bubbles: true })); } catch (e) {} }
  // Set a value the way a person typing would leave it, so React, Vue, Angular and plain pages all see it.
  function setValue(el, value) {
    var proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : el.tagName === 'SELECT' ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    var desc = Object.getOwnPropertyDescriptor(proto, 'value');
    focusEvents(el, true);
    if (desc && desc.set) desc.set.call(el, value); else el.value = value;
    fire(el, 'input'); fire(el, 'change');
    focusEvents(el, false);
  }
  /* The one place that presses anything. Allowed: a radio or checkbox input, an option inside a listbox, or
   * the trigger of a dropdown (role=combobox or aria-haspopup=listbox). Refused: submit buttons, links,
   * and everything else, so a page cannot be submitted or navigated by this code whatever it looks like. */
  function allowed(el) {
    if (!el || el.nodeType !== 1) return false;
    var tag = el.tagName, type = (el.getAttribute('type') || '').toLowerCase(), role = (el.getAttribute('role') || '').toLowerCase();
    if (tag === 'A' && el.hasAttribute('href')) return false;
    if (type === 'submit' || type === 'image' || type === 'reset') return false;
    if (tag === 'BUTTON' && type !== 'button' && el.form) return false;
    if (tag === 'INPUT' && (type === 'radio' || type === 'checkbox')) return true;
    if (role === 'option' || (el.closest('[role=listbox]') && !el.matches('button, a, input'))) return true;
    if (tag === 'DIV' && el.matches('.dropdown-results > .dropdown-location')) return true;   // Lever's location results
    if (role === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox' || el.getAttribute('aria-haspopup') === 'true' && role === 'combobox') return true;
    return false;
  }
  function activate(el) {
    if (!allowed(el)) return false;
    var tag = el.tagName, type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'INPUT' && (type === 'radio' || type === 'checkbox')) { el.click(); return true; }
    var opts = { bubbles: true, cancelable: true, view: el.ownerDocument.defaultView, button: 0 };
    try { el.dispatchEvent(new PointerEvent('pointerdown', opts)); } catch (e) {}
    el.dispatchEvent(new MouseEvent('mousedown', opts));
    try { el.dispatchEvent(new PointerEvent('pointerup', opts)); } catch (e) {}
    el.dispatchEvent(new MouseEvent('mouseup', opts));
    el.dispatchEvent(new MouseEvent('click', opts));
    return true;
  }
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function listboxFor(el) {
    var ids = [el.getAttribute('aria-controls'), el.getAttribute('aria-owns')].join(' ').split(/\s+/).filter(Boolean);
    for (var i = 0; i < ids.length; i++) { var n = byId(el, ids[i]); if (n) return n.matches('[role=listbox]') ? n : n.querySelector('[role=listbox]') || n; }
    var near = el.closest('div,li,section,fieldset');
    for (var up = 0; near && up < 4; up++, near = near.parentElement) { var lb = near.querySelector('[role=listbox]'); if (lb && visible(lb)) return lb; }
    var all = Array.prototype.slice.call(document.querySelectorAll('[role=listbox]')).filter(visible);
    return all.length === 1 ? all[0] : null;
  }
  async function optionsOf(el, timeout) {
    var until = Date.now() + (timeout || 2000);
    while (Date.now() < until) {
      var lb = listboxFor(el);
      if (lb) { var o = Array.prototype.slice.call(lb.querySelectorAll('[role=option]')).filter(function (x) { return x.getAttribute('aria-disabled') !== 'true'; }); if (o.length) return o; }
      await wait(100);
    }
    return [];
  }

  /* Fill one question. Returns 'filled', 'has_value', 'no_option', 'unsupported' or 'too_long'.
   * Asynchronous because a dropdown shows its options only after it is opened. */
  async function fill(q, value, key, R, answerOverride, hints) {
    var r = R.keys[key] || { answer: 'text' }, answer = answerOverride || r.answer, el = q.el;
    // A city list can hold several places of that name: the person's own state and country pick the one.
    // A composed place picked from a list ("San Francisco, California" from a search box or dropdown): search
    // and choose by its first part, the city, with the rest of the person's place as context. Typed boxes
    // keep the whole answer.
    if (r.compose && r.compose.length && hints && (q.kind === 'combobox' || q.kind === 'select' || q.kind === 'radio' || leverLocation(el))) {
      var first = String(value || '').split(',')[0].trim(); if (first) value = first;
    }
    var context = (key === 'city' || key === 'location') && hints ? [hints.state_region].concat(hints.country ? countryNames(hints.country, R) : []).filter(Boolean) : null;
    if (q.kind === 'select') {
      if (q.multiple) {
        if (Array.prototype.some.call(el.options || [], function (o) { return o.selected && o.value; })) return 'has_value';
        var wanted = Array.isArray(value) ? value : [value], selected = [];
        for (var mi = 0; mi < wanted.length; mi++) {
          var mc = chooseOption(q.options, wanted[mi], answer, R);
          if (!mc || selected.indexOf(mc.option) !== -1) return 'no_option';
          selected.push(mc.option);
        }
        if (!selected.length) return 'no_option';
        selected.forEach(function (o) { o.el.selected = true; });
        fire(el, 'input'); fire(el, 'change'); return 'filled';
      }
      if (el.selectedIndex > 0 && el.value) return 'has_value';
      var c = chooseOption(q.options, value, answer, R, context); if (!c) return 'no_option';
      setValue(el, c.option.value); return 'filled';
    }
    if (q.kind === 'radio') {
      if (q.options.some(function (o) { return o.el.checked; })) return 'has_value';
      var cr = chooseOption(q.options, value, answer, R, context); if (!cr) return 'no_option';
      return activate(cr.option.el) && cr.option.el.checked ? 'filled' : 'unsupported';
    }
    if (q.kind === 'checkbox') {
      if (!/^yesno/.test(answer)) return 'unsupported';
      var p = yesNo(value, R); if (!p) return 'no_option';
      if (p === 'no') return el.checked ? 'has_value' : 'left_unchecked';
      if (el.checked) return 'has_value';
      return activate(el) && el.checked ? 'filled' : 'unsupported';
    }
    if (q.kind === 'combobox') return fillCombobox(q, value, answer, R, context);
    if (leverLocation(el)) return fillLeverLocation(q, value, answer, R, context);
    var cur = (el.value || '').trim();
    var v = textValue(q, value, answer, R);
    if (v == null || v === '') return 'no_option';
    if (cur) return normalize(cur) === normalize(v) ? 'filled' : 'has_value';
    var max = Number(el.getAttribute('maxlength')); if (max > 0 && v.length > max) return 'too_long';
    setValue(el, v);
    if ((el.value || '') === v || normalize(el.value) === normalize(v)) return 'filled';
    // Phone and money fields often reformat what was typed ("(555) 010-0199", "120,000"): the same digits is
    // the same answer. A phone field that already shows the country code may drop the leading "+1".
    if (/^(phone|number_or_text)$/.test(answer) || q.type === 'tel' || q.kind === 'number') {
      var got = String(el.value || '').replace(/\D/g, ''), sent = v.replace(/\D/g, '');
      if (got.length >= 4 && (got === sent || (answer === 'phone' && got.length >= 7 && sent.slice(-got.length) === got))) return 'filled';
    }
    return 'unsupported';
  }

  /* Lever's location box (jobs.lever.co, its /js/retrieveLocations.js, read 2026-10-01): results load on a
   * keydown after 500 ms, a place counts only when one of the results is pressed (that writes a hidden
   * selectedLocation), and leaving the box while results show empties it. So type, wait, press one result. */
  function leverLocation(el) {
    return el.tagName === 'INPUT' && el.matches('input.location-input') && el.parentElement && !!el.parentElement.querySelector('.dropdown-results') && !!byId(el, 'selected-location');
  }
  // Lever searches on keydown, not on input. The one keyboard event this engine sends: only to Lever's location
  // box, a text input, and with no real key ("Unidentified"), so it can never be Enter and never submit.
  function nudgeSearch(el) {
    if (!leverLocation(el) || (el.getAttribute('type') || 'text').toLowerCase() !== 'text') return false;
    el.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, key: 'Unidentified' }));
    return true;
  }
  async function fillLeverLocation(q, value, answer, R, context) {
    var el = q.el, results = el.parentElement.querySelector('.dropdown-results'), chosen = byId(el, 'selected-location');
    if ((el.value || '').trim()) return 'has_value';
    var d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
    el.focus(); d.set.call(el, String(value || '').slice(0, 100)); fire(el, 'input');
    nudgeSearch(el);
    var opts = [];
    for (var until = Date.now() + 4000; Date.now() < until && !opts.length;) { await wait(200); opts = Array.prototype.slice.call(results.querySelectorAll('.dropdown-location')); }
    var pick = opts.length ? chooseOption(opts.map(function (o) { return { el: o, text: clean(o.textContent), value: '' }; }), value, answer, R, context) : null;
    if (!pick) { d.set.call(el, ''); fire(el, 'input'); return 'no_option'; }
    activate(pick.option.el); await wait(150);
    return chosen.value && clean(el.value) === pick.option.text ? (pick.exact ? 'filled' : 'filled_partial') : 'unsupported';
  }

  /* A custom dropdown (react-select, Downshift, MUI, Workday's listbox buttons, ...). Press it open the way a
   * person would (the full pointer and mouse sequence: several libraries open on mouseup, not mousedown),
   * pick the option that the answer means, and confirm the widget now shows it. Long lists that load as
   * you type (countries, cities) get the search text typed after opening. Nothing is chosen unless exactly
   * one option fits. */
  async function fillCombobox(q, value, answer, R, context) {
    var el = q.el, isInput = el.tagName === 'INPUT';
    if (isInput && (el.value || '').trim()) return 'has_value';
    if (!isInput) { var cur = clean(textOf(el)); if (cur && !/^(select|choose|please select|search|type to search|--)/.test(cur) && cur !== clean(q.label)) return 'has_value'; }
    // The text around the widget at a few levels, so the choice can be confirmed by seeing the picked
    // option appear where the widget shows its value (class names differ by library; text does not).
    function around() { var t = [], a = el; for (var k = 0; a && k < 5; k++, a = a.parentElement) t.push(clean(textOf(a))); return t; }
    var before = around();
    var searches = [];
    if (answer === 'country') searches = countryNames(value, R).slice(0, 3);
    else if (/^yesno/.test(answer) && yesNo(value, R)) searches = [yesNo(value, R) === 'yes' ? 'Yes' : 'No'];
    else searches = [String(value || '').slice(0, 60)].concat((R.regions && R.regions[clean(value)]) || []);
    // "San Francisco, California": search lists usually match the first part only.
    if (/,/.test(String(value || '')) && answer === 'text') searches.push(String(value).split(',')[0].trim());
    var target = isInput ? (el.closest('[class*=control i]') || el) : el;
    if (!allowed(target)) target = el;
    function describe(o) { return { el: o, text: clean(textOf(o) || o.getAttribute('aria-label')), value: o.getAttribute('data-value') || '' }; }
    async function pickFrom(opts) {
      var pick = chooseOption(opts.map(describe), value, answer, R, context);
      if (!pick) return null;
      // The widget may show the choice without the dial code ("united states +1" -> "united states"), or, as
      // Greenhouse's phone country does, only the dial code ("+ 1"): either one newly shown after this press.
      var want = pick.option.text, short = want.replace(/\s*\+\s?\d[\d\s-]*$/, '').replace(/\s*\(.*\)$/, '').trim();
      var dial = ((/\+\s?\d[\d\s-]*$/.exec(want) || [''])[0]).replace(/\s/g, '');
      activate(pick.option.el); await wait(250);
      var after = around();
      for (var k = 0; k < after.length; k++) {
        var shows = function (t) { return t && after[k].indexOf(t) !== -1 && (before[k] || '').indexOf(t) === -1; };
        var showsDial = dial && after[k].replace(/\s/g, '').indexOf(dial) !== -1 && (before[k] || '').replace(/\s/g, '').indexOf(dial) === -1;
        if (shows(want) || (short.length >= 3 && shows(short)) || showsDial) return pick.exact ? 'filled' : 'filled_partial';
      }
      if (isInput && (clean(el.value) === want || clean(el.value) === short)) return pick.exact ? 'filled' : 'filled_partial';
      return null;
    }
    if (!activate(target)) return 'unsupported';
    var opts = await optionsOf(el, 1500), done = opts.length && opts.length <= 200 ? await pickFrom(opts) : null;
    for (var i = 0; !done && isInput && i < searches.length; i++) {
      var d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
      d.set.call(el, searches[i]); fire(el, 'input');
      await wait(350);
      opts = await optionsOf(el, 2500);
      if (opts.length) done = await pickFrom(opts);
      // Search boxes that call a server may show the results of an earlier search first: look once more.
      if (!done) { await wait(900); opts = await optionsOf(el, 1500); if (opts.length) done = await pickFrom(opts); }
      if (!done) { d.set.call(el, ''); fire(el, 'input'); }
    }
    focusEvents(el, false);
    return done || 'no_option';
  }

  // ---------------------------------------------------------------- resume + confirmation ----------------
  function fileTarget(questions, R) {
    var files = questions.filter(function (q) { return q.kind === 'file'; });
    var ok = files.filter(function (f) { return !/(^|,)\s*(image\/|\.(jpe?g|png|gif))/i.test(f.accept) || /pdf/i.test(f.accept); });
    var hit = ok.filter(function (f) { var t = f.label + ' ' + f.name; return any(R.resume, t) && !any(R.notResume, f.label); });
    if (hit.length >= 1) return hit[0];
    if (ok.length === 1 && !any(R.notResume, ok[0].label + ' ' + ok[0].name)) return ok[0];
    return null;
  }
  /* A confirmation is reported as reliable only for a known provider whose page text says so; anything
   * else is "might be". Flockara still asks the person to confirm either way. */
  function detectConfirmation(host, bodyText, R) {
    var text = String(bodyText || '').slice(0, 30000);
    for (var i = 0; i < R.confirm.length; i++) {
      var c = R.confirm[i];
      if (!c.host.test(host) || !c.text.test(text)) continue;
      var m = /(confirmation|reference|application)\s*(number|id|#)?\s*[:#]\s*([A-Za-z0-9\-]{6,40})/i.exec(text);
      return { provider: c.provider, reliable: !!c.provider, confirmation_id: m ? m[3] : '' };
    }
    return null;
  }
  // A sanitized outline of the page's questions for diagnosing a site: kinds, counts and question
  // wording (the employer's text, never the person's values). Sent only when the person asks.
  /* What "Send this page's questions to Flockara" sends: the employer's wording and how the form is built,
   * so a matching rule can be written from evidence. Never a field's value. scrub lists the person's own
   * saved answers; any of them found in a label, a choice or the heading is replaced first, because review
   * steps (Workday's last step, say) print what was entered as text next to the fields. */
  function labelVia(el) {
    if (!el || !el.getAttribute) return '';
    if (el.labels && el.labels.length) return el.closest('label') ? 'label_wrap' : 'label_for';
    if (el.getAttribute('aria-labelledby')) return 'aria_labelledby';
    if (el.getAttribute('aria-label')) return 'aria_label';
    return 'container';
  }
  function scrubber(values) {
    var list = (values || []).map(function (v) { return String(v == null ? '' : v).trim(); }).filter(function (v) { return v.length >= 3; })
      .sort(function (a, b) { return b.length - a.length; }).slice(0, 200);
    return function (text) {
      var t = String(text == null ? '' : text);
      list.forEach(function (v) {
        var i, low = t.toLowerCase(), lv = v.toLowerCase();
        while ((i = low.indexOf(lv)) !== -1) { t = t.slice(0, i) + '[removed]' + t.slice(i + v.length); low = t.toLowerCase(); }
      });
      return t;
    };
  }
  function outline(questions, scrubValues) {
    var clean1 = scrubber(scrubValues);
    return questions.slice(0, 150).map(function (q) {
      var el = q.el && q.el.getAttribute ? q.el : null;
      return { kind: q.kind, reason: q.reason || '', label: q.kind === 'skipped' ? '' : clean1(String(q.label || '').slice(0, 160)),
               options: q.options ? q.options.length : 0,
               option_texts: q.kind === 'skipped' || !q.options ? [] : q.options.slice(0, 25).map(function (o) { return clean1(String(o.text || '').slice(0, 80)); }),
               required: !!q.required, ac: q.ac || '',
               tag: el ? el.tagName.toLowerCase() : '', type: q.type || '', role: el ? (el.getAttribute('role') || '') : '',
               label_via: el && q.kind !== 'skipped' ? labelVia(el) : '',
               automation_id: el ? (el.getAttribute('data-automation-id') || '').slice(0, 60) : '',
               name: el ? String(el.getAttribute('name') || '').slice(0, 60) : '' };
    });
  }
  function pageFacts(doc, scrubValues) {
    var clean1 = scrubber(scrubValues), h = doc.querySelector('h1, h2, [role=heading]');
    var shadows = 0; doc.querySelectorAll('*').forEach(function (n) { if (n.shadowRoot) shadows++; });
    return { path: String(doc.location ? doc.location.pathname : '').slice(0, 200), heading: h ? clean1(textOf(h).slice(0, 120)) : '',
             frames: doc.querySelectorAll('iframe').length, shadow_roots: shadows };
  }

  // The label-only part of collect()'s skip decision, for tests that run the rules without a page.
  function skipReason(label, R) {
    if (any(R.honeypot, label)) return 'protected';
    if (any(R.sensitive, label)) return 'sensitive';
    return null;
  }

  root.FlockaraMatcher = { VERSION: VERSION, skipReason: skipReason, normalize: normalize, clean: clean, hash16: hash16, compile: compile, collect: collect,
    match: match, fill: fill, compose: compose, related: related, words: words, fileTarget: fileTarget, detectConfirmation: detectConfirmation, chooseOption: chooseOption,
    yesNo: yesNo, outline: outline, pageFacts: pageFacts, textOf: textOf, ownLabel: ownLabel, allowed: allowed, activate: activate, scoreQuestion: scoreQuestion };
})(typeof globalThis !== 'undefined' ? globalThis : this);
