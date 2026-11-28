/* Options page: turn the panel's automatic offer on application sites on or off. Turning it on asks Chrome for
 * those sites (optional host permission, only these patterns) and registers matcher.js, content.js and
 * autostart.js there; autostart.js only shows an offer, it never fills. */
'use strict';
var ID = 'flockara-offer';
// Application systems that host the forms themselves. Same list as rules.json embed_hosts, as match patterns.
var SITES = ['greenhouse.io', 'lever.co', 'ashbyhq.com', 'myworkdayjobs.com', 'myworkdaysite.com', 'smartrecruiters.com', 'icims.com',
  'workable.com', 'jobvite.com', 'bamboohr.com', 'applytojob.com', 'breezy.hr', 'recruitee.com', 'teamtailor.com', 'successfactors.com',
  'successfactors.eu', 'taleo.net', 'oraclecloud.com', 'ultipro.com', 'ukg.net', 'paylocity.com', 'paycomonline.net', 'adp.com',
  'dayforcehcm.com', 'jazzhr.com', 'pinpointhq.com', 'rippling.com', 'gem.com', 'dover.com', 'polymer.co', 'comeet.com', 'eightfold.ai',
  'phenompeople.com', 'avature.net', 'hirebridge.com', 'applicantpro.com', 'clearcompany.com', 'trakstar.com'];
var ORIGINS = SITES.map(function (d) { return 'https://*.' + d + '/*'; });
var box = document.getElementById('auto'), out = document.getElementById('status');

function say(text, cls) { out.textContent = text; out.className = cls || ''; }
async function isOn() {
  try { return (await chrome.scripting.getRegisteredContentScripts({ ids: [ID] })).length > 0; } catch (e) { return false; }
}
async function turnOn(granted) {
  if (!granted) { box.checked = false; say('Chrome did not allow it, so it stays off.', 'bad'); return; }
  try {
    if (!(await isOn())) await chrome.scripting.registerContentScripts([{ id: ID, matches: ORIGINS, js: ['matcher.js', 'content.js', 'autostart.js'],
      runAt: 'document_idle', allFrames: true, persistAcrossSessions: true }]);
    say('On. Reload any application page that is already open.', 'ok');
  } catch (e) { box.checked = false; say('Could not turn it on: ' + (e && e.message || e), 'bad'); }
}
async function turnOff() {
  try { await chrome.scripting.unregisterContentScripts({ ids: [ID] }); } catch (e) {}
  say('Off. Use the toolbar button or the shortcut.', '');
}
box.addEventListener('change', function () {
  // Chrome shows its permission prompt only during the click itself, so it is asked for before anything else.
  if (box.checked) chrome.permissions.request({ origins: ORIGINS }).then(turnOn, function () { turnOn(false); });
  else turnOff();
});
document.getElementById('shortcuts').addEventListener('click', function (e) { e.preventDefault(); chrome.tabs.create({ url: 'chrome://extensions/shortcuts' }); });
chrome.commands && chrome.commands.getAll(function (cmds) {
  var a = (cmds || []).filter(function (c) { return c.name === '_execute_action'; })[0];
  if (a) document.getElementById('keys').textContent = a.shortcut || 'not set';
});
isOn().then(function (on) { box.checked = on; });
