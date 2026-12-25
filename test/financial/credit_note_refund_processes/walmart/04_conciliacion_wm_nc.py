"""
04_conciliacion_wm_nc.py
------------------------
CONCILIACION DE LAS NC DE WALMART.

03 publica la NC sin conciliar. Regla de oro (Jero, 8-dic-2026): una factura se
concilia con su cobro o con su NC; una NC, con su factura o con el reverso del
reembolso.

SI WALMART NO PAGA LA VENTA: con su factura, SIN base de efectivo
(no_cash_basis: no nacen CBMX).
  - Walmart cancelo el pedido y no hay pago
  - sin pago ni descuento en el reporte tras WM_NC_DIAS_SIN_PAGO dias

SI WALMART PAGO LA VENTA: reverso Dr CxC / Cr 102.03.008 en el diario WMT, con
la fecha de la NC y el corte del descuento en la referencia. El cobro original
no se toca. APAGADO mientras WM_NC_REVERSO_DESDE este vacio: es el primer corte
que aplica el flujo de cobros (el mismo WM_COBROS_DESDE) y lo decide Finanzas.
  Venta pagada    Descuento       Que hace
  desde el corte  desde el corte  reverso, cuando la factura ya tenga su cobro
  antes           desde el corte  reverso; la factura queda abierta frente al
                                  deposito global (Jero, 23-dic-2026)
  antes           antes           con su factura, sin base de efectivo

QUEDA ABIERTA (en el reporte, con su causa)
  COBRO_POR_REVERSAR    Walmart pago la venta y el reverso esta apagado
  ESPERA_DESCUENTO      Walmart aun no descuenta la devolucion
  COBRO_SIN_REGISTRAR   la venta es de un corte del flujo y falta su cobro
  DIFERENCIA_REVERSO    lo descontado y la NC difieren mas de $0.15 (p. ej. un
                        descuento de Walmart en la FI)
  CORTES_CRUZADOS       descontada antes del primer corte y pagada despues
  VENTA_POR_PAGAR       aun dentro del plazo
  SALDO_INSUFICIENTE    la factura debe menos que la NC
  PERIODO_CERRADO       la fecha de la NC esta bloqueada: Odoo no lo rechazaria,
                        registraria el reverso con fecha de hoy
  TIMBRADO_...          sin UUID la NC no existe ante el SAT: no se concilia

WM_NC_DIAS_SIN_PAGO = 60: de 614 devoluciones con descuento, el 99 % llego en
31 dias y la mas tardia en 59 (17-dic-2026).

SALIDA
  NC_APPLIED_INVOICE, o NC_PAYMENT_REVERSED si alguien ya la concilio con un
  pago. nc_wm_sin_conciliar_<fecha>.csv con las abiertas, su antiguedad y causa.

BLINDAJE: el saldo se lee de Odoo justo antes de conciliar y el resultado se
confirma leyendo. Si la lectura falla, no se escribe. Antes de un reverso se
busca en WMT uno que termine en '/ REV <NC>', con cualquier fecha de corte: si ya
existe, no se crea otro.
"""

import os
import sys
import csv
import json
import logging
import xmlrpc.client
from datetime import datetime, date

from _wm_nc_common import (TBL_REFUNDS, EVENTO_CANCELADA, DRY_RUN, ORDER_IDS, leer, causa_corta, fecha_bloqueo,
                           resumen_por_clave)
from _wm_common import (ENTORNO, MARKETPLACE, DO_STAMPING, PAYMENT_METHOD_TRANSFERENCIA, OdooModelProxy,
                        OdooWriteUncertain, configurar_log, validar_entorno, banner, notify_slack,
                        get_db_connection, get_account_id, a_float, ahora_cdmx)

configurar_log()
log = logging.getLogger(__name__)

DIAS_SIN_PAGO = int(os.getenv('WM_NC_DIAS_SIN_PAGO', '60'))
# Primer corte del flujo de cobros (AAAA-MM-DD). Vacio = no se hacen reversos.
_desde = os.getenv('WM_NC_REVERSO_DESDE', '').strip()
REVERSO_DESDE = date.fromisoformat(_desde) if _desde else None
DIARIO_COBROS, ACCOUNT_TRANSITORIA, ACCOUNT_REDONDEO = 'WMT', '102.03.008', '704.23.001'
TOLERANCIA_CENTAVOS = 0.15      # playbook 3.4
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


def fecha_de(valor):
    return date.fromisoformat(str(valor)[:10]) if valor else None


def decidir(r, pagos, debe, saldo_nc, hoy):
    """(accion, causa). accion: FACTURA, REVERSO o ESPERA (con su causa)."""
    pagada, descuento = fecha_de(pagos.get('venta_pagada')), fecha_de(pagos.get('egreso_fecha'))
    if pagada or descuento or debe <= 0.005:
        if not REVERSO_DESDE:
            return 'ESPERA', ('COBRO_POR_REVERSAR: Walmart pago la venta o ya desconto la devolucion; el reverso '
                              'esta apagado hasta que arranquen los cobros')
        if not descuento:
            return 'ESPERA', 'ESPERA_DESCUENTO: Walmart aun no descuenta la devolucion en su reporte'
        if descuento >= REVERSO_DESDE:
            if (not pagada or pagada >= REVERSO_DESDE) and debe > TOLERANCIA_CENTAVOS:
                return 'ESPERA', f"COBRO_SIN_REGISTRAR: la factura aun debe {debe:,.2f}; falta su cobro en Odoo"
            descontado = a_float(pagos.get('descontado'))
            if abs(descontado - saldo_nc) > TOLERANCIA_CENTAVOS + 0.001:
                return 'ESPERA', f"DIFERENCIA_REVERSO: Walmart desconto {descontado:,.2f} y la NC debe {saldo_nc:,.2f}"
            return 'REVERSO', None
        if pagada and pagada >= REVERSO_DESDE:
            return 'ESPERA', (f"CORTES_CRUZADOS: la venta se pago el {pagada} y la devolucion se desconto antes, el "
                              f"{descuento}; revisar a mano")
    else:
        dias = (hoy - r['fecha'].date()).days
        if r['source_event'] != EVENTO_CANCELADA and dias < DIAS_SIN_PAGO:
            return 'ESPERA', (f"VENTA_POR_PAGAR: sin pago en el reporte; se espera hasta {DIAS_SIN_PAGO} dias "
                              f"(van {dias})")
    if debe < saldo_nc - 0.005:
        return 'ESPERA', f"SALDO_INSUFICIENTE: la factura debe {debe:,.2f} y la NC es de {saldo_nc:,.2f}"
    return 'FACTURA', None


def cargar_diario(odoo):
    """Diario WMT, validando que su cuenta sea la transitoria de Walmart."""
    d = odoo.execute_kw('account.journal', 'search_read', [[('code', '=', DIARIO_COBROS)]],
                        {'fields': ['default_account_id'], 'limit': 1})
    transitoria = get_account_id(odoo, ACCOUNT_TRANSITORIA)
    if not d or not d[0]['default_account_id'] or d[0]['default_account_id'][0] != transitoria:
        raise Exception(f"El diario {DIARIO_COBROS} no existe o su cuenta no es la {ACCOUNT_TRANSITORIA}.")
    return {'diario': d[0]['id'], 'redondeo': get_account_id(odoo, ACCOUNT_REDONDEO)}


def reversar(odoo, r, nc, saldo_nc, pagos, ctx):
    """Reverso del cobro contra la NC. Devuelve la causa si no se pudo.
    La 102.03.008 lleva lo que Walmart desconto; los centavos, la 704.23.001."""
    previo = odoo.execute_kw('account.payment', 'search_read', [[
        ('memo', '=like', f"%/ REV {nc['name']}"), ('journal_id', '=', ctx['diario']),
        ('state', 'not in', ['canceled', 'rejected'])]], {'fields': ['memo'], 'limit': 1})
    if previo:
        return f"REVERSO_SIN_CONFIRMAR: ya existe el pago '{previo[0]['memo']}' y la NC sigue abierta; revisar en Odoo"
    bloqueo = fecha_bloqueo(odoo)
    if str(nc['invoice_date']) <= bloqueo:
        return f"PERIODO_CERRADO: la NC es del {nc['invoice_date']} y Odoo esta bloqueado hasta {bloqueo}"
    ref = f"WMT {fecha_de(pagos['egreso_fecha'])} / {r['mkp_order_id']} / REV {nc['name']}"
    importe = a_float(pagos['descontado'])
    vals = {'journal_id': ctx['diario'], 'amount': importe, 'payment_date': str(nc['invoice_date']),
            'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA, 'communication': ref}
    if abs(importe - saldo_nc) > 0.005:
        vals.update(payment_difference_handling='reconcile', writeoff_account_id=ctx['redondeo'],
                    writeoff_label=f"Centavos {ref}")
    contexto = {'active_model': 'account.move', 'active_ids': [r['odoo_refund_id']]}
    try:
        wiz = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': contexto})
        odoo.execute_kw('account.payment.register', 'action_create_payments', [[wiz]], {'context': contexto})
    except OdooWriteUncertain as e:
        log.warning(f"{nc['name']}: reverso incierto, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            return f"REVERSO_RECHAZADO: {e.faultString[-300:]}"
    return None


def procesar(odoo, r, fila, hoy, ctx):
    """(status, causa). status None = la NC sigue abierta."""
    nc = odoo.execute_kw('account.move', 'read', [[r['odoo_refund_id']]], {'fields': [
        'name', 'state', 'invoice_date', 'l10n_mx_edi_cfdi_uuid']})
    if not nc or nc[0]['state'] != 'posted':
        return None, f"NC_NO_PUBLICADA: la NC {r['odoo_refund_id']} no esta publicada en Odoo"
    de_nc, de_factura = lineas_cxc(odoo, r['odoo_refund_id']), lineas_cxc(odoo, r['odoo_invoice_id'])
    saldo_nc, debe = saldo(de_nc), saldo(de_factura)
    pagos = json.loads(r['raw_json']).get('pagos') or {}
    fila.update(fecha_nc=nc[0]['invoice_date'], saldo_nc=saldo_nc, factura_debe=debe,
                dias_abierta=(hoy - date.fromisoformat(str(nc[0]['invoice_date']))).days,
                venta_pagada=pagos.get('venta_pagada') or '', egreso=pagos.get('egreso') or '',
                egreso_fecha=pagos.get('egreso_fecha') or '')
    if DO_STAMPING and not nc[0]['l10n_mx_edi_cfdi_uuid']:
        return None, r['error_log'] if (r['error_log'] or '').startswith('TIMBRADO_') \
            else 'TIMBRADO_FALLIDO: la NC no tiene UUID'
    if saldo_nc <= 0.005:
        return ('NC_PAYMENT_REVERSED' if conciliada_con_pago(odoo, de_nc) else 'NC_APPLIED_INVOICE'), None
    accion, causa = decidir(r, pagos, debe, saldo_nc, hoy)
    if accion == 'ESPERA':
        return None, causa
    if accion == 'REVERSO':
        if not DRY_RUN:
            causa = reversar(odoo, r, nc[0], saldo_nc, pagos, ctx)
            if causa:
                return None, causa
            quedo = saldo(lineas_cxc(odoo, r['odoo_refund_id']))
            fila['saldo_nc'] = quedo
            if quedo > 0.005:
                return None, f"REVERSO_SIN_CONFIRMAR: la NC conserva {quedo:,.2f}; revisar en Odoo"
        return 'NC_PAYMENT_REVERSED', None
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
    log.info(f"{len(filas)} NC por conciliar | reversos: "
             f"{'desde el corte ' + str(REVERSO_DESDE) if REVERSO_DESDE else 'apagados'}"
             f"{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not filas:
        db.close()
        return
    odoo, hoy = OdooModelProxy(), ahora_cdmx().date()
    ctx = cargar_diario(odoo) if REVERSO_DESDE else None
    abiertas, acumulado, cur = [], {}, db.cursor()
    for r in filas:
        fila = dict.fromkeys(COLUMNAS, '')
        fila.update(nc=r['odoo_refund_name'], pedido=r['mkp_order_id'], devolucion=r['ml_claim_id'],
                    so=r['odoo_so_name'], factura=r['odoo_invoice_name'])
        try:
            status, causa = procesar(odoo, r, fila, hoy, ctx)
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
        cur.execute(f"""UPDATE {TBL_REFUNDS}
                        SET status = COALESCE(%s, status), error_log = %s, processed_at = NOW(),
                            payment_reversed_at = IF(%s = 'NC_PAYMENT_REVERSED', NOW(), payment_reversed_at)
                        WHERE id = %s""", (status, causa, status, r['id']))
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
                          'CONCILIACION_INCOMPLETA', 'REVERSO_RECHAZADO', 'REVERSO_SIN_CONFIRMAR'))
    if fallas and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: Conciliacion de NC Walmart: {fallas} con error ({TBL_REFUNDS}).")


if __name__ == '__main__':
    banner('CONCILIACION DE NC -- WALMART')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en la conciliacion de notas de credito: {e}')
        sys.exit(1)
