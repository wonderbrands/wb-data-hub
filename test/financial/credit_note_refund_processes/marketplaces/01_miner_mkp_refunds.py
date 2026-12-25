"""
01_miner_mkp_refunds.py
-----------------------
MINER DE DEVOLUCIONES DE TIKTOK Y COPPEL (MKP=TIKTOK | COPPEL). Solo MySQL; no
toca Odoo.

ENTRADA (somos_reyes)
  TIKTOK  tiktok_returns + tiktok_return_line   devoluciones terminadas
                                                (RETURN_OR_REFUND_REQUEST_COMPLETE)
          tiktok_orders                         ordenes CANCELLED que ya tenian
                                                factura: entrega fallida, paquete
                                                perdido. TikTok NO las pone en
                                                tiktok_returns
          tiktok_order_transactions + tiktok_statements   que pago y que desconto
  COPPEL  coppel_refunds + coppel_order_line    REFUNDED y WAITING_REFUND_PAYMENT
          coppel_payment_report                 que pago y que desconto
  odoo_new_sale_order_live                      SO con factura de las canceladas
SALIDA
  finance.mkp_refunds_{staging|prod}, una fila por devolucion, en DETECTED.

IMPORTE = producto + envio que se le devolvio al cliente.
  TikTok: refund_subtotal + refund_shipping_fee. NO refund_total: incluye el
  cargo por pago con tarjeta (handling_fee) y descuentos que paga TikTok, que no
  van en nuestra factura. El cupon de TikTok va aparte (raw.cupon): no es del
  cliente y no lleva NC (F-77).
  Coppel: amount.

LINEAS
  raw.lineas = [{sku, piezas, importe, entera}]. entera = se devolvio el precio
  completo de la pieza, contra tiktok_order_line.sale_price o el precio unitario
  de Coppel. Es lo que separa una devolucion (B) de una bonificacion (C). null =
  no se conoce el precio de venta: 02 la retiene (LINEAS_INCOMPLETAS).

RELECTURA
  Corre completo en cada ejecucion. Una fila que ya tiene NC conserva todo salvo
  raw.liquidacion (que pago y que desconto el marketplace), que es lo que usa 04.
"""

import re
import sys
import json
import logging
from datetime import datetime, timedelta

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

from _mkp_nc_common import (TBL_REFUNDS, EVENTO_REEMBOLSO, EVENTO_CANCELADA, DRY_RUN, MINAR_DESDE, CFG,
                            REEVALUABLES, leer, leer_en_lotes, lineas_incompletas, sumar, resumen_por_clave)
from _mkp_common import (MKP, MARKETPLACE, ENTORNO, UTC_local, banner, notify_slack, get_db_connection,
                         validar_frescura, a_float)

COPPEL_ESTADOS = ('REFUNDED', 'WAITING_REFUND_PAYMENT')


def a_cdmx(fecha):
    return fecha + timedelta(hours=UTC_local) if fecha else None


# =============================================================================
# TIKTOK
# =============================================================================

def cupon_de(descuentos):
    """Cupon de producto que TikTok recupera, del JSON discount_amount."""
    datos = json.loads(descuentos) if isinstance(descuentos, (str, bytes)) else (descuentos or [])
    return round(sum(a_float(d.get('product_platform_discount')) for d in datos), 2)


def leer_tiktok(db):
    filas = []
    devoluciones = leer(db, """
        SELECT r.return_id, r.order_id, r.return_type, r.return_reason_text, r.refund_subtotal,
               r.refund_shipping_fee, r.discount_amount, r.update_time, r.seller_name,
               o.sub_total, o.shipping_fee, o.status
        FROM somos_reyes.tiktok_returns r
        LEFT JOIN somos_reyes.tiktok_orders o ON o.id = r.order_id
        WHERE r.return_status = 'RETURN_OR_REFUND_REQUEST_COMPLETE' AND r.update_time >= %s""", (MINAR_DESDE,))
    lineas = {}
    for l in leer_en_lotes(db, """
            SELECT l.return_id, l.seller_sku, l.refund_subtotal, ol.sale_price
            FROM somos_reyes.tiktok_return_line l
            LEFT JOIN somos_reyes.tiktok_order_line ol ON ol.order_line_id = l.order_line_item_id
            WHERE l.return_id IN ({marcas})""", {r['return_id'] for r in devoluciones}):
        importe = a_float(l['refund_subtotal'])
        lineas.setdefault(str(l['return_id']), []).append({
            'sku': l['seller_sku'], 'piezas': 1, 'importe': importe,
            'entera': None if l['sale_price'] is None
                      else importe > 0 and abs(importe - a_float(l['sale_price'])) <= 0.02})
    for r in devoluciones:
        producto, envio = a_float(r['refund_subtotal']), a_float(r['refund_shipping_fee'])
        filas.append({
            'evento': EVENTO_REEMBOLSO, 'orden': r['order_id'], 'devolucion': str(r['return_id']),
            'importe': round(producto + envio, 2), 'fecha': a_cdmx(r['update_time']),
            'motivo': r['return_reason_text'] or r['return_type'],
            'raw': {'estado': 'REEMBOLSADA', 'tipo_mkp': r['return_type'], 'motivo': r['return_reason_text'],
                    'tienda': r['seller_name'], 'producto': producto, 'envio': envio,
                    'cupon': cupon_de(r['discount_amount']),
                    'pagado': round(a_float(r['sub_total']) + a_float(r['shipping_fee']), 2),
                    'lineas': lineas.get(str(r['return_id']), [])}})
    # Canceladas que ya tenian factura: el cliente recibe todo de vuelta.
    con_devolucion = {f['orden'] for f in filas}
    canceladas = [o for o in leer(db, """
        SELECT id, cancel_reason, cancel_time, update_time, sub_total, shipping_fee, platform_discount, seller_name
        FROM somos_reyes.tiktok_orders
        WHERE status = 'CANCELLED' AND paid_time IS NOT NULL AND create_time >= %s""", (MINAR_DESDE,))
        if o['id'] not in con_devolucion]
    con_factura = {s['orden'] for s in leer_en_lotes(db, """
        SELECT channel_order_reference AS orden, invoice_ids FROM somos_reyes.odoo_new_sale_order_live
        WHERE channel_order_reference IN ({marcas})""", {o['id'] for o in canceladas})
        if re.search(r'\d', s['invoice_ids'] or '')}
    for o in canceladas:
        if o['id'] not in con_factura:
            continue
        producto, envio = a_float(o['sub_total']), a_float(o['shipping_fee'])
        if producto + envio <= 0:
            continue
        filas.append({
            'evento': EVENTO_CANCELADA, 'orden': o['id'], 'devolucion': 'CANCELADA',
            'importe': round(producto + envio, 2), 'fecha': a_cdmx(o['cancel_time'] or o['update_time']),
            'motivo': o['cancel_reason'] or 'CANCELADA',
            'raw': {'estado': 'REEMBOLSADA', 'tipo_mkp': 'CANCELLED', 'motivo': o['cancel_reason'],
                    'tienda': o['seller_name'], 'producto': producto, 'envio': envio,
                    'cupon': a_float(o['platform_discount']), 'pagado': round(producto + envio, 2),
                    'lineas': []}})
    return filas


def pagos_tiktok(db, ordenes):
    """{orden: [{payment_id, tipo, monto, fecha}]}. Mismo payment_id e importe
    que el miner de cobros (statement:orden; venta mas envio del cliente).
      VENTA       el statement solo trae la venta
      DEVOLUCION  importe negativo
      NETO        venta y reembolso en el mismo statement: TikTok pago solo la
                  diferencia (0 si el reembolso fue del 100 %). reembolsado = lo
                  devuelto dentro de esa liquidacion, con su cupon"""
    pagos = {}
    for p in leer_en_lotes(db, """
            SELECT t.order_id, t.statement_id, SUM(t.revenue_amount + t.customer_paid_shipping_fee) AS monto,
                   SUM(t.subtotal_before_discount) AS bruto, SUM(t.refund_subtotal) AS reembolso,
                   SUM(t.refund_subtotal + t.seller_discount_refund + t.refunded_customer_shipping_fee) AS devuelto,
                   MAX(s.payment_status) AS estado, MAX(s.payment_time) AS pagado, MAX(s.statement_time) AS corte
            FROM somos_reyes.tiktok_order_transactions t
            LEFT JOIN somos_reyes.tiktok_statements s ON s.id = t.statement_id
            WHERE t.order_id IN ({marcas})
            GROUP BY t.order_id, t.statement_id""", ordenes):
        monto = round(a_float(p['monto']), 2)
        tipo = ('NETO' if a_float(p['bruto']) > 0 and a_float(p['reembolso']) < 0
                else 'DEVOLUCION' if monto < 0 else 'VENTA' if monto > 0 else None)
        if tipo:
            pagos.setdefault(p['order_id'], []).append({
                'payment_id': f"{p['statement_id']}:{p['order_id']}", 'tipo': tipo, 'monto': monto,
                'reembolsado': round(-a_float(p['devuelto']), 2) if tipo == 'NETO' else 0.0,
                'fecha': a_cdmx(p['pagado']) if p['estado'] == 'PAID' and p['pagado'] else None})
    return pagos, None


# =============================================================================
# COPPEL
# =============================================================================

def leer_coppel(db):
    filas = []
    for r in leer(db, """
            SELECT r.id, r.order_refund_id, r.order_id, r.order_line_id, r.amount, r.shipping_amount, r.quantity,
                   r.state, r.reason_code, r.created_date, r.transaction_date, m.label_code,
                   l.offer_sku, l.quantity AS vendidas, l.total_price, l.debited_date
            FROM somos_reyes.coppel_refunds r
            LEFT JOIN somos_reyes.coppel_order_line l ON l.order_line_id = r.order_line_id
            LEFT JOIN somos_reyes.coppel_refunds_reasons m ON m.reason_code = r.reason_code
            WHERE r.state IN ('REFUNDED', 'WAITING_REFUND_PAYMENT') AND r.created_date >= %s""", (MINAR_DESDE,)):
        piezas, importe = int(r['quantity'] or 1), a_float(r['amount'])
        unitario = a_float(r['total_price']) / int(r['vendidas']) if r['total_price'] and r['vendidas'] else None
        filas.append({
            'evento': EVENTO_REEMBOLSO, 'orden': r['order_id'], 'devolucion': str(r['id']),
            'importe': round(importe + a_float(r['shipping_amount']), 2),
            'fecha': r['transaction_date'] or r['created_date'],
            'motivo': r['label_code'] or r['reason_code'],
            'raw': {'estado': 'REEMBOLSADA' if r['state'] == 'REFUNDED' else 'POR_PAGAR',
                    'tipo_mkp': r['state'], 'motivo': r['label_code'] or r['reason_code'],
                    'order_refund_id': r['order_refund_id'], 'order_line_id': r['order_line_id'],
                    'producto': importe, 'envio': a_float(r['shipping_amount']), 'cupon': 0.0,
                    'pagado': None,          # la orden puede tener mas lineas
                    'lineas': [{'sku': r['offer_sku'], 'piezas': piezas, 'importe': importe,
                                'entera': None if unitario is None
                                          else importe > 0 and abs(importe - unitario * piezas) <= 0.02}]}})
    return filas


def pagos_coppel(db, ordenes):
    """({orden: [pagos]}, ultimo corte cargado). Mismo payment_id que el miner
    de cobros. El reporte lo deja Finanzas en cada corte: el ultimo cargado dice
    hasta donde se puede afirmar que Coppel no pago una venta."""
    pagos = {}
    for p in leer_en_lotes(db, """
            SELECT fecha_corte, pedido, tipo, seq, imp_contado FROM somos_reyes.coppel_payment_report
            WHERE tipo IN ('VENTA', 'DEVOLUCION') AND pedido IN ({marcas})""", ordenes):
        pid = f"{p['fecha_corte']}:{p['pedido']}" + (':DEV' if p['tipo'] == 'DEVOLUCION' else '')
        pagos.setdefault(p['pedido'], []).append({
            'payment_id': pid + (f":{p['seq']}" if p['seq'] > 1 else ''), 'tipo': p['tipo'],
            'monto': round(a_float(p['imp_contado']), 2),
            'fecha': datetime.combine(p['fecha_corte'], datetime.min.time())})
    corte = leer(db, "SELECT MAX(fecha_corte) AS f FROM somos_reyes.coppel_payment_report")[0]['f']
    return pagos, corte


# =============================================================================
# COMUN
# =============================================================================

def guardar(db, filas):
    """event_key (marketplace, orden, evento, devolucion) hace el insert
    idempotente. MySQL cuenta 1 por fila nueva, 2 por fila cambiada, 0 si es igual."""
    for f in filas:
        for campo in ('orden', 'devolucion'):
            if len(str(f[campo])) > 30:
                raise Exception(f"{campo} no cabe en la tabla: {f[campo]}")
    # MySQL no corre en modo estricto: sin la migracion 001 guardaria el evento
    # vacio, sin error, y la fila se duplicaria despues.
    if EVENTO_REEMBOLSO not in str(leer(db, f"SHOW COLUMNS FROM {TBL_REFUNDS} LIKE 'source_event'")[0]['Type']):
        raise Exception(f"{TBL_REFUNDS}.source_event no acepta {EVENTO_REEMBOLSO}: falta aplicar "
                        f"migrations/001_mkp_refunds_source_event.sql.")
    contar = f"SELECT COUNT(*) AS n FROM {TBL_REFUNDS} WHERE marketplace = %s"
    antes, afectadas, cur = leer(db, contar, (MARKETPLACE,))[0]['n'], 0, db.cursor()
    for i in range(0, len(filas), 200):
        lote = filas[i:i + 200]
        cur.execute(f"""
            INSERT INTO {TBL_REFUNDS}
                (marketplace, mkp_order_id, ml_claim_id, source_event, ml_transaction_type,
                 refund_amount, ml_money_taken_date, raw_json, status)
            VALUES {','.join(["(%s, %s, %s, %s, %s, %s, %s, %s, 'DETECTED')"] * len(lote))}
            ON DUPLICATE KEY UPDATE
                refund_amount = IF(status IN {REEVALUABLES}, VALUES(refund_amount), refund_amount),
                ml_money_taken_date = IF(status IN {REEVALUABLES}, VALUES(ml_money_taken_date),
                                         ml_money_taken_date),
                raw_json = IF(status IN {REEVALUABLES}, VALUES(raw_json),
                              JSON_SET(raw_json, '$.liquidacion', JSON_EXTRACT(VALUES(raw_json), '$.liquidacion')))
        """, [v for f in lote for v in (
            MARKETPLACE, f['orden'], f['devolucion'], f['evento'], (f['motivo'] or '')[:40], f['importe'], f['fecha'],
            json.dumps(f['raw'], ensure_ascii=False, default=str))])
        afectadas += cur.rowcount
    db.commit()
    cur.close()
    nuevas = leer(db, contar, (MARKETPLACE,))[0]['n'] - antes
    return {'nuevas': nuevas, 'refrescadas': (afectadas - nuevas) // 2}


def run():
    db = get_db_connection()
    viejo = validar_frescura(db, *CFG['frescura'])
    if viejo:
        if ENTORNO == 'prod' and not DRY_RUN:
            notify_slack(f":warning: NC {MARKETPLACE}: {viejo}")
        raise Exception(viejo)
    filas = leer_tiktok(db) if MKP == 'TIKTOK' else leer_coppel(db)
    if not filas:
        raise Exception(f"Sin devoluciones desde {MINAR_DESDE}: revisar la carga de {CFG['frescura'][0]}.")
    ordenes = {f['orden'] for f in filas}
    pagos, corte = pagos_tiktok(db, ordenes) if MKP == 'TIKTOK' else pagos_coppel(db, ordenes)

    por_mes, incompletas, devuelto = {}, [], {}
    for f in filas:
        sumar(devuelto, f['orden'], f['importe'] + f['raw']['cupon'])
    for f in filas:
        n, total = devuelto[f['orden']]
        f['raw']['liquidacion'] = {'pagos': pagos.get(f['orden'], []), 'corte': corte,
                                   'devoluciones_orden': n, 'devuelto_orden': round(total, 2)}
        sumar(por_mes, (f['evento'], f['raw']['estado'], str(f['fecha'])[:7]), f['importe'])
        # Segunda fuente del importe: las lineas de la misma devolucion.
        if f['evento'] == EVENTO_REEMBOLSO and lineas_incompletas(f['raw']):
            incompletas.append(f['devolucion'])
    resumen_por_clave(log, f"DEVOLUCIONES DE {MARKETPLACE} desde {MINAR_DESDE}", por_mes)
    if incompletas:
        log.warning(f"{len(incompletas)} devolucion(es) con el detalle de piezas incompleto; 02 las retiene: "
                    f"{incompletas[:10]}")
    log.info('DRY_RUN: no se escribe.' if DRY_RUN else f"{TBL_REFUNDS}: {guardar(db, filas)}")
    db.close()


if __name__ == '__main__':
    banner(f'MINER DE DEVOLUCIONES -- {MARKETPLACE}')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el miner de devoluciones: {e}')
        sys.exit(1)
