# -*- coding: utf-8 -*-
"""Migración única: parsea el texto plano de cada ETP (_prov_etp.detalle) a un
documento de Procedimientos con bloques estructurados (tabla de componentes +
lista de notas + tabla de proveedores), para que se vea legible y consistente
en vez de una sola celda de texto truncado.

Idempotente: si el código 'etp_NNN' ya existe en _procedimientos, esa ETP se
salta (no la pisa). Re-ejecutable sin duplicar nada.
"""
import json
import re
import sqlite3
from datetime import datetime

DB_PATH = "data/gnc.db"
BORDE = {"grosor": 1, "color": "#30363d"}


def _cells(line):
    return [c.strip() for c in line.split("|")]


def parse_detalle(detalle: str):
    lines = [l.rstrip() for l in detalle.split("\n") if l.strip() != ""]

    # Saltar el boilerplate hasta (e incluyendo) la línea "Producto: | X | Rev. NN"
    prod_idx = None
    for i, l in enumerate(lines):
        if l.strip().lower().startswith("producto:"):
            prod_idx = i
            break
    body = lines[prod_idx + 1:] if prod_idx is not None else lines

    nombre_idx = None
    for i, l in enumerate(body):
        if "NOMBRE DEL PRODUCTO" in l.upper():
            nombre_idx = i
            break
    if nombre_idx is None:
        spec_part, prov_part = body, []
    else:
        spec_part, prov_part = body[:nombre_idx], body[nombre_idx + 1:]

    blocks = []

    # ── Tabla de componentes (si hay encabezado reconocible) ──────────────
    header_idx = None
    for i, l in enumerate(spec_part):
        c = _cells(l)
        if c and c[0].upper() in ("COMPONENTE", "ENSAYO"):
            header_idx = i
            break

    notas = []
    if header_idx is not None:
        notas.extend(spec_part[:header_idx])  # texto suelto ANTES del header (ej. "Grafito Sintético")
        rows = []
        i = header_idx + 1
        while i < len(spec_part):
            c = [x for x in _cells(spec_part[i]) if x]  # descarta celdas vacías (pipes de relleno)
            if len(c) >= 2:
                if c[0] == "(*)":
                    c = c[1:]
                    if c:
                        c[0] = "⚠ " + c[0]
                if len(c) > 2:
                    c = [c[0], " | ".join(c[1:])]
                rows.append(c + [""] * (2 - len(c)))
                i += 1
            else:
                break
        if rows:
            blocks.append({"type": "table", "data": {
                "content": [["Componente", "Especificación"]] + rows, "borde": dict(BORDE),
            }})
        notas.extend(spec_part[i:])
    else:
        notas.extend(spec_part)

    notas = [n for n in notas if n.strip()]
    if notas:
        blocks.append({"type": "list", "data": {"style": "unordered", "items": notas}})

    # ── Tabla de proveedores ───────────────────────────────────────────────
    if prov_part:
        if prov_part and _cells(prov_part[0])[0].upper() == "PROVEEDOR":
            prov_part = prov_part[1:]
        firma_idx = None
        for i, l in enumerate(prov_part):
            if _cells(l)[0].upper().startswith("REVIS"):
                firma_idx = i
                break
        firma_part = []
        if firma_idx is not None:
            firma_part = prov_part[firma_idx:]
            prov_part = prov_part[:firma_idx]

        prov_rows = []
        for l in prov_part:
            if re.match(r"^-+$", l.strip()):
                continue
            c = _cells(l)
            c = (c + ["", "", ""])[:3]
            prov_rows.append(c)
        if prov_rows:
            blocks.append({"type": "header", "data": {"text": "Nombre del producto según el proveedor", "level": 3}})
            blocks.append({"type": "table", "data": {
                "content": [["Proveedor", "Producto", "Observaciones"]] + prov_rows, "borde": dict(BORDE),
            }})

        if firma_part:
            firma_rows = [(_cells(l) + ["", "", ""])[:3] for l in firma_part]
            blocks.append({"type": "table", "data": {"content": firma_rows, "borde": dict(BORDE)}})

    return blocks


def main():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    tipo = cur.execute("SELECT id FROM _procedimientos_tipos WHERE sigla='ET'").fetchone()
    ahora = datetime.now().isoformat()
    if tipo:
        tipo_id = tipo["id"]
    else:
        cur.execute(
            "INSERT INTO _procedimientos_tipos (sigla, nombre, creado_por_legajo, creado_por_nombre, creado_en, "
            "modificado_por_legajo, modificado_por_nombre, modificado_en) VALUES (?,?,0,'Sistema',?,0,'Sistema',?)",
            ("ET", "Especificación Técnica de Producto", ahora, ahora),
        )
        tipo_id = cur.lastrowid
        print(f"Tipo 'ET' creado (id={tipo_id})")

    etps = cur.execute("SELECT codigo, producto, revision, detalle FROM _prov_etp ORDER BY codigo").fetchall()
    creados, saltados, vacios = 0, 0, 0
    for e in etps:
        num = re.sub(r"\D", "", e["codigo"]) or e["codigo"].strip().lower().replace(" ", "_")
        codigo_proc = f"etp_{num}"
        if cur.execute("SELECT 1 FROM _procedimientos WHERE codigo=?", (codigo_proc,)).fetchone():
            saltados += 1
            continue
        blocks = parse_detalle(e["detalle"] or "")
        if not blocks:
            vacios += 1
            continue
        titulo = f"{e['codigo']} — {e['producto']}" if e["producto"] else e["codigo"]
        contenido = json.dumps({"blocks": blocks}, ensure_ascii=False)
        cur.execute(
            "INSERT INTO _procedimientos (codigo, titulo, seccion_ver, metadatos, contenido, revision, tipo_id, "
            "creado_por_legajo, creado_por_nombre, creado_en, modificado_por_legajo, modificado_por_nombre, modificado_en) "
            "VALUES (?,?,?,?,?,0,?,0,'Sistema (migración ETP)',?,0,'Sistema (migración ETP)',?)",
            (codigo_proc, titulo, "proveedores", None, contenido, tipo_id, ahora, ahora),
        )
        creados += 1

    conn.commit()
    conn.close()
    print(f"Creados: {creados}, ya existentes (saltados): {saltados}, sin contenido parseable: {vacios}")


if __name__ == "__main__":
    main()
