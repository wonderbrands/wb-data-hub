# ── Alerta diaria de excepciones de MeLi (facturas, cobros, NC, envíos y sustituciones) — cierre del 9-dic ──
# Los flujos de MeLi corren solos; lo único que necesita a una persona son los casos que el flujo no puede resolver.
# Este script los junta en un correo diario a Finanzas (CSV adjunto) para que nada se quede atorado sin verse.
# Solo lee MySQL (tablas de control). Sin casos nuevos no escribe archivos y el correo no sale.
#   Facturas : TOTAL_DIFF y ORDER_NEVER_IN_ODOO de los últimos DIAS días (la diferencia no es envío ni cupón).
#   Cobros   : ERROR y tope al saldo (ODOO_PAID_CAPPED) de los últimos DIAS días.
#   NC       : estados que esperan a alguien (UUID_MISMATCH, REFACTURA_WAIT_F1, MANUAL_REVIEW, ERROR, ...).
#   Envíos   : envío acordado sin SO, SO cancelada, en factura global, C-ENVIO dentro de la factura de MeLi, error.
#   Sustituc.: relación 04 con la original vigente ante el SAT, total distinto, original fuera de Odoo o error.
#   CFDI     : CFDI de MeLi sin orden en el flujo (listas de Finanzas, 10-dic), con la orden candidata si la hay.
#   Facturas también trae ONLY_NC_IN_ML: orden cancelada de la que MeLi solo entrega la NC (pares_canceladas_ml).
import os
import csv
import html
import MySQLdb

try:
    from dotenv import load_dotenv
    load_dotenv(r"C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Repos\wb-data-hub\.env", override=False)
except ImportError:
    pass

DIAS = int(os.getenv("DIAS", "7"))
OUT_DIR = os.getenv("OUT_DIR", ".")
CONSULTAS = [
    ("Factura", f"""SELECT marketplace, mkp_order_id, odoo_so_name, status, LEFT(error_log, 300), processed_at FROM finance.mkp_billing_prod
                   WHERE marketplace IN ('MERCADO_LIBRE', 'MERCADO_LIBRE_OFICIALES') AND status IN ('TOTAL_DIFF', 'ORDER_NEVER_IN_ODOO', 'ONLY_NC_IN_ML')
                     AND processed_at >= UTC_TIMESTAMP() - INTERVAL {DIAS} DAY"""),
    ("Cobro", f"""SELECT marketplace, mkp_order_id, payment_id, status, LEFT(error_log, 300), processed_at FROM finance.mkp_payments_prod
                 WHERE marketplace IN ('MERCADO_LIBRE', 'MERCADO_LIBRE_OFICIALES') AND status IN ('ERROR', 'ODOO_PAID_CAPPED', 'INVOICE_MISSING')
                   AND processed_at >= UTC_TIMESTAMP() - INTERVAL {DIAS} DAY"""),
    ("NC", """SELECT marketplace, mkp_order_id, CONCAT(serie, '-', folio), status, LEFT(error_log, 300), processed_at FROM finance.mkp_credit_notes_prod
              WHERE status IN ('UUID_MISMATCH', 'REFACTURA_WAIT_F1', 'MANUAL_REVIEW', 'ERROR', 'INVOICE_CANCELLED_IN_ODOO', 'NC_AS_INVOICE', 'TOTAL_DIFF')
                 OR (status = 'WAIT_INVOICE_IN_ODOO' AND fecha_timbrado < UTC_TIMESTAMP() - INTERVAL 15 DAY)"""),
    ("Envío acordado", """SELECT marketplace, mkp_order_id, odoo_so_name, status, LEFT(error_log, 300), processed_at FROM finance.mkp_billing_prod
                          WHERE marketplace LIKE 'MERCADO_LIBRE_ENVIO%%'
                            AND status IN ('SIN_SO', 'SO_CANCELADA', 'EN_FACTURA_GLOBAL', 'ENVIO_EN_FACTURA_MELI', 'ERROR', 'ERROR_INCIERTO')"""),
    ("Sustitución", """SELECT marketplace, mkp_order_id, odoo_so_name, status, LEFT(error_log, 300), processed_at FROM finance.mkp_billing_prod
                       WHERE marketplace LIKE 'MERCADO_LIBRE_SUST%%' AND status NOT IN ('SUSTITUIDA', 'PERIODO_CERRADO')"""),
    ("CFDI sin orden", """SELECT marketplace, mkp_order_id, odoo_so_name, status, LEFT(error_log, 300), processed_at FROM finance.mkp_billing_prod
                          WHERE marketplace LIKE 'MERCADO_LIBRE_CFDI%%' AND status NOT IN ('LIGADO')"""),
]

db = MySQLdb.connect(host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"), passwd=os.getenv("DB_PASSWORD"),
                     db=os.getenv("DB_NAME"), charset="utf8mb4")
cur = db.cursor()
rows, resumen = [], {}
for area, sql in CONSULTAS:
    cur.execute(sql)
    for r in cur.fetchall():
        rows.append([area, *r])
        resumen[(area, r[3])] = resumen.get((area, r[3]), 0) + 1
db.close()
print(f"Casos que necesitan a una persona: {len(rows)}")
if rows:
    with open(os.path.join(OUT_DIR, "excepciones_ml.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Área", "Tienda", "Orden", "Referencia", "Estado", "Detalle", "Último proceso"])
        w.writerows(rows)
    tabla = "".join(f"<tr><td>{html.escape(a)}</td><td>{html.escape(e)}</td><td style='text-align:right'>{n}</td></tr>"
                    for (a, e), n in sorted(resumen.items()))
    with open(os.path.join(OUT_DIR, "email_body.html"), "w", encoding="utf-8") as f:
        f.write(f"""<p>Casos de Mercado Libre que el flujo automático no puede resolver solo ({len(rows)}). El detalle va en el CSV.</p>
<table border="1" cellpadding="4" style="border-collapse:collapse;font-family:Arial;font-size:12px">
<tr><th>Área</th><th>Estado</th><th>Casos</th></tr>{tabla}</table>
<p style="font-family:Arial;font-size:12px">Facturas y cobros: últimos {DIAS} días. NC, envíos y sustituciones: todo lo que sigue abierto.</p>""")
