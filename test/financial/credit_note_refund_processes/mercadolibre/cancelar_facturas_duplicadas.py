# ── Cancelación en Odoo de facturas duplicadas con el mismo CFDI de MeLi (VoBo de Finanzas, 3-dic) ──
# 8 SO con 4 facturas cada una y el mismo UUID (cuatro ejecuciones simultáneas del 02 el 7-oct, 16:41).
# Por SO se queda la factura cobrada; las otras 3 se cancelan SOLO EN ODOO (el CFDI ante el SAT es uno
# y es el de la factura que se queda: no se pide cancelación al SAT).
# Por cada sobrante:
#   1) si su línea de 205.06.003 está conciliada con la salida (stock), se guarda esa contrapartida y se
#      desconcilia (Finanzas: INV/2026/151838, 151857 y 151853);
#   2) borrador -> cancelada (button_draft + button_cancel), nota en el chatter;
#   3) la salida liberada se vuelve a conciliar en 205.06.003 contra la factura que se queda.
# Candados: el grupo debe tener exactamente 1 factura cobrada y las demás sin cobro (CxC sin conciliar),
#           mismo UUID y misma SO. Si no, se omite el grupo.
# DRY_RUN=true por defecto. Producción: LOCAL_ODOO=prod, DRY_RUN=false y CONFIRMAR_PROD=CANCELAR.
import os
import sys
import csv
import time
import logging
import xmlrpc.client
from datetime import datetime

try:
    from dotenv import load_dotenv
    load_dotenv(r"C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Repos\wb-data-hub\.env", override=False)
except ImportError:
    pass

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

# ══ PRUEBA LOCAL: editar aquí ═════════════════════════════════
LOCAL_ODOO = os.getenv("LOCAL_ODOO", "test").strip().lower()        # test | prod
DRY_RUN    = os.getenv("DRY_RUN", "true").strip().lower() == "true"
SO_NAMES   = [s.strip() for s in os.getenv("SO_NAMES", "SO10331102,SO10331055,SO10331115,SO10330997,"
                                           "SO10330996,SO10330959,SO10330962,SO10330967").split(",") if s.strip()]
# ══════════════════════════════════════════════════════════════
ACC_SALIDA = "205.06.003"
if LOCAL_ODOO == "prod":
    URL, DB = os.getenv("odoo_urlV18", "").strip(), os.getenv("odoo_dbV18", "").strip()
    if not DRY_RUN and os.getenv("CONFIRMAR_PROD") != "CANCELAR":
        raise SystemExit("Escritura en producción: falta CONFIRMAR_PROD=CANCELAR")
else:
    URL, DB = os.getenv("ODOO_TEST_URL", "").strip(), os.getenv("ODOO_TEST_DB", "").strip()
    if ".dev.odoo.com" not in URL:
        raise SystemExit(f"CANDADO: LOCAL_ODOO=test pero la URL no es de pruebas ({URL})")
PWD = os.getenv("odoo_password_dataV18")
UID = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common").authenticate(DB, os.getenv("odoo_user_dataV18"), PWD, {})
if not UID:
    raise SystemExit(f"Odoo rechazó la autenticación ({URL})")
_M = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object", allow_none=True)


def odoo(model, method, *args, **kw):
    """Solo se reintentan lecturas. 'cannot marshal None' = el método se ejecutó y no devuelve valor."""
    read = method in ("search_read", "read", "search", "search_count")
    for attempt in range(1, 4):
        try:
            return _M.execute_kw(DB, UID, PWD, model, method, list(args), kw)
        except xmlrpc.client.Fault as e:
            if "cannot marshal None" in str(e):
                return None
            raise
        except (xmlrpc.client.ProtocolError, OSError):
            if not read or attempt == 3:
                raise
            time.sleep(3 * attempt)


def sr(model, domain, fields, **kw):
    return odoo(model, "search_read", domain, fields=fields, **kw)


def lines(move_id, code):
    return sr("account.move.line", [("move_id", "=", move_id), ("account_id.code", "=", code)],
              ["id", "account_id", "balance", "amount_residual", "matched_debit_ids", "matched_credit_ids", "reconciled"])


def counterpart_lines(line):
    parts = sr("account.partial.reconcile", [("id", "in", line["matched_debit_ids"] + line["matched_credit_ids"])],
               ["debit_move_id", "credit_move_id"])
    return {p[k][0] for p in parts for k in ("debit_move_id", "credit_move_id")} - {line["id"]}


log.info(f"=== Cancelación de facturas duplicadas | {LOCAL_ODOO.upper()} | {'EN SECO' if DRY_RUN else 'REAL'} | {URL} ===")
rows = []
for so in SO_NAMES:
    invs = sr("account.move", [("invoice_origin", "=", so), ("move_type", "=", "out_invoice"), ("state", "=", "posted")],
              ["id", "name", "payment_state", "l10n_mx_edi_cfdi_uuid", "amount_total"], order="id asc")
    uuids = {(i["l10n_mx_edi_cfdi_uuid"] or "").upper() for i in invs}
    keep = [i for i in invs if i["payment_state"] in ("paid", "in_payment", "partial")]
    extra = [i for i in invs if i not in keep]
    if len(uuids) != 1 or len(keep) != 1 or not extra:
        log.warning(f"{so}: se omite (facturas {len(invs)}, UUID distintos {len(uuids)}, cobradas {len(keep)})")
        rows.append({"SO": so, "Resultado": f"OMITIDO: {len(invs)} facturas, {len(uuids)} UUID, {len(keep)} cobradas"})
        continue
    keep = keep[0]
    keep_line = lines(keep["id"], ACC_SALIDA)
    for inv in extra:
        cxc = sr("account.move.line", [("move_id", "=", inv["id"]), ("account_type", "=", "asset_receivable"), ("reconciled", "=", True)], ["id"])
        if cxc:
            rows.append({"SO": so, "Factura sobrante": inv["name"], "Resultado": "OMITIDO: su CxC está conciliada"})
            continue
        sal = lines(inv["id"], ACC_SALIDA)
        outs = set()
        for ln in sal:
            outs |= counterpart_lines(ln) - {k["id"] for k in keep_line}
        row = {"SO": so, "Factura que se queda": keep["name"], "Factura sobrante": inv["name"], "UUID": inv["l10n_mx_edi_cfdi_uuid"],
               "Total": inv["amount_total"], "Salida conciliada": len(outs)}
        if DRY_RUN:
            row["Resultado"] = f"[SECO] se cancelaría{' y se reconciliaría la salida contra ' + keep['name'] if outs else ''}"
            log.info(f"{so} {inv['name']}: {row['Resultado']}")
            rows.append(row)
            continue
        if outs:   # 1) liberar la salida de la sobrante
            odoo("account.move.line", "remove_move_reconcile", [ln["id"] for ln in sal if ln["matched_debit_ids"] or ln["matched_credit_ids"]])
        odoo("account.move", "button_draft", [inv["id"]])          # 2) cancelar solo en Odoo
        odoo("account.move", "button_cancel", [inv["id"]])
        state = sr("account.move", [("id", "=", inv["id"])], ["state"])[0]["state"]
        odoo("account.move", "message_post", [inv["id"]], body=(f"Cancelada solo en Odoo: duplicado de {keep['name']} con el mismo CFDI "
                                                               f"{inv['l10n_mx_edi_cfdi_uuid']} (VoBo de Finanzas, 3-dic). El CFDI sigue vigente en {keep['name']}."))
        if outs:   # 3) salida contra la factura que se queda
            free = sr("account.move.line", [("id", "in", list(outs) + [k["id"] for k in keep_line]), ("reconciled", "=", False)], ["id"])
            if len(free) >= 2:
                odoo("account.move.line", "reconcile", [f["id"] for f in free])
        kl = lines(keep["id"], ACC_SALIDA)
        row["Resultado"] = f"{state}; 205.06.003 de {keep['name']}: saldo {sum(k['amount_residual'] for k in kl):,.2f}"
        log.info(f"{so} {inv['name']}: {row['Resultado']}")
        rows.append(row)

path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "finanzas",
                    f"Cancelacion_duplicadas_{LOCAL_ODOO}_{'seco_' if DRY_RUN else ''}{datetime.now():%Y-%m-%d_%H%M}.csv")
os.makedirs(os.path.dirname(path), exist_ok=True)
cols = ["SO", "Factura que se queda", "Factura sobrante", "UUID", "Total", "Salida conciliada", "Resultado"]
with open(path, "w", newline="", encoding="utf-8-sig") as f:
    w = csv.DictWriter(f, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)
log.info(f"=== {len(rows)} filas | CSV: {path} ===")
