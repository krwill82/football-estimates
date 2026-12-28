// Service worker for the installed Football Estimates app.
// It never caches the estimates (they always come fresh from the local helper). It only keeps a
// small "helper not running" page, shown if the app is opened while the helper isn't running.
const OFFLINE = "offline-v1";
const MSG = `<!DOCTYPE html><meta charset="utf-8"><title>Football Estimates</title>
<body style="font:16px 'Segoe UI',system-ui,sans-serif;margin:40px;max-width:640px;color:#1d2733">
<h2 style="color:#14324f">Football Estimates can't start yet</h2>
<p>The app's small helper program isn't running. It normally starts by itself when you sign in to Windows.</p>
<p>To start it now, double-click <b>Set up app window</b> in the Football Estimates folder on your Desktop, then press the button below.</p>
<button onclick="location.reload()" style="font:600 15px inherit;padding:8px 16px">Try again</button></body>`;

// the online version has no helper: if it can't load, there is simply no internet connection
const ONLINE = self.location.hostname.endsWith(".github.io");
const NO_NET = `<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Football Estimates</title>
<body style="font:16px 'Segoe UI',system-ui,sans-serif;margin:40px;max-width:640px;color:#1d2733">
<h2 style="color:#14324f">No internet connection</h2>
<p>Football Estimates needs the internet to show the latest figures.</p>
<button onclick="location.reload()" style="font:600 15px inherit;padding:8px 16px">Try again</button></body>`;

self.addEventListener("install", e => { self.skipWaiting(); });
self.addEventListener("activate", e => { e.waitUntil(self.clients.claim()); });
self.addEventListener("fetch", e => {
  if (e.request.mode !== "navigate") return;           // everything else goes straight to the network
  e.respondWith(fetch(e.request, { cache: "no-store" }).catch(() =>
    new Response(ONLINE ? NO_NET : MSG, { headers: { "Content-Type": "text/html; charset=utf-8" } })));
});
