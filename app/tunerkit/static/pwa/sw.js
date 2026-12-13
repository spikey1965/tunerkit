// Tunerkit home screen app. Keeps ONLY the "can't reach your server" page and its icon.
// Pages, the guide, streams and recordings are never stored: they always come live from your server.
const CACHE = "tk-offline-v1", KEEP = ["/static/pwa/offline.html", "/static/pwa/icon-192.png"];
self.addEventListener("install", e => e.waitUntil((async () => {
  const c = await caches.open(CACHE);
  for (const u of KEEP) {
    const r = await fetch(u, { cache: "no-store" });
    if (!r.ok || r.redirected) throw new Error("not stored: " + u);      // e.g. a proxy's login page
    if (u.endsWith(".html") && !(await r.clone().text()).includes("tk-offline")) throw new Error("not ours: " + u);
    await c.put(u, r);
  }
  await self.skipWaiting();
})()));
self.addEventListener("activate", e => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k.startsWith("tk-offline-") && k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));
// away from home the connection often just hangs: give up on the start pages after 10 seconds
const START = ["/", "/guide", "/login", "/watch", "/recordings"];
const inTime = p => Promise.race([p, new Promise((_, no) => setTimeout(() => no(new Error("timeout")), 10000))]);
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (u.origin !== location.origin || e.request.method !== "GET") return;
  if (e.request.mode === "navigate" && START.includes(u.pathname))
    e.respondWith(inTime(fetch(e.request)).catch(async () => (await caches.match("/static/pwa/offline.html")) || Response.error()));
  else if (u.pathname === "/static/pwa/icon-192.png")
    e.respondWith(caches.match(u.pathname).then(r => r || fetch(e.request)));
});
