"""
21_corregir_facturas_27nov.py -- USO UNICO. Dos facturas que reporto Finanzas
(Jero, 26-nov, hoja de ruta punto 2), ambas por 502 de Odoo el 23-nov:

  A. INV/2026/286552 (SO10431536, Business, CFDI de Amazon AB-1317): 01 la
     creo, el write del UUID devolvio 502 y se publico sin UUID ni narracion
     (desde el 27-nov 01 confirma ese write leyendo). Aqui se le pone el UUID
     y la narracion del CFDI de Amazon; despues 16_traslado_amzb la pasa a
     AMZB como AB-1317.
  B. TIMBRADO_FALLIDO: B2C publicadas sin timbrar (INV/2026/286847, SO10435797,
     23-nov). Ya pasaron las 72 h del SAT: se regresa a borrador, la fecha
     pasa al dia de hoy (si sigue siendo el mismo mes de la venta), se publica,
     se timbra y se vuelven a conciliar la CxC y la 205.06.003. Si el mes ya
     cambio, no se toca y se reporta.

Simulacion por defecto; escribe con --aplicar.
  $env:AMZ_ENTORNO='prod'; python 21_corregir_facturas_27nov.py [--aplicar]
"""
import os
import sys
import json
import logging
import importlib.util
from datetime import datetime, timedelta, timezone

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(_dir)
from _amz_common import (ENTORNO, TBL_BILLING, MARKETPLACE, UTC_local, validar_entorno,  # noqa: E402
                         OdooModelProxy, get_db_connection, ejecutar_sin_retorno)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('21_corregir_facturas')
APLICAR = '--aplicar' in sys.argv


def cargar(nombre, archivo):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(_dir, archivo))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def uuid_sin_sellar(odoo, db):
    """A: B2B en ODOO_B2B_LINKED cuya factura de Odoo no tiene el UUID."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT id, odoo_so_name, raw_json FROM {TBL_BILLING}
                    WHERE marketplace = %s AND status = 'ODOO_B2B_LINKED'
                      AND processed_at >= '2026-11-01'""", (MARKETPLACE,))
    filas = cur.fetchall()
    cur.close()
    casos = []
    for f in filas:
        raw = json.loads(f['raw_json'] or '{}')
        for fac in raw.get('facturas_odoo') or []:
            casos.append((f['odoo_so_name'], fac.get('factura'), fac.get('uuid'),
                          raw.get('cfdi_amazon_business') or {}))
    nombres = [c[1] for c in casos if c[1]]
    sin_uuid = set()
    for i in range(0, len(nombres), 300):
        for m in odoo.execute_kw('account.move', 'search_read',
                                 [[('name', 'in', nombres[i:i + 300]), ('state', '=', 'posted'),
                                   ('l10n_mx_edi_cfdi_uuid', '=', False)]], {'fields': ['name']}):
            sin_uuid.add(m['name'])
    return [c for c in casos if c[1] in sin_uuid]


def corregir_uuid(odoo, so, factura, uuid, cfdi):
    m = odoo.execute_kw('account.move', 'search_read', [[('name', '=', factura)]], {'fields': ['id']})[0]
    folio = cfdi.get('folio') if cfdi.get('n_cfdi') == 1 else None
    vals = {'l10n_mx_edi_cfdi_uuid': uuid,
            'narration': f"CFDI Amazon Business {cfdi.get('series') or ''}-{folio or ''} | UUID {uuid}"}
    log.info(f"A {so} {factura}: UUID {uuid} {'(aplicando)' if APLICAR else '(simulacion)'}")
    if not APLICAR:
        return 'SE_CORREGIRIA'
    odoo.execute_kw('account.move', 'write', [[m['id']], vals], {'context': {'tracking_disable': True}})
    r = odoo.execute_kw('account.move', 'read', [[m['id']]], {'fields': ['l10n_mx_edi_cfdi_uuid']})[0]
    return 'OK' if (r['l10n_mx_edi_cfdi_uuid'] or '').upper() == uuid.upper() else 'NO_QUEDO'


def timbrado_fallido(odoo, db):
    """B: ODOO_INVOICED con TIMBRADO_FALLIDO cuya factura sigue sin UUID."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT id, mkp_order_id, odoo_so_name, raw_json FROM {TBL_BILLING}
                    WHERE marketplace = %s AND status = 'ODOO_INVOICED'
                      AND error_log LIKE 'TIMBRADO_FALLIDO%%'""", (MARKETPLACE,))
    filas = cur.fetchall()
    cur.close()
    salida = []
    for f in filas:
        for fac in (json.loads(f['raw_json'] or '{}').get('facturas_odoo') or []):
            m = odoo.execute_kw('account.move', 'search_read',
                                [[('name', '=', fac.get('factura')), ('state', '=', 'posted')]],
                                {'fields': ['id', 'name', 'invoice_date', 'l10n_mx_edi_cfdi_uuid',
                                            'amount_total', 'payment_state']})
            if m and not m[0]['l10n_mx_edi_cfdi_uuid']:
                salida.append((f, m[0]))
    return salida


def retimbrar(odoo, db, m01, m16, fila, inv, hoy):
    if str(inv['invoice_date'])[:7] != hoy[:7]:
        return 'OTRO_MES', f"fecha {inv['invoice_date']}: el mes ya cerro, no se re-fecha"
    if not APLICAR:
        return 'SE_RETIMBRARIA', f"{inv['invoice_date']} -> {hoy}"
    antes = m16.conciliaciones(odoo, inv['id'])
    foto = m16.foto_iva_cxc(odoo, inv['id'])
    ejecutar_sin_retorno(odoo, 'account.move', 'button_draft', [inv['id']])
    odoo.execute_kw('account.move', 'write', [[inv['id']], {'invoice_date': hoy, 'date': hoy}],
                    {'context': {'tracking_disable': True}})
    m16.restaurar_iva_cxc(odoo, inv['id'], foto)
    odoo.execute_kw('account.move', 'action_post', [[inv['id']]])
    m16.reconciliar(odoo, inv['id'], antes)
    uuid, error = m01.timbrar(odoo, inv['id'], inv['name'])
    r = odoo.execute_kw('account.move', 'read', [[inv['id']]],
                        {'fields': ['state', 'invoice_date', 'amount_total', 'payment_state']})[0]
    if uuid:
        raw = json.loads(fila['raw_json'] or '{}')
        for fac in raw.get('facturas_odoo') or []:
            if fac.get('factura') == inv['name']:
                fac.update({'uuid': uuid, 'fecha': hoy, 'timbre': 'OK'})
        cur = db.cursor()
        cur.execute(f"""UPDATE {TBL_BILLING} SET cfdi_uuid = %s, raw_json = %s,
                        error_log = %s WHERE id = %s""",
                    (uuid, json.dumps(raw, ensure_ascii=False, default=str),
                     f"RETIMBRADA {hoy} (21_corregir_facturas_27nov): el timbrado del "
                     f"{inv['invoice_date']} fallo por 502", fila['id']))
        db.commit()
        cur.close()
    detalle = (f"{r['state']} {r['invoice_date']} total {inv['amount_total']}->{r['amount_total']} "
               f"pago {inv['payment_state']}->{r['payment_state']} | UUID {uuid or '-'} {error or ''}")
    return ('OK' if uuid and abs(r['amount_total'] - inv['amount_total']) < 0.005 else 'REVISAR'), detalle


def main():
    validar_entorno()
    log.info(f"21 | {ENTORNO} | {'APLICAR' if APLICAR else 'SIMULACION'}")
    odoo = OdooModelProxy(timeout=300)
    db = get_db_connection()
    m01 = cargar('m01', '01_amz_billing.py')
    m16 = cargar('m16', '16_traslado_amzb.py')
    hoy = (datetime.now(timezone.utc) + timedelta(hours=UTC_local)).strftime('%Y-%m-%d')

    for so, factura, uuid, cfdi in uuid_sin_sellar(odoo, db):
        log.info(f"A {so} {factura}: {corregir_uuid(odoo, so, factura, uuid, cfdi)}")
    for fila, inv in timbrado_fallido(odoo, db):
        estado, detalle = retimbrar(odoo, db, m01, m16, fila, inv, hoy)
        log.info(f"B {fila['odoo_so_name']} {inv['name']}: {estado} {detalle}")
    db.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
