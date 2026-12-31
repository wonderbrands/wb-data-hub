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
from datetime import datetime, timedelta

# Antes de importar los scripts: load_dotenv() no pisa lo que ya esta definido.
os.environ.update({'WM_ENTORNO': 'staging', 'ODOO_TEST_URL': 'https://simulado.dev.odoo.com',
                   'ODOO_TEST_DB': 'simulado', 'ODOO_TEST_USER': 'x', 'ODOO_TEST_PASSWORD': 'x',
                   'DB_HOST': '127.0.0.1', 'DB_USER': 'x', 'DB_PASSWORD': 'x', 'SLACK_WEBHOOK': '',
                   'WM_PUSH_DESDE': '2026-12-01', 'WM_MAX_FACTURAS': '1000',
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
        sql = sql[:doble.start()] + 'raw_json = ' + sql[doble.end():].replace(
            'COALESCE(raw_json,', f'COALESCE({doble.group(1)},', 1)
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
    """Lo minimo de Odoo que usan 03, 04 y 07, con la regla de un solo CFDI
    nominativo vigente por pedido (apagada el 24-dic; regla_unica la enciende)."""

    def __init__(self):
        self.t = {'sale.order': {}, 'sale.order.line': {}, 'account.move': {}, 'account.move.line': {},
                  'res.partner': {PG: {'id': PG, 'vat': 'XAXX010101000'},
                                  CLIENTE: {'id': CLIENTE, 'vat': RFC_CLIENTE}},
                  'ir.attachment': {}, 'account.edi.document': {}, 'l10n_mx_edi.document': {},
                  'account.move.send.wizard': {},
                  'res.company': {1: {'id': 1, 'fiscalyear_lock_date': '2026-03-31', 'sale_lock_date': False,
                                      'hard_lock_date': False}}}
        self.n = 1000
        self.regla_unica = False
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
        if otras and not generico and self.regla_unica:
            raise xmlrpc.client.Fault(2, f"El pedido {m['invoice_origin']} ya tiene la factura nominativa "
                                         f"{otras[0]['name']} vigente (RFC {RFC_CLIENTE}).\n\nSolo se permite un CFDI "
                                         f"nominativo vigente por pedido. Para facturar de nuevo, primero emite la "
                                         f"nota de crédito que revierta esa factura por completo.")
        m['state'] = 'posted'
        m['invoice_date'] = m['invoice_date'] or self.utc[:10]
        m['l10n_mx_edi_post_time'] = self.utc

    def _cumple(self, r, dom):
        def term(c):
            campo, op, val = c
            v = r.get(campo)
            if isinstance(v, list) and v and op != 'in' and isinstance(val, (int, str)):
                v = v[0]
            if op == 'in' and isinstance(v, list) and len(v) == 2 and isinstance(v[1], str):
                v = v[0]          # many2one: Odoo compara el id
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
        self.db, self.odoo, self.slack, self.conciliadas = Db(), Odoo(), [], []
        catalogos = {'formas_pago': {}, 'mx_country_id': 1, 'cuenta_cxc': 107, 'cuenta_merc_no_enviada': 205,
                     'team_walmart': 7, 'diario_walmart': 235}
        self.sat_estado = 'Vigente'
        sat.consultar_estado = lambda *a: {'estado': self.sat_estado, 'estatus_cancelacion': '', 'codigo': 'S'}
        for m in (m01, m03, m04, m07):
            m.get_db_connection = lambda: self.db
            m.notify_slack = self.slack.append
            for nombre, f in (('OdooModelProxy', lambda: self.odoo), ('validar_entorno', lambda: None),
                              ('cargar_catalogos', lambda o: catalogos),
                              ('conciliar_salida', self.conciliar),
                              ('ejecutar_sin_retorno', self.sin_retorno),
                              ('get_journal_id', lambda *a: 235)):
                if hasattr(m, nombre):
                    setattr(m, nombre, f)
        m01.llenar_xml_desde_repositorio = lambda db: 0
        m07.m03 = m03
        m07.CARPETA_COPIA = tempfile.mkdtemp()
        self.hoy('2026-12-26 10:30:00')

    def sin_retorno(self, odoo, modelo, metodo, ids):
        if metodo == 'button_cancel':
            odoo._cancelar(ids[0])
        return True

    def conciliar(self, odoo, so, inv_id, cuenta):
        self.conciliadas.append(inv_id)
        return {'estado': 'CONCILIADA', 'detalle': ''}

    def tearDown(self):
        self.db.con.close()

    def hoy(self, texto):
        d = datetime.fromisoformat(texto)
        self.odoo.utc = f'{d + timedelta(hours=6):%Y-%m-%d %H:%M:%S}'
        for m in (wm, m01, m03, m04, m07):
            if hasattr(m, 'HOY_CORRIDA'):
                m.HOY_CORRIDA = d
            if hasattr(m, 'ahora_cdmx'):
                m.ahora_cdmx = lambda: d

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


class VariosCfdiPorPedido(Base):
    """La regla de Odoo se apago el 24-dic: 74 filas en ERROR con borrador y 121
    en WM_NOMINATIVA_UNICA sin el."""

    def con_primero_publicado(self, piezas, status):
        lin, k = self.pedido_wm(piezas=piezas, status=status)
        self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, ref='AUTOINV:SO1:6001-1', uuid='6001-1', nombre='FI-60011')
        self.db.con.execute("UPDATE control SET status = 'WM_LINKED' WHERE mkp_order_id = ?", (k[0],))
        return lin, k

    def borrador(self, lin, n):
        i = self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, estado='draft', ref=f'AUTOINV:SO1:6001-{n}',
                              uuid=f'6001-{n}', nombre=f'FI-6001{n}')
        self.odoo.t['account.move'][i].update(journal_id=[235, 'WALM'])
        for l in self.odoo.t['account.move.line'].values():
            if l['move_id'] == i and l['display_type'] == 'payment_term':
                l['account_id'] = [107, 'CXC WALMART']
        return i

    def refs(self):
        return sorted(m['ref'] for m in self.odoo.vivas('SO1'))

    def test_pedido_nuevo_entran_todos(self):
        _, k = self.pedido_wm(piezas=3)
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 3)
        self.assertEqual(self.slack, [])

    def test_sin_borrador_lo_crea(self):
        """Las 121."""
        _, k = self.con_primero_publicado(3, 'WM_NOMINATIVA_UNICA')
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 3)
        self.assertEqual(self.refs(), [f'AUTOINV:SO1:6001-{n}' for n in (1, 2, 3)])
        self.assertEqual({m['state'] for m in self.odoo.vivas('SO1')}, {'posted'})

    def test_borrador_sin_publicar_lo_publica(self):
        """Las 74, si Finanzas se las deja al flujo."""
        lin, k = self.con_primero_publicado(2, 'ERROR')
        self.db.con.execute('UPDATE control SET retry_count_loader = 1')
        b = self.borrador(lin, 2)
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 2)
        self.assertEqual(self.odoo.t['account.move'][b]['state'], 'posted')
        self.assertEqual(self.odoo.llamadas['account.move.create'], 0)
        self.assertEqual(self.conciliadas, [b])

    def test_varios_borradores_de_la_misma_so_se_publican_todos(self):
        """SO10098173: FI-3074 publicada y tres en borrador. Se publican los mismos
        borradores, en una corrida, sin crear ni timbrar nada."""
        lin, k = self.con_primero_publicado(4, 'ERROR')
        self.db.con.execute('UPDATE control SET retry_count_loader = 1')
        b = [self.borrador(lin, n) for n in (2, 3, 4)]
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 4)
        self.assertEqual([self.odoo.t['account.move'][i]['state'] for i in b], ['posted'] * 3)
        self.assertEqual([self.odoo.t['account.move'][i]['l10n_mx_edi_cfdi_uuid'] for i in b],
                         ['6001-2', '6001-3', '6001-4'])
        self.assertEqual(len(self.odoo.vivas('SO1')), 4)
        self.assertEqual(self.conciliadas, b)
        self.assertEqual(self.odoo.llamadas['account.move.create'], 0)
        self.assertEqual(self.odoo.llamadas['account.move.send.wizard.create'], 0)

    def test_con_tope_entran_primero_las_indicadas_y_luego_los_borradores(self):
        _, nuevas = self.pedido_wm(so='SO1', pedido='6001', piezas=2, status='WM_NOMINATIVA_UNICA')
        _, error = self.pedido_wm(so='SO2', pedido='6002', piezas=2, status='ERROR')
        _, urgente = self.pedido_wm(so='SO3', pedido='6003', piezas=2, status='ERROR')
        self.db.con.execute("UPDATE control SET retry_count_loader = 1 WHERE status = 'ERROR'")
        self.db.con.execute("UPDATE control SET status = 'PENDING_WM_LINK' WHERE mkp_order_id = ?", (error[0],))   # 01
        self.addCleanup(setattr, m03, 'MAX_FACTURAS', m03.MAX_FACTURAS)
        self.addCleanup(setattr, m03, 'SO_PRIMERO', m03.SO_PRIMERO)
        m03.MAX_FACTURAS, m03.SO_PRIMERO = 3, {'SO3'}
        m03.main()
        self.assertEqual(self.estados(urgente), ['WM_LINKED'] * 2)
        self.assertEqual(self.estados(error), ['WM_LINKED', 'ERROR'])
        self.assertEqual(self.estados(nuevas), ['WM_NOMINATIVA_UNICA'] * 2)
        m03.main()   # la siguiente corrida sigue donde se quedo
        self.assertEqual(self.estados(error + nuevas), ['WM_LINKED'] * 4)

    def test_publicado_a_mano_se_adopta_y_concilia(self):
        """Las 74, si Finanzas las publica antes."""
        lin, k = self.con_primero_publicado(2, 'ERROR')
        self.db.con.execute('UPDATE control SET retry_count_loader = 1')
        b = self.borrador(lin, 2)
        self.odoo.t['account.move'][b]['state'] = 'posted'
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 2)
        self.assertEqual(self.conciliadas, [b])
        self.assertEqual(len(self.odoo.vivas('SO1')), 2)
        self.assertEqual(self.odoo.llamadas['account.move.create'], 0)

    def test_si_lo_timbraron_en_vez_de_confirmarlo_se_reporta(self):
        lin, k = self.con_primero_publicado(2, 'ERROR')
        b = self.borrador(lin, 2)
        self.odoo.t['account.move'][b].update(state='posted', l10n_mx_edi_cfdi_uuid='OTRO')
        m03.main()
        self.assertEqual(self.db.fila(k[1])['status'], 'WM_ADOPTADA_REVISAR')
        self.assertIn('UUID OTRO', self.db.fila(k[1])['error_log'])

    def test_si_la_regla_vuelve_un_solo_borrador_y_sin_reintentos(self):
        self.odoo.regla_unica = True
        _, k = self.pedido_wm(piezas=5)
        for _ in range(4):   # cuatro corridas: el mismo borrador, no uno por dia
            self.slack.clear()
            m03.main()
            self.assertEqual(self.estados(k), ['WM_LINKED'] + ['WM_NOMINATIVA_UNICA'] * 4)
            self.assertEqual(Counter(m['state'] for m in self.odoo.vivas('SO1')), {'posted': 1, 'draft': 1})
            self.assertIn('volvio a rechazar', self.slack[-1])
        self.assertEqual({self.db.fila(x)['retry_count_loader'] for x in k}, {0})
        self.odoo.regla_unica = False
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 5)
        self.assertEqual(len(self.odoo.vivas('SO1')), 5)

    def test_nominativa_cancelada_libera_a_la_otra(self):
        self.odoo.regla_unica = True
        _, k = self.pedido_wm(piezas=2)
        m03.main()
        self.odoo._cancelar(next(m['id'] for m in self.odoo.vivas('SO1') if m['state'] == 'posted'))
        m03.main()
        self.assertEqual(self.db.fila(k[1])['status'], 'WM_LINKED')

    def test_el_resto_sale_cuando_entran_los_cfdi(self):
        lin, k = self.pedido_wm(piezas=2, status='WM_NOMINATIVA_UNICA')
        self.odoo.t['sale.order.line'][lin]['product_uom_qty'] = 3
        self.db.poner('ETL:ULTIMA_CORRIDA', 'OK', mkp='WALMART_FENIX', hace_dias=0)
        self.db.poner('6001:RESTO', 'PENDING_WB_INVOICE', odoo_so_name='SO1', total_amount=self.PRECIO, raw_json={
            'tipo': 'WB', 'parcial': True, 'order_date': '2026-12-10 10:00:00', 'uuids_walmart': ['6001-1', '6001-2'],
            'lineas': [{'iderp': '6001-1', 'sku': 'SKU1', 'quantity': 1, 'price_amount': self.PRECIO}],
            'n_peticiones': 2, 'total_resto': self.PRECIO})
        m03.main()
        m04.main()
        self.assertEqual(self.db.fila('6001:RESTO')['status'], 'WB_INVOICED')

    def test_01_no_toca_las_rechazadas(self):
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


class PedidoPartido(Base):
    def partido(self, *peticiones):
        """Pedido 8001 en dos ordenes de compra; peticiones = [(iderp, estado)]."""
        c = self.db.con
        for so, po, linea in (('SOA', '609A', '8001-1'), ('SOB', '609B', '8001-2')):
            self.odoo.so(so, 'SKU1', 1, self.PRECIO)
            c.execute("INSERT INTO wm_financial_transactions_master VALUES ('Order','8001',?,?,?,'SKU1',1,1000,160,?,"
                      "'WFS','','2026-12-10 12:00:00')", (po, linea, so, self.PRECIO))
            c.execute("INSERT INTO wm_order_line VALUES ('8001',?,'Delivered','10001041851','SOMOS-REYES','111')", (linea,))
            c.execute("INSERT INTO odoo_new_sale_order_live VALUES (?,'sale','Team_Walmart','to invoice','8001',?)", (so, po))
        for n, (iderp, estado) in enumerate(peticiones):
            self.db.poner(f'PRECFDI:{n}', estado, mkp='WALMART_FENIX',
                          raw_json={'cfdiid': n, 'iderp': iderp, 'orderno': '8001'})
        self.corre_01_y_04()
        return [self.db.fila(f'8001:PO609{x}')['status'] for x in 'AB']

    def test_la_peticion_de_una_orden_de_compra_no_detiene_a_la_otra(self):
        self.assertEqual(self.partido(('8001-1', 'RECIBIDO')), ['PENDING_WM_UUID', 'WB_INVOICED'])
        self.assertEqual((len(self.odoo.vivas('SOA')), len(self.odoo.vivas('SOB'))), (0, 1))

    def test_la_propia_si_detiene(self):
        self.assertEqual(self.partido(('8001-1', 'RECIBIDO'), ('8001-2', 'RECIBIDO')), ['PENDING_WM_UUID'] * 2)

    def test_una_linea_desconocida_detiene_las_dos(self):
        self.assertEqual(self.partido(('8001-9', 'RECIBIDO')), ['RECLASIFICAR'] * 2)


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

    def test_varios_cfdi_cancela_e_importa_todos(self):
        inv, k = self.doble(3)
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 3)

    def rechazo_reciente(self):
        self.odoo.regla_unica = True
        self.db.poner('9:Z', 'WM_NOMINATIVA_UNICA', hace_dias=0, cfdi_uuid='Z', odoo_so_name='SO8', raw_json={})

    def test_con_rechazo_reciente_no_cancela_una_so_con_varios(self):
        """El caso de SO10098173 y SO10146639."""
        inv, k = self.doble(3)
        self.rechazo_reciente()
        self.corre_07()
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)
        self.assertEqual(self.estados(k), ['DOBLE_CFDI'] * 3)

    def test_un_rechazo_viejo_no_detiene(self):
        """Las 121 filas del 18-dic no bloquean a 07."""
        inv, _ = self.doble(2)
        self.db.poner('9:Z', 'WM_NOMINATIVA_UNICA', hace_dias=6, cfdi_uuid='Z', odoo_so_name='SO8', raw_json={})
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')

    def test_un_solo_cfdi_cancela_e_importa(self):
        inv, k = self.doble(1)
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')
        self.assertEqual(self.estados(k), ['WM_LINKED'])

    def nota(self, liga, state='posted'):
        self.odoo.nuevo('account.move', move_type='out_refund', state=state, name='RDEV/1', invoice_origin='SO1',
                        reversed_entry_id=liga, ref='AUTONC:1:2:3', partner_id=[PG, 'PG'])

    def test_con_nota_de_credito_no_se_cancela(self):
        for liga in ('la factura', 'sin liga'):
            with self.subTest(liga):
                self.setUp()
                inv, k = self.doble(1)
                self.nota(inv if liga == 'la factura' else False)
                self.corre_07()
                self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)
                self.assertEqual(self.estados(k), ['DOBLE_CFDI'])

    def test_nota_cancelada_o_de_otra_factura_no_estorba(self):
        for liga, state in ((999, 'posted'), (False, 'cancel')):
            with self.subTest(state):
                self.setUp()
                inv, k = self.doble(1)
                self.nota(liga, state)
                self.corre_07()
                self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')

    def test_ya_hay_una_nominativa_importada(self):
        lin, k = self.pedido_wm(piezas=2, status='DOBLE_CFDI')
        self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, ref='AUTOINV:SO1:6001-1', uuid='6001-1')
        self.db.con.execute("UPDATE control SET status = 'WM_LINKED' WHERE mkp_order_id = ?", (k[0],))
        inv = self.odoo.factura('SO1', PG, lin, 1, self.PRECIO, ref='AUTOINV:SO1', uuid='PG-1')
        self.rechazo_reciente()
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')

    def pedidas(self):
        return self.odoo.llamadas['account.move.button_request_cancel']

    def test_rechazo_del_pac_tres_corridas_y_avisa(self):
        self.doble(1)
        self.odoo.pac = 'rechaza'
        for _ in range(5):
            self.corre_07()
        self.assertEqual(self.pedidas(), 3)
        f = self.db.fila('CANCELACION:INV/1', mkp='WALMART_DOBLES')
        self.assertEqual((f['status'], f['retry_count']), ('RECHAZADA', 3))
        self.assertIn('798', f['error_log'])
        self.assertEqual(sum('ya no se pide sola' in t for t in self.slack), 1)
        self.corre_07('--pedidos', '6001')    # a mano si se insiste
        self.assertEqual(self.pedidas(), 4)

    def test_rechazo_pasajero_sale_a_la_siguiente(self):
        """305, 708, 302 (F-147) o un Fault de concurrencia de Odoo."""
        inv, k = self.doble(1)
        original, fallos = self.odoo.execute_kw, [xmlrpc.client.Fault(1, 'could not serialize access')]

        def execute_kw(modelo, metodo, args, kwargs=None, **x):
            if metodo == 'button_request_cancel' and fallos:
                raise fallos.pop()
            return original(modelo, metodo, args, kwargs, **x)
        self.odoo.execute_kw = execute_kw
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')
        self.assertEqual(self.estados(k), ['WM_LINKED'])

    def test_rechazo_viejo_en_odoo_no_bloquea(self):
        inv, _ = self.doble(1)
        self.odoo.nuevo('l10n_mx_edi.document', move_id=inv, state='invoice_cancel_requested_failed', message='305')
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')

    def test_regla_vencida_avisa_y_no_cancela(self):
        inv, _ = self.doble(1)
        self.hoy('2027-01-01 10:30:00')
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.assertEqual(len(self.slack), 1)
        self.assertIn('SOLO REPORTA', self.slack[0])
        self.assertIn('1 cumplian', self.slack[0])

    def test_regla_vigente_no_manda_ese_aviso(self):
        self.doble(1)
        self.hoy('2026-12-31 10:30:00')
        self.corre_07()
        self.assertFalse([t for t in self.slack if 'SOLO REPORTA' in t])


class PublicarAntesDeCancelar(Base):
    """Finanzas, 24-dic: el CFDI de Walmart se publica ANTES de pedir la
    cancelacion de la factura a publico general (corrida del 23-dic)."""

    def doble(self, piezas=1):
        lin, k = self.pedido_wm(piezas=piezas, status='DOBLE_CFDI')
        inv = self.odoo.factura('SO1', PG, lin, piezas, self.PRECIO * piezas, ref='AUTOINV:SO1', uuid='PG-1',
                                nombre='INV/1')
        return inv, k

    def walm(self):
        return [m for m in self.odoo.vivas('SO1') if m['ref'].startswith('AUTOINV:SO1:')]

    def test_al_pedir_la_cancelacion_el_cfdi_ya_esta_publicado(self):
        inv, k = self.doble(2)
        visto = []
        original = self.odoo.execute_kw

        def execute_kw(modelo, metodo, args, kwargs=None, **x):
            if metodo == 'button_request_cancel':
                visto.append([m['state'] for m in self.walm()])
            return original(modelo, metodo, args, kwargs, **x)
        self.odoo.execute_kw = execute_kw
        self.corre_07()
        self.assertEqual(visto, [['posted', 'posted']])
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 2)
        self.assertEqual(self.db.fila('CANCELACION:INV/1', mkp='WALMART_DOBLES')['status'], 'CANCELADA')

    def test_si_no_se_publica_no_se_cancela(self):
        inv, k = self.doble(1)
        self.odoo.falla_post = ['Odoo no quiso publicar']
        self.corre_07()
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.assertIsNone(self.db.fila('CANCELACION:INV/1', mkp='WALMART_DOBLES'))

    def test_rechazo_del_pac_deja_los_dos_y_se_retoma(self):
        """La venta nunca queda sin factura: si el PAC rechaza, quedan las dos
        vivas y la siguiente corrida vuelve a pedir la cancelacion."""
        inv, k = self.doble(1)
        self.odoo.pac = 'rechaza'
        self.corre_07()
        self.assertEqual(self.estados(k), ['WM_LINKED'])
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.odoo.pac = 'cancela'
        self.conciliadas.clear()
        self.corre_07()
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'cancel')
        self.assertEqual(self.conciliadas, [self.walm()[0]['id']])   # 205.06.003 contra la salida
        self.corre_07()
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 2)

    def test_agotada_se_publica_y_no_se_vuelve_a_pedir(self):
        """Las 10 de julio y agosto (798 en tres corridas)."""
        inv, k = self.doble(1)
        self.db.poner('CANCELACION:INV/1', 'RECHAZADA', mkp='WALMART_DOBLES', odoo_so_name='SO1', retry_count=3,
                      error_log='798')
        self.corre_07()
        self.assertEqual(self.estados(k), ['WM_LINKED'])
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.corre_07()
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)

    def test_cancelada_a_mano_cierra_el_pendiente(self):
        inv, k = self.doble(1)
        self.odoo.pac = 'rechaza'
        self.corre_07()
        self.odoo._cancelar(inv)          # Finanzas la cancela a mano
        self.corre_07()
        self.assertEqual(self.db.fila('CANCELACION:INV/1', mkp='WALMART_DOBLES')['status'], 'CERRADA')
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 1)


class FacturaConNotaDeCredito(Base):
    """Finanzas, 30-dic: 12 ventas cuya factura a publico general ya tiene NC. Los
    CFDI de Walmart se publican y nuestra factura no se cancela."""

    def setUp(self):
        super().setUp()
        m03.SO_CON_NC = {'SO1'}
        self.addCleanup(setattr, m03, 'SO_CON_NC', set())

    def venta(self, cfdi=2, piezas=None, status='DOBLE_CFDI'):
        piezas = piezas or cfdi
        lin, k = self.pedido_wm(piezas=cfdi, status=status)
        self.odoo.t['sale.order.line'][lin]['product_uom_qty'] = piezas
        inv = self.odoo.factura('SO1', PG, lin, piezas, self.PRECIO * piezas, ref='AUTOINV:SO1', uuid='PG-1',
                                nombre='INV/1')
        return inv, k

    def nc(self, liga=False, origen='SO1', state='posted', uuid='NC-1'):
        self.odoo.nuevo('account.move', move_type='out_refund', state=state, name='RDEV/1', invoice_origin=origen,
                        reversed_entry_id=[liga, 'INV/1'] if liga else False, ref='NC', partner_id=[PG, 'PG'],
                        l10n_mx_edi_cfdi_uuid=uuid)

    def corre(self):
        m03.main()
        self.corre_07()
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)

    def test_se_publican_todos_y_la_nuestra_sigue(self):
        inv, k = self.venta(2)
        self.nc(liga=inv)
        self.corre()
        self.assertEqual(self.estados(k), ['WM_LINKED'] * 2)
        self.assertEqual(self.odoo.t['account.move'][inv]['state'], 'posted')
        self.assertFalse([t for t in self.slack if 'publico general vivas' in t])

    def test_ya_conciliada_y_en_revision_de_linea(self):
        """Al conciliar la NC la factura pasa a 'reversed' y 03 deja la fila en
        WM_LINEA_REVISAR porque la SO ya figura facturada."""
        inv, k = self.venta(1)
        self.nc(liga=inv)
        self.odoo.t['account.move'][inv]['payment_state'] = 'reversed'
        m03.SO_CON_NC = set()
        m03.main()
        self.assertEqual(self.estados(k), ['WM_LINEA_REVISAR'])
        m03.SO_CON_NC = {'SO1'}
        self.corre()
        self.assertEqual(self.estados(k), ['WM_LINKED'])

    def test_nc_agrupada_que_cubre_una_pieza(self):
        """SO10102599 y SO10145551: factura de 2 piezas, 1 CFDI de Walmart."""
        inv, k = self.venta(1, piezas=2)
        self.nc(origen='SO7, SO1, SO9')
        self.corre()
        self.assertEqual(self.estados(k), ['WM_LINKED'])
        self.assertFalse([t for t in self.slack if 'publico general vivas' in t])

    def test_sin_nc_timbrada_no_se_publica(self):
        for caso in ('sin nc', 'borrador', 'sin uuid', 'de otra SO'):
            with self.subTest(caso):
                Base.setUp(self)
                inv, k = self.venta(1)
                if caso == 'borrador':
                    self.nc(liga=inv, state='draft')
                elif caso == 'sin uuid':
                    self.nc(liga=inv, uuid=False)
                elif caso == 'de otra SO':
                    self.nc(origen='SO11, SO12')
                m03.main()
                self.assertEqual(self.estados(k), ['DOBLE_CFDI'])

    def test_fuera_de_la_lista_no_cambia(self):
        m03.SO_CON_NC = set()
        inv, k = self.venta(1)
        self.nc(origen='SO7, SO1')
        self.corre()                                   # NC agrupada: 07 tampoco la cancela
        self.assertEqual(self.estados(k), ['DOBLE_CFDI'])

    def test_si_no_se_leen_las_nc_no_se_crea(self):
        inv, k = self.venta(1)
        original = m03.notas_credito
        self.addCleanup(setattr, m03, 'notas_credito', original)
        m03.notas_credito = lambda *a: 1 / 0
        m03.main()
        self.assertEqual(self.estados(k), ['ERROR'])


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

    def test_el_dia_3_todavia_cabe_en_las_72_horas(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.hoy('2027-01-03 10:30:00')
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['cfdi_uuid'], 'WB-NUEVO')

    def test_limite_real(self):
        def limite(fecha, hora):
            return str(m04.limite_timbrado({'invoice_date': fecha, 'l10n_mx_edi_post_time': hora}))
        self.assertEqual(limite('2027-01-10', '2027-01-10 16:30:00'), '2027-01-13 10:10:00')   # normal, 10:30 CDMX
        self.assertEqual(limite('2026-12-31', '2027-01-01 16:30:00'), '2027-01-03 23:39:59')   # cierre
        self.assertEqual(limite('2026-12-31', False), '2027-01-02 23:40:00')

    def test_no_timbra_pasadas_las_72_horas_y_avisa(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.hoy('2027-01-04 10:30:00')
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

    def test_si_finanzas_ya_la_facturo_a_mano_no_se_timbra(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        lin = next(iter(self.odoo.t['sale.order.line']))
        self.odoo.factura('SO2', CLIENTE, lin, 1, self.PRECIO, uuid='MANUAL', nombre='INV/MANUAL')
        self.hoy('2027-01-02 10:30:00')
        self.corre_01_y_04()
        self.assertEqual(self.timbres(), 1)
        self.assertIn('INV/MANUAL', self.db.fila('7001')['error_log'])
        self.assertEqual(self.db.fila('7001')['retry_count_loader'], 0)

    def test_si_no_se_puede_revalidar_no_se_timbra(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.odoo.falla_lectura = 'sale.order'
        self.corre_01_y_04()
        self.assertEqual(self.timbres(), 1)

    def test_si_hay_un_cfdi_sin_ligar_que_podria_ser_suyo_no_se_timbra(self):
        self.odoo.falla_timbre = 1
        self.corre_01_y_04()
        self.db.poner('CFDI:S', 'SIN_LIGAR', mkp='WALMART_FENIX', cfdi_uuid='S',
                      raw_json={'fecha': '2026-12-29T10:00:00', 'total': self.PRECIO, 'cantidad': 1, 'upc': '111'})
        self.corre_01_y_04()
        self.assertEqual(self.timbres(), 1)

    def test_resto_con_peticion_nueva_no_se_timbra(self):
        lin = self.odoo.so('SO1', 'SKU1', 2, self.PRECIO)
        self.odoo.factura('SO1', CLIENTE, lin, 1, self.PRECIO, ref='AUTOINV:SO1:U1', uuid='U1')
        self.db.poner('9:U1', 'WM_LINKED', cfdi_uuid='U1', odoo_so_name='SO1', raw_json={})
        self.db.poner('9:RESTO', 'PENDING_WB_INVOICE', odoo_so_name='SO1', total_amount=self.PRECIO, raw_json={
            'tipo': 'WB', 'parcial': True, 'order_date': '2026-12-10 10:00:00', 'uuids_walmart': ['U1'],
            'lineas': [{'iderp': '9-1', 'sku': 'SKU1', 'quantity': 1, 'price_amount': self.PRECIO}], 'n_peticiones': 1})
        self.db.poner('PRECFDI:1', 'RECIBIDO', mkp='WALMART_FENIX', raw_json={'cfdiid': 1, 'orderno': '9', 'iderp': '9-1'})
        self.odoo.falla_timbre = 2
        self.corre_01_y_04()
        antes = self.timbres()
        self.db.con.execute("UPDATE control SET retry_count_loader = 3 WHERE mkp_order_id = '7001'")
        self.db.poner('PRECFDI:2', 'RECIBIDO', mkp='WALMART_FENIX', raw_json={'cfdiid': 2, 'orderno': '9', 'iderp': '9-1'})
        self.corre_01_y_04()
        self.assertEqual(self.timbres(), antes)
        self.assertIn('otra pieza', self.db.fila('9:RESTO')['error_log'])
        self.db.con.execute("DELETE FROM control WHERE mkp_order_id = 'PRECFDI:2'")
        self.corre_01_y_04()   # sin peticion nueva si se timbra: la de Walmart (U1) no estorba
        self.assertEqual(self.db.fila('9:RESTO')['cfdi_uuid'], 'WB-NUEVO')

    def test_publicada_sin_registrar_se_timbra_en_la_misma_corrida(self):
        """Odoo publico y la lectura siguiente fallo."""
        original = self.odoo._publicar

        def publicar(i):
            original(i)
            self.odoo.falla_lectura = 'account.move'
        self.odoo._publicar = publicar
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'ERROR')
        self.odoo.falla_lectura, self.odoo._publicar = None, original
        self.hoy('2027-01-02 10:30:00')
        self.corre_01_y_04()
        f = self.db.fila('7001')
        self.assertEqual((f['status'], f['error_log'], f['cfdi_uuid']), ('WB_INVOICED', None, 'WB-NUEVO'))
        inv = self.odoo.vivas('SO2')
        self.assertEqual((len(inv), inv[0]['l10n_mx_edi_post_time']), (1, '2026-12-31 23:59:59'))

    def test_corrida_cortada_entre_publicar_y_timbrar(self):
        """Sin reintentos contados: la fila vuelve de PROCESSING."""
        def se_corta(*a):
            raise KeyboardInterrupt
        original, m04.timbrar = m04.timbrar, se_corta
        self.addCleanup(setattr, m04, 'timbrar', original)
        with self.assertRaises(KeyboardInterrupt):
            self.corre_01_y_04()
        m04.timbrar = original
        self.db.con.execute("UPDATE control SET processed_at = datetime('now', '-1 days') WHERE mkp_order_id = '7001'")
        self.hoy('2027-01-02 10:30:00')
        self.corre_01_y_04()
        f = self.db.fila('7001')
        self.assertEqual((f['status'], f['cfdi_uuid'], len(self.odoo.vivas('SO2'))), ('WB_INVOICED', 'WB-NUEVO', 1))

    def test_deja_de_intentar_al_tercero(self):
        self.odoo.falla_timbre = 99
        for _ in range(6):
            self.corre_01_y_04()
        self.assertEqual(self.timbres(), 4)   # la emision y 3 reintentos


class ReglaVencida(Base):
    def setUp(self):
        super().setUp()
        self.lin, self.k = self.pedido_wm(piezas=1, status='DOBLE_CFDI')
        self.hoy('2027-01-01 10:30:00')

    def doble(self, cfdi_state):
        return self.odoo.t['account.move'][self.odoo.factura(
            'SO1', PG, self.lin, 1, self.PRECIO, ref='AUTOINV:SO1', uuid='PG-1', nombre='INV/1', cfdi_state=cfdi_state)]

    def test_termina_la_cancelacion_que_el_sat_ya_acepto(self):
        m = self.doble('cancel')
        m03.main()
        self.corre_07()
        self.assertEqual((m['state'], self.estados(self.k)), ('cancel', ['WM_LINKED']))
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)

    def test_una_en_tramite_sigue_en_tramite(self):
        """Ya pedida antes de vencer: el CFDI de Walmart se publica y la nuestra
        sigue en tramite (primero publicar, despues cancelar)."""
        m = self.doble('cancel_requested')
        self.corre_07()
        self.assertEqual((m['state'], self.estados(self.k)), ('posted', ['WM_LINKED']))
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)

    def test_no_pide_ninguna_nueva(self):
        m = self.doble('sent')
        self.corre_07()
        self.assertEqual(m['state'], 'posted')
        self.assertEqual(self.odoo.llamadas['account.move.button_request_cancel'], 0)


class VentasFueraDeLaVentana(Base):
    def enero(self, texto):
        self.addCleanup(setattr, m01, 'WM_START_DATE', m01.WM_START_DATE)
        m01.WM_START_DATE = '2026-12-01'
        self.hoy(texto)
        self.corre_01_y_04()

    def test_noviembre_abierto_se_sigue_revisando_en_enero(self):
        self.pedido_wb(peticion='NUEVO', fecha='2026-11-30 18:00:00', publicada='2026-12-31 09:00:00')
        self.hoy('2026-12-31 10:30:00')
        self.corre_01_y_04()
        self.assertEqual(self.db.fila('7001')['status'], 'RECLASIFICAR')
        self.enero('2027-01-01 10:30:00')
        self.assertEqual(self.db.fila('7001')['status'], 'WB_INVOICED')
        self.assertEqual(self.odoo.vivas('SO2')[0]['invoice_date'], '2027-01-01')

    def test_no_barre_el_historico(self):
        for pedido, fecha in (('7002', '2026-08-10 10:00:00'), ('7003', '2026-11-10 10:00:00')):
            self.pedido_wb(so='SO' + pedido, pedido=pedido, fecha=fecha)
        self.db.poner('7002', 'NO_SO', raw_json={'order_date': '2026-08-10 10:00:00'})   # anterior al arranque
        self.enero('2027-01-01 10:30:00')
        self.assertEqual(self.db.fila('7002')['status'], 'NO_SO')
        self.assertIsNone(self.db.fila('7003'))   # sin fila abierta no se trae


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
