# ── Envío acordado que quedó DENTRO de la factura de MeLi (ENVIO_EN_FACTURA_MELI) — Finanzas 9 y 10-dic ──
# Una sola vez (las 28 del barrido de junio). La C-ENVIO se agregó a mano a la factura de MeLi, pero el CFDI de MeLi
# no la trae: la factura de Odoo no es igual a su XML y el envío no tiene CFDI. Los tres pasos juntos, por orden:
#   1. Factura de MeLi: se anotan sus conciliaciones (cobros, salida) y su costo, borrador, se quita la línea C-ENVIO,
#      se vuelve a poner el costo tal cual y se publica sin recalcular (move_reverse_cancel). Debe quedar = XML (±$0.15).
#   2. El 07 (envío acordado) timbra el CFDI del envío ligado a la línea C-ENVIO de la SO (ya sin facturar).
#   3. Se vuelven a conciliar los cobros contra las dos facturas (producto y envío).
# Solo facturas de terceros (CFDI de MeLi, sin timbre de Odoo). DRY_RUN=true por defecto; prod exige CONFIRMAR_PROD.
import os
import sys
import csv
import json
import base64
import subprocess
import importlib.util
import xml.etree.ElementTree as ET
from datetime import datetime

os.environ.setdefault("ENTORNO", "prod")
_HERE = os.path.dirname(os.path.abspath(__file__))
_PROC = os.path.join(_HERE, "..", "..", "..", "..", "processes", "wonderbrands", "financial", "billing_processes", "mercadolibre")
sys.path.insert(0, os.path.abspath(_PROC))
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() == "true"
ORDERS = [o.strip() for o in os.getenv("ONLY_ORDER_IDS", "").split(",") if o.strip()]
if not ORDERS:
    raise SystemExit("ONLY_ORDER_IDS es obligatorio (las órdenes ENVIO_EN_FACTURA_MELI)")
os.environ["DRY_RUN"] = "true"          # el 07 se importa solo por sus funciones de Odoo; su main corre aparte
_spec = importlib.util.spec_from_file_location("e07", os.path.join(_PROC, "07_envio_acordado_ml.py"))
e07 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(e07)
os.environ["DRY_RUN"] = "true" if DRY_RUN else "false"
if e07.ENTORNO == "prod" and not DRY_RUN and os.getenv("CONFIRMAR_PROD") != "FACTURAR_ENVIO":
    raise SystemExit("Escritura en producción: falta CONFIRMAR_PROD=FACTURAR_ENVIO")
import MySQLdb

odoo, sr = e07.odoo, e07.sr
NOTE = "ENVIO_EN_FACTURA_MELI:"


def counterparts(move_id):
    out = {}
    for ln in sr("account.move.line", [("move_id", "=", move_id)], ["account_id", "matched_debit_ids", "matched_credit_ids"]):
        ids = ln["matched_debit_ids"] + ln["matched_credit_ids"]
        if ids:
            parts = sr("account.partial.reconcile", [("id", "in", ids)], ["debit_move_id", "credit_move_id"])
            other = {p[k][0] for p in parts for k in ("debit_move_id", "credit_move_id")} - {ln["id"]}
            out.setdefault(str(ln["account_id"][0]), set()).update(other)
    return {k: sorted(v) for k, v in out.items()}


def cogs_lines(move_id):
    f = ["account_id", "partner_id", "product_id", "name", "quantity", "price_unit", "debit", "credit"]
    out = []
    for ln in sr("account.move.line", [("move_id", "=", move_id), ("display_type", "=", "cogs")], f):
        v = {k: (ln[k][0] if isinstance(ln[k], list) else ln[k]) for k in f}
        v["display_type"] = "cogs"
        out.append(v)
    return out


def main():
    db = MySQLdb.connect(host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"), passwd=os.getenv("DB_PASSWORD"),
                         db=os.getenv("DB_NAME"), charset="utf8mb4", autocommit=True)
    cur = db.cursor()
    env_prod = odoo("product.product", "search", [("default_code", "=", "C-ENVIO")], limit=1)[0]
    rows, plan = [], {}
    # ── Paso 1: quitar la C-ENVIO de la factura de MeLi ──
    for order in ORDERS:
        cur.execute("SELECT xml_data, cfdi_uuid FROM finance.mkp_billing_prod WHERE marketplace = %s AND mkp_order_id = %s",
                    (e07.STORE['marketplace'], order))
        xr = cur.fetchone()
        row = {"Orden": order}
        if not xr or not xr[1]:
            rows.append({**row, "Estado": "SIN_CFDI_MELI"})
            continue
        xml_total = float(ET.fromstring(base64.b64decode(xr[0])).get("Total"))
        m = sr("account.move", [("move_type", "=", "out_invoice"), ("state", "=", "posted"), ("l10n_mx_edi_cfdi_uuid", "=ilike", xr[1])],
               ["id", "name", "amount_total", "l10n_mx_edi_cfdi_state", "invoice_origin"])
        if len(m) != 1:
            rows.append({**row, "Estado": "FACTURA_MELI_NO_UNICA", "Nota": str([x["name"] for x in m])})
            continue
        m = m[0]
        ship = sr("account.move.line", [("move_id", "=", m["id"]), ("product_id", "=", env_prod), ("display_type", "=", "product")],
                  ["id", "price_total"])
        row.update({"SO": m["invoice_origin"], "Factura MeLi": m["name"], "Total antes": m["amount_total"], "Total XML": xml_total})
        if m["l10n_mx_edi_cfdi_state"]:
            rows.append({**row, "Estado": "TIMBRADA_POR_ODOO"})
            continue
        if not ship:   # corrida anterior cortada después del paso 1: las conciliaciones están en la nota de la factura
            notes = sr("mail.message", [("model", "=", "account.move"), ("res_id", "=", m["id"]), ("body", "ilike", NOTE)], ["body"], limit=1)
            if notes and not DRY_RUN:
                raw = notes[0]["body"].split(NOTE, 1)[1]
                plan[order] = {"m": m, "cps": json.loads(raw[:raw.rindex("}") + 1].replace("&quot;", '"'))}
                rows.append({**row, "Estado": "C_ENVIO_QUITADA", "Nota": "retomada"})
            else:
                rows.append({**row, "Estado": "SIN_C_ENVIO"})
            continue
        if abs(m["amount_total"] - sum(s["price_total"] for s in ship) - xml_total) > 0.15:
            rows.append({**row, "Estado": "NO_CUADRA", "Nota": f"sin la C-ENVIO quedaría ${m['amount_total'] - sum(s['price_total'] for s in ship):,.2f}"})
            continue
        if DRY_RUN:
            rows.append({**row, "Estado": "POR_CORREGIR", "Nota": f"quitar C-ENVIO ${sum(s['price_total'] for s in ship):,.2f}"})
            continue
        cps, cogs = counterparts(m["id"]), cogs_lines(m["id"])
        odoo("account.move", "message_post", [m["id"]], body=NOTE + json.dumps(cps), message_type="comment", subtype_xmlid="mail.mt_note")
        odoo("account.move", "button_draft", [m["id"]])
        odoo("account.move", "write", [m["id"]], {"invoice_line_ids": [(2, s["id"]) for s in ship]})
        old = sr("account.move.line", [("move_id", "=", m["id"]), ("display_type", "=", "cogs")], ["id"])
        odoo("account.move", "write", [m["id"]], {"line_ids": [(2, o["id"]) for o in old] + [(0, 0, v) for v in cogs]})
        odoo("account.move", "action_post", [m["id"]], context={"move_reverse_cancel": True})
        after = sr("account.move", [("id", "=", m["id"])], ["state", "amount_total"])[0]
        plan[order] = {"m": m, "cps": cps}
        rows.append({**row, "Estado": "C_ENVIO_QUITADA" if after["state"] == "posted" else "ERROR", "Total después": after["amount_total"]})
        print(order, m["name"], m["amount_total"], "->", after["amount_total"], "XML", xml_total, flush=True)
    # ── Paso 2: el 07 timbra el envío de esas órdenes ──
    if plan:
        env = {**os.environ, "ENTORNO": e07.ENTORNO, "DRY_RUN": "false", "CONFIRMAR_PROD": "FACTURAR_ENVIO", "DESDE": "2026-01-01",
               "GRACE_DAYS": "0", "MAX_PER_RUN": "1000", "ONLY_ORDER_IDS": ",".join(plan)}
        r = subprocess.run([sys.executable, os.path.join(_PROC, "07_envio_acordado_ml.py")], env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", cwd=_PROC)
        sys.stdout.buffer.write((r.stdout[-3000:] + r.stderr[-3000:]).encode("utf-8", "replace"))
    # ── Paso 3: volver a conciliar (cobros contra factura de MeLi + factura de envío; salida contra el costo) ──
    for order, p in plan.items():
        m = p["m"]
        e = sr("account.move", [("ref", "=", f"AUTOINV:{m['invoice_origin']}:ENVIO"), ("state", "=", "posted")], ["id", "name"])
        n = 0
        for acc, others in p["cps"].items():
            mine = odoo("account.move.line", "search", [("move_id", "in", [m["id"]] + [x["id"] for x in e]), ("account_id", "=", int(acc)),
                                                        ("reconciled", "=", False)])
            oth = odoo("account.move.line", "search", [("id", "in", others), ("reconciled", "=", False)])
            if mine and oth:
                odoo("account.move.line", "reconcile", mine + oth)
                n += len(oth)
        st = sr("account.move", [("id", "in", [m["id"]] + [x["id"] for x in e])], ["name", "payment_state", "amount_residual"])
        for r_ in rows:
            if r_["Orden"] == order:
                r_.update({"Factura envío": e[0]["name"] if e else "", "Conciliaciones": n,
                           "Pago": "; ".join(f"{s['name']} {s['payment_state']} saldo {s['amount_residual']:.2f}" for s in st)})
        print(order, "conciliaciones", n, [(s["name"], s["payment_state"], s["amount_residual"]) for s in st], flush=True)
    path = os.path.join(_HERE, "finanzas", f"Envio_en_factura_MeLi_{'seco_' if DRY_RUN else ''}{datetime.now():%Y-%m-%d_%H%M}.csv")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cols = ["Orden", "SO", "Factura MeLi", "Total antes", "Total XML", "Total después", "Estado", "Factura envío", "Conciliaciones", "Pago", "Nota"]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print("CSV:", path, {s: sum(1 for r in rows if r["Estado"] == s) for s in {r["Estado"] for r in rows}})


if __name__ == "__main__":
    main()
