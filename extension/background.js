/* Flockara service worker. Holds the session token (one application, 20 to 60 minutes, storage.session so it
 * dies with the browser) and the optional browser link (profile answers only, revocable), talks to Flockara,
 * and hands page scripts only what they need. Tokens never reach a web page or a page script. Nothing runs
 * until the person presses the toolbar button: no content scripts are registered and no employer site is
 * reachable at install time.
 *
 * Built to keep working without updates: matching rules are data fetched from Flockara (with the copy shipped
 * here as the fallback), every call carries the extension version so the server can adapt, and the server
 * can pause the assistant or ask for an update with a message instead of the extension failing silently. */
'use strict';

var VERSION = chrome.runtime.getManifest().version;
var SESSION = 'flockara_session', DEVICE = 'flockara_device', CONFIG = 'flockara_config';
var CONFIG_TTL = 6 * 3600 * 1000;
var API = (chrome.runtime.getManifest().host_permissions || ['https://flockara.com/*'])[0].replace(/\/\*$/, '');
// Exact origins allowed to hand over a session: Flockara itself and its www name. Scheme, host and port
// must all match, so an http page or a look-alike host can never talk to the extension.
var SENDERS = [API, API.replace('://', '://www.')];
var pendingOrigins = [];            // kept in memory so the permission prompt can be asked synchronously
var bundled = null;

// ------------------------------------------------------------------------ helpers ------------------------
function hostOf(url) { try { return new URL(url).hostname.toLowerCase(); } catch (e) { return ''; } }
function validHost(h) { return typeof h === 'string' && h.length <= 253 && /^[a-z0-9]([a-z0-9.\-]*[a-z0-9])?$/.test(h); }
function b64(buf) { var b = new Uint8Array(buf), s = '', step = 0x8000; for (var i = 0; i < b.length; i += step) s += String.fromCharCode.apply(null, b.subarray(i, i + step)); return btoa(s); }
function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

async function loadBundled() {
  if (!bundled) { try { bundled = await (await fetch(chrome.runtime.getURL('rules.json'))).json(); } catch (e) { bundled = null; } }
  return bundled;
}

/* One request to Flockara: a timeout, one retry on a network error or a 5xx, the version header, and never
 * cookies. Returns the Response, or throws on a network failure after the retry. */
async function request(path, opts) {
  opts = opts || {};
  var tries = opts.method && opts.method !== 'GET' ? 1 : 2;
  for (var i = 0; i < tries; i++) {
    var ctl = new AbortController(), t = setTimeout(function () { ctl.abort(); }, opts.timeout || 20000);
    try {
      var headers = { 'X-Flockara-Extension': VERSION };
      if (opts.token) headers.Authorization = 'Bearer ' + opts.token;
      if (opts.body) headers['Content-Type'] = 'application/json';
      var r = await fetch(API + path, { method: opts.method || 'GET', headers: headers, body: opts.body ? JSON.stringify(opts.body) : undefined,
                                         credentials: 'omit', cache: 'no-store', signal: ctl.signal, redirect: 'error' });
      clearTimeout(t);
      if (r.status >= 500 && i + 1 < tries) { await sleep(800); continue; }
      return r;
    } catch (e) {
      clearTimeout(t);
      if (i + 1 >= tries) throw e;
      await sleep(800);
    }
  }
}
async function json(r) { try { return await r.json(); } catch (e) { return {}; } }
function withHost(path, host) { return path + (path.indexOf('?') === -1 ? '?' : '&') + 'host=' + encodeURIComponent(host); }

// ------------------------------------------------------------------------ config -------------------------
function versionAtLeast(v, min) {
  var a = String(v).split('.').map(Number), b = String(min || '0').split('.').map(Number);
  for (var i = 0; i < 3; i++) { if ((a[i] || 0) > (b[i] || 0)) return true; if ((a[i] || 0) < (b[i] || 0)) return false; }
  return true;
}
async function getConfig() {
  var stored = (await chrome.storage.local.get(CONFIG))[CONFIG];
  if (!stored || Date.now() - stored.at > CONFIG_TTL) {
    try {
      var r = await request('/api/assist/config?ext=' + encodeURIComponent(VERSION), { timeout: 8000 });
      if (r.ok) {
        var c = await json(r);
        if (c && c.rules && c.rules.schema === 1 && c.rules.keys) { stored = { at: Date.now(), data: c }; await chrome.storage.local.set({ [CONFIG]: stored }); }
      }
    } catch (e) { /* offline or Flockara down: keep the last good copy, else the shipped rules */ }
  }
  var data = stored ? stored.data : {};
  var out = { rules: data.rules || null, bundled: await loadBundled(), messages: data.messages || {}, disabled: !!data.disabled };
  if (data.min_version && !versionAtLeast(VERSION, data.min_version)) out.disabled = true;
  return out;
}

// ------------------------------------------------------------------------ sessions -----------------------
async function getSession() {
  var s = (await chrome.storage.session.get(SESSION))[SESSION];
  if (!s) return null;
  if (Date.now() > s.expiresAt) { await chrome.storage.session.remove(SESSION); return null; }
  return s;
}
async function saveSession(s) { await chrome.storage.session.set({ [SESSION]: s }); }
async function getDevice() {
  var d = (await chrome.storage.local.get(DEVICE))[DEVICE];
  if (!d) return null;
  if (Date.now() > d.expiresAt) { await chrome.storage.local.remove(DEVICE); return null; }
  return d;
}
function validSession(x) {
  return x && typeof x.token === 'string' && x.token.length >= 20 && x.token.length <= 200 && typeof x.application_id === 'string' &&
    Array.isArray(x.hosts) && x.hosts.length > 0 && x.hosts.length <= 20 && x.hosts.every(validHost);
}

// Flockara's own pages hand over a session or a browser link. Only flockara.com (see externally_connectable
// in the manifest) can reach this, and the sender is checked again here.
chrome.runtime.onMessageExternal.addListener(function (msg, sender, send) {
  (async function () {
    if (SENDERS.indexOf(sender.origin) === -1) { send({ ok: false }); return; }
    if (msg && msg.type === 'flockara.ping') { send({ ok: true, version: VERSION }); return; }
    if (msg && msg.type === 'flockara.start' && validSession(msg.session)) {
      var ttl = Math.min(Math.max(Number(msg.session.ttl) || 1200, 60), 4 * 3600);
      await saveSession({ token: msg.session.token, hosts: msg.session.hosts, applicationId: msg.session.application_id,
                          employer: String(msg.session.employer || '').slice(0, 120), expiresAt: Date.now() + ttl * 1000 });
      send({ ok: true, version: VERSION }); return;
    }
    if (msg && msg.type === 'flockara.device' && msg.device && typeof msg.device.token === 'string' && msg.device.token.length >= 20 && msg.device.token.length <= 200) {
      var days = Math.min(Math.max(Number(msg.device.days) || 30, 1), 90);
      await chrome.storage.local.set({ [DEVICE]: { token: msg.device.token, expiresAt: Date.now() + days * 86400000, label: String(msg.device.label || '').slice(0, 60) } });
      send({ ok: true, version: VERSION }); return;
    }
    if (msg && msg.type === 'flockara.unlink') { await chrome.storage.local.remove(DEVICE); send({ ok: true }); return; }
    send({ ok: false });
  })();
  return true;
});

// ------------------------------------------------------------------------ page script requests -----------
var OPEN_PATHS = /^\/workspace(\/[a-z0-9_\-\/]*)?$/;

chrome.runtime.onMessage.addListener(function (msg, sender, send) {
  (async function () {
    if (sender.id !== chrome.runtime.id || !sender.tab) { send({ error: 'unknown' }); return; }
    var pageHost = hostOf(sender.url || (sender.tab && sender.tab.url));
    try {
      if (msg.type === 'flockara.config') {
        var cfg = await getConfig(); cfg.profile_linked = !!(await getDevice()); send(cfg); return;
      }
      if (msg.type === 'flockara.open') {
        if (typeof msg.path === 'string' && OPEN_PATHS.test(msg.path)) chrome.tabs.create({ url: API + msg.path });
        send({ ok: true }); return;
      }
      var session = await getSession();
      if (msg.type === 'flockara.pkg') {
        if (!session) { send({ error: 'no_session' }); return; }
        if (session.hosts.indexOf(pageHost) === -1) { send({ error: 'host_not_allowed', employer: session.employer }); return; }
        var r = await request(withHost('/api/assist/package', pageHost), { token: session.token });
        var j = await json(r);
        if (r.status === 401) await chrome.storage.session.remove(SESSION);
        if (r.ok && j.expires_in) { session.expiresAt = Date.now() + Math.min(Number(j.expires_in), 4 * 3600) * 1000; await saveSession(session); }
        send(r.ok ? j : { error: j.error || (r.status === 429 ? 'rate_limited' : 'unreachable') }); return;
      }
      if (msg.type === 'flockara.profile') {
        var dev = await getDevice();
        if (!dev) { send({ error: 'no_session' }); return; }
        var rp = await request(withHost('/api/assist/profile', pageHost), { token: dev.token });
        var jp = await json(rp);
        if (rp.status === 401) await chrome.storage.local.remove(DEVICE);
        send(rp.ok ? jp : { error: jp.error || 'unreachable' }); return;
      }
      if (msg.type === 'flockara.addHost') {
        if (!session) { send({ error: 'no_session' }); return; }
        if (!validHost(pageHost)) { send({ error: 'host_add_failed' }); return; }
        var ra = await request(withHost('/api/assist/hosts', pageHost), { token: session.token, method: 'POST', body: { host: pageHost } });
        var ja = await json(ra);
        if (!ra.ok) { send({ error: ja.error || 'host_add_failed' }); return; }
        if (session.hosts.indexOf(pageHost) === -1) session.hosts.push(pageHost);
        await saveSession(session); send({ ok: true }); return;
      }
      if (msg.type === 'flockara.resume') {
        if (!session || session.hosts.indexOf(pageHost) === -1) { send({ error: 'no_resume' }); return; }
        var rr = await request(withHost('/api/assist/resume', pageHost), { token: session.token, timeout: 30000 });
        if (!rr.ok) { send({ error: 'no_resume' }); return; }
        var cd = rr.headers.get('content-disposition') || '', m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
        send({ base64: b64(await rr.arrayBuffer()), filename: m ? decodeURIComponent(m[1]) : 'resume.pdf' }); return;
      }
      if (msg.type === 'flockara.report') {
        var tok = session && session.hosts.indexOf(pageHost) !== -1 ? session.token : null;
        var path = '/api/assist/report';
        if (!tok) { var d2 = await getDevice(); if (d2) { tok = d2.token; path = '/api/assist/profile/report'; } }
        if (!tok) { send({ error: 'no_session' }); return; }
        var rep = await request(withHost(path, pageHost), { token: tok, method: 'POST', body: msg.report, timeout: 10000 });
        send(rep.ok ? { ok: true } : { error: 'unreachable' }); return;
      }
      if (msg.type === 'flockara.options') { chrome.runtime.openOptionsPage(); send({ ok: true }); return; }
      if (msg.type === 'flockara.frames') {
        pendingOrigins = (msg.hosts || []).filter(validHost).slice(0, 3).map(function (h) { return 'https://' + h + '/*'; });
        await chrome.storage.session.set({ flockara_frames: pendingOrigins });
        send({ ok: true }); return;
      }
      send({ error: 'unknown' });
    } catch (e) { send({ error: 'unreachable' }); }
  })();
  return true;
});

// ------------------------------------------------------------------------ toolbar button -----------------
async function inject(tabId) {
  var target = { tabId: tabId, allFrames: true };
  try { await chrome.scripting.executeScript({ target: target, files: ['matcher.js', 'content.js'] }); }
  catch (e) { target = { tabId: tabId }; await chrome.scripting.executeScript({ target: target, files: ['matcher.js', 'content.js'] }); }
  await chrome.scripting.executeScript({ target: target, func: function () { if (window.__flockaraRun) window.__flockaraRun(); } });
}

function onActionClicked(tab) {
  // Chrome allows a permission prompt only while the click still counts as the person's gesture, so the
  // request for an embedded form's origin is made before anything asynchronous.
  var ask = pendingOrigins.length ? chrome.permissions.request({ origins: pendingOrigins }).catch(function () { return false; }) : Promise.resolve(false);
  pendingOrigins = [];
  (async function () {
    if (!tab || !tab.id || !/^https?:/.test(tab.url || '')) { flag(tab, 'Flockara cannot run on this page'); return; }
    await ask; await chrome.storage.session.remove('flockara_frames');
    try { await inject(tab.id); chrome.action.setBadgeText({ tabId: tab.id, text: '' }); }
    catch (e) { flag(tab, 'Flockara cannot run on this page (the browser does not allow it here)'); }
  })();
}
function flag(tab, title) {
  if (!tab || !tab.id) return;
  chrome.action.setBadgeText({ tabId: tab.id, text: '!' });
  chrome.action.setBadgeBackgroundColor({ tabId: tab.id, color: '#FF6F86' });
  chrome.action.setTitle({ tabId: tab.id, title: title });
}
chrome.action.onClicked.addListener(onActionClicked);

// The in memory list is lost when the worker sleeps; restore it (it only matters for the next press).
chrome.storage.session.get('flockara_frames').then(function (o) { if (o.flockara_frames && !pendingOrigins.length) pendingOrigins = o.flockara_frames; }).catch(function () {});

chrome.runtime.onInstalled.addListener(function () { chrome.storage.local.remove(CONFIG).catch(function () {}); });
