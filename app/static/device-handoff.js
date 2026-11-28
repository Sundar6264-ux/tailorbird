// Hands a browser link (profile answers only, revocable) to the Flockara extension. Runs once, right
// after the person pressed "Connect this browser". If the extension is missing the link is not used.
(function () {
  var data = JSON.parse(document.getElementById('device-data').textContent);
  var status = document.getElementById('device-status');
  function say(t) { status.textContent = t; }
  if (!window.chrome || !chrome.runtime || !chrome.runtime.sendMessage || !data.extension_id) {
    say('The Flockara extension was not found in this browser. Install it, then connect again.'); return;
  }
  try {
    chrome.runtime.sendMessage(data.extension_id, { type: 'flockara.device', device: { token: data.token, days: data.days, label: data.label } }, function (resp) {
      if (chrome.runtime.lastError || !resp || !resp.ok) { say('The Flockara extension did not answer. Is it installed and enabled?'); return; }
      say('Connected. On any application page, press the Flockara button and choose Fill from my Flockara profile.');
    });
  } catch (e) { say('The Flockara extension could not be reached.'); }
})();
