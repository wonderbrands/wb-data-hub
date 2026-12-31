"""
46_cfdi_amazon_faltantes.py -- Registra los CFDI de Amazon que el ETL nunca cargo
en somos_reyes.amz_b2b_invoices: AB-1044 y su NCAB-54, AB-1270 y AB-1427.

ORIGEN (correo de Jero del 24-dic-2026, hoja de ruta 3 y 4). Los UUID, RFC, fechas
y totales salen de su cruce con las emitidas del SAT al 22-dic
(SAT_emitidas_Amazon_AB_NCAB_2026-12-22.csv) y, para NCAB-54, de su XML. La orden
se confirmo con el comprador que da la API de Amazon.

QUE HACE
  1. Pregunta al SAT por cada CFDI. Si alguno no esta Vigente, no sigue.
  2. Inserta en amz_b2b_invoices las filas que faltan (INSERT IGNORE por su clave).
     Regimen, CP, uso y forma de pago van en blanco si no se conocen: no se
     inventan. NCAB-54 los trae de su XML.
  3. AB-1270: su fila de facturacion quedo ODOO_B2B_LINKED con INV/2026/306252, que
     Finanzas cancelo el 24-dic. Vuelve a B2B_SIN_CFDI para que 01 la tome.
  4. Corre los scripts de produccion solo para estas ordenes: 01 vincula los AB
     (no timbra: son CFDI de Amazon), 03 aplica el cobro, 06 y 07 registran la
     NCAB-54 y 08 su reverso.
Lo que ya este hecho no se repite: cada paso trae su propia revalidacion.

Uso:
    & $py 46_cfdi_amazon_faltantes.py                      # simulacion: no escribe
    & $py 46_cfdi_amazon_faltantes.py --aplicar --paso datos
    & $py 46_cfdi_amazon_faltantes.py --aplicar --paso facturas|cobros|nc
"""
import importlib.util
import json
import logging
import os
import sys

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _dir)

APLICAR = '--aplicar' in sys.argv
PASO = sys.argv[sys.argv.index('--paso') + 1] if '--paso' in sys.argv else ''
NC_DIR = os.path.join(_dir, '..', '..', 'credit_note_refund_processes', 'amazon')

EMISOR = 'SRE1410278MA'
# tipo, serie, folio, orden, SO, uuid, fecha, timbrado, rfc, nombre, total, regimen, cp, uso, forma, metodo, relacion
# Traen RFC y nombre del cliente y el repo es publico: viven en barrido_dic/, que no se sube.
with open(os.path.join(_dir, 'barrido_dic', 'cfdis_46.json'), encoding='utf-8') as fh:
    CFDIS = [tuple(c) for c in json.load(fh)]
ORDENES = sorted({c[3] for c in CFDIS})
CANCELADA_1270 = ('702-6075815-8303437', 'INV/2026/306252')

os.environ['AMZ_ORDER_IDS'] = os.environ['AMZ_NC_ORDER_IDS'] = ','.join(ORDENES)
os.environ['AMZ_START_DATE'] = '2026-09-01'          # AB-1044 es una venta de septiembre
os.environ['AMZ_NO_INVOICE_RETRY_HOURS'] = '0'
os.environ['AMZ_NO_INVOICE_MAX_AGE_DAYS'] = '120'
os.environ['AMZ_PAYMENTS_BATCH'] = '100000'          # el filtro por orden va despues de leer

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('46')

from _amz_common import ENTORNO, TBL_BILLING, OdooModelProxy, get_db_connection, validar_entorno  # noqa: E402
import _barrido_dic as B  # noqa: E402


def cargar(nombre, ruta):
    spec = importlib.util.spec_from_file_location(nombre, ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def verificar_sat():
    sat = cargar('sat', os.path.join(_dir, '..', 'walmart', '_sat_descarga.py'))
    for c in CFDIS:
        for intento in range(1, 6):
            try:
                r = sat.consultar_estado(EMISOR, c[8], c[10], c[5])
                break
            except sat.ErrorSAT:
                if intento == 5:
                    raise
        log.info(f"SAT {c[1]}-{c[2]} {c[5]}: {r['estado']}")
        if r['estado'] != 'Vigente':
            sys.exit(f"{c[1]}-{c[2]} no esta Vigente: {r}. No se sigue.")


def insertar(db):
    cur = db.cursor()
    for (tipo, serie, folio, orden, so, uuid, fecha, timbrado, rfc, nombre, total, regimen, cp, uso,
         forma, metodo, rel) in CFDIS:
        cur.execute("SELECT COUNT(*) FROM somos_reyes.amz_b2b_invoices WHERE uuid = %s", (uuid,))
        if cur.fetchone()[0]:
            log.info(f"{serie}-{folio}: ya esta en amz_b2b_invoices")
            continue
        subtotal = round(total / 1.16, 2)
        if not APLICAR:
            log.info(f"{serie}-{folio}: se insertaria ({orden}, {total:,.2f} = {subtotal:,.2f} + "
                     f"{total - subtotal:,.2f})")
            continue
        cur.execute("""
            INSERT IGNORE INTO somos_reyes.amz_b2b_invoices
                (receipt_type, payment_type, receiver_name, discount, issuer_tax_regime, issuer_name, currency,
                 receiver_cfdi_key, order_id, receiver_tax_regime, version, payment_method, date, total,
                 stamping_date, status, issuer_rfc, related_cfdi_relation_type, receiver_rfc, subtotal, series,
                 total_charged_taxes, issuance_zip_code, receiver_tax_residence, uuid, invoice)
            VALUES (%s, %s, %s, '0.00', '601', 'SOMOS REYES', 'MXN', %s, %s, %s, '4.0', %s, %s, %s,
                    %s, 'AUTHORIZED', %s, %s, %s, %s, %s, %s, '54010', %s, %s, %s)""",
                    (tipo, forma, nombre, uso, orden, regimen, metodo, fecha, f"{total:.2f}", timbrado, EMISOR,
                     rel, rfc, f"{subtotal:.2f}", serie, f"{total - subtotal:.2f}", cp, uuid, folio))
        log.info(f"{serie}-{folio}: insertada ({cur.rowcount})")
    db.commit()
    cur.close()


def reabrir_1270(db, odoo):
    orden, factura = CANCELADA_1270
    f = odoo.execute_kw('account.move', 'search_read', [[('name', '=', factura)]],
                        {'fields': ['state', 'l10n_mx_edi_cfdi_sat_state']})
    if len(f) != 1 or f[0]['state'] != 'cancel':
        sys.exit(f"{factura} no esta cancelada en Odoo ({f}). No se reabre la orden.")
    cur = db.cursor()
    cur.execute(f"SELECT status FROM {TBL_BILLING} WHERE marketplace = 'AMAZON' AND mkp_order_id = %s", (orden,))
    estado = cur.fetchone()[0]
    vivas = odoo.execute_kw('account.move', 'search_count', [[
        ('invoice_origin', '=', 'SO10410097'), ('state', '!=', 'cancel'), ('move_type', '=', 'out_invoice')]])
    if estado != 'ODOO_B2B_LINKED' or vivas:
        log.info(f"AB-1270: fila en {estado}, {vivas} factura(s) viva(s): no se cambia")
    elif not APLICAR:
        log.info(f"AB-1270: la fila pasaria de {estado} a B2B_SIN_CFDI ({factura} cancelada)")
    else:
        cur.execute(f"""UPDATE {TBL_BILLING} SET status = 'B2B_SIN_CFDI', retry_count_loader = 0, error_log = %s
                        WHERE marketplace = 'AMAZON' AND mkp_order_id = %s AND status = 'ODOO_B2B_LINKED'""",
                    (f"REABIERTA 46: Finanzas cancelo {factura} el 24-dic-2026; se vincula AB-1270.", orden))
        log.info(f"AB-1270: fila reabierta ({cur.rowcount})")
    db.commit()
    cur.close()


def paso_facturas():
    A01 = cargar('amz_01', os.path.join(_dir, '01_amz_billing.py'))
    # Amazon aun retiene la venta de AB-1427 (DEFERRED) y 01 no lee esas ventas fuera
    # del cierre. Aqui se admiten, solo para ORDENES. Las tres son Business con CFDI de
    # Amazon: no hay nada que timbrar y por eso el timbrado va apagado.
    A01.filtro_deferred = lambda *a, **k: '1 = 1'
    A01.DO_STAMPING = False
    A01.main()


def paso_cobros():
    A03 = cargar('amz_03', os.path.join(_dir, '03_loader_amz_payments.py'))
    leer = A03.fetch_pendientes
    A03.fetch_pendientes = lambda db: [r for r in leer(db) if r['mkp_order_id'] in ORDENES]
    A03.reabrir_cobros_cancelados = lambda *a, **k: []      # lo general lo hace el flujo
    A03.asentar_promos_repartidas = lambda *a, **k: None
    A03.run()


def paso_nc():
    A06 = cargar('amz_06', os.path.join(NC_DIR, '06_classifier_amz_refunds.py'))
    A07 = cargar('amz_07', os.path.join(NC_DIR, '07_loader_amz_credit_notes.py'))
    A08 = cargar('amz_08', os.path.join(NC_DIR, '08_loader_amz_refund_payments.py'))
    for mod in (A06, A08):
        def solo(db, sql, params=(), _leer=mod.leer):
            filas = _leer(db, sql, params)
            return [f for f in filas if f.get('mkp_order_id') in ORDENES] if filas and 'mkp_order_id' in filas[0] \
                else filas
        mod.leer = solo
    A06.run()
    A07.run()
    A08.run()


def reporte(odoo):
    nombres = [f"{c[1]}-{c[2]}" for c in CFDIS]
    for m in odoo.execute_kw('account.move', 'search_read', [[('l10n_mx_edi_cfdi_uuid', 'in', [c[5] for c in CFDIS])]],
                             {'fields': ['name', 'state', 'date', 'invoice_date', 'amount_total', 'amount_residual',
                                         'payment_state', 'partner_id', 'invoice_origin', 'reversed_entry_id']}):
        log.info(f"ODOO {m['name']} {m['state']} contable {m['date']} CFDI {m['invoice_date']} "
                 f"{m['amount_total']:,.2f} saldo {m['amount_residual']:,.2f} {m['payment_state']} | "
                 f"{m['partner_id'][1]} | {m['invoice_origin']} | {(m['reversed_entry_id'] or ['', '-'])[1][:20]}")
        nombres = [n for n in nombres if n != m['name']]
    log.info(f"Sin registrar en Odoo: {', '.join(nombres) or 'ninguno'}")


def main():
    validar_entorno()
    log.info(f"=== 46 CFDI de Amazon faltantes ({ENTORNO}, {'APLICAR ' + PASO if APLICAR else 'simulacion'}) ===")
    odoo = B.SoloLectura(OdooModelProxy(timeout=120))
    if APLICAR and PASO not in ('datos', 'facturas', 'cobros', 'nc'):
        sys.exit("--aplicar necesita --paso datos | facturas | cobros | nc")
    if PASO in ('', 'datos'):
        verificar_sat()
        db = get_db_connection()
        insertar(db)
        reabrir_1270(db, odoo)
        db.close()
    elif APLICAR:
        {'facturas': paso_facturas, 'cobros': paso_cobros, 'nc': paso_nc}[PASO]()
    reporte(odoo)


if __name__ == '__main__':
    main()
