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
NTFY_TOPE_DIARIO = int(os.environ.get("NTFY_TOPE_DIARIO", "250"))
# Por encima de este número de mensajes en el día se frenan las altas, para que
# lo que queda del cupo de ntfy.sh quede para las alertas.
NTFY_RESERVA_ALTAS = int(os.environ.get("NTFY_RESERVA_ALTAS", "200"))
CFG = mg.cargar_config(AQUI / "config.json")
_cache_radar = {"t": 0.0, "datos": None}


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
        m = requests.get(f"{mg.BASE_WEB}/{dia}/_granizo_manga.png", headers=UA, timeout=15)
        if m.ok and len(m.content) < 200_000:
            db.hset(ARCHIVO_MANGA, f"{dia}_granizo_manga", base64.b64encode(m.content).decode())
        nuevos.append(dia)
    if nuevos:   # rotación: solo los últimos ARCHIVO_DIAS días
        limite = (ahora - timedelta(days=ARCHIVO_DIAS)).strftime("%Y%m%d")
        for hash_ in (ARCHIVO_AFECTACION, ARCHIVO_MANGA):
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


@app.get("/api/radar")
def radar():
    if time.time() - _cache_radar["t"] > 60 or not _cache_radar["datos"]:
        datos = {"limites": [[mg.LAT_S, mg.LON_O], [mg.LAT_N, mg.LON_E]],
                 "mendoza": mg.MENDOZA, "dbz": None, "granizo": None, "granizo_dia": None, "granizo_dia_hora": None, "zonas_granizo": None, "hora": None,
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
