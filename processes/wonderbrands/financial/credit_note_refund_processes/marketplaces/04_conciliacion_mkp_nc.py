"""
04_conciliacion_mkp_nc.py
-------------------------
CONCILIACION DE LAS NC DE TIKTOK Y COPPEL (MKP=TIKTOK | COPPEL).

03 publica la NC sin conciliar. Aqui se concilia con lo que corresponda (regla de
oro, playbook 4.2.1): una NC va con su factura o con el reverso de su cobro.

  Venta que el marketplace no pago        concilia NC y factura SIN base de
                                          efectivo (no_cash_basis: no nacen CBMX)
  Venta cobrada y reembolso ya descontado reverso del cobro en el diario del canal
                                          Dr CxC / Cr cuenta puente, fecha de la NC
                                            TIKTOK  TTK  102.03.010
                                            COPPEL  CPL  102.03.009
                                          mas el cupon que recupera TikTok (F-77)
                                          Dr 403.01.004 / Dr 208.01.001 / Cr puente

COMO SABE SI LA VENTA SE PAGO (raw.liquidacion, que refresca 01)
  TikTok  statements. NETO = venta y reembolso en el mismo statement: TikTok no
          pago la venta (o pago solo la diferencia), asi que la NC va contra la
          factura.
  Coppel  reporte de pagos. Si ya se cargo un corte posterior a la devolucion en
          mas de DIAS_CORTE_COPPEL y no trae la venta, Coppel no la va a pagar.

ESPERA (la NC queda abierta, en nc_sin_conciliar_<mkp>_<fecha>.csv)
  COBRO_SIN_REGISTRAR     el marketplace pago la venta y Odoo aun no tiene el cobro
  REEMBOLSO_SIN_LIQUIDAR  la venta esta cobrada y aun no descuentan el reembolso
  COBRO_EN_REVISION       el flujo de cobros la tiene en proceso o no sabe si el
                          pago quedo (PROCESSING, COBRO_INCIERTO, COBRO_REVISAR)
  VENTA_POR_PAGAR         no se sabe aun si la van a pagar
  CUPON_SIN_REGISTRAR     no hay AUTOCUPON que revertir y el flujo de cobros lo va a
                          crear
  CUPON_EN_DEPOSITO_GLOBAL  la venta se pago antes del arranque de los cobros: su
                          cupon entro en el deposito global y nunca tendra
                          AUTOCUPON. Espera la decision de Finanzas
  REVERSO_SIN_CONFIRMAR   ya hay un pago de reverso de esta NC y no la salda. No se
                          crea otro: se avisa y se revisa a mano
  DIFERENCIA_REEMBOLSO    lo descontado no cuadra con la NC (+-$1.00)
  SALDO_INSUFICIENTE, CXC_DISTINTA, TIMBRADO_FALLIDO

ORDEN CON VARIAS DEVOLUCIONES
  El marketplace puede descontarlas juntas. Se comparan en conjunto: lo descontado
  contra la suma de todas; cada NC revierte solo su parte.
  Si un reembolso entro en la liquidacion de la venta y otro fue posterior, la NC del
  primero va contra la factura, el cobro salda el resto y la NC del segundo revierte
  ese cobro.

VENTAS PAGADAS ANTES DEL ARRANQUE DE LOS COBROS (MKP_COBROS_DESDE)
  Ese deposito se registro en global contra la CxC. Si el reembolso tambien es
  anterior, la NC va contra la factura; si es posterior, se registra el reverso y
  la factura queda abierta frente al deposito global (regla de Jero, 23-dic, para
  Amazon). Sin MKP_COBROS_DESDE no se decide: la NC espera.

BLINDAJE: el saldo se lee de Odoo justo antes de escribir y el resultado se
confirma leyendo. Si la lectura falla, no se escribe. Un pago incierto no se
reintenta: antes de crear uno se busca en account.payment el que lleve el nombre de
la NC. El diario, su cuenta y la cuenta del metodo de pago saliente se validan en
cada corrida, aunque no haya NC por conciliar.
"""

import os
import sys
import json
import logging
import xmlrpc.client
from datetime import date, datetime, timedelta

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

from _mkp_nc_common import (TBL_REFUNDS, EVENTO_CANCELADA, DRY_RUN, ORDER_IDS, CFG, TOLERANCIA, ACCOUNT_REDONDEO,
                            ACCOUNT_IVA_COBRADO, leer, leer_en_lotes, sr, sumar, causa_corta, resumen_por_clave, escribir_csv)
from _mkp_common import (ENTORNO, MKP, MARKETPLACE, FUENTE, TBL_PAYMENTS, OdooModelProxy, OdooWriteUncertain,
                         validar_entorno, banner, notify_slack, get_db_connection, get_account_id, a_float, ahora_cdmx)

COBROS_DESDE = os.getenv('MKP_COBROS_DESDE', '').strip()
# Coppel paga cada venta en el corte siguiente a la entrega; con dos cortes
# completos despues de la devolucion ya no la paga.
DIAS_CORTE_COPPEL = 20
# Estados del flujo de cobros en los que no se sabe si la factura esta cobrada.
COBRO_EN_REVISION = ('PROCESSING', 'COBRO_INCIERTO', 'COBRO_REVISAR')
PAGO_CANCELADO = ('canceled', 'rejected')
CUPON_PREFIX, CUPON_REV_PREFIX = 'AUTOCUPON:', 'AUTOCUPONREV:'
COLUMNAS = ['nc', 'fecha_nc', 'dias_abierta', 'saldo_nc', 'orden', 'devolucion', 'so', 'factura', 'factura_debe',
            'pagos', 'causa', 'resultado']


# =============================================================================
# DECISION (sin Odoo: es lo que prueba test_mkp_nc.py)
# =============================================================================

def dia(valor):
    return str(valor)[:10] if valor else ''


def decidir(evento, fecha, raw, debe, saldo_nc, cobros_desde, abonado=0.0):
    """('APLICAR', motivo) | ('REVERSAR', pago de la devolucion) | ('ESPERAR', causa).
    abonado = lo que ya se le aplico a la factura."""
    liq = raw.get('liquidacion') or {}
    pagos = liq.get('pagos') or []
    ventas = [p for p in pagos if p['tipo'] == 'VENTA']
    netos = [p for p in pagos if p['tipo'] == 'NETO']
    cupon = a_float(raw.get('cupon'))
    en_neto = round(sum(a_float(p.get('reembolsado')) for p in netos), 2)
    varias = (liq.get('devoluciones_orden') or 1) > 1
    # El descuento que corresponde a esta NC: el mas parecido a cliente + cupon.
    reembolsos = sorted((p for p in pagos if p['tipo'] == 'DEVOLUCION' and p['fecha']),
                        key=lambda p: abs(abs(p['monto']) - saldo_nc - cupon))

    def aplicar(motivo):
        if debe < saldo_nc - 0.005:
            return 'ESPERAR', f"SALDO_INSUFICIENTE: la factura debe {debe:,.2f} y la NC es de {saldo_nc:,.2f}"
        return 'APLICAR', motivo

    def reversar():
        if not reembolsos:
            return 'ESPERAR', 'REEMBOLSO_SIN_LIQUIDAR: la venta esta cobrada y aun no descuentan el reembolso'
        p = reembolsos[0]
        if varias:
            descontado = round(sum(abs(x['monto']) for x in reembolsos) + en_neto, 2)
            if abs(descontado - liq['devuelto_orden']) > TOLERANCIA:
                return 'ESPERAR', (f"DIFERENCIA_REEMBOLSO: descontaron {descontado:,.2f} y las "
                                   f"{liq['devoluciones_orden']} devoluciones de la orden suman "
                                   f"{liq['devuelto_orden']:,.2f}")
            return 'REVERSAR', dict(p, monto=-round(saldo_nc + cupon, 2))
        if abs(abs(p['monto']) - saldo_nc - cupon) > TOLERANCIA:
            return 'ESPERAR', (f"DIFERENCIA_REEMBOLSO: {p['payment_id']} desconto {abs(p['monto']):,.2f} y la NC mas el "
                               f"cupon suman {saldo_nc + cupon:,.2f}")
        return 'REVERSAR', p

    if debe <= 0.005:
        return reversar()
    if netos and not ventas:
        # Con varias devoluciones, solo las que entraron en la liquidacion de la venta
        # van contra la factura. Dos iguales se distinguen por lo ya abonado.
        todas = abs(en_neto - a_float(liq.get('devuelto_orden'))) <= TOLERANCIA
        esta = abs(en_neto - saldo_nc - cupon) <= TOLERANCIA and abonado < saldo_nc - 0.005
        if not varias or todas or esta:
            return aplicar('venta y reembolso en la misma liquidacion')
        return 'ESPERAR', ('COBRO_SIN_REGISTRAR: este reembolso es posterior a la liquidacion de la venta; primero se '
                           'registra el cobro')
    if ventas:
        if any(not p['fecha'] for p in ventas):
            return 'ESPERAR', 'COBRO_SIN_REGISTRAR: la liquidacion de la venta aun no se deposita'
        ultima = max(dia(p['fecha']) for p in ventas)
        if not cobros_desde or ultima >= cobros_desde:
            return 'ESPERAR', f"COBRO_SIN_REGISTRAR: la venta se pago el {ultima} y la factura aun debe {debe:,.2f}"
        if not reembolsos:
            return 'ESPERAR', 'REEMBOLSO_SIN_LIQUIDAR: aun no descuentan el reembolso'
        if dia(reembolsos[0]['fecha']) >= cobros_desde:
            return reversar()
        return aplicar('venta y reembolso anteriores al arranque de los cobros')
    if reembolsos:
        return 'ESPERAR', 'COBRO_SIN_REGISTRAR: descontaron el reembolso y no aparece el pago de la venta'
    if evento == EVENTO_CANCELADA:
        return aplicar('orden cancelada sin pago de la venta')
    corte = dia(liq.get('corte'))
    limite = dia(fecha + timedelta(days=DIAS_CORTE_COPPEL))
    if MKP == 'COPPEL' and corte and corte >= limite:
        return aplicar(f"Coppel no pago la venta (reporte cargado hasta {corte})")
    return 'ESPERAR', (f"VENTA_POR_PAGAR: sin pago de la venta"
                       f"{f'; falta el reporte de Coppel del {limite} o posterior' if MKP == 'COPPEL' else ''}")


def pagada_antes(raw, cobros_desde):
    """True si la venta se pago antes del arranque de los cobros uno a uno."""
    ventas = [p for p in (raw.get('liquidacion') or {}).get('pagos') or [] if p['tipo'] == 'VENTA' and p['fecha']]
    return bool(cobros_desde and ventas) and max(dia(p['fecha']) for p in ventas) < cobros_desde


# =============================================================================
# ODOO
# =============================================================================

def lineas_cxc(odoo, move_id):
    return sr(odoo, 'account.move.line', [('move_id', '=', move_id), ('account_type', '=', 'asset_receivable')],
              ['id', 'account_id', 'balance', 'amount_residual', 'reconciled', 'matched_debit_ids'])


def saldo(lineas):
    return round(abs(sum(a_float(l['amount_residual']) for l in lineas)), 2)


def pago_de_reverso(odoo, de_nc):
    """El account.payment conciliado con la NC, o None si su contraparte es la
    factura."""
    parciales = [p for l in de_nc for p in l['matched_debit_ids']]
    if not parciales:
        return None
    cargos = odoo.execute_kw('account.partial.reconcile', 'read', [parciales], {'fields': ['debit_move_id']})
    movs = odoo.execute_kw('account.move.line', 'read', [[p['debit_move_id'][0] for p in cargos]],
                           {'fields': ['move_id']})
    pagos = sr(odoo, 'account.move', [('id', 'in', [m['move_id'][0] for m in movs]),
                                      ('origin_payment_id', '!=', False)], ['origin_payment_id'], limit=1)
    return pagos[0]['origin_payment_id'][0] if pagos else None


def catalogos(odoo):
    diario = sr(odoo, 'account.journal', [('code', '=', CFG['diario_cobro'])],
                ['id', 'default_account_id', 'outbound_payment_method_line_ids'], limit=1)
    cat = {'cxc': get_account_id(odoo, FUENTE['cxc']), 'puente': get_account_id(odoo, CFG['puente']),
           'redondeo': get_account_id(odoo, ACCOUNT_REDONDEO), 'iva': get_account_id(odoo, ACCOUNT_IVA_COBRADO)}
    if not diario or not diario[0]['default_account_id'] or diario[0]['default_account_id'][0] != cat['puente']:
        raise Exception(f"El diario {CFG['diario_cobro']} no existe o su cuenta no es la {CFG['puente']}.")
    cat['diario'] = diario[0]['id']
    # El asiento del pago usa la cuenta del metodo, no la del diario.
    metodos = sr(odoo, 'account.payment.method.line', [
        ('id', 'in', diario[0]['outbound_payment_method_line_ids'])], ['id', 'payment_account_id'], order='id asc')
    metodos = [m['id'] for m in metodos if m['payment_account_id'] and m['payment_account_id'][0] == cat['puente']]
    if not metodos:
        raise Exception(f"El diario {CFG['diario_cobro']} no tiene un metodo de pago saliente con la {CFG['puente']}.")
    cat['metodo'] = metodos[0]
    if CFG['cupon']:
        cat['cupon'] = get_account_id(odoo, CFG['cupon'])
    return cat


def revertir_cupon(odoo, r, nc, pago, cupon, cat):
    """Inverso del AUTOCUPON del flujo de cobros por lo que recupera TikTok.
    Idempotente por ref. Devuelve el nombre del asiento; si Odoo no lo confirma,
    lanza y la NC se queda como estaba."""
    ref = f"{CUPON_REV_PREFIX}{pago['payment_id']}:{r['devolucion']}"

    def buscar():
        # Sin la liquidacion: si otra corrida eligio otro renglon, es el mismo cupon.
        return sr(odoo, 'account.move', [('ref', '=like', f"{CUPON_REV_PREFIX}%:{r['orden']}:{r['devolucion']}"),
                                         ('state', '!=', 'cancel')], ['id', 'name', 'state'], limit=1)
    asiento = buscar()
    if not asiento:
        base = round(cupon / 1.16, 2)
        etiqueta = f"Reverso de cupon pagado por {FUENTE['etiqueta']} {r['orden']} | {r['so']} | {nc['name']}"
        lineas = [(cat['cupon'], base, 0.0), (cat['iva'], round(cupon - base, 2), 0.0), (cat['puente'], 0.0, cupon)]
        try:
            odoo.execute_kw('account.move', 'create', [{
                'move_type': 'entry', 'journal_id': cat['diario'], 'date': nc['date'], 'ref': ref,
                'line_ids': [(0, 0, {'account_id': c, 'name': etiqueta, 'debit': d, 'credit': h})
                             for c, d, h in lineas]}])
        except OdooWriteUncertain as e:
            log.warning(f"{r['orden']}: asiento de cupon incierto, se busca por ref: {e}")
        asiento = buscar()
    if asiento and asiento[0]['state'] == 'draft':
        try:
            odoo.execute_kw('account.move', 'action_post', [[asiento[0]['id']]])
        except OdooWriteUncertain as e:
            log.warning(f"{r['orden']}: post incierto del asiento de cupon: {e}")
        asiento = buscar()
    if not asiento or asiento[0]['state'] != 'posted':
        raise Exception(f"el asiento {ref} no quedo publicado; no se registra el reverso")
    return asiento[0]['name']


def reversos_previos(odoo, nc_name):
    """Pagos vivos de reverso de esta NC, con cualquier liquidacion en el memo."""
    return [p['name'] or f"borrador {p['id']}" for p in sr(odoo, 'account.payment', [
        ('memo', '=like', f"{CFG['diario_cobro']} % REV {nc_name}"), ('state', 'not in', PAGO_CANCELADO)], ['name'])]


def registrar_reverso(odoo, r, nc, pago, saldo_nc, cupon, cat):
    """Pago de reverso de la NC. La puente lleva lo que descontaron al cliente;
    la diferencia con la NC (hasta $1.00) va a la 704.23.001. Devuelve la causa si
    Odoo lo rechaza."""
    importe = round(abs(pago['monto']) - cupon, 2)
    referencia = f"{CFG['diario_cobro']} {pago['payment_id']} REV {nc['name']}"
    vals = {'journal_id': cat['diario'], 'payment_method_line_id': cat['metodo'], 'amount': importe, 'payment_date': nc['date'],
            'communication': referencia}
    if abs(saldo_nc - importe) > 0.005:
        vals.update(payment_difference_handling='reconcile', writeoff_account_id=cat['redondeo'],
                    writeoff_label=f"Centavos {referencia}")
    ctx = {'context': {'active_model': 'account.move', 'active_ids': [nc['id']]}}
    try:
        wiz = odoo.execute_kw('account.payment.register', 'create', [vals], ctx)
        odoo.execute_kw('account.payment.register', 'action_create_payments', [[wiz]], ctx)
    except OdooWriteUncertain as e:
        log.warning(f"{nc['name']}: reverso incierto, se verifica leyendo el saldo: {e}")
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            return f"REVERSO_RECHAZADO: {e.faultString[-300:]}"
    return None


def procesar(odoo, r, fila, cat, hoy, en_revision):
    """(status, causa, pago_id). status None = la NC sigue abierta."""
    nc = odoo.execute_kw('account.move', 'read', [[r['odoo_refund_id']]],
                         {'fields': ['id', 'name', 'state', 'date', 'l10n_mx_edi_cfdi_uuid']})
    if not nc or nc[0]['state'] != 'posted':
        return None, f"NC_NO_PUBLICADA: la NC {r['odoo_refund_id']} no esta publicada en Odoo", None
    nc = nc[0]
    de_nc, de_factura = lineas_cxc(odoo, nc['id']), lineas_cxc(odoo, r['odoo_invoice_id'])
    saldo_nc, debe = saldo(de_nc), saldo(de_factura)
    fila.update(fecha_nc=nc['date'], saldo_nc=saldo_nc, factura_debe=debe,
                dias_abierta=(hoy - date.fromisoformat(str(nc['date']))).days,
                pagos=' | '.join(f"{p['tipo']} {p['monto']:,.2f} {dia(p['fecha']) or 'sin deposito'}"
                                 for p in (r['raw'].get('liquidacion') or {}).get('pagos') or []))
    if ENTORNO == 'prod' and not nc['l10n_mx_edi_cfdi_uuid']:
        previo = r['error_log'] if (r['error_log'] or '').startswith('TIMBRADO_FALLIDO') else None
        return None, previo or 'TIMBRADO_FALLIDO: la NC no tiene UUID', None
    if saldo_nc <= 0.005:
        pago_id = pago_de_reverso(odoo, de_nc)
        return ('NC_PAYMENT_REVERSED' if pago_id else 'NC_APPLIED_INVOICE'), None, pago_id
    if {l['account_id'][0] for l in de_nc + de_factura} != {cat['cxc']}:
        return None, f"CXC_DISTINTA: la NC y su factura no estan las dos en la {FUENTE['cxc']}", None

    if r['orden'] in en_revision:
        return None, f"COBRO_EN_REVISION: el flujo de cobros tiene la orden en {en_revision[r['orden']]}", None

    accion, detalle = decidir(r['source_event'], r['fecha'], r['raw'], debe, saldo_nc, COBROS_DESDE,
                              abonado=round(sum(a_float(l['balance']) for l in de_factura) - debe, 2))
    if accion == 'ESPERAR':
        return None, detalle, None

    if accion == 'APLICAR':
        fila['resultado'] = f"contra la factura: {detalle}"
        if DRY_RUN:
            return 'NC_APPLIED_INVOICE', None, None
        ids = [l['id'] for l in de_nc + de_factura if not l['reconciled']]
        try:
            odoo.execute_kw('account.move.line', 'reconcile', [ids], {'context': {'no_cash_basis': True}})
        except OdooWriteUncertain as e:
            log.warning(f"{nc['name']}: conciliacion incierta, se verifica leyendo: {e}")
        except xmlrpc.client.Fault as e:
            if 'cannot marshal None' not in (e.faultString or ''):
                return None, f"CONCILIACION_RECHAZADA: {e.faultString[-300:]}", None
        quedo = saldo(lineas_cxc(odoo, nc['id']))
        if quedo > 0.005:
            return None, f"CONCILIACION_INCOMPLETA: la NC conserva {quedo:,.2f}", None
        return 'NC_APPLIED_INVOICE', None, None

    # REVERSAR
    cupon = a_float(r['raw'].get('cupon'))
    if cupon > 0.005 and not odoo.execute_kw('account.move', 'search_count', [[
            ('ref', '=like', f"{CUPON_PREFIX}%:{r['orden']}"), ('state', '=', 'posted')]]):
        if pagada_antes(r['raw'], COBROS_DESDE):
            return None, (f"CUPON_EN_DEPOSITO_GLOBAL: la venta se pago antes del {COBROS_DESDE}; Finanzas define como "
                          f"se revierte su cupon ({cupon:,.2f})"), None
        return None, f"CUPON_SIN_REGISTRAR: no hay asiento de cupon de la orden que revertir ({cupon:,.2f})", None
    previos = reversos_previos(odoo, nc['name'])
    if previos:
        return None, (f"REVERSO_SIN_CONFIRMAR: {', '.join(previos)} ya revierte esta NC y la NC conserva "
                      f"{saldo_nc:,.2f}; no se crea otro"), None
    fila['resultado'] = f"reverso de {abs(detalle['monto']):,.2f} ({detalle['payment_id']}), cupon {cupon:,.2f}"
    if DRY_RUN:
        return 'NC_PAYMENT_REVERSED', None, None
    if cupon > 0.005:
        revertir_cupon(odoo, r, nc, detalle, cupon, cat)
    causa = registrar_reverso(odoo, r, nc, detalle, saldo_nc, cupon, cat)
    if causa:
        return None, causa, None
    de_nc = lineas_cxc(odoo, nc['id'])
    if saldo(de_nc) > 0.005:
        return None, (f"REVERSO_SIN_CONFIRMAR: la NC conserva {saldo(de_nc):,.2f}; revisar en Odoo antes de "
                      f"reintentar"), None
    return 'NC_PAYMENT_REVERSED', None, pago_de_reverso(odoo, de_nc)


def run():
    validar_entorno()
    if COBROS_DESDE:
        datetime.strptime(COBROS_DESDE, '%Y-%m-%d')      # aborta si no es una fecha
    db = get_db_connection()
    filas = leer(db, f"""
        SELECT id, mkp_order_id AS orden, ml_claim_id AS devolucion, source_event, refund_amount, odoo_so_name AS so,
               odoo_invoice_id, odoo_invoice_name, odoo_refund_id, odoo_refund_name, ml_money_taken_date AS fecha,
               raw_json, error_log
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status = 'ODOO_NC_POSTED' AND odoo_refund_id IS NOT NULL
        ORDER BY id""", (MARKETPLACE,))
    if ORDER_IDS:
        filas = [r for r in filas if r['orden'] in ORDER_IDS]
    log.info(f"{len(filas)} NC por conciliar | cobros desde: {COBROS_DESDE or 'sin definir'}"
             f"{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    odoo, hoy = OdooModelProxy(), ahora_cdmx().date()
    cat = catalogos(odoo)
    log.info(f"Diario {CFG['diario_cobro']}, metodo de salida y cuenta {CFG['puente']}: correctos")
    if not filas:
        db.close()
        return
    en_revision = {p['mkp_order_id']: p['status'] for p in leer_en_lotes(
        db, f"SELECT mkp_order_id, status FROM {TBL_PAYMENTS} WHERE marketplace = %s "
            f"AND status IN {COBRO_EN_REVISION} AND mkp_order_id IN ({{marcas}})",
        {r['orden'] for r in filas}, extra=(MARKETPLACE,))}
    abiertas, acumulado, cur = [], {}, db.cursor()
    for r in filas:
        r['raw'] = json.loads(r['raw_json'])
        fila = dict.fromkeys(COLUMNAS, '')
        fila.update(nc=r['odoo_refund_name'], orden=r['orden'], devolucion=r['devolucion'], so=r['so'],
                    factura=r['odoo_invoice_name'])
        try:
            status, causa, pago_id = procesar(odoo, r, fila, cat, hoy, en_revision)
        except Exception as e:
            status, causa, pago_id = None, f"ERROR: {str(e)[-400:]}", None
        if not status:
            fila['causa'] = causa
            abiertas.append(fila)
        log.info(f"{r['orden']} {r['odoo_refund_name']}: {status or causa} {fila['resultado']}".strip())
        sumar(acumulado, status or causa_corta(causa), r['refund_amount'])
        if DRY_RUN:
            continue
        cur.execute(f"""UPDATE {TBL_REFUNDS}
                        SET status = COALESCE(%s, status), error_log = %s, processed_at = NOW(),
                            payment_was_applied = IF(%s = 'NC_PAYMENT_REVERSED', 1, payment_was_applied),
                            payment_reversed_at = IF(%s = 'NC_PAYMENT_REVERSED', NOW(), payment_reversed_at),
                            odoo_payment_id = COALESCE(%s, odoo_payment_id)
                        WHERE id = %s""", (status, causa, status, status, pago_id, r['id']))
        db.commit()
    cur.close()
    db.close()

    resumen_por_clave(log, 'RESULTADO', acumulado)
    if abiertas:
        escribir_csv(log, 'nc_sin_conciliar', COLUMNAS, sorted(abiertas, key=lambda f: -(f['dias_abierta'] or 0)))
    fallas = sum(n for k, (n, _) in acumulado.items()
                 if k in ('ERROR', 'NC_NO_PUBLICADA', 'CXC_DISTINTA', 'CONCILIACION_RECHAZADA',
                          'CONCILIACION_INCOMPLETA', 'REVERSO_RECHAZADO', 'REVERSO_SIN_CONFIRMAR'))
    if fallas and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: Conciliacion de NC {MARKETPLACE}: {fallas} con error ({TBL_REFUNDS}).")


if __name__ == '__main__':
    banner(f'CONCILIACION DE NC -- {MARKETPLACE}')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en la conciliacion de notas de credito: {e}')
        sys.exit(1)
