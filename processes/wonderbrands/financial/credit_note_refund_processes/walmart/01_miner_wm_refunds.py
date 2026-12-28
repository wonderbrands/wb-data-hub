"""
01_miner_wm_refunds.py
----------------------
MINER DE DEVOLUCIONES DE WALMART. Solo MySQL; no toca Odoo.

ENTRADA
  somos_reyes.wm_return_order_line   lineas RETURN_COMPLETED (API de Walmart)
  somos_reyes.wm_order_line          lineas canceladas por Walmart, y la linea de
                                     venta de cada devolucion
  somos_reyes.odoo_new_sale_order_live   SO con factura de esas canceladas
  somos_reyes.wm_payments_report     cobro de la venta y egreso de la devolucion
SALIDA
  finance.mkp_refunds_{staging|prod}, una fila por pieza, en DETECTED.

IMPORTE
  Cargo ItemPrice del JSON charges, con IVA. refund_amount de esa tabla son
  piezas, no pesos. Validado el 17-dic-2026: 556 de 556 devoluciones cuadran al
  centavo con su egreso en wm_payments_report. El IVA de Walmart no se usa: en
  ventas con cupon lo calcula sobre el precio ya descontado.

CANCELADAS
  Walmart cancelo la linea y la SO tiene factura: se revierte siempre (Jero,
  9-dic-2026). Son pocas (4 entre abril y diciembre).

PAGOS (raw_json.pagos, lo que usa 04)
  Van por LINEA de venta, no por pedido: en 129 devoluciones el pedido tenia pago
  y la linea devuelta no. La linea sale de wm_order_line por pedido, orden de
  compra y SKU (unica en 977 de 977, igual a la del descuento en 644 de 644). El
  numero de linea que trae la devolucion NO es el de la venta.
    venta_pagada   ultimo corte en que Walmart pago la linea
    egreso         descuento de toda la devolucion; egreso_fecha, su corte
    descontado     la parte del descuento que toca a esta pieza, en positivo

RELECTURA
  Corre completo en cada ejecucion (desde WM_NC_MINAR_DESDE). Una fila que ya
  salio de los estados reevaluables conserva su importe; a todas se les
  refresca raw_json.pagos, que es lo que usa 04.
"""

import sys
import json
import logging
from collections import defaultdict

from _wm_nc_common import (TBL_REFUNDS, EVENTO_DEVOLUCION, EVENTO_CANCELADA, DRY_RUN, MINAR_DESDE,
                           REEVALUABLES, leer, leer_en_lotes, resumen_por_clave)
from _wm_common import (MARKETPLACE, configurar_log, banner, notify_slack, get_db_connection,
                        a_float, a_json, ENTORNO)

configurar_log()
log = logging.getLogger(__name__)


def precio_de_cargos(charges):
    """Suma de los cargos ItemPrice, con IVA. None si la linea no lo trae."""
    cargos = json.loads(charges) if isinstance(charges, (str, bytes)) else (charges or [])
    precios = [a_float((c.get('chargeAmount') or {}).get('amount')) for c in cargos
               if c.get('chargeName') == 'ItemPrice']
    return round(sum(precios), 2) if precios else None


def leer_devoluciones(db):
    """Una fila por (devolucion, linea): la PK de la tabla incluye el status y
    el importe, asi que se toma la actualizacion mas reciente."""
    filas = {}
    for r in leer(db, """
            SELECT return_order_id, return_order_line_number, customer_order_id, purchase_order_id,
                   so_prime_line_sub_line_no, sku, upc, quantity, charges, reason_code, is_wfs_enabled,
                   return_order_date, status_time, COALESCE(updated_at, inserted_at) AS visto
            FROM somos_reyes.wm_return_order_line
            WHERE status = 'RETURN_COMPLETED' AND status_time >= %s""", (MINAR_DESDE,)):
        clave = (r['return_order_id'], r['return_order_line_number'])
        if clave not in filas or r['visto'] > filas[clave]['visto']:
            filas[clave] = r
    salida, sin_precio = [], []
    for (devolucion, linea), r in filas.items():
        precio = precio_de_cargos(r['charges'])
        if not precio or precio <= 0:
            sin_precio.append(devolucion)
            continue
        salida.append({'evento': EVENTO_DEVOLUCION, 'orden': r['customer_order_id'],
                       'devolucion': devolucion, 'linea': str(linea), 'importe': precio,
                       'fecha': r['status_time'], 'motivo': (r['reason_code'] or '')[:40],
                       'raw': {'sku': r['sku'], 'upc': r['upc'], 'cantidad': int(r['quantity'] or 1),
                               'orden_compra': r['purchase_order_id'],
                               'linea_venta': r['so_prime_line_sub_line_no'],
                               'wfs': str(r['is_wfs_enabled']).lower() == 'true',
                               'solicitada': r['return_order_date']}})
    return salida, sin_precio


def leer_canceladas(db):
    """Lineas canceladas por Walmart cuya SO tiene factura en la replica. 03
    confirma en Odoo que la factura siga viva."""
    lineas = leer(db, """
        SELECT customer_order_id, purchase_order_id, co_line_number, so_prime_line_sub_line_no, sku, upc,
               unit_price_amount, GREATEST(COALESCE(cancelled_quantity, 0), 1) AS piezas, is_wfs_enabled,
               COALESCE(status_date, updated_at, inserted_at) AS fecha
        FROM somos_reyes.wm_order_line
        WHERE status = 'Cancelled' AND order_date >= %s""", (MINAR_DESDE,))
    facturadas = {s['orden'] for s in leer_en_lotes(db, """
        SELECT channel_order_reference AS orden, invoice_ids
        FROM somos_reyes.odoo_new_sale_order_live
        WHERE channel_order_reference IN ({marcas})""", {l['customer_order_id'] for l in lineas})
        if any(c.isdigit() for c in (s['invoice_ids'] or ''))}
    return [{'evento': EVENTO_CANCELADA, 'orden': l['customer_order_id'], 'devolucion': 'CANCELADA',
             'linea': str(l['co_line_number']),
             'importe': round(a_float(l['unit_price_amount']) * int(l['piezas']), 2),
             'fecha': l['fecha'], 'motivo': 'CANCELADA_POR_WALMART',
             'raw': {'sku': l['sku'], 'upc': l['upc'], 'cantidad': int(l['piezas']),
                     'orden_compra': l['purchase_order_id'], 'linea_venta': l['so_prime_line_sub_line_no'],
                     'wfs': str(l['is_wfs_enabled']).strip().lower() in ('1', 'y', 'true')}}
            for l in lineas if l['customer_order_id'] in facturadas and a_float(l['unit_price_amount']) > 0]


def linea_de(numero):
    """'600000108726581-2-1' -> '600000108726581-2'."""
    return '-'.join(str(numero).split('-')[:2])


def lineas_de_venta(db, filas):
    """{(pedido, orden de compra, SKU): {lineas de venta}}."""
    lineas = defaultdict(set)
    for l in leer_en_lotes(db, """
            SELECT customer_order_id, purchase_order_id, sku, so_prime_line_sub_line_no
            FROM somos_reyes.wm_order_line WHERE customer_order_id IN ({marcas})""", {f['orden'] for f in filas}):
        lineas[(l['customer_order_id'], str(l['purchase_order_id']), l['sku'])].add(
            linea_de(l['so_prime_line_sub_line_no']))
    return lineas


def leer_pagos(db, filas):
    """Agrega a cada fila raw.pagos: cuando pago Walmart la linea vendida y cuanto y
    cuando desconto por la devolucion."""
    ventas, egresos = defaultdict(list), defaultdict(lambda: [0.0, None])
    desde = min(str(f['raw'].get('solicitada') or f['fecha'])[:10] for f in filas)
    for p in leer(db, """
            SELECT order_line_number, return_number, income_outcome, amount, payment_date
            FROM somos_reyes.wm_payments_report
            WHERE concept = 'Venta' AND payment_date >= %s - INTERVAL 120 DAY""", (desde,)):
        if p['income_outcome'] == 'Ingreso':
            for clave in (linea_de(p['order_line_number']), (p['order_line_number'] or '').split('-')[0]):
                ventas[clave].append(p['payment_date'])
        elif p['return_number']:
            e = egresos[p['return_number']]
            e[0], e[1] = round(e[0] + a_float(p['amount']), 2), p['payment_date']
    total = defaultdict(float)
    for f in filas:
        total[f['devolucion']] += f['importe']
    no_cuadran, lineas = set(), lineas_de_venta(db, filas)
    for f in filas:
        egreso, fecha = egresos.get(f['devolucion'], [None, None])
        # Sin linea de venta se toma el pago del pedido: 04 no debe creer que no hubo.
        suyas = lineas.get((f['orden'], str(f['raw']['orden_compra']), f['raw']['sku'])) or {f['orden']}
        f['raw']['pagos'] = {'venta_pagada': max((d for l in suyas for d in ventas[l]), default=None),
                             'egreso': egreso, 'egreso_fecha': fecha,
                             'descontado': None if egreso is None else
                             round(-egreso * f['importe'] / total[f['devolucion']], 2)}
        if egreso is not None and abs(egreso + total[f['devolucion']]) > 0.02:
            no_cuadran.add(f['devolucion'])
    return no_cuadran


def guardar(db, filas):
    """event_key (marketplace, orden, evento, devolucion, linea) hace el insert
    idempotente. rowcount: 1 = nueva, 2 = cambio, 0 = igual."""
    cur = db.cursor()
    cuenta = {'nuevas': 0, 'refrescadas': 0, 'sin cambios': 0}
    for f in filas:
        for campo in ('orden', 'devolucion', 'linea'):
            if len(str(f[campo])) > 30:
                raise Exception(f"{campo} no cabe en la tabla: {f[campo]}")
        cur.execute(f"""
            INSERT INTO {TBL_REFUNDS}
                (marketplace, mkp_order_id, ml_claim_id, mp_refund_id, source_event,
                 ml_transaction_type, refund_amount, ml_money_taken_date, raw_json, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'DETECTED')
            ON DUPLICATE KEY UPDATE
                refund_amount = IF(status IN {REEVALUABLES}, VALUES(refund_amount), refund_amount),
                raw_json = JSON_SET(raw_json, '$.pagos', JSON_EXTRACT(VALUES(raw_json), '$.pagos'))
        """, (MARKETPLACE, f['orden'], f['devolucion'], f['linea'], f['evento'], f['motivo'],
              f['importe'], f['fecha'], a_json(f['raw'])))
        cuenta[{1: 'nuevas', 2: 'refrescadas'}.get(cur.rowcount, 'sin cambios')] += 1
    db.commit()
    cur.close()
    return cuenta


def run():
    db = get_db_connection()
    devoluciones, sin_precio = leer_devoluciones(db)
    canceladas = leer_canceladas(db)
    filas = devoluciones + canceladas
    if not filas:
        raise Exception(f"Sin devoluciones desde {MINAR_DESDE}: revisar la carga de wm_return_order_line.")
    no_cuadran = leer_pagos(db, filas)

    por_mes = {}
    for f in filas:
        acc = por_mes.setdefault((f['evento'], str(f['fecha'])[:7]), [0, 0.0])
        acc[0] += 1
        acc[1] += f['importe']
    resumen_por_clave(log, f"DEVOLUCIONES desde {MINAR_DESDE} (por mes en que se completaron)", por_mes)
    log.info(f"  con egreso en el reporte de pagos: "
             f"{sum(f['raw']['pagos']['egreso'] is not None for f in filas)} de {len(filas)}")
    if sin_precio:
        log.warning(f"{len(sin_precio)} linea(s) sin cargo ItemPrice, no se registran: {sin_precio[:10]}")
    if no_cuadran:
        log.warning(f"{len(no_cuadran)} devolucion(es) no cuadran con su egreso: {sorted(no_cuadran)[:10]}")
    if DRY_RUN:
        log.info('DRY_RUN: no se escribe.')
    else:
        log.info(f"{TBL_REFUNDS}: {guardar(db, filas)}")
    db.close()
    if (sin_precio or no_cuadran) and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: Devoluciones Walmart: {len(sin_precio)} sin importe y "
                     f"{len(no_cuadran)} que no cuadran con su egreso.")


if __name__ == '__main__':
    banner('MINER DE DEVOLUCIONES -- WALMART')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el miner de devoluciones: {e}')
        sys.exit(1)
