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
import json
import os
import unittest
import xmlrpc.client
from collections import Counter
from datetime import date
from unittest import mock

os.environ['WM_ENTORNO'] = 'staging'
os.environ['WM_COBROS_DESDE'] = '2026-12-01'
os.environ['WM_COBROS_DRY_RUN'] = '0'
os.environ.pop('WM_COBROS_CORTE', None)

miner = importlib.import_module('08_miner_wm_payments')
loader = importlib.import_module('09_loader_wm_payments')
from _wm_common import OdooWriteUncertain          # noqa: E402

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
            prefijo = args[0][0][2].rstrip('%')
            return [dict(p) for p in self.pagos.values()
                    if p['memo'].startswith(prefijo) and p['state'] not in loader.PAGO_CANCELADO]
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


def publico_general(*lineas, status='WB_INVOICED'):
    return {'mkp_order_id': PEDIDO, 'status': status, 'odoo_so_name': SO, 'cfdi_uuid': None, 'xml_data': None,
            'raw': {'lineas': [{'iderp': l, 'price_amount': p} for l, p in lineas]}}


class PruebasLoader(unittest.TestCase):

    def setUp(self):
        self.odoo, self.facturacion, self.cola = OdooFalso(), [], []
        self.ganar = True
        for nombre, falso in {
                'validar_entorno': lambda: None, 'get_db_connection': mock.Mock,
                'OdooModelProxy': lambda: self.odoo, 'notify_slack': lambda t: None,
                'leer_cola': lambda db: self.cola, 'tomar': lambda db, f: self.ganar,
                'leer_facturacion': lambda db, p: self.facturacion,
                'cerrar': lambda db, f, e, n: f.update(status=e, nota=n)}.items():
            p = mock.patch.object(loader, nombre, falso)
            p.start()
            self.addCleanup(p.stop)

    def cobrar(self, importe=None, linea=LINEA, seco=False):
        """Agrega una fila (si trae importe) y corre 09 completo."""
        if importe is not None:
            self.cola = [{'id': 1, 'mkp_order_id': PEDIDO, 'payment_id': f'{CORTE}:{linea}',
                          'amount': importe, 'date_released': CORTE, 'status': 'PENDING'}]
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
                with mock.patch.object(loader, 'libero_todo', lambda *a: True):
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
        with mock.patch.object(loader, 'pagos_con_memo', side_effect=ConnectionError('red')):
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
    def venta(dia, linea, importe):
        return {'payment_date': date(2026, 12, dia), 'order_line_number': linea, 'amount': importe}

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
        for status, esperado in (('ODOO_PAID', 'avisar'), ('PENDING', 'actualizar'), ('NO_CUADRA', 'actualizar'),
                                 ('PROCESSING', 'nada'), ('COBRO_INCIERTO', 'nada'), ('COBRO_REVISAR', 'nada')):
            self.assertEqual(miner.decidir_cambio({'status': status, 'amount': 500.0}, fila), esperado, status)
        fila['estado'] = 'PENDING'
        self.assertEqual(miner.decidir_cambio({'status': 'ODOO_PAID', 'amount': 500.0}, fila), 'nada')
        self.assertEqual(miner.decidir_cambio({'status': 'ESPERA_FACTURA', 'amount': 500.0}, fila), 'nada')

    def test_sin_fecha_de_arranque_aborta(self):
        import _wm_cobros_common as comun
        with mock.patch.object(comun, 'COBROS_DESDE', ''), self.assertRaises(Exception):
            comun.primer_corte()


if __name__ == '__main__':
    unittest.main()
