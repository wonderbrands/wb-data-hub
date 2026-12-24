"""
test_mkp_billing.py
-------------------
Pruebas de 01_mkp_billing.py con datos simulados. No toca Odoo, MySQL, TikTok,
Coppel ni Slack: la red esta bloqueada. Odoo es una clase en memoria a la que se
le inyectan fallos; la tabla de control vive en SQLite y ejecuta el SQL real del
script (traducido de MySQL), para probar tambien los estados y los reintentos.

    ..\\..\\..\\..\\.venv\\Scripts\\python.exe test_mkp_billing.py
"""
import os
import re
import sys
import json
import socket
import sqlite3
import logging
import unittest
import importlib.util
import xmlrpc.client
from datetime import datetime, timedelta

AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.abspath(os.path.join(AQUI, '..', '..', '..', '..'))
# Antes de importar nada: load_dotenv no pisa lo que ya existe.
for _k in ('ODOO_URL', 'DB_HOST', 'ODOO_TEST_URL'):
    os.environ[_k] = 'https://simulado.invalid'
for _k in ('SLACK_WEBHOOK', 'API_KEY_MIRAKL'):
    os.environ[_k] = ''
os.environ['MKP_TAX_ID_INCLUIDO'] = '39'
sys.path.insert(0, AQUI)
sys.dont_write_bytecode = True


def _sin_red(*a, **k):
    raise AssertionError('Una prueba intento usar la red')


socket.socket.connect = _sin_red
socket.create_connection = _sin_red


# =============================================================================
# ODOO SIMULADO
# =============================================================================
class Odoo:
    """Lo minimo de sale.order y account.move que usa el script."""
    CUENTAS = {'105.01.011': 11, '105.01.009': 9, '105.01.001': 1, '205.06.003': 205}

    def __init__(self):
        self.so, self.lineas, self.moves = {}, {}, {}
        self.fallos, self.llamadas = {}, []
        self.sig = 1000
        iva = {'amount': 16, 'type_tax_use': 'sale', 'tax_exigibility': 'on_payment',
               'cash_basis_transition_account_id': [7, '209.01.001 IVA'], 'active': True,
               'include_base_amount': False}
        self.impuestos = {14: dict(iva, id=14, name='IVA(16%) VENTAS', price_include=False),
                          39: dict(iva, id=39, name='IVA(16% incluido) VENTAS', price_include=True)}

    # --- preparar datos ---
    def orden(self, name, precios, equipo='Team_TikTok', state='sale', salida='2026-12-20', qty=1):
        ids = []
        for precio in precios:
            self.sig += 1
            self.lineas[self.sig] = {
                'id': self.sig, 'name': f'Producto {self.sig}', 'sequence': 10, 'display_type': False,
                'product_id': [500 + len(ids), 'SKU'], 'product_uom': [1, 'u'], 'product_uom_qty': qty,
                'qty_invoiced': 0, 'qty_delivered': qty if salida else 0,
                'price_unit': round(precio / 1.16, 6), 'discount': 0, 'tax_id': [38]}
            ids.append(self.sig)
        self.sig += 1
        self.so[name] = {'id': self.sig, 'name': name, 'state': state, 'team_id': [5, equipo],
                         'invoice_status': 'to invoice', 'invoice_ids': [], 'order_line': ids,
                         'date_order': '2026-12-20 10:00:00', 'effective_date': salida or False,
                         'amount_total': round(sum(precios) * qty, 2)}

    def factura(self, so, total, uuid='UUID-1A1', state='posted', cxc='105.01.011', pago='not_paid', impuesto=38):
        self.sig += 1
        self.moves[self.sig] = {
            'id': self.sig, 'name': f'INV/{self.sig}' if state == 'posted' else False, 'state': state,
            'ref': f'AUTOINV:{so}', 'invoice_origin': so, 'move_type': 'out_invoice', 'amount_total': total,
            'amount_untaxed': total, 'amount_tax': 0, 'payment_state': pago, 'invoice_date': '2026-12-21',
            'l10n_mx_edi_cfdi_uuid': uuid, 'cxc': cxc, 'impuestos': [impuesto], 'vals': {}}
        self.so[so]['invoice_ids'].append(self.sig)
        return self.sig

    def vivas(self):
        return [m for m in self.moves.values() if m['state'] != 'cancel']

    def fallar(self, metodo, *errores):
        """Cada error se consume en una llamada."""
        self.fallos[metodo] = list(errores)

    # --- XML-RPC ---
    def execute_kw(self, model, method, args, kwargs=None, **_):
        self.llamadas.append((model, method))
        clave = f'{model}.{method}'
        error = self.fallos[clave].pop(0) if self.fallos.get(clave) else None
        if error:
            raise error
        return getattr(self, f"_{model.replace('.', '_')}")(method, args)

    def _cumple(self, fila, dominio):
        pila = []
        for t in reversed(dominio):
            if isinstance(t, str):
                a, b = pila.pop(), pila.pop()
                pila.append((a and b) if t == '&' else (a or b))
                continue
            campo, op, v = t
            x = fila.get(campo)
            pila.append({'=': lambda: x == v, '!=': lambda: x != v, 'in': lambda: x in v,
                         'like': lambda: v.strip('%') in (x or ''),
                         '=like': lambda: bool(re.fullmatch(v.replace('%', '.*'), x or ''))}[op]())
        return all(pila)

    def _product_product(self, method, args):
        return [900] if method == 'search' else [{'product_tmpl_id': [i, '']} for i in args[0]]

    def _account_account(self, method, args):
        return [self.CUENTAS[args[0][0][2]]]

    def _account_tax(self, method, args):
        return [self.impuestos[i] for i in args[0] if i in self.impuestos]

    def _mrp_bom(self, method, args):
        return 0

    def _sale_order(self, method, args):
        if method == 'action_confirm':
            next(s for s in self.so.values() if s['id'] == args[0][0])['state'] = 'sale'
            return True
        if method == 'read':
            return [s for s in self.so.values() if s['id'] in args[0]]
        return [dict(s) for s in self.so.values() if self._cumple(s, args[0])]

    def _sale_order_line(self, method, args):
        if method == 'write':
            return True
        return [dict(self.lineas[i]) for i in args[0][0][2]]

    def _account_move(self, method, args):
        if method == 'create':
            v = args[0]
            self.sig += 1
            total = round(sum(c[2]['quantity'] * c[2]['price_unit'] for c in v['invoice_line_ids']), 2)
            self.moves[self.sig] = {
                'id': self.sig, 'name': False, 'state': 'draft', 'ref': v['ref'], 'payment_state': 'not_paid',
                'invoice_origin': v['invoice_origin'], 'move_type': 'out_invoice', 'amount_total': total,
                'amount_untaxed': round(total / 1.16, 2), 'amount_tax': round(total - total / 1.16, 2),
                'invoice_date': v.get('invoice_date') or HOY.strftime('%Y-%m-%d'),
                'l10n_mx_edi_cfdi_uuid': False, 'cxc': '105.01.001', 'vals': v,
                'impuestos': [c[2]['tax_ids'][0][2][0] for c in v['invoice_line_ids']]}
            next(s for s in self.so.values() if s['name'] == v['invoice_origin'])['invoice_ids'].append(self.sig)
            return self.sig
        if method in ('search_read', 'read'):
            ids = args[0]
            return [dict(m) for m in self.moves.values()
                    if (m['id'] in ids if method == 'read' else self._cumple(m, ids))]
        for i in args[0]:
            if method == 'action_post':
                self.moves[i].update(state='posted', name=f'INV/{i}')
            elif method == 'unlink':
                assert self.moves.pop(i)['state'] == 'draft', 'se borro algo que no era borrador'
                for s in self.so.values():
                    s['invoice_ids'] = [f for f in s['invoice_ids'] if f != i]
            elif method == 'write' and 'line_ids' in args[1]:
                cuenta = args[1]['line_ids'][0][2]['account_id']
                self.moves[i]['cxc'] = {v: k for k, v in self.CUENTAS.items()}[cuenta]
        return True

    def _account_move_line(self, method, args):
        dom = {t[0]: t[2] for t in args[0]}
        if method == 'search_count':
            return int(self.moves[dom['move_id']]['impuestos'][0] in dom['tax_ids'])
        if 'account_type' in dom:
            ids = dom['move_id'] if isinstance(dom['move_id'], list) else [dom['move_id']]
            return [{'id': i * 10, 'move_id': [i, ''], 'account_id': [
                self.CUENTAS[self.moves[i]['cxc']], f"{self.moves[i]['cxc']} CXC"]} for i in ids]
        return []          # 205.06.003: sin lineas que conciliar

    def _account_move_send_wizard(self, method, args):
        if method == 'create':
            self.por_timbrar = self.timbrar_id
            return 1
        self.moves[self.por_timbrar]['l10n_mx_edi_cfdi_uuid'] = f'UUID-{self.por_timbrar}'
        return True


RECHAZO = xmlrpc.client.Fault(2, 'Odoo rechazo')
SEND = 'account.move.send.wizard.action_send_and_print'


# =============================================================================
# TABLA DE CONTROL EN SQLITE (SQL real del script, traducido)
# =============================================================================
def traducir(sql):
    sql = sql.replace('finance.', '').replace('%s', '?').replace('CAST(? AS JSON)', 'json(?)')
    sql = sql.replace('JSON_OBJECT()', "'{}'").replace('NOW() - INTERVAL ? HOUR', 'HACE(?)')
    if 'ON DUPLICATE KEY UPDATE' in sql:
        sql = sql.replace('ON DUPLICATE KEY UPDATE', 'ON CONFLICT(marketplace, mkp_order_id) DO UPDATE SET')
        cabeza, cola = sql.split('DO UPDATE SET')
        cola = re.sub(r'VALUES\((\w+)\)', r'excluded.\1', cola)
        sql = cabeza + 'DO UPDATE SET' + re.sub(r'\bIF\(', 'SI(', cola)
    return sql.replace('CONCAT(', 'UNIR(')


class Cursor:
    def __init__(self, con, como_dict):
        self.c, self.d = con.cursor(), como_dict

    def execute(self, sql, params=()):
        self.c.execute(traducir(sql), tuple(params))
        self.rowcount = self.c.rowcount

    def _fila(self, f):
        return {k: f[k] for k in f.keys()} if self.d and f is not None else f

    def fetchall(self):
        return [self._fila(f) for f in self.c.fetchall()]

    def fetchone(self):
        return self._fila(self.c.fetchone())

    def close(self):
        pass


class Base:
    def __init__(self):
        self.con = sqlite3.connect(':memory:')
        self.con.row_factory = sqlite3.Row
        self.con.create_function('NOW', 0, lambda: '2026-12-24 08:00:00')
        self.con.create_function('HACE', 1, lambda h: '2026-12-24 02:00:00')
        self.con.create_function('SI', 3, lambda c, a, b: a if c else b)
        self.con.create_function('UNIR', -1, lambda *a: ''.join(str(x) for x in a))
        self.con.execute("""CREATE TABLE mkp_billing_prod (id INTEGER PRIMARY KEY, marketplace, mkp_order_id,
            odoo_so_name, total_amount, raw_json, status, error_log, cfdi_uuid, processed_at,
            retry_count_loader INTEGER DEFAULT 0, UNIQUE(marketplace, mkp_order_id))""")

    def cursor(self, dictionary=False):
        return Cursor(self.con, dictionary)

    def commit(self):
        self.con.commit()

    def close(self):
        pass

    def fila(self, oid):
        return dict(self.con.execute('SELECT * FROM mkp_billing_prod WHERE mkp_order_id = ?', (oid,)).fetchone())


# =============================================================================
# CORRIDA
# =============================================================================
HOY = datetime(2026, 12, 24, 7, 30)


def cargar(mkp, **env):
    """El script lee su configuracion al importarse: cada caso lo importa de nuevo."""
    for k in [k for k in os.environ if k.startswith('MKP')]:
        del os.environ[k]
    os.environ.update({'MKP': mkp, 'MKP_ENTORNO': 'prod', 'MKP_TAX_ID_INCLUIDO': '39'}, **env)
    for m in ('_mkp_common', '_mkp_api', 'mkp_sources'):
        sys.modules.pop(m, None)
    spec = importlib.util.spec_from_file_location('motor', os.path.join(AQUI, '01_mkp_billing.py'))
    motor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(motor)
    logging.disable(logging.CRITICAL)
    return motor


class Caso(unittest.TestCase):
    MKP = 'TIKTOK'

    def setUp(self):
        self.odoo, self.db, self.ordenes, self.avisos = Odoo(), Base(), {}, []
        self.addCleanup(self.db.con.close)

    def venta(self, oid, pagado, so, fecha='2026-12-20 10:00:00', **extra):
        o = {'order_id': oid, 'fecha': fecha, 'estado_mkp': 'IN_TRANSIT', 'cobrada': True, 'enviada': False,
             'muestra': False, 'reembolso_decidido': False, 'producto': pagado, 'envio': 0.0, 'cupon': 0.0,
             'lectura_estado': '2026-12-24 01:45:00', 'sin_fuente': False, 'precio_simbolico': False,
             'seller_name': 'Somos Reyes', 'so_mkp': [so], 'detalle': {}}
        o.update(extra)
        o['referencia'] = round(o['producto'] + o['envio'], 2)
        self.ordenes[oid] = o

    def correr(self, hoy=HOY, vivo=None, **env):
        global HOY
        HOY = hoy
        m = cargar(self.MKP, **env)
        m.HOY_CORRIDA = hoy
        m._ARRANQUE_REAL = m.ahora_cdmx()
        m.INICIO_VENTANA_NORMAL = m.inicio_de_mes(m.inicio_de_mes() - timedelta(days=1))
        m.FUENTE = dict(m.FUENTE, leer=lambda cur, d, h, ids=None: {
            k: v for k, v in self.ordenes.items() if ids is None or k in ids}, frescura=None)
        m.buscar_so_replica = lambda cur, ordenes: {
            k: [{'name': s, 'state': self.odoo.so[s]['state'], 'invoice_status': 'to invoice', 'team_name': ''}
                for s in o['so_mkp'] if s in self.odoo.so] for k, o in ordenes.items()}
        m.OdooModelProxy = lambda timeout=300: self.odoo
        m.get_db_connection = lambda: self.db
        m.validar_entorno = lambda: None
        m.notify_slack = self.avisos.append
        if vivo is not None:
            m.estado_en_vivo = lambda *a: vivo
        original = m.timbrar

        def timbrar(odoo, inv_id, etiqueta):
            self.odoo.timbrar_id = inv_id
            return original(odoo, inv_id, etiqueta)
        m.timbrar = timbrar
        m.main()
        self.motor = m
        return m

    def estado(self, oid='1'):
        return self.db.fila(oid)['status']

    def unica(self):
        self.assertEqual(len(self.odoo.vivas()), 1)
        return self.odoo.vivas()[0]


class Facturacion(Caso):
    def test_con_salida_total_exacto_impuesto_39_y_cxc(self):
        self.odoo.orden('SO1', [6199.00])
        self.venta('1', 6199.00, 'SO1')
        self.correr()
        f = self.unica()
        self.assertEqual((f['amount_total'], f['cxc'], f['impuestos'], f['ref']),
                         (6199.00, '105.01.011', [39], 'AUTOINV:SO1'))
        self.assertTrue(f['l10n_mx_edi_cfdi_uuid'])
        self.assertEqual(self.estado(), 'ODOO_INVOICED')
        self.correr()
        self.unica()

    def test_impuesto_39_cambiado_no_factura_nada(self):
        for campo, malo in (('include_base_amount', True), ('price_include', False), ('active', False),
                            ('tax_exigibility', 'on_invoice'), ('amount', 8)):
            self.setUp()
            self.odoo.impuestos[39][campo] = malo
            self.odoo.orden('SO1', [100])
            self.venta('1', 100, 'SO1')
            with self.assertRaises(Exception):
                self.correr()
            self.assertEqual(self.odoo.moves, {})

    def test_centavo_y_envio(self):
        self.odoo.orden('SO1', [100.01])
        self.venta('1', 100.00, 'SO1', envio=50.0)
        self.correr()
        self.assertEqual(self.unica()['amount_total'], 150.00)

    def test_total_distinto_no_factura(self):
        self.odoo.orden('SO1', [150])
        self.venta('1', 100, 'SO1')
        self.correr()
        self.assertEqual((self.estado(), self.odoo.moves), ('TOTAL_DIFF', {}))

    def test_cupon_sumado_en_la_so_no_va_en_el_cfdi(self):
        self.odoo.orden('SO1', [729.00])
        self.venta('1', 656.10, 'SO1', cupon=72.90)
        self.odoo.orden('SO2', [300, 700], qty=1)
        self.venta('2', 879.99, 'SO2', cupon=120.01)
        self.correr()
        self.assertEqual(sorted(f['amount_total'] for f in self.odoo.vivas()), [656.10, 879.99])
        self.assertIn('CUPON_FUERA_DEL_CFDI', self.db.fila('1')['error_log'])

    def test_cupon_aparte_no_se_descuenta_dos_veces(self):
        self.odoo.orden('SO1', [656.10])
        self.venta('1', 656.10, 'SO1', cupon=72.90)
        self.correr()
        self.assertEqual(self.unica()['amount_total'], 656.10)

    def test_borrador_se_confirma_y_otro_equipo_no(self):
        self.odoo.orden('SO1', [100], state='draft')
        self.odoo.orden('SO2', [100], equipo='Team_Amazon')
        self.venta('1', 100, 'SO1')
        self.venta('2', 100, 'SO2')
        self.correr()
        self.unica()
        self.assertEqual((self.estado('1'), self.estado('2')), ('ODOO_INVOICED', 'EQUIPO_DISTINTO'))


class SinSalida(Caso):
    def test_tienda_sin_credenciales_usa_la_lectura(self):
        """Somos Reyes y Rumbo Maletas: sin secrets no hay consulta en vivo y no falla."""
        for tienda in ('Somos Reyes', 'Rumbo Maletas'):
            self.setUp()
            self.odoo.orden('SO1', [100], salida=None)
            self.venta('1', 100, 'SO1', seller_name=tienda, lectura_estado='2026-12-23 09:59:00')
            self.correr()
            self.assertEqual((self.estado(), self.odoo.moves), ('PENDING', {}))
            self.assertIn('ESPERANDO_LECTURA', self.db.fila('1')['error_log'])
            self.ordenes['1']['lectura_estado'] = '2026-12-23 10:01:00'
            self.correr()
            self.unica()
            self.assertEqual(self.motor.estado_en_vivo('TIKTOK', self.db, '1', tienda), None)

    def test_en_gracia_espera(self):
        self.odoo.orden('SO1', [100], salida=None)
        self.venta('1', 100, 'SO1', fecha='2026-12-22 10:00:00')
        self.correr()
        self.assertIn('EN_GRACIA', self.db.fila('1')['error_log'])
        self.assertEqual(self.odoo.moves, {})

    def test_en_vivo_solo_sirve_para_no_facturar(self):
        base = {'estado': 'X', 'cancelada': False, 'reembolso': False, 'enviada': False, 'fuente': 'API'}
        for cambio, esperado in (({'cancelada': True}, 'NO_VENTA'),
                                 ({'reembolso': True}, 'REEMBOLSADA_SIN_FACTURA'), ({}, 'ODOO_INVOICED')):
            self.setUp()
            self.odoo.orden('SO1', [100], salida=None)
            self.venta('1', 100, 'SO1')
            self.correr(vivo=dict(base, **cambio))
            self.assertEqual(self.estado(), esperado)

    def test_reembolso_del_100(self):
        self.odoo.orden('SO1', [100], salida=None)
        self.odoo.orden('SO2', [100])
        self.venta('1', 100, 'SO1', reembolso_decidido=True)
        self.venta('2', 100, 'SO2', reembolso_decidido=True)
        self.correr()
        self.assertEqual((self.estado('1'), self.estado('2')), ('REEMBOLSADA_SIN_FACTURA', 'ODOO_INVOICED'))
        self.ordenes['1']['reembolso_decidido'] = False      # el reembolso se rechazo
        self.correr()
        self.assertEqual(self.estado('1'), 'ODOO_INVOICED')

    def test_so_cancelada_espera_que_el_marketplace_la_envie(self):
        self.odoo.orden('SO1', [100], state='cancel', salida=None)
        self.venta('1', 100, 'SO1')
        self.correr()
        self.assertEqual((self.estado(), self.odoo.moves), ('SO_CANCELADA_SIN_SALIDA', {}))
        self.ordenes['1']['enviada'] = True
        self.correr()
        self.assertEqual(self.estado(), 'ODOO_INVOICED')


class Cierre(Caso):
    def factura_del(self, hoy, venta='2026-12-30 20:00:00', salida=None):
        self.setUp()
        self.odoo.orden('SO1', [100], salida=salida)
        self.venta('1', 100, 'SO1', fecha=venta, lectura_estado=f'{hoy:%Y-%m-%d} 01:45:00')
        self.correr(hoy=hoy)
        return self.odoo.vivas()[0]['invoice_date'] if self.odoo.moves else None

    def test_dias_1_a_3(self):
        self.assertIsNone(self.factura_del(datetime(2027, 1, 1, 7, 30)))
        self.assertIsNone(self.factura_del(datetime(2027, 1, 2, 7, 30)))
        self.assertEqual(self.factura_del(datetime(2027, 1, 1, 7, 30), salida='2026-12-31'), '2026-12-31')
        # El dia 3 se barre el remanente sin esperar la gracia.
        self.assertEqual(self.factura_del(datetime(2027, 1, 3, 7, 30)), '2026-12-31')
        self.assertEqual(self.factura_del(datetime(2027, 1, 3, 13, 30)), '2026-12-31')
        self.assertIsNone(self.factura_del(datetime(2027, 1, 3, 23, 50)))      # fuera de las 72 h
        self.assertEqual(self.factura_del(datetime(2027, 1, 4, 7, 30)), '2027-01-04')
        # Una venta de noviembre ya no cabe en su mes: fecha del dia.
        self.assertEqual(self.factura_del(datetime(2027, 1, 2, 7, 30), '2026-11-20 10:00:00'), '2027-01-02')
        # La venta del mes en curso no se mueve.
        self.assertEqual(self.factura_del(datetime(2027, 1, 3, 7, 30), '2027-01-02 10:00:00', '2027-01-02'),
                         '2027-01-03')


class Duplicados(Caso):
    def test_facturada_por_el_1a1(self):
        self.odoo.orden('SO1', [220])
        self.odoo.factura('SO1', 220)
        self.venta('1', 100, 'SO1', cupon=120)
        self.correr()
        self.unica()
        self.assertEqual(self.estado(), 'ALREADY_ODOO_INVOICED')
        self.assertIn('TOTAL_DISTINTO', self.db.fila('1')['error_log'])

    def test_devuelta_con_nc_no_se_vuelve_a_facturar(self):
        self.odoo.orden('SO1', [100])
        self.odoo.factura('SO1', 100, pago='reversed')
        self.venta('1', 100, 'SO1')
        self.correr()
        self.unica()
        self.assertEqual(self.estado(), 'ALREADY_ODOO_INVOICED')

    def test_factura_sin_liga_a_la_so_tambien_se_ve(self):
        self.odoo.orden('SO1', [100])
        self.odoo.factura('SO1', 100)
        self.odoo.so['SO1']['invoice_ids'] = []
        self.venta('1', 100, 'SO1')
        self.correr()
        self.unica()
        self.assertEqual(self.estado(), 'ALREADY_ODOO_INVOICED')

    def test_borrador_ajeno_detiene_y_el_propio_se_reemplaza(self):
        self.odoo.orden('SO1', [100])
        ajeno = self.odoo.factura('SO1', 100, uuid=False, state='draft', impuesto=38)
        self.venta('1', 100, 'SO1')
        self.correr()
        self.assertEqual((self.estado(), self.unica()['id']), ('BORRADOR_EN_ODOO', ajeno))
        self.odoo.moves[ajeno]['impuestos'] = [39]
        self.correr()
        self.assertEqual(self.estado(), 'ODOO_INVOICED')
        self.assertNotEqual(self.unica()['id'], ajeno)

    def test_publicada_sin_cfdi_por_el_total_correcto_solo_se_timbra(self):
        self.odoo.orden('SO1', [100])
        i = self.odoo.factura('SO1', 100, uuid=False)
        self.venta('1', 100, 'SO1')
        self.correr()
        self.assertEqual((self.estado(), self.unica()['id']), ('ODOO_INVOICED', i))
        self.assertTrue(self.unica()['l10n_mx_edi_cfdi_uuid'])


class Fallos(Caso):
    def setUp(self):
        super().setUp()
        self.odoo.orden('SO1', [100])
        self.venta('1', 100, 'SO1')

    def test_timbrado_fallido_no_se_cierra_y_se_reintenta_la_misma(self):
        self.odoo.fallar(SEND, RECHAZO)
        self.correr()
        f = self.unica()
        self.assertEqual((self.estado(), f['state']), ('TIMBRADO_PENDIENTE', 'posted'))
        self.assertTrue(any('TIMBRADO_PENDIENTE' in a for a in self.avisos))
        self.correr()
        self.assertEqual((self.estado(), self.unica()['id']), ('ODOO_INVOICED', f['id']))
        self.assertEqual(self.db.fila('1')['cfdi_uuid'], f"UUID-{f['id']}")

    def test_timbrado_tres_veces_se_detiene_avisa_y_se_puede_reabrir(self):
        self.odoo.fallar(SEND, *[RECHAZO] * 9)
        for _ in range(5):
            self.correr()
        self.assertEqual(len(self.odoo.fallos[SEND]), 6)      # solo 3 intentos
        self.assertEqual(self.estado(), 'TIMBRADO_PENDIENTE')
        self.assertTrue(any('detenidas tras 3' in a for a in self.avisos))
        self.odoo.fallos = {}
        self.correr(MKP_REINTENTAR_ERRORES='1')
        self.assertEqual(self.estado(), 'ODOO_INVOICED')
        self.unica()

    def test_timbrada_a_mano_o_cancelada_a_mano(self):
        self.odoo.fallar(SEND, *[RECHAZO] * 9)
        self.correr()
        self.unica()['l10n_mx_edi_cfdi_uuid'] = 'A-MANO'
        self.correr()
        self.assertEqual((self.estado(), self.db.fila('1')['cfdi_uuid']), ('ODOO_INVOICED', 'A-MANO'))

        self.setUp()
        self.odoo.fallar(SEND, RECHAZO)
        self.correr()
        self.odoo.moves[self.unica()['id']]['state'] = 'cancel'
        self.correr()
        self.assertEqual(self.estado(), 'PENDING')
        self.correr()
        self.assertEqual(self.estado(), 'ODOO_INVOICED')
        self.unica()

    def test_timbrado_fuera_de_72_horas_no_se_intenta(self):
        self.odoo.fallar(SEND, *[RECHAZO] * 9)
        self.correr()
        self.correr(hoy=HOY + timedelta(days=5))
        self.assertEqual(len(self.odoo.fallos[SEND]), 8)
        self.assertIn('72 h', self.db.fila('1')['error_log'])

    def test_rechazo_del_post_borra_el_borrador_y_se_detiene_a_los_tres(self):
        self.odoo.fallar('account.move.action_post', *[RECHAZO] * 9)
        for n in range(1, 6):
            self.correr()
            self.assertEqual(self.odoo.moves, {})
            self.assertEqual(self.db.fila('1')['retry_count_loader'], min(n, 3))
        self.assertEqual(len(self.odoo.fallos['account.move.action_post']), 6)

    def test_rechazo_de_la_cxc_tampoco_deja_borrador(self):
        self.odoo.fallar('account.move.write', RECHAZO)
        self.correr()
        self.assertEqual((self.estado(), self.odoo.moves), ('ERROR', {}))
        self.correr()
        self.assertEqual((self.estado(), self.db.fila('1')['retry_count_loader']), ('ODOO_INVOICED', 0))

    def test_fallo_de_red_no_gasta_intentos(self):
        for _ in range(5):
            self.odoo.fallar('sale.order.line.search_read', OSError('sin red'))
            self.correr()
            self.assertEqual((self.estado(), self.db.fila('1')['retry_count_loader']), ('ERROR', 0))
        self.correr()
        self.assertEqual(self.estado(), 'ODOO_INVOICED')
        self.unica()

    def test_error_que_despues_se_cancela_o_reembolsa_no_se_factura(self):
        self.odoo.fallar('account.move.create', RECHAZO)
        self.correr()
        self.assertEqual(self.estado(), 'ERROR')
        self.ordenes['1'].update(cobrada=False)
        self.correr()
        self.assertEqual((self.estado(), self.odoo.moves), ('NO_VENTA', {}))

    def test_rechazos_viejos_no_sacan_a_la_orden_de_la_cola(self):
        self.odoo.fallar('account.move.create', RECHAZO, RECHAZO)
        self.correr()
        self.correr()
        self.odoo.so['SO1']['effective_date'] = False
        self.ordenes['1']['fecha'] = '2026-12-23 10:00:00'
        self.correr()
        self.assertEqual((self.estado(), self.db.fila('1')['retry_count_loader']), ('PENDING', 0))

    def test_falla_despues_de_publicar_no_pierde_la_factura(self):
        reales, cuenta = self.odoo._account_move, {'n': 0}

        def leer(method, args):
            if method == 'read' and any(m['state'] == 'posted' for m in self.odoo.moves.values()):
                cuenta['n'] += 1
                if cuenta['n'] == 2:       # 1a: despues del post; 2a: el UUID
                    raise OSError('se cayo leyendo el UUID')
            return reales(method, args)
        self.odoo._account_move = leer
        self.correr()
        self.assertEqual(self.estado(), 'TIMBRADO_PENDIENTE')
        self.odoo._account_move = reales
        self.correr()
        self.assertEqual(self.estado(), 'ODOO_INVOICED')
        self.unica()

    def test_escrituras_inciertas(self):
        """502 en create y en post, con y sin commit en Odoo: nunca dos facturas."""
        for metodo in ('create', 'action_post'):
            for hubo_commit in (True, False):
                self.setUp()
                reales, hecho = self.odoo.execute_kw, []

                def con_502(model, method, args, kwargs=None, **k):
                    if (model, method) == ('account.move', metodo) and not hecho:
                        hecho.append(1)
                        if hubo_commit:
                            reales(model, method, args, kwargs)
                        raise sys.modules['_mkp_common'].OdooWriteUncertain('502')
                    return reales(model, method, args, kwargs)
                self.odoo.execute_kw = con_502
                self.correr()
                self.assertEqual(self.estado(), 'ODOO_INVOICED' if hubo_commit else 'ERROR', metodo)
                self.assertEqual(self.db.fila('1')['retry_count_loader'], 0)
                self.correr()
                self.assertEqual(self.estado(), 'ODOO_INVOICED')
                self.unica()

    def test_create_que_aparece_despues_no_duplica(self):
        """El create se dio por perdido y Odoo lo termino mas tarde."""
        self.odoo.fallar('account.move.create', OSError('timeout'))
        self.correr()
        self.assertEqual(self.estado(), 'ERROR')
        tardio = self.odoo.factura('SO1', 100, uuid=False, state='draft', impuesto=39)
        self.correr()
        self.assertEqual(self.estado(), 'ODOO_INVOICED')
        self.assertNotEqual(self.unica()['id'], tardio)

    def test_pac_caido_detiene_la_corrida(self):
        for n in range(2, 21):
            self.odoo.orden(f'SO{n}', [100])
            self.venta(str(n), 100, f'SO{n}')
        self.odoo.fallar(SEND, *[RECHAZO] * 50)
        self.correr()
        self.assertEqual(len(self.odoo.vivas()), 5)
        self.assertTrue(any('CORRIDA DETENIDA' in a for a in self.avisos))

    def test_tope_de_facturas(self):
        for n in range(2, 6):
            self.odoo.orden(f'SO{n}', [100])
            self.venta(str(n), 100, f'SO{n}')
        self.correr(MKP_MAX_FACTURAS='2')
        self.assertEqual(len(self.odoo.vivas()), 2)


class Revision(Caso):
    def test_solo_lista_no_escribe_en_odoo_y_aprobar_factura(self):
        self.odoo.orden('SO1', [100, 50], state='draft')
        self.odoo.lineas[self.odoo.so['SO1']['order_line'][1]].update(product_id=[900, 'C-ENVIO'], qty_delivered=0)
        self.venta('1', 100, 'SO1', envio=50.0, fecha='2026-05-10 10:00:00')
        self.correr(MKP_SOLO_LISTA='1')
        self.assertEqual(self.estado(), 'LISTA_PREVIA')
        escrituras = {'create', 'write', 'unlink', 'action_post', 'action_confirm', 'action_send_and_print'}
        self.assertEqual([c for c in self.odoo.llamadas if c[1] in escrituras], [])
        self.correr()
        self.assertEqual((self.estado(), self.odoo.moves), ('LISTA_PREVIA', {}))
        self.correr(MKP_APROBAR_LISTA='1')
        self.assertEqual((self.estado(), self.unica()['invoice_date']), ('ODOO_INVOICED', '2026-12-24'))


class Muestras(Caso):
    MKP = 'MUESTRAS'

    def muestra(self, so, canal, **k):
        self.odoo.orden(so, [0], equipo='Team_Muestras', **k)
        self.venta(so, 0, so, precio_simbolico=True, detalle={'canal': canal})

    def test_un_centavo_por_pieza_y_cxc_segun_canal(self):
        self.muestra('SO1', 'TikTok Shop', qty=3)
        self.muestra('SO2', '')
        self.muestra('SO3', '', salida=None)
        self.correr()
        self.assertEqual({(f['invoice_origin'], f['amount_total'], f['cxc']) for f in self.odoo.vivas()},
                         {('SO1', 0.03, '105.01.011'), ('SO2', 0.01, '105.01.001')})
        self.assertEqual(self.estado('SO3'), 'PENDING')

    def test_so_que_ya_tiene_precio_no_es_muestra(self):
        self.muestra('SO1', '')
        self.odoo.so['SO1']['amount_total'] = 500
        self.correr()
        self.assertEqual((self.estado('SO1'), self.odoo.moves), ('TOTAL_DIFF', {}))

    def test_factura_de_cero_del_1a1_se_reemite_cuando_finanzas_la_cancela(self):
        self.muestra('SO1', '')
        i = self.odoo.factura('SO1', 0, uuid=False, cxc='105.01.001')
        self.correr()
        self.assertEqual(self.estado('SO1'), 'FACTURA_SIN_TIMBRE')
        self.unica()
        self.odoo.moves[i]['state'] = 'cancel'
        self.correr()
        self.assertEqual((self.estado('SO1'), self.unica()['amount_total']), ('ODOO_INVOICED', 0.01))


class Uno_a_uno(unittest.TestCase):
    def test_el_1a1_ya_no_toma_estos_equipos_ni_las_so_de_cero(self):
        ruta = os.path.join(RAIZ, 'processes', 'wonderbrands', 'financial', 'billing_processes', 'odoo',
                            'facturacion_automatica_1a1.py')
        spec = importlib.util.spec_from_file_location('uno', ruta)
        uno = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uno)
        ctx = type('C', (), {'skipped_ml': 0, 'skipped_grace': 0, 'today_date': datetime(2026, 12, 24)})()
        equipos = ['Team_TikTok', 'Team_Coppel', 'Team_Muestras', 'Team_Amazon', 'Team_Walmart',
                   'Team_Mayoreo', 'Team_Sitioweb', 'Team_Piso']
        filas = [{'id': i, 'invoice_status': 'to invoice', 'date_order': '2026-12-10 10:00:00',
                  'amount_total': 100, 'team_id': [i, e]} for i, e in enumerate(equipos)]
        filas.append(dict(filas[5], id=99, amount_total=0))
        # Tambien por la via de los reintentos de ordenes fallidas.
        for fallidas in (set(), set(range(100))):
            r = uno.filter_and_group_by_team(ctx, filas, True, fallidas)
            self.assertEqual(sorted(r), ['Team_Mayoreo', 'Team_Piso', 'Team_Sitioweb'])
            self.assertEqual(len(r['Team_Mayoreo']), 1)


if __name__ == '__main__':
    unittest.main(verbosity=1)
