"""
Backfill: carga a Odoo (`sale.order.shipping.guide`) las guías históricas de
`tools.shipping_labels` generadas con nuestra API de guías (Amazon Self-Ship,
Coppel Flex y TikTok Bulky). También sirve como red de seguridad: si un script
de guías no pudo registrar el desglose, la siguiente corrida lo completa.

Una guía por caja (tracking) con su costo sin IVA (`guide_cost` = costo con
IVA / 1.16); Odoo calcula el IVA y los totales de la SO. Si una fila no trae
costo por caja, su `shipping_cost` se reparte en partes iguales.

Idempotente por (SO, tracking): una segunda corrida no crea nada.

Variables de entorno:
    GUIDES_ENTORNO      staging (default) | prod
                        staging -> ODOO_TEST_URL / ODOO_TEST_DB (debe ser .dev.odoo.com)
                        prod    -> odoo_urlV18 / odoo_dbV18   (no puede ser .dev.odoo.com)
    GUIDES_DRY_RUN      true (default) | false
    GUIDES_MARKETPLACES Amazon,Coppel,TikTok (default)
    GUIDES_DATE_FROM    YYYY-MM-DD, inclusive (fecha de la guía)
    GUIDES_DATE_TO      YYYY-MM-DD, exclusiva
    GUIDES_ORDER_IDS    órdenes del marketplace separadas por coma (opcional)
    GUIDES_MAX_ORDERS   tope de órdenes a procesar (0 = todas)
    GUIDES_CSV          ruta del CSV de resultado (default: carpeta del script)

Estados por orden en el CSV:
    CREATED / WOULD_CREATE   se crearon (o se crearían en dry-run) guías nuevas
    ALREADY_EXISTS           la SO ya tiene todas sus guías
    NO_SO                    no hay SO en Odoo para la orden
    SO_CANCELADA             solo hay SO canceladas
    SO_DUPLICADA             más de una SO vigente (revisión manual)
    SIN_TRACKING             la fila no trae trackings
    ERROR                    falló el create (ver detalle)
"""

import csv
import logging
import os
import sys
import xmlrpc.client
from collections import OrderedDict, Counter
from datetime import datetime

import dotenv
import mysql.connector

current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.append(current_dir)

from _03_odoo_shipping_guides import (
    labels_from_tracking_json,
    fetch_existing_trackings,
    fetch_product_ids,
    build_guide_vals,
    create_guides,
    odoo_read,
)

dotenv.load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger()

ENTORNO = os.getenv('GUIDES_ENTORNO', 'staging')
DRY_RUN = os.getenv('GUIDES_DRY_RUN', 'true').lower() != 'false'
MARKETPLACES = [m.strip() for m in os.getenv('GUIDES_MARKETPLACES', 'Amazon,Coppel,TikTok').split(',') if m.strip()]
DATE_FROM = os.getenv('GUIDES_DATE_FROM') or None
DATE_TO = os.getenv('GUIDES_DATE_TO') or None
ORDER_IDS = [o.strip() for o in os.getenv('GUIDES_ORDER_IDS', '').split(',') if o.strip()]
MAX_ORDERS = int(os.getenv('GUIDES_MAX_ORDERS', '0') or 0)
CSV_PATH = os.getenv('GUIDES_CSV') or os.path.join(
    current_dir, f"backfill_guias_{ENTORNO}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")

CHUNK_ORDERS = 200  # órdenes por consulta a Odoo

if ENTORNO == 'staging':
    ODOO_URL, ODOO_DB = os.getenv('ODOO_TEST_URL'), os.getenv('ODOO_TEST_DB')
elif ENTORNO == 'prod':
    ODOO_URL, ODOO_DB = os.getenv('odoo_urlV18'), os.getenv('odoo_dbV18')
else:
    raise SystemExit(f"GUIDES_ENTORNO inválido: {ENTORNO}")
ODOO_USER = os.getenv('odoo_user_dataV18')
ODOO_PASSWORD = os.getenv('odoo_password_dataV18')


def check_environment():
    """Candado cruzado: staging solo contra .dev.odoo.com y prod nunca contra él."""
    if not ODOO_URL or not ODOO_DB:
        raise SystemExit(f"Faltan la URL o la base de Odoo para el entorno {ENTORNO}.")
    is_dev = '.dev.odoo.com' in ODOO_URL
    if ENTORNO == 'staging' and not is_dev:
        raise SystemExit(f"ENTORNO=staging pero la URL de Odoo no es de pruebas: {ODOO_URL}")
    if ENTORNO == 'prod' and is_dev:
        raise SystemExit(f"ENTORNO=prod pero la URL de Odoo es de pruebas: {ODOO_URL}")


def connect_to_odoo():
    common = xmlrpc.client.ServerProxy(f'{ODOO_URL}/xmlrpc/2/common')
    uid = common.authenticate(ODOO_DB, ODOO_USER, ODOO_PASSWORD, {})
    if not uid:
        raise SystemExit("Odoo rechazó la autenticación.")
    models = xmlrpc.client.ServerProxy(f'{ODOO_URL}/xmlrpc/2/object', allow_none=True)
    return models, uid


def fetch_label_rows():
    """Filas con guía generada, agrupadas por (marketplace, orden) en orden cronológico."""
    conn = mysql.connector.connect(
        host=os.getenv('DB_HOST'), user=os.getenv('DB_USER'),
        password=os.getenv('DB_PASSWORD'), database=os.getenv('DB_NAME'))
    where = ["label_generated = 1", f"marketplace IN ({', '.join(['%s'] * len(MARKETPLACES))})"]
    params = list(MARKETPLACES)
    if DATE_FROM:
        where.append("COALESCE(label_generated_at, inserted_at) >= %s")
        params.append(DATE_FROM)
    if DATE_TO:
        where.append("COALESCE(label_generated_at, inserted_at) < %s")
        params.append(DATE_TO)
    if ORDER_IDS:
        where.append(f"marketplace_id IN ({', '.join(['%s'] * len(ORDER_IDS))})")
        params.extend(ORDER_IDS)
    query = f"""
        SELECT marketplace, marketplace_id, sku, tracking_number, shipping_cost,
               COALESCE(label_generated_at, inserted_at) AS fecha_guia
        FROM tools.shipping_labels
        WHERE {' AND '.join(where)}
        ORDER BY fecha_guia, marketplace_id, id
    """
    cursor = conn.cursor(dictionary=True)
    cursor.execute(query, params)
    rows = cursor.fetchall()
    conn.close()

    orders = OrderedDict()
    for row in rows:
        orders.setdefault((row['marketplace'], row['marketplace_id']), []).append(row)
    logger.info(f"tools.shipping_labels: {len(rows)} fila(s), {len(orders)} orden(es).")
    return orders


def find_sale_orders(models, uid, order_ids):
    """{orden_marketplace: [SO]} buscando por channel_order_reference y channel_order_id."""
    records = odoo_read(models, ODOO_DB, uid, ODOO_PASSWORD, 'sale.order', 'search_read',
                        [['|', ('channel_order_reference', 'in', order_ids),
                          ('channel_order_id', 'in', order_ids)]],
                        {'fields': ['id', 'name', 'state', 'channel_order_reference', 'channel_order_id']})
    wanted = set(order_ids)
    found = {}
    for record in records:
        for field in ('channel_order_reference', 'channel_order_id'):
            ref = record.get(field)
            if ref in wanted and record['id'] not in [r['id'] for r in found.get(ref, [])]:
                found.setdefault(ref, []).append(record)
    return found


def resolve_sale_order(candidates):
    """(so, estado): una SO vigente o el motivo por el que no se puede usar."""
    if not candidates:
        return None, 'NO_SO'
    active = [r for r in candidates if r.get('state') != 'cancel']
    if len(active) > 1:
        return None, 'SO_DUPLICADA'
    if not active:
        return None, 'SO_CANCELADA'
    return active[0], None


def process_chunk(models, uid, chunk, writer, stats):
    order_ids = [mid for (_, mid) in chunk]
    sale_orders = find_sale_orders(models, uid, order_ids)

    resolved = {}
    for key, rows in chunk.items():
        candidates = sale_orders.get(key[1], [])
        so, reason = resolve_sale_order(candidates)
        labels = []
        for row in rows:
            labels.extend(labels_from_tracking_json(row['tracking_number'], row['sku'], row['shipping_cost']))
        if so and not labels:
            reason = 'SIN_TRACKING'
        resolved[key] = (so, reason, labels, candidates)

    so_ids = [so['id'] for so, reason, _, _ in resolved.values() if so and not reason]
    existing = fetch_existing_trackings(models, ODOO_DB, uid, ODOO_PASSWORD, so_ids)
    products = fetch_product_ids(models, ODOO_DB, uid, ODOO_PASSWORD,
                                 [l['sku_parent'] for _, r, labels, _ in resolved.values() if not r for l in labels])

    vals_by_order = {}
    for key, (so, reason, labels, _) in resolved.items():
        if so and not reason:
            vals_by_order[key] = build_guide_vals(so['id'], labels, products, existing.get(so['id'], set()))

    outcome = {'created': set(), 'failed': {}}
    if not DRY_RUN:
        all_vals = [v for vals in vals_by_order.values() for v in vals]
        result = create_guides(models, ODOO_DB, uid, ODOO_PASSWORD, all_vals)
        outcome['created'] = set(result['created'])
        outcome['failed'] = {(so_id, tracking): error for so_id, tracking, error in result['failed']}

    for key, (so, reason, labels, candidates) in resolved.items():
        marketplace, order_id = key
        vals = vals_by_order.get(key, [])
        cost = round(sum(float(l['shipping_label_cost'] or 0) for l in labels), 2)
        detail = ''
        if reason:
            status = reason
            if candidates:
                detail = ', '.join(f"{r['name']}({r['state']})" for r in candidates)
        elif not vals:
            status = 'ALREADY_EXISTS'
        elif DRY_RUN:
            status = 'WOULD_CREATE'
        else:
            errors = [outcome['failed'][(v['order_id'], v['tracking_number'])]
                      for v in vals if (v['order_id'], v['tracking_number']) in outcome['failed']]
            status = 'ERROR' if errors else 'CREATED'
            detail = errors[0] if errors else ''
        stats[status] += 1
        writer.writerow({
            'marketplace': marketplace,
            'marketplace_id': order_id,
            'so_name': so['name'] if so else '',
            'status': status,
            'guias_nuevas': len(vals),
            'guias_existentes': len(existing.get(so['id'], set())) if so else 0,
            'costo_con_iva': cost,
            'detalle': detail,
        })


def main():
    check_environment()
    logger.info(f"=== Backfill de guías por caja | entorno={ENTORNO} | dry_run={DRY_RUN} | "
                f"marketplaces={MARKETPLACES} | desde={DATE_FROM} | hasta={DATE_TO} ===")
    models, uid = connect_to_odoo()
    orders = fetch_label_rows()
    if MAX_ORDERS:
        orders = OrderedDict(list(orders.items())[:MAX_ORDERS])

    stats = Counter()
    keys = list(orders.keys())
    with open(CSV_PATH, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            'marketplace', 'marketplace_id', 'so_name', 'status',
            'guias_nuevas', 'guias_existentes', 'costo_con_iva', 'detalle'])
        writer.writeheader()
        for start in range(0, len(keys), CHUNK_ORDERS):
            chunk = OrderedDict((k, orders[k]) for k in keys[start:start + CHUNK_ORDERS])
            try:
                process_chunk(models, uid, chunk, writer, stats)
            except Exception as e:
                # Una lectura falló tras sus reintentos: se registra el lote y se sigue.
                logger.error(f"Lote {start}-{start + len(chunk)} falló: {e}")
                for marketplace, order_id in chunk:
                    stats['ERROR'] += 1
                    writer.writerow({'marketplace': marketplace, 'marketplace_id': order_id,
                                     'status': 'ERROR', 'detalle': f"lote: {e}"})
            handle.flush()
            logger.info(f"Avance: {min(start + CHUNK_ORDERS, len(keys))}/{len(keys)} órdenes | {dict(stats)}")

    logger.info(f"=== Fin. Resumen: {dict(stats)} | CSV: {CSV_PATH} ===")


if __name__ == '__main__':
    main()
