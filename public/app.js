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
  const primeraVez = !cfg, cambio = !cfg || cfg.dbz !== nuevo.dbz || cfg.granizo !== nuevo.granizo;
  cfg = nuevo;
  if (primeraVez) {
    const m = cfg.mendoza;
    mapa.setMaxBounds(L.latLngBounds([m.lat_min, m.lon_min], [m.lat_max, m.lon_max]).pad(0.15));
  }
  if (cambio) pintarCapa(); else mostrarHora();
}

function mostrarHora() {
  if (!cfg || !cfg.hora) return;
  const h = new Date(cfg.hora), min = Math.round((Date.now() - h) / 60000);
  $("horaRadar").textContent = "Imagen del radar: " + h.toLocaleTimeString("es-AR",
    { hour: "2-digit", minute: "2-digit", timeZone: "America/Argentina/Mendoza" }) +
    ` hora Argentina (hace ${min} min). Se actualiza sola cada 2 minutos.` +
    (min > 20 ? " El radar está demorado." : "");
}

function pintarCapa() {
  const url = tipoCapa === "dbz" ? cfg.dbz : cfg.granizo;
  $("capaDbz").style.fontWeight = tipoCapa === "dbz" ? 800 : 500;
  $("capaGranizo").style.fontWeight = tipoCapa === "granizo" ? 800 : 500;
  if (!url) {
    if (capa) { mapa.removeLayer(capa); capa = null; }
    $("horaRadar").textContent = "El radar no está disponible en este momento."; return;
  }
  // Se precarga la imagen nueva y recién ahí se cambia, para que el mapa no parpadee
  const img = new Image();
  img.onload = () => {
    if (capa) capa.setUrl(url).setBounds(L.latLngBounds(cfg.limites));
    else capa = L.imageOverlay(url, cfg.limites, { opacity: 0.75, interactive: false }).addTo(mapa);
    mostrarHora();
  };
  img.onerror = () => mostrarHora();
  img.src = url;
}

setInterval(() => { if (!document.hidden) cargarRadar(); else mostrarHora(); }, REFRESCO_MS);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && Date.now() - ultimaConsulta > 60000) cargarRadar();
});
$("capaDbz").onclick = () => { tipoCapa = "dbz"; pintarCapa(); };
$("capaGranizo").onclick = () => { tipoCapa = "granizo"; pintarCapa(); };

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
  $("msg").textContent = ""; $("btnSuscribir").disabled = true;
  if (cfg && !dentroDe(cfg.limites, lat, lon)) { mostrarUbic("Ese punto queda fuera de la cobertura del radar.", true); return; }
  mostrarUbic("Verificando que esté en Mendoza…");
  let nombreLugar = etiqueta, enMendoza = false;
  try {
    const r = await fetch(`${NOMINATIM}/reverse?format=jsonv2&lat=${lat}&lon=${lon}&zoom=14&addressdetails=1&accept-language=es`);
    const d = await r.json();
    enMendoza = d.address && d.address["ISO3166-2-lvl4"] === "AR-M";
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

$("btnSuscribir").onclick = async () => {
  const cuerpo = { ...punto, nombre: $("nombre").value.trim() || "Mi ubicación" };
  $("btnSuscribir").disabled = true; $("msg").className = "msg"; $("msg").textContent = "Guardando…";
  try {
    const r = await fetch("/api/suscripciones", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(cuerpo) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "No se pudo guardar.");
    const m = $("msg"); m.className = "msg ok"; m.textContent = "";
    m.append("Listo. En la app ntfy tocá + y suscribite a este tema privado: ", el("code", d.ntfy_topic),
      " (o abrí ", el("a", "ntfy.sh/" + d.ntfy_topic,
        { href: "https://ntfy.sh/" + encodeURIComponent(d.ntfy_topic), target: "_blank", rel: "noopener noreferrer" }),
      ").");
    m.append(el("br"), "Guardá tu código: ", el("code", d.id),
      ". Sirve para ver el historial y darte de baja. No compartas el tema: quien lo tenga puede leer tus avisos.");
    const paso = el("div", "Paso siguiente: abrí ntfy, tocá + y pegá el tema. ", { className: "paso" });
    const copiar = el("button", "Copiar tema", { className: "sec", type: "button" });
    copiar.onclick = async () => {
      try { await navigator.clipboard.writeText(d.ntfy_topic); copiar.textContent = "Copiado ✓"; }
      catch (e) { copiar.textContent = "Copialo a mano"; }
    };
    paso.appendChild(copiar); m.appendChild(paso);
    $("codigoBaja").value = d.id;
  } catch (e) { $("msg").className = "msg error"; $("msg").textContent = e.message; $("btnSuscribir").disabled = false; }
};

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
  $("msgBaja").textContent = r.ok ? "Listo, ya no vas a recibir avisos." : (r.status === 429 ? "Demasiados intentos. Probá en una hora." : "No encontré ese código.");
};

cargarRadar();


// --- Ayuda no invasiva: globos ⓘ, ventana "¿Cómo funciona?" y aviso de primera visita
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
function cerrarPrimeraVez() { $("primeraVez").hidden = true; try { localStorage.setItem("granizo_ayuda_vista", "1"); } catch (e) {} }
function abrirAyuda() { ayuda.showModal(); cerrarPrimeraVez(); }
$("btnAyuda").onclick = abrirAyuda;
$("abrirAyuda2").onclick = abrirAyuda;
$("cerrarAyuda").onclick = () => ayuda.close();
$("cerrarPrimeraVez").onclick = cerrarPrimeraVez;
ayuda.addEventListener("click", e => { if (e.target === ayuda) ayuda.close(); });   // tocar afuera cierra
try { if (!localStorage.getItem("granizo_ayuda_vista")) $("primeraVez").hidden = false; } catch (e) {}
