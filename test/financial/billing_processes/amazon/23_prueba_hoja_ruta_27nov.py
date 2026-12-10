"""
23_prueba_hoja_ruta_27nov.py -- prueba en STAGING de los cambios del 27-nov.
Solo corre con AMZ_ENTORNO='staging'.

  T1  CFDI de Amazon a RFC generico (XAXX010101000, modelo "todas las ventas"
      de Amazon Business desde el 27-nov): una Business de la copia sin factura
      se siembra con el miner y su CFDI se cambia a RFC generico en la tabla de
      staging. 01 debe vincularlo en AMZB, al cliente Publico en General (13436),
      con el UUID de Amazon.
  T2  Cobro hibrido (03): una factura del portal (Public user) en 105.01.001 de
      una SO de Amazon se cobra contra su 105.01.001; el debito en 102.02.008.
  T3  Tolerancia de $1.00: el mismo cobro llega $0.60 abajo de la factura; la
      factura debe quedar pagada y los $0.60 contra 704.23.001.

  $env:AMZ_ENTORNO='staging'; ..\\..\\..\\..\\.venv\\Scripts\\python.exe 23_prueba_hoja_ruta_27nov.py
"""
import os
import sys
import json
import logging
import importlib.util
from datetime import datetime

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(_dir)
from _amz_common import (ENTORNO, ODOO_URL, TBL_BILLING, TBL_PAYMENTS, MARKETPLACE,  # noqa: E402
                         validar_entorno, get_db_connection, OdooModelProxy, a_float)

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('prueba_27nov')
RESULTADOS = []


def cargar(nombre, archivo):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(_dir, archivo))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def q(db, sql, params=()):
    cur = db.cursor(dictionary=True)
    cur.execute(sql, params)
    r = cur.fetchall()
    cur.close()
    db.commit()
    return r


def resultado(caso, ok, detalle):
    RESULTADOS.append((caso, 'OK' if ok else 'FALLA', detalle))
    log.info(f"{caso}: {'OK' if ok else 'FALLA'} | {detalle}")


def vivas(odoo, so):
    return odoo.execute_kw('account.move', 'search_read',
                           [[('move_type', '=', 'out_invoice'), ('invoice_origin', '=', so),
                             ('state', '!=', 'cancel')]],
                           {'fields': ['id', 'name', 'journal_id', 'partner_id', 'amount_total',
                                       'l10n_mx_edi_cfdi_uuid', 'invoice_date', 'date', 'state']})


def t1_rfc_generico(db, odoo):
    candidato = None
    for c in q(db, """SELECT i.order_id o, s.name so, i.uuid
                      FROM somos_reyes.amz_b2b_invoices i
                      JOIN somos_reyes.odoo_new_sale_order_live s ON s.channel_order_reference = i.order_id
                      WHERE i.receipt_type = 'I' AND i.date >= '2026-10-01' AND i.date < '2026-11-14'
                        AND (i.status IS NULL OR i.status <> 'CANCEL')
                        AND (i.cancellation_date IS NULL OR i.cancellation_date = '')
                      GROUP BY i.order_id, s.name, i.uuid HAVING COUNT(*) = 1 LIMIT 80"""):
        if c['so'] <= 'SO10408465' and not vivas(odoo, c['so']):
            n = q(db, "SELECT COUNT(*) n FROM somos_reyes.amz_b2b_invoices WHERE order_id=%s AND receipt_type='I'",
                  (c['o'],))[0]['n']
            if n == 1:
                candidato = c
                break
    if not candidato:
        resultado('T1', False, 'sin Business de la copia con CFDI y sin factura')
        return
    orden, so = candidato['o'], candidato['so']
    log.info(f"T1: {so} {orden} (CFDI {candidato['uuid']})")
    os.environ['AMZ_ORDER_IDS'] = orden
    m01 = cargar('m01_t1', '01_amz_billing.py')
    db01 = m01.get_db_connection()
    m01.run_miner(db01)
    q(db, f"""UPDATE {TBL_BILLING}
              SET status = 'PENDING_B2B_LINK',
                  raw_json = JSON_SET(raw_json,
                      '$.cfdi_amazon_business.receiver_rfc', 'XAXX010101000',
                      '$.cfdi_amazon_business.receiver_name', 'PUBLICO EN GENERAL',
                      '$.cfdi_amazon_business.receiver_cfdi_key', 'S01',
                      '$.cfdi_amazon_business.receiver_tax_regime', '616')
              WHERE marketplace = %s AND mkp_order_id = %s""", (MARKETPLACE, orden))
    m01.run_loader(db01)
    db01.close()
    os.environ.pop('AMZ_ORDER_IDS', None)
    fila = q(db, f"SELECT status, error_log FROM {TBL_BILLING} WHERE marketplace=%s AND mkp_order_id=%s",
             (MARKETPLACE, orden))[0]
    fs = vivas(odoo, so)
    ok = (fila['status'] == 'ODOO_B2B_LINKED' and len(fs) == 1
          and fs[0]['partner_id'][0] == 13436 and fs[0]['journal_id'][1].startswith('Facturas Amazon Business')
          and (fs[0]['l10n_mx_edi_cfdi_uuid'] or '').upper() == (candidato['uuid'] or '').upper())
    resultado('T1 RFC generico', ok, f"{so}: {fila['status']} | "
              f"{[(f['name'], f['journal_id'][1][:20], f['partner_id'][1], f['amount_total']) for f in fs]} "
              f"| {fila['error_log']}")


def t2_t3_cobro_hibrido(db, odoo):
    m03 = cargar('m03_t2', '03_loader_amz_payments.py')
    ctx = m03.preparar_contexto(odoo)
    journal_id = m03.resolve_journal(odoo)
    nac = ctx['cuenta_nacionales']
    teams = [t['id'] for t in odoo.execute_kw('crm.team', 'search_read', [[('name', 'ilike', 'Amazon')]],
                                              {'fields': ['id']})]
    lineas = odoo.execute_kw('account.move.line', 'search_read',
                             [[('account_id', '=', nac), ('move_id.move_type', '=', 'out_invoice'),
                               ('parent_state', '=', 'posted'), ('move_id.create_uid', '=', ctx['usuario_portal']),
                               ('move_id.invoice_date', '>', '2026-09-30'),
                               ('move_id.payment_state', '=', 'not_paid')]],
                             {'fields': ['move_id'], 'limit': 300})
    inv = None
    for l in lineas:
        m = odoo.execute_kw('account.move', 'read', [[l['move_id'][0]]],
                            {'fields': ['id', 'name', 'invoice_origin', 'amount_residual', 'amount_total']})[0]
        so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', m['invoice_origin'])]],
                             {'fields': ['name', 'team_id', 'client_order_ref']})
        if so and so[0]['team_id'] and so[0]['team_id'][0] in teams and len(
                odoo.execute_kw('account.move', 'search', [[('invoice_origin', '=', m['invoice_origin']),
                                                            ('move_type', '=', 'out_invoice'),
                                                            ('state', '=', 'posted')]])) == 1:
            inv, so_name = m, so[0]['name']
            break
    if not inv:
        resultado('T2', False, 'sin factura del portal en 105.01.001 de una SO de Amazon en la copia')
        return
    orden = f"PRUEBA27NOV-{so_name}"
    importe = round(a_float(inv['amount_residual']) - 0.60, 2)
    pid = f"PRUEBA27NOV:{orden}"
    cur = db.cursor()
    cur.execute(f"""INSERT INTO {TBL_PAYMENTS} (marketplace, payment_id, mkp_order_id, amount, date_released, status)
                    VALUES (%s, %s, %s, %s, %s, 'PROCESSING')
                    ON DUPLICATE KEY UPDATE amount = VALUES(amount), status = 'PROCESSING'""",
                (MARKETPLACE, pid, orden, importe, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    db.commit()
    cur.close()
    rid = q(db, f"SELECT id FROM {TBL_PAYMENTS} WHERE marketplace=%s AND payment_id=%s", (MARKETPLACE, pid))[0]['id']
    record = {'id': rid, 'mkp_order_id': orden, 'payment_id': pid, 'amount': importe,
              'date_released': datetime.now(), 'status': 'PROCESSING', 'odoo_so_name': so_name,
              'raw_json': None, 'billing_status': None, 'is_business': 0, 'settlement_id': 'PRUEBA27NOV'}
    log.info(f"T2/T3: {inv['name']} ({so_name}) saldo {inv['amount_residual']} | cobro {importe}")
    stats = {'aplicados': 0, 'ya_pagadas': 0, 'monto': 0.0, 'sin_so': [], 'sin_factura': [],
             'multi_factura': [], 'inciertos': [], 'ajustados': [], 'parciales': [],
             'por_settlement': {}, 'sin_envio': [], 'promos': [], 'redondeos': [],
             'cxc_incorrecta': [], 'espera_b2b': [], 'reaplicados': []}
    m03.procesar(odoo, db, journal_id, record, stats, ctx)
    estado = q(db, f"SELECT status, error_log FROM {TBL_PAYMENTS} WHERE id=%s", (rid,))[0]
    r = odoo.execute_kw('account.move', 'read', [[inv['id']]], {'fields': ['payment_state', 'amount_residual']})[0]
    resultado('T2 cobro hibrido', estado['status'] == 'ODOO_PAID' and not stats['cxc_incorrecta'],
              f"{inv['name']}: {estado['status']} | {estado['error_log']}")
    resultado('T3 tolerancia $1', r['payment_state'] in ('paid', 'in_payment') and r['amount_residual'] < 0.005,
              f"{inv['name']}: {r['payment_state']} saldo {r['amount_residual']} | redondeos {stats['redondeos']}")


def main():
    if ENTORNO != 'staging' or ('test' not in ODOO_URL.lower() and '.dev.odoo.com' not in ODOO_URL.lower()):
        raise Exception("Solo corre en staging.")
    validar_entorno()
    db = get_db_connection()
    odoo = OdooModelProxy(timeout=300)
    t1_rfc_generico(db, odoo)
    t2_t3_cobro_hibrido(db, odoo)
    log.info('=' * 70)
    for r in RESULTADOS:
        log.info(f"{r[0]:22} {r[1]:5} {r[2]}")


if __name__ == '__main__':
    main()
