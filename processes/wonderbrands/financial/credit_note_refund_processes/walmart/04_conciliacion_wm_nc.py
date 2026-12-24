"""
04_conciliacion_wm_nc.py
------------------------
CONCILIACION DE LAS NC DE WALMART.

03 publica la NC sin conciliar. Aqui se concilia con su factura, SIN base de
efectivo (no_cash_basis: no nacen CBMX), solo cuando es seguro que Walmart no
paga la venta. Una venta cobrada necesita el reverso del cobro, y el flujo de
cobros de Walmart (diario WMT, 102.03.008) aun no existe: esa NC queda abierta
y en el reporte.

  Situacion                                           Que hace
  Walmart cancelo el pedido y no hay pago             concilia con la factura
  Sin pago ni descuento en el reporte de Walmart      concilia con la factura
    tras WM_NC_DIAS_SIN_PAGO dias de completada
  COBRO_POR_REVERSAR    Walmart pago la venta o ya    espera
    desconto la devolucion, o la factura esta pagada
  VENTA_POR_PAGAR       aun dentro del plazo          espera
  SALDO_INSUFICIENTE    la factura debe menos que     espera
    la NC

WM_NC_DIAS_SIN_PAGO = 60: de 614 devoluciones con descuento, el 99 % llego en
31 dias y la mas tardia en 59 (17-dic-2026).

SALIDA
  NC_APPLIED_INVOICE, o NC_PAYMENT_REVERSED si alguien ya la concilio con un
  pago. nc_wm_sin_conciliar_<fecha>.csv con las abiertas, su antiguedad y causa.

BLINDAJE: el saldo se lee de Odoo justo antes de conciliar y el resultado se
confirma leyendo. Si la lectura falla, no se escribe.
"""

import os
import sys
import csv
import json
import logging
import xmlrpc.client
from datetime import datetime, date

from _wm_nc_common import (TBL_REFUNDS, EVENTO_CANCELADA, DRY_RUN, ORDER_IDS, leer, causa_corta,
                           resumen_por_clave)
from _wm_common import (ENTORNO, MARKETPLACE, OdooModelProxy, OdooWriteUncertain, configurar_log,
                        validar_entorno, banner, notify_slack, get_db_connection, a_float, ahora_cdmx)

configurar_log()
log = logging.getLogger(__name__)

DIAS_SIN_PAGO = int(os.getenv('WM_NC_DIAS_SIN_PAGO', '60'))
REPORTE_DIR = os.getenv('WM_REPORTE_DIR', os.path.dirname(os.path.abspath(__file__)))
COLUMNAS = ['nc', 'fecha_nc', 'dias_abierta', 'saldo_nc', 'pedido', 'devolucion', 'so', 'factura',
            'factura_debe', 'venta_pagada', 'egreso', 'egreso_fecha', 'causa']


def lineas_cxc(odoo, move_id):
    return odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', '=', move_id), ('account_type', '=', 'asset_receivable')]],
        {'fields': ['id', 'account_id', 'amount_residual', 'reconciled', 'matched_debit_ids']})


def saldo(lineas):
    return round(abs(sum(a_float(l['amount_residual']) for l in lineas)), 2)


def conciliada_con_pago(odoo, de_nc):
    """True si la contraparte de la NC es un pago y no la factura."""
    parciales = [p for l in de_nc for p in l['matched_debit_ids']]
    if not parciales:
        return False
    cargos = odoo.execute_kw('account.partial.reconcile', 'read', [parciales], {'fields': ['debit_move_id']})
    lineas = odoo.execute_kw('account.move.line', 'read', [[p['debit_move_id'][0] for p in cargos]],
                             {'fields': ['move_type']})
    return any(l['move_type'] != 'out_invoice' for l in lineas)


def decidir(r, pagos, debe, saldo_nc, hoy):
    """None = conciliar con la factura; si no, la causa de la espera."""
    if debe <= 0.005:
        return 'COBRO_POR_REVERSAR: la factura ya esta pagada en Odoo'
    if pagos.get('venta_pagada') or pagos.get('egreso') is not None:
        return 'COBRO_POR_REVERSAR: Walmart pago la venta o ya desconto la devolucion'
    dias = (hoy - r['fecha'].date()).days
    if r['source_event'] != EVENTO_CANCELADA and dias < DIAS_SIN_PAGO:
        return f"VENTA_POR_PAGAR: sin pago en el reporte; se espera hasta {DIAS_SIN_PAGO} dias (van {dias})"
    if debe < saldo_nc - 0.005:
        return f"SALDO_INSUFICIENTE: la factura debe {debe:,.2f} y la NC es de {saldo_nc:,.2f}"
    return None


def procesar(odoo, r, fila, hoy):
    """(status, causa). status None = la NC sigue abierta."""
    nc = odoo.execute_kw('account.move', 'read', [[r['odoo_refund_id']]], {'fields': ['state', 'invoice_date']})
    if not nc or nc[0]['state'] != 'posted':
        return None, f"NC_NO_PUBLICADA: la NC {r['odoo_refund_id']} no esta publicada en Odoo"
    de_nc, de_factura = lineas_cxc(odoo, r['odoo_refund_id']), lineas_cxc(odoo, r['odoo_invoice_id'])
    saldo_nc, debe = saldo(de_nc), saldo(de_factura)
    pagos = json.loads(r['raw_json']).get('pagos') or {}
    fila.update(fecha_nc=nc[0]['invoice_date'], saldo_nc=saldo_nc, factura_debe=debe,
                dias_abierta=(hoy - date.fromisoformat(str(nc[0]['invoice_date']))).days,
                venta_pagada=pagos.get('venta_pagada') or '', egreso=pagos.get('egreso') or '',
                egreso_fecha=pagos.get('egreso_fecha') or '')
    if saldo_nc <= 0.005:
        return ('NC_PAYMENT_REVERSED' if conciliada_con_pago(odoo, de_nc) else 'NC_APPLIED_INVOICE'), None
    causa = decidir(r, pagos, debe, saldo_nc, hoy)
    if causa:
        return None, causa
    if len({l['account_id'][0] for l in de_nc + de_factura}) != 1:
        return None, 'CXC_DISTINTA: la NC y su factura no estan en la misma cuenta'
    if DRY_RUN:
        return 'NC_APPLIED_INVOICE', None
    ids = [l['id'] for l in de_nc + de_factura if not l['reconciled']]
    try:
        odoo.execute_kw('account.move.line', 'reconcile', [ids], {'context': {'no_cash_basis': True}})
    except OdooWriteUncertain as e:
        log.warning(f"{r['odoo_refund_name']}: conciliacion incierta, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            return None, f"CONCILIACION_RECHAZADA: {e.faultString[-300:]}"
    quedo = saldo(lineas_cxc(odoo, r['odoo_refund_id']))
    fila['saldo_nc'] = quedo
    if quedo > 0.005:
        return None, f"CONCILIACION_INCOMPLETA: la NC conserva {quedo:,.2f}"
    return 'NC_APPLIED_INVOICE', None


def run():
    validar_entorno()
    db = get_db_connection()
    filas = leer(db, f"""
        SELECT id, mkp_order_id, ml_claim_id, source_event, refund_amount, odoo_so_name, odoo_invoice_id,
               odoo_invoice_name, odoo_refund_id, odoo_refund_name, ml_money_taken_date AS fecha, raw_json,
               cfdi_uuid, error_log
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status = 'ODOO_NC_POSTED' AND odoo_refund_id IS NOT NULL
        ORDER BY id""", (MARKETPLACE,))
    if ORDER_IDS:
        filas = [r for r in filas if r['mkp_order_id'] in ORDER_IDS]
    log.info(f"{len(filas)} NC por conciliar{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not filas:
        db.close()
        return
    odoo, hoy = OdooModelProxy(), ahora_cdmx().date()
    abiertas, acumulado, cur = [], {}, db.cursor()
    for r in filas:
        fila = dict.fromkeys(COLUMNAS, '')
        fila.update(nc=r['odoo_refund_name'], pedido=r['mkp_order_id'], devolucion=r['ml_claim_id'],
                    so=r['odoo_so_name'], factura=r['odoo_invoice_name'])
        try:
            status, causa = procesar(odoo, r, fila, hoy)
        except Exception as e:
            status, causa = None, f"ERROR: {str(e)[-400:]}"
        if not status:
            fila['causa'] = causa
            abiertas.append(fila)
        acc = acumulado.setdefault(status or causa_corta(causa), [0, 0.0])
        acc[0] += 1
        acc[1] += a_float(r['refund_amount'])
        if DRY_RUN:
            continue
        # Un timbrado fallido manda sobre la causa de la espera: no se pisa.
        sin_timbre = (r['error_log'] or '').startswith('TIMBRADO_FALLIDO') and not r['cfdi_uuid']
        cur.execute(f"""UPDATE {TBL_REFUNDS}
                        SET status = COALESCE(%s, status), error_log = %s, processed_at = NOW(),
                            payment_reversed_at = IF(%s = 'NC_PAYMENT_REVERSED', NOW(), payment_reversed_at)
                        WHERE id = %s""", (None if sin_timbre else status,
                                           r['error_log'] if sin_timbre else causa, status, r['id']))
        db.commit()
    cur.close()
    db.close()

    resumen_por_clave(log, 'RESULTADO', acumulado)
    if abiertas:
        salida = os.path.join(REPORTE_DIR, f"nc_wm_sin_conciliar_{datetime.now():%Y%m%d_%H%M%S}.csv")
        with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
            w = csv.DictWriter(fh, fieldnames=COLUMNAS)
            w.writeheader()
            w.writerows(sorted(abiertas, key=lambda f: -(f['dias_abierta'] or 0)))
        log.info(f"NC SIN CONCILIAR ({len(abiertas)}): {salida}")
    fallas = sum(n for k, (n, _) in acumulado.items()
                 if k in ('ERROR', 'NC_NO_PUBLICADA', 'CXC_DISTINTA', 'CONCILIACION_RECHAZADA',
                          'CONCILIACION_INCOMPLETA'))
    if fallas and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: Conciliacion de NC Walmart: {fallas} con error ({TBL_REFUNDS}).")


if __name__ == '__main__':
    banner('CONCILIACION DE NC -- WALMART')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en la conciliacion de notas de credito: {e}')
        sys.exit(1)
