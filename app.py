"""App web para Vercel (Flask).

  GET  /                          mapa para elegir la ubicación y suscribirse
  GET  /api/radar                 última imagen del radar y su georreferencia
  POST /api/suscripciones         alta: {nombre, lat, lon, ntfy_topic}
  DELETE /api/suscripciones/<id>  baja (el id es secreto, se entrega en el alta)
  GET|POST /api/check             un ciclo del monitor; lo llama el cron externo
                                  con  Authorization: Bearer <CRON_SECRET>  o  ?clave=<CRON_SECRET>
  GET  /api/salud                 último ciclo (sin datos personales)
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, request, send_from_directory

import almacenamiento as alm
import monitor_granizo as mg

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("granizo.app")

AQUI = Path(__file__).resolve().parent
app = Flask(__name__, static_folder=None)

TOPIC_VALIDO = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_SUSCRIPCIONES = int(os.environ.get("MAX_SUSCRIPCIONES", "300"))
CFG = mg.cargar_config(AQUI / "config.json")
_cache_radar = {"t": 0.0, "datos": None}


def _db():
    return alm.conectar()


def _vigias(db) -> list[mg.Vigia]:
    vigias = []
    for sid, texto in db.hgetall(alm.CLAVE_SUSCRIPCIONES).items():
        try:
            s = json.loads(texto)
            vigias.append(mg.Vigia(nombre=s["nombre"], lat=float(s["lat"]), lon=float(s["lon"]),
                                   ntfy_topic=s["ntfy_topic"]))
        except Exception:
            log.warning("Suscripción %s ilegible; se saltea", sid)
    return vigias


@app.errorhandler(alm.SinAlmacenamiento)
def sin_almacenamiento(e):
    log.error("%s", e)
    return jsonify(error="El servicio todavía no está configurado (falta la base de datos)."), 503


@app.get("/")
def inicio():
    return send_from_directory(AQUI / "public", "index.html")


@app.get("/api/radar")
def radar():
    if time.time() - _cache_radar["t"] > 60 or not _cache_radar["datos"]:
        datos = {"limites": [[mg.LAT_S, mg.LON_O], [mg.LAT_N, mg.LON_E]],
                 "mendoza": mg.MENDOZA, "dbz": None, "granizo": None, "hora": None,
                 "radio_km": CFG["radio_km"], "margen_km": CFG["margen_aguas_arriba_km"],
                 "sector": [CFG["sector_desde_grados"], CFG["sector_hasta_grados"]]}
        try:
            idx = requests.get(f"{mg.BASE_WEB}/file_list.json", timeout=10).json()
            dia = max(idx)
            hhmmss = sorted(f[:6] for f in idx[dia] if f.endswith("_dbz.png") and f[:6].isdigit())[-1]
            datos["dbz"] = f"{mg.BASE_WEB}/{dia}/{hhmmss}_dbz.png"
            if f"{hhmmss}_granizo.png" in idx[dia]:
                datos["granizo"] = f"{mg.BASE_WEB}/{dia}/{hhmmss}_granizo.png"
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
    topic = str(d.get("ntfy_topic", "")).strip()
    if not TOPIC_VALIDO.match(topic):
        return jsonify(error="El tema de ntfy debe tener entre 8 y 64 letras, números, - o _."), 400
    nombre = re.sub(r"\s+", " ", str(d.get("nombre", "")).strip())[:40] or "Mi ubicación"

    db = _db()
    if db.hlen(alm.CLAVE_SUSCRIPCIONES) >= MAX_SUSCRIPCIONES:
        return jsonify(error="Se alcanzó el máximo de suscripciones de esta prueba."), 503
    sid = secrets.token_urlsafe(12)
    db.hset(alm.CLAVE_SUSCRIPCIONES, sid, json.dumps(
        {"nombre": nombre, "lat": round(lat, 5), "lon": round(lon, 5), "ntfy_topic": topic,
         "alta": datetime.now(timezone.utc).isoformat()}))
    v = mg.Vigia(nombre, lat, lon, ntfy_topic=topic)
    enviado = mg.enviar_ntfy(topic, "✅ Suscripción al monitor de granizo",
                             f"Vas a recibir alertas para {nombre}. Para darte de baja guardá este código: {sid}",
                             None, 3, "white_check_mark")
    log.info("Alta %s (%s)", sid[:4], v.clave)
    return jsonify(id=sid, ntfy_topic=topic, confirmacion_enviada=enviado), 201


@app.delete("/api/suscripciones/<sid>")
def baja(sid):
    if not _db().hdel(alm.CLAVE_SUSCRIPCIONES, sid):
        return jsonify(error="No encontré esa suscripción."), 404
    return jsonify(ok=True)


def _autorizado() -> bool:
    secreto = os.environ.get("CRON_SECRET", "")
    if not secreto:
        return False
    dado = request.headers.get("Authorization", "").removeprefix("Bearer ").strip() or request.args.get("clave", "")
    return hmac.compare_digest(dado, secreto)


@app.route("/api/check", methods=["GET", "POST"])
def check():
    if not _autorizado():
        return jsonify(error="No autorizado"), 401
    db = _db()
    if not db.tomar_candado("granizo:candado", 110):
        return jsonify(ok=True, omitido="Ya hay un chequeo en curso"), 200
    try:
        vigias = _vigias(db)
        if not vigias:
            publico = {"momento": datetime.now(timezone.utc).isoformat(), "suscripciones": 0,
                       "omitido": "No hay suscripciones"}
            db.set(alm.CLAVE_RESUMEN, json.dumps(publico))
            return jsonify(ok=True, **publico), 200
        estado = json.loads(db.get(alm.CLAVE_ESTADO) or "{}")
        forzar = request.args.get("forzar") == "1"
        resumen = mg.procesar(CFG, vigias, estado, lambda: mg.descargar(CFG), forzar=forzar)
        db.set(alm.CLAVE_ESTADO, json.dumps(estado))
        publico = {"momento": datetime.now(timezone.utc).isoformat(), "hora_radar": resumen["hora_radar"],
                   "fuente": resumen["fuente"], "suscripciones": len(vigias),
                   "en_alerta": sum(1 for u in resumen["ubicaciones"] if u["nivel"] > 0),
                   "sin_cambios": resumen["sin_cambios"], "error": resumen["error"]}
        db.set(alm.CLAVE_RESUMEN, json.dumps(publico))
        return jsonify(ok=True, **publico)
    finally:
        db.soltar_candado("granizo:candado")


@app.get("/api/salud")
def salud():
    texto = _db().get(alm.CLAVE_RESUMEN)
    return jsonify(json.loads(texto) if texto else {"momento": None})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
