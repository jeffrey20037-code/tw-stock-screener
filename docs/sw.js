const CACHE_NAME = "tw-stock-k-v1";
self.addEventListener("install", (event) => {
  self.skipWaiting();
});
self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});
self.addEventListener("fetch", (event) => {
  // Network-first so stock data is always fresh; allows Chrome PWA install prompt
  event.respondWith(fetch(event.request).catch(() => caches.match(event.request)));
});
