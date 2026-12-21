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
from concurrent.futures import ThreadPoolExecutor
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
URL_RAYOS = "https://www2.contingencias.mendoza.gov.ar/rayos/rayos.json"   # GLM, últimos ~5 min

# Grilla de trabajo: 500x700 (~1 km/px). Desde el 14/12/2026 la DACC publica los PNG
# en 1000x1400 (0,5 km/px); se reducen a esta grilla tomando el máximo de cada bloque, así
# los ecos fijos, los mínimos de píxeles y las distancias siguen valiendo.
ANCHO, ALTO = 500, 700

# Píxeles (x, y) del PNG con 48+ dBZ en 30 % o más de las imágenes sin tormenta
# (07 y 08/12/2026, 02 a 12 h de Argentina): ecos fijos de terreno. Se borran con
# un margen de 1 px antes de analizar.
ECOS_FIJOS = [(176, 234), (169, 242), (167, 323), (103, 344), (104, 346), (106, 357), (83, 375),
              (84, 375), (83, 378), (86, 385), (87, 385), (92, 388), (79, 393), (80, 394), (81, 396),
              (130, 432), (133, 438), (112, 440), (109, 444), (133, 452), (134, 454), (110, 490),
              (112, 504), (112, 505), (112, 506), (112, 507), (68, 534), (68, 535)]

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
    # Calibrado con la tarde del 08/12/2026: sin persistencia y con repetición
    # cada 45/20 min un punto recibía 5,4 alertas en 6 h (máx. 12); así, 1,8 (máx. 4).
    "persistencia": True,           # el nivel tiene que verse también en la imagen anterior
    "repetir_si_sigue_min": 90,     # recordatorio si la tormenta sigue al mismo nivel
    "aviso_fin_tras_min": 45,
    "filtrar_ecos_fijos": True,
    # Trayectoria
    "anticipar_hasta_min": 60, "anticipar_vel_min_kmh": 5, "anticipar_vel_max_kmh": 100,
    "anticipar_repetir_min": 45, "imagen_previa_min": 6,
    # Rayos (GLM)
    "rayos_radio_km": 15, "rayos_nivel1": 8,
    "rayos_nivel2": 5,              # rayos a <= rayos_radio_km que confirman un nivel 2 por dBZ
    "filtrar_terreno": True,        # máscara de terreno y eco quieto cuando no hay rayos
    "alerta_sospechosa_h": 6,       # alerta seguida sin rayos ni granizo -> aviso a administración
    "ntfy_max_por_ciclo": 50, "envios_en_paralelo": 8,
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
    departamento: str | None = None     # para cruzar con la afectación de la DACC
    distrito: str | None = None
    push: dict | None = None            # suscripción Web Push del navegador
    usar_ntfy: bool = True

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
    previa: "Capas | None" = None                 # imagen de unos minutos antes (persistencia y movimiento)
    rayos: list[tuple[float, float]] | None = None  # (lat, lon) de los últimos ~5 min; None = sin dato
    afectacion: list[dict] | None = None  # distritos con granizo estimado por la DACC; None = sin dato


def borrar_ecos_fijos(capas: Capas) -> None:
    for arr in (capas.dbz, capas.granizo):
        if arr is None:
            continue
        for x, y in ECOS_FIJOS:
            arr[max(0, y - 1):y + 2, max(0, x - 1):x + 2] = 0


def valores_por_color(pix: np.ndarray, paleta, tolerancia: float) -> np.ndarray:
    """Convierte cada píxel al valor del color de paleta más cercano (o 0 si no se parece a ninguno).
    Se calcula una vez por color distinto de la imagen y no por píxel: ~45 veces menos CPU."""
    rgb = pix[..., :3].astype(np.int32)
    clave = (rgb[..., 0] << 16) | (rgb[..., 1] << 8) | rgb[..., 2]
    ok = pix[..., 3] >= 180 if pix.shape[-1] == 4 else np.ones(clave.shape, bool)  # mismo criterio que el visor
    salida = np.zeros(clave.shape, np.int16)
    if not ok.any():
        return salida
    unicos, inversa = np.unique(clave[ok], return_inverse=True)
    colores = np.array([c for _, c in paleta], dtype=np.int32)
    valores = np.array([d for d, _ in paleta], dtype=np.int16)
    u = np.stack([(unicos >> 16) & 255, (unicos >> 8) & 255, unicos & 255], -1)
    dist2 = ((u[:, None, :] - colores[None]) ** 2).sum(-1)
    por_color = np.where(dist2.min(-1) <= tolerancia ** 2, valores[dist2.argmin(-1)], 0).astype(np.int16)
    salida[ok] = por_color[inversa.ravel()]
    return salida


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


def a_grilla_base(arr: np.ndarray) -> np.ndarray | None:
    """Lleva una capa de valores a 500x700 tomando el máximo de cada bloque (1000x1400 -> 2x2).
    None si el tamaño no es múltiplo exacto de la grilla (no se puede georreferenciar)."""
    alto, ancho = arr.shape
    if (alto, ancho) == (ALTO, ANCHO):
        return arr
    fy, fx = alto // ALTO, ancho // ANCHO
    if fy < 1 or fx < 1 or (alto, ancho) != (ALTO * fy, ANCHO * fx):
        return None
    return arr.reshape(ALTO, fy, ANCHO, fx).max(axis=(1, 3))


def valores_png(contenido: bytes, paleta, tolerancia: float) -> np.ndarray | None:
    """Valores (dBZ o %) de un PNG de la DACC, ya en la grilla de 500x700."""
    pix = np.asarray(Image.open(io.BytesIO(contenido)).convert("RGBA"))
    return a_grilla_base(valores_por_color(pix, paleta, tolerancia))


def imagen_de_valores(dbz: np.ndarray) -> Image.Image:
    rgba = np.zeros((*dbz.shape, 4), np.uint8)
    for d, c in PALETA_DBZ_PNG:
        rgba[dbz == d] = (*c, 255)
    return Image.fromarray(rgba, "RGBA")


def capas_desde_png(dbz_png: bytes, granizo_png: bytes | None, hora, cfg, fuente) -> Capas:
    dbz = valores_png(dbz_png, PALETA_DBZ_PNG, cfg["tolerancia_color"])
    if dbz is None:
        raise ValueError("Tamaño de imagen del radar desconocido")
    gran = None
    if granizo_png:
        gran = valores_png(granizo_png, PALETA_GRANIZO, cfg["tolerancia_color"])
    firma = hashlib.sha256(dbz_png + (granizo_png or b"")).hexdigest()[:16]
    return Capas(dbz, gran, hora, fuente, imagen_de_valores(dbz), firma)


def zonas_granizo(granizo_png: bytes, cfg: dict, minimo_px: int = 1) -> list[dict]:
    """Agrupa los píxeles con probabilidad de granizo en zonas para marcarlas en el mapa
    (en la imagen suelen ser pocos píxeles y a simple vista no se ven)."""
    from scipy import ndimage
    g = valores_png(granizo_png, PALETA_GRANIZO, cfg.get("tolerancia_color", 30))
    if g is None:
        return []
    etiquetas, n = ndimage.label(ndimage.binary_dilation(g > 0, iterations=3))
    zonas = []
    for i in range(1, n + 1):
        m = (etiquetas == i) & (g > 0)
        if m.sum() < minimo_px:
            continue
        ys, xs = np.nonzero(m)
        lat, lon = px_a_latlon(float(xs.mean()) + 0.5, float(ys.mean()) + 0.5, g.shape[1], g.shape[0])
        zonas.append({"lat": round(lat, 4), "lon": round(lon, 4), "prob": int(g[m].max()),
                      "km2": int(m.sum())})
    return sorted(zonas, key=lambda z: -z["prob"])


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
    firma = hashlib.sha256(contenido).hexdigest()[:16]
    return Capas(dbz, None, None, "latest.gif, respaldo", imagen_de_valores(dbz), firma)


def descargar(cfg) -> Capas:
    s = requests.Session()
    s.headers["User-Agent"] = "monitor-granizo/2.0 (alerta personal)"
    try:
        indice = _get(s, f"{BASE_WEB}/file_list.json", cfg).json()
        dia = max(indice)
        horas = sorted({f[:6] for f in indice[dia] if f.endswith("_dbz.png") and f[:6].isdigit()})
        hhmmss = horas[-1]
        hora = datetime.strptime(dia + hhmmss, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        capas = _bajar_png(s, indice, dia, hhmmss, hora, cfg)
        try:
            r = s.get(f"{BASE_WEB}/{dia}/{hhmmss}_afectacion.json", timeout=10)
            capas.afectacion = r.json() if r.ok else None
        except Exception as e:
            log.warning("Sin afectación DACC: %s", type(e).__name__)
        log.info("Radar interactivo %s UTC%s", hora.strftime("%d/%m %H:%M"),
                 "" if capas.granizo is not None else " (sin capa de granizo)")
        # Imagen previa (~6 min antes) para persistencia y movimiento de las tormentas
        try:
            todas = sorted({(d, f[:6]) for d in indice for f in indice[d] if f.endswith("_dbz.png") and f[:6].isdigit()})
            candidatas = []
            for d, h in todas:
                t = datetime.strptime(d + h, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
                edad = (hora - t).total_seconds() / 60
                if 4 <= edad <= 12:
                    candidatas.append((abs(edad - cfg["imagen_previa_min"]), d, h, t))
            if candidatas:
                _, d, h, t = min(candidatas)
                capas.previa = _bajar_png(s, indice, d, h, t, cfg)
        except Exception as e:
            log.warning("Sin imagen previa: %s", e)
    except Exception as e:
        log.warning("Radar interactivo no disponible (%s); uso latest.gif", e)
        r = _get(s, URL_GIF, cfg)
        capas = capas_desde_gif(r.content, cfg)
        if r.headers.get("Last-Modified"):
            capas.hora = parsedate_to_datetime(r.headers["Last-Modified"])
    capas.rayos = descargar_rayos(s, cfg)
    return capas


def _bajar_png(s, indice, dia, hhmmss, hora, cfg) -> Capas:
    dbz = _get(s, f"{BASE_WEB}/{dia}/{hhmmss}_dbz.png", cfg).content
    gran = None
    if f"{hhmmss}_granizo.png" in indice[dia]:
        try:
            gran = _get(s, f"{BASE_WEB}/{dia}/{hhmmss}_granizo.png", cfg).content
        except Exception as e:
            log.warning("Sin capa de granizo: %s", e)
    return capas_desde_png(dbz, gran, hora, cfg, "radar interactivo")


def descargar_rayos(s, cfg) -> list[tuple[float, float]] | None:
    """Rayos GLM del visor de la DACC. Si falla, None (no frena el ciclo)."""
    try:
        r = s.get(URL_RAYOS, timeout=10)
        r.raise_for_status()
        return [(float(x["lat"]), float(x["lng"])) for x in r.json()
                if MENDOZA["lat_min"] - 1 <= float(x["lat"]) <= MENDOZA["lat_max"] + 1
                and MENDOZA["lon_min"] - 1 <= float(x["lng"]) <= MENDOZA["lon_max"] + 1]
    except Exception as e:
        log.warning("Sin rayos: %s", type(e).__name__)
        return None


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
    rayos_cerca: int = 0        # dentro de rayos_radio_km
    rayos_zona: int = 0         # dentro de toda la zona vigilada
    afectacion: dict | None = None   # entrada de la DACC que coincide con la ubicación
    afectacion_exacta: bool = False  # coincide el distrito (no solo el departamento)
    cerca: bool = False         # algún núcleo dentro del círculo cercano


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
    cerca = d <= cfg["radio_km"]
    zona = cerca | (sector & (d <= alcance))
    return zona, (x0, y0, x1, y1), (vx, vy), cerca


def _nucleos(mapa: np.ndarray, umbral: int, minimo: int, capa: str, v: Vigia, origen,
             tam: tuple[int, int] = (ALTO, ANCHO)) -> list[Nucleo]:
    etiquetas, n = ndimage.label(mapa >= umbral, structure=np.ones((3, 3), bool))
    salida = []
    for i in range(1, n + 1):
        ys, xs = np.nonzero(etiquetas == i)
        if len(xs) < minimo:
            continue  # ruido o eco fijo pequeño
        mejor = None
        for x, y in zip(xs, ys):
            lat, lon = px_a_latlon(x + origen[0] + 0.5, y + origen[1] + 0.5, tam[1], tam[0])
            d = distancia_km(v.lat, v.lon, lat, lon)
            if mejor is None or d < mejor[0]:
                mejor = (d, lat, lon)
        salida.append(Nucleo(capa, int(mapa[ys, xs].max()), len(xs), round(mejor[0], 1),
                             rumbo(v.lat, v.lon, mejor[1], mejor[2]),
                             (int(xs.min() + origen[0]), int(ys.min() + origen[1]),
                              int(xs.max() + origen[0]), int(ys.max() + origen[1]))))
    return salida


_TERRENO: np.ndarray | None = None


def mascara_terreno() -> np.ndarray:
    """Zona donde el radar suele mostrar eco de terreno (Andes y precordillera), en 500x700.
    Hecha con las imágenes del 19 al 21/12/2026 (una cada 6 min, sin tormentas): píxeles con
    40+ dBZ en el 4 % o más, más 1 km de margen, solo las manchas grandes pegadas a la
    montaña o con un eco fijo fuerte (15 %+); las manchitas débiles del llano no.
    Si falta el archivo, no se enmascara nada."""
    global _TERRENO
    if _TERRENO is None:
        try:
            m = np.asarray(Image.open(AQUI / "terreno.png").convert("L")) > 127
            _TERRENO = m if m.shape == (ALTO, ANCHO) else np.zeros((ALTO, ANCHO), bool)
        except FileNotFoundError:
            _TERRENO = np.zeros((ALTO, ANCHO), bool)
    return _TERRENO


def _eco_quieto(nc: Nucleo, previa: list[Nucleo]) -> bool:
    """El mismo núcleo, en los mismos píxeles, que en la imagen previa: eco de terreno."""
    for p in previa:
        if all(abs(a - b) <= 1 for a, b in zip(nc.caja, p.caja)) and \
                abs(nc.pixeles - p.pixeles) <= max(2, 0.3 * p.pixeles):
            return True
    return False


def analizar(capas: Capas, v: Vigia, cfg: dict) -> Resultado:
    alto, ancho = capas.dbz.shape
    zona, (x0, y0, x1, y1), _, cerca = zona_vigilancia(v, cfg, alto, ancho)
    res = Resultado(nivel=0, caja_zona=(x0, y0, x1, y1))
    if capas.rayos:
        alcance = cfg["radio_km"] + cfg["margen_aguas_arriba_km"]
        for la, lo in capas.rayos:
            d = distancia_km(v.lat, v.lon, la, lo)
            res.rayos_zona += d <= alcance
            res.rayos_cerca += d <= cfg["rayos_radio_km"]
    # Eco de terreno: sobre la cordillera y la precordillera el radar muestra a veces manchas
    # fijas de 45-65 dBZ (la DACC no siempre las filtra). Ahí la reflectividad solo cuenta si
    # hay rayos en la zona; la probabilidad de granizo de la DACC se mira siempre.
    # Sin dato de rayos (GLM caído) no se filtra nada: mejor un aviso de más que uno de menos.
    sin_rayos = capas.rayos is not None and res.rayos_zona == 0
    terreno = cfg.get("filtrar_terreno", True) and sin_rayos
    fuera = zona & ~mascara_terreno()[y0:y1, x0:x1] if terreno and (alto, ancho) == (ALTO, ANCHO) else zona
    dbz = np.where(fuera, capas.dbz[y0:y1, x0:x1], 0)
    res.dbz_max = int(dbz.max()) if dbz.size else 0
    # El nivel 2 (granizo probable) solo cuenta dentro del círculo cercano. Lo que
    # está en la cuña lejana avisa como nivel 1. Calibrado con 12 granizadas
    # reportadas el 7 y 8/12/2026: se detectan todas y el nivel 2 baja a la mitad.
    dbz_cerca = np.where(cerca, dbz, 0)
    criterios = [
        (2, dbz_cerca, cfg["nivel2_dbz"], cfg["min_px_dbz_nivel2"], "dbz"),
        (1, dbz, cfg["nivel1_dbz"], cfg["min_px_dbz_nivel1"], "dbz"),
    ]
    gran_cerca_max = 0
    if capas.granizo is not None:
        gran = np.where(zona, capas.granizo[y0:y1, x0:x1], 0)
        res.granizo_max = int(gran.max()) if gran.size else 0
        gran_cerca = np.where(cerca, gran, 0)
        gran_cerca_max = int(gran_cerca.max()) if gran_cerca.size else 0
        criterios += [
            (2, gran_cerca, cfg["nivel2_granizo"], cfg["min_px_granizo"], "granizo"),
            (1, gran, cfg["nivel1_granizo"], cfg["min_px_granizo"], "granizo"),
        ]
    # Para el filtro de eco quieto: núcleos de la imagen previa (~6 min antes) con el mismo criterio
    previa = capas.previa if (terreno and capas.previa is not None
                              and capas.previa.dbz.shape == capas.dbz.shape) else None
    for nivel, mapa, umbral, minimo, capa in criterios:
        encontrados = _nucleos(mapa, umbral, minimo, capa, v, (x0, y0), (alto, ancho))
        if capa == "dbz" and previa is not None and encontrados:
            mp = np.where(fuera, previa.dbz[y0:y1, x0:x1], 0)
            if nivel == 2:
                mp = np.where(cerca, mp, 0)
            antes = _nucleos(mp, umbral, minimo, capa, v, (x0, y0), (alto, ancho))
            quietos = [nc for nc in encontrados if _eco_quieto(nc, antes)]
            if quietos:
                log.info("[%s] %d núcleo(s) quietos sin rayos: eco de terreno, no cuentan.", v.nombre, len(quietos))
            encontrados = [nc for nc in encontrados if nc not in quietos]
        if encontrados:
            res.nivel = max(res.nivel, nivel)
            if any(nc.distancia_km <= cfg["radio_km"] for nc in encontrados):
                res.cerca = True
            for nc in encontrados:   # el mismo núcleo no se lista en nivel 1 y 2
                if not any(o.capa == nc.capa and _solapa(o.caja, nc.caja) for o in res.nucleos):
                    res.nucleos.append(nc)
    if res.nivel == 0 and res.rayos_cerca >= cfg["rayos_nivel1"]:
        res.nivel = 1           # tormenta eléctrica encima aunque el radar no marque núcleo
    if capas.afectacion and v.departamento:
        for a in capas.afectacion:
            if not _mismo_lugar(a.get("departamento"), v.departamento):
                continue
            exacta = bool(v.distrito) and _mismo_lugar(a.get("distrito"), v.distrito)
            if res.afectacion is None or (exacta and not res.afectacion_exacta):
                res.afectacion, res.afectacion_exacta = a, exacta
        if res.afectacion_exacta:
            # La DACC estima granizo en el distrito de la ubicación
            res.nivel = 2 if res.nivel >= 1 else max(res.nivel, 1)
            res.cerca = True
    # Nivel 2 ("granizo probable") necesita algo más que reflectividad: probabilidad de granizo
    # de la DACC cerca, rayos cerca o afectación DACC en el distrito. Con solo dBZ, nivel 1.
    # (AlertaClima, 153 alarmas contestadas: sin rayos 0 de 88 tuvieron granizo.)
    # Sin dato de rayos se mantiene el criterio anterior.
    if res.nivel == 2 and capas.rayos is not None and not (gran_cerca_max >= cfg["nivel2_granizo"]
                               or res.rayos_cerca >= cfg["rayos_nivel2"] or res.afectacion_exacta):
        res.nivel = 1
    res.nucleos.sort(key=lambda n: (n.capa != "granizo", n.distancia_km))
    return res


def normalizar_lugar(texto: str | None) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\s+-\s+.*$", "", t)                 # "San Martin - Mendoza" -> "san martin"
    t = re.sub(r"^(departamento|distrito)\s+", "", t)
    t = re.sub(r"^(ciudad de|villa)\s+", "", t)
    t = re.sub(r"^general\s+", "", t)
    return re.sub(r"[^a-z0-9 ]", "", t).strip()


def _mismo_lugar(a: str | None, b: str | None) -> bool:
    x, y = normalizar_lugar(a), normalizar_lugar(b)
    return bool(x and y) and (x == y or x in y or y in x)


# ---------------------------------------------------------------------------
# Trayectoria (nowcasting simple por seguimiento de celdas)
# ---------------------------------------------------------------------------
@dataclass
class Celda:
    lat: float
    lon: float
    radio_km: float
    dbz_max: int
    granizo_max: int
    vx: float = 0.0            # km/min hacia el este
    vy: float = 0.0            # km/min hacia el norte

    @property
    def vel_kmh(self) -> float:
        return math.hypot(self.vx, self.vy) * 60

    @property
    def hacia(self) -> float:
        return (math.degrees(math.atan2(self.vx, self.vy)) + 360) % 360


def celdas(capas: Capas, cfg: dict) -> list[Celda]:
    etiquetas, n = ndimage.label(capas.dbz >= cfg["nivel1_dbz"], structure=np.ones((3, 3), bool))
    terreno = mascara_terreno() if cfg.get("filtrar_terreno", True) and capas.dbz.shape == (ALTO, ANCHO) else None
    salida = []
    for i, sl in enumerate(ndimage.find_objects(etiquetas), start=1):
        m = etiquetas[sl] == i
        px = int(m.sum())
        if px < cfg["min_px_dbz_nivel1"]:
            continue
        ys, xs = np.nonzero(m)
        cy, cx = ys.mean() + sl[0].start + 0.5, xs.mean() + sl[1].start + 0.5
        lat, lon = px_a_latlon(cx, cy, capas.dbz.shape[1], capas.dbz.shape[0])
        gmax = int(capas.granizo[sl][m].max()) if capas.granizo is not None else 0
        if terreno is not None and capas.rayos is not None and gmax == 0 and terreno[sl][m].mean() >= 0.5:
            radio = math.sqrt(px / math.pi) + 10
            if not any(distancia_km(lat, lon, la, lo) <= radio for la, lo in capas.rayos or []):
                continue        # eco de terreno sin rayos: no es una tormenta que se mueva
        salida.append(Celda(lat, lon, math.sqrt(px / math.pi), int(capas.dbz[sl][m].max()), gmax))
    return salida


def _km(lat0, lon0, lat, lon) -> tuple[float, float]:
    return ((lon - lon0) * 111.32 * math.cos(math.radians(lat0)), (lat - lat0) * 110.94)


def seguir(actual: list[Celda], previa: list[Celda], minutos: float, cfg: dict) -> list[Celda]:
    """Asigna a cada celda actual la velocidad respecto de la celda previa más cercana.
    Si el desplazamiento es raro (fusión o división), usa la mediana de todas."""
    vmax = cfg["anticipar_vel_max_kmh"] / 60
    if minutos <= 0:
        return actual
    vectores = []
    for c in actual:
        mejor = None
        for p in previa:
            dx, dy = _km(p.lat, p.lon, c.lat, c.lon)
            d = math.hypot(dx, dy)
            if d <= vmax * minutos and (mejor is None or d < mejor[0]):
                mejor = (d, dx / minutos, dy / minutos)
        vectores.append(mejor[1:] if mejor else None)
    validos = [v for v in vectores if v]
    mediana = (float(np.median([v[0] for v in validos])), float(np.median([v[1] for v in validos]))) \
        if len(validos) >= 2 else None
    for c, v in zip(actual, vectores):
        if v and mediana and math.hypot(v[0] - mediana[0], v[1] - mediana[1]) * 60 > 40:
            v = mediana
        v = v or mediana
        if v:
            c.vx, c.vy = v
    return actual


def llegada_min(v: Vigia, c: Celda, cfg: dict) -> float | None:
    """Minutos hasta que el borde de la celda pase a 3 km o menos de la ubicación."""
    if c.vel_kmh < cfg["anticipar_vel_min_kmh"]:
        return None
    px, py = _km(v.lat, v.lon, c.lat, c.lon)
    r = c.radio_km + 3
    a = c.vx ** 2 + c.vy ** 2
    b = 2 * (px * c.vx + py * c.vy)
    k = px ** 2 + py ** 2 - r ** 2
    if k <= 0:
        return 0.0
    disc = b * b - 4 * a * k
    if disc < 0:
        return None
    t = (-b - math.sqrt(disc)) / (2 * a)
    return t if 0 < t <= cfg["anticipar_hasta_min"] else None


def anticipar(v: Vigia, cel: list[Celda], cfg: dict) -> tuple[Celda, float] | None:
    """La celda que llegaría primero, si alguna llega dentro del horizonte."""
    mejores = []
    for c in cel:
        t = llegada_min(v, c, cfg)
        if t is not None and t > 0:
            mejores.append((t, -c.dbz_max, c))
    if not mejores:
        return None
    t, _, c = min(mejores, key=lambda x: (x[0], x[1]))
    return c, t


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
    if res.afectacion:
        a = res.afectacion
        donde = f"tu distrito ({a.get('distrito')})" if res.afectacion_exacta else f"el departamento {a.get('departamento')}"
        lineas.append(f"• La DACC estima granizo ahora en {donde}: prob. hasta {a.get('prob_max', 0):.0f}%, "
                      f"{a.get('area_impacto_km2', '?')} km²")
    if res.rayos_zona:
        lineas.append(f"• ⚡ {res.rayos_zona} rayo(s) en la zona en los últimos 5 min")
    if not res.nucleos and res.rayos_cerca:
        lineas.insert(0, f"• Tormenta eléctrica encima: {res.rayos_cerca} rayos muy cerca")
    if capas.hora:
        lineas.append(f"Radar: {capas.hora.astimezone(HORA_ARG):%H:%M} hora Argentina ({capas.fuente})")
    return titulo, "\n".join(lineas)


def texto_anticipada(c: Celda, t: float, v: Vigia, capas: Capas) -> tuple[str, str]:
    dx, dy = _km(v.lat, v.lon, c.lat, c.lon)
    dist = math.hypot(dx, dy)
    donde = cardinal((math.degrees(math.atan2(dx, dy)) + 360) % 360)
    base = capas.hora or datetime.now(timezone.utc)
    hora = (base + timedelta(minutes=t)).astimezone(HORA_ARG)
    lineas = [f"• Núcleo de {c.dbz_max}+ dBZ a {dist:.0f} km al {donde}, avanza hacia el {cardinal(c.hacia)} "
              f"a {c.vel_kmh:.0f} km/h",
              f"• Llegaría en unos {max(5, round(t / 5) * 5):.0f} min (cerca de las {hora:%H:%M})"]
    if c.granizo_max:
        lineas.append(f"• Probabilidad de granizo en el núcleo: hasta {c.granizo_max}%")
    lineas.append("Es una estimación: la tormenta puede desviarse, crecer o disiparse.")
    return f"⏱️ Tormenta en camino – {v.nombre}", "\n".join(lineas)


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
    if v and not v.usar_ntfy:
        topic = None
    return [c.strip() for c in chats.split(",") if c.strip()], topic


def notificar(v: Vigia | None, titulo, cuerpo, png, prioridad, etiquetas, sin_enviar) -> bool:
    log.info("NOTIFICACIÓN: %s | %s", titulo, cuerpo.replace("\n", " / "))
    if sin_enviar:
        return True
    chats, topic = canales(v)
    a = enviar_telegram(chats, titulo, cuerpo, png)
    b = enviar_ntfy(topic, titulo, cuerpo, png, prioridad, etiquetas)
    c = enviar_push(v, titulo, cuerpo, prioridad)
    if not (a or b or c):
        log.warning("No hay canal configurado o todos fallaron (TELEGRAM_* / NTFY_TOPIC / Web Push)")
    return a or b or c


# Gancho: la app web borra la suscripción push cuando el navegador la revoca
@dataclass
class Envio:
    """Un aviso decidido en el ciclo, pendiente de mandar."""
    v: "Vigia | None"
    titulo: str
    cuerpo: str
    png: bytes | None
    prioridad: int
    etiquetas: str
    al_enviar: object = None      # función a llamar solo si el aviso salió de verdad
    ok: bool = False


def _usa_ntfy(v: "Vigia | None") -> bool:
    return canales(v)[1] is not None


def enviar_todos(envios: list[Envio], sin_enviar: bool, cfg: dict) -> list[Envio]:
    """Manda los avisos de a varios a la vez. ntfy.sh acepta unos 60 pedidos seguidos por IP:
    por ciclo se mandan como mucho `ntfy_max_por_ciclo` avisos que usan ntfy, primero los más
    urgentes; los demás quedan sin marcar y se mandan en el ciclo siguiente."""
    tope = cfg.get("ntfy_max_por_ciclo", 50)
    elegidos, con_ntfy = [], 0
    for e in sorted(envios, key=lambda e: -e.prioridad):
        if _usa_ntfy(e.v):
            if con_ntfy >= tope:
                log.warning("Tope de ntfy por ciclo (%d): '%s' queda para el próximo ciclo", tope, e.titulo)
                continue
            con_ntfy += 1
        elegidos.append(e)

    def mandar(e: Envio) -> None:
        try:
            e.ok = notificar(e.v, e.titulo, e.cuerpo, e.png, e.prioridad, e.etiquetas, sin_enviar)
        except Exception as ex:
            log.error("Aviso falló: %s", type(ex).__name__)
            e.ok = False

    if len(elegidos) <= 1:
        for e in elegidos:
            mandar(e)
    else:
        with ThreadPoolExecutor(max_workers=min(cfg.get("envios_en_paralelo", 8), len(elegidos))) as pool:
            list(pool.map(mandar, elegidos))
    for e in elegidos:               # se aplica en este hilo, en orden, sin carreras sobre el estado
        if e.ok and e.al_enviar:
            e.al_enviar()
    return elegidos


AL_VENCER_PUSH = None


TITULOS_CORTOS = [("ALERTA CRÍTICA de granizo", "Granizo probable"),
                  ("Alerta preventiva de tormenta", "Tormenta fuerte"),
                  ("Tormenta en camino", "Tormenta en camino"), ("Fin de alerta", "Fin de alerta")]


def texto_corto(titulo: str, cuerpo: str, largo: int = 130) -> tuple[str, str]:
    """Versión para la notificación del celular: título breve y lo esencial primero."""
    for largo_txt, breve in TITULOS_CORTOS:
        titulo = titulo.replace(largo_txt, breve)
    lineas = [l.strip().lstrip("•").strip() for l in cuerpo.splitlines() if l.strip()]
    lineas = [l for l in lineas if not l.startswith(("Radar:", "Es una estimación"))]
    cambios = [(r"Se mueve hacia el \w+ a \d+ km/h: llegaría a tu ubicación en unos (\d+) min", r"Llegaría en ~\1 min"),
               (r"Llegaría en unos (\d+) min", r"Llegaría en ~\1 min"),
               (r"Probabilidad de granizo (\d+)% o más", r"Granizo \1%"),
               (r"Núcleo de (\d+)\+ dBZ", r"\1 dBZ"),
               (r"La DACC estima granizo ahora en ", "DACC: granizo en "),
               (r"(\d+) rayo\(s\) en la zona en los últimos 5 min", r"\1 rayos")]
    for patron, reemplazo in cambios:
        lineas = [re.sub(patron, reemplazo, l) for l in lineas]
    lineas.sort(key=lambda l: 0 if ("llegaría" in l.lower() or "llega" in l.lower()) else 1)
    texto = " · ".join(lineas[:3])
    if len(texto) > largo:
        texto = texto[:largo - 1].rsplit(" ", 1)[0] + "…"
    return titulo, texto


def enviar_push(v: Vigia | None, titulo, cuerpo, prioridad: int) -> bool:
    if not v or not v.push:
        return False
    import webpush
    url = os.environ.get("APP_URL", "https://granizocheck.vercel.app")
    corto, resumen = texto_corto(titulo, cuerpo)
    momento = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # El celular muestra 2 a 4 líneas: va lo esencial; el texto completo viaja aparte y se ve al tocar
    datos = {"title": corto, "body": resumen, "titulo": titulo, "detalle": cuerpo, "momento": momento,
             "url": f"{url}/?aviso=1", "tag": f"granizo-{v.clave}", "urgente": prioridad >= 5}
    try:
        return webpush.enviar(v.push, datos, urgente=prioridad >= 4)
    except webpush.SuscripcionVencida:
        log.info("Suscripción push vencida (%s)", v.clave)
        if AL_VENCER_PUSH:
            try:
                AL_VENCER_PUSH(v)
            except Exception:
                pass
        return False
    except Exception as e:
        log.error("Web Push falló: %s", type(e).__name__)
        return False


# ---------------------------------------------------------------------------
# Estado y cooldown
# ---------------------------------------------------------------------------
ESTADO_VIGIA = {"nivel_activo": 0, "ultima_alerta": None, "ultimo_eco": None, "ultimo_nivel": 0,
                "ultima_anticipada": None, "historial": []}
# Para detectar alertas que no terminan nunca y no tienen ni rayos ni granizo (eco de terreno,
# cambio en las imágenes de la DACC): campos opcionales "alerta_desde", "senal", "sospecha".
MAX_HISTORIAL = 30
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
        if nivel == activo and _min_desde(ev["ultima_alerta"], ahora) >= cfg["repetir_si_sigue_min"]:
            return "alerta"                                  # recordatorio: la tormenta sigue
        return None
    if activo > 0 and _min_desde(ev["ultimo_eco"], ahora) >= cfg["aviso_fin_tras_min"]:
        return "fin"
    return None


# ---------------------------------------------------------------------------
# Ejecución
# ---------------------------------------------------------------------------
def anotar(ev: dict, ahora: datetime, tipo: str, **datos) -> None:
    ev["historial"] = (ev.get("historial") or [])[-(MAX_HISTORIAL - 1):] + \
        [{"momento": ahora.isoformat(timespec="seconds"), "tipo": tipo, **datos}]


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
        if estado["aviso_ciego_enviado"]:
            enviar_todos([Envio(v, "✅ El monitor de granizo volvió a tener datos",
                                "El radar responde de nuevo y la vigilancia sigue normal.", None, 2,
                                "white_check_mark") for v in vigias or [None]], sin_enviar, cfg)
        estado["fallos_seguidos"], estado["aviso_ciego_enviado"] = 0, False
    except Exception as e:
        log.error("Sin datos de radar: %s", e)
        resumen["error"] = str(e)[:300]
        estado["fallos_seguidos"] += 1
        if estado["fallos_seguidos"] >= cfg["fallos_para_avisar"] and not estado["aviso_ciego_enviado"]:
            hechos = enviar_todos([Envio(v, "⚠️ Monitor de granizo sin datos",
                                         f"El radar no respondió en las últimas {estado['fallos_seguidos']} "
                                         "consultas. Si hay tormenta, miralo a mano.", None, 3, "warning")
                                   for v in vigias or [None]], sin_enviar, cfg)
            estado["aviso_ciego_enviado"] = any(e.ok for e in hechos)
        return resumen

    resumen["fuente"] = capas.fuente
    resumen["hora_radar"] = capas.hora.isoformat() if capas.hora else None
    if capas.firma == estado["ultima_firma"] and not forzar:
        log.info("El radar no cambió desde la última consulta.")
        resumen["sin_cambios"] = True
        return resumen
    estado["ultima_firma"] = capas.firma
    if cfg["filtrar_ecos_fijos"]:
        borrar_ecos_fijos(capas)
        if capas.previa is not None:
            borrar_ecos_fijos(capas.previa)
    # Movimiento de las tormentas entre la imagen previa y la actual
    seguidas: list[Celda] = []
    if capas.previa is not None and capas.hora and capas.previa.hora:
        minutos = (capas.hora - capas.previa.hora).total_seconds() / 60
        seguidas = seguir(celdas(capas, cfg), celdas(capas.previa, cfg), minutos, cfg)

    vieja = capas.hora is not None and (ahora - capas.hora).total_seconds() / 60 > cfg["imagen_vieja_min"]
    if vieja and not estado["aviso_viejo_enviado"]:
        minutos = int((ahora - capas.hora).total_seconds() // 60)
        hechos = enviar_todos([Envio(v, "⚠️ El radar está demorado", f"La última imagen tiene {minutos} minutos.",
                                     None, 3, "warning") for v in vigias or [None]], sin_enviar, cfg)
        estado["aviso_viejo_enviado"] = any(e.ok for e in hechos)
    elif not vieja:
        estado["aviso_viejo_enviado"] = False

    envios: list[Envio] = []
    for v in vigias:
        ev = {**json.loads(json.dumps(ESTADO_VIGIA)), **estado["vigias"].get(v.clave, {})}
        res = analizar(capas, v, cfg)
        nivel = res.nivel
        # Persistencia solo para lo lejano: lo que ya está encima avisa al instante
        if cfg["persistencia"] and nivel > 0 and not res.cerca:
            antes = analizar(capas.previa, v, cfg).nivel if capas.previa is not None else 0
            if not (antes > 0 or ev["ultimo_nivel"] > 0):
                log.info("[%s] nivel %d en una sola imagen; espero confirmación.", v.nombre, nivel)
                nivel = 0
        log.info("[%s] nivel %d (radar %d) · máx %d dBZ · granizo %d%% · %d núcleo(s) · %d rayos",
                 v.nombre, nivel, res.nivel, res.dbz_max, res.granizo_max, len(res.nucleos), res.rayos_zona)
        if res.nivel > 0:
            ev["ultimo_eco"] = ahora.isoformat()
            if res.rayos_zona or res.granizo_max or res.afectacion_exacta:
                ev["senal"] = True
        ev["ultimo_nivel"] = res.nivel
        if ev["nivel_activo"] > 0 and ev.get("alerta_desde") and not ev.get("senal") \
                and _min_desde(ev["alerta_desde"], ahora) >= cfg["alerta_sospechosa_h"] * 60:
            resumen.setdefault("sospechosas", []).append(v.clave)
            if not ev.get("sospecha"):
                ev["sospecha"] = True
                log.error("[%s] %s h en alerta sin rayos ni granizo: posible eco de terreno o cambio "
                          "en el radar. Revisar.", v.nombre, cfg["alerta_sospechosa_h"])
        accion = decidir(nivel, ev, cfg, ahora)
        pronostico = anticipar(v, seguidas, cfg) if seguidas else None
        eta = pronostico[1] if pronostico else None
        if accion == "alerta":
            titulo, cuerpo = texto_alerta(res, v, capas)
            if pronostico:
                c = pronostico[0]
                cuerpo += (f"\n• Se mueve hacia el {cardinal(c.hacia)} a {c.vel_kmh:.0f} km/h: llegaría a tu "
                           f"ubicación en unos {max(5, round(eta / 5) * 5):.0f} min")
            png = imagen_anotada(capas, v, cfg, res)
            if guardar_png:
                Path(guardar_png).write_bytes(png)
            prio = 5 if nivel == 2 else 4
            tags = "rotating_light,ice_cube" if nivel == 2 else "warning,cloud_with_lightning_and_rain"

            def hecho(ev=ev, nivel=nivel, res=res):
                if not ev["nivel_activo"]:
                    ev["alerta_desde"] = ahora.isoformat()
                    ev["senal"] = bool(res.rayos_zona or res.granizo_max or res.afectacion_exacta)
                    ev.pop("sospecha", None)
                ev["nivel_activo"], ev["ultima_alerta"] = nivel, ahora.isoformat()
                anotar(ev, ahora, "alerta", nivel=nivel, dbz_max=res.dbz_max, granizo_max=res.granizo_max,
                       rayos=res.rayos_zona, afectacion_dacc=bool(res.afectacion_exacta))
            envios.append(Envio(v, titulo, cuerpo, png, prio, tags, hecho))
        elif accion == "fin":
            def hecho(ev=ev):
                ev["nivel_activo"] = 0
                for k in ("alerta_desde", "senal", "sospecha"):
                    ev.pop(k, None)
                anotar(ev, ahora, "fin")
            envios.append(Envio(v, f"🟢 Fin de alerta – {v.nombre}",
                                f"Sin núcleos fuertes en la zona hace {cfg['aviso_fin_tras_min']} min.",
                                None, 2, "white_check_mark", hecho))
        elif nivel == 0 and ev["nivel_activo"] == 0 and pronostico:
            c = pronostico[0]
            if _min_desde(ev["ultima_anticipada"], ahora) >= cfg["anticipar_repetir_min"]:
                titulo, cuerpo = texto_anticipada(c, eta, v, capas)
                accion = "anticipada"

                def hecho(ev=ev, c=c, eta=eta):
                    ev["ultima_anticipada"] = ahora.isoformat()
                    anotar(ev, ahora, "anticipada", llegada_min=round(eta), dbz_max=c.dbz_max,
                           granizo_max=c.granizo_max, vel_kmh=round(c.vel_kmh))
                envios.append(Envio(v, titulo, cuerpo, None, 4, "hourglass_flowing_sand,cloud_with_lightning",
                                    hecho))
        elif res.nivel > 0:
            log.info("[%s] alerta vigente, no se repite el aviso.", v.nombre)
        estado["vigias"][v.clave] = ev
        resumen["ubicaciones"].append({"clave": v.clave, "nivel": nivel, "dbz_max": res.dbz_max,
                                       "granizo_max": res.granizo_max, "rayos": res.rayos_zona,
                                       "llegada_min": round(eta) if eta else None, "accion": accion})
    # Los avisos se mandan todos juntos al final, de a varios a la vez
    mandados = enviar_todos(envios, sin_enviar, cfg)
    pendientes = {id(e) for e in envios} - {id(e) for e in mandados if e.ok}
    resumen["avisos_enviados"] = sum(1 for e in mandados if e.ok)
    resumen["avisos_pendientes"] = len(pendientes)
    resumen["celdas_seguidas"] = len(seguidas)
    resumen["rayos"] = None if capas.rayos is None else len(capas.rayos)
    resumen["afectacion_dacc"] = None if capas.afectacion is None else len(capas.afectacion)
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
