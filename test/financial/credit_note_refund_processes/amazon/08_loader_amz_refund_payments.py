"""
08_loader_amz_refund_payments.py
--------------------------------
CONCILIACION DE LA NOTA DE CREDITO (fase 5 de notas de credito)

Toma las NC que publico 07_loader_amz_credit_notes.py, que nacen SIN
CONCILIAR, y las concilia cuando ya se sabe que hizo Amazon con la venta
(correo de Jero, 8-dic-2026). Regla: una factura se concilia con su cobro o
con su NC, y una NC con su factura o con el reverso de su reembolso.

  Venta cobrada y registrada   reverso del cobro en el diario AMAZON SETTLEMENT:
                               Dr CxC / Cr 102.02.008 por el saldo de la NC,
                               conciliado contra la NC, con la fecha de la NC.
                               Odoo genera la base de flujo (CBMX) del IVA.
  Amazon no cobra la venta     (orden cancelada en Amazon y sin cobro de la
                               venta) la NC se concilia con su factura, SIN
                               base de flujo (contexto no_cash_basis): el IVA
                               no cobrado sale de la 209.01.001 sin pasar por
                               la 208.01.001 (regla 2.C, acuerdo del 1-dic).
  Cobro parcial                lo que la factura sigue debiendo (hasta $1.00)
                               se concilia con la NC sin CBMX y el resto de la
                               NC va al reverso.

Y espera (la NC queda publicada y abierta, con el motivo en error_log y en el
reporte de antiguedad) mientras:
  VENTA_SIN_LIBERAR      Amazon aun retiene la venta (DEFERRED) o su
                         settlement no se ha depositado
  COBRO_SIN_REGISTRAR    la venta se deposito y el cobro no esta en Odoo
  DIFERENCIA_MAYOR_A_1   los cobros registrados dejan a la factura debiendo
                         mas de $1.00
  VENTA_SIN_EVENTO       sin cobro de la venta y la orden no esta cancelada
                         en Amazon
  ESPERA_SETTLEMENT      el reverso necesita el settlement del reembolso y
                         Amazon aun lo retiene
  TIMBRADO_FALLIDO       07 publico la NC pero el PAC no la timbro. Sin UUID no
                         es una NC ante el SAT: no se concilia. El error de 07
                         se conserva en error_log hasta que la NC tenga UUID

El reverso se registra con el asistente de pago de Odoo sobre la NC
(account.payment.register), el mismo mecanismo que 03 usa en las facturas.
Su referencia es 'AMZ <settlement> / <orden> / REV <NC>', con el settlement
donde Amazon descuenta el reembolso, para cruzarlo despues con el deposito.

Venta anterior al corte de cobros (correo de Jero, 24-dic-2026): lo depositado
antes del 8-oct-2026 no tiene cobro uno a uno en Odoo y nunca lo va a tener.
Si el reembolso se deposito del 8-oct en adelante se registra igual el reverso
y se concilia con la NC; si tambien es anterior, la NC va contra su factura.

Promocion pagada por Amazon (correos de Jero, 13-nov y 24-dic-2026): Amazon
descuenta tambien la promocion que habia pagado y la NC solo lleva la parte del
cliente. Junto con el reverso se registra el inverso del AUTOPROMO de 03,
  Dr 403.01.002 + Dr 208.01.001 / Cr 102.02.008
con ref AUTOPROMOREV:<settlement>:<orden>:<reembolso> y la fecha de la NC. Con
los dos, la 102.02.008 recibe exactamente lo que Amazon descuenta.

Centavos: en el reverso la 102.02.008 lleva lo que Amazon descuenta (el
reembolso) y la diferencia con la NC (+-0.02) va a la 704.23.001, igual que
MeLi (correo de Jero, 25-nov-2026).

CxC: la NC esta en la CxC de su factura: 105.01.006 o, en las facturas del
portal anteriores al 1-dic, 105.01.001. El reverso va a esa misma cuenta.

ENTRADA
  finance.mkp_refunds_{staging|prod}   filas en ODOO_NC_POSTED u
                                       ODOO_NC_B2B_LINKED (odoo_refund_id)
  somos_reyes.amz_transactions         cobros de la venta (Order Payment)
  somos_reyes.amz_settlement_report    fecha de deposito de cada settlement
  somos_reyes.amazon_orders            orden cancelada en Amazon
  finance.mkp_payments_{staging|prod}  cobros registrados por 03
SALIDA
  Odoo: la conciliacion y, si hace falta, el pago de reverso.
  MySQL: payment_was_applied, odoo_payment_id, payment_reversed_at y status:
    NC_APPLIED_INVOICE     la NC quedo conciliada completa con su factura
    NC_PAYMENT_REVERSED    hubo reverso contra la 102.02.008
  CSV en esta carpeta: nc_sin_conciliar_<fecha>.csv, el reporte de
  antiguedad (punto 5 de Jero): una linea por NC que sigue abierta, con su
  motivo. Con AMZ_NC_CORREO_DIR deja ahi ademas nc_sin_conciliar.csv y
  email_body_nc.html para el correo a Finanzas (amz_alerta_nc_sin_conciliar_flow
  lo corre en seco: solo lee).

BLINDAJES
  La revalidacion es el saldo de la NC leido de Odoo justo antes de escribir:
  si ya es cero no se registra nada. Si esa lectura falla, no se escribe.
  Un pago incierto (502) no se reintenta: se confirma leyendo el saldo.

VARIABLES
  AMZ_REFUNDS_DRY_RUN       true = dice que haria; no escribe nada
  AMZ_NC_CORREO_DIR         carpeta donde dejar los archivos del correo
  AMZ_REFUNDS_TBL_PAYMENTS  tabla de cobros registrados (en pruebas se puede
                            leer finance.mkp_payments_prod)
"""

import os
import sys
import csv
import html
import json
import logging
import xmlrpc.client
from datetime import datetime, date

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
    ACCOUNT_REDONDEO, ACCOUNT_CUPONES_AMAZON, ACCOUNT_IVA_TRASLADADO, PAYMENT_METHOD_TRANSFERENCIA, TBL_PAYMENTS, parse_settlement_id,
    validar_entorno, banner, notify_slack, get_db_connection, a_float,
    OdooModelProxy, OdooWriteUncertain, get_account_id, find_journal_by_account,
)

TBL_REFUNDS = f'finance.mkp_refunds_{ENTORNO}'
DRY_RUN = os.getenv('AMZ_REFUNDS_DRY_RUN', 'false').lower().strip() in ('1', 'true', 'si')
CORREO_DIR = os.getenv('AMZ_NC_CORREO_DIR', '').strip()
CON_NC = ('ODOO_NC_POSTED', 'ODOO_NC_B2B_LINKED')
TOLERANCIA_CENTAVOS = 0.02
TOLERANCIA_DIFERENCIA = 1.00
# Corte de los cobros uno a uno: el primer deposito que registra 03 es el del
# 8-oct-2026 (27702107971). Se compara por fecha de deposito, no por numero de
# settlement: los numeros no son consecutivos en el tiempo (27574293951 es del
# 3-nov).
CORTE_COBROS = datetime(2026, 10, 8)
PROMO_REV_PREFIX = 'AUTOPROMOREV:'
ACCOUNT_CXC_PORTAL = '105.01.001'

# Cobros registrados por 03. En pruebas el Odoo es copia de produccion: se
# puede leer finance.mkp_payments_prod (solo lectura), como 06 la facturacion.
TBL_PAYMENTS_NC = os.getenv('AMZ_REFUNDS_TBL_PAYMENTS', TBL_PAYMENTS).strip()
if TBL_PAYMENTS_NC not in ('finance.mkp_payments_staging', 'finance.mkp_payments_prod'):
    raise Exception(f"AMZ_REFUNDS_TBL_PAYMENTS invalida: '{TBL_PAYMENTS_NC}'")
COBRO_REGISTRADO = ('ODOO_PAID', 'ALREADY_PAID', 'HISTORICO_CONTABILIDAD')
VENTA_LOOKBACK_DAYS = 400

REPORTE = ['nc', 'fecha_nc', 'monto_nc', 'saldo_nc', 'dias_abierta', 'orden', 'so', 'factura',
           'factura_debe', 'factura_cobrada', 'settlements_venta', 'cobros_registrados',
           'orden_cancelada', 'categoria', 'motivo', 'detalle']

# Motivo de espera -> categoria del reporte de antiguedad (correo de Jero).
CATEGORIA = {'VENTA_SIN_LIBERAR': 'venta sin liberar', 'COBRO_SIN_REGISTRAR': 'cobro sin registrar',
             'DIFERENCIA_MAYOR_A_1': 'diferencia mayor a $1',
             'TIMBRADO_FALLIDO': 'NC sin timbrar',
             'POR_CONCILIAR': 'se concilia en la siguiente corrida'}


# =============================================================================
# MYSQL
# =============================================================================

def leer(db_conn, sql, params=()):
    cursor = db_conn.cursor(dictionary=True)
    cursor.execute(sql, params)
    filas = cursor.fetchall()
    cursor.close()
    return filas


def en_lotes(valores, n=500):
    valores = sorted(valores)
    for i in range(0, len(valores), n):
        yield valores[i:i + n]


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


def error_de_timbrado(r):
    """El 'TIMBRADO_FALLIDO: ...' que dejo 07, o None."""
    previo = (r.get('error_log') or '').split(' | ERROR en 08')[0]
    return previo if previo.startswith('TIMBRADO_FALLIDO') else None


def depositos_de(db_conn, settlements):
    """{settlement: fecha de deposito}"""
    depositos = {}
    for parte in en_lotes({str(s) for s in settlements if s}):
        for s in leer(db_conn, f"""
                SELECT settlement_id, deposit_date FROM somos_reyes.amz_settlement_report
                WHERE settlement_id IN ({','.join(['%s'] * len(parte))})""", parte):
            depositos[str(s['settlement_id'])] = s['deposit_date']
    return depositos


def ventas_en_amazon(db_conn, ordenes):
    """{orden: {'liberados': {settlement: deposito}, 'diferida': bool,
    'registrados': set(settlements), 'cancelada': bool}}: lo que Amazon hizo con
    el cobro de la venta y lo que 03 ya registro en Odoo."""
    ventas = {o: {'liberados': {}, 'diferida': False, 'registrados': set(), 'cancelada': False}
              for o in ordenes}
    if not ventas:
        return ventas
    # amz_transactions no tiene indice por orden: una sola lectura de las
    # ventas (~4 s) y el filtro aqui. Liberada = cualquier estado distinto de
    # DEFERRED, y el settlement es el de la fila autoritativa de cada pieza
    # (posted_date mas reciente), la misma regla de 02: una DEFERRED_RELEASED
    # puede traer un settlement provisional y la RELEASED posterior el real
    # (702-8519563-3657858: 28164775551 provisional, 28203760341 real).
    estados, autoritativa = {}, {}
    for t in leer(db_conn, f"""
            SELECT DISTINCT order_id, transaction_status, settlement_id, posted_date,
                   COALESCE(shipment_id, transaction_id) AS pieza
            FROM somos_reyes.amz_transactions
            WHERE description = 'Order Payment'
              AND posted_date >= NOW() - INTERVAL {VENTA_LOOKBACK_DAYS} DAY"""):
        if t['order_id'] not in ventas:
            continue
        if t['transaction_status'] == 'DEFERRED':
            estados.setdefault(t['order_id'], set()).add('DEFERRED')
            continue
        estados.setdefault(t['order_id'], set()).add('LIBERADA')
        actual = autoritativa.get((t['order_id'], t['pieza']))
        if not actual or t['posted_date'] > actual['posted_date']:
            autoritativa[(t['order_id'], t['pieza'])] = t
    for (orden, _), t in autoritativa.items():
        ventas[orden]['liberados'][str(t['settlement_id'])] = None
    for parte in en_lotes(ventas):
        marcas = ','.join(['%s'] * len(parte))
        for p in leer(db_conn, f"""
                SELECT mkp_order_id, payment_id FROM {TBL_PAYMENTS_NC}
                WHERE marketplace = %s AND status IN {COBRO_REGISTRADO}
                  AND mkp_order_id IN ({marcas})""", [MARKETPLACE] + parte):
            ventas[p['mkp_order_id']]['registrados'].add(parse_settlement_id(p['payment_id']))
        for o in leer(db_conn, f"""
                SELECT DISTINCT AmazonOrderId FROM somos_reyes.amazon_orders
                WHERE OrderStatus = 'Canceled' AND AmazonOrderId IN ({marcas})""", parte):
            ventas[o['AmazonOrderId']]['cancelada'] = True
    for o, e in estados.items():
        # Retenida: Amazon la publico como DEFERRED y aun no la libera.
        ventas[o]['diferida'] = e == {'DEFERRED'}
    depositos = depositos_de(db_conn, {s for v in ventas.values() for s in v['liberados']})
    for v in ventas.values():
        v['liberados'] = {s: depositos.get(s) for s in v['liberados']}
    return ventas


# =============================================================================
# ODOO
# =============================================================================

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


def conciliar_sin_cbmx(odoo, ids):
    """NC contra su factura sin base de flujo: no_cash_basis hace que Odoo no
    genere los CBMX de la conciliacion (account.move.line._reconcile_plan)."""
    try:
        odoo.execute_kw('account.move.line', 'reconcile', [ids], {'context': {'no_cash_basis': True}})
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            raise


# =============================================================================
# UNA NC
# =============================================================================

def decidir(venta, debe, deposito_reembolso=None):
    """Que hacer con una NC abierta: ('APLICAR', motivo) concilia con la factura
    lo que esta deba y el resto va al reverso; ('REVERSAR', motivo) todo al
    reverso; ('ESPERAR', motivo, detalle)."""
    liberados = venta['liberados']
    depositados = {s for s, d in liberados.items() if d and d <= datetime.now()}
    pendientes = sorted(depositados - venta['registrados'])
    if debe <= 0.005:
        return ('REVERSAR', 'la factura ya esta cobrada')
    if pendientes and deposito_reembolso and all(liberados[s] < CORTE_COBROS for s in pendientes):
        antes = f"venta depositada antes del corte del 8-oct ({', '.join(pendientes)}), sin cobro uno a uno"
        if deposito_reembolso >= CORTE_COBROS:
            return ('REVERSAR', antes)
        return ('APLICAR', f"{antes}; el reembolso tambien es anterior")
    if pendientes:
        return ('ESPERAR', 'COBRO_SIN_REGISTRAR',
                f"la venta se deposito en el settlement {', '.join(pendientes)} y el cobro "
                f"no esta registrado en Odoo")
    if venta['diferida'] or set(liberados) - depositados:
        sin_dep = sorted(set(liberados) - depositados)
        return ('ESPERAR', 'VENTA_SIN_LIBERAR',
                'Amazon aun retiene la venta' if venta['diferida'] else
                f"el settlement de la venta ({', '.join(sin_dep)}) no se ha depositado")
    if not liberados:
        if venta['cancelada']:
            return ('APLICAR', 'orden cancelada en Amazon, sin cobro de la venta')
        return ('ESPERAR', 'VENTA_SIN_EVENTO',
                'Amazon no muestra el cobro de la venta y la orden no esta cancelada')
    if debe <= TOLERANCIA_DIFERENCIA:
        return ('APLICAR', f"cobro registrado; la factura debia {debe:,.2f}")
    return ('ESPERAR', 'DIFERENCIA_MAYOR_A_1',
            f"con los cobros registrados la factura aun debe {debe:,.2f}")


def revertir_promo(odoo, r, nc, settlement, importe, ctx):
    """Inverso del AUTOPROMO de 03 por la parte del reembolso que era promocion
    de Amazon. Idempotente por ref, como registrar_promo() de 03: si el reverso
    del cobro falla despues, el reintento reconoce el asiento. Devuelve su
    nombre; si Odoo no lo confirma, lanza y la NC se queda como estaba."""
    ref = f"{PROMO_REV_PREFIX}{settlement}:{r['mkp_order_id']}:{r['mp_refund_id']}"

    def buscar():
        return odoo.execute_kw('account.move', 'search_read',
                               [[('ref', '=', ref), ('state', '!=', 'cancel')]],
                               {'fields': ['id', 'name', 'state'], 'limit': 1})
    asiento = buscar()
    if not asiento:
        base = round(importe / 1.16, 2)
        etiqueta = (f"Reverso de promocion pagada por Amazon {r['mkp_order_id']} | "
                    f"settlement {settlement} | {r['odoo_so_name']} | {nc['name']}")
        lineas = [(ctx['cupones'], base, 0.0), (ctx['iva'], round(importe - base, 2), 0.0),
                  (ctx['liberaciones'], 0.0, importe)]
        try:
            odoo.execute_kw('account.move', 'create', [{
                'move_type': 'entry', 'journal_id': ctx['journal_id'], 'date': nc['date'], 'ref': ref,
                'line_ids': [(0, 0, {'account_id': cuenta, 'name': etiqueta, 'debit': debe,
                                     'credit': haber}) for cuenta, debe, haber in lineas]}])
        except OdooWriteUncertain as e:
            log.warning(f"{r['mkp_order_id']}: asiento de promocion incierto, se busca por ref: {e}")
        asiento = buscar()
    if asiento and asiento[0]['state'] == 'draft':
        try:
            odoo.execute_kw('account.move', 'action_post', [[asiento[0]['id']]])
        except OdooWriteUncertain as e:
            log.warning(f"{r['mkp_order_id']}: post incierto del asiento de promocion: {e}")
        asiento = buscar()
    if not asiento or asiento[0]['state'] != 'posted':
        raise Exception(f"el asiento {ref} no quedo publicado; no se registra el reverso")
    return asiento[0]['name']


def procesar(odoo, db_conn, r, venta, cuentas_cxc, ctx, deposito_reembolso):
    """Concilia una NC o dice por que espera. Devuelve una fila del reporte."""
    etiqueta = f"{r['mkp_order_id']} {r['odoo_refund_name']}"
    fila = {'nc': r['odoo_refund_name'], 'fecha_nc': '', 'monto_nc': '', 'saldo_nc': '',
            'dias_abierta': '', 'orden': r['mkp_order_id'], 'so': r['odoo_so_name'],
            'factura': '', 'factura_debe': '', 'factura_cobrada': '',
            'settlements_venta': ', '.join(
                f"{s} ({'depositado ' + str(d)[:10] if d and d <= datetime.now() else 'sin depositar'})"
                for s, d in sorted(venta['liberados'].items())) or
                ('retenida (DEFERRED)' if venta['diferida'] else 'sin cobro de la venta'),
            'cobros_registrados': ', '.join(sorted(venta['registrados'])),
            'orden_cancelada': 'si' if venta['cancelada'] else 'no',
            'resultado': '', 'motivo': '', 'categoria': '', 'detalle': ''}

    def cerrar(resultado, status=None, motivo=None, detalle='', **kw):
        if not DRY_RUN:
            guardar(db_conn, r['id'], status=status,
                    error_log=f"{motivo}: {detalle}" if motivo else None, **kw)
        fila.update({'resultado': resultado, 'motivo': motivo or '', 'detalle': detalle,
                     'categoria': CATEGORIA.get(motivo, 'otro') if motivo else ''})
        (log.info if status or resultado == 'ESPERA' else log.warning)(
            f"{etiqueta}: {resultado}{' - ' + motivo if motivo else ''}"
            f"{' (' + detalle + ')' if detalle else ''}")
        return fila

    nc = odoo.execute_kw('account.move', 'read', [[r['odoo_refund_id']]],
                         {'fields': ['name', 'state', 'date', 'amount_total',
                                     'l10n_mx_edi_cfdi_uuid']})
    if not nc or nc[0]['state'] != 'posted':
        return cerrar('ERROR', motivo='NC_NO_PUBLICADA',
                      detalle=f"la NC {r['odoo_refund_id']} no esta publicada en Odoo")
    nc = nc[0]
    factura = odoo.execute_kw('account.move', 'read', [[r['odoo_invoice_id']]],
                              {'fields': ['name', 'amount_total', 'amount_residual']})[0]
    fila.update({'nc': nc['name'], 'fecha_nc': nc['date'], 'monto_nc': a_float(nc['amount_total']),
                 'dias_abierta': (date.today() - date.fromisoformat(str(nc['date']))).days,
                 'factura': factura['name']})

    de_nc = lineas_cxc(odoo, r['odoo_refund_id'])
    cuenta = {l['account_id'][0] for l in de_nc}
    if len(cuenta) != 1 or not cuenta <= cuentas_cxc:
        return cerrar('ERROR', motivo='CXC_INCORRECTA',
                      detalle=f"la NC no esta en la {ACCOUNT_AMAZON_CXC} ni en la {ACCOUNT_CXC_PORTAL}")
    cuenta = cuenta.pop()

    saldo = saldo_nc(odoo, r['odoo_refund_id'])
    de_factura = [l for l in lineas_cxc(odoo, r['odoo_invoice_id'])
                  if not l['reconciled'] and l['account_id'][0] == cuenta]
    debe = round(sum(a_float(l['amount_residual']) for l in de_factura), 2)
    fila.update({'saldo_nc': saldo, 'factura_debe': debe,
                 'factura_cobrada': 'no' if debe >= a_float(factura['amount_total']) - 0.01
                 else ('si' if debe <= 0.005 else 'parcial')})
    # Sin UUID la NC no existe ante el SAT: no se concilia (en pruebas el
    # timbrado esta apagado). Va antes de cualquier cierre para que no se
    # pierda el error que dejo 07.
    if ENTORNO == 'prod' and not nc['l10n_mx_edi_cfdi_uuid']:
        previo = (error_de_timbrado(r) or 'TIMBRADO_FALLIDO: la NC no tiene UUID').split(': ', 1)
        return cerrar('ERROR', motivo='TIMBRADO_FALLIDO', detalle=previo[-1])
    if saldo <= 0.005:
        pago = pago_de_reverso(odoo, r['odoo_refund_id'])
        return cerrar('YA_CONCILIADA', status='NC_PAYMENT_REVERSED' if pago else 'NC_APPLIED_INVOICE',
                      pago_id=pago)

    accion = decidir(venta, debe, deposito_reembolso)
    if accion[0] == 'ESPERAR':
        return cerrar('ESPERA', motivo=accion[1], detalle=accion[2])

    # 1. Lo que la factura deba se concilia con la NC, sin base de flujo.
    if accion[0] == 'APLICAR' and de_factura:
        if DRY_RUN:
            saldo = max(0.0, round(saldo - debe, 2))
        else:
            conciliar_sin_cbmx(odoo, [l['id'] for l in de_nc if not l['reconciled']]
                               + [l['id'] for l in de_factura])
            saldo = saldo_nc(odoo, r['odoo_refund_id'])
        if saldo <= 0.005:
            return cerrar(f"NC_APPLIED_INVOICE ({accion[1]})", status='NC_APPLIED_INVOICE', cobrada=0)

    # 2. El resto: la venta se cobro. Reverso contra la 102.02.008.
    raw = json.loads(r['raw_json']) if r['raw_json'] else {}
    settlement = (raw.get('liberacion') or {}).get('settlement_id')
    # Lo que Amazon descuenta y, si hubo promocion suya, la parte del cliente
    # (la de la NC). El resto revierte el AUTOPROMO.
    descontado = a_float(r['refund_amount'])
    promo = (raw.get('clasificacion') or {}).get('promo') or {}
    del_cliente = a_float(promo['cliente']) if promo else descontado
    if not settlement:
        return cerrar('ESPERA', motivo='ESPERA_SETTLEMENT',
                      detalle='Amazon aun retiene el reembolso; el reverso espera su settlement')
    # Centavos: la 102.02.008 lleva lo que Amazon descuenta; la diferencia con
    # el saldo de la NC (+-0.02 a lo mas) va a la 704.23.001.
    centavos = round(saldo - del_cliente, 2)
    if not (0.005 < abs(centavos) <= TOLERANCIA_CENTAVOS):
        centavos = 0.0
    importe = round(saldo - centavos, 2)
    texto = (f"{importe:,.2f}" + (f" + centavos {centavos:+.2f} a {ACCOUNT_REDONDEO}" if centavos else ''))
    de_promo = round(descontado - importe, 2) if a_float(promo.get('amazon')) > 0 else 0.0
    if de_promo > 0.005:
        texto += f" + AUTOPROMO en reversa {de_promo:,.2f}"
    if DRY_RUN:
        return cerrar(f"REVERSARIA {texto} con fecha {nc['date']} (settlement {settlement})",
                      status='NC_PAYMENT_REVERSED')

    if de_promo > 0.005:
        texto += f" ({revertir_promo(odoo, r, nc, settlement, de_promo, ctx)})"

    ctx_wiz = {'active_model': 'account.move', 'active_ids': [r['odoo_refund_id']]}
    referencia = f"AMZ {settlement} / {r['mkp_order_id']} / REV {nc['name']}"
    vals = {
        'journal_id': ctx['journal_id'],
        'amount': importe,
        'payment_date': nc['date'],
        'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA,
        'communication': referencia,
    }
    if centavos:
        vals.update({'payment_difference_handling': 'reconcile',
                     'writeoff_account_id': ctx['redondeo'],
                     'writeoff_label': f"Centavos {referencia}"})
    try:
        wiz = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': ctx_wiz})
        odoo.execute_kw('account.payment.register', 'action_create_payments',
                        [[wiz]], {'context': ctx_wiz})
    except OdooWriteUncertain as e:
        log.warning(f"{etiqueta}: reverso incierto, se verifica leyendo el saldo: {e}")
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            return cerrar('ERROR', motivo='REVERSO_RECHAZADO', detalle=e.faultString[:400])

    restante = saldo_nc(odoo, r['odoo_refund_id'])
    fila['saldo_nc'] = restante
    if restante > 0.005:
        return cerrar('ERROR', motivo='REVERSO_SIN_CONFIRMAR',
                      detalle=f"la NC sigue con saldo {restante:,.2f}; revisar en Odoo antes de reintentar")
    return cerrar(f"NC_PAYMENT_REVERSED {texto}", status='NC_PAYMENT_REVERSED', cobrada=1,
                  pago_id=pago_de_reverso(odoo, r['odoo_refund_id']))


# =============================================================================
# CORREO A FINANZAS (mismo patron que 22_alerta_sat_cancelado.py)
# =============================================================================

def escribir_correo(abiertas, por_categoria):
    """nc_sin_conciliar.csv (adjunto) y email_body_nc.html en AMZ_NC_CORREO_DIR."""
    with open(os.path.join(CORREO_DIR, 'nc_sin_conciliar.csv'), 'w', newline='',
              encoding='utf-8-sig') as fh:
        writer = csv.DictWriter(fh, fieldnames=REPORTE, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(abiertas)

    def celda(v):
        return html.escape(str(v if v is not None else ''))
    resumen = ''.join(f"<tr><td>{celda(c)}</td><td align='right'>{n}</td>"
                      f"<td align='right'>${importe:,.2f}</td></tr>"
                      for c, (n, importe) in sorted(por_categoria.items()))
    renglones = ''.join(
        f"<tr><td>{celda(f.get('nc'))}</td><td>{celda(f.get('fecha_nc'))}</td>"
        f"<td align='right'>{celda(f.get('dias_abierta'))}</td>"
        f"<td align='right'>${a_float(f.get('saldo_nc') or 0):,.2f}</td>"
        f"<td>{celda(f.get('so'))}</td><td>{celda(f.get('factura'))}</td>"
        f"<td>{celda(f.get('categoria'))}</td><td>{celda(f.get('detalle'))[:200]}</td></tr>"
        for f in abiertas[:60])
    total = sum(importe for _, importe in por_categoria.values())
    tabla = ('<table border="1" cellpadding="4" cellspacing="0" style="border-collapse:collapse;'
             'font-family:Arial;font-size:12px">')
    cuerpo = f"""
<p>Notas de crédito de <b>Amazon</b> publicadas en Odoo que <b>siguen sin conciliar</b>, para la
revisión del cierre. El flujo las concilia solo cuando se cumple lo que esperan; revisar las más
antiguas.</p>
<p><b>{len(abiertas)} NC por ${total:,.2f}</b> (detalle completo en el adjunto).</p>
{tabla}
<tr style="background:#eee"><th>Motivo</th><th>NC</th><th>Saldo</th></tr>
{resumen}
</table>
<br>
{tabla}
<tr style="background:#eee"><th>NC</th><th>Fecha</th><th>Días</th><th>Saldo</th><th>SO</th><th>Factura</th><th>Motivo</th><th>Detalle</th></tr>
{renglones}
</table>
{'<p>(Se muestran las 60 más antiguas; el resto está en el adjunto.)</p>' if len(abiertas) > 60 else ''}
<p>Saludos,<br><b>Data team</b></p>
"""
    with open(os.path.join(CORREO_DIR, 'email_body_nc.html'), 'w', encoding='utf-8') as fh:
        fh.write(cuerpo)


# =============================================================================
# CORRIDA
# =============================================================================

def run():
    validar_entorno()
    db_conn = get_db_connection()
    pendientes = leer(db_conn, f"""
        SELECT id, mkp_order_id, mp_refund_id, odoo_so_name, odoo_invoice_id, odoo_refund_id, odoo_refund_name,
               refund_amount, raw_json, error_log
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status IN {CON_NC}
          AND odoo_refund_id IS NOT NULL AND odoo_invoice_id IS NOT NULL
        ORDER BY id""", (MARKETPLACE,))
    log.info(f"{len(pendientes)} NC por conciliar{' | DRY_RUN: no se escribe' if DRY_RUN else ''}"
             f" | cobros registrados: {TBL_PAYMENTS_NC}")
    if not pendientes:
        db_conn.close()
        return

    ventas = ventas_en_amazon(db_conn, {r['mkp_order_id'] for r in pendientes})
    settlement_de = {r['id']: str(((json.loads(r['raw_json']) if r['raw_json'] else {})
                                   .get('liberacion') or {}).get('settlement_id') or '')
                     for r in pendientes}
    depositos = depositos_de(db_conn, settlement_de.values())
    odoo = OdooModelProxy()
    cuentas_cxc = {get_account_id(odoo, ACCOUNT_AMAZON_CXC), get_account_id(odoo, ACCOUNT_CXC_PORTAL)}
    ctx = {'redondeo': get_account_id(odoo, ACCOUNT_REDONDEO),
           'liberaciones': get_account_id(odoo, ACCOUNT_LIBERACIONES),
           'cupones': get_account_id(odoo, ACCOUNT_CUPONES_AMAZON),
           'iva': get_account_id(odoo, ACCOUNT_IVA_TRASLADADO)}
    if AMZ_JOURNAL_CODE:
        ctx['journal_id'] = odoo.execute_kw('account.journal', 'search',
                                            [[('code', '=', AMZ_JOURNAL_CODE)]], {'limit': 1})[0]
    else:
        ctx['journal_id'] = find_journal_by_account(odoo, ACCOUNT_LIBERACIONES)

    conteo, filas = {}, []
    for r in pendientes:
        try:
            fila = procesar(odoo, db_conn, r, ventas[r['mkp_order_id']], cuentas_cxc, ctx,
                            depositos.get(settlement_de[r['id']]))
        except Exception as e:
            # Fail-closed: cualquier lectura que falle deja la NC como estaba.
            log.error(f"{r['mkp_order_id']} {r['odoo_refund_name']}: {e}")
            if not DRY_RUN:
                previo = error_de_timbrado(r)
                guardar(db_conn, r['id'], error_log=(f"{previo} | " if previo else '')
                        + f"ERROR en 08: {str(e)[:900]}")
            fila = {'nc': r['odoo_refund_name'], 'orden': r['mkp_order_id'], 'so': r['odoo_so_name'],
                    'resultado': 'ERROR', 'motivo': 'ERROR', 'categoria': 'otro', 'detalle': str(e)[:300]}
        filas.append(fila)
        clave = fila['motivo'] if fila['resultado'] in ('ESPERA', 'ERROR') else fila['resultado'].split(' ')[0]
        conteo[clave] = conteo.get(clave, 0) + 1
    db_conn.close()

    log.info('')
    for clave, n in sorted(conteo.items()):
        log.info(f"{clave:<26}{n:>5}")

    # En seco, lo que 08 conciliaria sigue abierto en Odoo: tambien va al reporte.
    if DRY_RUN:
        for f in filas:
            if f['resultado'].startswith(('REVERSARIA', 'NC_APPLIED_INVOICE')):
                f.update({'detalle': f['resultado'], 'resultado': 'ESPERA', 'motivo': 'POR_CONCILIAR',
                          'categoria': CATEGORIA['POR_CONCILIAR']})

    # Reporte de antiguedad: las NC que siguen abiertas, con su motivo.
    abiertas = sorted((f for f in filas if f['resultado'] in ('ESPERA', 'ERROR')),
                      key=lambda f: -(f.get('dias_abierta') or 0))
    if abiertas:
        salida = os.path.join(_dir, f"nc_sin_conciliar_{datetime.now():%Y%m%d_%H%M}.csv")
        with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
            writer = csv.DictWriter(fh, fieldnames=REPORTE, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(abiertas)
        por_categoria = {}
        for f in abiertas:
            acc = por_categoria.setdefault(f['categoria'], [0, 0.0])
            acc[0] += 1
            acc[1] += a_float(f.get('saldo_nc') or 0)
        log.info('')
        log.info(f"NC SIN CONCILIAR ({len(abiertas)}): {salida}")
        for cat_, (n, importe) in sorted(por_categoria.items()):
            log.info(f"  {cat_:<26}{n:>5}{importe:>14,.2f}")
        if CORREO_DIR:
            escribir_correo(abiertas, por_categoria)

    atender = sum(n for clave, n in conteo.items()
                  if clave in ('CXC_INCORRECTA', 'NC_NO_PUBLICADA', 'TIMBRADO_FALLIDO',
                               'REVERSO_RECHAZADO', 'REVERSO_SIN_CONFIRMAR', 'ERROR'))
    if atender and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: Conciliacion de NC Amazon: {atender} NC con error "
                     f"(error_log en {TBL_REFUNDS}).")


if __name__ == '__main__':
    banner('CONCILIACION DE LAS NC -- AMAZON')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en la conciliacion de notas de credito: {e}')
        sys.exit(1)
