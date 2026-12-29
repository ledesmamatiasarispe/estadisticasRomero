"""GNC API con acceso directo a Access y datos propios en SQLite."""
import asyncio
import bisect
import concurrent.futures as _cf
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from contextlib import asynccontextmanager
from datetime import date as date_cls, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Annotated, Iterable, List, Literal, Optional, Sequence

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from asset_version import inject_asset_versions
from _migrate_prov_informes import migrar_informes
import access_directo

ROOT       = Path(__file__).parent
DB_PATH    = ROOT / "data" / "gnc.db"
FRONTEND   = ROOT / "frontend"

# Carpetas con fotos de modelos, en orden de prioridad -- las fotos de FotosDeModelos
# quedaron repartidas entre estas dos redes compartidas con el tiempo (833 nombres se
# repiten en las dos, pero cada una tiene ~3500 que la otra no tiene), así que hay que
# buscar el archivo en todas antes de darlo por no encontrado.
FOTOS_MODELOS_PATHS: list[str] = [
    r"M:\ArchivosCompartidosResguardo\ArchivosCompartidos NO BORRAR\FotosDigitales\FotosdB\Modelos",
    r"M:\Bases\FotosDigitales",
    r"M:\ArchivosCompartidosResguardo\ArchivosCompartidos NO BORRAR\FotosDigitales\FotosdB\Modelos retirados - Entregados",
]
INFORMES_PSP = ROOT / "data" / "informes_psp"
INFORMES_PSP.mkdir(parents=True, exist_ok=True)
# Fotos de las mediciones ("óvalos") de sinterizado: una por planilla+altura, en
# disco (no en la fila de la base) -- mismo criterio que INFORMES_PSP. Se
# nombran por el mm (entero, ya único dentro de la planilla) para no necesitar
# un id propio por medición.
FOTOS_SINTER = ROOT / "data" / "fotos_sinterizado"
FOTOS_SINTER.mkdir(parents=True, exist_ok=True)

# Imágenes insertadas dentro del contenido de un procedimiento: a diferencia
# de FOTOS_SINTER (un slot fijo por mm), un documento puede tener N imágenes
# agregadas/sacadas con el tiempo, así que el nombre es un id propio (uuid4),
# no una clave de negocio -- ver _proc_limpiar_huerfanos para el barrido de
# las que ya no están referenciadas en el contenido.
PROC_IMG_DIR = ROOT / "data" / "procedimientos_imagenes"
PROC_IMG_DIR.mkdir(parents=True, exist_ok=True)

# Foto subida desde la app (celular o PC) para un Modelo -- un slot fijo por
# modelo, igual que FOTOS_SINTER. Separada de FOTOS_MODELOS_PATHS (que es de
# solo lectura, apunta al share de red con las fotos viejas de Access): esta
# vive en el disco local de la app, la sube cualquier usuario logueado, y es
# la que se muestra al lado de la de Access (o en su lugar si esa no existe
# o el share no está disponible, ver _modeloFotoSection en el frontend).
FOTOS_MODELOS_SUBIDAS = ROOT / "data" / "fotos_modelos_subidas"
FOTOS_MODELOS_SUBIDAS.mkdir(parents=True, exist_ok=True)

# Foto de la pieza ya terminada (una por pieza) -- mismo criterio que
# FOTOS_MODELOS_SUBIDAS, pero esto no tiene ningún equivalente en Access: es
# enteramente nuevo, pedido para completar la ficha con cómo queda la pieza
# una vez colada, al lado del modelo que la produce.
FOTOS_PIEZAS = ROOT / "data" / "fotos_piezas"
FOTOS_PIEZAS.mkdir(parents=True, exist_ok=True)


def _sinter_foto_path(sid: int, mm: int) -> Path:
    return FOTOS_SINTER / str(sid) / f"{mm}.jpg"


def _modelo_foto_subida_path(codigo: int) -> Path:
    return FOTOS_MODELOS_SUBIDAS / f"{codigo}.jpg"


def _pieza_foto_path(pieza_id: int) -> Path:
    return FOTOS_PIEZAS / f"{pieza_id}.jpg"

_fotos_ok: Optional[bool] = None
_fotos_ok_ts: float = 0.0

def _fotos_disponibles() -> bool:
    """Check that at least one photo folder is reachable, with 2s timeout; cached 30s."""
    global _fotos_ok, _fotos_ok_ts
    now = _time.monotonic()
    if _fotos_ok is not None and (now - _fotos_ok_ts) < 30:
        return bool(_fotos_ok)
    try:
        with _cf.ThreadPoolExecutor(max_workers=len(FOTOS_MODELOS_PATHS)) as ex:
            futures = [ex.submit(os.path.isdir, p) for p in FOTOS_MODELOS_PATHS]
            result = any(f.result(timeout=2) for f in futures)
        _fotos_ok = bool(result)
    except Exception:
        _fotos_ok = False
    _fotos_ok_ts = _time.monotonic()
    return bool(_fotos_ok)


def _buscar_foto_modelo(filename: str) -> Optional[Path]:
    """Primera carpeta de FOTOS_MODELOS_PATHS que tenga este archivo, o None."""
    for carpeta in FOTOS_MODELOS_PATHS:
        candidato = Path(carpeta) / filename
        try:
            with _cf.ThreadPoolExecutor(max_workers=1) as ex:
                existe = ex.submit(candidato.exists).result(timeout=2)
        except Exception:
            existe = False
        if existe:
            return candidato
    return None

_MESES_ES = ['', 'Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun',
             'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic']


def _hoy_buenos_aires() -> date_cls:
    return datetime.now(timezone(timedelta(hours=-3))).date()


def _sem_label(fecha_str: str) -> str:
    """'21–27 Jul' or '28 Jul–3 Ago' for the Mon-Sun week containing fecha_str."""
    try:
        d = date_cls.fromisoformat(fecha_str[:10])
        mon = d - timedelta(days=d.weekday())
        sun = mon + timedelta(days=6)
        if mon.month == sun.month:
            return f"{mon.day}–{sun.day} {_MESES_ES[mon.month]}"
        return f"{mon.day} {_MESES_ES[mon.month]}–{sun.day} {_MESES_ES[sun.month]}"
    except Exception:
        return (fecha_str or '')[:10]


def _iso_week_label(año: int, semana: int) -> str:
    """Same range label for an ISO week number (1–53)."""
    try:
        mon = date_cls.fromisocalendar(int(año), int(semana), 1)
        return _sem_label(mon.isoformat())
    except Exception:
        return f"Sem.{int(semana):02d}/{int(año)}"


def _week_to_month(año: int, semana: int) -> str:
    """Mes "YYYY-MM" que contiene el lunes de esa semana ISO -- ItemDevolución
    solo guarda año+semana, sin fecha exacta, así que convertir a mes es
    aproximado por naturaleza (una semana puede cruzar dos meses). Se cuenta
    entera en el mes de su lunes, mismo criterio en todos los reportes que
    hacen esta conversión (analytics_evolucion_mensual, _calc_tendencia_mensual),
    para que sean consistentes entre sí."""
    jan4 = date_cls(año, 1, 4)
    week1_mon = jan4 - timedelta(days=jan4.weekday())
    target = week1_mon + timedelta(weeks=semana - 1)
    return target.strftime("%Y-%m")


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── DB helper ─────────────────────────────────────────────────────────────────

def get_db() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise HTTPException(503, "Base de datos local no disponible")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA mmap_size = 134217728")   # 128 MB mmap — pages shared via OS file cache
    conn.execute("PRAGMA cache_size = -8000")       # 8 MB SQLite page cache per connection
    conn.execute("PRAGMA temp_store = MEMORY")      # temp B-trees in RAM, not disk
    return conn


def _access_first(sql: str, params: Sequence = ()) -> dict | None:
    rows = access_directo.ejecutar(sql, list(params))
    return rows[0] if rows else None


def _consultar_ids_access(sql: str, ids: Iterable[int] | Iterable[str]) -> list[dict]:
    ids = sorted(set(ids))
    result = []
    for i in range(0, len(ids), 200):
        lote = ids[i:i + 200]
        result.extend(access_directo.ejecutar(sql.format(ids=",".join("?" * len(lote))), lote))
    return result


def _cargar_responsables_access(conn: sqlite3.Connection) -> None:
    """Habilita los JOIN con asignaciones locales usando responsables de esta consulta."""
    if conn.execute("SELECT 1 FROM temp.sqlite_schema WHERE name='_v_responsables'").fetchone():
        return
    rows = access_directo.ejecutar("""
        SELECT códigoresponsable AS codigoresponsable,
               apellidoynombreresponsable AS apellidoynombre,
               nombre, apellido, códsector AS codsector, cargo, comentarios
        FROM Responsables
    """)
    columnas = ("codigoresponsable", "apellidoynombre", "nombre", "apellido", "codsector", "cargo", "comentarios")
    conn.execute("SAVEPOINT responsables_access")
    try:
        conn.execute("""CREATE TEMP TABLE _responsables_access (
            codigoresponsable INTEGER PRIMARY KEY, apellidoynombre TEXT,
            nombre TEXT, apellido TEXT, codsector INTEGER, cargo TEXT, comentarios TEXT
        )""")
        conn.executemany(
            "INSERT INTO temp._responsables_access VALUES (?,?,?,?,?,?,?)",
            (tuple(r[c] for c in columnas) for r in rows),
        )
        conn.execute(f"""CREATE TEMP VIEW _v_responsables AS
            SELECT {', '.join(columnas)} FROM temp._responsables_access
            UNION ALL
            SELECT {', '.join(columnas)} FROM main._responsables_extra
        """)
    except Exception:
        conn.execute("ROLLBACK TO responsables_access")
        raise
    finally:
        conn.execute("RELEASE responsables_access")


def _responsable_existe(conn: sqlite3.Connection, operario_id: int) -> bool:
    _cargar_responsables_access(conn)
    return conn.execute(
        "SELECT 1 FROM temp._v_responsables WHERE codigoresponsable=?", (operario_id,)
    ).fetchone() is not None


# Columnas FK/relación a excluir del raw display por tabla
_FK_COLS: dict[str, set] = {
    "Clientes":       {"códigoproveedor"},
    "Pedidos":        {"códigocliente"},
    "Remitos":        {"códigocliente"},
    "Modelos":        {"códigodueño", "tipomodelo", "idcajamoldeo"},
    "Fundiciones":    {"códrespinformematerial", "códvbinformematerial",
                       "códrespcargarech", "codtipocarga"},
    "NombreDePiezas": {"códcliente", "códdeagregados", "códmaterial", "códespesor"},
}

def _raw(table: str, pk_col: str, pk_val) -> dict:
    """Devuelve SELECT * excluyendo columnas FK de la tabla indicada. Access
    directo (Fase 1) -- las 6 tablas que usa esto (Clientes, NombreDePiezas,
    Pedidos, Remitos, Modelos, Fundiciones) son todas de Access; convertida
    aquí de una vez cubre los 6 call sites."""
    rows = access_directo.ejecutar(f"SELECT * FROM [{table}] WHERE [{pk_col}] = ?", [pk_val])
    if not rows:
        return {}
    d = dict(rows[0])
    for col in _FK_COLS.get(table, set()):
        d.pop(col, None)
    return d


def table_names_map(conn: sqlite3.Connection) -> dict[str, str]:
    """Devuelve {safe_name: display_name}."""
    try:
        rows = conn.execute("SELECT safe_name, display_name FROM _table_names").fetchall()
        return {r["safe_name"]: r["display_name"] for r in rows}
    except sqlite3.OperationalError:
        return {}


def list_user_tables(conn: sqlite3.Connection) -> list[str]:
    """Tablas propias visibles en el explorador."""
    registradas = table_names_map(conn)
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT GLOB '_*' AND name NOT GLOB 'sqlite_*' ORDER BY name"
    ).fetchall()
    # GNC conserva nombres de materiales propios que difieren de Access.
    return [r["name"] for r in rows if r["name"] not in registradas or r["name"] == "TiposMaterial"]


def _catalogo_explorador(conn: sqlite3.Connection) -> dict[str, str]:
    catalogo = {name: name for name in list_user_tables(conn)}
    catalogo.update((name, display) for name, display in table_names_map(conn).items() if not name.startswith("_"))
    return catalogo


# ── Auth helpers ──────────────────────────────────────────────────────────────

_SESSION_HOURS = 10

_ALL_SECCIONES = [
    "dashboard", "clientes", "analisis", "trabajos", "pedidos", "remitos",
    "piezas", "stock", "modelos", "fundiciones", "personal", "documentos",
    "presentacion", "proveedores", "sinterizado", "admin",
    # "documentos" (arriba) es ahora la pestaña fusionada: biblioteca de
    # procedimientos propios + RAC/RAP/RMC/IRC de Access + devoluciones
    # externas (antes 3 secciones separadas: 'procedimientos', 'documentos'
    # y 'devoluciones' -- fusión pedida explícitamente por el usuario, ver
    # _migrate_documentos_merge.py). 'procedimientos' y 'devoluciones' ya NO
    # son secciones válidas -- no reusar esos strings para nada nuevo.
    # "precios" no es una pagina -- es un permiso transversal que habilita ver
    # montos en $ (modo pesos de Pendiente de fundir/Tendencia, distribucion
    # de precio/kg, export a Excel) dentro de paginas que la persona ya puede
    # ver por otro lado. Vive en la misma tabla _permisos por simplicidad
    # (es solo un set de strings por usuario), pero el frontend lo muestra
    # aparte, no mezclado con las secciones reales.
    "precios",
    # Mismo criterio que "precios": no es una pagina, es el permiso para EDITAR
    # la curva de referencia del sinterizado (ver _require_sinterizado_curva).
    # Verla es parte de ver la pestaña Sinterizado (permiso 'sinterizado'); esto
    # es aparte porque cambiarla afecta lo que ve TODO el mundo de ahí en más
    # (es una sola curva compartida, no una por planilla).
    "sinterizado_curva",
    # Mismo criterio otra vez: permiso transversal para EDITAR cualquier
    # procedimiento (módulo general, ver _proc_chequear_ver / _require_procedimientos_editar
    # más abajo). VER un procedimiento no depende de este permiso -- cada
    # procedimiento guarda en 'seccion_ver' qué sección hace falta tener para
    # verlo (ej. 'sinterizado'), así que un usuario normal sigue viendo la
    # pestaña Procedimiento como siempre. Este permiso es para quien arma o
    # corrige el contenido, sea de la sección que sea.
    "procedimientos_editar",
    # Mismo criterio: permiso transversal para activar/desactivar que una
    # pieza (o todas las de un cliente) pida probeta de tracción. Antes esos
    # dos endpoints no pedían ni siquiera estar logueado -- pedido explícito
    # del usuario para que tengan su propia autorización, separada de poder
    # ver la ficha de la pieza o del cliente (eso sigue siendo 'piezas'/
    # 'clientes', como siempre).
    "probeta_editar",
]


def _hash_pwd(salt: str, password: str) -> str:
    return hashlib.sha256(f"{salt}{password}".encode()).hexdigest()

def _make_salt() -> str:
    return secrets.token_hex(16)

def _verify_pwd(password: str, salt: str, stored: str) -> bool:
    return _hash_pwd(salt, password) == stored


def _get_auth_user(authorization: Optional[str] = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "No autenticado")
    token = authorization.split(" ", 1)[1].strip()
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT u.legajo, u.nombre, u.is_admin "
            "FROM _sesiones s JOIN _usuarios u ON u.legajo = s.legajo "
            "WHERE s.token=? AND s.activa=1 AND s.expires_at>? AND u.activo=1",
            (token, datetime.now().isoformat())
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(401, "Sesión inválida o expirada")
    return {"legajo": row[0], "nombre": row[1], "is_admin": bool(row[2])}


def _require_admin(user: dict = Depends(_get_auth_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(403, "Se requiere rol administrador")
    return user


def _require_probeta_editar(user: dict = Depends(_get_auth_user)) -> dict:
    """Login + permiso 'probeta_editar' (el admin pasa siempre). Mismo
    criterio que 'sinterizado_curva'/'procedimientos_editar' (ver más abajo
    en _ALL_SECCIONES): autorización propia y transversal, separada de poder
    ver la ficha de la pieza o del cliente donde vive el botón. Definida acá
    arriba (y no junto a las otras dos) porque los endpoints que la usan
    están antes en el archivo -- un default de Depends() se resuelve al
    definirse la función, no al llamarla."""
    if user["is_admin"]:
        return user
    conn = sqlite3.connect(DB_PATH)
    try:
        ok = conn.execute(
            "SELECT 1 FROM _permisos WHERE legajo=? AND seccion='probeta_editar'", (user["legajo"],)
        ).fetchone()
    finally:
        conn.close()
    if not ok:
        raise HTTPException(403, "No tenés permiso para editar las alertas de calidad")
    return user


def _get_auth_user_optional(authorization: Optional[str] = Header(None)) -> Optional[dict]:
    """Como _get_auth_user, pero nunca lanza 401 -- devuelve None si no hay
    token o no es valido en vez de rechazar el request. La usan los mismos
    endpoints de dashboard/tendencia que llama el kiosko (frontend/kiosk.html),
    que es una pantalla publica y nunca manda Authorization -- si estos
    endpoints exigieran login a secas, el kiosko se quedaria sin datos
    enteros, no solo sin los campos en $. None se trata como "sin permiso de
    precios" en _tiene_precios, asi que el kiosko sigue viendo todo lo demas
    pero nunca $ (correcto: no hay forma de saber quien esta mirando una
    pantalla publica)."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT u.legajo, u.nombre, u.is_admin "
            "FROM _sesiones s JOIN _usuarios u ON u.legajo = s.legajo "
            "WHERE s.token=? AND s.activa=1 AND s.expires_at>? AND u.activo=1",
            (token, datetime.now().isoformat())
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {"legajo": row[0], "nombre": row[1], "is_admin": bool(row[2])}


def _tiene_precios(user: Optional[dict]) -> bool:
    """True si hay un usuario autenticado con el permiso transversal
    'precios' (o admin, que siempre lo tiene). None (sin token -- kiosko, o
    sesion invalida/vencida) da False."""
    if not user:
        return False
    if user.get("is_admin"):
        return True
    conn = sqlite3.connect(DB_PATH)
    try:
        return bool(conn.execute(
            "SELECT 1 FROM _permisos WHERE legajo=? AND seccion='precios'", (user["legajo"],)
        ).fetchone())
    finally:
        conn.close()


def _redactar_precios(obj):
    """Recorre dicts/listas anidadas in-place y pone en None cualquier campo
    cuyo nombre EMPIECE con 'pesos' o 'precio' -- la convencion de nombres
    que usa toda la app para montos en $ (pesos_pendientes, precio_efectivo,
    precio_unitario, etc.). No toca campos que solo contienen "precio" en
    otra posicion (ots_sin_precio, piezas_sin_precio son conteos, no montos)
    ni cambia la forma de la respuesta -- deja el resto de los datos (kg,
    piezas, ots) intacto. Se aplica a la respuesta de quien no tiene el
    permiso 'precios' (ver _tiene_precios), justo antes de devolverla."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                _redactar_precios(v)
            elif isinstance(k, str) and (k.startswith("pesos") or k.startswith("precio")):
                obj[k] = None
    elif isinstance(obj, list):
        for item in obj:
            _redactar_precios(item)
    return obj


# ── Tablas locales de la aplicación ─────────────────────────

def _seed_lookups():
    """Crea y semilla tablas de lookup que no existen en Access."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS TiposOperacionModelo (
            codigo      TEXT PRIMARY KEY,
            descripcion TEXT NOT NULL
        )
    """)
    ops = [
        ("E", "Entrada"),
        ("S", "Salida"),
        ("X", "Baja"),
        ("D", "Devolución"),
        ("C", "Creación"),
        ("R", "Reparación"),
        ("M", "Modificación"),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO TiposOperacionModelo (codigo, descripcion) VALUES (?, ?)", ops
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _piezas_config (
            pieza_id              INTEGER PRIMARY KEY,
            pide_probeta_traccion INTEGER NOT NULL DEFAULT 0,
            pide_dureza_lote      INTEGER NOT NULL DEFAULT 0
        )
    """)
    if "pide_dureza_lote" not in {r[1] for r in conn.execute("PRAGMA table_info(_piezas_config)")}:
        conn.execute("ALTER TABLE _piezas_config ADD COLUMN pide_dureza_lote INTEGER NOT NULL DEFAULT 0")
    # Analoga a _piezas_sin_peso (ver dashboard_pendiente_fundir_sin_peso) pero para
    # precio: registra desde cuando una pieza pendiente de fundir viene sin precio
    # resoluble (sin tarifa cargada en Precios, o con tarifa por kg pero sin peso).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _piezas_sin_precio (
            idpieza      INTEGER PRIMARY KEY,
            nombrepieza  TEXT,
            primera_vez  TEXT NOT NULL,
            ultima_vez   TEXT NOT NULL,
            ultima_ot_id INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _kiosk_config (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.execute(
        "INSERT OR IGNORE INTO _kiosk_config (key, value) VALUES ('config', ?)",
        ('{"interval":60,"enabled":["dash_vencidos","dash_proximos","dash_entregados","rechazos","evol_bar","evol_pct","evol_prod","ranking_rd","ranking_rep"]}',)
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _launcher_config (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    # launcher.py lee esta tabla directo con sqlite3 (corre antes de que este
    # servidor exista), asi que el toggle de Administracion pega en el proximo
    # arranque sin depender de la API.
    conn.execute(
        "INSERT OR IGNORE INTO _launcher_config (key, value) VALUES ('auto_update_enabled', '1')"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _usuarios (
            legajo        INTEGER PRIMARY KEY,
            nombre        TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            salt          TEXT NOT NULL,
            is_admin      INTEGER NOT NULL DEFAULT 0,
            activo        INTEGER NOT NULL DEFAULT 1,
            created_at    TEXT,
            updated_at    TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _permisos (
            legajo  INTEGER NOT NULL,
            seccion TEXT NOT NULL,
            PRIMARY KEY (legajo, seccion)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _sesiones (
            token      TEXT PRIMARY KEY,
            legajo     INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            activa     INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _personal_ext (
            access_id  INTEGER PRIMARY KEY,
            legajo     TEXT    NOT NULL DEFAULT '',
            apellido   TEXT    NOT NULL DEFAULT '',
            nombre     TEXT    NOT NULL DEFAULT '',
            sector     INTEGER          DEFAULT NULL
        )
    """)
    # Migración: agregar columna sector si la tabla ya existía sin ella
    existing_cols = [r[1] for r in conn.execute("PRAGMA table_info(_personal_ext)").fetchall()]
    if "sector" not in existing_cols:
        conn.execute("ALTER TABLE _personal_ext ADD COLUMN sector INTEGER DEFAULT NULL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _sectores (
            id     INTEGER PRIMARY KEY,
            nombre TEXT NOT NULL
        )
    """)
    for sid, snombre in [(1,"Producción"),(3,"Administración"),(6,"Laboratorio"),
                         (7,"Mantenimiento"),(97,"Desvinculado"),(99,"Dirección")]:
        conn.execute("INSERT OR IGNORE INTO _sectores (id, nombre) VALUES (?,?)", (sid, snombre))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _personal_ausentismo (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            access_id         INTEGER NOT NULL,
            fecha             TEXT NOT NULL,
            dias_laborables   INTEGER NOT NULL DEFAULT 0,
            enfermedad        REAL    NOT NULL DEFAULT 0,
            falta_con_aviso   REAL    NOT NULL DEFAULT 0,
            falta_sin_aviso   REAL    NOT NULL DEFAULT 0,
            accidente         REAL    NOT NULL DEFAULT 0,
            vacaciones        REAL    NOT NULL DEFAULT 0,
            llegada_tarde     INTEGER NOT NULL DEFAULT 0,
            retiro_anticipado INTEGER NOT NULL DEFAULT 0,
            UNIQUE(access_id, fecha)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _produccion_moldeo (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha             TEXT    NOT NULL,
            trabajo_id        INTEGER,
            pieza_id          INTEGER,
            operario_id       INTEGER NOT NULL,
            cantidad_cajas    INTEGER NOT NULL,
            creado_por_legajo INTEGER,
            creado_en         TEXT    NOT NULL
        )
    """)
    # Migracion: trabajo_id era NOT NULL: se rearma la tabla para permitir
    # moldeo "sin OT" (para stock) via pieza_id -- exactamente uno de los dos
    # esta seteado, nunca los dos ni ninguno (ver _moldeo_validar_body).
    _cols_moldeo = [r[1] for r in conn.execute("PRAGMA table_info(_produccion_moldeo)").fetchall()]
    if "pieza_id" not in _cols_moldeo:
        conn.execute("ALTER TABLE _produccion_moldeo RENAME TO _produccion_moldeo_old")
        conn.execute("""
            CREATE TABLE _produccion_moldeo (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha             TEXT    NOT NULL,
                trabajo_id        INTEGER,
                pieza_id          INTEGER,
                operario_id       INTEGER NOT NULL,
                cantidad_cajas    INTEGER NOT NULL,
                creado_por_legajo INTEGER,
                creado_en         TEXT    NOT NULL
            )
        """)
        conn.execute("""
            INSERT INTO _produccion_moldeo
                (id, fecha, trabajo_id, pieza_id, operario_id, cantidad_cajas, creado_por_legajo, creado_en)
            SELECT id, fecha, trabajo_id, NULL, operario_id, cantidad_cajas, creado_por_legajo, creado_en
            FROM _produccion_moldeo_old
        """)
        conn.execute("DROP TABLE _produccion_moldeo_old")
    # Cajas cerradas (cantidad_cajas, ya listas para fundir) vs sin cerrar --
    # estadistica propia y paralela, NO se suma a cantidad_cajas ni entra en
    # kg/$/productividad (eso sigue siendo solo lo cerrado): sirve para poder
    # justificar el dia de un operario aunque no haya cerrado cajas (ej. quedo
    # haciendo noyos porque otro faltador).
    _cols_moldeo = [r[1] for r in conn.execute("PRAGMA table_info(_produccion_moldeo)").fetchall()]
    if "cajas_sin_cerrar" not in _cols_moldeo:
        conn.execute("ALTER TABLE _produccion_moldeo ADD COLUMN cajas_sin_cerrar INTEGER NOT NULL DEFAULT 0")
    if "cantidad_noyos" not in _cols_moldeo:
        conn.execute("ALTER TABLE _produccion_moldeo ADD COLUMN cantidad_noyos INTEGER NOT NULL DEFAULT 0")
    # Descripcion libre para una carga "sin OT" de pedido informal (sin
    # trabajo_id ni pieza formal detras) -- lo unico que le da trazabilidad a
    # ese trabajo despues, ya que no hay ninguna OT ni pedido real para
    # rastrearlo. Nunca obligatoria (el supervisor puede no tener nada mas
    # que anotar), y se guarda igual para una carga CON OT por si alguna vez
    # hace falta una aclaracion puntual, aunque el frontend hoy solo la
    # ofrece en el modo sin OT.
    if "nota" not in _cols_moldeo:
        conn.execute("ALTER TABLE _produccion_moldeo ADD COLUMN nota TEXT")
    # Cajas compartidas: varias OT distintas moldeadas en la misma caja física
    # (piezas chicas, aprovechan el molde juntas). grupo_id enlaza la carga a
    # _moldeo_grupo/_moldeo_grupo_ot (mas abajo); cantidad_piezas es la unidad
    # para ESTAS filas en vez de cantidad_cajas (que queda en 0) -- ver
    # _cargar_datos_productividad, que multiplica por una u otra segun corresponda, y
    # _moldeo_validar_body, que exige cantidad_piezas > 0 solo cuando hay
    # grupo_id. NULL en cargas normales, no cambia nada de lo que ya habia.
    if "grupo_id" not in _cols_moldeo:
        conn.execute("ALTER TABLE _produccion_moldeo ADD COLUMN grupo_id INTEGER")
    if "cantidad_piezas" not in _cols_moldeo:
        conn.execute("ALTER TABLE _produccion_moldeo ADD COLUMN cantidad_piezas INTEGER")
    # conjunto_datos: foto (JSON) de como estaba el conjunto -- que OT lo
    # formaban, con que pieza/cliente, y quienes eran sus ayudantes/
    # responsables -- en el momento de guardar esa carga (ver
    # _moldeo_conjunto_snapshot). Fija: romper el conjunto, reemplazar una
    # de sus OT o cambiar su roster despues no la altera. NULL en cargas
    # normales (sin grupo_id).
    if "conjunto_datos" not in _cols_moldeo:
        conn.execute("ALTER TABLE _produccion_moldeo ADD COLUMN conjunto_datos TEXT")
    # _moldeo_grupo/_moldeo_grupo_ot: la "plantilla" de un conjunto de caja
    # compartida -- que OT lo forman, no cuanto se cargo cada dia (eso sigue
    # en _produccion_moldeo, arriba). _moldeo_grupo_ot.trabajo_id guarda la OT
    # ACTUAL de cada miembro (no la original): si esa OT se reemplaza
    # (Trabajos.origen/reemplazogenerado), se actualiza in place la primera
    # vez que se lee el grupo -- ver _moldeo_grupo_ot_actual, mismo
    # criterio "materializar al leer" que _moldeo_heredar_responsables_si_corresponde
    # usa para responsables heredados por cadena de origen.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _moldeo_grupo (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            creado_por_legajo INTEGER,
            creado_en         TEXT    NOT NULL,
            activo            INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _moldeo_grupo_ot (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            grupo_id   INTEGER NOT NULL,
            trabajo_id INTEGER NOT NULL
        )
    """)
    # Quien quedo asignado a una OT -- se escribe UNICAMENTE desde
    # put_trabajo_asignar_operario (elegir el combo alcanza, sin necesidad de
    # ninguna carga guardada). Es un reemplazo provisorio de
    # Trabajos.códigoresponsable1 mientras ese campo (que llena Access recien
    # al fundir) este vacio -- ver get_trabajo_detail y get_trabajos.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _trabajo_operario_asignado (
            trabajo_id  INTEGER PRIMARY KEY,
            operario_id INTEGER NOT NULL,
            asignado_en TEXT    NOT NULL
        )
    """)
    # Responsables de moldeo -- de "un solo asignado por OT" (arriba) a un
    # conjunto: una caja puede necesitar mas de una persona moldeandola, misma
    # mecanica N a N que _trabajo_ayudante (mas abajo). A diferencia de
    # ayudante, estos SI cuentan para productividad -- cada uno carga su
    # propia cantidad de cajas ese dia. _produccion_moldeo ya soporta varias
    # filas por trabajo_id+fecha con operario_id distinto (nunca tuvo una
    # restriccion UNIQUE que lo impida); antes de esto la UI solo usaba una.
    # _trabajo_operario_asignado (arriba) queda sin usar desde el frontend
    # pero no se borra -- no vale la pena el riesgo de tocar una tabla en
    # produccion por una que ya no se escribe.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _responsables_extra (
            codigoresponsable   INTEGER PRIMARY KEY,
            apellidoynombre     TEXT NOT NULL DEFAULT '',
            nombre              TEXT NOT NULL DEFAULT '',
            apellido            TEXT NOT NULL DEFAULT '',
            codsector           INTEGER NOT NULL DEFAULT 0,
            cargo               TEXT NOT NULL DEFAULT '',
            comentarios         TEXT NOT NULL DEFAULT ''
        )
    """)
    # INSERT OR IGNORE: si ya existe no sobreescribe
    conn.execute("""
        INSERT OR IGNORE INTO _responsables_extra
            (codigoresponsable, apellidoynombre, nombre, apellido, codsector)
        VALUES (9001, 'Giordano Agustin', 'Agustin', 'Giordano', 1)
    """)
    _existia_resp_moldeo = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_trabajo_responsable_moldeo'"
    ).fetchone()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _trabajo_responsable_moldeo (
            trabajo_id  INTEGER NOT NULL,
            operario_id INTEGER NOT NULL,
            asignado_en TEXT    NOT NULL,
            PRIMARY KEY (trabajo_id, operario_id)
        )
    """)
    if not _existia_resp_moldeo:
        # Migracion unica: se materializa el responsable "efectivo" (directo o
        # heredado por la cadena de origen, ver _moldeo_heredar_por_origen)
        # de cada OT activa como su primer responsable de moldeo, para no
        # perder de un dia para el otro lo que ya estaba asignado. De aca en
        # mas la herencia por cadena de origen la maneja
        # _moldeo_heredar_responsables_si_corresponde (mas abajo), que corre
        # en cada lectura -- una OT reemplazo nueva la recibe sola la primera
        # vez que se abre Cargar moldeo despues de que Access la genere, no
        # hace falta otra migracion para las que vengan.
        # _moldeo_heredar_por_origen espera filas estilo Row (accede por
        # nombre de columna) -- esta conexion es la de sqlite3.connect() de
        # mas arriba, sin row_factory, asi que se le pone uno solo durante
        # esta migracion y se restaura, para no romper el resto de la
        # funcion (que sigue accediendo filas por indice numerico).
        _row_factory_previo = conn.row_factory
        conn.row_factory = sqlite3.Row
        _ahora_migracion = datetime.now().isoformat()
        for t in access_directo.ejecutar(
            "SELECT iditemtrabajo, origen FROM Trabajos WHERE estadotrabajo IN ('P','I')"
        ):
            directo = conn.execute(
                "SELECT operario_id FROM _trabajo_operario_asignado WHERE trabajo_id=?", (t["iditemtrabajo"],)
            ).fetchone()
            operario_id = directo["operario_id"] if directo else None
            if operario_id is None and t["origen"]:
                heredado = _moldeo_asignacion_heredada_batch_access(conn, {t["iditemtrabajo"]: t["origen"]}).get(t["iditemtrabajo"])
                if heredado:
                    operario_id = heredado["operario_id"]
            if operario_id is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO _trabajo_responsable_moldeo (trabajo_id, operario_id, asignado_en) VALUES (?,?,?)",
                    (t["iditemtrabajo"], operario_id, _ahora_migracion)
                )
        conn.row_factory = _row_factory_previo
    # Responsable de noyos -- rol separado del responsable de moldeo (arriba).
    # _trabajo_responsable_noyos (singular, PK simple) es la tabla vieja,
    # queda sin usar desde el frontend pero no se borra (mismo criterio que
    # _trabajo_operario_asignado). _trabajo_responsables_noyos (plural, mas
    # abajo) es el reemplazo N a N, mismo sistema que responsable de moldeo.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _trabajo_responsable_noyos (
            trabajo_id  INTEGER PRIMARY KEY,
            operario_id INTEGER NOT NULL,
            asignado_en TEXT    NOT NULL
        )
    """)
    _existia_resp_noyos = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_trabajo_responsables_noyos'"
    ).fetchone()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _trabajo_responsables_noyos (
            trabajo_id  INTEGER NOT NULL,
            operario_id INTEGER NOT NULL,
            asignado_en TEXT    NOT NULL,
            PRIMARY KEY (trabajo_id, operario_id)
        )
    """)
    if not _existia_resp_noyos:
        # Misma migracion unica que responsable de moldeo (arriba), fuente
        # _trabajo_responsable_noyos en vez de _trabajo_operario_asignado.
        _row_factory_previo = conn.row_factory
        conn.row_factory = sqlite3.Row
        _ahora_migracion_noyos = datetime.now().isoformat()
        for t in access_directo.ejecutar(
            "SELECT iditemtrabajo, origen FROM Trabajos WHERE estadotrabajo IN ('P','I')"
        ):
            directo = conn.execute(
                "SELECT operario_id FROM _trabajo_responsable_noyos WHERE trabajo_id=?", (t["iditemtrabajo"],)
            ).fetchone()
            operario_id = directo["operario_id"] if directo else None
            if operario_id is None and t["origen"]:
                heredado = _moldeo_asignacion_heredada_batch_access(
                    conn, {t["iditemtrabajo"]: t["origen"]}, tabla="_trabajo_responsable_noyos",
                ).get(t["iditemtrabajo"])
                if heredado:
                    operario_id = heredado["operario_id"]
            if operario_id is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO _trabajo_responsables_noyos (trabajo_id, operario_id, asignado_en) VALUES (?,?,?)",
                    (t["iditemtrabajo"], operario_id, _ahora_migracion_noyos)
                )
        conn.row_factory = _row_factory_previo
    # Ayudantes de una OT -- fijos por OT como los responsables de arriba, pero
    # N a N (una OT puede tener varios, ver POST/DELETE /api/trabajos/{id}/ayudantes).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _trabajo_ayudante (
            trabajo_id  INTEGER NOT NULL,
            operario_id INTEGER NOT NULL,
            asignado_en TEXT    NOT NULL,
            PRIMARY KEY (trabajo_id, operario_id)
        )
    """)
    # Parche local para OT que quedaron trabadas en Programado en Access (un
    # problema de datos que solo se arregla ahi) -- las saca de Cargar moldeo
    # Y de Pendiente de fundir (compartido entre las dos pantallas), sin tocar
    # el resto de la app, que sigue viendo la OT tal cual esta.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _trabajo_oculto (
            trabajo_id        INTEGER PRIMARY KEY,
            oculto_por_legajo INTEGER,
            oculto_en         TEXT    NOT NULL
        )
    """)
    # estado_al_ocultar: el estadotrabajo que tenia la OT en el momento de
    # ocultarla. Si alguien la corrige en Access y ese estado cambia, ya no
    # aplica el motivo por el que se oculto -- se saca sola (ver
    # _trabajo_oculto_purgar_cambiados) en vez de quedar oculta para siempre
    # esperando que alguien la restaure a mano. NULL en filas viejas
    # (ocultadas antes de que existiera esta columna): sin un estado de
    # referencia no hay con que comparar, asi que esas siguen ocultas hasta
    # una restauracion manual, como antes.
    _cols_oculto = [r[1] for r in conn.execute("PRAGMA table_info(_trabajo_oculto)").fetchall()]
    if "estado_al_ocultar" not in _cols_oculto:
        conn.execute("ALTER TABLE _trabajo_oculto ADD COLUMN estado_al_ocultar TEXT")
    # Mismo criterio que _trabajo_oculto, generalizado a cualquier dato
    # "subido por un usuario" (fotos de Modelo/Pieza, peso real de Pieza):
    # "Eliminar" de alguien sin permiso de administrador no borra el dato --
    # lo oculta y deja registro de quién y cuándo, así un error de un
    # operario se puede restaurar (pedido explícito: solo un admin borra de
    # verdad). tipo+clave identifican el dato ('modelo'+código, 'pieza'+
    # pieza_id, 'pieza_peso'+pieza_id); UNIQUE porque solo puede haber un
    # registro de ocultamiento vigente por dato.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _dato_oculto (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo              TEXT    NOT NULL,
            clave             INTEGER NOT NULL,
            oculta_por_legajo INTEGER,
            oculta_en         TEXT    NOT NULL,
            UNIQUE(tipo, clave)
        )
    """)
    # Peso real medido de una pieza terminada (distinto de
    # NombreDePiezas.pesoestablecido, que es el peso teórico que ya traía
    # Access) -- se carga al subir la foto de pieza terminada si todavía no
    # tiene valor.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _pieza_peso_real (
            pieza_id         INTEGER PRIMARY KEY,
            peso_kg          REAL    NOT NULL,
            cargado_por_legajo INTEGER,
            cargado_en       TEXT    NOT NULL
        )
    """)
    # Admin por defecto si no hay usuarios
    if conn.execute("SELECT COUNT(*) FROM _usuarios").fetchone()[0] == 0:
        salt = _make_salt()
        conn.execute(
            "INSERT INTO _usuarios (legajo, nombre, password_hash, salt, is_admin, activo, created_at) "
            "VALUES (?, ?, ?, ?, 1, 1, ?)",
            (0, "Administrador", _hash_pwd(salt, "admin123"), salt, datetime.now().isoformat())
        )
        for sec in _ALL_SECCIONES:
            conn.execute("INSERT OR IGNORE INTO _permisos (legajo, seccion) VALUES (0, ?)", (sec,))
    # Nombres de material para las consultas sobre las tablas locales.
    _tipos_material_fixes = [
        ("1",  "Común Finos"),
        ("3",  "Común"),
        ("5",  "Gris"),
        ("8",  "Nodular"),
        ("12", "Perlítico"),
    ]
    try:
        for cod, nombre in _tipos_material_fixes:
            conn.execute(
                "UPDATE TiposMaterial SET sobrenombrematerial = ? WHERE códmaterial = ?",
                (nombre, cod)
            )
    except Exception:
        pass  # TiposMaterial puede no existir en installs frescas

    # ── Módulo Proveedores ISO 9001 ────────────────────────────────────────────
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _prov_grupos (
            id     TEXT PRIMARY KEY,
            nombre TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _prov_unidades (
            id          TEXT PRIMARY KEY,
            descripcion TEXT NOT NULL DEFAULT ''
        )
    """)
    for uid, udesc in [("Kg","Kilogramo"),("Tn","Tonelada"),("Un","Unidad"),("L","Litro")]:
        conn.execute("INSERT OR IGNORE INTO _prov_unidades (id, descripcion) VALUES (?,?)", (uid, udesc))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _prov_proveedores (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre         TEXT NOT NULL,
            rubros         TEXT DEFAULT '',
            grupos         TEXT DEFAULT '',
            nivel          TEXT DEFAULT 'sin datos en el ultimo año',
            valoracion     TEXT DEFAULT '#DIV/0!',
            cant_recibida  TEXT DEFAULT '0',
            cant_observada TEXT DEFAULT '0',
            cant_prueba    TEXT DEFAULT '0',
            vencimiento    TEXT DEFAULT '-',
            observaciones  TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _prov_productos (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre           TEXT NOT NULL,
            descripcion      TEXT DEFAULT '',
            rubro            TEXT DEFAULT '',
            grupo            TEXT DEFAULT '',
            proveedor_id     INTEGER REFERENCES _prov_proveedores(id),
            proveedor_nombre TEXT DEFAULT '',
            cantidad_ref     TEXT DEFAULT '',
            etp              TEXT DEFAULT '',
            critico          INTEGER DEFAULT 0,
            unidad           TEXT DEFAULT 'Kg'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _prov_etp (
            codigo    TEXT PRIMARY KEY,
            producto  TEXT DEFAULT '',
            revision  TEXT DEFAULT '',
            estado    TEXT DEFAULT 'Vigente',
            detalle   TEXT DEFAULT '',
            pdf_path  TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _prov_psp (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            producto        TEXT NOT NULL,
            proveedor       TEXT NOT NULL,
            grupo           TEXT DEFAULT '',
            etp             TEXT DEFAULT '',
            fecha           TEXT NOT NULL,
            cant_recibida   REAL NOT NULL DEFAULT 0,
            unidad          TEXT DEFAULT 'Kg',
            cant_observada  TEXT DEFAULT '-',
            motivo          TEXT DEFAULT '-',
            tiene_remito    INTEGER DEFAULT 1,
            control_visual  INTEGER DEFAULT 1,
            tiene_informe   INTEGER DEFAULT 0,
            partida         TEXT DEFAULT '',
            remito          TEXT DEFAULT '',
            observaciones   TEXT DEFAULT '',
            archivo_informe TEXT DEFAULT '',
            created_at      TEXT
        )
    """)
    migrar_informes(conn)
    # Índice de Precios al Consumidor Nacional (INDEC, base dic-2016) -- para
    # el checkbox "ajustar por inflación" de Última actividad (Dashboard).
    # Un valor por mes ("YYYY-MM-01" -> índice); se sincroniza on-demand
    # desde la API pública de datos.gob.ar (ver _sync_ipc_indec), nunca a
    # mano -- confirmado con el usuario, quiere el dato de una fuente oficial
    # (BCRA/INDEC) y no un % fijo inventado.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _ipc_indec (
            fecha           TEXT PRIMARY KEY,
            indice          REAL NOT NULL,
            sincronizado_en TEXT NOT NULL
        )
    """)
    # Kg que produce el horno hoy (ver get_horno_kg): un registro por cada vez
    # que alguien lo guarda -- quien, cuando y cuanto -- en vez de pisar un unico
    # valor; el vigente es el ultimo.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _horno_kg (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            kg                  REAL    NOT NULL,
            cambiado_por_legajo INTEGER,
            cambiado_por_nombre TEXT,
            fecha               TEXT    NOT NULL,
            cambiado_en         TEXT    NOT NULL
        )
    """)
    # Mismo patrón que _horno_kg (historial append-only, el vigente es el
    # último) para la capacidad semanal de fundición que usa el "plan
    # semanal" del calendario de Pendiente de fundir (ver get_dias_fundicion_semana).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _dias_fundicion_semana (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            dias                REAL    NOT NULL,
            cambiado_por_legajo INTEGER,
            cambiado_por_nombre TEXT,
            fecha               TEXT    NOT NULL,
            cambiado_en         TEXT    NOT NULL
        )
    """)
    # Feriados de Argentina, cacheados desde api.argentinadatos.com (pública,
    # sin API key -- ver _feriados_asegurar_año). tipo: inamovible/trasladable
    # (feriado real) o puente (día no laborable "turístico" decretado -- NO es
    # cualquier día atrapado entre un feriado y un fin de semana, el gobierno
    # decreta puntualmente cuáles; por eso se toma de la API y no se calcula
    # con una regla propia).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _feriados_ar (
            fecha          TEXT PRIMARY KEY,
            tipo           TEXT NOT NULL,
            nombre         TEXT,
            actualizado_en TEXT NOT NULL
        )
    """)
    # Sinterizado de horno de induccion (PG 851.06): una fila por cada vez que se
    # desarma un crisol y se arma/sinteriza uno nuevo, con los datos de la planilla
    # PCS-PG851.06-A3 (Hoja 1 desarme + Hoja 2 armado). Lo que es lista de renglones
    # o estado de un dibujo va en JSON (lecturas de temperatura, marcas del
    # grafico, pasos del procedimiento); lo que se consulta/agrega para el
    # indicador va en columnas propias.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _sinterizado (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            estado                  TEXT    NOT NULL DEFAULT 'en_curso',
            desarme_fecha           TEXT,
            coladas                 INTEGER,
            diametro_final          REAL,
            altura                  REAL,
            altura_conicidad        REAL,
            aspecto                 TEXT,
            espesor_min             REAL,
            filtraciones            TEXT,
            manta_oscura            TEXT,
            foto                    TEXT,
            foto_archivo            TEXT,
            polvo                   TEXT,
            polvo_mm                REAL,
            armado_fecha            TEXT,
            formaleta_medidas       TEXT,
            formaleta_medidas_ok    INTEGER NOT NULL DEFAULT 0,
            formaleta_rebabado      TEXT,
            formaleta_rebabado_ok   INTEGER NOT NULL DEFAULT 0,
            centrado_reviso         TEXT,
            centrado_vb_fusion      TEXT,
            centrado_vb_produccion  TEXT,
            paredes_vb_produccion   TEXT,
            observaciones           TEXT,
            lecturas                TEXT,
            marcas                  TEXT,
            pasos                   TEXT,
            bolsas                  TEXT,
            creado_por_legajo       INTEGER,
            creado_por_nombre       TEXT,
            creado_en               TEXT    NOT NULL,
            modificado_por_legajo   INTEGER,
            modificado_por_nombre   TEXT,
            modificado_en           TEXT    NOT NULL,
            finalizado_por_nombre   TEXT,
            finalizado_en           TEXT
        )
    """)
    # Altura del crisol, altura de la conicidad y bolsas se agregaron despues de
    # crear la tabla: en una base que ya la tenia se suman por ALTER. piso_*/
    # paredes_* (producto/bolsas/fecha_fab de un solo renglón) se reemplazaron
    # por "bolsas" (JSON, varias por sección -- piso/pared/corona, con
    # producto+lote de trazabilidad); en una base vieja quedan como columnas
    # sueltas sin usar, no vale la pena migrarlas a mano.
    _cols_sinter = {r[1] for r in conn.execute("PRAGMA table_info(_sinterizado)").fetchall()}
    for _col, _tipo in (("altura", "REAL"), ("altura_conicidad", "REAL"), ("bolsas", "TEXT"), ("antena_orificio_ok", "INTEGER DEFAULT 0")):
        if _col not in _cols_sinter:
            conn.execute(f"ALTER TABLE _sinterizado ADD COLUMN {_col} {_tipo}")
    # Curva de referencia del sinterizado (paso 7): UNA sola, compartida por
    # todas las planillas -- no por colada, sino por el procedimiento en sí, así
    # que no va como columna de _sinterizado sino en su propia tabla, con el
    # mismo patrón de historial append-only que _horno_kg (cada guardado es una
    # fila nueva, la vigente es la última -- ver _sinter_curva_ref_actual).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _sinter_curva_ref (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            puntos              TEXT    NOT NULL,
            cambiado_por_legajo INTEGER,
            cambiado_por_nombre TEXT,
            cambiado_en         TEXT    NOT NULL
        )
    """)
    # Rango (°C) de la banda de tolerancia alrededor de la curva: se agregó
    # después de crear la tabla, así que en una base que ya la tenía se suma
    # por ALTER (mismo patrón que altura/bolsas en _sinterizado más arriba).
    _cols_curva = {r[1] for r in conn.execute("PRAGMA table_info(_sinter_curva_ref)").fetchall()}
    if "rango" not in _cols_curva:
        conn.execute("ALTER TABLE _sinter_curva_ref ADD COLUMN rango REAL")
    # Procedimientos (módulo general, no solo Sinterizado): contenido editable
    # tipo blog, por bloques (JSON {blocks:[{type,data},...]}, mismo espíritu
    # que lecturas/marcas/pasos de _sinterizado). 'codigo' es la clave estable
    # que usa cada módulo consumidor (ej. 'sinterizado_pg85106') -- nunca el id,
    # que es un detalle interno. 'seccion_ver' es la sección (_ALL_SECCIONES)
    # que hace falta tener para VER este procedimiento en particular; separado
    # del permiso 'procedimientos_editar' (transversal, de arriba), que es para
    # EDITAR cualquiera. 'modificado_en' es el mismo optimistic lock de
    # _sinterizado -- el contenido se pisa con UPDATE en cada autoguardado, NO
    # un historial append-only (eso generaría cientos de filas casi idénticas
    # por sesión de edición); el historial real vive aparte, en
    # _procedimientos_versiones, con checkpoints gruesos (ver _proc_version_crear).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _procedimientos (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo                TEXT    NOT NULL UNIQUE,
            titulo                TEXT    NOT NULL,
            seccion_ver           TEXT,
            metadatos             TEXT,
            contenido             TEXT    NOT NULL,
            estado                TEXT    NOT NULL DEFAULT 'activo',
            creado_por_legajo     INTEGER,
            creado_por_nombre     TEXT,
            creado_en             TEXT    NOT NULL,
            modificado_por_legajo INTEGER,
            modificado_por_nombre TEXT,
            modificado_en         TEXT    NOT NULL
        )
    """)
    # Control de versiones con aprobación (pedido explícito del usuario):
    # tocar "Modificar" arranca un borrador (borrador_estado='editando') que
    # convive con el contenido PUBLICADO (contenido/titulo de arriba, que no
    # se toca mientras se edita el borrador) -- autoguardado propio, mismo
    # patrón de optimistic lock que el resto (borrador_modificado_en). Al
    # "Guardar" pasa a 'pendiente_aprobacion' con un motivo obligatorio (qué
    # se cambió). Aprobarlo archiva el contenido VIEJO en
    # _procedimientos_versiones (motivo='reemplazo') y lo reemplaza por el
    # del borrador, subiendo 'revision' +1; rechazarlo lo devuelve a
    # 'editando' (con borrador_motivo_rechazo) para que el autor corrija y
    # reenvíe. Aprobar/rechazar exige 'procedimientos_editar' Y no ser el
    # propio autor del borrador (ver post_procedimiento_borrador_aprobar) --
    # es un control de 4 ojos, se aplica incluso a un admin: si de verdad
    # hace falta que la misma persona redacte y apruebe, que se lo pida a
    # otro editor, no hay bypass para esto. Solo puede haber UN borrador a
    # la vez por procedimiento, evita que dos ediciones en paralelo se
    # pisen entre sí.
    _cols_proc = {r[1] for r in conn.execute("PRAGMA table_info(_procedimientos)").fetchall()}
    for _col, _tipo in (
        ("revision", "INTEGER NOT NULL DEFAULT 0"),
        ("borrador_estado", "TEXT"),
        ("borrador_titulo", "TEXT"),
        ("borrador_contenido", "TEXT"),
        ("borrador_motivo", "TEXT"),
        ("borrador_motivo_rechazo", "TEXT"),
        ("borrador_por_legajo", "INTEGER"),
        ("borrador_por_nombre", "TEXT"),
        ("borrador_creado_en", "TEXT"),
        ("borrador_enviado_en", "TEXT"),
        ("borrador_modificado_en", "TEXT"),
        ("tipo_id", "INTEGER"),
    ):
        if _col not in _cols_proc:
            conn.execute(f"ALTER TABLE _procedimientos ADD COLUMN {_col} {_tipo}")
    # Catálogo de tipos de documento (pedido explícito: "PE"/"PG" como
    # ejemplo, pero cargable a mano -- su propio crear/modificar/eliminar,
    # ver /api/procedimientos/tipos más abajo). NULLABLE en _procedimientos
    # (tipo_id arriba): un documento viejo, o uno nuevo todavía sin
    # clasificar, no tiene por qué tener uno. Eliminar un tipo que algún
    # documento ya tiene asignado se bloquea (confirmado con el usuario) --
    # ver delete_procedimiento_tipo.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _procedimientos_tipos (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            sigla                 TEXT    NOT NULL UNIQUE,
            nombre                TEXT    NOT NULL,
            creado_por_legajo     INTEGER,
            creado_por_nombre     TEXT,
            creado_en             TEXT    NOT NULL,
            modificado_por_legajo INTEGER,
            modificado_por_nombre TEXT,
            modificado_en         TEXT    NOT NULL
        )
    """)
    for _sigla, _nombre in (("PE", "Procedimiento Específico"), ("PG", "Procedimiento General")):
        conn.execute(
            "INSERT OR IGNORE INTO _procedimientos_tipos (sigla, nombre, creado_por_legajo, creado_por_nombre, creado_en, "
            "modificado_por_legajo, modificado_por_nombre, modificado_en) VALUES (?,?,0,'Sistema',?,0,'Sistema',?)",
            (_sigla, _nombre, datetime.now().isoformat(), datetime.now().isoformat())
        )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _procedimientos_versiones (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            procedimiento_id    INTEGER NOT NULL,
            titulo              TEXT,
            contenido           TEXT    NOT NULL,
            metadatos           TEXT,
            motivo              TEXT    NOT NULL,
            nota                TEXT,
            creado_por_legajo   INTEGER,
            creado_por_nombre   TEXT,
            creado_en           TEXT    NOT NULL
        )
    """)
    # Migración única del PG 851.06 (hoy texto estático en sinterizado.js,
    # _SN_PASOS/_SN_ANEXOS/el <dl> de _snRenderProcedimiento) a un procedimiento
    # real editable. INSERT OR IGNORE por 'codigo' -- si ya existe (alguien ya
    # lo editó, o esto corrió antes), no lo pisa nunca.
    _proc_pg85106 = {
        "blocks": [
            {"type": "ficha", "data": {"filas": [
                ["Revisión", "Rev. 05 · 18/12/2023"], ["Revisó", "Leandro Romero"], ["Aprobó", "Carlos Romero"],
                ["Objetivo", "Desarmar el crisol existente y poner en marcha un crisol nuevo."],
                ["Alcance", "Todos los sinterizados de hornos de inducción."],
                ["Responsables", "Responsable de Producción · Responsable de Fusión · Ayudante de Fusión"],
                ["Registro", "Planilla PCS-PG851.06-A3 (es lo que se completa en cada sinterizado de esta pestaña)"],
                ["Indicador", "Seguimiento de cantidad y frecuencia de preparación de horno nuevo (pestaña Indicador)"],
            ]}},
            {"type": "pasos", "data": {"pasos": [
                {"titulo": "Desarme del horno", "detalles": [
                    "Desarmar el crisol existente.",
                    "Completar la Hoja 1 (Desarme) de la planilla: aspecto general, espesor mínimo, filtraciones, estado de la manta y polvo refractario."]},
                {"titulo": "Revoque de la bobina", "detalles": [
                    "Parcial o total, según el estado de la bobina.", "Si es total, colocar aros para dar la conicidad.",
                    "Aplicar el enduido.", "Dejar secar."]},
                {"titulo": "Colocación de la manta cerámica", "detalles": [
                    "3 trozos de manta cerámica de 1,3 m cada uno.", "Solapados entre sí de 30 a 40 cm."]},
                {"titulo": "Colocación de antena y construcción del piso", "detalles": [
                    "Antena preparada según el Anexo, con aislación eléctrica de la base.",
                    "Picado del piso: primero 2 bolsas (≈ 50 kg), luego 1,5 bolsas, hasta completar 5 bolsas en total.",
                    "Compactar con tridente y vibrador."],
                    "nota": "El piso tiene que quedar de ≈ 18 cm. La cantidad de bolsas depende del diámetro inferior del horno sin refractario."},
                {"titulo": "Posicionamiento de la formaleta", "detalles": [
                    "Formaleta centrada y contrapesada, sin óxidos.", "Verificar la soldadura de la costura.",
                    "Completar en la Hoja 2 el control y la colocación de la formaleta."],
                    "nota": "Modificar la altura de la formaleta según el espesor del piso."},
                {"titulo": "Construcción de las paredes", "detalles": [
                    "Una bolsa (25 kg) por vuelta.", "4 vueltas con tridente y 3 con vibrador.",
                    "Pasar el tridente entre capas hasta llegar al nivel.",
                    "A la altura de la piquera, terminar con refractario de fragua a baja temperatura."]},
                {"titulo": "Sinterizado", "detalles": [
                    "Cargar hasta ¼ del crisol y colocar el canasto guiador de llama.",
                    "Completar la carga y encender el quemador.", "Calentar según la curva del fabricante.",
                    "Llegar a 1580 °C y mantener 60 minutos (registrarlo abajo).",
                    "El quemador se usa solo por motivos energéticos; respetar los tiempos de mantenimiento."]},
            ]}},
            {"type": "anexo", "data": {"nombre": "Antena", "filas": [
                ["Material", "Alambre Resistohm 140 % · 2,5 mm · K"],
                ["Tramo 1", "250 + 95 + 250 = 595 mm"], ["Tramo 2", "Tramo 1 + 105 = 700 mm"],
                ["Tramo 3", "Tramo 2 + 105 = 805 mm"], ["Tramo 4", "Tramo 3 + 105 = 910 mm"],
                ["Patas", "250 mm"], ["Ancho", "405 mm"], ["Extremos", "Rulo para tornillo de 3/4\""],
            ]}},
            {"type": "anexo", "data": {"nombre": "Formaleta", "filas": [
                ["Material", "Chapa de hierro de 0,635 mm"], ["Diámetro superior", "Ø 500 mm"],
                ["Diámetro inferior", "Ø 400 mm"], ["Altura total", "1050 mm"], ["Parte cónica", "250 mm"],
            ]}},
        ]
    }
    conn.execute(
        "INSERT OR IGNORE INTO _procedimientos (codigo, titulo, seccion_ver, contenido, creado_por_legajo, creado_por_nombre, creado_en, modificado_por_legajo, modificado_por_nombre, modificado_en) "
        "VALUES ('sinterizado_pg85106', 'PG 851.06 · Preparación y Sinterizado de Horno Inducción', 'sinterizado', ?, 0, 'Sistema', ?, 0, 'Sistema', ?)",
        (json.dumps(_proc_pg85106, ensure_ascii=False), datetime.now().isoformat(), datetime.now().isoformat())
    )
    # Arreglo único: el INSERT OR IGNORE de arriba ya corrió una vez en esta
    # base ANTES de que existiera el tipo de bloque 'anexo' (cuando los dos
    # anexos todavía eran bloques 'ficha' con titulo "Anexo · X"), así que no
    # lo vuelve a tocar. Convierte esos bloques viejos a 'anexo' con 'nombre'
    # (la palabra clave) -- idempotente: una vez convertidos, no encuentra
    # nada que convertir la próxima vez que esto corra.
    for _r in conn.execute("SELECT id, contenido FROM _procedimientos").fetchall():
        _cont = json.loads(_r[1] or "{}")
        _cambio = False
        for _b in _cont.get("blocks") or []:
            if _b.get("type") == "ficha" and isinstance(_b.get("data"), dict) and str(_b["data"].get("titulo") or "").startswith("Anexo · "):
                _b["type"] = "anexo"
                _b["data"] = {"nombre": _b["data"]["titulo"][len("Anexo · "):], "filas": _b["data"].get("filas") or []}
                _cambio = True
        if _cambio:
            conn.execute("UPDATE _procedimientos SET contenido=? WHERE id=?", (json.dumps(_cont, ensure_ascii=False), _r[0]))
    # Cargas de conjunto guardadas ANTES de que existiera conjunto_datos: se
    # les arma la foto con lo que hay hoy, marcada "reconstruido" -- es lo
    # mejor que se puede (el roster de ese día no se guardó), pero evita
    # dejarlas sin ningún dato del conjunto si después se rompe.
    _rf_previo = conn.row_factory
    conn.row_factory = sqlite3.Row
    for _r in conn.execute(
        "SELECT id, grupo_id, fecha FROM _produccion_moldeo "
        "WHERE grupo_id IS NOT NULL AND conjunto_datos IS NULL"
    ).fetchall():
        try:
            conjunto = _moldeo_conjunto_snapshot(conn, _r["grupo_id"], _r["fecha"], reconstruido=True)
        except access_directo.AccessNoDisponible as exc:
            log.warning("Reconstrucción pendiente de cargas de moldeo: %s", exc)
            break
        conn.execute(
            "UPDATE _produccion_moldeo SET conjunto_datos=? WHERE id=?",
            (json.dumps(conjunto, ensure_ascii=False), _r["id"]),
        )
    conn.row_factory = _rf_previo
    conn.commit()
    conn.close()


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    _seed_lookups()

    vigilancia_access = asyncio.create_task(access_directo.vigilar_sidecar())
    try:
        yield
    finally:
        vigilancia_access.cancel()
        try:
            await vigilancia_access
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(access_directo.detener_sidecar)


app = FastAPI(title="piezas.fundicionjoseromero.com", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# Access directo: cualquier endpoint convertido llama a access_directo.ejecutar
# y deja que la excepción se propague -- este handler global es el único
# lugar que la traduce a HTTP, así cada endpoint no repite el mismo
# try/except. Sin fallback a SQLite a propósito (pedido explícito del
# usuario): 503 con el motivo real, nunca datos viejos silenciosos.
@app.exception_handler(access_directo.AccessNoDisponible)
async def _handle_access_no_disponible(request: Request, exc: access_directo.AccessNoDisponible):
    return JSONResponse(status_code=503, content={"detail": f"Access no disponible: {exc}"})

# JS/CSS compartidos entre index.html y kiosk.html (kiosk_server.py monta las
# mismas carpetas por separado, ya que corre en otro proceso/puerto) -- una
# sola fuente en disco, dos rutas HTTP porque son dos servidores distintos.
_js_dir = FRONTEND / "js"
if _js_dir.exists():
    app.mount("/js", StaticFiles(directory=str(_js_dir)), name="js")
_css_dir = FRONTEND / "css"
if _css_dir.exists():
    app.mount("/css", StaticFiles(directory=str(_css_dir)), name="css")


# ── Auth endpoints ────────────────────────────────────────────────────────────

@app.post("/api/auth/login")
async def auth_login(req: Request):
    body     = await req.json()
    login    = str(body.get("login") or body.get("legajo", "")).strip()
    password = str(body.get("password", ""))
    if not login:
        raise HTTPException(400, "Legajo o nombre requerido")
    if not password:
        raise HTTPException(400, "Contraseña requerida")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        # Buscar por legajo si es numérico, por nombre si es texto
        try:
            legajo_int = int(login)
            u = conn.execute(
                "SELECT legajo, nombre, password_hash, salt, is_admin FROM _usuarios "
                "WHERE legajo=? AND activo=1", (legajo_int,)
            ).fetchone()
        except ValueError:
            u = conn.execute(
                "SELECT legajo, nombre, password_hash, salt, is_admin FROM _usuarios "
                "WHERE lower(nombre)=lower(?) AND activo=1", (login,)
            ).fetchone()
        if not u or not _verify_pwd(password, u["salt"], u["password_hash"]):
            raise HTTPException(401, "Legajo o contraseña incorrectos")
        legajo  = u["legajo"]
        token   = secrets.token_hex(32)
        now     = datetime.now()
        expires = (now + timedelta(hours=_SESSION_HOURS)).isoformat()
        conn.execute(
            "INSERT INTO _sesiones (token, legajo, created_at, expires_at, activa) VALUES (?,?,?,?,1)",
            (token, legajo, now.isoformat(), expires)
        )
        conn.commit()
        secciones = [r[0] for r in conn.execute(
            "SELECT seccion FROM _permisos WHERE legajo=?", (legajo,)
        ).fetchall()]
    finally:
        conn.close()
    return {"token": token, "user": {
        "legajo": u["legajo"], "nombre": u["nombre"],
        "is_admin": bool(u["is_admin"]), "secciones": secciones,
        "tiene_precios": bool(u["is_admin"]) or "precios" in secciones,
    }}


@app.post("/api/auth/logout")
def auth_logout(user: dict = Depends(_get_auth_user),
                authorization: Optional[str] = Header(None)):
    token = (authorization or "").split(" ", 1)[-1].strip()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE _sesiones SET activa=0 WHERE token=?", (token,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(user: dict = Depends(_get_auth_user)):
    conn = sqlite3.connect(DB_PATH)
    secciones = [r[0] for r in conn.execute(
        "SELECT seccion FROM _permisos WHERE legajo=?", (user["legajo"],)
    ).fetchall()]
    conn.close()
    return {**user, "secciones": secciones, "tiene_precios": user["is_admin"] or "precios" in secciones}


# ── Admin: usuarios ───────────────────────────────────────────────────────────

@app.get("/api/admin/responsables")
def admin_responsables(admin: dict = Depends(_require_admin)):
    """Devuelve Responsables activos (excluye desvinculados y entradas de sistema).
    Access directo (Fase 1: puro_access simple) -- LCase() en vez de LOWER()."""
    return access_directo.ejecutar(
        "SELECT códigoresponsable AS legajo, apellidoynombreresponsable AS nombre "
        "FROM Responsables "
        "WHERE códigoresponsable > 0 "
        "AND (comentarios IS NULL OR LCase(comentarios) <> 'desvinculado') "
        "ORDER BY nombre"
    )


@app.get("/api/admin/usuarios")
def admin_get_usuarios(admin: dict = Depends(_require_admin)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT legajo, nombre, is_admin, activo, created_at, updated_at FROM _usuarios ORDER BY nombre"
        ).fetchall()
        result = []
        for u in rows:
            secciones = [r[0] for r in conn.execute(
                "SELECT seccion FROM _permisos WHERE legajo=?", (u["legajo"],)
            ).fetchall()]
            result.append({**dict(u), "secciones": secciones})
        return result
    finally:
        conn.close()


@app.post("/api/admin/usuarios")
async def admin_create_usuario(req: Request, admin: dict = Depends(_require_admin)):
    body = await req.json()
    legajo   = int(body.get("legajo", -1))
    nombre   = str(body.get("nombre", "")).strip()
    password = str(body.get("password", "")).strip()
    is_adm   = bool(body.get("is_admin", False))
    secciones = body.get("secciones", [])
    if legajo < 0:
        raise HTTPException(400, "Legajo inválido")
    if not nombre:
        raise HTTPException(400, "Nombre requerido")
    if not password:
        raise HTTPException(400, "Contraseña requerida")
    salt = _make_salt()
    now  = datetime.now().isoformat()
    conn = sqlite3.connect(DB_PATH)
    try:
        existing = conn.execute("SELECT legajo FROM _usuarios WHERE legajo=?", (legajo,)).fetchone()
        if existing:
            raise HTTPException(409, f"Ya existe un usuario con legajo {legajo}")
        conn.execute(
            "INSERT INTO _usuarios (legajo, nombre, password_hash, salt, is_admin, activo, created_at) "
            "VALUES (?,?,?,?,?,1,?)",
            (legajo, nombre, _hash_pwd(salt, password), salt, 1 if is_adm else 0, now)
        )
        conn.execute("DELETE FROM _permisos WHERE legajo=?", (legajo,))
        for sec in secciones:
            if sec in _ALL_SECCIONES:
                conn.execute("INSERT OR IGNORE INTO _permisos (legajo, seccion) VALUES (?,?)", (legajo, sec))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "legajo": legajo}


@app.put("/api/admin/usuarios/{legajo}")
async def admin_update_usuario(legajo: int, req: Request, admin: dict = Depends(_require_admin)):
    body = await req.json()
    conn = sqlite3.connect(DB_PATH)
    try:
        u = conn.execute("SELECT legajo FROM _usuarios WHERE legajo=?", (legajo,)).fetchone()
        if not u:
            raise HTTPException(404, "Usuario no encontrado")
        updates = {}
        if "nombre"   in body: updates["nombre"]   = str(body["nombre"]).strip()
        if "is_admin" in body: updates["is_admin"]  = 1 if body["is_admin"] else 0
        if "activo"   in body: updates["activo"]    = 1 if body["activo"] else 0
        if updates:
            updates["updated_at"] = datetime.now().isoformat()
            set_clause = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE _usuarios SET {set_clause} WHERE legajo=?",
                         list(updates.values()) + [legajo])
        if "secciones" in body:
            conn.execute("DELETE FROM _permisos WHERE legajo=?", (legajo,))
            for sec in body["secciones"]:
                if sec in _ALL_SECCIONES:
                    conn.execute("INSERT OR IGNORE INTO _permisos (legajo, seccion) VALUES (?,?)", (legajo, sec))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.post("/api/admin/usuarios/{legajo}/password")
async def admin_reset_password(legajo: int, req: Request, admin: dict = Depends(_require_admin)):
    body = await req.json()
    password = str(body.get("password", "")).strip()
    if len(password) < 4:
        raise HTTPException(400, "La contraseña debe tener al menos 4 caracteres")
    salt = _make_salt()
    conn = sqlite3.connect(DB_PATH)
    try:
        u = conn.execute("SELECT legajo FROM _usuarios WHERE legajo=?", (legajo,)).fetchone()
        if not u:
            raise HTTPException(404, "Usuario no encontrado")
        conn.execute(
            "UPDATE _usuarios SET password_hash=?, salt=?, updated_at=? WHERE legajo=?",
            (_hash_pwd(salt, password), salt, datetime.now().isoformat(), legajo)
        )
        conn.execute("UPDATE _sesiones SET activa=0 WHERE legajo=?", (legajo,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.get("/api/admin/secciones")
def admin_secciones(admin: dict = Depends(_require_admin)):
    return _ALL_SECCIONES


# ── Admin: launcher (auto-actualización) ───────────────────────────────────────

@app.get("/api/launcher/config")
def get_launcher_config(admin: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT value FROM _launcher_config WHERE key = 'auto_update_enabled'"
        ).fetchone()
        return {"auto_update_enabled": row is None or row["value"] == "1"}
    finally:
        conn.close()


@app.put("/api/launcher/config")
async def put_launcher_config(request: Request, admin: dict = Depends(_require_admin)):
    body = await request.json()
    enabled = bool(body.get("auto_update_enabled", True))
    conn = get_db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO _launcher_config (key, value) VALUES ('auto_update_enabled', ?)",
            ("1" if enabled else "0",),
        )
        conn.commit()
        return {"auto_update_enabled": enabled}
    finally:
        conn.close()


# ── Diagnóstico de Access ─────────────────────────────────────────────────────

@app.get("/api/test/access_directo")
def test_access_directo(tabla: str = "", limit: int = 50, admin: dict = Depends(_require_admin)):
    t0 = _time.monotonic()
    if tabla:
        filas = access_directo.consultar_tabla(tabla, limit)
        resultado = {"ok": True, "tabla": tabla, "cantidad": len(filas), "filas": filas}
    else:
        resultado = access_directo.ping()
    resultado["ms_total"] = round((_time.monotonic() - t0) * 1000, 1)
    return resultado


@app.get("/api/test/trabajos_directo")
def test_trabajos_directo(
    anio: Optional[int] = Query(None),
    meses: Optional[int] = Query(None),
    cliente: Optional[str] = Query(None),
    estado: Optional[str] = Query(None),
    cursor: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    admin: dict = Depends(_require_admin),
):
    """Piloto de la pantalla Trabajos leyendo directo de Access -- paginación
    por cursor (pasar el 'siguiente_cursor' de la respuesta anterior), no por
    número de página. No incluye el operario asignado (tabla propia de
    GNC_API, no de Access); si hace falta se completa aparte contra SQLite."""
    t0 = _time.monotonic()
    resultado = access_directo.listar_trabajos(
        anio=anio, meses=meses, cliente=cliente, estado=estado, cursor=cursor, limit=limit,
    )
    resultado["ok"] = True
    resultado["ms_total"] = round((_time.monotonic() - t0) * 1000, 1)
    return resultado


@app.get("/api/tables")
def get_tables():
    conn = get_db()
    try:
        catalogo = _catalogo_explorador(conn)
        conteos = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in list_user_tables(conn)}
    finally:
        conn.close()

    remotas = [(name, display) for name, display in catalogo.items() if name not in conteos]
    for inicio in range(0, len(remotas), 12):
        lote = remotas[inicio:inicio + 12]
        consulta = " UNION ALL ".join(
            f"SELECT {i} AS posicion, Count(*) AS filas FROM [{display}]"
            for i, (_, display) in enumerate(lote)
        )
        for row in access_directo.ejecutar(consulta):
            conteos[lote[row["posicion"]][0]] = row["filas"]
    return [{"name": name, "display_name": catalogo[name], "row_count": conteos[name]}
            for name in sorted(catalogo)]


def _explorador_columnas_access(conn: sqlite3.Connection, table_name: str) -> tuple[str, list[list[str]]]:
    if table_name.startswith("_") or table_name not in table_names_map(conn):
        raise HTTPException(404, f"Tabla '{table_name}' no encontrada")
    meta = conn.execute(
        "SELECT display_name, columns_json FROM _table_names WHERE safe_name = ?", (table_name,),
    ).fetchone()
    return meta["display_name"], json.loads(meta["columns_json"])


def _explorador_filas_access(
    table_name: str, display: str, columnas: list[list[str]], page: int, page_size: int,
    search: Optional[str], sort: Optional[str], direction: str,
) -> dict:
    campos = {safe: f"t.[{original}]" for safe, original in columnas}
    origen = f"FROM [{display}] t"
    where = ""
    params = []
    if search and search.strip():
        where = "WHERE " + " OR ".join(f"({field} & '') LIKE ?" for field in campos.values())
        params = [f"%{search.strip()}%"] * len(campos)
    total = _access_first(f"SELECT Count(*) AS n {origen} {where}", params)["n"]
    offset = (page - 1) * page_size
    rows = []
    if offset < total:
        primero = next(iter(campos.values()))
        elegido = campos.get(sort, primero)
        orden = f"{elegido} {'DESC' if sort in campos and direction == 'desc' else 'ASC'}"
        if elegido != primero:
            orden += f", {primero} ASC"
        proyeccion = ", ".join(f"{field} AS [{safe}]" for safe, field in campos.items())
        rows = access_directo.ejecutar(
            f"SELECT TOP {offset + page_size} {proyeccion} {origen} {where} ORDER BY {orden}",
            params, offset=offset, limite=page_size,
        )
        if len(rows) > page_size:
            raise access_directo.AccessNoDisponible("El conector de Access no aplicó el límite del listado")
    return {
        "table": table_name, "display_name": display,
        "columns": [{"key": key, "label": label} for key, label in columnas],
        "rows": rows, "total": total, "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    }


@app.get("/api/tables/{table_name}")
def get_table_rows(
    table_name: str,
    page:      int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    search:    Optional[str] = Query(None),
    sort:      Optional[str] = Query(None),
    dir:       str = Query("asc", pattern="^(asc|desc)$"),
):
    conn = get_db()
    try:
        tables = list_user_tables(conn)
        if table_name not in tables:
            display, columnas = _explorador_columnas_access(conn, table_name)
            return _explorador_filas_access(table_name, display, columnas, page, page_size, search, sort, dir)

        # Obtener columnas
        cols_info = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        col_names = [c["name"] for c in cols_info]

        # Obtener nombres originales de columna
        names_map = table_names_map(conn)
        col_display: dict[str, str] = {}
        try:
            meta_row = conn.execute(
                "SELECT columns_json FROM _table_names WHERE safe_name = ?", (table_name,)
            ).fetchone()
            if meta_row:
                col_map = json.loads(meta_row["columns_json"])
                col_display = {safe: orig for safe, orig in col_map}
        except Exception:
            pass

        # Construir WHERE para búsqueda full-text
        where_clause = ""
        params: list = []
        if search and search.strip():
            conditions = [f'CAST("{c}" AS TEXT) LIKE ?' for c in col_names]
            where_clause = "WHERE " + " OR ".join(conditions)
            params = [f"%{search.strip()}%"] * len(col_names)

        # ORDER BY
        order_clause = ""
        if sort and sort in col_names:
            direction = "DESC" if dir.lower() == "desc" else "ASC"
            order_clause = f'ORDER BY "{sort}" {direction}'

        # COUNT total
        total = conn.execute(
            f'SELECT COUNT(*) FROM "{table_name}" {where_clause}', params
        ).fetchone()[0]

        # Paginación
        offset = (page - 1) * page_size
        rows = conn.execute(
            f'SELECT * FROM "{table_name}" {where_clause} {order_clause} LIMIT ? OFFSET ?',
            params + [page_size, offset],
        ).fetchall()

        return {
            "table":        table_name,
            "display_name": names_map.get(table_name, table_name),
            "columns":      [{"key": c, "label": col_display.get(c, c)} for c in col_names],
            "rows":         [dict(r) for r in rows],
            "total":        total,
            "page":         page,
            "page_size":    page_size,
            "pages":        max(1, (total + page_size - 1) // page_size),
        }
    finally:
        conn.close()


@app.get("/api/tables/{table_name}/export")
def export_table_csv(table_name: str):
    import csv
    from tempfile import SpooledTemporaryFile

    conn = get_db()
    archivo = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+t", encoding="utf-8", newline="")
    try:
        writer = csv.writer(archivo)
        tables = list_user_tables(conn)
        if table_name in tables:
            display = table_names_map(conn).get(table_name, table_name)
            cols_info = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            col_names = [c["name"] for c in cols_info]
            writer.writerow(col_names)
            writer.writerows(conn.execute(f'SELECT * FROM "{table_name}"'))
        else:
            display, columnas = _explorador_columnas_access(conn, table_name)
            col_names = [safe for safe, _ in columnas]
            campos = ", ".join(f"t.[{original}] AS [{safe}]" for safe, original in columnas)
            orden = ", ".join(f"t.[{original}]" for _, original in columnas[:2])
            writer.writerow(col_names)
            lote = 4000
            total = _access_first(f"SELECT Count(*) AS n FROM [{display}]")["n"]
            for offset in range(0, total, lote):
                rows = access_directo.ejecutar(
                    f"SELECT TOP {offset + lote} {campos} FROM [{display}] t ORDER BY {orden}",
                    offset=offset, limite=lote,
                )
                if len(rows) > lote:
                    raise access_directo.AccessNoDisponible("El conector de Access no aplicó el límite de exportación")
                writer.writerows([row[col] for col in col_names] for row in rows)
        archivo.seek(0)
    except BaseException:
        archivo.close()
        raise
    finally:
        conn.close()

    def generate():
        with archivo:
            while bloque := archivo.read(64 * 1024):
                yield bloque

    safe_display = display.replace('"', '').replace("'", "")
    return StreamingResponse(
        generate(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe_display}.csv"'},
    )


# ── Analytics ─────────────────────────────────────────────────────────────────

# Defect columns in ItemDevolución (INTEGER quantity columns, excludes TEXT flags)
_DEFECT_NAMES = {
    "rechupe": "Rechupe", "basura": "Basura", "poros": "Poros",
    "rotas": "Rotas", "sopladas": "Sopladas", "duras": "Duras",
    "torcidas": "Torcidas", "granoabierto": "Grano abierto",
    "moldeo": "Moldeo", "deformadas": "Deformadas", "variadas": "Variadas",
    "hinchadas": "Hinchadas", "coladarota": "Colada rota",
    "noyofiltrado": "Noyo filtrado", "faltademateriales": "Falta materiales",
    "noyomalcolocado": "Noyo mal colocado", "sinfallas": "Sin fallas",
}


def _sum_defects_access(condicion: str, params: list) -> list[dict]:
    expr = ", ".join(f"SUM(id.[{col}]) AS [{col}]" for col in _DEFECT_NAMES)
    where = f"WHERE {condicion}" if condicion else ""
    row = _access_first(f"""
        SELECT {expr}
        FROM ((ItemDevolución id
            INNER JOIN PesosDePiezas pp ON id.códpieza = pp.códpieza)
            INNER JOIN NombreDePiezas np ON pp.nombredepiezasid_ = np.id)
        {where}
    """, params) or {}
    result = [
        {"tipo": col, "label": label, "total": row[col]}
        for col, label in _DEFECT_NAMES.items() if (row.get(col) or 0) > 0
    ]
    result.sort(key=lambda x: x["total"], reverse=True)
    return result


_PROXIMOS_SELECT = """
    SELECT
        p.idpedido, p.nropedido, p.códigocliente,
        COALESCE(c.nombrefantasía, c.nombrecliente) AS cliente_nombre,
        np.nombrepieza, np.códigopiezapuestoporcliente AS codigo_pieza,
        idp.iditempedido, idp.cantidadpedida, idp.estadoitem,
        date(idp.fechadeentrega) AS fecha_entrega,
        CAST(julianday(date(idp.fechadeentrega)) - julianday('now') AS INTEGER) AS dias,
        last_ot.ot_id,
        t_last.estadotrabajo AS ot_estado,
        qty.tot_producida,
        qty.tot_rechazada,
        qty.tot_entregada,
        COALESCE(pc.pide_probeta_traccion, 0) AS pide_probeta_traccion,
        COALESCE(pc.pide_dureza_lote, 0) AS pide_dureza_lote,
        CASE WHEN pp.pesopieza > 0 THEN pp.pesopieza ELSE pz.peso_promedio END AS peso_kg,
        t_last."códdeagregados" AS codigo_material,
        COALESCE(tm.sobrenombrematerial, t_last."códdeagregados") AS material
    FROM ItemDetallePedido idp
    JOIN Pedidos p ON idp.idpedido = p.idpedido
    JOIN Clientes c ON p.códigocliente = c.códigocliente
    JOIN NombreDePiezas np ON idp.idpieza = np.id
    LEFT JOIN (
        -- Prioriza la OT viva más nueva (ver reemplazogenerado) y solo cae al
        -- MAX absoluto si TODAS las OT del item están Anuladas -- si no, un
        -- reemplazo chico (ej. las 5 piezas que faltaban de un lote de 40)
        -- que termina anulado tapa a la OT anterior, que sigue viva con
        -- producción real pendiente de entregar (caso real: item con 35
        -- piezas aprobadas sin entregar en la OT madre, mostrado como
        -- "Anulado c/Imp" porque el ÚNICO dato que se miraba era el reemplazo
        -- de 5 piezas que se canceló).
        SELECT iditempedido,
               COALESCE(
                   MAX(CASE WHEN upper(estadotrabajo) NOT IN ('A','B') THEN iditemtrabajo END),
                   MAX(iditemtrabajo)
               ) AS ot_id
        FROM Trabajos
        GROUP BY iditempedido
    ) last_ot ON last_ot.iditempedido = idp.iditempedido
    LEFT JOIN Trabajos t_last ON t_last.iditemtrabajo = last_ot.ot_id
    LEFT JOIN TiposMaterial tm ON tm."códmaterial" = CAST(t_last."códdeagregados" AS TEXT)
    LEFT JOIN (
        SELECT iditempedido,
               COALESCE(SUM(cantidadentregada), 0) AS tot_entregada,
               COALESCE(SUM(cantidadproducida),  0) AS tot_producida,
               COALESCE(SUM(cantidadrechazada),  0) AS tot_rechazada
        FROM Trabajos
        GROUP BY iditempedido
    ) qty ON qty.iditempedido = idp.iditempedido
    LEFT JOIN _piezas_config pc ON pc.pieza_id = np.id
    LEFT JOIN PesosDePiezas pp ON pp.códpieza = t_last.idpesopieza
    LEFT JOIN piezas_peso pz   ON pz.pieza_id = np.id
    WHERE idp.fechadeentrega IS NOT NULL
      -- K/D = Cumplido, A/B = Anulado (con/sin imputación) -- los códigos de
      -- estado se comparten entre Trabajo/Pedido/Item (ver _EST_LABELS), y un
      -- pedido o item anulado no es "pendiente" aunque la OT que lo cubría
      -- haya quedado en otro estado. Antes solo se excluía K/D acá: un
      -- pedido/item Anulado pasaba el filtro igual y aparecía en
      -- Vencidos/Próximos como si siguiera pendiente de entregar.
      AND upper(p.estadopedido) NOT IN ('K','D','A','B')
      AND upper(idp.estadoitem) NOT IN ('K','D','A','B')
      AND COALESCE(qty.tot_entregada, 0) = 0
"""

_ESTADOS_OT_CERRADOS = ("K", "D", "A", "B")


def _resolve_ot_estados(rows: list) -> list:
    est = _est_map(None)
    result = []
    for r in rows:
        d = dict(r)
        code = d.get("ot_estado") or ""
        if code.strip().upper() in _ESTADOS_OT_CERRADOS:
            d["pide_dureza_lote"] = 0
        # ot_estado_cod va además de ot_estado (la etiqueta) para que el
        # frontend pueda pintar el estado con el mismo color que usa en
        # Trabajos/Cargar moldeo (ver _OT_COLOR_LETRA) -- el código crudo no
        # alcanza para mostrarlo solo, hace falta la etiqueta igual.
        d["ot_estado_cod"] = code or None
        d["ot_estado"] = est.get(code, code) if code else None
        result.append(d)
    return result


_SIN_ALERTAS_CALIDAD = dict(pide_probeta_traccion=0, pide_dureza_lote=0)


def _piezas_config_alertas_map(conn: sqlite3.Connection) -> dict:
    return {r["pieza_id"]: {campo: r[campo] for campo in _SIN_ALERTAS_CALIDAD} for r in conn.execute(
        "SELECT pieza_id, pide_probeta_traccion, pide_dureza_lote FROM _piezas_config"
    ).fetchall()}


def _aplicar_alertas_calidad_trabajo(trabajo: dict, config: dict | sqlite3.Row | None) -> None:
    trabajo.update(config if config is not None else _SIN_ALERTAS_CALIDAD)
    if (trabajo["estadotrabajo"] or "").strip().upper() in _ESTADOS_OT_CERRADOS:
        trabajo["pide_dureza_lote"] = 0


# Los indicadores de calidad se incorporan desde _piezas_config después de consultar Access.
def _proximos_select_access(top: int | None = None) -> str:
    # El subselect de last_ot prioriza la OT viva más nueva (ver
    # reemplazogenerado) y solo cae al MAX absoluto si TODAS están Anuladas
    # -- mismo motivo que en el _PROXIMOS_SELECT de SQLite (comentario ahí).
    # Sin comentarios "--" dentro del SQL de acá para abajo: el sidecar los
    # rompe (confirmado -- "Error de sintaxis en la cláusula FROM" en vivo),
    # probablemente porque algo en la cadena PowerShell->OLEDB no preserva el
    # salto de línea que los termina y se traga el resto de la consulta.
    top_sql = f"TOP {top} " if top else ""
    return f"""
        SELECT {top_sql}
            p.idpedido, p.nropedido, p.códigocliente,
            IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre,
            np.nombrepieza, np.códigopiezapuestoporcliente AS codigo_pieza,
            np.id AS pieza_id,
            idp.iditempedido, idp.cantidadpedida, idp.estadoitem,
            Format(idp.fechadeentrega, 'yyyy-mm-dd') AS fecha_entrega,
            DateDiff('d', Now(), idp.fechadeentrega) AS dias,
            last_ot.ot_id,
            t_last.estadotrabajo AS ot_estado,
            qty.tot_producida,
            qty.tot_rechazada,
            qty.tot_entregada,
            IIF(pp.pesopieza > 0, pp.pesopieza, pz.peso_promedio) AS peso_kg,
            t_last.códdeagregados AS codigo_material,
            IIF(tm.sobrenombrematerial IS NULL, t_last.códdeagregados, tm.sobrenombrematerial) AS material
        FROM ((((((((ItemDetallePedido idp
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
            INNER JOIN Clientes c ON p.códigocliente = c.códigocliente)
            INNER JOIN NombreDePiezas np ON idp.idpieza = np.id)
            LEFT JOIN (
                SELECT iditempedido,
                       IIF(MAX(IIF(UCase(estadotrabajo) NOT IN ('A','B'), iditemtrabajo, NULL)) IS NOT NULL,
                           MAX(IIF(UCase(estadotrabajo) NOT IN ('A','B'), iditemtrabajo, NULL)),
                           MAX(iditemtrabajo)) AS ot_id
                FROM Trabajos GROUP BY iditempedido
            ) last_ot ON last_ot.iditempedido = idp.iditempedido)
            LEFT JOIN Trabajos t_last ON t_last.iditemtrabajo = last_ot.ot_id)
            LEFT JOIN TiposMaterial tm ON tm.códmaterial = CStr(t_last.códdeagregados))
            LEFT JOIN (
                SELECT iditempedido,
                       SUM(cantidadentregada) AS tot_entregada,
                       SUM(cantidadproducida) AS tot_producida,
                       SUM(cantidadrechazada) AS tot_rechazada
                FROM Trabajos GROUP BY iditempedido
            ) qty ON qty.iditempedido = idp.iditempedido)
            LEFT JOIN PesosDePiezas pp ON pp.códpieza = t_last.idpesopieza)
            LEFT JOIN (
                SELECT nombredepiezasid_ AS pieza_id, AVG(pesopieza) AS peso_promedio
                FROM PesosDePiezas WHERE pesopieza > 0 GROUP BY nombredepiezasid_
            ) pz ON pz.pieza_id = np.id
        WHERE idp.fechadeentrega IS NOT NULL
          AND UCase(p.estadopedido) NOT IN ('K','D','A','B')
          AND UCase(idp.estadoitem) NOT IN ('K','D','A','B')
          AND (qty.tot_entregada IS NULL OR qty.tot_entregada = 0)
    """


def _proximos_rows_access(filtro_fecha_sql: str, params: list, top: int | None = None) -> list:
    rows = access_directo.ejecutar(_proximos_select_access(top) + filtro_fecha_sql, params)
    conn = get_db()
    try:
        pc = _piezas_config_alertas_map(conn)
    finally:
        conn.close()
    for r in rows:
        r.update(pc.get(r.get("pieza_id"), _SIN_ALERTAS_CALIDAD))
    return _resolve_ot_estados(rows)


@app.get("/api/dashboard/proximos")
def dashboard_proximos():
    # Sin TOP: a diferencia de /vencidos (ventana configurable hasta 60
    # meses, que sí puede acumular un backlog grande), esta ventana siempre
    # son 30 días -- la acota el propio WHERE, no un tope arbitrario. Un TOP
    # recortaba en silencio esta tabla Y las bandas de kg por campaña/material
    # del frontend, que suman sobre estas mismas filas
    # (_agruparEnCampanas/_agruparPorMaterial).
    return _proximos_rows_access(
        "AND idp.fechadeentrega BETWEEN DateValue(Now()) AND DateAdd('d', 30, DateValue(Now())) "
        "ORDER BY idp.fechadeentrega ASC",
        [],
    )


@app.get("/api/dashboard/vencidos")
def dashboard_vencidos(meses: int = 2, sin_limite: bool = False):
    meses = max(1, min(meses, 60))
    return _proximos_rows_access(
        "AND idp.fechadeentrega BETWEEN DateAdd('m', ?, DateValue(Now())) AND DateAdd('d', -1, DateValue(Now())) "
        "ORDER BY idp.fechadeentrega ASC",
        [-meses],
        top=None if sin_limite else 1000,
    )


@app.get("/api/dashboard/entregados")
def dashboard_entregados(meses: int = 6):
    meses = max(1, min(meses, 60))
    # last_ot: mismo subselect y mismo motivo que _proximos_select_access
    # (prioriza la OT viva más nueva, solo cae al MAX absoluto si todas están
    # Anuladas). Sin comentarios "--" dentro del SQL (ver nota en esa función).
    rows = access_directo.ejecutar(f"""
        SELECT TOP 200
            p.idpedido, p.nropedido, p.códigocliente,
            IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre,
            np.nombrepieza, np.códigopiezapuestoporcliente AS codigo_pieza,
            np.id AS pieza_id,
            idp.iditempedido, idp.cantidadpedida,
            Format(idp.fechadeentrega, 'yyyy-mm-dd') AS fecha_entrega,
            qty.tot_entregada,
            qty.tot_producida,
            last_ot.ot_id,
            t_last.estadotrabajo AS ot_estado,
            IIF(pp.pesopieza > 0, pp.pesopieza, pz.peso_promedio) AS peso_kg
        FROM (((((((ItemDetallePedido idp
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
            INNER JOIN Clientes c ON p.códigocliente = c.códigocliente)
            INNER JOIN NombreDePiezas np ON idp.idpieza = np.id)
            LEFT JOIN (
                SELECT iditempedido,
                       IIF(MAX(IIF(UCase(estadotrabajo) NOT IN ('A','B'), iditemtrabajo, NULL)) IS NOT NULL,
                           MAX(IIF(UCase(estadotrabajo) NOT IN ('A','B'), iditemtrabajo, NULL)),
                           MAX(iditemtrabajo)) AS ot_id
                FROM Trabajos GROUP BY iditempedido
            ) last_ot ON last_ot.iditempedido = idp.iditempedido)
            LEFT JOIN Trabajos t_last ON t_last.iditemtrabajo = last_ot.ot_id)
            LEFT JOIN (
                SELECT iditempedido,
                       SUM(cantidadentregada) AS tot_entregada,
                       SUM(cantidadproducida) AS tot_producida
                FROM Trabajos GROUP BY iditempedido
            ) qty ON qty.iditempedido = idp.iditempedido)
            LEFT JOIN PesosDePiezas pp ON pp.códpieza = t_last.idpesopieza)
            LEFT JOIN (
                SELECT nombredepiezasid_ AS pieza_id, AVG(pesopieza) AS peso_promedio
                FROM PesosDePiezas WHERE pesopieza > 0 GROUP BY nombredepiezasid_
            ) pz ON pz.pieza_id = np.id
        WHERE idp.fechadeentrega IS NOT NULL
          AND qty.tot_entregada > 0
          AND idp.fechadeentrega BETWEEN DateAdd('m', ?, DateValue(Now())) AND DateAdd('d', 30, DateValue(Now()))
        ORDER BY
            IIF(qty.tot_entregada >= idp.cantidadpedida, 1, 0) ASC,
            idp.fechadeentrega DESC
    """, [-meses])
    conn = get_db()
    try:
        pc = _piezas_config_alertas_map(conn)
    finally:
        conn.close()
    for r in rows:
        r.update(pc.get(r.get("pieza_id"), _SIN_ALERTAS_CALIDAD))
    return _resolve_ot_estados(rows)


# PesosDePiezas tiene, por pieza, varias filas (una por variante de moldeo) y
# Trabajos.idpesopieza apunta a UNA variante puntual -- que en muchos casos quedó
# sin asignar aunque la pieza sí tenga peso cargado en otras variantes (ver
# dashboard_pendiente_fundir_sin_peso). -1 aparece como valor centinela de
# "todavía no pesado" en algunas filas viejas, por eso el filtro > 0 en vez de
# IS NOT NULL. Todo consumidor resuelve primero por la variante exacta de la OT
# y recién si esa no existe cae al promedio de las variantes válidas de la pieza.
# Precio por pieza: NombreDePiezas.tipofacturación + su códcliente son la clave de
# Precios (tarifario vigente, códigocliente+tipofacturación -> precio). El precio NO
# siempre es "por pieza" -- TiposFacturación.nombrefacturación dice si esa tarifa es
# "Kg de ..." (precio por KILO de material, ~59% de las entregas reales) o "Pza. ..."
# (precio por unidad, ~40%): confundir los dos da un total sin sentido. El código
# catch-all 384 ("FALTA PRECIO", existe a $0 para los 1369 clientes) queda afuera
# solo, vía el filtro precio > 0 -- no hace falta un caso especial.
_CTE_PIEZAS_PRECIO = """
    , piezas_precio AS (
        SELECT np.id AS pieza_id,
               pr.preciotipofacturación AS precio,
               pr.fechaprecio AS fechaprecio,
               (tf.nombrefacturación LIKE 'Kg%') AS es_por_kg
        FROM NombreDePiezas np
        JOIN Precios pr            ON pr."códigocliente" = np."códcliente" AND pr.tipofacturación = np.tipofacturación
        LEFT JOIN "TiposFacturación" tf ON tf.tipofacturación = np.tipofacturación
        WHERE pr.preciotipofacturación > 0
    )
"""

# Última vez que se produjo cada pieza -- MAX(fecha de colada) entre todos sus
# Trabajos, mismo join Trabajos->FundiciónPorFecha que usa _db_warmup y el
# resto de los reportes por fecha de fundición. Vía ItemDetallePedido (no
# idpesopieza/PesosDePiezas) para no depender de que la variante de peso
# quedó bien asignada en esa OT puntual -- acá solo importa CUÁNDO, no cuánto.
_CTE_PIEZAS_ULTIMA_PRODUCCION = """
    , piezas_ultima_produccion AS (
        SELECT idp.idpieza AS pieza_id, MAX(fpf.fecha) AS ultima_produccion
        FROM Trabajos t
        JOIN ItemDetallePedido idp   ON idp.iditempedido = t.iditempedido
        JOIN (SELECT códfundición, MIN(fecha) as fecha FROM "FundiciónPorFecha" GROUP BY códfundición) fpf ON fpf."códfundición" = t."códfundición"
        WHERE fpf.fecha IS NOT NULL
        GROUP BY idp.idpieza
    )
"""

# Batiplane queda afuera de pendiente_fundir/calendario/detalle salvo pedido explícito
# (ver dashboard_pendiente_fundir) -- su código de cliente es fijo, no una config editable.
_COD_CLIENTE_BATIPLANE = "BA3"

# O/C (Impreso/Confirmado) se muestran como "programado" -- comparten el mismo
# criterio de "pre-fundición" que P en todos lados (ver get_moldeo_preparacion,
# _moldeoColorEstado, _OT_COLOR_LETRA). Compartido por dashboard_pendiente_fundir
# y dashboard_pendiente_fundir_calendario para que el mismo estado no se agrupe
# distinto en cada una.
_ESTADO_A_CAMPO = {"I": "inicial", "P": "programado", "O": "programado", "C": "programado", "F": "fundido"}


def _piezas_peso_access() -> str:
    return """(
        SELECT NombreDePiezasId_ AS pieza_id, AVG(PesoPieza) AS peso_promedio
        FROM PesosDePiezas WHERE PesoPieza > 0 GROUP BY NombreDePiezasId_
    )"""


def _piezas_precio_access() -> str:
    return """(
        SELECT np2.ID AS pieza_id, pr.PrecioTipoFacturación AS precio,
               pr.FechaPrecio AS fechaprecio,
               (tf.NombreFacturación LIKE 'Kg%') AS es_por_kg
        FROM (NombreDePiezas np2
            INNER JOIN Precios pr ON pr.CódigoCliente = np2.CódCliente AND pr.TipoFacturación = np2.TipoFacturación)
            LEFT JOIN TiposFacturación tf ON tf.TipoFacturación = np2.TipoFacturación
        WHERE pr.PrecioTipoFacturación > 0
    )"""


# Access directo -- equivalente Jet/ACE de _CTE_PIEZAS_ULTIMA_PRODUCCION.
# CódFundición es TEXT en Access, pero con padding de ceros inconsistente entre
# Trabajos y FundiciónPorFecha (ej. '1822' vs '001822' para la misma colada) --
# comparar como texto plano pierde filas en silencio. CLng() en el ON cuelga al
# sidecar (nested-loop sin índice usable); Format(..., "000000") normaliza al
# mismo largo sin ese costo (confirmado: ~6s contra las 73k filas de Trabajos).
def _piezas_ultima_produccion_access() -> str:
    return """(
        SELECT idp.idpieza AS pieza_id, Max(fpf.fecha) AS ultima_produccion
        FROM (Trabajos t
            INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
            INNER JOIN (SELECT Format(CódFundición, "000000") AS cf, Min(Fecha) AS fecha FROM FundiciónPorFecha GROUP BY Format(CódFundición, "000000")) fpf
                ON fpf.cf = Format(t.CódFundición, "000000")
        WHERE fpf.fecha IS NOT NULL
        GROUP BY idp.idpieza
    )"""


# _trabajo_oculto es propia de GNC_API (no existe en Access, nunca va a existir
# ahí) -- un consumidor Access directo no puede meterla en el mismo SQL que va
# al sidecar, así que acá se resuelve aparte en Python: se leen los ids ocultos
# de SQLite y se pegan como literales en un NOT IN (son ints propios, sin riesgo
# de inyección, y la lista es chica -- no hace falta un límite de párametros
# como el resto de access_directo.ejecutar).
def _ocultos_condicion_access(conn: sqlite3.Connection) -> str:
    ids = [int(r[0]) for r in conn.execute("SELECT trabajo_id FROM _trabajo_oculto").fetchall()]
    if not ids:
        return "1=1"
    return f"t.iditemtrabajo NOT IN ({','.join(str(i) for i in ids)})"


_FILTRO_OT_ENTREGADA_ACCESS = """
    t.cantidadentregada > 0
    AND UCase(t.estadotrabajo) NOT IN ('A','B')
    AND UCase(p.estadopedido) NOT IN ('A','B')
    AND UCase(idp.estadoitem) NOT IN ('A','B')
"""
_FILTRO_OT_ACTIVA_CALENDARIO_ACCESS = """
    UCase(t.estadotrabajo) IN ('I', 'P', 'O', 'C', 'F')
    AND UCase(p.estadopedido) NOT IN ('K', 'D', 'A', 'B')
    AND UCase(idp.estadoitem) NOT IN ('K', 'D', 'A', 'B')
"""
_CORTE_OT_VENCIDA_CALENDARIO_ACCESS = """
    (UCase(t.estadotrabajo) = 'F' OR t.fechaprevista IS NULL
     OR t.fechaprevista >= DateAdd('m', -1, DateValue(Now())))
"""
_CANTIDAD_OT_ACTIVA_CALENDARIO_ACCESS = """
    IIF(UCase(t.estadotrabajo) IN ('I', 'P', 'O', 'C'),
        t.cantidad - IIF(t.cantidadfundida IS NULL, 0, t.cantidadfundida),
        IIF(t.cantidadproducida IS NULL, 0, t.cantidadproducida))
"""

_FECHA_CARGA_O_PEDIDO_ACCESS = "IIF(t.fechacargaot IS NULL, p.fechapedido, t.fechacargaot)"
# Las OT con vencimiento se muestran según la fecha de la casilla. Para las
# OT sin vencimiento, la fecha de carga o pedido acota el resumen «Sin fecha».
_FECHA_PERIODO_CALENDARIO_ACCESS = (
    f"IIF(t.fechaprevista IS NULL, {_FECHA_CARGA_O_PEDIDO_ACCESS}, t.fechaprevista)"
)


@app.get("/api/dashboard/pendiente_fundir")
def dashboard_pendiente_fundir(meses: int = 6, user: Optional[dict] = Depends(_get_auth_user_optional)):
    """Pendiente de fundir por material para todas las OTs activas, separado
    en Programado (nada fundido todavía) y Fundido (ya fundido, falta entregar).
    Usa el mismo criterio por estado que dashboard_proyeccion_pipeline, acá
    agrupado por material además de por estado. Cada campo programado/fundido
    trae además batiplane: el mismo total pero solo la porción de Batiplane
    (BA3) -- su volumen aparte se resalta con otro color en vez de excluirse,
    para no esconder ninguna OT pendiente de fundir de un vistazo."""
    meses = max(1, min(meses, 60))
    conn = get_db()
    try:
        _trabajo_oculto_purgar_cambiados(conn)
        rows = access_directo.ejecutar(f"""
            SELECT
                codigo,
                material,
                estado,
                es_batiplane,
                COUNT(*) AS ots,
                SUM(pendientes) AS piezas_pendientes,
                Round(SUM(pendientes * peso_efectivo * coefcompl), 2) AS kg_pendientes,
                SUM(IIF(peso_efectivo IS NULL, 1, 0)) AS ots_sin_peso,
                SUM(IIF(peso_efectivo IS NULL, pendientes, 0)) AS piezas_sin_peso,
                Round(SUM(pendientes * precio_efectivo), 2) AS pesos_pendientes,
                SUM(IIF(precio_efectivo IS NULL, 1, 0)) AS ots_sin_precio,
                SUM(IIF(precio_efectivo IS NULL, pendientes, 0)) AS piezas_sin_precio
            FROM (
                SELECT
                    t.CódDeAgregados AS codigo,
                    IIF(tm.SobrenombreMaterial IS NULL, t.CódDeAgregados, tm.SobrenombreMaterial) AS material,
                    t.estadotrabajo AS estado,
                    IIF(UCase(p.CódigoCliente) = ?, 1, 0) AS es_batiplane,
                    IIF(UCase(t.estadotrabajo) IN ('I', 'P', 'O', 'C'),
                        t.cantidad - IIF(t.cantidadfundida IS NULL, 0, t.cantidadfundida),
                        IIF(t.cantidadproducida IS NULL, 0, t.cantidadproducida)) AS pendientes,
                    IIF(np.CoefCompl IS NULL, 1, np.CoefCompl) AS coefcompl,
                    IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio) AS peso_efectivo,
                    IIF(ppr.es_por_kg, ppr.precio * IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio), ppr.precio) AS precio_efectivo
                FROM ((((((Trabajos t
                    INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
                    INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
                    LEFT JOIN TiposMaterial tm ON tm.CódMaterial = CStr(t.CódDeAgregados))
                    LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
                    LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.idpesopieza)
                    LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
                    LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
                WHERE UCase(t.estadotrabajo) IN ('I', 'P', 'O', 'C', 'F')
                  AND UCase(p.estadopedido) NOT IN ('K','D','A','B')
                  AND UCase(idp.estadoitem) NOT IN ('K','D','A','B')
                  AND t.CódDeAgregados NOT IN ('--', '4', 'Ar', 'ar', 'AR')
                  AND {_ocultos_condicion_access(conn)}
                  AND (UCase(t.estadotrabajo) = 'F'
                       OR t.fechaprevista IS NULL
                       OR t.fechaprevista >= DateAdd('m', -1, DateValue(Now())))
            ) AS base
            GROUP BY codigo, material, estado, es_batiplane
            ORDER BY codigo
        """, [_COD_CLIENTE_BATIPLANE])

        def vacio():
            return {"ots": 0, "piezas_pendientes": 0, "kg_pendientes": 0, "ots_sin_peso": 0, "piezas_sin_peso": 0,
                    "pesos_pendientes": 0, "ots_sin_precio": 0, "piezas_sin_precio": 0}

        por_material: dict[str, dict] = {}
        for r in rows:
            d = dict(r)
            m = por_material.setdefault(d["codigo"], {
                "codigo": d["codigo"], "material": d["material"],
                "inicial": vacio(), "programado": vacio(), "fundido": vacio(),
            })
            campo = _ESTADO_A_CAMPO[d["estado"]]
            seg = m[campo]
            seg["ots"] += d["ots"]
            seg["piezas_pendientes"] += d["piezas_pendientes"]
            seg["kg_pendientes"] = round((seg["kg_pendientes"] or 0) + (d["kg_pendientes"] or 0), 2)
            seg["ots_sin_peso"] += d["ots_sin_peso"]
            seg["piezas_sin_peso"] += d["piezas_sin_peso"]
            seg["pesos_pendientes"] = round((seg["pesos_pendientes"] or 0) + (d["pesos_pendientes"] or 0), 2)
            seg["ots_sin_precio"] += d["ots_sin_precio"]
            seg["piezas_sin_precio"] += d["piezas_sin_precio"]
            if d["es_batiplane"]:
                seg["batiplane"] = {
                    "ots": d["ots"], "piezas_pendientes": d["piezas_pendientes"],
                    "kg_pendientes": d["kg_pendientes"] or 0,
                    "pesos_pendientes": d["pesos_pendientes"] or 0,
                }

        for m in por_material.values():
            for campo in ("inicial", "programado", "fundido"):
                m[campo].setdefault("batiplane", {"ots": 0, "piezas_pendientes": 0, "kg_pendientes": 0, "pesos_pendientes": 0})

        resultado = list(por_material.values())
        resultado.sort(key=lambda m: m["inicial"]["ots"] + m["programado"]["ots"] + m["fundido"]["ots"], reverse=True)
        if not _tiene_precios(user):
            _redactar_precios(resultado)
        return resultado
    finally:
        conn.close()


@app.get("/api/dashboard/pendiente_fundir/calendario")
def dashboard_pendiente_fundir_calendario(meses: int = 6, incluir_entregadas: bool = False):
    """OT y kg por fecha prevista de entrega, incluido el desglose de Batiplane.

    El período se aplica al vencimiento y la carga se usa para las OT sin fecha
    prevista. Las entregadas usan la cantidad efectivamente entregada.
    """
    meses = max(1, min(meses, 60))
    conn = get_db()
    try:
        _trabajo_oculto_purgar_cambiados(conn)
        ocultos_cond = _ocultos_condicion_access(conn)

        def consultar(estado, cantidad, filtro):
            return access_directo.ejecutar(f"""
                SELECT estado, fecha, es_batiplane, COUNT(*) AS ots, SUM(piezas) AS piezas_pendientes,
                       Round(SUM(piezas * peso_efectivo * coefcompl), 2) AS kg_pendientes,
                       SUM(IIF(peso_efectivo IS NULL, 1, 0)) AS ots_sin_peso
                FROM (
                    SELECT {estado} AS estado,
                           IIF(t.fechaprevista IS NULL, NULL, Format(t.fechaprevista, 'yyyy-mm-dd')) AS fecha,
                           IIF(UCase(p.CódigoCliente) = ?, 1, 0) AS es_batiplane,
                           {cantidad} AS piezas,
                           IIF(np.CoefCompl IS NULL, 1, np.CoefCompl) AS coefcompl,
                           IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio) AS peso_efectivo
                    FROM ((((Trabajos t
                        INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
                        INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
                        LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
                        LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.idpesopieza)
                        LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID
                    WHERE t.CódDeAgregados NOT IN ('--', '4', 'Ar', 'ar', 'AR')
                      AND {ocultos_cond}
                      AND {_FECHA_PERIODO_CALENDARIO_ACCESS} >= DateAdd('m', ?, DateValue(Now()))
                      AND {filtro}
                ) AS base
                GROUP BY estado, fecha, es_batiplane
            """, [_COD_CLIENTE_BATIPLANE, -meses])

        def vacio():
            return {"ots": 0, "piezas_pendientes": 0, "kg_pendientes": 0, "ots_sin_peso": 0}

        def segmento():
            return {**vacio(), "batiplane": vacio()}

        def acumular(seg, d):
            grupos = (seg, seg["batiplane"]) if d["es_batiplane"] else (seg,)
            for grupo in grupos:
                grupo["ots"] += d["ots"]
                grupo["piezas_pendientes"] += d["piezas_pendientes"]
                grupo["kg_pendientes"] = round(grupo["kg_pendientes"] + (d["kg_pendientes"] or 0), 2)
                grupo["ots_sin_peso"] += d["ots_sin_peso"]

        def dia_vacio():
            return {campo: segmento() for campo in ("inicial", "programado", "fundido")}

        por_fecha: dict[str, dict] = {}
        sin_fecha = dia_vacio()
        for r in consultar(
            "UCase(t.estadotrabajo)",
            _CANTIDAD_OT_ACTIVA_CALENDARIO_ACCESS,
            f"{_FILTRO_OT_ACTIVA_CALENDARIO_ACCESS} AND {_CORTE_OT_VENCIDA_CALENDARIO_ACCESS}",
        ):
            fecha = r["fecha"]
            dia = sin_fecha if fecha is None else por_fecha.setdefault(fecha, {"fecha": fecha, **dia_vacio()})
            acumular(dia[_ESTADO_A_CAMPO[r["estado"]]], r)

        resultado = {"dias": sorted(por_fecha.values(), key=lambda d: d["fecha"]), "sin_fecha": sin_fecha}
        if incluir_entregadas:
            entregadas: dict[str, dict] = {}
            sin_fecha["entregado"] = segmento()
            for r in consultar("NULL", "t.cantidadentregada", _FILTRO_OT_ENTREGADA_ACCESS):
                fecha = r["fecha"]
                seg = sin_fecha["entregado"] if fecha is None else entregadas.setdefault(fecha, segmento())
                acumular(seg, r)
            resultado["entregadas"] = entregadas
        return resultado
    finally:
        conn.close()


@app.get("/api/dashboard/pendiente_fundir/detalle")
def dashboard_pendiente_fundir_detalle(
    meses: int = 6,
    codigo: Optional[str] = Query(None),
    estado: Optional[str] = Query(None),
    fecha: Optional[str] = Query(None),
    olvidadas: bool = Query(False),
    user: Optional[dict] = Depends(_get_auth_user_optional),
    solo_entregadas: bool = False,
    por_calendario: bool = False,
    fecha_desde: date_cls | None = None,
    fecha_hasta: date_cls | None = None,
):
    """Lista de OTs (Trabajos) individuales detras de un numero de
    dashboard_pendiente_fundir (codigo+estado, clic en una barra) o de
    dashboard_pendiente_fundir_calendario (fecha, clic en un dia del
    calendario -- sin estado trae Programadas y Fundidas juntas, cada fila
    ya dice la suya). Usa el mismo criterio de OT activa que los gráficos,
    para que la lista SIEMPRE coincida
    exacto con el total que el usuario tocó. Incluye Batiplane -- cada fila
    ya dice de qué cliente es (codigo_cliente/cliente_nombre). Con
    solo_entregadas devuelve las OT con piezas entregadas."""
    meses = max(1, min(meses, 60))
    conn = get_db()
    try:
        _trabajo_oculto_purgar_cambiados(conn)
        por_fecha = fecha or por_calendario or fecha_desde or fecha_hasta
        fecha_periodo = (
            _FECHA_PERIODO_CALENDARIO_ACCESS if por_fecha and not olvidadas
            else _FECHA_CARGA_O_PEDIDO_ACCESS
        )
        where = [
            _FILTRO_OT_ENTREGADA_ACCESS if solo_entregadas else _FILTRO_OT_ACTIVA_CALENDARIO_ACCESS,
            "t.CódDeAgregados NOT IN ('--', '4', 'Ar', 'ar', 'AR')",
            _ocultos_condicion_access(conn),
            f"{fecha_periodo} >= DateAdd('m', ?, DateValue(Now()))",
        ]
        params: list = [-meses]
        if olvidadas and not solo_entregadas:
            where.extend([
                "UCase(t.estadotrabajo) IN ('P', 'O', 'C')",
                "t.fechaprevista IS NOT NULL",
                "t.fechaprevista < DateAdd('m', -1, DateValue(Now()))",
            ])
        elif not solo_entregadas:
            where.append(_CORTE_OT_VENCIDA_CALENDARIO_ACCESS)
        if codigo:
            where.append("t.CódDeAgregados = ?")
            params.append(codigo)
        if estado:
            where.append("UCase(t.estadotrabajo) = ?")
            params.append(estado.upper())
        if fecha:
            where.append("Format(t.fechaprevista, 'yyyy-mm-dd') = ?")
            params.append(fecha)
        if fecha_desde:
            where.append("t.fechaprevista >= CDate(?)")
            params.append(fecha_desde.isoformat())
        if fecha_hasta:
            where.append("t.fechaprevista < DateAdd('d', 1, CDate(?))")
            params.append(fecha_hasta.isoformat())

        cantidad = "t.cantidadentregada" if solo_entregadas else _CANTIDAD_OT_ACTIVA_CALENDARIO_ACCESS
        rows = access_directo.ejecutar(f"""
            SELECT
                ot_id, estado, fechaprevista, fechapedido,
                codigo_material, material, nombrepieza, codigo_pieza,
                codigo_cliente, cliente_nombre, pendientes,
                peso_efectivo * coefcompl AS peso_unitario,
                peso_efectivo IS NULL AS sin_peso,
                Round(pendientes * peso_efectivo * coefcompl, 2) AS kg_pendientes,
                precio_efectivo AS precio_unitario,
                Round(pendientes * precio_efectivo, 2) AS pesos_pendientes
            FROM (
                SELECT
                    t.iditemtrabajo AS ot_id,
                    t.estadotrabajo AS estado,
                    t.fechaprevista,
                    p.fechapedido,
                    t.CódDeAgregados AS codigo_material,
                    IIF(tm.SobrenombreMaterial IS NULL, t.CódDeAgregados, tm.SobrenombreMaterial) AS material,
                    np.NombrePieza AS nombrepieza,
                    np.CódigoPiezaPuestoPorCliente AS codigo_pieza,
                    p.CódigoCliente AS codigo_cliente,
                    IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) AS cliente_nombre,
                    IIF(np.CoefCompl IS NULL, 1, np.CoefCompl) AS coefcompl,
                    {cantidad} AS pendientes,
                    IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio) AS peso_efectivo,
                    IIF(ppr.es_por_kg, ppr.precio * IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio), ppr.precio) AS precio_efectivo
                FROM (((((((Trabajos t
                    INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
                    INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
                    INNER JOIN Clientes c ON c.CódigoCliente = p.CódigoCliente)
                    LEFT JOIN TiposMaterial tm ON tm.CódMaterial = CStr(t.CódDeAgregados))
                    LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
                    LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.idpesopieza)
                    LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
                    LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
                WHERE {' AND '.join(where)}
            ) AS base
            ORDER BY fechaprevista IS NULL, fechaprevista, ot_id
        """, params)

        est = _est_map(conn)
        result = []
        for r in rows:
            d = dict(r)
            if solo_entregadas:
                d.update(estado_label="Entregada", entregada=True)
            else:
                d["estado_label"] = est.get(d["estado"] or "", d["estado"] or "")
            result.append(d)
        if not _tiene_precios(user):
            _redactar_precios(result)
        return result
    finally:
        conn.close()


# Compartida entre el agregado y el desglose por mes de dashboard_proyeccion_pipeline.
# Programado: nada fundido todavia, lo pendiente es cantidad-cantidadfundida (falta
# fundir). Fundido: ya se fundio, lo pendiente es lo YA producido (falta entregar) --
# por eso NO se filtra por cantidadfundida<cantidad aca, un Fundido tipicamente ya
# tiene cantidadfundida=cantidad.
_CTE_PROYECCION_BASE = """
    , base AS (
        SELECT
            t.estadotrabajo AS estado,
            strftime('%Y', t.fechaprevista) AS año,
            strftime('%m', t.fechaprevista) AS mes,
            -- O/C (Impreso/Confirmado) son pre-fundición igual que I/P.
            CASE WHEN upper(t.estadotrabajo) IN ('I', 'P', 'O', 'C')
                 THEN (t.cantidad - COALESCE(t.cantidadfundida, 0))
                 ELSE COALESCE(t.cantidadproducida, 0) END AS pendientes,
            np.nombrepieza AS nombrepieza,
            COALESCE(np.coefcompl, 1) AS coefcompl,
            CASE WHEN pp.pesopieza > 0 THEN pp.pesopieza ELSE pz.peso_promedio END AS peso_efectivo,
            CASE WHEN ppr.es_por_kg
                 THEN ppr.precio * (CASE WHEN pp.pesopieza > 0 THEN pp.pesopieza ELSE pz.peso_promedio END)
                 ELSE ppr.precio END AS precio_efectivo
        FROM Trabajos t
        JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido
        JOIN Pedidos p             ON p.idpedido = idp.idpedido
        LEFT JOIN NombreDePiezas np ON np.id = idp.idpieza
        LEFT JOIN PesosDePiezas pp  ON pp.códpieza = t.idpesopieza
        LEFT JOIN piezas_peso pz    ON pz.pieza_id = np.id
        LEFT JOIN piezas_precio ppr ON ppr.pieza_id = np.id
        WHERE upper(t.estadotrabajo) IN ('I', 'P', 'O', 'C', 'F')
          AND upper(p.estadopedido)  NOT IN ('K','D','A','B')
          AND upper(idp.estadoitem)  NOT IN ('K','D','A','B')
          AND t."códdeagregados" NOT IN ('--', '4', 'Ar', 'ar', 'AR')
          AND (upper(t.estadotrabajo) = 'F'
               OR t.fechaprevista IS NULL
               OR date(t.fechaprevista) >= date('now', '-1 month'))
    )
"""
_KG_EXPR = "ROUND(SUM(pendientes * peso_efectivo * coefcompl), 2)"
_PESOS_EXPR = "ROUND(SUM(pendientes * precio_efectivo), 2)"


# Access directo -- equivalente Jet/ACE de _CTE_PROYECCION_BASE: mismas
# expresiones ya validadas en dashboard_pendiente_fundir (IIF en vez de
# CASE WHEN/COALESCE, _piezas_peso_access/_piezas_precio_access en vez de
# las CTEs, _CORTE_OT_VENCIDA_CALENDARIO_ACCESS para el mismo corte de
# antigüedad). anio/mes van con alias ASCII (Year()/Month(), sin el
# padding a 2 dígitos que daba strftime) -- el frontend ya tolera mes
# numérico vía parseInt (ver _renderTrendBarras), no hace falta re-formatear.
def _proyeccion_pipeline_base_access() -> str:
    return f"""(
        SELECT
            t.estadotrabajo AS estado,
            Year(t.fechaprevista) AS anio,
            Month(t.fechaprevista) AS mes,
            IIF(UCase(t.estadotrabajo) IN ('I', 'P', 'O', 'C'),
                t.cantidad - IIF(t.cantidadfundida IS NULL, 0, t.cantidadfundida),
                IIF(t.cantidadproducida IS NULL, 0, t.cantidadproducida)) AS pendientes,
            IIF(np.CoefCompl IS NULL, 1, np.CoefCompl) AS coefcompl,
            IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio) AS peso_efectivo,
            IIF(ppr.es_por_kg, ppr.precio * IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio), ppr.precio) AS precio_efectivo
        FROM (((((Trabajos t
            INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
            INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
            LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
            LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.idpesopieza)
            LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
            LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
        WHERE UCase(t.estadotrabajo) IN ('I', 'P', 'O', 'C', 'F')
          AND UCase(p.estadopedido) NOT IN ('K','D','A','B')
          AND UCase(idp.estadoitem) NOT IN ('K','D','A','B')
          AND t.CódDeAgregados NOT IN ('--', '4', 'Ar', 'ar', 'AR')
          AND {_CORTE_OT_VENCIDA_CALENDARIO_ACCESS}
    ) AS base"""


_KG_EXPR_ACCESS = "Round(SUM(pendientes * peso_efectivo * coefcompl), 2)"
_PESOS_EXPR_ACCESS = "Round(SUM(pendientes * precio_efectivo), 2)"


@app.get("/api/dashboard/proyeccion_pipeline")
def dashboard_proyeccion_pipeline(user: Optional[dict] = Depends(_get_auth_user_optional)):
    """Todas las OTs activas Programadas y Fundidas, sin límite de antigüedad,
    con idéntico criterio de estado y peso efectivo que dashboard_pendiente_fundir.
    El agregado alimenta la tarjeta KPI y la barra
    anual de Tendencia; por_mes (agrupado por año/mes de fechaprevista, la OT
    puede ser de cualquier año si esta atrasada) alimenta el drill-down mensual,
    para poner cada Programada/Fundida en su mes de entrega en vez de todas
    juntas en el ultimo mes con datos."""
    vacio = {"ots": 0, "piezas": 0, "kg": 0, "pesos": 0}

    # O/C se re-etiquetan a 'P' acá (no en el SQL, que agrupa por estado
    # crudo) para que el resto de la función -- y el frontend, que suma
    # por_mes mirando r.estado === 'P' -- no tengan que saber que existen;
    # mismo criterio de "programado" que _ESTADO_A_CAMPO.
    def _campo_estado(estado):
        return 'P' if estado in ('O', 'C') else estado

    def _acumular(acc, d):
        acc["ots"]    += d["ots"] or 0
        acc["piezas"] += d["piezas"] or 0
        acc["kg"]     = round((acc["kg"] or 0) + (d["kg"] or 0), 2)
        acc["pesos"]  = round((acc["pesos"] or 0) + (d["pesos"] or 0), 2)

    base = _proyeccion_pipeline_base_access()
    rows = access_directo.ejecutar(f"""
        SELECT estado, COUNT(*) AS ots, SUM(pendientes) AS piezas, {_KG_EXPR_ACCESS} AS kg, {_PESOS_EXPR_ACCESS} AS pesos
        FROM {base}
        GROUP BY estado
    """)
    por_estado: dict = {}
    for d in rows:
        acc = por_estado.setdefault(_campo_estado(d["estado"]), dict(vacio))
        _acumular(acc, d)

    mes_rows_raw = access_directo.ejecutar(f"""
        SELECT estado, anio, mes, COUNT(*) AS ots, SUM(pendientes) AS piezas, {_KG_EXPR_ACCESS} AS kg, {_PESOS_EXPR_ACCESS} AS pesos
        FROM {base}
        WHERE anio IS NOT NULL
        GROUP BY estado, anio, mes
        ORDER BY anio, mes
    """)
    mes_acc: dict = {}
    for d in mes_rows_raw:
        estado = _campo_estado(d["estado"])
        clave = (estado, d["anio"], d["mes"])
        acc = mes_acc.setdefault(clave, {"estado": estado, "año": d["anio"], "mes": d["mes"], **vacio})
        _acumular(acc, d)

    resultado = {
        "inicial":    por_estado.get("I", vacio),
        "programado": por_estado.get("P", vacio),
        "fundido":    por_estado.get("F", vacio),
        "por_mes":    sorted(mes_acc.values(), key=lambda x: (x["año"], x["mes"])),
    }
    if not _tiene_precios(user):
        _redactar_precios(resultado)
    return resultado


@app.get("/api/dashboard/pendiente_fundir/sin_peso")
def dashboard_pendiente_fundir_sin_peso(meses: int = 6):
    """Piezas pendientes de fundir que no tienen NINGUNA variante con peso valido
    cargado en PesosDePiezas (a diferencia del kg_pendientes de arriba, que ya
    contempla el promedio de otras variantes de la misma pieza como respaldo) --
    estas son las que hay que ubicar y pesar de verdad.

    De paso registra cada pieza en _piezas_sin_peso (primera_vez/ultima_vez/
    ultima_ot_id) para poder ver hace cuanto viene siendo un problema, no solo
    el estado de hoy -- la tabla ya existia (huerfana, sin ningun codigo que la
    llenara) con exactamente esa forma, asi que se reutiliza en vez de crear
    una nueva."""
    meses = max(1, min(meses, 60))
    # Access directo: mismo criterio que la versión SQLite de arriba (ver
    # dashboard_pendiente_fundir para el mismo patrón de IIF/subconsulta en
    # vez de CASE WHEN/COALESCE/CTE). Dos gotchas nuevos encontrados acá:
    # (1) FotosDeModelos.Habilitada es un booleano real en Access (no el texto
    # 'True' que tenía el espejo SQLite) -- comparar con el booleano sin
    # comillas. (2) ORDER BY por el alias de un agregado (ej. piezas_pendientes)
    # en una query con un "?" dentro de una subconsulta anidada hace que el
    # driver OleDb de Jet/ACE cuente mal los parámetros y tire "no se han
    # especificado valores para algunos de los parámetros requeridos" -- hay
    # que repetir la expresión agregada completa en el ORDER BY, nunca el alias.
    rows = access_directo.ejecutar(f"""
        SELECT pieza_id, nombre, codigo_pieza, material,
               COUNT(*) AS ots, SUM(pendientes) AS piezas_pendientes,
               MAX(ot_id) AS ultima_ot_id, MAX(foto) AS foto
        FROM (
            SELECT np.ID AS pieza_id, np.NombrePieza AS nombre,
                   np.CódigoPiezaPuestoPorCliente AS codigo_pieza,
                   IIF(tm.SobrenombreMaterial IS NULL, t.CódDeAgregados, tm.SobrenombreMaterial) AS material,
                   t.iditemtrabajo AS ot_id,
                   t.cantidad - IIF(t.cantidadfundida IS NULL, 0, t.cantidadfundida) AS pendientes,
                   (SELECT TOP 1 fdm.EnlaceFotoModelo
                    FROM PiezasPorModelo ppm2
                    INNER JOIN FotosDeModelos fdm ON fdm.CódigoModelo = ppm2.CódModelo
                    WHERE ppm2.CódPieza = np.ID AND fdm.Habilitada = True) AS foto
            FROM ((((Trabajos t
                INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
                INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
                LEFT JOIN TiposMaterial tm ON tm.CódMaterial = CStr(t.CódDeAgregados))
                LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
                LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID
            WHERE UCase(t.estadotrabajo) NOT IN ('K','D','A','B')
              AND UCase(p.estadopedido) NOT IN ('K','D','A','B')
              AND UCase(idp.estadoitem) NOT IN ('K','D','A','B')
              AND IIF(t.cantidadfundida IS NULL, 0, t.cantidadfundida) < t.cantidad
              AND t.CódDeAgregados NOT IN ('--', '4', 'Ar', 'ar', 'AR')
              AND IIF(t.fechacargaot IS NULL, p.fechapedido, t.fechacargaot) >= DateAdd('m', ?, DateValue(Now()))
              AND pz.peso_promedio IS NULL
        ) AS base
        GROUP BY pieza_id, nombre, codigo_pieza, material
        ORDER BY SUM(pendientes) DESC
    """, [-meses])
    result = [dict(r) for r in rows]

    pieza_ids = [r["pieza_id"] for r in result if r["pieza_id"] is not None]
    vistas_desde: dict[int, str] = {}
    if pieza_ids:
        conn = get_db()
        try:
            hoy = date_cls.today().isoformat()
            qs = ",".join("?" * len(pieza_ids))
            existentes = conn.execute(
                f"SELECT idpieza, primera_vez FROM _piezas_sin_peso WHERE idpieza IN ({qs})",
                pieza_ids,
            ).fetchall()
            vistas_desde = {row["idpieza"]: row["primera_vez"] for row in existentes}
            for r in result:
                conn.execute("""
                    INSERT INTO _piezas_sin_peso (idpieza, nombrepieza, primera_vez, ultima_vez, ultima_ot_id)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(idpieza) DO UPDATE SET
                        nombrepieza  = excluded.nombrepieza,
                        ultima_vez   = excluded.ultima_vez,
                        ultima_ot_id = excluded.ultima_ot_id
                """, (r["pieza_id"], r["nombre"], hoy, hoy, r["ultima_ot_id"]))
                r["visto_desde"] = vistas_desde.get(r["pieza_id"], hoy)
            conn.commit()
        finally:
            conn.close()

    return result


@app.get("/api/dashboard/pendiente_fundir/sin_precio")
def dashboard_pendiente_fundir_sin_precio(meses: int = 6):
    """Piezas pendientes de fundir sin precio resoluble -- ni tarifa cargada en
    Precios para su (cliente, tipofacturación), ni (cuando la tarifa es por kg)
    peso con el que convertirla a precio por unidad. Mismo patrón que
    dashboard_pendiente_fundir_sin_peso: registra cada pieza en
    _piezas_sin_precio para ver hace cuanto viene siendo un problema."""
    meses = max(1, min(meses, 60))
    # Access directo: mismo patrón y mismos dos gotchas que
    # dashboard_pendiente_fundir_sin_peso (Habilitada booleano real, ORDER BY
    # con la expresión agregada completa en vez del alias).
    rows = access_directo.ejecutar(f"""
        SELECT pieza_id, nombre, codigo_pieza, material, motivo,
               COUNT(*) AS ots, SUM(pendientes) AS piezas_pendientes,
               MAX(ot_id) AS ultima_ot_id, MAX(foto) AS foto
        FROM (
            SELECT np.ID AS pieza_id, np.NombrePieza AS nombre,
                   np.CódigoPiezaPuestoPorCliente AS codigo_pieza,
                   IIF(tm.SobrenombreMaterial IS NULL, t.CódDeAgregados, tm.SobrenombreMaterial) AS material,
                   t.iditemtrabajo AS ot_id,
                   t.cantidad - IIF(t.cantidadfundida IS NULL, 0, t.cantidadfundida) AS pendientes,
                   IIF(ppr.precio IS NULL, 'sin tarifa cargada', 'tarifa por kg, sin peso de la pieza') AS motivo,
                   (SELECT TOP 1 fdm.EnlaceFotoModelo
                    FROM PiezasPorModelo ppm2
                    INNER JOIN FotosDeModelos fdm ON fdm.CódigoModelo = ppm2.CódModelo
                    WHERE ppm2.CódPieza = np.ID AND fdm.Habilitada = True) AS foto
            FROM (((((Trabajos t
                INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
                INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
                LEFT JOIN TiposMaterial tm ON tm.CódMaterial = CStr(t.CódDeAgregados))
                LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
                LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
                LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
            WHERE UCase(t.estadotrabajo) NOT IN ('K','D','A','B')
              AND UCase(p.estadopedido) NOT IN ('K','D','A','B')
              AND UCase(idp.estadoitem) NOT IN ('K','D','A','B')
              AND IIF(t.cantidadfundida IS NULL, 0, t.cantidadfundida) < t.cantidad
              AND t.CódDeAgregados NOT IN ('--', '4', 'Ar', 'ar', 'AR')
              AND IIF(t.fechacargaot IS NULL, p.fechapedido, t.fechacargaot) >= DateAdd('m', ?, DateValue(Now()))
              AND (ppr.precio IS NULL OR (ppr.es_por_kg AND pz.peso_promedio IS NULL))
        ) AS base
        GROUP BY pieza_id, nombre, codigo_pieza, material, motivo
        ORDER BY SUM(pendientes) DESC
    """, [-meses])
    result = [dict(r) for r in rows]

    pieza_ids = [r["pieza_id"] for r in result if r["pieza_id"] is not None]
    vistas_desde: dict[int, str] = {}
    if pieza_ids:
        conn = get_db()
        try:
            hoy = date_cls.today().isoformat()
            qs = ",".join("?" * len(pieza_ids))
            existentes = conn.execute(
                f"SELECT idpieza, primera_vez FROM _piezas_sin_precio WHERE idpieza IN ({qs})",
                pieza_ids,
            ).fetchall()
            vistas_desde = {row["idpieza"]: row["primera_vez"] for row in existentes}
            for r in result:
                conn.execute("""
                    INSERT INTO _piezas_sin_precio (idpieza, nombrepieza, primera_vez, ultima_vez, ultima_ot_id)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(idpieza) DO UPDATE SET
                        nombrepieza  = excluded.nombrepieza,
                        ultima_vez   = excluded.ultima_vez,
                        ultima_ot_id = excluded.ultima_ot_id
                """, (r["pieza_id"], r["nombre"], hoy, hoy, r["ultima_ot_id"]))
                r["visto_desde"] = vistas_desde.get(r["pieza_id"], hoy)
            conn.commit()
        finally:
            conn.close()

    return result


@app.get("/api/dashboard/precio_kg_distribucion")
def dashboard_precio_kg_distribucion(meses: int = Query(12), material: Optional[str] = Query(None),
                                      user: Optional[dict] = Depends(_get_auth_user_optional)):
    """Distribución de precio por kg en el catálogo -- histograma con la cantidad
    de piezas por rango de $/kg, promedio y mediana. $/kg es directo cuando la
    tarifa (TiposFacturación) ya es por kg, o precio unitario / peso de la pieza
    cuando es por pieza (un $/kg implícito, comparable igual aunque mezcle mano de
    obra/complejidad).

    El precio nominal en pesos sube con la inflación -- una tarifa de 2010 y una
    de 2026 no son comparables en la misma distribución (confirmado con datos
    reales: sin filtrar, la mediana por año pasa de ~$2/kg en 1998 a ~$9.200/kg
    en 2026). Por eso se filtra por Precios.fechaprecio (cuándo se actualizó esa
    tarifa por última vez).

    Eso solo no alcanza -- en Access los precios se actualizan en MASA (un
    ajuste general de tarifas toca fechaprecio de todo el catálogo de una),
    así que una pieza sin fabricarse desde 2007 puede tener fechaprecio de la
    semana pasada y colarse en "últimos 12 meses" (caso real: pieza 551,
    "Cubre Nº 160/3/4", confirmado con el usuario). Por eso meses>0 exige
    TAMBIÉN que la pieza se haya producido dentro de esa misma ventana
    (piezas_ultima_produccion) -- ambas condiciones, no una sola. meses=0
    ("Todo el catálogo") no filtra ninguna de las dos, sirve solo como
    referencia histórica.

    material (opcional) filtra por NombreDePiezas.códdeagregados -- el mismo
    código de material final que agrupa la tabla "Pendiente de fundir por
    material" (dashboard_pendiente_fundir), resuelto al mismo nombre lindo vía
    TiposMaterial.sobrenombrematerial. La lista de materiales devuelta en
    "materiales" es siempre la del catálogo COMPLETO (sin aplicar el propio
    filtro), para que el combo del front no pierda opciones al elegir una."""
    # Este endpoint es 100% precio -- a diferencia de pendiente_fundir/
    # proyeccion_pipeline, no hay "resto de los datos" que dejar visible, asi
    # que sin el permiso 'precios' se devuelve directamente la misma forma
    # "vacia" que ya existe para el caso de muy pocos datos (n<5), en vez de
    # agregar un shape de error nuevo.
    if not _tiene_precios(user):
        return {"n_piezas": 0, "promedio": None, "mediana": None, "bins": [], "bajo_rango": 0, "sobre_rango": 0,
                "top_clientes": [], "materiales": []}
    meses = max(0, min(meses, 600))
    # Access directo: NULLIF no está disponible en Jet/ACE, pero no hace
    # falta -- _piezas_peso_access() ya filtra PesoPieza > 0 antes de
    # promediar, así que peso_promedio nunca es exactamente 0 (NULL o >0),
    # y precio/NULL da NULL igual en los dos motores. Gotcha real encontrado
    # acá: _piezas_precio_access() no exponía fechaprecio -- una columna no
    # resuelta en una query parametrizada de Jet/ACE no tira "columna no
    # encontrada", el driver OleDb la trata como un parámetro implícito más
    # y después tira el mismo "no se han especificado valores para los
    # parámetros" que el gotcha de ORDER BY por alias (ver sin_peso) -- ese
    # mensaje genérico hay que leerlo primero como "revisar nombres de
    # columna" y recién después como "revisar el ORDER BY". Se agregó
    # fechaprecio al SELECT de _piezas_precio_access (afecta solo a quien
    # lo pida, no rompe a los consumidores que no lo usan).
    params: list = []
    filtro_fecha = ""
    if meses:
        filtro_fecha = ("AND ppr.fechaprecio >= DateAdd('m', ?, DateValue(Now()))"
                         " AND pup.ultima_produccion >= DateAdd('m', ?, DateValue(Now()))")
        params.append(-meses)
        params.append(-meses)

    rows_todas = access_directo.ejecutar(f"""
        SELECT np.ID AS pieza_id, np.NombrePieza AS nombrepieza,
               np.CódCliente AS codigo_cliente,
               IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) AS cliente_nombre,
               np.CódDeAgregados AS codigo_material,
               IIF(tm.SobrenombreMaterial IS NULL, np.CódDeAgregados, tm.SobrenombreMaterial) AS material_nombre,
               IIF(ppr.es_por_kg, ppr.precio, ppr.precio / pz.peso_promedio) AS precio_kg
        FROM ((((NombreDePiezas np
            INNER JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID)
            LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
            LEFT JOIN Clientes c ON c.CódigoCliente = np.CódCliente)
            LEFT JOIN TiposMaterial tm ON tm.CódMaterial = CStr(np.CódDeAgregados))
            LEFT JOIN {_piezas_ultima_produccion_access()} pup ON pup.pieza_id = np.ID
        WHERE (ppr.es_por_kg OR pz.peso_promedio IS NOT NULL)
          {filtro_fecha}
    """, params)

    # Lista de materiales para el combo -- del catálogo completo (antes de
    # aplicar el propio filtro), mismos códigos placeholder excluidos que
    # dashboard_pendiente_fundir ("--"/"4"/variantes de "Ar" = sin material
    # real cargado).
    _EXCLUIR_MATERIAL = ("--", "-", "4", "Ar", "ar", "AR")
    por_material_combo: dict = {}
    for r in rows_todas:
        cod = r["codigo_material"]
        if cod is None or cod in _EXCLUIR_MATERIAL:
            continue
        g = por_material_combo.setdefault(cod, {"codigo": cod, "nombre": r["material_nombre"], "n_piezas": 0})
        g["n_piezas"] += 1
    materiales = sorted(por_material_combo.values(), key=lambda g: (g["nombre"] or "").lower())

    rows = [r for r in rows_todas if r["codigo_material"] == material] if material else rows_todas

    valores = sorted(r["precio_kg"] for r in rows if r["precio_kg"] and r["precio_kg"] > 0)
    n = len(valores)
    if n < 5:
        return {"n_piezas": n, "promedio": None, "mediana": None, "bins": [], "bajo_rango": 0, "sobre_rango": 0,
                "top_clientes": [], "materiales": materiales}

    promedio = round(sum(valores) / n, 2)
    mitad = n // 2
    mediana = valores[mitad] if n % 2 else round((valores[mitad - 1] + valores[mitad]) / 2, 2)

    # Recorte visual a p1-p99: una sola pieza con un precio absurdo (hay casos
    # reales, ej. una fila de prueba a $1.000.000/kg) aplastaria el resto de
    # las barras contra el eje. El promedio/mediana de arriba ya usan TODOS
    # los valores -- el recorte es solo para que el histograma se pueda leer.
    #
    # Limites siempre semiabiertos [desde, hasta) para que ningun valor caiga
    # en dos barras a la vez (o en ninguna) cuando empata justo en un borde --
    # dashboard_precio_kg_distribucion_detalle reproduce estos mismos limites
    # al filtrar la lista detras de cada barra, para que cantidad y lista
    # siempre coincidan exacto.
    # p1/p99 se redondean ACA, antes de clasificar ningun valor -- son el
    # mismo numero que el front recibe y despues manda de vuelta al pedir
    # el detalle de una barra, asi que la clasificacion tiene que usar
    # exactamente ese numero redondeado y no el crudo (si no, un valor a
    # 0.005 del borde puede quedar de un lado al armar el histograma y del
    # otro al filtrar su detalle).
    p1  = round(valores[int(n * 0.01)], 2)
    p99 = round(valores[min(n - 1, int(n * 0.99))], 2)
    n_bins = 24
    ancho = round((p99 - p1) / n_bins, 6) if p99 > p1 else 0

    bajo_rango = sum(1 for v in valores if v < p1)
    if ancho > 0:
        sobre_rango = sum(1 for v in valores if v >= p99)
        # Bordes redondeados PRIMERO (son los que se devuelven), clasificar
        # cada valor contra esos bordes ya redondeados -- no contra p1+i*ancho
        # crudo, que puede diferir en centesimos y correr un valor de barra
        # cuando se recorta a 2 decimales para mostrar.
        bordes = [round(p1 + i * ancho, 2) for i in range(n_bins + 1)]
        bordes[-1] = p99
        bins_normales = [{"tipo": "normal", "desde": bordes[i], "hasta": bordes[i + 1], "cantidad": 0}
                          for i in range(n_bins)]
        for v in valores:
            if v < p1 or v >= p99:
                continue
            idx = bisect.bisect_right(bordes, v) - 1
            idx = min(max(idx, 0), n_bins - 1)
            bins_normales[idx]["cantidad"] += 1
    else:
        # Degenerado (>=99% de los valores empatados, p1==p99): un solo bin
        # puntual -- desde==hasta, matcheado por igualdad exacta en vez de
        # rango (ver _en_rango en dashboard_precio_kg_distribucion_detalle).
        sobre_rango = sum(1 for v in valores if v > p99)
        bins_normales = [{"tipo": "normal", "desde": p1, "hasta": p99, "cantidad": sum(1 for v in valores if v == p1)}]

    # Barras "menor a"/"mayor a" en cada punta -- mismas piezas que ya se
    # contaban en bajo_rango/sobre_rango, ahora visibles y clickeables como
    # cualquier otra barra (ver dashboard_precio_kg_distribucion_detalle,
    # que acepta desde/hasta abiertos con None).
    bins: list = []
    if bajo_rango > 0:
        bins.append({"tipo": "bajo", "desde": None, "hasta": p1, "cantidad": bajo_rango})
    bins.extend(bins_normales)
    if sobre_rango > 0:
        bins.append({"tipo": "sobre", "desde": p99, "hasta": None, "cantidad": sobre_rango})

    # Top 10 clientes -- por cantidad de piezas con precio propio en este
    # mismo catálogo filtrado (mismo "meses" que el histograma), no por
    # facturación real (este endpoint es 100% catálogo de tarifas, no
    # tiene entregas). Cada uno trae su propio promedio de $/kg para poder
    # marcarlo como una línea vertical más en el gráfico.
    por_cliente: dict = {}
    for r in rows:
        v = r["precio_kg"]
        if not v or v <= 0:
            continue
        cod = r["codigo_cliente"]
        if cod is None:
            continue
        grupo = por_cliente.setdefault(cod, {"codigo": cod, "nombre": r["cliente_nombre"], "valores": []})
        grupo["valores"].append(v)
    top_clientes = sorted(por_cliente.values(), key=lambda g: len(g["valores"]), reverse=True)[:10]
    top_clientes = [{
        "codigo": g["codigo"],
        "nombre": g["nombre"],
        "n_piezas": len(g["valores"]),
        "promedio_precio_kg": round(sum(g["valores"]) / len(g["valores"]), 2),
    } for g in top_clientes]

    return {
        "n_piezas": n,
        "promedio": promedio,
        "mediana": mediana,
        "bins": bins,
        "bajo_rango": bajo_rango,
        "sobre_rango": sobre_rango,
        "top_clientes": top_clientes,
        "materiales": materiales,
    }


@app.get("/api/dashboard/precio_kg_distribucion/detalle")
def dashboard_precio_kg_distribucion_detalle(
    desde: Optional[float] = Query(None),
    hasta: Optional[float] = Query(None),
    meses: int = Query(12),
    material: Optional[str] = Query(None),
    user: Optional[dict] = Depends(_get_auth_user_optional),
):
    """Piezas del catálogo cuyo $/kg cae en [desde, hasta] -- lista detrás de una
    barra del histograma de dashboard_precio_kg_distribucion. desde/hasta
    ausentes = sin piso/techo, para las barras "menor a"/"mayor a" de las
    puntas (bins tipo "bajo"/"sobre", ver ese endpoint). Mismo cálculo de
    precio_kg y mismo filtro por fechaprecio (y, si vino, por material) que ese
    endpoint, para que la lista siempre coincida exacto con la barra que el
    usuario tocó. Mismas columnas extra que .../cliente_detalle (kg, precio de
    tarifa, es_por_kg, última vez que se actualizó el precio y última vez que
    se produjo la pieza) más Cliente, que acá sí hace falta -- a diferencia
    del drill-down de un cliente puntual, una barra mezcla piezas de todos."""
    if not _tiene_precios(user):
        return []
    meses = max(0, min(meses, 600))
    # Access directo: mismo patrón que dashboard_precio_kg_distribucion
    # (NULLIF -> división directa, ver comentario ahí).
    params: list = []
    filtro_fecha = ""
    if meses:
        # Exige precio actualizado Y pieza realmente producida en la misma
        # ventana -- ver el docstring de dashboard_precio_kg_distribucion
        # (Access actualiza precios en masa, así que fechaprecio solo no
        # alcanza para filtrar piezas obsoletas).
        filtro_fecha = ("AND ppr.fechaprecio >= DateAdd('m', ?, DateValue(Now()))"
                         " AND pup.ultima_produccion >= DateAdd('m', ?, DateValue(Now()))")
        params.append(-meses)
        params.append(-meses)
    filtro_material = ""
    if material:
        filtro_material = "AND np.CódDeAgregados = ?"
        params.append(material)

    rows = access_directo.ejecutar(f"""
        SELECT np.ID AS pieza_id, np.NombrePieza AS nombrepieza,
               np.CódigoPiezaPuestoPorCliente AS codigo_pieza,
               np.CódCliente AS codigo_cliente,
               IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) AS cliente_nombre,
               pz.peso_promedio AS peso_kg,
               ppr.precio AS precio_tarifa,
               ppr.es_por_kg,
               IIF(ppr.es_por_kg, ppr.precio, ppr.precio / pz.peso_promedio) AS precio_kg,
               ppr.fechaprecio,
               pup.ultima_produccion
        FROM (((NombreDePiezas np
            INNER JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID)
            LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
            LEFT JOIN Clientes c ON c.CódigoCliente = np.CódCliente)
            LEFT JOIN {_piezas_ultima_produccion_access()} pup ON pup.pieza_id = np.ID
        WHERE (ppr.es_por_kg OR pz.peso_promedio IS NOT NULL)
          {filtro_fecha}
          {filtro_material}
    """, params)

    # Mismos limites semiabiertos [desde, hasta) que arma
    # dashboard_precio_kg_distribucion al separar bajo_rango/bins/
    # sobre_rango -- si no, un valor empatado justo en un borde aparece en
    # el conteo de una barra pero en la lista de la de al lado. desde==hasta
    # es el caso degenerado (bin puntual, ver ese endpoint): matchea por
    # igualdad exacta en vez de rango.
    def _en_rango(v):
        if v is None:
            return False
        if desde is None:
            return v < hasta
        if hasta is None:
            return v >= desde
        if desde == hasta:
            return v == desde
        return desde <= v < hasta

    result = [dict(r) for r in rows if _en_rango(r["precio_kg"])]
    result.sort(key=lambda r: r["precio_kg"])
    return result


@app.get("/api/dashboard/precio_kg_distribucion/cliente_detalle")
def dashboard_precio_kg_distribucion_cliente_detalle(
    codigo: str = Query(...),
    meses: int = Query(12),
    material: Optional[str] = Query(None),
    user: Optional[dict] = Depends(_get_auth_user_optional),
):
    """Piezas con precio propio de UN cliente puntual (códcliente) -- drill-down
    de una de las líneas verdes de "top clientes" en el histograma de
    dashboard_precio_kg_distribucion. A diferencia de .../detalle (que lista
    piezas de todos los clientes en un rango de $/kg), acá se trae además el
    peso en kg y el precio de tarifa tal cual está cargado (precio_tarifa +
    es_por_kg, para que el front pueda rotular esa columna "$/kg" o "$/pieza"
    según corresponda) -- lo que el pedido original llama "kg de la pieza,
    precio, precio por kg". material (opcional), igual que en el endpoint
    principal: si el histograma está filtrado por material, la línea verde de
    este cliente representa su promedio DENTRO de ese material, así que el
    drill-down tiene que mostrar las mismas piezas y no todo su catálogo."""
    if not _tiene_precios(user):
        return []
    meses = max(0, min(meses, 600))
    # Access directo: mismo patrón que .../detalle.
    params: list = [codigo]
    filtro_fecha = ""
    if meses:
        # Exige precio actualizado Y pieza realmente producida en la misma
        # ventana -- ver el docstring de dashboard_precio_kg_distribucion.
        filtro_fecha = ("AND ppr.fechaprecio >= DateAdd('m', ?, DateValue(Now()))"
                         " AND pup.ultima_produccion >= DateAdd('m', ?, DateValue(Now()))")
        params.append(-meses)
        params.append(-meses)
    filtro_material = ""
    if material:
        filtro_material = "AND np.CódDeAgregados = ?"
        params.append(material)

    rows = access_directo.ejecutar(f"""
        SELECT np.ID AS pieza_id, np.NombrePieza AS nombrepieza,
               np.CódigoPiezaPuestoPorCliente AS codigo_pieza,
               pz.peso_promedio AS peso_kg,
               ppr.precio AS precio_tarifa,
               ppr.es_por_kg,
               IIF(ppr.es_por_kg, ppr.precio, ppr.precio / pz.peso_promedio) AS precio_kg,
               ppr.fechaprecio,
               pup.ultima_produccion
        FROM ((NombreDePiezas np
            INNER JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID)
            LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
            LEFT JOIN {_piezas_ultima_produccion_access()} pup ON pup.pieza_id = np.ID
        WHERE np.CódCliente = ?
          AND (ppr.es_por_kg OR pz.peso_promedio IS NOT NULL)
          {filtro_fecha}
          {filtro_material}
    """, params)

    result = [dict(r) for r in rows if r["precio_kg"] and r["precio_kg"] > 0]
    result.sort(key=lambda r: r["precio_kg"], reverse=True)
    return result


# IPC Nacional (INDEC, base dic-2016) vía la API pública de series de tiempo
# de datos.gob.ar -- confirmado con el usuario: quiere ajustar por inflación
# con un dato de una fuente oficial (mencionó BCRA/INDEC), no un % fijo
# inventado a mano. Esta serie es la que corresponde a "inflación" en sentido
# estricto (IPC), no el dólar -- son cosas relacionadas pero no lo mismo.
_IPC_INDEC_URL = ("https://apis.datos.gob.ar/series/api/series/"
                   "?ids=148.3_INIVELNAL_DICI_M_26&limit=1000&sort=asc&format=json")


def _sync_ipc_indec(conn) -> None:
    """Refresca _ipc_indec desde _IPC_INDEC_URL -- se llama on-demand desde
    get_dashboard_ipc en vez de en un scheduler aparte: la serie es mensual,
    así que alcanza con pedirla de nuevo cuando la ÚLTIMA VEZ QUE SE
    SINCRONIZÓ (sincronizado_en, no la fecha del dato en sí -- el IPC de un
    mes se publica varias semanas después de terminado ese mes, así que el
    dato más reciente SIEMPRE tiene más de 20 días si se mide contra su
    propia fecha, y eso resincronizaría en cada llamado) fue hace más de ~20
    días. Si la red falla (sin internet en esta PC en ese momento, el
    servicio caído, etc.) sigue sirviendo lo último que haya en caché sin
    romper el checkbox de ajuste por inflación -- nunca lanza."""
    ultimo = conn.execute("SELECT MAX(sincronizado_en) AS f FROM _ipc_indec").fetchone()
    if ultimo and ultimo["f"]:
        edad_dias = (datetime.now() - datetime.fromisoformat(ultimo["f"])).days
        if edad_dias < 20:
            return
    try:
        # datos.gob.ar devuelve 403 al User-Agent por defecto de urllib
        # ("Python-urllib/x.y") -- alcanza con mandar uno propio.
        req = urllib.request.Request(_IPC_INDEC_URL, headers={"User-Agent": "GNC-API/1.0 (Fundicion Jose Romero)"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
        log.warning("No se pudo sincronizar el IPC INDEC: %s", e)
        return
    ahora = datetime.now().isoformat()
    filas = [(f, v, ahora) for f, v in (payload.get("data") or []) if f and v is not None]
    if not filas:
        return
    conn.executemany(
        "INSERT INTO _ipc_indec (fecha, indice, sincronizado_en) VALUES (?, ?, ?) "
        "ON CONFLICT(fecha) DO UPDATE SET indice = excluded.indice, sincronizado_en = excluded.sincronizado_en",
        filas,
    )
    conn.commit()
    log.info("IPC INDEC sincronizado: %d meses", len(filas))


@app.get("/api/dashboard/ipc")
def dashboard_ipc():
    """Serie mensual del IPC Nacional (INDEC) -- alimenta el checkbox
    "Ajustar por inflación" del modo $ de Última actividad. Dato público
    (índice macroeconómico de INDEC, no información de precios propios de la
    empresa), no requiere el permiso 'precios'."""
    conn = get_db()
    try:
        _sync_ipc_indec(conn)
        rows = conn.execute("SELECT fecha, indice FROM _ipc_indec ORDER BY fecha").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/dashboard/ultima_actividad")
def dashboard_ultima_actividad(user: Optional[dict] = Depends(_get_auth_user_optional)):
    """Última vez que se coló algo para cada cliente y para cada modelo --
    alimenta la línea de tiempo del Dashboard: un punto por cliente/modelo,
    su fecha de última fundición en el eje X y (a elección del front) su
    cantidad, kg o $ históricos totales en el eje Y, mismo patrón de "modo"
    que ya usan pendiente_fundir/tendencia (piezas/kg/pesos). Sin filtro de
    fecha -- acá lo importante es ver TODO el historial, filtrarlo taparía
    justo lo que se busca.

    Mismo criterio de "producido" que usa dashboard_precio_kg_distribucion
    (MAX de FundiciónPorFecha.fecha entre los Trabajos correspondientes) pero
    agregado un nivel más arriba: por cliente (vía Pedidos) y por modelo (vía
    PiezasPorModelo, que puede vincular un modelo a varias piezas -- se suma
    entre todas). Clientes/modelos sin ninguna colada registrada no aparecen
    (no tienen fecha que mostrar en una línea de tiempo).

    kg_total/pesos_total usan el mismo peso/precio efectivo por pieza que
    dashboard_pendiente_fundir (peso de la variante exacta de la OT si existe,
    si no el promedio de la pieza; precio de tarifa ACTUAL, no el vigente al
    momento de cada colada -- Access no guarda ese historial, así que ningún
    reporte de este archivo puede reconstruirlo). pesos_total se redacta sin
    el permiso 'precios', igual que el resto de los campos "pesos_*"/"precio_*"."""
    # Access directo: mismo criterio (IIF en vez de CASE WHEN/COALESCE
    # anidado, subconsulta MIN(fecha) por fundición inline en vez de un JOIN
    # a una tabla quoteada). GROUP BY va por las columnas crudas detrás de
    # cada IIF (NombreFantasía/NombreCliente, CódigoModelo/NombreModelo) en
    # vez del alias -- mismo motivo que el ORDER BY de sin_peso: Jet/ACE no
    # resuelve un alias ahí y lo termina tratando como parámetro fantasma.
    _PESO_EFECTIVO_ACCESS = "IIF(pp.PesoPieza > 0, pp.PesoPieza, pz.peso_promedio)"
    _PRECIO_EFECTIVO_ACCESS = f"IIF(ppr.es_por_kg, ppr.precio * ({_PESO_EFECTIVO_ACCESS}), ppr.precio)"
    totales_sql = f"""
        SUM(IIF(t.cantidadproducida IS NULL, 0, t.cantidadproducida)) AS cantidad_total,
        SUM(IIF(t.cantidadproducida IS NULL, 0, t.cantidadproducida) * IIF({_PESO_EFECTIVO_ACCESS} IS NULL, 0, {_PESO_EFECTIVO_ACCESS})) AS kg_total,
        SUM(IIF(t.cantidadproducida IS NULL, 0, t.cantidadproducida) * IIF({_PRECIO_EFECTIVO_ACCESS} IS NULL, 0, {_PRECIO_EFECTIVO_ACCESS})) AS pesos_total
    """
    _FPF_MIN_ACCESS = "(SELECT CódFundición, Min(Fecha) AS fecha FROM FundiciónPorFecha GROUP BY CódFundición)"

    clientes = access_directo.ejecutar(f"""
        SELECT p.CódigoCliente AS codigo,
               IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) AS nombre,
               Max(fpf.fecha) AS ultima_produccion,
               {totales_sql}
        FROM ((((((( Pedidos p
            INNER JOIN ItemDetallePedido idp ON idp.idpedido = p.idpedido)
            INNER JOIN Trabajos t ON t.iditempedido = idp.iditempedido)
            INNER JOIN {_FPF_MIN_ACCESS} fpf ON fpf.CódFundición = t.CódFundición)
            INNER JOIN Clientes c ON c.CódigoCliente = p.CódigoCliente)
            LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
            LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.idpesopieza)
            LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
            LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
        WHERE fpf.fecha IS NOT NULL
        GROUP BY p.CódigoCliente, c.NombreFantasía, c.NombreCliente
    """)

    modelos = access_directo.ejecutar(f"""
        SELECT m.CódigoModelo AS codigo, m.NombreModelo AS nombre,
               Max(fpf.fecha) AS ultima_produccion,
               {totales_sql}
        FROM ((((((( Modelos m
            INNER JOIN PiezasPorModelo pm ON pm.CódModelo = m.CódigoModelo)
            INNER JOIN ItemDetallePedido idp ON idp.idpieza = pm.CódPieza)
            INNER JOIN Trabajos t ON t.iditempedido = idp.iditempedido)
            INNER JOIN {_FPF_MIN_ACCESS} fpf ON fpf.CódFundición = t.CódFundición)
            LEFT JOIN NombreDePiezas np ON np.ID = idp.idpieza)
            LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.idpesopieza)
            LEFT JOIN {_piezas_peso_access()} pz ON pz.pieza_id = np.ID)
            LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
        WHERE fpf.fecha IS NOT NULL
        GROUP BY m.CódigoModelo, m.NombreModelo
    """)

    result = {
        "clientes": [dict(r) for r in clientes],
        "modelos": [dict(r) for r in modelos],
    }
    if not _tiene_precios(user):
        _redactar_precios(result)
    return result


@app.post("/api/piezas/{pieza_id}/probeta_traccion")
def toggle_probeta_traccion(
    pieza_id: int, activar: bool = True, user: dict = Depends(_require_probeta_editar)
):
    return _toggle_alerta_calidad_pieza(pieza_id, "pide_probeta_traccion", activar)


@app.post("/api/piezas/{pieza_id}/dureza_lote")
def toggle_dureza_lote(
    pieza_id: int, activar: bool = True, user: dict = Depends(_require_probeta_editar)
):
    return _toggle_alerta_calidad_pieza(pieza_id, "pide_dureza_lote", activar)


def _toggle_alerta_calidad_pieza(pieza_id: int, campo: str, activar: bool) -> dict:
    if not _access_first("SELECT id FROM NombreDePiezas WHERE id = ?", (pieza_id,)):
        raise HTTPException(404, f"Pieza {pieza_id} no encontrada")
    _guardar_alerta_calidad_piezas([pieza_id], campo, activar)
    return {"pieza_id": pieza_id, campo: activar}


def _guardar_alerta_calidad_piezas(pieza_ids: Sequence[int], campo: str, activar: bool) -> None:
    if not pieza_ids:
        return
    conn = get_db()
    try:
        conn.executemany(f"""
            INSERT INTO _piezas_config (pieza_id, {campo})
            VALUES (?, ?)
            ON CONFLICT(pieza_id) DO UPDATE SET {campo} = excluded.{campo}
        """, [(id_pieza, int(activar)) for id_pieza in pieza_ids])
        conn.commit()
    finally:
        conn.close()


@app.get("/api/alertas/probeta_traccion")
def alertas_probeta_traccion(meses: int = 6):
    return _alertas_calidad_pendientes("pide_probeta_traccion", meses)


@app.get("/api/alertas/dureza_lote")
def alertas_dureza_lote():
    return _alertas_calidad_pendientes("pide_dureza_lote")


def _alertas_calidad_pendientes(campo: str, meses: int = 6) -> list[dict]:
    conn = get_db()
    try:
        pieza_ids = [r["pieza_id"] for r in conn.execute(
            f"SELECT pieza_id FROM _piezas_config WHERE {campo} = 1"
        ).fetchall()]
    finally:
        conn.close()
    if not pieza_ids:
        return []

    if campo == "pide_dureza_lote":
        # La medición sigue pendiente después de la fundición o del remito,
        # hasta que se cierre la OT. El estado del pedido y la fecha no la cierran.
        cerrados = ", ".join(f"'{estado}'" for estado in _ESTADOS_OT_CERRADOS)
        filtro = f"AND (t.estadotrabajo IS NULL OR UCase(Trim(t.estadotrabajo)) NOT IN ({cerrados}))"
    else:
        meses = max(1, min(meses, 60))
        filtro = f"""
          AND UCase(p.estadopedido) NOT IN ('K','D','A','B')
          AND UCase(idp.estadoitem) NOT IN ('K','D','A','B')
          AND (t.cantidadentregada IS NULL OR t.cantidadentregada = 0)
          AND (t.cantidadfundida IS NULL OR t.cantidadfundida = 0)
          AND (idp.fechadeentrega IS NULL
               OR idp.fechadeentrega >= DateAdd('m', {-meses}, Now()))
        """
    est = _est_map(None)
    rows = _consultar_ids_access(f"""
        SELECT
            np.id AS pieza_id,
            np.nombrepieza,
            np.códigopiezapuestoporcliente AS codigo_pieza,
            IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre,
            t.iditemtrabajo AS ot_id,
            t.estadotrabajo AS ot_estado,
            t.cantidad,
            t.cantidadaprobada,
            Format(idp.fechadeentrega, 'yyyy-mm-dd') AS fecha_entrega,
            t.códmaterial AS material_id,
            t.códdeagregados AS material_agregados,
            IIF(m1.norma IS NULL, tm.sobrenombrematerial, m1.norma) AS material_norma
        FROM (((((NombreDePiezas np
            INNER JOIN Clientes c ON c.códigocliente = np.códcliente)
            INNER JOIN ItemDetallePedido idp ON idp.idpieza = np.id)
            INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
            INNER JOIN Trabajos t ON t.iditempedido = idp.iditempedido)
            LEFT JOIN Materiales m1 ON CStr(m1.especificaciónmaterial) = t.códmaterial)
            LEFT JOIN TiposMaterial tm ON tm.códmaterial = CStr(t.códdeagregados)
        WHERE np.id IN ({{ids}})
          {filtro}
    """, pieza_ids)
    for d in rows:
        if d.get("fecha_entrega") == "":
            d["fecha_entrega"] = None  # Format(NULL,...) en Jet da '', no NULL
        code = d.get("ot_estado") or ""
        d["ot_estado"] = est.get(code, code) if code else None
    return sorted(rows, key=lambda d: (d["fecha_entrega"] or "", (d["nombrepieza"] or "").casefold()))


@app.post("/api/clientes/{codigo}/probeta_traccion")
def toggle_probeta_traccion_cliente(
    codigo: str, activar: bool = True, user: dict = Depends(_require_probeta_editar)
):
    return _toggle_alerta_calidad_cliente(codigo, "pide_probeta_traccion", activar)


@app.post("/api/clientes/{codigo}/dureza_lote")
def toggle_dureza_lote_cliente(
    codigo: str, activar: bool = True, user: dict = Depends(_require_probeta_editar)
):
    return _toggle_alerta_calidad_cliente(codigo, "pide_dureza_lote", activar)


def _toggle_alerta_calidad_cliente(codigo: str, campo: str, activar: bool) -> dict:
    cl = access_directo.ejecutar("SELECT códigocliente FROM Clientes WHERE códigocliente = ?", [codigo])
    if not cl:
        raise HTTPException(404, f"Cliente '{codigo}' no encontrado")
    pieza_ids = access_directo.ejecutar("SELECT id FROM NombreDePiezas WHERE códcliente = ?", [codigo])
    _guardar_alerta_calidad_piezas([r["id"] for r in pieza_ids], campo, activar)
    return {"cliente_id": codigo, "piezas_actualizadas": len(pieza_ids), campo: activar}


@app.get("/api/piezas_config")
def get_piezas_config():
    """Lista todas las piezas con configuración especial.
    Mixto (Fase 1): _piezas_config es propia, se resuelve el nombre/cliente
    contra Access aparte en vez de un solo JOIN."""
    conn = get_db()
    try:
        pc_rows = conn.execute(
            "SELECT pieza_id, pide_probeta_traccion, pide_dureza_lote FROM _piezas_config"
        ).fetchall()
    finally:
        conn.close()
    if not pc_rows:
        return []
    pieza_ids = [r["pieza_id"] for r in pc_rows]
    ph = ",".join("?" * len(pieza_ids))
    piezas = access_directo.ejecutar(f"""
        SELECT np.id, np.nombrepieza,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre
        FROM NombreDePiezas np INNER JOIN Clientes c ON c.códigocliente = np.códcliente
        WHERE np.id IN ({ph})
    """, pieza_ids)
    por_id = {p["id"]: p for p in piezas}
    result = []
    for r in pc_rows:
        p = por_id.get(r["pieza_id"])
        if not p:
            continue
        result.append({
            "pieza_id": r["pieza_id"],
            "nombrepieza": p["nombrepieza"],
            "cliente_nombre": p["cliente_nombre"],
            "pide_probeta_traccion": r["pide_probeta_traccion"],
            "pide_dureza_lote": r["pide_dureza_lote"],
        })
    result.sort(key=lambda d: d["nombrepieza"] or "")
    return result


@app.get("/api/kiosk/config")
def get_kiosk_config():
    conn = get_db()
    try:
        row = conn.execute("SELECT value FROM _kiosk_config WHERE key = 'config'").fetchone()
        default = {"interval": 60, "enabled": ["dash_vencidos","dash_proximos","dash_entregados","rechazos","evol_bar","evol_pct","evol_prod","ranking_rd","ranking_rep"]}
        return json.loads(row["value"]) if row else default
    finally:
        conn.close()


@app.put("/api/kiosk/config")
async def put_kiosk_config(request: Request):
    body = await request.json()
    conn = get_db()
    try:
        conn.execute("INSERT OR REPLACE INTO _kiosk_config (key, value) VALUES ('config', ?)", (json.dumps(body),))
        conn.commit()
        return body
    finally:
        conn.close()


# $/kg o $/pieza segun tipofacturación (ver piezas_precio) -- peso via
# pesoestablecido, igual fuente mas simple que ya usan estas dos funciones para
# kg (a diferencia de dashboard_pendiente_fundir, que resuelve peso por la
# variante exacta de PesosDePiezas). Sin pesoestablecido y tarifa por kg, no
# hay forma de pasar a precio por unidad -- esa fila no aporta a pesos_*.
_PRECIO_EFECTIVO_PESOESTABLECIDO = """
    CASE WHEN ppr.es_por_kg
         THEN (CASE WHEN np.pesoestablecido > 0 THEN ppr.precio * np.pesoestablecido END)
         ELSE ppr.precio END
"""

# Peso real de producción, igual a la query "Piezas" de Access (la que usan
# TODOS sus reportes de indicadores) -- NO es NombreDePiezas.CoefCompl (eso
# se descartó, confirmado que no lo usa ningún control del reporte). Es un
# multiplicador aparte, embebido directo en el SQL de esa query, según el
# sufijo del nombre de la pieza: "(AD)" x2, "(TR)" x3, si no x1. Validado
# exacto contra Access: para enero 2026 esto cierra 4125,2 -> 4898,0 kg
# (coincide al decimal con KgEntre del reporte). Requiere PesosDePiezas
# (alias pp) y NombreDePiezas (alias np) ya unidos en el FROM.
_PESO_EFECTIVO_ADTR_ACCESS = """
    IIF(np.nombrepieza LIKE '%(AD)', pp.pesopieza * 2,
        IIF(np.nombrepieza LIKE '%(TR)', pp.pesopieza * 3, pp.pesopieza))
"""


_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS = """
    IIF(ppr.es_por_kg, IIF(np.pesoestablecido > 0, ppr.precio * np.pesoestablecido, NULL), ppr.precio)
"""


def _calc_tendencia_anual(año_desde: int, año_hasta: int,
                           modo: str = "pedido") -> list[dict]:
    # Delivery trend via Pedidos.fechapedido (fechacargaot is NULL on ~85% of rows).
    # Sin "AND t.cantidadentregada > 0" -- ese filtro se usaba antes de que este
    # query trajera producidas: entregada/rechazada no cambian (sumar filas en
    # 0 no mueve un SUM), pero sacarlo es necesario para no perder producidas
    # de OTs que todavía no entregaron nada (aprobadas en stock, o 100%
    # rechazadas) -- confirmado con el usuario que "producida" tiene que ser
    # el total real, no solo el de OTs que ya entregaron algo.
    #
    # modo "pedido" (default): agrupa por fecha del pedido -- vista comercial
    # (cuándo se vendió/entregó). modo "colada": agrupa por fecha real de
    # colada (FundiciónPorFecha.Fecha) -- mismo eje que usa el reporte
    # Access rptIndicadoresHistoricos, para comparar contra planta en vez de
    # contra ventas. Una OT pedida en diciembre y colada en marzo cae en
    # años distintos según el modo -- confirmado con el usuario: las CANTIDADES
    # totales tienen que coincidir entre los dos modos (mismo dataset, solo
    # cambia el agrupamiento), y eso se verifica en _verificar_totales_tendencia.
    if modo == "colada":
        # Access directo -- igual estructura que el modo "pedido" (ver más abajo),
        # pero agrupado por la fecha real de colada (FundiciónPorFecha.Fecha) en
        # vez de Pedidos.FechaPedido, vía un join extra Trabajos->FundiciónPorFecha.
        # CódFundición es TEXT con padding de ceros inconsistente entre las dos
        # tablas (ej. '1822' vs '001822' para la misma colada, confirmado) --
        # comparar como texto plano pierde filas en silencio. Format(..., "000000")
        # normaliza sin el costo de CLng() (que cuelga al sidecar: nested-loop sin
        # índice usable contra las 73k filas de Trabajos; Format() resuelve lo
        # mismo en <1s, confirmado).
        trend_rows = access_directo.ejecutar(f"""
            SELECT Year(fpf.fecha) AS anio,
                   Sum(t.CantidadEntregada) AS entregadas,
                   Sum(t.CantidadRechazada) AS rechazadas,
                   Sum(t.CantidadProducida) AS producidas,
                   Round(Sum(t.CantidadEntregada * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PESO_EFECTIVO_ADTR_ACCESS}) * (IIF(LCase(sri.Descripción)='cantidad mal anotada', 0, 1))), 1) AS kg_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_producidas,
                   Round(Sum(t.CantidadEntregada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_producidas
            FROM (((((( Trabajos t
                INNER JOIN ItemDetallePedido idp ON t.IdItemPedido = idp.IdItemPedido)
                INNER JOIN Pedidos p ON idp.IdPedido = p.IdPedido)
                INNER JOIN (SELECT Format(CódFundición, "000000") AS cf, Min(Fecha) AS fecha FROM FundiciónPorFecha GROUP BY Format(CódFundición, "000000")) fpf ON fpf.cf = Format(t.CódFundición, "000000"))
                LEFT JOIN NombreDePiezas np ON idp.IdPieza = np.ID)
                LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.IdPesoPieza)
                LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID)
                LEFT JOIN SoluciónRechazoInterno sri ON sri.IdItemTrabajo = t.IdItemTrabajo
            WHERE fpf.fecha >= ? AND fpf.fecha < ?
            GROUP BY Year(fpf.fecha)
            ORDER BY Year(fpf.fecha)
        """, [f"{año_desde}-01-01", f"{año_hasta + 1}-01-01"])
        for r in trend_rows:
            r["año"] = str(r.pop("anio"))
    else:
        # modo "pedido" (default): Access directo -- ver _PESO_EFECTIVO_ADTR_ACCESS/
        # _PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS. Validado contra el espejo SQLite:
        # entregadas/rechazadas/producidas exactas a la unidad, pesos_* exactos al
        # centavo salvo ruido de punto flotante por orden de suma (irrelevante,
        # ~2 en 1.4 mil millones). La única diferencia real encontrada fue un
        # puñado de PesosDePiezas que el espejo tenía sin peso todavía y Access
        # ya tiene cargado -- drift esperado, Access manda (igual criterio que
        # el resto de los endpoints ya convertidos).
        trend_rows = access_directo.ejecutar(f"""
            SELECT Year(p.FechaPedido) AS anio,
                   Sum(t.CantidadEntregada) AS entregadas,
                   Sum(t.CantidadRechazada) AS rechazadas,
                   Sum(t.CantidadProducida) AS producidas,
                   Round(Sum(t.CantidadEntregada * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PESO_EFECTIVO_ADTR_ACCESS}) * (IIF(LCase(sri.Descripción)='cantidad mal anotada', 0, 1))), 1) AS kg_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_producidas,
                   Round(Sum(t.CantidadEntregada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_producidas
            FROM (((((Trabajos t
                INNER JOIN ItemDetallePedido idp ON t.IdItemPedido = idp.IdItemPedido)
                INNER JOIN Pedidos p ON idp.IdPedido = p.IdPedido)
                LEFT JOIN NombreDePiezas np ON idp.IdPieza = np.ID)
                LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.IdPesoPieza)
                LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID)
                LEFT JOIN SoluciónRechazoInterno sri ON sri.IdItemTrabajo = t.IdItemTrabajo
            WHERE p.FechaPedido >= ? AND p.FechaPedido < ?
            GROUP BY Year(p.FechaPedido)
            ORDER BY Year(p.FechaPedido)
        """, [f"{año_desde}-01-01", f"{año_hasta + 1}-01-01"])
        for r in trend_rows:
            r["año"] = str(r.pop("anio"))

    # Devueltas por año (ItemDevolución.Año, siempre Access directo -- no
    # depende de fecha_modo, es el mismo dato para los dos modos).
    dev_rows = access_directo.ejecutar(f"""
        SELECT id.Año AS anio,
               Sum(id.CantidadDevolución) AS devueltas,
               Round(Sum(id.CantidadDevolución * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_devueltas,
               Round(Sum(id.CantidadDevolución * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_devueltas
        FROM ((ItemDevolución id
            INNER JOIN PesosDePiezas pp ON id.CódPieza = pp.CódPieza)
            INNER JOIN NombreDePiezas np ON pp.NombreDePiezasId_ = np.ID)
            LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
        WHERE id.Año >= ? AND id.Año <= ?
        GROUP BY id.Año
        ORDER BY id.Año
    """, [año_desde, año_hasta])
    dev_map = {str(r["anio"]): r for r in dev_rows}

    tendencia = []
    for r in trend_rows:
        dv = dev_map.get(r["año"], {})
        entregadas = r["entregadas"] or 0
        devueltas = dv.get("devueltas") or 0
        kg_entregadas = r["kg_entregadas"] or 0.0
        kg_devueltas = dv.get("kg_devueltas") or 0.0
        pesos_entregadas = r["pesos_entregadas"] or 0.0
        pesos_devueltas = dv.get("pesos_devueltas") or 0.0
        producidas = r["producidas"] or 0
        kg_producidas = r["kg_producidas"] or 0.0
        rechazadas = r["rechazadas"] or 0
        tendencia.append({
            "año": r["año"],
            "entregadas": entregadas,
            "rechazadas": rechazadas,
            "producidas": producidas,
            "devueltas": devueltas,
            "neta": entregadas - devueltas,
            "kg_entregadas": kg_entregadas,
            "kg_rechazadas": r["kg_rechazadas"] or 0.0,
            "kg_producidas": kg_producidas,
            "kg_devueltas":  kg_devueltas,
            "kg_neta": round(kg_entregadas - kg_devueltas, 1),
            "pesos_entregadas": pesos_entregadas,
            "pesos_rechazadas": r["pesos_rechazadas"] or 0.0,
            "pesos_producidas": r["pesos_producidas"] or 0.0,
            "pesos_devueltas":  pesos_devueltas,
            "pesos_neta": round(pesos_entregadas - pesos_devueltas, 2),
            # rechazadas/producidas -- misma cuenta que ya usa analytics_rechazos
            # por pieza, acá agregada por año. producida = aprobada + rechazada
            # (confirmado contra los datos reales: 94% de coincidencia exacta,
            # mucho más consistente que entregada+rechazada, que solo coincide
            # 86% porque entregada va atrasada respecto de lo ya aprobado).
            "pct_rechazo": round(rechazadas / producidas * 100, 2) if producidas else 0,
            "pct_rechazo_kg": round((r["kg_rechazadas"] or 0.0) / kg_producidas * 100, 2) if kg_producidas else 0,
        })
    return tendencia


def _calc_tendencia_mensual(año_desde: int, año_hasta: int,
                             modo: str = "pedido") -> list[dict]:
    # Sin "AND t.cantidadentregada > 0" -- mismo motivo que en _calc_tendencia_anual.
    # modo "pedido"/"colada": los dos van por Access directo (ver comentario en
    # _calc_tendencia_anual).
    if modo == "colada":
        # Access directo -- misma normalización de padding de CódFundición que
        # en _calc_tendencia_anual (Format(..., "000000") en vez de CLng(), ver
        # comentario ahí).
        rows = access_directo.ejecutar(f"""
            SELECT Year(fpf.fecha) AS anio, Month(fpf.fecha) AS mes,
                   Sum(t.CantidadEntregada) AS entregadas,
                   Sum(t.CantidadRechazada) AS rechazadas,
                   Sum(t.CantidadProducida) AS producidas,
                   Round(Sum(t.CantidadEntregada * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PESO_EFECTIVO_ADTR_ACCESS}) * (IIF(LCase(sri.Descripción)='cantidad mal anotada', 0, 1))), 1) AS kg_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_producidas,
                   Round(Sum(t.CantidadEntregada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_producidas
            FROM (((((( Trabajos t
                INNER JOIN ItemDetallePedido idp ON t.IdItemPedido = idp.IdItemPedido)
                INNER JOIN Pedidos p ON idp.IdPedido = p.IdPedido)
                INNER JOIN (SELECT Format(CódFundición, "000000") AS cf, Min(Fecha) AS fecha FROM FundiciónPorFecha GROUP BY Format(CódFundición, "000000")) fpf ON fpf.cf = Format(t.CódFundición, "000000"))
                LEFT JOIN NombreDePiezas np ON idp.IdPieza = np.ID)
                LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.IdPesoPieza)
                LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID)
                LEFT JOIN SoluciónRechazoInterno sri ON sri.IdItemTrabajo = t.IdItemTrabajo
            WHERE fpf.fecha >= ? AND fpf.fecha < ?
            GROUP BY Year(fpf.fecha), Month(fpf.fecha)
            ORDER BY Year(fpf.fecha), Month(fpf.fecha)
        """, [f"{año_desde}-01-01", f"{año_hasta + 1}-01-01"])
        for r in rows:
            r["año"] = str(r.pop("anio"))
    else:
        # Access directo -- misma traducción que en _calc_tendencia_anual.
        rows = access_directo.ejecutar(f"""
            SELECT Year(p.FechaPedido) AS anio, Month(p.FechaPedido) AS mes,
                   Sum(t.CantidadEntregada) AS entregadas,
                   Sum(t.CantidadRechazada) AS rechazadas,
                   Sum(t.CantidadProducida) AS producidas,
                   Round(Sum(t.CantidadEntregada * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PESO_EFECTIVO_ADTR_ACCESS}) * (IIF(LCase(sri.Descripción)='cantidad mal anotada', 0, 1))), 1) AS kg_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_producidas,
                   Round(Sum(t.CantidadEntregada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_entregadas,
                   Round(Sum(t.CantidadRechazada * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_rechazadas,
                   Round(Sum(t.CantidadProducida * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_producidas
            FROM (((((Trabajos t
                INNER JOIN ItemDetallePedido idp ON t.IdItemPedido = idp.IdItemPedido)
                INNER JOIN Pedidos p ON idp.IdPedido = p.IdPedido)
                LEFT JOIN NombreDePiezas np ON idp.IdPieza = np.ID)
                LEFT JOIN PesosDePiezas pp ON pp.CódPieza = t.IdPesoPieza)
                LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID)
                LEFT JOIN SoluciónRechazoInterno sri ON sri.IdItemTrabajo = t.IdItemTrabajo
            WHERE p.FechaPedido >= ? AND p.FechaPedido < ?
            GROUP BY Year(p.FechaPedido), Month(p.FechaPedido)
            ORDER BY Year(p.FechaPedido), Month(p.FechaPedido)
        """, [f"{año_desde}-01-01", f"{año_hasta + 1}-01-01"])
        for r in rows:
            r["año"] = str(r.pop("anio"))

    # Devueltas por (año, semana) -- Access directo, no depende de fecha_modo
    # (mismo dato para los dos modos, ver _calc_tendencia_anual).
    dev_rows = access_directo.ejecutar(f"""
        SELECT id.Año AS año, id.Semana AS semana,
               Sum(id.CantidadDevolución) AS devueltas,
               Round(Sum(id.CantidadDevolución * ({_PESO_EFECTIVO_ADTR_ACCESS})), 1) AS kg_devueltas,
               Round(Sum(id.CantidadDevolución * ({_PRECIO_EFECTIVO_PESOESTABLECIDO_ACCESS})), 2) AS pesos_devueltas
        FROM ((ItemDevolución id
            INNER JOIN PesosDePiezas pp ON id.CódPieza = pp.CódPieza)
            INNER JOIN NombreDePiezas np ON pp.NombreDePiezasId_ = np.ID)
            LEFT JOIN {_piezas_precio_access()} ppr ON ppr.pieza_id = np.ID
        WHERE id.Año >= ? AND id.Año <= ?
        GROUP BY id.Año, id.Semana
    """, [año_desde, año_hasta])

    dev_map: dict[str, dict] = {}
    for dv in dev_rows:
        try:
            ym = _week_to_month(int(dv["año"]), int(dv["semana"]))
        except Exception:
            continue
        acc = dev_map.setdefault(ym, {"devueltas": 0, "kg_devueltas": 0.0, "pesos_devueltas": 0.0})
        acc["devueltas"] += dv["devueltas"] or 0
        acc["kg_devueltas"] += dv["kg_devueltas"] or 0.0
        acc["pesos_devueltas"] += dv["pesos_devueltas"] or 0.0

    resultado = []
    for r in rows:
        d = dict(r)
        d["entregadas"] = d["entregadas"] or 0
        d["rechazadas"] = d["rechazadas"] or 0
        d["producidas"] = d["producidas"] or 0
        ym = f'{d["año"]}-{d["mes"]:02d}'
        dv = dev_map.get(ym, {"devueltas": 0, "kg_devueltas": 0.0, "pesos_devueltas": 0.0})
        d["devueltas"] = dv["devueltas"]
        d["kg_devueltas"] = dv["kg_devueltas"]
        d["pesos_devueltas"] = dv["pesos_devueltas"]
        d["neta"] = d["entregadas"] - dv["devueltas"]
        d["kg_neta"] = round((d["kg_entregadas"] or 0.0) - dv["kg_devueltas"], 1)
        d["pesos_neta"] = round((d["pesos_entregadas"] or 0.0) - dv["pesos_devueltas"], 2)
        resultado.append(d)
    return resultado


def _año_range_defaults(desde: Optional[int], hasta: Optional[int]) -> tuple[int, int]:
    año_actual = datetime.now().year
    hasta = hasta if hasta is not None else año_actual
    desde = desde if desde is not None else hasta - 4
    if desde > hasta:
        desde, hasta = hasta, desde
    return desde, hasta


def _mes_range_defaults(desde: Optional[str], hasta: Optional[str]) -> tuple[str, str]:
    """Rango "YYYY-MM" -- desde/hasta llegan de un <input type=month>. Default:
    últimos 24 meses hasta el mes actual, mismo default que tenía el combo
    "meses" que reemplaza."""
    mes_actual = datetime.now().strftime("%Y-%m")
    hasta = hasta if hasta else mes_actual
    if desde:
        desde_final = desde
    else:
        y, m = (int(x) for x in hasta.split("-"))
        m -= 23
        while m <= 0:
            m += 12
            y -= 1
        desde_final = f"{y:04d}-{m:02d}"
    if desde_final > hasta:
        desde_final, hasta = hasta, desde_final
    return desde_final, hasta


@app.get("/api/analytics/overview")
def analytics_overview(desde: Optional[int] = Query(None), hasta: Optional[int] = Query(None),
                        fecha_modo: str = Query("pedido", pattern="^(pedido|colada)$"),
                        user: Optional[dict] = Depends(_get_auth_user_optional)):
    conn = get_db()
    try:
        año_actual = datetime.now().year
        rango_desde, rango_hasta = _año_range_defaults(desde, hasta)
        tendencia = _calc_tendencia_anual(rango_desde, rango_hasta, fecha_modo)

        # KPIs del año en curso: independientes del rango elegido para el gráfico de tendencia
        año_ent = año_dev = 0
        for r in _calc_tendencia_anual(año_actual, año_actual):
            año_ent = r["entregadas"]
            año_dev = r["devueltas"]

        # Top 10 clients (last 2 years) — Access directo. TOP en vez de LIMIT,
        # c.NombreCliente/NombreFantasía repetidos en el GROUP BY (Jet exige
        # toda columna no agregada ahí, ver analytics_clientes).
        top = access_directo.ejecutar("""
            SELECT TOP 10
                   p.CódigoCliente as codigo,
                   c.NombreCliente as nombre,
                   IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) as fantasia,
                   Sum(t.CantidadEntregada) as entregadas
            FROM ((Trabajos t
                INNER JOIN ItemDetallePedido idp ON t.IdItemPedido = idp.IdItemPedido)
                INNER JOIN Pedidos p ON idp.IdPedido = p.IdPedido)
                INNER JOIN Clientes c ON p.CódigoCliente = c.CódigoCliente
            WHERE p.FechaPedido >= ? AND t.CantidadEntregada > 0
            GROUP BY p.CódigoCliente, c.NombreCliente, c.NombreFantasía
            ORDER BY Sum(t.CantidadEntregada) DESC
        """, [f"{año_actual - 1}-01-01"])

        n_tablas = len(_catalogo_explorador(conn))
        tasa = round(año_dev / año_ent * 100, 2) if año_ent else 0

        resultado = {
            "año_actual": año_actual,
            "entregadas_año": año_ent,
            "devueltas_año": año_dev,
            "tasa_devolucion": tasa,
            "tendencia": tendencia,
            "tendencia_desde": rango_desde,
            "tendencia_hasta": rango_hasta,
            "tendencia_modo": fecha_modo,
            "top_clientes": top,
            "n_tablas": n_tablas,
        }
        if not _tiene_precios(user):
            _redactar_precios(resultado)
        return resultado
    finally:
        conn.close()


@app.get("/api/analytics/tendencia_mensual")
def analytics_tendencia_mensual(desde: Optional[int] = Query(None), hasta: Optional[int] = Query(None),
                                 fecha_modo: str = Query("pedido", pattern="^(pedido|colada)$"),
                                 user: Optional[dict] = Depends(_get_auth_user_optional)):
    rango_desde, rango_hasta = _año_range_defaults(desde, hasta)
    resultado = _calc_tendencia_mensual(rango_desde, rango_hasta, fecha_modo)
    if not _tiene_precios(user):
        _redactar_precios(resultado)
    return resultado


@app.get("/api/analytics/tendencia/anos")
def analytics_tendencia_anos():
    """Access directo (Fase 1: puro_access simple). Orden en Python -- Jet/ACE
    rechaza ORDER BY sobre un alias junto con SELECT DISTINCT en la misma
    consulta, y la lista es demasiado chica para que importe el orden en SQL."""
    año_actual = datetime.now().year
    rows = access_directo.ejecutar("""
        SELECT DISTINCT Year(fechapedido) AS y
        FROM Pedidos
        WHERE fechapedido IS NOT NULL
          AND Year(fechapedido) BETWEEN 1990 AND ?
    """, [año_actual])
    return {"años": sorted(r["y"] for r in rows), "año_actual": año_actual}


_MESES_ES = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
             "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]


@app.get("/api/analytics/tendencia/export")
def analytics_tendencia_export(
    modo: str = Query("anual", pattern="^(anual|mensual)$"),
    fecha_modo: str = Query("pedido", pattern="^(pedido|colada)$"),
    desde: Optional[int] = Query(None),
    hasta: Optional[int] = Query(None),
    user: Optional[dict] = Depends(_get_auth_user_optional),
):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    import io

    # A diferencia de _redactar_precios (que pisa campos de un dict/JSON), acá
    # el $ son columnas enteras de la planilla -- sin el permiso 'precios' se
    # arman directamente sin esas columnas, en vez de exportarlas vacías.
    con_precios = _tiene_precios(user)

    rango_desde, rango_hasta = _año_range_defaults(desde, hasta)
    rango_txt = str(rango_desde) if rango_desde == rango_hasta else f"{rango_desde}-{rango_hasta}"
    wb = Workbook()
    ws = wb.active

    if modo == "mensual":
        ws.title = "Tendencia mensual"
        header = ["Año", "Mes", "Producidas", "Entregadas", "Rechazadas", "Devueltas (aprox.)", "Entregadas - Devueltas",
                  "Kg producidas", "Kg entregadas", "Kg rechazadas", "Kg devueltas (aprox.)", "Kg entregadas - Kg devueltas"]
        if con_precios:
            header += ["$ producidas (precio vigente)", "$ entregadas (precio vigente)", "$ rechazadas (precio vigente)",
                       "$ devueltas (aprox., precio vigente)", "$ entregadas - $ devueltas (precio vigente)"]
        ws.append(header)
        for r in _calc_tendencia_mensual(rango_desde, rango_hasta, fecha_modo):
            fila = [
                int(r["año"]), _MESES_ES[r["mes"] - 1],
                r["producidas"], r["entregadas"], r["rechazadas"], r["devueltas"], r["neta"],
                r["kg_producidas"] or 0.0, r["kg_entregadas"] or 0.0, r["kg_rechazadas"] or 0.0, r["kg_devueltas"] or 0.0, r["kg_neta"] or 0.0,
            ]
            if con_precios:
                fila += [r["pesos_producidas"] or 0.0, r["pesos_entregadas"] or 0.0, r["pesos_rechazadas"] or 0.0,
                         r["pesos_devueltas"] or 0.0, r["pesos_neta"] or 0.0]
            ws.append(fila)
        filename = f"tendencia_mensual_{rango_txt}.xlsx"
    else:
        ws.title = "Tendencia anual"
        header = ["Año", "Producidas", "Entregadas", "Rechazadas", "% Rechazo", "Devueltas", "Entregadas - Devueltas",
                  "Kg producidas", "Kg entregadas", "Kg rechazadas", "Kg devueltas", "Kg entregadas - Kg devueltas"]
        if con_precios:
            header += ["$ producidas (precio vigente)", "$ entregadas (precio vigente)", "$ rechazadas (precio vigente)",
                       "$ devueltas (precio vigente)", "$ entregadas - $ devueltas (precio vigente)"]
        ws.append(header)
        for r in _calc_tendencia_anual(rango_desde, rango_hasta, fecha_modo):
            fila = [
                int(r["año"]), r["producidas"], r["entregadas"], r["rechazadas"], r["pct_rechazo"], r["devueltas"], r["neta"],
                r["kg_producidas"], r["kg_entregadas"], r["kg_rechazadas"], r["kg_devueltas"], r["kg_neta"],
            ]
            if con_precios:
                fila += [r["pesos_producidas"], r["pesos_entregadas"], r["pesos_rechazadas"], r["pesos_devueltas"], r["pesos_neta"]]
            ws.append(fila)
        filename = f"tendencia_anual_{rango_txt}.xlsx"

    for cell in ws[1]:
        cell.font = Font(bold=True)
    for col_cells in ws.columns:
        width = max((len(str(c.value)) for c in col_cells if c.value is not None), default=10)
        ws.column_dimensions[col_cells[0].column_letter].width = max(10, width + 2)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/analytics/clientes")
def analytics_clientes(search: Optional[str] = Query(None)):
    """Access directo (Fase 1: puro_access media) -- Jet exige GROUP BY
    estricto (toda columna no agregada tiene que estar en el GROUP BY,
    a diferencia de SQLite que lo permite con solo la PK)."""
    where = ""
    params: list = []
    if search and search.strip():
        like = f"%{search.strip()}%"
        where = " WHERE c.nombrecliente LIKE ? OR c.nombrefantasía LIKE ? OR c.códigocliente LIKE ?"
        params = [like, like, like]
    return access_directo.ejecutar(f"""
        SELECT c.códigocliente as codigo,
               c.nombrecliente as nombre,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as fantasia,
               COUNT(np.id) as n_piezas
        FROM Clientes c
        LEFT JOIN NombreDePiezas np ON np.códcliente = c.códigocliente
        {where}
        GROUP BY c.códigocliente, c.nombrecliente, c.nombrefantasía
        ORDER BY c.nombrecliente
    """, params)


@app.get("/api/analytics/mejores_clientes")
def analytics_mejores_clientes(
    date_from: Optional[str] = Query(default=None),
    date_to:   Optional[str] = Query(default=None),
):
    # Access directo. n_pedidos usa EXISTS en vez de un derived table con
    # SELECT DISTINCT correlacionado dos niveles afuera -- confirmado que ese
    # patrón pierde la correlación con el driver OleDb de este sidecar (el
    # motor lo trata como un parámetro sin valor, no como columna externa) y
    # tira "no se han especificado valores para los parámetros requeridos" sin
    # ninguna pista de que el problema es la anidación. EXISTS correlaciona un
    # solo nivel por vez (c -> p2, p2 -> el EXISTS de adentro) y sí funciona.
    date_filter = ""
    params: list = []
    sub_filter = ""
    sub_params: list = []
    if date_from:
        date_filter += " AND p.FechaPedido >= ?"
        params.append(date_from)
        sub_filter += " AND p2.FechaPedido >= ?"
        sub_params.append(date_from)
    if date_to:
        date_filter += " AND p.FechaPedido <= ?"
        params.append(date_to)
        sub_filter += " AND p2.FechaPedido <= ?"
        sub_params.append(date_to)
    rows = access_directo.ejecutar(f"""
        SELECT
            c.CódigoCliente AS codigo,
            IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) AS nombre,
            (SELECT Count(*) FROM Pedidos p2
                WHERE p2.CódigoCliente = c.CódigoCliente{sub_filter}
                  AND EXISTS (SELECT 1 FROM ItemDetallePedido idp2
                              INNER JOIN Trabajos t2 ON t2.IdItemPedido = idp2.IdItemPedido
                              WHERE idp2.IdPedido = p2.IdPedido AND t2.CantidadEntregada > 0)
            ) AS n_pedidos,
            Max(p.FechaPedido) AS ultimo_pedido,
            Sum(t.CantidadEntregada) AS tot_entregada,
            Round(Sum(IIF(np.PesoEstablecido IS NOT NULL AND np.PesoEstablecido > 0,
                          t.CantidadEntregada * np.PesoEstablecido, 0)), 1) AS tot_kg
        FROM (((Clientes c
            INNER JOIN Pedidos p ON p.CódigoCliente = c.CódigoCliente)
            INNER JOIN ItemDetallePedido idp ON idp.IdPedido = p.IdPedido)
            INNER JOIN NombreDePiezas np ON np.ID = idp.IdPieza)
            INNER JOIN Trabajos t ON t.IdItemPedido = idp.IdItemPedido
        WHERE t.CantidadEntregada > 0{date_filter}
        GROUP BY c.CódigoCliente, c.NombreCliente, c.NombreFantasía
        HAVING Sum(t.CantidadEntregada) > 0
        ORDER BY Sum(t.CantidadEntregada) DESC
    """, sub_params + params)
    data = rows
    for r in data:
        up = r.get("ultimo_pedido")
        r["ultimo_pedido"] = up[:10] if up else up
        r["tot_kg"] = r["tot_kg"] or 0.0
    grand_total    = sum(r["tot_entregada"] for r in data) or 1
    grand_total_kg = sum(r["tot_kg"]        for r in data) or 1
    for r in data:
        r["pct"]    = round(r["tot_entregada"] / grand_total    * 100, 2)
        r["pct_kg"] = round(r["tot_kg"]        / grand_total_kg * 100, 2)
    return data


@app.get("/api/analytics/rechazos")
def analytics_rechazos(
    date_from: Optional[str] = Query(default=None),
    date_to:   Optional[str] = Query(default=None),
):
    # Access directo. fallo_rows_rech agrupa por el texto libre de
    # sri.Descripción -- Jet/ACE compara texto sin distinguir mayúsculas/
    # acentos por default (a diferencia de SQLite, que es case-sensitive), así
    # que variantes históricas tipeadas distinto ("Frio"/"frio"/"Fria") quedan
    # fusionadas en una sola fila acá donde en el espejo SQLite salían
    # separadas -- confirmado comparando ambos motores: afecta solo texto
    # viejo (datos de 2026 cierran exacto), nunca las cantidades de
    # piece_rows (esas coinciden al número exacto en todo el historial).
    date_filter = ""
    params: list = []
    if date_from:
        date_filter += " AND p.FechaPedido >= ?"
        params.append(date_from)
    if date_to:
        date_filter += " AND p.FechaPedido <= ?"
        params.append(date_to)

    piece_rows = access_directo.ejecutar(f"""
        SELECT
            c.CódigoCliente AS codigo,
            IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) AS nombre,
            np.ID AS idpieza, np.NombrePieza AS pieza_nombre,
            np.CódigoPiezaPuestoPorCliente AS pieza_codigo,
            Sum(t.CantidadRechazada) AS tot_rechazada,
            Sum(t.CantidadProducida) AS tot_producida,
            Sum(t.CantidadEntregada) AS tot_entregada
        FROM (((Clientes c
            INNER JOIN Pedidos p ON p.CódigoCliente = c.CódigoCliente)
            INNER JOIN ItemDetallePedido idp ON idp.IdPedido = p.IdPedido)
            INNER JOIN NombreDePiezas np ON np.ID = idp.IdPieza)
            INNER JOIN Trabajos t ON t.IdItemPedido = idp.IdItemPedido
        WHERE t.CantidadRechazada > 0{date_filter}
        GROUP BY c.CódigoCliente, c.NombreCliente, c.NombreFantasía, np.ID, np.NombrePieza, np.CódigoPiezaPuestoPorCliente
        HAVING Sum(t.CantidadRechazada) > 0
        ORDER BY c.CódigoCliente, Sum(t.CantidadRechazada) DESC
    """, params)

    fallo_rows_rech = access_directo.ejecutar(f"""
        SELECT
            c.CódigoCliente AS codigo,
            idp.IdPieza AS idpieza,
            sri.Descripción AS descripcion,
            Count(*) AS ocurrencias,
            Max(Mid(t.FechaCargaOT, 1, 10)) AS ultima_fecha
        FROM ((SoluciónRechazoInterno sri
            INNER JOIN Trabajos t ON t.IdItemTrabajo = sri.IdItemTrabajo)
            INNER JOIN ItemDetallePedido idp ON idp.IdItemPedido = t.IdItemPedido)
            INNER JOIN (Pedidos p INNER JOIN Clientes c ON c.CódigoCliente = p.CódigoCliente) ON p.IdPedido = idp.IdPedido
        WHERE sri.Descripción IS NOT NULL
          AND Trim(sri.Descripción) NOT IN ('', '--'){date_filter}
        GROUP BY c.CódigoCliente, idp.IdPieza, sri.Descripción
        ORDER BY c.CódigoCliente, idp.IdPieza, Count(*) DESC
    """, params)

    clients: dict = {}
    for r in piece_rows:
        cod = r["codigo"]
        if cod not in clients:
            clients[cod] = {"codigo": cod, "nombre": r["nombre"],
                            "tot_rechazada": 0, "tot_producida": 0, "tot_entregada": 0, "piezas": {}}
        c = clients[cod]
        c["tot_rechazada"] += r["tot_rechazada"]
        c["tot_producida"]  += r["tot_producida"]
        c["tot_entregada"]  += r["tot_entregada"]
        c["piezas"][r["idpieza"]] = {
            "idpieza":      r["idpieza"],
            "nombre":       r["pieza_nombre"],
            "codigo":       r["pieza_codigo"],
            "tot_rechazada": r["tot_rechazada"],
            "tot_producida": r["tot_producida"],
            "tot_entregada": r["tot_entregada"],
            "fallos": [],
        }

    for r in fallo_rows_rech:
        cod, pid = r["codigo"], r["idpieza"]
        if cod in clients and pid in clients[cod]["piezas"]:
            clients[cod]["piezas"][pid]["fallos"].append(
                {"descripcion": r["descripcion"], "ocurrencias": r["ocurrencias"],
                 "ultima_fecha": r["ultima_fecha"]}
            )

    result = []
    for c in clients.values():
        c["pct_rechazo"] = round(
            c["tot_rechazada"] / c["tot_producida"] * 100, 2
        ) if c["tot_producida"] else 0
        piezas = sorted(c["piezas"].values(), key=lambda x: x["tot_rechazada"], reverse=True)
        for p in piezas:
            p["pct_of_client"] = round(
                p["tot_rechazada"] / c["tot_rechazada"] * 100, 1
            ) if c["tot_rechazada"] else 0
            p["pct_rechazo"] = round(
                p["tot_rechazada"] / p["tot_producida"] * 100, 1
            ) if p["tot_producida"] else 0
            tot_g = sum(g["ocurrencias"] for g in p["fallos"])
            for g in p["fallos"]:
                g["pct"] = round(g["ocurrencias"] / tot_g * 100, 1) if tot_g else 0
        c["piezas"] = piezas
        result.append(c)

    result.sort(key=lambda x: x["tot_rechazada"], reverse=True)
    return result


@app.get("/api/analytics/rechazos_moldeador")
def analytics_rechazos_moldeador(anio_desde: int = Query(default=2024)):
    """Access directo (Fase 1: puro_access media) -- HAVING <alias> tiene la
    misma restricción que ORDER BY <alias> en Jet cuando el alias es de un
    agregado: hay que repetir la expresión real. El subquery derivado
    (FROM (SELECT ...) fpf) sí funciona sin cambios.

    CódFundición tiene padding de ceros inconsistente entre Trabajos y
    FundiciónPorFecha (ej. '1822' vs '001822') -- comparar como texto plano
    pierde filas en silencio (confirmado: +502 producidas desde 2024 al
    normalizar). Format(..., "000000") normaliza sin el costo de CLng()
    (que cuelga al sidecar en un join sin índice usable)."""
    rows = access_directo.ejecutar("""
        SELECT r.códigoresponsable as cod,
               r.apellidoynombreresponsable as nombre,
               SUM(t.cantidadrechazada) as rechazadas,
               SUM(t.cantidadreparada)  as reparadas,
               SUM(t.cantidadproducida) as producidas
        FROM (Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf
                ON fpf.cf = Format(t.códfundición, "000000"))
            INNER JOIN Responsables r ON r.códigoresponsable = t.códigoresponsable1
        WHERE fpf.fecha >= ?
          AND t.códfundición IS NOT NULL
          AND t.códigoresponsable1 NOT IN (-90,-91,-92,-93,-94,300)
          AND (r.códsector < 2 OR r.códsector = 6)
        GROUP BY r.códigoresponsable, r.apellidoynombreresponsable
        HAVING SUM(t.cantidadrechazada) > 0
        ORDER BY SUM(t.cantidadrechazada) DESC
    """, [f"{anio_desde}-01-01"])
    result = []
    for r in rows:
        prod = r["producidas"] or 0
        rech = r["rechazadas"] or 0
        rep  = r["reparadas"]  or 0
        result.append({
            "cod":        r["cod"],
            "nombre":     r["nombre"],
            "producidas": prod,
            "rechazadas": rech,
            "reparadas":  rep,
            "pct_rechazo":   round(rech / prod * 100, 2) if prod else 0,
            "pct_reparacion": round(rep / prod * 100, 2) if prod else 0,
        })
    return result


@app.get("/api/analytics/devoluciones")
def analytics_devoluciones(
    date_from: Optional[str] = Query(default=None),
    date_to:   Optional[str] = Query(default=None),
):
    # Access directo. fallo_rows (SoluciónDevolución.Descripción) tiene el
    # mismo merge por case/acento histórico que fallo_rows_rech en
    # analytics_rechazos -- ver comentario ahí, misma causa, mismo alcance
    # (solo texto viejo, piece_rows/ent_rows cierran exacto en todo el
    # historial).
    #
    # Filtro para ItemDevolución: usar (año*100 + semana) para precisión semanal.
    # Evita incluir semanas del mismo año que caen fuera del rango pedido.
    def _iso_week_key(date_str: str) -> int:
        d = date_cls.fromisoformat(date_str[:10])
        iso_year, iso_week, _ = d.isocalendar()
        return iso_year * 100 + iso_week

    yf = ""
    params_p: list = []
    params_f: list = []
    if date_from:
        yf += " AND (id.Año * 100 + id.Semana) >= ?"
        params_p.append(_iso_week_key(date_from))
        params_f.append(_iso_week_key(date_from))
    if date_to:
        yf += " AND (id.Año * 100 + id.Semana) <= ?"
        params_p.append(_iso_week_key(date_to))
        params_f.append(_iso_week_key(date_to))

    # Usar CódPieza → PesosDePiezas → NombreDePiezas (cobertura 100%).
    # SoluciónDevolución solo cubre ~80-90% de los registros; los más recientes
    # aún no tienen SD cargada en Access, por lo que se pierden con el JOIN anterior.
    piece_rows = access_directo.ejecutar(f"""
        SELECT
            np.CódCliente AS codigo,
            IIF(c.NombreFantasía IS NULL, c.NombreCliente, c.NombreFantasía) AS nombre,
            np.ID AS idpieza, np.NombrePieza AS pieza_nombre,
            np.CódigoPiezaPuestoPorCliente AS pieza_codigo,
            Sum(id.CantidadDevolución) AS tot_devuelta
        FROM ((ItemDevolución id
            INNER JOIN PesosDePiezas pp ON pp.CódPieza = id.CódPieza)
            INNER JOIN NombreDePiezas np ON np.ID = pp.NombreDePiezasId_)
            INNER JOIN Clientes c ON c.CódigoCliente = np.CódCliente
        WHERE 1=1{yf}
        GROUP BY np.CódCliente, np.ID, np.NombrePieza, np.CódigoPiezaPuestoPorCliente, c.NombreFantasía, c.NombreCliente
        HAVING Sum(id.CantidadDevolución) > 0
        ORDER BY np.CódCliente, Sum(id.CantidadDevolución) DESC
    """, params_p)

    # Fallos: SoluciónDevolución sigue siendo la fuente de descripciones,
    # pero la pieza se identifica via CódPieza para consistencia con piece_rows.
    fallo_rows = access_directo.ejecutar(f"""
        SELECT
            np.CódCliente AS codigo,
            np.ID AS idpieza,
            sd.Descripción AS descripcion,
            Count(*) AS ocurrencias,
            Max(id.Año * 100 + id.Semana) AS ultimo_yw
        FROM ((SoluciónDevolución sd
            INNER JOIN ItemDevolución id ON id.IdDevol = sd.IdDevol)
            INNER JOIN PesosDePiezas pp ON pp.CódPieza = id.CódPieza)
            INNER JOIN NombreDePiezas np ON np.ID = pp.NombreDePiezasId_
        WHERE sd.Descripción IS NOT NULL
          AND Trim(sd.Descripción) NOT IN ('', '--'){yf}
        GROUP BY np.CódCliente, np.ID, sd.Descripción
        ORDER BY np.CódCliente, np.ID, Count(*) DESC
    """, params_f)

    # Entregadas por cliente+pieza: usar fechas exactas igual que rechazos
    ent_yf = ""
    ent_params: list = []
    if date_from:
        ent_yf += " AND p.FechaPedido >= ?"
        ent_params.append(date_from)
    if date_to:
        ent_yf += " AND p.FechaPedido <= ?"
        ent_params.append(date_to)

    ent_rows = access_directo.ejecutar(f"""
        SELECT np.CódCliente AS codigo, np.ID AS idpieza,
               Sum(t.CantidadEntregada) AS tot_entregada
        FROM ((Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.IdItemPedido = idp.IdItemPedido)
            INNER JOIN Pedidos p ON idp.IdPedido = p.IdPedido)
            INNER JOIN NombreDePiezas np ON idp.IdPieza = np.ID
        WHERE t.CantidadEntregada > 0{ent_yf}
        GROUP BY np.CódCliente, np.ID
    """, ent_params)
    ent_map = {(r["codigo"], r["idpieza"]): (r["tot_entregada"] or 0) for r in ent_rows}

    clients: dict = {}
    for r in piece_rows:
        cod = r["codigo"]
        if cod not in clients:
            clients[cod] = {"codigo": cod, "nombre": r["nombre"],
                            "tot_devuelta": 0, "tot_entregada": 0, "piezas": {}}
        c = clients[cod]
        ent = ent_map.get((cod, r["idpieza"]), 0)
        c["tot_devuelta"]  += r["tot_devuelta"]
        c["tot_entregada"] += ent
        c["piezas"][r["idpieza"]] = {
            "idpieza":      r["idpieza"],
            "nombre":       r["pieza_nombre"],
            "codigo":       r["pieza_codigo"],
            "tot_devuelta": r["tot_devuelta"],
            "tot_entregada": ent,
            "fallos": [],
        }

    for r in fallo_rows:
        cod, pid = r["codigo"], r["idpieza"]
        if cod in clients and pid in clients[cod]["piezas"]:
            yw = r["ultimo_yw"] or 0
            clients[cod]["piezas"][pid]["fallos"].append(
                {"descripcion": r["descripcion"], "ocurrencias": r["ocurrencias"],
                 "ultima_semana": yw % 100, "ultimo_año": yw // 100}
            )

    result = []
    for c in clients.values():
        c["pct_devolucion"] = round(
            c["tot_devuelta"] / c["tot_entregada"] * 100, 2
        ) if c["tot_entregada"] else 0
        piezas = sorted(c["piezas"].values(), key=lambda x: x["tot_devuelta"], reverse=True)
        for p in piezas:
            p["pct_of_client"] = round(
                p["tot_devuelta"] / c["tot_devuelta"] * 100, 1
            ) if c["tot_devuelta"] else 0
            p["pct_devolucion"] = round(
                p["tot_devuelta"] / p["tot_entregada"] * 100, 1
            ) if p["tot_entregada"] else 0
            tot_f = sum(f["ocurrencias"] for f in p["fallos"])
            for f in p["fallos"]:
                f["pct"] = round(f["ocurrencias"] / tot_f * 100, 1) if tot_f else 0
        c["piezas"] = piezas
        result.append(c)

    result.sort(key=lambda x: x["tot_devuelta"], reverse=True)
    return result


@app.get("/api/analytics/devoluciones_pendientes")
def analytics_devoluciones_pendientes():
    rows = access_directo.ejecutar("""
        SELECT id.iddevol,
               id.año,
               id.semana,
               id.[cantidaddevolución] as cantidad,
               np.nombrepieza as nombre_pieza,
               np.códigopiezapuestoporcliente as codigo_pieza,
               np.códcliente as cliente_cod,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre
        FROM ((([ItemDevolución] id
        INNER JOIN PesosDePiezas pp  ON pp.códpieza = id.códpieza)
        INNER JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_)
        LEFT JOIN Clientes c   ON c.códigocliente = np.códcliente)
        LEFT JOIN [SoluciónDevolución] sd ON sd.iddevol = id.iddevol
        WHERE sd.iddevol IS NULL
          AND id.[cantidaddevolución] > 0
        ORDER BY id.año DESC, id.semana DESC
    """)
    return [
        {**dict(r), "fecha_rango": _iso_week_label(r["año"], r["semana"])}
        for r in rows
    ]


@app.get("/api/analytics/entregas_devol")
def analytics_entregas_devol(
    cliente:   str            = Query(...),
    date_from: Optional[str]  = Query(None),
    date_to:   Optional[str]  = Query(None),
    piezas:    List[int]      = Query(default=[]),
):
    cl = _access_first("""
        SELECT códigocliente as codigo,
               IIF(nombrefantasía IS NULL, nombrecliente, nombrefantasía) as nombre
        FROM Clientes WHERE códigocliente = ?
    """, (cliente,))
    if not cl:
        raise HTTPException(404, f"Cliente '{cliente}' no encontrado")

    # ── Entregas via ItemDetalle + Remitos ─────────────────────────────
    date_f: str = ""
    date_p: list = []
    if date_from:
        date_f += " AND r.fecharemito >= CDate(?)"
        date_p.append(date_from[:10])
    if date_to:
        date_f += " AND r.fecharemito < DateAdd('d', 1, CDate(?))"
        date_p.append(date_to[:10])
    pieza_f_ent: str = ""
    if piezas:
        ph = ",".join("?" * len(piezas))
        pieza_f_ent = f" AND pp.nombredepiezasid_ IN ({ph})"
        date_p = date_p + list(piezas)

    ent_rows = access_directo.ejecutar(f"""
        SELECT
            IIF(np.códigopiezapuestoporcliente IS NULL, id.códpieza & '', np.códigopiezapuestoporcliente)        AS codigo,
            IIF(np.nombrepieza IS NULL, id.códpieza & '', np.nombrepieza)        AS nombre,
            r.idnroremito                              AS remito,
            id.cantidad                               AS cant,
            p.nropedido                               AS oc,
            Format(r.fecharemito, 'yyyy-mm-dd')              AS fecha
        FROM (((((ItemDetalle id
        INNER JOIN Remitos r ON r.idnroremito = id.idnroremito)
        LEFT JOIN PesosDePiezas pp  ON pp.códpieza         = id.códpieza)
        LEFT JOIN NombreDePiezas np ON np.id               = pp.nombredepiezasid_)
        LEFT JOIN Trabajos t        ON t.iditemtrabajo      = id.iditemtrabajo)
        LEFT JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
        LEFT JOIN Pedidos p         ON p.idpedido           = idp.idpedido
        WHERE r.códigocliente = ?
          AND (r.marcaborrar IS NULL OR r.marcaborrar = False)
          AND id.cantidad > 0{date_f}{pieza_f_ent}
        ORDER BY r.fecharemito, r.idnroremito, IIF(np.nombrepieza IS NULL, '', np.nombrepieza)
    """, [cliente] + date_p)

    # ── Devoluciones via ItemDevolución → PesosDePiezas ────────────────
    def _iso_wk(ds: str) -> int:
        from datetime import date as _d
        d = _d.fromisoformat(ds[:10])
        y, w, _ = d.isocalendar()
        return y * 100 + w

    wf: str = ""
    wp: list = []
    if date_from:
        wf += " AND (id.año * 100 + id.semana) >= ?"
        wp.append(_iso_wk(date_from))
    if date_to:
        wf += " AND (id.año * 100 + id.semana) <= ?"
        wp.append(_iso_wk(date_to))
    if piezas:
        ph = ",".join("?" * len(piezas))
        wf += f" AND np.id IN ({ph})"
        wp = wp + list(piezas)

    dev_rows = access_directo.ejecutar(f"""
        SELECT
            np.códigopiezapuestoporcliente  AS codigo,
            np.nombrepieza                  AS nombre,
            id.[cantidaddevolución]         AS cant,
            id.iddevol                      AS doc,
            id.año                          AS anio,
            id.semana                       AS semana
        FROM ([ItemDevolución] id
        INNER JOIN PesosDePiezas pp  ON pp.códpieza = id.códpieza)
        INNER JOIN NombreDePiezas np ON np.id        = pp.nombredepiezasid_
        WHERE np.códcliente = ?{wf}
          AND id.[cantidaddevolución] > 0
        ORDER BY id.año, id.semana, np.nombrepieza
    """, [cliente] + wp)

    def _wk_date(anio, semana) -> str | None:
        try:
            from datetime import datetime as _dt
            return _dt.fromisocalendar(int(anio), int(semana), 1).strftime("%Y-%m-%d")
        except Exception:
            return None

    total_ent = sum((r["cant"] or 0) for r in ent_rows)
    total_dev = sum((r["cant"] or 0) for r in dev_rows)
    pct = round(total_dev / total_ent * 100, 2) if total_ent else 0

    return {
        "cliente": dict(cl),
        "entregas": [
            {
                "codigo": r["codigo"],
                "nombre": r["nombre"],
                "remito": r["remito"],
                "cant":   r["cant"],
                "oc":     r["oc"],
                "fecha":  r["fecha"],
            }
            for r in ent_rows
        ],
        "devoluciones": [
            {
                "codigo": r["codigo"],
                "nombre": r["nombre"],
                "cant":   r["cant"],
                "doc":    r["doc"],
                "semana": _iso_week_label(r["anio"], r["semana"]),
                "fecha":  _wk_date(r["anio"], r["semana"]),
            }
            for r in dev_rows
        ],
        "totales": {
            "entregas":     total_ent,
            "devoluciones": total_dev,
            "pct":          pct,
        },
    }


@app.get("/api/analytics/tendencia_piezas")
def analytics_tendencia_piezas(ids: List[int] = Query(default=[])):
    if not ids:
        return {"piezas": [], "anual": []}
    ph = ",".join("?" * len(ids))

    # Piece names
    piezas_rows = access_directo.ejecutar(
        f"""
        SELECT np.id, np.nombrepieza as nombre,
               np.códigopiezapuestoporcliente as codigo,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente,
               np.pesoestablecido as peso
        FROM NombreDePiezas np
        LEFT JOIN Clientes c ON c.códigocliente = np.códcliente
        WHERE np.id IN ({ph})
        """,
        ids,
    )

    # Annual rechazos & entregas from Trabajos (with kg via pesoestablecido)
    ent_rows = access_directo.ejecutar(
        f"""
        SELECT Format(p.fechapedido, 'yyyy') as año,
               IIF(SUM(t.cantidadproducida) IS NULL, 0, SUM(t.cantidadproducida)) as producidas,
               IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada)) as rechazadas,
               IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) as entregadas,
               ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadentregada * np.pesoestablecido, 0)), 1) as kg_entregadas,
               ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadrechazada * np.pesoestablecido, 0)), 1) as kg_rechazadas,
               ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadproducida * np.pesoestablecido, 0)), 1) as kg_producidas
        FROM ((Trabajos t
        INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
        INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
        LEFT JOIN NombreDePiezas np ON idp.idpieza = np.id
        WHERE idp.idpieza IN ({ph}) AND p.fechapedido IS NOT NULL
        GROUP BY Format(p.fechapedido, 'yyyy') ORDER BY Format(p.fechapedido, 'yyyy')
        """,
        ids,
    )

    # Annual devoluciones from ItemDevolución via PesosDePiezas (with kg)
    dev_rows = access_directo.ejecutar(
        f"""
        SELECT (id.año & '') as año,
               IIF(SUM(id.[cantidaddevolución]) IS NULL, 0, SUM(id.[cantidaddevolución])) as devueltas,
               ROUND(SUM(IIF(np.pesoestablecido > 0, id.[cantidaddevolución] * np.pesoestablecido, 0)), 1) as kg_devueltas
        FROM ([ItemDevolución] id
        INNER JOIN PesosDePiezas pp ON id.códpieza = pp.códpieza)
        INNER JOIN NombreDePiezas np ON pp.nombredepiezasid_ = np.id
        WHERE pp.nombredepiezasid_ IN ({ph})
        GROUP BY id.año ORDER BY id.año
        """,
        ids,
    )
    dev_map = {r["año"]: dict(r) for r in dev_rows}
    ent_map = {r["año"]: r for r in ent_rows}

    all_years = sorted(set(ent_map) | set(dev_map))
    anual = []
    for año in all_years:
        er = ent_map.get(año)
        dv = dev_map.get(año, {})
        dev = dv.get("devueltas", 0)
        prod = er["producidas"] if er else 0
        rech = er["rechazadas"] if er else 0
        ent  = er["entregadas"] if er else 0
        anual.append({
            "año": año,
            "producidas": prod,
            "rechazadas": rech,
            "entregadas": ent,
            "devueltas":  dev,
            "kg_entregadas": er["kg_entregadas"] if er else 0.0,
            "kg_rechazadas": er["kg_rechazadas"] if er else 0.0,
            "kg_producidas": er["kg_producidas"] if er else 0.0,
            "kg_devueltas":  dv.get("kg_devueltas", 0.0),
            "pct_rechazo":    round(rech / prod * 100, 2) if prod else 0,
            "pct_devolucion": round(dev  / ent  * 100, 2) if ent  else 0,
        })

    mensual_rows = access_directo.ejecutar(
        f"""
        SELECT Format(p.fechapedido, 'yyyy') AS año,
               Month(p.fechapedido) AS mes,
               IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) AS entregadas,
               IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada)) AS rechazadas,
               ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadentregada * np.pesoestablecido, 0)), 1) AS kg_entregadas,
               ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadrechazada * np.pesoestablecido, 0)), 1) AS kg_rechazadas
        FROM ((Trabajos t
        INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
        INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
        LEFT JOIN NombreDePiezas np ON idp.idpieza = np.id
        WHERE idp.idpieza IN ({ph}) AND p.fechapedido IS NOT NULL
        GROUP BY Format(p.fechapedido, 'yyyy'), Month(p.fechapedido)
        ORDER BY Format(p.fechapedido, 'yyyy'), Month(p.fechapedido)
        """,
        ids,
    )

    return {
        "piezas": [dict(r) for r in piezas_rows],
        "anual": anual,
        "mensual": [dict(r) for r in mensual_rows],
    }


def _coladas_fecha_access() -> str:
    return """(
        SELECT Format(códfundición, '000000') AS cf, Min(fecha) AS fecha
        FROM FundiciónPorFecha
        GROUP BY Format(códfundición, '000000')
    )"""


# Equivalente de strftime('%W'): la primera semana empieza el primer lunes.
_SEMANA_LUNES_ACCESS = (
    "Int((DateDiff('d', DateSerial(Year(fpf.fecha), 1, 1), fpf.fecha)"
    " + 8 - Weekday(fpf.fecha, 2)) / 7)"
)


@app.get("/api/analytics/evolucion_mensual")
def analytics_evolucion_mensual(meses: int = Query(default=24, ge=3, le=60)):
    # Count-based monthly aggregation — grouped by production date (FundiciónPorFecha)
    count_rows = access_directo.ejecutar(f"""
        SELECT TOP {meses} Format(fpf.fecha, 'yyyy-mm') as mes,
               IIF(SUM(t.cantidadproducida) IS NULL, 0, SUM(t.cantidadproducida))  as producidas,
               IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada))  as rechazadas,
               IIF(SUM(t.cantidadreparada) IS NULL, 0, SUM(t.cantidadreparada))  as reparadas,
               IIF(SUM(t.cantidadaprobada) IS NULL, 0, SUM(t.cantidadaprobada))  as aprobadas,
               IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada))  as entregadas
        FROM Trabajos t
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000")
        WHERE fpf.fecha IS NOT NULL
          AND t.códfundición IS NOT NULL
          AND Format(fpf.fecha, 'yyyy-mm') <= Format(Date(), 'yyyy-mm')
        GROUP BY Format(fpf.fecha, 'yyyy-mm')
        ORDER BY Format(fpf.fecha, 'yyyy-mm') DESC
    """)

    if not count_rows:
        return {"meses": []}

    # Kg-based monthly aggregation — alineado con /api/analytics/kpis_dashboard
    # (validado contra el reporte Access rptIndicadoresHistoricos):
    #   sin coefcompl (Access no lo usa en ningún lado de este reporte),
    #   kg_rechazados excluye "cantidad mal anotada" (errores de carga),
    #   peso con el multiplicador (AD)/(TR) de _PESO_EFECTIVO_ADTR_ACCESS.
    #   pieza: ÚltimoDePesoPieza (peso vigente actual) en vez del peso que
    #   tenía la OT -- se mantiene como vista alternativa (coincide con
    #   Excel Power Query), no es la que usa Access -- pero el multiplicador
    #   (AD)/(TR) igual aplica (es del nombre de la pieza, no de qué fila
    #   de PesosDePiezas se usó).
    _peso_pieza_adtr = """
        IIF(np.nombrepieza LIKE '%(AD)', ppv.pesopieza * 2,
            IIF(np.nombrepieza LIKE '%(TR)', ppv.pesopieza * 3, ppv.pesopieza))
    """
    kg_rows = access_directo.ejecutar(f"""
        SELECT Format(fpf.fecha, 'yyyy-mm') as mes,
               ROUND(SUM(t.cantidadaprobada  * ({_PESO_EFECTIVO_ADTR_ACCESS})), 2) as kg_aprobados,
               ROUND(SUM(t.cantidadrechazada * ({_PESO_EFECTIVO_ADTR_ACCESS}) * (IIF(LCase(sri.descripción)='cantidad mal anotada', 0, 1))), 2) as kg_rechazados,
               ROUND(SUM(t.cantidadreparada  * ({_PESO_EFECTIVO_ADTR_ACCESS})), 2) as kg_reparados,
               ROUND(SUM(t.cantidadproducida * ({_PESO_EFECTIVO_ADTR_ACCESS})), 2) as kg_producidos,
               ROUND(SUM(t.cantidadaprobada  * ({_peso_pieza_adtr})), 2) as kg_aprobados_pieza,
               ROUND(SUM(t.cantidadrechazada * ({_peso_pieza_adtr}) * (IIF(LCase(sri.descripción)='cantidad mal anotada', 0, 1))), 2) as kg_rechazados_pieza,
               ROUND(SUM(t.cantidadreparada  * ({_peso_pieza_adtr})), 2) as kg_reparados_pieza,
               ROUND(SUM(t.cantidadproducida * ({_peso_pieza_adtr})), 2) as kg_producidos_pieza
        FROM (((((Trabajos t
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000"))
        INNER JOIN PesosDePiezas pp  ON pp.códpieza = t.idpesopieza)
        INNER JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_)
        LEFT JOIN (SELECT nombredepiezasid_, Max(códpieza) AS max_cod FROM PesosDePiezas WHERE cuentaasteríscos >= 0 GROUP BY nombredepiezasid_) pv  ON pv.nombredepiezasid_ = np.id)
        LEFT JOIN PesosDePiezas ppv ON ppv.códpieza = pv.max_cod)
        LEFT JOIN [SoluciónRechazoInterno] sri ON sri.iditemtrabajo = t.iditemtrabajo
        WHERE fpf.fecha IS NOT NULL
          AND t.códfundición IS NOT NULL
          AND t.idpesopieza IS NOT NULL
          AND fpf.fecha >= CDate(?)
          AND fpf.fecha < DateAdd('m', 1, DateSerial(Year(Date()), Month(Date()), 1))
        GROUP BY Format(fpf.fecha, 'yyyy-mm')
        ORDER BY Format(fpf.fecha, 'yyyy-mm') DESC
    """, [count_rows[-1]["mes"] + "-01"])

    # Todo el personal activo del mes (sin filtro de sector) -- confirmado
    # contra Access: DSum("[HorasTrabajadas]","HorasPorFecha","[Fecha]=...")
    # no filtra por sector, suma todas las horas cargadas ese día.
    hs_rows = access_directo.ejecutar("""
        SELECT Format(hf.fecha, 'yyyy-mm') as mes,
               SUM(hf.horastrabajadas) as hs_trabajadas
        FROM HorasPorFecha hf
        WHERE hf.fecha IS NOT NULL
          AND Format(hf.fecha, 'yyyy-mm') <= Format(Date(), 'yyyy-mm')
        GROUP BY Format(hf.fecha, 'yyyy-mm')
    """)
    hs_map = {r["mes"]: (r["hs_trabajadas"] or 0) for r in hs_rows}

    # Devoluciones: ItemDevolución only has año+semana, no date column.
    # Fetch grouped by (año, semana) and convert to month in Python.
    dev_raw = access_directo.ejecutar("""
        SELECT id.año, id.semana,
               IIF(SUM(id.[cantidaddevolución]) IS NULL, 0, SUM(id.[cantidaddevolución])) as devueltas,
               IIF(ROUND(SUM(id.[cantidaddevolución] * pp.pesopieza * IIF(np.coefcompl IS NULL, 1, np.coefcompl)), 2) IS NULL, 0, ROUND(SUM(id.[cantidaddevolución] * pp.pesopieza * IIF(np.coefcompl IS NULL, 1, np.coefcompl)), 2)) as kg_devueltos
        FROM ([ItemDevolución] id
        LEFT JOIN PesosDePiezas pp ON pp.códpieza = id.códpieza)
        LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_
        GROUP BY id.año, id.semana
    """)

    dev_map: dict = {}
    for dv in dev_raw:
        try:
            m = _week_to_month(int(dv["año"]), int(dv["semana"]))
        except Exception:
            continue
        if m not in dev_map:
            dev_map[m] = {"devueltas": 0, "kg_devueltos": 0.0}
        dev_map[m]["devueltas"]   += dv["devueltas"]
        dev_map[m]["kg_devueltos"] += dv["kg_devueltos"] or 0.0

    kg_map = {r["mes"]: r for r in kg_rows}

    meses_data = []
    for r in reversed(count_rows):
        mes  = r["mes"]
        kg   = kg_map.get(mes)
        dv   = dev_map.get(mes, {"devueltas": 0, "kg_devueltos": 0.0})
        hs   = hs_map.get(mes, 0)
        prod = r["producidas"]
        rech = r["rechazadas"]
        rep  = r["reparadas"]
        apro = r["aprobadas"]
        ent  = r["entregadas"]
        devueltas    = dv["devueltas"]
        kg_devueltos = round(dv["kg_devueltos"], 2)
        kg_a   = kg["kg_aprobados"]        if kg else None
        kg_r   = kg["kg_rechazados"]       if kg else None
        kg_rp  = kg["kg_reparados"]        if kg else None
        kg_p   = kg["kg_producidos"]       if kg else None
        kg_a_pz  = kg["kg_aprobados_pieza"]  if kg else None
        kg_r_pz  = kg["kg_rechazados_pieza"] if kg else None
        kg_rp_pz = kg["kg_reparados_pieza"]  if kg else None
        kg_p_pz  = kg["kg_producidos_pieza"] if kg else None
        meses_data.append({
            "mes":            mes,
            "producidas":     prod,
            "rechazadas":     rech,
            "reparadas":      rep,
            "aprobadas":      apro,
            "entregadas":     ent,
            "devueltas":      devueltas,
            "hs_trabajadas":  hs,
            "pct_scrap":      round(rech / prod * 100, 2) if prod else 0,
            "pct_reparacion": round(rep  / apro * 100, 2) if apro else 0,
            "pct_devolucion": round(devueltas / ent * 100, 2) if ent else 0,
            # peso que tenía la OT (igual que kpi_productividad/kpi_rechazo de kpis_dashboard)
            "kg_aprobados":   kg_a,
            "kg_rechazados":  kg_r,
            "kg_reparados":   kg_rp,
            "kg_producidos":  kg_p,
            "kg_devueltos":   kg_devueltos if (kg_a is not None) else None,
            "pct_scrap_kg":   round(kg_r  / (kg_a + kg_r) * 100, 2) if (kg_a is not None and kg_r is not None and (kg_a + kg_r) > 0) else None,
            "pct_rep_kg":     round(kg_rp / kg_a * 100, 2) if (kg_a and kg_a > 0) else None,
            "pct_devol_kg":   round(kg_devueltos / kg_a * 100, 2) if (kg_a and kg_a > 0) else None,
            "productividad":  round(kg_a / hs, 2) if (kg_a and hs and hs > 0) else None,
            "scrap_hs":       round(kg_r  / hs, 2) if (kg_r  is not None and hs and hs > 0) else None,
            "devol_hs":       round(kg_devueltos / hs, 2) if (kg_devueltos is not None and hs and hs > 0) else None,
            # pieza = ÚltimoDePesoPieza (peso vigente) en vez del peso que tenía la OT -- coincide con Excel
            "kg_aprobados_pieza":   kg_a_pz,
            "kg_rechazados_pieza":  kg_r_pz,
            "kg_reparados_pieza":   kg_rp_pz,
            "kg_producidos_pieza":  kg_p_pz,
            "kg_devueltos_pieza":   kg_devueltos if (kg_a_pz is not None) else None,
            "pct_scrap_kg_pieza":   round(kg_r_pz / (kg_a_pz + kg_r_pz) * 100, 2) if (kg_a_pz is not None and kg_r_pz is not None and (kg_a_pz + kg_r_pz) > 0) else None,
            "pct_rep_kg_pieza":     round(kg_rp_pz / kg_a_pz * 100, 2) if (kg_a_pz and kg_a_pz > 0) else None,
            "productividad_pieza":  round(kg_a_pz / hs, 2) if (kg_a_pz and hs and hs > 0) else None,
        })

    return {"meses": meses_data}


_PUNTAJE_ENTREGA = (
    (-10.5, 6), (1, 10), (2, 9.5), (3, 9), (4, 8.5), (5, 8), (6, 7.5),
    (7, 7), (10.5, 6), (14, 5), (17.5, 4), (21, 3), (24.5, 2), (28, 1),
)


# Copia literal de las 13 filas del "Tablero de Comando" ISO 9001 de la empresa
# (Downloads\\Tablero de Comando_2024_2026.xlsx, hoja "2026", filas 8-20) -- proceso,
# política de la calidad, frecuencia, planificación y responsable son objetivos y texto
# de negocio fijados a mano por la empresa, no algo que se derive de los datos. Mismo
# orden que el Excel; "proceso" solo va en la primera fila de cada grupo en el Excel
# (se repite acá para que cada fila sea autocontenida). direccion ">=" = cumple si es
# mayor o igual a la meta (mejor cuanto más alto); "<=" = cumple si es menor o igual
# (mejor cuanto más bajo). El semáforo de la tarjeta usa la misma banda del Excel: verde
# si cumple la meta, amarillo si está a menos de 10% de la meta, rojo si está a más de 10%.
# clave=None → todavía no implementado (sin tabla de origen en Access, carga manual en
# el Excel: encuestas, capacitación, auditorías, herramental) -- la tarjeta lo muestra
# igual, con los datos de referencia, pero sin valores.
_KPI_INFO = [
    {"n": 1, "clave": None, "proceso": "Satisfacción del cliente", "nombre": "Nivel de Satisfacción",
     "formula": 'Cantidad de respuestas "SI" a la pregunta "¿recomendaría nuestros productos?" / total de respuestas × 100',
     "unidad": "%", "direccion": ">=", "meta": 90.0, "frecuencia": "Anual",
     "politica_calidad": "Cumplir con los requisitos del cliente y de otros requisitos aplicables. Entender las necesidades y expectativas actuales y futuras de los clientes. Mantener relaciones mutuamente beneficiosas con los clientes, proveedores y otras partes interesadas.",
     "planificacion": "Satisfacer los requerimientos y expectativas de los clientes. Mantener una atención personalizada que nos permita comprender los objetivos del cliente e incorporarlos como propios.",
     "responsable": "Leandro Romero"},
    {"n": 2, "clave": None, "proceso": "Satisfacción del cliente", "nombre": "Nivel de Satisfacción (negativa)",
     "formula": "Cantidad de respuestas entre 1 y 2 / total de respuestas × 100",
     "unidad": "%", "direccion": "<=", "meta": 5.0, "frecuencia": "Anual",
     "politica_calidad": None, "planificacion": None, "responsable": None},
    {"n": 3, "clave": "devolucion", "proceso": "Satisfacción del cliente", "nombre": "Devoluciones",
     "formula": "Suma de KG devueltos / KG aprobados × 100",
     "unidad": "%", "direccion": "<=", "meta": 2.0, "frecuencia": "Mensual",
     "politica_calidad": "Buscar constantemente la manera de mejorar la eficacia de nuestros procesos. Asegurarse de que la información necesaria esté disponible para operar, controlar y mejorar los procesos.",
     "planificacion": "Estar atentos a cambios que puedan surgir a los requisitos de clientes para evitar devoluciones por nuevos requisitos no acordados.",
     "responsable": "Leandro Romero / Damián Romero"},
    {"n": 4, "clave": "entregas_termino", "proceso": "Producción / Laboratorio", "nombre": "Entregas en término",
     "formula": "Puntaje 0-10 ponderado por cantidad, según diferencia entre fecha de carga de OT y fecha prevista (función PuntajeEntrega de Access)",
     "unidad": "Uni.", "direccion": ">=", "meta": 4.0, "frecuencia": "Mensual",
     "politica_calidad": None, "planificacion": None, "responsable": None},
    {"n": 5, "clave": "reclamos_principales", "proceso": "Producción / Laboratorio", "nombre": "Reclamos de clientes principales",
     "formula": "Cantidad de reclamos de clientes principales / Cantidad de clientes principales",
     "unidad": "Uni.", "direccion": "<=", "meta": 0.2, "frecuencia": "Mensual",
     "politica_calidad": None, "planificacion": None, "responsable": None},
    {"n": 6, "clave": None, "proceso": "Producción / Laboratorio", "nombre": "Percepción de la calidad de los productos",
     "formula": 'Cantidad de respuestas entre 4 y 5 en el ítem "calidad de las piezas" de la encuesta / total de respuestas × 100',
     "unidad": "%", "direccion": ">=", "meta": 90.0, "frecuencia": "Anual",
     "politica_calidad": None,
     "planificacion": "Establecer estándares de calidad elevados superando los definidos por nuestros clientes.",
     "responsable": None},
    {"n": 7, "clave": None, "proceso": "Producción / Laboratorio", "nombre": "Reclamos por pérdidas o daño de herramental",
     "formula": "Cantidad de reclamos recibidos por herramental",
     "unidad": "Uni.", "direccion": "<=", "meta": 0.0, "frecuencia": "Anual (seguimiento mensual)",
     "politica_calidad": None,
     "planificacion": "Cuidar adecuadamente la propiedad del cliente mientras está bajo nuestra responsabilidad.",
     "responsable": None},
    {"n": 8, "clave": None, "proceso": "RRHH", "nombre": "Horas de capacitación",
     "formula": "Total de horas de capacitación / cantidad de personal de nómina",
     "unidad": "Uni.", "direccion": ">=", "meta": 1.0, "frecuencia": "Anual (acumulativo)",
     "politica_calidad": "Fomentar el compromiso con la calidad en toda la organización. Facilitar el diálogo abierto y que se compartan los conocimientos y experiencia. Valorar al personal, considerándolo uno de nuestros principales recursos, colaborando con su formación.",
     "planificacion": "Valorar al personal, considerándolo uno de nuestros principales recursos, colaborando en el incremento de sus competencias. Cumplir con el plan de capacitación.",
     "responsable": "Andrea Romero"},
    {"n": 9, "clave": "productividad", "proceso": "Producción", "nombre": "Productividad / Scrap",
     "formula": "Suma de KG aprobados / Horas trabajadas",
     "unidad": "kg/h", "direccion": ">=", "meta": 7.0, "frecuencia": "Mensual",
     "politica_calidad": "Buscar constantemente la manera de mejorar la eficacia de nuestros procesos. Asegurarse de que la información necesaria esté disponible para operar, controlar y mejorar los procesos.",
     "planificacion": "Respecto a la productividad seguir en la búsqueda de nuevos clientes para incrementar los kilos fabricados buscando siempre cumplimiento de requisitos, se sigue con la política de mantener el personal. Trabajar para sumar eficiencia en el trabajo, evitando generar scrap. Buscar constantemente la manera de mejorar todos nuestros productos, enfocando las tareas hacia la prevención.",
     "responsable": "Leandro Romero"},
    {"n": 10, "clave": "rechazo", "proceso": "Producción", "nombre": "Relación de Rechazo",
     "formula": "Suma de KG rechazados / (KG aprobados + KG rechazados) × 100",
     "unidad": "%", "direccion": "<=", "meta": 15.0, "frecuencia": "Mensual",
     "politica_calidad": None, "planificacion": None, "responsable": None},
    {"n": 11, "clave": None, "proceso": "Producción", "nombre": "Rendimiento (de molde)",
     "formula": "Suma de KG entregados por pieza / KG bruto por molde por pieza × 100",
     "unidad": "%", "direccion": ">=", "meta": 76.0, "frecuencia": "Mensual",
     "politica_calidad": None, "planificacion": None, "responsable": None},
    {"n": 12, "clave": "reparacion", "proceso": "Producción", "nombre": "Relación de Reparación",
     "formula": "Piezas reparadas / Piezas aprobadas × 100",
     "unidad": "%", "direccion": "<=", "meta": 8.0, "frecuencia": "Mensual",
     "politica_calidad": None, "planificacion": None, "responsable": None},
    {"n": 13, "clave": None, "proceso": "SGC", "nombre": "Cumplimiento de Auditorías",
     "formula": "Verificar el cumplimiento de al menos una auditoría interna y una auditoría externa por año",
     "unidad": "", "direccion": "=", "meta": None, "frecuencia": "Anual",
     "politica_calidad": "Mejorar continuamente el Sistema de Gestión de la Calidad. Establecer una cultura basada en nuestros valores.",
     "planificacion": "Garantizar el cumplimiento de todos los requisitos normativos de manera continua.",
     "responsable": "Andrea Romero"},
]


def _kpis_periodo_mensual(fecha_desde: str, fecha_hasta: str) -> dict[str, dict]:
    """Totales crudos por mes (YYYY-MM) para todo lo que alimenta _KPI_INFO,
    en el rango [fecha_desde, fecha_hasta). Cada valor es un dict con las
    sumas del mes -- los ratios se calculan después, tanto por mes como
    acumulados por año, para que sea razón-de-sumas y no promedio-de-ratios."""
    meses: dict[str, dict] = {}

    def _acc(mes, **kwargs):
        d = meses.setdefault(mes, {
            "kg_aprobados": 0.0, "kg_rechazados": 0.0, "hs_trabajadas": 0.0,
            "reparadas": 0, "aprobadas": 0, "kg_devueltos": None,
            "entregas_puntaje": 0.0, "entregas_cantidad": 0.0, "reclamos_principales": 0,
        })
        for k, v in kwargs.items():
            if v is None:
                continue
            if k == "kg_devueltos":
                d[k] = (d[k] or 0.0) + v
            else:
                d[k] += v
        return d

    base_rows = access_directo.ejecutar(f"""
        SELECT Format(fpf.fecha, 'yyyy-mm') as mes,
               IIF(SUM(t.cantidadaprobada) IS NULL, 0, SUM(t.cantidadaprobada)) as aprobadas,
               IIF(SUM(t.cantidadreparada) IS NULL, 0, SUM(t.cantidadreparada)) as reparadas,
               ROUND(SUM(t.cantidadaprobada  * ({_PESO_EFECTIVO_ADTR_ACCESS})), 2) as kg_aprobados,
               ROUND(SUM(t.cantidadrechazada * ({_PESO_EFECTIVO_ADTR_ACCESS})
                         * (IIF(LCase(sri.descripción) = 'cantidad mal anotada', 0, 1))), 2) as kg_rechazados
        FROM (((Trabajos t
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000"))
        INNER JOIN PesosDePiezas pp  ON pp.códpieza = t.idpesopieza)
        LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_)
        LEFT JOIN [SoluciónRechazoInterno] sri ON sri.iditemtrabajo = t.iditemtrabajo
        WHERE fpf.fecha >= CDate(?) AND fpf.fecha < CDate(?)
          AND t.códfundición IS NOT NULL
          AND t.idpesopieza IS NOT NULL
        GROUP BY Format(fpf.fecha, 'yyyy-mm')
    """, (fecha_desde, fecha_hasta))
    for r in base_rows:
        _acc(r["mes"], kg_aprobados=r["kg_aprobados"] or 0.0, kg_rechazados=r["kg_rechazados"] or 0.0,
             reparadas=r["reparadas"] or 0, aprobadas=r["aprobadas"] or 0)

    # Horas de TODO el personal activo ese mes (sin filtrar por sector) --
    # confirmado con el usuario después de probar que restringir a
    # moldeadores (por sector o por responsables de OT fundidas) alejaba el
    # resultado del de la tabla original en vez de acercarlo.
    for r in access_directo.ejecutar("""
        SELECT Format(fecha, 'yyyy-mm') as mes, SUM(horastrabajadas) as hs
        FROM HorasPorFecha WHERE fecha >= CDate(?) AND fecha < CDate(?) GROUP BY Format(fecha, 'yyyy-mm')
    """, (fecha_desde, fecha_hasta)):
        _acc(r["mes"], hs_trabajadas=r["hs"] or 0.0)

    # Devueltas: ItemDevolución solo guarda año+semana, se aproxima a mes con
    # _week_to_month. None (no 0.0) cuando el mes no tiene ninguna fila --
    # Access hace lo mismo (DSum sin filas da Null, y Null propaga a través
    # de la fórmula, dejando RelDev en blanco ese mes, no en 0%).
    for dv in access_directo.ejecutar(f"""
        SELECT id.año, id.semana, ROUND(SUM(id.[cantidaddevolución] * ({_PESO_EFECTIVO_ADTR_ACCESS})), 2) as kg_devueltos
        FROM ([ItemDevolución] id
        INNER JOIN PesosDePiezas pp ON id.códpieza = pp.códpieza)
        INNER JOIN NombreDePiezas np ON pp.nombredepiezasid_ = np.id
        GROUP BY id.año, id.semana
    """):
        try:
            ym = _week_to_month(int(dv["año"]), int(dv["semana"]))
        except Exception:
            continue
        if fecha_desde <= ym + "-01" < fecha_hasta:
            _acc(ym, kg_devueltos=dv["kg_devueltos"] or 0.0)

    # Entregas en término: puntaje 0-10 ponderado por cantidad, según
    # PuntajeEntrega() -- función VBA real de Access (módulo
    # ObjetivoPlazoDeEntrega, query cslObjetivosPlazoEntrega Modificado).
    # diferencia = FechaCargaOT - FechaPrevista, en días; agrupado por mes de
    # FechaRemito (cuándo salió la entrega). Excluye remitos/clientes/
    # responsables de prueba, igual que la query real de Access.
    for r in access_directo.ejecutar("""
        SELECT base.mes, base.diferencia,
               SUM(base.cantidad) AS cantidad
        FROM (
            SELECT Format(r.fecharemito, 'yyyy-mm') AS mes,
                   CDbl(t.fechacargaot) - CDbl(t.fechaprevista) AS diferencia,
                   id.cantidad AS cantidad
            FROM ((((ItemDetalle id
                INNER JOIN Remitos r ON r.idnroremito = id.idnroremito)
                INNER JOIN Trabajos t ON t.iditemtrabajo = id.iditemtrabajo)
                INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
                INNER JOIN Pedidos p ON p.idpedido = idp.idpedido)
                INNER JOIN Clientes c ON c.códigocliente = p.códigocliente
            WHERE r.idnroremito > 10000 AND r.idnroremito < 90000
              AND t.fechacargaot IS NOT NULL AND t.fechaprevista IS NOT NULL
              AND r.fecharemito >= #2018-12-01#
              AND r.fecharemito >= CDate(?) AND r.fecharemito < CDate(?)
              AND r.códigocliente = c.códigocliente
              AND r.códigocliente NOT IN ('BE','BA3','BO1','TE4')
              AND t.códigoresponsable1 NOT IN (-90,-91,-92,-93,-94)
        ) base
        GROUP BY base.mes, base.diferencia
    """, (fecha_desde, fecha_hasta)):
        cantidad = r["cantidad"] or 0
        puntos = next((p for limite, p in _PUNTAJE_ENTREGA if r["diferencia"] <= limite), 0)
        _acc(r["mes"], entregas_puntaje=puntos * cantidad, entregas_cantidad=cantidad)

    # Reclamos de clientes principales: Documentos.idtipodoc=4 = "Informe
    # Reclamo Cliente" (IRC) -- catálogo TiposDocumento, confirmado con
    # COM automation sobre Indicadores.accdb. "Principales" = mismos 10
    # clientes que ya usa /api/analytics/overview (top por entregadas,
    # últimos ~2 años), para no inventar un segundo criterio.
    top_clientes = [r["codigo"] for r in access_directo.ejecutar("""
        SELECT TOP 10 p.códigocliente as codigo, IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) as entregadas
        FROM (Trabajos t
        INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
        INNER JOIN Pedidos p ON idp.idpedido = p.idpedido
        WHERE p.fechapedido >= DateAdd('yyyy', -2, Date()) AND t.cantidadentregada > 0
        GROUP BY p.códigocliente ORDER BY SUM(t.cantidadentregada) DESC, p.códigocliente
    """)]
    if top_clientes:
        qs = ",".join("?" * len(top_clientes))
        for r in access_directo.ejecutar(f"""
            SELECT Format([fechaemisión], 'yyyy-mm') as mes, COUNT(*) as n
            FROM Documentos
            WHERE idtipodoc = 4 AND códigocliente IN ({qs})
              AND [fechaemisión] >= CDate(?) AND [fechaemisión] < CDate(?)
            GROUP BY Format([fechaemisión], 'yyyy-mm')
        """, (*top_clientes, fecha_desde, fecha_hasta)):
            _acc(r["mes"], reclamos_principales=r["n"] or 0)

    return meses


def _kpis_calcular(acc: dict) -> dict:
    """Convierte totales crudos (de _kpis_periodo_mensual, sumados sobre el
    rango que sea) en los 6 valores finales -- razón de sumas, no promedio de
    ratios. None cuando el denominador es 0 o falta el dato del todo (no 0),
    mismo criterio que usa Access (Null se propaga en vez de mostrar 0%)."""
    kg_a, kg_r = acc["kg_aprobados"], acc["kg_rechazados"]
    hs, rep, apro = acc["hs_trabajadas"], acc["reparadas"], acc["aprobadas"]
    kg_d = acc["kg_devueltos"]
    ent_p, ent_c = acc["entregas_puntaje"], acc["entregas_cantidad"]
    return {
        "productividad":        round(kg_a / hs, 2) if hs else None,
        "rechazo":              round(kg_r / (kg_a + kg_r) * 100, 2) if (kg_a + kg_r) else None,
        "devolucion":           round(kg_d / kg_a * 100, 2) if (kg_a and kg_d is not None) else None,
        "reparacion":           round(rep / apro * 100, 2) if apro else None,
        "entregas_termino":     round(ent_p / ent_c, 2) if ent_c else None,
        "reclamos_principales": round(acc["reclamos_principales"] / 10, 2),
    }


@app.get("/api/analytics/kpis_dashboard")
def analytics_kpis_dashboard(anio: int = Query(default=None, ge=2000, le=2100)):
    """Tabla "Indicadores de producción" del Dashboard, en el mismo formato
    que el Tablero de Comando ISO 9001 de la empresa (Downloads\\Tablero de
    Comando_2024_2026.xlsx): un indicador por fila, meses en columnas, con la
    meta del año, el logro del año anterior y el promedio/acumulado del año
    en curso -- para comparar de un vistazo contra ese Excel.

    Devuelve las 13 filas del Tablero, en su mismo orden (_KPI_INFO), con todo
    su texto de contexto (proceso, política de la calidad, frecuencia,
    planificación, responsable). De esas 13, 6 tienen "clave" (se calculan de
    verdad, con "implementado": true) y 7 tienen clave=None ("implementado":
    false, valores/logro_anterior/promedio_anual en None) -- son carga 100%
    manual en el Excel de la empresa (encuestas de satisfacción, percepción
    de calidad, horas de capacitación, auditorías, reclamos por herramental,
    y "Rendimiento" de molde) y no tienen ninguna tabla de origen en Access
    para automatizar. Se muestran igual (con su nombre/fórmula/meta) para que
    la tarjeta refleje el Tablero completo, marcando qué falta.

    Las 6 fórmulas implementadas:
    1. productividad  = Σ kg aprobados / Σ horas trabajadas -- SIN ×100.
    2. rechazo        = Σ kg rechazados / (Σ kg aprobados + Σ kg rechazados) × 100
    3. devolucion     = Σ kg devueltos / Σ kg aprobados × 100
    4. reparacion     = Σ piezas reparadas / Σ piezas aprobadas × 100
    5. entregas_termino = puntaje 0-10 ponderado por cantidad (PuntajeEntrega,
       función VBA real de Access) -- 10 si entrega a tiempo o hasta 1 día
       tarde, baja escalonado hasta 0 pasados 28 días; entregar MUY adelantado
       (>10.5 días antes) también resta puntos (tope 6), no solo llegar tarde.
    6. reclamos_principales = reclamos IRC (Documentos.idtipodoc=4) de los 10
       clientes principales / 10.

    Las primeras 4 están confirmadas exactas al decimal contra 9 meses reales
    del reporte Access rptIndicadoresHistoricos. Las últimas 2 se validaron
    contra el propio Tablero de Comando: entregas_termino y
    reclamos_principales coinciden exacto en todos los meses probados."""
    año_actual = anio or datetime.now().year
    año_anterior = año_actual - 1
    datos = _kpis_periodo_mensual(f"{año_anterior}-01-01", f"{año_actual + 1}-01-01")

    _acc_keys = ("kg_aprobados", "kg_rechazados", "hs_trabajadas", "reparadas", "aprobadas",
                 "kg_devueltos", "entregas_puntaje", "entregas_cantidad", "reclamos_principales")

    def _acc_cero() -> dict:
        return {k: (None if k == "kg_devueltos" else 0.0) for k in _acc_keys}

    def _acc_sumar(destino: dict, fuente: dict) -> None:
        for k, v in fuente.items():
            if v is None:
                continue
            if k == "kg_devueltos":
                destino[k] = (destino[k] or 0.0) + v
            else:
                destino[k] += v

    meses = [f"{año_actual}-{m:02d}" for m in range(1, 13)]
    acc_actual = _acc_cero()
    acc_anterior = _acc_cero()
    valores_por_mes: dict[str, dict] = {}
    for mes in meses:
        m = datos.get(mes)
        valores_por_mes[mes] = _kpis_calcular(m) if m else _kpis_calcular(_acc_cero())
        if m:
            _acc_sumar(acc_actual, m)
    for mes_ant, m in datos.items():
        if mes_ant.startswith(f"{año_anterior}-"):
            _acc_sumar(acc_anterior, m)

    promedio_actual = _kpis_calcular(acc_actual)
    logro_anterior = _kpis_calcular(acc_anterior)

    indicadores = []
    for info in _KPI_INFO:
        clave = info["clave"]
        indicadores.append({
            **info,
            "implementado": clave is not None,
            "logro_anterior": logro_anterior[clave] if clave else None,
            "valores": [valores_por_mes[mes][clave] for mes in meses] if clave else [None] * 12,
            "promedio_anual": promedio_actual[clave] if clave else None,
        })

    return {
        "año_actual": año_actual, "año_anterior": año_anterior,
        "meses": meses, "indicadores": indicadores,
    }


@app.get("/api/analytics/semanal")
def analytics_semanal(semanas: int = Query(default=12, ge=4, le=52)):
    rows = access_directo.ejecutar(f"""
        SELECT TOP {semanas} Format(fpf.fecha, 'yyyy')                      as anio,
               {_SEMANA_LUNES_ACCESS}     as semana,
               Format(Min(fpf.fecha), 'yyyy-mm-dd')                  as fecha_inicio,
               IIF(SUM(t.cantidadproducida) IS NULL, 0, SUM(t.cantidadproducida))          as producidas,
               IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada))          as rechazadas,
               IIF(SUM(t.cantidadreparada) IS NULL, 0, SUM(t.cantidadreparada))          as reparadas,
               IIF(SUM(t.cantidadaprobada) IS NULL, 0, SUM(t.cantidadaprobada))          as aprobadas,
               ROUND(SUM(t.cantidadaprobada * pp.pesopieza * IIF(np.coefcompl IS NULL, 1, np.coefcompl)), 1) as kg_aprobados
        FROM ((Trabajos t
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000"))
        LEFT JOIN PesosDePiezas pp  ON pp.códpieza = t.idpesopieza)
        LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_
        WHERE fpf.fecha IS NOT NULL
          AND t.códfundición IS NOT NULL
          AND Format(fpf.fecha, 'yyyy-mm') <= Format(Date(), 'yyyy-mm')
        GROUP BY Format(fpf.fecha, 'yyyy'), {_SEMANA_LUNES_ACCESS}
        ORDER BY Format(fpf.fecha, 'yyyy') DESC, {_SEMANA_LUNES_ACCESS} DESC
    """)
    result = []
    for r in reversed(list(rows)):
        prod = r["producidas"] or 0
        rech = r["rechazadas"] or 0
        result.append({
            "anio":         r["anio"],
            "semana":       r["semana"],
            "label":        _sem_label(r["fecha_inicio"]),
            "fecha_inicio": r["fecha_inicio"],
            "producidas":   prod,
            "rechazadas":   rech,
            "reparadas":    r["reparadas"] or 0,
            "aprobadas":    r["aprobadas"] or 0,
            "kg_aprobados": r["kg_aprobados"],
            "pct_scrap":    round(rech / prod * 100, 2) if prod else 0,
        })
    return {"semanas": result}


def _carga_semanal_pedidos_access(desde: date_cls, hasta: date_cls, cliente: str | None) -> list[dict]:
    filtro_cliente = "AND p.códigocliente = ?" if cliente else ""
    params = [desde.isoformat(), hasta.isoformat(), *([cliente] if cliente else [])]
    return access_directo.ejecutar(f"""
        SELECT p.idpedido, p.fechapedido AS fecha, i.cantidadpedida AS piezas,
               w.peso_promedio AS peso, np.coefcompl AS coef
        FROM (((Pedidos p INNER JOIN ItemDetallePedido i ON i.idpedido = p.idpedido)
            LEFT JOIN NombreDePiezas np ON np.id = i.idpieza)
            LEFT JOIN {_piezas_peso_access()} w ON w.pieza_id = i.idpieza)
        WHERE p.fechapedido >= CDate(?) AND p.fechapedido < CDate(?)
          AND (p.parastock IS NULL OR p.parastock = False)
          AND (p.estadopedido IS NULL OR UCase(p.estadopedido) NOT IN ('A','B'))
          AND (i.estadoitem IS NULL OR UCase(i.estadoitem) NOT IN ('A','B'))
          AND i.cantidadpedida > 0 {filtro_cliente}
    """, params)


def _carga_semanal_fundidas_access(desde: date_cls, hasta: date_cls, cliente: str | None) -> list[dict]:
    filtro_cliente = "AND p.códigocliente = ?" if cliente else ""
    params = [desde.isoformat(), hasta.isoformat(), *([cliente] if cliente else [])]
    return access_directo.ejecutar(f"""
        SELECT f.fecha, t.cantidadfundida AS piezas, np.coefcompl AS coef,
               IIF(pp.pesopieza > 0, pp.pesopieza, w.peso_promedio) AS peso
        FROM ((((((Trabajos t INNER JOIN {_coladas_fecha_access()} f
             ON f.cf = Format(t.códfundición, '000000'))
            LEFT JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido)
            LEFT JOIN Pedidos p ON p.idpedido = i.idpedido)
            LEFT JOIN NombreDePiezas np ON np.id = i.idpieza)
            LEFT JOIN PesosDePiezas pp ON pp.códpieza = t.idpesopieza)
            LEFT JOIN {_piezas_peso_access()} w ON w.pieza_id = i.idpieza)
        WHERE f.fecha >= CDate(?) AND f.fecha < CDate(?)
          AND (t.estadotrabajo IS NULL OR UCase(t.estadotrabajo) NOT IN ('A','B'))
          AND t.cantidadfundida > 0 {filtro_cliente}
    """, params)


def _carga_semanal_plazos_access(desde: date_cls, hasta: date_cls, cliente: str | None) -> list[int]:
    filtro_cliente = "AND p.códigocliente = ?" if cliente else ""
    candidatos = access_directo.ejecutar(f"""
        SELECT DISTINCT p.idpedido
        FROM ((((Remitos r INNER JOIN ItemDetalle d ON d.idnroremito = r.idnroremito)
            INNER JOIN Trabajos t ON t.iditemtrabajo = d.iditemtrabajo)
            INNER JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido)
            INNER JOIN Pedidos p ON p.idpedido = i.idpedido)
        WHERE r.fecharemito >= CDate(?) AND r.fecharemito < CDate(?)
          AND (r.marcaborrar IS NULL OR r.marcaborrar = False)
          AND (p.parastock IS NULL OR p.parastock = False)
          AND (p.estadopedido IS NULL OR UCase(p.estadopedido) NOT IN ('A','B'))
          AND d.cantidad > 0 {filtro_cliente}
    """, [desde.isoformat(), hasta.isoformat(), *([cliente] if cliente else [])])
    ids = [r["idpedido"] for r in candidatos]
    lineas = _consultar_ids_access("""
        SELECT i.idpedido, i.iditempedido, i.cantidadpedida, p.fechapedido
        FROM ItemDetallePedido i INNER JOIN Pedidos p ON p.idpedido = i.idpedido
        WHERE i.idpedido IN ({ids}) AND i.cantidadpedida > 0 AND p.fechapedido IS NOT NULL
          AND (i.estadoitem IS NULL OR UCase(i.estadoitem) NOT IN ('A','B'))
    """, ids)
    entregas = _consultar_ids_access("""
        SELECT t.iditempedido, r.fecharemito, d.cantidad
        FROM (((Remitos r INNER JOIN ItemDetalle d ON d.idnroremito = r.idnroremito)
            INNER JOIN Trabajos t ON t.iditemtrabajo = d.iditemtrabajo)
            INNER JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido)
        WHERE i.idpedido IN ({ids}) AND r.fecharemito IS NOT NULL
          AND (r.marcaborrar IS NULL OR r.marcaborrar = False) AND d.cantidad > 0
    """, ids)
    remitos_por_linea = {}
    for r in entregas:
        fecha = date_cls.fromisoformat(r["fecharemito"][:10])
        if fecha < hasta:
            remitos_por_linea.setdefault(r["iditempedido"], []).append((fecha, r["cantidad"]))

    plazos_por_pedido = {}
    for r in lineas:
        fecha_pedido = date_cls.fromisoformat(r["fechapedido"][:10])
        acumulado = 0
        completa = None
        for fecha, cantidad in sorted(remitos_por_linea.get(r["iditempedido"], [])):
            if fecha < fecha_pedido:
                continue
            acumulado += cantidad
            if acumulado >= r["cantidadpedida"]:
                completa = fecha
                break
        plazos_por_pedido.setdefault(r["idpedido"], []).append((fecha_pedido, completa))

    plazos = []
    for lineas_pedido in plazos_por_pedido.values():
        if any(fin is None for _, fin in lineas_pedido):
            continue
        completa = max(fin for _, fin in lineas_pedido)
        if desde <= completa < hasta:
            plazos.append((completa - lineas_pedido[0][0]).days)
    return sorted(plazos)


@app.get("/api/analytics/carga_semanal")
def analytics_carga_semanal(semanas: int = Query(12, ge=4, le=26), cliente: str | None = None):
    hoy = _hoy_buenos_aires()
    lunes = hoy - timedelta(days=hoy.weekday())
    desde = lunes - timedelta(weeks=semanas)
    anterior = desde - timedelta(weeks=1)
    mañana = hoy + timedelta(days=1)
    with _cf.ThreadPoolExecutor(max_workers=3) as pool:
        pedidos = pool.submit(_carga_semanal_pedidos_access, anterior, mañana, cliente)
        fundidas = pool.submit(_carga_semanal_fundidas_access, desde, mañana, cliente)
        plazos = pool.submit(_carga_semanal_plazos_access, desde, lunes, cliente)
        rows_pedidos, rows_fundidas, dias = pedidos.result(), fundidas.result(), plazos.result()

    periodos = {
        anterior + timedelta(weeks=i): {
            "pedidos": set(), "piezas_ingresadas": 0, "kg_ingresados": 0.0, "lineas_sin_peso": 0,
            "piezas_fundidas": 0, "kg_fundidos": 0.0, "ots_fundidas_sin_peso": 0,
        }
        for i in range(semanas + 2)
    }
    for filas, piezas_key, kg_key, sin_peso_key in (
        (rows_pedidos, "piezas_ingresadas", "kg_ingresados", "lineas_sin_peso"),
        (rows_fundidas, "piezas_fundidas", "kg_fundidos", "ots_fundidas_sin_peso"),
    ):
        for r in filas:
            fecha = date_cls.fromisoformat(r["fecha"][:10])
            semana = periodos[fecha - timedelta(days=fecha.weekday())]
            if "idpedido" in r:
                semana["pedidos"].add(r["idpedido"])
            semana[piezas_key] += r["piezas"]
            peso = (r["peso"] or 0) * (r["coef"] if r["coef"] is not None else 1)
            if peso > 0:
                semana[kg_key] += r["piezas"] * peso
            else:
                semana[sin_peso_key] += 1

    resultado = []
    for inicio in periodos:
        if inicio == anterior:
            continue
        r = periodos[inicio]
        previa = periodos[inicio - timedelta(weeks=1)]
        kg_previo = previa["kg_ingresados"]
        cambio = r["kg_ingresados"] - kg_previo
        resultado.append({
            **r, "pedidos": len(r["pedidos"]),
            "desde": inicio.isoformat(), "hasta": min(inicio + timedelta(days=6), hoy).isoformat(),
            "parcial": inicio == lunes,
            "kg_ingresados": round(r["kg_ingresados"], 1), "kg_fundidos": round(r["kg_fundidos"], 1),
            "variacion_kg": round(cambio, 1) if inicio < lunes else None,
            "variacion_pct": round(100 * cambio / kg_previo, 1) if inicio < lunes and kg_previo else None,
            "variacion_piezas": r["piezas_ingresadas"] - previa["piezas_ingresadas"] if inicio < lunes else None,
            "variacion_piezas_pct": round(100 * (r["piezas_ingresadas"] / previa["piezas_ingresadas"] - 1), 1)
            if inicio < lunes and previa["piezas_ingresadas"] else None,
        })
    cerradas = resultado[:-1]
    mediana = math.ceil(median(dias)) if dias else None
    p80 = dias[math.ceil(0.8 * len(dias)) - 1] if dias else None
    return {
        "hoy": hoy.isoformat(),
        "semanas": resultado,
        "promedio_kg_ingresados": round(sum(r["kg_ingresados"] for r in cerradas) / semanas, 1),
        "promedio_kg_fundidos": round(sum(r["kg_fundidos"] for r in cerradas) / semanas, 1),
        "plazos": {
            "pedidos_completos": len(dias), "mediana_dias": mediana, "p80_dias": p80,
            "fecha_mediana": (hoy + timedelta(days=mediana)).isoformat() if mediana is not None else None,
            "fecha_p80": (hoy + timedelta(days=p80)).isoformat() if p80 is not None else None,
        },
    }


@app.get("/api/analytics/top_defectos")
def analytics_top_defectos(meses: int = Query(default=6, ge=3, le=12)):
    import datetime as _dt
    today = _dt.date.today()
    mes_list = []
    for i in range(meses, 0, -1):
        m = today.month - i; y = today.year
        while m <= 0: m += 12; y -= 1
        mes_list.append(f"{y:04d}-{m:02d}")
    mes_set = set(mes_list)

    def _top5_per_month(rows, key):
        from collections import defaultdict
        cnt: dict = defaultdict(lambda: defaultdict(int))
        for r in rows:
            mes = r["mes"]
            if mes not in mes_set: continue
            val = r[key]
            if not val or str(val).strip() in ('', '--', 'None'): continue
            cnt[mes][val.strip()] += 1
        result = []
        for mes in mes_list:
            items = sorted(cnt.get(mes, {}).items(), key=lambda x: -x[1])
            top5 = items[:5]
            otros = sum(v for _, v in items[5:])
            result.append({
                "mes": mes,
                "top5": [{"nombre": n, "cant": c} for n, c in top5],
                "otros": otros,
            })
        return result

    rech_rows = access_directo.ejecutar(f"""
        SELECT Format(fpf.fecha, 'yyyy-mm') as mes,
               sri.[Descripción] as defecto
        FROM ([SoluciónRechazoInterno] sri
        INNER JOIN Trabajos t ON t.iditemtrabajo = sri.[IdItemTrabajo])
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000")
        WHERE fpf.fecha IS NOT NULL
          AND t.códfundición IS NOT NULL
          AND fpf.fecha >= CDate(?) AND fpf.fecha < CDate(?)
    """, [mes_list[0] + "-01", today.replace(day=1).isoformat()])
    rep_rows = access_directo.ejecutar(f"""
        SELECT Format(fpf.fecha, 'yyyy-mm') as mes,
               sri.[DescripciónRepar] as reparacion
        FROM ([SoluciónReparacionInterna] sri
        INNER JOIN Trabajos t ON t.iditemtrabajo = sri.[IdItemTrabajo])
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000")
        WHERE fpf.fecha IS NOT NULL
          AND t.códfundición IS NOT NULL
          AND fpf.fecha >= CDate(?) AND fpf.fecha < CDate(?)
    """, [mes_list[0] + "-01", today.replace(day=1).isoformat()])
    return {
        "meses": mes_list,
        "defectos":    _top5_per_month(rech_rows, "defecto"),
        "reparaciones": _top5_per_month(rep_rows,  "reparacion"),
    }


@app.get("/api/analytics/top_piezas")
def analytics_top_piezas(meses: int = Query(default=6, ge=3, le=12)):
    import datetime as _dt
    today = _dt.date.today()
    mes_list = []
    for i in range(meses, 0, -1):
        m = today.month - i
        y = today.year
        while m <= 0:
            m += 12
            y -= 1
        mes_list.append(f"{y:04d}-{m:02d}")

    def _w2m(year, week):
        jan4 = _dt.date(int(year), 1, 4)
        return (jan4 - _dt.timedelta(days=jan4.weekday()) + _dt.timedelta(weeks=int(week)-1)).strftime("%Y-%m")

    # --- rechazadas per pieza per month (grouped by production date) ---
    rech_rows = access_directo.ejecutar(f"""
        SELECT Format(fpf.fecha, 'yyyy-mm') as mes,
               t.idpesopieza as cod,
               np.nombrepieza as nombre,
               ROUND(SUM(t.cantidadrechazada * pp.pesopieza * IIF(np.coefcompl IS NULL, 1, np.coefcompl)), 1) as kg,
               Fix(SUM(t.cantidadrechazada)) as cant
        FROM ((Trabajos t
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000"))
        INNER JOIN PesosDePiezas pp ON pp.códpieza = t.idpesopieza)
        LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_
        WHERE fpf.fecha IS NOT NULL AND t.códfundición IS NOT NULL
          AND t.cantidadrechazada > 0
          AND fpf.fecha >= CDate(?) AND fpf.fecha < CDate(?)
        GROUP BY Format(fpf.fecha, 'yyyy-mm'), t.idpesopieza, np.nombrepieza
    """, [mes_list[0] + "-01", today.replace(day=1).isoformat()])
    # --- devueltas per pieza per semana ---
    dev_rows = access_directo.ejecutar("""
        SELECT id.año, id.semana, id.códpieza as cod,
               np.nombrepieza as nombre,
               ROUND(SUM(id.[cantidaddevolución] * pp.pesopieza), 1) as kg,
               Fix(SUM(id.[cantidaddevolución])) as cant
        FROM ([ItemDevolución] id
        INNER JOIN PesosDePiezas pp ON pp.códpieza = id.códpieza)
        LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_
        GROUP BY id.año, id.semana, id.códpieza, np.nombrepieza
    """)

    # --- reparadas per pieza per month (grouped by production date) ---
    rep_rows = access_directo.ejecutar(f"""
        SELECT Format(fpf.fecha, 'yyyy-mm') as mes,
               t.idpesopieza as cod,
               np.nombrepieza as nombre,
               ROUND(SUM(t.cantidadreparada * pp.pesopieza * IIF(np.coefcompl IS NULL, 1, np.coefcompl)), 1) as kg,
               Fix(SUM(t.cantidadreparada)) as cant
        FROM ((Trabajos t
        INNER JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(t.códfundición, "000000"))
        INNER JOIN PesosDePiezas pp ON pp.códpieza = t.idpesopieza)
        LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_
        WHERE fpf.fecha IS NOT NULL AND t.códfundición IS NOT NULL
          AND t.cantidadreparada > 0
          AND fpf.fecha >= CDate(?) AND fpf.fecha < CDate(?)
        GROUP BY Format(fpf.fecha, 'yyyy-mm'), t.idpesopieza, np.nombrepieza
    """, [mes_list[0] + "-01", today.replace(day=1).isoformat()])
    mes_set = set(mes_list)
    nombres: dict = {}

    # build rech_map[mes][cod] = kg,  rech_cnt[mes][cod] = cant
    rech_map: dict = {}
    rech_cnt: dict = {}
    for r in rech_rows:
        if r["mes"] not in mes_set:
            continue
        nombres[r["cod"]] = r["nombre"] or f"#{r['cod']}"
        rech_map.setdefault(r["mes"], {})[r["cod"]] = round(r["kg"] or 0, 1)
        rech_cnt.setdefault(r["mes"], {})[r["cod"]] = int(r["cant"] or 0)

    # build dev_map[mes][cod] = kg,  dev_cnt[mes][cod] = cant
    dev_map: dict = {}
    dev_cnt: dict = {}
    for d in dev_rows:
        try:
            m = _w2m(d["año"], d["semana"])
        except Exception:
            continue
        if m not in mes_set:
            continue
        cod = d["cod"]
        nombres.setdefault(cod, d["nombre"] or f"#{cod}")
        dev_map.setdefault(m, {}).setdefault(cod, 0)
        dev_map[m][cod] = round(dev_map[m][cod] + (d["kg"] or 0), 1)
        dev_cnt.setdefault(m, {}).setdefault(cod, 0)
        dev_cnt[m][cod] += int(d["cant"] or 0)

    # merge rech+dev kg and counts
    rd_map: dict = {}
    rd_cnt: dict = {}
    for mes in mes_list:
        rd_map[mes] = {}
        rd_cnt[mes] = {}
        for cod, kg in rech_map.get(mes, {}).items():
            rd_map[mes][cod] = round(rd_map[mes].get(cod, 0) + kg, 1)
            rd_cnt[mes][cod] = rd_cnt[mes].get(cod, 0) + rech_cnt.get(mes, {}).get(cod, 0)
        for cod, kg in dev_map.get(mes, {}).items():
            rd_map[mes][cod] = round(rd_map[mes].get(cod, 0) + kg, 1)
            rd_cnt[mes][cod] = rd_cnt[mes].get(cod, 0) + dev_cnt.get(mes, {}).get(cod, 0)

    # build rep_map[mes][cod] = kg,  rep_cnt[mes][cod] = cant
    rep_map: dict = {}
    rep_cnt: dict = {}
    nombres_rep: dict = {}
    for r in rep_rows:
        if r["mes"] not in mes_set:
            continue
        nombres_rep[r["cod"]] = r["nombre"] or f"#{r['cod']}"
        rep_map.setdefault(r["mes"], {})[r["cod"]] = round(r["kg"] or 0, 1)
        rep_cnt.setdefault(r["mes"], {})[r["cod"]] = int(r["cant"] or 0)

    # disambiguate duplicate names (same nombrepieza, different códpieza)
    def _dedup_nombres(nom_map):
        seen: dict = {}
        for cod, name in list(nom_map.items()):
            if name in seen:
                other = seen[name]
                nom_map[cod]   = f"{name} (#{cod})"
                nom_map[other] = f"{name} (#{other})"
            else:
                seen[name] = cod
    _dedup_nombres(nombres)
    _dedup_nombres(nombres_rep)

    def top5_per_month(mes_map, cnt_map, nom_map):
        result = []
        for mes in mes_list:
            items = sorted(mes_map.get(mes, {}).items(), key=lambda x: -x[1])
            top5 = items[:5]
            otros_kg = round(sum(v for _, v in items[5:]), 1)
            total = round(sum(v for _, v in items), 1)
            cnts = cnt_map.get(mes, {})
            result.append({
                "mes": mes,
                "top5": [{"cod": cod, "nombre": nom_map.get(cod, f"#{cod}"), "kg": round(kg, 1), "cant": cnts.get(cod, 0)} for cod, kg in top5],
                "total": total,
                "otros_kg": otros_kg,
            })
        return result

    return {
        "meses": mes_list,
        "rechazadas_devueltas": top5_per_month(rd_map, rd_cnt, nombres),
        "reparadas":            top5_per_month(rep_map, rep_cnt, nombres_rep),
    }


@app.get("/api/analytics/entregas_pieza")
def analytics_entregas_pieza(
    meses:   int           = Query(default=6, ge=1, le=24),
    cliente: Optional[str] = Query(None),
):
    import datetime as _dt
    desde = (_dt.date.today().replace(day=1) - _dt.timedelta(days=1))
    for _ in range(meses - 1):
        desde = desde.replace(day=1) - _dt.timedelta(days=1)
    desde_str = desde.strftime("%Y-%m")

    extra = ""
    params: list = [desde_str]
    if cliente:
        extra = " AND np.códcliente = ?"
        params.append(cliente)

    rows = access_directo.ejecutar(f"""
        SELECT Format(r.fecharemito, 'yyyy-mm')                    as mes,
               np.id                                           as pieza_id,
               np.nombrepieza                                  as nombre,
               np.códigopiezapuestoporcliente                  as codigo,
               np.códcliente                                   as cliente_cod,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía)     as cliente_nombre,
               SUM(id.cantidad)                                as cantidad,
               ROUND(SUM(id.cantidad * pp.pesopieza * IIF(np.coefcompl IS NULL, 1, np.coefcompl)), 1) as kg_entregado
        FROM (((ItemDetalle id
        INNER JOIN Remitos r         ON r.idnroremito  = id.idnroremito)
        INNER JOIN PesosDePiezas pp  ON pp.códpieza    = id.códpieza)
        INNER JOIN NombreDePiezas np ON np.id          = pp.nombredepiezasid_)
        LEFT JOIN Clientes c   ON c.códigocliente = np.códcliente
        WHERE r.idnroremito > 10000 AND r.idnroremito < 90000
          AND id.cantidad > 0
          AND Format(r.fecharemito, 'yyyy-mm') >= ?
          AND Format(r.fecharemito, 'yyyy-mm') <= Format(Date(), 'yyyy-mm')
          {extra}
        GROUP BY Format(r.fecharemito, 'yyyy-mm'), np.id, np.nombrepieza, np.códigopiezapuestoporcliente,
                 np.códcliente, c.nombrefantasía, c.nombrecliente
        ORDER BY Format(r.fecharemito, 'yyyy-mm') DESC,
                 ROUND(SUM(id.cantidad * pp.pesopieza * IIF(np.coefcompl IS NULL, 1, np.coefcompl)), 1) DESC
    """, params)
    return [dict(r) for r in rows]


@app.get("/api/analytics/clientes/{codigo}")
def analytics_cliente_detail(codigo: str):
    conn = get_db()
    try:
        cl = _access_first("""
            SELECT c.códigocliente as codigo,
                   c.nombrecliente as nombre,
                   IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as fantasia,
                   c.cuit,
                   c.contacto,
                   c.[e-mail para contacto] as email,
                   c.[página web] as web,
                   c.condpago,
                   tcp.nombrecondiciondepago as condpago_desc,
                   c.observaciones,
                   c.observacionespararemitos as obs_remitos,
                   c.fechacreación as fecha_creacion,
                   c.porcentajefalta,
                   c.porcentajeexceso,
                   c.cantidadlímite as cantidad_limite,
                   c.ivaresponsableinscripto as iva_ri,
                   c.precioendolares as precio_usd
            FROM Clientes c
            LEFT JOIN TipoCondicionPago tcp ON c.condpago = tcp.idcondpago
            WHERE c.códigocliente = ?
        """, (codigo,))
        if not cl:
            raise HTTPException(404, f"Cliente '{codigo}' no encontrado")

        # Annual deliveries via ItemDetallePedido → Pedidos (with kg via pesoestablecido)
        # Use p.fechapedido as year source — fechacargaot is NULL on ~85% of rows
        ent_rows = access_directo.ejecutar("""
            SELECT Format(p.fechapedido, 'yyyy') as año,
                   IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) as entregadas,
                   IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada)) as rechazadas,
                   IIF(SUM(t.cantidadaprobada) IS NULL, 0, SUM(t.cantidadaprobada)) as aprobadas,
                   ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadentregada * np.pesoestablecido, 0)), 1) as kg_entregadas,
                   ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadrechazada * np.pesoestablecido, 0)), 1) as kg_rechazadas
            FROM ((Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
            LEFT JOIN NombreDePiezas np ON idp.idpieza = np.id
            WHERE p.códigocliente = ? AND t.cantidadentregada > 0
              AND p.fechapedido IS NOT NULL
            GROUP BY Format(p.fechapedido, 'yyyy') ORDER BY Format(p.fechapedido, 'yyyy')
        """, (codigo,))

        # Annual returns: ItemDevolución → PesosDePiezas → NombreDePiezas (with kg)
        dev_rows = access_directo.ejecutar("""
            SELECT (id.año & '') as año,
                   IIF(SUM(id.[cantidaddevolución]) IS NULL, 0, SUM(id.[cantidaddevolución])) as devueltas,
                   ROUND(SUM(IIF(np.pesoestablecido > 0, id.[cantidaddevolución] * np.pesoestablecido, 0)), 1) as kg_devueltas
            FROM ([ItemDevolución] id
            INNER JOIN PesosDePiezas pp ON id.códpieza = pp.códpieza)
            INNER JOIN NombreDePiezas np ON pp.nombredepiezasid_ = np.id
            WHERE np.códcliente = ?
            GROUP BY id.año ORDER BY id.año
        """, (codigo,))
        dev_map = {r["año"]: dict(r) for r in dev_rows}

        anual = []
        total_ent = total_dev = total_rech = 0
        for r in ent_rows:
            dv = dev_map.get(r["año"], {})
            dev = dv.get("devueltas", 0)
            ent = r["entregadas"]
            rech = r["rechazadas"]
            total_ent  += ent
            total_dev  += dev
            total_rech += rech
            anual.append({
                "año": r["año"],
                "entregadas": ent,
                "rechazadas": rech,
                "aprobadas": r["aprobadas"],
                "devueltas": dev,
                "kg_entregadas": r["kg_entregadas"] or 0.0,
                "kg_rechazadas": r["kg_rechazadas"] or 0.0,
                "kg_devueltas":  dv.get("kg_devueltas", 0.0),
                "tasa": round(dev / ent * 100, 2) if ent else 0,
            })

        # Pieces list with delivery + return totals
        piezas_rows = access_directo.ejecutar("""
            SELECT np.id as pieza_id,
                   np.códigopiezapuestoporcliente as codigo_pieza,
                   np.nombrepieza as nombre,
                   np.pesoestablecido as peso,
                   IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) as entregadas,
                   IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada)) as rechazadas
            FROM ((Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
            INNER JOIN NombreDePiezas np ON idp.idpieza = np.id
            WHERE p.códigocliente = ? AND t.cantidadentregada > 0
            GROUP BY np.id, np.códigopiezapuestoporcliente, np.nombrepieza, np.pesoestablecido
            ORDER BY Sum(t.cantidadentregada) DESC
        """, (codigo,))

        # Returns per piece (batch query): ItemDevolución → PesosDePiezas → NombreDePiezas
        dev_pieza: dict[int, int] = {}
        if piezas_rows:
            ids = tuple(r["pieza_id"] for r in piezas_rows)
            ph = ",".join("?" * len(ids))
            dp = access_directo.ejecutar(
                f"""
                SELECT pp.nombredepiezasid_, IIF(SUM(id.[cantidaddevolución]) IS NULL, 0, SUM(id.[cantidaddevolución])) as devueltas
                FROM [ItemDevolución] id
                INNER JOIN PesosDePiezas pp ON id.códpieza = pp.códpieza
                WHERE pp.nombredepiezasid_ IN ({ph}) GROUP BY pp.nombredepiezasid_
                """,
                ids,
            )
            dev_pieza = {r["nombredepiezasid_"]: r["devueltas"] for r in dp}

        alertas_por_pieza = _piezas_config_alertas_map(conn)

        piezas = []
        for r in piezas_rows:
            ent = r["entregadas"]
            dev = dev_pieza.get(r["pieza_id"], 0)
            piezas.append({
                "pieza_id": r["pieza_id"],
                "codigo_pieza": r["codigo_pieza"],
                "nombre": r["nombre"],
                "peso": r["peso"] if r["peso"] and r["peso"] > 0 else None,
                "entregadas": ent,
                "rechazadas": r["rechazadas"],
                "devueltas": dev,
                "tasa_devolucion": round(dev / ent * 100, 2) if ent else 0,
                **{campo: bool(valor) for campo, valor in alertas_por_pieza.get(
                    r["pieza_id"], _SIN_ALERTAS_CALIDAD,
                ).items()},
            })

        todas_con_probeta = bool(piezas) and all(r["pide_probeta_traccion"] for r in piezas)
        catalogo = access_directo.ejecutar(
            "SELECT id FROM NombreDePiezas WHERE códcliente = ?", [codigo],
        ) if any(r["pide_dureza_lote"] for r in alertas_por_pieza.values()) else []
        todas_con_dureza_lote = bool(catalogo) and all(
            alertas_por_pieza.get(r["id"], _SIN_ALERTAS_CALIDAD)["pide_dureza_lote"] for r in catalogo
        )

        mensual_cl = access_directo.ejecutar("""
            SELECT Format(p.fechapedido, 'yyyy') AS año,
                   Month(p.fechapedido) AS mes,
                   IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) AS entregadas,
                   IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada)) AS rechazadas,
                   ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadentregada * np.pesoestablecido, 0)), 1) AS kg_entregadas,
                   ROUND(SUM(IIF(np.pesoestablecido > 0, t.cantidadrechazada * np.pesoestablecido, 0)), 1) AS kg_rechazadas
            FROM ((Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
            LEFT JOIN NombreDePiezas np ON idp.idpieza = np.id
            WHERE p.códigocliente = ? AND t.cantidadentregada > 0
              AND p.fechapedido IS NOT NULL
            GROUP BY Format(p.fechapedido, 'yyyy'), Month(p.fechapedido)
            ORDER BY Format(p.fechapedido, 'yyyy'), Month(p.fechapedido)
        """, (codigo,))

        return {
            "cliente": dict(cl),
            "total_entregadas": total_ent,
            "total_devueltas": total_dev,
            "total_rechazadas": total_rech,
            "tasa_total": round(total_dev / total_ent * 100, 2) if total_ent else 0,
            "n_piezas": len(piezas),
            "anual": anual,
            "mensual": [dict(r) for r in mensual_cl],
            "piezas": piezas,
            "todas_con_probeta": todas_con_probeta,
            "todas_con_dureza_lote": todas_con_dureza_lote,
            "raw": _raw("Clientes", "códigocliente", codigo),
        }
    finally:
        conn.close()


@app.get("/api/analytics/piezas/{pieza_id}")
def analytics_pieza_detail(pieza_id: int):
    conn = get_db()
    try:
        pieza = _access_first("""
            SELECT id as pieza_id, códcliente as codigo_cliente,
                   códigopiezapuestoporcliente as codigo_pieza,
                   nombrepieza as nombre,
                   pesoestablecido as peso
            FROM NombreDePiezas WHERE id = ?
        """, (pieza_id,))
        if not pieza:
            raise HTTPException(404, f"Pieza {pieza_id} no encontrada")

        # Annual delivery from Trabajos via ItemDetallePedido → Pedidos
        # Use p.fechapedido — fechacargaot is NULL on ~85% of rows
        ent_rows = access_directo.ejecutar("""
            SELECT Format(p.fechapedido, 'yyyy') as año,
                   IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) as entregadas,
                   IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada)) as rechazadas,
                   IIF(SUM(t.cantidadaprobada) IS NULL, 0, SUM(t.cantidadaprobada)) as aprobadas
            FROM (Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido
            WHERE idp.idpieza = ? AND t.cantidadentregada > 0
              AND p.fechapedido IS NOT NULL
            GROUP BY Format(p.fechapedido, 'yyyy') ORDER BY Format(p.fechapedido, 'yyyy')
        """, (pieza_id,))

        # Annual returns: ItemDevolución → PesosDePiezas (filter by NombreDePiezas.id)
        dev_rows = access_directo.ejecutar("""
            SELECT (id.año & '') as año,
                   IIF(SUM(id.[cantidaddevolución]) IS NULL, 0, SUM(id.[cantidaddevolución])) as devueltas
            FROM [ItemDevolución] id
            INNER JOIN PesosDePiezas pp ON id.códpieza = pp.códpieza
            WHERE pp.nombredepiezasid_ = ?
            GROUP BY id.año ORDER BY id.año
        """, (pieza_id,))
        dev_map = {r["año"]: r["devueltas"] for r in dev_rows}
        ent_map = {r["año"]: r for r in ent_rows}

        # Merge years from both sources so return-only years also appear
        all_years = sorted(set(ent_map) | set(dev_map))
        anual = []
        for año in all_years:
            er = ent_map.get(año)
            dev = dev_map.get(año, 0)
            ent = er["entregadas"] if er else 0
            anual.append({
                "año": año,
                "entregadas": ent,
                "rechazadas": er["rechazadas"] if er else 0,
                "aprobadas": er["aprobadas"] if er else 0,
                "devueltas": dev,
                "tasa": round(dev / ent * 100, 2) if ent else 0,
            })

        defectos = _sum_defects_access("pp.nombredepiezasid_ = ?", [pieza_id])

        # InfTécnica* tables — each has (idpieza, resumen, detalle, [extras])
        def _inf(table, extras=None):
            row = _access_first(
                f'SELECT * FROM [{table}] WHERE idpieza = ?', (pieza_id,)
            )
            if not row:
                return None
            d = {k.lower(): v for k, v in row.items()}
            d.pop("idpieza", None)
            return d

        inftecnica = {
            "pieza":    _inf("InfTécnicaPieza"),
            "calidad":  _inf("InfTécnicaCalidad"),
            "rebaba":   _inf("InfTécnicaRebaba"),
            "noyeria":  _inf("InfTécnicaNoyería"),
            "moldeo":   _inf("InfTécnicaMoldeo"),
            "colada":   _inf("InfTécnicaColada"),
        }

        cfg = conn.execute(
            "SELECT pide_probeta_traccion, pide_dureza_lote FROM _piezas_config WHERE pieza_id = ?", (pieza_id,)
        ).fetchone()
        pide_probeta = bool(cfg["pide_probeta_traccion"]) if cfg else False

        peso_pz = pieza["peso"] or 0
        mensual_pz = access_directo.ejecutar("""
            SELECT Format(p.fechapedido, 'yyyy') AS año,
                   Month(p.fechapedido) AS mes,
                   IIF(SUM(t.cantidadentregada) IS NULL, 0, SUM(t.cantidadentregada)) AS entregadas,
                   IIF(SUM(t.cantidadrechazada) IS NULL, 0, SUM(t.cantidadrechazada)) AS rechazadas
            FROM (Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido
            WHERE idp.idpieza = ? AND t.cantidadentregada > 0
              AND p.fechapedido IS NOT NULL
            GROUP BY Format(p.fechapedido, 'yyyy'), Month(p.fechapedido)
            ORDER BY Format(p.fechapedido, 'yyyy'), Month(p.fechapedido)
        """, (pieza_id,))
        # kg computed from known peso (single pieza, no JOIN needed)
        mensual_pz_out = []
        for r in mensual_pz:
            d2 = dict(r)
            d2["kg_entregadas"] = round(d2["entregadas"] * peso_pz, 1) if peso_pz else 0.0
            d2["kg_rechazadas"] = round(d2["rechazadas"] * peso_pz, 1) if peso_pz else 0.0
            mensual_pz_out.append(d2)

        return {
            "pieza": dict(pieza),
            "anual": anual,
            "mensual": mensual_pz_out,
            "defectos": defectos,
            "inftecnica": inftecnica,
            "pide_probeta_traccion": pide_probeta,
            "pide_dureza_lote": bool(cfg["pide_dureza_lote"]) if cfg else False,
            "raw": _raw("NombreDePiezas", "id", pieza_id),
        }
    finally:
        conn.close()


@app.get("/api/analytics/defectos")
def analytics_defectos(
    cliente: Optional[str] = Query(None),
    año: Optional[int] = Query(None),
):
    filtros, params = [], []
    if cliente:
        filtros.append("np.códcliente = ?")
        params.append(cliente)
    if año:
        filtros.append("id.año = ?")
        params.append(año)
    condicion = " AND ".join(filtros)
    defectos = _sum_defects_access(condicion, params)
    where = f"WHERE {condicion}" if condicion else ""
    top_piezas = access_directo.ejecutar(f"""
        SELECT TOP 15 np.id AS pieza_id, np.nombrepieza AS nombre, SUM(id.cantidaddevolución) AS devueltas
        FROM ((ItemDevolución id
            INNER JOIN PesosDePiezas pp ON id.códpieza = pp.códpieza)
            INNER JOIN NombreDePiezas np ON pp.nombredepiezasid_ = np.id)
        {where}
        GROUP BY np.id, np.nombrepieza
        ORDER BY SUM(id.cantidaddevolución) DESC, np.id
    """, params)
    for r in top_piezas:
        r["devueltas"] = r["devueltas"] or 0
    return {"defectos": defectos, "top_piezas": top_piezas}


# ── Shared query helper ───────────────────────────────────────────────────────

@app.get("/api/estados_ot")
def get_estados_ot():
    """Access directo (Fase 1: puro_access simple)."""
    return access_directo.ejecutar(
        "SELECT códigoestado AS codigo, leyendaestado AS leyenda, "
        "comentarios, prioridad FROM Estados ORDER BY prioridad"
    )


_EST_LABELS: dict = {
    'K': 'Cumplido Auto',   'k': 'Cumplido Auto',
    'D': 'Cumplido Manual', 'd': 'Cumplido Manual',
    'A': 'Anulado c/Imp',   'a': 'Anulado c/Imp',
    'B': 'Anulado s/Imp',
    'R': 'Remito s/Ctrl',
    'L': 'Listo p/Entregar',
    'P': 'Programado',
    'I': 'Inicial',
    'F': 'Fundido',
    'O': 'Impreso',
    'C': 'Confirmado',
    'Y': 'Para Cumplir',
    'T': 'Trabajando',
    'M': 'Moldeado',
}

def _est_map(conn: sqlite3.Connection) -> dict:
    return _EST_LABELS


# ── Pedidos ───────────────────────────────────────────────────────────────────

def _paginar_access(id_sql: str, params: list, pk: str, page: int, page_size: int, ids_permitidos: set[int] | None = None):
    """Primera pasada de la paginación de listados Access-directo: trae SOLO
    la columna id (filtrada/ordenada), nunca el resto de las columnas de
    toda la tabla -- Jet no tiene OFFSET, pero además un listado de ~20-30
    mil filas completas (texto largo incluido) tarda decenas de segundos en
    serializarse por el sidecar; solo el id, en cambio, es rápido incluso
    sin filtro. Devuelve (ids de la página pedida, total de filas que
    matchean). El llamador hace una segunda consulta acotada a esos ids
    (WHERE pk IN (...)) para traer el resto de las columnas de esa página
    nada más."""
    if ids_permitidos is not None and not ids_permitidos:
        return [], 0
    id_rows = access_directo.ejecutar(id_sql, params)
    all_ids = [r[pk] for r in id_rows if ids_permitidos is None or r[pk] in ids_permitidos]
    total = len(all_ids)
    offset = (page - 1) * page_size
    return all_ids[offset:offset + page_size], total


@app.get("/api/pedidos")
def get_pedidos(
    año: Optional[int] = Query(None),
    meses: Optional[int] = Query(None, ge=1, le=24),
    cliente: Optional[str] = Query(None),
    estado: Optional[str] = Query(None),
    search:    List[str]      = Query(default=[]),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """Access directo (Fase 1: puro_access media) -- paginación en dos
    pasadas (ver _paginar_access), porque Jet no tiene OFFSET y traer la
    tabla completa con todas sus columnas para después recortarla en
    Python tardaba decenas de segundos con esta cantidad de filas."""
    est = _est_map(None)
    wp, pa = [], []
    if año:
        wp.append("Year(p.fechapedido) = ?"); pa.append(año)
    if meses:
        wp.append("p.fechapedido >= DateAdd('m', ?, Now())"); pa.append(-meses)
    if cliente:
        wp.append("p.códigocliente = ?"); pa.append(cliente)
    if estado:
        wp.append("p.estadopedido = ?"); pa.append(estado)
    for term in search:
        s = f"%{term.strip()}%"
        wp.append("(IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) LIKE ? OR CStr(p.nropedido) LIKE ? OR p.observaciones LIKE ? OR p.códigocliente LIKE ?)")
        pa.extend([s, s, s, s])
    where = ("WHERE " + " AND ".join(wp)) if wp else ""
    base_from = "FROM Pedidos p INNER JOIN Clientes c ON p.códigocliente = c.códigocliente"

    page_ids, total = _paginar_access(
        f"SELECT p.idpedido {base_from} {where} ORDER BY p.fechapedido DESC", pa, "idpedido", page, page_size,
    )
    rows = []
    if page_ids:
        ph = ",".join("?" * len(page_ids))
        rows = access_directo.ejecutar(f"""
            SELECT p.idpedido, p.nropedido, p.códigocliente,
                   IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
                   p.fechapedido, p.estadopedido, p.observaciones
            {base_from} WHERE p.idpedido IN ({ph}) ORDER BY p.fechapedido DESC
        """, page_ids)

    ids = [r["idpedido"] for r in rows]
    cnt_map: dict = {}
    if ids:
        ph = ",".join("?" * len(ids))
        for r in access_directo.ejecutar(
            f"SELECT idpedido, COUNT(*) as n FROM ItemDetallePedido WHERE idpedido IN ({ph}) GROUP BY idpedido", ids
        ):
            cnt_map[r["idpedido"]] = r["n"]

    result = []
    for d in rows:
        d["estado_label"] = est.get(d["estadopedido"] or "", d["estadopedido"] or "")
        d["n_items"] = cnt_map.get(d["idpedido"], 0)
        result.append(d)

    return {"rows": result, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size)}


@app.get("/api/pedidos/{pedido_id}")
def get_pedido_detail(pedido_id: int):
    """Access directo (Fase 1: puro_access media) -- CASE WHEN (sin CTE, así
    que no entra en el cluster diferido) se traduce a IIF; COALESCE de dos
    MAX() se resuelve con un IIF anidado sobre esos mismos dos MAX()."""
    est = _est_map(None)
    p_rows = access_directo.ejecutar("""
        SELECT p.idpedido, p.nropedido, p.códigocliente,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
               p.fechapedido, p.estadopedido, p.observaciones,
               p.parastock, p.pagoanticipado, p.confirmarpedido
        FROM Pedidos p INNER JOIN Clientes c ON p.códigocliente = c.códigocliente
        WHERE p.idpedido = ?
    """, [pedido_id])
    if not p_rows:
        raise HTTPException(404, f"Pedido {pedido_id} no encontrado")

    items = access_directo.ejecutar("""
        SELECT idp.iditempedido, idp.cantidadpedida, idp.fechadeentrega,
               idp.estadoitem, idp.fechasolicitadaentrega,
               np.id as pieza_id, np.nombrepieza,
               np.códigopiezapuestoporcliente as codigo_pieza,
               SUM(t.cantidadentregada) as entregadas,
               SUM(t.cantidadrechazada) as rechazadas,
               SUM(t.cantidadproducida) as producidas,
               last_ot.ot_id,
               t_last.estadotrabajo AS ot_estado
        FROM ((((ItemDetallePedido idp
            INNER JOIN NombreDePiezas np ON idp.idpieza = np.id)
            LEFT JOIN Trabajos t ON idp.iditempedido = t.iditempedido)
            LEFT JOIN (
                SELECT iditempedido,
                       IIF(MAX(IIF(UCase(estadotrabajo) NOT IN ('A','B'), iditemtrabajo, NULL)) IS NOT NULL,
                           MAX(IIF(UCase(estadotrabajo) NOT IN ('A','B'), iditemtrabajo, NULL)),
                           MAX(iditemtrabajo)) AS ot_id
                FROM Trabajos GROUP BY iditempedido
            ) last_ot ON last_ot.iditempedido = idp.iditempedido)
            LEFT JOIN Trabajos t_last ON t_last.iditemtrabajo = last_ot.ot_id)
        WHERE idp.idpedido = ?
        GROUP BY idp.iditempedido, idp.cantidadpedida, idp.fechadeentrega,
                 idp.estadoitem, idp.fechasolicitadaentrega, np.id, np.nombrepieza,
                 np.códigopiezapuestoporcliente, last_ot.ot_id, t_last.estadotrabajo
        ORDER BY np.nombrepieza
    """, [pedido_id])

    pd_dict = p_rows[0]
    pd_dict["estado_label"] = est.get(pd_dict["estadopedido"] or "", pd_dict["estadopedido"] or "")
    result_items = []
    for d in items:
        for c in ("entregadas", "rechazadas", "producidas"):
            d[c] = d.get(c) or 0
        d["estado_label"] = est.get(d["estadoitem"] or "", d["estadoitem"] or "")
        code = d.get("ot_estado") or ""
        d["ot_estado"] = est.get(code, code) if code else None
        result_items.append(d)
    return {"pedido": pd_dict, "items": result_items,
            "raw": _raw("Pedidos", "idpedido", pedido_id)}


# ── Remitos ───────────────────────────────────────────────────────────────────

@app.get("/api/remitos")
def get_remitos(
    año: Optional[int] = Query(None),
    meses: Optional[int] = Query(None, ge=1, le=24),
    cliente: Optional[str] = Query(None),
    search:    List[str]  = Query(default=[]),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """Access directo (Fase 1: puro_access media) -- paginación en dos
    pasadas (ver _paginar_access)."""
    wp, pa = [], []
    if año:
        wp.append("Year(r.fecharemito) = ?"); pa.append(año)
    if meses:
        wp.append("r.fecharemito >= DateAdd('m', ?, Now())"); pa.append(-meses)
    if cliente:
        wp.append("r.códigocliente = ?"); pa.append(cliente)
    for term in search:
        s = f"%{term.strip()}%"
        wp.append("(IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) LIKE ? OR CStr(r.idnroremito) LIKE ? OR r.observaciones LIKE ? OR r.códigocliente LIKE ?)")
        pa.extend([s, s, s, s])
    where = ("WHERE " + " AND ".join(wp)) if wp else ""
    base_from = "FROM Remitos r INNER JOIN Clientes c ON r.códigocliente = c.códigocliente"

    page_ids, total = _paginar_access(
        f"SELECT r.idnroremito {base_from} {where} ORDER BY r.fecharemito DESC", pa, "idnroremito", page, page_size,
    )
    rows = []
    if page_ids:
        ph = ",".join("?" * len(page_ids))
        rows = access_directo.ejecutar(f"""
            SELECT r.idnroremito, r.códigocliente,
                   IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
                   r.fecharemito, r.marcacontrolado, r.observaciones
            {base_from} WHERE r.idnroremito IN ({ph}) ORDER BY r.fecharemito DESC
        """, page_ids)

    ids = [r["idnroremito"] for r in rows]
    cnt_map2: dict = {}
    if ids:
        ph = ",".join("?" * len(ids))
        for r in access_directo.ejecutar(
            f"SELECT idnroremito, COUNT(*) as n, SUM(cantidad) as total_pzas FROM ItemDetalle WHERE idnroremito IN ({ph}) GROUP BY idnroremito", ids
        ):
            cnt_map2[r["idnroremito"]] = (r["n"], r["total_pzas"] or 0)

    result = []
    for d in rows:
        ic = cnt_map2.get(d["idnroremito"], (0, 0))
        d["n_items"] = ic[0]; d["total_piezas"] = ic[1]
        result.append(d)
    return {"rows": result, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size)}


@app.get("/api/remitos/{remito_id}")
def get_remito_detail(remito_id: int):
    """Access directo (Fase 1: puro_access media)."""
    r_rows = access_directo.ejecutar("""
        SELECT r.idnroremito, r.códigocliente,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
               r.fecharemito, r.marcacontrolado, r.observaciones
        FROM Remitos r INNER JOIN Clientes c ON r.códigocliente = c.códigocliente
        WHERE r.idnroremito = ?
    """, [remito_id])
    if not r_rows:
        raise HTTPException(404, f"Remito {remito_id} no encontrado")

    items = access_directo.ejecutar("""
        SELECT d.iditemdetalle, d.cantidad, d.iditemtrabajo,
               np.id as pieza_id, np.nombrepieza,
               np.códigopiezapuestoporcliente as codigo_pieza
        FROM (ItemDetalle d
            INNER JOIN PesosDePiezas pp ON d.códpieza = pp.códpieza)
            INNER JOIN NombreDePiezas np ON pp.nombredepiezasid_ = np.id
        WHERE d.idnroremito = ?
        GROUP BY d.iditemdetalle, d.cantidad, d.iditemtrabajo, np.id, np.nombrepieza, np.códigopiezapuestoporcliente
        ORDER BY np.nombrepieza
    """, [remito_id])

    return {"remito": r_rows[0], "items": items,
            "raw": _raw("Remitos", "idnroremito", remito_id)}


# ── Piezas ────────────────────────────────────────────────────────────────────

@app.get("/api/piezas")
def get_piezas(
    cliente:   Optional[str]  = Query(None),
    search:    List[str]      = Query(default=[]),
    habilitado: Optional[bool] = Query(None),
    page:      int            = Query(1, ge=1),
    page_size: int            = Query(50, ge=1, le=200),
):
    return _listar_piezas(cliente, search, habilitado, page, page_size)


@app.get("/api/piezas/tiempos_moldeo")
def get_piezas_tiempos_moldeo(
    cliente: Optional[str] = Query(None),
    search: List[str] = Query(default=[]),
    habilitado: Optional[bool] = Query(None),
    solo_con_estimacion: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    user: dict = Depends(_get_auth_user),
):
    conn = get_db()
    try:
        tiempos = _moldeo_tiempos_por_pieza(conn)
    finally:
        conn.close()
    ids = {pieza_id for pieza_id, datos in tiempos.items()
           if datos["minutos_caja"] is not None or datos["minutos_noyo"] is not None} if solo_con_estimacion else None
    resultado = _listar_piezas(cliente, search, habilitado, page, page_size, ids)
    for fila in resultado["rows"]:
        fila["tiempos_moldeo"] = tiempos.get(fila["id"])
    return resultado


def _listar_piezas(
    cliente: str | None, search: list[str], habilitado: bool | None, page: int, page_size: int,
    ids_permitidos: set[int] | None = None,
):
    """Access directo (Fase 1: puro_access media) -- mismo patrón de
    paginación en Python que get_pedidos (sin OFFSET en Jet)."""
    wp, pa = [], []
    if cliente:
        wp.append("np.códcliente = ?"); pa.append(cliente)
    for term in search:
        s = f"%{term.strip()}%"
        wp.append(
            "(np.nombrepieza LIKE ? OR np.códigopiezapuestoporcliente LIKE ?"
            " OR c.códigocliente LIKE ? OR c.nombrecliente LIKE ? OR c.nombrefantasía LIKE ?)"
        )
        pa.extend([s, s, s, s, s])
    if habilitado is not None:
        wp.append("np.habilitado = ?"); pa.append(bool(habilitado))
    where = ("WHERE " + " AND ".join(wp)) if wp else ""
    base_from = "FROM NombreDePiezas np LEFT JOIN Clientes c ON np.códcliente = c.códigocliente"

    page_ids, total = _paginar_access(
        f"SELECT np.id {base_from} {where} ORDER BY np.nombrepieza", pa, "id", page, page_size,
        ids_permitidos,
    )
    rows = []
    if page_ids:
        ph = ",".join("?" * len(page_ids))
        rows = access_directo.ejecutar(f"""
            SELECT np.id, np.códcliente,
                   IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
                   np.códigopiezapuestoporcliente as codigo_pieza,
                   np.nombrepieza, np.tipofacturación, np.habilitado,
                   np.pesoestablecido, np.especificacionmaterial
            {base_from} WHERE np.id IN ({ph}) ORDER BY np.nombrepieza
        """, page_ids)

    return {"rows": rows, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size)}


# ── Modelos ───────────────────────────────────────────────────────────────────

@app.get("/api/modelos")
def get_modelos(
    cliente:    Optional[str]  = Query(None),
    search:     List[str]      = Query(default=[]),
    habilitado: Optional[bool] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """Access directo (Fase 1: puro_access media) -- mismo patrón de
    paginación en Python que get_pedidos (sin OFFSET en Jet)."""
    wp, pa = [], []
    if cliente:
        wp.append("m.códigodueño = ?"); pa.append(cliente)
    for term in search:
        s = f"%{term.strip()}%"
        wp.append("(m.nombremodelo LIKE ? OR m.descripciónmodelo LIKE ? OR CStr(m.códigomodelo) LIKE ? OR m.códigomodelopuestoporcliente LIKE ? OR c.códigocliente LIKE ? OR c.nombrecliente LIKE ? OR c.nombrefantasía LIKE ?)")
        pa.extend([s, s, s, s, s, s, s])
    if habilitado is not None:
        wp.append("m.habilitado = ?"); pa.append(bool(habilitado))
    where = ("WHERE " + " AND ".join(wp)) if wp else ""
    base_from = """FROM (Modelos m
            LEFT JOIN Clientes c ON m.códigodueño = c.códigocliente)
            LEFT JOIN TiposModelo tm ON m.tipomodelo = tm.tipomodelo"""

    page_ids, total = _paginar_access(
        f"SELECT m.códigomodelo {base_from} {where} ORDER BY m.existencia DESC, m.nombremodelo",
        pa, "códigomodelo", page, page_size,
    )
    rows = []
    if page_ids:
        ph = ",".join("?" * len(page_ids))
        rows = access_directo.ejecutar(f"""
            SELECT m.códigomodelo, m.códigodueño,
                   IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
                   m.códigomodelopuestoporcliente as codigo_cliente,
                   m.nombremodelo, m.descripciónmodelo,
                   tm.nombretipomodelo as tipo_label,
                   m.existencia, m.habilitado, m.fechaultimomovimiento
            {base_from}
            WHERE m.códigomodelo IN ({ph})
            ORDER BY m.existencia DESC, m.nombremodelo
        """, page_ids)

    return {"rows": rows, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size)}


@app.get("/api/modelos/{modelo_id}")
def get_modelo_detail(modelo_id: int, user: Optional[dict] = Depends(_get_auth_user_optional)):
    """Mixto (Fase 1): Modelos/Piezas/Movimientos/Fotos vienen de Access
    directo; _pieza_peso_real y _dato_oculto_info son tablas propias de
    GNC_API sin equivalente en Access -- conn sigue abierta solo para esas
    dos, nunca para una tabla de Access."""
    es_admin = bool(user and user.get("is_admin"))
    conn = get_db()
    try:
        m_rows = access_directo.ejecutar("""
            SELECT m.códigomodelo, m.códigodueño,
                   IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
                   m.códigomodelopuestoporcliente as codigo_cliente,
                   m.nombremodelo, m.descripciónmodelo,
                   tm.nombretipomodelo as tipo_label,
                   m.existencia, m.habilitado, m.cantidadmodelos,
                   m.noyeríapasta, m.noyeríashell, m.noyeríafenólica,
                   m.fechaultimomovimiento, m.ultimomovimientomodelo,
                   m.documentoultimomovimiento
            FROM (Modelos m
                LEFT JOIN Clientes c ON m.códigodueño = c.códigocliente)
                LEFT JOIN TiposModelo tm ON m.tipomodelo = tm.tipomodelo
            WHERE m.códigomodelo = ?
        """, [modelo_id])
        if not m_rows:
            raise HTTPException(404, f"Modelo {modelo_id} no encontrado")

        piezas_dicts = access_directo.ejecutar("""
            SELECT np.id as pieza_id, np.nombrepieza,
                   np.códigopiezapuestoporcliente as codigo_pieza, np.habilitado
            FROM PiezasPorModelo pm
            INNER JOIN NombreDePiezas np ON pm.códpieza = np.id
            WHERE pm.códmodelo = ?
            ORDER BY np.nombrepieza
        """, [modelo_id])
        for d in piezas_dicts:
            existe_archivo = _pieza_foto_path(d["pieza_id"]).exists()
            oculta = _dato_oculto_info(conn, "pieza", d["pieza_id"]) if existe_archivo else None
            d["foto_existe"] = existe_archivo and (es_admin or not oculta)
            d["foto_oculta"] = oculta if es_admin else None
            peso_fila = conn.execute(
                "SELECT peso_kg FROM _pieza_peso_real WHERE pieza_id=?", (d["pieza_id"],)
            ).fetchone()
            peso_oculto = _dato_oculto_info(conn, "pieza_peso", d["pieza_id"]) if peso_fila else None
            d["peso_kg"] = peso_fila["peso_kg"] if peso_fila and (es_admin or not peso_oculto) else None
            d["peso_oculto"] = peso_oculto if es_admin else None

        # MovimientoModelos es de Access; TiposOperacionModelo es una tabla
        # propia (CREATE TABLE IF NOT EXISTS sin prefijo "_", excepción a la
        # convención -- ver gotcha en memoria) -- no se pueden cruzar en una
        # sola consulta porque viven en bases distintas, se resuelve el
        # lookup acá en vez de con un JOIN.
        movimientos = access_directo.ejecutar("""
            SELECT TOP 30 mm.fechaoperación, UCase(mm.operación) as operación, mm.observaciones
            FROM MovimientoModelos mm
            WHERE mm.códigomodelo = ?
            ORDER BY mm.fechaoperación DESC
        """, [modelo_id])
        tipos_op = {
            r["codigo"]: r["descripcion"]
            for r in conn.execute("SELECT codigo, descripcion FROM TiposOperacionModelo").fetchall()
        }
        for d in movimientos:
            d["operacion_desc"] = tipos_op.get(d["operación"], d["operación"])

        fotos = _fotos_modelos_access([modelo_id]).get(modelo_id, [])

        existe_foto_subida = _modelo_foto_subida_path(modelo_id).exists()
        oculta_modelo = _dato_oculto_info(conn, "modelo", modelo_id) if existe_foto_subida else None
        return {
            "modelo": m_rows[0],
            "piezas": piezas_dicts,
            "movimientos": movimientos,
            "fotos": fotos,
            "fotos_count": len(fotos),
            "fotos_disponibles": bool(FOTOS_MODELOS_PATHS),
            "foto_subida_existe": existe_foto_subida and (es_admin or not oculta_modelo),
            "foto_subida_oculta": oculta_modelo if es_admin else None,
            "raw": _raw("Modelos", "códigomodelo", modelo_id),
        }
    finally:
        conn.close()


@app.get("/api/modelos/{modelo_id}/nav")
def get_modelo_nav(
    modelo_id: int,
    cliente: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    habilitado: Optional[bool] = Query(None),
):
    """Access directo (Fase 1: puro_access media) -- sin funciones de
    ventana (Jet no las tiene): se trae solo el id en el orden correcto y
    se calcula anterior/siguiente/posición/total por índice en Python."""
    wp, pa = [], []
    if cliente:
        wp.append("m.códigodueño = ?"); pa.append(cliente)
    if search:
        s = f"%{search.strip()}%"
        wp.append("(m.nombremodelo LIKE ? OR m.descripciónmodelo LIKE ? OR CStr(m.códigomodelo) LIKE ? OR m.códigomodelopuestoporcliente LIKE ?)")
        pa.extend([s, s, s, s])
    if habilitado is not None:
        wp.append("m.habilitado = ?"); pa.append(bool(habilitado))
    where = ("WHERE " + " AND ".join(wp)) if wp else ""
    rows = access_directo.ejecutar(f"""
        SELECT m.códigomodelo
        FROM Modelos m
        LEFT JOIN Clientes c ON m.códigodueño = c.códigocliente
        {where}
        ORDER BY m.existencia DESC, m.nombremodelo
    """, pa)
    ids = [r["códigomodelo"] for r in rows]
    total = len(ids)
    if modelo_id not in ids:
        return {"prev_id": None, "next_id": None, "position": None, "total": total}
    pos = ids.index(modelo_id)
    return {
        "prev_id": ids[pos - 1] if pos > 0 else None,
        "next_id": ids[pos + 1] if pos < total - 1 else None,
        "position": pos + 1,
        "total": total,
    }


@app.get("/api/piezas/{pieza_id}/modelos")
def get_modelos_for_pieza(pieza_id: int):
    modelos = _modelos_de_piezas_access([pieza_id])
    for modelo in modelos:
        modelo.pop("pieza_id")
    return modelos


def _modelos_de_piezas_access(piezas: Iterable[int]) -> list[dict]:
    return _consultar_ids_access("""
        SELECT pm.códpieza AS pieza_id, m.códigomodelo, m.nombremodelo,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre
        FROM (PiezasPorModelo pm
            INNER JOIN Modelos m ON pm.códmodelo = m.códigomodelo)
            LEFT JOIN Clientes c ON m.códigodueño = c.códigocliente
        WHERE pm.códpieza IN ({ids})
        ORDER BY m.nombremodelo, m.códigomodelo
    """, piezas)


def _fotos_modelos_access(modelos: Iterable[int]) -> dict[int, list[dict]]:
    fotos = defaultdict(list)
    for fila in _consultar_ids_access("""
        SELECT códigomodelo AS modelo_id, idfoto, enlacefotomodelo, enlacefotooriginal, comentario
        FROM FotosDeModelos
        WHERE códigomodelo IN ({ids}) AND habilitada = True
        ORDER BY idfoto
    """, modelos):
        fotos[fila.pop("modelo_id")].append(fila)
    return fotos


@app.get("/api/fotos/modelos/{filename}")
def get_foto_modelo(filename: str):
    if not FOTOS_MODELOS_PATHS or not _fotos_disponibles():
        raise HTTPException(503, "Fotos de modelos no disponibles")
    try:
        foto_path = _buscar_foto_modelo(filename)
    except Exception:
        raise HTTPException(503, "Fotos de modelos no disponibles")
    if foto_path is None:
        raise HTTPException(404, f"Foto '{filename}' no encontrada")
    return FileResponse(str(foto_path))


# ── Fundiciones ───────────────────────────────────────────────────────────────

def _fundiciones_registros_access() -> str:
    # Los ceros iniciales varían entre las tablas y algunos códigos
    # históricos se reutilizaron. La fecha propia distingue esas coladas.
    return f"""(
        SELECT f.códfundición AS codigo, Format(f.códfundición, '000000') AS codigo_normal,
               propia.fecha AS fecha_propia, IIF(propia.fecha IS NULL, fpf.fecha, propia.fecha) AS fecha,
               f.horastallerefectivos, f.horastalleragencia, f.horasnoproductivas,
               f.planillacerrada, f.planillaimpresa, f.kgdevol, f.kgarenascrap, f.nrocrisol, f.nrocampaña
        FROM (Fundiciones f
            LEFT JOIN (
                SELECT códfundición, Min(fecha) AS fecha FROM FundiciónPorFecha GROUP BY códfundición
            ) propia ON propia.códfundición = f.códfundición)
            LEFT JOIN {_coladas_fecha_access()} fpf ON fpf.cf = Format(f.códfundición, '000000')
    )"""


def _fundiciones_coladas_access() -> str:
    return f"""(
        SELECT r.codigo_normal, r.fecha,
               IIF(Count(r.fecha_propia) > 0,
                   Min(IIF(r.fecha_propia IS NULL, NULL, r.codigo)), Min(r.codigo)) AS codigo,
               Max(r.horastallerefectivos) AS hs_efectivas,
               Max(r.horastalleragencia) AS hs_agencia,
               Max(r.horasnoproductivas) AS hs_no_productivas,
               Max(r.kgdevol) AS kg_devol, Max(r.kgarenascrap) AS kg_scrap,
               IIF(Max(IIF(r.planillacerrada, 1, 0)) > 0, True, False) AS planillacerrada,
               IIF(Max(IIF(r.planillaimpresa, 1, 0)) > 0, True, False) AS planillaimpresa,
               Max(r.nrocrisol) AS nrocrisol, Max(r.nrocampaña) AS nrocampaña
        FROM {_fundiciones_registros_access()} r
        GROUP BY r.codigo_normal, r.fecha
    )"""


def _fundiciones_variantes_access(codigos: Iterable[str]) -> list[dict]:
    return _consultar_ids_access(f"""
        SELECT r.codigo, r.codigo_normal, r.fecha, r.planillacerrada
        FROM {_fundiciones_registros_access()} r
        WHERE r.codigo_normal IN ({{ids}})
    """, codigos)


def _fundiciones_opciones_cliente(filas: Iterable[dict]) -> dict[str, str]:
    return {fila["cliente"]: fila["cliente_nombre"] or fila["cliente"] for fila in filas if fila["cliente"]}


def _fundiciones_opciones_pieza(filas: Iterable[dict], cliente: str | None) -> dict[int, str]:
    if not cliente:
        return {}
    return {
        fila["pieza_id"]: fila["nombrepieza"] or f"Pieza {fila['pieza_id']}"
        for fila in filas if fila["cliente"] == cliente and fila["pieza_id"]
    }


# Mismo criterio de Producción por operario: el stock tomado se cargó
# a la OT para completar el pedido, pero no se fundió en su colada.
_FUNDICIONES_ENTREGADAS_COLADA_ACCESS = """IIF(t.cantidaddestock > 0,
    IIF(t.cantidadentregada < t.cantidaddestock, 0, t.cantidadentregada - t.cantidaddestock),
    t.cantidadentregada)"""


def _fundiciones_trabajos_access(
    filtros_fecha_codigo: str, parametros: Sequence, cliente: str | None, piezas: Sequence[int], *, detalle: bool = False,
) -> list[dict]:
    origen = f"""(Trabajos t INNER JOIN {_fundiciones_registros_access()} r ON t.códfundición = r.codigo)
        LEFT JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido"""
    filtros = [filtros_fecha_codigo] if filtros_fecha_codigo else []
    parametros = list(parametros)
    if detalle or cliente:
        origen = f"({origen}) LEFT JOIN Pedidos p ON p.idpedido = i.idpedido"
    if cliente:
        filtros.append("p.códigocliente = ?")
        parametros.append(cliente)
    if piezas:
        filtros.append("i.idpieza IN (" + ",".join("?" * len(piezas)) + ")")
        parametros.extend(piezas)
    where = "WHERE " + " AND ".join(filtros) if filtros else ""
    if detalle:
        return access_directo.ejecutar(f"""
            SELECT r.codigo_normal, r.fecha, t.iditemtrabajo AS ot_id, t.cuño AS cuno,
                   t.estadotrabajo AS ot_estado_cod,
                   IIF(t.códdeagregados IS NULL OR Trim(t.códdeagregados) = '', np.códdeagregados, t.códdeagregados) AS codigo_material,
                   r.codigo AS colada, r.codigo AS colada_id, t.iditemproducción AS fila,
                   i.idpieza AS pieza_id, np.nombrepieza, p.códigocliente AS cliente,
                   IIF(c.nombrefantasía IS NULL OR c.nombrefantasía = '', c.nombrecliente, c.nombrefantasía) AS cliente_nombre,
                   {_FUNDICIONES_ENTREGADAS_COLADA_ACCESS} AS entregadas, t.cantidadrechazada AS rechazadas,
                   t.cantidadfundida AS piezas_fundidas
            FROM (({origen}) LEFT JOIN NombreDePiezas np ON np.id = i.idpieza)
                LEFT JOIN Clientes c ON c.códigocliente = p.códigocliente
            {where}
            ORDER BY t.iditemtrabajo DESC
        """, parametros)
    return access_directo.ejecutar(f"""
        SELECT r.codigo_normal, r.fecha, i.idpieza AS pieza_id, Count(*) AS ordenes,
               Sum(t.cantidadfundida) AS piezas_fundidas,
               Sum({_FUNDICIONES_ENTREGADAS_COLADA_ACCESS}) AS entregadas, Sum(t.cantidadrechazada) AS rechazadas,
               Sum(IIF(t.cantidadrechazada > 0 AND (t.cantidadfundida IS NULL OR t.cantidadfundida <= 0), 1, 0)) AS rechazos_sin_fundidas
        FROM {origen} {where}
        GROUP BY r.codigo_normal, r.fecha, i.idpieza
    """, parametros)


def _fundiciones_historial_piezas_access(piezas: Iterable[int | None]) -> dict[int, dict]:
    ids = {id_pieza for id_pieza in piezas if id_pieza is not None}
    if not ids:
        return {}
    # Access conserva las devoluciones por pieza y semana, sin referencia a la OT.
    consultas = (
        ("devueltas_pieza", "pp.nombredepiezasid_", """
            SELECT pp.nombredepiezasid_ AS pieza_id, Sum(d.cantidaddevolución) AS cantidad
            FROM ItemDevolución d INNER JOIN PesosDePiezas pp ON pp.códpieza = d.códpieza
            WHERE pp.nombredepiezasid_ IS NOT NULL {filtro}
            GROUP BY pp.nombredepiezasid_
        """),
        ("entregadas_historicas", "i.idpieza", """
            SELECT i.idpieza AS pieza_id, Sum(t.cantidadentregada) AS cantidad
            FROM Trabajos t INNER JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido
            WHERE t.cantidadentregada > 0 AND i.idpieza IS NOT NULL {filtro}
            GROUP BY i.idpieza
        """),
    )
    historial = {id_pieza: dict(devueltas_pieza=0, entregadas_historicas=0) for id_pieza in ids}
    for campo, columna, consulta in consultas:
        if len(ids) <= 200:
            filas = _consultar_ids_access(consulta.format(filtro=f"AND {columna} IN ({{ids}})"), ids)
        else:
            filas = access_directo.ejecutar(consulta.format(filtro=""))
        for fila in filas:
            if fila["pieza_id"] in historial:
                historial[fila["pieza_id"]][campo] = fila["cantidad"] or 0
    return historial


def _fundiciones_tasa_devolucion(piezas: Iterable[int], historial: dict[int, dict]) -> dict:
    registros = [historial[id_pieza] for id_pieza in piezas]
    devueltas = sum(r["devueltas_pieza"] for r in registros) if registros else None
    entregadas = sum(r["entregadas_historicas"] for r in registros) if registros else None
    return dict(devueltas_pieza=devueltas, entregadas_historicas=entregadas,
                pct_devolucion=round(100 * devueltas / entregadas, 2) if entregadas else None)


def _fundiciones_pct_rechazo(rechazadas: int | None, fundidas: int | None) -> float | None:
    return round(100 * rechazadas / fundidas, 2) if rechazadas is not None and fundidas and fundidas > 0 else None


def _fundiciones_indicadores_en_ot(ordenes: list[dict]) -> None:
    historial = _fundiciones_historial_piezas_access(fila["pieza_id"] for fila in ordenes)
    for fila in ordenes:
        pieza_id = fila["pieza_id"]
        fila.update(_fundiciones_tasa_devolucion([pieza_id] if pieza_id is not None else [], historial))
        if not fila["colada_id"]:
            fila["entregadas"] = None
            fila["rechazadas"] = None
        fila["pct_rechazo_colada"] = _fundiciones_pct_rechazo(fila["rechazadas"], fila["piezas_fundidas"])


def _fundiciones_resumen_resultados(
    coladas: Iterable[dict], produccion: dict, ordenes_sin_colada: int = 0, piezas_sin_colada: int = 0,
) -> dict:
    totales = dict(coladas=0, abiertas=0, cerradas=0, ordenes=0, piezas_fundidas=0)
    sin_fecha = dict(totales, ordenes=ordenes_sin_colada, piezas_fundidas=piezas_sin_colada)
    periodos: dict[str, dict] = {}
    fechas = []
    for colada in coladas:
        fecha = colada["fecha"]
        if fecha:
            fechas.append(fecha[:10])
        grupo = periodos.setdefault(fecha[:7], dict(totales)) if fecha else sin_fecha
        fabricado = produccion.get((colada["codigo_normal"], fecha), {})
        grupo["coladas"] += 1
        grupo["cerradas" if colada["planillacerrada"] else "abiertas"] += 1
        grupo["ordenes"] += fabricado.get("ordenes") or 0
        grupo["piezas_fundidas"] += fabricado.get("piezas_fundidas") or 0
    for grupo in [sin_fecha, *periodos.values()]:
        for campo, valor in grupo.items():
            totales[campo] += valor
    return {
        "desde": min(fechas, default=None), "hasta": max(fechas, default=None),
        "totales": totales, "sin_fecha": sin_fecha,
        "periodos": [dict(periodo=periodo, **periodos[periodo]) for periodo in sorted(periodos)],
    }


@app.get("/api/fundiciones")
def get_fundiciones(
    año:     Optional[int]  = Query(None),
    cerrada: Optional[bool] = Query(None),
    search:  List[str]      = Query(default=[]),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    mes: Optional[int] = Query(None, ge=1, le=12),
    hasta_hoy: bool = Query(False),
    cliente: str | None = None,
    incluir_clientes: bool = Query(False),
    pieza: list[Annotated[int, Field(ge=1)]] = Query(default=[]),
    incluir_resumen: bool = Query(False),
    impresion: Literal["lista", "cunos"] | None = None,
):
    """Listado por colada y fecha, con los ítems de sus códigos equivalentes."""
    pieza = list(dict.fromkeys(pieza))
    wp, pa = [], []
    if año:
        wp.append("Year(f.fecha) = ?"); pa.append(año)
    if mes is not None:
        wp.append("Month(f.fecha) = ?"); pa.append(mes)
    if hasta_hoy:
        mañana = _hoy_buenos_aires() + timedelta(days=1)
        wp.append("f.fecha < DateSerial(?, ?, ?)")
        pa.extend((mañana.year, mañana.month, mañana.day))
    for term in search:
        term = term.strip()
        formato_taller = re.fullmatch(r"([0-9]{1,4})\s*-\s*([0-9]{2})", term)
        if formato_taller:
            wp.append("f.codigo_normal = ?")
            pa.append("".join(formato_taller.groups()).zfill(6))
        else:
            wp.append("f.codigo_normal LIKE ?"); pa.append(f"%{term}%")
    # La planilla se filtra por la colada agrupada y puede diferir entre variantes.
    filtros_variantes = " AND ".join(wp).replace("f.", "r.")
    params_variantes = list(pa)
    params_produccion = tuple(pa)
    if cerrada is not None:
        wp.append("f.planillacerrada = ?"); pa.append(bool(cerrada))
    where = ("WHERE " + " AND ".join(wp)) if wp else ""
    base_from = f"FROM {_fundiciones_coladas_access()} f"
    orden = "ORDER BY f.fecha DESC, f.codigo_normal DESC, f.codigo DESC"
    select_coladas = """SELECT f.codigo AS códfundición, f.codigo_normal, f.fecha, f.planillacerrada,
                              f.hs_efectivas AS horastallerefectivos, f.kg_devol AS kgdevol"""
    consulta_candidatos = f"{select_coladas} {base_from} {where} {orden}"

    clientes, piezas = {}, {}
    candidatos = []
    if cliente or pieza or incluir_clientes:
        filtros_cliente = ["p.códigocliente IS NOT NULL"]
        if filtros_variantes:
            filtros_cliente.append(filtros_variantes)
        if cliente and not incluir_clientes:
            filtros_cliente.append("p.códigocliente = ?")
            params_variantes.append(cliente)
        if pieza and not incluir_clientes:
            filtros_cliente.append("i.idpieza IN (" + ",".join("?" * len(pieza)) + ")")
            params_variantes.extend(pieza)
        campos_colada = "r.codigo_normal, r.fecha,"
        if incluir_clientes and cerrada is None:
            # Sin filtro de planilla, alcanza con las fechas y códigos de cada variante.
            # Para el combo solo hace falta devolver el detalle de coladas del cliente elegido.
            campos_colada = ""
            if cliente:
                campos_colada = """
                    IIF(p.códigocliente = ?, r.codigo_normal, NULL) AS codigo_normal,
                    IIF(p.códigocliente = ?, r.fecha, NULL) AS fecha,
                """
                params_variantes[0:0] = [cliente, cliente]
        campos_pieza, join_pieza = "", ""
        if incluir_clientes and cliente:
            campos_pieza = """
                IIF(p.códigocliente = ?, i.idpieza, NULL) AS pieza_id,
                IIF(p.códigocliente = ?, np.nombrepieza, NULL) AS nombrepieza,
            """
            join_pieza = "LEFT JOIN NombreDePiezas np ON np.id = i.idpieza"
            params_variantes[0:0] = [cliente, cliente]
        origen_coladas = (
            "Fundiciones r ON r.códfundición = t.códfundición"
            if not campos_colada and not filtros_variantes
            else f"{_fundiciones_registros_access()} r ON r.codigo = t.códfundición"
        )
        coladas_cliente = access_directo.ejecutar(f"""
            SELECT DISTINCT {campos_pieza} {campos_colada} p.códigocliente AS cliente,
                   IIF(c.nombrefantasía IS NULL OR c.nombrefantasía = '', c.nombrecliente, c.nombrefantasía) AS cliente_nombre
            FROM {"(" if join_pieza else ""}((((Trabajos t INNER JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido)
                INNER JOIN Pedidos p ON p.idpedido = i.idpedido)
                INNER JOIN {origen_coladas})
                LEFT JOIN Clientes c ON c.códigocliente = p.códigocliente) {join_pieza}{")" if join_pieza else ""}
            WHERE {" AND ".join(filtros_cliente)}
        """, params_variantes)
        candidatos = access_directo.ejecutar(consulta_candidatos, pa) if coladas_cliente or incluir_clientes else []
        if incluir_clientes:
            if cerrada is not None:
                claves_candidatas = {(r["codigo_normal"], r["fecha"]) for r in candidatos}
                coladas_cliente = [r for r in coladas_cliente if (r["codigo_normal"], r["fecha"]) in claves_candidatas]
            clientes = _fundiciones_opciones_cliente(coladas_cliente)
            cliente = cliente if cliente in clientes else None
            piezas = _fundiciones_opciones_pieza(coladas_cliente, cliente)
            pieza = [id_pieza for id_pieza in pieza if id_pieza in piezas]
        if cliente or pieza:
            ids_piezas = set(pieza)
            claves = {
                (r["codigo_normal"], r["fecha"]) for r in coladas_cliente
                if (not cliente or r["cliente"].casefold() == cliente.casefold())
                and (not incluir_clientes or not ids_piezas or r["pieza_id"] in ids_piezas)
            }
            candidatos = [r for r in candidatos if (r["codigo_normal"], r["fecha"]) in claves]
    elif incluir_resumen or impresion:
        candidatos = access_directo.ejecutar(consulta_candidatos, pa)
    opciones = {}
    if incluir_clientes:
        opciones.update(clientes=clientes, cliente=cliente, piezas=piezas,
                        pieza=pieza[0] if pieza else None, piezas_aplicadas=pieza)
    if impresion == "cunos":
        claves = {(r["codigo_normal"], r["fecha"]) for r in candidatos}
        ordenes = _fundiciones_trabajos_access(filtros_variantes, params_produccion, cliente, pieza, detalle=True) if claves else []
        rows = []
        for fila in ordenes:
            if (fila.pop("codigo_normal"), fila.pop("fecha")) in claves:
                fila["cunos"] = _fundicion_cunos_de_ot(fila.pop("cuno"))
                rows.append(fila)
        _fundiciones_indicadores_en_ot(rows)
        return {"rows": rows, "total": len(rows), **opciones}
    if impresion == "lista":
        rows = [dict(r) for r in candidatos]
        total = len(rows)
    elif cliente or pieza or incluir_clientes or incluir_resumen:
        inicio = (page - 1) * page_size
        rows = [dict(r) for r in candidatos[inicio:inicio + page_size]]
        total = len(candidatos)
    else:
        page_ids, total = _paginar_access(
            f"SELECT f.codigo {base_from} {where} {orden}", pa, "codigo", page, page_size,
        )
        rows = access_directo.ejecutar(
            f"{select_coladas} {base_from} WHERE f.codigo IN ({','.join('?' * len(page_ids))}) {orden}", page_ids,
        ) if page_ids else []

    por_colada = {(r.pop("codigo_normal"), r["fecha"]): r for r in rows}
    por_codigo = {}
    if not impresion:
        for r in _fundiciones_variantes_access(codigo for codigo, _ in por_colada):
            colada = por_colada.get((r["codigo_normal"], r["fecha"]))
            if colada is not None:
                por_codigo[r["codigo"]] = colada
    for r in rows:
        r.update(planillacerrada=bool(r["planillacerrada"]), n_items=0, total_moldeadas=0,
                 ordenes=0, piezas_fundidas=0)
    for r in _consultar_ids_access("""
        SELECT códfundición AS codigo, Count(*) AS n, Sum(cantidadmoldeada) AS total
        FROM ItemProducción WHERE códfundición IN ({ids}) GROUP BY códfundición
    """, por_codigo):
        fila = por_codigo[r["codigo"]]
        fila["n_items"] += r["n"]
        fila["total_moldeadas"] += r["total"] or 0
    resultado = {"rows": rows, "total": total, "page": page, "page_size": page_size,
                 "pages": max(1, (total + page_size - 1) // page_size)}
    if incluir_resumen or impresion:
        trabajos = _fundiciones_trabajos_access(
            filtros_variantes, params_produccion, cliente, pieza,
        ) if candidatos else []
        produccion: dict[tuple, dict] = {}
        for trabajo in trabajos:
            clave = (trabajo["codigo_normal"], trabajo["fecha"])
            cantidad = produccion.setdefault(clave, dict(ordenes=0, piezas_fundidas=0, entregadas=0, rechazadas=0,
                                                        rechazos_sin_fundidas=0, ids_piezas=set()))
            for campo in ("ordenes", "piezas_fundidas", "entregadas", "rechazadas", "rechazos_sin_fundidas"):
                cantidad[campo] += trabajo[campo] or 0
            if trabajo["pieza_id"] is not None:
                cantidad["ids_piezas"].add(trabajo["pieza_id"])
        if incluir_resumen:
            resultado["resumen"] = _fundiciones_resumen_resultados(candidatos, produccion)
        historial = _fundiciones_historial_piezas_access(
            {id_pieza for clave in por_colada for id_pieza in produccion.get(clave, {}).get("ids_piezas", ())},
        )
        for clave, fila in por_colada.items():
            cantidades = produccion.get(clave, {})
            for campo in ("ordenes", "piezas_fundidas", "entregadas", "rechazadas"):
                fila[campo] = cantidades.get(campo, 0)
            fila["pct_rechazo_colada"] = _fundiciones_pct_rechazo(
                fila["rechazadas"], fila["piezas_fundidas"] if not cantidades.get("rechazos_sin_fundidas") else None,
            )
            fila.update(_fundiciones_tasa_devolucion(cantidades.get("ids_piezas", ()), historial))
    else:
        for r in _consultar_ids_access("""
            SELECT códfundición AS codigo, Count(*) AS ordenes, Sum(cantidadfundida) AS piezas_fundidas
            FROM Trabajos WHERE códfundición IN ({ids}) GROUP BY códfundición
        """, por_codigo):
            fila = por_codigo[r["codigo"]]
            fila["ordenes"] += r["ordenes"]
            fila["piezas_fundidas"] += r["piezas_fundidas"] or 0
    resultado.update(opciones)
    return resultado


@app.get("/api/fundiciones/mensual")
def get_fundiciones_mensual(meses: int = Query(default=12, ge=3, le=36)):
    """Resumen mensual con el mismo criterio de colada que el listado."""
    rows = access_directo.ejecutar(f"""
        SELECT TOP {int(meses)} Format(f.fecha, 'yyyy-mm') as mes,
               COUNT(*) as n_coladas,
               SUM(f.hs_efectivas) as hs_efectivas, SUM(f.hs_agencia) as hs_agencia,
               SUM(f.hs_no_productivas) as hs_no_productivas, SUM(f.kg_scrap) as kg_scrap, SUM(f.kg_devol) as kg_devol
        FROM {_fundiciones_coladas_access()} f
        WHERE f.fecha IS NOT NULL AND Format(f.fecha, 'yyyy-mm') <= Format(Now(), 'yyyy-mm')
        GROUP BY Format(f.fecha, 'yyyy-mm')
        ORDER BY Format(f.fecha, 'yyyy-mm') DESC
    """)
    return {"meses": list(reversed(rows))}


@app.get("/api/fundiciones/resumen")
def get_fundiciones_resumen(año: Optional[int] = Query(None, ge=1900, le=9998)):
    hoy = _hoy_buenos_aires()
    año = año or hoy.year
    if año > hoy.year:
        raise HTTPException(422, "El año todavía no comenzó")
    desde = date_cls(año, 1, 1)
    hasta = min(hoy, date_cls(año, 12, 31))
    fin = hasta + timedelta(days=1)
    periodo = [año, fin.year, fin.month, fin.day]
    fecha_en_periodo = "{alias}.fecha >= DateSerial(?, 1, 1) AND {alias}.fecha < DateSerial(?, ?, ?)"

    por_mes = access_directo.ejecutar(f"""
        SELECT Month(f.fecha) AS mes, Count(*) AS coladas,
               Sum(IIF(f.planillacerrada, 0, 1)) AS abiertas
        FROM {_fundiciones_coladas_access()} f
        WHERE {fecha_en_periodo.format(alias='f')}
        GROUP BY Month(f.fecha)
    """, periodo)
    coladas = sum(r["coladas"] for r in por_mes)
    abiertas = sum(r["abiertas"] for r in por_mes)
    produccion = {}
    if coladas:
        # Un mismo código normalizado puede tener varias variantes en Access.
        # Cada OT se cuenta bajo su código original, igual que en el listado.
        produccion = _access_first(f"""
            SELECT Count(*) AS ordenes, Sum(t.cantidadfundida) AS piezas_fundidas
            FROM Trabajos t INNER JOIN {_fundiciones_registros_access()} r
                ON t.códfundición = r.codigo
            WHERE {fecha_en_periodo.format(alias='r')}
        """, periodo) or {}
    conteo_por_mes = {r["mes"]: r["coladas"] for r in por_mes}
    return {
        "año": año, "desde": desde.isoformat(), "hasta": hasta.isoformat(),
        "totales": {"coladas": coladas, "abiertas": abiertas, "cerradas": coladas - abiertas,
                    "ordenes": produccion.get("ordenes") or 0,
                    "piezas_fundidas": produccion.get("piezas_fundidas") or 0},
        "meses": [{"mes": mes, "coladas": conteo_por_mes.get(mes, 0)} for mes in range(1, 13)],
    }


def _fundicion_cunos_de_ot(valor: str | None) -> list[str]:
    # Access puede guardar varios cuños en el mismo campo, como «GA1-GB1».
    tokens = re.split(r"[\W_]+", (valor or "").upper())
    return list(dict.fromkeys(c for c in tokens if re.fullmatch(r"[A-ZÑ]{2}[0-9]+", c)))


def _fundiciones_resumen_cuno(ordenes: list[dict]) -> dict:
    variantes = _fundiciones_variantes_access(
        {fila["codigo_normal"] for fila in ordenes if fila["colada_id"]},
    )
    claves = {fila["codigo"]: (fila["codigo_normal"], fila["fecha"]) for fila in variantes}
    coladas = {}
    for fila in variantes:
        clave = claves[fila["codigo"]]
        if clave not in coladas or fila["planillacerrada"]:
            coladas[clave] = fila
    produccion: dict[tuple, dict] = {}
    for fila in ordenes:
        fila.pop("codigo_normal")
        clave = claves.get(fila["colada_id"], (None, None))
        grupo = produccion.setdefault(clave, {"ordenes": 0, "piezas_fundidas": 0})
        grupo["ordenes"] += 1
        grupo["piezas_fundidas"] += fila["piezas_fundidas"] or 0
    sin_colada = produccion.pop((None, None), {})
    return _fundiciones_resumen_resultados(
        (colada for clave, colada in coladas.items() if clave in produccion),
        produccion, sin_colada.get("ordenes", 0), sin_colada.get("piezas_fundidas", 0),
    )


@app.get("/api/fundiciones/buscar_cuno")
def buscar_fundiciones_por_cuno(
    cuno: str = Query(..., max_length=1000),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    cliente: str | None = None,
    incluir_clientes: bool = Query(False),
    pieza: list[Annotated[int, Field(ge=1)]] = Query(default=[]),
    incluir_resumen: bool = Query(False),
    impresion: Literal["lista", "cunos"] | None = None,
):
    pieza = list(dict.fromkeys(pieza))
    cunos = list(dict.fromkeys(filter(None, re.split(r"[\s,;/-]+", cuno.upper()))))
    if not cunos or any(not re.fullmatch(r"[A-ZÑ]{2}[0-9]{1,48}", codigo) for codigo in cunos):
        raise HTTPException(422, "Ingresá cuños completos, separados por comas o espacios, como DK1, DG1.")
    por_ot = {}
    filtrar_en_access = bool(cliente) and not incluir_clientes
    filtro_cliente = "AND p.códigocliente = ?" if filtrar_en_access else ""
    filtro_pieza = "AND i.idpieza IN (" + ",".join("?" * len(pieza)) + ")" if pieza and not incluir_clientes else ""
    campos_resumen = "Format(f.códfundición, '000000') AS codigo_normal," if incluir_resumen else ""
    # Consultar en grupos evita expresiones demasiado grandes para el motor de Access.
    for i in range(0, len(cunos), 25):
        lote = cunos[i:i + 25]
        condiciones = " OR ".join("t.cuño LIKE ?" for _ in lote)
        params = [f"%{codigo}%" for codigo in lote]
        if filtrar_en_access:
            params.append(cliente)
        if filtro_pieza:
            params.extend(pieza)
        candidatos = access_directo.ejecutar(f"""
            SELECT {campos_resumen} t.iditemtrabajo AS ot_id, t.cuño AS cuno, t.códfundición AS colada,
                   t.estadotrabajo AS ot_estado_cod,
                   IIF(t.códdeagregados IS NULL OR Trim(t.códdeagregados) = '', np.códdeagregados, t.códdeagregados) AS codigo_material,
                   t.iditemproducción AS fila, i.idpieza AS pieza_id, np.nombrepieza, f.códfundición AS colada_id,
                   {_FUNDICIONES_ENTREGADAS_COLADA_ACCESS} AS entregadas, t.cantidadrechazada AS rechazadas,
                   t.cantidadfundida AS piezas_fundidas,
                   p.códigocliente AS cliente,
                   IIF(c.nombrefantasía IS NULL OR c.nombrefantasía = '', c.nombrecliente, c.nombrefantasía) AS cliente_nombre
            FROM (((((Trabajos t LEFT JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido)
                LEFT JOIN NombreDePiezas np ON np.id = i.idpieza)
                LEFT JOIN Pedidos p ON p.idpedido = i.idpedido)
                LEFT JOIN Clientes c ON c.códigocliente = p.códigocliente)
                LEFT JOIN Fundiciones f ON f.códfundición = t.códfundición)
            WHERE ({condiciones}) {filtro_cliente} {filtro_pieza}
        """, params)
        for fila in candidatos:
            registrados = set(_fundicion_cunos_de_ot(fila.pop("cuno")))
            coincidencias = [codigo for codigo in cunos if codigo in registrados]
            if coincidencias:
                por_ot[fila["ot_id"]] = {**fila, "cunos": coincidencias}
    resultados = sorted(por_ot.values(), key=lambda fila: fila["ot_id"], reverse=True)
    clientes, piezas = {}, {}
    if incluir_clientes:
        clientes = _fundiciones_opciones_cliente(resultados)
        cliente = cliente if cliente in clientes else None
        if cliente:
            resultados = [fila for fila in resultados if fila["cliente"] == cliente]
        piezas = _fundiciones_opciones_pieza(resultados, cliente)
        pieza = [id_pieza for id_pieza in pieza if id_pieza in piezas]
        if pieza:
            ids_piezas = set(pieza)
            resultados = [fila for fila in resultados if fila["pieza_id"] in ids_piezas]
    inicio = (page - 1) * page_size
    total = len(resultados)
    rows = resultados if impresion else resultados[inicio:inicio + page_size]
    _fundiciones_indicadores_en_ot(rows)
    resultado = {
        "cuno": ", ".join(cunos), "cunos": cunos, "rows": rows,
        "total": total, "page": page,
        "pages": max(1, (total + page_size - 1) // page_size),
    }
    if incluir_clientes:
        resultado.update(clientes=clientes, cliente=cliente, piezas=piezas,
                         pieza=pieza[0] if pieza else None, piezas_aplicadas=pieza)
    if incluir_resumen:
        resultado["resumen"] = _fundiciones_resumen_cuno(resultados)
    return resultado


def _fundicion_produccion_access(codigos: list[str]) -> tuple[list[dict], list[str]]:
    items = _consultar_ids_access("""
        SELECT ip.códfundición AS colada, ip.iditemproducción, ip.idtrabajo AS ot_id,
               ip.cantidadmoldeada, ip.cantidadaprobada,
               np.id as pieza_id, np.nombrepieza,
               np.códigopiezapuestoporcliente as codigo_pieza, np.códdeagregados AS codigo_material
        FROM (ItemProducción ip
            LEFT JOIN PesosDePiezas pp ON ip.códpieza = pp.códpieza)
            LEFT JOIN NombreDePiezas np ON pp.nombredepiezasid_ = np.id
        WHERE ip.códfundición IN ({ids})
        GROUP BY ip.códfundición, ip.iditemproducción, ip.idtrabajo, ip.cantidadmoldeada, ip.cantidadaprobada,
                 np.id, np.nombrepieza, np.códigopiezapuestoporcliente, np.códdeagregados
        ORDER BY ip.códfundición, ip.iditemproducción
    """, codigos)
    ordenes = _consultar_ids_access(f"""
        SELECT t.códfundición AS colada, t.iditemproducción, t.iditemtrabajo AS ot_id, t.cuño AS cuno,
               t.estadotrabajo AS ot_estado_cod,
               IIF(t.códdeagregados IS NULL OR Trim(t.códdeagregados) = '', np.códdeagregados, t.códdeagregados) AS codigo_material,
               t.cantidadfundida, t.cantidadaprobada, t.cantidadrechazada,
               {_FUNDICIONES_ENTREGADAS_COLADA_ACCESS} AS cantidadentregada_colada,
               np.id AS pieza_id, np.nombrepieza, np.códigopiezapuestoporcliente AS codigo_pieza
        FROM (Trabajos t LEFT JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
            LEFT JOIN NombreDePiezas np ON np.id = idp.idpieza
        WHERE t.códfundición IN ({{ids}})
    """, codigos)
    por_ot = {}
    por_posicion = {}
    cunos_validos = set()
    campos_pieza = ("pieza_id", "nombrepieza", "codigo_pieza")
    for orden in ordenes:
        orden["cunos"] = _fundicion_cunos_de_ot(orden.pop("cuno"))
        cunos_validos.update(orden["cunos"])
        por_ot[orden["ot_id"]] = orden
        if orden["iditemproducción"]:
            por_posicion.setdefault((orden["colada"], orden["iditemproducción"]), []).append(orden)

    ots_incluidas = set()
    for item in items:
        ot_id = item.pop("ot_id")
        colada = item.pop("colada")
        orden = por_ot.get(ot_id)
        if not ot_id:
            candidatas = por_posicion.get((colada, item["iditemproducción"]), [])
            if len(candidatas) == 1:
                orden = candidatas[0]
        item.update(ot_id=None, ot_estado_cod=None, cunos=[], cantidadfundida=None, cantidadrechazada=None,
                    cantidadentregada_colada=None)
        if orden is None:
            continue
        item.update(ot_id=orden["ot_id"], ot_estado_cod=orden["ot_estado_cod"], cunos=orden["cunos"])
        if orden["codigo_material"] not in (None, ""):
            item["codigo_material"] = orden["codigo_material"]
        if not item["pieza_id"]:
            item.update((campo, orden[campo]) for campo in campos_pieza)
        if orden["ot_id"] not in ots_incluidas:
            item["cantidadfundida"] = orden["cantidadfundida"]
            item["cantidadrechazada"] = orden["cantidadrechazada"]
            item["cantidadentregada_colada"] = orden["cantidadentregada_colada"]
            if not item["cantidadaprobada"] and orden["cantidadaprobada"] is not None:
                item["cantidadaprobada"] = orden["cantidadaprobada"]
            ots_incluidas.add(orden["ot_id"])

    for orden in ordenes:
        if orden["ot_id"] not in ots_incluidas:
            orden.pop("colada")
            items.append({**orden, "cantidadmoldeada": None})
    items.sort(key=lambda item: ((item["nombrepieza"] or "").casefold(),
                                 item["iditemproducción"] or 0, item["ot_id"] or 0))
    cunos = sorted(cunos_validos, key=lambda codigo: (codigo[:2], int(codigo[2:]), codigo))
    return items, cunos


@app.get("/api/fundiciones/{fund_id}")
def get_fundicion_detail(fund_id: str):
    codigo_normal = fund_id.zfill(6) if fund_id.isascii() and fund_id.isdigit() else fund_id
    variantes = _fundiciones_variantes_access([codigo_normal])
    fechas = {r["fecha"] for r in variantes}
    exacta = next((r for r in variantes if r["codigo"] == fund_id), None)
    if not exacta and len(fechas) != 1:
        raise HTTPException(404, f"Fundición {fund_id} no encontrada")
    fecha = exacta["fecha"] if exacta else next(iter(fechas))
    codigos = [r["codigo"] for r in variantes if r["fecha"] == fecha]
    coladas = access_directo.ejecutar(f"""
        SELECT f.codigo AS códfundición, f.fecha, f.hs_efectivas AS horastallerefectivos,
               f.hs_agencia AS horastalleragencia, f.hs_no_productivas AS horasnoproductivas,
               f.planillacerrada, f.planillaimpresa, f.kg_devol AS kgdevol, f.kg_scrap AS kgarenascrap,
               f.nrocrisol, f.nrocampaña
        FROM {_fundiciones_coladas_access()} f WHERE f.codigo_normal = ?
    """, [codigo_normal])
    fundicion = next((r for r in coladas if r["fecha"] == fecha), None)
    if fundicion is None:
        raise HTTPException(404, f"Fundición {fund_id} no encontrada")
    fundicion["planillacerrada"] = bool(fundicion["planillacerrada"])
    fundicion["planillaimpresa"] = bool(fundicion["planillaimpresa"])

    items, cunos = _fundicion_produccion_access(codigos)
    cantidades_entregadas = [r["cantidadentregada_colada"] for r in items if r["cantidadentregada_colada"] is not None]
    cantidad_rechazada = [r for r in items if r["cantidadrechazada"] is not None]
    rechazadas = sum(r["cantidadrechazada"] for r in cantidad_rechazada) if cantidad_rechazada else None
    faltan_fundidas = any(r["cantidadrechazada"] > 0 and (r["cantidadfundida"] or 0) <= 0 for r in cantidad_rechazada)
    fundidas = sum(r["cantidadfundida"] or 0 for r in items) if not faltan_fundidas else None

    mat_rows = _consultar_ids_access("""
        SELECT im.códfundición AS codigo_origen, m.norma as material_nombre,
               im.morfologíagrafito, im.matriz,
               im.carbono, im.silicio, im.manganeso, im.fósforo, im.azufre,
               im.valorresistencia, im.valoralargamiento, im.fechaaprobación
        FROM InformesMateriales im
        LEFT JOIN Materiales m ON im.códmaterial = CStr(m.especificaciónmaterial)
        WHERE im.códfundición IN ({ids})
    """, codigos)
    codigo_principal = fundicion["códfundición"]
    material = next((r for r in mat_rows if r["codigo_origen"] == codigo_principal), mat_rows[0] if mat_rows else None)
    if material:
        material.pop("codigo_origen")

    return {
        "fundicion": fundicion,
        "items": items,
        "cunos": cunos,
        "entregadas": sum(cantidades_entregadas) if cantidades_entregadas else None,
        "rechazadas": rechazadas,
        "pct_rechazo_colada": _fundiciones_pct_rechazo(rechazadas, fundidas),
        "material": material,
        "raw": _raw("Fundiciones", "códfundición", codigo_principal),
    }


# ── Documentos ────────────────────────────────────────────────────────────────

@app.get("/api/documentos")
def get_documentos(
    año:     Optional[int] = Query(None),
    cliente: Optional[str] = Query(None),
    tipo:    Optional[int] = Query(None),
    search:  List[str]     = Query(default=[]),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    wp, params = [], []
    if año:
        wp.append("Year(d.fechaemisión) = ?")
        params.append(año)
    if cliente:
        wp.append("d.códigocliente = ?")
        params.append(cliente)
    if tipo:
        wp.append("d.idtipodoc = ?")
        params.append(tipo)
    nombre_cliente = "IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía)"
    for term in search:
        s = f"%{term.strip()}%"
        wp.append(f"""(d.descripción LIKE ? OR (d.nrodoc & '') LIKE ?
                    OR {nombre_cliente} LIKE ? OR d.códigocliente LIKE ?)""")
        params.extend([s] * 4)
    where = "WHERE " + " AND ".join(wp) if wp else ""
    base = """FROM (Documentos d
        LEFT JOIN Clientes c ON d.códigocliente = c.códigocliente)
        LEFT JOIN TiposDocumento td ON d.idtipodoc = td.idtipodoc"""
    orden = "ORDER BY d.fechaemisión DESC, d.iddoc DESC"
    ids, total = _paginar_access(
        f"SELECT d.iddoc {base} {where} {orden}", params, "iddoc", page, page_size,
    )
    rows = []
    if ids:
        ph = ",".join("?" * len(ids))
        rows = access_directo.ejecutar(f"""
            SELECT d.iddoc, d.nrodoc, d.fechaemisión,
                   td.inictipodoc as tipo_abrev, td.nomtipodoc as tipo_label,
                   d.códigocliente, {nombre_cliente} as cliente_nombre,
                   d.descripción, d.fechacierre, d.ok
            {base} WHERE d.iddoc IN ({ph}) {orden}
        """, ids)
        for row in rows:
            if row["ok"] is not None:
                row["ok"] = str(row["ok"])
    return {"rows": rows, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size)}


# ── Personal ───────────────────────────────────────────────────────────────────

_EXCLUIR_NOMBRES = {"-", "NN", "DbAdministrator", "AgenciaTaller",
                    "AgenciaAdmin", "IRAM", "Batiplane"}


def _sector_names(conn) -> dict:
    rows = conn.execute("SELECT id, nombre FROM _sectores").fetchall()
    return {r[0]: r[1] for r in rows}


# ── Endpoints: Sectores ────────────────────────────────────────────────────────

@app.get("/api/personal/sectores")
def get_sectores(user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        rows = conn.execute("SELECT id, nombre FROM _sectores ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/personal/sectores")
async def post_sector(req: Request, admin: dict = Depends(_require_admin)):
    body = await req.json()
    sid  = body.get("id")
    nombre = str(body.get("nombre") or "").strip()
    if sid is None or not nombre:
        raise HTTPException(400, "id y nombre requeridos")
    conn = get_db()
    try:
        conn.execute("INSERT INTO _sectores (id, nombre) VALUES (?,?)", (int(sid), nombre))
        conn.commit()
        return {"id": int(sid), "nombre": nombre}
    finally:
        conn.close()


@app.put("/api/personal/sectores/{sector_id}")
async def put_sector(sector_id: int, req: Request, admin: dict = Depends(_require_admin)):
    body = await req.json()
    nombre = str(body.get("nombre") or "").strip()
    if not nombre:
        raise HTTPException(400, "nombre requerido")
    conn = get_db()
    try:
        conn.execute("UPDATE _sectores SET nombre=? WHERE id=?", (nombre, sector_id))
        conn.commit()
        return {"id": sector_id, "nombre": nombre}
    finally:
        conn.close()


@app.delete("/api/personal/sectores/{sector_id}")
def delete_sector(sector_id: int, admin: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _sectores WHERE id=?", (sector_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


_PERSONAL_FILTRO_BASE = """
    (r.codigoresponsable BETWEEN 1 AND 2000 OR pe.access_id IS NOT NULL)
    AND COALESCE(pe.sector, r.codsector) NOT IN (0, 99)
    AND r.apellidoynombre NOT IN
        ('-','NN','DbAdministrator','AgenciaTaller','AgenciaAdmin','IRAM','Batiplane')
"""


@app.get("/api/personal")
def get_personal(
    hasta:        Optional[str] = Query(default=None),
    meses:        int           = Query(default=12, ge=1, le=60),
    desvinculados: bool         = Query(default=False),
):
    conn = get_db()
    try:
        _cargar_responsables_access(conn)
        fecha_hasta = date_cls.fromisoformat(hasta) if hasta else date_cls.today()
        # N months back: subtract meses from (year*12 + month)
        total_m = fecha_hasta.year * 12 + fecha_hasta.month - meses
        fecha_desde = date_cls((total_m - 1) // 12, (total_m - 1) % 12 + 1, 1)
        f_desde = fecha_desde.isoformat()

        wdev = "" if desvinculados else "AND COALESCE(pe.sector, r.codsector) <> 97"
        rows = conn.execute(f"""
            SELECT r.codigoresponsable             AS id,
                   r.apellidoynombre               AS nombre,
                   r.nombre                        AS nombre_propio,
                   r.apellido,
                   COALESCE(pe.sector, r.codsector) AS sector,
                   r.cargo,
                   r.comentarios,
                   COALESCE(pe.legajo, '')          AS legajo,
                   COALESCE(pe.apellido, '')         AS ext_apellido,
                   COALESCE(pe.nombre, '')           AS ext_nombre,
                   COALESCE(aus.aus_enf, 0) AS aus_enf,
                   COALESCE(aus.aus_fca, 0) AS aus_fca,
                   COALESCE(aus.aus_fsa, 0) AS aus_fsa,
                   COALESCE(aus.aus_acc, 0) AS aus_acc
            FROM temp._v_responsables r
            LEFT JOIN _personal_ext pe ON pe.access_id = r.codigoresponsable
            LEFT JOIN (
                SELECT access_id,
                       SUM(enfermedad)      AS aus_enf,
                       SUM(falta_con_aviso) AS aus_fca,
                       SUM(falta_sin_aviso) AS aus_fsa,
                       SUM(accidente)       AS aus_acc
                FROM _personal_ausentismo
                WHERE fecha LIKE ?
                GROUP BY access_id
            ) aus ON aus.access_id = r.codigoresponsable
            WHERE {_PERSONAL_FILTRO_BASE} {wdev}
            GROUP BY r.codigoresponsable
            ORDER BY r.apellidoynombre
        """, (f"{date_cls.today().year}-%",)).fetchall()
        totales = {
            r["id"]: r for r in access_directo.ejecutar("""
                SELECT códigoresponsable AS id, Sum(horastrabajadas) AS horas,
                       Format(Max(fecha), 'yyyy-mm-dd') AS ultimo
                FROM HorasPorFecha WHERE horastrabajadas > 0
                GROUP BY códigoresponsable
            """)
        }
        horas_periodo: dict[int, list[float]] = {}
        for r in access_directo.ejecutar("""
            SELECT códigoresponsable AS id, Format(fecha, 'yyyy-mm') AS mes,
                   Sum(horastrabajadas) AS horas
            FROM HorasPorFecha
            WHERE horastrabajadas > 0 AND fecha >= CDate(?) AND fecha < CDate(?)
            GROUP BY códigoresponsable, Format(fecha, 'yyyy-mm')
        """, [f_desde, (fecha_hasta + timedelta(days=1)).isoformat()]):
            horas_periodo.setdefault(r["id"], []).append(r["horas"])
        personas = []
        for r in rows:
            total = totales.get(r["id"], {})
            horas = horas_periodo.get(r["id"], [])
            personas.append({
                **dict(r), "hs_periodo": sum(horas), "hs_total": total.get("horas", 0),
                "n_periodos": len(horas), "ultimo_registro": total.get("ultimo") or None,
            })
        personas.sort(key=lambda r: r["hs_periodo"], reverse=True)
        snames = _sector_names(conn)
        aus_anio = fecha_hasta.year
        return [
            {**dict(r),
             "sector_nombre": snames.get(r["sector"], str(r["sector"])),
             "aus_anio": aus_anio}
            for r in personas
        ]
    finally:
        conn.close()


@app.get("/api/personal/{persona_id}")
def get_personal_detail(persona_id: int, periodos: int = Query(default=36)):
    conn = get_db()
    try:
        _cargar_responsables_access(conn)
        p = conn.execute("""
            SELECT r.codigoresponsable AS id,
                   r.apellidoynombre  AS nombre,
                   r.nombre           AS nombre_propio,
                   r.apellido,
                   COALESCE(pe.sector, r.codsector) AS sector,
                   r.cargo,
                   r.comentarios,
                   COALESCE(pe.legajo, '')   AS legajo,
                   COALESCE(pe.apellido, '') AS ext_apellido,
                   COALESCE(pe.nombre, '')   AS ext_nombre,
                   pe.sector                 AS sector_override
            FROM temp._v_responsables r
            LEFT JOIN _personal_ext pe ON pe.access_id = r.codigoresponsable
            WHERE r.codigoresponsable = ?
        """, (persona_id,)).fetchone()
        if not p:
            raise HTTPException(404, f"Persona {persona_id} no encontrada")

        hist = access_directo.ejecutar("""
            SELECT Format(fecha, 'yyyy-mm') AS mes,
                   Format(Max(fecha), 'yyyy-mm-dd') AS fecha_registro,
                   Sum(horastrabajadas) AS hs
            FROM HorasPorFecha
            WHERE códigoresponsable = ? AND horastrabajadas > 0
            GROUP BY Format(fecha, 'yyyy-mm')
            ORDER BY Format(fecha, 'yyyy-mm') DESC
        """, [persona_id])
        historial = list(reversed(hist[:periodos] if periodos >= 0 else hist))
        for h in historial:
            h["mes"] = h["mes"] or None
            h["fecha_registro"] = h["fecha_registro"] or None
        total_hs = sum(h["hs"] for h in historial)
        avg_hs = round(total_hs / len(historial), 1) if historial else 0

        snames = _sector_names(conn)
        persona = dict(p)
        persona["sector_nombre"] = snames.get(p["sector"], str(p["sector"]))

        return {
            "persona":         persona,
            "historial":       historial,
            "total_hs":        total_hs,
            "avg_hs_periodo":  avg_hs,
            "n_periodos":      len(historial),
        }
    finally:
        conn.close()


@app.put("/api/personal/{persona_id}/ext")
async def put_personal_ext(persona_id: int, req: Request, admin: dict = Depends(_require_admin)):
    body = await req.json()
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _personal_ext (access_id, legajo, apellido, nombre) VALUES (?,?,?,?) "
            "ON CONFLICT(access_id) DO UPDATE SET legajo=excluded.legajo, apellido=excluded.apellido, nombre=excluded.nombre",
            (persona_id, str(body.get("legajo") or ""), str(body.get("apellido") or ""), str(body.get("nombre") or ""))
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.put("/api/personal/{persona_id}/sector")
async def put_personal_sector(persona_id: int, req: Request, admin: dict = Depends(_require_admin)):
    body = await req.json()
    sector_id = body.get("sector_id")
    conn = get_db()
    try:
        if sector_id is None:
            # Quitar override: volver al sector del Access
            conn.execute(
                "UPDATE _personal_ext SET sector=NULL WHERE access_id=?",
                (persona_id,)
            )
        else:
            # Verificar que el sector existe
            exists = conn.execute("SELECT 1 FROM _sectores WHERE id=?", (int(sector_id),)).fetchone()
            if not exists:
                raise HTTPException(404, f"Sector {sector_id} no existe")
            # Upsert _personal_ext para asegurarse que la fila existe
            conn.execute(
                "INSERT INTO _personal_ext (access_id, sector) VALUES (?,?) "
                "ON CONFLICT(access_id) DO UPDATE SET sector=excluded.sector",
                (persona_id, int(sector_id))
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def _ausen_calc(r: dict) -> dict:
    """Agrega totales y porcentajes calculados a un registro de ausentismo."""
    dl  = r.get("dias_laborables") or 0
    enf = r.get("enfermedad")      or 0
    fca = r.get("falta_con_aviso") or 0
    fsa = r.get("falta_sin_aviso") or 0
    acc = r.get("accidente")       or 0
    vac = r.get("vacaciones")      or 0
    total_real  = enf + fca + fsa + acc
    total_pond  = enf * 0.5 + fca * 0.5 + fsa * 1.0
    pct_real    = round(total_real / dl * 100, 2) if dl else 0
    pct_pond    = round(total_pond / dl * 100, 2) if dl else 0
    return {**r,
            "total_faltas_real":      round(total_real, 2),
            "total_faltas_ponderado": round(total_pond, 2),
            "pct_faltas_real":        pct_real,
            "pct_faltas_ponderado":   pct_pond}


@app.get("/api/personal/{persona_id}/ausentismo")
def get_ausentismo(persona_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM _personal_ausentismo WHERE access_id=? ORDER BY fecha",
            (persona_id,)
        ).fetchall()
        return [_ausen_calc(dict(r)) for r in rows]
    finally:
        conn.close()


@app.post("/api/personal/{persona_id}/ausentismo")
async def post_ausentismo(persona_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    body = await req.json()
    fecha = str(body.get("fecha") or "").strip()
    if not fecha:
        raise HTTPException(400, "fecha requerida (YYYY-MM)")
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _personal_ausentismo "
            "(access_id,fecha,dias_laborables,enfermedad,falta_con_aviso,falta_sin_aviso,"
            "accidente,vacaciones,llegada_tarde,retiro_anticipado) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (persona_id, fecha,
             int(body.get("dias_laborables") or 0),
             float(body.get("enfermedad") or 0),
             float(body.get("falta_con_aviso") or 0),
             float(body.get("falta_sin_aviso") or 0),
             float(body.get("accidente") or 0),
             float(body.get("vacaciones") or 0),
             int(body.get("llegada_tarde") or 0),
             int(body.get("retiro_anticipado") or 0))
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM _personal_ausentismo WHERE access_id=? AND fecha=?",
            (persona_id, fecha)
        ).fetchone()
        return _ausen_calc(dict(row))
    finally:
        conn.close()


@app.put("/api/personal/{persona_id}/ausentismo/{fecha}")
async def put_ausentismo(persona_id: int, fecha: str, req: Request, user: dict = Depends(_get_auth_user)):
    body = await req.json()
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id FROM _personal_ausentismo WHERE access_id=? AND fecha=?",
            (persona_id, fecha)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Registro no encontrado")
        conn.execute(
            "UPDATE _personal_ausentismo SET "
            "dias_laborables=?,enfermedad=?,falta_con_aviso=?,falta_sin_aviso=?,"
            "accidente=?,vacaciones=?,llegada_tarde=?,retiro_anticipado=? "
            "WHERE access_id=? AND fecha=?",
            (int(body.get("dias_laborables") or 0),
             float(body.get("enfermedad") or 0),
             float(body.get("falta_con_aviso") or 0),
             float(body.get("falta_sin_aviso") or 0),
             float(body.get("accidente") or 0),
             float(body.get("vacaciones") or 0),
             int(body.get("llegada_tarde") or 0),
             int(body.get("retiro_anticipado") or 0),
             persona_id, fecha)
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM _personal_ausentismo WHERE access_id=? AND fecha=?",
            (persona_id, fecha)
        ).fetchone()
        return _ausen_calc(dict(updated))
    finally:
        conn.close()


@app.delete("/api/personal/{persona_id}/ausentismo/{fecha}")
def delete_ausentismo(persona_id: int, fecha: str, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM _personal_ausentismo WHERE access_id=? AND fecha=?",
            (persona_id, fecha)
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/personal/{persona_id}/produccion")
def get_personal_produccion(
    persona_id: int,
    anio_desde: int = Query(default=2020),
):
    """Access directo (Fase 1: puro_access media)."""
    totales_rows = access_directo.ejecutar("""
        SELECT SUM(t.cantidadproducida) AS producidas,
               SUM(t.cantidadaprobada)  AS aprobadas,
               SUM(t.cantidadrechazada) AS rechazadas,
               SUM(t.cantidadreparada)  AS reparadas,
               SUM(t.cantidadentregada - t.cantidaddestock) AS entregadas,
               SUM(t.cantidadenviadastock) AS a_stock
        FROM (Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ? AND t.códfundición IS NOT NULL
    """, [persona_id, f"{anio_desde}-01-01"])

    meses = access_directo.ejecutar("""
        SELECT Format(fpf.fecha, 'yyyy-mm') AS mes,
               SUM(t.cantidadproducida) AS producidas,
               SUM(t.cantidadaprobada) AS aprobadas,
               SUM(t.cantidadrechazada) AS rechazadas,
               SUM(t.cantidadreparada) AS reparadas,
               SUM(t.cantidadentregada - t.cantidaddestock) AS entregadas,
               SUM(t.cantidadenviadastock) AS a_stock
        FROM (Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ? AND t.códfundición IS NOT NULL
        GROUP BY Format(fpf.fecha, 'yyyy-mm') ORDER BY Format(fpf.fecha, 'yyyy-mm')
    """, [persona_id, f"{anio_desde}-01-01"])

    piezas = access_directo.ejecutar("""
        SELECT np.nombrepieza AS pieza,
               SUM(t.cantidadproducida) AS producidas,
               SUM(t.cantidadaprobada) AS aprobadas,
               SUM(t.cantidadrechazada) AS rechazadas
        FROM ((Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
            LEFT JOIN PesosDePiezas pp ON pp.códpieza = t.idpesopieza)
            LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ? AND t.códfundición IS NOT NULL
        GROUP BY np.id, np.nombrepieza ORDER BY SUM(t.cantidadproducida) DESC
    """, [persona_id, f"{anio_desde}-01-01"])
    piezas = piezas[:15]

    t = totales_rows[0] if totales_rows else {}
    prod = t.get("producidas") or 0
    apro = t.get("aprobadas") or 0
    t = {k: (v or 0) for k, v in t.items()}
    t["pct_aprobacion"] = round(apro / prod * 100, 1) if prod else 0
    return {
        "totales": t,
        "meses":   [{k: (v or 0 if k != "mes" else v) for k, v in r.items()} for r in meses],
        "piezas":  piezas,
        "tiene_produccion": prod > 0,
    }


@app.get("/api/personal/{persona_id}/reparaciones")
def get_personal_reparaciones(
    persona_id: int,
    anio_desde: int = Query(default=2020),
):
    """Access directo (Fase 1: puro_access media)."""
    base_from = """
        FROM ([SoluciónReparacionInterna] sri
            INNER JOIN Trabajos t ON t.iditemtrabajo = sri.iditemtrabajo)
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000")
    """
    totales_rows = access_directo.ejecutar(f"""
        SELECT SUM(t.cantidadreparada) AS total_reparadas, COUNT(*) AS n_ots
        {base_from}
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ?
    """, [persona_id, f"{anio_desde}-01-01"])

    meses = access_directo.ejecutar(f"""
        SELECT Format(fpf.fecha, 'yyyy-mm') AS mes, SUM(t.cantidadreparada) AS reparadas
        {base_from}
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ?
        GROUP BY Format(fpf.fecha, 'yyyy-mm') ORDER BY Format(fpf.fecha, 'yyyy-mm')
    """, [persona_id, f"{anio_desde}-01-01"])

    motivos = access_directo.ejecutar(f"""
        SELECT sri.descripciónrepar AS motivo, COUNT(*) AS n_ots, SUM(t.cantidadreparada) AS total
        {base_from}
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ?
        GROUP BY sri.descripciónrepar ORDER BY SUM(t.cantidadreparada) DESC
    """, [persona_id, f"{anio_desde}-01-01"])[:15]

    piezas = access_directo.ejecutar("""
        SELECT np.nombrepieza AS pieza, SUM(t.cantidadreparada) AS reparadas
        FROM (((([SoluciónReparacionInterna] sri
            INNER JOIN Trabajos t ON t.iditemtrabajo = sri.iditemtrabajo)
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
            LEFT JOIN PesosDePiezas pp ON pp.códpieza = t.idpesopieza)
            LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_)
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ?
        GROUP BY np.id, np.nombrepieza ORDER BY SUM(t.cantidadreparada) DESC
    """, [persona_id, f"{anio_desde}-01-01"])[:15]

    t = totales_rows[0] if totales_rows else {}
    return {
        "total_reparadas": t.get("total_reparadas") or 0,
        "n_ots":           t.get("n_ots") or 0,
        "meses":           [{**r, "reparadas": r.get("reparadas") or 0} for r in meses],
        "motivos":         [{**r, "total": r.get("total") or 0} for r in motivos],
        "piezas":          [{**r, "reparadas": r.get("reparadas") or 0} for r in piezas],
    }


@app.get("/api/personal/{persona_id}/rechazos")
def get_personal_rechazos(
    persona_id: int,
    anio_desde: int = Query(default=2020),
):
    """Access directo (Fase 1: puro_access media)."""
    totales_rows = access_directo.ejecutar("""
        SELECT SUM(t.cantidadproducida) AS producidas,
               SUM(t.cantidadrechazada) AS rechazadas,
               SUM(t.cantidadreparada)  AS reparadas,
               SUM(t.cantidadaprobada)  AS aprobadas
        FROM (Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ? AND t.códfundición IS NOT NULL
    """, [persona_id, f"{anio_desde}-01-01"])

    meses = access_directo.ejecutar("""
        SELECT Format(fpf.fecha, 'yyyy-mm') AS mes,
               SUM(t.cantidadproducida) AS producidas,
               SUM(t.cantidadrechazada) AS rechazadas,
               SUM(t.cantidadreparada) AS reparadas
        FROM (Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ? AND t.códfundición IS NOT NULL
        GROUP BY Format(fpf.fecha, 'yyyy-mm') ORDER BY Format(fpf.fecha, 'yyyy-mm')
    """, [persona_id, f"{anio_desde}-01-01"])

    piezas = access_directo.ejecutar("""
        SELECT np.nombrepieza AS pieza,
               SUM(t.cantidadrechazada) AS rechazadas,
               SUM(t.cantidadproducida) AS producidas
        FROM ((Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
            LEFT JOIN PesosDePiezas pp ON pp.códpieza = t.idpesopieza)
            LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_
        WHERE t.códigoresponsable1 = ? AND fpf.fecha >= ? AND t.códfundición IS NOT NULL
          AND t.cantidadrechazada > 0
        GROUP BY np.id, np.nombrepieza ORDER BY SUM(t.cantidadrechazada) DESC
    """, [persona_id, f"{anio_desde}-01-01"])[:10]

    t = totales_rows[0] if totales_rows else {}
    prod = t.get("producidas") or 0
    rech = t.get("rechazadas") or 0
    t = {k: (v or 0) for k, v in t.items()}
    t["pct_rechazo"] = round(rech / prod * 100, 2) if prod else 0

    meses_data = []
    for r in meses:
        p2 = r.get("producidas") or 0
        r2 = r.get("rechazadas") or 0
        meses_data.append({
            "mes":        r["mes"],
            "producidas": p2,
            "rechazadas": r2,
            "reparadas":  r.get("reparadas") or 0,
            "pct_rechazo": round(r2 / p2 * 100, 2) if p2 else 0,
        })

    return {
        "totales": t,
        "meses":   meses_data,
        "piezas":  piezas,
        "es_moldeador": rech > 0,
    }


@app.get("/api/personal/{persona_id}/ots")
def get_personal_ots(persona_id: int):
    """Access directo (Fase 1: puro_access media) -- COALESCE de columna+0 se
    resuelve en Python; el subquery correlado de la foto pierde el AND
    compuesto en el ON (se mueve a WHERE) y 'True' sin comillas (booleano
    nativo de Access, ver gotcha en memoria)."""
    rows = access_directo.ejecutar("""
        SELECT t.iditemtrabajo AS id,
               t.estadotrabajo AS estado,
               np.nombrepieza AS pieza,
               c.nombrecliente AS cliente,
               t.cantidad AS cantidad,
               t.cantidadproducida AS producidas,
               t.cantidadaprobada AS aprobadas,
               t.cantidadrechazada AS rechazadas,
               t.cantidadentregada - t.cantidaddestock AS entregadas,
               t.cantidadpendiente AS pendiente,
               Format(t.fechacargaot, 'yyyy-mm-dd') AS fecha_carga,
               Format(t.fechaprevista, 'yyyy-mm-dd') AS fecha_prevista,
               t.obsot AS obs,
               (SELECT TOP 1 fdm.enlacefotomodelo
                FROM PiezasPorModelo ppm2
                INNER JOIN FotosDeModelos fdm ON fdm.códigomodelo = ppm2.códmodelo
                WHERE ppm2.códpieza = np.id AND fdm.habilitada = True) AS foto
        FROM ((Trabajos t
            INNER JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
            INNER JOIN NombreDePiezas np ON np.id = idp.idpieza)
            LEFT JOIN Clientes c ON c.códigocliente = np.códcliente
        WHERE t.códigoresponsable1 = ?
        ORDER BY t.fechacargaot DESC
    """, [persona_id])
    campos_cero = ("producidas", "aprobadas", "rechazadas", "entregadas", "pendiente")
    for r in rows:
        for c in campos_cero:
            r[c] = r.get(c) or 0
        for c in ("fecha_carga", "fecha_prevista"):
            if r.get(c) == "":
                r[c] = None  # Format(NULL,...) en Jet da '', no NULL
    return rows


@app.get("/api/personal/{persona_id}/rechazos_mes")
def get_personal_rechazos_mes(
    persona_id: int,
    mes: str = Query(...),          # YYYY-MM
):
    """Access directo (Fase 1: puro_access media)."""
    return access_directo.ejecutar("""
        SELECT Format(fpf.fecha, 'yyyy-mm-dd') AS fecha_colada,
               np.nombrepieza AS pieza,
               t.códmaterial AS material,
               t.cantidadproducida AS producidas,
               t.cantidadaprobada AS aprobadas,
               t.cantidadrechazada AS rechazadas,
               t.cantidadreparada AS reparadas,
               t.cantidadentregada - t.cantidaddestock AS entregadas,
               t.cantidadenviadastock AS a_stock,
               sri.descripción AS motivo
        FROM (((Trabajos t
            INNER JOIN (SELECT Format(códfundición, "000000") as cf, MIN(fecha) as fecha FROM [FundiciónPorFecha] GROUP BY Format(códfundición, "000000")) fpf ON fpf.cf = Format(t.códfundición, "000000"))
            LEFT JOIN PesosDePiezas pp ON pp.códpieza = t.idpesopieza)
            LEFT JOIN NombreDePiezas np ON np.id = pp.nombredepiezasid_)
            LEFT JOIN [SoluciónRechazoInterno] sri ON sri.iditemtrabajo = t.iditemtrabajo
        WHERE t.códigoresponsable1 = ?
          AND Format(fpf.fecha, 'yyyy-mm') = ?
          AND t.códfundición IS NOT NULL
        ORDER BY fpf.fecha, t.iditemtrabajo
    """, [persona_id, mes])


@app.get("/api/documentos/stats")
def get_documentos_stats(anio_desde: int = Query(default=2018)):
    """Access directo (Fase 1: puro_access media)."""
    totales = access_directo.ejecutar("""
        SELECT td.inictipodoc as tipo, td.nomtipodoc as nombre,
               COUNT(*) as total,
               SUM(IIF(d.fechacierre IS NULL, 1, 0)) as abiertos
        FROM Documentos d INNER JOIN TiposDocumento td ON td.idtipodoc = d.idtipodoc
        GROUP BY d.idtipodoc, td.inictipodoc, td.nomtipodoc ORDER BY COUNT(*) DESC
    """)

    por_anio = access_directo.ejecutar("""
        SELECT Year(d.fechaemisión) as anio, td.inictipodoc as tipo, COUNT(*) as n
        FROM Documentos d INNER JOIN TiposDocumento td ON td.idtipodoc = d.idtipodoc
        WHERE Year(d.fechaemisión) >= ?
        GROUP BY Year(d.fechaemisión), d.idtipodoc, td.inictipodoc ORDER BY Year(d.fechaemisión), td.inictipodoc
    """, [anio_desde])

    # Top causas/problemas/soluciones (antes vivían en el ahora borrado
    # /api/analytics/reclamos_irc) -- agregado simple, sin filtro de
    # idtipodoc, mismo motivo que get_documento_detail.
    def _top(tabla_link, tabla_cat, col_cant, col_ref, col_nombre, col_id):
        rows = access_directo.ejecutar(f"""
            SELECT cat.{col_nombre} as nombre, COUNT(*) as ocurrencias,
                   SUM(lnk.{col_cant}) as cantidad
            FROM {tabla_link} lnk INNER JOIN {tabla_cat} cat ON cat.{col_id} = lnk.{col_ref}
            GROUP BY cat.{col_nombre} ORDER BY COUNT(*) DESC
        """)
        return rows[:10]

    top_causas = _top("CausasPorReclamo", "Causas", "cantidadcausa", "refcausa", "nombrecausa", "idcausa")
    top_problemas = _top("ProblemasPorReclamo", "Problemas", "cantidadproblema", "refproblema", "nombreproblema", "idproblema")
    top_soluciones = _top("SolucionesPorReclamo", "Soluciones", "cantidadsolución", "refsolución", "nombresolución", "idsolución")

    return {
        "totales": totales,
        "por_anio": por_anio,
        "top_causas": top_causas,
        "top_problemas": top_problemas,
        "top_soluciones": top_soluciones,
    }


@app.get("/api/documentos/abiertos")
def get_documentos_abiertos(tipo: Optional[str] = Query(None)):
    """Access directo (Fase 1: puro_access media) -- julianday(a)-julianday(b)
    se traduce a DateDiff('d', b, a)."""
    extra = ""
    params: list = []
    if tipo:
        extra = "AND td.inictipodoc = ?"
        params.append(tipo.upper())
    rows = access_directo.ejecutar(f"""
        SELECT d.iddoc, d.nrodoc, Format(d.fechaemisión, 'yyyy-mm-dd') as fecha,
               td.inictipodoc as tipo,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente,
               d.códigocliente,
               d.descripción,
               DateDiff('d', d.fechaemisión, Now()) as dias_abierto
        FROM (Documentos d
            INNER JOIN TiposDocumento td ON td.idtipodoc = d.idtipodoc)
            LEFT JOIN Clientes c ON c.códigocliente = d.códigocliente
        WHERE d.fechacierre IS NULL {extra}
        ORDER BY d.fechaemisión
    """, params)
    for r in rows:
        if r.get("fecha") == "":
            r["fecha"] = None  # Format(NULL,...) en Jet da '', no NULL
    return rows


@app.get("/api/documentos/por_cliente")
def get_documentos_por_cliente(
    tipo: str = Query(default="IRC"),
    anio_desde: int = Query(default=2020),
):
    """Access directo (Fase 1: puro_access media)."""
    rows = access_directo.ejecutar("""
        SELECT Year(d.fechaemisión) as anio,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente,
               d.códigocliente,
               COUNT(*) as n_docs,
               SUM(IIF(d.fechacierre IS NULL, 1, 0)) as abiertos
        FROM (Documentos d
            INNER JOIN TiposDocumento td ON td.idtipodoc = d.idtipodoc)
            LEFT JOIN Clientes c ON c.códigocliente = d.códigocliente
        WHERE td.inictipodoc = ? AND Year(d.fechaemisión) >= ?
        GROUP BY Year(d.fechaemisión), d.códigocliente, c.nombrefantasía, c.nombrecliente
        ORDER BY Year(d.fechaemisión) DESC, COUNT(*) DESC
    """, [tipo.upper(), anio_desde])
    return rows


@app.get("/api/documentos/{doc_id}")
def get_documento_detail(doc_id: int):
    """items_reclamo usa el puente REAL (DocumentoReclamo.refdocumentocalidad
    -> Documentos.iddoc, verificado 457/457) -- Documentos.refirc está roto
    contra los datos actuales (0 coincidencias) y ya no se usa para nada.
    causas/problemas/soluciones vienen de los mismos 3 joins que antes vivían
    en el (ahora borrado) /api/analytics/reclamos_irc, acá filtrados por un
    solo documento y sin filtro de idtipodoc -- no es exclusivo de IRC, RAC
    también tiene filas reales en esas tres tablas.
    Access directo (Fase 1: puro_access media)."""
    d_rows = access_directo.ejecutar("""
        SELECT d.iddoc, d.nrodoc, d.fechaemisión, d.creación,
               td.inictipodoc as tipo_abrev, td.nomtipodoc as tipo_label,
               d.códigocliente,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
               d.descripción, d.causas, d.acctomadas, d.observaciones,
               d.fechacierre, d.fprevcierre, d.ok,
               d.fechaverif, d.fprevverif, d.accioneseficaces,
               d.devolución, d.mejora, d.piezas
        FROM (Documentos d
            LEFT JOIN Clientes c ON d.códigocliente = c.códigocliente)
            LEFT JOIN TiposDocumento td ON d.idtipodoc = td.idtipodoc
        WHERE d.iddoc = ?
    """, [doc_id])
    if not d_rows:
        raise HTTPException(404, f"Documento {doc_id} no encontrado")

    items_reclamo = access_directo.ejecutar("""
        SELECT ir.iditemreclamo, ir.cantidadreclamo, ir.cerrado, ir.verificado,
               np.id as pieza_id, np.nombrepieza,
               np.códigopiezapuestoporcliente as codigo_pieza
        FROM (DocumentoReclamo dr
            INNER JOIN ItemReclamo ir ON ir.refdocreclamo = dr.iddocreclamo)
            LEFT JOIN NombreDePiezas np ON ir.refpieza = np.id
        WHERE dr.refdocumentocalidad = ?
        ORDER BY np.nombrepieza
    """, [doc_id])

    causas = access_directo.ejecutar("""
        SELECT ca.nombrecausa as nombre, cpr.cantidadcausa as cantidad, cpr.obscausa as obs,
               np.nombrepieza as pieza
        FROM (CausasPorReclamo cpr
            INNER JOIN Causas ca ON ca.idcausa = cpr.refcausa)
            LEFT JOIN NombreDePiezas np ON np.id = cpr.refpieza
        WHERE cpr.refdocumento = ?
    """, [doc_id])

    problemas = access_directo.ejecutar("""
        SELECT pr.nombreproblema as nombre, ppr.cantidadproblema as cantidad, ppr.obsproblema as obs,
               np.nombrepieza as pieza
        FROM (ProblemasPorReclamo ppr
            INNER JOIN Problemas pr ON pr.idproblema = ppr.refproblema)
            LEFT JOIN NombreDePiezas np ON np.id = ppr.refpieza
        WHERE ppr.refdocumento = ?
    """, [doc_id])

    soluciones = access_directo.ejecutar("""
        SELECT so.nombresolución as nombre, spr.cantidadsolución as cantidad, spr.obssolución as obs,
               np.nombrepieza as pieza
        FROM (SolucionesPorReclamo spr
            INNER JOIN Soluciones so ON so.idsolución = spr.refsolución)
            LEFT JOIN NombreDePiezas np ON np.id = spr.refpieza
        WHERE spr.refdocumento = ?
    """, [doc_id])

    return {
        "documento": d_rows[0],
        "items_reclamo": items_reclamo,
        "causas": causas,
        "problemas": problemas,
        "soluciones": soluciones,
    }


# ── Trabajos ─────────────────────────────────────────────────────────────────

@app.get("/api/trabajos/meta")
def get_trabajos_meta():
    """Años y estados disponibles para los filtros de la pestaña Trabajos.
    Access directo (Fase 1: puro_access media)."""
    años = [
        r["año"] for r in access_directo.ejecutar("""
            SELECT DISTINCT Year(p.fechapedido) as año
            FROM (Trabajos t
                INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
                INNER JOIN Pedidos p ON idp.idpedido = p.idpedido
            WHERE p.fechapedido IS NOT NULL ORDER BY Year(p.fechapedido) DESC
        """)
        if r["año"]
    ]

    est_desc = _est_map(None)
    estados_usados = access_directo.ejecutar("""
        SELECT estadotrabajo as codigo, COUNT(*) as n
        FROM Trabajos WHERE estadotrabajo IS NOT NULL
        GROUP BY estadotrabajo ORDER BY COUNT(*) DESC
    """)
    estados = [
        {"codigo": r["codigo"], "label": est_desc.get(r["codigo"], r["codigo"]), "count": r["n"]}
        for r in estados_usados
    ]

    return {"años": años, "estados": estados}


@app.get("/api/trabajos")
def get_trabajos(
    año: Optional[int] = Query(None),
    meses: Optional[int] = Query(None, ge=1, le=24),
    cliente: Optional[str] = Query(None),
    estado: Optional[str] = Query(None),
    search:  List[str]     = Query(default=[]),
    ot_id: Optional[int] = Query(None),
    origen: Optional[int] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """Access directo (Fase 1: puro_access media) -- paginación en dos
    pasadas (ver _paginar_access), mismo patrón que /api/pedidos. Lo propio
    de GNC_API (_trabajo_operario_asignado/_trabajo_responsable_noyos/
    _v_responsables, y la herencia por cadena de origen) se resuelve aparte
    en SQLite/batch, acotado a los ids de esta página -- nunca entra en el
    mismo JOIN que Access, y nunca una llamada al sidecar por fila (ver
    _moldeo_asignacion_heredada_batch_access, más abajo)."""
    est_desc = _est_map(None)

    where_parts: list[str] = []
    params: list = []

    if ot_id:
        where_parts.append("t.iditemtrabajo = ?")
        params.append(ot_id)
    if origen:
        where_parts.append("t.origen = ?")
        params.append(origen)
    if año:
        where_parts.append("Year(p.fechapedido) = ?")
        params.append(año)
    if meses:
        where_parts.append("p.fechapedido >= DateAdd('m', ?, Now())")
        params.append(-meses)
    if cliente:
        where_parts.append("p.códigocliente = ?")
        params.append(cliente)
    if estado:
        where_parts.append("t.estadotrabajo = ?")
        params.append(estado)
    for term in search:
        s = f"%{term.strip()}%"
        where_parts.append(
            "(IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) LIKE ?"
            " OR np.nombrepieza LIKE ?"
            " OR IIF(t.obsot IS NULL, '', CStr(t.obsot)) LIKE ?"
            " OR p.códigocliente LIKE ?"
            " OR np.códigopiezapuestoporcliente LIKE ?"
            " OR Format(t.iditemtrabajo, \"000000\") LIKE ?"
            " OR t.cuño LIKE ?)"
        )
        params.extend([s, s, s, s, s, s, s])

    where = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

    base_from = """
        FROM ((((Trabajos t
        INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
        INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
        INNER JOIN Clientes c ON p.códigocliente = c.códigocliente)
        INNER JOIN NombreDePiezas np ON idp.idpieza = np.id)
    """

    # No se usa _paginar_access (trae TODOS los ids que matchean, aunque sea
    # solo la columna id) -- Trabajos tiene ~80 mil filas y, sin filtro de
    # estado (la vista por defecto de la pantalla "Trabajos", ver S.trabajos
    # en el frontend), eso tardaba ~19s. COUNT(*) es una sola fila sin
    # importar cuántas matcheen (~0.05s medido); TOP (offset+page_size) solo
    # trae lo que hace falta para llegar a esta página -- la paginación de
    # esta pantalla es siempre secuencial (Ant/Sig, nunca "ir a la página N"
    # a los saltos, ver page-bar en el frontend), así que el costo crece con
    # cuánto se navegó, no con el tamaño total de la tabla.
    offset = (page - 1) * page_size
    agregado_rows = access_directo.ejecutar(
        f"""SELECT COUNT(*) as n,
            SUM(t.cantidadproducida) as producidas,
            SUM(t.cantidadrechazada) as rechazadas,
            SUM(t.cantidadaprobada) as aprobadas,
            SUM(t.cantidadentregada) as entregadas
        {base_from} {where}""",
        params,
    )
    summary = agregado_rows[0] if agregado_rows else {}
    total = summary.get("n") or 0

    id_rows = access_directo.ejecutar(
        f"SELECT TOP {offset + page_size} t.iditemtrabajo {base_from} {where} ORDER BY t.iditemtrabajo DESC",
        params,
    )
    page_ids = [r["iditemtrabajo"] for r in id_rows[offset:offset + page_size]]

    result_rows = []
    if page_ids:
        ph = ",".join("?" * len(page_ids))
        rows = access_directo.ejecutar(f"""
            SELECT t.iditemtrabajo, t.origen, t.reemplazogenerado,
                t.fechaprevista, p.fechapedido as fecha,
                t.códfundición as fundicion, t.iditemproducción as colada_pos, t.cuño as cuno, t.estadotrabajo,
                p.códigocliente as codigo_cliente,
                IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
                np.id AS pieza_id, np.nombrepieza, np.códigopiezapuestoporcliente as codigo_pieza,
                t.cantidadproducir, t.cantidadproducida, t.cantidadrechazada,
                t.cantidadaprobada, t.cantidadentregada, t.obsot,
                r1.apellidoynombreresponsable as responsable_confirmado,
                t.códigoresponsable1 as responsable_confirmado_id
            {base_from} LEFT JOIN Responsables r1 ON t.códigoresponsable1 = r1.códigoresponsable
            WHERE t.iditemtrabajo IN ({ph})
            ORDER BY t.iditemtrabajo DESC
        """, page_ids)

        conn = get_db()
        try:
            _cargar_responsables_access(conn)
            alertas_por_pieza = _piezas_config_alertas_map(conn)
            toa_map, trn_map = {}, {}
            for r in conn.execute(
                f"SELECT toa.trabajo_id, toa.operario_id, v.apellidoynombre AS operario_nombre "
                f"FROM _trabajo_operario_asignado toa LEFT JOIN temp._v_responsables v ON v.codigoresponsable = toa.operario_id "
                f"WHERE toa.trabajo_id IN ({ph})", page_ids
            ).fetchall():
                toa_map[r["trabajo_id"]] = dict(r)
            for r in conn.execute(
                f"SELECT trn.trabajo_id, trn.operario_id, v.apellidoynombre AS operario_nombre "
                f"FROM _trabajo_responsable_noyos trn LEFT JOIN temp._v_responsables v ON v.codigoresponsable = trn.operario_id "
                f"WHERE trn.trabajo_id IN ({ph})", page_ids
            ).fetchall():
                trn_map[r["trabajo_id"]] = dict(r)

            result_rows = []
            for r in rows:
                d = dict(r)
                tid = d["iditemtrabajo"]
                _aplicar_alertas_calidad_trabajo(d, alertas_por_pieza.get(d["pieza_id"]))
                d["estado_label"] = est_desc.get(d["estadotrabajo"] or "", d["estadotrabajo"] or "")
                directo = toa_map.get(tid)
                d["operario_asignado"]    = directo["operario_nombre"] if directo else None
                d["operario_asignado_id"] = directo["operario_id"] if directo else None
                if d["responsable_confirmado_id"] is not None:
                    d["operario_asignado"] = None
                    d["operario_asignado_id"] = None
                noyos = trn_map.get(tid)
                d["responsable_noyos"]    = noyos["operario_nombre"] if noyos else None
                d["responsable_noyos_id"] = noyos["operario_id"] if noyos else None
                result_rows.append(d)

            # Herencia por cadena de origen, en batch (un salto de la cadena
            # por vez para TODAS las filas que la necesitan, no una llamada
            # al sidecar por fila -- ver _moldeo_asignacion_heredada_batch_access).
            origenes_moldeo = {
                d["iditemtrabajo"]: d["origen"] for d in result_rows
                if d.get("origen") and not d.get("responsable_confirmado") and not d.get("operario_asignado_id")
            }
            origenes_noyos = {
                d["iditemtrabajo"]: d["origen"] for d in result_rows
                if d.get("origen") and not d.get("responsable_noyos_id")
            }
            herencia_moldeo = _moldeo_asignacion_heredada_batch_access(conn, origenes_moldeo)
            herencia_noyos = _moldeo_asignacion_heredada_batch_access(
                conn, origenes_noyos, tabla="_trabajo_responsable_noyos"
            )
            for d in result_rows:
                tid = d["iditemtrabajo"]
                if tid in herencia_moldeo:
                    d["operario_asignado_id"] = herencia_moldeo[tid]["operario_id"]
                    d["operario_asignado"] = herencia_moldeo[tid]["operario_nombre"]
                if tid in herencia_noyos:
                    d["responsable_noyos_id"] = herencia_noyos[tid]["operario_id"]
                    d["responsable_noyos"] = herencia_noyos[tid]["operario_nombre"]
        finally:
            conn.close()

    return {
        "rows": result_rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
        "summary": {
            "producidas": summary.get("producidas") or 0,
            "rechazadas": summary.get("rechazadas") or 0,
            "aprobadas": summary.get("aprobadas") or 0,
            "entregadas": summary.get("entregadas") or 0,
        },
    }


@app.get("/api/trabajos/pipeline")
def get_trabajos_pipeline():
    """Access directo (Fase 1: puro_access media) -- _est_map no toca la
    base (devuelve el dict fijo _EST_LABELS), no hace falta conexión para
    eso. Jet/ACE no tiene COALESCE ni Nz() fuera de VBA -- el `or 0` de
    Python hace lo mismo, más simple que traducir cada SUM a IIF."""
    est_desc = _est_map(None)
    rows = access_directo.ejecutar("""
        SELECT t.estadotrabajo as estado,
               COUNT(*) as n_ots,
               SUM(t.cantidad) as cant_pedida,
               SUM(t.cantidadproducida) as producidas,
               SUM(t.cantidadaprobada) as aprobadas
        FROM Trabajos t
        WHERE t.estadotrabajo IS NOT NULL
          AND UCase(t.estadotrabajo) NOT IN ('K','D','A','B')
        GROUP BY t.estadotrabajo
        ORDER BY COUNT(*) DESC
    """)
    total = sum(r["n_ots"] for r in rows)
    estados = []
    for r in rows:
        cod = r["estado"]
        estados.append({
            "estado":      cod,
            "label":       est_desc.get(cod, cod),
            "n_ots":       r["n_ots"],
            "cant_pedida": r["cant_pedida"] or 0,
            "producidas":  r["producidas"] or 0,
            "aprobadas":   r["aprobadas"] or 0,
        })
    return {"total": total, "estados": estados}


@app.get("/api/trabajos/{trabajo_id}")
def get_trabajo_detail(trabajo_id: int):
    conn = get_db()
    try:
        est_desc = _est_map(None)
        row = _access_first("""
            SELECT
                t.iditemtrabajo, t.iditempedido, t.origen,
                t.códfundición, t.cuño, t.cantidad, t.fechaprevista,
                t.cantidadproducir, t.códigoresponsable1, t.códigoresponsable2,
                t.cantidadproducida, t.cantidadrechazada, t.cantidadreparada,
                t.cantidadaprobada, t.cantidadentregada,
                t.estadotrabajo, t.códmaterial, t.códdeagregados,
                t.fechacargaot, t.fundidor, t.moldeado,
                t.piezasentacho, t.piezassueltas, t.obsot,
                t.cantidadfundida, t.iditemproducción,
                p.nropedido, p.códigocliente, p.fechapedido,
                IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) as cliente_nombre,
                idp.cantidadpedida, idp.fechadeentrega,
                np.id as pieza_id, np.nombrepieza,
                np.códcliente as cod_pieza_cliente,
                np.códigopiezapuestoporcliente as codigo_pieza,
                np.[acuñar?] as acunar, np.[emitirinforme?] as emitirinforme,
                np.[últimocuño] as ultimo_cuno,
                r1.apellidoynombreresponsable as responsable_nombre,
                mat.norma as material_nombre
            FROM (((((Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
            INNER JOIN Pedidos p ON idp.idpedido = p.idpedido)
            INNER JOIN Clientes c ON p.códigocliente = c.códigocliente)
            INNER JOIN NombreDePiezas np ON idp.idpieza = np.id)
            LEFT JOIN Responsables r1 ON t.códigoresponsable1 = r1.códigoresponsable)
            LEFT JOIN Materiales mat ON t.códmaterial = CStr(mat.especificaciónmaterial)
            WHERE t.iditemtrabajo = ?
        """, (trabajo_id,))
        if not row:
            raise HTTPException(404, f"Trabajo {trabajo_id} no encontrado")
        d = dict(row)
        config_alertas = conn.execute(
            "SELECT pide_probeta_traccion, pide_dureza_lote FROM _piezas_config WHERE pieza_id = ?", (d["pieza_id"],),
        ).fetchone()
        _aplicar_alertas_calidad_trabajo(d, config_alertas)
        d["estado_label"] = est_desc.get(d["estadotrabajo"] or "", d["estadotrabajo"] or "")
        # moldeador_asignado_* solo importa mientras Access no cargo el responsable
        # real (código-responsable1, recien se completa al fundir) -- no lo
        # pisamos ni lo mezclamos con responsable_nombre, así el front puede
        # marcarlo distinto ("asignado" vs "responsable" confirmado).
        asignado = None
        if not d["responsable_nombre"]:
            _cargar_responsables_access(conn)
            asignado = conn.execute("""
                SELECT toa.operario_id, v.apellidoynombre AS operario_nombre
                FROM _trabajo_operario_asignado toa
                LEFT JOIN temp._v_responsables v ON v.codigoresponsable = toa.operario_id
                WHERE toa.trabajo_id = ?
            """, (trabajo_id,)).fetchone()
            if not asignado and d["origen"]:
                asignado = _moldeo_asignacion_heredada_batch_access(
                    conn, {trabajo_id: d["origen"]},
                ).get(trabajo_id)
        d["moldeador_asignado_id"] = asignado["operario_id"] if asignado else None
        d["moldeador_asignado_nombre"] = asignado["operario_nombre"] if asignado else None

        noyeria = _access_first("""
            SELECT TOP 1 m.códigomodelo, m.nombremodelo, m.existencia,
                   m.noyeríapasta AS noy_pasta, m.noyeríashell AS noy_shell,
                   m.noyeríafenólica AS noy_fenolica
            FROM PiezasPorModelo pm
            INNER JOIN Modelos m ON pm.códmodelo = m.códigomodelo
            WHERE pm.códpieza = ?
            ORDER BY m.existencia DESC, m.códigomodelo DESC
        """, (d["pieza_id"],))

        prod = None
        if d.get("iditemproducción"):
            prod = _access_first("""
                SELECT cantidadmoldeada, cantidadaprobada, tipomoldeo
                FROM [ItemProducción] WHERE iditemproducción = ?
            """, (d["iditemproducción"],))

        peso_molde = None
        if noyeria:
            modelo_id = noyeria["códigomodelo"]
            foto = _access_first("""
                SELECT TOP 1 enlacefotomodelo
                FROM FotosDeModelos
                WHERE códigomodelo = ? AND habilitada = True
            """, (modelo_id,))
            noyeria["foto"] = foto["enlacefotomodelo"] if foto else None
            pm_row = _access_first("SELECT pesodemolde FROM PesosDeMoldes WHERE id = ?", (modelo_id,))
            peso_molde = pm_row["pesodemolde"] if pm_row else None

        return {
            "trabajo": d,
            "noyeria": dict(noyeria) if noyeria else None,
            "produccion": dict(prod) if prod else None,
            "peso_molde": peso_molde,
        }
    finally:
        conn.close()


# ── Trabajos: carga de moldeo diario ────────────────────────────────────────
# _produccion_moldeo registra cajas moldeadas por operario, OT y día en SQLite.
# Access nunca capturó esto -- EstadisticaMoldeo solo tiene timestamps de inicio/
# fin de moldeo por OT, sin cantidad ni operario.

# Cada carga referencia una OT (moldeo contra un pedido real) O una pieza
# directa (moldeo "sin OT", para stock) -- nunca las dos. Por eso la consulta
# resuelve pieza/cliente por dos caminos (via la OT, o directo desde
# NombreDePiezas) y se queda con el que corresponda con COALESCE.
_MOLDEO_SELECT_PROPIO = """
    SELECT m.id, m.fecha, m.trabajo_id, m.pieza_id, m.operario_id, m.cantidad_cajas,
           m.cajas_sin_cerrar, m.cantidad_noyos, m.nota, m.grupo_id, m.cantidad_piezas,
           m.conjunto_datos, m.creado_por_legajo, m.creado_en,
           v.apellidoynombre AS operario_nombre
    FROM _produccion_moldeo m
    LEFT JOIN temp._v_responsables v ON v.codigoresponsable = m.operario_id
"""


def _moldeo_rows_enriquecidas(conn: sqlite3.Connection, extra_sql: str, params: list) -> list[dict]:
    """Antes era un solo JOIN SQLite (_MOLDEO_SELECT) que mezclaba la tabla
    propia _produccion_moldeo con Trabajos/ItemDetallePedido/Pedidos/
    Clientes/NombreDePiezas de Access -- ahora son dos consultas (lo propio
    acá, lo de Access en access_directo.ejecutar) combinadas en Python por
    trabajo_id/pieza_id, mismo criterio de COALESCE que antes (la OT primero;
    la pieza directa -- m.pieza_id -- es el fallback de la producción de
    stock sin OT, primera clase)."""
    _cargar_responsables_access(conn)
    rows = [dict(r) for r in conn.execute(_MOLDEO_SELECT_PROPIO + extra_sql, params).fetchall()]
    if not rows:
        return rows

    por_trabajo, por_pieza = _moldeo_referencias_access(
        {r["trabajo_id"] for r in rows if r["trabajo_id"] is not None},
        {r["pieza_id"] for r in rows if r["pieza_id"] is not None},
    )
    for r in rows:
        ot  = por_trabajo.get(r["trabajo_id"]) if r["trabajo_id"] is not None else None
        dir_ = por_pieza.get(r["pieza_id"]) if r["pieza_id"] is not None else None
        r["estadotrabajo"]  = ot["estadotrabajo"] if ot else None
        r["nombrepieza"]    = (ot and ot.get("nombrepieza"))    or (dir_ and dir_.get("nombrepieza"))
        r["codigo_pieza"]   = (ot and ot.get("codigo_pieza"))   or (dir_ and dir_.get("codigo_pieza"))
        r["cliente_nombre"] = (ot and ot.get("cliente_nombre")) or (dir_ and dir_.get("cliente_nombre"))
    return rows


def _moldeo_referencias_access(trabajo_ids: set[int], pieza_ids: set[int]) -> tuple[dict, dict]:
    trabajos = _consultar_ids_access("""
        SELECT t.iditemtrabajo, t.estadotrabajo, t.idpesopieza, np.id AS pieza_id, np.coefcompl,
               np.nombrepieza, np.códigopiezapuestoporcliente AS codigo_pieza,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre
        FROM ((((Trabajos t
            LEFT JOIN ItemDetallePedido idp ON t.iditempedido = idp.iditempedido)
            LEFT JOIN Pedidos p ON idp.idpedido = p.idpedido)
            LEFT JOIN Clientes c ON p.códigocliente = c.códigocliente)
            LEFT JOIN NombreDePiezas np ON idp.idpieza = np.id)
        WHERE t.iditemtrabajo IN ({ids})
    """, trabajo_ids)
    piezas = _consultar_ids_access("""
        SELECT np.id, np.coefcompl, np.nombrepieza, np.códigopiezapuestoporcliente AS codigo_pieza,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre
        FROM NombreDePiezas np LEFT JOIN Clientes c ON np.códcliente = c.códigocliente
        WHERE np.id IN ({ids})
    """, pieza_ids)
    return ({r["iditemtrabajo"]: r for r in trabajos}, {r["id"]: r for r in piezas})


def _moldeo_dict(r) -> dict:
    """Fila de _moldeo_rows_enriquecidas como dict, con la foto del conjunto
    (JSON en la columna conjunto_datos) ya parseada bajo la clave `conjunto`
    -- None si la carga no es de un conjunto."""
    d = dict(r)
    raw = d.pop("conjunto_datos", None)
    try:
        d["conjunto"] = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        d["conjunto"] = None
    return d


def _moldeo_row(conn: sqlite3.Connection, entry_id: int) -> Optional[dict]:
    rows = _moldeo_rows_enriquecidas(conn, "WHERE m.id = ?", [entry_id])
    return _moldeo_dict(rows[0]) if rows else None


# Foto FIJA de un conjunto para guardarla junto con cada carga suya (columna
# conjunto_datos): que OT lo formaban (con pieza/cliente) y quienes eran sus
# ayudantes, responsables de moldeo y responsables de noyos -- lo que el
# conjunto "es" en ese momento vive en tablas que despues cambian (se
# rompe, una OT se reemplaza y _moldeo_grupo_ot pasa a apuntar a la nueva,
# el roster se edita), y la carga tiene que seguir diciendo lo que decia el
# dia que se hizo. El roster de un conjunto es la union de los de sus OT
# (ver _moldeoRosterDe en el frontend). `reconstruido` marca las fotos
# armadas despues de hecho, con el estado de hoy (ver _seed_lookups).
def _moldeo_conjunto_snapshot(conn: sqlite3.Connection, grupo_id: int, fecha: str, reconstruido: bool = False) -> dict:
    miembros = [r["trabajo_id"] for r in conn.execute(
        "SELECT trabajo_id FROM _moldeo_grupo_ot WHERE grupo_id=? ORDER BY trabajo_id", (grupo_id,)
    ).fetchall()]
    trabajos, _ = _moldeo_referencias_access(set(miembros), set())
    ots = [
        {
            "trabajo_id": tid,
            "nombrepieza": trabajos.get(tid, {}).get("nombrepieza"),
            "codigo_pieza": trabajos.get(tid, {}).get("codigo_pieza"),
            "cliente_nombre": trabajos.get(tid, {}).get("cliente_nombre"),
        }
        for tid in miembros
    ]

    _cargar_responsables_access(conn)

    def roster(tabla: str) -> list:  # tabla: siempre un literal fijo de abajo
        nombres: dict = {}
        for tid in miembros:
            for r in conn.execute(
                f"SELECT x.operario_id, v.apellidoynombre AS nombre FROM {tabla} x "
                f"LEFT JOIN temp._v_responsables v ON v.codigoresponsable = x.operario_id "
                f"WHERE x.trabajo_id = ?", (tid,)
            ).fetchall():
                nombres.setdefault(r["operario_id"], r["nombre"] or f"#{r['operario_id']}")
        return list(nombres.values())

    snap = {
        "grupo_id": grupo_id,
        "fecha": fecha,
        "ots": ots,
        "ayudantes": roster("_trabajo_ayudante"),
        "responsables_moldeo": roster("_trabajo_responsable_moldeo"),
        "responsables_noyos": roster("_trabajo_responsables_noyos"),
    }
    if reconstruido:
        snap["reconstruido"] = True
    return snap


def _moldeo_heredar_por_origen(
    conn: sqlite3.Connection, origenes: dict[int, Optional[int]], tabla: str, max_saltos: int = 20,
) -> dict[int, list[dict]]:
    """Resuelve el primer eslabón con asignaciones por OT, un salto por lote."""
    resultado: dict[int, list[dict]] = {}
    actual = {tid: origen for tid, origen in origenes.items() if origen}
    if not actual:
        return resultado
    _cargar_responsables_access(conn)
    vistos: dict[int, set[int]] = {tid: set() for tid in actual}
    for _ in range(max_saltos):
        if not actual:
            break
        eslabones = sorted(set(actual.values()))
        propios: dict[int, list[dict]] = {}
        # SQLite y ACE tienen límites distintos de parámetros por consulta.
        for i in range(0, len(eslabones), 500):
            lote = eslabones[i:i + 500]
            ph = ",".join("?" * len(lote))
            for r in conn.execute(f"""
                SELECT a.trabajo_id, a.operario_id, v.apellidoynombre AS operario_nombre
                FROM {tabla} a LEFT JOIN temp._v_responsables v ON v.codigoresponsable = a.operario_id
                WHERE a.trabajo_id IN ({ph})
            """, lote):
                propios.setdefault(r["trabajo_id"], []).append({
                    "operario_id": r["operario_id"], "operario_nombre": r["operario_nombre"],
                })

        faltantes = set(eslabones) - propios.keys()
        if tabla == "_trabajo_responsable_moldeo":
            # Access carga el responsable confirmado cuando la OT se funde.
            sql = """
                SELECT t.iditemtrabajo, t.origen, t.códigoresponsable1 AS operario_id,
                       r.apellidoynombreresponsable AS operario_nombre
                FROM Trabajos t LEFT JOIN Responsables r ON r.códigoresponsable = t.códigoresponsable1
                WHERE t.iditemtrabajo IN ({ids})
            """
        else:
            sql = "SELECT iditemtrabajo, origen FROM Trabajos WHERE iditemtrabajo IN ({ids})"
        siguientes = {}
        for r in _consultar_ids_access(sql, faltantes):
            tid = r["iditemtrabajo"]
            siguiente_operario = r.get("operario_id")
            if siguiente_operario is not None:
                propios[tid] = [{"operario_id": siguiente_operario, "operario_nombre": r["operario_nombre"]}]
            siguientes[tid] = r["origen"]

        nuevo_actual = {}
        for tid, eslabon in actual.items():
            if eslabon in propios:
                resultado[tid] = propios[eslabon]
                continue
            vistos[tid].add(eslabon)
            origen = siguientes.get(eslabon)
            if origen and origen not in vistos[tid]:
                nuevo_actual[tid] = origen
        actual = nuevo_actual
    return resultado


def _moldeo_asignacion_heredada_batch_access(
    conn: sqlite3.Connection, origenes: dict[int, Optional[int]], tabla: str = "_trabajo_operario_asignado",
) -> dict[int, dict]:
    return {tid: asignados[0] for tid, asignados in _moldeo_heredar_por_origen(conn, origenes, tabla).items()}


def _moldeo_heredar_responsables_si_corresponde(
    conn: sqlite3.Connection, origenes: dict[int, Optional[int]], tabla: str,
) -> None:
    pendientes = {tid: origen for tid, origen in origenes.items() if origen}
    if not pendientes:
        return
    for r in conn.execute(f"SELECT DISTINCT trabajo_id FROM {tabla}"):
        pendientes.pop(r["trabajo_id"], None)
    heredados = _moldeo_heredar_por_origen(conn, pendientes, tabla)
    ahora = datetime.now().isoformat()
    conn.executemany(
        f"INSERT OR IGNORE INTO {tabla} (trabajo_id, operario_id, asignado_en) VALUES (?,?,?)",
        ((tid, h["operario_id"], ahora) for tid, asignados in heredados.items() for h in asignados),
    )


def _moldeo_roster(conn: sqlite3.Connection, tabla: str, trabajo_id: int | None = None) -> list[dict]:
    _cargar_responsables_access(conn)
    columnas = "a.trabajo_id, " if trabajo_id is None else ""
    filtro = "WHERE a.trabajo_id = ?" if trabajo_id is not None else ""
    return [dict(r) for r in conn.execute(f"""
        SELECT {columnas}a.operario_id, v.apellidoynombre AS operario_nombre
        FROM {tabla} a LEFT JOIN temp._v_responsables v ON v.codigoresponsable = a.operario_id
        {filtro}
        ORDER BY a.trabajo_id, a.asignado_en
    """, (trabajo_id,) if trabajo_id is not None else ())]


def _moldeo_grupo_ot_actual(trabajo_id: int, cache: dict[int, dict | None], max_saltos: int = 20) -> tuple[int, str | None]:
    """Sigue la cadena de reemplazos y conserva la última OT que existe."""
    actual = trabajo_id
    estado = None
    vistos = set()
    for _ in range(max_saltos + 1):
        if actual not in cache:
            cache[actual] = _access_first("""
                SELECT estadotrabajo, reemplazogenerado FROM Trabajos WHERE iditemtrabajo = ?
            """, (actual,))
        row = cache[actual]
        if not row:
            break
        trabajo_id = actual
        estado = row["estadotrabajo"]
        vistos.add(actual)
        siguiente = row["reemplazogenerado"]
        if not siguiente or siguiente in vistos:
            break
        actual = siguiente
    return trabajo_id, estado


def _moldeo_validar_body(conn: sqlite3.Connection, body: dict) -> tuple:
    fecha = str(body.get("fecha") or "").strip()
    if not fecha:
        raise HTTPException(400, "fecha requerida (YYYY-MM-DD)")

    trabajo_id_raw = body.get("trabajo_id")
    pieza_id_raw = body.get("pieza_id")
    if trabajo_id_raw not in (None, "") and pieza_id_raw not in (None, ""):
        raise HTTPException(400, "elegí OT o pieza, no las dos")
    if trabajo_id_raw in (None, "") and pieza_id_raw in (None, ""):
        raise HTTPException(400, "falta OT o pieza")

    trabajo_id = pieza_id = None
    if trabajo_id_raw not in (None, ""):
        try:
            trabajo_id = int(trabajo_id_raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "OT inválida")
        if not _access_first("SELECT 1 FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,)):
            raise HTTPException(404, f"OT {trabajo_id} no encontrada")
    else:
        try:
            pieza_id = int(pieza_id_raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "pieza inválida")
        if not _access_first("SELECT 1 FROM NombreDePiezas WHERE id=?", (pieza_id,)):
            raise HTTPException(404, f"Pieza {pieza_id} no encontrada")

    try:
        operario_id = int(body.get("operario_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, "operario requerido")
    try:
        cantidad = int(body.get("cantidad_cajas") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "cantidad de cajas cerradas inválida")
    if cantidad < 0:
        raise HTTPException(400, "la cantidad de cajas cerradas no puede ser negativa")
    # cajas_sin_cerrar es su propia estadistica, paralela a cantidad_cajas --
    # nunca se suma a ella ni entra en kg/$/productividad (ver
    # /api/moldeo/productividad), solo sirve para justificar el dia de un
    # operario aunque no haya cerrado ninguna caja (ej. quedo haciendo noyos
    # porque otro operario falto). Por eso una carga es valida con cualquiera
    # de las dos en positivo, no hace falta que las dos lo esten.
    try:
        sin_cerrar = int(body.get("cajas_sin_cerrar") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "cantidad de cajas sin cerrar inválida")
    if sin_cerrar < 0:
        raise HTTPException(400, "la cantidad de cajas sin cerrar no puede ser negativa")
    # cantidad_noyos: tercera estadistica propia, igual criterio que
    # cajas_sin_cerrar -- no cuenta para kg/$/productividad de cajas (rol
    # distinto, responsable_noyos, no responsable de moldeo).
    try:
        noyos = int(body.get("cantidad_noyos") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "cantidad de noyos inválida")
    if noyos < 0:
        raise HTTPException(400, "la cantidad de noyos no puede ser negativa")
    # Cajas compartidas (grupo_id): la unidad de estas filas es piezas, no
    # cajas -- cantidad_cajas/sin_cerrar/noyos no aplican (quedan en 0/None)
    # y en cambio cantidad_piezas es obligatoria. Ver _cargar_datos_productividad, que
    # multiplica por una u otra columna segun haya grupo_id.
    grupo_id_raw = body.get("grupo_id")
    grupo_id = None
    cantidad_piezas = None
    if grupo_id_raw not in (None, ""):
        try:
            grupo_id = int(grupo_id_raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "grupo inválido")
        if not conn.execute("SELECT 1 FROM _moldeo_grupo WHERE id=? AND activo=1", (grupo_id,)).fetchone():
            raise HTTPException(404, f"Conjunto {grupo_id} no encontrado")
        try:
            cantidad_piezas = int(body.get("cantidad_piezas"))
        except (TypeError, ValueError):
            raise HTTPException(400, "cantidad de piezas requerida para un conjunto")
        if cantidad_piezas <= 0:
            raise HTTPException(400, "la cantidad de piezas del conjunto tiene que ser mayor a cero")
    elif cantidad == 0 and sin_cerrar == 0 and noyos == 0:
        raise HTTPException(400, "ingresá cajas cerradas, cajas sin cerrar o noyos")
    if not _responsable_existe(conn, operario_id):
        raise HTTPException(404, f"Operario {operario_id} no encontrado")
    # Nunca obligatoria -- es la unica trazabilidad de un pedido informal
    # (sin OT ni pedido real detras), pero forzarla rompería cargas viejas o
    # el modo "con OT", donde no hace falta ninguna aclaracion.
    nota_raw = body.get("nota")
    nota = str(nota_raw).strip()[:500] if nota_raw not in (None, "") else None
    return fecha, trabajo_id, pieza_id, operario_id, cantidad, sin_cerrar, noyos, nota, grupo_id, cantidad_piezas


@app.get("/api/produccion_moldeo/con_carga")
def get_produccion_moldeo_con_carga(user: dict = Depends(_get_auth_user)):
    """IDs de Trabajo con al menos una carga registrada, sin importar la
    fecha -- Cargar moldeo lo usa para decidir qué OT entran en el filtro por
    defecto (_moldeoOtsVisiblesPorCarga en el frontend) en vez de mirar solo
    el día que se está viendo: una OT en la que se sigue cargando producción
    día a día no tiene por qué desaparecer de la vista por defecto el día
    que todavía no se cargó nada. Una OT Fundida sigue oculta por el filtro
    aparte "Ver fundidas" (destildado por defecto) aunque tenga carga
    reciente -- eso es a propósito, no hace falta mirarla más una vez que
    salió de producción."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT trabajo_id FROM _produccion_moldeo WHERE trabajo_id IS NOT NULL"
        ).fetchall()
        return [r["trabajo_id"] for r in rows]
    finally:
        conn.close()


@app.get("/api/produccion_moldeo")
def get_produccion_moldeo(
    fecha:       Optional[str] = Query(None),
    trabajo_id:  Optional[int] = Query(None),
    operario_id: Optional[int] = Query(None),
    user: dict = Depends(_get_auth_user),
):
    conn = get_db()
    try:
        where, params = [], []
        if fecha:       where.append("m.fecha = ?");       params.append(fecha)
        if trabajo_id:  where.append("m.trabajo_id = ?");  params.append(trabajo_id)
        if operario_id: where.append("m.operario_id = ?"); params.append(operario_id)
        wsql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = _moldeo_rows_enriquecidas(conn, f"{wsql} ORDER BY m.id DESC", params)
        return [_moldeo_dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/produccion_moldeo")
async def post_produccion_moldeo(req: Request, user: dict = Depends(_get_auth_user)):
    body = await req.json()
    conn = get_db()
    try:
        fecha, trabajo_id, pieza_id, operario_id, cantidad, sin_cerrar, noyos, nota, grupo_id, cantidad_piezas = _moldeo_validar_body(conn, body)
        conjunto_datos = (
            json.dumps(_moldeo_conjunto_snapshot(conn, grupo_id, fecha), ensure_ascii=False)
            if grupo_id else None
        )
        conn.execute(
            "INSERT INTO _produccion_moldeo "
            "(fecha, trabajo_id, pieza_id, operario_id, cantidad_cajas, cajas_sin_cerrar, cantidad_noyos, nota, grupo_id, cantidad_piezas, conjunto_datos, creado_por_legajo, creado_en) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fecha, trabajo_id, pieza_id, operario_id, cantidad, sin_cerrar, noyos, nota, grupo_id, cantidad_piezas, conjunto_datos, user["legajo"], datetime.now().isoformat())
        )
        new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        row = _moldeo_row(conn, new_id)
        conn.commit()
        return row
    finally:
        conn.close()


@app.put("/api/produccion_moldeo/{entry_id}")
async def put_produccion_moldeo(entry_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    body = await req.json()
    conn = get_db()
    try:
        existente = conn.execute("SELECT id, conjunto_datos, grupo_id FROM _produccion_moldeo WHERE id=?", (entry_id,)).fetchone()
        if not existente:
            raise HTTPException(404, "Registro no encontrado")
        fecha, trabajo_id, pieza_id, operario_id, cantidad, sin_cerrar, noyos, nota, grupo_id, cantidad_piezas = _moldeo_validar_body(conn, body)
        # La foto del conjunto es fija: al corregir una carga de un dia
        # anterior se conserva la que ya tenia (armarla de nuevo con el
        # roster/OT de HOY falsearia lo que decia ese dia). Solo se rearma si
        # se corrige la del dia de hoy -- el conjunto pudo cambiar durante el
        # mismo dia -- o si la carga todavia no tenia foto.
        conjunto_datos = None
        if grupo_id:
            hoy = datetime.now().strftime("%Y-%m-%d")
            previo = existente["conjunto_datos"] if existente["grupo_id"] == grupo_id else None
            conjunto_datos = previo if (previo and fecha != hoy) else json.dumps(
                _moldeo_conjunto_snapshot(conn, grupo_id, fecha), ensure_ascii=False)
        conn.execute(
            "UPDATE _produccion_moldeo SET fecha=?, trabajo_id=?, pieza_id=?, operario_id=?, cantidad_cajas=?, cajas_sin_cerrar=?, cantidad_noyos=?, nota=?, grupo_id=?, cantidad_piezas=?, conjunto_datos=? WHERE id=?",
            (fecha, trabajo_id, pieza_id, operario_id, cantidad, sin_cerrar, noyos, nota, grupo_id, cantidad_piezas, conjunto_datos, entry_id)
        )
        row = _moldeo_row(conn, entry_id)
        conn.commit()
        return row
    finally:
        conn.close()


@app.delete("/api/produccion_moldeo/{entry_id}")
def delete_produccion_moldeo(entry_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _produccion_moldeo WHERE id=?", (entry_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# Cajas compartidas: un "conjunto" agrupa varias OT que comparten caja fisica
# (ver _seed_lookups, _moldeo_grupo/_moldeo_grupo_ot). El conjunto persiste
# como plantilla de un dia para el otro -- lo que cambia dia a dia es la
# carga en _produccion_moldeo (grupo_id + cantidad_piezas por miembro), no el
# conjunto en si.
def _moldeo_grupos(conn: sqlite3.Connection, ordenes: Iterable[dict] = ()) -> list[dict]:
    miembros_por_grupo: dict[int, list] = {}
    for m in conn.execute("""
        SELECT m.id, m.grupo_id, m.trabajo_id, g.creado_en
        FROM _moldeo_grupo_ot m JOIN _moldeo_grupo g ON g.id = m.grupo_id
        WHERE g.activo = 1
        ORDER BY g.id, m.id
    """):
        miembros_por_grupo.setdefault(m["grupo_id"], []).append(m)
    ids = {m["trabajo_id"] for miembros in miembros_por_grupo.values() for m in miembros}
    cache: dict[int, dict | None] = {r["iditemtrabajo"]: r for r in ordenes}
    faltantes = ids - cache.keys()
    cache.update(dict.fromkeys(faltantes))
    for r in _consultar_ids_access("""
        SELECT iditemtrabajo, estadotrabajo, reemplazogenerado
        FROM Trabajos WHERE iditemtrabajo IN ({ids})
    """, faltantes):
        cache[r["iditemtrabajo"]] = r
    result = []
    cambios = []
    for grupo_id, miembros in miembros_por_grupo.items():
        trabajo_ids = []
        for m in miembros:
            actual, estado = _moldeo_grupo_ot_actual(m["trabajo_id"], cache)
            if actual != m["trabajo_id"]:
                cambios.append((actual, m["id"], m["trabajo_id"]))
            if estado in ("P", "I", "O", "C"):
                trabajo_ids.append(actual)
        if trabajo_ids:
            result.append({"grupo_id": grupo_id, "trabajo_ids": trabajo_ids, "creado_en": miembros[0]["creado_en"]})
    if cambios:
        conn.executemany("UPDATE _moldeo_grupo_ot SET trabajo_id=? WHERE id=? AND trabajo_id=?", cambios)
        conn.commit()
    return result


@app.get("/api/moldeo/grupos")
def get_moldeo_grupos(user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        return _moldeo_grupos(conn)
    finally:
        conn.close()


@app.get("/api/moldeo/preparacion")
def get_moldeo_preparacion(fecha: date_cls, user: dict = Depends(_get_auth_user)):
    estados = ("I", "P", "O", "C", "F")
    ordenes = access_directo.ejecutar("""
        SELECT t.iditemtrabajo, t.estadotrabajo, t.fechaprevista, t.origen, t.reemplazogenerado,
               t.códigoresponsable1 AS responsable_confirmado_id,
               r.apellidoynombreresponsable AS responsable_confirmado,
               c.códigocliente AS cliente_id,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre,
               np.id AS pieza_id, np.nombrepieza, np.códigopiezapuestoporcliente AS codigo_pieza
        FROM (((((Trabajos t LEFT JOIN ItemDetallePedido i ON t.iditempedido = i.iditempedido)
            LEFT JOIN Pedidos p ON i.idpedido = p.idpedido)
            LEFT JOIN Clientes c ON p.códigocliente = c.códigocliente)
            LEFT JOIN NombreDePiezas np ON i.idpieza = np.id)
            LEFT JOIN Responsables r ON r.códigoresponsable = t.códigoresponsable1)
        WHERE t.estadotrabajo IN ('I','P','O','C','F')
        ORDER BY t.iditemtrabajo DESC
    """)
    por_estado = {estado: [] for estado in estados}
    for orden in ordenes:
        estado = orden["estadotrabajo"]
        if estado in por_estado and orden["cliente_id"] is not None and orden["pieza_id"] is not None:
            por_estado[estado].append(orden)
    # Mantiene las primeras 200 OT por estado, como el listado anterior.
    filas_ot = [r for estado in estados for r in por_estado[estado][:200]]
    origenes = {
        r["iditemtrabajo"]: r["origen"] for r in ordenes
        if r["estadotrabajo"] in estados[:-1] and r["origen"]
    }
    conn = get_db()
    try:
        _cargar_responsables_access(conn)
        operarios = [dict(r) for r in conn.execute(f"""
            SELECT r.codigoresponsable AS id, r.apellidoynombre AS nombre, COALESCE(pe.sector, r.codsector) AS sector
            FROM temp._v_responsables r LEFT JOIN _personal_ext pe ON pe.access_id = r.codigoresponsable
            WHERE {_PERSONAL_FILTRO_BASE} AND COALESCE(pe.sector, r.codsector) < 2
            ORDER BY r.apellidoynombre
        """)]
        for tabla in ("_trabajo_responsable_moldeo", "_trabajo_responsables_noyos"):
            _moldeo_heredar_responsables_si_corresponde(conn, origenes, tabla)
            conn.commit()
        _trabajo_oculto_purgar_cambiados(conn)
        cargas = _moldeo_rows_enriquecidas(conn, "WHERE m.fecha = ? ORDER BY m.id DESC", [fecha.isoformat()])
        return {
            "ordenes": filas_ot,
            "operarios": operarios,
            "ocultas": [r["trabajo_id"] for r in conn.execute("SELECT trabajo_id FROM _trabajo_oculto")],
            "ayudantes": _moldeo_roster(conn, "_trabajo_ayudante"),
            "responsables_moldeo": _moldeo_roster(conn, "_trabajo_responsable_moldeo"),
            "responsables_noyos": _moldeo_roster(conn, "_trabajo_responsables_noyos"),
            "grupos": _moldeo_grupos(conn, ordenes),
            "con_carga": [r["trabajo_id"] for r in conn.execute(
                "SELECT DISTINCT trabajo_id FROM _produccion_moldeo WHERE trabajo_id IS NOT NULL"
            )],
            "cargas": [_moldeo_dict(r) for r in cargas],
        }
    finally:
        conn.close()


@app.post("/api/moldeo/grupos")
async def post_moldeo_grupos(req: Request, user: dict = Depends(_get_auth_user)):
    body = await req.json()
    trabajo_ids_raw = body.get("trabajo_ids") or []
    try:
        trabajo_ids = sorted({int(t) for t in trabajo_ids_raw})
    except (TypeError, ValueError):
        raise HTTPException(400, "OT inválidas")
    if len(trabajo_ids) < 2:
        raise HTTPException(400, "un conjunto necesita al menos 2 OT")
    conn = get_db()
    try:
        existentes = {r["iditemtrabajo"] for r in _consultar_ids_access(
            "SELECT iditemtrabajo FROM Trabajos WHERE iditemtrabajo IN ({ids})", trabajo_ids,
        )}
        if faltantes := set(trabajo_ids) - existentes:
            raise HTTPException(404, f"OT {min(faltantes)} no encontrada")
        ahora = datetime.now().isoformat()
        conn.execute(
            "INSERT INTO _moldeo_grupo (creado_por_legajo, creado_en, activo) VALUES (?,?,1)",
            (user["legajo"], ahora)
        )
        grupo_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        for tid in trabajo_ids:
            conn.execute(
                "INSERT INTO _moldeo_grupo_ot (grupo_id, trabajo_id) VALUES (?,?)", (grupo_id, tid)
            )
        conn.commit()
        return {"grupo_id": grupo_id, "trabajo_ids": trabajo_ids}
    finally:
        conn.close()


# Modifica qué OT forman un conjunto ya activo, sin romperlo y recrearlo --
# eso le haría perder su identidad (id nuevo, y las cargas ya guardadas con
# el grupo_id viejo quedarían "huérfanas" de un conjunto que ya no existe,
# aunque su conjunto_datos siga intacto como historial). Sincroniza
# _moldeo_grupo_ot contra el set nuevo (agrega lo que falta, borra lo que ya
# no corresponde) en vez de vaciar y reinsertar todo -- mismo criterio que el
# resto de la app para relaciones N a N (ver _moldeo_grupo_ot arriba).
# Las cargas ya guardadas (_produccion_moldeo.grupo_id/conjunto_datos) no se
# tocan: una OT que se saca del conjunto sigue teniendo su historial con ese
# grupo_id, tal como "Romper conjunto" ya respeta.
@app.put("/api/moldeo/grupos/{grupo_id}")
async def put_moldeo_grupo(grupo_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    body = await req.json()
    trabajo_ids_raw = body.get("trabajo_ids") or []
    try:
        trabajo_ids = sorted({int(t) for t in trabajo_ids_raw})
    except (TypeError, ValueError):
        raise HTTPException(400, "OT inválidas")
    if len(trabajo_ids) < 2:
        raise HTTPException(400, "un conjunto necesita al menos 2 OT")
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM _moldeo_grupo WHERE id=? AND activo=1", (grupo_id,)).fetchone():
            raise HTTPException(404, f"Conjunto {grupo_id} no encontrado")
        existentes = {r["iditemtrabajo"] for r in _consultar_ids_access(
            "SELECT iditemtrabajo FROM Trabajos WHERE iditemtrabajo IN ({ids})", trabajo_ids,
        )}
        if faltantes := set(trabajo_ids) - existentes:
            raise HTTPException(404, f"OT {min(faltantes)} no encontrada")
        actuales = {r["trabajo_id"] for r in conn.execute(
            "SELECT trabajo_id FROM _moldeo_grupo_ot WHERE grupo_id=?", (grupo_id,)
        ).fetchall()}
        nuevos = set(trabajo_ids)
        for tid in actuales - nuevos:
            conn.execute("DELETE FROM _moldeo_grupo_ot WHERE grupo_id=? AND trabajo_id=?", (grupo_id, tid))
        for tid in nuevos - actuales:
            conn.execute("INSERT INTO _moldeo_grupo_ot (grupo_id, trabajo_id) VALUES (?,?)", (grupo_id, tid))
        conn.commit()
        return {"grupo_id": grupo_id, "trabajo_ids": trabajo_ids}
    finally:
        conn.close()


# Romper un conjunto: baja logica (activo=0), nunca DELETE de la fila --
# las cargas ya guardadas en _produccion_moldeo con este grupo_id quedan
# intactas como historial (su kg ya se sumo a productividad y no tiene
# sentido que un dato del pasado cambie), simplemente dejan de poder sumarse
# cargas NUEVAS contra el (_moldeo_validar_body exige activo=1). Las OT
# vuelven a verse como filas independientes en cuanto se refresca /api/moldeo/grupos.
@app.delete("/api/moldeo/grupos/{grupo_id}")
def delete_moldeo_grupo(grupo_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM _moldeo_grupo WHERE id=? AND activo=1", (grupo_id,)).fetchone():
            raise HTTPException(404, f"Conjunto {grupo_id} no encontrado")
        conn.execute("UPDATE _moldeo_grupo SET activo=0 WHERE id=?", (grupo_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.put("/api/trabajos/{trabajo_id}/asignar_operario")
async def put_trabajo_asignar_operario(trabajo_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    """Superado por /api/trabajos/{id}/responsables_moldeo (N a N -- una caja
    puede tener mas de un responsable de moldeo). Cargar moldeo ya no llama a
    este endpoint ni lee _trabajo_operario_asignado, que queda sin escribirse
    desde el frontend pero no se borra: no vale la pena el riesgo de tocar una
    tabla en produccion por una que ya no se usa. Se deja funcionando por si
    algo externo todavia la llama."""
    body = await req.json()
    conn = get_db()
    try:
        t = _access_first("SELECT estadotrabajo FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
        if not t:
            raise HTTPException(404, f"OT {trabajo_id} no encontrada")
        if (t["estadotrabajo"] or "").upper() not in ("P", "I"):
            raise HTTPException(400, "Solo se puede asignar operario a una OT en estado Inicial o Programado")

        operario_raw = body.get("operario_id")
        if operario_raw in (None, ""):
            conn.execute("DELETE FROM _trabajo_operario_asignado WHERE trabajo_id=?", (trabajo_id,))
            conn.commit()
            return {"ok": True, "operario_id": None}

        try:
            operario_id = int(operario_raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "operario inválido")
        if not _responsable_existe(conn, operario_id):
            raise HTTPException(404, f"Operario {operario_id} no encontrado")

        conn.execute(
            "INSERT INTO _trabajo_operario_asignado (trabajo_id, operario_id, asignado_en) VALUES (?,?,?) "
            "ON CONFLICT(trabajo_id) DO UPDATE SET operario_id=excluded.operario_id, asignado_en=excluded.asignado_en",
            (trabajo_id, operario_id, datetime.now().isoformat())
        )
        conn.commit()
        return {"ok": True, "operario_id": operario_id}
    finally:
        conn.close()


@app.put("/api/trabajos/{trabajo_id}/asignar_responsable_noyos")
async def put_trabajo_asignar_responsable_noyos(trabajo_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    """Superado por /api/trabajos/{id}/responsables_noyos (N a N -- mismo
    sistema que responsable de moldeo). Cargar moldeo ya no llama a este
    endpoint ni lee _trabajo_responsable_noyos, que queda sin escribirse
    desde el frontend pero no se borra. Se deja funcionando por si algo
    externo todavia la llama."""
    body = await req.json()
    conn = get_db()
    try:
        t = _access_first("SELECT estadotrabajo FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
        if not t:
            raise HTTPException(404, f"OT {trabajo_id} no encontrada")
        if (t["estadotrabajo"] or "").upper() not in ("P", "I"):
            raise HTTPException(400, "Solo se puede asignar responsable de noyos a una OT en estado Inicial o Programado")

        operario_raw = body.get("operario_id")
        if operario_raw in (None, ""):
            conn.execute("DELETE FROM _trabajo_responsable_noyos WHERE trabajo_id=?", (trabajo_id,))
            conn.commit()
            return {"ok": True, "operario_id": None}

        try:
            operario_id = int(operario_raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "operario inválido")
        if not _responsable_existe(conn, operario_id):
            raise HTTPException(404, f"Operario {operario_id} no encontrado")

        conn.execute(
            "INSERT INTO _trabajo_responsable_noyos (trabajo_id, operario_id, asignado_en) VALUES (?,?,?) "
            "ON CONFLICT(trabajo_id) DO UPDATE SET operario_id=excluded.operario_id, asignado_en=excluded.asignado_en",
            (trabajo_id, operario_id, datetime.now().isoformat())
        )
        conn.commit()
        return {"ok": True, "operario_id": operario_id}
    finally:
        conn.close()


@app.get("/api/trabajos/{trabajo_id}/ayudantes")
def get_trabajo_ayudantes(trabajo_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        return _moldeo_roster(conn, "_trabajo_ayudante", trabajo_id)
    finally:
        conn.close()


@app.post("/api/trabajos/{trabajo_id}/ayudantes")
async def post_trabajo_ayudante(trabajo_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    """Agrega un ayudante a la OT -- fijo por OT como responsable de moldeo/
    noyos, pero N a N (puede haber varios). No reemplaza, solo suma; para
    sacar uno ver DELETE .../ayudantes/{operario_id}."""
    body = await req.json()
    conn = get_db()
    try:
        t = _access_first("SELECT estadotrabajo FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
        if not t:
            raise HTTPException(404, f"OT {trabajo_id} no encontrada")
        # Mismo criterio que responsables_moldeo/responsables_noyos: 'O'
        # (Impreso) y 'C' (Confirmado) son los reemplazos para moldear,
        # activos en Cargar moldeo.
        if (t["estadotrabajo"] or "").upper() not in ("P", "I", "O", "C"):
            raise HTTPException(400, "Solo se pueden agregar ayudantes a una OT en estado Inicial, Programado, Impreso o Confirmado")

        try:
            operario_id = int(body.get("operario_id"))
        except (TypeError, ValueError):
            raise HTTPException(400, "operario inválido")
        if not _responsable_existe(conn, operario_id):
            raise HTTPException(404, f"Operario {operario_id} no encontrado")

        conn.execute(
            "INSERT OR IGNORE INTO _trabajo_ayudante (trabajo_id, operario_id, asignado_en) VALUES (?,?,?)",
            (trabajo_id, operario_id, datetime.now().isoformat())
        )
        rows = _moldeo_roster(conn, "_trabajo_ayudante", trabajo_id)
        conn.commit()
        return rows
    finally:
        conn.close()


@app.delete("/api/trabajos/{trabajo_id}/ayudantes/{operario_id}")
def delete_trabajo_ayudante(trabajo_id: int, operario_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM _trabajo_ayudante WHERE trabajo_id=? AND operario_id=?",
            (trabajo_id, operario_id)
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/moldeo/ayudantes")
def get_moldeo_ayudantes(user: dict = Depends(_get_auth_user)):
    """Todos los ayudantes de todas las OT activas, sin filtrar -- igual patron
    que /api/trabajos_ocultos: se trae entero una vez y Cargar moldeo arma su
    propio {trabajo_id: [ayudantes]} en el cliente."""
    conn = get_db()
    try:
        return _moldeo_roster(conn, "_trabajo_ayudante")
    finally:
        conn.close()


# ── Responsables de moldeo (N a N) ──────────────────────────────────────────────
# Mismo mecanismo exacto que ayudante (arriba) -- N a N, mismo patron de
# endpoints -- pero a diferencia de ayudante, estos SI cuentan para
# productividad: cada responsable de moldeo carga su propia cantidad de cajas
# ese dia (ver _cargar_datos_productividad / get_moldeo_productividad, que ya agrupan por
# operario_id sin asumir una sola fila por OT). A diferencia de ayudante,
# ESTE rol si hereda por cadena de origen (ver _moldeo_heredar_responsables_
# si_corresponde) -- una OT reemplazo arranca con los mismos responsables que
# la OT que reemplaza, materializados como filas reales la primera vez que se
# lee (agregar/quitar funciona igual que si se hubieran elegido a mano).

@app.get("/api/trabajos/{trabajo_id}/responsables_moldeo")
def get_trabajo_responsables_moldeo(trabajo_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        t = _access_first("SELECT origen FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
        if t:
            _moldeo_heredar_responsables_si_corresponde(conn, {trabajo_id: t["origen"]}, "_trabajo_responsable_moldeo")
            conn.commit()
        return _moldeo_roster(conn, "_trabajo_responsable_moldeo", trabajo_id)
    finally:
        conn.close()


@app.post("/api/trabajos/{trabajo_id}/responsables_moldeo")
async def post_trabajo_responsable_moldeo(trabajo_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    """Agrega un responsable de moldeo a la OT -- no reemplaza, solo suma; para
    sacar uno ver DELETE .../responsables_moldeo/{operario_id}. Hereda primero
    (si corresponde) para no pisar con un alta explícita lo que la OT ya
    tendría heredado de su cadena de origen."""
    body = await req.json()
    conn = get_db()
    try:
        t = _access_first("SELECT estadotrabajo, origen FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
        if not t:
            raise HTTPException(404, f"OT {trabajo_id} no encontrada")
        # 'O' (Impreso) y 'C' (Confirmado) se suman a Inicial/Programado: son
        # los reemplazos para moldear que Access genera naciendo directo en
        # 'O' o en 'C' (nunca pasan por 'I'), y Cargar moldeo ya los muestra --
        # sin esto, "Guardar" fallaba porque no se les podía asignar
        # responsable.
        if (t["estadotrabajo"] or "").upper() not in ("P", "I", "O", "C"):
            raise HTTPException(400, "Solo se pueden agregar responsables de moldeo a una OT en estado Inicial, Programado, Impreso o Confirmado")

        try:
            operario_id = int(body.get("operario_id"))
        except (TypeError, ValueError):
            raise HTTPException(400, "operario inválido")
        if not _responsable_existe(conn, operario_id):
            raise HTTPException(404, f"Operario {operario_id} no encontrado")

        _moldeo_heredar_responsables_si_corresponde(conn, {trabajo_id: t["origen"]}, "_trabajo_responsable_moldeo")
        conn.execute(
            "INSERT OR IGNORE INTO _trabajo_responsable_moldeo (trabajo_id, operario_id, asignado_en) VALUES (?,?,?)",
            (trabajo_id, operario_id, datetime.now().isoformat())
        )
        rows = _moldeo_roster(conn, "_trabajo_responsable_moldeo", trabajo_id)
        conn.commit()
        return rows
    finally:
        conn.close()


@app.delete("/api/trabajos/{trabajo_id}/responsables_moldeo/{operario_id}")
def delete_trabajo_responsable_moldeo(trabajo_id: int, operario_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM _trabajo_responsable_moldeo WHERE trabajo_id=? AND operario_id=?",
            (trabajo_id, operario_id)
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/moldeo/responsables_moldeo")
def get_moldeo_responsables_moldeo(user: dict = Depends(_get_auth_user)):
    """Todos los responsables de moldeo de todas las OT activas, sin filtrar --
    mismo patron que /api/moldeo/ayudantes. De paso materializa la herencia
    por cadena de origen pendiente de cualquier OT activa que todavia no
    tenga responsables propios -- es el punto de entrada que usa Cargar
    moldeo al abrir, asi que corre en cada apertura de la pantalla."""
    conn = get_db()
    try:
        activas = access_directo.ejecutar(
            "SELECT iditemtrabajo, origen FROM Trabajos WHERE estadotrabajo IN ('P','I','O','C') AND origen IS NOT NULL"
        )
        _moldeo_heredar_responsables_si_corresponde(
            conn, {t["iditemtrabajo"]: t["origen"] for t in activas}, "_trabajo_responsable_moldeo",
        )
        conn.commit()
        return _moldeo_roster(conn, "_trabajo_responsable_moldeo")
    finally:
        conn.close()


# ── Responsables de noyos de una OT (N a N -- ver _trabajo_responsables_noyos) ──
# Mismo sistema exacto que responsables de moldeo (arriba): de "un solo
# asignado por OT" (_trabajo_responsable_noyos, tabla vieja de PK simple,
# queda sin usar desde el frontend pero no se borra) a un conjunto, con
# herencia por cadena de origen materializada la primera vez que se lee. La
# diferencia de nombre con la tabla vieja (responsableS_noyos, plural) es
# justamente para no pisarla -- convive con la vieja en vez de migrarla in
# place, mismo criterio que _trabajo_operario_asignado -> _trabajo_
# responsable_moldeo.

@app.get("/api/trabajos/{trabajo_id}/responsables_noyos")
def get_trabajo_responsables_noyos(trabajo_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        t = _access_first("SELECT origen FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
        if t:
            _moldeo_heredar_responsables_si_corresponde(conn, {trabajo_id: t["origen"]}, "_trabajo_responsables_noyos")
            conn.commit()
        return _moldeo_roster(conn, "_trabajo_responsables_noyos", trabajo_id)
    finally:
        conn.close()


@app.post("/api/trabajos/{trabajo_id}/responsables_noyos")
async def post_trabajo_responsable_noyos(trabajo_id: int, req: Request, user: dict = Depends(_get_auth_user)):
    """Agrega un responsable de noyos a la OT -- no reemplaza, solo suma; para
    sacar uno ver DELETE .../responsables_noyos/{operario_id}. Hereda primero
    (si corresponde) para no pisar con un alta explícita lo que la OT ya
    tendría heredado de su cadena de origen."""
    body = await req.json()
    conn = get_db()
    try:
        t = _access_first("SELECT estadotrabajo, origen FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
        if not t:
            raise HTTPException(404, f"OT {trabajo_id} no encontrada")
        # Mismo criterio que responsables_moldeo arriba: 'O' y 'C' son los
        # reemplazos para moldear, activos igual que Inicial/Programado.
        if (t["estadotrabajo"] or "").upper() not in ("P", "I", "O", "C"):
            raise HTTPException(400, "Solo se pueden agregar responsables de noyos a una OT en estado Inicial, Programado, Impreso o Confirmado")

        try:
            operario_id = int(body.get("operario_id"))
        except (TypeError, ValueError):
            raise HTTPException(400, "operario inválido")
        if not _responsable_existe(conn, operario_id):
            raise HTTPException(404, f"Operario {operario_id} no encontrado")

        _moldeo_heredar_responsables_si_corresponde(conn, {trabajo_id: t["origen"]}, "_trabajo_responsables_noyos")
        conn.execute(
            "INSERT OR IGNORE INTO _trabajo_responsables_noyos (trabajo_id, operario_id, asignado_en) VALUES (?,?,?)",
            (trabajo_id, operario_id, datetime.now().isoformat())
        )
        rows = _moldeo_roster(conn, "_trabajo_responsables_noyos", trabajo_id)
        conn.commit()
        return rows
    finally:
        conn.close()


@app.delete("/api/trabajos/{trabajo_id}/responsables_noyos/{operario_id}")
def delete_trabajo_responsable_noyos(trabajo_id: int, operario_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM _trabajo_responsables_noyos WHERE trabajo_id=? AND operario_id=?",
            (trabajo_id, operario_id)
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/moldeo/responsables_noyos")
def get_moldeo_responsables_noyos(user: dict = Depends(_get_auth_user)):
    """Todos los responsables de noyos de todas las OT activas, sin filtrar --
    mismo patron que /api/moldeo/responsables_moldeo (incluye la herencia)."""
    conn = get_db()
    try:
        activas = access_directo.ejecutar(
            "SELECT iditemtrabajo, origen FROM Trabajos WHERE estadotrabajo IN ('P','I','O','C') AND origen IS NOT NULL"
        )
        _moldeo_heredar_responsables_si_corresponde(
            conn, {t["iditemtrabajo"]: t["origen"] for t in activas}, "_trabajo_responsables_noyos",
        )
        conn.commit()
        return _moldeo_roster(conn, "_trabajo_responsables_noyos")
    finally:
        conn.close()


# ── Producción y productividad de moldeo ────────────────────────────────────────
# "Productividad" = cajas moldeadas / horas trabajadas (HorasPorFecha, el mismo
# dato que ya usa el resto de la app para productividad en kg/hora). Se cruza
# por PERIODO (mes/semana/año), no por fecha exacta: HorasPorFecha no tiene una
# fila por cada día calendario -- sus fechas vienen espaciadas irregularmente
# (cada 2 a 5 días en los datos reales) -- así que cruzar día contra día casi
# nunca encuentra nada aunque la persona sí haya trabajado ese período. El
# resto de la app (get_personal) ya suma esta tabla por rango/mes, nunca por
# día exacto, así que esto sigue el mismo criterio.

_MOLDEO_HORAS_JORNADA = 8.5
_MOLDEO_TAREAS_CAJA = ("cajas_cerradas", "cajas_sin_cerrar")


def _moldeo_grupo_tarea(tarea: str) -> str:
    return "cajas" if tarea in _MOLDEO_TAREAS_CAJA else tarea


@dataclass
class _MoldeoEstimacion:
    horas_por_tarea: Counter = field(default_factory=Counter)
    cantidad_por_tarea: Counter = field(default_factory=Counter)
    dias_carga: set[str] = field(default_factory=set)
    dias_historial_cajas: set[str] = field(default_factory=set)

    def acumular(self, otra: "_MoldeoEstimacion") -> None:
        self.horas_por_tarea.update(otra.horas_por_tarea)
        self.cantidad_por_tarea.update(otra.cantidad_por_tarea)
        self.dias_carga.update(otra.dias_carga)
        self.dias_historial_cajas.update(otra.dias_historial_cajas)


def _moldeo_ajustar_ritmos(jornadas: list[tuple[str, Counter]]) -> tuple[dict, dict, dict]:
    """Ajusta tiempos positivos por perfil a partir de las cantidades de cada jornada."""
    referencias = defaultdict(list)
    dias = defaultdict(set)
    for dia, cantidades in jornadas:
        por_grupo = Counter()
        tareas = set()
        for perfil, cantidad in cantidades.items():
            tarea = perfil[0]
            tareas.add(tarea)
            por_grupo[_moldeo_grupo_tarea(tarea)] += cantidad
            dias[perfil].add(dia)
        for tarea in tareas:
            cantidad = por_grupo[_moldeo_grupo_tarea(tarea)]
            referencias[tarea].append(1 / (len(por_grupo) * cantidad))

    base = {tipo: median(valores) for tipo, valores in referencias.items()}
    observaciones = defaultdict(list)
    residuos = []
    for _, cantidades in jornadas:
        pesos = {perfil: cantidad * base[perfil[0]] for perfil, cantidad in cantidades.items()}
        total = sum(pesos.values())
        indice = len(residuos)
        residuos.append(1 - total)
        peso_dia = 1 / max(1, total)
        for perfil, peso in pesos.items():
            if len(dias[perfil]) >= 2:
                observaciones[perfil].append((indice, peso, peso_dia))

    # Mínimos cuadrados por coordenadas. Se ajusta un multiplicador sobre el
    # tiempo típico de cada tarea. La penalización evita asignar ritmos extremos
    # con poca información o separar perfiles que siempre aparecen en igual proporción.
    factores = dict.fromkeys(observaciones, 1.0)
    penalizaciones = {
        perfil: (0.025 + 0.10 / len(dias[perfil])) * sum(x * peso for _, x, peso in valores)
        for perfil, valores in observaciones.items()
    }
    denominadores = {
        perfil: penalizaciones[perfil] + sum(x * x * peso for _, x, peso in valores)
        for perfil, valores in observaciones.items()
    }
    for _ in range(300):
        mayor_cambio = 0.0
        for perfil, valores in observaciones.items():
            anterior = factores[perfil]
            ajuste = (sum(residuos[i] * x * peso for i, x, peso in valores)
                      - penalizaciones[perfil] * (anterior - 1)) / denominadores[perfil]
            cambio = max(0.05, anterior + ajuste) - anterior
            factores[perfil] += cambio
            mayor_cambio = max(mayor_cambio, abs(cambio))
            for i, x, _ in valores:
                residuos[i] -= x * cambio
        if mayor_cambio < 0.0001:
            break
    ritmos = {perfil: base[perfil[0]] * factor for perfil, factor in factores.items()}
    return ritmos, base, dias


def _moldeo_preparar_jornadas(
    conn: sqlite3.Connection, filtro: str | None = None, params: Sequence = (), periodo: str = "date(m.fecha)",
    incluir_proporciones: bool = False,
) -> tuple[list[tuple[str, Counter]], dict, dict]:
    jornadas = defaultdict(list)
    for fila in conn.execute(f"""
        SELECT date(m.fecha) AS dia, {periodo} AS periodo, m.operario_id, m.trabajo_id,
               m.pieza_id, m.cantidad_cajas, m.cajas_sin_cerrar, m.cantidad_noyos, m.cantidad_piezas, m.grupo_id,
               CASE WHEN ({filtro or '0'}) THEN 1 ELSE 0 END AS incluir,
               CASE WHEN json_valid(m.conjunto_datos)
                    THEN json_extract(m.conjunto_datos, '$.ots[0].trabajo_id') END AS ot_ancla
        FROM _produccion_moldeo m
        WHERE date(m.fecha) IS NOT NULL
        ORDER BY dia, m.operario_id, m.id
    """, params):
        jornadas[(fila["dia"], fila["periodo"], fila["operario_id"])].append(fila)

    if filtro is not None and not any(filas[0]["incluir"] for filas in jornadas.values()):
        return [], {}, {}

    trabajos = {
        r["iditemtrabajo"]: r for r in _consultar_ids_access("""
            SELECT t.iditemtrabajo, t.estadotrabajo, i.idpieza AS pieza_id
            FROM Trabajos t INNER JOIN ItemDetallePedido i ON i.iditempedido = t.iditempedido
            WHERE t.iditemtrabajo IN ({ids}) AND i.idpieza IS NOT NULL
        """, {r["trabajo_id"] for filas in jornadas.values() for r in filas if r["trabajo_id"] is not None})
    }

    def identificar_pieza(destino):
        trabajo_id, pieza_id = destino
        id_pieza = trabajos.get(trabajo_id, {}).get("pieza_id", pieza_id)
        return ("pieza", id_pieza) if id_pieza is not None else ("ot", trabajo_id)

    historial = []
    seleccionadas = {}
    hoy = date_cls.today().isoformat()
    for clave, filas in jornadas.items():
        # La primera OT de la foto histórica es el ancla donde se cargaron las cajas.
        cajas_con_ot = {
            r["trabajo_id"] for r in filas
            if r["trabajo_id"] and ((r["cantidad_cajas"] or 0) + (r["cajas_sin_cerrar"] or 0)) > 0
        }
        piezas_por_ancla = defaultdict(Counter)
        for r in filas:
            if r["ot_ancla"] in cajas_con_ot and (r["cantidad_piezas"] or 0) > 0:
                piezas_por_ancla[r["ot_ancla"]][(r["trabajo_id"], r["pieza_id"])] += r["cantidad_piezas"]

        operaciones = []
        cantidades = Counter()
        totales_por_grupo = Counter()
        for r in filas:
            destino = (r["trabajo_id"], r["pieza_id"])
            pieza = identificar_pieza(destino)
            cerradas = r["cantidad_cajas"] or 0
            sin_cerrar = r["cajas_sin_cerrar"] or 0
            if cerradas > 0 or sin_cerrar > 0:
                reparto = piezas_por_ancla.get(r["trabajo_id"])
                molde = ("conjunto", tuple(sorted(identificar_pieza(d) for d in reparto))) if reparto else pieza
                for tarea, cantidad in zip(_MOLDEO_TAREAS_CAJA, (cerradas, sin_cerrar)):
                    if cantidad > 0:
                        operaciones.append(((tarea, molde), cantidad, reparto or {destino: 1}))
            if (r["cantidad_noyos"] or 0) > 0:
                operaciones.append((("noyos", pieza), r["cantidad_noyos"], {destino: 1}))
            if (r["cantidad_piezas"] or 0) > 0 and r["ot_ancla"] not in cajas_con_ot:
                operaciones.append((("piezas", pieza), r["cantidad_piezas"], {destino: 1}))

        for perfil, cantidad, _ in operaciones:
            cantidades[perfil] += cantidad
            totales_por_grupo[_moldeo_grupo_tarea(perfil[0])] += cantidad
        if not cantidades:
            continue
        # La jornada actual puede estar cargada a medias. Se estima con el
        # historial, y sus cantidades entran al ajuste al día siguiente.
        if clave[0] < hoy:
            historial.append((clave[0], cantidades))
        if filas[0]["incluir"]:
            seleccionadas[clave] = (operaciones, totales_por_grupo)

    proporciones = _moldeo_proporciones_noyos(jornadas, trabajos, hoy) if incluir_proporciones else {}
    return historial, seleccionadas, proporciones


def _moldeo_proporciones_noyos(jornadas: dict, trabajos: dict, hoy: str) -> dict:
    """Relaciona cajas y noyos registrados en la misma OT cumplida y sin conjuntos."""
    cumplidas = {ot for ot, trabajo in trabajos.items()
                 if (trabajo["estadotrabajo"] or "").strip().upper() in ("K", "D")}
    compartidas = {ot for filas in jornadas.values() for fila in filas if fila["ot_ancla"] is not None or fila["grupo_id"] is not None
                   for ot in (fila["ot_ancla"], fila["trabajo_id"])}
    por_ot = defaultdict(Counter)
    for (dia, _, _), filas in jornadas.items():
        if dia >= hoy:
            continue
        for fila in filas:
            ot = fila["trabajo_id"]
            if ot in cumplidas and ot not in compartidas:
                por_ot[ot]["cajas"] += fila["cantidad_cajas"] or 0
                por_ot[ot]["noyos"] += fila["cantidad_noyos"] or 0
    por_pieza = defaultdict(list)
    for ot, cantidades in por_ot.items():
        if cantidades["cajas"] > 0 and cantidades["noyos"] > 0:
            por_pieza[trabajos[ot]["pieza_id"]].append(cantidades["noyos"] / cantidades["cajas"])
    return {pieza: (median(valores), len(valores)) for pieza, valores in por_pieza.items()}


def _moldeo_tiempos_por_pieza(conn: sqlite3.Connection) -> dict[int, dict]:
    historial, _, proporciones = _moldeo_preparar_jornadas(conn, incluir_proporciones=True)
    ritmos, _, dias = _moldeo_ajustar_ritmos(historial)
    minutos_jornada = _MOLDEO_HORAS_JORNADA * 60
    por_pieza = {}
    ids = {pieza_id for tarea, (clase, pieza_id) in dias if clase == "pieza" and tarea in ("cajas_cerradas", "noyos")}
    for pieza_id in ids:
        pieza = ("pieza", pieza_id)
        caja = ritmos.get(("cajas_cerradas", pieza))
        noyo = ritmos.get(("noyos", pieza))
        noyos_por_caja, ots = proporciones.get(pieza_id, (None, 0))
        por_pieza[pieza_id] = {
            "minutos_caja": round(caja * minutos_jornada, 2) if caja is not None else None,
            "dias_caja": len(dias.get(("cajas_cerradas", pieza), ())),
            "minutos_noyo": round(noyo * minutos_jornada, 2) if noyo is not None else None,
            "dias_noyo": len(dias.get(("noyos", pieza), ())),
            "noyos_por_caja": round(noyos_por_caja, 2) if noyos_por_caja is not None else None,
            "ots_con_noyos": ots,
            "minutos_caja_con_noyos": round((caja + noyo * noyos_por_caja) * minutos_jornada, 2)
            if caja is not None and noyo is not None and noyos_por_caja is not None else None,
        }
    return por_pieza


def _moldeo_estimacion_por_destino(
    conn: sqlite3.Connection, filtro: str, params: Sequence, periodo: str = "date(m.fecha)",
    detalle_ot: int | None = None,
) -> tuple[dict[tuple, _MoldeoEstimacion], list[dict]]:
    """Reparte jornadas completas usando los ritmos obtenidos del historial común."""
    historial, seleccionadas, _ = _moldeo_preparar_jornadas(conn, filtro, params, periodo)
    estimaciones = defaultdict(_MoldeoEstimacion)
    calculo = []
    if not seleccionadas:
        return estimaciones, calculo
    ritmos, base, dias_historial = _moldeo_ajustar_ritmos(historial)
    minutos_jornada = _MOLDEO_HORAS_JORNADA * 60
    for (dia, etiqueta, operario_id), (operaciones, totales_por_grupo) in seleccionadas.items():
        hay_historial = any(perfil in ritmos for perfil, *_ in operaciones)
        tasas = []
        for perfil, cantidad, _ in operaciones:
            tarea = perfil[0]
            grupo = _moldeo_grupo_tarea(tarea)
            reparto_simple = 1 / (len(totales_por_grupo) * totales_por_grupo[grupo])
            if perfil in ritmos:
                ritmo, fuente = ritmos[perfil], "historial"
            elif hay_historial and tarea in base:
                ritmo, fuente = base[tarea], "referencia_tarea"
            else:
                ritmo, fuente = reparto_simple, "cantidades"
            tasas.append((ritmo, fuente, cantidad * ritmo))

        peso_total = sum(peso for _, _, peso in tasas)
        horas_por_peso = _MOLDEO_HORAS_JORNADA / peso_total
        trazar = detalle_ot is not None and any(
            ot == detalle_ot for _, _, reparto in operaciones for ot, _ in reparto
        )
        detalle_cargas = []
        for (perfil, unidades, reparto), (ritmo, fuente, peso) in zip(operaciones, tasas):
            tarea = perfil[0]
            total_piezas = sum(reparto.values())
            for destino, cantidad in reparto.items():
                estimacion = estimaciones[(etiqueta, operario_id, *destino)]
                fraccion = cantidad / total_piezas
                horas = peso * horas_por_peso * fraccion
                atribuidas = unidades * fraccion
                estimacion.horas_por_tarea[tarea] += horas
                estimacion.cantidad_por_tarea[tarea] += atribuidas
                estimacion.dias_carga.add(dia)
                if tarea in _MOLDEO_TAREAS_CAJA:
                    estimacion.dias_historial_cajas.update(dias_historial.get(perfil, ()))
                if trazar:
                    detalle_cargas.append({
                        "trabajo_id": destino[0], "pieza_id": destino[1], "tarea": tarea,
                        "cantidad": unidades, "cantidad_atribuida": atribuidas,
                        "piezas_atribuidas": cantidad if fraccion < 1 else None,
                        "piezas_conjunto": total_piezas if fraccion < 1 else None,
                        "minutos_referencia_unidad": ritmo * minutos_jornada,
                        "minutos_referencia": peso * fraccion * minutos_jornada,
                        "fuente": fuente, "dias_historial": len(dias_historial.get(perfil, ())),
                        "horas": horas,
                    })
        if trazar:
            calculo.append({"fecha": dia, "operario_id": operario_id,
                            "minutos_referencia_total": peso_total * minutos_jornada,
                            "cargas": detalle_cargas})
    return estimaciones, calculo


def _moldeo_resumir_estimacion(estimacion: _MoldeoEstimacion) -> dict:
    horas = sum(estimacion.horas_por_tarea.values())
    horas_cajas = sum(estimacion.horas_por_tarea[tarea] for tarea in _MOLDEO_TAREAS_CAJA)
    cerradas = estimacion.cantidad_por_tarea["cajas_cerradas"]
    return {
        "horas": round(horas, 2),
        "jornadas": round(horas / _MOLDEO_HORAS_JORNADA, 2),
        "horas_cajas": round(horas_cajas, 2),
        "cajas_cerradas": round(cerradas, 2),
        "cajas_por_hora": round(cerradas / horas_cajas, 2) if horas_cajas else None,
        "dias_carga": len(estimacion.dias_carga),
        "dias_historial_cajas": len(estimacion.dias_historial_cajas),
        "tareas": {tarea: {"horas": round(tiempo, 2), "cantidad": round(estimacion.cantidad_por_tarea[tarea], 2)}
                   for tarea, tiempo in estimacion.horas_por_tarea.items()},
    }


def _moldeo_carga_ots(conn: sqlite3.Connection, ids: set[int], detalle_ot: int | None = None) -> tuple[dict, list]:
    parametros = ",".join("?" for _ in ids)
    # Incluye las demás OT y el stock de esos días para repartir la jornada completa.
    estimaciones, calculo = _moldeo_estimacion_por_destino(
        conn, f"date(m.fecha) IN (SELECT date(fecha) FROM _produccion_moldeo WHERE trabajo_id IN ({parametros}))", tuple(ids),
        detalle_ot=detalle_ot,
    )
    acumuladas = defaultdict(_MoldeoEstimacion)
    for (_, _, trabajo_id, _), estimacion in estimaciones.items():
        if trabajo_id in ids:
            acumuladas[trabajo_id].acumular(estimacion)
    totales = {trabajo_id: _moldeo_resumir_estimacion(estimacion)
               for trabajo_id, estimacion in acumuladas.items()}
    return totales, calculo


@app.get("/api/moldeo/carga_ots")
def get_moldeo_carga_ots(
    ot: list[Annotated[int, Field(ge=1)]] = Query(min_length=1, max_length=200),
    user: dict = Depends(_get_auth_user),
):
    conn = get_db()
    try:
        totales, _ = _moldeo_carga_ots(conn, set(ot))
        return totales
    finally:
        conn.close()


@app.get("/api/moldeo/carga_ots/{trabajo_id}/calculo")
def get_moldeo_calculo_ot(trabajo_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        totales, jornadas = _moldeo_carga_ots(conn, {trabajo_id}, detalle_ot=trabajo_id)
        if not jornadas:
            return {"total": None, "jornada_horas": _MOLDEO_HORAS_JORNADA, "jornadas": []}
        _cargar_responsables_access(conn)
        operarios = {r["codigoresponsable"]: r["apellidoynombre"] for r in conn.execute(
            "SELECT codigoresponsable, apellidoynombre FROM temp._v_responsables"
        )}
    finally:
        conn.close()

    cargas = [c for jornada in jornadas for c in jornada["cargas"]]
    trabajos, piezas = _moldeo_referencias_access(
        {c["trabajo_id"] for c in cargas if c["trabajo_id"] is not None},
        {c["pieza_id"] for c in cargas if c["pieza_id"] is not None},
    )
    for carga in cargas:
        referencia = trabajos.get(carga["trabajo_id"]) or piezas.get(carga["pieza_id"], {})
        carga["pieza"] = referencia.get("nombrepieza")
    for jornada in jornadas:
        jornada["operario"] = operarios.get(jornada["operario_id"])
    return {"pieza": trabajos.get(trabajo_id, {}).get("nombrepieza"), "total": totales.get(trabajo_id),
            "jornada_horas": _MOLDEO_HORAS_JORNADA, "jornadas": jornadas}


def _moldeo_periodo_partes(periodo: str, anchor: Optional[str] = None) -> tuple:
    """Devuelve (periodo_label, expr_agrupamiento, desde_sql, hasta_sql,
    desde_date, hasta_date). desde_sql/hasta_sql son literales SQL ya
    armados, listos para interpolar en el WHERE -- nunca parámetros, pero
    tampoco texto sin validar: 'anchor' (cuando viene) ya pasó por
    date.fromisoformat, que tira ValueError ante cualquier cosa que no sea
    una fecha real, así que lo que llega a la f-string es inofensivo.
    desde_date/hasta_date son los mismos límites como objetos date de
    Python, para el relleno de días de 'diario' (ver más abajo) y para que
    el endpoint devuelva el rango -- mensual/anual los dejan en None porque
    siguen siendo una ventana móvil "hasta hoy" sin navegación, no hace
    falta.

    'diario' y 'semanal' SÍ navegan (pedido explícito): diario ancla a la
    semana (lunes a domingo) de 'anchor' (hoy si no viene), semanal al mes
    calendario de 'anchor' -- 'anchor' nunca afecta a mensual/anual.
    """
    ancla = date_cls.fromisoformat(anchor) if anchor else date_cls.today()
    if periodo == "diario":
        lunes = ancla - timedelta(days=ancla.weekday())
        domingo = lunes + timedelta(days=6)
        return ("diario", "strftime('%Y-%m-%d', fecha)",
                f"date('{lunes.isoformat()}')", f"date('{domingo.isoformat()}')",
                lunes, domingo)
    if periodo == "semanal":
        primer_dia = ancla.replace(day=1)
        if primer_dia.month == 12:
            ultimo_dia = date_cls(primer_dia.year + 1, 1, 1) - timedelta(days=1)
        else:
            ultimo_dia = date_cls(primer_dia.year, primer_dia.month + 1, 1) - timedelta(days=1)
        return ("semanal", "strftime('%Y-%W', fecha)",
                f"date('{primer_dia.isoformat()}')", f"date('{ultimo_dia.isoformat()}')",
                primer_dia, ultimo_dia)
    if periodo == "anual":
        return "anual", "strftime('%Y', fecha)", "date('now', '-5 years')", None, None, None
    return "mensual", "strftime('%Y-%m', fecha)", "date('now', '-12 months')", None, None, None


def _cargar_datos_productividad(conn: sqlite3.Connection, filtro: str = "", params: tuple = ()) -> None:
    """Enriquece las cargas propias de moldeo con pesos y referencias vigentes de Access."""
    cargas = conn.execute(f"""
        SELECT id, trabajo_id, pieza_id,
               CASE WHEN grupo_id IS NOT NULL THEN cantidad_piezas ELSE cantidad_cajas END AS unidades
        FROM _produccion_moldeo m {filtro}
    """, params).fetchall()
    trabajos, piezas = _moldeo_referencias_access(
        {r["trabajo_id"] for r in cargas if r["trabajo_id"] is not None},
        {r["pieza_id"] for r in cargas if r["pieza_id"] is not None},
    )
    pesos_ot = {
        r["códpieza"]: r["pesopieza"]
        for r in _consultar_ids_access("""
            SELECT códpieza, pesopieza FROM PesosDePiezas
            WHERE códpieza IN ({ids}) AND pesopieza > 0
        """, {r["idpesopieza"] for r in trabajos.values() if r["idpesopieza"] is not None})
    }
    piezas_sin_peso = {
        r["pieza_id"] for r in trabajos.values()
        if r["pieza_id"] is not None and r["idpesopieza"] not in pesos_ot
    } | piezas.keys()
    pesos_promedio = {
        r["pieza_id"]: r["peso_promedio"]
        for r in _consultar_ids_access("""
            SELECT nombredepiezasid_ AS pieza_id, Avg(pesopieza) AS peso_promedio
            FROM PesosDePiezas WHERE nombredepiezasid_ IN ({ids}) AND pesopieza > 0
            GROUP BY nombredepiezasid_
        """, piezas_sin_peso)
    }

    conn.execute("""CREATE TEMP TABLE moldeo_kg (
        entrada_id INTEGER PRIMARY KEY, kg REAL, nombrepieza TEXT, cliente_nombre TEXT
    )""")
    datos = []
    for carga in cargas:
        ot = trabajos.get(carga["trabajo_id"], {})
        pieza = piezas.get(carga["pieza_id"], {})
        pieza_id = ot.get("pieza_id")
        if pieza_id is None:
            pieza_id = pieza.get("id")
        peso = pesos_ot.get(ot.get("idpesopieza")) or pesos_promedio.get(pieza_id)
        coef = next((v for v in (ot.get("coefcompl"), pieza.get("coefcompl")) if v is not None), 1)
        unidades = carga["unidades"]
        kg = unidades * peso * coef if peso is not None and unidades is not None else None
        nombre = ot.get("nombrepieza")
        cliente = ot.get("cliente_nombre")
        datos.append((carga["id"], kg,
                      nombre if nombre is not None else pieza.get("nombrepieza"),
                      cliente if cliente is not None else pieza.get("cliente_nombre")))
    conn.executemany("INSERT INTO temp.moldeo_kg VALUES (?, Round(?, 2), ?, ?)", datos)


# RRHH carga HorasPorFecha a mano y sin periodicidad fija -- puede haber
# meses sin ninguna carga nueva. Toda pantalla que calcule productividad
# (kg o cajas / horas trabajadas) necesita poder avisar cuando ese dato está
# desactualizado, en vez de mostrar un número silenciosamente poco confiable.
# Un solo endpoint compartido en vez de que cada pantalla arme su propia
# consulta -- MAX(fecha) sin filtrar por responsable, es la misma frescura
# para toda la fábrica.
# Kg que produce el horno hoy: un solo valor compartido por todos los usuarios.
# Las vistas "por campañas" (x3) y "por materiales" (directo) de Trabajos lo
# usan para saber de cuantos kg armar cada grupo. Arranca en 1100 hasta que
# alguien lo guarde. Cada guardado queda como una fila nueva (quien, cuando,
# cuanto) y el vigente es la ultima.
_HORNO_KG_DEFECTO = 1100.0


def _horno_kg_actual(conn: sqlite3.Connection) -> dict:
    r = conn.execute(
        "SELECT kg, cambiado_por_legajo, cambiado_por_nombre, fecha, cambiado_en "
        "FROM _horno_kg ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not r:
        return {"kg": _HORNO_KG_DEFECTO, "por_defecto": True, "cambiado_por_legajo": None,
                "cambiado_por_nombre": None, "fecha": None, "cambiado_en": None}
    d = dict(r)
    d["por_defecto"] = False
    return d


@app.get("/api/horno/kg")
def get_horno_kg():
    # Sin auth -- a diferencia del POST (que exige saber quién lo cambió),
    # esto es solo una lectura, y kiosk.html (pantalla pública sin login)
    # también la necesita: el ritmo de fundición del calendario de
    # Pendiente de fundir usa este valor para el tamaño de campaña
    # (_pendFundirCampanaKg en pend_fundir.js), y tiene que coincidir con
    # el de la pestaña de Trabajos.
    conn = get_db()
    try:
        return _horno_kg_actual(conn)
    finally:
        conn.close()


@app.post("/api/horno/kg")
async def post_horno_kg(req: Request, user: dict = Depends(_get_auth_user)):
    import math
    body = await req.json()
    try:
        kg = float(body.get("kg"))
    except (TypeError, ValueError):
        raise HTTPException(400, "kg inválidos")
    if not math.isfinite(kg) or kg <= 0 or kg > 100000:
        raise HTTPException(400, "Los kg del horno tienen que ser mayores a 0 (máximo 100000)")
    ahora = datetime.now()
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _horno_kg (kg, cambiado_por_legajo, cambiado_por_nombre, fecha, cambiado_en) VALUES (?,?,?,?,?)",
            (round(kg, 1), user["legajo"], user["nombre"], ahora.strftime("%Y-%m-%d"), ahora.isoformat())
        )
        conn.commit()
        return _horno_kg_actual(conn)
    finally:
        conn.close()


# Capacidad semanal del "plan semanal" del calendario de Pendiente de fundir
# (ver _pendFundirPlanSemanalHasta/_pendFundirCalAgruparAnual en pend_fundir.js):
# cuántos días por semana están realmente dedicados a fundir -- 1 campaña
# cuesta 2 días de taller (preparar + fundir, sin solapar, _PEND_FUNDIR_DIAS_POR_CAMPANA),
# así que esto determina cuántas fundiciones entran por semana antes de que
# el resto se corra a la semana siguiente. Mismo patrón que _horno_kg (historial
# append-only, el vigente es el último, arranca en un valor por defecto hasta
# que alguien lo guarda).
_DIAS_FUNDICION_SEMANA_DEFECTO = 5.0


def _dias_fundicion_semana_actual(conn: sqlite3.Connection) -> dict:
    r = conn.execute(
        "SELECT dias, cambiado_por_legajo, cambiado_por_nombre, fecha, cambiado_en "
        "FROM _dias_fundicion_semana ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not r:
        return {"dias": _DIAS_FUNDICION_SEMANA_DEFECTO, "por_defecto": True, "cambiado_por_legajo": None,
                "cambiado_por_nombre": None, "fecha": None, "cambiado_en": None}
    d = dict(r)
    d["por_defecto"] = False
    return d


@app.get("/api/fundicion/dias_semana")
def get_dias_fundicion_semana():
    # Sin auth, mismo motivo que GET /api/horno/kg -- kiosk.html también lo
    # necesita para que el plan semanal dé el mismo resultado ahí que en la
    # pestaña de Trabajos.
    conn = get_db()
    try:
        return _dias_fundicion_semana_actual(conn)
    finally:
        conn.close()


@app.post("/api/fundicion/dias_semana")
async def post_dias_fundicion_semana(req: Request, user: dict = Depends(_get_auth_user)):
    import math
    body = await req.json()
    try:
        dias = float(body.get("dias"))
    except (TypeError, ValueError):
        raise HTTPException(400, "días inválidos")
    if not math.isfinite(dias) or dias <= 0 or dias > 7:
        raise HTTPException(400, "Los días de fundición por semana tienen que estar entre 0 y 7")
    ahora = datetime.now()
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _dias_fundicion_semana (dias, cambiado_por_legajo, cambiado_por_nombre, fecha, cambiado_en) VALUES (?,?,?,?,?)",
            (round(dias, 2), user["legajo"], user["nombre"], ahora.strftime("%Y-%m-%d"), ahora.isoformat())
        )
        conn.commit()
        return _dias_fundicion_semana_actual(conn)
    finally:
        conn.close()


# ── Feriados (Argentina) ────────────────────────────────────────────────────
# api.argentinadatos.com es pública, sin API key, mantenida por la comunidad
# a partir de los decretos oficiales -- a diferencia de calcular "puente" con
# una regla propia (cualquier día hábil entre un feriado y un fin de semana),
# el gobierno los decreta puntualmente año a año (a veces hay, a veces no),
# así que solo una fuente externa actualizada puede tenerlos bien.
_FERIADOS_API = "https://api.argentinadatos.com/v1/feriados/{año}"

def _feriados_asegurar_año(conn: sqlite3.Connection, año: int) -> None:
    """Descarga y cachea los feriados de `año` si todavía no están. No se
    reintenta dentro del mismo request si la API no responde -- devuelve
    silenciosamente y el llamador sigue con lo que haya en caché (puede ser
    nada, para un año no consultado todavía): un feriado mal clasificado hoy
    no debería tirar abajo el cálculo de ritmo ni el calendario."""
    ya = conn.execute(
        "SELECT 1 FROM _feriados_ar WHERE fecha LIKE ? LIMIT 1", (f"{año}-%",)
    ).fetchone()
    if ya:
        return
    try:
        # Sin User-Agent, api.argentinadatos.com devuelve 403 (bloquea el
        # default de urllib, "Python-urllib/x.y") -- se identifica la app,
        # no se simula un navegador.
        req = urllib.request.Request(
            _FERIADOS_API.format(año=año),
            headers={"User-Agent": "GNC-API-FundicionRomero/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ahora = datetime.now().isoformat()
        for f in data:
            conn.execute(
                "INSERT OR REPLACE INTO _feriados_ar (fecha, tipo, nombre, actualizado_en) VALUES (?,?,?,?)",
                (f["fecha"], f["tipo"], f.get("nombre"), ahora),
            )
        conn.commit()
    except Exception as e:
        log.warning("No se pudieron descargar los feriados %s: %s", año, e)


_DIA_SEMANA_ES = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]

def _dias_clasificar(conn: sqlite3.Connection, desde: date_cls, hasta: date_cls) -> dict:
    """{fecha_iso: {tipo: 'habil'|'finde'|'feriado'|'puente', nombre}} para
    cada día del rango (inclusive). 'puente' son los días no laborables
    "turísticos" decretados -- no cuentan como hábiles, pero tampoco son un
    feriado real. 'nombre' es el motivo del feriado/puente tal como lo da la
    API, o el día de la semana para un fin de semana; null si es hábil."""
    for año in range(desde.year, hasta.year + 1):
        _feriados_asegurar_año(conn, año)
    filas = conn.execute(
        "SELECT fecha, tipo, nombre FROM _feriados_ar WHERE fecha BETWEEN ? AND ?",
        (desde.isoformat(), hasta.isoformat()),
    ).fetchall()
    feriados = {f["fecha"]: (f["tipo"], f["nombre"]) for f in filas}
    out = {}
    d = desde
    while d <= hasta:
        iso = d.isoformat()
        info = feriados.get(iso)
        if info and info[0] == "puente":
            out[iso] = {"tipo": "puente", "nombre": info[1]}
        elif info:
            out[iso] = {"tipo": "feriado", "nombre": info[1]}
        elif d.weekday() >= 5:  # 5=sábado, 6=domingo
            out[iso] = {"tipo": "finde", "nombre": _DIA_SEMANA_ES[d.weekday()]}
        else:
            out[iso] = {"tipo": "habil", "nombre": None}
        d += timedelta(days=1)
    return out


@app.get("/api/calendario/dias")
def calendario_dias(desde: str = Query(...), hasta: str = Query(...)):
    """{fecha: {tipo, nombre}} para pintar el modo calendario de Pendiente
    de fundir (fin de semana/feriado en rojo, puente en amarillo, con el
    motivo como explicación) y para que el cálculo de "ritmo de fundición"
    cuente días hábiles reales en vez de asumir que todos los días de la
    semana se puede fundir."""
    try:
        d1 = date_cls.fromisoformat(desde)
        d2 = date_cls.fromisoformat(hasta)
    except ValueError:
        raise HTTPException(400, "Fechas inválidas (formato YYYY-MM-DD)")
    if d2 < d1 or (d2 - d1).days > 400:
        raise HTTPException(400, "Rango de fechas inválido (máximo 400 días)")
    conn = get_db()
    try:
        return _dias_clasificar(conn, d1, d2)
    finally:
        conn.close()


# ── Ajuste de Composición: última colada real, sugerencia de próxima ──────
# Lee el historial real de coladas de la otra app ("Ajuste de Composición",
# ajuste.fundicionjoseromero.com, puerto local 50506) para saber qué días se
# fundió de verdad -- el registro real del horno, no inferido de si una OT
# quedó en estado F en Access -- y sugerir el próximo día de preparación +
# día de colada (1 + 1 día, mismo ciclo que _PEND_FUNDIR_DIAS_POR_CAMPANA en
# el frontend). Credenciales en _secrets.json (nunca al repo, ver .gitignore).
_AJUSTE_BASE = "http://127.0.0.1:50506"
_ajuste_token_cache: dict = {"token": None, "obtenido_en": None}


def _ajuste_credenciales() -> Optional[dict]:
    ruta = ROOT / "_secrets.json"
    if not ruta.exists():
        return None
    try:
        with open(ruta, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("ajuste_usuario") and data.get("ajuste_password"):
            return data
    except Exception:
        pass
    return None


def _ajuste_login() -> Optional[str]:
    creds = _ajuste_credenciales()
    if not creds:
        return None
    try:
        body = json.dumps({"usuario": creds["ajuste_usuario"], "password": creds["ajuste_password"]}).encode("utf-8")
        req = urllib.request.Request(
            f"{_AJUSTE_BASE}/api/auth/login", data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "GNC-API-FundicionRomero/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        token = data.get("token")
        if token:
            _ajuste_token_cache["token"] = token
            _ajuste_token_cache["obtenido_en"] = datetime.now()
        return token
    except Exception as e:
        log.warning("No se pudo loguear contra Ajuste: %s", e)
        return None


def _ajuste_token() -> Optional[str]:
    """Reusa el token mientras tenga menos de 11hs (vence a las 12, según
    HORAS_SESION de esa app) -- si no, loguea de nuevo."""
    tok = _ajuste_token_cache.get("token")
    obtenido = _ajuste_token_cache.get("obtenido_en")
    if tok and obtenido and (datetime.now() - obtenido).total_seconds() < 11 * 3600:
        return tok
    return _ajuste_login()


def _ajuste_get(path: str, reintentar: bool = True):
    token = _ajuste_token()
    if not token:
        return None
    try:
        req = urllib.request.Request(
            f"{_AJUSTE_BASE}{path}",
            headers={"Authorization": f"Bearer {token}", "User-Agent": "GNC-API-FundicionRomero/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403) and reintentar:
            # Token vencido/inválido -- loguear de nuevo una vez.
            _ajuste_token_cache["token"] = None
            return _ajuste_get(path, reintentar=False)
        log.warning("Ajuste respondió %s en %s", e.code, path)
        return None
    except Exception as e:
        log.warning("No se pudo leer Ajuste (%s): %s", path, e)
        return None


def _ajuste_ultima_colada() -> Optional[dict]:
    data = _ajuste_get("/api/historicos/sessions")
    if not data:
        return None
    sessions = data.get("sessions") if isinstance(data, dict) else data
    if not sessions:
        return None
    # El calendario atribuye cada colada al día en que empezó.
    return max(sessions, key=lambda s: s.get("started_at") or s.get("ended_at") or "")


def _proximo_habil_py(dias_clasificados: dict, fecha: date_cls) -> date_cls:
    """Mismo criterio que _pendFundirProximoHabil en el frontend, pero para
    un solo día ya conocido (no corre lo vencido -- acá no aplica, el
    anchor ya se clampea a hoy antes de llamar a esto)."""
    f = fecha
    for _ in range(14):
        info = dias_clasificados.get(f.isoformat())
        if info is None or info["tipo"] == "habil":
            return f
        f += timedelta(days=1)
    return f


@app.get("/api/fundicion/proxima_colada_sugerida")
def get_proxima_colada_sugerida():
    """Según el historial REAL de coladas de Ajuste de Composición: cuándo
    fue la última, y día de preparación + día de colada sugeridos para la
    próxima. Si ya empezó una colada real hoy, recomienda otro grupo hoy
    sin agregar un día de preparación. Si la última colada
    quedó atrás en el tiempo (no se fundió en varios días), la sugerencia
    arranca desde hoy, no desde esa fecha vieja -- no tiene sentido
    proponer "preparación" en el pasado. Sin credenciales/sin poder
    contactar a Ajuste, devuelve todo en null -- nunca rompe el calendario
    por esto, es un dato adicional, no uno crítico."""
    ultima = _ajuste_ultima_colada()
    hoy = date_cls.today()
    if not ultima:
        return {"ultima_colada": None, "dia_preparacion": None, "dia_colada_sugerido": None}

    fecha_inicio = (ultima.get("started_at") or "")[:10]
    if fecha_inicio == hoy.isoformat():
        dia_prep = None
        dia_colada = hoy
    else:
        conn = get_db()
        try:
            dias_clasificados = _dias_clasificar(conn, hoy, hoy + timedelta(days=21))
        finally:
            conn.close()

        fecha_ultima_str = (ultima.get("ended_at") or ultima.get("started_at") or "")[:10]
        try:
            fecha_ultima = date_cls.fromisoformat(fecha_ultima_str)
        except ValueError:
            fecha_ultima = hoy

        cursor = max(fecha_ultima + timedelta(days=1), hoy)
        dia_prep = _proximo_habil_py(dias_clasificados, cursor)
        dia_colada = _proximo_habil_py(dias_clasificados, dia_prep + timedelta(days=1))

    return {
        "ultima_colada": {
            "colada": ultima.get("colada"),
            "started_at": ultima.get("started_at"),
            "ended_at": ultima.get("ended_at"),
        },
        "dia_preparacion": dia_prep.isoformat() if dia_prep else None,
        "dia_colada_sugerido": dia_colada.isoformat(),
    }


@app.get("/api/fundicion/coladas_reales")
def get_coladas_reales(desde: str = Query(...), hasta: str = Query(...)):
    """Qué días tuvieron colada real (según Ajuste de Composición) dentro
    del rango -- para pintarlo en el calendario de Pendiente de fundir,
    separado de "Fundido" (que sale del estado de la OT en Access).
    {fecha: [{colada, started_at, ended_at}, ...]} -- puede haber más de
    una colada el mismo día. Una colada que cruza medianoche cuenta para
    el día de su started_at (cuándo arrancó, no cuándo terminó)."""
    try:
        d1 = date_cls.fromisoformat(desde)
        d2 = date_cls.fromisoformat(hasta)
    except ValueError:
        raise HTTPException(400, "Fechas inválidas (formato YYYY-MM-DD)")
    if d2 < d1 or (d2 - d1).days > 400:
        raise HTTPException(400, "Rango de fechas inválido (máximo 400 días)")
    data = _ajuste_get("/api/historicos/sessions")
    sessions = (data.get("sessions") if isinstance(data, dict) else data) or []
    por_fecha: dict = {}
    for s in sessions:
        inicio = (s.get("started_at") or "")[:10]
        if not inicio:
            continue
        try:
            fecha = date_cls.fromisoformat(inicio)
        except ValueError:
            continue
        if not (d1 <= fecha <= d2):
            continue
        por_fecha.setdefault(inicio, []).append({
            "colada": s.get("colada"), "started_at": s.get("started_at"), "ended_at": s.get("ended_at"),
        })
    return por_fecha


@app.get("/api/horas/ultima_carga")
def get_horas_ultima_carga(user: dict = Depends(_get_auth_user)):
    """Access directo (Fase 1: puro_access simple)."""
    rows = access_directo.ejecutar("SELECT MAX(fecha) as f FROM HorasPorFecha")
    ultima = rows[0]["f"] if rows else None
    dias = None
    if ultima:
        dias = (datetime.now() - datetime.strptime(ultima[:10], "%Y-%m-%d")).days
    return {"ultima_fecha": ultima[:10] if ultima else None, "dias": dias}


@app.get("/api/moldeo/productividad")
def get_moldeo_productividad(
    horas: Literal["jornada", "registradas"] = Query("registradas"),
    user: dict = Depends(_get_auth_user),
):
    conn = get_db()
    try:
        _cargar_responsables_access(conn)
        _cargar_datos_productividad(conn)
        fechas = conn.execute("""
            SELECT DISTINCT operario_id, substr(fecha, 1, 7) AS mes
            FROM _produccion_moldeo WHERE strftime('%Y-%m', fecha) IS NOT NULL
        """).fetchall() if horas == "registradas" else []
        horas_por_operario: dict[int, float] = {}
        if fechas:
            meses_con_carga = {(r["operario_id"], r["mes"]) for r in fechas}
            meses = sorted({r["mes"] for r in fechas})
            siguiente_mes = date_cls.fromisoformat(meses[-1] + "-01") + timedelta(days=32)
            horas_rows = access_directo.ejecutar("""
                SELECT códigoresponsable AS id, Format(fecha, 'yyyy-mm') AS mes, Sum(horastrabajadas) AS horas
                FROM HorasPorFecha
                WHERE horastrabajadas > 0 AND fecha >= CDate(?) AND fecha < CDate(?)
                GROUP BY códigoresponsable, Format(fecha, 'yyyy-mm')
            """, [meses[0] + "-01", siguiente_mes.replace(day=1).isoformat()])
            for r in horas_rows:
                op_id = r["id"]
                if (op_id, r["mes"]) in meses_con_carga:
                    horas_por_operario[op_id] = horas_por_operario.get(op_id, 0) + r["horas"]
        totales_por_operario = conn.execute("""
                SELECT m.operario_id, v.apellidoynombre AS operario_nombre,
                       COUNT(DISTINCT date(m.fecha)) AS dias_con_carga,
                       COALESCE(SUM(m.cantidad_cajas), 0) as total,
                       COALESCE(SUM(CASE WHEN strftime('%Y-%m', m.fecha) = strftime('%Y-%m', 'now')
                                          THEN m.cantidad_cajas END), 0) as mes,
                       COALESCE(SUM(CASE WHEN strftime('%Y', m.fecha) = strftime('%Y', 'now')
                                          THEN m.cantidad_cajas END), 0) as anio,
                       COALESCE(SUM(m.cantidad_noyos), 0) AS noyos_total,
                       COALESCE(SUM(CASE WHEN strftime('%Y-%m', m.fecha) = strftime('%Y-%m', 'now')
                                          THEN m.cantidad_noyos END), 0) AS noyos_mes,
                       COALESCE(SUM(CASE WHEN strftime('%Y', m.fecha) = strftime('%Y', 'now')
                                          THEN m.cantidad_noyos END), 0) AS noyos_anio,
                       COALESCE(SUM(m.cajas_sin_cerrar), 0) as sc_total,
                       COALESCE(SUM(CASE WHEN strftime('%Y-%m', m.fecha) = strftime('%Y-%m', 'now')
                                          THEN m.cajas_sin_cerrar END), 0) as sc_mes,
                       COALESCE(SUM(CASE WHEN strftime('%Y', m.fecha) = strftime('%Y', 'now')
                                          THEN m.cajas_sin_cerrar END), 0) as sc_anio,
                       ROUND(COALESCE(SUM(mk.kg), 0), 1) as kg_total,
                       ROUND(COALESCE(SUM(CASE WHEN strftime('%Y-%m', m.fecha) = strftime('%Y-%m', 'now')
                                                THEN mk.kg END), 0), 1) as kg_mes,
                       ROUND(COALESCE(SUM(CASE WHEN strftime('%Y', m.fecha) = strftime('%Y', 'now')
                                                THEN mk.kg END), 0), 1) as kg_anio,
                       SUM(CASE WHEN mk.kg IS NULL THEN 1 ELSE 0 END) as sin_peso
                FROM _produccion_moldeo m
                LEFT JOIN temp.moldeo_kg mk ON mk.entrada_id = m.id
                LEFT JOIN temp._v_responsables v ON v.codigoresponsable = m.operario_id
                GROUP BY m.operario_id, v.apellidoynombre
        """).fetchall()
        result = []
        for totales in totales_por_operario:
            op_id = totales["operario_id"]
            dias = totales["dias_con_carga"]
            horas_calculadas = dias * _MOLDEO_HORAS_JORNADA if horas == "jornada" else horas_por_operario.get(op_id, 0)
            result.append({
                "operario_id": op_id,
                "operario_nombre": totales["operario_nombre"] or f"#{op_id}",
                "total_cajas": totales["total"],
                "cajas_mes_actual": totales["mes"],
                "cajas_anio_actual": totales["anio"],
                "total_noyos": totales["noyos_total"],
                "noyos_mes_actual": totales["noyos_mes"],
                "noyos_anio_actual": totales["noyos_anio"],
                "total_cajas_sin_cerrar": totales["sc_total"],
                "cajas_sin_cerrar_mes_actual": totales["sc_mes"],
                "cajas_sin_cerrar_anio_actual": totales["sc_anio"],
                "total_kg": totales["kg_total"],
                "kg_mes_actual": totales["kg_mes"],
                "kg_anio_actual": totales["kg_anio"],
                "cargas_sin_peso": totales["sin_peso"],
                "dias_con_carga": dias,
                "horas_en_meses_con_carga": horas_calculadas,
                "productividad": round(totales["total"] / horas_calculadas, 2) if horas_calculadas else None,
                "productividad_noyos": round(totales["noyos_total"] / horas_calculadas, 2) if horas_calculadas else None,
                "productividad_kg": round(totales["kg_total"] / horas_calculadas, 2) if horas_calculadas and totales["kg_total"] else None,
            })
        result.sort(key=lambda r: r["total_cajas"], reverse=True)
        return result
    finally:
        conn.close()


@app.get("/api/moldeo/productividad/{operario_id}")
def get_moldeo_productividad_operario(
    operario_id: int,
    periodo: str = Query("mensual"),
    anchor: Optional[str] = Query(default=None),
    horas: Literal["jornada", "registradas"] = Query("registradas"),
    user: dict = Depends(_get_auth_user),
):
    try:
        periodo, expr, desde, hasta, desde_date, hasta_date = _moldeo_periodo_partes(periodo, anchor)
    except ValueError:
        raise HTTPException(400, "Fecha de referencia inválida (anchor debe ser AAAA-MM-DD)")
    # hasta=None (mensual/anual, ventana móvil sin navegación) -- diario/
    # semanal sí lo usan para acotar a una semana/mes puntual.
    filtro_m    = f" AND m.fecha >= {desde}"  + (f" AND m.fecha <= {hasta}"  if hasta else "")
    conn = get_db()
    try:
        _cargar_datos_productividad(conn, f"WHERE m.operario_id = ?{filtro_m}", (operario_id,))
        cajas_rows = conn.execute(f"""
            SELECT {expr} as periodo, SUM(m.cantidad_cajas) as cajas,
                   SUM(m.cajas_sin_cerrar) as cajas_sin_cerrar,
                   SUM(m.cantidad_noyos) as noyos,
                   COUNT(DISTINCT date(m.fecha)) AS dias_con_carga,
                   ROUND(SUM(mk.kg), 1) as kg
            FROM _produccion_moldeo m
            LEFT JOIN temp.moldeo_kg mk ON mk.entrada_id = m.id
            WHERE m.operario_id = ?{filtro_m}
            GROUP BY periodo ORDER BY periodo
        """, (operario_id,)).fetchall()
        inicio = conn.execute(f"SELECT {desde}").fetchone()[0]
        params_horas: list = [operario_id, inicio]
        filtro_hasta = ""
        if hasta_date:
            filtro_hasta = "AND fecha < CDate(?)"
            params_horas.append((hasta_date + timedelta(days=1)).isoformat())
        horas_rows = access_directo.ejecutar(f"""
            SELECT Format(fecha, 'yyyy-mm-dd') AS dia, Sum(horastrabajadas) AS horas
            FROM HorasPorFecha
            WHERE códigoresponsable = ? AND horastrabajadas > 0 AND fecha >= CDate(?) {filtro_hasta}
            GROUP BY Format(fecha, 'yyyy-mm-dd')
        """, params_horas) if horas == "registradas" else []
        horas_map: dict[str, float] = {}
        for r in horas_rows:
            # Usa los mismos períodos que las cargas, incluida la semana 00.
            periodo_horas = conn.execute(
                "SELECT " + expr.replace("fecha", "?"), (r["dia"],)
            ).fetchone()[0]
            horas_map[periodo_horas] = horas_map.get(periodo_horas, 0) + r["horas"]

        # Detalle por OT dentro de cada periodo -- mismo agrupamiento de arriba
        # pero sumando tambien por trabajo_id, para el drill-down del grafico
        # de "Trabajos realizados" (que OT aportaron a cada segmento apilado
        # de cada barra: cajas / noyos / cajas sin cerrar). trabajo_id NULL =
        # moldeo sin OT (directo a stock) -- se mantiene en la lista en vez de
        # descartarse; el frontend lo rotula "Sin OT (stock)".
        # Pieza/cliente resueltos con el mismo COALESCE vía-OT-o-directo que
        # ya usa _MOLDEO_SELECT (nunca se repite esa lógica a mano) -- y se
        # agrupa TAMBIÉN por pieza_id, no solo trabajo_id: una carga nunca
        # tiene las dos a la vez (ver el comentario de _MOLDEO_SELECT), así
        # que para una OT real no cambia nada (pieza_id siempre NULL ahí),
        # pero evita mezclar piezas distintas de moldeo "sin OT" bajo un
        # mismo trabajo_id=NULL.
        detalle_rows = conn.execute(f"""
            SELECT {expr} as periodo, m.trabajo_id, m.pieza_id,
                   SUM(m.cantidad_cajas) as cajas,
                   SUM(m.cantidad_noyos) as noyos,
                   SUM(m.cajas_sin_cerrar) as cajas_sin_cerrar,
                   SUM(m.cantidad_piezas) as piezas,
                   mk.nombrepieza, mk.cliente_nombre
            FROM _produccion_moldeo m
            LEFT JOIN temp.moldeo_kg mk ON mk.entrada_id = m.id
            WHERE m.operario_id = ?{filtro_m}
            GROUP BY periodo, m.trabajo_id, m.pieza_id ORDER BY periodo
        """, (operario_id,)).fetchall()
        estimaciones, _ = _moldeo_estimacion_por_destino(conn, f"m.operario_id = ?{filtro_m}", (operario_id,), expr)
        detalle_map = {}
        for r in detalle_rows:
            clave = (r["periodo"], operario_id, r["trabajo_id"], r["pieza_id"])
            estimacion = _moldeo_resumir_estimacion(estimaciones[clave])
            detalle_map.setdefault(r["periodo"], []).append({
                "trabajo_id": r["trabajo_id"],
                "cajas": r["cajas"] or 0,
                "noyos": r["noyos"] or 0,
                "cajas_sin_cerrar": r["cajas_sin_cerrar"] or 0,
                # piezas de un conjunto (caja compartida, ver _moldeo_validar_body):
                # cuántas de ESTA pieza entraron en la caja que cargó otra OT del
                # mismo conjunto (la que tiene cajas/noyos > 0 acá al lado) -- no
                # se suma a cajas, son unidades distintas.
                "piezas": r["piezas"] or 0,
                "horas_estimadas": estimacion["horas"],
                "horas_cajas": estimacion["horas_cajas"],
                "cajas_cerradas": estimacion["cajas_cerradas"],
                "cajas_por_hora": estimacion["cajas_por_hora"],
                "dias_historial_cajas": estimacion["dias_historial_cajas"],
                "tareas": estimacion["tareas"],
                "nombrepieza": r["nombrepieza"],
                "cliente_nombre": r["cliente_nombre"],
            })

        buckets = []
        for r in cajas_rows:
            cajas = r["cajas"] or 0
            kg = r["kg"] or 0
            noyos = r["noyos"] or 0
            dias = r["dias_con_carga"]
            horas_calculadas = dias * _MOLDEO_HORAS_JORNADA if horas == "jornada" else horas_map.get(r["periodo"], 0)
            buckets.append({
                "periodo": r["periodo"],
                "cajas": cajas,
                "cajas_sin_cerrar": r["cajas_sin_cerrar"] or 0,
                "noyos": noyos,
                "kg": kg,
                "dias_con_carga": dias,
                "horas": horas_calculadas,
                "productividad": round(cajas / horas_calculadas, 2) if horas_calculadas else None,
                "productividad_noyos": round(noyos / horas_calculadas, 2) if horas_calculadas else None,
                "productividad_kg": round(kg / horas_calculadas, 2) if horas_calculadas and kg else None,
                "detalle": detalle_map.get(r["periodo"], []),
            })

        # "diario": lunes a viernes aparecen SIEMPRE (en cero si no hubo
        # carga, para que se note "no trabajó" en vez de faltar la columna
        # entera) -- sábado y domingo SOLO si tienen alguna carga real
        # (pedido explícito). cajas_rows ya viene agrupado por fecha exacta,
        # así que un día sin ninguna fila simplemente no aparece ahí --
        # alcanza con rellenar lunes..viernes y, para sábado/domingo, no
        # agregar nada si no estaban.
        if periodo == "diario" and desde_date:
            por_fecha = {b["periodo"]: b for b in buckets}
            rellenado = []
            for i in range(7):
                etiqueta = (desde_date + timedelta(days=i)).isoformat()
                if etiqueta in por_fecha:
                    rellenado.append(por_fecha[etiqueta])
                elif i < 5:
                    rellenado.append({
                        "periodo": etiqueta, "cajas": 0, "cajas_sin_cerrar": 0, "noyos": 0,
                        "kg": 0, "dias_con_carga": 0, "horas": 0,
                        "productividad": None, "productividad_noyos": None, "productividad_kg": None,
                        "detalle": [],
                    })
            buckets = rellenado

        rango = None
        if desde_date and hasta_date:
            rango = {"desde": desde_date.isoformat(), "hasta": hasta_date.isoformat()}
        return {"periodo": periodo, "buckets": buckets, "rango": rango}
    finally:
        conn.close()


# ── Trabajos: ocultar OT trabadas en Inicial/Programado (parche local) ─────────
# Workaround para OT que quedaron olvidadas en Access en estado Inicial o
# Programado y no se pueden corregir desde acá -- las saca de Cargar moldeo Y
# de Pendiente de fundir (compartido, ver _trabajo_oculto), sin tocar el
# resto de la app. Solo se puede ocultar una OT que esté en uno de esos dos
# estados en el momento de ocultarla.

# Si alguien corrige en Access la OT que motivó el ocultamiento, ya no hace
# falta ir a "Ver OT ocultas" a restaurarla a mano -- se saca sola la próxima
# vez que se lee _trabajo_oculto (mismo criterio "materializar al leer" que
# _moldeo_heredar_responsables_si_corresponde o el walker de
# /api/moldeo/grupos). DELETE en una sola sentencia en vez de un loop en
# Python: no hay volumen que lo justifique, y evita traer las filas a
# memoria solo para decidir si se van. Filas con estado_al_ocultar NULL
# (ocultadas antes de que existiera esta columna) no se tocan.
def _trabajo_oculto_purgar_cambiados(conn: sqlite3.Connection) -> None:
    # Access directo: el estado real para decidir el purgado tiene que venir de
    # Access en vivo, no del espejo SQLite -- dashboard_pendiente_fundir* ya lee
    # las OT de Access directo, así que comparar contra el espejo acá reintroduciría
    # la misma mirada vieja que la conversión de esos endpoints buscó sacarse de
    # encima. _trabajo_oculto es chica (un puñado de filas), así que se resuelve
    # con un solo IN de ids, igual criterio que _ocultos_condicion_access.
    pendientes = conn.execute(
        "SELECT trabajo_id, estado_al_ocultar FROM _trabajo_oculto WHERE estado_al_ocultar IS NOT NULL"
    ).fetchall()
    if not pendientes:
        return
    ids = [int(r["trabajo_id"]) for r in pendientes]
    estados_reales = {
        r["iditemtrabajo"]: r["estadotrabajo"]
        for r in access_directo.ejecutar(
            f"SELECT iditemtrabajo, estadotrabajo FROM Trabajos WHERE iditemtrabajo IN ({','.join(str(i) for i in ids)})"
        )
    }
    # Igual que el INNER JOIN de antes: si el id ya no existe en Trabajos no se
    # toca (se sigue viendo en "Ver OT ocultas" con sus campos en None, ver
    # get_trabajos_ocultos) en vez de purgarse por "no encontrado".
    cambiados = [
        r["trabajo_id"] for r in pendientes
        if r["trabajo_id"] in estados_reales and estados_reales[r["trabajo_id"]] != r["estado_al_ocultar"]
    ]
    if cambiados:
        conn.execute(
            f"DELETE FROM _trabajo_oculto WHERE trabajo_id IN ({','.join(str(int(i)) for i in cambiados)})"
        )
        conn.commit()


# Suma cantidadproducida de toda la cadena de origen de una OT (ella misma +
# todos los reemplazos anteriores que la generaron) -- una OT trabada en
# Programado casi nunca tiene nada producido en SI MISMA (es la punta que
# quedó pendiente, ver _trabajo_oculto_purgar_cambiados), pero la cadena que
# la generó puede haber producido casi todo el pedido ya. Mismo shape que
# _moldeo_asignacion_heredada, cadena hacia atrás vía origen, pero sumando
# en vez de devolver el primer valor que encuentra.
def _trabajo_cadena_cantidades_producidas(trabajo_ids: Iterable[int]) -> dict[int, int]:
    ids = set(trabajo_ids)
    consultados = set()
    trabajos = {}
    pendientes = ids
    for _ in range(20):
        if not pendientes:
            break
        consultados.update(pendientes)
        lote = _consultar_ids_access("""
            SELECT iditemtrabajo, cantidadproducida, origen
            FROM Trabajos WHERE iditemtrabajo IN ({ids})
        """, pendientes)
        trabajos.update((row["iditemtrabajo"], row) for row in lote)
        pendientes = {row["origen"] for row in lote if row["origen"]} - consultados

    cantidades = {}
    for tid in ids:
        total = 0
        vistos = set()
        actual = tid
        for _ in range(20):
            if actual not in trabajos or actual in vistos:
                break
            vistos.add(actual)
            row = trabajos[actual]
            total += row["cantidadproducida"] or 0
            actual = row["origen"]
        cantidades[tid] = total
    return cantidades


@app.get("/api/trabajos_ocultos")
def get_trabajos_ocultos(user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        _trabajo_oculto_purgar_cambiados(conn)
        rows = conn.execute("""
            SELECT o.trabajo_id, o.oculto_por_legajo, o.oculto_en, u.nombre AS oculto_por_nombre
            FROM _trabajo_oculto o
            LEFT JOIN _usuarios u ON u.legajo = o.oculto_por_legajo
            ORDER BY o.oculto_en DESC
        """).fetchall()
    finally:
        conn.close()

    ids = [row["trabajo_id"] for row in rows]
    trabajos = {}
    for row in _consultar_ids_access("""
        SELECT t.iditemtrabajo, t.estadotrabajo, np.nombrepieza, idp.cantidadpedida,
               IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente_nombre
        FROM ((((Trabajos t
            LEFT JOIN ItemDetallePedido idp ON idp.iditempedido = t.iditempedido)
            LEFT JOIN Pedidos p ON p.idpedido = idp.idpedido)
            LEFT JOIN Clientes c ON c.códigocliente = p.códigocliente)
            LEFT JOIN NombreDePiezas np ON np.id = idp.idpieza)
        WHERE t.iditemtrabajo IN ({ids})
    """, ids):
        trabajos[row.pop("iditemtrabajo")] = row
    cantidades = _trabajo_cadena_cantidades_producidas(ids)
    vacio = dict.fromkeys(("estadotrabajo", "nombrepieza", "cantidadpedida", "cliente_nombre"))
    return [{**row, **trabajos.get(row["trabajo_id"], vacio),
             "cantidad_producida_cadena": cantidades[row["trabajo_id"]]} for row in rows]


@app.post("/api/trabajos_ocultos/{trabajo_id}")
def post_trabajo_oculto(trabajo_id: int, user: dict = Depends(_get_auth_user)):
    t = _access_first("SELECT estadotrabajo FROM Trabajos WHERE iditemtrabajo=?", (trabajo_id,))
    if not t:
        raise HTTPException(404, f"OT {trabajo_id} no encontrada")
    # Impresas y confirmadas incluyen los reemplazos visibles en Cargar moldeo.
    if (t["estadotrabajo"] or "").upper() not in ("P", "I", "O", "C"):
        raise HTTPException(400, "Solo se pueden ocultar OT en estado Inicial, Programado, Impreso o Confirmado")
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _trabajo_oculto (trabajo_id, oculto_por_legajo, oculto_en, estado_al_ocultar) VALUES (?,?,?,?) "
            "ON CONFLICT(trabajo_id) DO UPDATE SET oculto_por_legajo=excluded.oculto_por_legajo, "
            "oculto_en=excluded.oculto_en, estado_al_ocultar=excluded.estado_al_ocultar",
            (trabajo_id, user["legajo"], datetime.now().isoformat(), t["estadotrabajo"])
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.delete("/api/trabajos_ocultos/{trabajo_id}")
def delete_trabajo_oculto(trabajo_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _trabajo_oculto WHERE trabajo_id=?", (trabajo_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Stock ─────────────────────────────────────────────────────────────────────

@app.get("/api/stock")
def get_stock(
    search:  Optional[str] = Query(None),
    cliente: Optional[str] = Query(None),
):
    """Access directo (Fase 1: puro_access media). COALESCE y CASE WHEN no
    están disponibles en este motor (confirmado en vivo -- ver
    _proximos_select_access): stock_actual se calcula en Python en vez de en
    el HAVING (SUM(ajuste_total) puede dar NULL si ningún Trabajo del grupo
    tiene ajustes, y COALESCE no existe para cubrirlo ahí), y el filtro
    stock_actual > 0 y el ORDER BY se mueven con él."""
    wp: list[str] = []
    pa: list      = []
    if cliente:
        wp.append("p.códigocliente = ?")
        pa.append(cliente)
    if search:
        s = f"%{search.strip()}%"
        wp.append(
            "(np.nombrepieza LIKE ? OR np.códigopiezapuestoporcliente LIKE ?"
            " OR IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) LIKE ?)"
        )
        pa.extend([s, s, s])

    extra = (" AND " + " AND ".join(wp)) if wp else ""

    rows = access_directo.ejecutar(f"""
        SELECT
            np.id                                                   AS pieza_id,
            np.nombrepieza                                          AS nombre,
            np.códigopiezapuestoporcliente                          AS codigo,
            IIF(c.nombrefantasía IS NULL, c.nombrecliente, c.nombrefantasía) AS cliente,
            c.códigocliente                                         AS cliente_codigo,
            np.pesoestablecido                                      AS peso,
            SUM(t.cantidadenviadastock)                             AS enviado,
            SUM(t.cantidaddestock)                                  AS consumido,
            SUM(ms_agg.ajuste_total)                                AS ajustes,
            MAX(IIF(t.cantidadenviadastock > 0, t.ubicaciónstock, NULL)) AS ubicacion
        FROM ((((Trabajos t
            INNER JOIN ItemDetallePedido idp ON t.iditempedido  = idp.iditempedido)
            INNER JOIN Pedidos p             ON idp.idpedido    = p.idpedido)
            INNER JOIN Clientes c            ON p.códigocliente = c.códigocliente)
            INNER JOIN NombreDePiezas np     ON np.id           = idp.idpieza)
            LEFT JOIN (
                SELECT iditemtrabajo, SUM(ajuste) AS ajuste_total
                FROM ModificacionesStock
                GROUP BY iditemtrabajo
            ) ms_agg ON ms_agg.iditemtrabajo = t.iditemtrabajo
        WHERE (t.cantidadenviadastock > 0 OR t.cantidaddestock > 0){extra}
        GROUP BY np.id, np.nombrepieza, np.códigopiezapuestoporcliente,
                 c.nombrefantasía, c.nombrecliente, c.códigocliente, np.pesoestablecido
    """, pa)

    result = []
    total_unidades = 0
    for r in rows:
        enviado = r["enviado"] or 0
        consumido = r["consumido"] or 0
        ajustes = r["ajustes"] or 0
        stock_actual = enviado - consumido + ajustes
        if stock_actual <= 0:
            continue
        peso = r["peso"]
        r["enviado"] = enviado
        r["consumido"] = consumido
        r["ajustes"] = ajustes
        r["stock_actual"] = stock_actual
        r["kg_stock"] = round(peso * stock_actual, 1) if peso and peso > 0 else None
        total_unidades += stock_actual
        result.append(r)
    result.sort(key=lambda d: d["stock_actual"], reverse=True)

    return {
        "items":          result,
        "total_unidades": total_unidades,
        "total_piezas":   len(result),
    }


# ── Frontend ──────────────────────────────────────────────────────────────────

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    from fastapi.responses import Response
    fav = FRONTEND / "favicon.ico"
    if fav.exists():
        return FileResponse(fav, media_type="image/x-icon")
    return Response(status_code=204)


@app.get("/acceso_directo.url", include_in_schema=False)
def descargar_acceso_directo(request: Request):
    """Acceso directo de Windows (.url) a esta app, con el ícono JR. El
    IconFile apunta al favicon.ico en disco -- funciona porque esta app vive
    siempre en esta misma PC (no hay un segundo server corriendo en otra
    máquina), así que ese path local es válido sin importar desde qué URL
    (localhost o la IP de red) se haya pedido la descarga."""
    from fastapi.responses import Response
    base = str(request.base_url).rstrip("/")
    fav = FRONTEND / "favicon.ico"
    icon_lines = f"IconFile={fav}\r\nIconIndex=0\r\n" if fav.exists() else ""
    contenido = f"[InternetShortcut]\r\nURL={base}/\r\n{icon_lines}"
    return Response(
        content=contenido,
        media_type="application/internet-shortcut",
        headers={"Content-Disposition": 'attachment; filename="GNC API.url"'},
    )


@app.get("/kiosk.apk", include_in_schema=False)
def descargar_kiosk_apk():
    """APK de la app Android 'GNC API' (WebView en modo kiosco, ver
    mobile_kiosk/). Se sirve desde acá para poder instalarla en una tablet
    de la red local abriendo esta URL en su navegador, sin cable ni PC
    intermedia -- la tablet ya tiene que estar en la misma red para usar la
    app, así que también puede bajarla por ahí. No requiere login: una
    tablet recién llegada todavía no tiene sesión en GNC API."""
    apk = ROOT / "mobile_kiosk" / "release" / "gnc-kiosk.apk"
    if not apk.exists():
        return JSONResponse({"error": "APK no encontrado"}, 404)
    return FileResponse(
        apk,
        media_type="application/vnd.android.package-archive",
        filename="GNC API.apk",
    )


@app.get("/")
def serve_index():
    index = FRONTEND / "index.html"
    if not index.exists():
        return JSONResponse({"error": "Frontend no encontrado"}, 404)
    html = inject_asset_versions(index.read_text(encoding="utf-8"), FRONTEND)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# ── Entry point ───────────────────────────────────────────────────────────────

def _win_job_kill_on_close() -> None:
    """Assign this process to a Windows Job Object with KILL_ON_JOB_CLOSE.
    The OS automatically kills every child in the job when this process exits."""
    import ctypes

    class _BASIC(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit",     ctypes.c_longlong),
            ("LimitFlags",             ctypes.c_ulong),
            ("MinimumWorkingSetSize",  ctypes.c_size_t),
            ("MaximumWorkingSetSize",  ctypes.c_size_t),
            ("ActiveProcessLimit",     ctypes.c_ulong),
            ("Affinity",               ctypes.c_size_t),
            ("PriorityClass",          ctypes.c_ulong),
            ("SchedulingClass",        ctypes.c_ulong),
        ]

    class _IO(ctypes.Structure):
        _fields_ = [(f, ctypes.c_ulonglong) for f in
                    ("Read","Write","Other","ReadBytes","WriteBytes","OtherBytes")]

    class _EXT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC),
            ("IoInfo",                _IO),
            ("ProcessMemoryLimit",    ctypes.c_size_t),
            ("JobMemoryLimit",        ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed",     ctypes.c_size_t),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    hjob = k32.CreateJobObjectW(None, None)
    if not hjob:
        return
    ext = _EXT()
    ext.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(hjob, 9, ctypes.byref(ext), ctypes.sizeof(ext))
    k32.AssignProcessToJobObject(hjob, k32.GetCurrentProcess())
    # hjob is intentionally kept open — the OS closes it (and kills all children) on exit


def _free_port(port: int) -> None:
    """Kill every process that owns the socket on the given port, then wait until bindable."""
    import time
    import socket
    try:
        # Get-NetTCPConnection returns the ACTUAL owning PID (not the original creator).
        # netstat -ano shows the PID that created the socket, which may already be dead
        # while a child process has inherited and still holds it open.
        ps = (
            f"(Get-NetTCPConnection -LocalPort {port} -State Listen "
            f"-ErrorAction SilentlyContinue).OwningProcess"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True
        )
        pids: set[int] = set()
        for line in result.stdout.strip().splitlines():
            try:
                pids.add(int(line.strip()))
            except ValueError:
                pass
        for pid in pids:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
            log.info("Killed process tree %d on port %d", pid, port)
        # Wait until the port is actually bindable (up to 5 s)
        for _ in range(50):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("0.0.0.0", port))
                    break
                except OSError:
                    pass
            time.sleep(0.1)
    except Exception as e:
        log.warning("Could not free port %d: %s", port, e)


# ═══════════════════════════════════════════════════════════════════════════════
# MÓDULO PROVEEDORES ISO 9001
# ═══════════════════════════════════════════════════════════════════════════════

import unicodedata as _uc
from fastapi import UploadFile, File, Form

# ── Business logic (portado de business_logic.py de provedores pyton) ─────────

def _pv_normalize_text(value):
    text = str(value or "").strip().lower()
    text = "".join(ch for ch in _uc.normalize("NFD", text) if _uc.category(ch) != "Mn")
    return " ".join(text.replace(".", "").split())

def _pv_normalize_unit(value):
    raw = str(value or "").strip()
    lower = raw.lower()
    if lower in ("kg", "k", "kilo", "kilos"):      return "Kg"
    if lower in ("tn", "t", "ton", "tonelada", "toneladas"): return "Tn"
    if lower in ("un", "u", "unidad", "unidades"):  return "Un"
    if lower in ("l", "lt", "lts", "litro", "litros"): return "L"
    return raw or "Kg"

def _pv_guess_unit(product_name):
    name = product_name.lower()
    if any(w in name for w in ("diluyente","alcohol","liquido","líquido","aceite")): return "L"
    if any(w in name for w in ("probeta","probetero","cuchara","manguito","kalpur","noyo","pieza")): return "Un"
    return "Kg"

def _pv_safe_file(value):
    text = _pv_normalize_text(value).replace(" ", "_")
    return "".join(ch for ch in text if ch.isalnum() or ch in ("_","-")) or "sin_dato"

def _pv_split_multi(value):
    raw = str(value or "").strip()
    if not raw:
        return []
    parts = []
    for chunk in raw.replace("\n", ";").split(";"):
        text = chunk.strip()
        if text and text not in parts:
            parts.append(text)
    return parts

def _pv_parse_num(value):
    text = str(value or "").strip().replace(",", ".")
    if not text or text == "-":
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0

def _pv_parse_date(value):
    from datetime import date as _date, timedelta as _td
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            from datetime import datetime as _dt
            return _dt.strptime(text, fmt).date()
        except ValueError:
            pass
    try:
        serial = float(text)
        return _date(1899, 12, 30) + _td(days=serial)
    except ValueError:
        return None

def _pv_fmt_num(value):
    if abs(value - int(value)) < 0.000001:
        return str(int(value))
    return ("%.2f" % value).rstrip("0").rstrip(".")

def _pv_recalc_quality(provider_rows, psp_rows, today=None, start=None):
    """Recalcula nivel de calidad. provider_rows y psp_rows son dicts."""
    from datetime import date as _date, timedelta as _td
    today = today or _date.today()
    start = start or (today - _td(days=365))
    next_review = _date(today.year + 1, 1, 1)
    cond_review = next_review - _td(days=182)
    updated = []
    for prov in provider_rows:
        name = prov["nombre"].strip()
        groups = set(_pv_split_multi(prov.get("grupos", "")))
        received = observed = test_qty = 0.0
        for psp in psp_rows:
            if _pv_normalize_text(psp["proveedor"]) != _pv_normalize_text(name):
                continue
            if groups and psp.get("grupo","") not in groups:
                continue
            psp_date = _pv_parse_date(psp["fecha"])
            if not psp_date or psp_date < start or psp_date > today:
                continue
            rec = _pv_parse_num(psp["cant_recibida"])
            obs = sum(_pv_parse_num(v) for v in _pv_split_multi(psp.get("cant_observada","")))
            mot = _pv_normalize_text(psp.get("motivo",""))
            received += rec
            observed += obs
            if mot == "prueba":
                test_qty += obs
        row = dict(prov)
        row["cant_recibida"]  = _pv_fmt_num(received)
        row["cant_observada"] = _pv_fmt_num(observed)
        row["cant_prueba"]    = _pv_fmt_num(test_qty)
        if received == test_qty and received != 0:
            row["nivel"] = "A PRUEBA"
            row["valoracion"] = "1"
            row["vencimiento"] = "-"
        elif received == 0:
            row["nivel"] = "sin datos en el ultimo año"
            row["valoracion"] = "#DIV/0!"
            row["vencimiento"] = "-"
        else:
            val = (received - observed) / received
            pct = _pv_fmt_num(val * 100)
            row["valoracion"] = _pv_fmt_num(val)
            if val > 0.7:
                row["nivel"] = "APROBADO %s%%" % pct
                row["vencimiento"] = next_review.strftime("%d/%m/%Y")
            elif val > 0.4:
                row["nivel"] = "CONDICIONAL %s%%" % pct
                row["vencimiento"] = cond_review.strftime("%d/%m/%Y")
            else:
                row["nivel"] = "RECHAZADO %s%%" % pct
                row["vencimiento"] = "-"
        updated.append(row)
    return updated


def _pv_persist_quality(conn, updated_providers):
    """Escribe los campos calculados de calidad en _prov_proveedores."""
    for p in updated_providers:
        conn.execute(
            "UPDATE _prov_proveedores SET nivel=?, valoracion=?, cant_recibida=?, "
            "cant_observada=?, cant_prueba=?, vencimiento=? WHERE id=?",
            (p["nivel"], p["valoracion"], p["cant_recibida"],
             p["cant_observada"], p["cant_prueba"], p["vencimiento"], p["id"])
        )


def _pv_require_prov(user: dict = Depends(_get_auth_user)) -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        secs = [r[0] for r in conn.execute(
            "SELECT seccion FROM _permisos WHERE legajo=?", (user["legajo"],)
        ).fetchall()]
    finally:
        conn.close()
    if "proveedores" not in secs and not user["is_admin"]:
        raise HTTPException(403, "Sin permiso para módulo Proveedores")
    return user


# ── Helpers compartidos ────────────────────────────────────────────────────────

def _pv_all_providers(conn):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM _prov_proveedores ORDER BY nombre"
    ).fetchall()]

def _pv_all_psps(conn):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM _prov_psp ORDER BY fecha DESC"
    ).fetchall()]


# ── Grupos ─────────────────────────────────────────────────────────────────────

@app.get("/api/prov/grupos")
def prov_get_grupos(user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, nombre FROM _prov_grupos ORDER BY CAST(id AS INTEGER)"
        ).fetchall()]
    finally:
        conn.close()


@app.post("/api/prov/grupos")
async def prov_create_grupo(req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    gid  = str(body.get("id","")).strip()
    nombre = str(body.get("nombre","")).strip()
    if not gid or not nombre:
        raise HTTPException(400, "id y nombre son requeridos")
    conn = get_db()
    try:
        conn.execute("INSERT INTO _prov_grupos (id, nombre) VALUES (?,?)", (gid, nombre))
        conn.commit()
        return {"id": gid, "nombre": nombre}
    except sqlite3.IntegrityError:
        raise HTTPException(409, f"Ya existe un grupo con id {gid}")
    finally:
        conn.close()


@app.put("/api/prov/grupos/{gid}")
async def prov_update_grupo(gid: str, req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    nombre = str(body.get("nombre","")).strip()
    if not nombre:
        raise HTTPException(400, "nombre es requerido")
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM _prov_grupos WHERE id=?", (gid,)).fetchone():
            raise HTTPException(404, "Grupo no encontrado")
        conn.execute("UPDATE _prov_grupos SET nombre=? WHERE id=?", (nombre, gid))
        conn.commit()
        return {"id": gid, "nombre": nombre}
    finally:
        conn.close()


@app.delete("/api/prov/grupos/{gid}")
def prov_delete_grupo(gid: str, admin: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _prov_grupos WHERE id=?", (gid,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Unidades ───────────────────────────────────────────────────────────────────

@app.get("/api/prov/unidades")
def prov_get_unidades(user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, descripcion FROM _prov_unidades ORDER BY id"
        ).fetchall()]
    finally:
        conn.close()


@app.post("/api/prov/unidades")
async def prov_create_unidad(req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    uid  = _pv_normalize_unit(str(body.get("id","")).strip())
    desc = str(body.get("descripcion","")).strip()
    if not uid:
        raise HTTPException(400, "id es requerido")
    conn = get_db()
    try:
        conn.execute("INSERT INTO _prov_unidades (id, descripcion) VALUES (?,?)", (uid, desc))
        conn.commit()
        return {"id": uid, "descripcion": desc}
    except sqlite3.IntegrityError:
        raise HTTPException(409, f"Ya existe la unidad {uid}")
    finally:
        conn.close()


@app.delete("/api/prov/unidades/{uid}")
def prov_delete_unidad(uid: str, admin: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _prov_unidades WHERE id=?", (uid,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Proveedores ────────────────────────────────────────────────────────────────

@app.get("/api/prov/proveedores")
def prov_get_proveedores(
    eval_date: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    recalc: bool = Query(False),
    user: dict = Depends(_pv_require_prov),
):
    conn = get_db()
    try:
        providers = _pv_all_providers(conn)
        if recalc:
            psps = _pv_all_psps(conn)
            today = None
            if eval_date:
                try:
                    from datetime import date as _date
                    today = _date.fromisoformat(eval_date)
                except ValueError:
                    pass
            start = None
            if start_date:
                try:
                    from datetime import date as _date
                    start = _date.fromisoformat(start_date)
                except ValueError:
                    pass
            updated = _pv_recalc_quality(providers, psps, today, start)
            # Persist only si es el recalculo real (sin fechas elegidas a mano)
            if not eval_date and not start_date:
                _pv_persist_quality(conn, updated)
                conn.commit()
            return updated
        return providers
    finally:
        conn.close()


@app.post("/api/prov/proveedores")
async def prov_create_proveedor(req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    nombre = str(body.get("nombre","")).strip()
    if not nombre:
        raise HTTPException(400, "nombre es requerido")
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO _prov_proveedores (nombre, rubros, grupos, observaciones) VALUES (?,?,?,?)",
            (nombre,
             str(body.get("rubros","")),
             str(body.get("grupos","")),
             str(body.get("observaciones","")))
        )
        conn.commit()
        return {"id": cur.lastrowid, "nombre": nombre}
    finally:
        conn.close()


@app.put("/api/prov/proveedores/{pid}")
async def prov_update_proveedor(pid: int, req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM _prov_proveedores WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "Proveedor no encontrado")
        fields = {k: body[k] for k in ("nombre","rubros","grupos","observaciones") if k in body}
        if not fields:
            raise HTTPException(400, "Sin campos para actualizar")
        set_clause = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE _prov_proveedores SET {set_clause} WHERE id=?",
                     list(fields.values()) + [pid])
        conn.commit()
        return dict(conn.execute("SELECT * FROM _prov_proveedores WHERE id=?", (pid,)).fetchone())
    finally:
        conn.close()


@app.delete("/api/prov/proveedores/{pid}")
def prov_delete_proveedor(pid: int, admin: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _prov_proveedores WHERE id=?", (pid,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/prov/proveedores/print")
def prov_print_proveedores(
    eval_date: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    solo_aprobados: bool = Query(False),
    user: dict = Depends(_pv_require_prov),
):
    conn = get_db()
    try:
        providers = _pv_all_providers(conn)
        psps      = _pv_all_psps(conn)
    finally:
        conn.close()
    today = None
    if eval_date:
        try:
            from datetime import date as _date
            today = _date.fromisoformat(eval_date)
        except ValueError:
            pass
    start = None
    if start_date:
        try:
            from datetime import date as _date
            start = _date.fromisoformat(start_date)
        except ValueError:
            pass
    rows = _pv_recalc_quality(providers, psps, today, start)
    if solo_aprobados:
        rows = [r for r in rows if str(r.get("nivel","")).upper().startswith("APROBADO")]
    from datetime import date as _date, timedelta as _td
    eval_str = (today or _date.today()).strftime("%d/%m/%Y")
    start_str = (start or ((today or _date.today()) - _td(days=365))).strftime("%d/%m/%Y")

    def _nivel_color(nivel):
        n = nivel.lower()
        if "aprobado" in n:
            val_part = nivel.replace("APROBADO","").replace("%","").strip()
            try:
                if float(val_part) >= 100:
                    return "#2e7d32", "#e8f5e9"  # badge, row
            except Exception:
                pass
            return "#1b5e20", "#f9fbe7"
        if "condicional" in n: return "#0d47a1", "#e3f2fd"
        if "rechazado"   in n: return "#b71c1c", "#ffebee"
        return "#424242", "#f5f5f5"

    cols = ["nombre","rubros","nivel","vencimiento","cant_recibida","cant_observada","cant_prueba","observaciones"]
    labels = ["Proveedor","Rubro","Nivel de calidad","Próx. revisión","Cant. recibida","Cant. observada","Cant. prueba","Observaciones"]

    rows_html = ""
    for r in rows:
        badge_col, row_col = _nivel_color(r.get("nivel",""))
        cells = ""
        for i, c in enumerate(cols):
            val = r.get(c,"")
            if c == "nivel":
                cells += f'<td><span style="background:{badge_col};color:#fff;padding:2px 8px;border-radius:3px;font-size:0.85em">{val}</span></td>'
            else:
                cells += f"<td>{val}</td>"
        rows_html += f'<tr style="background:{row_col}">{cells}</tr>\n'

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Proveedores — {eval_str}</title>
<style>
@page{{size:A4 landscape;margin:12mm}}
*{{-webkit-print-color-adjust:exact!important;print-color-adjust:exact!important;font-family:Arial,sans-serif;font-size:11px}}
body{{margin:0;padding:0;background:#fff}}
.hdr{{background:#263238;color:#fff;padding:8px 12px;margin-bottom:0;border-bottom:4px solid #c62828}}
.hdr h1{{margin:0;font-size:16px}}
.hdr p{{margin:2px 0;font-size:10px;opacity:.8}}
table{{width:100%;border-collapse:collapse}}
th{{background:#37474f;color:#fff;padding:4px 6px;text-align:left}}
td{{padding:3px 6px;border-bottom:1px solid #e0e0e0;vertical-align:top}}
@media print{{*{{-webkit-print-color-adjust:exact!important;print-color-adjust:exact!important}}}}
</style></head><body>
<div class="hdr"><h1>Listado de Proveedores — Nivel de Calidad</h1>
<p>Período evaluado: {start_str} — {eval_str} &nbsp;|&nbsp; Generado: {_date.today().strftime("%d/%m/%Y")}{" &nbsp;|&nbsp; Solo aprobados" if solo_aprobados else ""}</p></div>
<table><thead><tr>{''.join(f"<th>{l}</th>" for l in labels)}</tr></thead>
<tbody>{rows_html}</tbody></table>
</body></html>"""
    from fastapi.responses import HTMLResponse
    return HTMLResponse(html)


# ── Productos ──────────────────────────────────────────────────────────────────

@app.get("/api/prov/productos")
def prov_get_productos(
    proveedor_id: Optional[int] = Query(None),
    grupo: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    user: dict = Depends(_pv_require_prov),
):
    conn = get_db()
    try:
        q = "SELECT * FROM _prov_productos WHERE 1=1"
        params: list = []
        if proveedor_id:
            q += " AND proveedor_id=?"
            params.append(proveedor_id)
        if grupo:
            q += " AND grupo=?"
            params.append(grupo)
        if search:
            q += " AND (nombre LIKE ? OR proveedor_nombre LIKE ? OR grupo LIKE ?)"
            s = f"%{search}%"
            params += [s, s, s]
        q += " ORDER BY nombre"
        return [dict(r) for r in conn.execute(q, params).fetchall()]
    finally:
        conn.close()


@app.post("/api/prov/productos")
async def prov_create_producto(req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    nombre = str(body.get("nombre","")).strip()
    if not nombre:
        raise HTTPException(400, "nombre es requerido")
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO _prov_productos (nombre,descripcion,rubro,grupo,proveedor_id,"
            "proveedor_nombre,cantidad_ref,etp,critico,unidad) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (nombre,
             str(body.get("descripcion","")),
             str(body.get("rubro","")),
             str(body.get("grupo","")),
             body.get("proveedor_id"),
             str(body.get("proveedor_nombre","")),
             str(body.get("cantidad_ref","")),
             str(body.get("etp","")),
             1 if body.get("critico") else 0,
             _pv_normalize_unit(str(body.get("unidad","Kg"))))
        )
        conn.commit()
        return dict(conn.execute("SELECT * FROM _prov_productos WHERE id=?", (cur.lastrowid,)).fetchone())
    finally:
        conn.close()


@app.put("/api/prov/productos/{pid}")
async def prov_update_producto(pid: int, req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM _prov_productos WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "Producto no encontrado")
        allowed = ("nombre","descripcion","rubro","grupo","proveedor_id",
                   "proveedor_nombre","cantidad_ref","etp","critico","unidad")
        fields = {k: body[k] for k in allowed if k in body}
        if "unidad" in fields:
            fields["unidad"] = _pv_normalize_unit(str(fields["unidad"]))
        if "critico" in fields:
            fields["critico"] = 1 if fields["critico"] else 0
        if not fields:
            raise HTTPException(400, "Sin campos para actualizar")
        set_clause = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE _prov_productos SET {set_clause} WHERE id=?",
                     list(fields.values()) + [pid])
        conn.commit()
        return dict(conn.execute("SELECT * FROM _prov_productos WHERE id=?", (pid,)).fetchone())
    finally:
        conn.close()


@app.delete("/api/prov/productos/{pid}")
def prov_delete_producto(pid: int, admin: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _prov_productos WHERE id=?", (pid,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── ETP ────────────────────────────────────────────────────────────────────────

@app.get("/api/prov/etp")
def prov_get_etp(user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT codigo,producto,revision,estado,detalle,pdf_path FROM _prov_etp ORDER BY codigo"
        ).fetchall()]
    finally:
        conn.close()


@app.post("/api/prov/etp")
async def prov_create_etp(req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    codigo = str(body.get("codigo","")).strip()
    if not codigo:
        raise HTTPException(400, "codigo es requerido")
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _prov_etp (codigo,producto,revision,estado,detalle,pdf_path) VALUES (?,?,?,?,?,?)",
            (codigo,
             str(body.get("producto","")),
             str(body.get("revision","")),
             str(body.get("estado","Vigente")),
             str(body.get("detalle","")),
             str(body.get("pdf_path","")))
        )
        conn.commit()
        return dict(conn.execute("SELECT * FROM _prov_etp WHERE codigo=?", (codigo,)).fetchone())
    except sqlite3.IntegrityError:
        raise HTTPException(409, f"Ya existe ETP {codigo}")
    finally:
        conn.close()


@app.put("/api/prov/etp/{codigo}")
async def prov_update_etp(codigo: str, req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    conn = get_db()
    try:
        if not conn.execute("SELECT codigo FROM _prov_etp WHERE codigo=?", (codigo,)).fetchone():
            raise HTTPException(404, "ETP no encontrada")
        allowed = ("producto","revision","estado","detalle","pdf_path")
        fields = {k: body[k] for k in allowed if k in body}
        if not fields:
            raise HTTPException(400, "Sin campos para actualizar")
        set_clause = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE _prov_etp SET {set_clause} WHERE codigo=?",
                     list(fields.values()) + [codigo])
        conn.commit()
        return dict(conn.execute("SELECT * FROM _prov_etp WHERE codigo=?", (codigo,)).fetchone())
    finally:
        conn.close()


@app.delete("/api/prov/etp/{codigo}")
def prov_delete_etp(codigo: str, admin: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        conn.execute("DELETE FROM _prov_etp WHERE codigo=?", (codigo,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/prov/etp/{codigo}/pdf")
def prov_etp_pdf(codigo: str, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        row = conn.execute("SELECT pdf_path FROM _prov_etp WHERE codigo=?", (codigo,)).fetchone()
    finally:
        conn.close()
    if not row or not row["pdf_path"]:
        raise HTTPException(404, "PDF no disponible")
    path = Path(row["pdf_path"])
    if not path.is_absolute():
        path = ROOT / "data" / row["pdf_path"]
    if not path.exists():
        raise HTTPException(404, "Archivo PDF no encontrado en disco")
    return FileResponse(str(path), media_type="application/pdf",
                        filename=path.name)


# ── PSP ────────────────────────────────────────────────────────────────────────

def _pv_recalc_and_save(conn):
    """Recalcula y persiste niveles de todos los proveedores."""
    providers = _pv_all_providers(conn)
    psps      = _pv_all_psps(conn)
    updated   = _pv_recalc_quality(providers, psps)
    _pv_persist_quality(conn, updated)


_PV_PSP_SELECT = """
    SELECT p.*, i.archivo AS archivo_vinculado, i.nombre_archivo AS nombre_archivo_informe
    FROM _prov_psp p LEFT JOIN _prov_informes i ON i.id = p.informe_id
"""


def _pv_psp_json(row) -> dict:
    data = dict(row)
    archivo = data.pop("archivo_vinculado")
    if archivo:
        data["archivo_informe"] = archivo
    return data


def _pv_psp_row(conn, psp_id: int):
    row = conn.execute(_PV_PSP_SELECT + " WHERE p.id = ?", (psp_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Registro PSP no encontrado")
    return row


def _pv_informe_fila(conn, informe_id: int):
    row = conn.execute("SELECT * FROM _prov_informes WHERE id = ?", (informe_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Informe de calidad no encontrado")
    return row


def _pv_informe_valor(value: str | None) -> str:
    return _uc.normalize("NFC", (value or "").strip()).casefold()


def _pv_informe_clave(data) -> tuple:
    return tuple(_pv_informe_valor(data[k]) for k in ("proveedor", "producto", "partida"))


def _pv_validar_vinculo(conn, informe_id, tanda) -> int:
    try:
        informe_id = int(informe_id)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "Informe inválido")
    informe = _pv_informe_fila(conn, informe_id)
    if _pv_informe_clave(informe) != _pv_informe_clave(tanda):
        raise HTTPException(409, "El informe corresponde a otro proveedor, producto o lote")
    return informe_id


@app.get("/api/prov/psp")
def prov_get_psp(
    proveedor:    Optional[str] = Query(None),
    producto:     Optional[str] = Query(None),
    fecha_desde:  Optional[str] = Query(None),
    fecha_hasta:  Optional[str] = Query(None),
    limit:        int           = Query(500),
    user: dict = Depends(_pv_require_prov),
):
    conn = get_db()
    try:
        q = _PV_PSP_SELECT + " WHERE 1=1"
        params: list = []
        if proveedor:
            q += " AND lower(p.proveedor) LIKE lower(?)"
            params.append(f"%{proveedor}%")
        if producto:
            q += " AND lower(p.producto) LIKE lower(?)"
            params.append(f"%{producto}%")
        if fecha_desde:
            q += " AND p.fecha >= ?"
            params.append(fecha_desde)
        if fecha_hasta:
            q += " AND p.fecha <= ?"
            params.append(fecha_hasta)
        q += " ORDER BY p.fecha DESC, p.id DESC LIMIT ?"
        params.append(limit)
        return [_pv_psp_json(r) for r in conn.execute(q, params)]
    finally:
        conn.close()


@app.get("/api/prov/psp/{psp_id}")
def prov_get_psp_one(psp_id: int, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        return _pv_psp_json(_pv_psp_row(conn, psp_id))
    finally:
        conn.close()


@app.post("/api/prov/psp")
async def prov_create_psp(req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    producto  = str(body.get("producto","")).strip()
    proveedor = str(body.get("proveedor","")).strip()
    fecha     = str(body.get("fecha","")).strip()
    if not producto or not proveedor or not fecha:
        raise HTTPException(400, "producto, proveedor y fecha son requeridos")
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        partida = str(body.get("partida") or "").strip()
        informe_id = body.get("informe_id")
        if informe_id is not None:
            informe_id = _pv_validar_vinculo(conn, informe_id, {
                "proveedor": proveedor, "producto": producto, "partida": partida,
            })
        cur = conn.execute(
            "INSERT INTO _prov_psp (producto,proveedor,grupo,etp,fecha,cant_recibida,unidad,"
            "cant_observada,motivo,tiene_remito,control_visual,tiene_informe,"
            "partida,remito,observaciones,archivo_informe,created_at,informe_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (producto, proveedor,
             str(body.get("grupo","")),
             str(body.get("etp","")),
             fecha,
             _pv_parse_num(body.get("cant_recibida",0)),
             _pv_normalize_unit(str(body.get("unidad","Kg"))),
             str(body.get("cant_observada","-")),
             str(body.get("motivo","-")),
             1 if body.get("tiene_remito", True) else 0,
             1 if body.get("control_visual", True) else 0,
             1 if informe_id is not None or body.get("tiene_informe", False) else 0,
             partida,
             str(body.get("remito","")),
             str(body.get("observaciones","")),
             "",
             datetime.now().isoformat(), informe_id)
        )
        new_id = cur.lastrowid
        _pv_recalc_and_save(conn)
        conn.commit()
        return _pv_psp_json(_pv_psp_row(conn, new_id))
    finally:
        conn.close()


@app.put("/api/prov/psp/{psp_id}")
async def prov_update_psp(psp_id: int, req: Request, user: dict = Depends(_pv_require_prov)):
    body = await req.json()
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        actual = _pv_psp_row(conn, psp_id)
        allowed = ("producto","proveedor","grupo","etp","fecha","cant_recibida","unidad",
                   "cant_observada","motivo","tiene_remito","control_visual","tiene_informe",
                   "partida","remito","observaciones")
        fields: dict = {}
        for k in allowed:
            if k not in body:
                continue
            if k == "unidad":
                fields[k] = _pv_normalize_unit(str(body[k]))
            elif k == "cant_recibida":
                fields[k] = _pv_parse_num(body[k])
            elif k in ("tiene_remito","control_visual","tiene_informe"):
                fields[k] = 1 if body[k] else 0
            else:
                fields[k] = str(body[k])
        tanda = {**dict(actual), **fields}
        if body.get("informe_id") is not None:
            fields["informe_id"] = _pv_validar_vinculo(conn, body["informe_id"], tanda)
            fields["archivo_informe"] = ""
            fields["tiene_informe"] = 1
        elif ("informe_id" in body or fields.get("tiene_informe") == 0
              or ((actual["informe_id"] or actual["archivo_informe"])
                  and _pv_informe_clave(actual) != _pv_informe_clave(tanda))):
            fields.update(informe_id=None, archivo_informe="", tiene_informe=0)
        if not fields:
            raise HTTPException(400, "Sin campos para actualizar")
        set_clause = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE _prov_psp SET {set_clause} WHERE id=?",
                     list(fields.values()) + [psp_id])
        _pv_recalc_and_save(conn)
        conn.commit()
        return _pv_psp_json(_pv_psp_row(conn, psp_id))
    finally:
        conn.close()


@app.delete("/api/prov/psp/{psp_id}")
def prov_delete_psp(psp_id: int, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _pv_psp_row(conn, psp_id)
        conn.execute("DELETE FROM _prov_psp WHERE id=?", (psp_id,))
        _pv_recalc_and_save(conn)
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def _pv_archivo_informe(archivo: str) -> Path:
    raiz = INFORMES_PSP.resolve()
    path = (raiz / archivo).resolve()
    if path == raiz or not path.is_relative_to(raiz):
        raise HTTPException(404, "Archivo no encontrado")
    return path


def _pv_servir_informe(archivo: str, nombre: str | None = None):
    if not archivo:
        raise HTTPException(404, "Sin informe adjunto")
    path = _pv_archivo_informe(archivo)
    if not path.is_file():
        raise HTTPException(404, "Archivo no encontrado en disco")
    import mimetypes
    tipo = mimetypes.guess_type(path.name)[0]
    vista_previa = tipo in {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp"}
    return FileResponse(
        path, media_type=tipo if vista_previa else "application/octet-stream",
        filename=nombre or path.name, content_disposition_type="inline" if vista_previa else "attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


async def _pv_leer_informe(file: UploadFile) -> bytes:
    limite = 20 * 1024 * 1024
    content = await file.read(limite + 1)
    if len(content) > limite:
        raise HTTPException(413, "Archivo demasiado grande (máximo 20 MB)")
    if not content:
        raise HTTPException(400, "El archivo está vacío")
    return content


def _pv_guardar_informe(conn, file: UploadFile, content: bytes, datos: dict) -> tuple[int, Path]:
    caracteres_invalidos = r'[\x00-\x1f\x7f<>:"/\\|?*]+'
    nombre = Path((file.filename or "").replace("\\", "/")).name
    nombre = re.sub(caracteres_invalidos, "_", nombre).strip(" .") or "informe"
    ruta_nombre = Path(nombre)
    ext = ruta_nombre.suffix.lower()
    if not ext[1:].isalnum() or len(ext) > 10:
        ext = ".bin"
        nombre = nombre[:180]
    else:
        nombre = ruta_nombre.stem[:180] + ruta_nombre.suffix
    carpeta = Path(_pv_safe_file(datos["proveedor"])[:80], _pv_safe_file(datos["producto"])[:80])
    partida = re.sub(caracteres_invalidos, "_", datos["partida"]).strip(" .")
    base = f"Partida-{partida[:36].rstrip(' .')}" if partida else secrets.token_hex(16)
    numero = 1
    while True:
        sufijo = f"-{numero}" if numero > 1 else ""
        archivo = (carpeta / f"{base}{sufijo}{ext}").as_posix()
        path = _pv_archivo_informe(archivo)
        # Un informe histórico puede seguir vinculado aunque falte su archivo en disco.
        if not _pv_informe_archivo_en_uso(conn, archivo):
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                dest = path.open("xb")
                break
            except FileExistsError:
                pass
        numero += 1
    if partida:
        nombre = path.name
    try:
        with dest:
            dest.write(content)
        informe_id = conn.execute("""
            INSERT INTO _prov_informes (proveedor, producto, partida, fecha, archivo, nombre_archivo, observaciones, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (datos["proveedor"], datos["producto"], datos["partida"], datos["fecha"], archivo, nombre,
              datos.get("observaciones", ""), datetime.now().isoformat())).lastrowid
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return informe_id, path


def _pv_informe_archivo_en_uso(conn, archivo: str) -> bool:
    return conn.execute("""
        SELECT 1 FROM _prov_informes WHERE archivo = ? COLLATE NOCASE
        UNION ALL SELECT 1 FROM _prov_psp WHERE archivo_informe = ? COLLATE NOCASE LIMIT 1
    """, (archivo, archivo)).fetchone() is not None


def _pv_informes_json(conn, rows) -> list[dict]:
    informes = {row["id"]: {**dict(row), "psp_ids": []} for row in rows}
    if informes:
        ph = ",".join("?" * len(informes))
        for r in conn.execute(
            f"SELECT informe_id, id FROM _prov_psp WHERE informe_id IN ({ph}) ORDER BY id", list(informes),
        ):
            informes[r["informe_id"]]["psp_ids"].append(r["id"])
    return list(informes.values())


@app.get("/api/prov/informes")
def prov_get_informes(
    proveedor: str | None = None,
    producto: str | None = None,
    partida: str | None = None,
    fecha_desde: date_cls | None = None,
    fecha_hasta: date_cls | None = None,
    limit: int = Query(30, ge=1, le=100),
    user: dict = Depends(_pv_require_prov),
):
    conn = get_db()
    try:
        conn.create_function("prov_clave", 1, _pv_informe_valor)
        filtros, params = [], []
        for col, valor in (("proveedor", proveedor), ("producto", producto), ("partida", partida)):
            if valor is not None:
                filtros.append(f"prov_clave({col}) = ?")
                params.append(_pv_informe_valor(valor))
        if fecha_desde:
            filtros.append("fecha >= ?")
            params.append(fecha_desde.isoformat())
        if fecha_hasta:
            filtros.append("fecha <= ?")
            params.append(fecha_hasta.isoformat())
        where = "WHERE " + " AND ".join(filtros) if filtros else ""
        rows = conn.execute(f"SELECT * FROM _prov_informes {where} ORDER BY fecha DESC, id DESC LIMIT ?",
                            [*params, limit]).fetchall()
        return _pv_informes_json(conn, rows)
    finally:
        conn.close()


@app.post("/api/prov/informes", status_code=201)
async def prov_create_informe(
    file: UploadFile = File(...),
    proveedor: str = Form(...),
    producto: str = Form(...),
    partida: str = Form(""),
    fecha: date_cls = Form(...),
    observaciones: str = Form(""),
    user: dict = Depends(_pv_require_prov),
):
    datos = {"proveedor": proveedor.strip(), "producto": producto.strip(), "partida": partida.strip(),
             "fecha": fecha.isoformat(), "observaciones": observaciones.strip()}
    if not datos["proveedor"] or not datos["producto"]:
        raise HTTPException(400, "Proveedor y producto son requeridos")
    content = await _pv_leer_informe(file)
    path = None
    conn = get_db()
    try:
        informe_id, path = _pv_guardar_informe(conn, file, content, datos)
        informe = _pv_informes_json(conn, [_pv_informe_fila(conn, informe_id)])[0]
        conn.commit()
        return informe
    except Exception:
        if path:
            path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()


@app.get("/api/prov/informes/{informe_id}")
def prov_get_informe(informe_id: int, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        return _pv_informes_json(conn, [_pv_informe_fila(conn, informe_id)])[0]
    finally:
        conn.close()


@app.get("/api/prov/informes/{informe_id}/archivo")
def prov_download_informe_compartido(informe_id: int, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        informe = _pv_informe_fila(conn, informe_id)
        return _pv_servir_informe(informe["archivo"], informe["nombre_archivo"])
    finally:
        conn.close()


@app.delete("/api/prov/informes/{informe_id}")
def prov_delete_informe_compartido(informe_id: int, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        informe = _pv_informe_fila(conn, informe_id)
        if conn.execute("SELECT 1 FROM _prov_psp WHERE informe_id = ?", (informe_id,)).fetchone():
            raise HTTPException(409, "El informe sigue vinculado a una o más tandas")
        archivo = informe["archivo"]
        conn.execute("DELETE FROM _prov_informes WHERE id = ?", (informe_id,))
        compartido = _pv_informe_archivo_en_uso(conn, archivo)
        conn.commit()
        if not compartido:
            try:
                _pv_archivo_informe(archivo).unlink(missing_ok=True)
            except (OSError, HTTPException) as exc:
                log.warning("No se pudo quitar el archivo del informe PSP %s: %s", informe_id, exc)
        return {"ok": True}
    finally:
        conn.close()


@app.post("/api/prov/psp/{psp_id}/informe")
async def prov_upload_informe(
    psp_id: int,
    file: UploadFile = File(...),
    partida: str = Form(""),
    user: dict = Depends(_pv_require_prov),
):
    content = await _pv_leer_informe(file)
    conn = get_db()
    path = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        datos = dict(_pv_psp_row(conn, psp_id))
        datos["partida"] = partida.strip() or datos["partida"] or ""
        informe_id, path = _pv_guardar_informe(conn, file, content, datos)
        conn.execute("""
            UPDATE _prov_psp SET tiene_informe = 1, partida = ?, informe_id = ?, archivo_informe = '' WHERE id = ?
        """, (datos["partida"], informe_id, psp_id))
        tanda = _pv_psp_json(_pv_psp_row(conn, psp_id))
        conn.commit()
        return {"ok": True, "archivo_informe": tanda["archivo_informe"], "informe_id": informe_id}
    except Exception:
        if path:
            path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()


@app.get("/api/prov/psp/{psp_id}/informe")
def prov_download_informe(psp_id: int, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        tanda = _pv_psp_json(_pv_psp_row(conn, psp_id))
        return _pv_servir_informe(tanda["archivo_informe"], tanda["nombre_archivo_informe"])
    finally:
        conn.close()


@app.delete("/api/prov/psp/{psp_id}/informe")
def prov_delete_informe(psp_id: int, user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        row = conn.execute("""
            UPDATE _prov_psp SET tiene_informe = 0, informe_id = NULL, archivo_informe = '' WHERE id = ?
        """, (psp_id,))
        if row.rowcount == 0:
            raise HTTPException(404, "Registro PSP no encontrado")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Relaciones (validación de integridad) ──────────────────────────────────────

@app.get("/api/prov/relaciones")
def prov_get_relaciones(user: dict = Depends(_pv_require_prov)):
    conn = get_db()
    try:
        providers = {
            str(r["id"]): r["nombre"]
            for r in conn.execute("SELECT id, nombre FROM _prov_proveedores").fetchall()
        }
        grupos = {
            r["id"]: r["nombre"]
            for r in conn.execute("SELECT id, nombre FROM _prov_grupos").fetchall()
        }
        productos = [dict(r) for r in conn.execute("SELECT * FROM _prov_productos").fetchall()]
    finally:
        conn.close()

    issues = []
    for p in productos:
        pid = p.get("proveedor_id")
        pnombre = p.get("proveedor_nombre","")
        if not pid:
            issues.append({"nivel":"Error","producto":p["nombre"],"detalle":"Sin proveedor asignado"})
            continue
        if str(pid) not in providers:
            issues.append({"nivel":"Error","producto":p["nombre"],
                           "proveedor_id":pid,
                           "detalle":f"Proveedor id={pid} no existe"})
        elif pnombre and _pv_normalize_text(pnombre) != _pv_normalize_text(providers[str(pid)]):
            issues.append({"nivel":"Aviso","producto":p["nombre"],
                           "proveedor_id":pid,
                           "detalle":f"Nombre proveedor no coincide: '{pnombre}' vs '{providers[str(pid)]}'"})
        grupo = p.get("grupo","")
        if grupo and grupo not in grupos:
            issues.append({"nivel":"Aviso","producto":p["nombre"],
                           "detalle":f"Grupo '{grupo}' no existe en tabla de grupos"})
    return {"issues": issues, "total": len(issues)}


# ── Sinterizado de horno de inducción (PG 851.06 / planilla PCS-PG851.06-A3) ──
# Una fila de _sinterizado por cada crisol que se desarma y se arma de nuevo. El
# frontend (frontend/js/sinterizado.js) la muestra como la planilla de campo:
# Hoja 1 (desarme), Hoja 2 (armado) y el registro de temperatura, mas el avance
# del procedimiento paso por paso.
#
#  * Toda la validacion esta aca: el frontend manda texto crudo (un "7,5" mal
#    tipeado termina en 400 con mensaje, no en un 500).
#  * Los pasos del procedimiento los firma el SERVIDOR: el cliente solo dice
#    cuales estan tildados, y quien/cuando se sella con el usuario logueado la
#    primera vez que pasan a hecho (no se puede firmar por otra persona).
#  * Dos personas pueden estar con la misma planilla (Produccion y Fusion firman
#    partes distintas): el PUT lleva la marca de la ultima modificacion que el
#    cliente vio y el UPDATE solo pisa si sigue siendo esa (sin esto, el que
#    guarda segundo borra en silencio lo del primero).
#  * Finalizada = congelada (es un registro de calidad): no se edita hasta
#    reabrirla, y no se anula. Reabrir es solo de administrador -- el resto del
#    equipo puede finalizar, pero deshacer eso queda para quien audita.
#  * Guardado automático: el frontend (sinterizado.js) manda un PUT del estado
#    completo del formulario después de cada cambio, con un debounce corto para
#    los campos de texto/número y sin espera para acciones puntuales (tildar un
#    paso, un click en el gráfico). El servidor no distingue ese PUT de uno
#    disparado por el botón "Guardar" -- es la misma ruta y las mismas reglas.
_SINTER_PASOS = ("desarme", "revoque", "manta", "antena_piso", "formaleta", "paredes", "sinterizado")
_SINTER_TIPOS_MARCA = ("espesor", "filtracion", "manta")
_SINTER_SECTORES = 8
# Las mediciones ("óvalos") ya no son 5 alturas fijas: la persona las crea con
# "Nueva medición", indicando a cuántos mm de la boca la está tomando. Tope
# generoso (no hay una razón de negocio para más) y un poco más que la
# profundidad del horno (1100mm, ver _SN_CRISOL en sinterizado.js) de margen
# para la altura en sí.
_SINTER_ALTURAS_MAX = 30
_SINTER_ALTURA_MAX_MM = 1200
# campo -> (tipo, maximo/largo, etiqueta para el mensaje de error)
_SINTER_CAMPOS = {
    "desarme_fecha":          ("fecha", None, "Fecha del desarme"),
    "coladas":                ("entero", 100000, "Cantidad de coladas"),
    "diametro_final":         ("numero", 10000, "Ø final"),
    "altura":                 ("numero", 10000, "Altura del crisol"),
    "altura_conicidad":       ("numero", 10000, "Altura de la conicidad"),
    "aspecto":                ("texto", 1000, "Aspecto general"),
    "espesor_min":            ("numero", 10000, "Espesor mínimo"),
    "filtraciones":           ("texto", 300, "Filtraciones"),
    "manta_oscura":           ("sino", None, "Manta oscura/quemada"),
    "foto":                   ("sino", None, "Se tomó fotografía"),
    "foto_archivo":           ("texto", 300, "Archivo de la fotografía"),
    "polvo":                  ("sino", None, "Polvo refractario en contacto con la manta"),
    "polvo_mm":               ("numero", 10000, "Cantidad de polvo (mm)"),
    "armado_fecha":           ("fecha", None, "Fecha del armado"),
    "antena_orificio_ok":     ("bool", None, "Orificio de la antena revisado (no demasiado grande)"),
    "formaleta_medidas":      ("texto", 200, "Medidas de la formaleta"),
    "formaleta_medidas_ok":   ("bool", None, "Medidas revisadas"),
    "formaleta_rebabado":     ("texto", 200, "Rebabado de la formaleta"),
    "formaleta_rebabado_ok":  ("bool", None, "Rebabado revisado"),
    "centrado_reviso":        ("texto", 100, "Revisó centrado"),
    "centrado_vb_fusion":     ("texto", 100, "V°B° Resp. de Fusión"),
    "centrado_vb_produccion": ("texto", 100, "V°B° Resp. de Producción"),
    "paredes_vb_produccion":  ("texto", 100, "V°B° colocación (Resp. de Producción)"),
    "observaciones":          ("texto", 4000, "Observaciones"),
}

# Las bolsas de refractario del paso 4 (piso/pared/corona) van aparte de
# _SINTER_CAMPOS: no son UN valor por planilla sino una LISTA por sección (0 a
# N bolsas, cada una con su producto y su lote), así que se validan y guardan
# como el resto de las listas (lecturas, alturas): JSON en su propia columna.
_SINTER_SECCIONES_BOLSA = ("piso", "pared", "corona")
_SINTER_BOLSAS_MAX_POR_SECCION = 30


def _sinter_bolsas_validar(v) -> dict:
    """{'piso'|'pared'|'corona': [{'cantidad': bolsas, 'producto': nombre,
    'lote': código de trazabilidad}]}. `producto` es el nombre tal cual lo
    eligió la persona (de la lista de Proveedores > Material Refractario, o
    escrito a mano si no está en la lista -- ver /api/sinterizados/
    productos-refractarios); no se guarda un id porque el catálogo de
    Proveedores puede cambiar y esto es un registro histórico."""
    if v is None:
        return {s: [] for s in _SINTER_SECCIONES_BOLSA}
    if not isinstance(v, dict):
        raise HTTPException(400, "Bolsas: formato inválido")
    out = {}
    for seccion in _SINTER_SECCIONES_BOLSA:
        crudas = v.get(seccion) or []
        if not isinstance(crudas, list) or len(crudas) > _SINTER_BOLSAS_MAX_POR_SECCION:
            raise HTTPException(400, f"Bolsas de {seccion}: demasiadas entradas (máximo {_SINTER_BOLSAS_MAX_POR_SECCION})")
        entradas = []
        for entrada in crudas:
            if not isinstance(entrada, dict):
                raise HTTPException(400, f"Bolsas de {seccion}: entrada inválida")
            cantidad = _sinter_numero(entrada.get("cantidad"), f"Cantidad de bolsas ({seccion})", 10000)
            if cantidad is None:
                raise HTTPException(400, f"Bolsas de {seccion}: falta la cantidad")
            producto = str(entrada.get("producto") or "").strip()
            if not producto:
                raise HTTPException(400, f"Bolsas de {seccion}: falta el producto")
            if len(producto) > 200:
                raise HTTPException(400, f"Bolsas de {seccion}: producto demasiado largo (máximo 200 caracteres)")
            lote = str(entrada.get("lote") or "").strip()
            if len(lote) > 100:
                raise HTTPException(400, f"Bolsas de {seccion}: lote demasiado largo (máximo 100 caracteres)")
            entradas.append({"cantidad": cantidad, "producto": producto, "lote": lote or None})
        out[seccion] = entradas
    return out


def _require_sinterizado(user: dict = Depends(_get_auth_user)) -> dict:
    """Login + permiso de la seccion 'sinterizado' (el admin pasa siempre)."""
    if user["is_admin"]:
        return user
    conn = sqlite3.connect(DB_PATH)
    try:
        ok = conn.execute(
            "SELECT 1 FROM _permisos WHERE legajo=? AND seccion='sinterizado'", (user["legajo"],)
        ).fetchone()
    finally:
        conn.close()
    if not ok:
        raise HTTPException(403, "No tenés permiso para la sección Sinterizado")
    return user


def _require_sinterizado_curva(user: dict = Depends(_get_auth_user)) -> dict:
    """Login + permiso 'sinterizado_curva' (el admin pasa siempre). Aparte de
    'sinterizado': verla es parte de ver la planilla, pero es UNA sola curva
    compartida por todas -- cambiarla afecta lo que ve todo el mundo."""
    if user["is_admin"]:
        return user
    conn = sqlite3.connect(DB_PATH)
    try:
        ok = conn.execute(
            "SELECT 1 FROM _permisos WHERE legajo=? AND seccion='sinterizado_curva'", (user["legajo"],)
        ).fetchone()
    finally:
        conn.close()
    if not ok:
        raise HTTPException(403, "No tenés permiso para editar la curva de referencia")
    return user


def _require_procedimientos_editar(user: dict = Depends(_get_auth_user)) -> dict:
    """Login + permiso 'procedimientos_editar' (el admin pasa siempre). Igual
    que 'sinterizado_curva': transversal a todas las secciones -- ver un
    procedimiento concreto se chequea aparte, con _proc_chequear_ver."""
    if user["is_admin"]:
        return user
    conn = sqlite3.connect(DB_PATH)
    try:
        ok = conn.execute(
            "SELECT 1 FROM _permisos WHERE legajo=? AND seccion='procedimientos_editar'", (user["legajo"],)
        ).fetchone()
    finally:
        conn.close()
    if not ok:
        raise HTTPException(403, "No tenés permiso para editar procedimientos")
    return user


def _sinter_numero(v, etiqueta: str, maximo: float, entero: bool = False):
    import math
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        n = float(v.strip().replace(",", ".")) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{etiqueta}: no es un número válido")
    if not math.isfinite(n) or n < 0 or n > maximo:
        raise HTTPException(400, f"{etiqueta}: tiene que estar entre 0 y {maximo:g}")
    if entero:
        if n != int(n):
            raise HTTPException(400, f"{etiqueta}: tiene que ser un número entero")
        return int(n)
    return round(n, 2)


def _sinter_fecha(v, etiqueta: str):
    v = ("" if v is None else str(v)).strip()
    if not v:
        return None
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, f"{etiqueta}: fecha inválida")
    return v


def _sinter_campos_validar(body: dict) -> dict:
    """Solo valida los campos que VINIERON (un PUT puede mandar un subconjunto)."""
    out = {}
    for campo, (tipo, extra, etiqueta) in _SINTER_CAMPOS.items():
        if campo not in body:
            continue
        v = body[campo]
        if tipo == "fecha":
            out[campo] = _sinter_fecha(v, etiqueta)
        elif tipo == "numero":
            out[campo] = _sinter_numero(v, etiqueta, extra)
        elif tipo == "entero":
            out[campo] = _sinter_numero(v, etiqueta, extra, entero=True)
        elif tipo == "bool":
            out[campo] = 1 if v in (True, 1, "1") else 0
        elif tipo == "sino":
            v = ("" if v is None else str(v)).strip().upper()
            if v not in ("", "SI", "NO"):
                raise HTTPException(400, f"{etiqueta}: tiene que ser SI o NO")
            out[campo] = v or None
        else:
            v = ("" if v is None else str(v)).strip()
            if len(v) > extra:
                raise HTTPException(400, f"{etiqueta}: máximo {extra} caracteres")
            out[campo] = v or None
    return out


def _sinter_lecturas_validar(v) -> list:
    import re
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > 300:
        raise HTTPException(400, "Registro de temperatura: lista inválida (máximo 300 lecturas)")
    out = []
    for i, it in enumerate(v, 1):
        if not isinstance(it, dict):
            raise HTTPException(400, f"Lectura {i}: formato inválido")
        hora = str(it.get("hora") or "").strip()
        if hora and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", hora):
            raise HTTPException(400, f"Lectura {i}: la hora tiene que ser HH:MM")
        pot = str(it.get("pot") or "").strip()
        if len(pot) > 20:
            raise HTTPException(400, f"Lectura {i}: potencia demasiado larga")
        temp = _sinter_numero(it.get("temp"), f"Lectura {i}: temperatura", 3000)
        obs = str(it.get("obs") or "").strip()
        if len(obs) > 300:
            raise HTTPException(400, f"Lectura {i}: observaciones demasiado largas (máximo 300)")
        if not (hora or pot or temp is not None or obs):
            continue
        out.append({"hora": hora, "pot": pot, "temp": temp, "obs": obs})
    return out


_SINTER_CURVA_MAX_PUNTOS = 100


def _sinter_curva_validar(v) -> list:
    """Lista de puntos [{'minuto', 'temp'}] de la curva de referencia del paso
    Sinterizado, ordenada por minuto. 'minuto' es tiempo TRANSCURRIDO desde el
    arranque (no hora de reloj: cada colada empieza a una hora distinta, y esto
    es un ejemplo a seguir, no el registro de ninguna colada en particular)."""
    if not isinstance(v, list) or len(v) > _SINTER_CURVA_MAX_PUNTOS:
        raise HTTPException(400, f"Curva de referencia: lista inválida (máximo {_SINTER_CURVA_MAX_PUNTOS} puntos)")
    out = []
    for i, it in enumerate(v, 1):
        if not isinstance(it, dict):
            raise HTTPException(400, f"Curva de referencia, punto {i}: formato inválido")
        minuto = _sinter_numero(it.get("minuto"), f"Curva de referencia, punto {i}: minuto", 10000)
        if minuto is None:
            raise HTTPException(400, f"Curva de referencia, punto {i}: falta el minuto")
        temp = _sinter_numero(it.get("temp"), f"Curva de referencia, punto {i}: temperatura", 3000)
        if temp is None:
            raise HTTPException(400, f"Curva de referencia, punto {i}: falta la temperatura")
        out.append({"minuto": minuto, "temp": temp})
    out.sort(key=lambda p: p["minuto"])
    return out


_SINTER_CURVA_RANGO_DEFECTO = 10.0  # °C de ancho de la banda de tolerancia alrededor de la curva


def _sinter_rango_validar(v) -> float:
    """Ancho (°C) de la banda de tolerancia dibujada alrededor de la curva de
    referencia. No viene o viene vacío -> el valor por defecto (no es un error:
    el rango es opcional, a diferencia de cada punto de la curva)."""
    rango = _sinter_numero(v, "Rango de la curva de referencia", 200)
    return rango if rango is not None else _SINTER_CURVA_RANGO_DEFECTO


def _sinter_flechas_validar(flechas, donde_prefijo) -> dict:
    """{'0'..'7': {'r': refractario_mm, 'p': polvo_mm}} de UNA medición. Reusado
    por el validador de PUT y por la migración de planillas del formato viejo."""
    if not isinstance(flechas, dict):
        raise HTTPException(400, "Mediciones: espesores inválidos")
    medidas = {}
    for k, par in flechas.items():
        if not str(k).isdigit() or int(k) >= _SINTER_SECTORES:
            raise HTTPException(400, "Mediciones: flecha inválida")
        if not isinstance(par, dict):
            par = {"r": par}  # formato antiguo (previo a refractario/polvo): un numero suelto = refractario
        if set(par) - {"r", "p"}:
            raise HTTPException(400, "Mediciones: cada flecha lleva solo refractario (r) y polvo (p)")
        donde = f"({donde_prefijo}, flecha {int(k) + 1})"
        r = _sinter_numero(par.get("r"), f"Espesor de refractario {donde}", 10000)
        p = _sinter_numero(par.get("p"), f"Espesor de polvo {donde}", 10000)
        entrada = {c: n for c, n in (("r", r), ("p", p)) if n is not None}
        if entrada:
            medidas[str(int(k))] = entrada
    return medidas


# Antes de "Nueva medición" había 5 alturas fijas (arriba/medio_alto/medio/
# medio_bajo/abajo) guardadas como marcas.medidas = {nivel: {flecha: {...}}}.
# Una planilla vieja que todavía tenga ese formato (no manda "alturas") se
# migra UNA vez, repartiendo esas 5 vistas en las alturas de referencia que
# usa el dibujo del crisol (_SN_CRISOL en sinterizado.js: 0 a 1100mm).
_SINTER_ALTURAS_LEGADO = {"arriba": 0, "medio_alto": 275, "medio": 550, "medio_bajo": 825, "abajo": 1100}


def _sinter_alturas_migrar_legado(medidas_viejas) -> list:
    if not isinstance(medidas_viejas, dict):
        return []
    out = []
    for nivel, mm in _SINTER_ALTURAS_LEGADO.items():
        flechas = medidas_viejas.get(nivel)
        if isinstance(flechas, dict) and flechas:
            out.append({"mm": mm, "medidas": _sinter_flechas_validar(flechas, f"altura {mm}mm")})
    return out


def _sinter_marcas_validar(v) -> dict:
    """{'perfil': [{x, y, t, a}], 'alturas': [{'mm': .., 'medidas': {flecha: {'r':.., 'p':..}}}]}

    `perfil` son los puntos de color sobre el dibujo del crisol (rojo = espesor
    minimo, verde = filtraciones, azul = manta oscura), cada uno con el ángulo
    (0 a 359) al que se lo marcó -- es lo que permite, al girar el perfil con el
    slider, mostrar de frente los que caen cerca del ángulo actual y atenuar los
    que están del otro lado. `alturas` son las mediciones ("óvalos") que la
    persona va creando con "Nueva medición": cada una a una altura en mm desde
    la boca, con el espesor medido (refractario y polvo, en mm) en cada una de
    sus 8 flechas."""
    import math
    if v is None:
        return {"perfil": [], "alturas": []}
    if not isinstance(v, dict):
        raise HTTPException(400, "Marcas del gráfico: formato inválido")
    perfil = []
    puntos = v.get("perfil") or []
    if not isinstance(puntos, list) or len(puntos) > 300:
        raise HTTPException(400, "Marcas del gráfico: demasiados puntos (máximo 300)")
    for pt in puntos:
        if not isinstance(pt, dict) or pt.get("t") not in _SINTER_TIPOS_MARCA:
            raise HTTPException(400, "Marcas del gráfico: punto inválido")
        try:
            x, y = float(pt.get("x")), float(pt.get("y"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Marcas del gráfico: coordenada inválida")
        if not (math.isfinite(x) and math.isfinite(y)) or not (0 <= x <= 100 and 0 <= y <= 110):
            raise HTTPException(400, "Marcas del gráfico: punto fuera del dibujo")
        try:
            angulo = float(pt.get("a", 0) or 0)
        except (TypeError, ValueError):
            raise HTTPException(400, "Marcas del gráfico: ángulo inválido")
        if not math.isfinite(angulo) or not (0 <= angulo < 360):
            raise HTTPException(400, "Marcas del gráfico: ángulo inválido (0 a 359)")
        perfil.append({"x": round(x, 1), "y": round(y, 1), "t": pt["t"], "a": round(angulo)})
    crudas = v.get("alturas")
    if crudas is None:
        crudas = _sinter_alturas_migrar_legado(v.get("medidas"))
    if not isinstance(crudas, list) or len(crudas) > _SINTER_ALTURAS_MAX:
        raise HTTPException(400, f"Mediciones: demasiadas alturas (máximo {_SINTER_ALTURAS_MAX})")
    alturas = []
    for entrada in crudas:
        if not isinstance(entrada, dict):
            raise HTTPException(400, "Mediciones: entrada inválida")
        mm = _sinter_numero(entrada.get("mm"), "Altura de la medición (mm)", _SINTER_ALTURA_MAX_MM)
        if mm is None:
            raise HTTPException(400, "Mediciones: falta la altura (mm)")
        medidas = _sinter_flechas_validar(entrada.get("medidas") or {}, f"altura {mm:g}mm")
        alturas.append({"mm": mm, "medidas": medidas})
    alturas.sort(key=lambda a: a["mm"])
    return {"perfil": perfil, "alturas": alturas}


def _sinter_pasos_aplicar(previos: dict, nuevos, user: dict, ahora: datetime) -> dict:
    """`nuevos` = {clave: True} con los tildados. Los que ya estaban hechos
    conservan su firma original; los recien tildados se firman con `user`."""
    if not isinstance(nuevos, dict):
        raise HTTPException(400, "Pasos del procedimiento: formato inválido")
    for clave in nuevos:
        if clave not in _SINTER_PASOS:
            raise HTTPException(400, f"Paso desconocido: {clave}")
    out = {}
    for clave in _SINTER_PASOS:
        if nuevos.get(clave) is True:
            out[clave] = previos.get(clave) or {
                "por_legajo": user["legajo"], "por_nombre": user["nombre"], "en": ahora.isoformat(),
            }
    return out


def _sinter_json(txt, defecto):
    try:
        v = json.loads(txt) if txt else None
    except (TypeError, ValueError):
        v = None
    return defecto if v is None else v


def _sinter_alturas_normalizar(sid: int, m: dict) -> list:
    """Para el GET: 'alturas' tal cual quedaron guardadas, o migradas al vuelo si
    la planilla es de antes de "Nueva medición" (ver _sinter_alturas_migrar_legado).
    No hace falta re-guardar para que se vean migradas -- el próximo PUT sí las
    persiste ya en el formato nuevo. `foto` no se guarda en esta columna -- se
    calcula mirando el disco (ver _sinter_foto_path), como el resto de esta
    función: una proyección para mostrar, no un dato que el cliente mande."""
    alturas = m.get("alturas")
    if alturas is None:
        alturas = _sinter_alturas_migrar_legado(m.get("medidas"))
    if not isinstance(alturas, list):
        return []
    out = []
    for entrada in alturas:
        if not isinstance(entrada, dict) or not isinstance(entrada.get("mm"), (int, float)):
            continue
        flechas = entrada.get("medidas")
        medidas = {k: (v if isinstance(v, dict) else {"r": v}) for k, v in flechas.items()} if isinstance(flechas, dict) else {}
        mm = entrada["mm"]
        out.append({"mm": mm, "medidas": medidas, "foto": _sinter_foto_path(sid, round(mm)).exists()})
    out.sort(key=lambda a: a["mm"])
    return out


def _sinter_dict(r) -> dict:
    d = dict(r)
    d["lecturas"] = _sinter_json(d.get("lecturas"), [])
    m = _sinter_json(d.get("marcas"), {})
    if not isinstance(m, dict):
        m = {}
    perfil = [p if isinstance(p, dict) and "a" in p else {**p, "a": 0} for p in (m.get("perfil") or []) if isinstance(p, dict)]
    d["marcas"] = {"perfil": perfil, "alturas": _sinter_alturas_normalizar(d["id"], m)}
    d["pasos"] = _sinter_json(d.get("pasos"), {})
    bolsas = _sinter_json(d.get("bolsas"), {})
    d["bolsas"] = {s: (bolsas.get(s) if isinstance(bolsas, dict) and isinstance(bolsas.get(s), list) else []) for s in _SINTER_SECCIONES_BOLSA}
    return d


def _sinter_resumen(r) -> dict:
    """Fila liviana para la lista y el indicador (sin lecturas, marcas ni bolsas)."""
    d = _sinter_dict(r)
    temps = [x["temp"] for x in d["lecturas"] if x.get("temp") is not None]
    d["temp_max"] = max(temps) if temps else None
    d["pasos_hechos"] = len(d["pasos"])
    d["pasos_total"] = len(_SINTER_PASOS)
    del d["lecturas"], d["marcas"], d["bolsas"]
    return d


def _sinter_get(conn, sid: int):
    r = conn.execute("SELECT * FROM _sinterizado WHERE id=? AND estado<>'anulado'", (sid,)).fetchone()
    if not r:
        raise HTTPException(404, "Sinterizado no encontrado")
    return r


@app.get("/api/sinterizados/productos-refractarios")
def get_sinter_productos_refractarios(user: dict = Depends(_require_sinterizado)):
    """Catálogo de Proveedores filtrado a la categoría de refractarios, para
    sugerir en las bolsas de piso (paso 4) y pared/corona (paso 6) -- solo id y
    nombre, no el resto de los datos de Proveedores (evaluación, informes,
    etc.), así no hace falta tener el permiso de ese módulo para elegir un
    producto acá. Es una sugerencia (datalist en el frontend), no una lista
    cerrada: el campo producto de cada bolsa admite texto libre si no está en
    el catálogo."""
    conn = get_db()
    try:
        grupo = conn.execute("SELECT id FROM _prov_grupos WHERE nombre LIKE '%efractari%' LIMIT 1").fetchone()
        if not grupo:
            return []
        rows = conn.execute(
            "SELECT id, nombre FROM _prov_productos WHERE grupo=? ORDER BY nombre", (grupo["id"],)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _sinter_curva_ref_actual(conn) -> dict:
    r = conn.execute(
        "SELECT puntos, rango, cambiado_por_nombre, cambiado_en FROM _sinter_curva_ref ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not r:
        return {"puntos": [], "rango": _SINTER_CURVA_RANGO_DEFECTO, "cambiado_por_nombre": None, "cambiado_en": None}
    return {"puntos": json.loads(r["puntos"] or "[]"), "rango": r["rango"] if r["rango"] is not None else _SINTER_CURVA_RANGO_DEFECTO,
            "cambiado_por_nombre": r["cambiado_por_nombre"], "cambiado_en": r["cambiado_en"]}


@app.get("/api/sinterizados/curva-referencia")
def get_sinter_curva_referencia(user: dict = Depends(_require_sinterizado)):
    """Curva de referencia del paso Sinterizado: UNA sola, compartida por
    todas las planillas (ver _sinter_curva_ref_actual) -- se muestra como
    ejemplo a seguir, superpuesta a la curva real de cada colada. Verla es
    parte de ver la pestaña (mismo permiso 'sinterizado'); para EDITARLA hace
    falta 'sinterizado_curva' (ver el PUT de acá abajo)."""
    conn = get_db()
    try:
        return _sinter_curva_ref_actual(conn)
    finally:
        conn.close()


@app.put("/api/sinterizados/curva-referencia")
async def put_sinter_curva_referencia(req: Request, user: dict = Depends(_require_sinterizado_curva)):
    body = await req.json()
    puntos = _sinter_curva_validar(body.get("puntos"))
    rango = _sinter_rango_validar(body.get("rango"))
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _sinter_curva_ref (puntos, rango, cambiado_por_legajo, cambiado_por_nombre, cambiado_en) VALUES (?,?,?,?,?)",
            (json.dumps(puntos, ensure_ascii=False), rango, user["legajo"], user["nombre"], datetime.now().isoformat())
        )
        conn.commit()
        return _sinter_curva_ref_actual(conn)
    finally:
        conn.close()


@app.get("/api/sinterizados")
def get_sinterizados(user: dict = Depends(_require_sinterizado)):
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM _sinterizado WHERE estado<>'anulado' ORDER BY id DESC").fetchall()
        return [_sinter_resumen(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/sinterizados/{sid}")
def get_sinterizado(sid: int, user: dict = Depends(_require_sinterizado)):
    conn = get_db()
    try:
        return _sinter_dict(_sinter_get(conn, sid))
    finally:
        conn.close()


@app.post("/api/sinterizados")
def post_sinterizado(user: dict = Depends(_require_sinterizado)):
    ahora = datetime.now()
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO _sinterizado (estado, desarme_fecha, creado_por_legajo, creado_por_nombre, creado_en, "
            "modificado_por_legajo, modificado_por_nombre, modificado_en) VALUES ('en_curso',?,?,?,?,?,?,?)",
            (ahora.strftime("%Y-%m-%d"), user["legajo"], user["nombre"], ahora.isoformat(),
             user["legajo"], user["nombre"], ahora.isoformat())
        )
        conn.commit()
        return _sinter_dict(_sinter_get(conn, cur.lastrowid))
    finally:
        conn.close()


@app.put("/api/sinterizados/{sid}")
async def put_sinterizado(sid: int, req: Request, user: dict = Depends(_require_sinterizado)):
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    base = body.get("modificado_en")
    if not base or not isinstance(base, str):
        raise HTTPException(400, "Falta modificado_en (la marca de la versión que se está editando)")
    campos = _sinter_campos_validar(body)
    if "lecturas" in body:
        campos["lecturas"] = json.dumps(_sinter_lecturas_validar(body["lecturas"]), ensure_ascii=False)
    if "marcas" in body:
        campos["marcas"] = json.dumps(_sinter_marcas_validar(body["marcas"]), ensure_ascii=False)
    if "bolsas" in body:
        campos["bolsas"] = json.dumps(_sinter_bolsas_validar(body["bolsas"]), ensure_ascii=False)
    estado_nuevo = body.get("estado")
    if estado_nuevo is not None and estado_nuevo not in ("en_curso", "finalizado"):
        raise HTTPException(400, "Estado inválido")
    ahora = datetime.now()
    conn = get_db()
    try:
        actual = _sinter_get(conn, sid)
        reabre = actual["estado"] == "finalizado" and estado_nuevo == "en_curso"
        if reabre and not user["is_admin"]:
            raise HTTPException(403, "Solo un administrador puede reabrir una planilla finalizada")
        if actual["estado"] == "finalizado" and not reabre:
            raise HTTPException(409, "FINALIZADA: la planilla está finalizada; reabrila para editarla")
        if "pasos" in body:
            campos["pasos"] = json.dumps(
                _sinter_pasos_aplicar(_sinter_json(actual["pasos"], {}), body["pasos"], user, ahora),
                ensure_ascii=False)
        if estado_nuevo:
            campos["estado"] = estado_nuevo
            if estado_nuevo == "finalizado":
                campos["finalizado_por_nombre"] = user["nombre"]
                campos["finalizado_en"] = ahora.isoformat()
            else:
                campos["finalizado_por_nombre"] = None
                campos["finalizado_en"] = None
        campos["modificado_por_legajo"] = user["legajo"]
        campos["modificado_por_nombre"] = user["nombre"]
        campos["modificado_en"] = ahora.isoformat()
        sets = ", ".join(f"{c}=?" for c in campos)
        # compare-and-swap: solo pisa si nadie guardo desde que este cliente leyo
        cur = conn.execute(
            f"UPDATE _sinterizado SET {sets} WHERE id=? AND modificado_en=?",
            (*campos.values(), sid, base)
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise HTTPException(409, "CONFLICTO: otra persona modificó esta planilla mientras la editabas")
        conn.commit()
        return _sinter_dict(_sinter_get(conn, sid))
    finally:
        conn.close()


@app.delete("/api/sinterizados/{sid}")
def delete_sinterizado(sid: int, user: dict = Depends(_require_sinterizado)):
    """Anula (no borra: es un registro de calidad). Solo una planilla en curso."""
    ahora = datetime.now()
    conn = get_db()
    try:
        actual = _sinter_get(conn, sid)
        if actual["estado"] != "en_curso":
            raise HTTPException(409, "Solo se puede anular una planilla en curso; reabrila primero")
        conn.execute(
            "UPDATE _sinterizado SET estado='anulado', modificado_por_legajo=?, modificado_por_nombre=?, modificado_en=? WHERE id=?",
            (user["legajo"], user["nombre"], ahora.isoformat(), sid)
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Fotos de las mediciones de sinterizado ────────────────────────────────────
# Una foto por medición (identificada por su mm, ya único dentro de la
# planilla), en disco -- no en la fila de _sinterizado ni en el JSON de
# marcas, mismo patrón que INFORMES_PSP. No tocan modificado_en: son un canal
# aparte del guardado automático de la planilla, así que no compiten por su
# marca de versión ni necesitan choque de ediciones propio.
def _sinter_no_congelada_exigir(conn, sid: int) -> None:
    """La planilla no puede estar finalizada -- mismo criterio que cualquier
    otra edición. A propósito NO exige que la medición (mm) ya exista en
    'alturas': el guardado automático de la planilla es asíncrono (ver
    sinterizado.js), y crear la medición y subirle la foto casi seguido no
    tiene por qué esperar a que ese PUT haya terminado. Una foto para un mm
    que después nunca se guarda queda huérfana (ver _snQuitarAltura en el
    frontend, que borra la foto al borrar la medición)."""
    actual = _sinter_get(conn, sid)
    if actual["estado"] == "finalizado":
        raise HTTPException(409, "FINALIZADA: la planilla está finalizada; reabrila para editar sus fotos")


@app.post("/api/sinterizados/{sid}/alturas/{mm}/foto")
async def post_sinter_foto(sid: int, mm: int, file: UploadFile = File(...), user: dict = Depends(_require_sinterizado)):
    conn = get_db()
    try:
        _sinter_no_congelada_exigir(conn, sid)
    finally:
        conn.close()
    content = await file.read()
    if not content:
        raise HTTPException(400, "Archivo vacío")
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, "Foto demasiado grande (máximo 15 MB)")
    path = _sinter_foto_path(sid, mm)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {"ok": True}


@app.get("/api/sinterizados/{sid}/alturas/{mm}/foto")
def get_sinter_foto(sid: int, mm: int, user: dict = Depends(_require_sinterizado)):
    conn = get_db()
    try:
        _sinter_get(conn, sid)  # 404 si la planilla no existe (no anulada)
    finally:
        conn.close()
    path = _sinter_foto_path(sid, mm)
    if not path.exists():
        raise HTTPException(404, "Sin foto para esta medición")
    return FileResponse(str(path), media_type="image/jpeg")


@app.delete("/api/sinterizados/{sid}/alturas/{mm}/foto")
def delete_sinter_foto(sid: int, mm: int, user: dict = Depends(_require_sinterizado)):
    conn = get_db()
    try:
        _sinter_no_congelada_exigir(conn, sid)
    finally:
        conn.close()
    _sinter_foto_path(sid, mm).unlink(missing_ok=True)
    return {"ok": True}


# Foto de modelo subida desde la app (celular o PC) -- mismo patrón de 3
# endpoints que la foto de medición de sinterizado arriba (POST/GET/DELETE,
# un slot fijo por clave, sin guardar nada en la fila de la base). Se sirve
# con auth (no es una URL pública como /api/fotos/modelos/{filename}, que
# apunta al share de solo lectura) porque el archivo vive en el disco de la
# app, no en un recurso ya público.
#
# "Eliminar" de alguien sin ser admin NO borra el archivo: lo oculta y deja
# registro de quién y cuándo (ver _dato_oculto_marcar) -- pedido explícito,
# para poder restaurar un error de un operario. Solo el admin borra de
# verdad (y de paso limpia cualquier registro de ocultamiento viejo, que ya
# no tendría sentido sin el archivo). Una foto oculta sigue invisible para
# cualquiera que no sea admin (el GET le devuelve 404 igual que si no
# existiera); el admin la sigue viendo, para poder restaurarla o confirmarla.
def _dato_oculto_get(conn: sqlite3.Connection, tipo: str, clave: int):
    return conn.execute(
        "SELECT oculta_por_legajo, oculta_en FROM _dato_oculto WHERE tipo=? AND clave=?",
        (tipo, clave),
    ).fetchone()


def _dato_oculto_info(conn: sqlite3.Connection, tipo: str, clave: int) -> Optional[dict]:
    """Para mostrarle al admin quién ocultó una foto y cuándo (ver GET
    /api/modelos/{id} y GET /api/piezas/{id} -- se resuelve ahí, no en el GET
    de la imagen en sí, que solo necesita saber si está oculta o no."""
    fila = _dato_oculto_get(conn, tipo, clave)
    if not fila:
        return None
    nombre = conn.execute(
        "SELECT nombre FROM _usuarios WHERE legajo=?", (fila["oculta_por_legajo"],)
    ).fetchone()
    return {"por": nombre[0] if nombre else None, "en": fila["oculta_en"]}


def _dato_oculto_marcar(conn: sqlite3.Connection, tipo: str, clave: int, legajo: int) -> None:
    conn.execute(
        "INSERT INTO _dato_oculto (tipo, clave, oculta_por_legajo, oculta_en) VALUES (?,?,?,?) "
        "ON CONFLICT(tipo, clave) DO UPDATE SET oculta_por_legajo=excluded.oculta_por_legajo, "
        "oculta_en=excluded.oculta_en",
        (tipo, clave, legajo, datetime.now().isoformat()),
    )
    conn.commit()


def _dato_oculto_quitar(conn: sqlite3.Connection, tipo: str, clave: int) -> None:
    conn.execute("DELETE FROM _dato_oculto WHERE tipo=? AND clave=?", (tipo, clave))
    conn.commit()


@app.post("/api/modelos/{codigo}/foto_subida")
async def post_modelo_foto_subida(codigo: int, file: UploadFile = File(...), user: dict = Depends(_get_auth_user)):
    content = await file.read()
    if not content:
        raise HTTPException(400, "Archivo vacío")
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, "Foto demasiado grande (máximo 15 MB)")
    path = _modelo_foto_subida_path(codigo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    conn = get_db()
    try:
        _dato_oculto_quitar(conn, "modelo", codigo)  # foto nueva: el ocultamiento viejo ya no aplica
    finally:
        conn.close()
    return {"ok": True}


@app.get("/api/modelos/{codigo}/foto_subida")
def get_modelo_foto_subida(codigo: int, user: dict = Depends(_get_auth_user)):
    path = _modelo_foto_subida_path(codigo)
    if not path.exists():
        raise HTTPException(404, "Sin foto subida para este modelo")
    if not user["is_admin"]:
        conn = get_db()
        try:
            if _dato_oculto_get(conn, "modelo", codigo):
                raise HTTPException(404, "Sin foto subida para este modelo")
        finally:
            conn.close()
    return FileResponse(str(path), media_type="image/jpeg")


@app.delete("/api/modelos/{codigo}/foto_subida")
def delete_modelo_foto_subida(codigo: int, user: dict = Depends(_get_auth_user)):
    if user["is_admin"]:
        _modelo_foto_subida_path(codigo).unlink(missing_ok=True)
        conn = get_db()
        try:
            _dato_oculto_quitar(conn, "modelo", codigo)
        finally:
            conn.close()
        return {"ok": True, "eliminada": True}
    conn = get_db()
    try:
        _dato_oculto_marcar(conn, "modelo", codigo, user["legajo"])
    finally:
        conn.close()
    return {"ok": True, "oculta": True}


@app.post("/api/modelos/{codigo}/foto_subida/restaurar")
def restaurar_modelo_foto_subida(codigo: int, user: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        _dato_oculto_quitar(conn, "modelo", codigo)
    finally:
        conn.close()
    return {"ok": True}


# Foto de la pieza ya terminada -- mismo patrón otra vez (ocultar en vez de
# borrar si quien elimina no es admin). No tiene equivalente en Access (ver
# FOTOS_PIEZAS arriba).
@app.post("/api/piezas/{pieza_id}/foto")
async def post_pieza_foto(pieza_id: int, file: UploadFile = File(...), user: dict = Depends(_get_auth_user)):
    content = await file.read()
    if not content:
        raise HTTPException(400, "Archivo vacío")
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, "Foto demasiado grande (máximo 15 MB)")
    path = _pieza_foto_path(pieza_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    conn = get_db()
    try:
        _dato_oculto_quitar(conn, "pieza", pieza_id)
    finally:
        conn.close()
    return {"ok": True}


@app.get("/api/piezas/fotos_disponibles")
def get_piezas_fotos_disponibles(
    pieza: list[Annotated[int, Field(ge=1)]] = Query(min_length=1, max_length=200),
    user: dict = Depends(_get_auth_user),
) -> dict[int, list[str]]:
    ids = list(dict.fromkeys(pieza))
    conn = get_db()
    try:
        fotos = {pieza_id: [f"/api/piezas/{pieza_id}/foto"] for pieza_id in ids
                 if _pieza_foto_path(pieza_id).is_file() and not _dato_oculto_get(conn, "pieza", pieza_id)}
        # La ficha de la pieza abre el primer modelo según este mismo orden.
        modelo_por_pieza = {}
        for modelo in _modelos_de_piezas_access(ids):
            modelo_por_pieza.setdefault(modelo["pieza_id"], modelo["códigomodelo"])
        por_modelo = _fotos_modelos_access(modelo_por_pieza.values())
        urls_por_modelo = {}
        for modelo_id in set(modelo_por_pieza.values()):
            urls = []
            for foto in por_modelo.get(modelo_id, []):
                nombre = foto["enlacefotomodelo"]
                if nombre and nombre not in (".", "..") and not any(c in nombre for c in "/\\:"):
                    urls.append("/api/fotos/modelos/" + urllib.parse.quote(nombre, safe=""))
            if _modelo_foto_subida_path(modelo_id).is_file() and not _dato_oculto_get(conn, "modelo", modelo_id):
                urls.append(f"/api/modelos/{modelo_id}/foto_subida")
            urls_por_modelo[modelo_id] = list(dict.fromkeys(urls))
        for pieza_id, modelo_id in modelo_por_pieza.items():
            if urls_por_modelo[modelo_id]:
                fotos.setdefault(pieza_id, []).extend(urls_por_modelo[modelo_id])
        return fotos
    finally:
        conn.close()


@app.get("/api/piezas/{pieza_id}/foto")
def get_pieza_foto(pieza_id: int, user: dict = Depends(_get_auth_user)):
    path = _pieza_foto_path(pieza_id)
    if not path.exists():
        raise HTTPException(404, "Sin foto para esta pieza")
    if not user["is_admin"]:
        conn = get_db()
        try:
            if _dato_oculto_get(conn, "pieza", pieza_id):
                raise HTTPException(404, "Sin foto para esta pieza")
        finally:
            conn.close()
    return FileResponse(str(path), media_type="image/jpeg")


@app.delete("/api/piezas/{pieza_id}/foto")
def delete_pieza_foto(pieza_id: int, user: dict = Depends(_get_auth_user)):
    if user["is_admin"]:
        _pieza_foto_path(pieza_id).unlink(missing_ok=True)
        conn = get_db()
        try:
            _dato_oculto_quitar(conn, "pieza", pieza_id)
        finally:
            conn.close()
        return {"ok": True, "eliminada": True}
    conn = get_db()
    try:
        _dato_oculto_marcar(conn, "pieza", pieza_id, user["legajo"])
    finally:
        conn.close()
    return {"ok": True, "oculta": True}


@app.post("/api/piezas/{pieza_id}/foto/restaurar")
def restaurar_pieza_foto(pieza_id: int, user: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        _dato_oculto_quitar(conn, "pieza", pieza_id)
    finally:
        conn.close()
    return {"ok": True}


# Peso real (medido) de la pieza terminada -- mismo patrón de ocultar en vez
# de borrar que la foto. Distinto de NombreDePiezas.pesoestablecido (el peso
# teórico que ya traía Access): este es el valor real que se pesa al cargar
# la foto de pieza terminada, cuando todavía no hay uno cargado.
@app.post("/api/piezas/{pieza_id}/peso_real")
async def post_pieza_peso_real(pieza_id: int, request: Request, user: dict = Depends(_get_auth_user)):
    body = await request.json()
    try:
        peso_kg = float(body.get("peso_kg"))
    except (TypeError, ValueError):
        raise HTTPException(400, "peso_kg inválido")
    if not (peso_kg > 0) or peso_kg > 10000:
        raise HTTPException(400, "peso_kg fuera de rango")
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO _pieza_peso_real (pieza_id, peso_kg, cargado_por_legajo, cargado_en) VALUES (?,?,?,?) "
            "ON CONFLICT(pieza_id) DO UPDATE SET peso_kg=excluded.peso_kg, "
            "cargado_por_legajo=excluded.cargado_por_legajo, cargado_en=excluded.cargado_en",
            (pieza_id, peso_kg, user["legajo"], datetime.now().isoformat()),
        )
        conn.commit()
        _dato_oculto_quitar(conn, "pieza_peso", pieza_id)
    finally:
        conn.close()
    return {"ok": True, "peso_kg": peso_kg}


@app.delete("/api/piezas/{pieza_id}/peso_real")
def delete_pieza_peso_real(pieza_id: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        if user["is_admin"]:
            conn.execute("DELETE FROM _pieza_peso_real WHERE pieza_id=?", (pieza_id,))
            conn.commit()
            _dato_oculto_quitar(conn, "pieza_peso", pieza_id)
            return {"ok": True, "eliminado": True}
        _dato_oculto_marcar(conn, "pieza_peso", pieza_id, user["legajo"])
        return {"ok": True, "oculto": True}
    finally:
        conn.close()


@app.post("/api/piezas/{pieza_id}/peso_real/restaurar")
def restaurar_pieza_peso_real(pieza_id: int, user: dict = Depends(_require_admin)):
    conn = get_db()
    try:
        _dato_oculto_quitar(conn, "pieza_peso", pieza_id)
        fila = conn.execute(
            "SELECT peso_kg FROM _pieza_peso_real WHERE pieza_id=?", (pieza_id,)
        ).fetchone()
    finally:
        conn.close()
    return {"ok": True, "peso_kg": fila["peso_kg"] if fila else None}


# ── Procedimientos (módulo general: contenido editable tipo blog, por bloques)
# Fase 1 del plan: solo backend (tablas + endpoints). El contenido es JSON
# {blocks:[{type,data},...]} tipo Editor.js -- el backend valida la FORMA
# (lista blanca de tipos, tamaño), nunca el detalle interno de cada bloque
# (eso es responsabilidad del Tool del frontend que lo arma). "Ver" un
# procedimiento se resuelve por 'seccion_ver' (independiente del permiso
# 'procedimientos_editar', que es transversal para EDITAR cualquiera) -- así
# un módulo nuevo puede enganchar su propio procedimiento sin pedir un
# permiso nuevo ni un endpoint nuevo, solo guardando su sección en esa columna.
_PROC_TIPOS_BLOQUE = {
    "header", "paragraph", "list", "table", "ficha", "pasos", "callout", "imagen", "grafico", "diagrama",
    # 'anexo': como 'ficha' (clave/valor), pero con 'nombre' -- ese nombre es a
    # la vez el título de la tarjeta Y la palabra clave que el frontend busca
    # en el resto del texto del procedimiento para ofrecer un link que abre
    # su ficha en una ventana chica (ver _procEnlazarTexto en procedimientos.js).
    "anexo",
}
_PROC_MAX_BLOQUES = 500
_PROC_MAX_BYTES = 3_000_000

# Extensiones admitidas para el bloque 'imagen' (que a pesar del nombre
# también cubre PDF y otros adjuntos -- el frontend decide cómo mostrar cada
# uno según esta misma extensión: <img> para los de imagen, un link de
# descarga para el resto). El file_id (uuid4/hex) no lleva la extensión, así
# que el GET la busca con un glob (PROC_IMG_DIR/{pid}/{file_id}.*) en vez de
# asumir '.jpg' como antes de que este bloque aceptara más que fotos.
_PROC_ARCHIVO_TIPOS = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "gif": "image/gif", "webp": "image/webp", "pdf": "application/pdf",
}


_PROC_GET_SELECT = (
    "SELECT p.*, COALESCE(t.requiere_aprobacion, 1) as requiere_aprobacion "
    "FROM _procedimientos p LEFT JOIN _procedimientos_tipos t ON t.id = p.tipo_id "
)


def _proc_get(conn, pid: int):
    r = conn.execute(_PROC_GET_SELECT + "WHERE p.id=? AND p.estado<>'archivado'", (pid,)).fetchone()
    if not r:
        raise HTTPException(404, "Procedimiento no encontrado")
    return r


def _proc_get_by_codigo(conn, codigo: str):
    r = conn.execute(_PROC_GET_SELECT + "WHERE p.codigo=? AND p.estado<>'archivado'", (codigo,)).fetchone()
    if not r:
        raise HTTPException(404, "Procedimiento no encontrado")
    return r


def _proc_dict(r, incluir_borrador: bool = True) -> dict:
    """incluir_borrador=False (quien solo puede VER, no editar) saca el
    CONTENIDO del borrador en curso -- son cambios todavía no aprobados, no
    es para cualquiera. El resto de los campos de borrador (estado, motivo,
    quién, cuándo) sí quedan visibles para todo el que puede ver el
    documento: no es un secreto que haya un cambio pendiente, solo el
    contenido de ese cambio.

    requiere_aprobacion viene ya resuelto por el JOIN de _proc_get/
    _proc_get_by_codigo (default 1 si el documento no tiene tipo_id) --
    acá solo se normaliza a bool para que el frontend no tenga que cruzar
    el catálogo de tipos a mano para decidir el texto del modal de guardado."""
    d = dict(r)
    d["contenido"] = json.loads(d["contenido"] or "{}")
    d["metadatos"] = json.loads(d["metadatos"]) if d.get("metadatos") else None
    d["borrador_contenido"] = json.loads(d["borrador_contenido"]) if d.get("borrador_contenido") else None
    d["requiere_aprobacion"] = bool(d.get("requiere_aprobacion", 1))
    if not incluir_borrador:
        d["borrador_contenido"] = None
        d["borrador_titulo"] = None
    return d


def _proc_actualizar_referencias_codigo(conn, codigo_viejo: str, codigo_nuevo: str):
    """Un anexo tipo 'procedimiento' guarda el código del procedimiento al
    que apunta (procedimientoCodigo) -- si ese código cambia, los anexos de
    TODOS los demás procedimientos que lo referenciaban quedarían mirando a
    nada. Recorre contenido Y borrador_contenido de cada fila (el vínculo
    puede estar en cualquiera de los dos) y los corrige -- mismo patrón que
    la migración única de arranque que convierte fichas viejas a anexo.
    Mecánico, no cuenta como una edición propia de ESOS procedimientos: no
    toca modificado_por/en ni genera una versión en su historial, para no
    romperle el optimistic lock a quien los esté editando en este momento."""
    for _r in conn.execute("SELECT id, contenido, borrador_contenido FROM _procedimientos").fetchall():
        for _col in ("contenido", "borrador_contenido"):
            _raw = _r[_col]
            if not _raw:
                continue
            _cont = json.loads(_raw)
            _cambio = False
            for _b in _cont.get("blocks") or []:
                _d = _b.get("data")
                if _b.get("type") == "anexo" and isinstance(_d, dict) and _d.get("tipo") == "procedimiento" and _d.get("procedimientoCodigo") == codigo_viejo:
                    _d["procedimientoCodigo"] = codigo_nuevo
                    _cambio = True
            if _cambio:
                conn.execute(f"UPDATE _procedimientos SET {_col}=? WHERE id=?", (json.dumps(_cont, ensure_ascii=False), _r["id"]))


def _proc_tiene_seccion(conn, legajo: int, seccion: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM _permisos WHERE legajo=? AND seccion=?", (legajo, seccion)).fetchone())


def _proc_puede_editar(conn, user: dict) -> bool:
    return bool(user["is_admin"] or _proc_tiene_seccion(conn, user["legajo"], "procedimientos_editar"))


def _proc_puede_ver(conn, row, user: dict) -> bool:
    """Admin o 'procedimientos_editar' siempre puede ver (tiene que poder ver
    lo que edita). Si no, hace falta tener la sección de 'seccion_ver' (y si
    esa columna es NULL, nadie sin esos dos permisos puede ver el documento
    -- un procedimiento sin sección asignada todavía es, en los hechos, un
    borrador). Recibe la conexión ya abierta -- la usan tanto el chequeo de
    UN procedimiento (_proc_chequear_ver) como el listado de TODOS
    (get_procedimientos), que la necesitan por fila sin abrir una conexión
    nueva cada vez."""
    if _proc_puede_editar(conn, user):
        return True
    sec = row["seccion_ver"]
    return bool(sec and _proc_tiene_seccion(conn, user["legajo"], sec))


def _proc_chequear_ver(row, user: dict) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        ok = _proc_puede_ver(conn, row, user)
    finally:
        conn.close()
    if not ok:
        raise HTTPException(403, "No tenés permiso para ver este procedimiento")


def _proc_contenido_validar(v) -> dict:
    if not isinstance(v, dict):
        raise HTTPException(400, "Contenido: formato inválido")
    bloques = v.get("blocks")
    if not isinstance(bloques, list) or len(bloques) > _PROC_MAX_BLOQUES:
        raise HTTPException(400, f"Contenido: lista de bloques inválida (máximo {_PROC_MAX_BLOQUES})")
    for i, b in enumerate(bloques, 1):
        if not isinstance(b, dict) or not isinstance(b.get("type"), str) or not isinstance(b.get("data"), dict):
            raise HTTPException(400, f"Bloque {i}: formato inválido")
        if b["type"] not in _PROC_TIPOS_BLOQUE:
            raise HTTPException(400, f"Bloque {i}: tipo '{b['type']}' desconocido")
    if len(json.dumps(v, ensure_ascii=False).encode("utf-8")) > _PROC_MAX_BYTES:
        raise HTTPException(400, "El contenido es demasiado grande (máximo 3 MB)")
    return v


def _proc_seccion_validar(v):
    """None (sin sección -- solo ve admin/editor) o una de _ALL_SECCIONES."""
    if v is None:
        return None
    sec = str(v).strip()
    if not sec:
        return None
    if sec not in _ALL_SECCIONES:
        raise HTTPException(400, f"Sección '{sec}' inválida")
    return sec


def _proc_metadatos_validar(v):
    if v is None:
        return None
    if not isinstance(v, dict):
        raise HTTPException(400, "Metadatos: formato inválido")
    return v


def _proc_tipo_validar(conn, v):
    """None (sin tipo asignado -- válido, ver _procedimientos_tipos) o el id
    de un tipo que exista de verdad en el catálogo."""
    if v is None:
        return None
    try:
        tid = int(v)
    except (TypeError, ValueError):
        raise HTTPException(400, "tipo_id inválido")
    if not conn.execute("SELECT 1 FROM _procedimientos_tipos WHERE id=?", (tid,)).fetchone():
        raise HTTPException(400, f"No existe ningún tipo de documento con id {tid}")
    return tid


def _proc_tipo_dict(r) -> dict:
    return {"id": r["id"], "sigla": r["sigla"], "nombre": r["nombre"],
            "requiere_aprobacion": bool(r["requiere_aprobacion"]) if "requiere_aprobacion" in r.keys() else True,
            "modificado_por_nombre": r["modificado_por_nombre"], "modificado_en": r["modificado_en"]}


def _proc_limpiar_huerfanos(proc_id: int, contenido: dict) -> None:
    """Housekeeping, nunca puede hacer fallar un guardado: borra imágenes en
    disco que ya no están referenciadas en el contenido nuevo, con un margen
    de 10 minutos para no pisar un upload recién hecho que todavía no se
    guardó en el cuerpo del documento. Un fileId puede vivir en 'imagen'
    (reemplaza el data entero), en un anexo (genérico: lista 'archivos'; tipo
    'archivo': uno solo en 'archivo') o en cada paso de un bloque 'pasos'
    (lista 'archivos') -- si esto no barre los tres, un archivo en uso se
    borra solo a los 10 minutos."""
    try:
        referenciadas = set()
        for b in (contenido.get("blocks") or []):
            if not isinstance(b, dict):
                continue
            d = b.get("data") or {}
            tipo = b.get("type")
            if tipo == "imagen":
                referenciadas.add(d.get("fileId"))
            elif tipo == "anexo":
                archivo_unico = d.get("archivo") or {}
                referenciadas.add(archivo_unico.get("fileId"))
                for a in (d.get("archivos") or []):
                    if isinstance(a, dict):
                        referenciadas.add(a.get("fileId"))
            elif tipo == "pasos":
                for p in (d.get("pasos") or []):
                    if not isinstance(p, dict):
                        continue
                    for a in (p.get("archivos") or []):
                        if isinstance(a, dict):
                            referenciadas.add(a.get("fileId"))
        referenciadas.discard(None)
        carpeta = PROC_IMG_DIR / str(proc_id)
        if not carpeta.exists():
            return
        margen = _time.time() - 600
        for f in carpeta.iterdir():
            if f.stem not in referenciadas and f.stat().st_mtime < margen:
                f.unlink(missing_ok=True)
    except Exception:
        pass


@app.get("/api/procedimientos")
def get_procedimientos(user: dict = Depends(_get_auth_user)):
    """Listado liviano para la sub-pestaña «Biblioteca» de la pestaña
    fusionada «Documentos» (ver el permiso de página 'documentos' en
    _ALL_SECCIONES -- eso gatea que el ÍTEM DEL MENÚ aparezca; una vez
    adentro, CADA fila se filtra sola por su propio seccion_ver, así que no
    hace falta ningún otro chequeo acá: ya es el mismo criterio que el GET
    de un procedimiento individual)."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT p.id, p.codigo, p.titulo, p.seccion_ver, p.modificado_por_nombre, p.modificado_en, "
            "p.tipo_id, t.sigla AS tipo_sigla, t.nombre AS tipo_nombre "
            "FROM _procedimientos p LEFT JOIN _procedimientos_tipos t ON t.id = p.tipo_id "
            "WHERE p.estado<>'archivado' ORDER BY p.titulo"
        ).fetchall()
        return [dict(r) for r in rows if _proc_puede_ver(conn, r, user)]
    finally:
        conn.close()


@app.get("/api/procedimientos/tipos")
def get_procedimientos_tipos(user: dict = Depends(_get_auth_user)):
    """Catálogo de tipos de documento (PE/PG + lo que se vaya cargando a
    mano) -- solo requiere login, igual que el resto de lo que hace falta
    para simplemente MOSTRAR un documento (ver get_procedimientos). Declarado
    ANTES de /api/procedimientos/{pid} a propósito: si quedara después, esa
    ruta con 'pid' le ganaría el matching a 'tipos' y esto nunca se
    alcanzaría (mismo motivo por el que /por-codigo/{codigo} también va
    antes)."""
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM _procedimientos_tipos ORDER BY sigla").fetchall()
        return [_proc_tipo_dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/procedimientos/tipos")
async def post_procedimiento_tipo(req: Request, user: dict = Depends(_require_procedimientos_editar)):
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    sigla = str(body.get("sigla") or "").strip()
    if not sigla or len(sigla) > 20:
        raise HTTPException(400, "Sigla obligatoria (máximo 20 caracteres)")
    nombre = str(body.get("nombre") or "").strip()
    if not nombre or len(nombre) > 200:
        raise HTTPException(400, "Nombre obligatorio (máximo 200 caracteres)")
    requiere_aprobacion = 1 if body.get("requiere_aprobacion", True) else 0
    ahora = datetime.now().isoformat()
    conn = get_db()
    try:
        try:
            cur = conn.execute(
                "INSERT INTO _procedimientos_tipos (sigla, nombre, requiere_aprobacion, creado_por_legajo, creado_por_nombre, creado_en, "
                "modificado_por_legajo, modificado_por_nombre, modificado_en) VALUES (?,?,?,?,?,?,?,?,?)",
                (sigla, nombre, requiere_aprobacion, user["legajo"], user["nombre"], ahora, user["legajo"], user["nombre"], ahora)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"Ya existe un tipo de documento con la sigla '{sigla}'")
        conn.commit()
        return _proc_tipo_dict(conn.execute("SELECT * FROM _procedimientos_tipos WHERE id=?", (cur.lastrowid,)).fetchone())
    finally:
        conn.close()


@app.put("/api/procedimientos/tipos/{tid}")
async def put_procedimiento_tipo(tid: int, req: Request, user: dict = Depends(_require_procedimientos_editar)):
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    sigla = str(body.get("sigla") or "").strip()
    if not sigla or len(sigla) > 20:
        raise HTTPException(400, "Sigla obligatoria (máximo 20 caracteres)")
    nombre = str(body.get("nombre") or "").strip()
    if not nombre or len(nombre) > 200:
        raise HTTPException(400, "Nombre obligatorio (máximo 200 caracteres)")
    requiere_aprobacion = 1 if body.get("requiere_aprobacion", True) else 0
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM _procedimientos_tipos WHERE id=?", (tid,)).fetchone():
            raise HTTPException(404, "Tipo de documento no encontrado")
        ahora = datetime.now().isoformat()
        try:
            conn.execute(
                "UPDATE _procedimientos_tipos SET sigla=?, nombre=?, requiere_aprobacion=?, modificado_por_legajo=?, modificado_por_nombre=?, modificado_en=? WHERE id=?",
                (sigla, nombre, requiere_aprobacion, user["legajo"], user["nombre"], ahora, tid)
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            raise HTTPException(409, f"Ya existe un tipo de documento con la sigla '{sigla}'")
        conn.commit()
        return _proc_tipo_dict(conn.execute("SELECT * FROM _procedimientos_tipos WHERE id=?", (tid,)).fetchone())
    finally:
        conn.close()


@app.delete("/api/procedimientos/tipos/{tid}")
def delete_procedimiento_tipo(tid: int, user: dict = Depends(_require_procedimientos_editar)):
    """Bloquea la eliminación si algún documento (archivado o no -- da igual,
    sigue siendo una referencia) todavía lo tiene asignado (confirmado con
    el usuario): hay que reasignarles otro tipo primero, nunca queda un
    documento con un tipo "fantasma"."""
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM _procedimientos_tipos WHERE id=?", (tid,)).fetchone():
            raise HTTPException(404, "Tipo de documento no encontrado")
        en_uso = conn.execute("SELECT COUNT(*) AS n FROM _procedimientos WHERE tipo_id=?", (tid,)).fetchone()["n"]
        if en_uso:
            raise HTTPException(409, f"No se puede eliminar: hay {en_uso} documento(s) con este tipo asignado")
        conn.execute("DELETE FROM _procedimientos_tipos WHERE id=?", (tid,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/procedimientos/por-codigo/{codigo}")
def get_procedimiento_por_codigo(codigo: str, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        r = _proc_get_by_codigo(conn, codigo)
        _proc_chequear_ver(r, user)
        return _proc_dict(r, incluir_borrador=_proc_puede_editar(conn, user))
    finally:
        conn.close()


@app.get("/api/procedimientos/{pid}")
def get_procedimiento(pid: int, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        _proc_chequear_ver(r, user)
        return _proc_dict(r, incluir_borrador=_proc_puede_editar(conn, user))
    finally:
        conn.close()


@app.post("/api/procedimientos")
async def post_procedimiento(req: Request, user: dict = Depends(_require_procedimientos_editar)):
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    codigo = str(body.get("codigo") or "").strip()
    if not codigo or len(codigo) > 100:
        raise HTTPException(400, "Código obligatorio (máximo 100 caracteres)")
    titulo = str(body.get("titulo") or "").strip()
    if not titulo or len(titulo) > 300:
        raise HTTPException(400, "Título obligatorio (máximo 300 caracteres)")
    seccion_ver = _proc_seccion_validar(body.get("seccion_ver"))
    metadatos = _proc_metadatos_validar(body.get("metadatos"))
    _contenido_crudo = body.get("contenido")
    contenido = _proc_contenido_validar(_contenido_crudo if _contenido_crudo is not None else {"blocks": []})
    # Revisión inicial (pedido explícito del usuario: "Rev.000" al crear) --
    # 0 si no se manda, para no romper a quien todavía no la conoce.
    _revision_cruda = body.get("revision")
    if _revision_cruda is None:
        _revision_cruda = 0
    try:
        revision = int(_revision_cruda)
    except (TypeError, ValueError):
        raise HTTPException(400, "Revisión inválida (tiene que ser un número entero)")
    if revision < 0 or revision > 999:
        raise HTTPException(400, "Revisión inválida (entre 0 y 999)")
    ahora = datetime.now().isoformat()
    conn = get_db()
    try:
        tipo_id = _proc_tipo_validar(conn, body.get("tipo_id"))
        try:
            cur = conn.execute(
                "INSERT INTO _procedimientos (codigo, titulo, seccion_ver, metadatos, contenido, revision, tipo_id, "
                "creado_por_legajo, creado_por_nombre, creado_en, modificado_por_legajo, modificado_por_nombre, modificado_en) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (codigo, titulo, seccion_ver, json.dumps(metadatos, ensure_ascii=False) if metadatos else None,
                 json.dumps(contenido, ensure_ascii=False), revision, tipo_id, user["legajo"], user["nombre"], ahora,
                 user["legajo"], user["nombre"], ahora)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"Ya existe un procedimiento con el código '{codigo}'")
        conn.commit()
        return _proc_dict(_proc_get(conn, cur.lastrowid))
    finally:
        conn.close()


@app.put("/api/procedimientos/{pid}")
async def put_procedimiento(pid: int, req: Request, user: dict = Depends(_require_procedimientos_editar)):
    """Solo campos ADMINISTRATIVOS (seccion_ver/metadatos/codigo/tipo_id) --
    'titulo' y 'contenido' ya NO se aceptan acá: todo cambio de contenido
    pasa por el flujo de borrador + aprobación (ver post_procedimiento_borrador
    y compañía), pedido explícito del usuario para que la aprobación de otro
    editor sea un control real y no algo que cualquiera pueda saltear
    pegándole directo a este endpoint. 'codigo' es el identificador estable
    que otros módulos (y los anexos tipo 'procedimiento' de otros
    documentos) guardan como string -- al cambiarlo,
    _proc_actualizar_referencias_codigo corrige esas referencias en la misma
    transacción, para que no quede ningún vínculo mirando a un código que ya
    no existe. 'tipo_id' acepta null explícito (sacarle el tipo asignado)."""
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    if "titulo" in body or "contenido" in body:
        raise HTTPException(400, "El título y el contenido se editan por el flujo de borrador (POST .../borrador), no por acá")
    base = body.get("modificado_en")
    if not base or not isinstance(base, str):
        raise HTTPException(400, "Falta modificado_en (la marca de la versión que se está editando)")
    conn = get_db()
    try:
        actual = _proc_get(conn, pid)  # 404 si no existe / está archivado
        campos = {}
        if "seccion_ver" in body:
            campos["seccion_ver"] = _proc_seccion_validar(body["seccion_ver"])
        if "metadatos" in body:
            md = _proc_metadatos_validar(body["metadatos"])
            campos["metadatos"] = json.dumps(md, ensure_ascii=False) if md else None
        if "tipo_id" in body:
            campos["tipo_id"] = _proc_tipo_validar(conn, body["tipo_id"])
        codigo_viejo = actual["codigo"]
        codigo_nuevo = None
        if "codigo" in body:
            codigo_nuevo = str(body["codigo"] or "").strip()
            if not codigo_nuevo or len(codigo_nuevo) > 100:
                raise HTTPException(400, "Código obligatorio (máximo 100 caracteres)")
            if codigo_nuevo != codigo_viejo:
                campos["codigo"] = codigo_nuevo
        if not campos:
            raise HTTPException(400, "Nada para actualizar (seccion_ver, metadatos, tipo_id y/o codigo)")
        ahora = datetime.now().isoformat()
        campos["modificado_por_legajo"] = user["legajo"]
        campos["modificado_por_nombre"] = user["nombre"]
        campos["modificado_en"] = ahora
        sets = ", ".join(f"{c}=?" for c in campos)
        try:
            cur = conn.execute(
                f"UPDATE _procedimientos SET {sets} WHERE id=? AND modificado_en=? AND estado<>'archivado'",
                (*campos.values(), pid, base)
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            raise HTTPException(409, f"Ya existe un procedimiento con el código '{codigo_nuevo}'")
        if cur.rowcount != 1:
            conn.rollback()
            raise HTTPException(409, "CONFLICTO: otra persona modificó este procedimiento mientras lo editabas")
        if "codigo" in campos:
            _proc_actualizar_referencias_codigo(conn, codigo_viejo, codigo_nuevo)
        conn.commit()
        return _proc_dict(_proc_get(conn, pid))
    finally:
        conn.close()


@app.post("/api/procedimientos/{pid}/borrador")
def post_procedimiento_borrador(pid: int, user: dict = Depends(_require_procedimientos_editar)):
    """"Modificar": arranca un borrador copiando el título/contenido
    PUBLICADOS. Si ya hay uno 'editando', lo retoma tal cual (no lo pisa
    con una copia nueva -- perdería lo que ya se escribió). Si ya está
    'pendiente_aprobacion', el propio autor lo puede retomar igual --
    "Seguir editando" (pedido explícito: mandarlo a revisión y recién ahí
    notar algo para corregir no tenía otra salida que descartarlo entero) --
    sin perder lo que ya había escrito, solo vuelve a 'editando' y limpia lo
    que era específico del envío (motivo, fecha). Para cualquier otra
    persona sigue siendo 409: hay que aprobarlo o rechazarlo antes."""
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        estado = r["borrador_estado"]
        if estado == "pendiente_aprobacion":
            if r["borrador_por_legajo"] != user["legajo"]:
                raise HTTPException(409, "Ya hay un borrador pendiente de aprobación -- hay que aprobarlo o rechazarlo antes de modificar de nuevo")
            ahora = datetime.now().isoformat()
            conn.execute(
                "UPDATE _procedimientos SET borrador_estado='editando', borrador_motivo=NULL, "
                "borrador_motivo_rechazo=NULL, borrador_enviado_en=NULL, borrador_modificado_en=? WHERE id=?",
                (ahora, pid)
            )
            conn.commit()
            return _proc_dict(_proc_get(conn, pid))
        if estado != "editando":
            ahora = datetime.now().isoformat()
            conn.execute(
                "UPDATE _procedimientos SET borrador_estado='editando', borrador_titulo=?, borrador_contenido=?, "
                "borrador_motivo=NULL, borrador_motivo_rechazo=NULL, borrador_por_legajo=?, borrador_por_nombre=?, "
                "borrador_creado_en=?, borrador_enviado_en=NULL, borrador_modificado_en=? WHERE id=?",
                (r["titulo"], r["contenido"], user["legajo"], user["nombre"], ahora, ahora, pid)
            )
            conn.commit()
        return _proc_dict(_proc_get(conn, pid))
    finally:
        conn.close()


@app.put("/api/procedimientos/{pid}/borrador")
async def put_procedimiento_borrador(pid: int, req: Request, user: dict = Depends(_require_procedimientos_editar)):
    """Autoguardado del borrador -- mismo patrón de optimistic lock que el
    resto (acá con borrador_modificado_en), pero solo mientras el borrador
    sigue 'editando' (ya enviado a aprobación, se congela)."""
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    base = body.get("borrador_modificado_en")
    if not base or not isinstance(base, str):
        raise HTTPException(400, "Falta borrador_modificado_en (la marca de la versión del borrador que se está editando)")
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        if r["borrador_estado"] != "editando":
            raise HTTPException(409, "No hay un borrador en edición para guardar (¿ya se envió a aprobación?)")
        campos = {}
        if "titulo" in body:
            titulo = str(body["titulo"] or "").strip()
            if not titulo or len(titulo) > 300:
                raise HTTPException(400, "Título obligatorio (máximo 300 caracteres)")
            campos["borrador_titulo"] = titulo
        contenido_nuevo = None
        if "contenido" in body:
            contenido_nuevo = _proc_contenido_validar(body["contenido"])
            campos["borrador_contenido"] = json.dumps(contenido_nuevo, ensure_ascii=False)
        if not campos:
            raise HTTPException(400, "Nada para guardar (título y/o contenido)")
        ahora = datetime.now().isoformat()
        campos["borrador_modificado_en"] = ahora
        sets = ", ".join(f"{c}=?" for c in campos)
        cur = conn.execute(
            f"UPDATE _procedimientos SET {sets} WHERE id=? AND borrador_modificado_en=? AND borrador_estado='editando'",
            (*campos.values(), pid, base)
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise HTTPException(409, "CONFLICTO: el borrador cambió mientras lo editabas (¿dos pestañas abiertas?)")
        conn.commit()
        if contenido_nuevo is not None:
            _proc_limpiar_huerfanos(pid, contenido_nuevo)
        return _proc_dict(_proc_get(conn, pid))
    finally:
        conn.close()


def _proc_aplicar_borrador(conn, pid: int, r, motivo: Optional[str], legajo: int, nombre: str, ahora: str) -> None:
    """Archiva la versión VIEJA en _procedimientos_versiones (motivo='reemplazo',
    con el motivo del cambio como nota) y aplica el borrador como publicado
    (titulo/contenido, revision+1, limpia borrador_*). No comitea -- lo
    decide el llamador. Compartido por post_procedimiento_borrador_aprobar
    (otra persona aprueba) y post_procedimiento_borrador_enviar cuando el
    tipo del documento no exige esa segunda persona (ver 'requiere_aprobacion'
    en _procedimientos_tipos) -- ahí el 'aprobador' es el propio autor,
    publicado al toque, pero con el mismo rastro de auditoría."""
    conn.execute(
        "INSERT INTO _procedimientos_versiones (procedimiento_id, titulo, contenido, metadatos, motivo, nota, creado_por_legajo, creado_por_nombre, creado_en) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (pid, r["titulo"], r["contenido"], r["metadatos"], "reemplazo", r["borrador_motivo"] or motivo, legajo, nombre, ahora)
    )
    conn.execute(
        "UPDATE _procedimientos SET titulo=?, contenido=?, revision=revision+1, "
        "borrador_estado=NULL, borrador_titulo=NULL, borrador_contenido=NULL, borrador_motivo=NULL, "
        "borrador_motivo_rechazo=NULL, borrador_por_legajo=NULL, borrador_por_nombre=NULL, "
        "borrador_creado_en=NULL, borrador_enviado_en=NULL, borrador_modificado_en=NULL, "
        "modificado_por_legajo=?, modificado_por_nombre=?, modificado_en=? WHERE id=?",
        (r["borrador_titulo"], r["borrador_contenido"], legajo, nombre, ahora, pid)
    )
    _proc_limpiar_huerfanos(pid, json.loads(r["borrador_contenido"]))


@app.post("/api/procedimientos/{pid}/borrador/enviar")
async def post_procedimiento_borrador_enviar(pid: int, req: Request, user: dict = Depends(_require_procedimientos_editar)):
    """"Guardar" en el editor. Si el tipo del documento exige aprobación
    (default, ver 'requiere_aprobacion' en _procedimientos_tipos), pasa el
    borrador a pendiente de aprobación -- el motivo es lo que lee quien lo
    tenga que aprobar. Si el tipo NO la exige (ej. "SD", notas operativas de
    seguimiento), se publica directo: mismo rastro de auditoría (versión
    vieja archivada, motivo guardado), sin esperar una segunda persona."""
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    motivo = str(body.get("motivo") or "").strip()
    if not motivo:
        raise HTTPException(400, "Hace falta explicar qué se cambió")
    if len(motivo) > 1000:
        raise HTTPException(400, "La explicación es demasiado larga (máximo 1000 caracteres)")
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        if r["borrador_estado"] != "editando":
            raise HTTPException(409, "No hay un borrador en edición para enviar")
        ahora = datetime.now().isoformat()
        if r["requiere_aprobacion"]:
            conn.execute(
                "UPDATE _procedimientos SET borrador_estado='pendiente_aprobacion', borrador_motivo=?, "
                "borrador_enviado_en=?, borrador_modificado_en=? WHERE id=?",
                (motivo, ahora, ahora, pid)
            )
        else:
            _proc_aplicar_borrador(conn, pid, r, motivo, user["legajo"], user["nombre"], ahora)
        conn.commit()
        return _proc_dict(_proc_get(conn, pid))
    finally:
        conn.close()


@app.post("/api/procedimientos/{pid}/borrador/aprobar")
def post_procedimiento_borrador_aprobar(pid: int, user: dict = Depends(_require_procedimientos_editar)):
    """Control de 4 ojos (pedido explícito del usuario): quien aprueba NO
    puede ser quien redactó el borrador, ni siquiera un admin -- no hay
    bypass para esto, si hace falta que la misma persona redacte y apruebe
    hay que pedírselo a otro editor. Aprobar archiva la versión VIEJA en
    _procedimientos_versiones (motivo='reemplazo', con el motivo del cambio
    como nota) y sube la revisión +1."""
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        if r["borrador_estado"] != "pendiente_aprobacion":
            raise HTTPException(409, "No hay un borrador pendiente de aprobación")
        if r["borrador_por_legajo"] == user["legajo"]:
            raise HTTPException(403, "No podés aprobar tu propio borrador -- hace falta otra persona con permiso de editar procedimientos")
        ahora = datetime.now().isoformat()
        _proc_aplicar_borrador(conn, pid, r, None, user["legajo"], user["nombre"], ahora)
        conn.commit()
        return _proc_dict(_proc_get(conn, pid))
    finally:
        conn.close()


@app.post("/api/procedimientos/{pid}/borrador/rechazar")
async def post_procedimiento_borrador_rechazar(pid: int, req: Request, user: dict = Depends(_require_procedimientos_editar)):
    """Mismo control de 4 ojos que aprobar. Devuelve el borrador a
    'editando' (no lo descarta) para que el autor corrija y reenvíe, con un
    motivo de rechazo opcional."""
    body = await req.json()
    if not isinstance(body, dict):
        body = {}
    motivo_rechazo = str(body.get("motivo") or "").strip()
    if len(motivo_rechazo) > 1000:
        raise HTTPException(400, "El motivo del rechazo es demasiado largo (máximo 1000 caracteres)")
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        if r["borrador_estado"] != "pendiente_aprobacion":
            raise HTTPException(409, "No hay un borrador pendiente de aprobación")
        if r["borrador_por_legajo"] == user["legajo"]:
            raise HTTPException(403, "No podés rechazar tu propio borrador -- hace falta otra persona con permiso de editar procedimientos")
        ahora = datetime.now().isoformat()
        conn.execute(
            "UPDATE _procedimientos SET borrador_estado='editando', borrador_motivo_rechazo=?, "
            "borrador_enviado_en=NULL, borrador_modificado_en=? WHERE id=?",
            (motivo_rechazo or None, ahora, pid)
        )
        conn.commit()
        return _proc_dict(_proc_get(conn, pid))
    finally:
        conn.close()


@app.delete("/api/procedimientos/{pid}/borrador")
def delete_procedimiento_borrador(pid: int, user: dict = Depends(_require_procedimientos_editar)):
    """Descarta el borrador entero (en cualquier estado) -- mismo permiso
    transversal que el resto, no hace falta ser el autor: 'procedimientos_editar'
    ya es un permiso amplio sobre CUALQUIER procedimiento en todo este
    módulo (ver _require_procedimientos_editar), esto no es una excepción."""
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        if not r["borrador_estado"]:
            raise HTTPException(404, "No hay ningún borrador para descartar")
        conn.execute(
            "UPDATE _procedimientos SET borrador_estado=NULL, borrador_titulo=NULL, borrador_contenido=NULL, "
            "borrador_motivo=NULL, borrador_motivo_rechazo=NULL, borrador_por_legajo=NULL, borrador_por_nombre=NULL, "
            "borrador_creado_en=NULL, borrador_enviado_en=NULL, borrador_modificado_en=NULL WHERE id=?",
            (pid,)
        )
        conn.commit()
        _proc_limpiar_huerfanos(pid, json.loads(r["contenido"]))
        return _proc_dict(_proc_get(conn, pid))
    finally:
        conn.close()


@app.delete("/api/procedimientos/{pid}")
def delete_procedimiento(pid: int, user: dict = Depends(_require_procedimientos_editar)):
    conn = get_db()
    try:
        _proc_get(conn, pid)
        conn.execute(
            "UPDATE _procedimientos SET estado='archivado', modificado_por_legajo=?, modificado_por_nombre=?, modificado_en=? WHERE id=?",
            (user["legajo"], user["nombre"], datetime.now().isoformat(), pid)
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.post("/api/procedimientos/{pid}/versiones")
async def post_procedimiento_version(pid: int, req: Request, user: dict = Depends(_require_procedimientos_editar)):
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Cuerpo inválido")
    motivo = str(body.get("motivo") or "").strip()
    if motivo not in ("apertura", "cierre", "periodico", "manual"):
        raise HTTPException(400, "Motivo inválido (apertura/cierre/periodico/manual)")
    nota = str(body.get("nota") or "").strip()
    if len(nota) > 500:
        raise HTTPException(400, "Nota demasiado larga (máximo 500 caracteres)")
    conn = get_db()
    try:
        actual = _proc_get(conn, pid)
        conn.execute(
            "INSERT INTO _procedimientos_versiones (procedimiento_id, titulo, contenido, metadatos, motivo, nota, creado_por_legajo, creado_por_nombre, creado_en) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, actual["titulo"], actual["contenido"], actual["metadatos"], motivo, nota or None,
             user["legajo"], user["nombre"], datetime.now().isoformat())
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/procedimientos/{pid}/versiones")
def get_procedimiento_versiones(pid: int, user: dict = Depends(_require_procedimientos_editar)):
    conn = get_db()
    try:
        _proc_get(conn, pid)
        rows = conn.execute(
            "SELECT id, motivo, nota, creado_por_nombre, creado_en FROM _procedimientos_versiones "
            "WHERE procedimiento_id=? ORDER BY id DESC", (pid,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/procedimientos/{pid}/versiones/{vid}")
def get_procedimiento_version(pid: int, vid: int, user: dict = Depends(_require_procedimientos_editar)):
    conn = get_db()
    try:
        _proc_get(conn, pid)
        r = conn.execute(
            "SELECT * FROM _procedimientos_versiones WHERE id=? AND procedimiento_id=?", (vid, pid)
        ).fetchone()
        if not r:
            raise HTTPException(404, "Versión no encontrada")
        d = dict(r)
        d["contenido"] = json.loads(d["contenido"] or "{}")
        d["metadatos"] = json.loads(d["metadatos"]) if d.get("metadatos") else None
        return d
    finally:
        conn.close()


@app.post("/api/procedimientos/{pid}/imagenes")
async def post_procedimiento_imagen(pid: int, file: UploadFile = File(...), user: dict = Depends(_require_procedimientos_editar)):
    conn = get_db()
    try:
        _proc_get(conn, pid)
    finally:
        conn.close()
    nombre = file.filename or ""
    ext = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
    if ext not in _PROC_ARCHIVO_TIPOS:
        raise HTTPException(400, "Tipo de archivo no admitido (jpg, png, gif, webp o pdf)")
    content = await file.read()
    if not content:
        raise HTTPException(400, "Archivo vacío")
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, "Archivo demasiado grande (máximo 15 MB)")
    file_id = secrets.token_hex(16)
    path = PROC_IMG_DIR / str(pid) / f"{file_id}.{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {"fileId": file_id, "ext": ext, "nombre": nombre}


@app.get("/api/procedimientos/{pid}/imagenes/{file_id}")
def get_procedimiento_imagen(pid: int, file_id: str, user: dict = Depends(_get_auth_user)):
    conn = get_db()
    try:
        r = _proc_get(conn, pid)
        _proc_chequear_ver(r, user)
    finally:
        conn.close()
    carpeta = PROC_IMG_DIR / str(pid)
    coincidencias = list(carpeta.glob(f"{file_id}.*")) if carpeta.exists() else []
    if not coincidencias:
        raise HTTPException(404, "Archivo no encontrado")
    path = coincidencias[0]
    tipo = _PROC_ARCHIVO_TIPOS.get(path.suffix.lstrip(".").lower(), "application/octet-stream")
    return FileResponse(str(path), media_type=tipo)


if __name__ == "__main__":
    _win_job_kill_on_close()
    _free_port(50504)
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=50504,
        reload=False,
        log_level="info",
    )
