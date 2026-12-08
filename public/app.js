"use strict";
const NOMINATIM = "https://nominatim.openstreetmap.org";
const $ = (id) => document.getElementById(id);
let cfg = null, punto = null, marcador = null, zona = [], capa = null, tipoCapa = "dbz";

const mapa = L.map("mapa", { minZoom: 7 }).setView([-33.4, -68.6], 8);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 18, attribution: "&copy; <a href=\"https://www.openstreetmap.org/copyright\">OpenStreetMap</a>"
}).addTo(mapa);

function dentroDe(b, lat, lon) { return lat >= b[0][0] && lat <= b[1][0] && lon >= b[0][1] && lon <= b[1][1]; }

const REFRESCO_MS = 2 * 60 * 1000;   // el radar publica una imagen cada 2 minutos
let ultimaConsulta = 0;

async function cargarRadar() {
  ultimaConsulta = Date.now();
  let nuevo;
  try {
    const r = await fetch("/api/radar", { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    nuevo = await r.json();
  } catch (e) {
    if (!cfg) $("horaRadar").textContent = "No pude cargar el radar. Reintento en 2 minutos.";
    return;
  }
  const primeraVez = !cfg, cambio = !cfg || cfg.dbz !== nuevo.dbz || cfg.granizo !== nuevo.granizo || cfg.granizo_dia !== nuevo.granizo_dia;
  cfg = nuevo;
  if (primeraVez) {
    const m = cfg.mendoza;
    mapa.setMaxBounds(L.latLngBounds([m.lat_min, m.lon_min], [m.lat_max, m.lon_max]).pad(0.15));
    // Franja sur de la provincia que el radar de la DACC no cubre
    const sur = cfg.limites[0][0];
    L.rectangle([[m.lat_min, m.lon_min], [sur, m.lon_max]], {
      color: "#6b7280", weight: 1, dashArray: "4 4", fillColor: "#6b7280", fillOpacity: 0.18, interactive: false,
    }).addTo(mapa);
    L.marker([(m.lat_min + sur) / 2, (m.lon_min + m.lon_max) / 2], {
      interactive: false, keyboard: false,
      icon: L.divIcon({ className: "sin-cobertura", html: "Sin cobertura de radar", iconSize: [170, 16], iconAnchor: [85, 8] }),
    }).addTo(mapa);
  }
  if (cambio) pintarCapa(); else mostrarHora();
}

function mostrarHora() {
  if (!cfg || !cfg.hora) return;
  const h = new Date(cfg.hora), min = Math.round((Date.now() - h) / 60000);
  if (tipoCapa === "dia") {
    $("horaRadar").textContent = `Acumulado ${rangoDia()} hora Argentina. Se actualiza sola cada 2 minutos.`;
    return;
  }
  $("horaRadar").textContent = "Imagen del radar: " + h.toLocaleTimeString("es-AR",
    { hour: "2-digit", minute: "2-digit", timeZone: "America/Argentina/Mendoza" }) +
    ` hora Argentina (hace ${min} min). Se actualiza sola cada 2 minutos.` +
    (min > 20 ? " El radar está demorado." : "");
}

const ESCALAS = {
  dbz: [["#007000", "20"], ["#1c47e8", "35"], ["#c80f86", "39"], ["#d2883b", "45"], ["#fefa03", "51"],
        ["#fe5f05", "57"], ["#fd341c", "60"], ["#808080", "65+"]],
  granizo: [["#006400", "50 %"], ["#9acd32", "60 %"], ["#ff7f50", "70 %"], ["#ff4500", "80 %"], ["#ff0000", "90 %"]],
};
ESCALAS.dia = ESCALAS.granizo;
const BOTONES = { dbz: "capaDbz", granizo: "capaGranizo", dia: "capaDia" };
const COLOR_PROB = (p) => (ESCALAS.granizo.filter(([, t]) => parseInt(t) <= p).pop() || ESCALAS.granizo[0])[0];
let marcasGranizo = null;

function pintarEscala() {
  const caja = $("escala");
  caja.replaceChildren(...ESCALAS[tipoCapa].map(([c, t]) => {
    const s = document.createElement("span"); s.style.background = c; s.textContent = t; return s;
  }));
}

const ART = { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "America/Argentina/Mendoza" };
// El día operativo de la DACC va de 8:00 a 7:59 hora Argentina
function rangoDia() {
  if (!cfg.hora) return "desde las 8:00";
  const h = new Date(cfg.hora), hora = h.toLocaleTimeString("es-AR", ART);
  const hArg = Number(h.toLocaleString("en-US", { hour: "numeric", hourCycle: "h23", timeZone: "America/Argentina/Mendoza" }));
  return (hArg < 8 ? "desde ayer a las 8:00" : "desde las 8:00") + ` hasta las ${hora}`;
}
let sello = null;
function mostrarSello() {
  if (sello) { mapa.removeControl(sello); sello = null; }
  if (tipoCapa !== "dia") return;
  sello = L.control({ position: "topright" });
  sello.onAdd = () => {
    const d = document.createElement("div"); d.className = "sello";
    d.textContent = "🕘 Historial de hoy"; return d;
  };
  sello.addTo(mapa);
}

function pintarZonas() {
  if (marcasGranizo) { mapa.removeLayer(marcasGranizo); marcasGranizo = null; }
  const est = $("estadoCapa");
  est.hidden = tipoCapa === "dbz";
  est.classList.toggle("historico", tipoCapa === "dia");
  mostrarSello();
  if (tipoCapa === "dia") {
    est.textContent = `Historial de hoy ${rangoDia()}. Muestra todas las zonas que tuvieron probabilidad de granizo en ese lapso, aunque la tormenta ya haya pasado. Para ver lo que pasa ahora, elegí Prob. granizo.`;
    return;
  }
  if (tipoCapa !== "granizo") return;
  const zonas = cfg.zonas_granizo;
  if (!cfg.granizo) { est.textContent = "La DACC no publicó la capa de probabilidad de granizo para esta imagen."; return; }
  if (!zonas) { est.textContent = "Probabilidad de granizo de la DACC. Las zonas suelen ser chicas: acercá el mapa para verlas."; return; }
  if (!zonas.length) { est.textContent = "Sin probabilidad de granizo en este momento. El mapa queda vacío hasta que la DACC detecte riesgo."; return; }
  marcasGranizo = L.layerGroup(zonas.map((z) => L.circleMarker([z.lat, z.lon], {
    radius: 14, color: COLOR_PROB(z.prob), weight: 3, fill: true, fillColor: COLOR_PROB(z.prob), fillOpacity: 0.08, bubblingMouseEvents: false,
  }).bindTooltip(`Granizo probable: hasta ${z.prob} % (${z.km2} km²)`))).addTo(mapa);
  const max = Math.max(...zonas.map((z) => z.prob));
  est.textContent = `${zonas.length} ${zonas.length === 1 ? "zona" : "zonas"} con probabilidad de granizo (máx. ${max} %), marcadas con un círculo. Tocá un círculo para ver el detalle.`;
}

function pintarCapa() {
  const url = { dbz: cfg.dbz, granizo: cfg.granizo, dia: cfg.granizo_dia }[tipoCapa];
  for (const [t, id] of Object.entries(BOTONES)) $(id).setAttribute("aria-pressed", tipoCapa === t);
  pintarEscala();
  pintarZonas();
  if (!url) {
    if (capa) { mapa.removeLayer(capa); capa = null; }
    if (!cfg.dbz) $("horaRadar").textContent = "El radar no está disponible en este momento.";
    else mostrarHora();
    return;
  }
  const opacidad = tipoCapa === "dbz" ? 0.75 : 0.9;
  // Se precarga la imagen nueva y recién ahí se cambia, para que el mapa no parpadee
  const img = new Image();
  img.onload = () => {
    if (capa) capa.setUrl(url).setBounds(L.latLngBounds(cfg.limites)).setOpacity(opacidad);
    else capa = L.imageOverlay(url, cfg.limites, { opacity: opacidad, interactive: false }).addTo(mapa);
    mostrarHora();
  };
  img.onerror = () => mostrarHora();
  img.src = url;
}

setInterval(() => { if (!document.hidden) cargarRadar(); else mostrarHora(); }, REFRESCO_MS);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && Date.now() - ultimaConsulta > 60000) cargarRadar();
});
for (const [t, id] of Object.entries(BOTONES)) $(id).onclick = () => { tipoCapa = t; if (cfg) pintarCapa(); };

function destino(lat, lon, km, rumbo) {
  const R = 6371, d = km / R, b = rumbo * Math.PI / 180, p1 = lat * Math.PI / 180, l1 = lon * Math.PI / 180;
  const p2 = Math.asin(Math.sin(p1) * Math.cos(d) + Math.cos(p1) * Math.sin(d) * Math.cos(b));
  const l2 = l1 + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(p1), Math.cos(d) - Math.sin(p1) * Math.sin(p2));
  return [p2 * 180 / Math.PI, l2 * 180 / Math.PI];
}

function dibujarZona(lat, lon) {
  zona.forEach(z => mapa.removeLayer(z)); zona = [];
  if (!cfg) return;
  zona.push(L.circle([lat, lon], { radius: cfg.radio_km * 1000, color: "#1f5fd1", weight: 2, fillOpacity: 0.05 }).addTo(mapa));
  const [desde, hasta] = cfg.sector, alcance = cfg.radio_km + cfg.margen_km, pts = [[lat, lon]];
  for (let a = desde; a <= hasta; a += 5) pts.push(destino(lat, lon, alcance, a));
  pts.push(destino(lat, lon, alcance, hasta));
  zona.push(L.polygon(pts, { color: "#1f5fd1", weight: 1, dashArray: "4 4", fillOpacity: 0.04 }).addTo(mapa));
}

async function elegir(lat, lon, etiqueta) {
  $("msg").textContent = ""; punto = null;
  if (cfg && lat < cfg.limites[0][0]) {
    mostrarUbic("Esa zona del sur de Mendoza (sur de Malargüe) todavía no tiene cobertura de radar, así que no podríamos avisarte. Elegí un punto más al norte.", true);
    return;
  }
  if (cfg && !dentroDe(cfg.limites, lat, lon)) { mostrarUbic("Ese punto queda fuera de la cobertura del radar.", true); return; }
  mostrarUbic("Verificando que esté en Mendoza…");
  let nombreLugar = etiqueta, enMendoza = false;
  try {
    const r = await fetch(`${NOMINATIM}/reverse?format=jsonv2&lat=${lat}&lon=${lon}&zoom=14&addressdetails=1&accept-language=es`);
    const d = await r.json();
    const iso = d.address && d.address["ISO3166-2-lvl4"];
    const m = cfg.mendoza;
    enMendoza = iso ? iso === "AR-M" : (lat >= m.lat_min && lat <= m.lat_max && lon >= m.lon_min && lon <= m.lon_max);
    nombreLugar = nombreLugar || d.display_name;
  } catch (e) {
    const m = cfg.mendoza; enMendoza = lat >= m.lat_min && lat <= m.lat_max && lon >= m.lon_min && lon <= m.lon_max;
  }
  if (!enMendoza) { mostrarUbic("Ese punto no está en la provincia de Mendoza. Elegí otro.", true); return; }
  punto = { lat: +lat.toFixed(5), lon: +lon.toFixed(5) };
  if (marcador) marcador.setLatLng([lat, lon]); else marcador = L.marker([lat, lon]).addTo(mapa);
  dibujarZona(lat, lon);
  mostrarUbic(nombreLugar || "Punto elegido",
    `${punto.lat}, ${punto.lon} · el círculo es la zona cercana y la cuña, el margen hacia el oeste/suroeste.`);
  $("btnSuscribir").disabled = false;
}

// Siempre textContent: el nombre del lugar viene de Nominatim y no se interpreta como HTML
function mostrarUbic(texto, detalleOError) {
  const u = $("ubic"); u.textContent = texto;
  const error = detalleOError === true;
  if (typeof detalleOError === "string") {
    u.appendChild(document.createElement("br"));
    const s = document.createElement("small"); s.textContent = detalleOError; u.appendChild(s);
  }
  u.style.color = error ? "var(--error)" : "";
}

function el(tag, texto, attrs) {
  const e = document.createElement(tag); if (texto) e.textContent = texto;
  Object.assign(e, attrs || {}); return e;
}

mapa.on("click", e => elegir(e.latlng.lat, e.latlng.lng));

async function buscar() {
  const q = $("buscar").value.trim(); if (!q) return;
  const m = cfg.mendoza;
  const url = `${NOMINATIM}/search?format=jsonv2&countrycodes=ar&bounded=1&limit=6&accept-language=es` +
              `&viewbox=${m.lon_min},${m.lat_max},${m.lon_max},${m.lat_min}&q=${encodeURIComponent(q)}`;
  $("resultados").replaceChildren(el("li", "Buscando…"));
  try {
    const lista = await (await fetch(url)).json();
    $("resultados").replaceChildren(...(lista.length ? [] : [el("li", "Sin resultados dentro de Mendoza.")]));
    lista.forEach(x => {
      const li = document.createElement("li"); li.textContent = x.display_name;
      li.onclick = () => { $("resultados").replaceChildren(); mapa.setView([+x.lat, +x.lon], 13); elegir(+x.lat, +x.lon, x.display_name); };
      $("resultados").appendChild(li);
    });
  } catch (e) { $("resultados").replaceChildren(el("li", "La búsqueda no respondió. Probá hacer clic en el mapa.")); }
}
$("btnBuscar").onclick = buscar;
$("buscar").addEventListener("keydown", e => { if (e.key === "Enter") buscar(); });

$("btnGps").onclick = () => {
  if (!navigator.geolocation) return mostrarUbic("Tu navegador no permite ubicar el dispositivo.", true);
  mostrarUbic("Buscando tu ubicación…");
  navigator.geolocation.getCurrentPosition(
    p => { mapa.setView([p.coords.latitude, p.coords.longitude], 13); elegir(p.coords.latitude, p.coords.longitude, "Tu ubicación actual"); },
    () => mostrarUbic("No pude obtener tu ubicación. Buscala o hacé clic en el mapa.", true),
    { enableHighAccuracy: true, timeout: 10000 });
};

// --- Canales: Web Push del navegador y/o app ntfy ------------------------------
const UA = navigator.userAgent;
const esIOS = /iPhone|iPad|iPod/.test(UA) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const instalada = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const pushSoportado = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const versionIOS = (() => { const m = UA.match(/OS (\d+)_(\d+)/); return m ? +m[1] + +m[2] / 100 : null; })();
let clavePush = null;

function base64AUint8(b64) {
  const s = atob((b64 + "=".repeat((4 - b64.length % 4) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(s, c => c.charCodeAt(0));
}

async function prepararCanales() {
  let disponible = false;
  try { const k = await (await fetch("/api/push/clave")).json(); disponible = k.disponible; clavePush = k.publica; } catch (e) {}
  const push = $("canalPush"), ntfy = $("canalNtfy"), nota = $("notaPush"), guia = $("guiaIos");
  const usable = disponible && pushSoportado && (!esIOS || instalada);
  push.checked = usable; push.disabled = !usable; ntfy.checked = !usable;
  if (pushSoportado && !esIOS) navigator.serviceWorker.register("/sw.js").catch(() => {});
  if (esIOS && instalada && pushSoportado) navigator.serviceWorker.register("/sw.js").catch(() => {});
  if (!disponible) { nota.textContent = "Todavía no disponible en el servidor. Usá la app ntfy."; return; }
  if (esIOS && versionIOS && versionIOS < 16.04) {
    nota.textContent = `Tu ${/iPad/.test(UA) ? "iPad" : "iPhone"} tiene iOS ${Math.floor(versionIOS)}: las notificaciones web necesitan iOS 16.4 o posterior. Usá la app ntfy o actualizá el sistema.`;
    return;
  }
  if (esIOS && !instalada) {
    nota.textContent = "En iPhone primero hay que agregar la página a la pantalla de inicio.";
    guia.hidden = false;
    guia.replaceChildren(el("b", "Para recibir avisos en el iPhone sin instalar apps:"),
      el("ol", "", {}));
    const ol = guia.querySelector("ol");
    ol.style.margin = "6px 0 0"; ol.style.paddingLeft = "20px";
    ["Tocá Compartir (el cuadrado con la flecha hacia arriba) en la barra de Safari.",
     "Elegí \"Agregar a inicio\" y confirmá.",
     "Abrí \"Granizo MZA\" desde el ícono nuevo, elegí tu lugar y tocá Activar avisos.",
     "Aceptá el permiso de notificaciones cuando lo pida."].forEach(t => ol.appendChild(el("li", t)));
    guia.appendChild(el("small", "Necesita iOS 16.4 o posterior. Si preferís no agregarla, usá la app ntfy."));
    return;
  }
  if (!pushSoportado) { nota.textContent = "Este navegador no permite notificaciones web. Usá la app ntfy."; return; }
  if (Notification.permission === "denied") {
    push.checked = false; ntfy.checked = true;
    nota.textContent = "Bloqueaste las notificaciones de este sitio. Habilitalas en la configuración del navegador o usá ntfy.";
  } else {
    nota.textContent = "Sin instalar nada. Vas a tener que aceptar el permiso.";
  }
}

async function suscripcionPush() {
  const permiso = await Notification.requestPermission();
  if (permiso !== "granted") throw new Error("No se dio permiso para notificaciones. Podés usar la app ntfy.");
  const reg = await navigator.serviceWorker.register("/sw.js");
  await navigator.serviceWorker.ready;
  const existente = await reg.pushManager.getSubscription();
  const sub = existente || await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: base64AUint8(clavePush) });
  return sub.toJSON();
}

$("btnSuscribir").onclick = async () => {
  const quierePush = $("canalPush").checked, quiereNtfy = $("canalNtfy").checked;
  const m = $("msg");
  if (!punto) {
    m.className = "msg error"; m.textContent = "Primero elegí tu lugar: buscalo, usá tu ubicación o tocá el mapa.";
    mostrarUbic("Falta elegir tu lugar: buscalo, usá tu ubicación o tocá el mapa.", true);
    $("buscar").scrollIntoView({ behavior: "smooth", block: "center" }); $("buscar").focus({ preventScroll: true });
    return;
  }
  if (!quierePush && !quiereNtfy) { m.className = "msg error"; m.textContent = "Elegí al menos una forma de recibir los avisos."; return; }
  const cuerpo = { ...punto, nombre: $("nombre").value.trim() || "Mi ubicación", ntfy: quiereNtfy };
  $("btnSuscribir").disabled = true; m.className = "msg"; m.textContent = quierePush ? "Pidiendo permiso…" : "Guardando…";
  try {
    if (quierePush) { cuerpo.push = await suscripcionPush(); m.textContent = "Guardando…"; }
    const r = await fetch("/api/suscripciones", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(cuerpo) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "No se pudo guardar.");
    m.className = "msg ok"; m.textContent = "";
    if (d.push) m.append(d.push_confirmado ? "Listo: te mandamos una notificación de prueba a este dispositivo. " :
                         "Listo: los avisos van a llegar a este dispositivo. ");
    if (d.ntfy_topic) {
      m.append("En la app ntfy suscribite a este tema privado: ", el("code", d.ntfy_topic), " (o abrí ",
        el("a", "ntfy.sh/" + d.ntfy_topic, { href: "https://ntfy.sh/" + encodeURIComponent(d.ntfy_topic), target: "_blank", rel: "noopener noreferrer" }),
        ").");
    }
    m.append(el("br"), "Guardá tu código: ", el("code", d.id), ". Sirve para ver el historial y darte de baja." +
      (d.ntfy_topic ? " No compartas el tema: quien lo tenga puede leer tus avisos." : ""));
    if (d.ntfy_topic) {
      const paso = el("div", "Paso siguiente: abrí ntfy, tocá + y pegá el tema. ", { className: "paso" });
      const copiar = el("button", "Copiar tema", { className: "sec", type: "button" });
      copiar.onclick = async () => {
        try { await navigator.clipboard.writeText(d.ntfy_topic); copiar.textContent = "Copiado ✓"; }
        catch (e) { copiar.textContent = "Copialo a mano"; }
      };
      paso.appendChild(copiar); m.appendChild(paso);
    }
    $("codigoBaja").value = d.id;
    guardarMiLugar({ id: d.id, nombre: cuerpo.nombre, lat: cuerpo.lat, lon: cuerpo.lon });
  } catch (e) { m.className = "msg error"; m.textContent = e.message; $("btnSuscribir").disabled = false; }
};
prepararCanales();

const TIPOS = {
  alerta: (h) => h.nivel === 2 ? "🔴 Alerta crítica de granizo" : "🟠 Alerta preventiva de tormenta",
  anticipada: (h) => `⏱️ Tormenta en camino (llegada estimada en ${h.llegada_min} min)`,
  fin: () => "🟢 Fin de alerta",
};

$("btnHistorial").onclick = async () => {
  const id = $("codigoBaja").value.trim(); if (!id) return;
  const lista = $("historial"); lista.replaceChildren();
  const r = await fetch("/api/suscripciones/" + encodeURIComponent(id), { cache: "no-store" });
  const d = await r.json().catch(() => ({}));
  $("msgBaja").className = "msg " + (r.ok ? "ok" : "error");
  if (!r.ok) { $("msgBaja").textContent = r.status === 429 ? "Demasiados intentos. Probá en una hora." : "No encontré ese código."; return; }
  $("msgBaja").textContent = `${d.nombre}: ` + (d.nivel_activo ? "alerta vigente." : "sin alerta vigente.") +
    (d.historial.length ? "" : " Todavía no hubo avisos.");
  for (const h of d.historial) {
    const det = [h.dbz_max ? `${h.dbz_max} dBZ` : "", h.granizo_max ? `granizo ${h.granizo_max}%` : "",
                 h.rayos ? `${h.rayos} rayos` : "", h.vel_kmh ? `${h.vel_kmh} km/h` : ""].filter(Boolean).join(" · ");
    const cuando = new Date(h.momento).toLocaleString("es-AR", { dateStyle: "short", timeStyle: "short", timeZone: "America/Argentina/Mendoza" });
    const li = el("li", (TIPOS[h.tipo] || (() => h.tipo))(h));
    li.appendChild(el("small", cuando + (det ? " · " + det : "")));
    lista.appendChild(li);
  }
};

$("btnBaja").onclick = async () => {
  const id = $("codigoBaja").value.trim(); if (!id) return;
  const r = await fetch("/api/suscripciones/" + encodeURIComponent(id), { method: "DELETE" });
  $("msgBaja").className = "msg " + (r.ok ? "ok" : "error");
  $("historial").replaceChildren();
  if (r.ok && (miLugar() || {}).id === id) localStorage.removeItem(CLAVE_MI_LUGAR);
  $("msgBaja").textContent = r.ok ? "Listo, ya no vas a recibir avisos." : (r.status === 429 ? "Demasiados intentos. Probá en una hora." : "No encontré ese código.");
};

cargarRadar().then(restaurarMiLugar);

// --- Lo que se recuerda en este dispositivo ------------------------------------
// Se guarda en el navegador (en iPhone, en la app agregada a inicio): el código no sale de acá.
const CLAVE_MI_LUGAR = "granizo.mi_lugar";
function miLugar() { try { return JSON.parse(localStorage.getItem(CLAVE_MI_LUGAR)); } catch (e) { return null; } }
function guardarMiLugar(x) { try { localStorage.setItem(CLAVE_MI_LUGAR, JSON.stringify(x)); } catch (e) {} }

async function recuperarPorPush() {
  // Para quien se suscribió antes de que la app recordara el lugar: se recupera con la
  // suscripción de notificaciones que ya tiene este dispositivo
  try {
    if (!("serviceWorker" in navigator) || Notification.permission !== "granted") return null;
    const reg = await navigator.serviceWorker.getRegistration();
    const sub = reg && await reg.pushManager.getSubscription();
    if (!sub) return null;
    const r = await fetch("/api/suscripciones/recuperar", { method: "POST", headers: { "Content-Type": "application/json" },
                                                            body: JSON.stringify({ endpoint: sub.endpoint }) });
    if (!r.ok) return null;
    const x = await r.json(); guardarMiLugar(x); return x;
  } catch (e) { return null; }
}

async function restaurarMiLugar() {
  const x = miLugar() || await recuperarPorPush();
  if (!x || !x.id) return;
  $("codigoBaja").value = x.id;
  if (cfg && typeof x.lat === "number") {
    if (marcador) marcador.setLatLng([x.lat, x.lon]); else marcador = L.marker([x.lat, x.lon]).addTo(mapa);
    dibujarZona(x.lat, x.lon);
    mapa.setView([x.lat, x.lon], 10);
    mostrarUbic(`Tu lugar con avisos activos: ${x.nombre || "Mi ubicación"}`,
      "Lo recordamos en este dispositivo. Abajo, en Mis avisos, ves el historial.");
  }
  $("btnHistorial").click();
}

// --- Avisos guardados por el service worker al llegar cada notificación --------
async function avisosGuardados() {
  try {
    const r = await (await caches.open("granizo-avisos")).match("/_avisos.json");
    return r ? await r.json() : [];
  } catch (e) { return []; }
}

function cuandoTexto(iso) {
  return new Date(iso).toLocaleString("es-AR", { dateStyle: "short", timeStyle: "short", timeZone: "America/Argentina/Mendoza" });
}

async function mostrarAvisos() {
  const lista = await avisosGuardados();
  if (!lista.length) return false;
  const [ultimo, ...previos] = lista;
  const titulo = el("p", ultimo.titulo); titulo.style.fontWeight = "700"; titulo.style.margin = "4px 0 0";
  $("avisoActual").replaceChildren(titulo,
    el("p", cuandoTexto(ultimo.momento) + " hora Argentina", { className: "aviso-hora" }),
    el("p", ultimo.detalle, { className: "aviso-detalle" }));
  $("avisosPreviosTitulo").hidden = !previos.length;
  $("avisosPrevios").replaceChildren(...previos.map((a) => {
    const li = el("li", a.titulo);
    li.appendChild(el("small", cuandoTexto(a.momento) + " · " + (a.detalle || "").split("\n")[0].replace(/^•\s*/, "")));
    return li;
  }));
  if (!$("avisos").open) $("avisos").showModal();
  $("btnAvisos").hidden = false;
  return true;
}
$("cerrarAvisos").onclick = () => $("avisos").close();
$("avisos").addEventListener("click", (e) => { if (e.target === $("avisos")) $("avisos").close(); });
$("btnAvisos").onclick = mostrarAvisos;
avisosGuardados().then((l) => { $("btnAvisos").hidden = !l.length; });

// Al tocar la notificación se abre la app con ?aviso=1, o el service worker le avisa a la app ya abierta
if (new URLSearchParams(location.search).has("aviso")) {
  history.replaceState(null, "", "/");
  mostrarAvisos();
}
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.addEventListener("message", (e) => {
    if (e.data && e.data.tipo === "aviso") mostrarAvisos();
  });
}


// --- Ayuda no invasiva: globos (i) y ventana "¿Cómo funciona?"
const globo = $("globo");
let globoDe = null;
function mostrarGlobo(btn) {
  globo.textContent = btn.dataset.ayuda; globo.hidden = false; globoDe = btn;
  const r = btn.getBoundingClientRect(), w = Math.min(280, window.innerWidth - 16);
  globo.style.left = Math.max(8, Math.min(r.left, window.innerWidth - w - 8)) + "px";
  globo.style.top = (r.bottom + 6) + "px";
}
function ocultarGlobo() { globo.hidden = true; globoDe = null; }
document.querySelectorAll("button.info").forEach(b => {
  b.addEventListener("mouseenter", () => mostrarGlobo(b));
  b.addEventListener("mouseleave", ocultarGlobo);
  b.addEventListener("focus", () => mostrarGlobo(b));
  b.addEventListener("blur", ocultarGlobo);
  b.addEventListener("click", e => { e.preventDefault(); e.stopPropagation(); globoDe === b ? ocultarGlobo() : mostrarGlobo(b); });
});
document.addEventListener("click", ocultarGlobo);
document.addEventListener("keydown", e => { if (e.key === "Escape") ocultarGlobo(); });
window.addEventListener("scroll", ocultarGlobo, true);

const ayuda = $("ayuda");
function abrirAyuda() { ayuda.showModal(); }
$("btnAyuda").onclick = abrirAyuda;
$("cerrarAyuda").onclick = () => ayuda.close();
ayuda.addEventListener("click", e => { if (e.target === ayuda) ayuda.close(); });   // tocar afuera cierra
