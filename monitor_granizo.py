#!/usr/bin/env python3
"""
monitor_granizo.py - Alerta temprana de granizo con el radar de la Dirección de
Agricultura y Contingencias Climáticas (DACC) de Mendoza.

En cada ejecución:
  1. Lee el índice del radar interactivo (file_list.json) y baja las dos capas
     georreferenciadas más recientes: reflectividad (_dbz.png) y probabilidad
     de granizo (_granizo.png). Se actualizan cada 2 minutos.
     Si fallan, usa latest.gif como respaldo (georreferencia aproximada).
  2. Para cada ubicación vigilada (latitud/longitud dentro de Mendoza) arma una
     zona: un círculo cercano + un margen extra hacia el oeste/suroeste.
  3. Busca núcleos agrupados (no píxeles sueltos):
       Nivel 1 (preventiva): reflectividad >= 48 dBZ  o  prob. granizo >= 50 %
       Nivel 2 (crítica):    reflectividad >= 57 dBZ  o  prob. granizo >= 70 %
  4. Aplica cooldown por ubicación y avisa por Telegram y/o ntfy.sh con la
     imagen recortada.

Uso:
  python monitor_granizo.py                     # una ejecución (GitHub Actions / cron)
  python monitor_granizo.py --sin-enviar        # analiza sin mandar nada
  python monitor_granizo.py --bucle 2           # corre cada 2 min (PC / Raspberry)
  python monitor_granizo.py --dbz a.png --granizo b.png   # archivos locales
  python monitor_granizo.py --probar-notificaciones

Ubicaciones: variables VIGIA_LAT / VIGIA_LON (una) o VIGIAS (JSON con varias,
cada una con su propio canal). Se eligen en el mapa de docs/index.html.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw
from scipy import ndimage

log = logging.getLogger("granizo")
AQUI = Path(__file__).resolve().parent
HORA_ARG = timezone(timedelta(hours=-3))  # Argentina no usa horario de verano

BASE_WEB = "https://www2.contingencias.mendoza.gov.ar/radar/web"
URL_GIF = "https://www2.contingencias.mendoza.gov.ar/radar/latest.gif"

# ---------------------------------------------------------------------------
# Georreferencia del radar interactivo (copiada del visor: L.imageOverlay en
# Web Mercator). Origen -34,-68; 450 km al N, 250 km al S, E y O.
# ---------------------------------------------------------------------------
_O_LAT, _O_LON = -34.00, -68.00
_KM_LAT, _KM_LON, _NUDGE = 110.924, 92.425, 0.046
LAT_S = _O_LAT - 250 / _KM_LAT + _NUDGE
LAT_N = _O_LAT + 450 / _KM_LAT + _NUDGE
LON_O = _O_LON - 250 / _KM_LON
LON_E = _O_LON + 250 / _KM_LON
# Caja de la provincia que usa el propio visor para aceptar el GPS
MENDOZA = {"lat_min": -37.65, "lat_max": -31.95, "lon_min": -70.65, "lon_max": -66.40}

# Paletas (valor desde, RGB), leídas del visor el 2026-12-08.
PALETA_DBZ_PNG = [
    (70, (211, 211, 211)), (65, (128, 128, 128)), (60, (253, 52, 28)), (57, (254, 95, 5)),
    (54, (254, 154, 88)), (51, (254, 250, 3)), (48, (250, 196, 49)), (45, (210, 136, 59)),
    (42, (192, 100, 135)), (39, (200, 15, 134)), (36, (110, 13, 198)), (35, (28, 71, 232)),
    (30, (8, 127, 219)), (20, (0, 112, 0)), (10, (0, 90, 0)), (5, (72, 61, 139)),
]
PALETA_GRANIZO = [
    (90, (255, 0, 0)), (80, (255, 69, 0)), (70, (255, 127, 80)), (60, (154, 205, 50)), (50, (0, 100, 0)),
]
# latest.gif (respaldo): misma escala salvo dos colores; tiene marca de agua y ejes
PALETA_DBZ_GIF = list(PALETA_DBZ_PNG)
PALETA_DBZ_GIF[1] = (65, (190, 190, 190))
PALETA_DBZ_GIF[5] = (51, (255, 253, 1))
GIF_AREA_MAPA = (5, 56, 562, 804)
# png = A + (gif - B) * escala ; ajustado con 3 núcleos del 08/12/2026 (error ~3 px)
GIF_A, GIF_B, GIF_ESCALA = (214.0, 451.0), (284.0, 494.0), (0.74, 0.708)

CONFIG_POR_DEFECTO = {
    "radio_km": 15,                 # zona cercana
    "margen_aguas_arriba_km": 30,   # extra en el sector de donde llegan las tormentas
    "sector_desde_grados": 190,     # 180 = S, 270 = O
    "sector_hasta_grados": 290,
    "nivel1_dbz": 48, "nivel2_dbz": 57,
    "nivel1_granizo": 50, "nivel2_granizo": 70,
    "min_px_dbz_nivel1": 10, "min_px_dbz_nivel2": 4, "min_px_granizo": 3,
    "cooldown_nivel1_min": 45, "cooldown_nivel2_min": 20,
    "aviso_fin_tras_min": 30,
    "imagen_vieja_min": 20,
    "fallos_para_avisar": 6,        # consultas fallidas seguidas -> "monitor sin datos"
    "timeout_s": 20, "reintentos": 3,
    "tolerancia_color": 30,
    "archivo_estado": "estado/estado.json",
}


# ---------------------------------------------------------------------------
# Geometría
# ---------------------------------------------------------------------------
def _merc(lat: float) -> float:
    return math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def latlon_a_px(lat: float, lon: float, ancho: int = 500, alto: int = 700) -> tuple[float, float]:
    x = (lon - LON_O) / (LON_E - LON_O) * ancho
    y = (_merc(LAT_N) - _merc(lat)) / (_merc(LAT_N) - _merc(LAT_S)) * alto
    return x, y


def px_a_latlon(x: float, y: float, ancho: int = 500, alto: int = 700) -> tuple[float, float]:
    lon = LON_O + x / ancho * (LON_E - LON_O)
    m = _merc(LAT_N) - y / alto * (_merc(LAT_N) - _merc(LAT_S))
    return math.degrees(2 * math.atan(math.exp(m)) - math.pi / 2), lon


def distancia_km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2 +
         math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(a))


def rumbo(lat1, lon1, lat2, lon2) -> float:
    """Rumbo desde el punto 1 hacia el 2 (0=N, 90=E)."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def validar_ubicacion(lat: float, lon: float) -> str | None:
    if not (MENDOZA["lat_min"] <= lat <= MENDOZA["lat_max"] and MENDOZA["lon_min"] <= lon <= MENDOZA["lon_max"]):
        return "está fuera de la provincia de Mendoza"
    if not (LAT_S <= lat <= LAT_N and LON_O <= lon <= LON_E):
        return "está fuera de la cobertura de la imagen del radar (extremo sur de la provincia)"
    return None


PUNTOS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
          "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]


def cardinal(grados: float) -> str:
    return PUNTOS[int((grados + 11.25) // 22.5) % 16]


# ---------------------------------------------------------------------------
# Configuración y ubicaciones
# ---------------------------------------------------------------------------
@dataclass
class Vigia:
    nombre: str
    lat: float
    lon: float
    ntfy_topic: str | None = None
    telegram_chat_id: str | None = None

    @property
    def clave(self) -> str:
        return hashlib.sha1(f"{self.nombre}|{self.lat:.4f}|{self.lon:.4f}".encode()).hexdigest()[:10]


def cargar_config(ruta: Path | None) -> dict:
    cfg = dict(CONFIG_POR_DEFECTO)
    if ruta and ruta.is_file():
        with open(ruta, encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if not k.startswith("_")})
    return cfg


def cargar_vigias() -> list[Vigia]:
    vigias: list[Vigia] = []
    texto = os.environ.get("VIGIAS", "").strip()
    if texto:
        for v in json.loads(texto):
            vigias.append(Vigia(nombre=v.get("nombre") or "Ubicación", lat=float(v["lat"]), lon=float(v["lon"]),
                                ntfy_topic=v.get("ntfy_topic"), telegram_chat_id=v.get("telegram_chat_id")))
    lat, lon = os.environ.get("VIGIA_LAT", "").strip(), os.environ.get("VIGIA_LON", "").strip()
    if lat and lon:
        vigias.append(Vigia(nombre=os.environ.get("NOMBRE_LUGAR", "").strip() or "tu ubicación",
                            lat=float(lat), lon=float(lon)))
    validas = []
    for v in vigias:
        problema = validar_ubicacion(v.lat, v.lon)
        if problema:
            log.error("La ubicación '%s' %s; se ignora.", v.nombre, problema)
        else:
            validas.append(v)
    return validas


# ---------------------------------------------------------------------------
# Descarga
# ---------------------------------------------------------------------------
@dataclass
class Capas:
    """Valores en la grilla del PNG (700 filas x 500 columnas): dBZ y % de granizo (0 = nada)."""
    dbz: np.ndarray
    granizo: np.ndarray | None
    hora: datetime | None
    fuente: str
    imagen: Image.Image        # reflectividad, para el recorte de la notificación
    firma: str


def valores_por_color(pix: np.ndarray, paleta, tolerancia: float) -> np.ndarray:
    colores = np.array([c for _, c in paleta], dtype=np.int32)
    valores = np.array([d for d, _ in paleta], dtype=np.int16)
    rgb = pix[..., :3].astype(np.int32)
    dist2 = ((rgb[..., None, :] - colores[None, None]) ** 2).sum(-1)
    idx = dist2.argmin(-1)
    ok = dist2.min(-1) <= tolerancia ** 2
    if pix.shape[-1] == 4:
        ok &= pix[..., 3] >= 180      # mismo criterio que el visor
    return np.where(ok, valores[idx], 0).astype(np.int16)


def _get(sesion, url, cfg) -> requests.Response:
    ultimo = None
    for intento in range(1, cfg["reintentos"] + 1):
        try:
            r = sesion.get(url, timeout=cfg["timeout_s"])
            r.raise_for_status()
            return r
        except Exception as e:
            ultimo = e
            log.warning("Fallo %s (intento %d): %s", url.rsplit("/", 1)[-1], intento, type(e).__name__)
            if intento < cfg["reintentos"]:
                time.sleep(min(2 ** intento, 8))
    raise RuntimeError(f"{url}: {ultimo}")


def capas_desde_png(dbz_png: bytes, granizo_png: bytes | None, hora, cfg, fuente) -> Capas:
    img = Image.open(io.BytesIO(dbz_png)).convert("RGBA")
    dbz = valores_por_color(np.asarray(img), PALETA_DBZ_PNG, cfg["tolerancia_color"])
    gran = None
    if granizo_png:
        g = Image.open(io.BytesIO(granizo_png)).convert("RGBA")
        if g.size == img.size:
            gran = valores_por_color(np.asarray(g), PALETA_GRANIZO, cfg["tolerancia_color"])
    firma = hashlib.sha256(dbz_png + (granizo_png or b"")).hexdigest()[:16]
    return Capas(dbz, gran, hora, fuente, img, firma)


def capas_desde_gif(contenido: bytes, cfg) -> Capas:
    """Respaldo: latest.gif reproyectado de forma aproximada a la grilla del PNG."""
    gif = np.asarray(Image.open(io.BytesIO(contenido)).convert("RGB"))
    dbz_gif = valores_por_color(gif, PALETA_DBZ_GIF, 40)   # tolerancia alta por la marca de agua
    x0, y0, x1, y1 = GIF_AREA_MAPA
    fuera = np.ones(dbz_gif.shape, bool)
    fuera[y0:y1 + 1, x0:x1 + 1] = False
    dbz_gif[fuera] = 0                                      # ejes amarillos y leyenda
    yy, xx = np.mgrid[0:700, 0:500]
    gx = np.rint(GIF_B[0] + (xx - GIF_A[0]) / GIF_ESCALA[0]).astype(int)
    gy = np.rint(GIF_B[1] + (yy - GIF_A[1]) / GIF_ESCALA[1]).astype(int)
    dentro = (gx >= 0) & (gx < gif.shape[1]) & (gy >= 0) & (gy < gif.shape[0])
    dbz = np.zeros((700, 500), np.int16)
    dbz[dentro] = dbz_gif[gy[dentro], gx[dentro]]
    rgba = np.zeros((700, 500, 4), np.uint8)
    for d, c in PALETA_DBZ_PNG:
        rgba[dbz == d] = (*c, 255)
    firma = hashlib.sha256(contenido).hexdigest()[:16]
    return Capas(dbz, None, None, "latest.gif, respaldo", Image.fromarray(rgba, "RGBA"), firma)


def descargar(cfg) -> Capas:
    s = requests.Session()
    s.headers["User-Agent"] = "monitor-granizo/2.0 (alerta personal)"
    try:
        indice = _get(s, f"{BASE_WEB}/file_list.json", cfg).json()
        dia = max(indice)
        horas = sorted({f[:6] for f in indice[dia] if f.endswith("_dbz.png") and f[:6].isdigit()})
        hhmmss = horas[-1]
        hora = datetime.strptime(dia + hhmmss, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        dbz = _get(s, f"{BASE_WEB}/{dia}/{hhmmss}_dbz.png", cfg).content
        gran = None
        if f"{hhmmss}_granizo.png" in indice[dia]:
            try:
                gran = _get(s, f"{BASE_WEB}/{dia}/{hhmmss}_granizo.png", cfg).content
            except Exception as e:
                log.warning("Sin capa de granizo: %s", e)
        log.info("Radar interactivo %s UTC%s", hora.strftime("%d/%m %H:%M"), "" if gran else " (sin capa de granizo)")
        return capas_desde_png(dbz, gran, hora, cfg, "radar interactivo")
    except Exception as e:
        log.warning("Radar interactivo no disponible (%s); uso latest.gif", e)
    r = _get(s, URL_GIF, cfg)
    capas = capas_desde_gif(r.content, cfg)
    if r.headers.get("Last-Modified"):
        capas.hora = parsedate_to_datetime(r.headers["Last-Modified"])
    return capas


# ---------------------------------------------------------------------------
# Análisis
# ---------------------------------------------------------------------------
@dataclass
class Nucleo:
    capa: str          # "dbz" o "granizo"
    valor_max: int
    pixeles: int
    distancia_km: float
    rumbo: float       # dónde está, visto desde la ubicación
    caja: tuple[int, int, int, int]


@dataclass
class Resultado:
    nivel: int
    nucleos: list[Nucleo] = field(default_factory=list)
    dbz_max: int = 0
    granizo_max: int = 0
    caja_zona: tuple[int, int, int, int] = (0, 0, 0, 0)


def zona_vigilancia(v: Vigia, cfg: dict, alto: int = 700, ancho: int = 500):
    vx, vy = latlon_a_px(v.lat, v.lon, ancho, alto)
    # km por píxel en esta latitud (x e y difieren levemente por Mercator)
    kx = distancia_km(v.lat, v.lon, *px_a_latlon(vx + 1, vy, ancho, alto))
    ky = distancia_km(v.lat, v.lon, *px_a_latlon(vx, vy + 1, ancho, alto))
    alcance = cfg["radio_km"] + cfg["margen_aguas_arriba_km"]
    x0, x1 = max(0, int(vx - alcance / kx) - 1), min(ancho, int(vx + alcance / kx) + 2)
    y0, y1 = max(0, int(vy - alcance / ky) - 1), min(alto, int(vy + alcance / ky) + 2)
    yy, xx = np.mgrid[y0:y1, x0:x1]
    dx_km, dy_km = (xx + 0.5 - vx) * kx, (yy + 0.5 - vy) * ky
    d = np.hypot(dx_km, dy_km)
    rum = (np.degrees(np.arctan2(dx_km, -dy_km)) + 360) % 360
    desde, hasta = cfg["sector_desde_grados"], cfg["sector_hasta_grados"]
    sector = (rum >= desde) & (rum <= hasta) if desde <= hasta else (rum >= desde) | (rum <= hasta)
    zona = (d <= cfg["radio_km"]) | (sector & (d <= alcance))
    return zona, (x0, y0, x1, y1), (vx, vy)


def _nucleos(mapa: np.ndarray, umbral: int, minimo: int, capa: str, v: Vigia, origen) -> list[Nucleo]:
    etiquetas, n = ndimage.label(mapa >= umbral, structure=np.ones((3, 3), bool))
    salida = []
    for i in range(1, n + 1):
        ys, xs = np.nonzero(etiquetas == i)
        if len(xs) < minimo:
            continue  # ruido o eco fijo pequeño
        mejor = None
        for x, y in zip(xs, ys):
            lat, lon = px_a_latlon(x + origen[0] + 0.5, y + origen[1] + 0.5)
            d = distancia_km(v.lat, v.lon, lat, lon)
            if mejor is None or d < mejor[0]:
                mejor = (d, lat, lon)
        salida.append(Nucleo(capa, int(mapa[ys, xs].max()), len(xs), round(mejor[0], 1),
                             rumbo(v.lat, v.lon, mejor[1], mejor[2]),
                             (int(xs.min() + origen[0]), int(ys.min() + origen[1]),
                              int(xs.max() + origen[0]), int(ys.max() + origen[1]))))
    return salida


def analizar(capas: Capas, v: Vigia, cfg: dict) -> Resultado:
    alto, ancho = capas.dbz.shape
    zona, (x0, y0, x1, y1), _ = zona_vigilancia(v, cfg, alto, ancho)
    res = Resultado(nivel=0, caja_zona=(x0, y0, x1, y1))
    dbz = np.where(zona, capas.dbz[y0:y1, x0:x1], 0)
    res.dbz_max = int(dbz.max()) if dbz.size else 0
    criterios = [
        (2, dbz, cfg["nivel2_dbz"], cfg["min_px_dbz_nivel2"], "dbz"),
        (1, dbz, cfg["nivel1_dbz"], cfg["min_px_dbz_nivel1"], "dbz"),
    ]
    if capas.granizo is not None:
        gran = np.where(zona, capas.granizo[y0:y1, x0:x1], 0)
        res.granizo_max = int(gran.max()) if gran.size else 0
        criterios += [
            (2, gran, cfg["nivel2_granizo"], cfg["min_px_granizo"], "granizo"),
            (1, gran, cfg["nivel1_granizo"], cfg["min_px_granizo"], "granizo"),
        ]
    for nivel, mapa, umbral, minimo, capa in criterios:
        encontrados = _nucleos(mapa, umbral, minimo, capa, v, (x0, y0))
        if encontrados:
            res.nivel = max(res.nivel, nivel)
            for nc in encontrados:   # el mismo núcleo no se lista en nivel 1 y 2
                if not any(o.capa == nc.capa and _solapa(o.caja, nc.caja) for o in res.nucleos):
                    res.nucleos.append(nc)
    res.nucleos.sort(key=lambda n: (n.capa != "granizo", n.distancia_km))
    return res


def _solapa(a, b):
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


# ---------------------------------------------------------------------------
# Imagen y textos
# ---------------------------------------------------------------------------
def imagen_anotada(capas: Capas, v: Vigia, cfg: dict, res: Resultado, escala: int = 4) -> bytes:
    x0, y0, x1, y1 = res.caja_zona
    pad = 10
    caja = (max(0, x0 - pad), max(0, y0 - pad), min(capas.imagen.width, x1 + pad),
            min(capas.imagen.height, y1 + pad))
    fondo = Image.new("RGBA", capas.imagen.size, (25, 25, 30, 255))
    fondo.alpha_composite(capas.imagen.convert("RGBA"))
    rec = fondo.crop(caja).resize(((caja[2] - caja[0]) * escala, (caja[3] - caja[1]) * escala),
                                  Image.NEAREST).convert("RGB")
    dib = ImageDraw.Draw(rec)
    vx, vy = latlon_a_px(v.lat, v.lon, capas.imagen.width, capas.imagen.height)

    def p(x, y):
        return ((x - caja[0]) * escala, (y - caja[1]) * escala)

    cx, cy = p(vx, vy)
    r = cfg["radio_km"] * escala   # ~1 km por píxel
    dib.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(255, 255, 255), width=2)
    alc = (cfg["radio_km"] + cfg["margen_aguas_arriba_km"]) * escala
    for ang in (cfg["sector_desde_grados"], cfg["sector_hasta_grados"]):
        a = math.radians(ang)
        dib.line([cx, cy, cx + alc * math.sin(a), cy - alc * math.cos(a)], fill=(190, 190, 190), width=1)
    dib.line([cx - 9, cy, cx + 9, cy], fill=(255, 255, 255), width=3)
    dib.line([cx, cy - 9, cx, cy + 9], fill=(255, 255, 255), width=3)
    for nc in res.nucleos:
        a, b = p(nc.caja[0] - 1, nc.caja[1] - 1)
        c, d = p(nc.caja[2] + 2, nc.caja[3] + 2)
        color = (255, 0, 255) if nc.capa == "granizo" else (255, 255, 255)
        dib.rectangle([a, b, c, d], outline=color, width=2)
    buf = io.BytesIO()
    rec.save(buf, "PNG")
    return buf.getvalue()


def texto_alerta(res: Resultado, v: Vigia, capas: Capas) -> tuple[str, str]:
    if res.nivel == 2:
        titulo = f"🔴 ALERTA CRÍTICA de granizo – {v.nombre}"
    else:
        titulo = f"🟠 Alerta preventiva de tormenta – {v.nombre}"
    lineas = []
    for nc in res.nucleos[:4]:
        donde = "sobre tu zona" if nc.distancia_km < 2 else f"a {nc.distancia_km:.0f} km al {cardinal(nc.rumbo)}"
        if nc.capa == "granizo":
            lineas.append(f"• Probabilidad de granizo {nc.valor_max}% o más {donde}")
        else:
            lineas.append(f"• Núcleo de {nc.valor_max}+ dBZ {donde}")
    if capas.hora:
        lineas.append(f"Radar: {capas.hora.astimezone(HORA_ARG):%H:%M} hora Argentina ({capas.fuente})")
    return titulo, "\n".join(lineas)


# ---------------------------------------------------------------------------
# Notificaciones
# ---------------------------------------------------------------------------
def enviar_telegram(chats: list[str], titulo, cuerpo, png) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not chats:
        return False
    base, texto, ok = f"https://api.telegram.org/bot{token}", f"{titulo}\n\n{cuerpo}"[:1024], True
    for chat in chats:
        try:
            if png:
                r = requests.post(f"{base}/sendPhoto", data={"chat_id": chat, "caption": texto},
                                  files={"photo": ("radar.png", png, "image/png")}, timeout=20)
            else:
                r = requests.post(f"{base}/sendMessage", data={"chat_id": chat, "text": texto}, timeout=20)
            r.raise_for_status()
        except Exception as e:
            log.error("Telegram falló: %s", type(e).__name__)  # sin URL: lleva el token
            ok = False
    return ok


TOPIC_NTFY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Gancho opcional: la app web lo usa para contar mensajes por día (tope de ntfy.sh)
AL_ENVIAR_NTFY = None


def servidor_ntfy() -> str:
    servidor = os.environ.get("NTFY_SERVER", "https://ntfy.sh").strip().rstrip("/")
    if not servidor.startswith("https://"):
        raise ValueError("NTFY_SERVER tiene que usar https")
    return servidor


def enviar_ntfy(topic: str | None, titulo, cuerpo, png, prioridad: int, etiquetas: str) -> bool:
    if not topic:
        return False
    if not TOPIC_NTFY.match(topic):
        log.error("Tema de ntfy inválido; no se envía")
        return False
    headers = {}
    if os.environ.get("NTFY_TOKEN", "").strip():
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN'].strip()}"
    # Parámetros por query string: UTF-8 sin problemas con tildes y emojis
    params = {"title": titulo, "message": cuerpo, "priority": str(prioridad), "tags": etiquetas}
    if os.environ.get("APP_URL", "").startswith("https://"):
        params["click"] = os.environ["APP_URL"]     # al tocar la notificación abre la app oficial
    try:
        servidor = servidor_ntfy()
        if png:
            params["filename"] = "radar.png"
            r = requests.put(f"{servidor}/{topic}", data=png, params=params, headers=headers, timeout=20)
        else:
            r = requests.post(f"{servidor}/{topic}", params=params, headers=headers, timeout=20)
        if r.status_code == 429:
            log.error("ntfy rechazó el envío por límite de mensajes (429)")
        r.raise_for_status()
        if AL_ENVIAR_NTFY:
            try:
                AL_ENVIAR_NTFY()
            except Exception:
                pass
        return True
    except Exception as e:
        log.error("ntfy falló: %s", type(e).__name__)   # sin URL: contiene el tema
        return False


def canales(v: Vigia | None) -> tuple[list[str], str | None]:
    """Canales de una ubicación; si no tiene propios, usa los generales."""
    chats = os.environ.get("TELEGRAM_CHAT_ID", "")
    topic = os.environ.get("NTFY_TOPIC", "").strip() or None
    if v and v.telegram_chat_id:
        chats = str(v.telegram_chat_id)
    if v and v.ntfy_topic:
        topic = v.ntfy_topic
    return [c.strip() for c in chats.split(",") if c.strip()], topic


def notificar(v: Vigia | None, titulo, cuerpo, png, prioridad, etiquetas, sin_enviar) -> bool:
    log.info("NOTIFICACIÓN: %s | %s", titulo, cuerpo.replace("\n", " / "))
    if sin_enviar:
        return True
    chats, topic = canales(v)
    a = enviar_telegram(chats, titulo, cuerpo, png)
    b = enviar_ntfy(topic, titulo, cuerpo, png, prioridad, etiquetas)
    if not (a or b):
        log.warning("No hay canal configurado o todos fallaron (TELEGRAM_* / NTFY_TOPIC)")
    return a or b


# ---------------------------------------------------------------------------
# Estado y cooldown
# ---------------------------------------------------------------------------
ESTADO_VIGIA = {"nivel_activo": 0, "ultima_alerta": None, "ultimo_eco": None}
ESTADO_GLOBAL = {"ultima_firma": None, "fallos_seguidos": 0, "aviso_ciego_enviado": False,
                 "aviso_viejo_enviado": False, "vigias": {}}


def leer_estado(ruta: Path) -> dict:
    base = json.loads(json.dumps(ESTADO_GLOBAL))
    try:
        base.update(json.loads(ruta.read_text(encoding="utf-8")))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return base


def guardar_estado(ruta: Path, estado: dict) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta.with_suffix(".tmp")
    tmp.write_text(json.dumps(estado, indent=2), encoding="utf-8")
    tmp.replace(ruta)


def _min_desde(iso, ahora) -> float:
    return math.inf if not iso else (ahora - datetime.fromisoformat(iso)).total_seconds() / 60


def decidir(nivel: int, ev: dict, cfg: dict, ahora: datetime) -> str | None:
    """'alerta', 'fin' o None, según el estado de una ubicación."""
    activo = ev["nivel_activo"]
    if nivel > 0:
        if nivel > activo:
            return "alerta"                                  # escalada: inmediato
        cooldown = cfg["cooldown_nivel2_min"] if nivel == 2 else cfg["cooldown_nivel1_min"]
        return "alerta" if _min_desde(ev["ultima_alerta"], ahora) >= cooldown else None
    if activo > 0 and _min_desde(ev["ultimo_eco"], ahora) >= cfg["aviso_fin_tras_min"]:
        return "fin"
    return None


# ---------------------------------------------------------------------------
# Ejecución
# ---------------------------------------------------------------------------
def ruta_estado(cfg) -> Path:
    p = Path(cfg["archivo_estado"])
    return p if p.is_absolute() else AQUI / p


def obtener_capas(cfg, args) -> Capas:
    if args.dbz:
        return capas_desde_png(Path(args.dbz).read_bytes(),
                               Path(args.granizo).read_bytes() if args.granizo else None,
                               None, cfg, "archivo local")
    if args.gif:
        return capas_desde_gif(Path(args.gif).read_bytes(), cfg)
    return descargar(cfg)


def procesar(cfg: dict, vigias: list[Vigia], estado: dict, obtener, sin_enviar: bool = False,
             forzar: bool = False, guardar_png: str | None = None) -> dict:
    """Un ciclo completo. Modifica `estado` y devuelve un resumen. Lo usan la
    línea de comandos (estado en archivo) y la app web (estado en Redis)."""
    for k, v in ESTADO_GLOBAL.items():
        estado.setdefault(k, json.loads(json.dumps(v)))
    ahora = datetime.now(timezone.utc)
    resumen = {"hora_radar": None, "fuente": None, "ubicaciones": [], "sin_cambios": False, "error": None}

    try:
        capas = obtener()
        estado["fallos_seguidos"], estado["aviso_ciego_enviado"] = 0, False
    except Exception as e:
        log.error("Sin datos de radar: %s", e)
        resumen["error"] = str(e)[:300]
        estado["fallos_seguidos"] += 1
        if estado["fallos_seguidos"] >= cfg["fallos_para_avisar"] and not estado["aviso_ciego_enviado"]:
            ok = False
            for v in vigias or [None]:
                ok |= notificar(v, "⚠️ Monitor de granizo sin datos",
                                f"El radar no respondió en las últimas {estado['fallos_seguidos']} consultas. "
                                "Si hay tormenta, miralo a mano.", None, 3, "warning", sin_enviar)
            estado["aviso_ciego_enviado"] = ok
        return resumen

    resumen["fuente"] = capas.fuente
    resumen["hora_radar"] = capas.hora.isoformat() if capas.hora else None
    if capas.firma == estado["ultima_firma"] and not forzar:
        log.info("El radar no cambió desde la última consulta.")
        resumen["sin_cambios"] = True
        return resumen
    estado["ultima_firma"] = capas.firma

    vieja = capas.hora is not None and (ahora - capas.hora).total_seconds() / 60 > cfg["imagen_vieja_min"]
    if vieja and not estado["aviso_viejo_enviado"]:
        minutos = int((ahora - capas.hora).total_seconds() // 60)
        ok = False
        for v in vigias or [None]:
            ok |= notificar(v, "⚠️ El radar está demorado", f"La última imagen tiene {minutos} minutos.",
                            None, 3, "warning", sin_enviar)
        estado["aviso_viejo_enviado"] = ok
    elif not vieja:
        estado["aviso_viejo_enviado"] = False

    for v in vigias:
        ev = {**ESTADO_VIGIA, **estado["vigias"].get(v.clave, {})}
        res = analizar(capas, v, cfg)
        log.info("[%s] nivel %d · máx %d dBZ · granizo %d%% · %d núcleo(s)",
                 v.nombre, res.nivel, res.dbz_max, res.granizo_max, len(res.nucleos))
        if res.nivel > 0:
            ev["ultimo_eco"] = ahora.isoformat()
        accion = decidir(res.nivel, ev, cfg, ahora)
        if accion == "alerta":
            titulo, cuerpo = texto_alerta(res, v, capas)
            png = imagen_anotada(capas, v, cfg, res)
            if guardar_png:
                Path(guardar_png).write_bytes(png)
            prio = 5 if res.nivel == 2 else 4
            tags = "rotating_light,ice_cube" if res.nivel == 2 else "warning,cloud_with_lightning_and_rain"
            if notificar(v, titulo, cuerpo, png, prio, tags, sin_enviar):
                ev["nivel_activo"], ev["ultima_alerta"] = res.nivel, ahora.isoformat()
        elif accion == "fin":
            if notificar(v, f"🟢 Fin de alerta – {v.nombre}",
                         f"Sin núcleos fuertes en la zona hace {cfg['aviso_fin_tras_min']} min.",
                         None, 2, "white_check_mark", sin_enviar):
                ev["nivel_activo"] = 0
        elif res.nivel > 0:
            log.info("[%s] en cooldown, no se repite el aviso.", v.nombre)
        estado["vigias"][v.clave] = ev
        resumen["ubicaciones"].append({"clave": v.clave, "nivel": res.nivel, "dbz_max": res.dbz_max,
                                       "granizo_max": res.granizo_max, "accion": accion})
    # olvidar el estado de ubicaciones que ya no están suscriptas
    vigentes = {v.clave for v in vigias}
    estado["vigias"] = {k: e for k, e in estado["vigias"].items() if k in vigentes}
    return resumen


def ejecutar(cfg: dict, args) -> int:
    vigias = cargar_vigias()
    if not vigias:
        log.error("No hay ubicaciones válidas: definí VIGIA_LAT/VIGIA_LON o VIGIAS (ver GUIA.md).")
        return 2
    ruta = ruta_estado(cfg)
    estado = leer_estado(ruta)
    procesar(cfg, vigias, estado, lambda: obtener_capas(cfg, args), args.sin_enviar, args.forzar,
             args.guardar_png)
    guardar_estado(ruta, estado)
    return 0


def probar_notificaciones(cfg, args) -> int:
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), (40, 40, 40)).save(buf, "PNG")
    ok = True
    for v in cargar_vigias() or [None]:
        nombre = v.nombre if v else "tu ubicación"
        ok &= notificar(v, "✅ Prueba del monitor de granizo",
                        f"Si ves esto, las alertas para {nombre} van a llegar acá.",
                        buf.getvalue(), 3, "white_check_mark", False)
    print("Enviado" if ok else "Algún envío falló: revisá TELEGRAM_* / NTFY_TOPIC / VIGIAS")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Alerta de granizo con el radar de Contingencias Mendoza")
    ap.add_argument("--config", default=str(AQUI / "config.json"))
    ap.add_argument("--dbz", help="PNG local de reflectividad (en vez de descargar)")
    ap.add_argument("--granizo", help="PNG local de probabilidad de granizo")
    ap.add_argument("--gif", help="latest.gif local (respaldo)")
    ap.add_argument("--sin-enviar", action="store_true")
    ap.add_argument("--forzar", action="store_true", help="analizar aunque el radar no haya cambiado")
    ap.add_argument("--guardar-png", help="guardar la imagen de la alerta")
    ap.add_argument("--probar-notificaciones", action="store_true")
    ap.add_argument("--bucle", type=float, metavar="MIN", help="repetir cada MIN minutos")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = cargar_config(Path(args.config))
    if args.probar_notificaciones:
        return probar_notificaciones(cfg, args)
    if args.bucle:
        while True:
            try:
                ejecutar(cfg, args)
            except Exception:
                log.exception("Error inesperado; sigo en la próxima vuelta")
            time.sleep(args.bucle * 60)
    return ejecutar(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
