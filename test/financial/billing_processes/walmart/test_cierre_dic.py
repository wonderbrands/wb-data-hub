"""
test_cierre_dic.py
------------------
Pruebas con datos simulados del arreglo previo al cierre de diciembre-2026.
NO toca Odoo, MySQL, el SAT ni Slack: Odoo es un diccionario en memoria, la
tabla de control vive en SQLite (el SQL de MySQL se traduce) y cualquier
conexion de red aborta la prueba.

Cubre: rechazo de Odoo al segundo CFDI nominativo (03 y 07), reintento de ERROR
(01, 03 y 04), peticiones a Fenix con error al cerrar el mes (01 y 04),
cancelaciones que el PAC rechaza (07) y el aviso de regla vencida (07).

Uso:  python test_cierre_dic.py
      WM_SCRIPTS_DIR=<carpeta> python test_cierre_dic.py   (probar otra copia)
"""

import base64
import importlib
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import tempfile
import unittest
import xmlrpc.client
from collections import Counter
from datetime import datetime

# Antes de importar los scripts: load_dotenv() no pisa lo que ya esta definido.
os.environ.update({'WM_ENTORNO': 'staging', 'ODOO_TEST_URL': 'https://simulado.dev.odoo.com',
                   'ODOO_TEST_DB': 'simulado', 'ODOO_TEST_USER': 'x', 'ODOO_TEST_PASSWORD': 'x',
                   'DB_HOST': '127.0.0.1', 'DB_USER': 'x', 'DB_PASSWORD': 'x', 'SLACK_WEBHOOK': '',
                   'WM_PUSH_DESDE': '2026-12-01', 'WM_MAX_FACTURAS': '1000', 'WM_EXCEPCION_NOMINATIVA': '0',
                   'WM_DOBLES_AUTO_HASTA': '2026-12-31', 'WM_DIAS_CIERRE_MES': '2', 'WM_GRACE_DAYS': '7',
                   'WM_REPORTE_DIR': tempfile.mkdtemp(), 'LOG_LEVEL': 'CRITICAL', 'WM_START_DATE': '2026-11-01',
                   'WM_END_DATE': '', 'WM_SOLO_PEDIDOS': '', 'WM_DRY_RUN': '0', 'WM_USAR_CRAWLER': '1'})


def _sin_red(*a, **k):
    raise AssertionError('la prueba intento abrir una conexion de red')


socket.socket.connect = _sin_red
socket.create_connection = _sin_red

sys.path.insert(0, os.getenv('WM_SCRIPTS_DIR') or os.path.dirname(os.path.abspath(__file__)))
logging.disable(logging.CRITICAL)
import _wm_common as wm                                    # noqa: E402
import _sat_descarga as sat                                # noqa: E402
m01 = importlib.import_module('01_wm_miner')
m03 = importlib.import_module('03_wm_loader_pull')
m04 = importlib.import_module('04_wm_billing_push')
m07 = importlib.import_module('07_cancelar_dobles_pg')

PG, CLIENTE = 13436, 501
RFC_CLIENTE = 'COS2206246N3'


# =============================================================================
# TABLA DE CONTROL EN SQLITE
# =============================================================================

def traducir(sql):
    sql = sql.replace(wm.TBL_BILLING, 'control').replace('somos_reyes.', '')
    sql = re.sub(r'NOW\(\) - INTERVAL (\d+) HOUR', r"datetime('now', '-\1 hours')", sql)
    sql = re.sub(r'NOW\(\) - INTERVAL %s HOUR', "datetime('now', '-' || %s || ' hours')", sql)
    sql = sql.replace('NOW()', "datetime('now')").replace('TIMESTAMPDIFF(MINUTE,', "minutos('M',")
    sql = re.sub(r'CAST\(%s AS JSON\)', 'json(%s)', sql)
    sql = sql.replace('ON DUPLICATE KEY UPDATE', 'ON CONFLICT(marketplace, mkp_order_id) DO UPDATE SET')
    sql = re.sub(r'VALUES\((\w+)\)', r'excluded.\1', sql)
    sql = re.sub(r'\bIF\(', 'iif(', sql)
    # update_fila asigna raw_json dos veces; MySQL las aplica en orden y SQLite solo
    # la ultima: se anida la primera dentro de la segunda.
    doble = re.search(r"raw_json = (JSON_SET\(.*?json\(%s\)\)), raw_json = ", sql)
    if doble:
        sql = sql[:doble.start()] + 'raw_json = ' + sql[doble.end():].replace('COALESCE(raw_json,', f'COALESCE({doble.group(1)},', 1)
    return sql.replace('%s', '?').replace('%%', '%')


class Cursor:
    def __init__(self, con, dictionary):
        self.c, self.dic = con.cursor(), dictionary

    def execute(self, sql, params=()):
        self.c.execute(traducir(sql), tuple(params))

    def executemany(self, sql, filas):
        self.c.executemany(traducir(sql), filas)

    def _f(self, r):
        return dict(zip([d[0] for d in self.c.description], r)) if self.dic and r is not None else r

    def fetchall(self):
        return [self._f(r) for r in self.c.fetchall()]

    def fetchone(self):
        return self._f(self.c.fetchone())

    rowcount = property(lambda self: self.c.rowcount)

    def close(self):
        self.c.close()


class Db:
    def __init__(self):
        self.con = sqlite3.connect(':memory:')
        self.con.create_function('JSON_UNQUOTE', 1, lambda v: v)
        self.con.create_function('LOCATE', 2, lambda a, b: (b or '').find(a) + 1)
        self.con.create_function('SUBSTRING_INDEX', 3, lambda s, d, n: s.split(d)[0])
        self.con.create_function('minutos', 3, lambda u, a, b: int(
            (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() // 60))
        self.con.executescript("""
            CREATE TABLE control (id INTEGER PRIMARY KEY, marketplace TEXT, mkp_order_id TEXT, odoo_so_name TEXT,
              cfdi_uuid TEXT, total_amount REAL, raw_json TEXT, xml_data TEXT, status TEXT, error_log TEXT,
              retry_count INT DEFAULT 0, retry_count_loader INT DEFAULT 0, processed_at TEXT,
              UNIQUE(marketplace, mkp_order_id));
            CREATE TABLE wm_financial_transactions_master (type TEXT, customer_order_id TEXT, purchase_order_id TEXT,
              so_prime_line_sub_line_no TEXT, so TEXT, sku TEXT, quantity INT, price_without_tax_amount REAL,
              tax_amount REAL, price_amount REAL, fulfillment_type TEXT, order_status TEXT, order_date TEXT);
            CREATE TABLE wm_order_line (customer_order_id TEXT, so_prime_line_sub_line_no TEXT, status TEXT,
              seller_id TEXT, seller_name TEXT, upc TEXT);
            CREATE TABLE odoo_new_sale_order_live (name TEXT, state TEXT, team_name TEXT, invoice_status TEXT,
              channel_order_reference TEXT, channel_order_id TEXT);
            CREATE TABLE wm_fenix_invoices_report (uuid TEXT, tipo_documento TEXT, pedido TEXT, iderp TEXT,
              cantidad INT, subtotal REAL, descuento REAL, total_factura REAL, estado_cfdi TEXT, rfc_receptor TEXT,
              fecha_creacion TEXT);""")

    def cursor(self, dictionary=False):
        return Cursor(self.con, dictionary)

    def commit(self):
        self.con.commit()

    def close(self):
        pass          # la prueba lee la tabla despues de main()

    # ---- ayudas de la prueba
    def fila(self, clave, mkp='WALMART'):
        c = self.cursor(True)
        c.execute('SELECT * FROM control WHERE marketplace = %s AND mkp_order_id = %s', (mkp, clave))
        return c.fetchone()

    def poner(self, clave, status, mkp='WALMART', hace_dias=1, **k):
        k = dict({'retry_count_loader': 0}, **k)
        if isinstance(k.get('raw_json'), dict):
            k['raw_json'] = json.dumps(k['raw_json'])
        campos = ['marketplace', 'mkp_order_id', 'status'] + list(k)
        self.con.execute(f"INSERT INTO control ({','.join(campos)}, processed_at) VALUES "
                         f"({','.join('?' * len(campos))}, datetime('now', '-{hace_dias} days'))",
                         [mkp, clave, status] + list(k.values()))


# =============================================================================
# ODOO EN MEMORIA
# =============================================================================

class Odoo:
    """Lo minimo de Odoo que usan 03, 04 y 07, con el control de un solo CFDI
    nominativo vigente por pedido."""

    def __init__(self):
        self.t = {'sale.order': {}, 'sale.order.line': {}, 'account.move': {}, 'account.move.line': {},
                  'res.partner': {PG: {'id': PG, 'vat': 'XAXX010101000'},
                                  CLIENTE: {'id': CLIENTE, 'vat': RFC_CLIENTE}},
                  'ir.attachment': {}, 'account.edi.document': {}, 'l10n_mx_edi.document': {},
                  'account.move.send.wizard': {},
                  'res.company': {1: {'id': 1, 'fiscalyear_lock_date': '2026-03-31', 'sale_lock_date': False,
                                      'hard_lock_date': False}}}
        self.n = 1000
        self.excepcion_walm = False   # Finanzas dio la excepcion en Odoo
        self.pac = 'cancela'          # 'cancela' | 'rechaza'
        self.falla_post = []          # mensajes de Fault por consumir en action_post
        self.falla_lectura = None     # modelo cuya lectura truena
        self.falla_timbre = 0         # veces que el PAC no timbra
        self.llamadas = Counter()

    def nuevo(self, modelo, **v):
        self.n += 1
        self.t[modelo][self.n] = dict(v, id=self.n)
        return self.n

    def so(self, nombre, sku, qty, precio):
        lin = self.nuevo('sale.order.line', name=sku, sequence=10, display_type=False,
                         product_id=[9, f'[{sku}] Producto'], product_uom=[1, 'U'], product_uom_qty=qty,
                         qty_invoiced=0, qty_delivered=qty, price_unit=round(precio / 1.16, 6), discount=0, tax_id=[14])
        self.nuevo('sale.order', name=nombre, state='sale', amount_total=qty * precio, team_id=[7, 'Team_Walmart'], invoice_status='to invoice',
                   invoice_ids=[], order_line=[lin], partner_id=[PG, 'PG'], date_order='2026-12-01')
        return lin

    def factura(self, so, partner, lin, qty, total, estado='posted', ref='', uuid=False, cfdi_state='sent', nombre=None):
        """Factura que ya existia."""
        i = self._crear({'invoice_origin': so, 'partner_id': partner, 'ref': ref, 'journal_id': 1,
                         'invoice_line_ids': [(0, 0, {'product_id': 9, 'quantity': qty, 'discount': 0,
                                                      'price_unit': total / 1.16 / qty, 'sale_line_ids': [(4, lin)]})]})
        m = self.t['account.move'][i]
        m.update(state=estado, l10n_mx_edi_cfdi_uuid=uuid, l10n_mx_edi_cfdi_state=cfdi_state,
                 invoice_date='2026-12-05', name=nombre or f'INV/{i}')
        return i

    def vivas(self, so):
        return [m for m in self.t['account.move'].values() if m['invoice_origin'] == so and m['state'] != 'cancel']

    def _crear(self, v):
        base = sum(round(l[2]['quantity'] * l[2]['price_unit'], 2) for l in v['invoice_line_ids'])
        iva = round(base * .16, 2)
        i = self.nuevo('account.move', move_type='out_invoice', state='draft', ref=v.get('ref') or '',
                       invoice_origin=v['invoice_origin'], partner_id=[v['partner_id'], 'P'], name='/',
                       journal_id=[v.get('journal_id', 1), 'J'], amount_untaxed=round(base, 2), amount_tax=iva,
                       amount_total=round(base + iva, 2), payment_state='not_paid', l10n_mx_edi_cfdi_uuid=False,
                       l10n_mx_edi_cfdi_state=False, invoice_date=v.get('invoice_date') or False)
        for l in v['invoice_line_ids']:
            sl = l[2]['sale_line_ids'][0][1]
            self.t['sale.order.line'][sl]['qty_invoiced'] += l[2]['quantity']   # el borrador cuenta
            self.nuevo('account.move.line', move_id=i, display_type='product', quantity=l[2]['quantity'],
                       product_id=self.t['sale.order.line'][sl]['product_id'], sale_line_ids=[sl], price_subtotal=base,
                       price_unit=l[2]['price_unit'], discount=0, account_type='income', account_id=[2, 'V'])
        self.nuevo('account.move.line', move_id=i, display_type='payment_term', account_type='asset_receivable',
                   account_id=[10, 'CXC'])
        return i

    def _cancelar(self, i):
        m = self.t['account.move'][i]
        m.update(state='cancel', l10n_mx_edi_cfdi_state='cancel')
        for l in self.t['account.move.line'].values():
            if l['move_id'] == i and l['display_type'] == 'product':
                self.t['sale.order.line'][l['sale_line_ids'][0]]['qty_invoiced'] -= l['quantity']

    def _publicar(self, i):
        m = self.t['account.move'][i]
        if self.falla_post:
            raise xmlrpc.client.Fault(2, self.falla_post.pop(0))
        generico = self.t['res.partner'][m['partner_id'][0]]['vat'] in wm_genericos
        otras = [x for x in self.vivas(m['invoice_origin']) if x['id'] != i and x['state'] == 'posted'
                 and self.t['res.partner'][x['partner_id'][0]]['vat'] not in wm_genericos]
        if otras and not generico and not self.excepcion_walm:
            raise xmlrpc.client.Fault(2, f"El pedido {m['invoice_origin']} ya tiene la factura nominativa "
                                         f"{otras[0]['name']} vigente (RFC {RFC_CLIENTE}).\n\nSolo se permite un CFDI "
                                         f"nominativo vigente por pedido. Para facturar de nuevo, primero emite la "
                                         f"nota de crédito que revierta esa factura por completo.")
        m['state'] = 'posted'
        m['invoice_date'] = m['invoice_date'] or 'HOY'

    def _cumple(self, r, dom):
        def term(c):
            campo, op, val = c
            v = r.get(campo)
            if isinstance(v, list) and v and op != 'in' and isinstance(val, (int, str)):
                v = v[0]
            if op == '=':
                return v == val
            if op == '!=':
                return v != val
            if op == 'in':
                return v in val
            if op in ('like', '=like'):
                return str(val).strip('%') in (v or '')
            raise NotImplementedError(op)

        def expr(i):
            if dom[i] in ('&', '|'):
                a, j = expr(i + 1)
                b, k = expr(j)
                return ((a and b) if dom[i] == '&' else (a or b)), k
            return term(dom[i]), i + 1
        i, ok = 0, True
        while i < len(dom):
            v, i = expr(i)
            ok = ok and v
        return ok

    def execute_kw(self, modelo, metodo, args, kwargs=None, **_):
        self.llamadas[f'{modelo}.{metodo}'] += 1
        if metodo in ('search', 'search_read', 'read') and modelo == self.falla_lectura:
            raise ConnectionError('Odoo no responde')
        if metodo in ('search', 'search_read'):
            rs = [dict(r) for r in self.t[modelo].values() if self._cumple(r, args[0])]
            return [r['id'] for r in rs] if metodo == 'search' else rs
        if metodo == 'read':
            return [dict(self.t[modelo][i]) for i in args[0]]
        if modelo == 'account.move':
            i = args[0] if metodo == 'message_post' else args[0][0] if isinstance(args[0], list) else None
            if metodo == 'create':
                return self._crear(args[0])
            if metodo == 'action_post':
                return self._publicar(i)
            if metodo == 'unlink':
                self._cancelar(i)
                return self.t[modelo].pop(i)
            if metodo == 'write':
                v = {k: x for k, x in args[1].items() if k not in ('line_ids', 'invoice_line_ids')}
                if 'journal_id' in v:
                    v['journal_id'] = [v['journal_id'], 'WALM']
                self.t[modelo][i].update(v)
                for c in args[1].get('line_ids', []):
                    self.t['account.move.line'][c[1]].update({k: [x, ''] for k, x in c[2].items()})
                return True
            if metodo == 'button_request_cancel':
                return {'res_model': 'asistente', 'context': {'id': i}}
            if metodo in ('message_post', 'l10n_mx_edi_cfdi_try_sat'):
                return True
        if modelo == 'asistente':
            if metodo == 'fields_get':
                return {'cancellation_reason': {'selection': [['02', '02']]}}
            if metodo == 'create':
                return kwargs['context']['id']
            i = kwargs['context']['id']
            if self.pac == 'cancela':
                self._cancelar(i)
            else:
                self.nuevo('l10n_mx_edi.document', move_id=i, state='invoice_cancel_requested_failed',
                           message='798 rechazado por el PAC')
            return True
        if modelo == 'account.move.send.wizard' and metodo == 'action_send_and_print':
            if self.falla_timbre:
                self.falla_timbre -= 1
                raise xmlrpc.client.Fault(1, 'PAC sin servicio')
            self.t['account.move'][kwargs['context']['active_ids'][0]]['l10n_mx_edi_cfdi_uuid'] = 'WB-NUEVO'
            return True
        if metodo == 'create':
            return self.nuevo(modelo, **args[0])
        raise NotImplementedError(f'{modelo}.{metodo}')


wm_genericos = ('XAXX010101000', 'XEXX010101000')


def xml_cfdi(uuid, total, folio, upc='111', rfc=RFC_CLIENTE, fecha='2026-12-10T10:00:00'):
    base = round(total / 1.16, 2)
    x = (f'<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" Serie="FI" Folio="{folio}" Fecha="{fecha}" '
         f'SubTotal="{base}" Total="{total}" TipoDeComprobante="I" FormaPago="03" MetodoPago="PUE">'
         f'<cfdi:Emisor Rfc="{wm.RFC_EMISOR}"/><cfdi:Receptor Rfc="{rfc}" Nombre="C" UsoCFDI="G03"/><cfdi:Conceptos>'
         f'<cfdi:Concepto Cantidad="1" ValorUnitario="{base}" Importe="{base}" NoIdentificacion="{upc}"/>'
         f'</cfdi:Conceptos><cfdi:Impuestos TotalImpuestosTrasladados="{round(total - base, 2)}"/><cfdi:Complemento>'
         f'<tfd:TimbreFiscalDigital xmlns:tfd="http://www.sat.gob.mx/TimbreFiscalDigital" UUID="{uuid}" '
         f'RfcProvCertif="ICA050422AA6"/></cfdi:Complemento></cfdi:Comprobante>')
    return base64.b64encode(x.encode()).decode()


# =============================================================================
# PRUEBAS
# =============================================================================

class Base(unittest.TestCase):
    PRECIO = 1160.0

    def setUp(self):
        self.db, self.odoo, self.slack = Db(), Odoo(), []
        catalogos = {'formas_pago': {}, 'mx_country_id': 1, 'cuenta_cxc': 107, 'cuenta_merc_no_enviada': 205,
                     'team_walmart': 7, 'diario_walmart': 235}
        self.sat_estado = 'Vigente'
        sat.consultar_estado = lambda *a: {'estado': self.sat_estado, 'estatus_cancelacion': '', 'codigo': 'S'}
        for m in (m01, m03, m04, m07):
            m.get_db_connection = lambda: self.db
            m.notify_slack = self.slack.append
            for nombre, f in (('OdooModelProxy', lambda: self.odoo), ('validar_entorno', lambda: None),
                              ('cargar_catalogos', lambda o: catalogos),
                              ('conciliar_salida', lambda *a: {'estado': 'SIN_SALIDA', 'detalle': ''}),
                              ('ejecutar_sin_retorno', lambda *a: True),
                              ('get_journal_id', lambda *a: 235)):
                if hasattr(m, nombre):
                    setattr(m, nombre, f)
        m01.llenar_xml_desde_repositorio = lambda db: 0
        m07.m03 = m03
        m07.CARPETA_COPIA = tempfile.mkdtemp()
        self.excepcion(False)
        self.hoy('2026-12-26 10:30:00')

    def tearDown(self):
        self.db.con.close()

    def hoy(self, texto):
        d = datetime.fromisoformat(texto)
        for m in (wm, m01, m03, m04, m07):
            if hasattr(m, 'HOY_CORRIDA'):
                m.HOY_CORRIDA = d
            if hasattr(m, 'ahora_cdmx'):
                m.ahora_cdmx = lambda: d

    def excepcion(self, valor):
        for m in (wm, m03, m07):
            m.EXCEPCION_NOMINATIVA = valor

    # ---- escenarios
    def pedido_wm(self, so='SO1', pedido='6001', piezas=3, status='PENDING_WM_LINK'):
        """SO con `piezas` CFDI de Walmart del mismo cliente."""
        lin = self.odoo.so(so, 'SKU1', piezas, self.PRECIO)
        claves = []
        for n in range(1, piezas + 1):
            uuid = f'{pedido}-{n}'.upper()
            raw = {'customer_order_id': pedido, 'tipo': 'WM', 'lineas': [{'sku': 'SKU1'}],
                   'linea': {'iderp': f'{pedido}-1', 'sku': 'SKU1', 'quantity': piezas,
                             'price_amount': self.PRECIO * piezas}}
            self.db.poner(f'{pedido}:{uuid}', status, odoo_so_name=so, cfdi_uuid=uuid, total_amount=self.PRECIO,
                          raw_json=raw, xml_data=xml_cfdi(uuid, self.PRECIO, f'{pedido}{n}'))
            claves.append(f'{pedido}:{uuid}')
        return lin, claves

    def pedido_wb(self, so='SO2', pedido='7001', fecha='2026-12-28 12:00:00', peticion=None, publicada=None):
        """Venta que nadie facturo con Walmart, con sus filas en las tablas de Data."""
        self.odoo.so(so, 'SKU1', 1, self.PRECIO)
        c = self.db.con
        c.execute("INSERT INTO wm_financial_transactions_master VALUES ('Order',?,?,?,?,'SKU1',1,1000,160,?,'WFS','',?)",
                  (pedido, f'609{pedido}', f'{pedido}-1', so, self.PRECIO, fecha))
        c.execute("INSERT INTO wm_order_line VALUES (?,?,'Delivered','10001041851','SOMOS-REYES','111')",
                  (pedido, f'{pedido}-1'))
        c.execute("INSERT INTO odoo_new_sale_order_live VALUES (?,'sale','Team_Walmart','to invoice',?,?)",
                  (so, pedido, pedido))
        if peticion:
            self.db.poner(f'PRECFDI:{pedido}', peticion, mkp='WALMART_FENIX',
                          raw_json={'cfdiid': 1, 'iderp': f'{pedido}-1', 'orderno': pedido,
                                    'fechapublicacion': publicada or '2026-12-28 13:00:00.123'})

    def corre_01_y_04(self):
        self.db.con.execute("INSERT OR REPLACE INTO control (marketplace, mkp_order_id, status, processed_at) "
                            "VALUES ('WALMART_FENIX','ETL:ULTIMA_CORRIDA','OK',datetime('now'))")
        m01.main()
        m04.main()

    def corre_07(self, *args):
        sys.argv = ['07', '--aplicar', *args]
        m07.main()

    def estados(self, claves):
        return [self.db.fila(k)['status'] for k in claves]


class SegundaNominativa(Base):
    def test_entra_el_primero_y_los_demas_esperan_sin_borrador(self):
        _, k = self.pedido_wm()
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED', 'WM_NOMINATIVA_UNICA', 'WM_NOMINATIVA_UNICA'])
        self.assertEqual([m['state'] for m in self.odoo.vivas('SO1')], ['posted'])
        self.assertEqual([self.db.fila(x)['retry_count_loader'] for x in k], [0, 0, 0])
        self.assertIn('esperan_excepcion_nominativa=2', self.slack[-1])
        creadas = self.odoo.llamadas['account.move.create']
        m03.main()   # al dia siguiente no se vuelven a tocar
        self.assertEqual(self.odoo.llamadas['account.move.create'], creadas)

    def test_error_historico_con_borrador_pasa_a_espera(self):
        """Las 74 filas en ERROR de hoy: borrador en Odoo y retry=1."""
        lin, k = self.pedido_wm(piezas=2, status='ERROR')
        self.db.con.execute('UPDATE control SET retry_count_loader = 1')
        self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, ref='AUTOINV:SO1:6001-1', uuid='6001-1', nombre='FI-60011')
        self.db.con.execute("UPDATE control SET status = 'WM_LINKED' WHERE mkp_order_id = ?", (k[0],))
        b = self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, estado='draft', ref='AUTOINV:SO1:6001-2', uuid='6001-2')
        m03.main()
        f = self.db.fila(k[1])
        self.assertEqual((f['status'], f['retry_count_loader']), ('WM_NOMINATIVA_UNICA', 1))
        self.assertEqual(json.loads(f['raw_json'])['facturas_odoo'][0]['id'], b)
        self.assertEqual(len(self.odoo.vivas('SO1')), 2)

    def test_con_excepcion_adopta_el_borrador_y_no_duplica(self):
        lin, k = self.pedido_wm(piezas=3, status='WM_NOMINATIVA_UNICA')
        self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, ref='AUTOINV:SO1:6001-1', uuid='6001-1', nombre='FI-60011')
        self.db.con.execute("UPDATE control SET status = 'WM_LINKED' WHERE mkp_order_id = ?", (k[0],))
        b = self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, estado='draft', ref='AUTOINV:SO1:6001-2', uuid='6001-2')
        self.excepcion(True)
        self.odoo.excepcion_walm = True
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 3)
        vivas = self.odoo.vivas('SO1')
        self.assertEqual(sorted(m['ref'] for m in vivas), [f'AUTOINV:SO1:6001-{n}' for n in (1, 2, 3)])
        self.assertEqual(self.odoo.t['account.move'][b]['state'], 'posted')
        self.assertEqual({m['state'] for m in vivas}, {'posted'})

    def test_variable_encendida_sin_excepcion_en_odoo(self):
        """Como mucho UN borrador nuevo en toda la corrida, no uno por fila."""
        _, k = self.pedido_wm(piezas=5)
        self.excepcion(True)
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] + ['WM_NOMINATIVA_UNICA'] * 4)
        self.assertEqual(Counter(m['state'] for m in self.odoo.vivas('SO1')), {'posted': 1, 'draft': 1})
        self.assertIn('no esta activa en Odoo', self.slack[-1])

    def test_01_no_toca_las_que_esperan(self):
        self.pedido_wb(pedido='6001', so='SO9')
        self.db.poner('6001:X', 'WM_NOMINATIVA_UNICA', cfdi_uuid='X', raw_json={})
        m01.main()
        self.assertEqual(self.db.fila('6001:X')['status'], 'WM_NOMINATIVA_UNICA')


class Reintentos(Base):
    def test_03_reintenta_hasta_tres_y_no_duplica(self):
        _, k = self.pedido_wm(piezas=1)
        self.odoo.falla_post = ['502 pasajero'] * 5
        for n in (1, 2, 3, 3):
            m03.main()
            f = self.db.fila(k[0])
            self.assertEqual((f['status'], f['retry_count_loader']), ('ERROR', n))
        self.assertEqual(len(self.odoo.vivas('SO1')), 1)

    def test_03_segundo_intento_publica_el_mismo_borrador(self):
        _, k = self.pedido_wm(piezas=1)
        self.odoo.falla_post = ['pasajero']
        m03.main()
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'])
        self.assertEqual([m['state'] for m in self.odoo.vivas('SO1')], ['posted'])

    def test_04_falla_el_dia_1_y_sale_el_dia_2_con_fecha_del_31(self):
        self.pedido_wb()
        self.hoy('2027-01-01 10:30:00')
        self.odoo.falla_post = ['pasajero']
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'ERROR')
        self.hoy('2027-01-02 10:30:00')
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'WB_INVOICED')
        self.assertEqual([(m['state'], m['invoice_date']) for m in self.odoo.vivas('SO2')], [('posted', '2026-12-31')])

    def test_04_reintento_fuera_de_cierre_no_usa_la_fecha_vieja(self):
        self.pedido_wb()
        self.hoy('2027-01-02 10:30:00')
        self.odoo.falla_post = ['pasajero']
        self.corre_01_y_04()
        self.hoy('2027-01-05 10:30:00')
        self.corre_01_y_04()
        self.assertEqual([(m['state'], m['invoice_date']) for m in self.odoo.vivas('SO2')], [('posted', '2027-01-05')])

    def test_04_si_ya_se_habia_publicado_no_crea_otra(self):
        self.pedido_wb()
        self.hoy('2027-01-01 10:30:00')
        lin = next(iter(self.odoo.t['sale.order.line']))
        self.odoo.factura('SO2', PG, lin, 1, self.PRECIO, ref='AUTOINV:SO2', uuid='WB-1')
        self.db.poner('7001', 'ERROR', retry_count_loader=1, odoo_so_name='SO2', total_amount=self.PRECIO, raw_json={'tipo': 'WB'})
        self.corre_01_y_04()
        f = self.db.fila('7001')
        self.assertEqual((f['status'], f['cfdi_uuid']), ('WB_INVOICED', 'WB-1'))
        self.assertEqual(len(self.odoo.vivas('SO2')), 1)

    def test_04_no_crea_si_odoo_no_responde_y_se_agota_en_tres(self):
        self.pedido_wb()
        self.hoy('2027-01-01 10:30:00')
        self.odoo.falla_lectura = 'account.move'
        for n in (1, 2, 3, 3):
            self.corre_01_y_04()
            f = self.db.fila('7001')
            self.assertEqual((f['status'], f['retry_count_loader']), ('ERROR', n))
        self.assertEqual(self.odoo.llamadas['account.move.create'], 0)

    def test_error_se_descarta_si_el_cliente_ya_pidio_a_walmart(self):
        self.pedido_wb(peticion='RECIBIDO')
        self.db.poner('7001', 'ERROR', retry_count_loader=1, odoo_so_name='SO2', total_amount=self.PRECIO, raw_json={'tipo': 'WB'})
        self.hoy('2027-01-01 10:30:00')
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'PENDING_WM_UUID')
        self.assertEqual(self.odoo.vivas('SO2'), [])


class PeticionesConError(Base):
    def cierre(self, **k):
        self.pedido_wb(**k)
        self.hoy('2027-01-01 10:30:00')
        self.corre_01_y_04()
        return self.db.fila('7001')['status']

    def test_con_error_y_mes_cerrado_se_factura(self):
        self.assertEqual(self.cierre(peticion='CON_ERROR'), 'WB_INVOICED')
        self.assertEqual(self.odoo.vivas('SO2')[0]['invoice_date'], '2026-12-31')

    def test_sin_atender_y_mes_cerrado_se_factura(self):
        self.assertEqual(self.cierre(peticion='NUEVO'), 'WB_INVOICED')

    def test_sin_atender_pero_reciente_detiene_y_sale_el_dia_2(self):
        self.assertEqual(self.cierre(peticion='NUEVO', publicada='2027-01-01 10:05:00.5'), 'RECLASIFICAR')
        self.hoy('2027-01-02 10:30:00')
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'WB_INVOICED')

    def test_sin_atender_y_sin_fecha_detiene(self):
        self.assertEqual(self.cierre(peticion='NUEVO', publicada='null'), 'RECLASIFICAR')

    def test_recibida_nunca_se_factura(self):
        self.assertEqual(self.cierre(peticion='RECIBIDO'), 'PENDING_WM_UUID')
        self.assertEqual(self.odoo.vivas('SO2'), [])

    def test_bloqueada_nunca_se_factura(self):
        self.assertEqual(self.cierre(peticion='BLOQUEADO'), 'WM_CFDI_REVISAR')

    def test_mes_abierto_con_error_sigue_esperando(self):
        self.pedido_wb(peticion='CON_ERROR', fecha='2026-12-02 10:00:00')
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'WM_CFDI_REVISAR')

    def test_04_por_si_solo_detiene_recibida_y_bloqueada(self):
        """Candado B sin la ayuda de 01: la peticion aparecio despues del miner."""
        for estado in ('RECIBIDO', 'BLOQUEADO', 'OTRO'):
            self.assertTrue(m04.peticion_detiene(estado, '2026-12-01 10:00:00', True))
        self.assertTrue(m04.peticion_detiene('CON_ERROR', '2026-12-01 10:00:00', False))

    def test_dos_peticiones_una_viva_detiene(self):
        self.db.poner('PRECFDI:extra', 'RECIBIDO', mkp='WALMART_FENIX',
                      raw_json={'cfdiid': 2, 'iderp': '7001-9', 'orderno': '7001'})
        self.assertEqual(self.cierre(peticion='CON_ERROR'), 'RECLASIFICAR')

    def test_crawler_al_dia_no_vuelve_a_detenerla(self):
        self.db.con.execute("INSERT INTO wm_fenix_invoices_report (uuid, tipo_documento, pedido, iderp, cantidad, "
                            "estado_cfdi) VALUES (NULL,'I','7001','7001-1',1,'ERROR')")
        self.assertEqual(self.cierre(peticion='CON_ERROR'), 'WB_INVOICED')

    def test_noviembre_so10460019_sale_con_fecha_del_dia(self):
        self.pedido_wb(peticion='CON_ERROR', fecha='2026-11-30 18:45:04')
        self.db.poner('7001', 'RECLASIFICAR', odoo_so_name='SO2', total_amount=self.PRECIO, raw_json={'tipo': 'WB'})
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'WB_INVOICED')


class Dobles(Base):
    def doble(self, piezas):
        lin, k = self.pedido_wm(piezas=piezas, status='DOBLE_CFDI')
        inv = self.odoo.factura('SO1', PG, lin, piezas, self.PRECIO * piezas, ref='AUTOINV:SO1', uuid='PG-1', nombre='INV/1')
        return inv, k

    def test_varios_cfdi_sin_excepcion_no_cancela(self):
        """El caso de SO10098173 y SO10146639."""
        inv, k = self.doble(3)
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)
        self.assertEqual(self.estados(k), ['DOBLE_CFDI'] * 3)

    def test_un_solo_cfdi_cancela_e_importa(self):
        inv, k = self.doble(1)
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')
        self.assertEqual(self.estados(k), ['WM_LINKED'])

    def test_varios_cfdi_con_excepcion_cancela_e_importa_todos(self):
        inv, k = self.doble(3)
        self.excepcion(True)
        self.odoo.excepcion_walm = True
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 3)

    def test_excepcion_declarada_pero_03_fue_rechazado(self):
        inv, _ = self.doble(2)
        self.db.poner('9:Z', 'WM_NOMINATIVA_UNICA', hace_dias=0, cfdi_uuid='Z', odoo_so_name='SO8', raw_json={})
        self.excepcion(True)
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')

    def test_ya_hay_una_nominativa_importada(self):
        lin, k = self.pedido_wm(piezas=2, status='DOBLE_CFDI')
        self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, ref='AUTOINV:SO1:6001-1', uuid='6001-1')
        self.db.con.execute("UPDATE control SET status = 'WM_LINKED' WHERE mkp_order_id = ?", (k[0],))
        inv = self.odoo.factura('SO1', PG, lin, 1, self.PRECIO, ref='AUTOINV:SO1', uuid='PG-1')
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')

    def test_rechazo_del_pac_se_pide_una_vez(self):
        inv, _ = self.doble(1)
        self.odoo.pac = 'rechaza'
        for _ in range(3):
            self.corre_07()
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 1)
        f = self.db.fila('CANCELACION:INV/1', mkp='WALMART_DOBLES')
        self.assertEqual(f['status'], 'RECHAZADA')
        self.assertIn('798', f['error_log'])
        self.corre_07('--pedidos', '6001')    # a mano si se insiste
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 2)

    def test_rechazo_anterior_a_este_cambio_se_ve_en_odoo(self):
        inv, _ = self.doble(1)
        self.odoo.nuevo('l10n_mx_edi.document', move_id=inv, state='invoice_cancel_requested_failed', message='798')
        self.corre_07()
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)

    def test_regla_vencida_avisa_y_no_cancela(self):
        inv, _ = self.doble(1)
        self.hoy('2027-01-01 10:30:00')
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.assertEqual(len(self.slack), 1)
        self.assertIn('SOLO REPORTA', self.slack[0])
        self.assertIn('1 cumplian', self.slack[0])

    def test_regla_vigente_no_manda_ese_aviso(self):
        self.doble(3)
        self.hoy('2026-12-31 10:30:00')
        self.corre_07()
        self.assertEqual(self.slack, [])


class TimbradoFallido(Base):
    def setUp(self):
        super().setUp()
        m04.DO_STAMPING = True
        self.addCleanup(setattr, m04, 'DO_STAMPING', False)
        self.pedido_wb()
        self.hoy('2027-01-01 10:30:00')

    def timbres(self):
        return self.odoo.llamadas['account.move.send.wizard.action_send_and_print']

    def test_se_recupera_el_dia_2_sin_crear_otra_factura(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.assertIn('TIMBRADO_FALLIDO', self.db.fila('7001')['error_log'])
        self.hoy('2027-01-02 10:30:00')
        self.corre_01_y_04()
        f = self.db.fila('7001')
        self.assertEqual((f['status'], f['error_log'], f['cfdi_uuid']), ('WB_INVOICED', None, 'WB-NUEVO'))
        self.assertEqual(json.loads(f['raw_json'])['resultado']['timbre'], 'OK')
        self.assertEqual(len(self.odoo.vivas('SO2')), 1)
        self.corre_01_y_04()
        self.assertEqual(self.timbres(), 2)   # ya timbrada: no se repite

    def test_no_timbra_pasadas_las_72_horas_y_avisa(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.hoy('2027-01-03 10:30:00')
        self.corre_01_y_04()
        self.assertEqual(self.timbres(), 1)
        self.assertIn('timbrado_fuera_de_72h=1', self.slack[-1])

    def test_si_odoo_ya_tiene_uuid_solo_lo_anota(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.odoo.vivas('SO2')[0]['l10n_mx_edi_cfdi_uuid'] = 'WB-TARDE'
        self.corre_01_y_04()
        self.assertEqual((self.db.fila('7001')['cfdi_uuid'], self.timbres()), ('WB-TARDE', 1))

    def test_si_el_cliente_pidio_a_walmart_no_se_timbra(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.db.poner('PRECFDI:9', 'RECIBIDO', mkp='WALMART_FENIX', raw_json={'cfdiid': 9, 'orderno': '7001'})
        self.corre_01_y_04()
        self.assertEqual(self.timbres(), 1)

    def test_deja_de_intentar_al_tercero(self):
        self.odoo.falla_timbre = 99
        for _ in range(6):
            self.corre_01_y_04()
        self.assertEqual(self.timbres(), 4)   # la emision y 3 reintentos


class DoblesSinFila(Base):
    def venta(self, total_pg, piezas=1):
        lin = self.odoo.so('SO5', 'SKU1', piezas, self.PRECIO)
        fi = self.odoo.factura('SO5', CLIENTE, lin, 1, self.PRECIO, uuid='W', nombre='FI-1')
        self.odoo.t['account.move'][fi]['journal_id'] = [235, 'WALM']
        return self.odoo.factura('SO5', PG, lin, 1, total_pg, uuid='P', nombre='INV/5')

    def test_se_reporta_y_no_se_cancela(self):
        inv = self.venta(self.PRECIO)
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)
        self.assertIn('1 factura(s) a publico general vivas por $1,160.00', self.slack[-1])

    def test_factura_parcial_no_es_doble(self):
        self.venta(self.PRECIO, piezas=2)
        self.corre_07()
        self.assertEqual(self.slack, [])

    def test_revertida_con_nc_no_es_doble(self):
        inv = self.venta(self.PRECIO)
        self.odoo.t['account.move'][inv]['payment_state'] = 'reversed'
        self.corre_07()
        self.assertEqual(self.slack, [])


if __name__ == '__main__':
    unittest.main(verbosity=1)
