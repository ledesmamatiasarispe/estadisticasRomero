"""asset_version.py — cache-busting automático para los <script src="/js/...">
y <link href="/css/..."> de index.html/kiosk.html.

Motivo: Cloudflare cachea .js/.css por su cuenta (Cache-Control: max-age=14400
que el origen nunca manda -- FastAPI/StaticFiles no pone ese header, se
confirmó con curl directo al origen) y lo hace por URL exacta. Hasta ahora el
?v=YYYYMMDD-N de cada <script> era manual, así que cualquier sesión que
edite pend_fundir.js (o cualquier otro módulo compartido) y se olvide de
bumpearlo a mano sigue sirviendo la copia vieja detrás de Cloudflare durante
horas -- pasó en vivo con pend_fundir.js/css (visto: CSS servido desde
Cloudflare con Age de más de 1 hora y Last-Modified de meses atrás). Se
reemplaza por la fecha de modificación real del archivo en disco, así nunca
hace falta acordarse de nada.
"""
import re
from pathlib import Path

_TAG_RE = re.compile(r'((?:src|href))="(/(?:js|css)/[^"?]+\.(?:js|css))(?:\?[^"]*)?"')


def inject_asset_versions(html: str, frontend_dir: Path) -> str:
    def _reemplazar(m: re.Match) -> str:
        attr, ruta = m.group(1), m.group(2)
        archivo = frontend_dir / ruta.lstrip("/")
        try:
            v = int(archivo.stat().st_mtime)
        except OSError:
            return m.group(0)  # no existe (ej. vendor/ movido) -- se deja igual
        return f'{attr}="{ruta}?v={v}"'

    return _TAG_RE.sub(_reemplazar, html)
