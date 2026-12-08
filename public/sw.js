"use strict";
// Service worker: solo recibe y muestra las notificaciones de Web Push.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = { title: "Alerta de granizo", body: e.data && e.data.text() }; }
  e.waitUntil(self.registration.showNotification(d.title || "Alerta de granizo", {
    body: d.body || "",
    icon: "/icono-192.png",
    badge: "/icono-192.png",
    tag: d.tag || "granizo",
    renotify: true,
    requireInteraction: !!d.urgente,
    vibrate: d.urgente ? [300, 120, 300, 120, 300] : [200],
    data: { url: d.url || "/" },
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/";
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((ventanas) => {
    for (const v of ventanas) if ("focus" in v) { v.navigate(url); return v.focus(); }
    return self.clients.openWindow(url);
  }));
});
