/* Runs the real matcher.js and rules.json over question labels, without a browser.
 *
 *   node extension/test/label_harness.js [rules.json] < labels.json
 *
 * Input: [{"label": "...", "kind": "text|select|radio|checkbox|textarea|..."}].
 * Output, one per input: the key the extension would fill (or null), its score, the keys that tied (left
 * empty by the extension), whether the question would be skipped as sensitive or as a trap field, and, when no
 * rule matches, which saved answer it would be offered as a suggestion (related).
 * Used by tests/test_extension_phrasings.py with phrasings captured from real application forms. */
'use strict';
const fs = require('fs'), path = require('path'), vm = require('vm');
globalThis.document = { createDocumentFragment: () => ({ querySelector: () => null }) };
vm.runInThisContext(fs.readFileSync(path.join(__dirname, '..', 'matcher.js'), 'utf8'));
const M = globalThis.FlockaraMatcher;
const rules = JSON.parse(fs.readFileSync(process.argv[2] || path.join(__dirname, '..', 'rules.json'), 'utf8'));
const R = M.compile(rules);
const keys = Object.keys(R.keys);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = input.map((it) => {
  const label = M.clean(it.label);
  const kind = it.kind || 'text';
  const skipped = M.skipReason(label, R);
  const q = { kind, label, name: '', ph: '', ac: '', type: kind };
  const scored = keys.map((k) => ({ k, s: M.scoreQuestion(q, k, R, null) })).filter((x) => x.s).sort((a, b) => b.s - a.s);
  const top = scored[0];
  const tie = top ? scored.filter((x) => x.s === top.s).map((x) => x.k) : [];
  const rel = !skipped && !top ? M.related([q], keys, R) : [];
  return { label: it.label, skipped, key: !skipped && tie.length === 1 ? tie[0] : null, score: top ? top.s : 0,
           ambiguous: !skipped && tie.length > 1 ? tie : null, related: rel.length ? rel[0].key : null };
});
process.stdout.write(JSON.stringify(out));
