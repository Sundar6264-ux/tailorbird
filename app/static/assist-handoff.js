// Hands a short lived session to the Flockara browser extension, then sends the person to the
// employer page. Runs only on the "Continue on the employer site" page, after the person pressed
// the button. If the extension is missing, the session is ended at once and the fallback is shown.
(function () {
  var data = JSON.parse(document.getElementById('assist-data').textContent);
  var status = document.getElementById('assist-status');
  var fallback = document.getElementById('assist-fallback');
  var go = document.getElementById('assist-go');
  function say(t) { status.textContent = t; }
  function older(v, min) { var a = String(v).split('.').map(Number), b = String(min).split('.').map(Number); for (var i = 0; i < 3; i++) { if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) < (b[i] || 0); } return false; }
  function noExtension(why) {
    say(why);
    fallback.hidden = false;
    var f = document.getElementById('assist-revoke');
    if (f) { fetch(f.action, { method: 'POST', body: new FormData(f), credentials: 'same-origin' }); }
  }
  if (!window.chrome || !chrome.runtime || !chrome.runtime.sendMessage || !data.extension_id) {
    noExtension('The Flockara extension was not found in this browser.');
    return;
  }
  try {
    chrome.runtime.sendMessage(data.extension_id, { type: 'flockara.start', session: data }, function (resp) {
      if (chrome.runtime.lastError || !resp || !resp.ok) {
        noExtension('The Flockara extension did not answer. Is it installed and enabled?');
        return;
      }
      if (resp.version && data.min_version && older(resp.version, data.min_version)) {
        say('Connected, but your Flockara extension (version ' + resp.version + ') is out of date. Chrome updates it automatically; restarting Chrome speeds that up.');
      } else {
        say('Connected. Open the employer page, then press the Flockara button in your toolbar.');
      }
      go.hidden = false;
    });
  } catch (e) {
    noExtension('The Flockara extension could not be reached.');
  }
})();
