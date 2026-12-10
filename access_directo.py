"""access_directo.py — Cliente del sidecar de lectura directa a Access
(access_sidecar.ps1). Reemplaza al sync (sync.py + sync_access.ps1, que
quedan en el código pero pausados -- ver _launcher_config.sync_pausado en
main.py) para toda función que lee datos originados en Access: en vez de
una copia en SQLite, cada endpoint llama a ejecutar() con el SELECT (en
dialecto Jet/ACE, no SQLite) que necesita.

Sin fallback a SQLite, a propósito (pedido explícito del usuario): si
Access no responde, ejecutar() lanza AccessNoDisponible -- no hay ningún
camino que devuelva datos viejos silenciosos. main.py registra un
exception_handler global para esa excepción (ver "Access directo" en
main.py) que la convierte en 503 con el detalle real, así cada endpoint
convertido no necesita su propio try/except.

Las tablas propias de GNC_API (prefijo `_`, ej. _trabajo_operario_asignado,
_prov_*) NO existen en Access y nunca van a venir de acá -- siguen y van a
seguir viniendo de SQLite sin importar qué tan lejos llegue esta conversión;
un endpoint "mixto" pide las dos cosas y las combina en Python.
"""
import asyncio
import json
import logging
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SIDECAR_SCRIPT = ROOT / "access_sidecar.ps1"
PS32 = r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"
SIDECAR_PORT = 8787
SIDECAR_URL = f"http://127.0.0.1:{SIDECAR_PORT}"

_NOMBRE_TABLA_VALIDO = re.compile(r"^[A-Za-z0-9_]+$")

_sidecar_proc: subprocess.Popen | None = None
_sidecar_lock = threading.Lock()
_INTERVALO_VIGILANCIA = 10
_log = logging.getLogger(__name__)


class AccessNoDisponible(Exception):
    """Access no respondió (sidecar caído, \\\\Laboratorio apagado/sin red,
    timeout) o devolvió un error real. Nunca se atrapa para devolver datos
    de SQLite en su lugar -- main.py la traduce a un 503 con este mensaje."""


def _estado_sidecar() -> dict | None:
    # /health lo responde el listener sin abrir Access ni esperar a sus workers.
    try:
        with urllib.request.urlopen(f"{SIDECAR_URL}/health", timeout=2) as r:
            estado = json.load(r)
        return estado if isinstance(estado, dict) and "trabado" in estado else None
    except (OSError, ValueError):
        return None


def _arrancar_sidecar() -> None:
    global _sidecar_proc
    try:
        _sidecar_proc = subprocess.Popen(
            [PS32, "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(SIDECAR_SCRIPT), "-Port", str(SIDECAR_PORT)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError as e:
        raise AccessNoDisponible(f"No se pudo iniciar el conector de Access: {e}") from e

    limite = time.monotonic() + 7
    while time.monotonic() < limite:
        if _sidecar_proc.poll() is not None:
            break
        estado = _estado_sidecar()
        if estado is not None and estado.get("pid") == _sidecar_proc.pid:
            _log.info("Conector de Access iniciado (PID %s)", _sidecar_proc.pid)
            return
        time.sleep(0.25)
    _detener_sidecar()
    raise AccessNoDisponible("El conector de Access no pudo arrancar (ver data/access_directo_test.log)")


def _detener_sidecar() -> None:
    global _sidecar_proc
    if _sidecar_proc is not None:
        if _sidecar_proc.poll() is None:
            _sidecar_proc.kill()
            _sidecar_proc.wait(timeout=5)
        _sidecar_proc = None


def detener_sidecar() -> None:
    with _sidecar_lock:
        _detener_sidecar()


def asegurar_sidecar() -> None:
    with _sidecar_lock:
        if _sidecar_proc is not None and _sidecar_proc.poll() is None:
            return
        if _estado_sidecar() is None:
            _arrancar_sidecar()


def _revisar_sidecar(fallas: int) -> int:
    with _sidecar_lock:
        estado = _estado_sidecar()
        if _sidecar_proc is None or _sidecar_proc.poll() is not None:
            if estado is None:
                _arrancar_sidecar()
            return 0
        if estado is not None and not estado["trabado"]:
            return 0

        # Un timeout aislado no interrumpe consultas legítimas en curso.
        if fallas == 0:
            return 1
        motivo = "listener sin respuesta" if estado is None else "consultas bloqueadas"
        _log.warning("Reiniciando conector de Access (PID %s): %s", _sidecar_proc.pid, motivo)
        _detener_sidecar()
        _arrancar_sidecar()
        return 0


async def vigilar_sidecar() -> None:
    fallas = 0
    while True:
        try:
            fallas = await asyncio.to_thread(_revisar_sidecar, fallas)
        except (AccessNoDisponible, OSError, subprocess.SubprocessError) as e:
            _log.warning("No se pudo recuperar el conector de Access: %s", e)
        await asyncio.sleep(_INTERVALO_VIGILANCIA)


def ping() -> dict:
    asegurar_sidecar()
    try:
        with urllib.request.urlopen(f"{SIDECAR_URL}/ping", timeout=5.0) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        raise AccessNoDisponible(f"No se pudo conectar a Access: {e}") from e


def ejecutar(sql: str, params: list | None = None, timeout: float = 30.0) -> list[dict]:
    """Ejecuta un SELECT parametrizado contra Access (dialecto Jet/ACE, NO
    SQLite: Year()/DateAdd() en vez de strftime()/date(), JOIN con
    paréntesis anidados, sin OFFSET -- paginar por cursor). `params` se
    bindea en orden posicional contra los `?` del SQL, igual que sqlite3.
    Levanta AccessNoDisponible ante cualquier falla -- nunca devuelve una
    lista vacía para silenciar un error real; un 0 filas genuino y un
    "no pude conectarme" tienen que distinguirse siempre."""
    asegurar_sidecar()
    body = json.dumps({"sql": sql, "params": params or []}).encode("utf-8")
    req = urllib.request.Request(
        f"{SIDECAR_URL}/sql", data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode("utf-8"))
        except Exception:
            raise AccessNoDisponible(f"Access devolvió HTTP {e.code}") from e
    except Exception as e:
        raise AccessNoDisponible(f"No se pudo conectar a Access: {e}") from e
    if not data.get("ok"):
        raise AccessNoDisponible(data.get("error") or "Error desconocido consultando Access")
    return data.get("filas", [])


def consultar_tabla(tabla: str, limit: int = 200) -> list[dict]:
    """Visor de prueba (panel de Admin) -- vuelco crudo de una tabla."""
    if not _NOMBRE_TABLA_VALIDO.match(tabla or ""):
        raise AccessNoDisponible("Nombre de tabla inválido (solo letras/números/guion bajo)")
    limit = min(int(limit), 2000)
    return ejecutar(f"SELECT TOP {limit} * FROM [{tabla}]")


def listar_trabajos(
    anio: int | None = None,
    meses: int | None = None,
    cliente: str | None = None,
    estado: str | None = None,
    cursor: int | None = None,
    limit: int = 50,
) -> dict:
    """Piloto: mismo JOIN que /api/trabajos (main.py) leído directo de
    Access -- paginación por cursor (iditemtrabajo < cursor), no por página,
    porque Jet/ACE no soporta OFFSET. El operario asignado no viene acá (es
    una tabla propia de GNC_API, no de Access); el llamador lo completa
    aparte si lo necesita."""
    limit = min(int(limit), 200)
    where_parts: list[str] = []
    params: list = []
    if anio is not None:
        where_parts.append("Year(p.fechapedido) = ?")
        params.append(int(anio))
    if meses is not None:
        where_parts.append("p.fechapedido >= DateAdd('m', ?, Now())")
        params.append(-int(meses))
    if cliente:
        where_parts.append("(p.códigocliente = ? OR c.nombrecliente LIKE ? OR c.nombrefantasía LIKE ?)")
        params.extend([cliente, f"%{cliente}%", f"%{cliente}%"])
    if estado:
        where_parts.append("t.estadotrabajo = ?")
        params.append(estado)

    from_clause = (
        "FROM ((((Trabajos t "
        "INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido) "
        "INNER JOIN Pedidos p ON idp.idpedido = p.idpedido) "
        "INNER JOIN Clientes c ON p.códigocliente = c.códigocliente) "
        "INNER JOIN NombreDePiezas np ON idp.idpieza = np.id) "
        "LEFT JOIN Responsables r1 ON t.códigoresponsable1 = r1.códigoresponsable"
    )

    where_sin_cursor = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    resumen_rows = ejecutar(
        f"SELECT COUNT(*) as total_ots, SUM(t.cantidadproducida) as producidas, "
        f"SUM(t.cantidadrechazada) as rechazadas, SUM(t.cantidadaprobada) as aprobadas, "
        f"SUM(t.cantidadentregada) as entregadas {from_clause} {where_sin_cursor}",
        params,
    )
    resumen = resumen_rows[0] if resumen_rows else {}

    where_con_cursor = list(where_parts)
    params_con_cursor = list(params)
    if cursor is not None:
        where_con_cursor.append("t.iditemtrabajo < ?")
        params_con_cursor.append(int(cursor))
    where_lista = ("WHERE " + " AND ".join(where_con_cursor)) if where_con_cursor else ""

    filas = ejecutar(
        f"SELECT TOP {limit} t.iditemtrabajo, t.estadotrabajo, t.fechaprevista, p.fechapedido, "
        f"p.códigocliente, c.nombrecliente, c.nombrefantasía, np.nombrepieza, "
        f"np.códigopiezapuestoporcliente, t.cantidadproducir, t.cantidadproducida, "
        f"t.cantidadrechazada, t.cantidadaprobada, t.cantidadentregada, r1.apellidoynombreresponsable "
        f"{from_clause} {where_lista} ORDER BY t.iditemtrabajo DESC",
        params_con_cursor,
    )
    siguiente_cursor = filas[-1]["iditemtrabajo"] if filas else None
    return {"resumen": resumen, "filas": filas, "cantidad": len(filas), "siguiente_cursor": siguiente_cursor}
