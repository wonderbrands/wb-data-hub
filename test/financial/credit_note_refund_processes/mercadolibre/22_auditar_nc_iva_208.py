# ── NC de MeLi con IVA en la 208 sobre facturas con IVA al cobro (SOLO LECTURA: Odoo) ───────────
# Desde el 26-nov-2026 (PR #39) las facturas de ML salen con el impuesto 14 (IVA al cobro, transitoria
# 209.01.001), pero el 06 siguió con el 38 (IVA directo a la 208.01.001) hasta que se corrigió en
# fix/ml-nc-iva-209. Este script lista las NC del 06 (diarios MLNC / MLONC, ref 'MLNC:') creadas desde
# LOCAL_DESDE cuya factura original lleva el impuesto 14, con:
#   NC, factura, fecha, impuesto de la NC, IVA de la NC y la cuenta a la que fue (208.01.001 / 209.01.001),
#   estado de pago de la factura y de la NC, y cuántas bases de flujo (CBMX) tiene cada una.
# Sale un CSV en finanzas/ y un resumen en pantalla. Solo usa search_read / read / fields_get: no escribe.
#
# Uso (desde esta carpeta; Odoo de PRODUCCIÓN lo corre Sergio, no Claude):
#   ..\..\..\..\.venv\Scripts\python.exe 22_auditar_nc_iva_208.py
# Variables opcionales: ODOO_TARGET (prod | test), DESDE (fecha de creación UTC, AAAA-MM-DD),
#   JOURNALS (códigos separados por coma), TAX_NUEVO (id del impuesto al cobro).
import os
import csv
import sys
import xmlrpc.client
from datetime import datetime

try:
    from dotenv import load_dotenv
    load_dotenv(r"C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Repos\wb-data-hub\.env", override=False)
except ImportError:
    pass

# ══ PRUEBA LOCAL: editar aquí ═════════════════════════════════
LOCAL_ODOO     = "prod"                  # prod | test
LOCAL_DESDE    = "2026-11-26"            # el PR #39 se fusionó el 26-nov 15:49 UTC
LOCAL_JOURNALS = "MLNC,MLONC"            # NC de MeLi de las dos tiendas (ml_stores.nc_journal_code)
LOCAL_TAX      = 14                      # IVA 16% al cobro (209.01.001)
# ══════════════════════════════════════════════════════════════
TARGET = os.getenv("ODOO_TARGET", LOCAL_ODOO)
DESDE = os.getenv("DESDE", LOCAL_DESDE)
JOURNALS = [j.strip() for j in os.getenv("JOURNALS", LOCAL_JOURNALS).split(",") if j.strip()]
TAX_NUEVO = int(os.getenv("TAX_NUEVO", LOCAL_TAX))
CTA_208, CTA_209 = "208.01.001", "209.01.001"

if TARGET == "test":
    URL, DB = os.getenv("ODOO_TEST_URL"), os.getenv("ODOO_TEST_DB")
else:
    URL, DB = os.getenv("odoo_urlV18"), os.getenv("odoo_dbV18")
if not URL or not DB:
    sys.exit(f"Faltan la URL o la base de Odoo ({TARGET})")
URL, DB = URL.strip(), DB.strip()
PWD = os.getenv("odoo_password_dataV18")
UID = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common").authenticate(DB, os.getenv("odoo_user_dataV18"), PWD, {})
if not UID:
    sys.exit(f"Odoo rechazó la autenticación ({URL}, {DB})")
M = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object", allow_none=True)
SOLO_LECTURA = {"search_read", "read", "fields_get"}


def call(model, method, args, kw=None):
    if method not in SOLO_LECTURA:
        raise RuntimeError(f"Script de solo lectura: {method} no permitido")
    return M.execute_kw(DB, UID, PWD, model, method, args, kw or {})


def sr(model, domain, fields):
    return call(model, "search_read", [domain], {"fields": fields})


def por_lotes(ids, n=200):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def codigo(m2o):
    return (m2o[1].split(" ")[0] if m2o else "")


print(f"Odoo {TARGET.upper()} {URL} ({DB}) | diarios {JOURNALS} | creadas desde {DESDE} | impuesto al cobro {TAX_NUEVO}")

# 1. NC del 06
ncs = sr("account.move", [("move_type", "=", "out_refund"), ("state", "=", "posted"),
                          ("journal_id.code", "in", JOURNALS), ("ref", "=like", "MLNC:%"),
                          ("create_date", ">=", f"{DESDE} 00:00:00")],
         ["id", "name", "ref", "date", "create_date", "journal_id", "amount_total", "payment_state",
          "reversed_entry_id", "invoice_origin"])
print(f"NC del 06 publicadas: {len(ncs)}")
sin_factura = [n["name"] for n in ncs if not n["reversed_entry_id"]]
inv_ids = {n["reversed_entry_id"][0] for n in ncs if n["reversed_entry_id"]}

# 2. Impuestos de las facturas originales (líneas de producto)
inv_tax = {}
for chunk in por_lotes(inv_ids):
    for ln in sr("account.move.line", [("move_id", "in", chunk), ("display_type", "=", "product")], ["move_id", "tax_ids"]):
        inv_tax.setdefault(ln["move_id"][0], set()).update(ln["tax_ids"])
facturas = {}
for chunk in por_lotes(inv_ids):
    for v in call("account.move", "read", [chunk], {"fields": ["name", "payment_state", "amount_total"]}):
        facturas[v["id"]] = v
ncs = [n for n in ncs if n["reversed_entry_id"] and TAX_NUEVO in inv_tax.get(n["reversed_entry_id"][0], set())]
print(f"NC cuya factura lleva el impuesto {TAX_NUEVO}: {len(ncs)}")

# 3. Línea de IVA de cada NC y el impuesto de sus líneas de producto
nc_ids = [n["id"] for n in ncs]
iva, nc_tax = {}, {}
for chunk in por_lotes(nc_ids):
    for ln in sr("account.move.line", [("move_id", "in", chunk), ("tax_line_id", "!=", False)],
                 ["move_id", "account_id", "balance", "tax_line_id"]):
        d = iva.setdefault(ln["move_id"][0], {})
        d[codigo(ln["account_id"])] = round(d.get(codigo(ln["account_id"]), 0.0) + ln["balance"], 2)
    for ln in sr("account.move.line", [("move_id", "in", chunk), ("display_type", "=", "product")], ["move_id", "tax_ids"]):
        nc_tax.setdefault(ln["move_id"][0], set()).update(ln["tax_ids"])

# 4. Bases de flujo (CBMX) de la factura y de la NC
cbmx = {}
if "tax_cash_basis_origin_move_id" in call("account.move", "fields_get", [], {"attributes": ["type"]}):
    for chunk in por_lotes(list(inv_ids) + nc_ids):
        for m in sr("account.move", [("tax_cash_basis_origin_move_id", "in", chunk), ("state", "=", "posted")],
                    ["tax_cash_basis_origin_move_id"]):
            k = m["tax_cash_basis_origin_move_id"][0]
            cbmx[k] = cbmx.get(k, 0) + 1

# 5. CSV + resumen
rows, tot = [], {}
for n in sorted(ncs, key=lambda x: x["name"]):
    inv = facturas.get(n["reversed_entry_id"][0], {})
    cuentas = iva.get(n["id"], {})
    for cta, monto in (cuentas.items() or [("", 0.0)]):
        tot[cta] = (tot.get(cta, (0, 0.0))[0] + 1, round(tot.get(cta, (0, 0.0))[1] + monto, 2))
        rows.append({
            "NC": n["name"], "Diario": n["journal_id"][1], "Ref": n["ref"], "Fecha NC": n["date"],
            "Creada (UTC)": n["create_date"], "Total NC": n["amount_total"], "Estado pago NC": n["payment_state"],
            "Impuestos NC": ",".join(str(t) for t in sorted(nc_tax.get(n["id"], []))),
            "IVA NC (debe +)": monto, "Cuenta IVA NC": cta,
            "Es 208": "SI" if cta.startswith(CTA_208) else "NO",
            "Factura": inv.get("name") or n["reversed_entry_id"][1], "Total factura": inv.get("amount_total"),
            "Estado pago factura": inv.get("payment_state"), "SO": n["invoice_origin"],
            "CBMX factura": cbmx.get(n["reversed_entry_id"][0], 0), "CBMX NC": cbmx.get(n["id"], 0),
        })

here = os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(here, "finanzas"), exist_ok=True)
out = os.path.join(here, "finanzas", f"nc_iva_208_{TARGET}_{datetime.now():%Y-%m-%d_%H%M}.csv")
with open(out, "w", newline="", encoding="utf-8-sig") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["NC"])
    w.writeheader()
    w.writerows(rows)

print("\nIVA de esas NC por cuenta:")
for cta, (cnt, monto) in sorted(tot.items()):
    marca = "  <- con el impuesto 38 (antes del fix)" if cta.startswith(CTA_208) else ""
    print(f"  {cta or '(sin línea de IVA)':<12} {cnt:>5} NC  {monto:>14,.2f}{marca}")
if sin_factura:
    print(f"\nNC sin factura ligada (reversed_entry_id vacío), no evaluadas: {len(sin_factura)} -> {', '.join(sin_factura[:20])}")
print(f"\nCSV: {out}")
