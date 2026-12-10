/* Minimal service worker: makes the site installable and shows the last loaded page when offline.
   API calls (login, chat, search) are never cached, so users never see someone else's data. */
const CACHE = "karachi-homes-v1";
const SHELL = ["/", "/static/icon-192.png", "/static/icon-512.png"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (req.mode === "navigate") {   // the page itself: network first, cached copy when offline
    e.respondWith(fetch(req).then(res => { const copy = res.clone(); caches.open(CACHE).then(c => c.put("/", copy)); return res; })
      .catch(() => caches.match("/")));
    return;
  }
  if (url.pathname.startsWith("/static/")) {   // icons and images: cache first
    e.respondWith(caches.match(req).then(hit => hit || fetch(req)));
  }
});
