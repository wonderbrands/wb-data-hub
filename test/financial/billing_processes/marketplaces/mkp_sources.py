"""
mkp_sources.py
--------------
Lo unico que cambia entre marketplaces: de donde sale la venta, cuanto es y
si ya se puede facturar. Todo lo demas (Odoo, blindajes, estados) es comun y
vive en 01_mkp_billing.py.

Patron de ml_stores.py: un marketplace nuevo es una entrada en FUENTES mas su
funcion de lectura, nunca un script copiado.

Cada funcion de lectura recibe un cursor (dictionary=True) de MySQL y la
ventana [desde, hasta) o una lista de ordenes, y devuelve {order_id: orden}:

    order_id           str
    fecha              datetime de la venta en hora de CDMX (Finanzas, 7-dic:
                       TikTok create_time - 3 h; Coppel created_date). Los 3 dias
                       de gracia y el mes de la venta se miden con esta fecha,
                       nunca con la de la SO.
    estado_mkp         estado del marketplace (informativo)
    cobrada            el marketplace cobro la venta
    muestra            venta de $0 o pedido de muestra (no se factura)
    reembolso_decidido reembolso del 100% decidido (no necesariamente pagado)
    producto           lo que pago el cliente por el producto, con IVA
    envio              envio que pago el cliente, con IVA (0 si no hay)
    cupon              promocion pagada por la plataforma (no va en el CFDI)
    referencia         producto + envio: el total exacto de la factura
    so_mkp             SO que trae el marketplace pre-cruzada
    detalle            dict que se guarda en raw_json

Reglas: Playbook Soporte de Ventas v2.6 (seccion 4) y respuesta de Finanzas
del 7-dic-2026.
"""
from datetime import timedelta


def _num(v):
    if v is None or v == '':
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _suma(filas, campo):
    return round(sum(_num(f[campo]) for f in filas), 2)


def _leer(cur, tabla, campo_fecha, desde, hasta, order_ids):
    sql = f"SELECT * FROM somos_reyes.{tabla} WHERE "
    if order_ids:
        filas = []
        ids = list(order_ids)
        for i in range(0, len(ids), 1000):
            ch = ids[i:i + 1000]
            cur.execute(sql + f"order_id IN ({','.join(['%s'] * len(ch))})", tuple(ch))
            filas += cur.fetchall()
        return filas
    cur.execute(sql + f"{campo_fecha} >= %s AND {campo_fecha} < %s", (desde, hasta))
    return cur.fetchall()


# =============================================================================
# TIKTOK
# =============================================================================
# Una fila por linea de orden; la devolucion viene en la misma fila. La tabla
# mezcla las 7 tiendas de TikTok (seller_name); todas son de Team_TikTok.
#
# Cobrada: cualquier estado salvo UNPAID y CANCELLED.
#
# Producto (lo que pago el cliente, = la SO; 99.6% cuadra al peso en oct-nov):
#   orden de una linea sin devolucion y con liquidacion:
#       revenue_amount_transaction - platform_discount
#   resto: suma de sale_price
#
# Envio (Finanzas punto 4: va en el CFDI con C-ENVIO): tiktok_orders.shipping_fee,
# lo que pago el cliente despues de los descuentos de envio. Se toma de la orden
# y no de customer_paid_shipping_fee_transaction porque la liquidacion llega ~8
# dias despues de la venta, cuando la factura ya salio. Las dos coinciden en
# 8,625 de 8,631 ordenes de oct-nov; en las 6 que no, la liquidacion trae una
# parte del envio (ej. 16 de 32) y la orden el total.
#
# Cupon (platform_discount): NO va en el CFDI. Se registra al aplicar el cobro
# (Dr 102.03.010 / Cr 403.01.004 / Cr 208.01.001), como en Amazon.
#
# Reembolso decidido: lineas con devolucion completada o aprobada
# (RETURN_OR_REFUND_REQUEST_COMPLETE / _SUCCESS) por el 100% del producto. Una
# solicitud pendiente o rechazada (REFUND_OR_RETURN_REQUEST_REJECT) no cuenta.
# =============================================================================
RETURN_DECIDIDO = ('RETURN_OR_REFUND_REQUEST_COMPLETE', 'RETURN_OR_REFUND_REQUEST_SUCCESS')


def leer_tiktok(cur, desde, hasta, order_ids=None):
    por_orden = {}
    for f in _leer(cur, 'tiktok_financial_transactions_master', 'create_time', desde, hasta, order_ids):
        por_orden.setdefault(str(f['order_id']), []).append(f)

    # Envio y marca de muestra desde la orden (tiktok_orders.id es varchar).
    ordenes_api = {}
    ids = list(por_orden)
    for i in range(0, len(ids), 1000):
        ch = ids[i:i + 1000]
        cur.execute(f"SELECT id, shipping_fee, is_sample_order FROM somos_reyes.tiktok_orders "
                    f"WHERE id IN ({','.join(['%s'] * len(ch))})", tuple(ch))
        for o in cur.fetchall():
            ordenes_api[str(o['id'])] = o

    ordenes = {}
    for oid, filas in por_orden.items():
        estado = filas[0]['order_status']
        con_dev = any(f['return_type'] for f in filas)
        cupon = _suma(filas, 'platform_discount')
        revenue = _num(filas[0]['revenue_amount_transaction'])
        if len(filas) == 1 and not con_dev and revenue:
            producto, fuente = round(revenue - cupon, 2), 'revenue-promo'
        else:
            producto, fuente = _suma(filas, 'sale_price'), 'sale_price'
        api = ordenes_api.get(oid) or {}
        envio = round(_num(api.get('shipping_fee')), 2)
        envio_liq = None
        if any(f['statement_id'] for f in filas):
            envio_liq = round(max(_num(f['customer_paid_shipping_fee_transaction']) for f in filas)
                              - max(_num(f['refunded_customer_shipping_fee_transaction']) for f in filas), 2)
        reembolso = round(sum(_num(f['refund_subtotal']) for f in filas
                              if f['return_status'] in RETURN_DECIDIDO), 2)
        ordenes[oid] = {
            'order_id': oid,
            'fecha': filas[0]['create_time'] - timedelta(hours=3),
            'estado_mkp': estado,
            'cobrada': estado not in ('UNPAID', 'CANCELLED'),
            'muestra': bool(api.get('is_sample_order')) or (producto == 0 and cupon == 0),
            'reembolso_decidido': producto > 0 and reembolso >= producto - 1.0,
            'producto': producto,
            'envio': envio,
            'cupon': cupon,
            'referencia': round(producto + envio, 2),
            'so_mkp': sorted({f['so'] for f in filas if f['so']}),
            'detalle': {
                'tienda': filas[0]['seller_name'],
                'fuente_producto': fuente, 'lineas': len(filas),
                'envio_liquidacion': envio_liq,
                'reembolso_decidido_monto': reembolso,
                'devoluciones': ','.join(sorted({f"{f['return_type']}:{f['return_status']}"
                                                  for f in filas if f['return_type']})),
                'statement_id': ','.join(sorted({str(f['statement_id']) for f in filas if f['statement_id']})),
                'create_time_tiktok': str(filas[0]['create_time']),
            },
        }
    return ordenes


# =============================================================================
# COPPEL
# =============================================================================
# Una fila por linea. Cobrada = debited_date con valor; CANCELED y
# WAITING_DEBIT_PAYMENT no se facturan (Finanzas punto 2).
# Total = suma de total_price de las lineas cobradas: Coppel vende con IVA
# incluido y la factura tiene que dar EXACTAMENTE eso (Finanzas punto 1).
# NO se usa total_tax: es el 16% del precio CON IVA y no cuadra.
# Todo es producto: Coppel no tiene envio ni cupones (Playbook 4).
#
# Reembolso decidido (Finanzas punto 2): todas las lineas cobradas con
# REFUNDED o WAITING_REFUND_PAYMENT, por el 100% de la linea (importe o
# piezas). WAITING es reembolso aprobado pendiente de pago.
# =============================================================================
def leer_coppel(cur, desde, hasta, order_ids=None):
    por_orden = {}
    for f in _leer(cur, 'coppel_financial_transactions_master', 'created_date', desde, hasta, order_ids):
        por_orden.setdefault(f['order_id'], []).append(f)

    ordenes = {}
    for oid, filas in por_orden.items():
        cobradas = [f for f in filas if f['debited_date']]
        base = cobradas or filas
        total = _suma(base, 'total_price')
        decididas = [f for f in cobradas
                     if (f['order_line_state'] == 'REFUNDED'
                         or f['refund_state'] in ('REFUNDED', 'WAITING_REFUND_PAYMENT'))
                     and (_num(f['refund_amount']) >= _num(f['total_price']) - 1.0
                          or _num(f['refund_quantity']) >= _num(f['quantity']))]
        ordenes[oid] = {
            'order_id': oid,
            'fecha': filas[0]['created_date'],
            'estado_mkp': '/'.join(sorted({f"{f['order_line_state']}"
                                           f"{'+' + f['refund_state'] if f['refund_state'] else ''}"
                                           for f in filas})),
            'cobrada': bool(cobradas),
            'muestra': total == 0,
            'reembolso_decidido': bool(cobradas) and len(decididas) == len(cobradas),
            'producto': total,
            'envio': 0.0,
            'cupon': 0.0,
            'referencia': total,
            'so_mkp': sorted({f['so'] for f in filas if f['so']}),
            'detalle': {
                'base_sin_iva': round(total / 1.16, 2),
                'lineas': len(filas),
                'reembolso': _suma(filas, 'refund_amount'),
                'debited_date': str(min(f['debited_date'] for f in cobradas)) if cobradas else '',
                'shipped_date': str(min((f['shipped_date'] for f in filas if f['shipped_date']),
                                        default='') or ''),
                'order_line_ids': [f['order_line_id'] for f in filas],
                'actualizado_fuente': str(max(f['updated_at'] for f in filas)),
            },
        }
    return ordenes


# =============================================================================
# CATALOGO
# =============================================================================
# grace_days: dias desde la venta (fecha del marketplace) antes de facturar sin
# salida de almacen. Con salida en Odoo se factura sin esperar.
# frescura: tabla y columna para el control de integridad de la fuente.
FUENTES = {
    'TIKTOK': {
        'marketplace': 'TIKTOK',
        'equipo': 'Team_TikTok',
        'cxc': '105.01.011',
        'leer': leer_tiktok,
        'grace_days': 3,
        'etiqueta': 'TikTok Shop',
        'frescura': ('tiktok_financial_transactions_master', 'update_time'),
    },
    'COPPEL': {
        'marketplace': 'COPPEL',
        'equipo': 'Team_Coppel',
        'cxc': '105.01.009',
        'leer': leer_coppel,
        'grace_days': 3,
        'etiqueta': 'Coppel',
        'frescura': ('coppel_financial_transactions_master', 'updated_at'),
    },
}
