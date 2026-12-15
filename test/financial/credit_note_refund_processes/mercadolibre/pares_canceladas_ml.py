# ── Pares de órdenes canceladas de MeLi (factura + NC) — hoja de ruta de Finanzas, fila 7 (cierre 14-dic) ──
# El 01 solo consulta órdenes pagadas: cuando MeLi factura una orden y después se cancela (o la orden se cancela
# antes de que el 01 la vea), su factura y su NC nunca llegan a Odoo. Son la mayoría de las "SO sin factura" y de
# los "CFDI sin orden" de Finanzas (Reventa sobre todo: MeLi solo las expone con transaction_type=resale).
# Tratamiento acordado (prueba en staging del 13-nov): la factura se registra como cualquier otra (el 02: diario
# MELI, serie-folio, ligada a su SO aunque esté cancelada) y su NC entra por el 06 (tipo A si no hubo salida).
# Este script solo toca MySQL y la API de MeLi; Odoo lo escriben el 02 y el 06, con sus blindajes.
#   Por orden cancelada sin factura en el flujo:
#     factura (I) + NC (E) que la relaciona -> factura a la cola del 02 y NC a la cola del 06 (par).
#     solo factura: se consulta el SAT. Vigente -> a la cola del 02 (la NC la trae el 05 por la señal de
#                   cancelada). Cancelada -> CANCELADA_SAT (MeLi la canceló; no hay nada que registrar).
#     solo NC -> ONLY_NC_IN_ML (como el 01): a la alerta.     nada -> CANCELADA_SIN_CFDI.
#   Las CANCELADA_* se vuelven a consultar cada RECHECK_CADA días mientras la orden tenga menos de RECHECK_DIAS días.
# ESTADO_CARGA: estado con el que entra la factura a la tabla de facturas. 'PENDING' (diario) la toma el 02 en la
# siguiente cadena; en un histórico grande, 'PAR_PENDIENTE' la deja en espera y LIBERAR=N la pasa a PENDING por
# lotes (para no cargarle horas a una sola cadena de Kestra).
# DRY_RUN=true por defecto: consulta MeLi y el SAT, escribe el CSV y no toca MySQL.
import os
import sys
import csv
import time
import base64
import json
import importlib.util
import logging
from datetime import datetime, timedelta

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("nc05", os.path.join(_HERE, "05_miner_ml_credit_notes.py"))
nc05 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nc05)          # trae .env, tienda (ML_SELLER_ID), tablas y el parser de NC
import MySQLdb
import requests
sys.path.insert(0, _HERE)
from status_sat import consultar_sat

log = logging.getLogger(__name__)
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() == "true"
DESDE = os.getenv("DESDE", "") or str(datetime.utcnow().date() - timedelta(days=int(os.getenv("DIAS", "60"))))
HASTA = os.getenv("HASTA", "2099-12-31")
RECHECK_DIAS = int(os.getenv("RECHECK_DIAS", "45"))
RECHECK_CADA = int(os.getenv("RECHECK_CADA", "7"))   # días entre consultas de una CANCELADA_* (MeLi puede facturar después)
MAX_ORDENES = int(os.getenv("MAX_ORDENES", "100000"))
ESTADO_CARGA = os.getenv("ESTADO_CARGA", "PENDING").strip()
LIBERAR = int(os.getenv("LIBERAR", "0"))          # >0: solo pasa N facturas PAR_PENDIENTE a PENDING y termina
PART = os.getenv("PART", "")                       # "i/N": líneas en paralelo (orden % N == i)
ONLY_ORDER_IDS = [o.strip() for o in os.getenv("ONLY_ORDER_IDS", "").split(",") if o.strip()]
SLEEP = float(os.getenv("SLEEP_BETWEEN_CALLS", "0.15"))
MKP = nc05.MKP_MARKETPLACE
BILLING_TABLE = os.getenv("BILLING_TABLE", "finance.mkp_billing_prod")
XML_URL = "https://api.mercadolibre.com/invoices/io/documents/stream/order/{order_id}/xml"
NS = nc05.NS
CANCELADAS = ('CANCELADA_SAT', 'CANCELADA_SIN_CFDI', 'ONLY_NC_IN_ML')


def get(session, order_id, params):
    for attempt in range(4):
        try:
            r = session.get(XML_URL.format(order_id=order_id), params=params, timeout=20)
        except requests.exceptions.RequestException:
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(60, 5 * 2 ** attempt))
            continue
        time.sleep(SLEEP)
        return r
    return None


def tipo(content):
    try:
        import xml.etree.ElementTree as ET
        return ET.fromstring(content).get('TipoDeComprobante')
    except Exception:
        return None


def fetch_invoice(session, order_id, resale):
    """Factura (I) de la orden: Reventa con transaction_type=resale; si no, la normal y 'sale' (cuando la normal ya
    devuelve la NC). Se prueban las tres en el orden que conviene; gana la primera que sea un CFDI de ingreso."""
    order = [{'transaction_type': 'resale'}, None, {'transaction_type': 'sale'}] if resale else \
            [None, {'transaction_type': 'sale'}, {'transaction_type': 'resale'}]
    for params in order:
        r = get(session, order_id, params)
        if r is None:
            raise RuntimeError("sin respuesta de MeLi")
        if r.status_code == 401:
            raise SystemExit("Token de MeLi expirado (401)")
        if r.status_code == 200 and tipo(r.content) == 'I':
            return r.content
    return None


def parse_invoice(content):
    import xml.etree.ElementTree as ET
    root = ET.fromstring(content)
    tfd = root.find('cfdi:Complemento/tfd:TimbreFiscalDigital', NS)
    return {'uuid': tfd.get('UUID').strip().upper(), 'total': float(root.get('Total') or 0), 'serie': root.get('Serie'),
            'folio': root.get('Folio'), 'fecha': root.get('Fecha', '')[:10],
            'rfc_emisor': root.find('cfdi:Emisor', NS).get('Rfc'), 'rfc_receptor': root.find('cfdi:Receptor', NS).get('Rfc'),
            'sello8': (root.get('Sello') or '')[-8:], 'root': root}


def sat_estado(inv):
    try:
        r = consultar_sat({'rfc_emisor': inv['rfc_emisor'], 'rfc_receptor': inv['rfc_receptor'], 'total': f"{inv['total']:.2f}",
                           'uuid': inv['uuid'], 'sello_ultimos_8': inv['sello8']})
        return r.get('estado') or 'ERROR'
    except Exception as e:
        return f"ERROR: {str(e)[:60]}"


def candidates(cur):
    if ONLY_ORDER_IDS:
        cond, params = f"o.order_id IN ({','.join(['%s'] * len(ONLY_ORDER_IDS))})", list(ONLY_ORDER_IDS)
    else:
        cond, params = "o.date_created >= %s AND o.date_created < %s", [max(DESDE, nc05.ML_BILLING_START[:10]), HASTA]
    cur.execute(f"""
        SELECT o.order_id, MAX(o.date_created), MAX(o.static_tags LIKE '%%meli_resale%%'), b.status
        FROM somos_reyes.ml_order_update o
        LEFT JOIN {BILLING_TABLE} b ON b.marketplace = %s AND b.mkp_order_id = o.order_id
        WHERE o.seller_id = %s AND o.status = 'cancelled' AND {cond}
          AND (b.status IS NULL OR b.status IN ('NO_INVOICE_IN_ML', 'NEVER_BILLED_BY_ML')
               OR (b.status IN {CANCELADAS} AND o.date_created >= UTC_TIMESTAMP() - INTERVAL %s DAY
                   AND IFNULL(b.processed_at, '2000-01-01') < UTC_TIMESTAMP() - INTERVAL %s DAY))
        GROUP BY o.order_id, b.status ORDER BY MAX(o.date_created)""", (MKP, nc05.ML_SELLER_ID, *params, RECHECK_DIAS, RECHECK_CADA))
    rows = cur.fetchall()
    if PART:
        i, n = (int(x) for x in PART.split("/"))
        rows = [r for r in rows if int(r[0]) % n == i]
    return rows


def set_billing(cur, order_id, status, note, inv_content=None, inv=None):
    if inv_content is not None:
        cur.execute(f"""INSERT INTO {BILLING_TABLE} (marketplace, mkp_order_id, cfdi_uuid, total_amount, xml_data, raw_json, status, error_log, retry_count)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0)
                        ON DUPLICATE KEY UPDATE cfdi_uuid = VALUES(cfdi_uuid), total_amount = VALUES(total_amount), xml_data = VALUES(xml_data),
                                                raw_json = VALUES(raw_json), status = VALUES(status), error_log = VALUES(error_log)""",
                    (MKP, order_id, inv['uuid'], inv['total'], base64.b64encode(inv_content).decode(),
                     json.dumps(nc05.xml_to_dict(inv['root']), ensure_ascii=False), status, note))
    else:
        cur.execute(f"""INSERT INTO {BILLING_TABLE} (marketplace, mkp_order_id, status, error_log, retry_count, processed_at)
                        VALUES (%s, %s, %s, %s, 1, NOW())
                        ON DUPLICATE KEY UPDATE status = VALUES(status), error_log = VALUES(error_log),
                                                retry_count = IFNULL(retry_count, 0) + 1, processed_at = NOW()""",
                    (MKP, order_id, status, note))


def insert_nc(cur, order_id, content, nc, inv):
    status, scope, err = nc05.classify_credit_note(nc, inv['uuid'], inv['total'], nc['total'])
    if status == 'PENDING' and ESTADO_CARGA != 'PENDING':
        status = ESTADO_CARGA          # espera junto con su factura; LIBERAR pasa las dos a PENDING
    cur.execute(f"""INSERT IGNORE INTO {nc05.NC_TABLE}
                    (marketplace, mkp_order_id, cfdi_uuid, related_invoice_uuid, tipo_relacion, serie, folio, rfc_receptor, subtotal,
                     tax_amount, total_amount, fecha_timbrado, xml_data, raw_json, nc_scope, status, error_log)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (MKP, order_id, nc['uuid'], nc['related_uuids'][0], nc['tipo_relacion'], nc['serie'], nc['folio'], nc['rfc_receptor'],
                 nc['subtotal'], nc['tax_amount'], nc['total'], nc['fecha_timbrado'], base64.b64encode(content).decode(),
                 json.dumps(nc05.xml_to_dict(nc['root']), ensure_ascii=False), scope, status,
                 (err or "") + " | Par de orden cancelada (pares_canceladas_ml)"))
    # Cola del 05 cerrada para la orden (la NC ya está): evita volver a consultarla por la señal de cancelada
    cur.execute(f"""INSERT IGNORE INTO {nc05.NC_SCAN_TABLE} (marketplace, mkp_order_id, signal_source, reference_date, scan_status, next_check_at)
                    VALUES (%s, %s, 'ORDER_CANCELLED', UTC_TIMESTAMP(), %s, NULL)""",
                (MKP, order_id, 'FOUND' if nc['total'] >= inv['total'] - nc05.AMOUNT_TOLERANCE else 'FOUND_PARTIAL'))
    return status


def liberar(cur):
    cur.execute(f"""SELECT mkp_order_id FROM {BILLING_TABLE} WHERE marketplace = %s AND status = 'PAR_PENDIENTE'
                    ORDER BY id LIMIT %s""", (MKP, LIBERAR))
    orders = [r[0] for r in cur.fetchall()]
    for i in range(0, len(orders), 500):
        chunk = orders[i:i + 500]
        ph = ','.join(['%s'] * len(chunk))
        cur.execute(f"UPDATE {BILLING_TABLE} SET status = 'PENDING' WHERE marketplace = %s AND status = 'PAR_PENDIENTE' "
                    f"AND mkp_order_id IN ({ph})", (MKP, *chunk))
        cur.execute(f"UPDATE {nc05.NC_TABLE} SET status = 'PENDING' WHERE marketplace = %s AND status = 'PAR_PENDIENTE' "
                    f"AND mkp_order_id IN ({ph})", (MKP, *chunk))
    log.info(f"Liberadas a PENDING: {len(orders)} facturas de pares (y sus NC)")
    print(",".join(orders))


def main():
    db = MySQLdb.connect(host=nc05.DB_HOST, user=nc05.DB_USER, passwd=nc05.DB_PASSWORD, db=nc05.DB_NAME, charset='utf8mb4', autocommit=True)
    cur = db.cursor()
    if LIBERAR:
        if DRY_RUN:
            raise SystemExit("LIBERAR escribe: usar DRY_RUN=false")
        liberar(cur)
        return
    cur.execute("SELECT token FROM somos_reyes.tokens WHERE seller_id = %s", (nc05.ML_SELLER_ID,))
    session = requests.Session()
    session.headers['Authorization'] = f"Bearer {cur.fetchone()[0]}"
    rows = candidates(cur)[:MAX_ORDENES]
    log.info(f"=== Pares de canceladas | {MKP} | {'EN SECO' if DRY_RUN else 'REAL'} | desde {DESDE} | parte {PART or '-'} | "
             f"carga como {ESTADO_CARGA} | órdenes {len(rows)} ===")
    counts, out = {}, []
    for order_id, created, resale, prev in rows:
        order_id = str(order_id)
        row = {'Orden': order_id, 'Fecha orden': str(created)[:10], 'Reventa': 'Sí' if resale else '', 'Estado previo': prev or ''}
        try:
            inv_c = fetch_invoice(session, order_id, bool(resale))
            nc_r = get(session, order_id, {'transaction_type': nc05.RESALE_TRANSACTION_TYPE if resale else 'devolution'})
            nc, nc_c = None, None
            if nc_r is not None and nc_r.status_code == 200:
                try:
                    nc, nc_c = nc05.parse_credit_note(nc_r.content), nc_r.content
                except nc05.InvalidDocument:
                    nc = None
            inv = parse_invoice(inv_c) if inv_c else None
            if inv:
                row.update({'Factura': f"{inv['serie']}-{inv['folio']}", 'UUID factura': inv['uuid'], 'Fecha factura': inv['fecha'],
                            'Total factura': inv['total']})
            if nc:
                row.update({'NC': f"{nc['serie']}-{nc['folio']}", 'UUID NC': nc['uuid'], 'Total NC': nc['total']})
            if inv and nc and inv['uuid'] in nc['related_uuids']:
                status, note = 'PAR', f"Par de orden cancelada: factura {inv['serie']}-{inv['folio']} + NC {nc['serie']}-{nc['folio']}"
            elif inv:
                sat = sat_estado(inv)
                row['SAT factura'] = sat
                if sat == 'Vigente':
                    status, note = 'FACTURA_VIGENTE', f"Orden cancelada con factura vigente en el SAT y sin NC de MeLi (la NC la trae el 05)"
                elif sat == 'Cancelado':
                    status, note = 'CANCELADA_SAT', f"MeLi canceló la factura {inv['serie']}-{inv['folio']} ante el SAT: nada que registrar"
                else:
                    status, note = 'SAT_SIN_RESPUESTA', f"SAT: {sat}; se reintenta"
            elif nc:
                status, note = 'ONLY_NC_IN_ML', f"MeLi solo entrega la NC {nc['serie']}-{nc['folio']} (relaciona {nc['related_uuids']})"
            else:
                status, note = 'CANCELADA_SIN_CFDI', "Orden cancelada sin factura en MeLi"
            if not DRY_RUN:
                if status in ('PAR', 'FACTURA_VIGENTE'):
                    set_billing(cur, order_id, ESTADO_CARGA, note, inv_c, inv)
                    if status == 'PAR':
                        row['Estado NC'] = insert_nc(cur, order_id, nc_c, nc, inv)
                elif status in CANCELADAS:
                    set_billing(cur, order_id, status, note)
        except SystemExit:
            raise
        except Exception as e:
            status, note = 'ERROR', str(e)[:200]
        counts[status] = counts.get(status, 0) + 1
        row.update({'Resultado': status, 'Nota': note})
        out.append(row)
        if len(out) % 200 == 0:
            log.info(f"{len(out)}/{len(rows)} {counts}")
    path = os.path.join(_HERE, "finanzas", f"Pares_canceladas_{'seco_' if DRY_RUN else ''}{datetime.now():%Y-%m-%d_%H%M}"
                        f"{'_parte' + PART.replace('/', 'de') if PART else ''}.csv")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cols = ['Orden', 'Fecha orden', 'Reventa', 'Estado previo', 'Resultado', 'Factura', 'UUID factura', 'Fecha factura', 'Total factura',
            'SAT factura', 'NC', 'UUID NC', 'Total NC', 'Estado NC', 'Nota']
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        w.writerows(out)
    log.info(f"=== Resumen: {counts} | CSV: {path} ===")
    db.close()


if __name__ == "__main__":
    main()
