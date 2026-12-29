# -*- coding: utf-8 -*-
"""Migración única: fusiona las secciones 'procedimientos' y 'devoluciones' en
'documentos' (ver fusión de pestañas Procedimientos/Documentos/Devoluciones),
y agrega el flag de aprobación opcional por tipo de documento.

Idempotente: cada paso usa UPDATE/INSERT OR IGNORE/DELETE sobre condiciones
que dejan de matchear nada la segunda vez que se corre (la ALTER TABLE se
salta sola si la columna ya existe)."""
import sqlite3

DB_PATH = "data/gnc.db"


def main():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    n1 = cur.execute(
        "UPDATE _procedimientos SET seccion_ver='documentos' "
        "WHERE seccion_ver IN ('procedimientos','devoluciones')"
    ).rowcount

    cur.execute(
        "INSERT OR IGNORE INTO _permisos (legajo, seccion) "
        "SELECT DISTINCT legajo, 'documentos' FROM _permisos "
        "WHERE seccion IN ('procedimientos','devoluciones')"
    )
    n2 = cur.rowcount

    n3 = cur.execute(
        "DELETE FROM _permisos WHERE seccion IN ('procedimientos','devoluciones')"
    ).rowcount

    cols = [r[1] for r in cur.execute("PRAGMA table_info(_procedimientos_tipos)").fetchall()]
    if "requiere_aprobacion" not in cols:
        cur.execute("ALTER TABLE _procedimientos_tipos ADD COLUMN requiere_aprobacion INTEGER NOT NULL DEFAULT 1")
        print("Columna 'requiere_aprobacion' agregada a _procedimientos_tipos.")
    else:
        print("Columna 'requiere_aprobacion' ya existía.")

    n4 = cur.execute("UPDATE _procedimientos_tipos SET requiere_aprobacion=0 WHERE sigla='SD'").rowcount

    conn.commit()
    conn.close()
    print(f"_procedimientos reclasificados (seccion_ver -> 'documentos'): {n1}")
    print(f"_permisos 'documentos' agregados: {n2}")
    print(f"_permisos viejos ('procedimientos'/'devoluciones') eliminados: {n3}")
    print(f"Tipos 'SD' marcados sin aprobación: {n4}")


if __name__ == "__main__":
    main()
