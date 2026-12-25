"""
00_diag_mkp_cobros.py
---------------------
Que aplicaria 04 en PRODUCCION, sin leer Odoo. Solo SELECT.

Toma los cobros de la fuente (_mkp_cobros) y las facturas de la tabla de control
de 01 (finance.mkp_billing_prod), y los pasa por la misma decision de 04.
SUPUESTOS: la factura sigue con todo su saldo; su total es el pagado por el
cliente, salvo que 01 haya anotado otro (TOTAL_DISTINTO). Las ventas anteriores
a noviembre no estan en esa tabla: salen aparte.

    MKP=TIKTOK MKP_ENTORNO=prod MKP_COBROS_DESDE=2026-12-01 python 00_diag_mkp_cobros.py
"""
import os
import re
import sys
import json
import importlib.util
from collections import Counter

os.environ['MKP_COBROS_DRY_RUN'] = '1'
_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _dir)
_spec = importlib.util.spec_from_file_location('loader', os.path.join(_dir, '04_mkp_loader_cobros.py'))
loader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loader)

from _mkp_common import MARKETPLACE, TBL_BILLING, a_float, get_db_connection
from _mkp_cobros import ST_PENDING, leer_cobros, primer_dia

CXC = 1
FACTURADA = ('ODOO_INVOICED', 'ALREADY_ODOO_INVOICED', 'FACTURA_SIN_TIMBRE', 'TIMBRADO_PENDIENTE')


def facturas_de(b):
    """Las facturas que 01 vio en Odoo, con la forma que espera decidir()."""
    if b['status'] not in FACTURADA:
        return []
    nota = b['error_log'] or ''
    distinto = re.search(r'TOTAL_DISTINTO: ([\d,]+\.\d\d)', nota)
    total = float(distinto.group(1).replace(',', '')) if distinto \
        else a_float(json.loads(b['raw_json'] or '{}').get('referencia'))
    nombre = re.search(r'INV/\d+/\d+', nota)
    f = {'id': 1, 'name': nombre.group(0) if nombre else b['odoo_so_name'], 'state': 'posted',
         'invoice_origin': 'a, b' if '(factura global)' in nota else b['odoo_so_name'],
         'amount_total': total, 'amount_residual': total, 'payment_state': 'not_paid',
         'l10n_mx_edi_cfdi_uuid': b['status'] in FACTURADA[:2], 'l10n_mx_edi_cfdi_sat_state': '',
         'cuentas': {(2, 'otra cuenta')} if 'CXC_INCORRECTA' in nota else {(CXC, '')}}
    return [f, dict(f, id=2)] if 'MAS_DE_UNA_FACTURA' in nota else [f]


def main():
    db = get_db_connection()
    cur = db.cursor(dictionary=True)
    cur.execute('SET SESSION TRANSACTION READ ONLY')
    desde = primer_dia()
    filas, avisos, notas = leer_cobros(cur, desde)
    cur.execute(f"SELECT mkp_order_id, odoo_so_name, status, error_log, raw_json FROM {TBL_BILLING} "
                f"WHERE marketplace = %s", (MARKETPLACE,))
    billing = {b['mkp_order_id']: b for b in cur.fetchall()}
    cobros = [{'mkp_order_id': f['order_id'], 'payment_id': f['payment_id'], 'amount': f['amount'],
               'date_released': f['fecha'], 'status': f['status']} for f in filas]
    datos = {}
    for i in range(0, len(cobros), 1000):
        datos.update(loader.leer_mysql(cur, cobros[i:i + 1000]))
    db.close()

    cuenta, monto, hechos = Counter(), Counter(), []
    for c in cobros:
        b = billing.get(c['mkp_order_id'])
        if c['status'] != ST_PENDING:
            causa = c['status']
        elif not b:
            causa = 'VENTA_ANTERIOR_A_NOVIEMBRE (solo se sabe en Odoo)'
        else:
            try:
                hechos.append(loader.decidir(c, datos[c['mkp_order_id']], facturas_de(b), CXC))
                causa = 'SE_APLICARIA'
            except loader.NoAplicar as e:
                causa = loader.causa_de(e.estado, str(e))
                if causa == 'NO_INVOICE':
                    causa += f" ({b['status']})"
        cuenta[causa] += 1
        monto[causa] += a_float(c['amount'])
    print(f"\n{MARKETPLACE}: pagos desde {desde}, {len(cobros)} filas")
    for causa, n in cuenta.most_common():
        print(f"  {causa:<52}{n:>6}{monto[causa]:>16,.2f}")
    print(f"  A facturas {sum(d['pago'] for d in hechos):,.2f} | cupones "
          f"{sum(d['cupon'] for d in hechos):,.2f} en {sum(1 for d in hechos if d['cupon'])} asientos | "
          f"centavos {sum(d['centavos'] for d in hechos):+,.2f}")
    for a in avisos + notas:
        print('  -', a)


if __name__ == '__main__':
    main()
