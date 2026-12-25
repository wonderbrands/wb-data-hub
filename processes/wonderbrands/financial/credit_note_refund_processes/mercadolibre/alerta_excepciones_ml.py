# ── Alerta diaria de excepciones de MeLi (facturas, cobros, NC, envíos y sustituciones) — cierre del 9-dic ──
# Los flujos de MeLi corren solos; lo único que necesita a una persona son los casos que el flujo no puede resolver.
# Este script los junta en un correo diario a Finanzas (CSV adjunto) para que nada se quede atorado sin verse.
# Solo lee MySQL (tablas de control). Sin casos nuevos no escribe archivos y el correo no sale.
#   Facturas : TOTAL_DIFF y ORDER_NEVER_IN_ODOO de los últimos DIAS días (la diferencia no es envío, cupón ni cashback); ERROR y
#              PROCESSING y ERROR_BG (Odoo no respondió o rechazó el lote completo) con más de un día mientras sigan abiertos; NEVER_BILLED_BY_ML cuando cumple los 30 días sin CFDI.
#   Cobros   : ERROR, tope al saldo (ODOO_PAID_CAPPED) e INVOICE_MISSING de los últimos DIAS días; MULTIPLE_INVOICES
#              mientras siga abierto.
#   NC       : estados que esperan a alguien (UUID_MISMATCH, REFACTURA_WAIT_F1, MANUAL_REVIEW, ERROR, doble egreso, tope,
#              NC con saldo abierto (salvo tipo R, que lo deja por diseño: Finanzas, 18-nov), sustitución que espera al SAT, NC sin ligar a la SO, ...).
#   Envíos   : envío acordado sin SO, SO cancelada, en factura global, C-ENVIO dentro de la factura de MeLi, error.
#   Sustituc.: relación 04 con la original vigente ante el SAT, total distinto, periodo cerrado, original fuera de Odoo o error.
#   CFDI     : CFDI de MeLi sin orden en el flujo (listas de Finanzas, 10-dic), con la orden candidata si la hay.
#   Facturas también trae ONLY_NC_IN_ML: orden cancelada de la que MeLi solo entrega la NC (pares_canceladas_ml).
# Cada estado lleva su explicación en SIGNIFICADO; un estado nuevo sin explicación sale igual, con su código.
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
                   WHERE marketplace IN ('MERCADO_LIBRE', 'MERCADO_LIBRE_OFICIALES') AND (
                     (status IN ('TOTAL_DIFF', 'ORDER_NEVER_IN_ODOO', 'ONLY_NC_IN_ML') AND processed_at >= UTC_TIMESTAMP() - INTERVAL {DIAS} DAY)
                     OR status = 'ERROR'
                     OR (status IN ('PROCESSING', 'ERROR_BG') AND created_at < UTC_TIMESTAMP() - INTERVAL 1 DAY)
                     OR (status = 'NEVER_BILLED_BY_ML' AND created_at >= UTC_TIMESTAMP() - INTERVAL {30 + DIAS} DAY))"""),
    ("Cobro", f"""SELECT marketplace, mkp_order_id, payment_id, status, LEFT(error_log, 300), processed_at FROM finance.mkp_payments_prod
                 WHERE marketplace IN ('MERCADO_LIBRE', 'MERCADO_LIBRE_OFICIALES') AND (
                   (status IN ('ERROR', 'ODOO_PAID_CAPPED', 'INVOICE_MISSING') AND processed_at >= UTC_TIMESTAMP() - INTERVAL {DIAS} DAY)
                   OR status = 'MULTIPLE_INVOICES')"""),
    ("NC", """SELECT marketplace, mkp_order_id, CONCAT(serie, '-', folio),
                     IF(status = 'ODOO_CREDITED', 'SIN_LIGA_SO', status), LEFT(error_log, 300), processed_at FROM finance.mkp_credit_notes_prod
              WHERE status IN ('UUID_MISMATCH', 'REFACTURA_WAIT_F1', 'MANUAL_REVIEW', 'ERROR', 'INVOICE_CANCELLED_IN_ODOO', 'NC_AS_INVOICE', 'TOTAL_DIFF',
                               'MLREM_DOUBLE_EGRESS', 'AMOUNT_EXCEEDS_INVOICE', 'F1_VIGENTE_SAT', 'SAT_SIN_RESPUESTA')
                 OR (status = 'ODOO_CREDITED_CHECK' AND IFNULL(operation_class, '') <> 'R')
                 OR (status = 'ODOO_CREDITED' AND error_log LIKE 'SIN_LIGA_SO%%')
                 OR (status = 'WAIT_INVOICE_IN_ODOO' AND fecha_timbrado < UTC_TIMESTAMP() - INTERVAL 15 DAY)"""),
    ("Envío acordado", """SELECT marketplace, mkp_order_id, odoo_so_name, status, LEFT(error_log, 300), processed_at FROM finance.mkp_billing_prod
                          WHERE marketplace LIKE 'MERCADO_LIBRE_ENVIO%%'
                            AND status IN ('SIN_SO', 'SO_CANCELADA', 'EN_FACTURA_GLOBAL', 'ENVIO_EN_FACTURA_MELI', 'ERROR', 'ERROR_INCIERTO')"""),
    ("Sustitución", """SELECT marketplace, mkp_order_id, odoo_so_name, status, LEFT(error_log, 300), processed_at FROM finance.mkp_billing_prod
                       WHERE marketplace LIKE 'MERCADO_LIBRE_SUST%%' AND status NOT IN ('SUSTITUIDA', 'YA_SUSTITUIDA', 'SIN_SUSTITUCION')"""),
    ("CFDI sin orden", """SELECT marketplace, mkp_order_id, odoo_so_name, status, LEFT(error_log, 300), processed_at FROM finance.mkp_billing_prod
                          WHERE marketplace LIKE 'MERCADO_LIBRE_CFDI%%' AND status NOT IN ('LIGADO')"""),
]

# Qué significa cada caso y qué se necesita. Clave: (área, estado) o solo el estado.
SIGNIFICADO = {
    ("Factura", "TOTAL_DIFF"): "El total del CFDI de MeLi no coincide con la orden de venta y la diferencia no es envío, cupón ni cashback. Revisar el importe.",
    ("Factura", "ERROR"): "Odoo no aceptó la factura de MeLi. La venta sigue sin factura en Odoo; el detalle dice el motivo.",
    "PROCESSING": "La factura se quedó a la mitad de una corrida desde hace más de un día. Avisar a Data.",
    "ERROR_BG": "Odoo no responde o rechaza todas las facturas del lote desde hace más de un día; el flujo la sigue intentando. Avisar a Data.",
    "NEVER_BILLED_BY_ML": "Pasaron 30 días y MeLi no emitió la factura. Decidir si se reclama a MeLi.",
    "ORDER_NEVER_IN_ODOO": "MeLi facturó la orden, pero en 10 días no apareció su orden de venta en Odoo.",
    "ONLY_NC_IN_ML": "Orden cancelada: MeLi entrega la nota de crédito, pero no la factura.",
    ("Cobro", "ERROR"): "Odoo no aceptó el cobro. El detalle dice el motivo.",
    "ODOO_PAID_CAPPED": "El cobro es mayor que el saldo de la factura: se aplicó hasta el saldo y el resto quedó sin aplicar.",
    "INVOICE_MISSING": "Hay un cobro liberado y la orden no tiene factura publicada en Odoo. Si es un envío acordado, es espera normal: se factura 6 días después del pago.",
    "MULTIPLE_INVOICES": "La orden tiene varias facturas publicadas y no se sabe a cuál va el cobro. Indicar la factura correcta.",
    "UUID_MISMATCH": "La nota de crédito corresponde a una factura distinta de la que está en Odoo.",
    "REFACTURA_WAIT_F1": "Refactura: falta el XML del SAT de la primera factura.",
    "MANUAL_REVIEW": "Nota de crédito que necesita una decisión; el detalle dice por qué.",
    ("NC", "ERROR"): "Odoo no aceptó la nota de crédito. El detalle dice el motivo.",
    ("NC", "TOTAL_DIFF"): "El total de la nota de crédito en Odoo no cuadra con su XML; no se registró.",
    "INVOICE_CANCELLED_IN_ODOO": "La factura de esta nota de crédito está cancelada en Odoo; la nota no se registró.",
    "NC_AS_INVOICE": "La nota de crédito está cargada en Odoo como si fuera factura. Hay que corregir el documento.",
    "WAIT_INVOICE_IN_ODOO": "La nota de crédito lleva más de 15 días esperando que su factura entre a Odoo.",
    "MLREM_DOUBLE_EGRESS": "Doble devolución: ya hay una nota de crédito manual de esta orden y MeLi también emitió la suya. Decidir cuál queda.",
    "AMOUNT_EXCEEDS_INVOICE": "Las notas de crédito de la orden suman más que la factura; esta no se registró.",
    "ODOO_CREDITED_CHECK": "La nota de crédito está en Odoo, pero su importe quedó abierto en la cuenta por cobrar, sin conciliar.",
    "SIN_LIGA_SO": "La nota de crédito está en Odoo, pero no se pudo ligar a la orden de venta. El flujo lo vuelve a intentar.",
    "F1_VIGENTE_SAT": "MeLi emitió una factura que sustituye a la original, pero la original sigue vigente ante el SAT. No se cambia en Odoo hasta que esté cancelada.",
    "SAT_SIN_RESPUESTA": "Hay una factura que sustituye a la original, pero el SAT no confirmó si la original está cancelada. Se vuelve a consultar.",
    "MELI_SIN_RESPUESTA": "MeLi no respondió al consultar la factura vigente. Se vuelve a consultar.",
    ("Sustitución", "PERIODO_CERRADO"): "La sustitución es de un mes cerrado. Entra sola cuando se reabra el periodo.",
    ("Sustitución", "ERROR"): "La sustitución no se terminó en Odoo. El flujo la vuelve a intentar; el detalle dice el motivo.",
    "TOTAL_DISTINTO": "La factura nueva no tiene el mismo total que la original. Revisar antes de sustituir.",
    "SIN_RELACION_04": "MeLi entrega otra factura que no declara que sustituya a la de Odoo. Revisar cuál es la vigente.",
    "F1_TIMBRADA_POR_ODOO": "La factura original la timbró Somos Reyes; no se cancela en automático.",
    "F1_NO_PUBLICADA_EN_ODOO": "La factura original no está publicada en Odoo.",
    "F1_FUERA_DE_ODOO": "La factura original no está en Odoo.",
    "SIN_SO": "Se cobró un envío y la orden no tiene orden de venta en Odoo.",
    "SO_CANCELADA": "Se cobró un envío y la orden de venta está cancelada.",
    "EN_FACTURA_GLOBAL": "La orden está en una factura global: revisar si ya incluye el envío.",
    "ENVIO_EN_FACTURA_MELI": "El envío está en la factura de MeLi de Odoo, pero el CFDI no lo incluye.",
    ("Envío acordado", "ERROR"): "No se pudo facturar el envío. El detalle dice el motivo.",
    "ERROR_INCIERTO": "Se perdió la respuesta de Odoo al facturar el envío: confirmar si la factura existe.",
    "SIN_XML_EN_MELI": "CFDI sin orden: MeLi no entrega su XML.",
}


def significado(area, estado):
    return SIGNIFICADO.get((area, estado)) or SIGNIFICADO.get(estado) or "Revisar el detalle en el archivo adjunto."


db = MySQLdb.connect(host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"), passwd=os.getenv("DB_PASSWORD"),
                     db=os.getenv("DB_NAME"), charset="utf8mb4")
cur = db.cursor()
rows, resumen = [], {}
for area, sql in CONSULTAS:
    cur.execute(sql)
    for r in cur.fetchall():
        rows.append([area, *r, significado(area, r[3])])
        resumen[(area, r[3])] = resumen.get((area, r[3]), 0) + 1
db.close()
print(f"Casos que necesitan a una persona: {len(rows)}")
if rows:
    with open(os.path.join(OUT_DIR, "excepciones_ml.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Área", "Tienda", "Orden", "Referencia", "Estado", "Detalle", "Último proceso", "Qué significa"])
        w.writerows(rows)
    tabla = "".join(f"<tr><td>{html.escape(a)}</td><td>{html.escape(significado(a, e))}</td><td>{html.escape(e)}</td><td style='text-align:right'>{n}</td></tr>"
                    for (a, e), n in sorted(resumen.items()))
    with open(os.path.join(OUT_DIR, "email_body.html"), "w", encoding="utf-8") as f:
        f.write(f"""<p>Casos de Mercado Libre que el flujo automático no puede resolver solo ({len(rows)}). El detalle va en el CSV.</p>
<table border="1" cellpadding="4" style="border-collapse:collapse;font-family:Arial;font-size:12px">
<tr><th>Área</th><th>Qué pasa</th><th>Código</th><th>Casos</th></tr>{tabla}</table>
<p style="font-family:Arial;font-size:12px">Diferencias de total, órdenes sin SO y cobros: últimos {DIAS} días. Lo demás: todo lo que sigue abierto.</p>""")
