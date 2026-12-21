"use strict";
const NOMINATIM = "https://nominatim.openstreetmap.org";
const $ = (id) => document.getElementById(id);
const ZONA_ART = "America/Argentina/Mendoza";
let cfg = null, punto = null, marcador = null, zona = [], capa = null, tipoCapa = "dbz", verReportes = true;

// Íconos de Lucide del sprite de index.html
function icono(nombre, clase) {
  const ns = "http://www.w3.org/2000/svg";
  const s = document.createElementNS(ns, "svg"); s.setAttribute("class", "ic" + (clase ? " " + clase : ""));
  s.setAttribute("aria-hidden", "true");
  const u = document.createElementNS(ns, "use"); u.setAttribute("href", "#i-" + nombre); s.appendChild(u);
  return s;
}
function el(tag, texto, attrs) {
  const e = document.createElement(tag); if (texto) e.textContent = texto;
  Object.assign(e, attrs || {}); return e;
}
const cuandoTexto = (iso) => new Date(iso).toLocaleString("es-AR", { dateStyle: "short", timeStyle: "short", hourCycle: "h23", timeZone: ZONA_ART });
const ART = { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: ZONA_ART };

// --- Mapa y radar ----------------------------------------------------------------
const mapa = L.map("mapa", { minZoom: 7, zoomControl: false }).setView([-33.4, -68.6], 8);
L.control.zoom({ position: "topright" }).addTo(mapa);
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
  const primeraVez = !cfg, cambio = !cfg || cfg.dbz !== nuevo.dbz || cfg.granizo !== nuevo.granizo || cfg.granizo_dia !== nuevo.granizo_dia || cfg.granizo_ayer !== nuevo.granizo_ayer;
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
  cargarReportes();
}

function mostrarHora() {
  if (!cfg || !cfg.hora) return;
  const h = new Date(cfg.hora), min = Math.round((Date.now() - h) / 60000);
  if (tipoCapa === "dia") { $("horaRadar").textContent = `Probabilidad de granizo acumulada ${rangoDia()}.`; return; }
  if (tipoCapa === "ayer") {   // la DACC a veces deja de publicar el acumulado a la noche: se muestra hasta qué hora llega
    const fin = cfg.granizo_ayer_hora ? new Date(cfg.granizo_ayer_hora).toLocaleTimeString("es-AR", ART) : null;
    $("horaRadar").textContent = `Probabilidad de granizo acumulada ayer, desde las 8:00${fin ? ` hasta las ${fin}` : ""}.`; return;
  }
  $("horaRadar").textContent = (tipoCapa === "dbz" ? "Intensidad del radar (dBZ)" : "Probabilidad de granizo") +
    " · " + h.toLocaleTimeString("es-AR", ART) + (min > 20 ? ` · demorado ${min} min` : ` · hace ${min} min`);
}

// Escala del radar con números y colores; arriba, en palabras, los mismos cortes que usan las alertas (48 y 57 dBZ)
const ESCALAS = {
  dbz: [["#007000", "20", 1], ["#1c47e8", "35", 1], ["#c80f86", "39", 1], ["#d2883b", "45"], ["#fac431", "48"], ["#fefa03", "51"],
        ["#fe9a58", "54"], ["#fe5f05", "57"], ["#fd341c", "60", 1], ["#808080", "65+", 1]],
  granizo: [["#006400", "50 %", 1], ["#9acd32", "60 %"], ["#ff7f50", "70 %"], ["#ff4500", "80 %", 1], ["#ff0000", "90 %", 1]],
};
ESCALAS.dia = ESCALAS.ayer = ESCALAS.granizo;
const GRUPOS_DBZ = [["Débil", 4, "g1"], ["Fuerte", 3, "g2"], ["Granizo", 3, "g3"]];
const NOMBRES_CAPA = { dbz: "Lluvia y tormentas", granizo: "Granizo probable", dia: "Granizo de hoy", ayer: "Granizo de ayer" };
const COLOR_PROB = (p) => (ESCALAS.granizo.filter(([, t]) => parseInt(t) <= p).pop() || ESCALAS.granizo[0])[0];
let marcasGranizo = null;

function pintarEscala() {
  const lista = ESCALAS[tipoCapa], caja = $("escala"), grupos = $("grupos");
  caja.style.gridTemplateColumns = `repeat(${lista.length}, 1fr)`;
  caja.replaceChildren(...lista.map(([c, t, claro]) => el("span", t, { className: claro ? "claro" : "", style: `background:${c}` })));
  grupos.hidden = tipoCapa !== "dbz";
  grupos.style.gridTemplateColumns = GRUPOS_DBZ.map(([, n]) => n + "fr").join(" ");
  grupos.replaceChildren(...GRUPOS_DBZ.map(([t, , c]) => el("span", t, { className: c })));
  $("cajaEscala").setAttribute("aria-label", tipoCapa === "dbz"
    ? "Escala: débil de 20 a 45 dBZ, fuerte de 48 a 54, granizo de 57 en adelante"
    : "Escala: probabilidad de granizo de 50 % a 90 % o más");
}

// El día operativo de la DACC va de 8:00 a 7:59 hora Argentina
function rangoDia() {
  const ref = cfg.granizo_dia_hora || cfg.hora;
  if (!ref) return "desde las 8:00";
  const h = new Date(ref), hora = h.toLocaleTimeString("es-AR", ART);
  const hArg = Number(h.toLocaleString("en-US", { hour: "numeric", hourCycle: "h23", timeZone: ZONA_ART }));
  return (hArg < 8 ? "desde ayer a las 8:00" : "desde las 8:00") + ` hasta las ${hora}`;
}
let sello = null;
function mostrarSello() {
  if (sello) { mapa.removeControl(sello); sello = null; }
  if (tipoCapa !== "dia" && tipoCapa !== "ayer") return;
  sello = L.control({ position: "topright" });
  sello.onAdd = () => { const d = el("div", "", { className: "sello" }); d.append(icono("history", "s"), tipoCapa === "dia" ? "Historial de hoy" : "Historial de ayer"); return d; };
  sello.addTo(mapa);
}

function pintarZonas() {
  if (marcasGranizo) { mapa.removeLayer(marcasGranizo); marcasGranizo = null; }
  const est = $("estadoCapa");
  est.hidden = tipoCapa === "dbz";
  est.classList.toggle("historico", tipoCapa === "dia" || tipoCapa === "ayer");
  mostrarSello();
  if (tipoCapa === "dia") {
    est.textContent = cfg.granizo_dia ? "No es en vivo: incluye tormentas que ya pasaron."
                                      : "La DACC todavía no publicó el acumulado de hoy.";
    return;
  }
  if (tipoCapa === "ayer") {
    est.textContent = cfg.granizo_ayer ? "No es en vivo: muestra dónde hubo probabilidad de granizo ayer."
                                       : "La DACC no tiene publicado el acumulado de ayer.";
    return;
  }
  if (tipoCapa !== "granizo") return;
  const zonas = cfg.zonas_granizo;
  if (!cfg.granizo) { est.textContent = "La DACC no publicó esta capa para la imagen actual."; return; }
  if (!zonas) { est.textContent = "Las zonas suelen ser chicas: acercá el mapa para verlas."; return; }
  if (!zonas.length) { est.textContent = "Sin probabilidad de granizo en este momento."; return; }
  marcasGranizo = L.layerGroup(zonas.map((z) => L.circleMarker([z.lat, z.lon], {
    radius: 14, color: COLOR_PROB(z.prob), weight: 3, fill: true, fillColor: COLOR_PROB(z.prob), fillOpacity: 0.08, bubblingMouseEvents: false,
  }).bindTooltip(`Granizo probable: hasta ${z.prob} % (${z.km2} km²)`))).addTo(mapa);
  const max = Math.max(...zonas.map((z) => z.prob));
  est.textContent = `${zonas.length} ${zonas.length === 1 ? "zona" : "zonas"} con granizo probable (máx. ${max} %). Tocá un círculo para ver el detalle.`;
}

function pintarCapa() {
  const url = { dbz: cfg.dbz, granizo: cfg.granizo, dia: cfg.granizo_dia, ayer: cfg.granizo_ayer }[tipoCapa];
  $("nombreCapa").textContent = NOMBRES_CAPA[tipoCapa];
  document.querySelectorAll("#menuCapas [data-capa]").forEach(b => b.setAttribute("aria-checked", b.dataset.capa === tipoCapa));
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

setInterval(() => {
  if (!document.hidden) { cargarRadar(); if (actual) cargarSuscripcion(actual.id, true); } else mostrarHora();
}, REFRESCO_MS);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && Date.now() - ultimaConsulta > 60000) { cargarRadar(); if (actual) cargarSuscripcion(actual.id, true); }
});

// Selector de capa: un botón sobre el mapa que abre un menú corto
function abrirMenuCapas(abrir) {
  $("menuCapas").hidden = !abrir; $("btnCapas").setAttribute("aria-expanded", abrir);
  if (abrir) $("menuCapas").querySelector('[aria-checked="true"]').focus();
}
$("capaReportes").onclick = () => {
  verReportes = !verReportes; $("capaReportes").setAttribute("aria-checked", verReportes);
  abrirMenuCapas(false); $("btnCapas").focus(); pintarReportes();
};
$("btnCapas").onclick = (e) => { e.stopPropagation(); abrirMenuCapas($("menuCapas").hidden); };
document.querySelectorAll("#menuCapas [data-capa]").forEach(b => b.onclick = () => {
  tipoCapa = b.dataset.capa; abrirMenuCapas(false); $("btnCapas").focus(); if (cfg) pintarCapa();
});
document.addEventListener("click", (e) => { if (!$("menuCapas").hidden && !$("menuCapas").contains(e.target)) abrirMenuCapas(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("menuCapas").hidden) { abrirMenuCapas(false); $("btnCapas").focus(); } });
L.DomEvent.disableClickPropagation($("btnCapas")); L.DomEvent.disableClickPropagation($("menuCapas"));
L.DomEvent.disableClickPropagation(document.querySelector(".buscador")); L.DomEvent.disableClickPropagation($("cajaEscala"));
L.DomEvent.disableScrollPropagation($("menuCapas")); L.DomEvent.disableScrollPropagation(document.querySelector(".buscador"));

// --- Reportes de usuarios ---------------------------------------------------------
// Aparecen si el radar vio una tormenta fuerte cerca a esa hora, o si hay dos reportes
// independientes cerca ("sin confirmar por radar"). Nunca disparan alertas.
let reportes = [], marcasReportes = null, reportesActivos = true;
const TAMANO = { arveja: "chico (arveja)", uva: "mediano (uva)", nuez: "grande (nuez o más)" };
const haceTexto = (m) => m < 60 ? `hace ${Math.max(1, m)} min` : `hace ${Math.round(m / 60)} h`;

async function cargarReportes() {
  try {
    const r = await fetch("/api/reportes");
    if (!r.ok) return;
    const d = await r.json();
    reportes = d.reportes || [];
    reportesActivos = d.activo !== false;
  } catch (e) { return; }
  // Interruptor del servidor: si los reportes están pausados, no se ofrece reportar ni la capa
  $("capaReportes").hidden = $("sepReportes").hidden = !reportesActivos;
  document.querySelector(".reportar").hidden = !reportesActivos;
  pintarReportes();
}
function pintarReportes() {
  if (marcasReportes) { mapa.removeLayer(marcasReportes); marcasReportes = null; }
  const est = $("estadoReportes");
  est.hidden = !verReportes || !reportes.length;
  if (!verReportes || !reportes.length) return;
  marcasReportes = L.layerGroup(reportes.map((x) => {
    const radar = x.conf === "radar";
    const pin = el("div", "", { className: "pin-reporte" + (radar ? "" : " sin") });
    pin.appendChild(icono(radar ? "cloud-hail" : "circle-dashed"));
    const quien = x.otros ? `${x.otros + 1} reportes cerca` : "1 reporte";
    const conf = radar ? `El radar lo confirma: ${x.prob ? `granizo ${x.prob} %` : `${x.dbz} dBZ`} cerca`
                       : "Sin confirmar por radar";
    return L.marker([x.lat, x.lon], { icon: L.divIcon({ className: "", html: pin.outerHTML, iconSize: [30, 30], iconAnchor: [15, 15] }),
      keyboard: true, title: "Reporte de granizo" })
      .bindPopup(`<b>Granizo ${TAMANO[x.tam] || ""}</b><br>${haceTexto(x.hace_min)} · ${quien}<br>${conf}.<br><small>Reporte de usuarios, no oficial.</small>`,
                 { className: "popup-reporte", maxWidth: 240, autoPanPaddingTopLeft: [12, 90] });
  })).addTo(mapa);
  const n = reportes.length;
  est.replaceChildren(icono("users"), `${n} ${n === 1 ? "reporte" : "reportes"} de usuarios en 3 h · no oficiales`);
}

const dlgReporte = $("reportar");
let reportarDesde = null;
function pintarBotonReporte(d) {
  reportarDesde = d.reportar_desde || null;
  const nota = $("notaReportar");
  $("btnReportar").disabled = !!reportarDesde;
  nota.textContent = reportarDesde
    ? `Vas a poder reportar desde el ${cuandoTexto(reportarDesde)} (24 h después de activar las alertas, para evitar reportes falsos).`
    : "";
}
$("btnReportar").onclick = () => {
  if (!actual || reportarDesde) return;
  $("formReporte").reset(); $("msgReporte").textContent = ""; $("btnEnviarReporte").disabled = false;
  $("dondeLugar").textContent = "En " + actual.nombre;
  dlgReporte.showModal();
};
$("cerrarReportar").onclick = () => dlgReporte.close();
dlgReporte.addEventListener("click", e => { if (e.target === dlgReporte) dlgReporte.close(); });
function posicionActual() {
  return new Promise((ok, mal) => {
    if (!navigator.geolocation) return mal(new Error("Este dispositivo no permite usar la ubicación."));
    navigator.geolocation.getCurrentPosition((p) => ok({ lat: p.coords.latitude, lon: p.coords.longitude }),
      () => mal(new Error("No pude obtener tu ubicación. Elegí \"En mi lugar\".")), { enableHighAccuracy: true, timeout: 10000 });
  });
}
$("formReporte").onsubmit = async (e) => {
  e.preventDefault();
  const f = new FormData($("formReporte")), m = $("msgReporte");
  if (!f.get("tam")) { m.className = "msg error"; m.textContent = "Elegí el tamaño del granizo."; return; }
  const cuerpo = { codigo: actual.id, tam: f.get("tam"), cuando: f.get("cuando") };
  $("btnEnviarReporte").disabled = true; m.className = "msg"; m.textContent = "Comparando con el radar…";
  try {
    if (f.get("donde") === "gps") Object.assign(cuerpo, await posicionActual());
    const r = await fetch("/api/reportes", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(cuerpo) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || "No se pudo enviar el reporte.");
    m.className = "msg ok"; m.replaceChildren(icono(d.conf === "radar" ? "badge-check" : "circle-dashed", "s"), " ", d.mensaje);
    cargarReportes();
  } catch (err) { m.className = "msg error"; m.textContent = err.message; $("btnEnviarReporte").disabled = false; }
};

function destino(lat, lon, km, rumbo) {
  const R = 6371, d = km / R, b = rumbo * Math.PI / 180, p1 = lat * Math.PI / 180, l1 = lon * Math.PI / 180;
  const p2 = Math.asin(Math.sin(p1) * Math.cos(d) + Math.cos(p1) * Math.sin(d) * Math.cos(b));
  const l2 = l1 + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(p1), Math.cos(d) - Math.sin(p1) * Math.sin(p2));
  return [p2 * 180 / Math.PI, l2 * 180 / Math.PI];
}

function dibujarZona(lat, lon) {
  zona.forEach(z => mapa.removeLayer(z)); zona = [];
  if (!cfg) return;
  zona.push(L.circle([lat, lon], { radius: cfg.radio_km * 1000, color: "#1b55c4", weight: 2, fillOpacity: 0.05 }).addTo(mapa));
  const [desde, hasta] = cfg.sector, alcance = cfg.radio_km + cfg.margen_km, pts = [[lat, lon]];
  for (let a = desde; a <= hasta; a += 5) pts.push(destino(lat, lon, alcance, a));
  pts.push(destino(lat, lon, alcance, hasta));
  zona.push(L.polygon(pts, { color: "#1b55c4", weight: 1, dashArray: "4 4", fillOpacity: 0.04 }).addTo(mapa));
}
// Marcador con el ícono map-pin de Lucide, igual que en el resto de la página
const ICONO_LUGAR = L.divIcon({ className: "pin-lugar", iconSize: [36, 36], iconAnchor: [18, 34],
  html: '<svg class="ic" aria-hidden="true"><use href="#i-map-pin"/></svg>' });
function ponerMarcador(lat, lon) {
  if (marcador) marcador.setLatLng([lat, lon]); else marcador = L.marker([lat, lon], { keyboard: false, icon: ICONO_LUGAR }).addTo(mapa);
  dibujarZona(lat, lon);
}

// --- Elegir el lugar ---------------------------------------------------------------
async function elegir(lat, lon, etiqueta) {
  // Con un lugar activo, elegir otro punto abre la edición con ese punto
  if (modo === "activo") entrarEdicion();
  abrirTarjeta(true);
  $("msg").textContent = ""; punto = null;
  if (cfg && lat < cfg.limites[0][0]) {
    mostrarUbic("Esa zona del sur de Mendoza (sur de Malargüe) todavía no tiene radar, así que no podríamos avisarte. Elegí un punto más al norte.", true);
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
    nombreLugar = nombreLugar || corto(d.display_name);
  } catch (e) {
    const m = cfg.mendoza; enMendoza = lat >= m.lat_min && lat <= m.lat_max && lon >= m.lon_min && lon <= m.lon_max;
  }
  if (!enMendoza) { mostrarUbic("Ese punto no está en la provincia de Mendoza. Elegí otro.", true); return; }
  punto = { lat: +lat.toFixed(5), lon: +lon.toFixed(5) };
  ponerMarcador(lat, lon);
  centrarVisible(lat, lon);
  mostrarUbic(nombreLugar || "Punto elegido", `${punto.lat.toFixed(3)} · ${punto.lon.toFixed(3)}`);
  if (modo === "nuevo") $("nombre").focus({ preventScroll: true });
}
// "Calle 123, Barrio, Distrito, Departamento, Mendoza, M5500, Argentina" → las dos primeras partes
const corto = (t) => (t || "").split(",").map(s => s.trim()).filter(s => s && !/^(Argentina|Mendoza|M?\d{4}\w*)$/.test(s)).slice(0, 2).join(", ");

// Siempre textContent: el nombre del lugar viene de Nominatim y no se interpreta como HTML
function mostrarUbic(texto, detalleOError) {
  const u = $("ubic"), error = detalleOError === true;
  u.className = "elegido" + (error ? " error" : (typeof detalleOError === "string" ? " listo" : ""));
  const cuerpo = el("span");
  if (typeof detalleOError === "string") cuerpo.append(el("b", texto), el("small", detalleOError)); else cuerpo.textContent = texto;
  u.replaceChildren(icono(error ? "circle-alert" : "map-pin"), cuerpo);
}

mapa.on("click", e => elegir(e.latlng.lat, e.latlng.lng));

async function buscar() {
  const q = $("buscar").value.trim(); if (!q || !cfg) return;
  const m = cfg.mendoza;
  const url = `${NOMINATIM}/search?format=jsonv2&countrycodes=ar&bounded=1&limit=6&accept-language=es` +
              `&viewbox=${m.lon_min},${m.lat_max},${m.lon_max},${m.lat_min}&q=${encodeURIComponent(q)}`;
  const res = $("resultados");
  res.replaceChildren(el("li", "Buscando…"));
  try {
    const lista = await (await fetch(url)).json();
    res.replaceChildren(...(lista.length ? [] : [el("li", "Sin resultados dentro de Mendoza.")]));
    lista.forEach(x => {
      const li = el("li", "", { tabIndex: 0, role: "option" });
      li.append(icono("map-pin", "s"), el("span", x.display_name));
      const ir = () => { res.replaceChildren(); $("buscar").blur(); mapa.setView([+x.lat, +x.lon], 13); elegir(+x.lat, +x.lon, corto(x.display_name)); };
      li.onclick = ir; li.onkeydown = (e) => { if (e.key === "Enter") ir(); };
      res.appendChild(li);
    });
  } catch (e) { res.replaceChildren(el("li", "La búsqueda no respondió. Probá tocando el mapa.")); }
}
// Nominatim no permite autocompletar: se busca al tocar Buscar en el teclado (Enter)
$("buscar").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); buscar(); } if (e.key === "Escape") $("resultados").replaceChildren(); });
$("buscar").addEventListener("input", () => { if (!$("buscar").value) $("resultados").replaceChildren(); });

$("btnGps").onclick = () => {
  if (!navigator.geolocation) return mostrarUbic("Tu navegador no permite ubicar el dispositivo.", true);
  abrirTarjeta(true);
  mostrarUbic("Buscando tu ubicación…");
  navigator.geolocation.getCurrentPosition(
    p => { mapa.setView([p.coords.latitude, p.coords.longitude], 13); elegir(p.coords.latitude, p.coords.longitude, "Tu ubicación actual"); },
    () => mostrarUbic("No pude obtener tu ubicación. Buscala o tocá el mapa.", true),
    { enableHighAccuracy: true, timeout: 10000 });
};

// --- Canales: notificaciones del dispositivo (Web Push) y/o app ntfy -------------------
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
function mostrarOtras(abrir) { $("otrasOpciones").hidden = !abrir; $("btnOtras").setAttribute("aria-expanded", abrir); }
$("btnOtras").onclick = () => mostrarOtras($("otrasOpciones").hidden);

async function prepararCanales() {
  let disponible = false;
  try { const k = await (await fetch("/api/push/clave")).json(); disponible = k.disponible; clavePush = k.publica; } catch (e) {}
  const push = $("canalPush"), ntfy = $("canalNtfy"), nota = $("notaPush"), guia = $("guiaIos");
  const usable = disponible && pushSoportado && (!esIOS || instalada);
  push.checked = usable; push.disabled = !usable; ntfy.checked = !usable;
  if (!usable) mostrarOtras(true);
  if (pushSoportado && (!esIOS || instalada)) navigator.serviceWorker.register("/sw.js").catch(() => {});
  if (!disponible) { nota.textContent = "Todavía no disponible. Usá la app ntfy."; return; }
  if (esIOS && versionIOS && versionIOS < 16.04) {
    nota.textContent = `Tu ${/iPad/.test(UA) ? "iPad" : "iPhone"} tiene iOS ${Math.floor(versionIOS)}: hace falta iOS 16.4 o posterior. Usá la app ntfy o actualizá el sistema.`;
    return;
  }
  if (esIOS && !instalada) {
    nota.textContent = "En iPhone primero hay que agregar la página a la pantalla de inicio.";
    guia.hidden = false;
    const ol = el("ol");
    ["Tocá Compartir (el cuadrado con la flecha hacia arriba) en la barra de Safari.",
     "Elegí \"Agregar a inicio\" y confirmá.",
     "Abrí \"GranizoCheck\" desde el ícono nuevo, elegí tu lugar y tocá Activar alertas.",
     "Aceptá el permiso de notificaciones cuando lo pida."].forEach(t => ol.appendChild(el("li", t)));
    guia.replaceChildren(el("b", "Para recibir avisos en el iPhone sin instalar apps:"), ol,
      el("small", "Si preferís no agregarla, usá la app ntfy."));
    return;
  }
  if (!pushSoportado) { nota.textContent = "Este navegador no permite notificaciones. Usá la app ntfy."; return; }
  if (Notification.permission === "denied") {
    push.checked = false; ntfy.checked = true; mostrarOtras(true);
    nota.textContent = "Bloqueaste las notificaciones de este sitio. Habilitalas en el navegador o usá ntfy.";
  }
}

async function suscripcionPush() {
  const permiso = await Notification.requestPermission();
  if (permiso !== "granted") throw new Error("No se dio permiso para notificaciones. Podés usar la app ntfy (en Otras opciones).");
  const reg = await navigator.serviceWorker.register("/sw.js");
  await navigator.serviceWorker.ready;
  const existente = await reg.pushManager.getSubscription();
  const sub = existente || await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: base64AUint8(clavePush) });
  return sub.toJSON();
}

// --- Tarjeta del lugar: nuevo, activo (acordeón) o editando -------------------------
let modo = "nuevo", actual = null, abierta = true;

function abrirTarjeta(abrir) {
  // En el celular la tarjeta siempre está abierta: lo que se abre o se cierra es la hoja
  if (esMovil()) { ponerHoja(abrir ? "media" : "baja"); abrir = true; }
  abierta = abrir;
  $("cuerpo").hidden = !abrir;
  $("cabeza").setAttribute("aria-expanded", abrir);
  $("flecha").replaceChildren(icono(abrir ? "chevron-up" : "chevron-down"));
}
$("cabeza").onclick = () => {
  if (hojaArrastrada) return;
  if (esMovil()) ponerHoja(hoja === "baja" ? "media" : "baja");
  else if (modo === "activo") abrirTarjeta(!abierta);
};

// --- Hoja deslizable (solo celular) --------------------------------------------------
// Baja: solo la cabeza de la tarjeta (y el último aviso). Media: mitad de pantalla. Alta: casi toda.
const movil = window.matchMedia("(max-width: 899px)");
const esMovil = () => movil.matches;
let hoja = "media", hojaArrastrada = false;
const raiz = document.documentElement, appEl = document.querySelector(".app"), hojaEl = $("hoja");

function alturasHoja() {
  const alto = window.innerHeight, techo = alto - 64;
  // La baja se mide sobre el contenido: hasta la cabeza de la tarjeta (lugar y estado) y, si hay
  // una alerta vigente, también el resumen con el último aviso
  const c = $("contenidoHoja"), scroll = c.scrollTop; c.scrollTop = 0;
  const tope = hojaEl.getBoundingClientRect().top;
  const conAlerta = /alerta-/.test($("tarjeta").className);
  const ultimo = conAlerta && !$("tResumen").hidden ? $("tResumen") : $("cabeza");
  const baja = Math.round(ultimo.getBoundingClientRect().bottom - tope + 14);
  c.scrollTop = scroll;
  return { baja: Math.min(Math.max(baja, 96), techo), media: Math.round(alto * 0.52), alta: techo };
}
function altoHoja(px) {
  raiz.style.setProperty("--hoja", px + "px");
  appEl.classList.toggle("hoja-alta", px > window.innerHeight * 0.62);
}
function ponerHoja(estado) {
  if (!esMovil()) return;
  hoja = estado;
  const a = alturasHoja();
  altoHoja(a[estado]);
  hojaEl.classList.toggle("baja", estado === "baja");
  $("asa").setAttribute("aria-expanded", estado !== "baja");
  $("flecha").replaceChildren(icono(estado === "baja" ? "chevron-up" : "chevron-down"));
  if (estado === "baja") $("contenidoHoja").scrollTop = 0;
}
// Centra el punto en la parte del mapa que no tapa la hoja
function centrarVisible(lat, lon, zoom) {
  if (!esMovil()) { if (zoom) mapa.setView([lat, lon], zoom); return; }
  // Abajo tapan la hoja, la escala y el botón de capas; arriba, el buscador
  const z = zoom || mapa.getZoom(), px = parseFloat(getComputedStyle(raiz).getPropertyValue("--hoja")) || 0;
  const pie = appEl.classList.contains("hoja-alta") ? 0 : document.querySelector(".pie-mapa").offsetHeight + 12;
  const p = mapa.project([lat, lon], z).add([0, (px + pie - 70) / 2]);
  mapa.setView(mapa.unproject(p, z), z);
}

(function arrastreHoja() {
  let y0 = null, h0 = 0, ultY = 0, ultT = 0, vel = 0;
  const empezar = (e) => {
    if (!esMovil() || (e.button !== undefined && e.button !== 0)) return;
    y0 = e.clientY; h0 = hojaEl.getBoundingClientRect().height; ultY = e.clientY; ultT = e.timeStamp; vel = 0;
    hojaArrastrada = false;
    e.currentTarget.setPointerCapture(e.pointerId);
  };
  const mover = (e) => {
    if (y0 === null) return;
    const dy = e.clientY - y0;
    if (!hojaArrastrada && Math.abs(dy) < 6) return;
    if (!hojaArrastrada) { hojaArrastrada = true; appEl.classList.add("arrastrando"); hojaEl.classList.remove("baja"); }
    const a = alturasHoja();
    altoHoja(Math.max(a.baja - 30, Math.min(a.alta, h0 - dy)));
    const dt = e.timeStamp - ultT; if (dt > 0) vel = (e.clientY - ultY) / dt;   // px/ms, + hacia abajo
    ultY = e.clientY; ultT = e.timeStamp;
  };
  const soltar = () => {
    if (y0 === null) return;
    y0 = null;
    if (!hojaArrastrada) return;
    appEl.classList.remove("arrastrando");
    const a = alturasHoja(), h = hojaEl.getBoundingClientRect().height;
    const orden = ["baja", "media", "alta"];
    let destino;
    if (vel < -0.5) destino = orden.find(k => a[k] > h + 10) || "alta";                 // gesto rápido hacia arriba
    else if (vel > 0.5) destino = [...orden].reverse().find(k => a[k] < h - 10) || "baja"; // gesto rápido hacia abajo
    else destino = orden.reduce((m, k) => Math.abs(a[k] - h) < Math.abs(a[m] - h) ? k : m, "baja");
    ponerHoja(destino);
    setTimeout(() => { hojaArrastrada = false; }, 0);   // que el click de la cabeza no se dispare al soltar
  };
  for (const zona of [$("asa"), $("cabeza")]) {
    zona.addEventListener("pointerdown", empezar);
    zona.addEventListener("pointermove", mover);
    zona.addEventListener("pointerup", soltar);
    zona.addEventListener("pointercancel", soltar);
  }
  $("asa").onclick = () => { if (!hojaArrastrada) ponerHoja(hoja === "baja" ? "media" : "baja"); };
  movil.addEventListener("change", () => { if (esMovil()) ponerHoja(hoja); else { raiz.style.removeProperty("--hoja"); appEl.classList.remove("hoja-alta"); abrirTarjeta(modo !== "activo"); } });
  window.addEventListener("resize", () => { if (esMovil() && !hojaArrastrada) ponerHoja(hoja); });
})();

function avisoFlotante(texto) {
  const a = $("avisoFlotante"); if (!esMovil()) return;
  a.textContent = texto; a.hidden = false;
  clearTimeout(avisoFlotante.t); avisoFlotante.t = setTimeout(() => { a.hidden = true; }, 6000);
}

function ponerModo(m) {
  modo = m;
  const activo = m === "activo", editando = m === "editando", nuevo = m === "nuevo";
  $("intro").hidden = !nuevo;
  $("formLugar").hidden = activo;
  $("detalle").hidden = !activo;
  $("bloqueCanales").hidden = !nuevo;
  $("btnSuscribir").hidden = !nuevo;
  $("btnTengoCodigo").hidden = !nuevo;
  if (!nuevo) { $("bloqueCodigo").hidden = true; $("btnTengoCodigo").setAttribute("aria-expanded", false); }
  $("notaEdicion").hidden = !editando;
  $("accionesEdicion").hidden = !editando;
  $("cabeza").disabled = !activo && !esMovil();
  $("flecha").hidden = !activo && !esMovil();
  $("msg").textContent = "";
  if (nuevo) {
    $("tarjeta").className = "tarjeta";
    $("tNombre").textContent = "Tu lugar"; $("tDonde").textContent = "Elegilo en el mapa y activá las alertas";
    $("tEstado").hidden = true; $("tResumen").hidden = true; $("fichaIcono").setAttribute("href", "#i-map-pin");
    abrirTarjeta(true);
  }
}

const NIVELES = [
  ["n0", "cloud-sun", "Sin alertas vigentes"],
  ["n1", "cloud-lightning", "Tormenta fuerte"],
  ["n2", "cloud-hail", "Granizo probable"],
];
const sinPrefijo = (t) => (t || "").replace(/^(Departamento|Distrito)\s+/i, "");

function evento(h) {
  if (h.tipo === "alerta" && h.nivel === 2) return ["cloud-hail", "rojo", "Granizo probable"];
  if (h.tipo === "alerta") return ["cloud-lightning", "ambar", "Tormenta fuerte"];
  if (h.tipo === "anticipada") return ["timer", "azul", `Tormenta en camino${h.llegada_min ? ` (llegaría en ~${h.llegada_min} min)` : ""}`];
  if (h.tipo === "fin") return ["cloud-sun", "verde", "Fin de alerta"];
  if (h.tipo === "cambio") return ["map-pin", "azul", h.titulo || "Lugar cambiado"];
  return ["info", "", h.tipo];
}
const detalleEvento = (h, sinRayos) => [h.granizo_max ? `granizo ${h.granizo_max} %` : "", h.dbz_max ? `${h.dbz_max} dBZ` : "",
  h.rayos && !sinRayos ? `${h.rayos} rayos` : "", h.vel_kmh ? `${h.vel_kmh} km/h` : ""].filter(Boolean).join(" · ");
const mayus = (t) => t.replace(/^./, (c) => c.toUpperCase());

function pintarActivo(d) {
  const nivel = Math.max(0, Math.min(2, d.nivel_activo || 0));
  const [clase, ic, texto] = NIVELES[nivel];
  $("tarjeta").className = "tarjeta" + (nivel ? " alerta-" + nivel : "");
  $("fichaIcono").setAttribute("href", "#i-" + (nivel ? ic : "map-pin"));
  $("tNombre").textContent = d.nombre;
  $("tDonde").textContent = [sinPrefijo(d.distrito), sinPrefijo(d.departamento)].filter(Boolean).join(", ") || "Mendoza";
  const est = $("tEstado"); est.hidden = false; est.className = "pastilla " + clase; est.replaceChildren(icono(ic, "s"), texto);
  // Resumen: el último aviso, en una línea
  const res = $("tResumen"), ultimo = d.historial[0];
  if (ultimo) {
    const [, , titulo] = evento(ultimo), det = detalleEvento(ultimo, true), meta = el("span", "", { className: "meta" });
    meta.append(icono("clock", "s"), cuandoTexto(ultimo.momento));
    if (ultimo.rayos) meta.append(" · ", icono("zap", "s"), `${ultimo.rayos} rayos`);
    const cabeza = nivel && ultimo.llegada_min ? `Llegaría en ~${ultimo.llegada_min} min` : (nivel ? "" : "Último aviso: ") + titulo;
    res.replaceChildren(el("b", cabeza), ...(det && nivel ? [el("span", mayus(det))] : []), meta);
  } else res.replaceChildren(el("span", "Todavía no hubo avisos para este lugar."));
  res.hidden = false;
  // Historial completo
  const lista = $("historial");
  lista.replaceChildren(...(d.historial.length ? d.historial.map((h) => {
    const [i, color, titulo] = evento(h), det = detalleEvento(h);
    const li = el("li"); const txt = el("div", titulo);
    txt.appendChild(el("small", cuandoTexto(h.momento) + (det ? " · " + det : "")));
    li.append(icono(i, color), txt); return li;
  }) : [el("li", "Todavía no hubo avisos.", { className: "vacio" })]));
  const canales = [d.push ? "notificaciones en el dispositivo donde las activaste" : "", d.ntfy ? "app ntfy" : ""].filter(Boolean);
  $("tCanal").textContent = canales.length ? canales.join(" y ").replace(/^./, c => c.toUpperCase()) + "." : "—";
  $("codigoTexto").textContent = d.id;
  pintarBotonReporte(d);
  if (esMovil() && hoja === "baja") ponerHoja("baja");   // la altura baja cambia si empieza o termina una alerta
}

async function cargarSuscripcion(id, silencioso) {
  const r = await fetch("/api/suscripciones/" + encodeURIComponent(id), { cache: "no-store" }).catch(() => null);
  if (!r) return false;
  const d = await r.json().catch(() => ({}));
  if (r.status === 404) {              // la dieron de baja desde otro dispositivo
    if ((miLugar() || {}).id === id) localStorage.removeItem(CLAVE_MI_LUGAR);
    if (actual && actual.id === id) { actual = null; ponerModo("nuevo"); }
    return false;
  }
  if (!r.ok) return false;
  d.id = id;
  actual = { id, nombre: d.nombre, lat: d.lat, lon: d.lon };
  guardarMiLugar(actual);
  if (modo !== "editando") {
    const primera = modo !== "activo";
    ponerModo("activo"); pintarActivo(d);
    if (primera && !silencioso) abrirTarjeta(false);
    if (cfg && primera) { ponerMarcador(d.lat, d.lon); centrarVisible(d.lat, d.lon, 10); }
  }
  return true;
}

$("btnSuscribir").onclick = async () => {
  const quierePush = $("canalPush").checked, quiereNtfy = $("canalNtfy").checked;
  const m = $("msg");
  if (!punto) {
    m.className = "msg error"; m.textContent = "Primero elegí tu lugar: buscalo arriba del mapa, usá tu ubicación o tocá el mapa.";
    mostrarUbic("Falta elegir tu lugar.", true);
    $("buscar").focus();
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
    guardarMiLugar({ id: d.id, nombre: cuerpo.nombre, lat: cuerpo.lat, lon: cuerpo.lon });
    await cargarSuscripcion(d.id, true);
    abrirTarjeta(!!d.ntfy_topic);     // con ntfy queda abierta para mostrar el tema
    if (!d.ntfy_topic) avisoFlotante(d.push_confirmado ? "Alertas activadas. Te mandamos una notificación de prueba." : "Alertas activadas en este dispositivo.");
    const aviso = $("msgBaja"); aviso.className = "msg ok"; aviso.textContent = "";
    if (d.push) aviso.append(d.push_confirmado ? "Listo: te mandamos una notificación de prueba. " : "Listo: los avisos van a llegar a este dispositivo. ");
    if (d.ntfy_topic) {
      aviso.append("En la app ntfy tocá + y pegá este tema privado: ", el("code", d.ntfy_topic), ". No lo compartas: quien lo tenga puede leer tus avisos.");
      const copiar = el("button", "", { className: "secundario", type: "button" }); copiar.style.marginTop = "8px";
      copiar.append(icono("copy", "s"), "Copiar tema");
      copiar.onclick = async () => {
        try { await navigator.clipboard.writeText(d.ntfy_topic); copiar.replaceChildren(icono("check", "s"), "Copiado"); }
        catch (e) { copiar.textContent = "Copialo a mano"; }
      };
      aviso.append(el("br"), copiar);
    }
  } catch (e) { m.className = "msg error"; m.textContent = e.message; }
  $("btnSuscribir").disabled = false;
};

// Editar: mismo código, mismas notificaciones; solo cambia el lugar o el nombre
function entrarEdicion() {
  if (!actual) return;
  ponerModo("editando"); abrirTarjeta(true);
  punto = { lat: actual.lat, lon: actual.lon };
  $("nombre").value = actual.nombre;
  mostrarUbic("Lugar actual", "Buscá otro, usá tu ubicación o tocá el mapa para cambiarlo.");
}
$("btnEditar").onclick = entrarEdicion;
$("btnCancelar").onclick = () => {
  ponerModo("activo"); abrirTarjeta(true);
  if (actual) { ponerMarcador(actual.lat, actual.lon); cargarSuscripcion(actual.id, true); }
};
$("btnGuardar").onclick = async () => {
  const m = $("msg");
  if (!punto) { m.className = "msg error"; m.textContent = "Elegí un lugar válido en el mapa."; return; }
  $("btnGuardar").disabled = true; m.className = "msg"; m.textContent = "Guardando…";
  try {
    const r = await fetch("/api/suscripciones/" + encodeURIComponent(actual.id), { method: "PATCH",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...punto, nombre: $("nombre").value.trim() || "Mi ubicación" }) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(r.status === 429 ? "Demasiados cambios. Probá en una hora." : (d.error || "No se pudo guardar."));
    actual = { id: actual.id, nombre: d.nombre, lat: d.lat, lon: d.lon }; guardarMiLugar(actual);
    ponerModo("activo"); await cargarSuscripcion(actual.id, true); abrirTarjeta(true);
    $("msgBaja").className = "msg ok"; $("msgBaja").textContent = "Listo, ahora vigilamos " + d.nombre + ".";
  } catch (e) { m.className = "msg error"; m.textContent = e.message; }
  $("btnGuardar").disabled = false;
};

// Eliminar: pide un segundo toque para confirmar (sin ventanas del navegador)
let confirmarBaja = null;
$("btnBaja").onclick = async () => {
  const b = $("btnBaja");
  if (!confirmarBaja) {
    b.querySelector("span").textContent = "Tocá de nuevo para confirmar";
    confirmarBaja = setTimeout(() => { confirmarBaja = null; b.querySelector("span").textContent = "Eliminar lugar y dejar de recibir alertas"; }, 5000);
    return;
  }
  clearTimeout(confirmarBaja); confirmarBaja = null;
  b.querySelector("span").textContent = "Eliminar lugar y dejar de recibir alertas";
  const id = actual && actual.id; if (!id) return;
  const r = await fetch("/api/suscripciones/" + encodeURIComponent(id), { method: "DELETE" });
  if (!r.ok && r.status !== 404) { $("msgBaja").className = "msg error"; $("msgBaja").textContent = r.status === 429 ? "Demasiados intentos. Probá en una hora." : "No se pudo eliminar."; return; }
  localStorage.removeItem(CLAVE_MI_LUGAR); actual = null; punto = null;
  if (marcador) { mapa.removeLayer(marcador); marcador = null; } zona.forEach(z => mapa.removeLayer(z)); zona = [];
  ponerModo("nuevo"); mostrarUbic("Todavía no elegiste un lugar.");
  $("nombre").value = "";
  $("msg").className = "msg ok"; $("msg").textContent = "Listo, ya no vas a recibir alertas.";
};

$("btnCopiar").onclick = async () => {
  try { await navigator.clipboard.writeText(actual.id); $("btnCopiar").replaceChildren(icono("check", "s"), el("span", "Copiado")); }
  catch (e) { $("btnCopiar").replaceChildren(el("span", "Copialo a mano")); }
  setTimeout(() => $("btnCopiar").replaceChildren(icono("copy", "s"), el("span", "Copiar")), 2500);
};

// Desde otro dispositivo: con el código se ve el mismo lugar y su historial
$("btnTengoCodigo").onclick = () => {
  const abrir = $("bloqueCodigo").hidden; $("bloqueCodigo").hidden = !abrir;
  $("btnTengoCodigo").setAttribute("aria-expanded", abrir); if (abrir) $("codigoBaja").focus();
};
async function verCodigo() {
  const id = $("codigoBaja").value.trim(); if (!id) return;
  const m = $("msgCodigo"); m.className = "msg"; m.textContent = "Buscando…";
  const ok = await cargarSuscripcion(id, true);
  if (ok) { m.textContent = ""; $("codigoBaja").value = ""; abrirTarjeta(true); }
  else { m.className = "msg error"; m.textContent = "No encontré ese código."; }
}
$("btnVerCodigo").onclick = verCodigo;
$("codigoBaja").addEventListener("keydown", e => { if (e.key === "Enter") verCodigo(); });

// --- Lo que se recuerda en este dispositivo ------------------------------------------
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
  if (x && x.id) await cargarSuscripcion(x.id);
}

// --- Avisos guardados por el service worker al llegar cada notificación --------------
async function avisosGuardados() {
  try {
    const r = await (await caches.open("granizo-avisos")).match("/_avisos.json");
    return r ? await r.json() : [];
  } catch (e) { return []; }
}
// Los títulos del push traen un emoji al principio; en la página va el ícono de Lucide
const sinEmoji = (t) => (t || "").replace(/[\p{Extended_Pictographic}\uFE0F]\s*/gu, "").replace(/^[^\p{L}\p{N}]+/u, "");
function iconoAviso(t) {
  const x = (t || "").toLowerCase();
  if (x.includes("granizo") && !x.includes("fin")) return ["cloud-hail", "rojo"];
  if (x.includes("camino")) return ["timer", "azul"];
  if (x.includes("fin")) return ["cloud-sun", "verde"];
  if (x.includes("tormenta")) return ["cloud-lightning", "ambar"];
  return ["bell-ring", "azul"];
}

async function mostrarAvisos() {
  const lista = await avisosGuardados();
  if (!lista.length) return false;
  const [ultimo, ...previos] = lista;
  const titulo = el("p", "", { className: "aviso-titulo" });
  titulo.append(icono(...iconoAviso(ultimo.titulo)), sinEmoji(ultimo.titulo));
  $("avisoActual").replaceChildren(titulo,
    el("p", cuandoTexto(ultimo.momento) + " hora Argentina", { className: "aviso-hora" }),
    el("p", (ultimo.detalle || "").replace(/[\p{Extended_Pictographic}\uFE0F]\s*/gu, ""), { className: "aviso-detalle" }));
  $("avisosPreviosTitulo").hidden = !previos.length;
  $("avisosPrevios").replaceChildren(...previos.map((a) => {
    const li = el("li"), txt = el("div", sinEmoji(a.titulo));
    txt.appendChild(el("small", cuandoTexto(a.momento) + " · " + sinEmoji((a.detalle || "").split("\n")[0].replace(/^•\s*/, ""))));
    li.append(icono(...iconoAviso(a.titulo)), txt); return li;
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
    if (e.data && e.data.tipo === "aviso") { mostrarAvisos(); if (actual) cargarSuscripcion(actual.id, true); }
  });
}

// --- Ayuda no invasiva: globos (i) y ventana "Cómo funciona" ---------------------------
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
$("btnAyuda").onclick = () => ayuda.showModal();
$("cerrarAyuda").onclick = () => ayuda.close();
ayuda.addEventListener("click", e => { if (e.target === ayuda) ayuda.close(); });   // tocar afuera cierra

prepararCanales();
ponerModo("nuevo");
cargarRadar().then(restaurarMiLugar);
