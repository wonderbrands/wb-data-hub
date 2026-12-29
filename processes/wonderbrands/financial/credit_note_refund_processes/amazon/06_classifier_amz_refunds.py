"""
06_classifier_amz_refunds.py
----------------------------
CLASIFICADOR DE DEVOLUCIONES AMAZON (fase 3 de notas de credito)

Toma las devoluciones que dejo 04_miner_amz_refunds.py y decide, para cada
una, su tipo (A/B/C), su canal (B2B/B2C) y si ya se puede emitir la nota de
credito. No toca Odoo: solo MySQL. La NC la crea 07, que revalida todo en
Odoo antes de crear.

ENTRADA
  finance.mkp_refunds_{staging|prod}       filas en DETECTED, NO_INVOICE, NO_SO,
                                           WAITING_B2B_CFDI u ON_HOLD (se reevaluan)
  somos_reyes.odoo_new_sale_order_live     SO de la orden (Odoo 15 y 18)
  odoo18.live_psql_sale_order / _stock_picking(_type)   salidas y retornos
  finance.mkp_billing_*                    estado de facturacion de la orden
  finance.mkp_payments_*                   cobros de la orden y su AUTOPROMO
  somos_reyes.amz_b2b_invoices             CFDI de Amazon Business (I y E)
  somos_reyes.amz_financial_transactions_master + amz_transaction_items
                                           importe de la pieza vendida

SALIDA (por fila)
  refund_type, refund_scope, has_out_validated, has_physical_return,
  classification_reason, original_amount, odoo_so_name, cfdi_uuid (egreso de
  Amazon en B2B), cfdi_uuid_related, raw_json.clasificacion y status:

  CLASSIFIED        lista para 07
  DETECTED          sigue pendiente: la venta de la pieza aun no esta liberada
                    en Amazon y no se puede comparar el importe. Se reevalua.
  El resto es el BACKLOG; classification_reason empieza con la causa:
  NO_SO             SIN_SO: la orden no tiene SO en Odoo (Yuju). Se reevalua.
  NO_INVOICE        SIN_FACTURA: primero la factura, despues la NC. Se reevalua.
  WAITING_B2B_CFDI  ESPERA_NCAB: venta con CFDI de Amazon; falta su egreso.
                    Se reevalua.
  ON_HOLD           retenida por regla de Finanzas. Se reevalua.
                    EN_ESPERA_MOTIVO: contracargo, reclamo A-to-Z o
                    DisbursementOnlyRefund, hasta confirmar el motivo.
                    PROMO_AMAZON_EN_ESPERA: la orden tiene promocion pagada
                    por Amazon y 03 aun no registra su AUTOPROMO (ver
                    PROMOCION DE AMAZON).
                    FACTURA_NO_ES_DE_AMAZON: orden Business cuya factura en
                    Odoo es la nuestra a publico general (ver CANAL).
  MANUAL_REVIEW     no se emite sola. Para reintentar: regresarla a DETECTED.
                    DIFERENCIA_SIN_EXPLICACION.

REGLAS A/B/C  (flujo de devoluciones v4 de Finanzas, borrador del 11-nov-2026)
  Se compara el PRODUCTO reembolsado contra el PRODUCTO de la pieza vendida;
  el envio no cuenta (RBON/2026/00081 del primer lote: 1 unidad de 1,350.44
  quedo como C por compararla contra 1,409.44, que incluia 59 de envio).
  A  la SO no tiene salida de almacen hecha (Odoo 18: OUT en 'done';
     SO de Odoo 15: sin fecha efectiva).
  B  hay salida y el reembolso equivale a unidades enteras de la pieza
     (tolerancia 1 %). Tambien el reembolso de solo envio: va a 402.01.001
     y sin costo, porque sin producto no hay nada que recuperar.
  C  cualquier otro caso con salida, y DisbursementOnlyRefund.
  FBA si registra salida en Odoo (FBA/OUT) pero no el retorno:
  has_physical_return queda en 0 (Finanzas revisa como se registran).

PROMOCION DE AMAZON  (correos de Jero, 26-oct, 13-nov y 24-dic-2026)
  Amazon reembolsa el precio de lista, incluida la promocion que habia pagado;
  la factura va por lo que pago el cliente. El reembolso se parte en la
  proporcion de la venta: la NC lleva la parte del cliente y la parte de Amazon
  revierte el AUTOPROMO (403.01.002 + 208.01.001), que registra 08. Solo si 03
  ya asento el AUTOPROMO y los cobros cuadran (liberado = cliente + promocion).
  Si el reembolso es justo lo que pago el cliente, Amazon no recupero su
  promocion: la NC es por todo y no se revierte el AUTOPROMO.
  La proporcion es de toda la orden. Si la promocion era de otro SKU, 07 la
  corrige con el importe de la pieza en la factura.

FACTURA FUERA DE LA TABLA  (correo de Jero, 24-dic-2026)
  Sin factura nuestra en la tabla de facturacion (refactura del portal o
  factura anterior al flujo) la fila pasa a 07, que busca la factura de la SO
  en Odoo: con factura emite la NC, sin factura la regresa a NO_INVOICE y si
  Finanzas ya emitio la NC la cierra en NC_FINANZAS. Business y SO de Odoo 15
  se quedan en NO_INVOICE.

CANAL
  B2B solo si la venta esta en ODOO_B2B_LINKED (la factura de Odoo es el CFDI
  de Amazon): la NC replica el egreso de Amazon, cruzado por orden y total
  como en 05.
  Orden Business (IsBusinessOrder, o con CFDI de Amazon) cuya factura en Odoo
  es la nuestra a publico general -> ON_HOLD FACTURA_NO_ES_DE_AMAZON, sin NC:
  es facturacion duplicada y se corrige en el flujo de facturacion (correo de
  Jero, 25-nov-2026). Cuando la factura de Amazon quede vinculada, la
  siguiente corrida la reclasifica como B2B.
"""

import os
import re
import sys
import json
import logging
from datetime import datetime, timedelta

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
    ENTORNO, TBL_BILLING, TBL_PAYMENTS, MARKETPLACE,
    banner, notify_slack, get_db_connection, a_float,
)

TBL_REFUNDS = f'finance.mkp_refunds_{ENTORNO}'


# Tabla de facturacion a consultar. En pruebas el Odoo es una copia de
# produccion, asi que las facturas de las ordenes reales estan en
# mkp_billing_prod y no en _staging: se puede apuntar alla (solo lectura).
TBL_BILLING_NC = os.getenv('AMZ_REFUNDS_TBL_BILLING', TBL_BILLING).strip()
if TBL_BILLING_NC not in ('finance.mkp_billing_staging', 'finance.mkp_billing_prod'):
    raise Exception(f"AMZ_REFUNDS_TBL_BILLING invalida: '{TBL_BILLING_NC}'")

# Cobros registrados por 03 (misma variable que 08).
TBL_PAYMENTS_NC = os.getenv('AMZ_REFUNDS_TBL_PAYMENTS', TBL_PAYMENTS).strip()
if TBL_PAYMENTS_NC not in ('finance.mkp_payments_staging', 'finance.mkp_payments_prod'):
    raise Exception(f"AMZ_REFUNDS_TBL_PAYMENTS invalida: '{TBL_PAYMENTS_NC}'")

DRY_RUN = os.getenv('AMZ_REFUNDS_DRY_RUN', 'false').lower().strip() in ('1', 'true', 'si')

REEVALUABLES = ('DETECTED', 'NO_INVOICE', 'NO_SO', 'WAITING_B2B_CFDI', 'ON_HOLD')

# Sin NC por ahora: Finanzas confirma el motivo de cada uno con Amazon y
# Customer Service (correo de Jero, 11-nov-2026). Vaciar la variable los libera.
TIPOS_RETENIDOS = [t.strip() for t in os.getenv(
    'AMZ_NC_TIPOS_RETENIDOS',
    'ChargebackRefund,GuaranteeClaimRefund,DisbursementOnlyRefund').split(',') if t.strip()]
FACTURADAS = ('ODOO_INVOICED', 'ODOO_B2B_LINKED', 'ALREADY_ODOO_INVOICED')

# Lo que 03 deja en error_log al asentar la promocion: '... promo 86.16 asiento ...'
PROMO_ASENTADA = re.compile(r'EXCEDENTE_PROMO_ASENTADO .*?promo ([\d.]+) asiento')
TOLERANCIA_PROMO = 1.00

# Unidades enteras con 1 % de tolerancia (Playbook de Ingresos 5.3).
TOLERANCIA_PIEZA = 0.01
# La venta de una pieza devuelta puede ser de meses atras (hay devoluciones
# de octubre sobre ventas de diciembre).
VENTA_LOOKBACK_DAYS = 400


def leer(db_conn, sql, params=()):
    cursor = db_conn.cursor(dictionary=True)
    cursor.execute(sql, tuple(params))
    rows = cursor.fetchall()
    cursor.close()
    return rows


def leer_en_lotes(db_conn, sql, valores, extra=(), lote=500):
    """Ejecuta sql (con un {marcas} para el IN) por lotes de valores."""
    rows, valores = [], sorted(valores)
    for i in range(0, len(valores), lote):
        parte = valores[i:i + lote]
        rows += leer(db_conn, sql.format(marcas=','.join(['%s'] * len(parte))),
                     list(extra) + parte)
    return rows


# =============================================================================
# CONTEXTO: todo lo que se necesita de MySQL, leido una sola vez
# =============================================================================

def elegir_so(candidatas, so_facturada):
    """La SO que facturo 01 si existe; si no, Odoo 18 antes que Odoo 15
    (duplicados de la migracion), vigente antes que cancelada, la mas nueva."""
    for s in candidatas:
        if s['name'] == so_facturada:
            return s
    return max(candidatas, key=lambda s: (s['name'].startswith(('SO10', 'S0')),
                                          s['state'] != 'cancel', s['id']))


def cargar_contexto(db_conn, refunds):
    ordenes = {r['mkp_order_id'] for r in refunds}
    piezas = {r['pieza'] for r in refunds}

    billing = {b['mkp_order_id']: b for b in leer_en_lotes(db_conn, f"""
        SELECT mkp_order_id, status, odoo_so_name, cfdi_uuid,
               JSON_EXTRACT(raw_json, '$.amazon.is_business_order') = 1 AS es_business,
               JSON_EXTRACT(raw_json, '$.importes.cfdi_total') AS total_transacciones,
               JSON_EXTRACT(raw_json, '$.amazon.order_total_cliente') AS total_cliente,
               error_log LIKE 'B2B_SIN_CFDI_A_PG%' AS business_a_pg
        FROM {TBL_BILLING_NC}
        WHERE marketplace = '{MARKETPLACE}' AND mkp_order_id IN ({{marcas}})""", ordenes)}

    # Cobros de la orden: lo liberado y la promocion que 03 asento (AUTOPROMO).
    cobros = {}
    for p in leer_en_lotes(db_conn, f"""
            SELECT mkp_order_id, amount, error_log FROM {TBL_PAYMENTS_NC}
            WHERE marketplace = '{MARKETPLACE}' AND status IN ('ODOO_PAID', 'ALREADY_PAID')
              AND mkp_order_id IN ({{marcas}})""", ordenes):
        acc = cobros.setdefault(p['mkp_order_id'], {'liberado': 0.0, 'promo': 0.0})
        acc['liberado'] += a_float(p['amount'])
        asentada = PROMO_ASENTADA.search(p['error_log'] or '')
        acc['promo'] += float(asentada.group(1)) if asentada else 0.0

    # Business sin fila en facturacion: su factura es la de Amazon, no se busca.
    business = {o['AmazonOrderId'] for o in leer_en_lotes(db_conn, """
        SELECT DISTINCT AmazonOrderId FROM somos_reyes.amazon_orders
        WHERE IsBusinessOrder = 1 AND AmazonOrderId IN ({marcas})""", ordenes)}

    candidatas = {}
    for s in leer_en_lotes(db_conn, """
            SELECT id, name, state, effective_date, channel_order_reference AS orden
            FROM somos_reyes.odoo_new_sale_order_live
            WHERE channel_order_reference IN ({marcas})""", ordenes):
        candidatas.setdefault(s['orden'], []).append(s)
    so = {o: elegir_so(c, (billing.get(o) or {}).get('odoo_so_name'))
          for o, c in candidatas.items()}

    # Salidas y retornos, solo Odoo 18 (la replica odoo18 no tiene Odoo 15).
    nombres = {s['name'] for s in so.values()}
    id_odoo = {s['id']: s['name'] for s in leer_en_lotes(db_conn, """
        SELECT id, name FROM odoo18.live_psql_sale_order WHERE name IN ({marcas})""", nombres)}
    movimientos = {}
    for p in leer_en_lotes(db_conn, """
            SELECT p.sale_id, p.return_id, t.code, t.sequence_code
            FROM odoo18.live_psql_stock_picking p
            JOIN odoo18.live_psql_stock_picking_type t ON t.id = p.picking_type_id
            WHERE p.state = 'done' AND p.sale_id IN ({marcas})""", set(id_odoo)):
        m = movimientos.setdefault(id_odoo[p['sale_id']], {'salida': False, 'retorno': False})
        if p['return_id'] or p['code'] == 'incoming' or p['sequence_code'] in ('DEV', 'RET'):
            m['retorno'] = True
        elif p['code'] == 'outgoing':
            m['salida'] = True

    cfdis = {}
    for c in leer(db_conn, """
            SELECT order_id, receipt_type, uuid, total, date
            FROM somos_reyes.amz_b2b_invoices ORDER BY date"""):
        cfdis.setdefault(c['order_id'], {'I': [], 'E': []}).setdefault(
            c['receipt_type'], []).append(c)

    # Egresos ya asignados a otra devolucion: cada CFDI se usa una sola vez.
    egresos_usados = {u['cfdi_uuid'] for u in leer(db_conn, f"""
        SELECT cfdi_uuid FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND cfdi_uuid IS NOT NULL
          AND status NOT IN {REEVALUABLES}""", (MARKETPLACE,))}

    # Producto de la pieza vendida (sin envio), con la formula de 01, y sus
    # unidades. La master da la transaccion de la pieza (tiene indice por
    # fecha); el detalle sale de amz_transaction_items, que si trae
    # our_price_discount.
    desde = min(r['fecha'] for r in refunds) - timedelta(days=VENTA_LOOKBACK_DAYS)
    tx_venta = {}
    for v in leer_en_lotes(db_conn, """
            SELECT shipment_id, transaction_id, posted_date
            FROM somos_reyes.amz_financial_transactions_master
            WHERE description = 'Order Payment' AND posted_date >= %s
              AND shipment_id IN ({marcas})""", piezas, extra=(desde,)):
        if v['shipment_id'] not in tx_venta or v['posted_date'] > tx_venta[v['shipment_id']][1]:
            tx_venta[v['shipment_id']] = (v['transaction_id'], v['posted_date'])
    total_tx = {t['transaction_id']: (a_float(t['total']), int(t['unidades'] or 0))
                for t in leer_en_lotes(db_conn, """
        SELECT transaction_id, SUM(IFNULL(quantity_shipped,0)) AS unidades,
               SUM(IFNULL(product_charges,0) + IFNULL(our_price_discount,0)
                 + IFNULL(our_price_tax,0) + IFNULL(our_price_tax_disc,0)) AS total
        FROM somos_reyes.amz_transaction_items
        WHERE transaction_id IN ({marcas}) GROUP BY transaction_id""",
        {t[0] for t in tx_venta.values()})}
    venta_pieza = {pieza: total_tx.get(t[0]) for pieza, t in tx_venta.items()}

    # Producto devuelto por pieza, sumando todas sus devoluciones (clasificadas o no).
    devuelto = {d['pieza']: a_float(d['total']) for d in leer_en_lotes(db_conn, f"""
        SELECT ml_claim_id AS pieza,
               SUM(CAST(JSON_EXTRACT(raw_json, '$.importes.producto') AS DECIMAL(14,2))) AS total
        FROM {TBL_REFUNDS}
        WHERE marketplace = '{MARKETPLACE}' AND ml_transaction_type <> 'DisbursementOnlyRefund'
          AND ml_claim_id IN ({{marcas}}) GROUP BY ml_claim_id""", piezas)}

    return {'billing': billing, 'cobros': cobros, 'business': business, 'so': so, 'movimientos': movimientos, 'cfdis': cfdis,
            'egresos_usados': egresos_usados, 'venta_pieza': venta_pieza, 'devuelto': devuelto}


# =============================================================================
# CLASIFICACION
# =============================================================================

def numero(valor):
    """JSON_EXTRACT de un null de JSON llega como el texto 'null'."""
    return None if valor in (None, 'null') else a_float(valor)


def promo_de_la_orden(orden, b, ctx):
    """(hay_promo, cobros, motivo). hay_promo: Amazon liquido mas de lo que
    pago el cliente (criterio de 01) o 03 asento el AUTOPROMO. motivo: por que
    todavia no se puede partir el reembolso; None si ya se puede."""
    cliente = numero(b['total_cliente'])
    transacciones = numero(b['total_transacciones'])
    cobro = ctx['cobros'].get(orden) or {'liberado': 0.0, 'promo': 0.0}
    promo = (transacciones - cliente) if None not in (cliente, transacciones) else 0.0
    if promo <= 0.01 and cobro['promo'] <= 0.01:
        return False, cobro, None
    if cobro['promo'] <= 0.01:
        return True, cobro, (f"promocion de Amazon por {promo:,.2f} en la orden; la NC espera "
                             f"a que 03 registre su AUTOPROMO")
    if cliente is not None and abs(cobro['liberado'] - cobro['promo'] - cliente) > TOLERANCIA_PROMO:
        return True, cobro, (f"los cobros registrados ({cobro['liberado']:,.2f}) no son lo que pago "
                             f"el cliente ({cliente:,.2f}) mas el AUTOPROMO ({cobro['promo']:,.2f})")
    return True, cobro, None


def clasificar(r, ctx):
    """Devuelve la clasificacion de una devolucion. No escribe."""
    orden, total = r['mkp_order_id'], a_float(r['refund_amount'])
    c = {'status': 'CLASSIFIED', 'tipo': None, 'alcance': None, 'salida': None,
         'retorno': None, 'motivo': '', 'venta_pieza': None, 'so': None,
         'canal': 'B2C', 'egreso': None, 'uuid_factura': None, 'billing': None,
         'solo_envio': False, 'promo': None}

    def salir(status, motivo):
        c['status'], c['motivo'] = status, (c['motivo'] + ' | ' + motivo).strip(' |')
        return c

    if not r['cuadra']:
        return salir('MANUAL_REVIEW', 'DIFERENCIA_SIN_EXPLICACION: el importe no reproduce '
                                      'lo descontado en el settlement')
    if r['tipo'] in TIPOS_RETENIDOS:
        return salir('ON_HOLD', f"EN_ESPERA_MOTIVO: {r['tipo']}; Finanzas confirma el motivo "
                                f"con Amazon y Customer Service")
    if r['producto'] is None:
        return salir('DETECTED', 'sin desglose producto/envio: falta releerla con 04')
    producto, envio = a_float(r['producto']), a_float(r['envio'])
    b = ctx['billing'].get(orden)
    hay_promo, cobro, falta_promo = promo_de_la_orden(orden, b, ctx) if b else (False, None, None)
    # Reembolso de justo lo que pago el cliente: unidades completas, aunque sea
    # menos que el precio de lista (702-3891478-8453851, 702-9232033-2024228).
    solo_cliente = bool(hay_promo and numero(b['total_cliente'])
                        and abs(total - numero(b['total_cliente'])) <= 0.02)

    so = ctx['so'].get(orden)
    if not so:
        return salir('NO_SO', 'SIN_SO: orden sin SO en Odoo')
    c['so'] = so['name']

    # --- Tipo A / B / C -------------------------------------------------------
    mov = ctx['movimientos'].get(so['name'], {'salida': False, 'retorno': False})
    es_odoo18 = so['name'].startswith(('SO10', 'S0'))
    c['salida'] = mov['salida'] if es_odoo18 else bool(so['effective_date'])
    c['retorno'] = mov['retorno']
    venta, unidades = ctx['venta_pieza'].get(r['pieza']) or (None, 0)
    c['venta_pieza'] = venta

    if r['tipo'] == 'DisbursementOnlyRefund':
        c['tipo'], c['alcance'], c['motivo'] = 'C', 'PARTIAL', 'DisbursementOnlyRefund'
    elif producto <= 0.01 and envio > 0:
        c['tipo'], c['alcance'], c['solo_envio'] = 'B', 'PARTIAL', True
        c['motivo'] = f"SOLO_ENVIO: reembolso de envio ({envio:,.2f}), sin costo"
    else:
        if venta and ctx['devuelto'].get(r['pieza'], producto) > venta * (1 + TOLERANCIA_PIEZA):
            return salir('MANUAL_REVIEW',
                         f"DIFERENCIA_SIN_EXPLICACION: el producto devuelto de la pieza "
                         f"({ctx['devuelto'][r['pieza']]:,.2f}) supera su venta ({venta:,.2f})")
        # Unidades enteras: 1 x precio de la unidad, 2 x ..., con 1 % de tolerancia.
        unidad = venta / unidades if venta and unidades else venta
        n = round(producto / unidad) if unidad else 0
        completa = n >= 1 and abs(producto - n * unidad) <= n * unidad * TOLERANCIA_PIEZA
        if solo_cliente:
            n, completa = unidades or 1, True
        c['alcance'] = 'TOTAL' if completa and n >= (unidades or 1) else 'PARTIAL'
        if not c['salida']:
            c['tipo'] = 'A'
            c['motivo'] = f"SO {so['state']} sin salida de almacen"
        elif not venta:
            # La master solo trae ventas liberadas: una pieza vendida hace dias
            # sigue retenida. Se queda en DETECTED y la siguiente corrida la toma.
            return salir('DETECTED', 'con salida; la venta de la pieza aun no esta liberada')
        elif completa:
            c['tipo'], c['motivo'] = 'B', f"con salida, {n} unidad(es) completa(s)"
        else:
            c['tipo'] = 'C'
            c['motivo'] = (f"con salida, el producto reembolsado ({producto:,.2f}) no son "
                           f"unidades enteras de {unidad:,.2f}")

    # --- Factura y canal ------------------------------------------------------
    c['billing'] = b['status'] if b else None
    docs = ctx['cfdis'].get(orden)
    if not b or b['status'] not in FACTURADAS:
        es_business = orden in ctx['business'] or bool(b and b['es_business']) or bool(docs and docs['I'])
        if es_odoo18 and not es_business:
            c['sin_billing'] = True
            c['motivo'] += (f" | BUSCAR_FACTURA: {c['billing'] or 'sin fila en facturacion'}; "
                            f"07 busca la factura de la SO en Odoo")
            return c
        return salir('NO_INVOICE', f"SIN_FACTURA: venta sin factura nuestra "
                                   f"({c['billing'] or 'sin fila en facturacion'})")
    c['uuid_factura'] = b['cfdi_uuid']

    # Orden Business con factura nuestra a publico general: la NC no se emite;
    # se corrige en facturacion (cancelar la nuestra, vincular la de Amazon).
    es_business = bool(b['es_business']) or bool(docs and docs['I'])
    if es_business and b['status'] != 'ODOO_B2B_LINKED':
        return salir('ON_HOLD', 'FACTURA_NO_ES_DE_AMAZON: orden Business con factura nuestra a '
                                'publico general (facturacion duplicada); se corrige en '
                                'el flujo de facturacion')

    # Promocion pagada por Amazon: el reembolso trae esa parte y la factura no.
    if hay_promo:
        if falta_promo:
            return salir('ON_HOLD', f"PROMO_AMAZON_EN_ESPERA: {falta_promo}")
        de_amazon = 0.0 if solo_cliente else round(total * cobro['promo'] / cobro['liberado'], 2)
        # 'orden': el tope de lo que 07 puede atribuir a la promocion.
        c['promo'] = {'cliente': round(total - de_amazon, 2), 'amazon': de_amazon,
                      'orden': round(cobro['promo'], 2)}

    # Business anterior al 27-nov sin ningun CFDI de Amazon, facturada por
    # nosotros a publico general (25_b2b_parcial_pg.py): no habra egreso de
    # Amazon, la NC es nuestra (Jero, 10-dic-2026, punto 6).
    if es_business and b['business_a_pg'] and not (docs and (docs['I'] or docs['E'])):
        c['motivo'] += ' | BUSINESS_A_PG: factura nuestra sin CFDI de Amazon; la NC es nuestra'
        return c

    if es_business:
        c['canal'] = 'B2B'
        # El egreso va por la parte del cliente si hubo promocion (NCAB-72:
        # 2,957.40 de un reembolso de 2,999.00); el importe exacto es el suyo.
        de_nc = c['promo']['cliente'] if c['promo'] else total
        margen = TOLERANCIA_PROMO if c['promo'] else 0.01
        for e in (docs or {}).get('E', []):
            if e['uuid'] not in ctx['egresos_usados'] and abs(a_float(e['total']) - de_nc) <= margen:
                ctx['egresos_usados'].add(e['uuid'])
                c['egreso'] = {'uuid': e['uuid'], 'fecha': str(e['date'])[:19]}
                if c['promo']:
                    c['promo'] = {'cliente': a_float(e['total']),
                                  'amazon': round(total - a_float(e['total']), 2)}
                break
        if not c['egreso']:
            return salir('WAITING_B2B_CFDI', 'ESPERA_NCAB: falta el CFDI de egreso de Amazon')
    return c


def guardar(db_conn, r, c):
    """Solo actualiza si la fila sigue en un estado reevaluable: si 07 ya la
    tomo, la clasificacion no se toca."""
    detalle = {k: c[k] for k in ('canal', 'billing', 'venta_pieza', 'egreso', 'solo_envio', 'promo')}
    detalle['sin_billing'] = bool(c.get('sin_billing'))
    detalle.update({'reglas': 'flujo de devoluciones v4 (borrador 11-nov-2026)',
                    'clasificado_en': datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
    egreso = c['egreso'] or {}
    cursor = db_conn.cursor()
    cursor.execute(f"""
        UPDATE {TBL_REFUNDS}
        SET refund_type = %s, refund_scope = %s, has_out_validated = %s,
            has_physical_return = %s, classification_reason = %s, original_amount = %s,
            odoo_so_name = %s, cfdi_uuid = %s, cfdi_date = %s, cfdi_uuid_related = %s,
            raw_json = JSON_SET(raw_json, '$.clasificacion', CAST(%s AS JSON)),
            status = %s, error_log = NULL
        WHERE id = %s AND status IN {REEVALUABLES}
    """, (c['tipo'], c['alcance'], c['salida'], c['retorno'], c['motivo'][:255],
          c['venta_pieza'], c['so'], egreso.get('uuid'), egreso.get('fecha'),
          c['uuid_factura'], json.dumps(detalle, ensure_ascii=False), c['status'], r['id']))
    db_conn.commit()
    cursor.close()


def run():
    db_conn = get_db_connection()
    refunds = leer(db_conn, f"""
        SELECT id, mkp_order_id, ml_claim_id AS pieza, ml_transaction_type AS tipo,
               refund_amount, ml_money_taken_date AS fecha, status,
               JSON_EXTRACT(raw_json, '$.importes.cuadra') = true AS cuadra,
               JSON_EXTRACT(raw_json, '$.importes.producto') AS producto,
               JSON_EXTRACT(raw_json, '$.importes.envio') AS envio
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status IN {REEVALUABLES}
        ORDER BY ml_money_taken_date""", (MARKETPLACE,))
    log.info(f"{len(refunds)} devolucion(es) por clasificar | facturacion: {TBL_BILLING_NC}"
             f"{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not refunds:
        db_conn.close()
        return

    ctx = cargar_contexto(db_conn, refunds)
    resumen, revisar = {}, []
    for r in refunds:
        c = clasificar(r, ctx)
        clave = (c['status'], c['tipo'] or '-', c['canal'])
        acc = resumen.setdefault(clave, [0, 0.0])
        acc[0] += 1
        acc[1] += a_float(r['refund_amount'])
        if c['status'] == 'MANUAL_REVIEW':
            revisar.append(f"{r['mkp_order_id']} {a_float(r['refund_amount']):,.2f}: {c['motivo']}")
        if not DRY_RUN:
            guardar(db_conn, r, c)
    db_conn.close()

    log.info('')
    log.info(f"{'ESTADO':<18}{'TIPO':<6}{'CANAL':<7}{'N':>5}{'IMPORTE':>16}")
    for (status, tipo, canal), (n, importe) in sorted(resumen.items()):
        log.info(f"{status:<18}{tipo:<6}{canal:<7}{n:>5}{importe:>16,.2f}")
    if revisar:
        log.warning(f"{len(revisar)} devolucion(es) a revision manual:")
        for linea in revisar[:20]:
            log.warning(f"  {linea}")
        if ENTORNO == 'prod' and not DRY_RUN:
            notify_slack(f":warning: Devoluciones Amazon: {len(revisar)} a revision manual "
                         f"(MANUAL_REVIEW en {TBL_REFUNDS}).")


if __name__ == '__main__':
    banner('CLASIFICADOR DE DEVOLUCIONES -- AMAZON')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el clasificador de devoluciones: {e}')
        sys.exit(1)
