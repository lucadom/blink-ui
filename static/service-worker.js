const CACHE = 'blink-web-shell-v2';
const SHELL = [
  '/', '/index.html', '/style.css', '/app.js', '/manifest.webmanifest',
  '/icon-192.png', '/icon-512.png', '/apple-touch-icon.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(
    keys.filter((key) => key.startsWith('blink-web-shell-') && key !== CACHE).map((key) => caches.delete(key)),
  )).then(() => self.clients.claim()));
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin || url.pathname.startsWith('/api/')) return;
  const path = url.pathname.replace(/\/+$/, '') || '/';
  const navigation = event.request.mode === 'navigate'
    && ['/', '/index.html', '/cameras', '/clips'].includes(path);
  if (!navigation && !SHELL.includes(url.pathname)) return;
  event.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      const response = await fetch(event.request);
      if (response.ok && response.type === 'basic') {
        await cache.put(navigation ? '/index.html' : url.pathname, response.clone());
      }
      return response;
    } catch (err) {
      const cached = await cache.match(navigation ? '/index.html' : url.pathname);
      if (cached) return cached;
      throw err;
    }
  })());
});
