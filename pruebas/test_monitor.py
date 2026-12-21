"""Pruebas con imágenes sintéticas que imitan las capas del radar interactivo
(PNG 500x700 RGBA, fondo transparente) y latest.gif. Correr: python -m pytest pruebas -q"""
import io
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))
import monitor_granizo as mg  # noqa: E402
import almacenamiento as alm  # noqa: E402

# Chacras de Coria, Luján de Cuyo
LAT, LON = -32.9863, -68.8822
DBZ = {d: c for d, c in mg.PALETA_DBZ_PNG}
GRAN = {d: c for d, c in mg.PALETA_GRANIZO}


def vigia():
    return mg.Vigia("Casa", LAT, LON, ntfy_topic="granizo-prueba-123")


def cfg():
    return mg.cargar_config(RAIZ / "config.json")


def lienzo():
    return np.zeros((700, 500, 4), np.uint8)


def punto_a(km, rumbo_grados):
    """Píxel ubicado a `km` kilómetros de la casa en la dirección `rumbo_grados`."""
    import math
    lat = LAT + km * math.cos(math.radians(rumbo_grados)) / 110.94
    lon = LON + km * math.sin(math.radians(rumbo_grados)) / (111.32 * math.cos(math.radians(LAT)))
    return mg.latlon_a_px(lat, lon)


def mancha(a, centro, r, color):
    x, y = centro
    yy, xx = np.ogrid[:700, :500]
    a[(xx - x) ** 2 + (yy - y) ** 2 <= r * r] = (*color, 255)


def png(a) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(a, "RGBA").save(buf, "PNG")
    return buf.getvalue()


def capas(dbz, granizo=None):
    return mg.capas_desde_png(png(dbz), png(granizo) if granizo is not None else None, None, cfg(), "prueba")


# --- geometría -------------------------------------------------------------
def test_proyeccion_ida_y_vuelta():
    x, y = mg.latlon_a_px(LAT, LON)
    assert mg.px_a_latlon(x, y) == pytest.approx((LAT, LON), abs=1e-9)
    assert 0 < x < 500 and 0 < y < 700


def test_un_pixel_es_cerca_de_un_km():
    x, y = mg.latlon_a_px(LAT, LON)
    assert mg.distancia_km(LAT, LON, *mg.px_a_latlon(x + 1, y)) == pytest.approx(1.0, abs=0.1)


@pytest.mark.parametrize("lat,lon,ok", [
    (-32.89, -68.84, True),     # Ciudad de Mendoza
    (-34.61, -68.33, True),     # San Rafael
    (-31.54, -68.53, False),    # San Juan
    (-33.30, -66.34, False),    # San Luis
    (-37.20, -69.80, False),    # sur de Malargüe: fuera de la imagen del radar
])
def test_validar_ubicacion(lat, lon, ok):
    assert (mg.validar_ubicacion(lat, lon) is None) == ok


# --- niveles ---------------------------------------------------------------
def test_cielo_limpio():
    assert mg.analizar(capas(lienzo()), vigia(), cfg()).nivel == 0


def test_fucsia_y_violeta_no_alertan():
    a = lienzo()
    mancha(a, punto_a(0, 0), 8, DBZ[39])
    mancha(a, punto_a(0, 0), 4, DBZ[36])
    assert mg.analizar(capas(a), vigia(), cfg()).nivel == 0


def test_nivel1_amarillo_al_oeste_suroeste():
    a = lienzo()
    mancha(a, punto_a(30, 245), 3, DBZ[51])      # 30 km al OSO, dentro de la cuña
    r = mg.analizar(capas(a), vigia(), cfg())
    assert r.nivel == 1
    assert mg.cardinal(r.nucleos[0].rumbo) in ("OSO", "SO", "O")
    assert 25 < r.nucleos[0].distancia_km < 31


def test_misma_celda_al_este_no_cuenta():
    a = lienzo()
    mancha(a, punto_a(30, 90), 3, DBZ[51])
    assert mg.analizar(capas(a), vigia(), cfg()).nivel == 0


def test_nivel2_por_reflectividad():
    a = lienzo()
    mancha(a, punto_a(5, 0), 4, DBZ[51])
    mancha(a, punto_a(5, 0), 2, DBZ[60])
    c = capas(a)
    c.rayos = []                                      # hay dato de rayos y no hay ninguno
    r = mg.analizar(c, vigia(), cfg())
    assert r.nivel == 1 and r.dbz_max == 60          # solo dBZ: no alcanza para "granizo probable"
    c.rayos = [(LAT, LON)] * 5                        # con rayos cerca, sí
    assert mg.analizar(c, vigia(), cfg()).nivel == 2
    c.rayos = None                                    # sin dato de rayos: criterio anterior
    assert mg.analizar(c, vigia(), cfg()).nivel == 2


def test_nivel2_por_probabilidad_de_granizo():
    a, g = lienzo(), lienzo()
    mancha(a, punto_a(8, 220), 3, DBZ[45])        # reflectividad no alcanza
    mancha(g, punto_a(8, 220), 2, GRAN[80])
    r = mg.analizar(capas(a, g), vigia(), cfg())
    assert r.nivel == 2 and r.granizo_max == 80
    titulo, cuerpo = mg.texto_alerta(r, vigia(), capas(a, g))
    assert "CRÍTICA" in titulo and "Probabilidad de granizo 80%" in cuerpo


def test_pixeles_sueltos_se_filtran():
    a = lienzo()
    x, y = mg.latlon_a_px(LAT, LON)
    for k in range(5):
        a[int(y) - 6 + 3 * k, int(x) + 2 * k] = (*DBZ[60], 255)
    assert mg.analizar(capas(a), vigia(), cfg()).nivel == 0


def test_respaldo_gif_detecta_nucleo():
    # núcleo rojo en el GIF donde corresponde a la casa según la relación GIF->PNG
    x, y = mg.latlon_a_px(LAT, LON)
    gx = round(mg.GIF_B[0] + (x - mg.GIF_A[0]) / mg.GIF_ESCALA[0])
    gy = round(mg.GIF_B[1] + (y - mg.GIF_A[1]) / mg.GIF_ESCALA[1])
    gif = np.zeros((842, 707, 3), np.uint8)
    yy, xx = np.ogrid[:842, :707]
    gif[(xx - gx) ** 2 + (yy - gy) ** 2 <= 16] = (253, 52, 28)
    gif[60:600, 565:590] = (255, 253, 1)          # números amarillos del eje
    buf = io.BytesIO()
    Image.fromarray(gif).save(buf, "GIF")
    c = mg.capas_desde_gif(buf.getvalue(), cfg())
    c.rayos = [(LAT, LON)] * 5
    assert mg.analizar(c, vigia(), cfg()).nivel == 2


# --- cooldown y ciclo completo ----------------------------------------------
def test_escalada_recordatorio_y_fin():
    c = cfg()
    t0 = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)
    ev = dict(mg.ESTADO_VIGIA)
    assert mg.decidir(1, ev, c, t0) == "alerta"
    ev.update(nivel_activo=1, ultima_alerta=t0.isoformat(), ultimo_eco=t0.isoformat())
    assert mg.decidir(1, ev, c, t0 + timedelta(minutes=46)) is None     # sigue igual: no repite
    assert mg.decidir(2, ev, c, t0 + timedelta(minutes=10)) == "alerta"   # escalada
    assert mg.decidir(1, ev, c, t0 + timedelta(minutes=91)) == "alerta"   # recordatorio
    assert mg.decidir(0, ev, c, t0 + timedelta(minutes=40)) is None
    assert mg.decidir(0, ev, c, t0 + timedelta(minutes=46)) == "fin"


def test_procesar_no_repite_y_olvida_bajas(monkeypatch):
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: enviados.append(a) or True)
    a = lienzo()
    mancha(a, punto_a(3, 0), 3, DBZ[60])
    c = capas(a)
    c.previa = capas(a)
    c.rayos = [(LAT, LON)] * 5
    estado = {}
    mg.procesar(cfg(), [vigia()], estado, lambda: c)
    assert len(enviados) == 1 and enviados[0][0] == "granizo-prueba-123"
    assert enviados[0][3] is not None                  # va con imagen
    mg.procesar(cfg(), [vigia()], estado, lambda: c, forzar=True)
    assert len(enviados) == 1                          # alerta vigente: no repite
    assert estado["vigias"][vigia().clave]["historial"][-1]["tipo"] == "alerta"
    mg.procesar(cfg(), [], estado, lambda: c, forzar=True)
    assert estado["vigias"] == {}                      # baja: se olvida su estado


def test_aviso_sin_datos_una_sola_vez(monkeypatch):
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: enviados.append(a[1]) or True)
    estado = {}

    def falla():
        raise RuntimeError("caído")
    for _ in range(8):
        mg.procesar(cfg(), [vigia()], estado, falla)
    assert enviados.count("⚠️ Monitor de granizo sin datos") == 1


# --- app web -----------------------------------------------------------------
@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHIVO_DATOS_LOCAL", str(tmp_path / "datos.json"))
    monkeypatch.setenv("CRON_SECRET", "secreto-de-prueba")
    for v in ("KV_REST_API_URL", "UPSTASH_REDIS_REST_URL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: True)
    import app as aplicacion
    monkeypatch.setattr(aplicacion, "lugar_admin",
                        lambda lat, lon: ("Departamento Luján de Cuyo", "Distrito Chacras de Coria"))
    monkeypatch.setattr(aplicacion, "archivar_dias_cerrados", lambda db: [])
    return aplicacion.app.test_client()


def test_alta_valida_y_baja(cliente):
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa",
                                                 "ntfy_topic": "granizo-mza-abc123"})
    assert r.status_code == 201
    sid = r.get_json()["id"]
    assert cliente.delete(f"/api/suscripciones/{sid}").status_code == 200
    assert cliente.delete(f"/api/suscripciones/{sid}").status_code == 404


@pytest.mark.parametrize("cuerpo", [
    {"lat": -31.54, "lon": -68.53, "ntfy_topic": "granizo-mza-abc123"},   # San Juan
    {"lat": "x", "lon": LON, "ntfy_topic": "granizo-mza-abc123"},
])
def test_alta_invalida(cliente, cuerpo):
    assert cliente.post("/api/suscripciones", json=cuerpo).status_code == 400


def test_check_exige_clave(cliente, monkeypatch):
    assert cliente.get("/api/check").status_code == 401
    assert cliente.get("/api/check?clave=secreto-de-prueba").status_code == 401   # solo por cabecera
    cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "ntfy_topic": "granizo-mza-abc123"})
    a = lienzo()
    mancha(a, punto_a(3, 0), 3, DBZ[60])
    def con_previa(c):
        x = capas(a)
        x.previa = capas(a)
        x.rayos = [(LAT, LON)] * 5
        return x
    monkeypatch.setattr(mg, "descargar", con_previa)
    r = cliente.get("/api/check", headers={"Authorization": "Bearer secreto-de-prueba"})
    assert r.status_code == 200 and r.get_json()["en_alerta"] == 1
    salud = cliente.get("/api/salud").get_json()
    assert salud["suscripciones"] == 1 and "lat" not in json.dumps(salud)


def test_en_vercel_sin_redis_responde_503(cliente, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "ntfy_topic": "granizo-mza-abc123"})
    assert r.status_code == 503


def test_tema_lo_genera_el_servidor(cliente):
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "ntfy_topic": "tema-elegido-por-mi"})
    tema = r.get_json()["ntfy_topic"]
    assert r.status_code == 201 and tema != "tema-elegido-por-mi"
    assert re.fullmatch(r"granizo-[0-9a-f]{32}", tema)


def test_nombre_sin_marcado(cliente):
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "<b>Casa</b>\n"})
    import app as aplicacion
    datos = json.loads(aplicacion._db().hgetall("granizo:suscripciones")[r.get_json()["id"]])
    assert datos["nombre"] == "bCasa/b"


def test_limite_de_altas_por_ip(cliente):
    codigos = [cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON},
                            headers={"x-real-ip": "203.0.113.7"}).status_code for _ in range(6)]
    assert codigos == [201] * 5 + [429]
    otra = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON}, headers={"x-real-ip": "203.0.113.8"})
    assert otra.status_code == 201


def test_cabeceras_de_seguridad(cliente):
    h = cliente.get("/").headers
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
    assert h["X-Content-Type-Options"] == "nosniff" and h["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert cliente.get("/app.js").status_code == 200


def test_pedido_grande_rechazado(cliente):
    r = cliente.post("/api/suscripciones", data="x" * 10000, content_type="application/json")
    assert r.status_code == 413


def test_contador_ntfy_y_reserva(cliente, monkeypatch):
    import app as aplicacion
    monkeypatch.setattr(aplicacion, "NTFY_RESERVA_ALTAS", 2)

    def falso_envio(*a, **k):
        mg.AL_ENVIAR_NTFY()
        return True
    monkeypatch.setattr(mg, "enviar_ntfy", falso_envio)
    for ip in ("10.0.0.1", "10.0.0.2"):
        assert cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON}, headers={"x-real-ip": ip}).status_code == 201
    assert cliente.get("/api/salud").get_json()["ntfy_hoy"]["mensajes"] == 2
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON}, headers={"x-real-ip": "10.0.0.3"})
    assert r.status_code == 503


def test_ntfy_rechaza_tema_y_servidor_inseguros(monkeypatch):
    llamados = []
    monkeypatch.setattr(mg.requests, "post", lambda *a, **k: llamados.append(a))
    assert mg.enviar_ntfy("../admin", "t", "c", None, 3, "x") is False
    monkeypatch.setenv("NTFY_SERVER", "http://ntfy.example")
    assert mg.enviar_ntfy("granizo-abc", "t", "c", None, 3, "x") is False
    assert llamados == []


# --- mejoras: ecos fijos, persistencia, trayectoria, rayos, historial ---------
def test_ecos_fijos_se_borran():
    a = lienzo()
    for x, y in mg.ECOS_FIJOS[:5]:
        a[y, x] = (*DBZ[60], 255)
    c = capas(a)
    mg.borrar_ecos_fijos(c)
    assert c.dbz.max() == 0


def test_nivel2_solo_cerca_y_cuna_avisa_nivel1():
    a = lienzo()
    mancha(a, punto_a(35, 240), 3, DBZ[60])            # en la cuña lejana
    assert mg.analizar(capas(a), vigia(), cfg()).nivel == 1
    b = lienzo()
    mancha(b, punto_a(8, 240), 3, DBZ[60])             # dentro de los 15 km
    c = capas(b)
    c.rayos = [(LAT, LON)] * 5
    r = mg.analizar(c, vigia(), cfg())
    assert r.nivel == 2 and r.cerca


def test_tormenta_encima_avisa_sin_esperar(monkeypatch):
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: enviados.append(a[1]) or True)
    a = lienzo()
    mancha(a, punto_a(3, 0), 3, DBZ[60])
    c = capas(a)
    c.previa = capas(lienzo())
    mg.procesar(cfg(), [vigia()], {}, lambda: c)
    assert len(enviados) == 1


def test_persistencia_espera_segunda_imagen(monkeypatch):
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: enviados.append(a[1]) or True)
    a = lienzo()
    mancha(a, punto_a(35, 240), 3, DBZ[60])
    vacia = capas(lienzo())
    c = capas(a)
    c.previa = vacia
    estado = {}
    mg.procesar(cfg(), [vigia()], estado, lambda: c)
    assert enviados == []                              # un solo cuadro: espera
    c2 = capas(a)
    c2.previa = capas(a)
    c2.rayos = [mg.px_a_latlon(*punto_a(35, 240))]     # con rayos: no es eco de terreno
    mg.procesar(cfg(), [vigia()], estado, lambda: c2, forzar=True)
    assert len(enviados) == 1


def test_trayectoria_estima_llegada(monkeypatch):
    """Celda a 40 km al SO que en 6 min avanzó 4 km hacia el NE (40 km/h): llega en ~50 min."""
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: enviados.append((a[1], a[2])) or True)
    t = datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)
    antes, ahora = lienzo(), lienzo()
    mancha(antes, punto_a(44, 225), 4, DBZ[57])
    mancha(ahora, punto_a(40, 225), 4, DBZ[57])
    c, p = capas(ahora), capas(antes)
    c.hora, p.hora, c.previa = t, t - timedelta(minutes=6), p
    cel = mg.seguir(mg.celdas(c, cfg()), mg.celdas(p, cfg()), 6, cfg())
    assert len(cel) == 1 and 30 < cel[0].vel_kmh < 50 and 20 < cel[0].hacia < 70
    _, eta = mg.anticipar(vigia(), cel, cfg())
    assert 40 < eta < 60
    # Fuera de la zona vigilada (más de 45 km), a 60 km/h: aviso anticipado, no alerta
    ahora2, antes2 = lienzo(), lienzo()
    mancha(ahora2, punto_a(50, 225), 4, DBZ[57])
    mancha(antes2, punto_a(56, 225), 4, DBZ[57])
    c3, p3 = capas(ahora2), capas(antes2)
    c3.hora, p3.hora, c3.previa = t, t - timedelta(minutes=6), p3
    resumen = mg.procesar(cfg(), [vigia()], {}, lambda: c3)
    assert resumen["ubicaciones"][0]["accion"] == "anticipada"
    assert enviados[-1][0].startswith("⏱️") and "Llegaría" in enviados[-1][1]


def test_celda_que_se_aleja_no_anticipa():
    t = datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)
    antes, ahora = lienzo(), lienzo()
    mancha(antes, punto_a(36, 225), 4, DBZ[57])
    mancha(ahora, punto_a(40, 225), 4, DBZ[57])
    c, p = capas(ahora), capas(antes)
    cel = mg.seguir(mg.celdas(c, cfg()), mg.celdas(p, cfg()), 6, cfg())
    assert mg.anticipar(vigia(), cel, cfg()) is None


def test_rayos_suman_senal():
    c = capas(lienzo())
    c.rayos = [(LAT + 0.01 * i, LON) for i in range(10)]
    r = mg.analizar(c, vigia(), cfg())
    assert r.nivel == 1 and r.rayos_cerca == 10
    titulo, cuerpo = mg.texto_alerta(r, vigia(), c)
    assert "rayo" in cuerpo


def test_aviso_de_vuelta_de_datos(monkeypatch):
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: enviados.append(a[1]) or True)
    estado = {}

    def falla():
        raise RuntimeError("caído")
    for _ in range(6):
        mg.procesar(cfg(), [vigia()], estado, falla)
    mg.procesar(cfg(), [vigia()], estado, lambda: capas(lienzo()))
    assert enviados[-1].startswith("✅")


def test_historial_por_suscripcion(cliente, monkeypatch):
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa"})
    sid = r.get_json()["id"]
    a = lienzo()
    mancha(a, punto_a(3, 0), 3, DBZ[60])

    def con_previa(c):
        x = capas(a)
        x.previa = capas(a)
        x.rayos = [(LAT, LON)] * 5
        return x
    monkeypatch.setattr(mg, "descargar", con_previa)
    cliente.get("/api/check", headers={"Authorization": "Bearer secreto-de-prueba"})
    h = cliente.get(f"/api/suscripciones/{sid}").get_json()
    assert h["nombre"] == "Casa" and h["historial"][0]["tipo"] == "alerta" and h["nivel_activo"] == 2
    assert cliente.get("/api/suscripciones/inexistente123").status_code == 404


# --- afectación DACC por distrito ---------------------------------------------
def test_normalizar_lugares_dacc_vs_osm():
    assert mg._mismo_lugar("San Rafael", "Distrito Ciudad de San Rafael")
    assert mg._mismo_lugar("Lujan De Cuyo", "Departamento Luján de Cuyo")
    assert mg._mismo_lugar("Villa Tulumaya", "Distrito Villa Tulumaya")
    assert mg._mismo_lugar("San Martin - Mendoza", "Departamento General San Martín")
    assert not mg._mismo_lugar("Maipu", "Departamento Luján de Cuyo")


def test_afectacion_en_mi_distrito_sube_nivel():
    v = mg.Vigia("Casa", LAT, LON, departamento="Departamento Luján de Cuyo", distrito="Distrito Chacras de Coria")
    a = lienzo()
    mancha(a, punto_a(35, 240), 3, DBZ[51])           # nivel 1 lejano
    c = capas(a)
    c.afectacion = [{"departamento": "Lujan De Cuyo", "distrito": "Chacras De Coria", "prob_max": 95.0,
                     "area_impacto_km2": 12}]
    r = mg.analizar(c, v, cfg())
    assert r.nivel == 2 and r.afectacion_exacta and r.cerca
    _, cuerpo = mg.texto_alerta(r, v, c)
    assert "DACC estima granizo ahora en tu distrito" in cuerpo
    c.afectacion = [{"departamento": "Lujan De Cuyo", "distrito": "Ugarteche", "prob_max": 95.0}]
    r = mg.analizar(c, v, cfg())
    assert r.nivel == 1 and r.afectacion and not r.afectacion_exacta


def test_alta_guarda_departamento(cliente):
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa"})
    d = cliente.get(f"/api/suscripciones/{r.get_json()['id']}").get_json()
    assert d["departamento"] == "Departamento Luján de Cuyo"


def test_archivo_solo_dias_cerrados(tmp_path, monkeypatch):
    import app as aplicacion
    import almacenamiento as alm

    class R:
        def __init__(self, ok=True, texto="[]", contenido=b"png", js=None):
            self.ok, self.text, self.content, self._js = ok, texto, contenido, js

        def json(self):
            return self._js
    hoy = datetime.now(timezone.utc)
    actual = (hoy if hoy.hour >= 11 else hoy - timedelta(days=1))
    dias = [(actual - timedelta(days=k)).strftime("%Y%m%d") for k in (2, 1, 0)]
    pedidos = []

    def falso_get(url, **k):
        pedidos.append(url)
        if url.endswith("file_list.json"):
            return R(js={d: [] for d in dias})
        return R(texto='[{"departamento": "San Rafael"}]')
    monkeypatch.setattr(aplicacion.requests, "get", falso_get)
    db = alm.ArchivoLocal(tmp_path / "d.json")
    assert aplicacion.archivar_dias_cerrados(db) == dias[:2]          # el día en curso no
    assert aplicacion.archivar_dias_cerrados(db) == []                # no repite
    assert db.hget(aplicacion.ARCHIVO_AFECTACION, dias[0]).startswith("[")
    assert db.hget(aplicacion.ARCHIVO_MANGA, f"{dias[1]}_granizo_manga")
    assert db.hget(aplicacion.ARCHIVO_MANGA, f"{dias[1]}_dbz_manga") is None      # la pesada no
    # rotación: un día más viejo que ARCHIVO_DIAS se borra al archivar uno nuevo
    db.hset(aplicacion.ARCHIVO_AFECTACION, "20200101", "[]")
    monkeypatch.setattr(aplicacion, "ARCHIVO_DIAS", 60)
    dias.insert(0, (actual - timedelta(days=3)).strftime("%Y%m%d"))
    aplicacion.archivar_dias_cerrados(db)
    assert "20200101" not in db.hkeys(aplicacion.ARCHIVO_AFECTACION)


# --- Web Push -----------------------------------------------------------------
def _ua_claves():
    from cryptography.hazmat.primitives.asymmetric import ec
    import webpush
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = webpush._publica_cruda(priv.public_key())
    auth = bytes(range(16))
    return priv, {"endpoint": "https://fcm.googleapis.com/fcm/send/abc",
                  "keys": {"p256dh": webpush.b64u(pub), "auth": webpush.b64u(auth)}}


def _descifrar(cuerpo: bytes, priv, sub) -> bytes:
    """Lado navegador de RFC 8291, para verificar el cifrado."""
    import struct
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import webpush
    salt, (rs, idlen) = cuerpo[:16], struct.unpack("!IB", cuerpo[16:21])
    as_pub = cuerpo[21:21 + idlen]
    ecdh = priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
    ua_pub = webpush.desde_b64u(sub["keys"]["p256dh"])
    ikm = webpush._hkdf(webpush.desde_b64u(sub["keys"]["auth"]), ecdh, b"WebPush: info\x00" + ua_pub + as_pub, 32)
    cek = webpush._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = webpush._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plano = AESGCM(cek).decrypt(nonce, cuerpo[21 + idlen:], None)
    assert plano.endswith(b"\x02")
    return plano[:-1]


def test_webpush_cifra_y_firma(monkeypatch):
    import webpush
    priv, sub = _ua_claves()
    privada, publica = webpush.generar_claves()
    monkeypatch.setenv("VAPID_PRIVATE_KEY", privada)
    monkeypatch.setenv("VAPID_PUBLIC_KEY", publica)
    enviados = {}

    class R:
        status_code = 201

    def falso_post(url, data=None, headers=None, timeout=None):
        enviados.update(url=url, data=data, headers=headers)
        return R()
    monkeypatch.setattr(webpush.requests, "post", falso_post)
    assert webpush.enviar(sub, {"title": "Hola ñandú"}, urgente=True)
    assert json.loads(_descifrar(enviados["data"], priv, sub))["title"] == "Hola ñandú"
    h = enviados["headers"]
    assert h["Content-Encoding"] == "aes128gcm" and h["Urgency"] == "high"
    # Firma VAPID verificable con la clave pública
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    jwt = h["Authorization"].split("t=")[1].split(",")[0]
    cab, cuerpo, firma = jwt.split(".")
    assert json.loads(webpush.desde_b64u(cuerpo))["aud"] == "https://fcm.googleapis.com"
    raw = webpush.desde_b64u(firma)
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), webpush.desde_b64u(publica))
    pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
               f"{cab}.{cuerpo}".encode(), ec.ECDSA(hashes.SHA256()))


def test_webpush_rechaza_destinos_raros():
    import webpush
    _, sub = _ua_claves()
    assert webpush.suscripcion_valida(sub)
    for mala in ("http://fcm.googleapis.com/x", "https://169.254.169.254/x", "https://fcm.googleapis.com.evil.com/x"):
        assert not webpush.suscripcion_valida({**sub, "endpoint": mala})


def test_alta_solo_push_y_vencida(cliente, monkeypatch):
    import webpush
    import app as aplicacion
    _, sub = _ua_claves()
    privada, publica = webpush.generar_claves()
    monkeypatch.setenv("VAPID_PRIVATE_KEY", privada)
    monkeypatch.setenv("VAPID_PUBLIC_KEY", publica)
    monkeypatch.setattr(mg, "enviar_push", lambda *a, **k: True)
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "ntfy": False, "push": sub})
    assert r.status_code == 201 and r.get_json()["ntfy_topic"] is None and r.get_json()["push"]
    assert cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "ntfy": False}).status_code == 400
    # El navegador revoca: se borra la suscripción que solo tenía push
    db = aplicacion._db()
    subs = db.hgetall("granizo:suscripciones")
    v = aplicacion._vigias(subs)[0]
    assert v.push and not v.usar_ntfy
    aplicacion._quitar_push(db, subs, v)
    assert db.hlen("granizo:suscripciones") == 0
    assert cliente.get("/api/push/clave").get_json()["publica"] == publica


def test_zonas_granizo_agrupa_y_vacia():
    import io
    from PIL import Image
    a = np.zeros((700, 500, 4), np.uint8)
    a[300:303, 200:203] = (255, 0, 0, 255)
    a[500:502, 100:102] = (154, 205, 50, 255)
    b = io.BytesIO(); Image.fromarray(a).save(b, "PNG")
    z = mg.zonas_granizo(b.getvalue(), mg.CONFIG_POR_DEFECTO)
    assert [x["prob"] for x in z] == [90, 60] and z[0]["km2"] == 9
    a[:] = 0; b = io.BytesIO(); Image.fromarray(a).save(b, "PNG")
    assert mg.zonas_granizo(b.getvalue(), mg.CONFIG_POR_DEFECTO) == []


def test_borra_solo_la_suscripcion_de_prueba():
    import app as aplicacion
    class Db:
        def __init__(self): self.borrados = []
        def hdel(self, clave, campo): self.borrados.append(campo)
    subs = {"a": json.dumps({"nombre": "Prueba Claude", "alta": "2026-12-08T15:00:00+00:00"}),
            "b": json.dumps({"nombre": "Prueba Claude", "alta": "2026-12-09T15:00:00+00:00"}),
            "c": json.dumps({"nombre": "Casa", "alta": "2026-12-08T15:00:00+00:00"})}
    db = Db(); aplicacion._borrar_prueba(db, subs)
    assert db.borrados == ["a"] and set(subs) == {"b", "c"}


# --- historial aparte y envíos en paralelo -----------------------------------
def test_historial_fuera_del_estado_y_migracion(cliente, monkeypatch, tmp_path):
    import app as aplicacion
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa"})
    sid = r.get_json()["id"]
    db = aplicacion._db()
    clave = vigia().clave
    # estado con el formato viejo: historial adentro
    viejo = {"vigias": {clave: {"nivel_activo": 0, "historial": [{"momento": "2026-12-07T20:00:00+00:00",
                                                                  "tipo": "fin"}]}}}
    db.set(alm.CLAVE_ESTADO, json.dumps(viejo))
    a = lienzo()
    mancha(a, punto_a(3, 0), 3, DBZ[60])

    def con_previa(c):
        x = capas(a)
        x.previa = capas(a)
        x.rayos = [(LAT, LON)] * 5
        return x
    monkeypatch.setattr(mg, "descargar", con_previa)
    cliente.get("/api/check", headers={"Authorization": "Bearer secreto-de-prueba"})
    estado = json.loads(db.get(alm.CLAVE_ESTADO))
    assert "historial" not in estado["vigias"][clave]                       # el estado queda chico
    tipos = [e["tipo"] for e in json.loads(db.hget(alm.CLAVE_HISTORIAL, clave))]
    assert tipos == ["fin", "alerta"]                                         # migrado + nuevo
    h = cliente.get(f"/api/suscripciones/{sid}").get_json()
    assert [e["tipo"] for e in h["historial"]] == ["alerta", "fin"]
    # baja: al ciclo siguiente se borra su historial
    cliente.delete(f"/api/suscripciones/{sid}")
    r2 = cliente.post("/api/suscripciones", json={"lat": LAT + 0.1, "lon": LON, "nombre": "Otra"})
    cliente.get("/api/check?forzar=1", headers={"Authorization": "Bearer secreto-de-prueba"})
    assert db.hget(alm.CLAVE_HISTORIAL, clave) is None


def test_estado_no_se_reescribe_si_no_cambio(cliente, monkeypatch):
    import app as aplicacion
    cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa"})
    c = capas(lienzo())
    monkeypatch.setattr(mg, "descargar", lambda cfg: c)
    cliente.get("/api/check", headers={"Authorization": "Bearer secreto-de-prueba"})
    db = aplicacion._db()
    escritos = []
    original = type(db).set
    monkeypatch.setattr(type(db), "set", lambda self, k, v: escritos.append(k) or original(self, k, v))
    cliente.get("/api/check", headers={"Authorization": "Bearer secreto-de-prueba"})   # misma imagen
    assert alm.CLAVE_ESTADO not in escritos


def test_envios_en_paralelo_con_tope_ntfy(monkeypatch):
    import threading
    import time as t
    activos, maximo, mandados = [0], [0], []
    candado = threading.Lock()

    def lento(topic, titulo, *a, **k):
        with candado:
            activos[0] += 1; maximo[0] = max(maximo[0], activos[0])
        t.sleep(0.1)
        with candado:
            activos[0] -= 1; mandados.append(titulo)
        return True
    monkeypatch.setattr(mg, "enviar_ntfy", lento)
    hechos = []
    envios = [mg.Envio(mg.Vigia(f"v{i}", LAT, LON, ntfy_topic=f"granizo-t{i}"), f"aviso {i}", "c", None,
                       5 if i % 2 else 2, "x", lambda i=i: hechos.append(i)) for i in range(12)]
    c = {**cfg(), "ntfy_max_por_ciclo": 8, "envios_en_paralelo": 8}
    inicio = t.monotonic()
    elegidos = mg.enviar_todos(envios, False, c)
    assert t.monotonic() - inicio < 0.6 and maximo[0] > 1                # de a varios a la vez
    assert len(elegidos) == 8 and len(mandados) == 8                      # tope de ntfy por ciclo
    assert all(e.prioridad == 5 for e in elegidos[:6])                    # primero los urgentes
    assert sorted(hechos) == sorted(int(e.titulo.split()[1]) for e in elegidos)


def test_aviso_que_no_sale_se_reintenta(monkeypatch):
    resultados = iter([False, True])
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: enviados.append(a[1]) or next(resultados))
    a = lienzo()
    mancha(a, punto_a(3, 0), 3, DBZ[60])
    c = capas(a)
    c.previa = capas(a)
    c.rayos = [(LAT, LON)] * 5
    estado = {}
    mg.procesar(cfg(), [vigia()], estado, lambda: c)
    assert estado["vigias"][vigia().clave]["nivel_activo"] == 0             # falló: no se marca
    mg.procesar(cfg(), [vigia()], estado, lambda: c, forzar=True)
    assert len(enviados) == 2 and estado["vigias"][vigia().clave]["nivel_activo"] == 2


# --- notificación corta y recuperar la suscripción en el dispositivo ---------------
def test_texto_corto_pone_lo_esencial_primero():
    t, c = mg.texto_corto("🔴 ALERTA CRÍTICA de granizo – Casa",
                          "• Probabilidad de granizo 90% o más a 4 km al O\n• Núcleo de 60+ dBZ a 5 km al SO\n"
                          "• ⚡ 12 rayo(s) en la zona en los últimos 5 min\nRadar: 20:16 hora Argentina (x)\n"
                          "• Se mueve hacia el NE a 30 km/h: llegaría a tu ubicación en unos 15 min")
    assert t == "🔴 Granizo probable – Casa"
    assert c.startswith("Llegaría en ~15 min · Granizo 90% a 4 km al O") and len(c) <= 130 and "Radar:" not in c


def test_push_lleva_texto_corto_y_detalle(monkeypatch):
    import webpush
    enviado = {}
    monkeypatch.setattr(webpush, "enviar", lambda sub, datos, **k: enviado.update(datos) or True)
    v = mg.Vigia("Casa", LAT, LON, push={"endpoint": "https://fcm.googleapis.com/x", "keys": {}})
    mg.enviar_push(v, "🟠 Alerta preventiva de tormenta – Casa", "• Núcleo de 51+ dBZ a 8 km al O\nRadar: 20:00", 4)
    assert enviado["title"] == "🟠 Tormenta fuerte – Casa" and enviado["body"] == "51 dBZ a 8 km al O"
    assert enviado["detalle"].startswith("• Núcleo") and enviado["url"].endswith("/?aviso=1") and enviado["momento"]


def test_recuperar_suscripcion_por_push(cliente, monkeypatch):
    import webpush
    _, sub = _ua_claves()
    privada, publica = webpush.generar_claves()
    monkeypatch.setenv("VAPID_PRIVATE_KEY", privada)
    monkeypatch.setenv("VAPID_PUBLIC_KEY", publica)
    monkeypatch.setattr(mg, "enviar_push", lambda *a, **k: True)
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa", "ntfy": False, "push": sub})
    sid = r.get_json()["id"]
    r = cliente.post("/api/suscripciones/recuperar", json={"endpoint": sub["endpoint"]})
    assert r.status_code == 200 and r.get_json()["id"] == sid and r.get_json()["nombre"] == "Casa"
    assert cliente.post("/api/suscripciones/recuperar", json={"endpoint": "https://fcm.googleapis.com/otro"}).status_code == 404
    assert cliente.post("/api/suscripciones/recuperar", json={"endpoint": "javascript:x"}).status_code == 400


def test_editar_lugar_conserva_suscripcion_e_historial(cliente, monkeypatch):
    import app as aplicacion
    enviados = []
    monkeypatch.setattr(mg, "enviar_ntfy", lambda topic, titulo, *a, **k: enviados.append((topic, titulo)) or True)
    r = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa"})
    sid, topic = r.get_json()["id"], r.get_json()["ntfy_topic"]
    db = aplicacion._db()
    antes = mg.Vigia("Casa", LAT, LON).clave
    db.hset(alm.CLAVE_HISTORIAL, antes, json.dumps([{"momento": "2026-12-08T23:20:00+00:00", "tipo": "alerta", "nivel": 2}]))
    nuevo_lat, nuevo_lon = LAT - 0.05, LON + 0.04
    r = cliente.patch(f"/api/suscripciones/{sid}", json={"lat": nuevo_lat, "lon": nuevo_lon, "nombre": "Finca"})
    assert r.status_code == 200 and r.get_json()["id"] == sid and r.get_json()["nombre"] == "Finca"
    s = json.loads(db.hget(alm.CLAVE_SUSCRIPCIONES, sid))
    assert s["ntfy_topic"] == topic and s["lat"] == round(nuevo_lat, 5)       # mismo tema, lugar nuevo
    despues = mg.Vigia("Finca", nuevo_lat, nuevo_lon).clave
    hist = json.loads(db.hget(alm.CLAVE_HISTORIAL, despues))
    assert hist[0]["tipo"] == "alerta" and hist[-1]["tipo"] == "cambio"          # historial conservado
    assert db.hget(alm.CLAVE_HISTORIAL, antes) is None
    assert enviados[-1] == (topic, "📍 Lugar actualizado")
    r = cliente.get(f"/api/suscripciones/{sid}").get_json()
    assert r["nombre"] == "Finca" and len(r["historial"]) == 2


def test_editar_solo_nombre_y_errores(cliente):
    sid = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Casa"}).get_json()["id"]
    r = cliente.patch(f"/api/suscripciones/{sid}", json={"nombre": "Casa <b>nueva</b>"})
    assert r.status_code == 200 and r.get_json()["nombre"] == "Casa bnueva/b" and r.get_json()["lat"] == round(LAT, 5)
    assert cliente.patch(f"/api/suscripciones/{sid}", json={"lat": -31.54, "lon": -68.53}).status_code == 400   # San Juan
    assert cliente.patch(f"/api/suscripciones/{sid}", json={"lat": "x"}).status_code == 400
    assert cliente.patch("/api/suscripciones/noexiste123", json={"nombre": "x"}).status_code == 404


def test_manga_del_dia_sigue_en_la_carpeta_del_dia_operativo():
    import app as aplicacion
    from datetime import datetime, timezone
    idx = {"20261208": ["000000_granizo_manga.png", "235800_granizo_manga.png", "235800_dbz.png"],
           "20261209": ["013400_dbz.png", "013400_granizo.png"]}          # 01:34 UTC: sin manga en la carpeta nueva
    url, hora = aplicacion.manga_del_dia(idx, datetime(2026, 12, 9, 1, 34, tzinfo=timezone.utc))
    assert url.endswith("/20261208/235800_granizo_manga.png") and hora.startswith("2026-12-08T23:58")
    # De mañana (antes de las 11 UTC) no se muestra el acumulado del día anterior a ese
    url, _ = aplicacion.manga_del_dia({"20261208": ["000000_granizo_manga.png"]}, datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc))
    assert url is None
    idx["20261209"].append("013400_granizo_manga.png")
    url, _ = aplicacion.manga_del_dia(idx, datetime(2026, 12, 9, 1, 35, tzinfo=timezone.utc))
    assert url.endswith("/20261209/013400_granizo_manga.png")


# --- Reportes de usuarios -------------------------------------------------------
import reportes as rep  # noqa: E402


def _alta_vieja(cliente, horas=30, lat=LAT, lon=LON, nombre="Casa"):
    """Alta y la fecha de alta corrida `horas` hacia atrás (para pasar la regla de 24 h)."""
    import app as aplicacion
    sid = cliente.post("/api/suscripciones", json={"lat": lat, "lon": lon, "nombre": nombre}).get_json()["id"]
    db = aplicacion._db()
    s = json.loads(db.hget(alm.CLAVE_SUSCRIPCIONES, sid))
    s["alta"] = (datetime.now(timezone.utc) - timedelta(hours=horas)).isoformat()
    db.hset(alm.CLAVE_SUSCRIPCIONES, sid, json.dumps(s))
    return sid


def _radar_falso(monkeypatch, a_favor):
    import app as aplicacion
    monkeypatch.setattr(aplicacion, "_radar_en", lambda *a: {
        "dbz": 57 if a_favor else 20, "prob": 70 if a_favor else 0, "imagenes": 3,
        "metodo": "imagenes", "a_favor": a_favor, "sin_datos": False})


def _ip(n):
    return {"X-Real-IP": f"10.0.0.{n}"}


def test_reporte_con_radar_a_favor_se_ve_enseguida(cliente, monkeypatch):
    import app as aplicacion
    _radar_falso(monkeypatch, True)
    sid = _alta_vieja(cliente)
    r = cliente.post("/api/reportes", json={"codigo": sid, "tam": "uva", "cuando": "ahora"})
    assert r.status_code == 201 and r.get_json()["visible"] and r.get_json()["conf"] == "radar"
    aplicacion._cache_reportes["t"] = 0
    v = cliente.get("/api/reportes")
    assert "s-maxage" in v.headers["Cache-Control"]
    lista = v.get_json()["reportes"]
    assert len(lista) == 1 and lista[0]["lat"] == round(LAT, 2)       # redondeado a ~1 km
    # archivado para calibrar
    db = aplicacion._db()
    assert len(db.hkeys(rep.CLAVE_ARCHIVO)) == 1


def test_reporte_sin_radar_necesita_dos_independientes(cliente, monkeypatch):
    import app as aplicacion
    _radar_falso(monkeypatch, False)
    a = _alta_vieja(cliente, nombre="A")
    b = _alta_vieja(cliente, nombre="B", lat=LAT + 0.01)
    r1 = cliente.post("/api/reportes", json={"codigo": a, "tam": "arveja", "cuando": "30min"}, headers=_ip(1))
    assert r1.status_code == 201 and not r1.get_json()["visible"]
    aplicacion._cache_reportes["t"] = 0
    assert cliente.get("/api/reportes").get_json()["reportes"] == []      # guardado, no visible
    r2 = cliente.post("/api/reportes", json={"codigo": b, "tam": "uva", "cuando": "ahora"}, headers=_ip(2))
    assert r2.get_json()["visible"]
    aplicacion._cache_reportes["t"] = 0
    lista = cliente.get("/api/reportes").get_json()["reportes"]
    assert len(lista) == 2 and all(x["conf"] == "sin_confirmar" and x["otros"] == 1 for x in lista)


def test_misma_conexion_no_corrobora(cliente, monkeypatch):
    import app as aplicacion
    _radar_falso(monkeypatch, False)
    a = _alta_vieja(cliente, nombre="A")
    b = _alta_vieja(cliente, nombre="B")
    cliente.post("/api/reportes", json={"codigo": a, "tam": "uva", "cuando": "ahora"}, headers=_ip(7))
    r = cliente.post("/api/reportes", json={"codigo": b, "tam": "uva", "cuando": "ahora"}, headers=_ip(7))
    assert not r.get_json()["visible"]


def test_reporte_reglas_y_limites(cliente, monkeypatch):
    _radar_falso(monkeypatch, True)
    nueva = cliente.post("/api/suscripciones", json={"lat": LAT, "lon": LON, "nombre": "Nueva"}).get_json()["id"]
    r = cliente.post("/api/reportes", json={"codigo": nueva, "tam": "uva", "cuando": "ahora"})
    assert r.status_code == 403 and r.get_json()["reportar_desde"]          # menos de 24 h
    assert cliente.get(f"/api/suscripciones/{nueva}").get_json()["reportar_desde"]
    sid = _alta_vieja(cliente)
    assert cliente.get(f"/api/suscripciones/{sid}").get_json()["reportar_desde"] is None
    assert cliente.post("/api/reportes", json={"codigo": "noexiste12345", "tam": "uva", "cuando": "ahora"}).status_code == 403
    assert cliente.post("/api/reportes", json={"codigo": sid, "tam": "sandia", "cuando": "ahora"}).status_code == 400
    lejos = cliente.post("/api/reportes", json={"codigo": sid, "tam": "uva", "cuando": "ahora",
                                                "lat": LAT + 0.3, "lon": LON})
    assert lejos.status_code == 400                                        # más de 10 km
    assert cliente.post("/api/reportes", json={"codigo": sid, "tam": "uva", "cuando": "ahora"},
                        headers=_ip(3)).status_code == 201
    otra = cliente.post("/api/reportes", json={"codigo": sid, "tam": "uva", "cuando": "1h"}, headers=_ip(4))
    assert otra.status_code == 429                                          # 1 cada 30 min por código


def test_limite_de_reportes_por_ip(cliente, monkeypatch):
    _radar_falso(monkeypatch, True)
    sids = [_alta_vieja(cliente, nombre=f"P{i}") for i in range(4)]
    codigos = [cliente.post("/api/reportes", json={"codigo": s, "tam": "uva", "cuando": "ahora"},
                            headers=_ip(9)).status_code for s in sids]
    assert codigos == [201, 201, 201, 429]


def test_ventanas_de_tiempo():
    ahora = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)          # 23:00 del 8/12 en Mendoza
    d, h = rep.ventana("ahora", ahora)
    assert h == ahora and (h - d) == timedelta(minutes=15)
    d, h = rep.ventana("anoche", datetime(2026, 12, 9, 14, 0, tzinfo=timezone.utc))   # 11:00 ART
    assert d.astimezone(mg.HORA_ARG).hour == 20 and h.astimezone(mg.HORA_ARG).hour == 7
    assert rep.ventana("mañana", ahora) is None
    assert rep.dia_operativo(datetime(2026, 12, 9, 5, tzinfo=timezone.utc)) == "20261208"


def test_verificar_radar_con_imagenes_y_acumulado():
    c = cfg()
    tormenta = lienzo()
    mancha(tormenta, punto_a(5, 270), 3, DBZ[57])
    limpio = lienzo()
    archivos = {"20261208": ["220000_dbz.png", "220200_dbz.png", "220200_granizo.png",
                             "215800_dbz_manga.png", "215800_granizo_manga.png"]}
    vistos = []

    def bajar(dia, f):
        vistos.append(f)
        return png(tormenta if f.startswith("220200_dbz") or "manga" in f else limpio)
    t = datetime(2026, 12, 8, 22, 3, tzinfo=timezone.utc)
    v = rep.verificar_radar(LAT, LON, t - timedelta(minutes=15), t, archivos, bajar, c)
    assert v["a_favor"] and v["dbz"] == 57 and v["imagenes"] == 2 and v["metodo"] == "imagenes"
    # lejos (30 km) no cuenta
    lat_lejos = LAT + 30 / 110.9
    assert not rep.verificar_radar(lat_lejos, LON, t - timedelta(minutes=15), t, archivos, bajar, c)["a_favor"]
    # ventana larga: usa el acumulado del día
    v = rep.verificar_radar(LAT, LON, t - timedelta(hours=10), t, archivos, bajar, c)
    assert v["metodo"] == "acumulado" and v["a_favor"]
    # sin imágenes en la ventana: sin datos, pero no se descarta
    v = rep.verificar_radar(LAT, LON, t - timedelta(days=3, minutes=15), t - timedelta(days=3), archivos, bajar, c)
    assert v["sin_datos"] and not v["a_favor"]


def test_reportes_viejos_salen_del_mapa_y_de_recientes(tmp_path):
    db = alm.ArchivoLocal(tmp_path / "d.json")
    ahora = datetime(2026, 12, 9, 20, tzinfo=timezone.utc)

    def r(rid, horas, conf="radar"):
        t = ahora - timedelta(hours=horas)
        return {"id": rid, "c": rid, "ip": rid, "lat": LAT, "lon": LON, "tam": "uva", "cuando": "ahora",
                "desde": t.isoformat(), "hasta": t.isoformat(), "recibido": t.isoformat(), "conf": conf}
    for x in (r("a", 1), r("b", 5), r("c", 30)):
        db.hset(rep.CLAVE_RECIENTES, x["id"], json.dumps(x))
    vivos = rep.podar_recientes(db, db.hgetall(rep.CLAVE_RECIENTES), ahora)
    assert sorted(x["id"] for x in vivos) == ["a", "b"] and "c" not in db.hkeys(rep.CLAVE_RECIENTES)
    assert [x["hace_min"] for x in rep.visibles(vivos, ahora)] == [60]       # 5 h: fuera del mapa


def test_reportes_suman_confianza_con_la_dacc(tmp_path):
    db = alm.ArchivoLocal(tmp_path / "d.json")
    base = {"c": "abc", "ip": "x", "lat": LAT, "lon": LON, "conf": "sin_confirmar"}
    db.hset(rep.CLAVE_ARCHIVO, "20261208-1", json.dumps({**base, "dep": "Luján de Cuyo", "dis": "Chacras de Coria"}))
    db.hset(rep.CLAVE_ARCHIVO, "20261208-2", json.dumps({**base, "c": "def", "dep": "Lavalle", "dis": "Costa de Araujo"}))
    db.hset(rep.CLAVE_ARCHIVO, "20261207-3", json.dumps({**base, "dep": "Luján de Cuyo", "dis": "Chacras de Coria"}))
    afect = [{"departamento": "Luján de Cuyo", "distrito": "Chacras de Coria", "prob_max": 90}]
    assert rep.puntuar_con_dacc(db, "20261208", afect) == 1
    assert json.loads(db.hget(rep.CLAVE_ARCHIVO, "20261208-2"))["dacc"] is False
    assert db.hget(rep.CLAVE_REPUTACION, "abc") == "1"
    assert rep.puntuar_con_dacc(db, "20261208", afect) == 0                  # no cuenta dos veces


def test_manga_de_ayer():
    import app as aplicacion
    idx = {"20261207": ["120000_granizo_manga.png", "235800_granizo_manga.png"],
           "20261208": ["030000_granizo_manga.png", "120000_granizo_manga.png"],
           "20261209": ["010000_dbz.png"]}
    url, hora = aplicacion.manga_de_ayer(idx, datetime(2026, 12, 9, 1, 30, tzinfo=timezone.utc))
    assert url.endswith("20261208/030000_granizo_manga.png")           # cierre del día 7 (11 UTC 7 -> 11 UTC 8)


def test_interruptor_de_reportes(cliente, monkeypatch):
    import app as aplicacion
    _radar_falso(monkeypatch, True)
    sid = _alta_vieja(cliente)
    db = aplicacion._db()
    db.set(rep.CLAVE_ACTIVO, "0")
    r = cliente.post("/api/reportes", json={"codigo": sid, "tam": "uva", "cuando": "ahora"})
    assert r.status_code == 503
    aplicacion._cache_reportes["t"] = 0
    assert cliente.get("/api/reportes").get_json()["activo"] is False
    db.set(rep.CLAVE_ACTIVO, "1")
    assert cliente.post("/api/reportes", json={"codigo": sid, "tam": "uva", "cuando": "ahora"}).status_code == 201
    aplicacion._cache_reportes["t"] = 0
    assert cliente.get("/api/reportes").get_json()["activo"] is True


# --- imágenes 1000x1400, eco de terreno y alertas sospechosas (21/12/2026) -----------
def test_imagen_de_doble_resolucion_se_lleva_a_500x700():
    a = lienzo()
    mancha(a, punto_a(5, 0), 3, DBZ[60])
    grande = np.asarray(Image.fromarray(a, "RGBA").resize((1000, 1400), Image.NEAREST))
    c = mg.capas_desde_png(png(grande), None, None, cfg(), "prueba")
    assert c.dbz.shape == (700, 500) and c.imagen.size == (500, 700)
    c.rayos = []
    r = mg.analizar(c, vigia(), cfg())
    assert r.nivel == 1 and r.nucleos[0].distancia_km < 8   # distancia real, no ~350 km
    x, y = mg.ECOS_FIJOS[0]
    b = np.zeros((1400, 1000, 4), np.uint8)
    b[2 * y:2 * y + 2, 2 * x:2 * x + 2] = (*DBZ[60], 255)
    c = mg.capas_desde_png(png(b), None, None, cfg(), "prueba")
    mg.borrar_ecos_fijos(c)
    assert c.dbz.max() == 0                                   # el eco fijo cae donde se borra


def test_eco_de_terreno_sin_rayos_no_avisa():
    m = mg.mascara_terreno()
    assert m.shape == (700, 500) and m.any()
    # un punto con todo su círculo de 3 px dentro de la máscara
    from scipy import ndimage
    adentro = ndimage.binary_erosion(m, iterations=4)
    ys, xs = np.nonzero(adentro)
    i = len(xs) // 2
    la, lo = mg.px_a_latlon(xs[i] + 0.5, ys[i] + 0.5)
    v = mg.Vigia("Cerro", la, lo)
    a = lienzo()
    mancha(a, (xs[i], ys[i]), 3, DBZ[60])
    c = capas(a)
    c.rayos = []
    assert mg.analizar(c, v, cfg()).nivel == 0
    c.rayos = [(la, lo)] * 5                                  # con rayos, el eco cuenta
    assert mg.analizar(c, v, cfg()).nivel == 2
    c.rayos = None                                            # sin dato de rayos no se filtra
    assert mg.analizar(c, v, cfg()).nivel == 2


def test_eco_quieto_sin_rayos_no_avisa():
    a = lienzo()
    mancha(a, punto_a(5, 0), 3, DBZ[60])
    c = capas(a)
    c.rayos = []
    c.previa = capas(a)                                       # mismos píxeles 6 min antes
    assert mg.analizar(c, vigia(), cfg()).nivel == 0
    b = lienzo()
    mancha(b, punto_a(9, 0), 3, DBZ[60])                      # 4 km más lejos: se movió
    c.previa = capas(b)
    assert mg.analizar(c, vigia(), cfg()).nivel == 1


def test_nivel2_con_probabilidad_de_granizo_sin_rayos():
    a, g = lienzo(), lienzo()
    mancha(a, punto_a(5, 0), 3, DBZ[60])
    mancha(g, punto_a(5, 0), 2, GRAN[90])
    assert mg.analizar(capas(a, g), vigia(), cfg()).nivel == 2


def test_alerta_sin_rayos_ni_granizo_por_horas_es_sospechosa(monkeypatch):
    monkeypatch.setattr(mg, "enviar_ntfy", lambda *a, **k: True)
    a = lienzo()
    mancha(a, punto_a(5, 0), 3, DBZ[60])
    b = lienzo()
    mancha(b, punto_a(9, 0), 3, DBZ[60])
    c = capas(a)
    c.previa = capas(b)
    c.rayos = []
    estado = {}
    mg.procesar(cfg(), [vigia()], estado, lambda: c)
    ev = estado["vigias"][vigia().clave]
    assert ev["nivel_activo"] == 1 and ev["senal"] is False
    ev["alerta_desde"] = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    r = mg.procesar(cfg(), [vigia()], estado, lambda: c, forzar=True)
    assert r["sospechosas"] == [vigia().clave] and estado["vigias"][vigia().clave]["sospecha"]
