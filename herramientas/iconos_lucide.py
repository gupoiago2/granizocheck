"""Arma el sprite de íconos de public/index.html con SVG oficiales de Lucide (lucide-static).

Uso:  npm pack lucide-static && tar xzf lucide-static-*.tgz
      python herramientas/iconos_lucide.py package/icons

Solo íconos de Lucide, con su nombre vigente (sin emojis ni SVG dibujados a mano).
Reemplaza lo que hay entre <!-- iconos:inicio --> y <!-- iconos:fin -->.
"""
import re
import sys
from pathlib import Path

ICONOS = """bell-ring check chevron-down chevron-up circle-alert circle-question-mark clock clock-alert
cloud-hail cloud-lightning cloud-sun copy external-link history info key-round layers locate-fixed
map-pin pencil search smartphone timer trash-2 x zap megaphone users badge-check circle-dashed send""".split()

carpeta = Path(sys.argv[1])
version = re.search(r"lucide-static v([\d.]+)", (carpeta / "x.svg").read_text()).group(1)
simbolos = []
for n in ICONOS:
    s = (carpeta / f"{n}.svg").read_text()
    interior = s[s.index(">", s.index("<svg")) + 1:s.rindex("</svg>")]
    interior = re.sub(r"\s*\n\s*", "", interior)
    simbolos.append(f'<symbol id="i-{n}" viewBox="0 0 24 24">{interior}</symbol>')
bloque = (f"<!-- iconos:inicio -->\n<!-- Lucide v{version} (ISC) · generado con herramientas/iconos_lucide.py -->\n"
          '<svg width="0" height="0" style="position:absolute" aria-hidden="true" focusable="false">\n'
          + "\n".join(simbolos) + "\n</svg>\n<!-- iconos:fin -->")
ruta = Path(__file__).resolve().parent.parent / "public" / "index.html"
html = ruta.read_text()
html = re.sub(r"<!-- iconos:inicio -->.*?<!-- iconos:fin -->", lambda m: bloque, html, flags=re.S)
ruta.write_text(html)
print(f"{len(ICONOS)} íconos de Lucide v{version}")
