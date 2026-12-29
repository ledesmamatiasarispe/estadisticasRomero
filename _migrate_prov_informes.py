"""Migra los adjuntos históricos de PSP a informes compartidos."""

import argparse
import sqlite3
from datetime import datetime
from pathlib import Path


def migrar_informes(conn: sqlite3.Connection) -> int:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _prov_informes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proveedor TEXT NOT NULL,
            producto TEXT NOT NULL,
            partida TEXT NOT NULL DEFAULT '',
            fecha TEXT NOT NULL,
            archivo TEXT NOT NULL,
            nombre_archivo TEXT NOT NULL DEFAULT '',
            observaciones TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)
    if "nombre_archivo" not in {r[1] for r in conn.execute("PRAGMA table_info(_prov_informes)")}:
        conn.execute("ALTER TABLE _prov_informes ADD COLUMN nombre_archivo TEXT NOT NULL DEFAULT ''")
    columnas = {r[1] for r in conn.execute("PRAGMA table_info(_prov_psp)")}
    if "informe_id" not in columnas:
        conn.execute("ALTER TABLE _prov_psp ADD COLUMN informe_id INTEGER REFERENCES _prov_informes(id)")
    conn.execute("CREATE INDEX IF NOT EXISTS _prov_psp_informe_idx ON _prov_psp(informe_id)")
    filas = conn.execute("""
        SELECT id, proveedor, producto, COALESCE(partida, ''), fecha, archivo_informe
        FROM _prov_psp WHERE informe_id IS NULL AND COALESCE(archivo_informe, '') <> ''
        ORDER BY fecha, id
    """).fetchall()
    for psp_id, proveedor, producto, partida, fecha, archivo in filas:
        # Un mismo archivo histórico puede aparecer varias veces en el mismo lote.
        informe = conn.execute("""
            SELECT id FROM _prov_informes
            WHERE proveedor = ? AND producto = ? AND partida = ? AND archivo = ?
            ORDER BY id LIMIT 1
        """, (proveedor, producto, partida, archivo)).fetchone()
        if informe:
            informe_id = informe[0]
        else:
            informe_id = conn.execute("""
                INSERT INTO _prov_informes (proveedor, producto, partida, fecha, archivo, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (proveedor, producto, partida, fecha, archivo, datetime.now().isoformat())).lastrowid
        conn.execute("UPDATE _prov_psp SET informe_id = ?, tiene_informe = 1 WHERE id = ?", (informe_id, psp_id))
    return len(filas)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", nargs="?", type=Path, default=Path(__file__).parent / "data" / "gnc.db")
    args = parser.parse_args()
    conn = sqlite3.connect(args.db.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            total = migrar_informes(conn)
        print(f"Tandas vinculadas a informes de calidad: {total}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
