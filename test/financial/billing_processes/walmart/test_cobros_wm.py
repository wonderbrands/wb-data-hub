"""
test_cobros_wm.py
-----------------
Pruebas de 08 y 09 con un Odoo SIMULADO en memoria. No usa red, MySQL ni Odoo.

    python -m unittest test_cobros_wm -v

El simulador reproduce lo que el codigo supone de Odoo 18 (asistente de pago,
pago con lineas de diferencia, conciliacion, asiento de traslado del IVA). Sirve
para probar NUESTRAS reglas. Se ajusto con lo que hizo el Odoo de pruebas el
24-dic-2026 (DISENO_COBROS_WALMART.md, "Pruebas en Odoo").
"""

import importlib
import os
import re
import tempfile
import unittest
import xmlrpc.client
from collections import Counter
from datetime import date
from unittest import mock

os.environ['WM_ENTORNO'] = 'staging'
os.environ['WM_COBROS_DESDE'] = '2026-12-16'
os.environ['WM_COBROS_DRY_RUN'] = '0'
os.environ.pop('WM_COBROS_CORTE', None)

miner = importlib.import_module('08_miner_wm_payments')
loader = importlib.import_module('09_loader_wm_payments')
from _wm_common import OdooWriteUncertain          # noqa: E402

LEER_COLA = loader.leer_cola
CXC, PUENTE, CENTAVOS, VENTAS, IVA208, IVA209, NACIONALES = 1, 2, 3, 4, 5, 6, 7
CODIGOS = {'105.01.007': CXC, '102.03.008': PUENTE, '704.23.001': CENTAVOS,
           '401.01.001': VENTAS, '208.01.001': IVA208}
NOMBRES = {CXC: '105.01.007 WALMART', NACIONALES: '105.01.001 CLIENTES NACIONALES'}
IMPUESTO_COBRO, IMPUESTO_FACTURAR = 14, 38
SO, PEDIDO, LINEA, CORTE = 'SO1', '600', '600-1', date(2026, 12, 16)


class OdooFalso:
    """Lo minimo de Odoo: facturas, pagos, asientos y conciliacion."""

    def __init__(self):
        self.facturas, self.pagos, self.asistentes, self.traslados = {}, {}, {}, []
        self.sig, self.escrituras = 100, []
        self.fallo = None      # (metodo, 'antes'|'despues'): escritura sin respuesta
        self.rechazo = None    # metodo que Odoo rechaza
        self.sin_traslado = False
        self.cuenta_mala = False
        self.bloqueo = '2026-03-31'
        self.fecha_asiento = None      # Odoo cambia la fecha del asiento

    def factura(self, nombre, total, uuid=None, cuenta=CXC, impuesto=IMPUESTO_COBRO, **extra):
        self.sig += 1
        self.facturas[self.sig] = dict({
            'id': self.sig, 'name': nombre, 'state': 'posted', 'amount_total': total,
            'amount_residual': total, 'l10n_mx_edi_cfdi_uuid': uuid or False,
            'invoice_origin': SO, 'ref': f'AUTOINV:{SO}', 'payment_state': 'not_paid',
            'partner_id': [9, 'Cliente'], 'currency_id': [33, 'MXN'],
            'l10n_mx_edi_cfdi_sat_state': 'valid', 'cuenta': cuenta, 'impuesto': impuesto}, **extra)
        return self.facturas[self.sig]

    # --- contabilidad simulada ---
    def _pago(self, memo, monto, lineas, estado, fecha):
        self.sig += 1
        self.pagos[self.sig] = {'id': self.sig, 'name': f'PWMT/{self.sig}', 'memo': memo, 'amount': monto, 'date': fecha,
                                'payment_type': 'inbound',
                                'state': estado, 'move_id': [self.sig * 10, ''], 'lineas': lineas,
                                'conciliado': False, 'publicado': estado != 'draft'}
        return self.pagos[self.sig]

    def _conciliar(self, factura, pago):
        abono = -pago['lineas'][factura['cuenta']]
        factura['amount_residual'] = round(factura['amount_residual'] - abono, 2)
        pago['conciliado'] = True
        if factura['impuesto'] == IMPUESTO_COBRO and not self.sin_traslado:
            self.traslados.append(factura['id'])

    def _asistente(self, contexto, v):
        f = self.facturas[contexto['active_ids'][0]]
        lineas = Counter({PUENTE: v['amount'], f['cuenta']: -v['amount']})
        if v.get('payment_difference_handling') == 'reconcile':
            lineas[f['cuenta']] = -f['amount_residual']
            lineas[v['writeoff_account_id']] = round(f['amount_residual'] - v['amount'], 2)
        self._conciliar(f, self._pago(v['communication'], v['amount'], dict(lineas), 'paid', v['payment_date']))

    def _crear_pago(self, v):
        lineas = Counter({PUENTE: v['amount']})
        for w in v['write_off_line_vals']:
            lineas[VENTAS if self.cuenta_mala else w['account_id']] += w['balance']
        lineas[v['destination_account_id']] = round(-sum(lineas.values()), 2)
        return self._pago(v['memo'], v['amount'], dict(lineas), 'draft', v['date'])['id']

    # --- interfaz de OdooModelProxy ---
    def execute_kw(self, modelo, metodo, args, kwargs=None):
        if metodo in ('search', 'search_read', 'read', 'search_count'):
            return self._leer(modelo, metodo, args)
        self.escrituras.append((modelo, metodo))
        if self.rechazo == metodo:
            raise xmlrpc.client.Fault(2, 'Periodo cerrado')
        if self.fallo in ((metodo, 'antes'), ((modelo, metodo), 'antes')):
            self.fallo = None
            raise OdooWriteUncertain('timeout')
        try:
            return self._escribir(modelo, metodo, args, kwargs)
        finally:
            if self.fallo in ((metodo, 'despues'), ((modelo, metodo), 'despues')):      # Odoo guardo y la respuesta se perdio
                self.fallo = None
                raise OdooWriteUncertain('timeout')

    def _escribir(self, modelo, metodo, args, kwargs):
        if metodo == 'message_post':
            return 1
        if (modelo, metodo) == ('account.payment.register', 'create'):
            self.sig += 1
            self.asistentes[self.sig] = (kwargs['context'], args[0])
            return self.sig
        if metodo == 'action_create_payments':
            return self._asistente(*self.asistentes[args[0][0]])
        if (modelo, metodo) == ('account.payment', 'create'):
            return self._crear_pago(args[0])
        if (modelo, metodo) == ('account.payment', 'action_post'):
            self.pagos[args[0][0]]['state'] = 'in_process'       # y su asiento sigue en borrador
        elif (modelo, metodo) == ('account.move', 'action_post'):
            pago = next(p for p in self.pagos.values() if p['move_id'][0] == args[0][0])
            pago.update(state='paid', publicado=True)
        elif metodo == 'reconcile':
            pago = next(p for p in self.pagos.values() if p['move_id'][0] in [i // 100 for i in args[0]])
            if not pago['publicado']:
                raise xmlrpc.client.Fault(2, 'Solo puede conciliar los asientos publicados.')
            self._conciliar(next(f for f in self.facturas.values() if f['id'] in args[0]), pago)
        else:
            raise AssertionError(f'escritura no prevista {modelo}.{metodo}')
        raise xmlrpc.client.Fault(1, 'cannot marshal None')      # asi responde Odoo

    def _leer(self, modelo, metodo, args):
        if modelo == 'account.account':
            return [CODIGOS[args[0][0][2]]]
        if modelo == 'account.journal':
            return [{'id': 50, 'default_account_id': [PUENTE, ''], 'inbound_payment_method_line_ids': [51],
                     'company_id': [1, '']}]
        if modelo == 'res.company':
            return [{'fiscalyear_lock_date': self.bloqueo, 'tax_lock_date': False, 'hard_lock_date': False}]
        if modelo == 'account.payment.method.line':
            return [{'id': 51, 'payment_account_id': [PUENTE, '']}]
        if modelo == 'sale.order':
            return [{'id': 1, 'name': SO, 'invoice_ids': []}]
        if modelo == 'account.tax':
            return [{'id': t, 'tax_exigibility': 'on_payment' if t == IMPUESTO_COBRO else 'on_invoice'}
                    for t in args[0]]
        if modelo == 'account.payment':
            if metodo == 'read':
                return [dict(self.pagos[args[0][0]])]
            como = re.compile('.*'.join(re.escape(x) for x in args[0][0][2].split('%')) + '$')
            return [dict(p) for p in self.pagos.values()
                    if como.match(p['memo']) and p['state'] not in loader.PAGO_CANCELADO
                    and (('payment_type', '=', 'inbound') not in args[0] or p['payment_type'] == 'inbound')]
        if modelo == 'account.move':
            if metodo == 'read' and args[0][0] not in self.facturas:       # asiento de un pago
                pago = next(p for p in self.pagos.values() if p['move_id'][0] == args[0][0])
                return [{'state': 'posted' if pago['publicado'] else 'draft',
                         'date': self.fecha_asiento or pago['date']}]
            if metodo == 'read':
                return [dict(self.facturas[i]) for i in args[0]]
            if metodo == 'search_count':
                return self.traslados.count(args[0][0][2])
            if ('move_type', '=', 'out_refund') in args[0]:
                return []
            return [dict(f) for f in self.facturas.values()]
        if modelo == 'account.move.line':
            move, campo = args[0][0][2], args[0][1][0] if len(args[0]) > 1 else None
            if campo == 'display_type':
                return [{'tax_ids': [self.facturas[move]['impuesto']]}]
            if campo == 'account_type':
                f = self.facturas[move]
                return [{'id': f['id'], 'account_id': [f['cuenta'], NOMBRES[f['cuenta']]],
                         'reconciled': f['amount_residual'] == 0, 'amount_residual': f['amount_residual']}]
            pago = next(p for p in self.pagos.values() if p['move_id'][0] == move)
            return [{'id': move * 100 + c, 'account_id': [c, ''], 'debit': max(m, 0), 'credit': max(-m, 0),
                     'reconciled': pago['conciliado']} for c, m in pago['lineas'].items()]
        raise AssertionError(f'lectura no prevista {modelo}.{metodo}')


# --- filas de la tabla de facturacion ---

def cfdi_walmart(uuid, total, descuento=0.0, piezas=1, linea=LINEA, precio=None, status='WM_LINKED'):
    precio = precio or (total + descuento) * piezas
    return {'mkp_order_id': f'{PEDIDO}:{uuid}', 'status': status, 'odoo_so_name': SO, 'cfdi_uuid': uuid,
            'xml_data': None, 'raw': {'linea': {'iderp': linea, 'quantity': piezas, 'price_amount': str(precio)},
                                      'fenix': {'cantidad': 1}, 'resultado': {'descuento_walmart': descuento}}}


def publico_general(*lineas, status='WB_INVOICED', piezas=1):
    return {'mkp_order_id': PEDIDO, 'status': status, 'odoo_so_name': SO, 'cfdi_uuid': None, 'xml_data': None,
            'raw': {'lineas': [{'iderp': l, 'price_amount': p, 'quantity': piezas} for l, p in lineas]}}


class PruebasLoader(unittest.TestCase):

    def setUp(self):
        self.odoo, self.facturacion, self.cola, self.pendientes = OdooFalso(), [], [], []
        self.ganar = True
        self.tabla = {}        # payment_id -> (estado, importe): lo que 09 va dejando en MySQL
        for nombre, falso in {
                'validar_entorno': lambda: None, 'get_db_connection': mock.Mock,
                'OdooModelProxy': lambda: self.odoo, 'notify_slack': lambda t: None,
                'leer_cola': lambda db: self.cola, 'tomar': lambda db, f: self.ganar,
                'leer_facturacion': lambda db, p: self.facturacion,
                'leer_pendientes': lambda db: self.pendientes,
                'cerrar': self.cerrar, 'aplicado_en_tabla': self.aplicado_en_tabla}.items():
            p = mock.patch.object(loader, nombre, falso)
            p.start()
            self.addCleanup(p.stop)

    def cerrar(self, db, fila, estado, nota):
        fila.update(status=estado, nota=nota)
        self.tabla[fila['payment_id']] = (estado, fila['amount'])

    def aplicado_en_tabla(self, db, iderp, payment_id):
        return sum(monto for clave, (estado, monto) in self.tabla.items() if clave.endswith(f':{iderp}')
                   and clave != payment_id and estado in ('ODOO_PAID', 'COBRO_INCIERTO', 'COBRO_REVISAR'))

    def cobrar(self, importe=None, linea=LINEA, seco=False, corte=CORTE):
        """Agrega una fila (si trae importe) y corre 09 completo."""
        if importe is not None:
            self.cola = [{'id': 1, 'mkp_order_id': PEDIDO, 'payment_id': f'{corte}:{linea}',
                          'amount': importe, 'date_released': corte, 'status': 'PENDING'}]
        with mock.patch.object(loader, 'DRY_RUN', seco):
            loader.run()
        return self.cola[0]

    def unico_pago(self):
        self.assertEqual(len(self.odoo.pagos), 1)
        return next(iter(self.odoo.pagos.values()))

    # --- asientos ---
    def test_normal_salda_y_traslada_iva(self):
        f = self.odoo.factura('INV/1', 2899.0)
        self.facturacion = [publico_general((LINEA, 2899.0))]
        fila = self.cobrar(2899.0)
        self.assertEqual(fila['status'], 'ODOO_PAID')
        self.assertEqual(self.unico_pago()['lineas'], {PUENTE: 2899.0, CXC: -2899.0})
        self.assertEqual(self.unico_pago()['memo'], 'WMT 2026-12-16 / 600-1 / INV/1')
        self.assertEqual((f['amount_residual'], self.odoo.traslados), (0, [f['id']]))

    def test_impuesto_anterior_no_genera_traslado(self):
        self.odoo.factura('INV/1', 500.0, impuesto=IMPUESTO_FACTURAR)
        self.facturacion = [publico_general((LINEA, 500.0), status='ALREADY_ODOO_INVOICED')]
        self.assertEqual(self.cobrar(500.0)['status'], 'ODOO_PAID')
        self.assertEqual(self.odoo.traslados, [])

    def test_falta_el_traslado_de_iva(self):
        self.odoo.factura('INV/1', 500.0)
        self.odoo.sin_traslado = True
        self.facturacion = [publico_general((LINEA, 500.0))]
        self.assertEqual(self.cobrar(500.0)['status'], 'COBRO_REVISAR')

    def test_descuento_fi_4482(self):
        f = self.odoo.factura('FI-4482', 1359.16, 'U1')
        self.facturacion = [cfdi_walmart('U1', 1359.16, 239.84)]
        self.assertEqual(self.cobrar(1599.0)['status'], 'ODOO_PAID')
        pago = self.unico_pago()
        self.assertEqual(pago['lineas'], {PUENTE: 1599.0, CXC: -1359.16, VENTAS: -206.76, IVA208: -33.08})
        self.assertEqual((pago['state'], pago['conciliado'], f['amount_residual']), ('paid', True, 0))

    def test_descuento_fraccion_del_precio(self):
        self.odoo.factura('FI-1', 46.66, 'U1')
        self.facturacion = [cfdi_walmart('U1', 46.66, 852.34)]
        self.assertEqual(self.cobrar(899.0)['status'], 'ODOO_PAID')
        self.assertEqual(self.unico_pago()['lineas'], {PUENTE: 899.0, CXC: -46.66, VENTAS: -734.78, IVA208: -117.56})

    def test_descuento_con_centavos(self):
        self.odoo.factura('FI-1', 1359.16, 'U1')
        self.facturacion = [cfdi_walmart('U1', 1359.16, 239.84)]
        self.assertEqual(self.cobrar(1599.05)['status'], 'ODOO_PAID')
        self.assertEqual(self.unico_pago()['lineas'][CENTAVOS], -0.05)

    def test_asiento_de_descuento_distinto_no_se_publica(self):
        self.odoo.factura('FI-1', 1359.16, 'U1')
        self.odoo.cuenta_mala = True
        self.facturacion = [cfdi_walmart('U1', 1359.16, 239.84)]
        self.assertEqual(self.cobrar(1599.0)['status'], 'COBRO_REVISAR')
        self.assertEqual(self.unico_pago()['state'], 'draft')

    def test_centavos_en_los_dos_sentidos_y_limite(self):
        for pagado, estado in ((500.15, 'ODOO_PAID'), (499.85, 'ODOO_PAID'),
                               (500.16, 'NO_CUADRA'), (499.84, 'NO_CUADRA')):
            with self.subTest(pagado=pagado):
                self.odoo = OdooFalso()
                f = self.odoo.factura('INV/1', 500.0)
                self.facturacion = [publico_general((LINEA, 500.0))]
                self.assertEqual(self.cobrar(pagado)['status'], estado)
                self.assertEqual(f['amount_residual'], 0 if estado == 'ODOO_PAID' else 500.0)
                if estado == 'ODOO_PAID':
                    self.assertAlmostEqual(self.unico_pago()['lineas'][CENTAVOS], 500 - pagado)

    # --- a que factura ---
    def test_cuatro_piezas_un_cfdi_y_resto_publico_general(self):
        fi, pg = self.odoo.factura('FI-1', 1359.16, 'U1'), self.odoo.factura('INV/1', 4797.0)
        self.facturacion = [cfdi_walmart('U1', 1359.16, 239.84, piezas=4, precio=6396.0),
                            publico_general((LINEA, 4797.0))]
        self.assertEqual(self.cobrar(6396.0)['status'], 'ODOO_PAID')
        self.assertEqual((fi['amount_residual'], pg['amount_residual'], len(self.odoo.pagos)), (0, 0, 2))

    def test_liberacion_de_4_de_5_piezas(self):
        fis = [self.odoo.factura(f'FI-{i}', 799.01, f'U{i}') for i in range(5)]
        self.facturacion = [cfdi_walmart(f'U{i}', 799.01, piezas=5, precio=3995.0) for i in range(5)]
        self.assertEqual(self.cobrar(3196.0)['status'], 'ODOO_PAID')
        self.assertEqual([f['amount_residual'] for f in fis], [0, 0, 0, 0, 799.01])

    def test_dos_lineas_en_una_factura(self):
        f = self.odoo.factura('INV/1', 1000.0)
        self.facturacion = [publico_general((LINEA, 400.0), ('600-2', 600.0))]
        self.assertIn('PARCIAL resta 600.00', self.cobrar(400.0)['nota'])
        self.assertEqual(self.cobrar(600.0, linea='600-2')['status'], 'ODOO_PAID')
        self.assertEqual((f['amount_residual'], len(self.odoo.pagos)), (0, 2))

    def test_diferencia_no_se_carga_a_otra_linea(self):
        self.odoo.factura('FI-1', 1000.0, 'U1')
        self.odoo.factura('INV/1', 50.0)
        self.facturacion = [cfdi_walmart('U1', 1000.0), publico_general(('600-2', 50.0))]
        self.assertEqual(self.cobrar(1050.0)['status'], 'NO_CUADRA')
        self.assertEqual(self.odoo.escrituras, [])

    # --- lo que no se cobra ---
    def test_no_se_aplica_y_no_escribe(self):
        uno = lambda **k: self.odoo.factura('INV/1', 500.0, **k)
        dos = lambda: (uno(), self.odoo.factura('INV/2', 500.0))
        casos = {
            'otra cuenta': (lambda: uno(cuenta=NACIONALES), 'WB_INVOICED', 'CXC_INCORRECTA'),
            'dos facturas': (dos, 'WB_INVOICED', 'FACTURA_REVISAR'),
            'global': (lambda: uno(invoice_origin='SO1, SO2', ref=''), 'ALREADY_ODOO_INVOICED', 'FACTURA_REVISAR'),
            'con NC': (lambda: uno(state='posted', amount_residual=0.0, l10n_mx_edi_cfdi_sat_state='cancelled'),
                       'WB_INVOICED', 'FACTURA_REVISAR'),
            'borrador': (lambda: uno(state='draft'), 'WB_INVOICED', 'ESPERA_FACTURA'),
            'sin factura': (lambda: None, 'WB_INVOICED', 'ESPERA_FACTURA'),
            'doble CFDI': (uno, 'DOBLE_CFDI', 'ESPERA_FACTURA'),
            'pendiente': (uno, 'PENDING_WB_INVOICE', 'ESPERA_FACTURA'),
            'ya cobrada a mano': (lambda: uno(amount_residual=0.0), 'WB_INVOICED', 'ALREADY_PAID'),
        }
        for nombre, (preparar, status, esperado) in casos.items():
            with self.subTest(nombre):
                self.odoo = OdooFalso()
                preparar()
                self.facturacion = [publico_general((LINEA, 500.0), status=status)]
                self.assertEqual(self.cobrar(500.0)['status'], esperado)
                self.assertEqual(self.odoo.escrituras, [])

    def test_falta_un_cfdi_de_walmart_en_odoo(self):
        self.odoo.factura('FI-1', 500.0, 'U1')
        self.facturacion = [cfdi_walmart('U1', 500.0, piezas=2), cfdi_walmart('U2', 500.0, piezas=2)]
        self.assertEqual(self.cobrar(1000.0)['status'], 'ESPERA_FACTURA')

    # --- doble cobro ---
    def test_incierto_no_se_vuelve_a_cobrar(self):
        """El defecto de Amazon: Odoo guardo el pago y la respuesta se perdio."""
        f = self.odoo.factura('INV/1', 2000.0)
        self.facturacion = [publico_general((LINEA, 1000.0), ('600-2', 1000.0))]
        self.odoo.fallo = ('action_create_payments', 'despues')
        self.assertEqual(self.cobrar(1000.0)['status'], 'COBRO_INCIERTO')
        fila = self.cobrar()
        self.assertEqual(fila['status'], 'ODOO_PAID')
        self.assertIn('YA ESTABA EN ODOO', fila['nota'])
        self.assertEqual((len(self.odoo.pagos), f['amount_residual']), (1, 1000.0))

    def test_incierto_que_no_se_guardo_si_se_cobra(self):
        self.odoo.factura('INV/1', 500.0)
        self.facturacion = [publico_general((LINEA, 500.0))]
        self.odoo.fallo = ('action_create_payments', 'antes')
        self.assertEqual(self.cobrar(500.0)['status'], 'COBRO_INCIERTO')
        self.assertEqual(self.cobrar()['status'], 'ODOO_PAID')
        self.assertEqual(len(self.odoo.pagos), 1)

    def test_descuento_interrumpido_en_cada_paso_se_completa(self):
        for metodo in (('account.payment', 'create'), ('account.payment', 'action_post'),
                       ('account.move', 'action_post'), ('account.move.line', 'reconcile')):
            for momento in ('antes', 'despues'):
                with self.subTest(metodo=metodo, momento=momento):
                    self.odoo = OdooFalso()
                    f = self.odoo.factura('FI-1', 1359.16, 'U1')
                    self.facturacion = [cfdi_walmart('U1', 1359.16, 239.84)]
                    self.odoo.fallo = (metodo, momento)
                    self.assertEqual(self.cobrar(1599.0)['status'], 'COBRO_INCIERTO')
                    self.assertEqual(self.cobrar()['status'], 'ODOO_PAID')
                    self.assertEqual((self.unico_pago()['state'], f['amount_residual']), ('paid', 0))

    def test_corte_entre_dos_facturas_continua_con_la_segunda(self):
        fis = [self.odoo.factura(f'FI-{i}', 500.0, f'U{i}') for i in range(2)]
        self.facturacion = [cfdi_walmart(f'U{i}', 500.0, piezas=2) for i in range(2)]
        aplicar, llamadas = loader.aplicar, []

        def muere_en_la_segunda(*a):
            llamadas.append(1)
            if len(llamadas) == 2:
                raise ConnectionError('se cayo la red')
            return aplicar(*a)
        with mock.patch.object(loader, 'aplicar', muere_en_la_segunda):
            self.assertEqual(self.cobrar(1000.0)['status'], 'COBRO_INCIERTO')
        self.assertEqual(self.cobrar()['status'], 'ODOO_PAID')
        self.assertEqual(([f['amount_residual'] for f in fis], len(self.odoo.pagos)), ([0, 0], 2))

    def test_si_no_se_puede_buscar_no_se_escribe(self):
        self.odoo.factura('INV/1', 500.0)
        self.facturacion = [publico_general((LINEA, 500.0))]
        with mock.patch.object(loader, 'pagos_de_linea', side_effect=ConnectionError('red')):
            self.assertEqual(self.cobrar(500.0)['status'], 'COBRO_INCIERTO')
        self.assertEqual(self.odoo.escrituras, [])

    def test_odoo_rechaza(self):
        self.odoo.factura('INV/1', 500.0)
        self.odoo.rechazo = 'action_create_payments'
        self.facturacion = [publico_general((LINEA, 500.0))]
        self.assertEqual(self.cobrar(500.0)['status'], 'ERROR')
        self.assertEqual(self.odoo.pagos, {})

    def test_saldo_cambia_antes_de_escribir(self):
        self.odoo.factura('INV/1', 500.0)
        self.facturacion = [publico_general((LINEA, 500.0))]
        with mock.patch.object(loader, 'saldo_de', return_value=100.0):
            self.assertEqual(self.cobrar(500.0)['status'], 'ERROR')
        self.assertEqual(self.odoo.escrituras, [])

    def test_periodo_bloqueado_no_escribe(self):
        self.odoo.factura('INV/1', 500.0)
        self.odoo.bloqueo = '2026-12-31'
        self.facturacion = [publico_general((LINEA, 500.0))]
        self.assertEqual(self.cobrar(500.0)['status'], 'PERIODO_CERRADO')
        self.assertEqual(self.odoo.escrituras, [])

    def test_odoo_cambia_la_fecha_del_asiento(self):
        self.odoo.factura('INV/1', 500.0)
        self.odoo.fecha_asiento = '2027-01-05'
        self.facturacion = [publico_general((LINEA, 500.0))]
        self.assertEqual(self.cobrar(500.0)['status'], 'COBRO_REVISAR')

    def test_fila_tomada_por_otra_corrida(self):
        self.odoo.factura('INV/1', 500.0)
        self.facturacion = [publico_general((LINEA, 500.0))]
        self.ganar = False
        self.assertEqual(self.cobrar(500.0)['status'], 'PENDING')
        self.assertEqual(self.odoo.escrituras, [])

    # --- revision del PR 111 (24-dic-2026) ---
    def test_r1_corte_con_otra_fecha_no_se_cobra_dos_veces(self):
        f = self.odoo.factura('INV/1', 1000.0)
        self.facturacion = [publico_general((LINEA, 400.0), ('600-2', 600.0))]
        self.assertEqual(self.cobrar(400.0)['status'], 'ODOO_PAID')
        repetido = self.cobrar(400.0, corte=date(2026, 12, 17))
        self.assertEqual(repetido['status'], 'NO_CUADRA')
        self.assertIn('dos veces', repetido['nota'])
        self.assertEqual(self.cobrar(600.0, linea='600-2', corte=date(2026, 12, 17))['status'], 'ODOO_PAID')
        self.assertEqual((f['amount_residual'], len(self.odoo.pagos)), (0, 2))

    def test_r1_dos_cortes_legitimos_de_la_misma_linea(self):
        self.odoo.factura('INV/1', 1000.0)
        self.facturacion = [publico_general((LINEA, 1000.0), piezas=2)]
        self.assertEqual(self.cobrar(500.0)['status'], 'ODOO_PAID')
        self.assertEqual(self.cobrar(500.0, corte=date(2026, 12, 23))['status'], 'ODOO_PAID')
        self.assertEqual(self.cobrar(500.0, corte=date(2026, 12, 30))['status'], 'NO_CUADRA')

    def test_r4_cfdi_cancelado_y_reemplazado_se_cobra(self):
        for estado_viejo in ('WM_CFDI_NO_VIGENTE', 'WM_LINKED'):      # con y sin aviso del SAT
            with self.subTest(estado_viejo):
                self.odoo = OdooFalso()
                self.odoo.factura('FI-2', 500.0, 'U2')
                self.facturacion = [cfdi_walmart('U1', 500.0, status=estado_viejo), cfdi_walmart('U2', 500.0)]
                self.assertEqual(self.cobrar(500.0)['status'], 'ODOO_PAID')

    def test_r4_cfdi_cancelado_sin_reemplazo_espera(self):
        self.facturacion = [cfdi_walmart('U1', 500.0, status='WM_CFDI_NO_VIGENTE')]
        self.assertEqual(self.cobrar(500.0)['status'], 'ESPERA_FACTURA')

    def test_r4_resumen_a_slack_y_csv(self):
        fila = {'status': 'NO_CUADRA', 'payment_id': 'x', 'mkp_order_id': '600', 'amount': 100.5,
                'date_released': '2026-12-16 00:00:00', 'processed_at': None, 'error_log': 'causa'}
        self.pendientes = [fila, dict(fila, date_released='2026-12-23'), dict(fila, status='CON_REVERSO', amount=1)]
        self.assertEqual(loader.resumir(self.pendientes, date(2026, 12, 26)),
                         [('NO_CUADRA', 2, 201.0, 10), ('CON_REVERSO', 1, 1.0, 10)])
        avisos = []
        with tempfile.TemporaryDirectory() as carpeta, mock.patch.object(loader, 'REPORTE_DIR', carpeta), \
                mock.patch.object(loader, 'notify_slack', avisos.append):
            loader.run()              # sin cobros en la cola tambien avisa
            archivos = os.listdir(carpeta)
            with open(os.path.join(carpeta, archivos[0]), encoding='utf-8-sig') as f:
                self.assertEqual(len(f.readlines()), 4)
        self.assertEqual(len(archivos), 1)
        self.assertIn('NO_CUADRA: 2 por $201.00', avisos[0])

    def test_r5_diferencia_no_pasa_por_parcial(self):
        f = self.odoo.factura('INV/1', 500.0)
        self.facturacion = [publico_general((LINEA, 500.0))]
        for pagado in (499.50, 450.0, 1000.0):
            self.assertEqual(self.cobrar(pagado)['status'], 'NO_CUADRA')
        self.assertEqual((f['amount_residual'], self.odoo.escrituras), (500.0, []))

    def test_r5_factura_que_vale_mas_que_sus_lineas(self):
        self.odoo.factura('INV/1', 1000.4)
        self.facturacion = [publico_general((LINEA, 400.0), ('600-2', 600.0))]
        self.assertEqual(self.cobrar(400.0)['status'], 'NO_CUADRA')
        self.odoo = OdooFalso()
        self.odoo.factura('FI-1', 500.4, 'U1')
        self.odoo.factura('FI-2', 500.0, 'U2')
        self.facturacion = [cfdi_walmart(u, 500.0, piezas=2, precio=1000.0) for u in ('U1', 'U2')]
        self.assertEqual(self.cobrar(500.0)['status'], 'NO_CUADRA')
        self.assertEqual(self.odoo.escrituras, [])

    def test_r5_parcial_que_deja_centavos(self):
        self.odoo.factura('INV/1', 500.15)      # +0.15 en la factura y -0.15 en el pago
        self.facturacion = [publico_general((LINEA, 500.0))]
        self.assertEqual(self.cobrar(499.85)['status'], 'NO_CUADRA')

    def test_r5_centavos_repartidos_entre_16_facturas(self):
        fis = [self.odoo.factura(f'FI-{i:02d}', 799.01, f'U{i}') for i in range(16)]
        self.facturacion = [cfdi_walmart(f'U{i}', 799.01, piezas=16, precio=12784.0) for i in range(16)]
        self.assertEqual(self.cobrar(12784.0)['status'], 'ODOO_PAID')
        self.assertEqual({f['amount_residual'] for f in fis}, {0})
        self.assertEqual({p['lineas'][CENTAVOS] for p in self.odoo.pagos.values()}, {0.01})

    def test_r6_rechazo_despues_de_escribir_queda_incierto(self):
        for paso in ('action_post', 'reconcile'):
            with self.subTest(paso):
                self.odoo = OdooFalso()
                self.odoo.factura('FI-1', 1359.16, 'U1')
                self.facturacion = [cfdi_walmart('U1', 1359.16, 239.84)]
                self.odoo.rechazo = paso
                self.assertEqual(self.cobrar(1599.0)['status'], 'COBRO_INCIERTO')
                self.odoo.rechazo = None
                self.assertEqual(self.cobrar()['status'], 'ODOO_PAID')
                self.assertEqual(len(self.odoo.pagos), 1)

    def test_r7_sin_uuid_no_se_cobra_en_produccion(self):
        self.odoo.factura('INV/1', 500.0)
        self.facturacion = [publico_general((LINEA, 500.0))]
        with mock.patch.object(loader, 'ENTORNO', 'prod'):
            fila = self.cobrar(500.0)
            self.assertEqual((fila['status'], self.odoo.escrituras), ('ESPERA_FACTURA', []))
            self.odoo.facturas.clear()
            self.odoo.factura('INV/1', 500.0, 'U9')
            self.assertEqual(self.cobrar()['status'], 'ODOO_PAID')

    def test_r8_descuento_menor_a_un_peso_sale_del_xml(self):
        self.odoo.factura('FI-1', 998.42, 'U1')
        self.facturacion = [dict(cfdi_walmart('U1', 998.42, 0.0, precio=999.0), xml_data='xml')]
        with mock.patch.object(loader, 'leer_cfdi_b64', lambda x: {'descuento': 0.50}):
            self.assertEqual(self.cobrar(999.0)['status'], 'ODOO_PAID')
        self.assertEqual(self.unico_pago()['lineas'], {PUENTE: 999.0, CXC: -998.42, VENTAS: -0.50, IVA208: -0.08})

    def test_r8_descuento_de_un_centavo_son_centavos(self):
        self.odoo.factura('FI-1', 364.99, 'U1')
        self.facturacion = [dict(cfdi_walmart('U1', 364.99, 0.0, precio=365.0), xml_data='xml')]
        with mock.patch.object(loader, 'leer_cfdi_b64', lambda x: {'descuento': 0.01}):
            self.assertEqual(self.cobrar(365.0)['status'], 'ODOO_PAID')
        self.assertEqual(self.unico_pago()['lineas'], {PUENTE: 365.0, CXC: -364.99, CENTAVOS: -0.01})

    def test_r9_periodo_se_cierra_a_media_corrida(self):
        for i in range(2):
            self.odoo.factura(f'FI-{i}', 500.0, f'U{i}')
        self.facturacion = [cfdi_walmart(f'U{i}', 500.0, piezas=2) for i in range(2)]
        aplicar = loader.aplicar

        def aplica_y_cierra(odoo, *a):
            texto = aplicar(odoo, *a)
            odoo.bloqueo = '2026-12-31'
            return texto
        with mock.patch.object(loader, 'aplicar', aplica_y_cierra):
            fila = self.cobrar(1000.0)
        self.assertEqual((fila['status'], len(self.odoo.pagos)), ('COBRO_INCIERTO', 1))
        self.assertIn('PERIODO_CERRADO', fila['nota'])
        self.assertEqual((self.cobrar()['status'], len(self.odoo.pagos)), ('COBRO_INCIERTO', 1))
        self.odoo.bloqueo = '2026-03-31'
        self.assertEqual((self.cobrar()['status'], len(self.odoo.pagos)), ('ODOO_PAID', 2))

    def test_r10_las_que_esperan_salen_por_antiguedad_de_evaluacion(self):
        db = mock.MagicMock()
        LEER_COLA(db)
        sql, parametros = db.cursor().execute.call_args[0]
        self.assertIn('processed_at, NULL), date_released', ' '.join(sql.split()))
        self.assertEqual(sql.count('%s'), len(parametros))

    def test_reverso_de_una_nc_no_cuenta_como_cobro(self):
        self.odoo.factura('INV/1', 500.0)
        self.facturacion = [publico_general((LINEA, 500.0))]
        for memo in ('WMT 2026-12-16 / 600 / REV RDEV/1', 'WMT 2026-12-16 / 600-1 / REV RDEV/1'):
            self.odoo._pago(memo, 500.0, {}, 'paid', '2026-12-16')['payment_type'] = 'outbound'
        self.assertEqual(self.cobrar(500.0)['status'], 'ODOO_PAID')

    # --- segunda revision del PR 111 (25-dic-2026) ---
    def test_s2_pago_viejo_sin_su_fila_no_se_cobra_otra_vez(self):
        """El corte 16 se corrigio a 17 y alguien solo marco RETIRADO la fila vieja."""
        self.odoo.factura('INV/1', 1000.0)
        self.facturacion = [publico_general((LINEA, 1000.0), piezas=2)]
        d17, d23 = date(2026, 12, 17), date(2026, 12, 23)
        self.assertEqual(self.cobrar(500.0)['status'], 'ODOO_PAID')
        self.tabla[f'{CORTE}:{LINEA}'] = ('RETIRADO', 500.0)
        fila = self.cobrar(500.0, corte=d17)
        self.assertEqual((fila['status'], len(self.odoo.pagos)), ('NO_CUADRA', 1))
        self.assertIn('sin su fila', fila['nota'])
        # La salida correcta: la nueva queda ODOO_PAID y la segunda pieza se cobra.
        self.tabla[f'{d17}:{LINEA}'] = ('ODOO_PAID', 500.0)
        self.assertEqual((self.cobrar(500.0, corte=d23)['status'], len(self.odoo.pagos)), ('ODOO_PAID', 2))

    def test_s2_pago_viejo_cancelado_en_odoo_libera_la_fila_nueva(self):
        f = self.odoo.factura('INV/1', 1000.0)
        self.facturacion = [publico_general((LINEA, 1000.0), piezas=2)]
        self.cobrar(500.0)
        self.tabla[f'{CORTE}:{LINEA}'] = ('RETIRADO', 500.0)
        self.unico_pago()['state'], f['amount_residual'] = 'canceled', 1000.0
        self.assertEqual(self.cobrar(500.0, corte=date(2026, 12, 17))['status'], 'ODOO_PAID')

    def test_s3_importe_del_corte_sube_despues_de_cobrar(self):
        f = self.odoo.factura('INV/1', 1000.0)
        self.facturacion = [publico_general((LINEA, 1000.0), piezas=2)]
        self.assertEqual(self.cobrar(500.0)['status'], 'ODOO_PAID')
        fila = self.cobrar(1000.0)
        self.assertEqual((fila['status'], f['amount_residual'], len(self.odoo.pagos)), ('COBRO_REVISAR', 500.0, 1))
        self.assertIn('500.00 que faltan', fila['nota'])

    def test_s3_lo_que_no_se_arregla_solo_no_queda_incierto(self):
        for i in range(2):
            self.odoo.factura(f'FI-{i}', 500.0, f'U{i}')
        self.facturacion = [cfdi_walmart(f'U{i}', 500.0, piezas=2) for i in range(2)]
        aplicar = loader.aplicar

        def aplica_y_cambia_cuenta(odoo, *a):
            texto = aplicar(odoo, *a)
            raise loader.NoAplicar('CXC_INCORRECTA', 'otra cuenta')
        with mock.patch.object(loader, 'aplicar', aplica_y_cambia_cuenta):
            self.assertEqual(self.cobrar(1000.0)['status'], 'COBRO_REVISAR')

    def test_s5_con_fila_resto_manda_esa(self):
        completa = publico_general((LINEA, 2000.0), piezas=4)
        resto = dict(publico_general((LINEA, 1500.0), piezas=3), mkp_order_id=f'{PEDIDO}:RESTO')
        for orden in ([completa, resto], [resto, completa]):
            self.odoo = OdooFalso()
            self.odoo.factura('FI-1', 500.0, 'U1')
            self.odoo.factura('INV/2', 1500.0)
            self.facturacion = [cfdi_walmart('U1', 500.0, piezas=4, precio=2000.0)] + orden
            self.tabla = {}
            self.assertEqual(self.cobrar(2000.0)['status'], 'ODOO_PAID')
            self.assertEqual({f['amount_residual'] for f in self.odoo.facturas.values()}, {0})

    def test_s5_resto_de_otra_orden_de_compra_no_la_quita(self):
        filas = [{'mkp_order_id': m} for m in ('600:PO1', '600:PO1:RESTO', '600:PO2')]
        self.assertEqual([f['mkp_order_id'] for f in loader.quitar_reemplazadas(filas)], ['600:PO1:RESTO', '600:PO2'])

    def test_en_seco_no_escribe(self):
        self.odoo.factura('FI-1', 1359.16, 'U1')
        self.facturacion = [cfdi_walmart('U1', 1359.16, 239.84)]
        self.assertEqual(self.cobrar(1599.0, seco=True)['status'], 'PENDING')
        self.assertEqual(self.odoo.escrituras, [])

    def test_diario_mal_configurado_aborta(self):
        self.odoo.factura('INV/1', 500.0)
        with mock.patch.dict(CODIGOS, {'102.03.008': 99}):
            with self.assertRaises(Exception):
                self.cobrar(500.0)
        self.assertEqual(self.odoo.escrituras, [])


class PruebasMiner(unittest.TestCase):

    @staticmethod
    def venta(dia, linea, importe, envio=None):
        return {'payment_date': date(2026, 12, dia), 'order_line_number': linea, 'amount': importe,
                'shipment_number': envio, 'fulfillment_lineid': '1'}

    @staticmethod
    def escrita(dia, linea, importe, status='ODOO_PAID'):
        return {'id': 1, 'payment_id': f'2026-12-{dia:02d}:{linea}', 'amount': importe, 'status': status}

    def estados(self, ventas, ordenes, desde=2, corte=None):
        filas = miner.clasificar(ventas, ordenes, date(2026, 12, desde), corte and date(2026, 12, corte))
        return [(str(f['fecha'])[-2:], f['importe'], f['estado']) for f in filas]

    def test_piezas_se_suman(self):
        self.assertEqual(self.estados([self.venta(2, '600-1', 1599.0)] * 4, {'600-1': 6396.0}),
                         [('02', 6396.0, 'PENDING')])

    def test_varias_liberaciones(self):
        self.assertEqual(self.estados([self.venta(2, '600-1', 500), self.venta(9, '600-1', 500)], {'600-1': 1000}),
                         [('02', 500, 'PENDING'), ('09', 500, 'PENDING')])

    def test_pago_repetido(self):
        self.assertEqual(self.estados([self.venta(2, '600-1', 500), self.venta(9, '600-1', 500)], {'600-1': 500}),
                         [('02', 500, 'PENDING'), ('09', 500, 'EXCEDE_ORDEN')])

    def test_repetido_de_un_corte_anterior_al_arranque(self):
        self.assertEqual(self.estados([self.venta(2, '600-1', 500), self.venta(9, '600-1', 500)], {'600-1': 500},
                                      desde=9), [('09', 500, 'EXCEDE_ORDEN')])

    def test_reverso_con_sublinea(self):
        self.assertEqual(self.estados([self.venta(2, '600-1', 500), self.venta(9, '600-1-1', -500)], {'600-1': 500}),
                         [('02', 500, 'CON_REVERSO')])

    def test_linea_desconocida_y_solo_un_corte(self):
        ventas = [self.venta(2, '600-1', 500), self.venta(9, '700-1', 500)]
        self.assertEqual(self.estados(ventas, {}, corte=9), [('09', 500, 'SIN_ORDEN')])

    def test_no_reabre_lo_aplicado(self):
        fila = {'importe': 500.0, 'estado': 'CON_REVERSO'}
        for status, esperado in (('ODOO_PAID', 'posterior'), ('PENDING', 'actualizar'), ('NO_CUADRA', 'actualizar'),
                                 ('PROCESSING', 'posterior'), ('COBRO_INCIERTO', 'posterior'),
                                 ('COBRO_REVISAR', 'posterior'), ('RETIRADO', 'actualizar')):
            self.assertEqual(miner.decidir_cambio({'status': status, 'amount': 500.0}, fila), esperado, status)
        fila['estado'] = 'PENDING'
        self.assertEqual(miner.decidir_cambio({'status': 'ODOO_PAID', 'amount': 500.0}, fila), 'nada')
        self.assertEqual(miner.decidir_cambio({'status': 'ESPERA_FACTURA', 'amount': 500.0}, fila), 'nada')

    def test_fecha_de_arranque(self):
        import _wm_cobros_common as comun
        for valor, entorno, vale in (('', 'prod', False), ('DEFINIR', 'prod', False), ('2026-01-06', 'prod', False),
                                     ('2026-12-15', 'prod', False), ('2026-12-16', 'prod', True),
                                     ('2027-01-06', 'prod', True), ('2026-12-02', 'staging', True)):
            with self.subTest(valor=valor, entorno=entorno), mock.patch.object(comun, 'COBROS_DESDE', valor), \
                    mock.patch.object(comun, 'ENTORNO', entorno):
                if vale:
                    self.assertEqual(str(comun.primer_corte()), valor)
                else:
                    self.assertRaises(Exception, comun.primer_corte)

    # --- revision del PR 111: el reporte cambia ---
    def test_r1_aplicado_que_desaparece_detiene_lo_nuevo_de_la_linea(self):
        escrita, ventas = self.escrita(16, '600-1', 400.0), [self.venta(17, '600-1', 400.0), self.venta(17, '700-1', 5)]
        publicadas = {'2026-12-17:600-1', '2026-12-17:700-1'}
        retirar, escritas = miner.cobros_perdidos({escrita['payment_id']: escrita}, publicadas, date(2026, 12, 16))
        self.assertEqual((retirar, escritas), ([], [escrita]))
        filas = miner.clasificar(ventas, {'600-1': 800.0, '700-1': 5}, date(2026, 12, 16), None, escritas)
        self.assertEqual([f['estado'] for f in filas], ['CORTE_CAMBIO', 'PENDING'])

    def test_r1_no_aplicado_que_desaparece_se_retira(self):
        filas = {f"{d}{e}": self.escrita(d, '600-1', 1, e) for d, e in
                 ((16, 'PENDING'), (17, 'ESPERA_FACTURA'), (18, 'RETIRADO'), (19, 'COBRO_INCIERTO'), (9, 'PENDING'))}
        existentes = {f['payment_id']: f for f in filas.values()}
        retirar, escritas = miner.cobros_perdidos(existentes, {'2026-12-23:600-1'}, date(2026, 12, 16))
        self.assertEqual([f['status'] for f in retirar], ['PENDING', 'ESPERA_FACTURA'])
        self.assertEqual([f['status'] for f in escritas], ['COBRO_INCIERTO'])

    def test_r1_misma_pieza_en_dos_cortes_aunque_no_exceda_la_orden(self):
        ventas = [self.venta(16, '600-1', 500, 'E1'), self.venta(23, '600-1', 500, 'E1')]
        self.assertEqual(self.estados(ventas, {'600-1': 1000}, desde=16),
                         [('16', 500, 'PENDING'), ('23', 500, 'EXCEDE_ORDEN')])
        ventas[1]['shipment_number'] = 'E2'
        self.assertEqual(self.estados(ventas, {'600-1': 1000}, desde=16)[1][2], 'PENDING')

    def test_r2_corte_sospechoso(self):
        bien = {'minutos': 600, 'mayor_bloque': 1, 'n_ventas': 542, 'n_comisiones': 542}
        self.assertIsNone(miner.revisar_corte(bien, 0))
        self.assertIsNone(miner.revisar_corte(dict(bien, n_comisiones=541), 0))
        for cambio in ({'minutos': 5}, {'mayor_bloque': 500}, {'n_ventas': 300}):
            self.assertIsNotNone(miner.revisar_corte(dict(bien, **cambio), 0), cambio)
        self.assertIsNotNone(miner.revisar_corte(bien, 1))
        self.assertEqual(miner.piezas_repetidas([self.venta(16, '600-1', 500, 'E1')] * 2),
                         {('600-1', date(2026, 12, 16)): [date(2026, 12, 16), 500.0]})

    def correr_miner(self, ventas, existentes, **corte):
        """miner.run() completo con una base simulada: (filas guardadas, retiradas, avisos)."""
        c = dict({'payment_date': date(2026, 12, 16), 'ventas': 0, 'reversos': 0, 'retenciones': 0, 'cargos': 0,
                  'neto': 1000.0, 'filas_faltantes': 4, 'mayor_bloque': 1, 'n_ventas': 9, 'n_comisiones': 9,
                  'minutos': 600}, **corte)
        db, visto, avisos = mock.MagicMock(), {}, []
        db.cursor().fetchall.side_effect = [ventas, [c]]
        guardar = lambda db, filas, ex, retirar: visto.update(filas=filas, retirar=retirar) or dict.fromkeys(
            ('nuevas', 'actualizadas', 'sin_cambio', 'retiradas', 'posterior'), 0) | {'avisos': visto.get('avisos', [])}
        with mock.patch.multiple(miner, get_db_connection=lambda: db, guardar=guardar, DRY_RUN=False,
                                 leer_ordenes=lambda c, l: {x: 9999 for x in l}, notify_slack=avisos.append,
                                 leer_existentes=lambda c: {f['payment_id']: f for f in existentes}):
            miner.run()
        return visto['filas'], visto['retirar'], avisos

    def test_r2_corte_sospechoso_no_se_toca_y_avisa(self):
        ventas = [self.venta(16, '600-1', 500, 'E1')]
        pendiente = self.escrita(16, '600-9', 5.0, 'PENDING')
        filas, retirar, avisos = self.correr_miner(ventas, [pendiente], mayor_bloque=500)
        self.assertEqual((filas, retirar), ([], []))
        self.assertIn('SIN TOMAR', avisos[0])
        filas, retirar, avisos = self.correr_miner(ventas, [pendiente])
        self.assertEqual((len(filas), retirar, avisos), (1, [pendiente], []))

    def test_r2_aplicado_que_desaparece_o_cambia_va_a_slack(self):
        _, _, avisos = self.correr_miner([self.venta(16, '600-1', 500, 'E1')], [self.escrita(16, '600-9', 5.0)])
        self.assertIn('ya no esta en el reporte', avisos[0])
        self.assertEqual(miner.decidir_cambio({'status': 'ODOO_PAID', 'amount': 1000},
                                              {'importe': 2000, 'estado': 'PENDING'}), 'avisar')

    # --- segunda revision del PR 111 ---
    def test_s1_deposito_que_cuadra_acepta_el_corte(self):
        ventas = [self.venta(16, '600-1', 500, 'E1'), self.venta(16, '700-1', 9, 'E2'), self.venta(16, '700-1', 9, 'E2')]
        malo = {'n_ventas': 1700, 'n_comisiones': 1672, 'mayor_bloque': 40}
        self.assertEqual(self.correr_miner(ventas, [], **malo)[0], [])
        with mock.patch.object(miner, 'COBROS_CORTE', '2026-12-16'), mock.patch.object(miner, 'DEPOSITO', '1,000.00'):
            filas, _, avisos = self.correr_miner(ventas, [], **malo)
            self.assertEqual([f['estado'] for f in filas], ['PENDING', 'EXCEDE_ORDEN'])   # la repetida, aparte
            self.assertEqual(avisos, [])
            self.assertEqual(self.correr_miner(ventas, [], minutos=5)[0], [])      # recien cargado, se espera

    def test_s1_corte_aceptado_sigue_aceptado_mientras_no_cambie(self):
        ventas = [self.venta(16, '600-1', 500, 'E1'), self.venta(16, '700-1', 9, 'E2')]
        malo = {'n_ventas': 1700, 'n_comisiones': 1672}
        tabla = [self.escrita(16, '600-1', 500.0), self.escrita(16, '700-1', 9.0, 'PENDING')]
        filas, _, avisos = self.correr_miner(ventas, tabla, **malo)
        self.assertEqual((len(filas), avisos), (2, []))
        for cambio in (ventas[:1], ventas + [self.venta(16, '800-1', 9, 'E3')]):     # falta o sobra una linea
            filas, retirar, avisos = self.correr_miner(cambio, tabla, **malo)
            self.assertEqual((filas, retirar), ([], []))
            self.assertIn('SIN TOMAR', avisos[0])

    def test_s4_la_nota_dice_lo_legitimo_retenido(self):
        ventas = [self.venta(16, '600-1', 500, 'E1'), self.venta(23, '600-1', 500, 'E1'),
                  self.venta(23, '600-1', 700, 'E2')]
        nota = miner.clasificar(ventas, {'600-1': 9999}, date(2026, 12, 16))[1]['nota']
        self.assertIn('repetido por 500.00', nota)
        self.assertIn('Otros 700.00', nota)
        self.assertNotIn('Otros', miner.clasificar(ventas[:2], {'600-1': 9999}, date(2026, 12, 16))[1]['nota'])

    def test_s7_formatos_del_deposito(self):
        for texto in ('747431.76', '747,431.76', '$747,431.76', ' 747431.76 '):
            self.assertEqual(miner.leer_deposito(texto), 747431.76)
        with self.assertRaisesRegex(Exception, 'no es un importe'):
            miner.leer_deposito('pendiente')

    def test_r2_neto_contra_deposito(self):
        ventas = [self.venta(16, '600-1', 500, 'E1')]
        with mock.patch.object(miner, 'COBROS_CORTE', '2026-12-16'):
            for deposito, vale in (('1000.40', True), ('1002', False)):
                with mock.patch.object(miner, 'DEPOSITO', deposito):
                    if vale:
                        self.correr_miner(ventas, [])
                    else:
                        self.assertRaises(Exception, self.correr_miner, ventas, [])


if __name__ == '__main__':
    unittest.main()
