# Monitor de granizo – Mendoza

App que vigila el radar de la Dirección de Agricultura y Contingencias Climáticas (DACC) y manda alertas de granizo por **ntfy** a cada persona suscripta. Cada persona elige su ubicación en un mapa, siempre dentro de Mendoza.

```
app.py              app Flask para Vercel (mapa, suscripciones, /api/check)
monitor_granizo.py  análisis del radar, niveles, trayectoria, rayos, avisos (también se usa por línea de comandos)
almacenamiento.py   Upstash Redis (en Vercel) o un archivo JSON (en la PC)
public/index.html   mapa para elegir la ubicación (Leaflet + búsqueda Nominatim)
config.json         umbrales y tamaño de la zona
vercel.json, requirements.txt, .python-version
pruebas/            python -m pytest pruebas -q
```

## 1. Fuentes del radar

| Fuente | Uso | Detalle |
|---|---|---|
| Radar interactivo DACC: `radar/web/file_list.json` + `AAAAMMDD/HHMMSS_dbz.png` y `_granizo.png` | **principal** | Cada 2 min. PNG de 500 × 700 px georreferenciados (~1 km/px), sin textos ni marca de agua. Incluye la capa **probabilidad de granizo** de la DACC. |
| `radar/latest.gif` DACC | respaldo automático | Mismo servidor. Se reproyecta de forma aproximada (error de ~3 km). |
| Mosaico SMN `estaticos.smn.gob.ar/vmsr/radar/COMP_CEN_ZH_CMAX_AAAAMMDD_HHMM00Z.png` | respaldo externo, **pendiente** | Otro servidor (SMN), público. Pero sale cada 10 min con ~30 min de atraso, tiene menos resolución y hay que calibrar colores y coordenadas. |

**Niveles**, por ubicación:

| Nivel | Reflectividad | o probabilidad de granizo (DACC) |
|---|---|---|
| 1, preventiva | núcleo de ≥ 48 dBZ (dorado, amarillo, salmón) | ≥ 50 % |
| 2, crítica | núcleo de ≥ 57 dBZ (naranja-rojo, rojo, gris) | ≥ 70 % |

En la escala de la DACC, el fucsia y el violeta son 36–42 dBZ, es decir lluvia moderada. **No disparan alertas.** Para que un núcleo cuente, tiene que ser un grupo de píxeles: 10 en nivel 1, 4 en nivel 2 y 3 en la capa de granizo. Así se filtran el ruido y los ecos sueltos de la montaña.

**Zona de cada ubicación:** un círculo de 15 km, más 30 km extra en una cuña entre el SSO y el ONO (190°–290°), que es de donde suelen venir las tormentas. Se ajusta en `config.json`.

**Ecos fijos:** 28 píxeles que marcan 48+ dBZ aun sin tormenta (medido el 07 y 08/12 de 02 a 12 h) se borran antes de analizar (`ECOS_FIJOS`).

**Nivel 2 solo cerca:** el nivel 2 (granizo probable) cuenta solo dentro del círculo de 15 km. Un núcleo fuerte en la cuña lejana avisa como nivel 1.

**Persistencia:** un núcleo lejano (en la cuña) cuenta solo si también se ve en la imagen de ~6 min antes, para evitar avisos por un cuadro suelto. Lo que ya está a menos de 15 km avisa al instante.

**Contraste con granizo real** (12 reportes del 7 y 8/12, ver `/mnt/project-files/relevamiento-granizo/`): las 12 granizadas tuvieron aviso, la mayoría 30 a 120 min antes. En los lugares con granizo fuerte (Santa Rosa, El Nihuil, San Rafael, Rivadavia) el radar marcó 57 a 65 dBZ y 90 % de probabilidad a menos de 5 km. El granizo chico de Gran Mendoza solo llegó a 51 a 54 dBZ (nivel 1). Con nivel 2 solo cerca, los avisos de nivel 2 por lugar bajaron de 2,3 a 1,25. El 08/12 en El Challao, los "60 dBZ" fijos eran un eco de terreno que ya se filtra.

**Avisos:**
- Si sube el nivel, avisa al instante.
- Si se mantiene igual, solo un recordatorio cada 90 min.
- Después de 45 min sin núcleos, manda "fin de alerta".
- Si el radar no responde en 6 consultas seguidas o la imagen tiene más de 20 min, manda un único aviso, y otro cuando vuelve.

Calibración con la tarde del 08/12/2026 (15 a 21 UTC, 186 imágenes, 441 puntos del norte de Mendoza): con la lógica anterior un punto afectado recibía 5,4 alertas de media (máx. 12); con la actual, 1,8 (máx. 4). Falta contrastar con reportes reales de granizo.

**Trayectoria:** cada celda de 48+ dBZ se compara con la imagen previa para estimar velocidad y rumbo. Si una celda llegaría a la ubicación en 60 min o menos, sale un aviso "⏱️ Tormenta en camino" con la hora estimada (como mucho uno cada 45 min), y las alertas normales suman la llegada estimada. El 08/12 las tormentas iban hacia el E a ~27 km/h; el 61 % de las llegadas estimadas se cumplieron.

**Rayos:** se leen los rayos GLM del visor de la DACC (últimos ~5 min). Se informan en la alerta, y 8 o más rayos a menos de 15 km disparan nivel 1 aunque el radar no marque núcleo.

**Afectación DACC:** en cada ciclo se lee `HHMMSS_afectacion.json`, la estimación de la DACC de los distritos con granizo en ese momento. Al suscribirse se guarda el departamento y el distrito de la ubicación (Nominatim; las suscripciones viejas se completan de a una por ciclo). Si la DACC marca granizo en el distrito de la ubicación, el nivel sube (a 2 si el radar ya marcaba tormenta en la zona, si no a 1) y la alerta lo dice. Si solo coincide el departamento, se agrega como dato.

**Archivo para calibrar:** una vez por hora, `/api/check` guarda en Redis cada día operativo cerrado (11 a 10:59 UTC): `granizo:archivo:afectacion` (resumen de distritos) y `granizo:archivo:manga` (manga de granizo en PNG, base64; la de reflectividad no, porque pesa ~10 veces más). Se conservan los últimos 60 días (`ARCHIVO_DIAS`): unos 12 KB por día, menos de 1 MB en total. El servidor de la DACC solo conserva unos 4 días. `/api/salud` muestra `dias_archivados`.

**Historial:** con el código de baja, la página muestra los últimos 30 avisos de esa ubicación (`GET /api/suscripciones/<código>`).

## 2. Despliegue en Vercel (plan gratis)

El plan Hobby de Vercel solo permite crons una vez por día. Por eso el chequeo lo dispara un cron externo gratuito.

1. **Repositorio:** subir estos archivos a la raíz de `gupoiago2/granizocheck`. Vercel detecta Flask por `requirements.txt` y usa `app.py`.
2. **Upstash Redis:** en Vercel, *Storage → Marketplace → Upstash (Redis) → Create* y conectarlo al proyecto. Esto crea `KV_REST_API_URL` y `KV_REST_API_TOKEN`. El plan gratis alcanza de sobra.
3. **Variables de entorno** (*Settings → Environment Variables*):

| Variable | Obligatoria | Valor |
|---|---|---|
| `CRON_SECRET` | sí | clave larga al azar, por ejemplo `openssl rand -hex 24` |
| `KV_REST_API_URL`, `KV_REST_API_TOKEN` | sí | las crea Upstash |
| `MAX_SUSCRIPCIONES` | no | tope de altas (por defecto 300) |
| `NTFY_SERVER`, `NTFY_TOKEN` | no | solo si se usa un servidor ntfy propio (tiene que ser https) |
| `APP_URL` | no | URL https de la app; al tocar la notificación se abre ahí |
| `ALTAS_POR_IP_HORA`, `BAJAS_POR_IP_HORA` | no | límite por conexión (5 y 20 por defecto) |
| `NTFY_TOPE_DIARIO`, `NTFY_RESERVA_ALTAS` | no | cupo diario de ntfy.sh (250) y desde cuántos mensajes se frenan las altas (200) |

4. **Deploy:** cada push a `main` despliega solo. Para probar: `curl -H "Authorization: Bearer <CRON_SECRET>" "https://<tu-app>.vercel.app/api/check?forzar=1"`. Tiene que responder `ok: true` y la hora del radar. La clave **solo** se acepta en la cabecera, nunca en la URL.
5. **Cron externo** en [cron-job.org](https://cron-job.org) (gratis):
   - URL: `https://<tu-app>.vercel.app/api/check`
   - Cada 2 minutos, que es la frecuencia del radar. Cada 5 también sirve.
   - En *Advanced → Headers*: `Authorization: Bearer <CRON_SECRET>`.
   - Timeout de 60 s.
   - Activá el aviso por mail cuando falle.

`GET /api/salud` muestra el último ciclo: hora del radar, fuente, cantidad de suscripciones y cuántas están en alerta. No muestra ubicaciones.

**Consumo:** cada chequeo baja 2 PNG chicos (~30 KB) y tarda pocos segundos. 720 llamadas por día entran en el plan gratis de Vercel y de Upstash. A confirmar con el uso real en el panel de Vercel.

## 3. Suscribirse (usuario final)

1. Instalar la app **ntfy** (Android o iOS).
2. Entrar a la web y buscar la dirección. También se puede hacer clic en el mapa o usar el GPS. La búsqueda usa Nominatim (OpenStreetMap), limitada a Mendoza, y verifica que el punto esté en la provincia (`AR-M`) y dentro de la cobertura del radar. El extremo sur de Malargüe queda fuera.
3. Poner un nombre al lugar y tocar *Suscribirme*. El servidor crea un tema de ntfy privado (`granizo-` + 32 caracteres al azar); no se puede elegir.
4. En la app ntfy, suscribirse a ese tema. Llega un mensaje de confirmación con el **código de baja**.

> El tema de ntfy funciona como contraseña: cualquiera que lo conozca puede leer los avisos. Por eso se genera al azar.

## Web Push (notificaciones del navegador)

Alternativa a ntfy sin instalar nada. La persona elige en la página: notificaciones de este dispositivo, app ntfy o ambas.
- `webpush.py` cifra (RFC 8291, aes128gcm) y firma con VAPID (RFC 8292) usando solo `cryptography`; pywebpush no se usa porque su dependencia http-ece no compila en todos lados.
- Variables en Vercel: `VAPID_PRIVATE_KEY` (sensible), `VAPID_PUBLIC_KEY`, `VAPID_SUBJECT`. Para rotarlas: `python -c "import webpush; print(webpush.generar_claves())"`; las suscripciones push existentes dejan de funcionar y hay que volver a suscribirse.
- `public/sw.js` muestra la notificación; `public/manifest.webmanifest` hace instalable la página.
- Solo se envía a los servicios de push de los navegadores (Google, Mozilla, Apple, Microsoft).
- Si el navegador revoca el permiso (404/410), se borra el push; si la suscripción no tenía ntfy, se borra entera.
- **iPhone/iPad:** requiere iOS 16.4+ y abrir la página desde la pantalla de inicio. La página lo detecta y muestra los pasos (Compartir → Agregar a inicio).
- No tiene tope diario como ntfy.sh. No saltea el modo No molestar.

## Límites del plan gratis de Upstash

250 MB de datos y 500.000 comandos por mes. Cada ciclo de `/api/check` usa unos 8 comandos, más 1 por cada aviso enviado. Con el cron cada 2 minutos son ~175.000 por mes; cada 1 minuto, ~350.000. No conviene bajar de 1 minuto. El archivo rota a 60 días y ocupa menos de 1 MB.

El historial de avisos de cada ubicación va en el hash `granizo:historial` y se escribe solo cuando hay un aviso; el estado que se lee y escribe en cada ciclo queda en ~180 bytes por ubicación (antes ~4,5 KB con el historial adentro). Con el cron cada 2 minutos son ~1 KB por ubicación y ciclo, unos 21 MB por mes: el techo de 10 GB de ancho de banda de Upstash gratis alcanza para ~480 ubicaciones. Los avisos se mandan de a 8 a la vez (`envios_en_paralelo`) y como mucho 50 por ciclo con ntfy (`ntfy_max_por_ciclo`), primero los más urgentes; lo que no sale se reintenta en el ciclo siguiente.

## Seguridad

- **Temas de ntfy:** en ntfy.sh gratis no hay temas con contraseña; quien conoce el nombre puede leer y publicar. Por eso el servidor genera temas de 128 bits al azar, que no se pueden adivinar, y no los muestra en ningún endpoint público.
- **Mensajes:** no llevan datos personales más allá del nombre que puso la persona. Al tocar la notificación se abre `APP_URL`.
- **Cupo de ntfy.sh:** cerca de 250 mensajes por día por IP de origen. `/api/salud` muestra `ntfy_hoy`; desde `NTFY_RESERVA_ALTAS` mensajes se frenan las altas para dejar el resto a las alertas, y el log avisa al 80 %.
- **Abuso:** límite de altas y bajas por IP (la IP se guarda solo como hash y vence en una hora), máximo de suscripciones, pedidos de hasta 4 KB, nombre sin marcado.
- **Navegador:** CSP sin scripts en línea, `frame-ancestors 'none'`, `nosniff`, `Referrer-Policy: strict-origin-when-cross-origin` (OpenStreetMap exige el Referer para servir teselas), HSTS, Leaflet con SRI.
- **Cron:** `CRON_SECRET` solo por cabecera `Authorization`, comparado en tiempo constante.
- Si hace falta más: ntfy.sh Pro (temas reservados con token) o un servidor ntfy propio con `NTFY_SERVER` y `NTFY_TOKEN`.

## 4. Probar en la PC

```bash
pip install -r requirements.txt pytest
python -m pytest pruebas -q              # 23 pruebas
CRON_SECRET=x flask --app app run         # http://localhost:5000 (guarda en estado/datos_locales.json)
# monitor solo, sin web:
VIGIA_LAT=-32.9863 VIGIA_LON=-68.8822 NTFY_TOPIC=mi-tema python monitor_granizo.py --sin-enviar --forzar
```

## 5. Pendientes y supuestos

- **Respaldo SMN:** falta calibrar la barra de colores y la georreferencia.
- **Telegram:** el código ya existe (`TELEGRAM_BOT_TOKEN`), pero falta el alta por usuario. Queda para el final, como se pidió.
- Los umbrales (48/57 dBZ, 50/70 %) se calibraron en frecuencia de avisos, no contra granizo observado. La capa de probabilidad de granizo de la DACC marca 90 % en muchos núcleos y es la que más dispara el nivel 2.
- **Sur de Mendoza** (al sur de 36,2°S) sigue sin cobertura: el radar de la DACC no llega. La opción es el mosaico del SMN, que llega con ~30 min de atraso y falta georreferenciar.
- Nominatim pide un uso moderado (1 búsqueda por segundo). Para una app con mucho tráfico conviene un geocodificador propio o pago. Georef (datos.gob.ar) estaba caído cuando se probó.
- La imagen que llega con la alerta muestra el radar y la zona, sin el mapa de fondo.

## Editar el lugar (PATCH /api/suscripciones/<código>)

Cambia el lugar o el nombre sin tocar el resto: mismo código, mismas notificaciones y mismo tema de ntfy.
El historial está atado al lugar (clave = nombre + coordenadas), así que se copia a la clave nueva con una
línea "Lugar cambiado"; el estado de alerta arranca de cero en el lugar nuevo. Mismos controles que el alta
(Mendoza, sin la franja sur, límite por IP).

## Íconos

Solo Lucide, con su nombre vigente. El sprite de `public/index.html` se genera con
`herramientas/iconos_lucide.py` a partir de `lucide-static` (ver el encabezado del script).

## Reportes de granizo de usuarios
- Interruptor: en la consola de Upstash, `SET granizo:reportes:activo 0` los apaga (sin desplegar); `DEL granizo:reportes:activo` o `SET ... 1` los vuelve a encender. Tarda hasta 1 min por la caché.
- `POST /api/reportes` {codigo, tam: arveja|uva|nuez, cuando: ahora|30min|1h|3h|anoche|24h, lat?, lon?}. Solo suscripciones con 24 h o más, a menos de 10 km de su lugar.
- Se compara con el radar a esa hora (`reportes.verificar_radar`): ventanas cortas con imágenes sueltas (hasta 8), largas con el acumulado del día. Con >= 45 dBZ o probabilidad de granizo a menos de 10 km se muestra enseguida ("radar"); si no, queda "sin confirmar" y se muestra solo con otro reporte de otro código y otra conexión a menos de 5 km y 60 min. Nunca se descarta.
- Límites: 1 reporte cada 30 min por código, 3 por hora por conexión, 150 por día en total (`REPORTES_POR_IP_HORA`, `REPORTES_TOPE_DIARIO`).
- Redis: `granizo:reportes:recientes` (24 h, para el mapa), `granizo:reportes:archivo` (60 días, para calibrar, rota con el resto del archivo), `granizo:reportes:reputacion` (reportes que coincidieron con la afectación de la DACC al cerrar el día). Coordenadas redondeadas a ~1 km; IP y código guardados como hash. ~250 B por reporte.
- `GET /api/reportes`: últimas 3 h, cacheado 60 s en la CDN para no gastar comandos de Upstash.
- Capa "Granizo de ayer" (`granizo_ayer` en /api/radar): último acumulado del día operativo anterior.
- Los reportes no disparan alertas.
