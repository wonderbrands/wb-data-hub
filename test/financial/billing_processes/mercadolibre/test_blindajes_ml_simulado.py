# ── Pruebas del 02, 04 y 07 de MeLi con un Odoo y un MySQL simulados (no toca ningún sistema real) ──
# Cada caso carga el script tal cual y sustituye xmlrpc, mysql y time.sleep. El MySQL es SQLite en memoria con las
# mismas tablas; el Odoo guarda facturas, pagos y SO, revierte la transacción si rechaza y permite inyectar fallas:
#   ('account.move', 'create', 'antes')   502 sin commit      ('account.move', 'create', 'despues')  502 con commit
# Uso:  .venv\Scripts\python.exe test\...\test_blindajes_ml_simulado.py            (las dos tiendas)
#       ML_DIR=<carpeta con los scripts de otra versión> para compararla.
import base64
import importlib.util
import os
import re
import sqlite3
import sys
import time
import types
import unittest
import xmlrpc.client
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
PROC = os.path.abspath(os.path.join(HERE, '..', '..', '..', '..', 'processes', 'wonderbrands', 'financial',
                                    'billing_processes', 'mercadolibre'))
ML_DIR = os.path.abspath(os.getenv('ML_DIR', PROC))
sys.path.insert(0, ML_DIR)
sys.dont_write_bytecode = True
TIENDAS = {'25523702': 'MERCADO_LIBRE', '160190870': 'MERCADO_LIBRE_OFICIALES'}
HOY = (datetime.now(timezone.utc) - timedelta(hours=6)).date()
time.sleep = lambda s: None


# ══ MySQL simulado ═══════════════════════════════════════════════════════════
def nueva_bd():
    con = sqlite3.connect(':memory:', check_same_thread=False, isolation_level=None)
    con.execute("ATTACH ':memory:' AS finance")
    con.execute("ATTACH ':memory:' AS somos_reyes")
    con.create_function('NOW', 0, lambda: datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S'))
    con.execute("""CREATE TABLE finance.mkp_billing_prod (id INTEGER PRIMARY KEY, marketplace, mkp_order_id, odoo_so_name, cfdi_uuid,
                   total_amount, xml_data, status, retry_count_loader DEFAULT 0, error_log, created_at DEFAULT CURRENT_TIMESTAMP,
                   processed_at, UNIQUE(marketplace, mkp_order_id))""")
    con.execute("""CREATE TABLE finance.mkp_payments_prod (id INTEGER PRIMARY KEY, marketplace, mkp_order_id, payment_id, amount,
                   date_released, status, error_log, processed_at)""")
    con.execute("CREATE TABLE somos_reyes.ml_financial_transactions_master (order_id, transaction_type, coupon_amount)")
    con.execute("CREATE TABLE somos_reyes.ml_order_update (order_id, pack_id)")
    con.execute("CREATE TABLE somos_reyes.ml_order_discounts (order_id, type, amount_seller, amount_meli, amount_total, quantity)")
    con.execute("""CREATE TABLE somos_reyes.ml_order_payments (payment_id, order_id, seller_id, pay_status, pay_reason_sku, txn_amt,
                   refunded_amt, date_approved)""")
    return con


class Cursor:
    def __init__(self, con, dictionary):
        self.c, self.dictionary = con.cursor(), dictionary

    def execute(self, sql, params=()):
        sql = sql.replace('%s', '?').replace('%%', '%')
        sql = re.sub(r"UTC_TIMESTAMP\(\) - INTERVAL (\?|\d+) DAY", r"datetime('now', '-' || \1 || ' day')", sql)
        sql = sql.replace('ON DUPLICATE KEY UPDATE', 'ON CONFLICT(marketplace, mkp_order_id) DO UPDATE SET')
        sql = re.sub(r'VALUES\((\w+)\)', r'excluded.\1', sql) if 'ON CONFLICT' in sql else sql
        self.c.execute(sql, tuple(str(p) if isinstance(p, datetime) else p for p in params))
        self.rowcount = self.c.rowcount

    def _row(self, r):
        if r is None:
            return None
        cols = [d[0] for d in self.c.description]
        r = [datetime.strptime(v, '%Y-%m-%d %H:%M:%S') if k == 'date_released' and v else v for k, v in zip(cols, r)]
        return dict(zip(cols, r)) if self.dictionary else tuple(r)

    def fetchall(self):
        return [self._row(r) for r in self.c.fetchall()]

    def fetchone(self):
        return self._row(self.c.fetchone())

    def close(self):
        pass


class Conexion:
    def __init__(self, con):
        self.con = con

    def cursor(self, dictionary=False):
        return Cursor(self.con, dictionary)

    commit = rollback = close = lambda self: None


# ══ Odoo simulado ════════════════════════════════════════════════════════════
def cumple(rec, dom):
    dom = list(dom)

    def ev():
        t = dom.pop(0)
        if t == '|':
            a, b = ev(), ev()
            return a or b
        if t == '&':
            a, b = ev(), ev()
            return a and b
        f, op, v = t
        x = rec.get(f)
        if isinstance(x, (list, tuple)) and op in ('=', 'in') and f != 'sale_line_ids':
            x = x[0] if x else False
        if f == 'sale_line_ids':
            return bool(set(x or []) & set(v))
        return {'=': lambda: x == v, '!=': lambda: x != v, 'in': lambda: x in v, 'ilike': lambda: str(v).lower() in str(x or '').lower(),
                '=ilike': lambda: str(v).lower() == str(x or '').lower(), '>=': lambda: x >= v, '<=': lambda: x <= v}[op]()
    ok = True
    while dom:
        ok = ev() and ok
    return ok


class Odoo:
    def __init__(self):
        self.t = {'account.move': {}, 'account.move.line': {}, 'account.payment': {}, 'sale.order': {}, 'sale.order.line': {},
                  'res.partner': {}, 'ir.attachment': {}, 'account.payment.register': {}, 'account.move.send.wizard': {},
                  'account.edi.document': {}}
        self.seq, self.fallas, self.rechazos, self.llamadas, self.timbrado = 1000, [], {}, [], 'ok'
        fijo = lambda i, **k: {i: dict(id=i, **k)}
        self.t['account.account'] = {i: dict(id=i, code=c) for i, c in enumerate(
            ('105.01.004', '105.01.005', '704.23.001', '102.02.009'), 1)}
        self.t['res.country'] = fijo(1, code='MX')
        self.t['l10n_mx_edi.payment.method'] = fijo(3, code='03')
        self.t['account.journal'] = {1: dict(id=1, code='MELI', type='sale'), 2: dict(id=2, code='MLOF', type='sale'),
                                     3: dict(id=3, code='MP', type='bank', default_account_id=[9, 'x']),
                                     4: dict(id=4, code='MPO', type='bank', default_account_id=[4, '102.02.009'])}
        self.t['product.product'] = fijo(77, default_code='C-ENVIO')
        self.t['crm.team'] = fijo(5, name='Team_MercadoLibre')
        self.t['account.tax'] = fijo(14, name='IVA', amount=16, type_tax_use='sale', tax_exigibility='on_payment',
                                     cash_basis_transition_account_id=[1, '209.01.001 IVA'])
        self.t['res.company'] = fijo(1, fiscalyear_lock_date=False)

    def nuevo(self, model, vals):
        self.seq += 1
        self.t[model][self.seq] = dict(vals, id=self.seq)
        return self.seq

    def so(self, orden, name, lineas, state='sale'):
        """lineas: [(producto, código, precio)]"""
        ids = [self.nuevo('sale.order.line', dict(display_type=False, product_id=[p, f'[{c}] x'], product_uom_qty=1.0,
                                                  price_unit=pr, qty_invoiced=0.0)) for p, c, pr in lineas]
        return self.nuevo('sale.order', dict(name=name, partner_id=[50, 'cli'], team_id=[5, 'T'], order_line=ids, state=state,
                                             channel_order_reference=orden))

    def factura(self, origin, total, state='posted', ref=False, uuid=False, dias=0, sol=None, producto=10):
        i = self._crear_factura(dict(invoice_origin=origin, ref=ref, move_type='out_invoice', invoice_date=str(HOY - timedelta(days=dias)),
                                     invoice_line_ids=[(0, 0, dict(product_id=producto, quantity=1, price_unit=total / 1.16,
                                                                   sale_line_ids=[(4, sol)] if sol else []))]))
        self.t['account.move'][i].update(state=state, l10n_mx_edi_cfdi_uuid=uuid, name=f'INV/{i}' if state == 'posted' else False)
        return i

    def _crear_factura(self, v):
        total = round(sum(l[2]['quantity'] * l[2]['price_unit'] for l in v['invoice_line_ids']) * 1.16, 2)
        i = self.nuevo('account.move', dict({'ref': False, 'l10n_mx_edi_cfdi_uuid': False, 'l10n_mx_edi_cfdi_state': False, 'name': False},
                                            **{k: x for k, x in v.items() if k != 'invoice_line_ids'}, state='draft',
                                            amount_total=total, amount_residual=total))
        for l in v['invoice_line_ids']:
            self.nuevo('account.move.line', dict(move_id=[i, ''], product_id=[l[2]['product_id'], '[C-ENVIO] Envío' if l[2]['product_id'] == 77 else '[SKU] x'],
                                                 account_type='income', display_type='product',
                                                 sale_line_ids=[s[1] for s in l[2].get('sale_line_ids', [])]))
        self.nuevo('account.move.line', dict(move_id=[i, ''], product_id=False, account_type='asset_receivable', display_type='payment_term', sale_line_ids=[]))
        return i

    def leer(self, model, r, fields):
        r = dict(r)
        if model == 'sale.order.line':   # como Odoo: cuenta también los borradores
            r['qty_invoiced'] = float(sum(r['id'] in l['sale_line_ids'] and self.t['account.move'][l['move_id'][0]]['state'] != 'cancel'
                                          for l in self.t['account.move.line'].values()))
        if model == 'sale.order':
            r['invoice_ids'] = sorted({l['move_id'][0] for l in self.t['account.move.line'].values() if set(l['sale_line_ids']) & set(r['order_line'])})
        return {k: r.get(k, False) for k in ['id'] + list(fields or r)}

    def buscar(self, model, dom):
        out = []
        for r in self.t.get(model, {}).values():
            r = dict(r)
            if model == 'account.move.line':
                r['parent_state'] = self.t['account.move'][r['move_id'][0]]['state']
                r['product_id.default_code'] = 'C-ENVIO' if r['product_id'] and r['product_id'][0] == 77 else 'SKU'
            if cumple(r, dom):
                out.append(r)
        return out

    def execute_kw(self, db, uid, pwd, model, method, args, kw=None):
        self.llamadas.append((model, method, args))
        kw = kw or {}
        falla = next((f for f in self.fallas if f[:2] == (model, method)), None)
        if falla:
            self.fallas.remove(falla)
        if falla and falla[2] == 'antes':
            raise xmlrpc.client.ProtocolError('odoo', 502, 'Bad Gateway', {})
        out = self.ejecutar(model, method, args, kw)
        if falla:
            raise xmlrpc.client.ProtocolError('odoo', 502, 'Bad Gateway', {})
        return out

    def ejecutar(self, model, method, args, kw):
        if model not in self.t:
            raise xmlrpc.client.Fault(2, f'modelo {model}')
        if method in ('search_read', 'search', 'search_count'):
            rows = self.buscar(model, args[0])[:kw.get('limit')]
            if method == 'search_count':
                return len(rows)
            return [r['id'] for r in rows] if method == 'search' else [self.leer(model, r, kw.get('fields')) for r in rows]
        if method == 'read':
            return [self.leer(model, self.t[model][i], kw.get('fields')) for i in args[0]]
        if method == 'fields_get':
            return {'memo': {}, 'fiscalyear_lock_date': {}}
        if method == 'message_post':
            return 1
        if method == 'create':
            v = args[0]
            if model == 'account.move':
                return self._crear_factura(v)
            return self.nuevo(model, dict(v, _ctx=kw.get('context', {})))
        if method == 'write':
            for i in args[0]:
                self.t[model][i].update({k: x for k, x in args[1].items() if k != 'line_ids'})
            return True
        if method == 'action_post':
            ids = args[0]
            for i in ids:   # todo o nada, como la transacción de Odoo
                m = self.t['account.move'][i]
                if m['state'] != 'draft':
                    raise xmlrpc.client.Fault(2, 'La factura debe estar en borrador')
                if m['invoice_origin'] in self.rechazos:
                    raise xmlrpc.client.Fault(2, self.rechazos[m['invoice_origin']])
            for i in ids:
                m = self.t['account.move'][i]
                m.update(state='posted', name=m['name'] or f'INV/{i}')
            return True
        if method == 'action_send_and_print':
            i = self.t[model][args[0][0] if isinstance(args[0], list) else args[0]]['_ctx']['active_ids'][0]
            if self.timbrado == 'pac':
                raise xmlrpc.client.Fault(2, 'PAC: rechazo')
            if self.timbrado == 'ok':
                assert not self.t['account.move'][i]['l10n_mx_edi_cfdi_uuid'], 'DOBLE CFDI'
                self.t['account.move'][i].update(l10n_mx_edi_cfdi_uuid=f'UUID-{i}', l10n_mx_edi_cfdi_state='sent')
            return {}
        if method == 'action_create_payments':
            w = self.t[model][args[0][0]]
            m = self.t['account.move'][w['_ctx']['active_ids'][0]]
            m['amount_residual'] = 0.0 if w.get('writeoff_account_id') else round(m['amount_residual'] - w['amount'], 2)
            self.nuevo('account.payment', dict(journal_id=w['journal_id'], state='paid', memo=w['communication'], date=w['payment_date'],
                                               amount=w['amount'], reconciled_invoice_ids=[m['id']]))
            raise xmlrpc.client.Fault(1, 'cannot marshal None unless allow_none is enabled')
        raise AssertionError(f'{model}.{method} sin simular')

    def authenticate(self, *a):
        return 7

    # atajos de las pruebas
    def facturas(self, origin, ref=None):
        return [m for m in self.t['account.move'].values() if m['invoice_origin'] == origin and (ref is None or bool(m['ref']) == ref)]

    def veces(self, model, method):
        return sum(c[:2] == (model, method) for c in self.llamadas)


def xml(total, folio, envio=0.0, rfc='XAXX010101000'):
    env = (f'<cfdi:Concepto ClaveProdServ="78102200" Descripcion="Servicios de transporte" Importe="{envio}"><cfdi:Impuestos><cfdi:Traslados>'
           f'<cfdi:Traslado Importe="{envio * .16:.2f}"/></cfdi:Traslados></cfdi:Impuestos></cfdi:Concepto>') if envio else ''
    x = (f'<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" xmlns:tfd="http://www.sat.gob.mx/TimbreFiscalDigital" Serie="MELI" '
         f'Folio="{folio}" Total="{total}" FormaPago="03" MetodoPago="PUE"><cfdi:Receptor Rfc="{rfc}" UsoCFDI="S01" Nombre="N"/>'
         f'<cfdi:Conceptos>{env}</cfdi:Conceptos><cfdi:Complemento><tfd:TimbreFiscalDigital FechaTimbrado="{HOY}T10:00:00"/>'
         f'</cfdi:Complemento></cfdi:Comprobante>')
    return base64.b64encode(x.encode()).decode()


class Base(unittest.TestCase):
    SELLER = '25523702'

    def setUp(self):
        self.mk, self.con, self.odoo = TIENDAS[self.SELLER], nueva_bd(), Odoo()
        os.environ.update(ML_SELLER_ID=self.SELLER, ODOO_URL='https://odoo.simulado', ODOO_DB='d', ODOO_USER='u', ODOO_PASSWORD='p',
                          DB_HOST='h', DB_USER='u', DB_PASSWORD='p', DB_NAME='finance', ENTORNO='prod', DRY_RUN='false',
                          CONFIRMAR_PROD='FACTURAR_ENVIO', DO_STAMPING='true', DESDE='2026-01-01', GRACE_DAYS='6')
        xmlrpc.client.ServerProxy = lambda *a, **k: self.odoo
        mysql = types.ModuleType('mysql')
        mysql.connector = types.ModuleType('mysql.connector')
        mysql.connector.connect = lambda **k: Conexion(self.con)
        mdb = types.ModuleType('MySQLdb')
        mdb.connect = lambda **k: Conexion(self.con)
        sys.modules.update({'mysql': mysql, 'mysql.connector': mysql.connector, 'MySQLdb': mdb})

    def cargar(self, nombre):
        spec = importlib.util.spec_from_file_location('m_' + nombre[:2], os.path.join(ML_DIR, nombre))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        m.log.disabled = True
        return m

    def corrida02(self, veces=1):
        for _ in range(veces):
            m = self.cargar('02_loader_ml_billing.py')
            m.validar_impuesto(m.OdooModelProxy('u', 'd', 'u', 'p'))
            m.reset_stuck_processing_records()
            getattr(m, 'reabrir_total_diff_cashback', lambda: None)()   # no existe en versiones anteriores (ML_DIR)
            vueltas = 0
            while m.process_batch_concurrently():
                vueltas += 1
                self.assertLess(vueltas, 10, 'el 02 no termina')

    def corrida04(self):
        self.cargar('04_loader_ml_payments.py').load_ml_payments_to_odoo()

    def corrida07(self):
        m = self.cargar('07_envio_acordado_ml.py')
        m.os.makedirs, m.open = (lambda *a, **k: None), (lambda *a, **k: open(os.devnull, 'w', encoding='utf-8'))
        m.main()

    def orden(self, n, total=116.0, lineas=None, cfdi=None, envio=0.0, **k):
        self.odoo.so(f'O{n}', f'SO{n}', lineas or [(10, 'SKU', total / 1.16)])
        self.con.execute("INSERT INTO finance.mkp_billing_prod (id, marketplace, mkp_order_id, cfdi_uuid, xml_data, status) VALUES (?,?,?,?,?,?)",
                         (n, self.mk, f'O{n}', f'MELI-{n}', xml(cfdi or total, n, envio, **k), 'PENDING'))

    def descuento(self, n, tipo, meli, vendedor=0.0, piezas=1):
        self.con.execute("INSERT INTO somos_reyes.ml_order_discounts VALUES (?,?,?,?,?,?)",
                         (f'O{n}', tipo, vendedor, meli, meli + vendedor, piezas))

    def fila(self, n, mk=None):
        c = Cursor(self.con, True)
        c.execute("SELECT * FROM finance.mkp_billing_prod WHERE marketplace = %s AND mkp_order_id = %s", (mk or self.mk, f'O{n}'))
        return c.fetchone()

    def pago(self, pid, n, monto, tipo='Producto', status='PENDING', fecha='2026-12-20 10:00:00'):
        self.con.execute("INSERT INTO finance.mkp_payments_prod (marketplace, mkp_order_id, payment_id, amount, date_released, status) "
                         "VALUES (?,?,?,?,?,?)", (self.mk, f'O{n}', pid, monto, fecha, status))
        self.con.execute("INSERT INTO somos_reyes.ml_order_payments VALUES (?,?,?,'approved',?,?,0,?)",
                         (pid, f'O{n}', self.SELLER, tipo, monto, '2026-12-10 10:00:00'))

    def estado_pago(self, pid):
        return self.con.execute("SELECT status FROM finance.mkp_payments_prod WHERE payment_id = ?", (pid,)).fetchone()[0]


class Facturas02(Base):
    def test_lote_sano_una_sola_publicacion(self):
        for n in range(1, 6):
            self.orden(n)
        self.corrida02(2)
        self.assertEqual({self.fila(n)['status'] for n in range(1, 6)}, {'ODOO_INVOICED'})
        self.assertEqual((self.odoo.veces('account.move', 'create'), self.odoo.veces('account.move', 'action_post')), (5, 1))

    def test_rechazada_no_frena_al_lote_y_no_repite_borrador(self):
        for n in range(1, 6):
            self.orden(n)
        self.odoo.rechazos['SO3'] = 'Solo se permite un CFDI nominativo vigente por pedido (ref 502)'
        self.corrida02()
        self.assertEqual([self.fila(n)['status'] for n in range(1, 6)], ['ODOO_INVOICED'] * 2 + ['ERROR'] + ['ODOO_INVOICED'] * 2)
        self.assertIn('nominativo', self.fila(3)['error_log'])
        self.assertEqual((self.fila(3)['retry_count_loader'], self.fila(3)['odoo_so_name']), (1, 'SO3'))
        self.corrida02(3)
        self.assertEqual((self.fila(3)['status'], self.fila(3)['retry_count_loader']), ('ERROR', 2))
        self.assertEqual(len(self.odoo.facturas('SO3')), 1)

    def test_rechazo_que_se_resuelve_reanuda_el_mismo_borrador(self):
        self.orden(1), self.orden(2)
        self.odoo.rechazos['SO1'] = 'rechazo'
        self.corrida02()
        self.odoo.rechazos.clear()
        self.corrida02()
        self.assertEqual(self.fila(1)['status'], 'ODOO_INVOICED')
        self.assertEqual([m['state'] for m in self.odoo.facturas('SO1')], ['posted'])

    def test_502_al_publicar(self):
        for modo in ('antes', 'despues'):
            with self.subTest(modo):
                self.setUp()
                self.orden(1), self.orden(2)
                self.odoo.fallas = [('account.move', 'action_post', modo)]
                self.corrida02()
                self.assertEqual([self.fila(n)['status'] for n in (1, 2)], ['ODOO_INVOICED'] * 2)

    def test_502_persistente_al_publicar_se_retoma(self):
        self.orden(1), self.orden(2)
        self.odoo.fallas = [('account.move', 'action_post', 'antes')] * 7   # 5 del lote + una por factura
        self.corrida02()
        self.assertEqual({(self.fila(n)['status'], self.fila(n)['retry_count_loader']) for n in (1, 2)}, {('ERROR_BG', 0)})
        self.corrida02()
        self.assertEqual([self.fila(n)['status'] for n in (1, 2)], ['ODOO_INVOICED'] * 2)
        self.assertEqual(self.odoo.veces('account.move', 'create'), 2)

    def test_502_al_crear_no_duplica(self):
        for modo, creates in (('despues', 1), ('antes', 2)):
            with self.subTest(modo):
                self.setUp()
                self.orden(1)
                self.odoo.fallas = [('account.move', 'create', modo)]
                self.corrida02(2)
                self.assertEqual(self.fila(1)['status'], 'ODOO_INVOICED')
                self.assertEqual((len(self.odoo.facturas('SO1')), self.odoo.veces('account.move', 'create')), (1, creates))

    def test_502_en_escrituras_posteriores_reanuda(self):
        for modelo, metodo in (('account.move', 'write'), ('ir.attachment', 'create')):
            for modo in ('antes', 'despues'):
                with self.subTest(f'{modelo} {modo}'):
                    self.setUp()
                    self.orden(1, 116.0, cfdi=174.0, envio=50.0)   # con envío del CFDI: la nota del 03 debe sobrevivir
                    self.odoo.fallas = [(modelo, metodo, modo)]
                    self.corrida02(2)
                    self.assertEqual(self.fila(1)['status'], 'ODOO_INVOICED')
                    self.assertIn('(C-ENVIO)', self.fila(1)['error_log'])
                    self.assertEqual((len(self.odoo.facturas('SO1')), len(self.odoo.t['ir.attachment'])), (1, 1))

    def test_502_al_dar_de_alta_cliente(self):
        for modo in ('antes', 'despues'):
            with self.subTest(modo):
                self.setUp()
                self.orden(1, rfc='AAA010101AAA')
                self.odoo.fallas = [('res.partner', 'create', modo)]
                self.corrida02(2)
                self.assertEqual(len(self.odoo.t['res.partner']), 1)
                self.assertEqual(self.odoo.facturas('SO1')[0]['partner_id'], next(iter(self.odoo.t['res.partner'])))
                self.assertEqual(self.fila(1)['status'], 'ODOO_INVOICED')

    def interceptar(self, falla):
        """falla(model, method, args) lanza la excepción antes de que Odoo ejecute."""
        real = self.odoo.ejecutar
        self.odoo.ejecutar = lambda model, method, args, kw: (falla(model, method, args), real(model, method, args, kw))[1]

    def estados(self, ns):
        return {(self.fila(n)['status'], self.fila(n)['retry_count_loader']) for n in ns}

    def test_rechazo_comun_no_gasta_reintentos_y_se_recupera(self):
        ns = range(1, 81)
        for n in ns:
            self.orden(n)
            self.odoo.rechazos[f'SO{n}'] = 'periodo cerrado'
        self.corrida02(3)
        self.assertEqual(self.estados(ns), {('ERROR_BG', 0)})
        self.assertIn('periodo cerrado', self.fila(1)['error_log'])
        self.odoo.rechazos.clear()
        self.corrida02()
        self.assertEqual(self.estados(ns), {('ODOO_INVOICED', 0)})
        self.assertEqual(self.odoo.veces('account.move', 'create'), 80)

    def test_una_factura_que_provoca_502_no_frena_al_lote(self):
        ns = range(1, 41)
        for n in ns:
            self.orden(n)

        def tumba(model, method, args):
            if method == 'action_post' and any(self.odoo.t['account.move'][i]['invoice_origin'] == 'SO7' for i in args[0]):
                raise xmlrpc.client.ProtocolError('odoo', 502, 'Bad Gateway', {})
        self.interceptar(tumba)
        self.corrida02()
        self.assertEqual(self.estados(n for n in ns if n != 7), {('ODOO_INVOICED', 0)})
        self.assertEqual(self.estados([7]), {('ERROR_BG', 0)})

    def test_odoo_caido_no_insiste_una_por_una(self):
        for n in range(1, 41):
            self.orden(n)

        def caido(model, method, args):
            if method == 'action_post':
                raise xmlrpc.client.ProtocolError('odoo', 502, 'Bad Gateway', {})
        self.interceptar(caido)
        self.corrida02()
        self.assertEqual(self.estados(range(1, 41)), {('ERROR_BG', 0)})
        self.assertEqual(self.odoo.veces('account.move', 'action_post'), 5 + 3)

    def test_timeout_de_lectura_es_fallo_de_red(self):
        self.orden(1)
        lenta = [True]

        def lento(model, method, args):
            if lenta[0] and (model, method) == ('account.move.line', 'search_read'):
                raise TimeoutError('timed out')
        self.interceptar(lento)
        self.corrida02()
        self.assertEqual(self.estados([1]), {('ERROR_BG', 0)})
        lenta[0] = False
        self.corrida02(2)
        self.assertEqual(self.estados([1]), {('ODOO_INVOICED', 0)})
        self.assertEqual([m['state'] for m in self.odoo.facturas('SO1')], ['posted'])

    def test_orden_con_502_en_el_numero_sin_so_no_es_502(self):
        self.con.execute("INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, xml_data, status) VALUES (?, 'O67450280', ?, 'PENDING')",
                         (self.mk, xml(116.0, 1)))
        self.corrida02()
        self.assertEqual(self.fila('67450280')['status'], 'ORDER_NOT_ODOO_YET')

    def test_factura_manual_del_envio_no_es_la_del_producto(self):
        for estado in ('posted', 'draft'):
            with self.subTest(estado):
                self.setUp()
                self.orden(1, lineas=[(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], cfdi=116.0)
                manual = self.odoo.factura('SO1', 58.0, estado, producto=77, sol=max(
                    i for i, l in self.odoo.t['sale.order.line'].items() if l['product_id'][0] == 77))
                self.corrida02()
                f = [m for m in self.odoo.facturas('SO1') if m['id'] != manual]
                self.assertEqual((self.fila(1)['status'], [m['amount_total'] for m in f]), ('ODOO_INVOICED', [116.0]))
                self.assertEqual(self.odoo.t['account.move'][manual]['state'], estado)

    def test_envio_acordado_sin_facturar_no_bloquea_el_producto(self):
        self.orden(1, lineas=[(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], cfdi=116.0)
        self.corrida02()
        f = self.odoo.facturas('SO1')
        self.assertEqual((self.fila(1)['status'], len(f), f[0]['amount_total']), ('ODOO_INVOICED', 1, 116.0))
        self.assertNotIn('(C-ENVIO)', self.fila(1)['error_log'])   # el 03 no debe registrar cobro de envío

    def test_envio_acordado_con_cupon(self):
        self.orden(1, lineas=[(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], cfdi=106.0)
        self.con.execute("INSERT INTO somos_reyes.ml_financial_transactions_master VALUES ('O1', 'SETTLEMENT', -10)")
        self.corrida02()
        self.assertEqual((self.fila(1)['status'], self.odoo.facturas('SO1')[0]['amount_total']), ('ODOO_INVOICED', 106.0))

    # ── Cashback de MeLi sumado en la SO (24-dic) ──
    def test_cashback_sumado_en_la_so(self):
        self.orden(1, 3244.0, cfdi=3229.0)
        self.descuento(1, 'cashback', 15.0), self.descuento(1, 'discount', 0.0, 3570.0)
        self.corrida02(2)
        f = self.odoo.facturas('SO1')
        self.assertEqual((self.fila(1)['status'], len(f), round(f[0]['amount_total'], 2)), ('ODOO_INVOICED', 1, 3229.0))
        self.assertIn('cashback de MeLi $15.00', self.fila(1)['error_log'])
        self.assertNotIn('(C-ENVIO)', self.fila(1)['error_log'])

    def test_cashback_por_pieza(self):
        self.orden(1, 234.24, cfdi=199.0)          # 6 piezas x 5.88 = 35.28; diferencia real 35.24
        self.descuento(1, 'cashback', 5.88, piezas=6)
        self.corrida02()
        self.assertEqual((self.fila(1)['status'], round(self.odoo.facturas('SO1')[0]['amount_total'])), ('ODOO_INVOICED', 199))

    def test_cashback_con_cupon_o_con_envio(self):
        self.orden(1, 1031.0, cfdi=1000.0)         # cupón del vendedor 16 + cashback 15
        self.con.execute("INSERT INTO somos_reyes.ml_financial_transactions_master VALUES ('O1', 'SETTLEMENT', -16)")
        self.orden(2, 1015.0, cfdi=1058.0, envio=50.0)   # envío del CFDI 58 y cashback 15
        for n in (1, 2):
            self.descuento(n, 'cashback', 15.0)
        self.corrida02()
        self.assertEqual([(self.fila(n)['status'], round(self.odoo.facturas(f'SO{n}')[0]['amount_total'], 1)) for n in (1, 2)],
                         [('ODOO_INVOICED', 1000.0), ('ODOO_INVOICED', 1058.0)])
        self.assertIn('(C-ENVIO)', self.fila(2)['error_log'])

    def test_cashback_en_carrito(self):
        self.orden(1, 530.0, cfdi=500.0)           # la SO junta dos órdenes, cada una con 15 de cashback
        for o in ('O1', 'O9'):
            self.con.execute("INSERT INTO somos_reyes.ml_order_update VALUES (?, 'P1')", (o,))
        self.descuento(1, 'cashback', 15.0), self.descuento(9, 'cashback', 15.0)
        self.corrida02()
        self.assertEqual((self.fila(1)['status'], round(self.odoo.facturas('SO1')[0]['amount_total'], 2)), ('ODOO_INVOICED', 500.0))

    def test_so_ya_corregida_no_se_toca(self):
        self.orden(1, 3229.0)                      # cuando Yuju deje de sumarlo, hay cashback pero el total ya cuadra
        self.descuento(1, 'cashback', 15.0)
        self.corrida02()
        self.assertEqual((self.fila(1)['status'], round(self.odoo.facturas('SO1')[0]['amount_total'], 2)), ('ODOO_INVOICED', 3229.0))
        self.assertNotIn('cashback', str(self.fila(1)['error_log']))

    def test_cashback_que_no_explica_la_diferencia(self):
        self.orden(1, 3300.0, cfdi=3229.0)         # sobran 71 y el cashback es 15
        self.orden(2, 3214.0, cfdi=3229.0)         # falta dinero en la SO: el cashback no lo arregla
        self.orden(3, 3244.0, cfdi=3229.0)         # lo paga el vendedor: no es este caso
        self.descuento(1, 'cashback', 15.0), self.descuento(2, 'cashback', 15.0), self.descuento(3, 'cashback', 0.0, 15.0)
        self.corrida02(2)
        self.assertEqual([self.fila(n)['status'] for n in (1, 2, 3)], ['TOTAL_DIFF'] * 3)
        self.assertFalse(self.odoo.t['account.move'])

    def test_detenidas_antes_de_la_regla_se_retoman_una_vez(self):
        self.orden(1, 3244.0, cfdi=3229.0), self.orden(2, 3300.0, cfdi=3229.0), self.orden(3, 200.0, cfdi=116.0)
        self.corrida02()                           # el dato del cashback todavía no llega
        self.assertEqual([self.fila(n)['status'] for n in (1, 2, 3)], ['TOTAL_DIFF'] * 3)
        self.descuento(1, 'cashback', 15.0), self.descuento(2, 'cashback', 15.0)
        self.corrida02()
        self.assertEqual([self.fila(n)['status'] for n in (1, 2, 3)], ['ODOO_INVOICED', 'TOTAL_DIFF', 'TOTAL_DIFF'])
        m = self.cargar('02_loader_ml_billing.py')
        m.reabrir_total_diff_cashback()            # la 2 ya se revisó con su cashback; la 3 no tiene
        self.assertEqual([self.fila(n)['status'] for n in (2, 3)], ['TOTAL_DIFF'] * 2)

    def test_sin_la_tabla_de_descuentos_sigue_igual(self):
        self.con.execute("DROP TABLE somos_reyes.ml_order_discounts")
        self.orden(1), self.orden(2, 3244.0, cfdi=3229.0)
        self.orden(3, 126.0, cfdi=116.0)
        self.con.execute("INSERT INTO somos_reyes.ml_financial_transactions_master VALUES ('O3', 'SETTLEMENT', -10)")
        self.corrida02(2)
        self.assertEqual([self.fila(n)['status'] for n in (1, 2, 3)], ['ODOO_INVOICED', 'TOTAL_DIFF', 'ODOO_INVOICED'])

    def test_diferencia_real_sigue_en_total_diff(self):
        self.orden(1, lineas=[(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], cfdi=90.0)
        self.orden(2, 116.0, cfdi=200.0)
        self.corrida02()
        self.assertEqual([self.fila(n)['status'] for n in (1, 2)], ['TOTAL_DIFF'] * 2)
        self.assertFalse(self.odoo.t['account.move'])

    def test_factura_de_envio_no_es_la_del_producto(self):
        self.orden(1, lineas=[(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], cfdi=116.0)
        sol = max(self.odoo.t['sale.order.line'])
        self.odoo.factura('SO1', 58.0, ref='AUTOINV:SO1:ENVIO', uuid='E', sol=sol, producto=77)
        self.corrida02()
        self.assertEqual(self.fila(1)['status'], 'ODOO_INVOICED')
        self.assertEqual([m['amount_total'] for m in self.odoo.facturas('SO1', ref=False)], [116.0])

    def test_producto_ya_facturado_sigue_igual(self):
        self.orden(1)
        self.odoo.factura('SO1', 116.0)
        self.odoo.factura('SO1', 116.0, state='draft')
        self.corrida02()
        self.assertEqual((self.fila(1)['status'], self.odoo.veces('account.move', 'action_post')), ('ALREADY_ODOO_INVOICED', 0))


class Cobros04(Base):
    def facturada(self, n, so=None):
        self.con.execute("INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, odoo_so_name, cfdi_uuid, status) VALUES (?,?,?,?,?)",
                         (self.mk, f'O{n}', so or f'SO{n}', f'MELI-{n}', 'ODOO_INVOICED'))

    def test_cobro_normal_y_repeticion(self):
        self.facturada(1), self.odoo.factura('SO1', 116.0), self.pago('P1', 1, 116.0)
        self.corrida04()
        self.con.execute("UPDATE finance.mkp_payments_prod SET status = 'ERROR'")   # el 502 no dijo si quedó
        self.corrida04()
        self.assertEqual((self.estado_pago('P1'), len(self.odoo.t['account.payment'])), ('ODOO_PAID', 1))

    def test_dos_pagos_iguales_el_mismo_dia(self):
        self.facturada(1)
        f = self.odoo.factura('SO1', 580.0)
        self.pago('P1', 1, 290.0), self.pago('P2', 1, 290.0)
        self.corrida04()
        self.assertEqual((self.estado_pago('P1'), self.estado_pago('P2'), len(self.odoo.t['account.payment'])), ('ODOO_PAID', 'ODOO_PAID', 2))
        self.assertEqual(self.odoo.t['account.move'][f]['amount_residual'], 0)

    def test_pago_viejo_sin_memo_no_se_repite(self):
        self.facturada(1)
        f = self.odoo.factura('SO1', 116.0)
        diario = 3 if self.SELLER == '25523702' else 4
        self.odoo.nuevo('account.payment', dict(journal_id=diario, state='paid', memo='INV/1', date='2026-11-10', amount=116.0, reconciled_invoice_ids=[f]))
        self.pago('P1', 1, 116.0, fecha='2026-11-10 09:00:00')
        self.corrida04()
        self.assertEqual((self.estado_pago('P1'), len(self.odoo.t['account.payment'])), ('ODOO_PAID', 1))

    def test_pago_del_producto_no_cae_en_la_factura_de_envio(self):
        self.facturada(1)
        envio = self.odoo.factura('SO1', 98.99, ref='AUTOINV:SO1:ENVIO', uuid='E')
        self.pago('PROD', 1, 799.60), self.pago('ENV', 1, 99.0, 'Costo de envío')
        self.corrida04()
        self.assertEqual((self.estado_pago('PROD'), self.estado_pago('ENV')), ('INVOICE_MISSING', 'ODOO_PAID'))
        self.assertEqual(self.odoo.t['account.move'][envio]['amount_residual'], 0)
        prod = self.odoo.factura('SO1', 799.60)   # llega la factura del producto: el cobro entra solo
        self.corrida04()
        self.assertEqual((self.estado_pago('PROD'), self.odoo.t['account.move'][prod]['amount_residual']), ('ODOO_PAID', 0))

    def test_envio_en_dos_pagos_y_sin_tipo(self):
        self.facturada(1)
        self.odoo.factura('SO1', 150.0, ref='AUTOINV:SO1:ENVIO', uuid='E')
        self.pago('E1', 1, 100.0, 'Costo de envío'), self.pago('E2', 1, 50.0, 'Costo de envío')
        self.corrida04()
        self.assertEqual((self.estado_pago('E1'), self.estado_pago('E2')), ('ODOO_PAID', 'ODOO_PAID'))
        self.facturada(2)
        self.odoo.factura('SO2', 80.0, ref='AUTOINV:SO2:ENVIO', uuid='E')
        self.pago('E3', 2, 80.0)
        self.con.execute("DELETE FROM somos_reyes.ml_order_payments WHERE payment_id = 'E3'")
        self.corrida04()
        self.assertEqual(self.estado_pago('E3'), 'ODOO_PAID')

    def test_factura_global_sigue_marcada(self):
        self.facturada(1), self.odoo.factura('SO1, SO9', 500.0), self.pago('P1', 1, 116.0)
        self.corrida04()
        self.assertEqual(self.estado_pago('P1'), 'GLOBAL_INVOICE')


    def test_envio_cobrado_antes_de_facturarse_espera(self):
        self.facturada(1)
        prod = self.odoo.factura('SO1', 116.0)
        self.pago('ENV', 1, 58.0, 'Costo de envío', fecha='2026-12-18 10:00:00'), self.pago('PROD', 1, 116.0)
        self.corrida04()
        self.assertEqual((self.estado_pago('ENV'), self.estado_pago('PROD')), ('INVOICE_MISSING', 'ODOO_PAID'))
        envio = self.odoo.factura('SO1', 58.0, ref='AUTOINV:SO1:ENVIO', uuid='E', producto=77)
        self.corrida04()
        self.assertEqual((self.estado_pago('ENV'), [self.odoo.t['account.move'][i]['amount_residual'] for i in (prod, envio)]), ('ODOO_PAID', [0, 0]))

    def test_envio_en_dos_pagos_con_el_producto_abierto(self):
        self.facturada(1)
        prod = self.odoo.factura('SO1', 116.0)
        envio = self.odoo.factura('SO1', 150.0, ref='AUTOINV:SO1:ENVIO', uuid='E', producto=77)
        self.pago('E1', 1, 100.0, 'Costo de envío'), self.pago('E2', 1, 50.0, 'Costo de envío')
        self.corrida04()
        self.assertEqual([self.odoo.t['account.move'][i]['amount_residual'] for i in (prod, envio)], [116.0, 0])

    def test_envio_dentro_de_la_factura_de_meli_sigue_ahi(self):
        """Situaciones A y B: el CFDI de MeLi trae el envío. El cobro llega sin tipo (SETTLEMENT_SHIPPING o '<pago>:ENVIO')."""
        for tipo in (None, 'Costo de envío'):
            with self.subTest(tipo):
                self.setUp()
                self.facturada(1)
                f = self.odoo.factura('SO1', 174.0)
                self.odoo.nuevo('account.move.line', dict(move_id=[f, ''], product_id=[77, '[C-ENVIO] Envío'], account_type='income',
                                                          display_type='product', sale_line_ids=[]))
                self.pago('P1', 1, 116.0), self.pago('P1:ENVIO', 1, 58.0, tipo)
                if not tipo:
                    self.con.execute("DELETE FROM somos_reyes.ml_order_payments WHERE payment_id = 'P1:ENVIO'")
                self.corrida04()
                self.assertEqual((self.estado_pago('P1'), self.estado_pago('P1:ENVIO'), self.odoo.t['account.move'][f]['amount_residual']),
                                 ('ODOO_PAID', 'ODOO_PAID', 0))


class Envio07(Base):
    REF = 'AUTOINV:SO1:ENVIO'

    def setUp(self):
        super().setUp()
        self.ctrl = self.mk.replace('MERCADO_LIBRE', 'MERCADO_LIBRE_ENVIO', 1)
        self.odoo.so('O1', 'SO1', [(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)])
        self.sol = self.odoo.t['sale.order'][max(self.odoo.t['sale.order'])]['order_line'][1]
        self.pago('ENV', 1, 58.0, 'Costo de envío', status='INVOICE_SETTLED')

    def estado(self):
        f = self.fila(1, self.ctrl)
        return f['status'], f['error_log'] or '', f['cfdi_uuid']

    def test_camino_normal_y_repeticion(self):
        self.corrida07(), self.corrida07()
        f = self.odoo.facturas('SO1')
        self.assertEqual((self.estado()[0], len(f), f[0]['state']), ('ENVIO_FACTURADO', 1, 'posted'))
        self.assertEqual((self.estado()[2], self.estado_pago('ENV')), (f[0]['l10n_mx_edi_cfdi_uuid'], 'PENDING'))

    def test_timbrado_fallido_se_ve_y_se_retoma(self):
        for falla in ('pac', 'sin_uuid'):
            with self.subTest(falla):
                self.setUp()
                self.odoo.timbrado = falla
                self.corrida07()
                self.assertEqual(self.estado()[0], 'ERROR')
                self.assertTrue(self.estado()[1].startswith('TIMBRADO_FALLIDO'))
                self.assertEqual(self.estado_pago('ENV'), 'INVOICE_SETTLED')
                self.odoo.timbrado = 'ok'
                self.corrida07(), self.corrida07()
                f = self.odoo.facturas('SO1')
                self.assertEqual((self.estado()[0], len(f), bool(f[0]['l10n_mx_edi_cfdi_uuid'])), ('ENVIO_FACTURADO', 1, True))
                self.assertEqual(self.estado_pago('ENV'), 'PENDING')

    def test_502_al_timbrar_con_cfdi_no_timbra_dos_veces(self):
        self.odoo.fallas = [('account.move.send.wizard', 'action_send_and_print', 'despues')]
        self.corrida07(), self.corrida07()
        self.assertEqual((self.estado()[0], self.odoo.veces('account.move.send.wizard', 'action_send_and_print')), ('ENVIO_FACTURADO', 1))

    def test_sin_cfdi_tras_72_horas_queda_para_finanzas(self):
        self.odoo.factura('SO1', 58.0, ref=self.REF, dias=5, sol=self.sol, producto=77)
        self.corrida07()
        self.assertEqual(self.estado()[0], 'ERROR')
        self.assertIn('72 h', self.estado()[1])
        self.assertEqual(self.odoo.veces('account.move.send.wizard', 'action_send_and_print'), 0)

    def test_borrador_propio_se_retoma(self):
        self.odoo.rechazos['SO1'] = 'Solo se permite un CFDI nominativo vigente por pedido'
        self.corrida07(), self.corrida07()
        self.assertEqual((self.estado()[0], len(self.odoo.facturas('SO1'))), ('ERROR', 1))
        self.assertTrue(self.estado()[1].startswith('SIN_PUBLICAR'))
        self.odoo.rechazos.clear()
        self.corrida07()
        f = self.odoo.facturas('SO1')
        self.assertEqual((self.estado()[0], len(f), f[0]['state'], f[0]['invoice_date']), ('ENVIO_FACTURADO', 1, 'posted', str(HOY)))

    def test_502_al_crear_o_publicar(self):
        for metodo in ('create', 'action_post'):
            for modo in ('antes', 'despues'):
                with self.subTest(f'{metodo} {modo}'):
                    self.setUp()
                    self.odoo.fallas = [('account.move', metodo, modo)]
                    self.corrida07()
                    self.assertEqual(self.estado()[0], 'ERROR_INCIERTO')
                    self.corrida07()
                    f = self.odoo.facturas('SO1')
                    self.assertEqual((self.estado()[0], len(f), bool(f[0]['l10n_mx_edi_cfdi_uuid'])), ('ENVIO_FACTURADO', 1, True))

    def test_envio_en_borrador_ajeno_no_es_facturado(self):
        self.odoo.factura('SO1', 58.0, state='draft', sol=self.sol, producto=77)
        self.corrida07()
        self.assertEqual(self.estado()[0], 'ERROR')
        self.assertTrue(self.estado()[1].startswith('SIN_PUBLICAR'))

    def test_factura_manual_publicada_sigue_igual(self):
        self.odoo.factura('SO1', 58.0, uuid='M', sol=self.sol, producto=77)
        self.corrida07()
        self.assertEqual((self.estado()[0], len(self.odoo.facturas('SO1'))), ('YA_FACTURADO', 1))

    def test_monto_distinto_no_se_timbra(self):
        self.odoo.factura('SO1', 99.0, state='draft', ref=self.REF, sol=self.sol, producto=77)
        self.corrida07()
        self.assertEqual((self.estado()[0], self.odoo.facturas('SO1')[0]['state']), ('ERROR', 'draft'))


class Cadena(Base):
    def test_producto_envio_y_cobros_en_cualquier_orden(self):
        for orden in ('02-07', '07-02'):
            with self.subTest(orden):
                self.setUp()
                self.orden(1, lineas=[(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], cfdi=116.0)
                self.pago('PROD', 1, 116.0), self.pago('ENV', 1, 58.0, 'Costo de envío')
                self.con.execute("UPDATE finance.mkp_payments_prod SET status = 'ESPERA'")
                [self.corrida02, self.corrida07][orden == '07-02']()
                [self.corrida07, self.corrida02][orden == '07-02']()
                self.con.execute("UPDATE finance.mkp_payments_prod SET status = 'PENDING'")
                self.corrida04()
                f = self.odoo.facturas('SO1')
                self.assertEqual(sorted((m['amount_total'], m['amount_residual']) for m in f), [(58.0, 0), (116.0, 0)])


    def test_cobros_antes_que_la_factura_del_envio(self):
        for lineas in ([(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], [(10, 'SKU', 100.0)]):   # CS puede no agregar la C-ENVIO
            with self.subTest(len(lineas)):
                self.setUp()
                self.orden(1, lineas=lineas, cfdi=116.0)
                self.corrida02()
                self.pago('ENV', 1, 58.0, 'Costo de envío', fecha='2026-12-18 10:00:00'), self.pago('PROD', 1, 116.0)
                self.corrida04(), self.corrida07(), self.corrida04()
                self.assertEqual((self.estado_pago('ENV'), self.estado_pago('PROD')), ('ODOO_PAID', 'ODOO_PAID'))
                self.assertEqual(sorted((m['amount_total'], m['amount_residual']) for m in self.odoo.facturas('SO1')), [(58.0, 0), (116.0, 0)])


class Facturas02Oficiales(Facturas02):
    SELLER = '160190870'

    # El 07 no corre en Oficiales: nadie facturaría el envío, así que la orden sigue en TOTAL_DIFF (alerta diaria)
    def test_envio_acordado_sin_facturar_no_bloquea_el_producto(self):
        self.orden(1, lineas=[(10, 'SKU', 100.0), (77, 'C-ENVIO', 50.0)], cfdi=116.0)
        self.corrida02()
        self.assertEqual((self.fila(1)['status'], len(self.odoo.t['account.move'])), ('TOTAL_DIFF', 0))

    test_envio_acordado_con_cupon = None


class Cobros04Oficiales(Cobros04):
    SELLER = '160190870'


class Envio07Oficiales(Envio07):
    SELLER = '160190870'


if __name__ == '__main__':
    unittest.main(verbosity=1)
