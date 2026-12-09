"""Reportes de granizo hechos por los suscriptores.

Reglas (acordadas el 9/12/2026):
- Solo reporta quien tiene una suscripción con al menos 24 h de antigüedad, y solo a menos
  de RADIO_REPORTE_KM de su lugar. Sin texto libre ni fotos: tamaño y cuándo, de una lista.
- El radar es un nivel de confianza, nunca un filtro: se mira el radar a la hora que dice la
  persona (hasta 24 h atrás) y el reporte se guarda siempre.
  · "radar": a menos de 10 km hubo >= 45 dBZ o probabilidad de granizo -> se muestra con 1 reporte.
  · "sin_confirmar": el radar no lo ve; se muestra solo si hay 2 reportes de códigos y
    conexiones distintas, cerca en lugar (5 km) y en tiempo (60 min).
- En el mapa duran MAPA_HORAS; quedan RECIENTES_HORAS para cruzarse entre sí, y se archivan
  ARCHIVO_DIAS días para calibrar (rotación en app.archivar_dias_cerrados).
- Los reportes no disparan alertas (por ahora).
"""
from __future__ import annotations

import io
import json
import math
from datetime import datetime, timedelta, timezone

import numpy as np
from PIL import Image

import monitor_granizo as mg

CLAVE_RECIENTES = "granizo:reportes:recientes"   # hash id -> JSON (últimas 24 h)
CLAVE_ARCHIVO = "granizo:reportes:archivo"       # hash AAAAMMDD-id -> JSON (día operativo)
CLAVE_ACTIVO = "granizo:reportes:activo"         # interruptor: "0" apaga los reportes; si falta, encendidos
CLAVE_REPUTACION = "granizo:reportes:reputacion"  # hash código (hash) -> reportes que coincidieron con la DACC

RADIO_REPORTE_KM = 10      # distancia máxima entre el reporte y el lugar suscripto
RADIO_RADAR_KM = 10        # radio en el que se busca señal del radar
DBZ_A_FAVOR = 45
ANTIGUEDAD_MIN_H = 24
MAPA_HORAS = 3
RECIENTES_HORAS = 24
CERCA_KM = 5               # dos reportes "se confirman" entre sí a esta distancia...
CERCA_MIN = 60             # ...y con sus ventanas de tiempo a menos de esto
MAX_IMAGENES = 8           # imágenes del radar a revisar por reporte (CPU y tiempo acotados)

TAMANOS = {"arveja": "Chico, como una arveja", "uva": "Mediano, como una uva",
           "nuez": "Grande, como una nuez o más"}
CUANDO = {"ahora": "Ahora", "30min": "Hace media hora", "1h": "Hace una hora",
          "3h": "Hace unas 3 horas", "anoche": "Anoche", "24h": "En las últimas 24 horas"}


def ventana(cuando: str, ahora: datetime) -> tuple[datetime, datetime] | None:
    """Intervalo (UTC) en el que pudo caer el granizo según la opción elegida."""
    m = {"ahora": (0, 15), "30min": (15, 50), "1h": (40, 100), "3h": (100, 260), "24h": (0, 24 * 60)}
    if cuando in m:
        a, b = m[cuando]
        return ahora - timedelta(minutes=b), ahora - timedelta(minutes=a)
    if cuando == "anoche":     # de las 20 de ayer a las 7 de hoy (hora argentina)
        local = ahora.astimezone(mg.HORA_ARG)
        base = local.replace(hour=0, minute=0, second=0, microsecond=0)   # medianoche de hoy
        desde = (base - timedelta(hours=4)).astimezone(timezone.utc)
        hasta = min(base + timedelta(hours=7), local).astimezone(timezone.utc)
        return desde, hasta
    return None


def dia_operativo(t: datetime) -> str:
    """Día operativo de la DACC (11:00 a 10:59 UTC) al que pertenece t."""
    return (t if t.hour >= 11 else t - timedelta(days=1)).strftime("%Y%m%d")


def _hora(dia: str, hhmmss: str) -> datetime | None:
    try:
        return datetime.strptime(dia + hhmmss, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _mascara(lat: float, lon: float, radio_km: float, alto=700, ancho=500) -> np.ndarray:
    x0, y0 = mg.latlon_a_px(lat, lon, ancho, alto)
    # ~1 km por píxel; se corrige con la escala real en este punto
    la, lo = mg.px_a_latlon(x0 + 1, y0 + 1, ancho, alto)
    la0, lo0 = mg.px_a_latlon(x0, y0, ancho, alto)
    kx = mg.distancia_km(la0, lo0, la0, lo) or 1
    ky = mg.distancia_km(la0, lo0, la, lo0) or 1
    yy, xx = np.ogrid[:alto, :ancho]
    return ((xx + 0.5 - x0) * kx) ** 2 + ((yy + 0.5 - y0) * ky) ** 2 <= radio_km ** 2


def _maximos(dbz_png: bytes | None, granizo_png: bytes | None, mascara, cfg) -> tuple[int, int]:
    tol = cfg.get("tolerancia_color", 30)
    d = g = 0
    for contenido, paleta, es_dbz in ((dbz_png, mg.PALETA_DBZ_PNG, True), (granizo_png, mg.PALETA_GRANIZO, False)):
        if not contenido:
            continue
        arr = mg.valores_por_color(np.asarray(Image.open(io.BytesIO(contenido)).convert("RGBA")), paleta, tol)
        if arr.shape != mascara.shape:
            continue
        for x, y in mg.ECOS_FIJOS:
            arr[max(0, y - 1):y + 2, max(0, x - 1):x + 2] = 0
        v = int(arr[mascara].max()) if mascara.any() else 0
        if es_dbz:
            d = v
        else:
            g = v
    return d, g


def verificar_radar(lat: float, lon: float, desde: datetime, hasta: datetime, indice: dict,
                    bajar, cfg: dict) -> dict:
    """Máximo de reflectividad y de probabilidad de granizo a menos de RADIO_RADAR_KM del punto
    entre `desde` y `hasta`. `bajar(dia, archivo)` devuelve los bytes o None.
    Ventanas cortas (<= 100 min): imágenes sueltas (hasta MAX_IMAGENES). Ventanas largas: el
    acumulado ("manga") de cada día operativo, que guarda el máximo del día."""
    mascara = _mascara(lat, lon, RADIO_RADAR_KM)
    margen = timedelta(minutes=6)
    largo = (hasta - desde) > timedelta(minutes=100)
    usadas, dbz, prob = 0, 0, 0
    if not largo:
        cand = sorted((t, dia, f[:6]) for dia, archivos in indice.items() for f in archivos
                      if f.endswith("_dbz.png") and f[:6].isdigit()
                      and (t := _hora(dia, f[:6])) and desde - margen <= t <= hasta + margen)
        if len(cand) > MAX_IMAGENES:          # repartidas en toda la ventana
            paso = (len(cand) - 1) / (MAX_IMAGENES - 1)
            cand = [cand[round(i * paso)] for i in range(MAX_IMAGENES)]
        for t, dia, h in cand:
            dp = bajar(dia, f"{h}_dbz.png")
            gp = bajar(dia, f"{h}_granizo.png") if f"{h}_granizo.png" in indice[dia] else None
            if dp is None:
                continue
            d, g = _maximos(dp, gp, mascara, cfg)
            usadas += 1
            dbz, prob = max(dbz, d), max(prob, g)
        metodo = "imagenes"
    else:
        # Último acumulado de cada día operativo que toca la ventana (sin pasarse de `hasta`)
        mejores: dict[str, tuple] = {}
        for dia, archivos in indice.items():
            for f in archivos:
                if not (f.endswith("_dbz_manga.png") and f[:6].isdigit()):
                    continue
                t = _hora(dia, f[:6])
                if t is None or t > hasta + margen:
                    continue
                op = dia_operativo(t)
                if not (dia_operativo(desde) <= op <= dia_operativo(hasta)):
                    continue
                if op not in mejores or t > mejores[op][0]:
                    mejores[op] = (t, dia, f[:6])
        for t, dia, h in mejores.values():
            dp = bajar(dia, f"{h}_dbz_manga.png")
            gp = bajar(dia, f"{h}_granizo_manga.png") if f"{h}_granizo_manga.png" in indice[dia] else None
            if dp is None and gp is None:
                continue
            d, g = _maximos(dp, gp, mascara, cfg)
            usadas += 1
            dbz, prob = max(dbz, d), max(prob, g)
        metodo = "acumulado"
    return {"dbz": dbz, "prob": prob, "imagenes": usadas, "metodo": metodo,
            "a_favor": usadas > 0 and (dbz >= DBZ_A_FAVOR or prob > 0), "sin_datos": usadas == 0}


def _solapan(a: dict, b: dict, minutos: int) -> bool:
    m = timedelta(minutes=minutos)
    return (datetime.fromisoformat(a["desde"]) - m <= datetime.fromisoformat(b["hasta"])
            and datetime.fromisoformat(b["desde"]) - m <= datetime.fromisoformat(a["hasta"]))


def corroboran(r: dict, otro: dict) -> bool:
    """Dos reportes independientes (otro código y otra conexión) cerca en lugar y tiempo."""
    return (r["c"] != otro["c"] and r["ip"] != otro["ip"]
            and mg.distancia_km(r["lat"], r["lon"], otro["lat"], otro["lon"]) <= CERCA_KM
            and _solapan(r, otro, CERCA_MIN))


def visibles(recientes: list[dict], ahora: datetime) -> list[dict]:
    """Reportes para el mapa: últimas MAPA_HORAS, con radar a favor o confirmados por otro reporte."""
    limite = ahora - timedelta(hours=MAPA_HORAS)
    salida = []
    for r in recientes:
        if datetime.fromisoformat(r["recibido"]) < limite:
            continue
        otros = sum(1 for o in recientes if o is not r and corroboran(r, o))
        if r["conf"] != "radar" and otros == 0:
            continue
        hasta = datetime.fromisoformat(r["hasta"])
        salida.append({"lat": r["lat"], "lon": r["lon"], "tam": r["tam"], "conf": r["conf"],
                       "cuando": r["cuando"], "otros": otros, "dbz": r.get("dbz", 0), "prob": r.get("prob", 0),
                       "hace_min": max(0, round((ahora - hasta).total_seconds() / 60))})
    return sorted(salida, key=lambda x: x["hace_min"])


def podar_recientes(db, recientes: dict, ahora: datetime) -> list[dict]:
    """Borra de 'recientes' lo que tiene más de RECIENTES_HORAS (ya está en el archivo)."""
    vivos = []
    limite = ahora - timedelta(hours=RECIENTES_HORAS)
    for rid, texto in recientes.items():
        try:
            r = json.loads(texto)
            if datetime.fromisoformat(r["recibido"]) >= limite:
                vivos.append(r)
                continue
        except (TypeError, ValueError, KeyError):
            pass
        db.hdel(CLAVE_RECIENTES, rid)
    return vivos


def puntuar_con_dacc(db, dia: str, afectacion: list | None) -> int:
    """Al cerrar un día operativo: los reportes de ese día en un distrito que la DACC marcó con
    granizo quedan marcados y suman confianza a su código. Devuelve cuántos coincidieron."""
    if not afectacion:
        return 0
    n = 0
    for campo in db.hkeys(CLAVE_ARCHIVO):
        if not campo.startswith(dia + "-"):
            continue
        r = json.loads(db.hget(CLAVE_ARCHIVO, campo) or "{}")
        if r.get("dacc") is not None or not r.get("dep"):
            continue
        r["dacc"] = any(mg._mismo_lugar(a.get("departamento"), r["dep"]) and
                        (not r.get("dis") or mg._mismo_lugar(a.get("distrito"), r["dis"]))
                        for a in afectacion if isinstance(a, dict))
        db.hset(CLAVE_ARCHIVO, campo, json.dumps(r, separators=(",", ":")))
        if r["dacc"]:
            n += 1
            db.hset(CLAVE_REPUTACION, r["c"], str(int(db.hget(CLAVE_REPUTACION, r["c"]) or 0) + 1))
    return n


def redondear(x: float) -> float:
    """~1 km: no se guarda la ubicación exacta de nadie."""
    return round(x, 2)


def km_entre(a_lat, a_lon, b_lat, b_lon) -> float:
    return mg.distancia_km(a_lat, a_lon, b_lat, b_lon) if all(map(math.isfinite, (a_lat, a_lon, b_lat, b_lon))) else 1e9


def activos(db) -> bool:
    """Interruptor en Redis: SET granizo:reportes:activo 0 los apaga; cualquier otro valor o nada, encendidos."""
    try:
        return str(db.get(CLAVE_ACTIVO) or "1").strip() != "0"
    except Exception:
        return True
