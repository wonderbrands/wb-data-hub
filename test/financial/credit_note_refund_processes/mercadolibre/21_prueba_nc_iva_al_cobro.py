"""
21_prueba_nc_iva_al_cobro.py -- prueba en Odoo PRUEBAS de las NC de Mercado Libre con el
impuesto 14 (IVA al cobro, transitoria 209.01.001), pedido de Finanzas (Jero, 29-nov-2026).
Solo corre contra ODOO_TEST_URL (.dev.odoo.com). No escribe en MySQL (las funciones de
02 y 06 reciben una conexion simulada que no hace nada).

Casos (refs PRUEBA-IVA-NC:<caso>:..., se pueden volver a correr sin duplicar):
  C1  Factura ML (02, diario MELI) sin cobrar + NC total (06, MLNC, tipo A).
  C2  Factura ML cobrada (como 04, diario MP) + NC total tipo B + reverso del cobro (06).
  C3  Factura ML cobrada + NC parcial tipo C (bonificacion 30 %) + reverso del cobro (06).
  C4  Factura ML con cobro parcial (50 %) + NC total tipo A: concilia con el saldo y
      revierte lo cobrado (06).
  C5  Factura Amazon Business (diario AMZB, nombre AB-...) con el centavo de IVA ajustado
      por cuadrar_con_cfdi (01) y cobrada completa (como 03).
Por caso se juntan TODOS los asientos (factura, NC, cobros, reversos, centavos y bases de
flujo CBMX) y se escribe cada linea a un CSV, mas el saldo final de 105.x, 208.01.001 y
209.01.001 del caso.
  T1/T2 Transicion: factura emitida antes del cambio (impuesto 38, IVA en la 208), sin cobrar
      (T1) y cobrada (T2), con NC nueva del 06 (impuesto 14).
  P1/P4 (PROPUESTA=true, por defecto): C1 y C4 otra vez publicando la NC (y conciliandola con
      su factura) con contexto no_cash_basis (ya en el 06 desde el 7-dic: C1/C4 la prueban; ver con_propuesta).
  PT1 T1 con la propuesta: el candado no la aplica a una factura con impuesto 38.

Uso (desde esta carpeta):
  ..\\..\\..\\..\\.venv\\Scripts\\python.exe 21_prueba_nc_iva_al_cobro.py
Variables opcionales: OUT_DIR (carpeta de los CSV), REPO_DIR (raiz del repo), LOADER_06 (ruta del 06),
  PRUEBA_SUFIJO (corrida nueva en la misma base: refs y folios distintos), PROPUESTA (true/false).
"""
import os
import sys
import csv
import uuid
import base64
import logging
import importlib.util
from datetime import date, datetime

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.getenv('REPO_DIR') or os.path.join(HERE, '..', '..', '..', '..'))
LOADER_06 = os.getenv('LOADER_06') or os.path.join(HERE, '06_loader_ml_credit_notes.py')
OUT_DIR = os.getenv('OUT_DIR') or os.path.join(HERE, 'finanzas')
ML_DIR = os.path.join(REPO, 'test', 'financial', 'billing_processes', 'mercadolibre')
AMZ_DIR = os.path.join(REPO, 'test', 'financial', 'billing_processes', 'amazon')
STORES_DIR = os.path.join(REPO, 'processes', 'wonderbrands', 'financial', 'billing_processes', 'mercadolibre')

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('prueba_nc_iva')

# PRUEBA_SUFIJO (opcional): otra corrida en la misma base sin reutilizar documentos (refs y folios nuevos)
SUF = os.getenv('PRUEBA_SUFIJO', '').strip().upper()
TAG = f'PRUEBA-IVA-NC{SUF}:'
HOY = date.today().isoformat()
NS_UUID = uuid.UUID('6f1c2a3e-5b7d-4e2a-9c1f-209010010000')
PAGO_METODO = 3   # transferencia
CUENTAS_SALDO = ['105.01.004', '105.01.006', '208.01.001', '209.01.001']


def cargar(nombre, ruta):
    spec = importlib.util.spec_from_file_location(nombre, ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CursorNulo:
    """MySQL simulado: 02 y 06 actualizan sus tablas de control; aqui no se toca MySQL."""
    rowcount = 0

    def execute(self, *a, **k):
        pass

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def close(self):
        pass


class BDNula:
    def cursor(self, *a, **k):
        return CursorNulo()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


BD = BDNula()

# ── 06 en modo pruebas (preflight solo para importar; las funciones se llaman a mano) ──
os.environ.update({'ODOO_TARGET': 'test', 'RUN_MODE': 'preflight', 'ML_SELLER_ID': '25523702'})
os.environ.pop('TAX_ID_MARKETPLACES', None)
sys.path[:0] = [STORES_DIR, ML_DIR, AMZ_DIR]   # ml_stores (06 y 02), 02 y _amz_common
m06 = cargar('ml06', LOADER_06)
if '.dev.odoo.com' not in m06.ODOO_URL or 'test' not in m06.ODOO_DB:
    raise SystemExit(f"CANDADO: solo Odoo de pruebas; recibido {m06.ODOO_URL} ({m06.ODOO_DB})")

# 02 y 01 apuntando a la misma base de pruebas
os.environ.update({'ODOO_URL': m06.ODOO_URL, 'ODOO_DB': m06.ODOO_DB, 'ODOO_USER': m06.ODOO_USER,
                   'ODOO_PASSWORD': m06.ODOO_PASSWORD, 'AMZ_ENTORNO': 'staging',
                   'ODOO_TEST_URL': m06.ODOO_URL, 'ODOO_TEST_DB': m06.ODOO_DB})
ml02 = cargar('ml02', os.path.join(ML_DIR, '02_loader_ml_billing.py'))
ml02.get_db_connection = lambda: BDNula()
import _amz_common as amz  # noqa: E402
amz01 = cargar('amz01', os.path.join(AMZ_DIR, '01_amz_billing.py'))
if amz.ENTORNO != 'staging':
    raise SystemExit("CANDADO: _amz_common no esta en staging")
amz.validar_entorno()

ODOO = m06.Odoo()
CALL_ORIGINAL = ODOO.call


def acc(code):
    return ODOO.call('account.account', 'search', [('code', '=', code)], limit=1)[0]


def journal(code):
    return ODOO.call('account.journal', 'search', [('code', '=', code)], limit=1)[0]


def por_ref(ref):
    r = ODOO.read('account.move', [('ref', '=', ref), ('state', '!=', 'cancel')], ['id'])
    return r[0]['id'] if r else None


def publicar(move_id):
    if ODOO.one('account.move', move_id, ['state'])['state'] == 'draft':
        ODOO.call('account.move', 'action_post', [move_id], retry=False)


def cfdi_xml(tipo, serie, folio, uid_cfdi, conceptos, relacionado=None):
    """CFDI 4.0 minimo con lo que leen 02 y 06 (conceptos, IVA, total, receptor, timbre)."""
    sub = round(sum(round(q * p, 2) for q, p, _ in conceptos), 2)
    iva = round(sum(round(round(q * p, 2) * 0.16, 2) for q, p, _ in conceptos), 2)
    cs = ''.join(
        f'<cfdi:Concepto Cantidad="{q:g}" ValorUnitario="{p:.2f}" Importe="{round(q * p, 2):.2f}" Descripcion="{d}">'
        f'<cfdi:Impuestos><cfdi:Traslados><cfdi:Traslado Base="{round(q * p, 2):.2f}" Impuesto="002" TipoFactor="Tasa" '
        f'TasaOCuota="0.160000" Importe="{round(round(q * p, 2) * 0.16, 2):.2f}"/></cfdi:Traslados></cfdi:Impuestos>'
        f'</cfdi:Concepto>' for q, p, d in conceptos)
    rel = (f'<cfdi:CfdiRelacionados TipoRelacion="01"><cfdi:CfdiRelacionado UUID="{relacionado}"/>'
           f'</cfdi:CfdiRelacionados>') if relacionado else ''
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" '
           f'xmlns:tfd="http://www.sat.gob.mx/TimbreFiscalDigital" Version="4.0" Serie="{serie}" Folio="{folio}" '
           f'Fecha="{HOY}T12:00:00" FormaPago="03" MetodoPago="PUE" SubTotal="{sub:.2f}" Total="{sub + iva:.2f}" '
           f'TipoDeComprobante="{tipo}">{rel}<cfdi:Receptor Rfc="XAXX010101000" Nombre="PUBLICO EN GENERAL" '
           f'UsoCFDI="S01"/><cfdi:Conceptos>{cs}</cfdi:Conceptos><cfdi:Impuestos TotalImpuestosTrasladados="{iva:.2f}"/>'
           f'<cfdi:Complemento><tfd:TimbreFiscalDigital UUID="{uid_cfdi}" FechaTimbrado="{HOY}T12:00:00"/>'
           f'</cfdi:Complemento></cfdi:Comprobante>')
    return base64.b64encode(xml.encode()).decode(), sub, iva


def uuid_de(ref):
    return str(uuid.uuid5(NS_UUID, ref)).upper()


# ── Factura ML por el 02 real (process_single_invoice) ──────────────────────────
def so_libre(usadas):
    sos = ODOO.read('sale.order', [('team_id.name', '=', 'Team_MercadoLibre'), ('state', '=', 'sale'),
                                   ('invoice_ids', '=', False), ('invoice_status', '=', 'to invoice'),
                                   ('id', 'not in', usadas)],
                    ['id', 'name', 'partner_id', 'team_id', 'order_line', 'channel_order_reference'],
                    order='id desc', limit=20)
    for so in sos:   # una sola linea de producto, sin envio ni kits
        ls = ODOO.call('sale.order.line', 'read', so['order_line'],
                       fields=['id', 'name', 'display_type', 'product_id', 'product_uom_qty', 'price_unit'])
        prod = [l for l in ls if not l['display_type'] and 'ENVIO' not in (l['name'] or '').upper()]
        if len(prod) == 1 and prod[0]['product_id'] and prod[0]['price_unit'] > 50:
            return so, ls
    raise Exception("No hay SO de ML sin factura en pruebas")


def factura_ml(caso, n, usadas, impuesto_anterior=None):
    """impuesto_anterior=38 simula una factura emitida ANTES del cambio (IVA directo a la 208)."""
    ref = f"{TAG}{caso}:FAC"
    inv_id = por_ref(ref)
    if inv_id:
        so_name = ODOO.one('account.move', inv_id, ['invoice_origin'])['invoice_origin']
        so = ODOO.read('sale.order', [('name', '=', so_name)], ['id', 'name', 'channel_order_reference'])[0]
        log.info(f"{caso}: factura existente {ODOO.one('account.move', inv_id, ['name'])['name']} ({so_name})")
        return inv_id, so
    so, ls = so_libre(usadas)
    prod = [l for l in ls if not l['display_type'] and 'ENVIO' not in (l['name'] or '').upper()]
    inv_uuid = uuid_de(ref)
    xml_b64, sub, iva = cfdi_xml('I', 'MELI', f'PRUEBANC{SUF}{n}', inv_uuid,
                                 [(l['product_uom_qty'], l['price_unit'], 'Producto') for l in prod])
    proxy = ml02.OdooModelProxy(ml02.ODOO_URL, ml02.ODOO_DB, ml02.ODOO_USER, ml02.ODOO_PASSWORD)
    pm = {p['code']: p['id'] for p in ODOO.read('l10n_mx_edi.payment.method', [], ['code'])}
    parsed = {'uso_cfdi': 'S01', 'forma_pago_code': '03', 'metodo_pago': 'PUE',
              'fecha_timbrado_str': f'{HOY}T12:00:00', 'rfc_receptor': 'XAXX010101000',
              'serie': 'MELI', 'folio': f'PRUEBANC{SUF}{n}', 'total_xml': round(sub + iva, 2)}
    record = {'id': -1, 'mkp_order_id': so['channel_order_reference'], 'cfdi_uuid': inv_uuid, 'xml_data': xml_b64}
    ctx = {'odoo_db': ml02.ODOO_DB, 'uid': proxy.uid, 'odoo_pwd': ml02.ODOO_PASSWORD, 'odoo_url': ml02.ODOO_URL,
           'odoo_user': ml02.ODOO_USER, 'acc_cxc_ml': acc(ml02.ACCOUNT_CODE_CXC_ML), 'models': proxy,
           'so_map': {so['channel_order_reference']: so}, 'lines_map': {l['id']: l for l in ls}, 'invoice_map': {},
           'partner_map': {}, 'xml_parsed_map': {-1: parsed}, 'payment_methods_cache': pm,
           'invoice_journal_id': journal(ml02.INVOICE_JOURNAL_CODE)}
    ml02.validar_impuesto(proxy)
    actual = ml02.TAX_ID_MARKETPLACES
    if impuesto_anterior:
        ml02.TAX_ID_MARKETPLACES = impuesto_anterior
    try:
        res = ml02.process_single_invoice(record, ctx)
    finally:
        ml02.TAX_ID_MARKETPLACES = actual
    if res.get('status') != 'READY_TO_POST':
        raise Exception(f"{caso}: el 02 no dejo la factura lista: {res}")
    ODOO.call('account.move', 'write', [res['inv_id']], {'ref': ref}, retry=False)
    publicar(res['inv_id'])   # el 02 publica por lote despues de process_single_invoice
    log.info(f"{caso}: factura {ODOO.one('account.move', res['inv_id'], ['name'])['name']} ({so['name']})")
    return res['inv_id'], so


# ── Cobro como 04 (ML) / 03 (Amazon) ─────────────────────────────────────────────
MEMO = None


def cobrar(inv_id, journal_id, importe, etiqueta, writeoff=None):
    global MEMO
    if MEMO is None:
        campos = ODOO.call('account.payment', 'fields_get', [], attributes=['type'])
        MEMO = 'memo' if 'memo' in campos else 'ref'
    memo = f"{TAG}{etiqueta}"
    if ODOO.call('account.payment', 'search_count', [(MEMO, '=', memo), ('state', '!=', 'canceled')]):
        return
    ctx = {'active_model': 'account.move', 'active_ids': [inv_id]}
    vals = {'journal_id': journal_id, 'amount': round(importe, 2), 'payment_date': HOY,
            'l10n_mx_edi_payment_method_id': PAGO_METODO, 'communication': memo}
    if writeoff:
        vals.update({'payment_difference_handling': 'reconcile', 'writeoff_account_id': writeoff,
                     'writeoff_label': f'Redondeo {memo}'})
    wiz = ODOO.call('account.payment.register', 'create', vals, context=ctx, retry=False)
    ODOO.call('account.payment.register', 'action_create_payments', [wiz], context=ctx, retry=False)


# ── NC por el 06 real (load_context -> plan_credit_note -> execute_plan) ─────────
def nc_ml(caso, n, inv_id, so, enviada, proporcion=None):
    m06.PREFIX = f"{TAG}{caso}:NC:"
    m06.PREFIX_COBRO = f"{TAG}{caso}:COBRO:"
    m06.PREFIX_CENT = f"{TAG}{caso}:CENT:"
    inv = ODOO.one('account.move', inv_id, ['l10n_mx_edi_cfdi_uuid', 'amount_untaxed'])
    lineas = ODOO.read('account.move.line', [('move_id', '=', inv_id), ('display_type', '=', 'product')],
                       ['quantity', 'price_unit'])
    if proporcion:
        conceptos = [(1, round(inv['amount_untaxed'] * proporcion, 2), 'Bonificacion prueba')]
    else:
        conceptos = [(ln['quantity'], ln['price_unit'], 'Producto') for ln in lineas]
    nc_uuid = uuid_de(f"{TAG}{caso}:NC")
    xml_b64, sub, iva = cfdi_xml('E', 'MELINC', f'PRUEBANC{SUF}{n}', nc_uuid, conceptos, inv['l10n_mx_edi_cfdi_uuid'])
    rec = {'id': -1, 'mkp_order_id': so['channel_order_reference'], 'cfdi_uuid': nc_uuid,
           'related_invoice_uuid': inv['l10n_mx_edi_cfdi_uuid'].upper(), 'serie': 'MELINC', 'folio': f'PRUEBANC{SUF}{n}',
           'subtotal': sub, 'tax_amount': iva, 'total_amount': round(sub + iva, 2), 'fecha_timbrado': datetime.now(),
           'xml_data': xml_b64, 'nc_scope': 'TOTAL' if not proporcion else 'PARCIAL', 'status': 'PENDING',
           'rfc_receptor': 'XAXX010101000'}
    ctx = m06.load_context(ODOO, BD, [rec])
    ctx['evidence'][rec['mkp_order_id']] = 'REFUND (prueba)'
    ctx['so_by_ref'][rec['mkp_order_id']]['effective_date'] = f'{HOY} 12:00:00' if enviada else False
    plan = m06.plan_credit_note(rec, ctx, CFG)
    if plan['status'] != 'READY':
        raise Exception(f"{caso}: el 06 no planeo la NC: {plan['status']} {plan.get('error')}")
    status, fields, refund, notas, ajuste = m06.execute_plan(ODOO, BD, rec, plan, CFG)
    log.info(f"{caso}: NC {refund['name']} tipo {plan['op_class']} {plan['account_code']} | {status} | {notas}")
    return fields['odoo_refund_id'], plan['op_class'], status


def con_propuesta(activa):
    """Propuesta para que la NC de una factura NO cobrada no toque la 208.01.001 (ya está en el 06, 7-dic; esto la simula sobre un 06 anterior).
    Odoo concilia sola la NC con su factura (reversed_entry_id) al publicarla y en ese momento crea
    dos bases de flujo que se cancelan (factura 209->208 y NC 208->209). Con el contexto
    no_cash_basis en ese action_post (y en la conciliación NC <-> factura del paso 1 del 06, por si
    Odoo no la hizo) no se crean. Las demás conciliaciones (cobro, reverso del cobro, centavos)
    se quedan igual: ahí sí debe haber base de flujo.
    Candado: solo si la factura origen tiene IVA al cobro. Una factura anterior al cambio (38, IVA
    ya en la 208) necesita la base de flujo de la NC para regresar ese IVA (casos T1/PT1)."""
    def factura_al_cobro(refund_id):
        mv = ODOO.one('account.move', refund_id, ['move_type', 'reversed_entry_id'])
        return mv['move_type'] == 'out_refund' and mv['reversed_entry_id'] and CALL_ORIGINAL(
            'account.move.line', 'search_count', [('move_id', '=', mv['reversed_entry_id'][0]),
                                                  ('tax_line_id.tax_exigibility', '=', 'on_payment')])

    def call(model, method, *args, **kw):
        if model == 'account.move' and method == 'action_post' and factura_al_cobro(args[0][0]):
            kw['context'] = {**kw.get('context', {}), 'no_cash_basis': True}
        if model == 'account.move.line' and method == 'reconcile':
            movs = {ln['move_id'][0] for ln in CALL_ORIGINAL('account.move.line', 'read', args[0], fields=['move_id'])}
            refunds = [m for m in movs if ODOO.one('account.move', m, ['move_type'])['move_type'] == 'out_refund']
            tipos = {ODOO.one('account.move', m, ['move_type'])['move_type'] for m in movs}
            if tipos <= {'out_invoice', 'out_refund'} and refunds and all(factura_al_cobro(r) for r in refunds):
                kw['context'] = {**kw.get('context', {}), 'no_cash_basis': True}
        return CALL_ORIGINAL(model, method, *args, **kw)
    ODOO.call = call if activa else CALL_ORIGINAL


LOCAL_PROPUESTA = os.getenv('PROPUESTA', 'true').strip().lower() == 'true'   # casos P1 y P4


# ── Factura Amazon Business (como 01) ────────────────────────────────────────────
def factura_b2b(caso, n):
    ref = f"{TAG}{caso}:FAC"
    inv_id = por_ref(ref)
    if inv_id:
        return inv_id, None
    amz_odoo = amz.OdooModelProxy(timeout=300)
    ln = ODOO.read('account.move.line', [('move_id.journal_id.code', '=', 'AMZB'), ('move_id.state', '=', 'posted'),
                                         ('display_type', '=', 'product'), ('product_id', '!=', False)],
                   ['product_id'], limit=1, order='id desc')
    vals = {'move_type': 'out_invoice', 'partner_id': amz.PARTNER_ID_PUBLICO_GENERAL, 'journal_id': journal('AMZB'),
            'name': f'AB-PRUEBANC{SUF}{n}', 'invoice_date': HOY, 'invoice_date_due': HOY, 'ref': ref,
            'l10n_mx_edi_usage': 'G03', 'l10n_mx_edi_payment_method_id': PAGO_METODO,
            'invoice_payment_term_id': False,
            'invoice_line_ids': [(0, 0, {'product_id': ln[0]['product_id'][0], 'quantity': 1, 'price_unit': 1206.29,
                                         'tax_ids': [(6, 0, [amz.TAX_ID_MARKETPLACES])]})]}
    amz.validar_impuesto(amz_odoo)
    inv_id = ODOO.call('account.move', 'create', vals, retry=False)
    # CxC de Amazon + UUID de Amazon (paso de 01), luego el centavo de IVA (cuadrar_con_cfdi de 01)
    rec = ODOO.read('account.move.line', [('move_id', '=', inv_id), ('account_type', '=', 'asset_receivable')], ['id'])
    b2b_uuid = uuid_de(ref)
    ODOO.call('account.move', 'write', [inv_id], {
        'line_ids': [(1, r['id'], {'account_id': acc(amz.ACCOUNT_AMAZON_CXC)}) for r in rec],
        'l10n_mx_edi_cfdi_uuid': b2b_uuid, 'narration': f"CFDI Amazon Business AB-PRUEBANC{SUF}{n} | UUID {b2b_uuid}"},
        context={'tracking_disable': True}, retry=False)
    b = ODOO.one('account.move', inv_id, ['amount_total', 'amount_tax', 'amount_untaxed'])
    cfdi = {'total': round(b['amount_total'] + 0.01, 2), 'taxes': round(b['amount_tax'] + 0.01, 2),
            'subtotal': b['amount_untaxed'], 'discount': 0}
    ajuste = amz01.cuadrar_con_cfdi(amz_odoo, inv_id, cfdi, f'{caso} AB-PRUEBANC{SUF}{n}')
    publicar(inv_id)
    log.info(f"{caso}: factura {ODOO.one('account.move', inv_id, ['name'])['name']} ajuste IVA {ajuste:+.2f}")
    return inv_id, ajuste


# ── Lectura de resultados ────────────────────────────────────────────────────────
def movimientos_caso(docs):
    """Documentos del caso + todo lo conciliado con sus CxC + bases de flujo (CBMX) de los documentos."""
    ids = set(docs)
    for _ in range(2):
        lns = ODOO.read('account.move.line', [('move_id', 'in', list(ids)), ('account_type', '=', 'asset_receivable')],
                        ['matched_debit_ids', 'matched_credit_ids'])
        pids = sorted({p for ln in lns for p in ln['matched_debit_ids'] + ln['matched_credit_ids']})
        if pids:
            for p in ODOO.call('account.partial.reconcile', 'read', pids, fields=['debit_move_id', 'credit_move_id']):
                for k in ('debit_move_id', 'credit_move_id'):
                    ids.add(ODOO.one('account.move.line', p[k][0], ['move_id'])['move_id'][0])
    caba = ODOO.read('account.move', [('tax_cash_basis_origin_move_id', 'in', list(docs))], ['id'])
    ids |= {c['id'] for c in caba}
    return sorted(ids), {c['id'] for c in caba}


def lineas_caso(caso, docs):
    ids, caba = movimientos_caso(docs)
    moves = {m['id']: m for m in ODOO.call('account.move', 'read', ids,
                                           fields=['name', 'journal_id', 'move_type', 'state', 'ref',
                                                   'tax_cash_basis_origin_move_id', 'payment_state'])}
    jcode = {j['id']: j['code'] for j in ODOO.call('account.journal', 'read',
                                                   list({m['journal_id'][0] for m in moves.values()}),
                                                   fields=['code'])}
    filas = []
    for ln in ODOO.read('account.move.line', [('move_id', 'in', ids)],
                        ['move_id', 'account_id', 'debit', 'credit', 'display_type', 'name'], order='move_id, id'):
        m = moves[ln['move_id'][0]]
        filas.append({'caso': caso, 'asiento': m['name'], 'diario': jcode[m['journal_id'][0]], 'tipo': m['move_type'],
                      'estado': m['state'],
                      'base_de_flujo_de': (m['tax_cash_basis_origin_move_id'] or [0, ''])[1],
                      'cuenta': ln['account_id'][1].split(' ')[0], 'tipo_linea': ln['display_type'] or '',
                      'debe': round(ln['debit'], 2), 'haber': round(ln['credit'], 2), 'etiqueta': (ln['name'] or '')[:60]})
    return filas, moves, caba


def saldos(filas):
    s = {}
    for f in filas:
        s[f['cuenta']] = round(s.get(f['cuenta'], 0) + f['debe'] - f['haber'], 2)
    return s


def main():
    global CFG
    log.info(f"Odoo PRUEBAS {m06.ODOO_URL} ({m06.ODOO_DB}) | impuesto NC {m06.TAX_ID_MARKETPLACES} | "
             f"impuesto 02 {ml02.TAX_ID_MARKETPLACES} | impuesto 01 {amz.TAX_ID_MARKETPLACES}")
    CFG = m06.load_config(ODOO)   # incluye validar_impuesto del 06
    m06.TAX_ID_MARKETPLACES, guardado = 38, m06.TAX_ID_MARKETPLACES
    try:
        m06.validar_impuesto(ODOO)
        valida_38 = 'FALLA: el 06 acepto el 38'
    except RuntimeError as e:
        valida_38 = f'OK, el 06 rechaza el 38 ({str(e)[:80]}...)'
    m06.TAX_ID_MARKETPLACES = guardado
    log.info(f"V. {valida_38}")

    j_mp = journal('MP')
    j_amz = amz.find_journal_by_account(amz.OdooModelProxy(timeout=300), amz.ACCOUNT_LIBERACIONES)
    usadas, resultados = [], {}

    # C1: sin cobrar + NC total (A)
    inv, so = factura_ml('C1', 1, usadas); usadas.append(so['id'])
    nc, clase, st = nc_ml('C1', 1, inv, so, enviada=False)
    resultados['C1'] = ([inv, nc], clase, st)

    # C2: cobrada + NC total (B) + reverso del cobro
    inv, so = factura_ml('C2', 2, usadas); usadas.append(so['id'])
    cobrar(inv, j_mp, ODOO.one('account.move', inv, ['amount_total'])['amount_total'], 'C2:COBRO')
    nc, clase, st = nc_ml('C2', 2, inv, so, enviada=True)
    resultados['C2'] = ([inv, nc], clase, st)

    # C3: cobrada + NC parcial (C, 30 %) + reverso del cobro
    inv, so = factura_ml('C3', 3, usadas); usadas.append(so['id'])
    cobrar(inv, j_mp, ODOO.one('account.move', inv, ['amount_total'])['amount_total'], 'C3:COBRO')
    nc, clase, st = nc_ml('C3', 3, inv, so, enviada=True, proporcion=0.30)
    resultados['C3'] = ([inv, nc], clase, st)

    # C4: cobro parcial 50 % + NC total (A)
    inv, so = factura_ml('C4', 4, usadas); usadas.append(so['id'])
    cobrar(inv, j_mp, round(ODOO.one('account.move', inv, ['amount_total'])['amount_total'] / 2, 2), 'C4:COBRO')
    nc, clase, st = nc_ml('C4', 4, inv, so, enviada=False)
    resultados['C4'] = ([inv, nc], clase, st)

    # C5: Amazon Business con centavo de IVA, cobrada completa
    inv, ajuste = factura_b2b('C5', 5)
    cobrar(inv, j_amz, ODOO.one('account.move', inv, ['amount_total'])['amount_total'], 'C5:COBRO')
    resultados['C5'] = ([inv], 'B2B', f'ajuste IVA {ajuste:+.2f}' if ajuste is not None else 'existente')

    # T1/T2: transicion. Factura emitida antes del cambio (impuesto 38, IVA en la 208) y NC nueva (14)
    inv, so = factura_ml('T1', 10, usadas, impuesto_anterior=38); usadas.append(so['id'])
    nc, clase, st = nc_ml('T1', 10, inv, so, enviada=False)
    resultados['T1'] = ([inv, nc], clase, st)
    inv, so = factura_ml('T2', 11, usadas, impuesto_anterior=38); usadas.append(so['id'])
    cobrar(inv, j_mp, ODOO.one('account.move', inv, ['amount_total'])['amount_total'], 'T2:COBRO')
    nc, clase, st = nc_ml('T2', 11, inv, so, enviada=True)
    resultados['T2'] = ([inv, nc], clase, st)

    if LOCAL_PROPUESTA:   # C1 y C4 otra vez, con la propuesta no_cash_basis (ver con_propuesta)
        inv, so = factura_ml('P1', 8, usadas); usadas.append(so['id'])
        con_propuesta(True)
        nc, clase, st = nc_ml('P1', 8, inv, so, enviada=False)
        con_propuesta(False)
        resultados['P1'] = ([inv, nc], clase, st)
        inv, so = factura_ml('P4', 9, usadas); usadas.append(so['id'])
        cobrar(inv, j_mp, round(ODOO.one('account.move', inv, ['amount_total'])['amount_total'] / 2, 2), 'P4:COBRO')
        con_propuesta(True)
        nc, clase, st = nc_ml('P4', 9, inv, so, enviada=False)
        con_propuesta(False)
        resultados['P4'] = ([inv, nc], clase, st)
        inv, so = factura_ml('PT1', 12, usadas, impuesto_anterior=38); usadas.append(so['id'])
        con_propuesta(True)
        nc, clase, st = nc_ml('PT1', 12, inv, so, enviada=False)
        con_propuesta(False)
        resultados['PT1'] = ([inv, nc], clase, st)

    os.makedirs(OUT_DIR, exist_ok=True)
    sello = datetime.now().strftime('%Y-%m-%d_%H%M')
    ruta_lineas = os.path.join(OUT_DIR, f'prueba_nc_iva_al_cobro_lineas_{sello}.csv')
    ruta_saldos = os.path.join(OUT_DIR, f'prueba_nc_iva_al_cobro_saldos_{sello}.csv')
    todas, resumen = [], []
    for caso, (docs, clase, st) in resultados.items():
        filas, moves, caba = lineas_caso(caso, docs)
        todas += filas
        s = saldos(filas)
        doc = [moves[d] for d in docs]
        cxc = sorted({f['cuenta'] for f in filas if f['cuenta'].startswith('105.') and f['asiento'] in
                      [d['name'] for d in doc]})
        resumen.append({'caso': caso, 'clase_nc': clase, 'estado_06': st,
                        'documentos': ' / '.join(f"{d['name']} ({d['payment_state']})" for d in doc),
                        'asientos': ' | '.join(m['name'] for i, m in sorted(moves.items()) if i not in docs),
                        'bases_de_flujo_CBMX': len(caba), 'cxc_documentos': ','.join(cxc),
                        **{c: s.get(c, 0.0) for c in CUENTAS_SALDO}})
        log.info('=' * 100)
        log.info(f"{caso} ({clase}, {st})")
        actual = None
        for f in filas:
            if f['asiento'] != actual:
                actual = f['asiento']
                log.info(f"  {f['asiento']} [{f['diario']}] {f['tipo']}"
                         + (f" base de flujo de {f['base_de_flujo_de']}" if f['base_de_flujo_de'] else ''))
            log.info(f"      {f['cuenta']:<12} Dr {f['debe']:>10,.2f}  Cr {f['haber']:>10,.2f}  [{f['tipo_linea']}]")
        log.info(f"  SALDO DEL CASO: " + ', '.join(f"{c} {s.get(c, 0.0):,.2f}" for c in CUENTAS_SALDO))
    with open(ruta_lineas, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=list(todas[0]))
        w.writeheader()
        w.writerows(todas)
    with open(ruta_saldos, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=list(resumen[0]))
        w.writeheader()
        w.writerows(resumen)
    log.info('=' * 100)
    log.info(f"V. {valida_38}")
    for r in resumen:
        log.info(f"  {r['caso']}: CxC {r['cxc_documentos']} | CBMX {r['bases_de_flujo_CBMX']} | "
                 + ', '.join(f"{c} {r[c]:,.2f}" for c in CUENTAS_SALDO))
    log.info(f"CSV: {ruta_lineas}")
    log.info(f"CSV: {ruta_saldos}")


if __name__ == '__main__':
    main()
