// Service worker for the installable apps (Flockara Workspace, Tailorbird).
//
// Pages are never cached: every page here is live account data behind a session
// cookie, so a cached copy could show stale or another account's content. What
// it does do (2026-10-27, for the installed iPhone app):
//  - a page that cannot load because the device is offline gets a plain
//    "You are offline" page instead of the browser's own error, which in an
//    installed app has no address bar or reload button to recover from;
//  - versioned static files (/static/...?v=, immutable by URL) come from a
//    cache, so the app opens faster on a slow connection.
// Anything else, and every non-GET request, goes straight to the network.
const CACHE = "flockara-static-v1";
const OFFLINE = "/static/offline.html";

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.add(OFFLINE)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  if (req.mode === "navigate") {
    event.respondWith(fetch(req).catch(() => caches.match(OFFLINE)));
    return;
  }
  const url = new URL(req.url);
  if (url.origin === self.location.origin && url.pathname.startsWith("/static/") && url.searchParams.has("v")) {
    event.respondWith(
      caches.open(CACHE).then((c) => c.match(req).then((hit) => hit || fetch(req).then((res) => {
        if (res.ok) {
          const copy = res.clone();   // now, before the page reads the body
          // one copy per file: an older version of the same file goes
          c.keys().then((keys) => Promise.all(keys.filter((k) => new URL(k.url).pathname === url.pathname).map((k) => c.delete(k))))
            .then(() => c.put(req, copy));
        }
        return res;
      })))
    );
  }
});
