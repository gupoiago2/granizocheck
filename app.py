"""App web para Vercel (Flask).

  GET  /                          mapa para elegir la ubicación y suscribirse
  GET  /api/radar                 última imagen del radar y su georreferencia
  POST /api/suscripciones         alta: {nombre, lat, lon, ntfy?, push?}; el servidor crea el tema de ntfy
  GET  /api/push/clave            clave pública VAPID para Web Push
  GET  /api/suscripciones/<id>    lugar e historial de avisos de esa suscripción
  DELETE /api/suscripciones/<id>  baja (el id es secreto, se entrega en el alta)
  GET|POST /api/check             un ciclo del monitor; lo llama el cron externo
                                  con  Authorization: Bearer <CRON_SECRET>
  GET  /api/salud                 último ciclo y mensajes ntfy del día (sin datos personales)
  POST /api/reportes              reporte de granizo de un suscriptor: {codigo, tam, cuando, lat?, lon?}
  GET  /api/reportes              reportes visibles en el mapa (últimas 3 h)

Seguridad: temas de ntfy aleatorios de 128 bits generados acá, límite de altas y
bajas por IP, tope diario de mensajes ntfy (el plan gratis de ntfy.sh corta
cerca de 250 por día), cabeceras CSP y afines, y cuerpo de pedido acotado.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, request, send_from_directory

import almacenamiento as alm
import reportes as rep
import webpush
import monitor_granizo as mg

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("granizo.app")

AQUI = Path(__file__).resolve().parent
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 4096        # los pedidos legítimos pesan unos 100 bytes

ID_VALIDO = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_SUSCRIPCIONES = int(os.environ.get("MAX_SUSCRIPCIONES", "300"))
ALTAS_POR_IP_HORA = int(os.environ.get("ALTAS_POR_IP_HORA", "5"))
BAJAS_POR_IP_HORA = int(os.environ.get("BAJAS_POR_IP_HORA", "20"))
REPORTES_POR_IP_HORA = int(os.environ.get("REPORTES_POR_IP_HORA", "3"))
REPORTES_TOPE_DIARIO = int(os.environ.get("REPORTES_TOPE_DIARIO", "150"))
REPORTE_CADA_MIN = 30          # un reporte cada 30 min por código
NTFY_TOPE_DIARIO = int(os.environ.get("NTFY_TOPE_DIARIO", "250"))
# Por encima de este número de mensajes en el día se frenan las altas, para que
# lo que queda del cupo de ntfy.sh quede para las alertas.
NTFY_RESERVA_ALTAS = int(os.environ.get("NTFY_RESERVA_ALTAS", "200"))
CFG = mg.cargar_config(AQUI / "config.json")
_cache_radar = {"t": 0.0, "datos": None}
_cache_reportes = {"t": 0.0, "datos": None}


CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' https://unpkg.com",
    "style-src 'self' 'unsafe-inline' https://unpkg.com",
    "img-src 'self' data: https://tile.openstreetmap.org https://unpkg.com https://www2.contingencias.mendoza.gov.ar",
    "connect-src 'self' https://nominatim.openstreetmap.org",
    "worker-src 'self'", "manifest-src 'self'",
    "object-src 'none'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'",
])


@app.after_request
def cabeceras_seguridad(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
    resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if request.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


UA = {"User-Agent": "granizocheck/1.0 (+https://granizocheck.vercel.app)"}


def lugar_admin(lat: float, lon: float) -> tuple[str | None, str | None]:
    """Departamento y distrito según OpenStreetMap, para cruzar con la afectación
    de la DACC. Solo se envían las coordenadas. Si falla, (None, None)."""
    try:
        r = requests.get("https://nominatim.openstreetmap.org/reverse", headers=UA, timeout=6,
                         params={"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 14,
                                 "addressdetails": 1, "accept-language": "es"})
        a = r.json().get("address", {})
        dep = a.get("county") or a.get("state_district")
        dis = a.get("city") or a.get("town") or a.get("village") or a.get("suburb") or a.get("hamlet")
        return dep, dis
    except Exception as e:
        log.warning("Nominatim no respondió: %s", type(e).__name__)
        return None, None


def _completar_lugares(db, subs: dict, maximo: int = 1) -> None:
    """Suscripciones viejas sin departamento: se completan de a una por ciclo
    (Nominatim pide como mucho un pedido por segundo)."""
    hechos = 0
    for sid, texto in subs.items():
        if hechos >= maximo:
            return
        s = json.loads(texto)
        if "departamento" in s:
            continue
        hechos += 1
        dep, dis = lugar_admin(float(s["lat"]), float(s["lon"]))
        if dep:
            s["departamento"], s["distrito"] = dep, dis
            db.hset(alm.CLAVE_SUSCRIPCIONES, sid, json.dumps(s))


ARCHIVO_AFECTACION = "granizo:archivo:afectacion"   # hash AAAAMMDD -> JSON del día operativo
ARCHIVO_MANGA = "granizo:archivo:manga"             # hash AAAAMMDD_granizo_manga -> PNG en base64
# Plan gratis de Upstash: 250 MB y 500.000 comandos por mes. Cada día archivado pesa
# ~12 KB (afectación + manga de granizo; la manga de reflectividad, ~130 KB, no se
# guarda), así que 60 días son menos de 1 MB.
ARCHIVO_DIAS = int(os.environ.get("ARCHIVO_DIAS", "60"))


def archivar_dias_cerrados(db) -> list[str]:
    """Guarda la afectación diaria y las mangas de cada día operativo ya cerrado
    (11 a 10:59 UTC). El servidor de la DACC solo conserva unos 4 días."""
    import base64
    nuevos = []
    idx = requests.get(f"{mg.BASE_WEB}/file_list.json", headers=UA, timeout=10).json()
    ahora = datetime.now(timezone.utc)
    actual = (ahora if ahora.hour >= 11 else ahora - timedelta(days=1)).strftime("%Y%m%d")
    for dia in sorted(idx):
        if dia >= actual or db.hget(ARCHIVO_AFECTACION, dia) is not None:
            continue
        r = requests.get(f"{mg.BASE_WEB}/{dia}/manga_afectacion_diaria.json", headers=UA, timeout=10)
        db.hset(ARCHIVO_AFECTACION, dia, r.text if r.ok else "null")
        try:
            rep.puntuar_con_dacc(db, dia, r.json() if r.ok else None)
        except Exception as e:
            log.warning("No pude cruzar reportes con la DACC: %s", type(e).__name__)
        m = requests.get(f"{mg.BASE_WEB}/{dia}/_granizo_manga.png", headers=UA, timeout=15)
        if m.ok and len(m.content) < 200_000:
            db.hset(ARCHIVO_MANGA, f"{dia}_granizo_manga", base64.b64encode(m.content).decode())
        nuevos.append(dia)
    if nuevos:   # rotación: solo los últimos ARCHIVO_DIAS días
        limite = (ahora - timedelta(days=ARCHIVO_DIAS)).strftime("%Y%m%d")
        for hash_ in (ARCHIVO_AFECTACION, ARCHIVO_MANGA, rep.CLAVE_ARCHIVO):
            for campo in db.hkeys(hash_):
                if campo[:8] < limite:
                    db.hdel(hash_, campo)
    return nuevos


def _db():
    db = alm.conectar()
    # Cuenta cada mensaje que sale por ntfy, por día UTC
    mg.AL_ENVIAR_NTFY = lambda: db.incr(_clave_ntfy_hoy(), 2 * 86400)
    return db


def _clave_ntfy_hoy() -> str:
    return "granizo:ntfy:" + datetime.now(timezone.utc).strftime("%Y%m%d")


def _ntfy_hoy(db) -> int:
    return int(db.get(_clave_ntfy_hoy()) or 0)


def _ip() -> str:
    # En Vercel, x-real-ip y x-forwarded-for los pone la plataforma
    ip = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]
    ip = ip.strip() or request.remote_addr or "?"
    return hashlib.sha256(ip.encode()).hexdigest()[:16]      # no se guarda la IP en claro


def _excede(db, accion: str, limite: int) -> bool:
    hora = datetime.now(timezone.utc).strftime("%Y%m%d%H")
    return db.incr(f"granizo:limite:{accion}:{_ip()}:{hora}", 3600) > limite


def _demasiados():
    return jsonify(error="Demasiados intentos desde tu conexión. Probá de nuevo en una hora."), 429


def _quitar_push(db, subs: dict, v) -> None:
    """El navegador revocó el permiso: se borra el push; si no queda ningún canal, la suscripción."""
    for sid, texto in subs.items():
        s = json.loads(texto)
        if s.get("push") and s.get("push") == v.push:
            s.pop("push")
            if s.get("usar_ntfy", True):
                db.hset(alm.CLAVE_SUSCRIPCIONES, sid, json.dumps(s))
            else:
                db.hdel(alm.CLAVE_SUSCRIPCIONES, sid)


def _vigias(subs: dict) -> list[mg.Vigia]:
    vigias = []
    for sid, texto in subs.items():
        try:
            s = json.loads(texto)
            vigias.append(mg.Vigia(nombre=s["nombre"], lat=float(s["lat"]), lon=float(s["lon"]),
                                   ntfy_topic=s["ntfy_topic"], departamento=s.get("departamento"),
                                   distrito=s.get("distrito"), push=s.get("push"),
                                   usar_ntfy=s.get("usar_ntfy", True)))
        except Exception:
            log.warning("Suscripción %s ilegible; se saltea", sid)
    return vigias


@app.errorhandler(alm.SinAlmacenamiento)
def sin_almacenamiento(e):
    log.error("%s", e)
    return jsonify(error="El servicio todavía no está configurado (falta la base de datos)."), 503


@app.errorhandler(413)
def muy_grande(e):
    return jsonify(error="Pedido demasiado grande."), 413


@app.get("/")
def inicio():
    return send_from_directory(AQUI / "public", "index.html")


@app.get("/app.js")
def app_js():
    return send_from_directory(AQUI / "public", "app.js", mimetype="text/javascript", max_age=300)


def manga_del_dia(idx: dict, ahora: datetime) -> tuple[str | None, str | None]:
    """Último acumulado ("manga") de granizo del día operativo de la DACC (11:00 a 10:59 UTC).
    A las 00:00 UTC la reflectividad pasa a la carpeta de la fecha nueva, pero el acumulado sigue
    en la carpeta del día operativo (o se demora): se busca en las dos últimas carpetas el más
    reciente que sea del día operativo en curso."""
    inicio = ahora.replace(hour=11, minute=0, second=0, microsecond=0)
    if ahora < inicio:
        inicio -= timedelta(days=1)
    mejor = None
    for dia in sorted(idx)[-2:]:
        for f in idx[dia]:
            if not (f.endswith("_granizo_manga.png") and f[:6].isdigit()):
                continue
            try:
                t = datetime.strptime(dia + f[:6], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if inicio <= t <= ahora + timedelta(minutes=5) and (mejor is None or t > mejor[0]):
                mejor = (t, f"{mg.BASE_WEB}/{dia}/{f}")
    return (mejor[1], mejor[0].isoformat()) if mejor else (None, None)


def manga_de_ayer(idx: dict, ahora: datetime) -> tuple[str | None, str | None]:
    """Acumulado de granizo completo del día operativo anterior: el último publicado antes
    de que empiece el día en curso (está en la carpeta de ese día o en la siguiente)."""
    inicio = ahora.replace(hour=11, minute=0, second=0, microsecond=0)
    if ahora < inicio:
        inicio -= timedelta(days=1)
    desde = inicio - timedelta(days=1)
    mejor = None
    for dia in sorted(idx)[-3:]:
        for f in idx[dia]:
            if not (f.endswith("_granizo_manga.png") and f[:6].isdigit()):
                continue
            try:
                t = datetime.strptime(dia + f[:6], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if desde <= t < inicio and (mejor is None or t > mejor[0]):
                mejor = (t, f"{mg.BASE_WEB}/{dia}/{f}")
    return (mejor[1], mejor[0].isoformat()) if mejor else (None, None)


@app.get("/api/radar")
def radar():
    if time.time() - _cache_radar["t"] > 60 or not _cache_radar["datos"]:
        datos = {"limites": [[mg.LAT_S, mg.LON_O], [mg.LAT_N, mg.LON_E]],
                 "mendoza": mg.MENDOZA, "dbz": None, "granizo": None, "granizo_dia": None, "granizo_dia_hora": None,
                 "granizo_ayer": None, "granizo_ayer_hora": None, "zonas_granizo": None, "hora": None,
                 "radio_km": CFG["radio_km"], "margen_km": CFG["margen_aguas_arriba_km"],
                 "sector": [CFG["sector_desde_grados"], CFG["sector_hasta_grados"]]}
        try:
            idx = requests.get(f"{mg.BASE_WEB}/file_list.json", timeout=10).json()
            dia = max(idx)
            hhmmss = sorted(f[:6] for f in idx[dia] if f.endswith("_dbz.png") and f[:6].isdigit())[-1]
            datos["dbz"] = f"{mg.BASE_WEB}/{dia}/{hhmmss}_dbz.png"
            if f"{hhmmss}_granizo.png" in idx[dia]:
                datos["granizo"] = f"{mg.BASE_WEB}/{dia}/{hhmmss}_granizo.png"
                try:
                    png = requests.get(datos["granizo"], timeout=10)
                    png.raise_for_status()
                    datos["zonas_granizo"] = mg.zonas_granizo(png.content, CFG)[:30]
                except Exception as e:
                    log.warning("No pude leer la capa de granizo: %s", type(e).__name__)
            datos["granizo_dia"], datos["granizo_dia_hora"] = manga_del_dia(idx, datetime.now(timezone.utc))
            datos["granizo_ayer"], datos["granizo_ayer_hora"] = manga_de_ayer(idx, datetime.now(timezone.utc))
            datos["hora"] = datetime.strptime(dia + hhmmss, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
        except Exception as e:
            log.warning("No pude leer el índice del radar: %s", e)
        _cache_radar.update(t=time.time(), datos=datos)
    return jsonify(_cache_radar["datos"])


@app.post("/api/suscripciones")
def suscribir():
    d = request.get_json(silent=True) or {}
    try:
        lat, lon = float(d.get("lat")), float(d.get("lon"))
    except (TypeError, ValueError):
        return jsonify(error="Latitud o longitud inválida."), 400
    problema = mg.validar_ubicacion(lat, lon)
    if problema:
        return jsonify(error=f"La ubicación {problema}."), 400
    # Solo texto común: sin caracteres de control ni marcado
    nombre = re.sub(r"[^\w .,()/-]", "", str(d.get("nombre") or ""), flags=re.UNICODE)
    nombre = re.sub(r"\s+", " ", nombre).strip()[:40] or "Mi ubicación"

    db = _db()
    if _excede(db, "alta", ALTAS_POR_IP_HORA):
        return _demasiados()
    if db.hlen(alm.CLAVE_SUSCRIPCIONES) >= MAX_SUSCRIPCIONES:
        return jsonify(error="Se alcanzó el máximo de suscripciones de esta prueba."), 503
    if _ntfy_hoy(db) >= NTFY_RESERVA_ALTAS:
        return jsonify(error="Hoy no se aceptan más altas para no agotar el cupo de avisos. Probá mañana."), 503
    # El tema lo genera el servidor: 128 bits al azar, imposible de adivinar.
    # Cualquiera que conozca un tema de ntfy.sh puede leerlo y publicar en él.
    # Canales: Web Push de este navegador, app ntfy, o ambos
    push = d.get("push")
    if push is not None and not webpush.suscripcion_valida(push):
        return jsonify(error="La suscripción de notificaciones del navegador no es válida."), 400
    if push is not None and not webpush.configurado():
        return jsonify(error="Las notificaciones del navegador todavía no están activadas en el servidor."), 503
    usar_ntfy = bool(d.get("ntfy", push is None))
    if not usar_ntfy and push is None:
        return jsonify(error="Elegí al menos un canal: notificaciones del navegador o app ntfy."), 400
    topic = "granizo-" + secrets.token_hex(16)
    sid = secrets.token_urlsafe(18)
    dep, dis = lugar_admin(lat, lon)
    registro = {"nombre": nombre, "lat": round(lat, 5), "lon": round(lon, 5), "ntfy_topic": topic,
                "usar_ntfy": usar_ntfy, "alta": datetime.now(timezone.utc).isoformat()}
    if push is not None:
        registro["push"] = {"endpoint": push["endpoint"],
                            "keys": {"p256dh": push["keys"]["p256dh"], "auth": push["keys"]["auth"]}}
    if dep:
        registro.update(departamento=dep, distrito=dis)
    db.hset(alm.CLAVE_SUSCRIPCIONES, sid, json.dumps(registro))
    v = mg.Vigia(nombre, lat, lon, ntfy_topic=topic)
    enviado_ntfy = enviado_push = False
    if usar_ntfy:
        enviado_ntfy = mg.enviar_ntfy(topic, "✅ Suscripción al monitor de granizo",
                                      f"Vas a recibir alertas para {nombre}. Para darte de baja guardá este código: {sid}",
                                      None, 3, "white_check_mark")
    if push is not None:
        enviado_push = mg.enviar_push(mg.Vigia(nombre, lat, lon, push=registro["push"]),
                                      "✅ Avisos activados", f"Vas a recibir alertas de granizo para {nombre}.", 3)
    log.info("Alta %s (%s) ntfy=%s push=%s", sid[:4], v.clave, usar_ntfy, push is not None)
    return jsonify(id=sid, ntfy_topic=topic if usar_ntfy else None, usar_ntfy=usar_ntfy,
                   push=push is not None, confirmacion_enviada=enviado_ntfy or enviado_push,
                   push_confirmado=enviado_push), 201


@app.get("/api/push/clave")
def clave_push():
    return jsonify(disponible=webpush.configurado(), publica=os.environ.get("VAPID_PUBLIC_KEY"))


@app.get("/api/suscripciones/<sid>")
def ver_suscripcion(sid):
    db = _db()
    if _excede(db, "consulta", BAJAS_POR_IP_HORA * 3):
        return _demasiados()
    texto = db.hget(alm.CLAVE_SUSCRIPCIONES, sid) if ID_VALIDO.match(sid) else None
    if not texto:
        return jsonify(error="No encontré esa suscripción."), 404
    s = json.loads(texto)
    v = mg.Vigia(nombre=s["nombre"], lat=float(s["lat"]), lon=float(s["lon"]))
    ev = json.loads(db.get(alm.CLAVE_ESTADO) or "{}").get("vigias", {}).get(v.clave, {})
    historial = json.loads(db.hget(alm.CLAVE_HISTORIAL, v.clave) or "[]") or ev.get("historial") or []
    return jsonify(nombre=s["nombre"], lat=s["lat"], lon=s["lon"], alta=s.get("alta"),
                   departamento=s.get("departamento"), distrito=s.get("distrito"),
                   nivel_activo=ev.get("nivel_activo", 0), push="push" in s, ntfy=s.get("usar_ntfy", True),
                   reportar_desde=_reportar_desde(s),
                   historial=list(reversed(historial)))


@app.post("/api/suscripciones/recuperar")
def recuperar_por_push():
    """Devuelve el código de la suscripción ligada a la suscripción Web Push de este dispositivo.
    Solo el propio navegador conoce su endpoint de push, así que sirve como prueba de que es suyo."""
    db = _db()
    if _excede(db, "recuperar", BAJAS_POR_IP_HORA):
        return _demasiados()
    endpoint = str((request.get_json(silent=True) or {}).get("endpoint") or "")
    if not endpoint.startswith("https://") or len(endpoint) > 1024:
        return jsonify(error="Endpoint inválido."), 400
    for sid, texto in db.hgetall(alm.CLAVE_SUSCRIPCIONES).items():
        try:
            s = json.loads(texto)
        except (TypeError, ValueError):
            continue
        if (s.get("push") or {}).get("endpoint") == endpoint:
            return jsonify(id=sid, nombre=s["nombre"], lat=s["lat"], lon=s["lon"])
    return jsonify(error="Este dispositivo no tiene una suscripción con notificaciones."), 404


def _reportar_desde(s: dict) -> str | None:
    """Desde cuándo esta suscripción puede reportar granizo (None = ya puede)."""
    try:
        desde = datetime.fromisoformat(s["alta"]) + timedelta(hours=rep.ANTIGUEDAD_MIN_H)
    except (KeyError, TypeError, ValueError):
        return None          # suscripciones de antes de guardar la fecha de alta
    return desde.isoformat() if desde > datetime.now(timezone.utc) else None


def _radar_en(lat: float, lon: float, desde: datetime, hasta: datetime) -> dict:
    """Mira el radar de la DACC a la hora del reporte. Si no hay datos, no descarta el reporte."""
    try:
        sesion = requests.Session()
        sesion.headers.update(UA)
        idx = sesion.get(f"{mg.BASE_WEB}/file_list.json", timeout=10).json()

        def bajar(dia, archivo):
            try:
                r = sesion.get(f"{mg.BASE_WEB}/{dia}/{archivo}", timeout=10)
                return r.content if r.ok else None
            except Exception:
                return None
        return rep.verificar_radar(lat, lon, desde, hasta, idx, bajar, CFG)
    except Exception as e:
        log.warning("Reporte sin radar: %s", type(e).__name__)
        return {"dbz": 0, "prob": 0, "imagenes": 0, "metodo": None, "a_favor": False, "sin_datos": True}


@app.post("/api/reportes")
def reportar():
    """Reporte de granizo de un suscriptor. Nunca se descarta: el radar solo decide si se
    muestra enseguida ("radar") o si espera un segundo reporte independiente ("sin_confirmar")."""
    d = request.get_json(silent=True) or {}
    tam, cuando, sid = str(d.get("tam") or ""), str(d.get("cuando") or ""), str(d.get("codigo") or "")
    if tam not in rep.TAMANOS or cuando not in rep.CUANDO:
        return jsonify(error="Elegí el tamaño y cuándo cayó."), 400
    db = _db()
    if not rep.activos(db):
        return jsonify(error="Los reportes están pausados por el momento."), 503
    if _excede(db, "reporte", REPORTES_POR_IP_HORA):
        return _demasiados()
    texto = db.hget(alm.CLAVE_SUSCRIPCIONES, sid) if ID_VALIDO.match(sid) else None
    if not texto:
        return jsonify(error="Para reportar hace falta tener avisos activos en este dispositivo."), 403
    s = json.loads(texto)
    desde_cuando = _reportar_desde(s)
    if desde_cuando:
        return jsonify(error="Podés reportar a partir de las 24 horas de activar los avisos.",
                       reportar_desde=desde_cuando), 403
    try:
        lat = float(d.get("lat", s["lat"]))
        lon = float(d.get("lon", s["lon"]))
    except (TypeError, ValueError):
        return jsonify(error="Latitud o longitud inválida."), 400
    if rep.km_entre(lat, lon, float(s["lat"]), float(s["lon"])) > rep.RADIO_REPORTE_KM:
        return jsonify(error=f"Solo se puede reportar a menos de {rep.RADIO_REPORTE_KM} km de tu lugar."), 400
    codigo = hashlib.sha256(sid.encode()).hexdigest()[:12]
    if db.incr(f"granizo:reporte:codigo:{codigo}", REPORTE_CADA_MIN * 60) > 1:
        return jsonify(error="Ya mandaste un reporte hace poco. Podés mandar otro en media hora."), 429
    ahora = datetime.now(timezone.utc)
    if db.incr("granizo:reportes:dia:" + ahora.strftime("%Y%m%d"), 2 * 86400) > REPORTES_TOPE_DIARIO:
        return jsonify(error="Hoy se alcanzó el máximo de reportes. Gracias igual."), 503
    desde, hasta = rep.ventana(cuando, ahora)
    radar = _radar_en(lat, lon, desde, hasta)
    rid = secrets.token_hex(5)
    r = {"id": rid, "c": codigo, "ip": _ip()[:12], "lat": rep.redondear(lat), "lon": rep.redondear(lon),
         "tam": tam, "cuando": cuando, "desde": desde.isoformat(timespec="minutes"),
         "hasta": hasta.isoformat(timespec="minutes"), "recibido": ahora.isoformat(timespec="seconds"),
         "dbz": radar["dbz"], "prob": radar["prob"], "met": radar["metodo"],
         "conf": "radar" if radar["a_favor"] else "sin_confirmar",
         "dep": s.get("departamento"), "dis": s.get("distrito")}
    recientes = rep.podar_recientes(db, db.hgetall(rep.CLAVE_RECIENTES), ahora)
    otros = sum(1 for o in recientes if rep.corroboran(r, o))
    compacto = json.dumps(r, separators=(",", ":"))
    db.hset(rep.CLAVE_RECIENTES, rid, compacto)
    db.hset(rep.CLAVE_ARCHIVO, f"{rep.dia_operativo(hasta)}-{rid}", compacto)
    _cache_reportes["t"] = 0.0
    visible = r["conf"] == "radar" or otros > 0
    log.info("Reporte %s conf=%s otros=%d dbz=%s prob=%s", rid, r["conf"], otros, r["dbz"], r["prob"])
    if r["conf"] == "radar":
        mensaje = "Gracias. El radar vio una tormenta fuerte cerca a esa hora: tu reporte ya está en el mapa."
    elif visible:
        mensaje = "Gracias. Otra persona reportó lo mismo cerca: tu reporte ya está en el mapa como sin confirmar por radar."
    else:
        mensaje = ("Gracias. El radar no muestra una tormenta fuerte cerca a esa hora, así que tu reporte "
                   "queda guardado y aparece en el mapa si otra persona reporta lo mismo.")
    return jsonify(ok=True, conf=r["conf"], visible=visible, mensaje=mensaje,
                   radar={"dbz": r["dbz"], "prob": r["prob"], "sin_datos": radar["sin_datos"]}), 201


@app.get("/api/reportes")
def ver_reportes():
    if time.time() - _cache_reportes["t"] > 60 or _cache_reportes["datos"] is None:
        db = _db()
        lista = []
        for texto in (db.hgetall(rep.CLAVE_RECIENTES).values() if rep.activos(db) else []):
            try:
                lista.append(json.loads(texto))
            except (TypeError, ValueError):
                pass
        activo = rep.activos(db)
        _cache_reportes.update(t=time.time(), activo=activo,
                               datos=rep.visibles(lista, datetime.now(timezone.utc)) if activo else [])
    resp = jsonify(reportes=_cache_reportes["datos"], activo=_cache_reportes.get("activo", True), horas=rep.MAPA_HORAS,
                   aviso="Reportes de personas suscriptas. No son datos oficiales.")
    # La CDN de Vercel lo sirve 1 min sin volver a Redis (cuida el cupo gratis de Upstash)
    resp.headers["Cache-Control"] = "public, max-age=60, s-maxage=60"
    return resp


@app.patch("/api/suscripciones/<sid>")
def editar(sid):
    """Cambia el lugar o el nombre sin tocar el resto de la suscripción: mismo código,
    mismas notificaciones y mismo tema de ntfy. El historial pasa al lugar nuevo."""
    d = request.get_json(silent=True) or {}
    db = _db()
    if _excede(db, "edicion", BAJAS_POR_IP_HORA):
        return _demasiados()
    texto = db.hget(alm.CLAVE_SUSCRIPCIONES, sid) if ID_VALIDO.match(sid) else None
    if not texto:
        return jsonify(error="No encontré esa suscripción."), 404
    s = json.loads(texto)
    try:
        lat = float(d.get("lat", s["lat"]))
        lon = float(d.get("lon", s["lon"]))
    except (TypeError, ValueError):
        return jsonify(error="Latitud o longitud inválida."), 400
    problema = mg.validar_ubicacion(lat, lon)
    if problema:
        return jsonify(error=f"La ubicación {problema}."), 400
    nombre = s["nombre"]
    if "nombre" in d:
        nombre = re.sub(r"[^\w .,()/-]", "", str(d.get("nombre") or ""), flags=re.UNICODE)
        nombre = re.sub(r"\s+", " ", nombre).strip()[:40] or "Mi ubicación"
    antes = mg.Vigia(s["nombre"], float(s["lat"]), float(s["lon"]))
    despues = mg.Vigia(nombre, lat, lon)
    movido = (round(lat, 5), round(lon, 5)) != (round(float(s["lat"]), 5), round(float(s["lon"]), 5))
    s.update(nombre=nombre, lat=round(lat, 5), lon=round(lon, 5))
    if movido:
        dep, dis = lugar_admin(lat, lon)
        s.pop("departamento", None); s.pop("distrito", None)
        if dep:
            s.update(departamento=dep, distrito=dis)
    db.hset(alm.CLAVE_SUSCRIPCIONES, sid, json.dumps(s))
    if antes.clave != despues.clave:
        # El historial va atado al lugar: se copia al nuevo con una línea que marca el cambio.
        # El estado de alerta no se copia: el lugar nuevo arranca de cero y avisa si hay tormenta.
        historial = json.loads(db.hget(alm.CLAVE_HISTORIAL, antes.clave) or "[]")
        if movido:
            historial.append({"momento": datetime.now(timezone.utc).isoformat(), "nivel": 0,
                              "titulo": f"Lugar cambiado a {nombre}", "tipo": "cambio"})
        db.hset(alm.CLAVE_HISTORIAL, despues.clave, json.dumps(historial[-mg.MAX_HISTORIAL:]))
        db.hdel(alm.CLAVE_HISTORIAL, antes.clave)
    if movido:
        v = mg.Vigia(nombre, lat, lon, ntfy_topic=s.get("ntfy_topic") if s.get("usar_ntfy", True) else None,
                     push=s.get("push"))
        titulo, cuerpo = "📍 Lugar actualizado", f"Ahora vigilamos {nombre}."
        if v.push:
            mg.enviar_push(v, titulo, cuerpo, 3)
        if v.ntfy_topic:
            mg.enviar_ntfy(v.ntfy_topic, titulo, cuerpo, None, 3, "round_pushpin")
    log.info("Edición %s (%s -> %s) movido=%s", sid[:4], antes.clave, despues.clave, movido)
    return jsonify(id=sid, nombre=nombre, lat=s["lat"], lon=s["lon"],
                   departamento=s.get("departamento"), distrito=s.get("distrito"))


@app.delete("/api/suscripciones/<sid>")
def baja(sid):
    db = _db()
    if _excede(db, "baja", BAJAS_POR_IP_HORA):
        return _demasiados()
    if not ID_VALIDO.match(sid) or not db.hdel(alm.CLAVE_SUSCRIPCIONES, sid):
        return jsonify(error="No encontré esa suscripción."), 404
    return jsonify(ok=True)


def _autorizado() -> bool:
    secreto = os.environ.get("CRON_SECRET", "")
    if not secreto:
        return False
    # Solo por cabecera: un ?clave= en la URL queda en logs e historiales
    dado = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return hmac.compare_digest(dado.encode(), secreto.encode())


def sacar_historial(db, estado: dict) -> None:
    """El historial de avisos va en un hash aparte y se escribe solo cuando hay un evento.
    Así el estado que se lee y escribe en cada ciclo queda chico (~250 bytes por ubicación)."""
    for clave, ev in estado.get("vigias", {}).items():
        nuevos = ev.pop("historial", None)
        if nuevos:
            lista = json.loads(db.hget(alm.CLAVE_HISTORIAL, clave) or "[]") + nuevos
            db.hset(alm.CLAVE_HISTORIAL, clave, json.dumps(lista[-mg.MAX_HISTORIAL:]))


def _borrar_prueba(db, subs: dict) -> None:
    """Limpieza única: borra la suscripción de prueba "Prueba Claude" creada el 8/12/2026 al probar el sitio.
    Se puede quitar este código una vez que se ejecutó."""
    for sid, texto in list(subs.items()):
        try:
            s = json.loads(texto)
        except (TypeError, ValueError):
            continue
        if s.get("nombre") == "Prueba Claude" and str(s.get("alta") or "2026-12-08").startswith("2026-12-08"):
            db.hdel(alm.CLAVE_SUSCRIPCIONES, sid)
            subs.pop(sid, None)
            log.info("Borrada la suscripción de prueba")


@app.route("/api/check", methods=["GET", "POST"])
def check():
    if not _autorizado():
        return jsonify(error="No autorizado"), 401
    db = _db()
    if not db.tomar_candado("granizo:candado", 110):
        return jsonify(ok=True, omitido="Ya hay un chequeo en curso"), 200
    try:
        # Tareas livianas, como mucho una vez por hora
        if db.tomar_candado("granizo:tareas_horarias", 3600):
            try:
                dias = archivar_dias_cerrados(db)
                if dias:
                    log.info("Archivados días operativos: %s", ", ".join(dias))
            except Exception as e:
                log.warning("No pude archivar la afectación: %s", type(e).__name__)
        subs = db.hgetall(alm.CLAVE_SUSCRIPCIONES)
        _borrar_prueba(db, subs)
        try:
            _completar_lugares(db, subs)
        except Exception as e:
            log.warning("No pude completar lugares: %s", type(e).__name__)
        vigias = _vigias(subs)
        mg.AL_VENCER_PUSH = lambda v: _quitar_push(db, subs, v)
        if not vigias:
            publico = {"momento": datetime.now(timezone.utc).isoformat(), "suscripciones": 0,
                       "omitido": "No hay suscripciones"}
            db.set(alm.CLAVE_RESUMEN, json.dumps(publico))
            return jsonify(ok=True, **publico), 200
        texto_estado = db.get(alm.CLAVE_ESTADO) or "{}"
        estado = json.loads(texto_estado)
        antes = json.dumps(estado, sort_keys=True)
        claves_antes = set(estado.get("vigias", {}))
        sacar_historial(db, estado)          # migra el historial que quedaba dentro del estado
        forzar = request.args.get("forzar") == "1"
        resumen = mg.procesar(CFG, vigias, estado, lambda: mg.descargar(CFG), forzar=forzar)
        sacar_historial(db, estado)          # eventos nuevos de este ciclo
        for clave in claves_antes - set(estado.get("vigias", {})):
            db.hdel(alm.CLAVE_HISTORIAL, clave)   # ubicaciones dadas de baja
        despues = json.dumps(estado, sort_keys=True)
        if despues != antes:
            db.set(alm.CLAVE_ESTADO, despues)
        publico = {"momento": datetime.now(timezone.utc).isoformat(), "hora_radar": resumen["hora_radar"],
                   "fuente": resumen["fuente"], "suscripciones": len(vigias),
                   "en_alerta": sum(1 for u in resumen["ubicaciones"] if u["nivel"] > 0),
                   "en_camino": sum(1 for u in resumen["ubicaciones"] if u.get("llegada_min")),
                   "celdas_seguidas": resumen.get("celdas_seguidas"), "rayos_region": resumen.get("rayos"),
                   "distritos_afectados_dacc": resumen.get("afectacion_dacc"),
                   "alertas_sospechosas": len(resumen.get("sospechosas", [])),
                   "sin_cambios": resumen["sin_cambios"], "error": resumen["error"]}
        db.set(alm.CLAVE_RESUMEN, json.dumps(publico))
        hoy = _ntfy_hoy(db)
        if hoy >= NTFY_TOPE_DIARIO * 0.8:
            log.warning("ntfy: %d mensajes hoy, cerca del tope diario de %d", hoy, NTFY_TOPE_DIARIO)
        return jsonify(ok=True, **publico)
    finally:
        db.soltar_candado("granizo:candado")


@app.get("/api/salud")
def salud():
    db = _db()
    texto = db.get(alm.CLAVE_RESUMEN)
    datos = json.loads(texto) if texto else {"momento": None}
    hoy = _ntfy_hoy(db)
    datos["dias_archivados"] = db.hlen(ARCHIVO_AFECTACION)
    datos["ntfy_hoy"] = {"mensajes": hoy, "tope": NTFY_TOPE_DIARIO, "cerca_del_tope": hoy >= NTFY_TOPE_DIARIO * 0.8}
    return jsonify(datos)


if __name__ == "__main__":
    app.run(debug=True, port=5000)
