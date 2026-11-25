"""
08_loader_amz_refund_payments.py
--------------------------------
EFECTO DE LA NOTA DE CREDITO EN EL COBRO (fase 5 de notas de credito)

Toma las NC que publico 07_loader_amz_credit_notes.py y deja saldada su
cuenta por cobrar, segun el paso 5 del flujo de devoluciones v4 de Finanzas
(correo de Jero, 11-nov-2026):

  Factura aun no cobrada   la NC se concilia contra la factura (disminuye la
                           105.01.006). Odoo suele hacerlo al publicar la NC;
                           aqui se completa si quedo pendiente.
  Factura ya cobrada       reverso del cobro en el diario AMAZON SETTLEMENT:
                           Dr 105.01.006 / Cr 102.02.008 por el saldo de la
                           NC, conciliado contra la NC, con la fecha de la NC
                           y sin romper el cobro original. No queda saldo a
                           favor en la 105.01.006.

El reverso se registra con el asistente de pago de Odoo sobre la NC
(account.payment.register), el mismo mecanismo que 03 usa en las facturas:
concilia de forma nativa y deja correcto el payment_state. Su referencia es
'AMZ <settlement> / <orden> / REV <NC>', con el settlement donde Amazon
descuenta el reembolso, para cruzarlo despues con el deposito.

Centavos: la NC copia la factura, y la factura pudo diferir de Amazon por
+-$0.01 o $0.02 (IVA por linea); ese centavo se salda en el cobro contra la
704.23.001. En el reverso la 102.02.008 lleva lo que Amazon descuenta (el
reembolso) y la diferencia con la NC va a la 704.23.001 Otros productos,
igual que MeLi (correo de Jero, 25-nov-2026). Diferencias mayores no se
redondean: el reverso va por el saldo de la NC.

ENTRADA
  finance.mkp_refunds_{staging|prod}   filas en ODOO_NC_POSTED u
                                       ODOO_NC_B2B_LINKED (odoo_refund_id)
SALIDA
  Odoo: conciliacion NC-factura y, si hace falta, el pago de reverso.
  MySQL: payment_was_applied, odoo_payment_id, payment_reversed_at y status:
  NC_APPLIED_INVOICE     la NC quedo aplicada completa contra la factura
  NC_PAYMENT_REVERSED    hubo reverso contra la 102.02.008
  (sin cambio de status, con error_log) cuando todavia no se puede:
    ESPERA_SETTLEMENT    Amazon aun retiene el reembolso: no hay settlement
                         que poner en la referencia. Se reintenta.
    CXC_INCORRECTA       la NC no esta en la 105.01.006: no se le aplica nada.

BLINDAJES
  La revalidacion es el saldo de la NC leido de Odoo justo antes de escribir:
  si ya es cero no se registra nada. Si esa lectura falla, no se escribe.
  Un pago incierto (502) no se reintenta: se confirma leyendo el saldo.

VARIABLES
  AMZ_REFUNDS_DRY_RUN   true = dice que haria; no escribe nada
"""

import os
import sys
import json
import logging
import xmlrpc.client

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

_dir = os.path.dirname(os.path.abspath(__file__))
for _p in (_dir, os.path.normpath(os.path.join(_dir, '..', '..', 'billing_processes', 'amazon'))):
    if os.path.exists(os.path.join(_p, '_amz_common.py')):
        if _p not in sys.path:
            sys.path.append(_p)
        break

from _amz_common import (
    ENTORNO, MARKETPLACE, ACCOUNT_AMAZON_CXC, ACCOUNT_LIBERACIONES, AMZ_JOURNAL_CODE,
    ACCOUNT_REDONDEO, PAYMENT_METHOD_TRANSFERENCIA,
    validar_entorno, banner, notify_slack, get_db_connection, a_float,
    OdooModelProxy, OdooWriteUncertain, get_account_id, ejecutar_sin_retorno,
    find_journal_by_account,
)

TBL_REFUNDS = f'finance.mkp_refunds_{ENTORNO}'
DRY_RUN = os.getenv('AMZ_REFUNDS_DRY_RUN', 'false').lower().strip() in ('1', 'true', 'si')
CON_NC = ('ODOO_NC_POSTED', 'ODOO_NC_B2B_LINKED')
TOLERANCIA_CENTAVOS = 0.02


def lineas_cxc(odoo, move_id):
    return odoo.execute_kw('account.move.line', 'search_read',
                           [[('move_id', '=', move_id), ('account_type', '=', 'asset_receivable')]],
                           {'fields': ['id', 'account_id', 'amount_residual', 'reconciled',
                                       'matched_debit_ids']})


def saldo_nc(odoo, nc_id):
    """Saldo por aplicar de la NC, en positivo."""
    return round(abs(sum(a_float(l['amount_residual']) for l in lineas_cxc(odoo, nc_id))), 2)


def pago_de_reverso(odoo, nc_id):
    """El account.payment conciliado con la NC, para guardarlo en el log."""
    parciales = [p for l in lineas_cxc(odoo, nc_id) for p in l['matched_debit_ids']]
    if not parciales:
        return None
    pr = odoo.execute_kw('account.partial.reconcile', 'read', [parciales],
                         {'fields': ['debit_move_id']})
    movs = odoo.execute_kw('account.move.line', 'read', [[p['debit_move_id'][0] for p in pr]],
                           {'fields': ['move_id']})
    pagos = odoo.execute_kw('account.move', 'search_read',
                            [[('id', 'in', [m['move_id'][0] for m in movs]),
                              ('origin_payment_id', '!=', False)]],
                            {'fields': ['origin_payment_id'], 'order': 'id desc', 'limit': 1})
    return pagos[0]['origin_payment_id'][0] if pagos else None


def guardar(db_conn, record_id, status=None, error_log=None, cobrada=None, pago_id=None):
    cursor = db_conn.cursor()
    cursor.execute(f"""
        UPDATE {TBL_REFUNDS}
        SET status = COALESCE(%s, status), error_log = %s, processed_at = NOW(),
            payment_was_applied = COALESCE(%s, payment_was_applied),
            odoo_payment_id = COALESCE(%s, odoo_payment_id),
            payment_reversed_at = IF(%s IS NULL, payment_reversed_at, NOW())
        WHERE id = %s
    """, (status, error_log, cobrada, pago_id, pago_id, record_id))
    db_conn.commit()
    cursor.close()


def procesar(odoo, db_conn, r, cuenta_cxc, journal_id, cuenta_redondeo):
    """Devuelve el resultado de una NC: su estado y los importes aplicados."""
    etiqueta = f"{r['mkp_order_id']} {r['odoo_refund_name']}"

    def cerrar(resultado, status=None, motivo=None, **kw):
        if not DRY_RUN:
            guardar(db_conn, r['id'], status=status, error_log=motivo, **kw)
        (log.info if status else log.warning)(
            f"{etiqueta}: {resultado}{' - ' + motivo if motivo else ''}")
        return resultado

    nc = odoo.execute_kw('account.move', 'read', [[r['odoo_refund_id']]],
                         {'fields': ['name', 'state', 'date', 'amount_total']})
    if not nc or nc[0]['state'] != 'posted':
        return cerrar('NC_NO_PUBLICADA', motivo=f"NC_NO_PUBLICADA: la NC {r['odoo_refund_id']} "
                                                f"no esta publicada en Odoo")
    nc = nc[0]
    de_nc = lineas_cxc(odoo, r['odoo_refund_id'])
    if any(l['account_id'][0] != cuenta_cxc for l in de_nc):
        return cerrar('CXC_INCORRECTA', motivo=f"CXC_INCORRECTA: la NC no esta en la "
                                               f"{ACCOUNT_AMAZON_CXC}; no se le aplica nada")

    # 1. Contra la factura, por lo que la factura todavia deba.
    saldo = saldo_nc(odoo, r['odoo_refund_id'])
    de_factura = [l for l in lineas_cxc(odoo, r['odoo_invoice_id'])
                  if not l['reconciled'] and l['account_id'][0] == cuenta_cxc]
    if saldo > 0 and de_factura and not DRY_RUN:
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile',
                             [l['id'] for l in de_nc if not l['reconciled']]
                             + [l['id'] for l in de_factura])
        saldo = saldo_nc(odoo, r['odoo_refund_id'])
    elif saldo > 0 and de_factura:
        saldo = max(0.0, round(saldo - sum(a_float(l['amount_residual']) for l in de_factura), 2))
    if saldo <= 0.005:
        return cerrar('NC_APPLIED_INVOICE', status='NC_APPLIED_INVOICE', cobrada=0)

    # 2. El resto: la factura ya estaba cobrada. Reverso contra la 102.02.008.
    raw = json.loads(r['raw_json']) if r['raw_json'] else {}
    settlement = (raw.get('liberacion') or {}).get('settlement_id')
    if not settlement:
        return cerrar('ESPERA_SETTLEMENT', motivo='ESPERA_SETTLEMENT: Amazon aun retiene el '
                                                  'reembolso; el reverso espera su settlement')
    # Centavos: la 102.02.008 lleva lo que Amazon descuenta; la diferencia con
    # el saldo de la NC (+-0.02 a lo mas) va a la 704.23.001. Se mide contra el
    # saldo y no contra el total de la NC: si la factura tenia un centavo sin
    # cobrar, la NC ya lo cubrio en el paso 1.
    centavos = round(saldo - a_float(r['refund_amount']), 2)
    if not (0.005 < abs(centavos) <= TOLERANCIA_CENTAVOS):
        centavos = 0.0
    importe = round(saldo - centavos, 2)
    texto = (f"{importe:,.2f}" + (f" + centavos {centavos:+.2f} a {ACCOUNT_REDONDEO}" if centavos else ''))
    if DRY_RUN:
        return cerrar(f"REVERSARIA {texto} con fecha {nc['date']} (settlement {settlement})",
                      status='NC_PAYMENT_REVERSED')

    ctx = {'active_model': 'account.move', 'active_ids': [r['odoo_refund_id']]}
    referencia = f"AMZ {settlement} / {r['mkp_order_id']} / REV {nc['name']}"
    vals = {
        'journal_id': journal_id,
        'amount': importe,
        'payment_date': nc['date'],
        'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA,
        'communication': referencia,
    }
    if centavos:
        vals.update({'payment_difference_handling': 'reconcile',
                     'writeoff_account_id': cuenta_redondeo,
                     'writeoff_label': f"Centavos {referencia}"})
    try:
        wiz = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': ctx})
        odoo.execute_kw('account.payment.register', 'action_create_payments',
                        [[wiz]], {'context': ctx})
    except OdooWriteUncertain as e:
        log.warning(f"{etiqueta}: reverso incierto, se verifica leyendo el saldo: {e}")
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            return cerrar('ERROR', motivo=f"Odoo rechazo el reverso: {e.faultString[:400]}")

    restante = saldo_nc(odoo, r['odoo_refund_id'])
    if restante > 0.005:
        return cerrar('ERROR', motivo=f"REVERSO_SIN_CONFIRMAR: la NC sigue con saldo "
                                      f"{restante:,.2f}; revisar en Odoo antes de reintentar")
    return cerrar(f"NC_PAYMENT_REVERSED {texto}", status='NC_PAYMENT_REVERSED',
                  cobrada=1,
                  pago_id=pago_de_reverso(odoo, r['odoo_refund_id']))


def run():
    validar_entorno()
    db_conn = get_db_connection()
    cursor = db_conn.cursor(dictionary=True)
    cursor.execute(f"""
        SELECT id, mkp_order_id, odoo_invoice_id, odoo_refund_id, odoo_refund_name,
               refund_amount, raw_json
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status IN {CON_NC}
          AND odoo_refund_id IS NOT NULL AND odoo_invoice_id IS NOT NULL
        ORDER BY id""", (MARKETPLACE,))
    pendientes = cursor.fetchall()
    cursor.close()
    log.info(f"{len(pendientes)} NC por aplicar{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not pendientes:
        db_conn.close()
        return

    odoo = OdooModelProxy()
    cuenta_cxc = get_account_id(odoo, ACCOUNT_AMAZON_CXC)
    cuenta_redondeo = get_account_id(odoo, ACCOUNT_REDONDEO)
    if AMZ_JOURNAL_CODE:
        journal_id = odoo.execute_kw('account.journal', 'search',
                                     [[('code', '=', AMZ_JOURNAL_CODE)]], {'limit': 1})[0]
    else:
        journal_id = find_journal_by_account(odoo, ACCOUNT_LIBERACIONES)

    conteo = {}
    for r in pendientes:
        try:
            resultado = procesar(odoo, db_conn, r, cuenta_cxc, journal_id, cuenta_redondeo)
        except Exception as e:
            # Fail-closed: cualquier lectura que falle deja la NC como estaba.
            resultado = 'ERROR'
            log.error(f"{r['mkp_order_id']} {r['odoo_refund_name']}: {e}")
            if not DRY_RUN:
                guardar(db_conn, r['id'], error_log=f"ERROR en 08: {str(e)[:900]}")
        clave = resultado.split(' ')[0]
        conteo[clave] = conteo.get(clave, 0) + 1
    db_conn.close()

    log.info('')
    for clave, n in sorted(conteo.items()):
        log.info(f"{clave:<22}{n:>5}")
    atender = sum(n for clave, n in conteo.items()
                  if clave in ('ERROR', 'CXC_INCORRECTA', 'NC_NO_PUBLICADA'))
    if atender and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: Cobro de NC Amazon: {atender} NC sin aplicar "
                     f"(error_log en {TBL_REFUNDS}).")


if __name__ == '__main__':
    banner('EFECTO DE LAS NC EN EL COBRO -- AMAZON')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el cobro de notas de credito: {e}')
        sys.exit(1)
