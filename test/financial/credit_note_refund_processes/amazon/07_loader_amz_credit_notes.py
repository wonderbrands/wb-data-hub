"""
07_loader_amz_credit_notes.py
-----------------------------
LOADER DE NOTAS DE CREDITO AMAZON (fase 4 de notas de credito)

Toma las devoluciones que 06_classifier_amz_refunds.py dejo en CLASSIFIED y
crea en Odoo la nota de credito (account.move out_refund) contra la factura de
la venta. El efecto en el cobro lo aplica 08.

Reglas: flujo de devoluciones de Amazon v4 de Finanzas (borrador del
11-nov-2026) y correo de Jero del 11-nov-2026.

ENTRADA
  finance.mkp_refunds_{staging|prod}   filas en CLASSIFIED (tipo, canal, SO y,
                                       en Business, el CFDI de egreso de Amazon)
  somos_reyes.amz_b2b_invoices         datos del CFDI de egreso (Business)
  Odoo                                 la SO, sus facturas y sus NC

SALIDA
  Odoo: una NC publicada por devolucion y SIN CONCILIAR, con ref
  AUTONC:<orden>:<refund_id>, reversed_entry_id = factura y
  l10n_mx_edi_cfdi_origin = '<rel>|<UUID factura>'. La concilia 08 (con el
  reverso del cobro o con su factura).
  Log en el chatter de la NC, de la factura y de la SO.
  MySQL: odoo_invoice_*, odoo_refund_*, cfdi_uuid y status.
  CSV en esta carpeta: lote_nc_<fecha>.csv (o corrida_en_seco_nc_<fecha>.csv)
  con una fila por devolucion procesada y, al final, las del backlog con su
  causa (las que no se registran): de las ordenes del lote, o todas en la
  corrida en seco completa. Por NC: cuentas de ingreso y costo, importe del
  costo, impuesto e IVA, factura con su estado y UUID, relacion CFDI y, en la
  corrida en seco, lo que haria 08 (contra la factura, reverso con settlement
  y fecha, o espera con su motivo). Al final del log, el universo de
  devoluciones por estado para cuadrar el CSV.

ESTADOS
  PROCESSING           tomada por esta corrida
  ODOO_NC_POSTED       NC regular publicada (y timbrada, en produccion)
  ODOO_NC_B2B_LINKED   NC de Amazon Business registrada con la serie, el folio
                       y el UUID del CFDI de egreso de Amazon; no se timbra.
                       Si supera el saldo por acreditar de la factura se
                       registra igual y error_log lleva la alerta
                       ALERTA_FACTURA_MAL_REGISTRADA (barrido de facturas).
  NO_INVOICE / NO_SO   sin factura publicada o sin SO en Odoo. 06 la reevalua
  NC_FINANZAS          la factura no estaba en la tabla de facturacion y
                       Finanzas ya emitio su NC: no se emite otra (final)
  CLASSIFIED + causa   espera y se reintenta en cada corrida:
                       FACTURA_NO_PUBLICADA   la factura no esta publicada
                       FACTURA_SIN_CFDI       la factura no tiene UUID (en
                                              produccion; Business siempre)
                       (correo de Jero, 9-dic-2026: ninguna NC contra una
                       factura en borrador o sin CFDI)
  MANUAL_REVIEW        backlog; error_log empieza con la causa:
                       SIN_SALDO_POR_ACREDITAR      las NC previas ya cubren la factura
                       DIFERENCIA_SIN_EXPLICACION   la NC no cuadra con la factura
                                                    y las tablas no lo explican
                       CXC_INCORRECTA               la factura no esta en la 105.01.006
                                                    ni en la 105.01.001 (portal)
                       FACTURA_GLOBAL, EGRESO_NO_VIGENTE
  ERROR              fallo de Odoo. Para reintentar: regresarla a CLASSIFIED
                       (la revalidacion por ref impide duplicar)

PROMOCION DE AMAZON (correos de Jero, 13-nov y 24-dic-2026)
  Si 06 partio el reembolso (raw_json.clasificacion.promo), la NC va por la
  parte del cliente. La de Amazon revierte el AUTOPROMO y la registra 08.
  06 reparte la promocion en proporcion sobre toda la orden, pero puede ser de
  un solo SKU (702-8739991-4399418: la pieza devuelta se facturo a precio de
  lista). Si la factura da otro importe para la pieza, manda la factura: ver
  repartir_por_factura().

COMO SE ARMA LA NC
  A  diario DEV, ingreso 402.01.003. El costo regresa a la 205.06.003 y se
     concilia con el de la factura (la venta nunca salio del almacen).
  B  diario DEV, ingreso 402.01.001. El costo, 100 % y al costo de la factura,
     nace en la 107.06.001 (devoluciones en transito), igual que MeLi. Lleva
     la posicion fiscal AMZ_NC_FP_TIPO_B (205.06.003 -> 107.06.001); sin ella
     la NC tipo B se queda en CLASSIFIED.
     Solo envio: una linea de C-ENVIO a 402.01.001, sin costo.
  C  diario BON, producto BON_SRV, ingreso 402.01.002. Sin costo.
  IVA: el mismo impuesto de la factura (regla 2.C): al cobro (209.01.001) si
  la factura lo trae, el 38 (208.01.001) si es anterior al cambio. La base de
  flujo (CBMX) solo nace cuando 08 concilia la NC con el reverso del cobro;
  contra su factura se concilia sin CBMX. En la NC regular no se edita la
  linea de IVA; en la de Business se iguala al centavo con el CFDI de Amazon.

  SIN CONCILIAR AL PUBLICAR (correo de Jero, 8-dic-2026): la NC se publica en
  cuanto se detecta el reembolso, en su mes, sin esperar el cobro. Odoo
  concilia una NC con su factura al publicarla si trae reversed_entry_id, asi
  que se crea sin el y con las lineas de costo copiadas de la factura (el
  mismo costo unitario por la cantidad acreditada: sin la liga Odoo tomaria el
  costo vigente del producto), se publica con move_reverse_cancel (Odoo no
  recalcula el costo) y reversed_entry_id se escribe ya publicada. La
  relacion del CFDI va en l10n_mx_edi_cfdi_origin desde el create.
  Lineas A/B: las de la factura si el reembolso es por su total; si es menor,
  las del SKU devuelto y el envio reembolsado en su propia linea.
  SO: la NC se crea sin liga (asi el costo sale de la factura) y, ya
  publicada, sus lineas se ligan a la linea de venta (ligar_a_so), para que
  aparezca en la SO cobrada o no (correo de Jero, 1-dic-2026). Odoo baja la
  cantidad facturada de la SO en lo que la NC acredita.
  Regular: fecha del barrido (el SAT no deja timbrar con mas de 72 h),
  relacion 01; nunca mas que el saldo no acreditado de la factura.
  Business: diario propio (AMZ_B2B_JOURNAL), numero = serie y folio del CFDI
  de Amazon (NCAB-56), fecha y relacion de ese CFDI, importe al centavo. La
  emite Amazon, asi que es un dato: no se topa al saldo de la factura
  (correo de Jero, 25-nov-2026).

  El diario de Business es aparte a proposito: Odoo continua la numeracion de
  un diario a partir del ultimo documento creado en el. Un NCAB-56 dentro de
  DEV haria que la siguiente NC regular saliera como NCAB-57.

BLINDAJES (CLAUDE.md seccion 6)
  Revalidacion por ref (y por UUID en Business) justo antes del create,
  fail-closed: si la consulta falla, no se crea. Las escrituras no se
  reintentan: un create incierto se resuelve buscando la NC por su ref.
  Kestra: concurrency 1, sin retry.

VARIABLES
  AMZ_REFUNDS_DRY_RUN   true = corrida en seco: lee Odoo, calcula la NC y la
                        cruza contra la factura; no escribe nada
  AMZ_NC_QUOTA_TIPO     en pruebas, NC por combinacion tipo/canal (default 3)
  AMZ_NC_ORDER_IDS      limita la corrida a esas ordenes (separadas por coma)
  AMZ_B2B_JOURNAL      codigo del diario de CFDI de Amazon Business (AMZB)
  AMZ_NC_FP_TIPO_B      nombre de la posicion fiscal del tipo B
"""

import os
import sys
import csv
import json
import logging
import xmlrpc.client
from datetime import datetime, timedelta, timezone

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
    ENTORNO, MARKETPLACE, ODOO_URL, ACCOUNT_AMAZON_CXC,
    ACCOUNT_DEV_TRANSITO, ACCOUNT_MERC_NO_ENVIADA, IDEMPOTENCY_PREFIX, UTC_local,
    validar_entorno, banner, notify_slack, get_db_connection, a_float,
    OdooModelProxy, OdooWriteUncertain, get_account_id, ejecutar_sin_retorno,
)

TBL_REFUNDS = f'finance.mkp_refunds_{ENTORNO}'
NC_PREFIX = 'AUTONC:'

DRY_RUN = os.getenv('AMZ_REFUNDS_DRY_RUN', 'false').lower().strip() in ('1', 'true', 'si')
# En seco no se crea nada: las NC que crearia se recuerdan aqui para que la
# siguiente devolucion de la misma orden vea la factura ya acreditada, como en
# la corrida real (701-5077146-7146640: dos NCAB, una contra AB-1076 y otra
# contra AB-1077; sin esto la corrida en seco ligaba las dos a AB-1076).
NC_EN_SECO = []
DO_STAMPING = (ENTORNO == 'prod')
QUOTA_TIPO = None if ENTORNO == 'prod' else int(os.getenv('AMZ_NC_QUOTA_TIPO', '3'))
ORDER_IDS = [o.strip() for o in os.getenv('AMZ_NC_ORDER_IDS', '').split(',') if o.strip()]

# CxC de la factura que admite NC: la de Amazon y la del portal anterior al
# 1-dic (105.01.001, ya cobradas ahi). La NC y su reverso van en la misma
# cuenta que la factura (correo de Jero, 8-dic-2026).
ACCOUNT_CXC_PORTAL = '105.01.001'

DIARIO = {'A': 'DEV', 'B': 'DEV', 'C': 'BON'}
DIARIO_B2B = os.getenv('AMZ_B2B_JOURNAL', 'AMZB').strip()
CUENTA_INGRESO = {'A': '402.01.003', 'B': '402.01.001', 'C': '402.01.002'}
POSICION_FISCAL_B = os.getenv('AMZ_NC_FP_TIPO_B', 'AMZ NC Devolución (tipo B)').strip()
PRODUCTO_BONIFICACION = 'BON_SRV'
PRODUCTO_ENVIO = 'C-ENVIO'

# Regular: el centavo entre el precio con IVA de Amazon y el IVA por linea de
# Odoo se salda en el cobro (704.23.001), igual que en las facturas.
# Business: el importe es el del CFDI de Amazon, al centavo.
TOLERANCIA_TOTAL = 1.00
TOLERANCIA_B2B = 0.01   # centavo de IVA entre Odoo (por linea) y el CFDI de Amazon
STUCK_PROCESSING_MIN_AGE_HOURS = 6

# Lo que no se registra (backlog), para el CSV.
BACKLOG = ('NO_INVOICE', 'NO_SO', 'ON_HOLD', 'DETECTED', 'WAITING_B2B_CFDI', 'MANUAL_REVIEW')


def ahora_cdmx():
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=UTC_local)


# =============================================================================
# MYSQL
# =============================================================================

def leer(db_conn, sql, params=()):
    cursor = db_conn.cursor(dictionary=True)
    cursor.execute(sql, tuple(params))
    rows = cursor.fetchall()
    cursor.close()
    return rows


def reset_stuck_processing(db_conn):
    """PROCESSING viejo (corrida que murio) -> CLASSIFIED. Es seguro: antes de
    crear se busca la NC por su ref."""
    cursor = db_conn.cursor()
    cursor.execute(f"""
        UPDATE {TBL_REFUNDS} SET status = 'CLASSIFIED'
        WHERE marketplace = %s AND status = 'PROCESSING'
          AND processed_at < (NOW() - INTERVAL %s HOUR)
    """, (MARKETPLACE, STUCK_PROCESSING_MIN_AGE_HOURS))
    db_conn.commit()
    if cursor.rowcount:
        log.warning(f"Liberadas {cursor.rowcount} devoluciones atoradas en PROCESSING.")
    cursor.close()


def fetch_clasificadas(db_conn):
    rows = leer(db_conn, f"""
        SELECT id, mkp_order_id, mp_refund_id, ml_transaction_type, refund_type,
               refund_amount, odoo_so_name, cfdi_uuid AS egreso_uuid, cfdi_date, raw_json
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status = 'CLASSIFIED'
        ORDER BY ml_money_taken_date, id""", (MARKETPLACE,))
    for r in rows:
        r['raw'] = json.loads(r['raw_json']) if r['raw_json'] else {}
        clasificacion = r['raw'].get('clasificacion') or {}
        importes = r['raw'].get('importes') or {}
        r['canal'] = clasificacion.get('canal') or 'B2C'
        r['solo_envio'] = bool(clasificacion.get('solo_envio'))
        r['total'] = a_float(r['refund_amount'])
        r['envio'] = a_float(importes.get('envio'))
        r['producto'] = a_float(importes.get('producto', r['total']))
        r['ref'] = f"{NC_PREFIX}{r['mkp_order_id']}:{r['mp_refund_id']}"
        r['sin_billing'] = bool(clasificacion.get('sin_billing'))
        # Con promocion de Amazon la NC solo lleva la parte del cliente.
        r['reembolso'], r['promo'], r['promo_orden'] = r['total'], 0.0, None
        promo = clasificacion.get('promo')
        if promo and r['total'] > 0:
            factor = a_float(promo['cliente']) / r['total']
            r['total'], r['promo'] = a_float(promo['cliente']), a_float(promo['amazon'])
            r['promo_orden'] = a_float(promo.get('orden'))
            r['envio'] = round(r['envio'] * factor, 2)
            r['producto'] = round(r['total'] - r['envio'], 2)
    if ORDER_IDS:
        rows = [r for r in rows if r['mkp_order_id'] in ORDER_IDS]
    elif QUOTA_TIPO is not None:
        # En pruebas: unas cuantas de cada combinacion, para que el lote que
        # revisa Finanzas traiga todos los casos.
        tomadas, lote = {}, []
        for r in rows:
            clave = (r['refund_type'], r['canal'], r['solo_envio'])
            if tomadas.get(clave, 0) < QUOTA_TIPO:
                tomadas[clave] = tomadas.get(clave, 0) + 1
                lote.append(r)
        rows = lote
    return rows


def causa_corta(causa):
    """'con salida, 1 unidad | SIN_FACTURA: venta sin ...' -> 'SIN_FACTURA'."""
    return (causa or '').split('|')[-1].split(':')[0].strip()


def fetch_backlog(db_conn, ya_listados):
    """Devoluciones que no se registran, con su causa, para el CSV: las de las
    ordenes de AMZ_NC_ORDER_IDS; en la corrida en seco, todas; en un lote de
    pruebas por cuota, unas cuantas por causa."""
    rows = leer(db_conn, f"""
        SELECT mkp_order_id, mp_refund_id, refund_type, refund_amount, odoo_so_name, status,
               COALESCE(NULLIF(error_log, ''), classification_reason) AS causa, raw_json
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status IN {BACKLOG}
        ORDER BY status, ml_money_taken_date, id""", (MARKETPLACE,))
    filas, por_causa = [], {}
    for b in rows:
        if b['mp_refund_id'] in ya_listados or (ORDER_IDS and b['mkp_order_id'] not in ORDER_IDS):
            continue
        causa = b['causa'] or ''
        clave = (b['status'], causa_corta(causa))
        if not ORDER_IDS and not DRY_RUN and QUOTA_TIPO is not None:
            if por_causa.get(clave, 0) >= QUOTA_TIPO:
                continue
            por_causa[clave] = por_causa.get(clave, 0) + 1
        raw = json.loads(b['raw_json']) if b['raw_json'] else {}
        importes = raw.get('importes') or {}
        filas.append({'order_id': b['mkp_order_id'], 'refund_id': b['mp_refund_id'],
                      'tipo': b['refund_type'] or '',
                      'canal': (raw.get('clasificacion') or {}).get('canal') or '',
                      'solo_envio': int(bool((raw.get('clasificacion') or {}).get('solo_envio'))),
                      'so': b['odoo_so_name'] or '', 'reembolso_amazon': a_float(b['refund_amount']),
                      'producto': a_float(importes.get('producto')),
                      'envio': a_float(importes.get('envio')),
                      'estado': f"BACKLOG {b['status']}", 'causa': causa})
    return filas


def claim(db_conn, record_id):
    cursor = db_conn.cursor()
    cursor.execute(f"""
        UPDATE {TBL_REFUNDS} SET status = 'PROCESSING', processed_at = NOW()
        WHERE id = %s AND status = 'CLASSIFIED'""", (record_id,))
    db_conn.commit()
    ganado = cursor.rowcount > 0
    cursor.close()
    return ganado


def actualizar(db_conn, record_id, status, error_log=None, sumar_retry=False,
               factura=None, nc=None, cfdi_uuid=None):
    cursor = db_conn.cursor()
    cursor.execute(f"""
        UPDATE {TBL_REFUNDS}
        SET status = %s, error_log = %s, processed_at = NOW(),
            retry_count_loader = COALESCE(retry_count_loader, 0) + %s,
            odoo_invoice_id = COALESCE(%s, odoo_invoice_id),
            odoo_invoice_name = COALESCE(%s, odoo_invoice_name),
            odoo_refund_id = COALESCE(%s, odoo_refund_id),
            odoo_refund_name = COALESCE(%s, odoo_refund_name),
            cfdi_uuid = COALESCE(%s, cfdi_uuid)
        WHERE id = %s
    """, (status, error_log, 1 if sumar_retry else 0,
          (factura or {}).get('id'), (factura or {}).get('name'),
          (nc or {}).get('id'), (nc or {}).get('name'), cfdi_uuid, record_id))
    db_conn.commit()
    cursor.close()


def leer_egreso(db_conn, uuid):
    filas = leer(db_conn, """
        SELECT uuid, series, invoice AS folio, total, subtotal, discount,
               total_charged_taxes AS iva, date, status, cancellation_date,
               receiver_cfdi_key, related_cfdi_relation_type AS relacion
        FROM somos_reyes.amz_b2b_invoices
        WHERE uuid = %s AND receipt_type = 'E'""", (uuid,))
    return filas[0] if filas else None


# =============================================================================
# ODOO: LECTURAS
# =============================================================================

def cargar_catalogos(odoo):
    cat = {'cuenta': {c: get_account_id(odoo, c) for c in
                      set(CUENTA_INGRESO.values()) | {ACCOUNT_AMAZON_CXC, ACCOUNT_DEV_TRANSITO,
                                                      ACCOUNT_MERC_NO_ENVIADA, ACCOUNT_CXC_PORTAL}},
           'diario': {}, 'producto': {}, 'impuestos': {}}
    for codigo in set(DIARIO.values()) | {DIARIO_B2B}:
        j = odoo.execute_kw('account.journal', 'search',
                            [[('code', '=', codigo), ('type', '=', 'sale')]], {'limit': 1})
        if not j and codigo != DIARIO_B2B:
            raise Exception(f"No existe el diario de ventas '{codigo}' en Odoo.")
        cat['diario'][codigo] = j[0] if j else None
    if not cat['diario'][DIARIO_B2B]:
        log.warning(f"No existe el diario '{DIARIO_B2B}' para los CFDI de Amazon Business: "
                    f"las NC de Business se quedan en CLASSIFIED hasta que Finanzas lo cree.")
    for codigo in (PRODUCTO_BONIFICACION, PRODUCTO_ENVIO):
        p = odoo.execute_kw('product.product', 'search_read', [[('default_code', '=', codigo)]],
                            {'fields': ['id', 'uom_id', 'type'], 'limit': 1})
        if not p or p[0]['type'] != 'service':
            raise Exception(f"No existe el producto de servicio {codigo} en Odoo.")
        cat['producto'][codigo] = p[0]
    # La posicion fiscal del tipo B solo sirve si mapea 205.06.003 -> 107.06.001.
    fp = odoo.execute_kw('account.fiscal.position', 'search',
                         [[('name', '=', POSICION_FISCAL_B)]], {'limit': 1})
    mapea = fp and odoo.execute_kw('account.fiscal.position.account', 'search_count', [[
        ('position_id', '=', fp[0]),
        ('account_src_id', '=', cat['cuenta'][ACCOUNT_MERC_NO_ENVIADA]),
        ('account_dest_id', '=', cat['cuenta'][ACCOUNT_DEV_TRANSITO])]])
    cat['posicion_b'] = fp[0] if mapea else None
    if not cat['posicion_b']:
        log.warning(f"No existe la posicion fiscal '{POSICION_FISCAL_B}' "
                    f"({ACCOUNT_MERC_NO_ENVIADA} -> {ACCOUNT_DEV_TRANSITO}): las NC tipo B "
                    f"se quedan en CLASSIFIED hasta que exista (09_setup_odoo_nc_amz.py).")
    return cat


def buscar_nc_previa(odoo, ref, uuid=None):
    """NC viva con esta ref o, en Business, con el UUID del egreso de Amazon."""
    dominio = [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel')]
    dominio += (['|', ('ref', '=', ref), ('l10n_mx_edi_cfdi_uuid', '=', uuid)] if uuid
                else [('ref', '=', ref)])
    return odoo.execute_kw('account.move', 'search_read', [dominio],
                           {'fields': ['id', 'name', 'state', 'amount_total',
                                       'l10n_mx_edi_cfdi_uuid'], 'order': 'id asc'})


def facturas_y_nc(odoo, so):
    """Facturas publicadas de la SO y sus NC vivas. Mismos tres caminos que
    01 (invoice_origin, ref AUTOINV: y sale.order.invoice_ids)."""
    campos = ['id', 'name', 'ref', 'invoice_origin', 'amount_total', 'amount_residual',
              'partner_id', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_payment_method_id',
              'reversed_entry_id', 'move_type', 'state']
    ligadas = so.get('invoice_ids') or []
    facturas = odoo.execute_kw('account.move', 'search_read', [[
        '&', '&', ('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
        '|', '|', ('invoice_origin', '=', so['name']),
        ('ref', 'like', f"{IDEMPOTENCY_PREFIX}{so['name']}%"), ('id', 'in', ligadas)]],
        {'fields': campos, 'order': 'id asc'})
    ncs = odoo.execute_kw('account.move', 'search_read', [[
        '&', '&', ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
        '|', '|', ('reversed_entry_id', 'in', [f['id'] for f in facturas]),
        ('invoice_origin', 'ilike', so['name']), ('id', 'in', ligadas)]],
        {'fields': campos, 'order': 'id asc'})
    return facturas, ncs


def elegir_factura(r, facturas, ncs, es_b2b):
    """Devuelve (factura, None, alerta) o (None, (status, motivo), None).

    Una orden puede tener varias facturas (una por CFDI de Amazon, o la de
    publico general refacturada al cliente). Se toma la que todavia tiene
    saldo sin acreditar para este reembolso; de preferencia, la del mismo total.
    Regular: la NC nunca supera el saldo no acreditado de la factura.
    Business: la NC es de Amazon y no se topa; si ninguna factura tiene saldo,
    se toma la del mismo total (o la de mas saldo) y se devuelve la alerta.
    """
    if not facturas:
        return None, ('NO_INVOICE', 'SIN_FACTURA: la SO no tiene factura publicada en Odoo'), None
    propias = [f for f in facturas if ',' not in (f['invoice_origin'] or '')]
    if not propias:
        return None, ('MANUAL_REVIEW', f"FACTURA_GLOBAL: {facturas[0]['name']} ampara varias SO"), None

    acreditado = {f['id']: 0.0 for f in propias}
    for nc in ncs:
        origen = nc['reversed_entry_id'][0] if nc['reversed_entry_id'] else None
        if origen in acreditado:
            acreditado[origen] += a_float(nc['amount_total'])
        elif nc['state'] == 'posted':
            # NC sin liga (refacturacion del portal): neutraliza a la factura
            # mas vieja del mismo importe, como netear_con_nc() de 01.
            par = next((f for f in propias if acreditado[f['id']] == 0.0
                        and abs(a_float(f['amount_total']) - a_float(nc['amount_total'])) <= 0.01), None)
            if par:
                acreditado[par['id']] = a_float(par['amount_total'])

    def saldo(f):
        return a_float(f['amount_total']) - acreditado[f['id']]

    def exacta(lista):
        return [f for f in lista if abs(a_float(f['amount_total']) - r['total']) <= TOLERANCIA_TOTAL]

    con_saldo = [f for f in propias if saldo(f) >= r['total'] - TOLERANCIA_TOTAL]
    if con_saldo:
        elegida = (exacta(con_saldo) or con_saldo)[0]
        elegida['por_acreditar'] = round(saldo(elegida), 2)
        return elegida, None, None

    detalle = ', '.join(f"{f['name']} {a_float(f['amount_total']):,.2f} "
                        f"(acreditado {acreditado[f['id']]:,.2f})" for f in propias)
    if es_b2b:
        factura = (exacta(propias) or [max(propias, key=saldo)])[0]
        return factura, None, (f"ALERTA_FACTURA_MAL_REGISTRADA: la NC de Amazon "
                               f"({r['total']:,.2f}) supera el saldo por acreditar de "
                               f"{factura['name']} ({saldo(factura):,.2f}); se registra sin "
                               f"tope. Facturas: {detalle}")
    if any(acreditado.values()):
        return None, ('MANUAL_REVIEW', f"SIN_SALDO_POR_ACREDITAR: las NC previas ya cubren "
                                       f"la factura; reembolso {r['total']:,.2f}: {detalle}"), None
    return None, ('MANUAL_REVIEW', f"DIFERENCIA_SIN_EXPLICACION: reembolso {r['total']:,.2f} "
                                   f"mayor que la factura, sin promocion de Amazon en "
                                   f"las tablas: {detalle}"), None


def nc_de_finanzas(r, facturas, ncs, factura):
    """Factura fuera de la tabla de facturacion: la NC que Finanzas ya emitio
    por este reembolso (ligada a la factura, mismo importe, sin la ref del
    flujo), o None. Evita una segunda NC y saca la orden del backlog."""
    ids = {factura['id']} if factura else {f['id'] for f in facturas}
    suyas = [nc for nc in ncs if nc['state'] == 'posted' and nc.get('name')
             and nc['reversed_entry_id'] and nc['reversed_entry_id'][0] in ids
             and not (nc.get('ref') or '').startswith(NC_PREFIX)
             and abs(a_float(nc['amount_total']) - r['total']) <= TOLERANCIA_TOTAL]
    # La mas nueva: la mas vieja suele ser la de la refacturacion del portal.
    return max(suyas, key=lambda nc: nc['id']) if suyas else None


def nc_del_barrido(r, facturas, ncs):
    """La NC que el barrido historico ya emitio contra una factura de esta SO
    (ref AUTONC:BARRIDO:<factura>, 38_lote2_nc_business.py) por este importe, y
    su factura; o (None, None). Se adopta: 08 la concilia como cualquier otra."""
    por_id = {f['id']: f for f in facturas}
    for nc in ncs:
        factura = por_id.get(nc['reversed_entry_id'][0]) if nc['reversed_entry_id'] else None
        if (factura and nc['state'] == 'posted'
                and nc.get('ref') == f"{NC_PREFIX}BARRIDO:{factura['name']}"
                and abs(a_float(nc['amount_total']) - r['total']) <= TOLERANCIA_TOTAL):
            return nc, factura
    return None, None


def linea_servicio(cat, codigo, nombre, total, cuenta, impuesto):
    """Una linea de servicio (envio o bonificacion) por un importe con IVA."""
    base = round(total / 1.16, 2)
    return (0, 0, {'product_id': cat['producto'][codigo]['id'],
                   'product_uom_id': cat['producto'][codigo]['uom_id'][0],
                   'name': nombre, 'quantity': 1, 'price_unit': base,
                   'tax_ids': [(6, 0, impuesto)], 'account_id': cuenta}), round(base * 1.16, 2)


def impuesto_de_la_factura(odoo, lineas, factura):
    """El IVA de la NC es el de su factura (regla 2.C del Playbook, correo de
    Jero del 1-dic-2026): IVA al cobro (209.01.001) si la factura lo trae, y el
    38 (208.01.001) si es anterior al cambio. Asi la NC revierte exactamente lo
    que hizo la factura. Devuelve (ids, None) o (None, motivo)."""
    juegos = {tuple(sorted(l['tax_ids'])) for l in lineas if l['tax_ids']}
    if len(juegos) != 1:
        return None, (f"IMPUESTO_FACTURA: {factura['name']} trae {len(juegos)} juegos de impuestos "
                      f"en sus lineas; no se puede replicar")
    ids = list(next(iter(juegos)))
    taxes = odoo.execute_kw('account.tax', 'read', [ids],
                            {'fields': ['amount', 'type_tax_use', 'amount_type']})
    if len(taxes) != 1 or taxes[0]['type_tax_use'] != 'sale' or float(taxes[0]['amount']) != 16:
        return None, (f"IMPUESTO_FACTURA: el impuesto de {factura['name']} no es un IVA 16% de "
                      f"venta; no se puede replicar")
    return ids, None


def repartir_por_factura(r, factura, facturado):
    """La factura dice cuanto pago el cliente por la pieza devuelta: ese es el
    importe de la NC y el resto del reembolso es promocion de Amazon (cero si
    la pieza se facturo a precio de lista). Ajusta r y devuelve True, o False
    si la promocion de la orden no explica la diferencia."""
    if r['promo_orden'] is None or r['canal'] == 'B2B' or r['envio'] > 0.01:
        return False
    de_amazon = round(r['reembolso'] - facturado, 2)
    if (de_amazon < -TOLERANCIA_TOTAL or de_amazon > r['promo_orden'] + TOLERANCIA_TOTAL
            or facturado > factura.get('por_acreditar', 0.0) + TOLERANCIA_TOTAL):
        return False
    if de_amazon <= TOLERANCIA_TOTAL:
        de_amazon = 0.0
    r['promo'] = de_amazon
    r['total'] = r['producto'] = round(r['reembolso'] - de_amazon, 2)
    r['reparto_factura'] = True
    return True


def guardar_reparto(db_conn, r):
    """08 lee la parte de Amazon de raw_json: se guarda antes de crear la NC."""
    cursor = db_conn.cursor()
    cursor.execute(f"""
        UPDATE {TBL_REFUNDS}
        SET raw_json = JSON_SET(raw_json, '$.clasificacion.promo', CAST(%s AS JSON))
        WHERE id = %s""", (json.dumps({'cliente': r['total'], 'amazon': r['promo'],
                                       'orden': r['promo_orden'], 'por_factura': True}), r['id']))
    db_conn.commit()
    cursor.close()


def armar_lineas(odoo, r, factura, cat):
    """Devuelve (comandos, total_estimado) o (None, motivo)."""
    tipo = r['refund_type']
    cuenta = cat['cuenta'][CUENTA_INGRESO[tipo]]
    lineas = odoo.execute_kw('account.move.line', 'search_read',
                             [[('move_id', '=', factura['id']), ('display_type', '=', 'product')]],
                             {'fields': ['product_id', 'name', 'quantity', 'price_unit', 'discount',
                                         'product_uom_id', 'price_total', 'tax_ids']})
    impuesto, problema = impuesto_de_la_factura(odoo, lineas, factura)
    if problema:
        return None, problema

    if tipo == 'C':
        linea, total = linea_servicio(cat, PRODUCTO_BONIFICACION,
                                      f"{PRODUCTO_BONIFICACION}-{r['mkp_order_id']}", r['total'],
                                      cuenta, impuesto)
        return [linea], total
    if r['solo_envio']:
        linea, total = linea_servicio(cat, PRODUCTO_ENVIO,
                                      f"Reembolso de envio {r['mkp_order_id']}", r['total'],
                                      cuenta, impuesto)
        return [linea], total

    def comando(l, q):
        return (0, 0, {'product_id': l['product_id'][0] if l['product_id'] else False,
                       'product_uom_id': l['product_uom_id'][0] if l['product_uom_id'] else False,
                       'name': l['name'], 'quantity': q, 'price_unit': l['price_unit'],
                       'discount': l['discount'], 'tax_ids': [(6, 0, l['tax_ids'])],
                       'account_id': cuenta})

    def total_de(sel):
        return round(sum(a_float(l['price_total']) * q / l['quantity'] for l, q in sel if l['quantity']), 2)

    # Reembolso por el total de la factura: sus mismas lineas (producto y envio).
    if abs(a_float(factura['amount_total']) - r['total']) <= TOLERANCIA_TOTAL:
        elegidas = [(l, l['quantity']) for l in lineas]
        return [comando(l, q) for l, q in elegidas], total_de(elegidas)

    # Reembolso menor: las lineas del SKU devuelto, que deben dar el producto
    # reembolsado, y el envio reembolsado en su propia linea.
    productos = odoo.execute_kw('product.product', 'read',
                                [[l['product_id'][0] for l in lineas if l['product_id']]],
                                {'fields': ['default_code']})
    sku = {p['id']: (p['default_code'] or '').strip().upper() for p in productos}
    pedido = {}
    for p in r['raw'].get('piezas') or []:
        clave = (p.get('sku') or '').strip().upper()
        pedido[clave] = pedido.get(clave, 0) + (p.get('cantidad') or 1)
    elegidas = []
    for l in lineas:
        codigo = sku.get(l['product_id'][0]) if l['product_id'] else None
        if codigo in pedido and pedido[codigo] > 0:
            qty = min(pedido[codigo], l['quantity'])
            pedido[codigo] -= qty
            elegidas.append((l, qty))
    if not elegidas:
        return None, (f"DIFERENCIA_SIN_EXPLICACION: la factura {factura['name']} no tiene el "
                      f"SKU devuelto ({', '.join(pedido) or 'sin SKU'})")
    if (abs(total_de(elegidas) - r['producto']) > TOLERANCIA_TOTAL
            and not repartir_por_factura(r, factura, total_de(elegidas))):
        return None, (f"DIFERENCIA_SIN_EXPLICACION: las lineas del SKU en {factura['name']} dan "
                      f"{total_de(elegidas):,.2f} y el producto reembolsado es {r['producto']:,.2f}")
    comandos, total = [comando(l, q) for l, q in elegidas], total_de(elegidas)
    if r['envio'] > 0.01:
        linea, total_envio = linea_servicio(cat, PRODUCTO_ENVIO,
                                            f"Reembolso de envio {r['mkp_order_id']}", r['envio'],
                                            cuenta, impuesto)
        comandos.append(linea)
        total += total_envio
    return comandos, round(total, 2)


def factura_no_apta(factura, es_b2b):
    """La NC solo se publica contra una factura publicada y con CFDI (correo de
    Jero, 9-dic-2026). Business siempre trae el UUID de Amazon; la regular, en
    produccion (en pruebas el timbrado esta apagado). Devuelve la causa o None."""
    if factura['state'] != 'posted':
        return (f"FACTURA_NO_PUBLICADA: {factura['name']} esta en {factura['state']}; "
                f"la NC espera a que se publique")
    if (es_b2b or DO_STAMPING) and not factura['l10n_mx_edi_cfdi_uuid']:
        return (f"FACTURA_SIN_CFDI: {factura['name']} no tiene UUID; la NC espera a que se "
                f"{'vincule el CFDI de Amazon' if es_b2b else 'timbre'}")
    return None


def costos_de_factura(odoo, factura):
    """Lineas de costo (cogs) de la factura por producto: ({producto: linea
    del puente (Haber)}, {producto: linea del gasto (Debe)})."""
    de_factura = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', '=', factura['id']), ('display_type', '=', 'cogs')]],
        {'fields': ['product_id', 'account_id', 'debit', 'credit', 'quantity'], 'order': 'id asc'})
    puente, gasto = {}, {}
    for l in de_factura:
        if not l['product_id'] or not l['quantity']:
            continue
        destino = puente if l['credit'] > 0 else gasto
        destino.setdefault(l['product_id'][0], l)
    return puente, gasto


def desglose(odoo, r, factura, comandos, total, cat):
    """Columnas para Finanzas (correo de Jero, 9-dic-2026), calculadas de las
    lineas armadas: cuenta de ingreso, impuesto, base e IVA, y la cuenta y el
    importe del costo que lineas_de_costo copiara de la factura."""
    tipo = r['refund_type']
    base = round(sum(v['quantity'] * v['price_unit'] * (1 - (v.get('discount') or 0) / 100.0)
                     for _, _, v in comandos), 2)
    ids = tuple(sorted({t for _, _, v in comandos for t in v['tax_ids'][0][2]}))
    if ids not in cat['impuestos']:
        cat['impuestos'][ids] = ', '.join(t['name'] for t in odoo.execute_kw(
            'account.tax', 'read', [list(ids)], {'fields': ['name']}))
    fila = {'cuenta_ingreso': CUENTA_INGRESO[tipo], 'impuesto': cat['impuestos'][ids],
            'base': base, 'iva': round(total - base, 2)}
    if tipo == 'C' or r['solo_envio']:
        fila.update({'cuenta_costo': 'sin costo', 'costo_importe': 0.0})
        return fila
    puente, gasto = costos_de_factura(odoo, factura)
    importe, cuentas = 0.0, set()
    for _, _, v in comandos:
        p = v['product_id']
        if p in puente and p in gasto:
            importe += round(a_float(puente[p]['credit']) / a_float(puente[p]['quantity'])
                             * a_float(v['quantity']), 2)
            cuentas.add(ACCOUNT_DEV_TRANSITO if tipo == 'B'
                        else puente[p]['account_id'][1].split(' ')[0])
    fila.update({'cuenta_costo': ', '.join(sorted(cuentas)) or 'sin costo en la factura',
                 'costo_importe': round(importe, 2)})
    return fila


# =============================================================================
# ODOO: ESCRITURAS
# =============================================================================

def lineas_de_costo(odoo, nc_id, factura, r, cat):
    """Lineas de costo (cogs) de la NC en borrador, copiadas de la factura:
    el mismo costo unitario por la cantidad que acredita la NC, como lo haria
    Odoo con reversed_entry_id. A: contra la cuenta puente de la factura
    (205.06.003); B: a la 107.06.001; C y solo envio: sin costo. Devuelve los
    comandos (0, 0, vals) para line_ids."""
    if r['refund_type'] == 'C' or r['solo_envio']:
        return []
    puente, gasto = costos_de_factura(odoo, factura)
    nc_lineas = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', '=', nc_id), ('display_type', '=', 'product')]],
        {'fields': ['product_id', 'quantity', 'name']})
    comandos = []
    for l in nc_lineas:
        p = l['product_id'][0] if l['product_id'] else None
        if p not in puente or p not in gasto:
            continue
        unitario = a_float(puente[p]['credit']) / a_float(puente[p]['quantity'])
        importe = round(unitario * a_float(l['quantity']), 2)
        if importe <= 0:
            continue
        cuenta = (cat['cuenta'][ACCOUNT_DEV_TRANSITO] if r['refund_type'] == 'B'
                  else puente[p]['account_id'][0])
        comun = {'display_type': 'cogs', 'product_id': p, 'quantity': l['quantity'],
                 'name': (l['name'] or '')[:64], 'partner_id': factura['partner_id'][0]}
        comandos += [(0, 0, dict(comun, account_id=cuenta, debit=importe, credit=0)),
                     (0, 0, dict(comun, account_id=gasto[p]['account_id'][0], debit=0, credit=importe))]
    return comandos


def ajustar_costo(odoo, r, nc_id, factura_id, cat):
    """Deja el costo de la NC donde pide Finanzas. Devuelve el texto del estado."""
    tipo = r['refund_type']
    if tipo == 'C':
        return 'SIN_COSTO (bonificacion)'
    if r['solo_envio']:
        return 'SIN_COSTO (reembolso de solo envio)'
    cuenta_205 = cat['cuenta'][ACCOUNT_MERC_NO_ENVIADA]
    cuenta_107 = cat['cuenta'][ACCOUNT_DEV_TRANSITO]
    try:
        de_nc = odoo.execute_kw('account.move.line', 'search_read',
                                [[('move_id', '=', nc_id), ('display_type', '=', 'cogs'),
                                  ('account_id', 'in', [cuenta_205, cuenta_107])]],
                                {'fields': ['id', 'reconciled', 'account_id']})
        if not de_nc:
            return 'SIN_COSTO (la NC no genero costo)'
        en_205 = [l['id'] for l in de_nc if l['account_id'][0] == cuenta_205]

        if tipo == 'B':
            # lineas_de_costo lo deja en la 107.06.001 desde el borrador.
            return (f"EN {ACCOUNT_DEV_TRANSITO}" if not en_205
                    else f"REVISAR: el costo quedo en {ACCOUNT_MERC_NO_ENVIADA}")

        # Tipo A: no hubo salida, la 205.06.003 de la factura sigue abierta.
        # Se concilia aqui (no es CxC: no genera base de flujo).
        if all(l['reconciled'] for l in de_nc):
            return 'CONCILIADO con la factura'
        de_factura = odoo.execute_kw('account.move.line', 'search',
                                     [[('move_id', '=', factura_id), ('account_id', '=', cuenta_205),
                                       ('reconciled', '=', False)]])
        if not de_factura:
            return (f"ABIERTO: la {ACCOUNT_MERC_NO_ENVIADA} de la factura ya estaba "
                    f"conciliada (hubo salida de almacen)")
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', en_205 + de_factura)
        final = odoo.execute_kw('account.move.line', 'read', [en_205], {'fields': ['reconciled']})
        return ('CONCILIADO con la factura' if all(l['reconciled'] for l in final)
                else 'PARCIAL: quedo residuo contra la factura')
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def cuadrar_iva_con_egreso(odoo, nc_id, egreso):
    """NC de Business: iguala el IVA del borrador al CFDI de egreso de Amazon,
    como cuadrar_con_cfdi() de 01 con la factura. Odoo calcula el IVA por
    linea y Amazon por comprobante: pueden diferir un centavo. Solo se toca la
    linea de IVA y solo si la base coincide y la diferencia es de centavos.
    Devuelve el ajuste aplicado al IVA (0.0 si no hubo)."""
    total, iva = round(a_float(egreso['total']), 2), round(a_float(egreso['iva']), 2)
    base = round(a_float(egreso['subtotal']) - a_float(egreso['discount']), 2)
    nc = odoo.execute_kw('account.move', 'read', [[nc_id]],
                         {'fields': ['amount_untaxed', 'amount_tax', 'amount_total']})[0]
    dif = round(total - a_float(nc['amount_total']), 2)
    if dif == 0 or iva <= 0:
        return 0.0
    if (abs(dif) > TOLERANCIA_B2B * 2 or round(a_float(nc['amount_untaxed']), 2) != base
            or round(iva - a_float(nc['amount_tax']), 2) != dif):
        return 0.0
    lineas_iva = odoo.execute_kw('account.move.line', 'search_read',
                                 [[('move_id', '=', nc_id), ('display_type', '=', 'tax')]],
                                 {'fields': ['id', 'balance']})
    if len(lineas_iva) != 1:
        return 0.0
    # En una NC el IVA es un cargo: balance positivo.
    nuevo = round(a_float(lineas_iva[0]['balance']) + dif, 2)
    odoo.execute_kw('account.move', 'write', [[nc_id], {'line_ids': [(1, lineas_iva[0]['id'], {
        'amount_currency': nuevo, 'balance': nuevo})]}])
    return dif


def ligar_a_so(odoo, nc_id, factura_id, r):
    """Liga las lineas de la NC a su linea de venta para que la NC aparezca en
    la SO, cobrada o no la factura (correo de Jero, 1-dic-2026). Se hace con la
    NC ya publicada, como religar_kits() de 01: el asiento no cambia (el costo
    ya salio de la factura) y la SO ve la NC.

    Cada linea va a la linea de venta de su mismo producto en la factura. La
    bonificacion (BON_SRV) y el envio sin linea propia van a la del SKU
    devuelto. Efecto en Odoo: la SO baja su cantidad facturada en lo que la NC
    acredita (una bonificacion cuenta como 1 unidad). Devuelve el texto."""
    de_nc = odoo.execute_kw('account.move.line', 'search_read',
                            [[('move_id', '=', nc_id), ('display_type', '=', 'product')]],
                            {'fields': ['id', 'product_id', 'sale_line_ids']})
    sueltas = [l for l in de_nc if not l['sale_line_ids']]
    if not sueltas:
        return 'LIGADA a la SO'
    de_factura = odoo.execute_kw('account.move.line', 'search_read',
                                 [[('move_id', '=', factura_id), ('display_type', '=', 'product'),
                                   ('sale_line_ids', '!=', False)]],
                                 {'fields': ['product_id', 'sale_line_ids']})
    if not de_factura:
        return 'SIN_LIGA: la factura no esta ligada a la SO'
    por_producto = {l['product_id'][0]: l['sale_line_ids'][0] for l in de_factura if l['product_id']}
    codigos = {p['id']: (p['default_code'] or '').strip().upper() for p in odoo.execute_kw(
        'product.product', 'read', [list(por_producto)], {'fields': ['default_code']})}
    skus = {(p.get('sku') or '').strip().upper() for p in r['raw'].get('piezas') or []}
    del_sku = next((sl for pid, sl in por_producto.items()
                    if codigos.get(pid) in skus and codigos.get(pid) != PRODUCTO_ENVIO),
                   next((sl for pid, sl in por_producto.items()
                         if codigos.get(pid) != PRODUCTO_ENVIO), None))
    for l in sueltas:
        destino = (por_producto.get(l['product_id'][0]) if l['product_id'] else None) or del_sku
        if not destino:
            continue
        try:
            odoo.execute_kw('account.move.line', 'write', [[l['id']], {'sale_line_ids': [(4, destino)]}])
        except Exception as e:
            log.warning(f"No se pudo ligar a la SO la linea {l['id']} de la NC {nc_id}: {e}")
    quedan = odoo.execute_kw('account.move.line', 'search_count',
                             [[('id', 'in', [l['id'] for l in sueltas]), ('sale_line_ids', '=', False)]])
    return 'LIGADA a la SO' if not quedan else f"SIN_LIGA: {quedan} linea(s) sin ligar"


def timbrar(odoo, move_id, etiqueta):
    """Igual que en 01: decide el UUID que queda en el documento, no la llamada."""
    error = None
    try:
        ctx = {'active_model': 'account.move', 'active_ids': [move_id]}
        wiz = odoo.execute_kw('account.move.send.wizard', 'create',
                              [{'is_download_only': False}], {'context': ctx})
        odoo.execute_kw('account.move.send.wizard', 'action_send_and_print',
                        [[wiz]], {'context': ctx})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            error = str(e)
    uuid = odoo.execute_kw('account.move', 'read', [[move_id]],
                           {'fields': ['l10n_mx_edi_cfdi_uuid']})[0]['l10n_mx_edi_cfdi_uuid']
    if not uuid:
        error = error or 'el timbrado termino sin UUID'
        log.warning(f"{etiqueta}: fallo el timbrado: {error}")
    return uuid or None, (None if uuid else error)


def postear_log(odoo, nc, r, so, factura, egreso, costo, cobrada):
    """Log de conciliacion (paso 6 del flujo) en la NC, la factura y la SO.
    Texto plano: por XML-RPC el HTML se muestra literal (ver 01)."""
    imp = r['raw'].get('importes') or {}
    lib = r['raw'].get('liberacion') or {}
    lineas = [
        "Nota de credito por devolucion de Amazon (07_loader_amz_credit_notes.py)",
        f"Orden: {r['mkp_order_id']} | SO: {so['name']}",
        f"Refund ID: {r['raw'].get('refund_id') or r['mp_refund_id']}",
        f"Tipo {r['refund_type']} | {'Business' if egreso else 'regular'} | {r['ml_transaction_type']}",
        f"Reembolso de Amazon: {r['reembolso']:,.2f}"
        + (f" = {r['total']:,.2f} del cliente + {r['promo']:,.2f} de promocion de Amazon "
           f"(revierte el AUTOPROMO)" if r['promo'] else '')
        + f" (NC: producto {r['producto']:,.2f}, envio {r['envio']:,.2f}) | "
          f"NC: {a_float(nc['amount_total']):,.2f}",
        f"Settlement: {lib.get('settlement_id') or 'aun retenido por Amazon'}",
        f"Factura de origen: {factura['name']} | UUID {factura['l10n_mx_edi_cfdi_uuid'] or 'n/d'} | "
        f"{'ya cobrada' if cobrada else 'sin cobrar'} al registrar la NC",
        f"NC: {nc['name']} | UUID {nc['l10n_mx_edi_cfdi_uuid'] or 'sin timbrar'} | se publica sin "
        f"conciliar: 08 la concilia con el reverso del cobro o con su factura",
        f"Costo: {costo}",
    ]
    if egreso:
        lineas.append(f"CFDI de egreso de Amazon Business {egreso['series']}-{egreso['folio']}. "
                      f"No se adjunta XML ni se timbra.")
    cuerpo = '\n'.join(lineas)
    for modelo, rid in (('account.move', nc['id']), ('account.move', factura['id']),
                        ('sale.order', so['id'])):
        try:
            odoo.execute_kw(modelo, 'message_post', [rid],
                            {'body': cuerpo, 'message_type': 'comment'})
        except Exception as e:
            log.warning(f"No se pudo postear el log en {modelo} {rid}: {e}")


def procesar(odoo, db_conn, r, cat, resultados):
    """Una devolucion -> una NC. Devuelve el estado final."""
    es_b2b = r['canal'] == 'B2B'
    etiqueta = (f"{r['mkp_order_id']} [{r['refund_type']}/{r['canal']}"
                f"{'/envio' if r['solo_envio'] else ''}]")
    fila = {'order_id': r['mkp_order_id'], 'refund_id': r['mp_refund_id'],
            'tipo': r['refund_type'], 'canal': r['canal'], 'solo_envio': int(r['solo_envio']),
            'so': r['odoo_so_name'], 'so_estado': '', 'factura': '', 'factura_estado': '',
            'factura_uuid': '', 'factura_total': '', 'factura_debe': '',
            'factura_cobrada': '', 'reembolso_amazon': r['reembolso'], 'promo_amazon': r['promo'],
            'producto': r['producto'], 'envio': r['envio'], 'nc': '', 'nc_total': '', 'diferencia': '', 'fecha': '',
            'cuenta_ingreso': '', 'impuesto': '', 'base': '', 'iva': '',
            'cuenta_costo': '', 'costo_importe': '', 'relacion_cfdi': '',
            'uuid': '', 'timbre': '', 'costo': '', 'so_ligada': '', 'ajuste_iva': '',
            'estado': '', 'causa': '',
            'settlement_reembolso': (r['raw'].get('liberacion') or {}).get('settlement_id') or '',
            'conciliacion_08': '', 'reverso_settlement': '', 'reverso_fecha': '', 'motivo_08': '',
            'liga': ''}
    resultados.append(fila)
    if r['refund_type'] == 'B' and not r['solo_envio'] and not cat['posicion_b']:
        fila['estado'] = 'CLASSIFIED'
        fila['causa'] = f"falta la posicion fiscal '{POSICION_FISCAL_B}'"
        if not DRY_RUN:
            actualizar(db_conn, r['id'], 'CLASSIFIED', error_log=fila['causa'])
        return 'CLASSIFIED'

    def cerrar(status, motivo=None, **kw):
        if not DRY_RUN:
            actualizar(db_conn, r['id'], status, error_log=motivo, **kw)
        fila['estado'], fila['causa'] = status, motivo or ''
        nivel = log.info if status.startswith('ODOO_NC') else log.warning
        nivel(f"{etiqueta}: {status}{' - ' + motivo if motivo else ''}")
        return status

    so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', r['odoo_so_name'])]],
                         {'fields': ['id', 'name', 'state', 'team_id', 'invoice_ids'], 'limit': 1})
    if not so:
        return cerrar('NO_SO', f"SIN_SO: la SO {r['odoo_so_name']} no existe en Odoo")
    so = so[0]
    fila['so_estado'] = so['state']

    facturas, ncs = facturas_y_nc(odoo, so)
    ids = {f['id'] for f in facturas}
    ncs += [nc for nc in NC_EN_SECO if nc['reversed_entry_id'][0] in ids]
    del_barrido, su_factura = nc_del_barrido(r, facturas, ncs)
    if del_barrido:
        fila.update({'factura': su_factura['name'], 'nc': del_barrido['name'],
                     'nc_total': a_float(del_barrido['amount_total']),
                     'diferencia': round(a_float(del_barrido['amount_total']) - r['total'], 2),
                     'costo': 'el que registro el barrido'})
        log.info(f"{etiqueta}: el barrido ya emitio {del_barrido['name']} contra "
                 f"{su_factura['name']}; se adopta para que 08 la concilie.")
        return cerrar('ODOO_NC_POSTED', factura=su_factura, nc=del_barrido)
    factura, problema, alerta = elegir_factura(r, facturas, ncs, es_b2b)
    ya = nc_de_finanzas(r, facturas, ncs, factura) if r['sin_billing'] else None
    if ya:
        return cerrar('NC_FINANZAS', f"YA_TIENE_NC: {ya['name']} de Finanzas contra "
                                     f"{ya['reversed_entry_id'][1]}")
    if problema:
        return cerrar(*problema)
    if alerta:
        log.warning(f"{etiqueta}: {alerta}")
    cobrada = a_float(factura['amount_residual']) < a_float(factura['amount_total']) - 0.01
    fila.update({'factura': factura['name'], 'factura_total': a_float(factura['amount_total']),
                 'factura_cobrada': 'si' if cobrada else 'no',
                 'factura_debe': a_float(factura['amount_residual']),
                 'factura_estado': factura['state'],
                 'factura_uuid': factura['l10n_mx_edi_cfdi_uuid'] or ''})

    # Ninguna NC contra una factura en borrador o sin CFDI (correo de Jero,
    # 9-dic-2026): espera en CLASSIFIED y se reintenta en la corrida siguiente.
    problema_factura = factura_no_apta(factura, es_b2b)
    if problema_factura:
        return cerrar('CLASSIFIED', problema_factura, factura=factura)

    egreso = None
    if es_b2b:
        if not cat['diario'][DIARIO_B2B]:
            return cerrar('CLASSIFIED', f"falta el diario {DIARIO_B2B} de Amazon Business")
        egreso = leer_egreso(db_conn, r['egreso_uuid'])
        if not egreso or egreso['cancellation_date'] or egreso['status'] != 'AUTHORIZED':
            return cerrar('MANUAL_REVIEW', f"EGRESO_NO_VIGENTE: CFDI {r['egreso_uuid']} "
                                           f"cancelado o inexistente en amz_b2b_invoices")

    comandos, estimado = armar_lineas(odoo, r, factura, cat)
    if comandos is None:
        return cerrar('MANUAL_REVIEW', estimado, factura=factura)
    if r.get('reparto_factura'):
        fila['promo_amazon'] = r['promo']
        log.info(f"{etiqueta}: la factura {factura['name']} da {r['total']:,.2f} por la pieza; "
                 f"promocion de Amazon {r['promo']:,.2f}")
        if not DRY_RUN:
            guardar_reparto(db_conn, r)
    fila.update(desglose(odoo, r, factura, comandos, estimado, cat))

    # La NC va en la misma CxC que su factura, para conciliarse con ella o con
    # su reverso: la de Amazon o, en las facturas del portal anteriores al
    # 1-dic, la 105.01.001 donde ya se cobraron (correo de Jero, 8-dic-2026).
    cxc_factura = odoo.execute_kw(
        'account.move.line', 'search_read',
        [[('move_id', '=', factura['id']), ('account_type', '=', 'asset_receivable')]],
        {'fields': ['account_id'], 'limit': 1})
    permitidas = {cat['cuenta'][ACCOUNT_AMAZON_CXC], cat['cuenta'][ACCOUNT_CXC_PORTAL]}
    if not cxc_factura or cxc_factura[0]['account_id'][0] not in permitidas:
        cuenta = cxc_factura[0]['account_id'][1].split(' ')[0] if cxc_factura else 'sin CxC'
        return cerrar('MANUAL_REVIEW', f"CXC_INCORRECTA: la factura {factura['name']} esta en la "
                                       f"{cuenta}, no en la {ACCOUNT_AMAZON_CXC} ni en la "
                                       f"{ACCOUNT_CXC_PORTAL}", factura=factura)
    cuenta_cxc = cxc_factura[0]['account_id'][0]

    fecha = str(egreso['date'])[:10] if es_b2b else ahora_cdmx().strftime('%Y-%m-%d')
    relacion = (egreso['relacion'] or '03') if es_b2b else '01'
    diario = DIARIO_B2B if es_b2b else DIARIO[r['refund_type']]
    vals = {
        'ref': r['ref'],
        'move_type': 'out_refund',
        'journal_id': cat['diario'][diario],
        'partner_id': factura['partner_id'][0],
        'invoice_origin': so['name'],
        'invoice_date': fecha,
        'date': fecha,
        'invoice_line_ids': comandos,
        'team_id': so['team_id'][0] if so['team_id'] else False,
        'l10n_mx_edi_usage': (egreso['receiver_cfdi_key'] or 'G02') if es_b2b else 'S01',
        'l10n_mx_edi_payment_policy': 'PUE',
    }
    if es_b2b:
        vals['name'] = f"{egreso['series']}-{egreso['folio']}"
    if r['refund_type'] == 'B' and not r['solo_envio'] and cat['posicion_b']:
        vals['fiscal_position_id'] = cat['posicion_b']
    if factura['l10n_mx_edi_payment_method_id']:
        vals['l10n_mx_edi_payment_method_id'] = factura['l10n_mx_edi_payment_method_id'][0]
    if factura['l10n_mx_edi_cfdi_uuid']:
        vals['l10n_mx_edi_cfdi_origin'] = f"{relacion}|{factura['l10n_mx_edi_cfdi_uuid']}"
    fila.update({'nc_total': estimado, 'diferencia': round(estimado - r['total'], 2), 'fecha': fecha,
                 'relacion_cfdi': vals.get('l10n_mx_edi_cfdi_origin', ''),
                 'uuid': egreso['uuid'] if es_b2b else ''})

    # --- REVALIDACION FAIL-CLOSED: si esta lectura falla, no se crea ---
    # La NC previa por su ref y la factura: publicada y con CFDI al momento.
    try:
        previas = buscar_nc_previa(odoo, r['ref'], egreso['uuid'] if es_b2b else None)
        vigente = odoo.execute_kw('account.move', 'read', [[factura['id']]],
                                  {'fields': ['name', 'state', 'l10n_mx_edi_cfdi_uuid']})
    except Exception as e:
        return cerrar('CLASSIFIED', f"no se pudo revalidar en Odoo, no se crea: {e}")
    problema_factura = factura_no_apta(vigente[0], es_b2b) if vigente else 'FACTURA_NO_PUBLICADA: ya no existe'
    if problema_factura and not previas:
        return cerrar('CLASSIFIED', problema_factura, factura=factura)
    if previas and previas[0]['state'] != 'posted':
        return cerrar('ERROR', f"NC_EN_BORRADOR: {previas[0]['name'] or previas[0]['id']} ya "
                               f"existe para {r['ref']}; publicarla o borrarla a mano",
                      factura=factura, nc=previas[0])

    if DRY_RUN:
        fila['nc'] = previas[0]['name'] if previas else vals.get('name', f"(nueva en {diario})")
        fila['estado'] = 'ADOPTARIA' if previas else 'CREARIA'
        fila['causa'] = alerta or ''
        if not previas:
            NC_EN_SECO.append({'reversed_entry_id': [factura['id']], 'amount_total': estimado,
                               'state': 'posted'})
        log.info(f"{etiqueta}: {fila['estado']} | factura {factura['name']} "
                 f"{a_float(factura['amount_total']):,.2f} | NC {estimado:,.2f} en {diario} "
                 f"con {len(comandos)} linea(s), fecha {fecha}")
        return fila['estado']

    adoptada = bool(previas)
    if adoptada:
        nc_id = previas[0]['id']
        log.info(f"{etiqueta}: ya existia {previas[0]['name']}; se adopta.")
    else:
        try:
            nc_id = odoo.execute_kw('account.move', 'create', [vals])
        except OdooWriteUncertain as e:
            log.warning(f"{etiqueta}: create incierto, se busca por ref ({e})")
            encontrada = buscar_nc_previa(odoo, r['ref'])
            if not encontrada:
                return cerrar('ERROR', f"WRITE_UNCERTAIN en create: {e}", sumar_retry=True)
            nc_id = encontrada[0]['id']
        except xmlrpc.client.Fault as e:
            return cerrar('ERROR', f"Odoo rechazo el create: {e.faultString[:400]}", sumar_retry=True)

        # La CxC de la NC es la de su factura: solo asi se concilian entre si
        # o con el reverso. Y el costo, copiado de la factura (ver docstring).
        cxc_nc = odoo.execute_kw(
            'account.move.line', 'search',
            [[('move_id', '=', nc_id), ('account_type', '=', 'asset_receivable')]])
        cambios = {'line_ids': [(1, i, {'account_id': cuenta_cxc}) for i in cxc_nc]
                   + lineas_de_costo(odoo, nc_id, factura, r, cat)}
        if es_b2b:
            cambios['l10n_mx_edi_cfdi_uuid'] = egreso['uuid']
            cambios['narration'] = (f"CFDI de egreso Amazon Business {egreso['series']}-"
                                    f"{egreso['folio']} | UUID {egreso['uuid']}")
        try:
            odoo.execute_kw('account.move', 'write', [[nc_id], cambios],
                            {'context': {'tracking_disable': True}})
        except OdooWriteUncertain as e:
            log.warning(f"{etiqueta}: write incierto de CxC/UUID: {e}")
        if es_b2b:
            fila['ajuste_iva'] = cuadrar_iva_con_egreso(odoo, nc_id, egreso)

        # El borrador tiene que dar el importe esperado antes de publicarse:
        # Business al centavo del XML; regular, el reembolso +-1.00.
        borrador = odoo.execute_kw('account.move', 'read', [[nc_id]],
                                   {'fields': ['amount_total']})[0]
        esperado = a_float(egreso['total']) if es_b2b else r['total']
        tolerancia = 0.005 if es_b2b else TOLERANCIA_TOTAL
        if abs(a_float(borrador['amount_total']) - esperado) > tolerancia:
            odoo.execute_kw('account.move', 'unlink', [[nc_id]])
            return cerrar('MANUAL_REVIEW',
                          f"DIFERENCIA_SIN_EXPLICACION: la NC daba "
                          f"{a_float(borrador['amount_total']):,.2f} y debe ser {esperado:,.2f}. "
                          f"Se borro el borrador.", factura=factura)

        # move_reverse_cancel: Odoo no recalcula el costo copiado de la factura.
        # Sin reversed_entry_id todavia, no la concilia con la factura.
        try:
            odoo.execute_kw('account.move', 'action_post', [[nc_id]],
                            {'context': {'move_reverse_cancel': True}})
        except OdooWriteUncertain as e:
            log.warning(f"{etiqueta}: post incierto, se verifica leyendo: {e}")
        except xmlrpc.client.Fault as e:
            return cerrar('ERROR', f"Fallo el post de la NC {nc_id} (queda en borrador): "
                                   f"{e.faultString[:400]}", sumar_retry=True,
                          factura=factura, nc={'id': nc_id, 'name': None})

    nc = odoo.execute_kw('account.move', 'read', [[nc_id]],
                         {'fields': ['id', 'name', 'state', 'amount_total', 'invoice_date',
                                     'l10n_mx_edi_cfdi_uuid', 'reversed_entry_id']})[0]
    if nc['state'] != 'posted':
        return cerrar('ERROR', f"la NC {nc_id} no quedo publicada (estado {nc['state']})",
                      sumar_retry=True, factura=factura, nc=nc)
    if es_b2b and nc['name'] != vals['name'] and not adoptada:
        log.warning(f"{etiqueta}: la NC quedo como {nc['name']} y debe ser {vals['name']}.")
    if not nc['reversed_entry_id']:
        # Ya publicada: la liga a la factura no dispara la conciliacion.
        try:
            odoo.execute_kw('account.move', 'write', [[nc_id], {'reversed_entry_id': factura['id']}])
        except Exception as e:
            log.warning(f"{etiqueta}: no se pudo ligar la NC a la factura (reversed_entry_id): {e}")

    costo = ajustar_costo(odoo, r, nc_id, factura['id'], cat)
    fila['so_ligada'] = ligar_a_so(odoo, nc_id, factura['id'], r)

    timbre, error_timbre = ('AMAZON' if es_b2b else 'APAGADO'), None
    if DO_STAMPING and not es_b2b and not nc['l10n_mx_edi_cfdi_uuid']:
        uuid, error_timbre = timbrar(odoo, nc_id, etiqueta)
        nc['l10n_mx_edi_cfdi_uuid'] = uuid
        timbre = 'OK' if uuid else 'FALLIDO'

    if not adoptada:
        postear_log(odoo, nc, r, so, factura, egreso, costo, cobrada)

    fila.update({'nc': nc['name'], 'nc_total': a_float(nc['amount_total']),
                 'diferencia': round(a_float(nc['amount_total']) - r['total'], 2),
                 'fecha': nc['invoice_date'], 'uuid': nc['l10n_mx_edi_cfdi_uuid'] or '',
                 'timbre': timbre, 'costo': costo,
                 'liga': f"{ODOO_URL}/odoo/action-account.action_move_out_refund_type/{nc_id}"})
    return cerrar('ODOO_NC_B2B_LINKED' if es_b2b else 'ODOO_NC_POSTED',
                  f"TIMBRADO_FALLIDO: {error_timbre}" if timbre == 'FALLIDO' else alerta,
                  factura=factura, nc=nc,
                  cfdi_uuid=None if es_b2b else (nc['l10n_mx_edi_cfdi_uuid'] or None))


# =============================================================================
# CORRIDA EN SECO: LO QUE HARIA 08
# =============================================================================

def proyectar_08(db_conn, resultados):
    """Corrida en seco: lo que 08 haria hoy con cada NC (correo de Jero,
    9-dic-2026), con su misma regla (decidir) y los mismos datos de la venta:
    contra la factura sin CBMX, reverso en AMAZON SETTLEMENT con el settlement
    del reembolso y la fecha de la NC, o espera con su motivo. Varias NC de una
    factura se aplican en orden contra lo que esta debe."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'm08', os.path.join(_dir, '08_loader_amz_refund_payments.py'))
    m08 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m08)
    filas = [x for x in resultados if x['estado'] in ('CREARIA', 'ADOPTARIA')]
    if not filas:
        return {}
    ventas = m08.ventas_en_amazon(db_conn, {x['order_id'] for x in filas})
    depositos = m08.depositos_de(db_conn, {x['settlement_reembolso'] for x in filas})
    debe_de, conteo = {}, {}
    for x in filas:
        debe = debe_de.setdefault(x['factura'], a_float(x['factura_debe']))
        accion = m08.decidir(ventas[x['order_id']], debe,
                             depositos.get(str(x['settlement_reembolso'])))
        if accion[0] == 'ESPERAR':
            x.update({'conciliacion_08': 'ESPERA: la NC queda abierta',
                      'motivo_08': f"{accion[1]}: {accion[2]}"})
            conteo[accion[1]] = conteo.get(accion[1], 0) + 1
            continue
        resto, partes = a_float(x['nc_total']), []
        if accion[0] == 'APLICAR' and debe > 0.005:
            aplicado = round(min(debe, resto), 2)
            debe_de[x['factura']] = round(debe - aplicado, 2)
            partes.append(f"contra la factura {aplicado:,.2f} sin CBMX")
            resto = round(resto - aplicado, 2)
        clave = 'CONTRA LA FACTURA'
        if resto > 0.005:
            if not x['settlement_reembolso']:
                x.update({'conciliacion_08': ' + '.join(partes + ['ESPERA: el resto queda abierto']),
                          'motivo_08': 'ESPERA_SETTLEMENT: Amazon aun retiene el reembolso'})
                conteo['ESPERA_SETTLEMENT'] = conteo.get('ESPERA_SETTLEMENT', 0) + 1
                continue
            partes.append(f"reverso {resto:,.2f} en AMAZON SETTLEMENT")
            if x['promo_amazon']:
                partes.append(f"AUTOPROMO {x['promo_amazon']:,.2f} en reversa")
            x.update({'reverso_settlement': x['settlement_reembolso'], 'reverso_fecha': x['fecha']})
            clave = 'REVERSO' if partes[0].startswith('reverso') else 'FACTURA + REVERSO'
        x.update({'conciliacion_08': ' + '.join(partes), 'motivo_08': accion[1]})
        conteo[clave] = conteo.get(clave, 0) + 1
    return conteo


def universo(db_conn):
    """Todas las devoluciones de la tabla por estado, para cuadrar el CSV."""
    return leer(db_conn, f"""
        SELECT status, COUNT(*) AS n, COALESCE(SUM(refund_amount), 0) AS importe
        FROM {TBL_REFUNDS} WHERE marketplace = %s GROUP BY status ORDER BY status""",
                (MARKETPLACE,))


# =============================================================================
# CORRIDA
# =============================================================================

def run():
    validar_entorno()
    db_conn = get_db_connection()
    if not DRY_RUN:
        reset_stuck_processing(db_conn)
    pendientes = fetch_clasificadas(db_conn)
    log.info(f"{len(pendientes)} devolucion(es) a procesar"
             f"{' | CORRIDA EN SECO: no se escribe' if DRY_RUN else ''}"
             f"{f' | cuota de pruebas: {QUOTA_TIPO} por tipo/canal' if QUOTA_TIPO and not ORDER_IDS else ''}"
             f" | timbrado: {'ENCENDIDO' if DO_STAMPING else 'APAGADO'}")
    conteo, resultados = {}, []
    if pendientes:
        odoo = OdooModelProxy()
        cat = cargar_catalogos(odoo)
    for r in pendientes:
        if not DRY_RUN and not claim(db_conn, r['id']):
            continue
        try:
            estado = procesar(odoo, db_conn, r, cat, resultados)
        except Exception as e:
            estado = 'ERROR'
            incierta = isinstance(e, OdooWriteUncertain)
            motivo = f"{'WRITE_UNCERTAIN: ' if incierta else ''}{str(e)[:1000]}"
            if not DRY_RUN:
                actualizar(db_conn, r['id'], 'ERROR', error_log=motivo, sumar_retry=True)
            resultados[-1].update({'estado': 'ERROR', 'causa': motivo})
            log.error(f"{r['mkp_order_id']}: {motivo}"
                      f"{' | revisar en Odoo la ref ' + r['ref'] if incierta else ''}")
        clave = (estado, r['refund_type'], r['canal'])
        acc = conteo.setdefault(clave, [0, 0.0])
        acc[0] += 1
        acc[1] += r['total']
    backlog = fetch_backlog(db_conn, {x['refund_id'] for x in resultados})
    proyeccion = proyectar_08(db_conn, resultados) if DRY_RUN and resultados else {}
    total_tabla = universo(db_conn)
    db_conn.close()
    if not resultados and not backlog:
        return

    log.info('')
    log.info(f"{'ESTADO':<20}{'TIPO':<6}{'CANAL':<7}{'N':>5}{'IMPORTE':>16}")
    for (estado, tipo, canal), (n, importe) in sorted(conteo.items()):
        log.info(f"{estado:<20}{tipo:<6}{canal:<7}{n:>5}{importe:>16,.2f}")

    hechas = [x for x in resultados if x['estado'].startswith('ODOO_NC')]
    if hechas:
        log.info('')
        for x in hechas:
            log.info(f"{x['nc']} [{x['tipo']}/{x['canal']}] {x['so']} {x['factura']} | "
                     f"NC {x['nc_total']:,.2f} Amazon {x['reembolso_amazon']:,.2f} "
                     f"dif {x['diferencia']:+,.2f} | costo: {x['costo']}")
    causas = {}
    for b in backlog:
        clave = (b['estado'], causa_corta(b['causa']))
        acc = causas.setdefault(clave, [0, 0.0])
        acc[0] += 1
        acc[1] += b['reembolso_amazon']
    if causas:
        log.info('')
        log.info('BACKLOG (no se registra) en el CSV:')
        for (estado, causa), (n, importe) in sorted(causas.items()):
            log.info(f"  {estado:<26}{causa[:40]:<42}{n:>5}{importe:>14,.2f}")
    if proyeccion:
        log.info('')
        log.info('LO QUE HARIA 08 HOY con las NC de la corrida en seco:')
        for clave, n in sorted(proyeccion.items()):
            log.info(f"  {clave:<40}{n:>6}")
    if total_tabla:
        log.info('')
        log.info(f"UNIVERSO en {TBL_REFUNDS} (cuadre: el CSV trae las {len(resultados)} procesadas "
                 f"y las {len(backlog)} del backlog; lo demas ya tiene NC o no aplica):")
        for t in total_tabla:
            log.info(f"  {t['status']:<26}{t['n']:>6}{a_float(t['importe']):>16,.2f}")
        log.info(f"  {'TOTAL':<26}{sum(t['n'] for t in total_tabla):>6}"
                 f"{sum(a_float(t['importe']) for t in total_tabla):>16,.2f}")

    nombre ='corrida_en_seco_nc' if DRY_RUN else 'lote_nc'
    salida = os.path.join(_dir, f"{nombre}_{datetime.now():%Y%m%d_%H%M}.csv")
    columnas = list(resultados[0].keys()) if resultados else list(backlog[0].keys())
    with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
        writer = csv.DictWriter(fh, fieldnames=columnas)
        writer.writeheader()
        writer.writerows(resultados + backlog)
    log.info(f"Detalle: {salida}")

    atender = sum(n for (estado, _, _), (n, _) in conteo.items()
                  if estado in ('ERROR', 'MANUAL_REVIEW'))
    fallidos = [x['nc'] for x in resultados if x['timbre'] == 'FALLIDO']
    alertas = [x['nc'] for x in resultados
               if x['estado'].startswith('ODOO_NC') and x['causa'].startswith('ALERTA_')]
    if ENTORNO == 'prod' and not DRY_RUN and (atender or fallidos or alertas):
        notify_slack(f":warning: NC Amazon: {atender} devolucion(es) en ERROR / MANUAL_REVIEW"
                     f"{f', {len(fallidos)} NC sin timbrar' if fallidos else ''}"
                     f"{f', {len(alertas)} NC de Business sobre factura mal registrada' if alertas else ''}"
                     f" ({TBL_REFUNDS}).")


if __name__ == '__main__':
    banner('LOADER DE NOTAS DE CREDITO -- AMAZON')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el loader de notas de credito: {e}')
        sys.exit(1)
