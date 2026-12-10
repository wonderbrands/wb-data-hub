# ── Ajuste de centavos de los cobros que quedaron con tope al saldo (VoBo de Finanzas del 27-nov, fila 2) ──
# Antes del 25-nov el 04 aplicaba el cobro con tope al saldo de la factura aunque la diferencia fuera de centavos:
# el pago de Odoo quedó por el saldo (p. ej. $2,153.98) y los centavos depositados por MP ($0.02) no entraron.
# Con la regla actual (±$0.15) esa diferencia va a 704.23.001. Este script la registra igual:
#   asiento MISC ref 'MLCOB-CENT:<payment_id>' con la fecha del pago:
#     Debe  la cuenta de liquidez del pago (transitoria de MP, la misma que el pago)   $centavos
#     Haber 704.23.001                                                                  $centavos
#   y deja el cobro en finance.mkp_payments_prod como ODOO_PAID con la nota de centavos.
# Solo toma ODOO_PAID_CAPPED cuyo "sin aplicar" es <= CENTS_TOLERANCE. Idempotente por ref.
# LOCAL_DRY_RUN = True: solo lista. Producción: LOCAL_ODOO="prod", DRY_RUN=false y CONFIRMAR_PROD="AJUSTAR".
import os
import re
import xmlrpc.client
import MySQLdb

try:
    from dotenv import load_dotenv
    load_dotenv(r"C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Repos\wb-data-hub\.env", override=False)
except ImportError:
    pass

# ══ PRUEBA LOCAL: editar aquí ═════════════════════════════════
LOCAL_DRY_RUN = True
LOCAL_ODOO    = "prod"                 # prod | test
# ══════════════════════════════════════════════════════════════
DRY_RUN = os.getenv("DRY_RUN", str(LOCAL_DRY_RUN)).strip().lower() == "true"
ODOO_TARGET = os.getenv("LOCAL_ODOO", LOCAL_ODOO)
CENTS_TOLERANCE = float(os.getenv("CENTS_TOLERANCE", "0.15")) + 0.0001
ACCOUNT_CODE_CENTS = "704.23.001"
JOURNAL_CODE_MISC = "MISC"
PREFIX = "MLCOB-CENT:"
if ODOO_TARGET == "prod" and not DRY_RUN and os.getenv("CONFIRMAR_PROD") != "AJUSTAR":
    raise SystemExit("Escritura en producción: falta CONFIRMAR_PROD=AJUSTAR")

URL = (os.getenv("ODOO_TEST_URL") if ODOO_TARGET == "test" else os.getenv("odoo_urlV18")).strip()
DB = (os.getenv("ODOO_TEST_DB") if ODOO_TARGET == "test" else os.getenv("odoo_dbV18")).strip()
PWD = os.getenv("odoo_password_dataV18")
UID = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common").authenticate(DB, os.getenv("odoo_user_dataV18"), PWD, {})
M = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object", allow_none=True)


def call(model, method, *args, **kw):
    return M.execute_kw(DB, UID, PWD, model, method, list(args), kw)


def sr(model, domain, fields, **kw):
    return call(model, "search_read", domain, fields=fields, **kw)


memo_field = "memo" if "memo" in call("account.payment", "fields_get", attributes=["type"]) else "communication"
company = sr("res.company", [], ["fiscalyear_lock_date", "tax_lock_date", "sale_lock_date"])[0]
lock = max([d for d in (company["fiscalyear_lock_date"], company["tax_lock_date"], company["sale_lock_date"]) if d] or [""])
journal_misc = sr("account.journal", [("code", "=", JOURNAL_CODE_MISC)], ["id"])[0]["id"]
acc_cents = sr("account.account", [("code", "=", ACCOUNT_CODE_CENTS)], ["id"])[0]["id"]

db = MySQLdb.connect(host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"), passwd=os.getenv("DB_PASSWORD"),
                     db=os.getenv("DB_NAME"), charset="utf8mb4")
cur = db.cursor()
cur.execute("""SELECT id, payment_id, error_log FROM finance.mkp_payments_prod
               WHERE marketplace = 'MERCADO_LIBRE' AND status = 'ODOO_PAID_CAPPED'""")
for row_id, pid, note in cur.fetchall():
    m = re.search(r"a (\S+); sin aplicar \$([\d,]+\.\d\d)", note or "")
    if not m:
        print(pid, "| nota sin formato de tope: se omite")
        continue
    inv_name, cents = m.group(1), float(m.group(2).replace(",", ""))
    if cents > CENTS_TOLERANCE:
        print(pid, f"| sin aplicar ${cents:,.2f} > tolerancia: no es centavo, se omite")
        continue
    pay = sr("account.payment", [(memo_field, "=", f"MP {pid}"), ("state", "!=", "canceled")], ["id", "name", "date", "move_id", "partner_id"])
    if len(pay) != 1:
        print(pid, f"| {len(pay)} pagos en Odoo con memo MP {pid}: se omite")
        continue
    pay = pay[0]
    if lock and pay["date"] <= lock:
        print(pid, f"| {pay['name']} del {pay['date']} en periodo cerrado (bloqueo {lock}): se omite")
        continue
    liq = [ln for ln in sr("account.move.line", [("move_id", "=", pay["move_id"][0])], ["account_id", "debit"]) if ln["debit"] > 0]
    if len(liq) != 1:
        print(pid, f"| {pay['name']}: no se identifica la línea de liquidez ({len(liq)}): se omite")
        continue
    ref = PREFIX + str(pid)
    msg = f"{pay['name']} ({inv_name}): +${cents:.2f} {liq[0]['account_id'][1]} / {ACCOUNT_CODE_CENTS}, fecha {pay['date']}"
    if DRY_RUN:
        print(pid, "| [SECO]", msg)
        continue
    found = call("account.move", "search", [("ref", "=", ref), ("state", "!=", "cancel")], limit=1)
    move_id = found[0] if found else call("account.move", "create", {
        "move_type": "entry", "journal_id": journal_misc, "date": pay["date"], "ref": ref,
        "line_ids": [(0, 0, {"account_id": liq[0]["account_id"][0], "partner_id": pay["partner_id"][0] if pay["partner_id"] else False,
                             "debit": cents, "credit": 0, "name": f"Centavos cobro MP {pid}"}),
                     (0, 0, {"account_id": acc_cents, "partner_id": pay["partner_id"][0] if pay["partner_id"] else False,
                             "debit": 0, "credit": cents, "name": f"Centavos cobro MP {pid}"})]})
    move = sr("account.move", [("id", "=", move_id)], ["name", "state"])[0]
    if move["state"] == "draft":
        call("account.move", "action_post", [move_id])
        move = sr("account.move", [("id", "=", move_id)], ["name", "state"])[0]
    cur.execute("UPDATE finance.mkp_payments_prod SET status = 'ODOO_PAID', error_log = %s WHERE id = %s",
                (f"Centavos +{cents:.2f} a {ACCOUNT_CODE_CENTS} en {inv_name} (ajuste {move['name']}; antes tope al saldo)", row_id))
    db.commit()
    print(pid, "|", msg, "->", move["name"])
db.close()
