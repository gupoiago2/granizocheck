"use strict";
// Service worker: recibe y muestra las notificaciones de Web Push y guarda los últimos
// avisos en este dispositivo, para poder leerlos completos al tocar la notificación.
const CACHE_AVISOS = "granizo-avisos";
const CLAVE_AVISOS = "/_avisos.json";
const MAX_AVISOS = 10;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

async function guardarAviso(d) {
  try {
    const cache = await caches.open(CACHE_AVISOS);
    const previa = await cache.match(CLAVE_AVISOS);
    const lista = previa ? await previa.json() : [];
    lista.unshift({ titulo: d.titulo || d.title, detalle: d.detalle || d.body || "",
                    momento: d.momento || new Date().toISOString(), visto: false });
    await cache.put(CLAVE_AVISOS, new Response(JSON.stringify(lista.slice(0, MAX_AVISOS)),
                                               { headers: { "Content-Type": "application/json" } }));
  } catch (err) { /* sin almacenamiento: la notificación igual se muestra */ }
}

self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = { title: "Alerta de granizo", body: e.data && e.data.text() }; }
  e.waitUntil(Promise.all([
    guardarAviso(d),
    self.registration.showNotification(d.title || "Alerta de granizo", {
      body: d.body || "",
      icon: "/icono-192.png",
      badge: "/icono-192.png",
      tag: d.tag || "granizo",
      renotify: true,
      requireInteraction: !!d.urgente,
      vibrate: d.urgente ? [300, 120, 300, 120, 300] : [200],
      data: { url: d.url || "/?aviso=1" },
    }),
  ]));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/?aviso=1";
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((ventanas) => {
    // Si la app ya está abierta, se trae al frente y se le pide que muestre el aviso
    for (const v of ventanas) if ("focus" in v) { v.postMessage({ tipo: "aviso" }); return v.focus(); }
    return self.clients.openWindow(url);
  }));
});
