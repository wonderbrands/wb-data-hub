# ── Reactiva las órdenes en TOTAL_DIFF cuyo CFDI de MeLi trae el envío (VoBo de Finanzas, 3-dic) ──
# El 02 ya registra la factura con la línea C-ENVIO cuando el envío del CFDI es exactamente la diferencia.
# Este script elige las TOTAL_DIFF cuyo XML trae el concepto de envío y cuya fecha de CFDI está en un
# periodo abierto (DESDE), y las regresa a PENDING para que el 02 las tome:
#   TARGET=prod     -> UPDATE en finance.mkp_billing_prod (status PENDING, nota en error_log)
#   TARGET=staging  -> copia esas filas a finance.mkp_billing_staging como PENDING (pruebas del 02 contra
#                      Odoo de pruebas con BILLING_TABLE=finance.mkp_billing_staging)
# Imprime ONLY_ORDER_IDS para correr el 02 solo sobre ellas. DRY_RUN=true por defecto: solo lista.
# Si el 02 vuelve a no cuadrar (la diferencia no es el envío), la orden regresa sola a TOTAL_DIFF.
import os
import base64
import xml.etree.ElementTree as ET
import MySQLdb

try:
    from dotenv import load_dotenv
    load_dotenv(r"C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Repos\wb-data-hub\.env", override=False)
except ImportError:
    pass

DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() == "true"
TARGET = os.getenv("TARGET", "staging").strip().lower()                # staging | prod
MARKETPLACE = os.getenv("MARKETPLACE", "MERCADO_LIBRE")
DESDE = os.getenv("DESDE", "2026-10-01")                                # fecha del CFDI (periodo abierto)
HASTA = os.getenv("HASTA", "2099-12-31")
LIMITE = int(os.getenv("LIMITE", "0"))                                  # 0 = todas
TODAS = os.getenv("TODAS", "false").strip().lower() == "true"         # true: también las sin envío (cupón del vendedor, etc.)
ONLY = {o.strip() for o in os.getenv("ONLY_ORDER_IDS", "").split(",") if o.strip()}
NS = {'cfdi': 'http://www.sat.gob.mx/cfd/4'}
CLAVES = ("78102203", "78101800", "78101801", "78101802", "78102200")
NOTA = "Reactivada: el 02 revisa envío del CFDI y cupón del vendedor (Finanzas 3 y 9-dic)"

db = MySQLdb.connect(host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"), passwd=os.getenv("DB_PASSWORD"),
                     db=os.getenv("DB_NAME"), charset="utf8mb4")
cur = db.cursor()
cur.execute("""SELECT id, mkp_order_id, odoo_so_name, cfdi_uuid, total_amount, xml_data, raw_json, retry_count, created_at
               FROM finance.mkp_billing_prod WHERE marketplace = %s AND status = 'TOTAL_DIFF' AND xml_data IS NOT NULL""",
            (MARKETPLACE,))
picked, skipped = [], {"sin envío en el CFDI": 0, "fuera de fechas": 0, "XML ilegible": 0}
for row in cur.fetchall():
    try:
        root = ET.fromstring(base64.b64decode(row[5]).decode("utf-8"))
    except Exception:
        skipped["XML ilegible"] += 1
        continue
    fecha = (root.get("Fecha") or "")[:10]
    ship = sum(float(c.get("Importe", 0) or 0) for c in root.findall("cfdi:Conceptos/cfdi:Concepto", NS)
               if c.get("ClaveProdServ") in CLAVES or "transporte" in (c.get("Descripcion") or "").lower())
    if ONLY and str(row[1]) not in ONLY:
        continue
    if ship <= 0 and not TODAS:
        skipped["sin envío en el CFDI"] += 1
    elif not (DESDE <= fecha <= HASTA):
        skipped["fuera de fechas"] += 1
    else:
        picked.append((row, fecha, round(ship, 2)))
picked.sort(key=lambda x: x[1])
if LIMITE:
    picked = picked[:LIMITE]
print(f"TOTAL_DIFF con envío entre {DESDE} y {HASTA}: {len(picked)} | omitidas: {skipped}")
if picked and not DRY_RUN:
    for row, fecha, ship in picked:
        if TARGET == "prod":
            cur.execute("UPDATE finance.mkp_billing_prod SET status = 'PENDING', error_log = %s WHERE id = %s AND status = 'TOTAL_DIFF'",
                        (NOTA, row[0]))
        else:
            cur.execute("""INSERT INTO finance.mkp_billing_staging (marketplace, mkp_order_id, odoo_so_name, cfdi_uuid, total_amount,
                                  xml_data, raw_json, status, retry_count, retry_count_loader, error_log, created_at)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, 'PENDING', %s, 0, %s, %s)
                           ON DUPLICATE KEY UPDATE status = 'PENDING', cfdi_uuid = VALUES(cfdi_uuid), xml_data = VALUES(xml_data),
                                  retry_count_loader = 0, error_log = VALUES(error_log)""",
                        (MARKETPLACE, row[1], row[2], row[3], row[4], row[5], row[6], row[7], NOTA, row[8]))
    db.commit()
    print(f"{'Reactivadas en prod' if TARGET == 'prod' else 'Copiadas a staging'}: {len(picked)}")
db.close()
print("ONLY_ORDER_IDS=" + ",".join(r[0][1] for r in picked))
