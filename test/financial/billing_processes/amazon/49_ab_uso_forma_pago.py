"""
49_ab_uso_forma_pago.py -- Deja AB-1044, AB-1270 y AB-1427 como su CFDI (XML que paso
Luis el 30-dic): uso G03, forma de pago 99 y metodo PPD. No timbra nada: el CFDI es de
Amazon y no cambia.

Odoo no guarda el metodo de pago: lo calcula con el vencimiento (PPD si vence en un mes
posterior al de la factura). El plazo no se puede cambiar en una factura publicada
(rechazado el 30-dic), asi que se mueve el vencimiento a 30 dias. Si Odoo tampoco lo
permite, quedan uso y forma de pago y se avisa (SIN_PPD).

Uso:
    & $py 49_ab_uso_forma_pago.py                    # simulacion
    & $py 49_ab_uso_forma_pago.py --aplicar --solo AB-1427
    & $py 49_ab_uso_forma_pago.py --aplicar
"""
import json
import os
import sys
import xmlrpc.client
from datetime import date, timedelta

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _dir)
from _amz_common import validar_entorno, OdooModelProxy  # noqa: E402

APLICAR = '--aplicar' in sys.argv
SOLO = sys.argv[sys.argv.index('--solo') + 1].split(',') if '--solo' in sys.argv else None
# UUID y total del XML; el archivo no se sube al repo (ver 46)
with open(os.path.join(_dir, 'barrido_dic', 'cfdis_46.json'), encoding='utf-8') as fh:
    AB = {f'{c[1]}-{c[2]}': (c[5], c[10]) for c in json.load(fh) if c[0] == 'I'}
CAMPOS = ['id', 'name', 'state', 'l10n_mx_edi_cfdi_uuid', 'amount_total', 'amount_residual', 'payment_state', 'date',
          'l10n_mx_edi_usage', 'l10n_mx_edi_payment_method_id', 'l10n_mx_edi_payment_policy',
          'invoice_payment_term_id', 'invoice_date_due']
FIJOS = ['state', 'l10n_mx_edi_cfdi_uuid', 'amount_total', 'amount_residual', 'payment_state', 'date']


def leer(odoo, nombre):
    r = odoo.execute_kw('account.move', 'search_read', [[('name', '=', nombre), ('move_type', '=', 'out_invoice')]],
                        {'fields': CAMPOS})
    if len(r) != 1:
        raise Exception(f"{len(r)} facturas con el nombre {nombre}")
    return r[0]


def main():
    validar_entorno()
    odoo = OdooModelProxy(timeout=120)
    forma = odoo.execute_kw('l10n_mx_edi.payment.method', 'search', [[('code', '=', '99')]],
                            {'context': {'active_test': False}})
    if len(forma) != 1:
        sys.exit(f"Catalogo distinto al esperado: forma 99 {forma}")
    vals = {'l10n_mx_edi_usage': 'G03', 'l10n_mx_edi_payment_method_id': forma[0]}
    for nombre, (uuid, total) in AB.items():
        if SOLO and nombre not in SOLO:
            continue
        a = leer(odoo, nombre)
        print(nombre, 'ANTES  ', a)
        if (a['l10n_mx_edi_cfdi_uuid'] or '').upper() != uuid or abs(a['amount_total'] - total) > 0.01 \
                or a['state'] != 'posted':
            print(nombre, 'REVISAR: el UUID, el total o el estado no coinciden con el XML')
            continue
        if not APLICAR:
            continue
        odoo.execute_kw('account.move', 'write', [[a['id']], vals])
        vence = (date.fromisoformat(a['date']) + timedelta(days=30)).isoformat()
        try:
            odoo.execute_kw('account.move', 'write', [[a['id']], {'invoice_date_due': vence}])
        except xmlrpc.client.Fault as e:
            print(nombre, 'SIN_PPD:', e.faultString.strip()[-200:])
        d = leer(odoo, nombre)
        print(nombre, 'DESPUES', d)
        ok = (d['l10n_mx_edi_usage'] == 'G03' and d['l10n_mx_edi_payment_method_id'][0] == forma[0]
              and all(a[c] == d[c] for c in FIJOS))
        print(nombre, f"OK ({d['l10n_mx_edi_payment_policy']})" if ok else 'REVISAR: no quedo como el XML o cambio algo mas')
        if not ok:
            sys.exit(1)


if __name__ == '__main__':
    main()
