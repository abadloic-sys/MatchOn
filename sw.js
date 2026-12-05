const CACHE="matchon-hosted-v11";
const SHELL=["/","/app.js?v=11","/manifest.webmanifest","/icon.svg"];
self.addEventListener("install",e=>{e.waitUntil(caches.open(CACHE).then(c=>c.addAll(SHELL)).then(()=>self.skipWaiting()))});
self.addEventListener("activate",e=>{e.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(k=>k!==CACHE&&k.startsWith("matchon-")).map(k=>caches.delete(k)))).then(()=>self.clients.claim()))});
self.addEventListener("fetch",e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=="GET"||u.origin!==location.origin||u.pathname.startsWith("/api/"))return;
  if(e.request.mode==="navigate"){
    e.respondWith(fetch(e.request).catch(()=>caches.match("/").then(r=>r||new Response("MatchOn est hors ligne.",{status:503}))));return;
  }
  if(!SHELL.includes(u.pathname+u.search))return;
  e.respondWith(fetch(e.request).catch(()=>caches.match(e.request).then(r=>r||new Response("Hors ligne",{status:503}))));
});