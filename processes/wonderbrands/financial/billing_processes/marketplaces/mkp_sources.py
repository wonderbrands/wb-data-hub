"""
mkp_sources.py
--------------
Lo unico que cambia entre fuentes: de donde sale la venta, cuanto es y si ya
se puede facturar. Todo lo demas (Odoo, blindajes, estados) es comun y vive en
01_mkp_billing.py. Patron de ml_stores.py: una fuente nueva es una entrada en
FUENTES mas su funcion de lectura, nunca un script copiado.

Cada funcion de lectura recibe un cursor (dictionary=True) de MySQL y la
ventana [desde, hasta) o una lista de ordenes, y devuelve {order_id: orden}:

    order_id           str
    fecha              venta en hora de CDMX (TikTok create_time - 3 h; Coppel
                       created_date). Gracia y mes se miden con esta fecha.
    estado_mkp         estado del marketplace (de las tablas crudas, las mas frescas)
    cobrada            el marketplace cobro la venta
    enviada            el marketplace ya la marca enviada (para la SO cancelada)
    muestra            importe $0 o pedido de muestra (no se factura en esta fuente)
    reembolso_decidido reembolso del 100% decidido (no necesariamente pagado)
    producto, envio, cupon, referencia (= producto + envio, total exacto)
    lectura_estado     cuando se leyo el estado (carga de la tabla cruda, CDMX)
    sin_fuente         la tabla financiera ya no trae la orden
    precio_simbolico   factura a $0.01 por pieza (fuente MUESTRAS)
    seller_name        tienda (TikTok) para la consulta en vivo
    so_mkp, detalle

ESTADO FRESCO (Finanzas, 9-dic, punto 1): las tablas _master se cargan una vez
al dia y quedaron un dia atras del cancelado de INV/2026/305004 y del
reembolso de 305009. El estado sale ahora de las tablas crudas, que se cargan
cada madrugada (~01:50 CDMX): TikTok tiktok_orders + tiktok_returns; Coppel
coppel_order_line + coppel_refunds. Las _master solo dan los importes.

Reglas: Playbook Soporte de Ventas v2.6 y respuestas de Finanzas del 7 y 9-dic.
"""
from datetime import datetime, timedelta, timezone


def _num(v):
    if v is None or v == '':
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _suma(filas, campo):
    return round(sum(_num(f[campo]) for f in filas), 2)


def _ahora_cdmx():
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=6)


def lectura_tabla(cur, tabla):
    """Cuando se cargo por ultima vez la tabla, en hora de CDMX. Se mide como
    antiguedad contra el reloj del servidor para no depender de su zona.
    MySQL 8 guarda UPDATE_TIME hasta 24 h en cache: se apaga en la sesion, si no
    la carga de la madrugada se veria como la de ayer."""
    cur.execute("SET SESSION information_schema_stats_expiry = 0")
    cur.execute("SELECT TIMESTAMPDIFF(SECOND, UPDATE_TIME, NOW()) AS s FROM information_schema.tables "
                "WHERE table_schema = 'somos_reyes' AND table_name = %s", (tabla,))
    fila = cur.fetchone()
    segundos = fila['s'] if fila else None
    if segundos is None:
        # UPDATE_TIME se pierde al reiniciar MySQL: se usa la columna de carga.
        cur.execute(f"SELECT TIMESTAMPDIFF(SECOND, MAX(updated_at), NOW()) AS s FROM somos_reyes.{tabla}")
        fila = cur.fetchone()
        segundos = fila['s'] if fila else None
    if segundos is None:
        return None
    return _ahora_cdmx() - timedelta(seconds=int(segundos))


def lectura_por_tienda(cur):
    """{tienda: ultima carga} de tiktok_orders. Cada tienda se carga con su propio
    token: una puede quedarse atras aunque la tabla se vea al dia."""
    cur.execute("SELECT seller_name, TIMESTAMPDIFF(SECOND, MAX(updated_at), NOW()) AS s "
                "FROM somos_reyes.tiktok_orders GROUP BY seller_name")
    return {f['seller_name']: _ahora_cdmx() - timedelta(seconds=int(f['s']))
            for f in cur.fetchall() if f['s'] is not None}


def _en_lotes(cur, sql, ids):
    filas, ids = [], list(ids)
    for i in range(0, len(ids), 1000):
        ch = ids[i:i + 1000]
        cur.execute(sql.format(','.join(['%s'] * len(ch))), tuple(ch))
        filas += cur.fetchall()
    return filas


def _leer(cur, tabla, campo_fecha, desde, hasta, order_ids):
    if order_ids:
        return _en_lotes(cur, f"SELECT * FROM somos_reyes.{tabla} WHERE order_id IN ({{}})", order_ids)
    cur.execute(f"SELECT * FROM somos_reyes.{tabla} WHERE {campo_fecha} >= %s AND {campo_fecha} < %s",
                (desde, hasta))
    return cur.fetchall()


def _sin_fuente(oid, fecha, estado, cobrada, enviada, seller, lectura):
    """Orden que la tabla financiera ya no trae: no se factura (FUERA_DE_FUENTE
    o NO_VENTA si la tabla cruda la da por cancelada)."""
    return {'order_id': oid, 'fecha': fecha, 'estado_mkp': estado, 'cobrada': cobrada,
            'enviada': enviada, 'muestra': False, 'reembolso_decidido': False,
            'producto': 0.0, 'envio': 0.0, 'cupon': 0.0, 'referencia': 0.0,
            'lectura_estado': lectura, 'sin_fuente': True, 'precio_simbolico': False,
            'seller_name': seller, 'so_mkp': [], 'detalle': {}}


# =============================================================================
# TIKTOK
# =============================================================================
# Importes (tabla financiera): producto = revenue_amount_transaction -
# platform_discount en orden de una linea sin devolucion y con liquidacion; si
# no, suma de sale_price. Envio = tiktok_orders.shipping_fee (sin handling_fee:
# ese cargo lo paga el cliente a TikTok y no se nos liquida). El cupon
# (platform_discount) no va en el CFDI: se registra al aplicar el cobro.
# Estado: tiktok_orders.status. Reembolso: devoluciones completadas o aprobadas
# en la tabla financiera o en tiktok_returns; una rechazada no cuenta.
# =============================================================================
RETURN_DECIDIDO = ('RETURN_OR_REFUND_REQUEST_COMPLETE', 'RETURN_OR_REFUND_REQUEST_SUCCESS')
TIKTOK_NO_COBRADA = ('UNPAID', 'CANCELLED')
TIKTOK_ENVIADA = ('IN_TRANSIT', 'DELIVERED', 'COMPLETED')


def leer_tiktok(cur, desde, hasta, order_ids=None):
    por_orden = {}
    for f in _leer(cur, 'tiktok_financial_transactions_master', 'create_time', desde, hasta, order_ids):
        por_orden.setdefault(str(f['order_id']), []).append(f)
    ids = set(por_orden) | {str(o) for o in (order_ids or [])}

    api = {str(o['id']): o for o in _en_lotes(
        cur, "SELECT id, status, cancel_time, create_time, seller_name, shipping_fee, is_sample_order "
             "FROM somos_reyes.tiktok_orders WHERE id IN ({})", ids)}
    devs = {}
    for r in _en_lotes(cur, "SELECT order_id, return_status, refund_subtotal FROM somos_reyes.tiktok_returns "
                            "WHERE order_id IN ({})", ids):
        if r['return_status'] in RETURN_DECIDIDO:
            devs[str(r['order_id'])] = devs.get(str(r['order_id']), 0.0) + _num(r['refund_subtotal'])
    lecturas = [lectura_tabla(cur, 'tiktok_orders'), lectura_tabla(cur, 'tiktok_returns')]
    lectura = min(l for l in lecturas if l) if any(lecturas) else None

    por_tienda = lectura_por_tienda(cur)

    ordenes = {}
    for oid in ids:
        filas, o = por_orden.get(oid), api.get(oid) or {}
        tienda = o.get('seller_name') or (filas[0]['seller_name'] if filas else None)
        # Sin carga conocida de la tienda no hay lectura: la orden espera.
        leida = min(lectura, por_tienda[tienda]) if lectura and tienda in por_tienda else None
        estado = o.get('status') or (filas[0]['order_status'] if filas else None)
        if not filas:
            if o:
                fecha = o['create_time'] - timedelta(hours=6) if isinstance(o['create_time'], datetime) else None
                ordenes[oid] = _sin_fuente(oid, fecha, estado, estado not in TIKTOK_NO_COBRADA,
                                           estado in TIKTOK_ENVIADA, o.get('seller_name'), leida)
            continue
        con_dev = oid in devs or any(f['return_type'] for f in filas)
        cupon = _suma(filas, 'platform_discount')
        revenue = _num(filas[0]['revenue_amount_transaction'])
        if len(filas) == 1 and not con_dev and revenue:
            producto, fuente = round(revenue - cupon, 2), 'revenue-promo'
        else:
            producto, fuente = _suma(filas, 'sale_price'), 'sale_price'
        envio = round(_num(o.get('shipping_fee')), 2)
        reembolso = max(round(sum(_num(f['refund_subtotal']) for f in filas
                                  if f['return_status'] in RETURN_DECIDIDO), 2),
                        round(devs.get(oid, 0.0), 2))
        ordenes[oid] = {
            'order_id': oid,
            'fecha': filas[0]['create_time'] - timedelta(hours=3),
            'estado_mkp': estado,
            'cobrada': estado not in TIKTOK_NO_COBRADA,
            'enviada': estado in TIKTOK_ENVIADA,
            'muestra': bool(o.get('is_sample_order')) or (producto == 0 and cupon == 0),
            'reembolso_decidido': producto > 0 and reembolso >= producto - 1.0,
            'producto': producto, 'envio': envio, 'cupon': cupon,
            'referencia': round(producto + envio, 2),
            # Sin fila en tiktok_orders no se conoce el envio que pago el cliente.
            'lectura_estado': leida, 'sin_fuente': not o, 'precio_simbolico': False,
            'seller_name': filas[0]['seller_name'],
            'so_mkp': sorted({f['so'] for f in filas if f['so']}),
            'detalle': {
                'tienda': filas[0]['seller_name'], 'fuente_producto': fuente, 'lineas': len(filas),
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
# Importes (tabla financiera): suma de total_price de las lineas cobradas; la
# factura da exactamente eso (Coppel vende con IVA incluido). No se usa
# total_tax. Todo es producto: sin envio ni cupones.
# Estado: coppel_order_line (order_line_state, debited_date) + coppel_refunds.
# Cobrada = debited_date con valor y linea no cancelada ni rechazada.
# Reembolso decidido: todas las lineas cobradas con REFUNDED o
# WAITING_REFUND_PAYMENT por el 100% (importe o piezas).
# =============================================================================
COPPEL_DECIDIDO = ('REFUNDED', 'WAITING_REFUND_PAYMENT')
COPPEL_NO_COBRADA = ('CANCELED', 'REFUSED')
COPPEL_ENVIADA = ('SHIPPED', 'RECEIVED', 'CLOSED')


def leer_coppel(cur, desde, hasta, order_ids=None):
    por_orden = {}
    for f in _leer(cur, 'coppel_financial_transactions_master', 'created_date', desde, hasta, order_ids):
        por_orden.setdefault(f['order_id'], []).append(f)
    ids = set(por_orden) | set(order_ids or [])

    crudas = {r['order_line_id']: r for r in _en_lotes(
        cur, "SELECT order_id, order_line_id, order_line_state, debited_date, shipped_date, total_price, "
             "created_date FROM somos_reyes.coppel_order_line WHERE order_id IN ({})", ids)}
    reemb = {}
    for r in _en_lotes(cur, "SELECT order_line_id, state, amount, quantity FROM somos_reyes.coppel_refunds "
                            "WHERE order_id IN ({})", ids):
        if r['state'] in COPPEL_DECIDIDO:
            a = reemb.setdefault(r['order_line_id'], [0.0, 0.0])
            a[0] += _num(r['amount'])
            a[1] += _num(r['quantity'])
    lecturas = [lectura_tabla(cur, 'coppel_order_line'), lectura_tabla(cur, 'coppel_refunds')]
    lectura = min(l for l in lecturas if l) if any(lecturas) else None

    ordenes = {}
    for oid in ids:
        filas = por_orden.get(oid)
        if not filas:
            lineas = [r for r in crudas.values() if r['order_id'] == oid]
            if lineas:
                estados = {l['order_line_state'] for l in lineas}
                ordenes[oid] = _sin_fuente(oid, lineas[0]['created_date'], '/'.join(sorted(estados)),
                                           any(l['debited_date'] and l['order_line_state'] not in COPPEL_NO_COBRADA
                                               for l in lineas),
                                           bool(estados & set(COPPEL_ENVIADA)), None, lectura)
            continue
        lineas = []
        for f in filas:
            c = crudas.get(f['order_line_id']) or {}
            estado = c.get('order_line_state') or f['order_line_state']
            r = reemb.get(f['order_line_id'], [0.0, 0.0])
            lineas.append({
                'estado': estado, 'refund_state': f['refund_state'],
                'cobrada': bool(c.get('debited_date') or f['debited_date']) and estado not in COPPEL_NO_COBRADA,
                'enviada': estado in COPPEL_ENVIADA or bool(c.get('shipped_date') or f['shipped_date']),
                'total': _num(f['total_price']),
                'decidida': (estado == 'REFUNDED' or f['refund_state'] in COPPEL_DECIDIDO or r[0] > 0)
                            and (max(r[0], _num(f['refund_amount'])) >= _num(f['total_price']) - 1.0
                                 or max(r[1], _num(f['refund_quantity'])) >= _num(f['quantity'])),
            })
        cobradas = [l for l in lineas if l['cobrada']]
        total = round(sum(l['total'] for l in (cobradas or lineas)), 2)
        ordenes[oid] = {
            'order_id': oid,
            'fecha': filas[0]['created_date'],
            'estado_mkp': '/'.join(sorted({l['estado'] + (f"+{l['refund_state']}" if l['refund_state'] else '')
                                           for l in lineas})),
            'cobrada': bool(cobradas),
            'enviada': any(l['enviada'] for l in lineas),
            'muestra': total == 0,
            'reembolso_decidido': bool(cobradas) and all(l['decidida'] for l in cobradas),
            'producto': total, 'envio': 0.0, 'cupon': 0.0, 'referencia': total,
            'lectura_estado': lectura, 'sin_fuente': False, 'precio_simbolico': False,
            'seller_name': None,
            'so_mkp': sorted({f['so'] for f in filas if f['so']}),
            'detalle': {
                'base_sin_iva': round(total / 1.16, 2), 'lineas': len(filas),
                'reembolso': _suma(filas, 'refund_amount'),
                'debited_date': str(min(f['debited_date'] for f in filas if f['debited_date']))
                                if any(f['debited_date'] for f in filas) else '',
                'order_line_ids': [f['order_line_id'] for f in filas],
            },
        }
    return ordenes


# =============================================================================
# MUESTRAS ($0 con salida): factura a $0.01 por pieza
# =============================================================================
# Finanzas, 9-dic, punto 5: las SO de Team_TikTok y de Team_Muestras con
# importe cero y salida hecha se facturan a $0.01, una factura por operacion.
# Las demas SO de $0 siguen sin factura. La fuente es la SO (no hay venta del
# marketplace que leer): odoo_new_sale_order_live, y el loader vuelve a leer la
# SO en Odoo antes de facturar. El centavo va a la CxC de TikTok si la SO es de
# TikTok Shop; si no tiene canal, a la 105.01.001 (la que les pone hoy el 1a1).
# =============================================================================
EQUIPOS_MUESTRAS = ('Team_TikTok', 'Team_Muestras')


def leer_muestras(cur, desde, hasta, order_ids=None):
    sql = ("SELECT name, state, team_name, channel, amount_total, effective_date, date_order, "
           "channel_order_reference, invoice_status FROM somos_reyes.odoo_new_sale_order_live "
           f"WHERE team_name IN ({','.join(['%s'] * len(EQUIPOS_MUESTRAS))}) AND state IN ('sale', 'done') AND ")
    # Pedida por su SO, tambien vale la que ya trae el $0.01 (SO10232506, Finanzas 31-dic).
    sql += "amount_total < 0.05 AND " if order_ids else "amount_total = 0 AND "
    if order_ids:
        filas = []
        ids = list(order_ids)
        for i in range(0, len(ids), 1000):
            ch = ids[i:i + 1000]
            cur.execute(sql + f"name IN ({','.join(['%s'] * len(ch))})", EQUIPOS_MUESTRAS + tuple(ch))
            filas += cur.fetchall()
    else:
        cur.execute(sql + "date_order >= %s AND date_order < %s", EQUIPOS_MUESTRAS + (desde, hasta))
        filas = cur.fetchall()
    # Una venta de TikTok con la SO en $0 no es muestra, la haya pagado el cliente o
    # un cupon del 100%. La reporta MKP=TIKTOK como TOTAL_DIFF; aqui no va a $0.01.
    refs = {str(s['channel_order_reference']) for s in filas if s['channel_order_reference']}
    cobradas = {str(o['id']) for o in _en_lotes(
        cur, "SELECT id FROM somos_reyes.tiktok_orders WHERE (sub_total > 0 OR "
             "(platform_discount > 0 AND COALESCE(is_sample_order, 0) = 0)) AND id IN ({})", refs)}
    filas = [s for s in filas if str(s['channel_order_reference']) not in cobradas]
    ahora = _ahora_cdmx()
    ordenes = {}
    for s in filas:
        fecha = datetime.strptime(str(s['date_order'])[:19], '%Y-%m-%d %H:%M:%S') - timedelta(hours=6)
        ordenes[s['name']] = {
            'order_id': s['name'], 'fecha': fecha,
            'estado_mkp': f"{s['team_name']} / {s['channel'] or 'sin canal'}",
            'cobrada': True, 'enviada': bool(s['effective_date']), 'muestra': False,
            'reembolso_decidido': False, 'producto': 0.0, 'envio': 0.0, 'cupon': 0.0,
            'referencia': 0.0, 'lectura_estado': ahora, 'sin_fuente': False, 'precio_simbolico': True,
            'seller_name': None, 'so_mkp': [s['name']],
            'detalle': {'canal': s['channel'] or '', 'equipo': s['team_name'],
                        'orden_marketplace': s['channel_order_reference'] or ''},
        }
    return ordenes


# =============================================================================
# CATALOGO
# =============================================================================
# equipos: equipos de venta de Odoo que puede tener la SO.
# cxc / cxc_sin_canal: cuenta por cobrar (MUESTRAS: la de TikTok si la SO es de
#   TikTok Shop; si no, la 105.01.001).
# grace_days: dias desde la venta antes de facturar sin salida de almacen.
# equipos_aviso: equipos cuyas SO por facturar se avisan si la fuente no las trae.
# frescura: tabla y columna del control de integridad (None = sin control).
FUENTES = {
    'TIKTOK': {
        'marketplace': 'TIKTOK', 'equipos': ('Team_TikTok',), 'cxc': '105.01.011',
        'leer': leer_tiktok, 'grace_days': 3, 'etiqueta': 'TikTok Shop',
        'equipos_aviso': ('Team_TikTok',),
        'frescura': ('tiktok_financial_transactions_master', 'update_time'),
    },
    'COPPEL': {
        'marketplace': 'COPPEL', 'equipos': ('Team_Coppel',), 'cxc': '105.01.009',
        'leer': leer_coppel, 'grace_days': 3, 'etiqueta': 'Coppel',
        'equipos_aviso': ('Team_Coppel',),
        'frescura': ('coppel_financial_transactions_master', 'updated_at'),
    },
    'MUESTRAS': {
        'marketplace': 'MUESTRAS', 'equipos': EQUIPOS_MUESTRAS, 'cxc': '105.01.011',
        'cxc_sin_canal': '105.01.001', 'leer': leer_muestras, 'grace_days': 0,
        'etiqueta': 'Muestras $0.01', 'equipos_aviso': ('Team_Muestras',), 'frescura': None,
    },
}
