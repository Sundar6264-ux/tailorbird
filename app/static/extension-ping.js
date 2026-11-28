// Tells the person whether the Flockara extension is installed here and whether it needs an update.
(function () {
  var meta = JSON.parse(document.getElementById('ext-meta').textContent);
  var out = document.getElementById('ex-version');
  if (!out) return;
  function older(v, min) { var a = String(v).split('.').map(Number), b = String(min).split('.').map(Number); for (var i = 0; i < 3; i++) { if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) < (b[i] || 0); } return false; }
  if (!window.chrome || !chrome.runtime || !chrome.runtime.sendMessage || !meta.extension_id) { out.textContent = 'The extension is not installed in this browser (it needs Chrome, Edge or Brave on a computer).'; return; }
  try {
    chrome.runtime.sendMessage(meta.extension_id, { type: 'flockara.ping' }, function (r) {
      if (chrome.runtime.lastError || !r || !r.ok) { out.textContent = 'The extension is not installed or is turned off in this browser.'; return; }
      out.textContent = older(r.version, meta.min_version) ? 'Installed, version ' + r.version + '. Please update it (Chrome updates extensions automatically; restarting Chrome speeds it up).' : 'Installed and up to date (version ' + r.version + ').';
    });
  } catch (e) { out.textContent = 'The extension could not be reached.'; }
})();
