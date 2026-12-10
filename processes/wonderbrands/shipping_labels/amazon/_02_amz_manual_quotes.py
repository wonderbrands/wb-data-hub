"""
Cotización de referencia para las órdenes Amazon SelfShip que Customer Service debe
revisar a mano.

Qué hace
--------
1. Junta las órdenes SelfShip que hoy requieren intervención humana:
     - STATE_MANUAL: `tools.amz_fulfillment_v2_order_state` en MANUAL o ERROR.
     - QUEUE_REJECT: `tools.amz_label_queue` rechazadas por este flujo de guías
       (LIMIT_RATIO_OVERCOME = costo > 21 %, SKU_NOT_SUPPORT = sin etiqueta).
2. Descarta las que ya no necesitan cotización: Amazon las muestra Shipped/Canceled
   o ya tienen guía generada.
3. Cotiza cada una en /live-rates (dirección de somos_reyes.amazon_orders) y guarda
   el top 3 en `tools.amz_manual_quotes`.

El reporte `[Amazon Self & Easy] MANUALES` lo reescribe el proyecto
amazon_fulfillment_v2 (wonderbrands/03_Tools/45_Amazon_fulfillment_v2): su query lee
`tools.amz_manual_quotes` y pone `quote_text` en la columna `cotizaciones`.
Este script NO escribe en Google Sheets.

No genera guías ni modifica amz_label_queue / Odoo / Amazon: solo lee y cotiza.

Variables de entorno
--------------------
    DB_HOST, DB_USER, DB_PASSWORD   (DB_NAME no se usa: se califican las tablas)
    AUTH_USER, AUTH_PASS            credenciales de la API de cotización
    ORIGIN_ZIP                      CP de origen (default 54010)
    AMZ_QUOTE_DRY_RUN               true = cotiza y loguea, NO escribe en la tabla
    AMZ_QUOTE_ORDER_IDS             lista separada por comas: cotiza SOLO esas órdenes
                                    sin importar su estado en Amazon (para pruebas)
    AMZ_QUOTE_LOOKBACK_DAYS         antigüedad máxima del estado MANUAL/ERROR (default 45)
    AMZ_QUOTE_MAX_ORDERS            tope de cotizaciones nuevas por corrida (default 60)
    AMZ_QUOTE_SLEEP_SECONDS         pausa entre llamadas a la API (default 0.3)
    MANUAL_QUOTE_*                  ver _shared/manual_quote.py (TTL, top N, factor IVA)

El precio de /live-rates (`total_price`) YA incluye IVA: MANUAL_QUOTE_IVA_FACTOR = 1.0.
"""

import json
import logging
import os
import re
import sys
import time

import dotenv
import mysql.connector

current_dir = os.path.dirname(os.path.abspath(__file__))
shared_dir = os.path.join(os.path.dirname(current_dir), '_shared')
if shared_dir not in sys.path:
    sys.path.append(shared_dir)

import manual_quote
from _02_automation_run_log import track_run, add, count

dotenv.load_dotenv()

AUTOMATION_ID = 'amz_manual_quotes'  # id en tools.automation_run_log

API_AUTH = (os.getenv('AUTH_USER'), os.getenv('AUTH_PASS'))
API_URL_LIVE_RATES = "https://wonder-site.duckdns.org/live-rates"
ORIGIN_ZIP = os.getenv('ORIGIN_ZIP', '54010')

TABLE = 'tools.amz_manual_quotes'
CHUNK = 300  # ids por consulta IN (...)
AMAZON_CLOSED_STATUSES = ('shipped', 'canceled', 'cancelled')
QUEUE_LABEL_OK_STATUSES = ('LABELS_GENERATED', 'completed')

ORIGIN_STATE = 'STATE_MANUAL'
ORIGIN_QUEUE = 'QUEUE_REJECT'

logging.basicConfig(level=os.getenv('LOG_LEVEL', 'INFO'), format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger()


def _flag(name, default='false'):
    return os.getenv(name, default).strip().lower() in ('1', 'true', 'yes', 'y')


def _int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


DRY_RUN = _flag('AMZ_QUOTE_DRY_RUN')
LOOKBACK_DAYS = _int('AMZ_QUOTE_LOOKBACK_DAYS', 45)
MAX_ORDERS = _int('AMZ_QUOTE_MAX_ORDERS', 60)
SLEEP_SECONDS = _float('AMZ_QUOTE_SLEEP_SECONDS', 0.3)
FORCED_IDS = [x.strip() for x in os.getenv('AMZ_QUOTE_ORDER_IDS', '').split(',') if x.strip()]


# ==========================================
# BASE DE DATOS
# ==========================================
def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv('DB_HOST'), user=os.getenv('DB_USER'),
        password=os.getenv('DB_PASSWORD'), database=os.getenv('DB_NAME') or 'tools',
        connection_timeout=30,
    )


def ensure_table(conn):
    """Crea la tabla si no existe (idempotente). El reporte de v2 depende de ella."""
    cursor = conn.cursor()
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          amazonorderid VARCHAR(40) NOT NULL,
          quote_status  VARCHAR(20) NOT NULL COMMENT 'OK | SIN_COTIZACION',
          reason        VARCHAR(40) DEFAULT NULL COMMENT 'motivo cuando no hay precio',
          quote_text    TEXT NOT NULL COMMENT 'texto para la columna Cotizaciones_CS del reporte MANUALES',
          best_cost     DECIMAL(12,2) DEFAULT NULL COMMENT 'costo c/IVA de la opcion mas barata',
          options_json  JSON DEFAULT NULL COMMENT 'top N opciones: carrier, source, service, cost, boxes',
          origin_set    VARCHAR(30) DEFAULT NULL COMMENT 'STATE_MANUAL | QUEUE_REJECT',
          quoted_at     DATETIME NOT NULL COMMENT 'hora CDMX de la cotizacion',
          updated_at    TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
          PRIMARY KEY (amazonorderid),
          KEY idx_quoted_at (quoted_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """)
    conn.commit()
    cursor.close()


def _chunks(items, size=CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _in_clause(values):
    return ", ".join(["%s"] * len(values))


def fetch_candidates(conn):
    """
    {orderid: {origin, paid_by_buyer, client_data}} con las órdenes SelfShip que
    necesitan intervención humana (aún sin filtrar por estado en Amazon).
    """
    cursor = conn.cursor(dictionary=True)
    candidates = {}

    cursor.execute(f"""
        SELECT amazonorderid, paid_by_buyer, grand_total,
               details_json->>'$.client_data' AS client_data
        FROM tools.amz_fulfillment_v2_order_state
        WHERE channel = 'SelfShip'
          AND automation_status IN ('MANUAL', 'ERROR')
          AND updated_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
    """, (LOOKBACK_DAYS,))
    for row in cursor.fetchall():
        candidates[row['amazonorderid']] = {
            'origin': ORIGIN_STATE,
            'paid': _to_float(row['paid_by_buyer']) or _to_float(row['grand_total']),
            'client_data': row['client_data'],
        }

    cursor.execute("""
        SELECT amazonorderid
        FROM tools.amz_label_queue
        WHERE status IN ('LIMIT_RATIO_OVERCOME', 'SKU_NOT_SUPPORT')
          AND cancellation_reason IS NULL
          AND updated_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
        GROUP BY amazonorderid
    """, (LOOKBACK_DAYS,))
    for row in cursor.fetchall():
        candidates.setdefault(row['amazonorderid'], {
            'origin': ORIGIN_QUEUE, 'paid': None, 'client_data': None,
        })
    cursor.close()
    return candidates


def fetch_state_data(conn, order_ids):
    """Datos del estado v2 para órdenes forzadas / de la cola (paid y client_data)."""
    data = {}
    cursor = conn.cursor(dictionary=True)
    for chunk in _chunks(order_ids):
        cursor.execute(f"""
            SELECT amazonorderid, paid_by_buyer, grand_total,
                   details_json->>'$.client_data' AS client_data
            FROM tools.amz_fulfillment_v2_order_state
            WHERE amazonorderid IN ({_in_clause(chunk)})
        """, tuple(chunk))
        for row in cursor.fetchall():
            data[row['amazonorderid']] = row
    cursor.close()
    return data


def fetch_labeled_orders(conn, order_ids):
    """Órdenes que ya tienen guía generada (no necesitan cotización)."""
    labeled = set()
    cursor = conn.cursor()
    for chunk in _chunks(order_ids):
        cursor.execute(f"""
            SELECT DISTINCT amazonorderid
            FROM tools.amz_label_queue
            WHERE amazonorderid IN ({_in_clause(chunk)})
              AND status IN ({_in_clause(QUEUE_LABEL_OK_STATUSES)})
        """, tuple(chunk) + QUEUE_LABEL_OK_STATUSES)
        labeled.update(r[0] for r in cursor.fetchall())
    cursor.close()
    return labeled


def fetch_amazon_orders(conn, order_ids):
    """
    Estado y dirección desde somos_reyes.amazon_orders (N filas por orden: se agrupa).
    Consulta por lotes con IN: un EXISTS correlacionado contra esta tabla se agota.
    """
    result = {}
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SET SESSION MAX_EXECUTION_TIME = 90000")
    for chunk in _chunks(order_ids):
        cursor.execute(f"""
            SELECT AmazonOrderId AS order_id,
                   MAX(OrderStatus) AS order_status,
                   MAX(Name) AS name,
                   MAX(AddressLine1) AS street1,
                   MAX(AddressLine2) AS street2,
                   MAX(City) AS city,
                   MAX(StateOrRegion) AS state,
                   MAX(PostalCode) AS zip_code,
                   MAX(OrderTotalAmount) AS order_total
            FROM somos_reyes.amazon_orders
            WHERE AmazonOrderId IN ({_in_clause(chunk)})
            GROUP BY AmazonOrderId
        """, tuple(chunk))
        for row in cursor.fetchall():
            result[row['order_id']] = row
    cursor.close()
    return result


def fetch_items(conn, order_ids):
    """{orderid: [{sku, quantity}]} desde somos_reyes.amz_orders_items (suma por SKU)."""
    items = {}
    cursor = conn.cursor(dictionary=True)
    for chunk in _chunks(order_ids):
        cursor.execute(f"""
            SELECT amazon_order_id AS order_id, sku, SUM(quantity_ordered) AS qty
            FROM somos_reyes.amz_orders_items
            WHERE amazon_order_id IN ({_in_clause(chunk)})
              AND sku IS NOT NULL AND sku <> ''
            GROUP BY amazon_order_id, sku
        """, tuple(chunk))
        for row in cursor.fetchall():
            qty = int(row['qty'] or 0)
            if qty > 0:
                items.setdefault(row['order_id'], []).append({'sku': row['sku'], 'quantity': qty})
    cursor.close()
    return items


def fetch_existing_quotes(conn, order_ids):
    """{orderid: quote_text} de lo ya cotizado, para reutilizar lo vigente."""
    existing = {}
    cursor = conn.cursor()
    for chunk in _chunks(order_ids):
        cursor.execute(
            f"SELECT amazonorderid, quote_text FROM {TABLE} WHERE amazonorderid IN ({_in_clause(chunk)})",
            tuple(chunk))
        existing.update({r[0]: r[1] for r in cursor.fetchall()})
    cursor.close()
    return existing


def save_quote(conn, order_id, origin, options, reason, text):
    """Upsert de la cotización. Hora en CDMX (misma que muestra la celda)."""
    status = 'OK' if options else 'SIN_COTIZACION'
    best = options[0]['cost'] if options else None
    cursor = conn.cursor()
    cursor.execute(f"""
        INSERT INTO {TABLE}
            (amazonorderid, quote_status, reason, quote_text, best_cost, options_json, origin_set, quoted_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            quote_status = VALUES(quote_status), reason = VALUES(reason),
            quote_text = VALUES(quote_text), best_cost = VALUES(best_cost),
            options_json = VALUES(options_json), origin_set = VALUES(origin_set),
            quoted_at = VALUES(quoted_at)
    """, (order_id, status, None if options else reason, text, best,
          json.dumps(options) if options else None, origin,
          manual_quote._now_cdmx().strftime('%Y-%m-%d %H:%M:%S')))
    conn.commit()
    cursor.close()


# ==========================================
# ARMADO DE LA COTIZACIÓN
# ==========================================
def _to_float(value):
    try:
        number = float(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def _clean_zip(value):
    zip_code = re.sub(r'\D', '', str(value or ''))
    if len(zip_code) == 4:      # Amazon a veces entrega el CP sin el cero inicial
        zip_code = zip_code.zfill(5)
    return zip_code if len(zip_code) == 5 else None


def build_destination(amazon_row, client_data_json):
    """
    Dirección de destino. Prioridad: somos_reyes.amazon_orders; si no hay CP válido,
    el `client_data` que guardó v2 (solo existe en las rechazadas por costo).
    """
    client = {}
    if client_data_json:
        try:
            client = json.loads(client_data_json) or {}
        except (TypeError, ValueError):
            client = {}

    amazon_row = amazon_row or {}
    zip_code = _clean_zip(amazon_row.get('zip_code')) or _clean_zip(client.get('zip_code'))
    if not zip_code:
        return None

    use_amazon = _clean_zip(amazon_row.get('zip_code')) is not None
    source = (lambda a, c: amazon_row.get(a) if use_amazon else client.get(c))
    return {
        "name": source('name', 'name') or 'Cliente Amazon',
        "company": "",
        "email": "sin-correo@amazon.com",
        "phone": "0000000000",   # no influye en la cotización
        "street1": source('street1', 'street') or '.',
        "street2": source('street2', 'neighborhood') or '',
        "city": str(source('city', 'city') or '').replace(',', '').strip(),
        "state": source('state', 'state') or '',
        "country": "MX",
        "zip": zip_code,
    }


def build_payload(destination, items, paid):
    """Mismo criterio que _01_amz_selfship_labels: precio unitario = pagado / piezas."""
    total_qty = sum(i['quantity'] for i in items)
    unit_price = (paid / total_qty) if (paid and total_qty) else 0
    return {
        "origin": {"zip": ORIGIN_ZIP, "country": "MX"},
        "destination": destination,
        "items": [{"sku": i['sku'], "quantity": i['quantity'], "price": unit_price,
                   "name": f"Producto Amazon {i['sku']}"} for i in items],
    }


def quote_order(order_id, amazon_row, client_data_json, items, paid):
    """Devuelve (options, reason, text). Nunca lanza."""
    try:
        if not items:
            reason, options = manual_quote.REASON_NO_SKUS, []
        else:
            destination = build_destination(amazon_row, client_data_json)
            if not destination:
                reason, options = manual_quote.REASON_NO_ADDRESS, []
            else:
                payload = build_payload(destination, items, paid)
                options, reason = manual_quote.fetch_top_quotes(payload, API_URL_LIVE_RATES, API_AUTH)
        return options, reason, manual_quote.format_quote_cell(options, reason)
    except Exception as e:
        logger.error(f"{order_id}: error armando la cotización: {e}")
        reason = manual_quote.REASON_UNEXPECTED
        return [], reason, manual_quote.no_quote_cell(reason)


# ==========================================
# MAIN
# ==========================================
def process_quotes(run=None):
    logger.info(f"=== Cotización de órdenes Amazon SelfShip en revisión manual (dry_run={DRY_RUN}) ===")
    if not manual_quote.is_enabled():
        logger.info("MANUAL_QUOTE_ENABLED=false: no se cotiza.")
        return

    conn = get_db_connection()
    try:
        if not DRY_RUN:
            ensure_table(conn)

        # 1) Qué órdenes
        if FORCED_IDS:
            candidates = {oid: {'origin': ORIGIN_STATE, 'paid': None, 'client_data': None} for oid in FORCED_IDS}
            for oid, row in fetch_state_data(conn, FORCED_IDS).items():
                candidates[oid]['paid'] = _to_float(row['paid_by_buyer']) or _to_float(row['grand_total'])
                candidates[oid]['client_data'] = row['client_data']
            logger.info(f"Modo prueba: {len(candidates)} orden(es) forzadas (sin filtro de estado en Amazon).")
        else:
            candidates = fetch_candidates(conn)
        add(run, 'orders_seen', len(candidates))
        if not candidates:
            logger.info("Sin órdenes candidatas.")
            return

        order_ids = list(candidates)
        amazon_rows = fetch_amazon_orders(conn, order_ids)

        # 2) Descartar las que ya no necesitan cotización
        if not FORCED_IDS:
            labeled = fetch_labeled_orders(conn, order_ids)
            pending = []
            for oid in order_ids:
                status = str((amazon_rows.get(oid) or {}).get('order_status') or '').lower()
                if status in AMAZON_CLOSED_STATUSES:
                    count(run, 'omitida_amazon_cerrada')
                elif oid in labeled:
                    count(run, 'omitida_con_guia')
                else:
                    pending.append(oid)
            order_ids = pending
        logger.info(f"{len(order_ids)} orden(es) por cotizar de {len(candidates)} candidatas.")
        if not order_ids:
            return

        items_by_order = fetch_items(conn, order_ids)
        existing = fetch_existing_quotes(conn, order_ids)

        # 3) Cotizar
        quoted = 0
        for oid in order_ids:
            if manual_quote.is_reusable(existing.get(oid)):
                count(run, 'reutilizada')
                continue
            if quoted >= MAX_ORDERS:
                logger.warning(f"Tope de {MAX_ORDERS} cotizaciones por corrida; el resto va en la siguiente.")
                count(run, 'diferida_por_tope')
                continue

            info = candidates[oid]
            amazon_row = amazon_rows.get(oid)
            paid = info['paid'] or _to_float((amazon_row or {}).get('order_total'))
            options, reason, text = quote_order(oid, amazon_row, info['client_data'],
                                                items_by_order.get(oid), paid)
            quoted += 1
            logger.info(f"{oid} [{info['origin']}]:\n{text}")

            if not options:
                add(run, 'orders_blocked')
                count(run, f'sin_cotizacion_{reason}')
            else:
                add(run, 'orders_ok')

            if not DRY_RUN:
                try:
                    save_quote(conn, oid, info['origin'], options, reason, text)
                except Exception as e:
                    logger.error(f"{oid}: no se pudo guardar la cotización: {e}")
                    count(run, 'error_guardando')
            if SLEEP_SECONDS:
                time.sleep(SLEEP_SECONDS)
    finally:
        conn.close()
        logger.info("=== Fin del Script ===")


if __name__ == "__main__":
    if DRY_RUN:
        process_quotes(None)  # las pruebas no ensucian tools.automation_run_log
    else:
        with track_run(AUTOMATION_ID) as run:
            process_quotes(run)
