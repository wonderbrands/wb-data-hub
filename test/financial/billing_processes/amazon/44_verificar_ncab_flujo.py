"""44_verificar_ncab_flujo.py -- SOLO LECTURA. Dice si el flujo de NC emitio las 10
NCAB que 42 sembro el 23-dic-2026 (camino FLUJO): estado en mkp_refunds, NC en Odoo,
total y fecha contra el CFDI, costo y saldo.
    & $py 44_verificar_ncab_flujo.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dotenv import load_dotenv  # noqa: E402
# El mismo .env que usa _barrido_dic para Odoo 15; no se imprime.
load_dotenv(r'C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\main_repos\wb-data-hub\.env')
os.environ['AMZ_ENTORNO'] = 'prod'
from _amz_common import get_db_connection, OdooModelProxy, validar_entorno, ENTORNO  # noqa: E402
import _barrido_dic as B  # noqa: E402

FOLIOS = ('38', '41', '42', '44', '46', '47', '49', '50', '51', '52')

validar_entorno()
odoo = B.SoloLectura(OdooModelProxy(timeout=60))
db = get_db_connection()
cur = db.cursor(dictionary=True)
cur.execute(f"""SELECT order_id, invoice, uuid, total, date FROM somos_reyes.amz_b2b_invoices
                WHERE series = 'NCAB' AND invoice IN ({','.join(['%s'] * len(FOLIOS))})""", FOLIOS)
cfdis = sorted(cur.fetchall(), key=lambda r: int(r['invoice']))
bien = 0
for c in cfdis:
    cur.execute(f"""SELECT status, refund_type, refund_amount, error_log, odoo_refund_name, updated_at
                    FROM finance.mkp_refunds_{ENTORNO} WHERE marketplace = 'AMAZON' AND mkp_order_id = %s""",
                (c['order_id'],))
    filas = cur.fetchall()
    ncs = odoo.execute_kw('account.move', 'search_read', [[
        ('l10n_mx_edi_cfdi_uuid', 'in', [c['uuid'].upper(), c['uuid'].lower()]), ('move_type', '=', 'out_refund'),
        ('state', '!=', 'cancel')]], {'fields': ['name', 'state', 'date', 'invoice_date', 'amount_total',
                                                 'amount_residual', 'reversed_entry_id']})
    ok = (len(ncs) == 1 and ncs[0]['state'] == 'posted' and ncs[0]['name'] == f"NCAB-{c['invoice']}"
          and abs(ncs[0]['amount_total'] - float(c['total'])) <= 0.02
          and str(ncs[0]['invoice_date']) == str(c['date'])[:10])
    bien += ok
    print(f"{'OK   ' if ok else 'FALTA'} NCAB-{c['invoice']} {c['order_id']} CFDI {c['total']} {str(c['date'])[:10]}")
    for n in ncs:
        costo = odoo.execute_kw('account.move.line', 'search_count',
                                [[('move_id', '=', n['id']), ('display_type', '=', 'cogs')]])
        print(f"       Odoo {n['name']} {n['state']} contable {n['date']} total {n['amount_total']} "
              f"saldo {n['amount_residual']} costo {costo} lineas | {(n['reversed_entry_id'] or ['', '-'])[1][:30]}")
    for f in filas:
        print(f"       tabla {f['status']} tipo {f['refund_type']} {f['refund_amount']} {f['odoo_refund_name']} "
              f"{f['updated_at']} | {(f['error_log'] or '')[:200]}")
db.close()
print(f"=== {bien} de {len(FOLIOS)} NCAB emitidas ({len(cfdis)} CFDI encontrados)")
