"""
test_nc_wm.py
-------------
Pruebas de las reglas de 02, 03, 04 y 05 que no necesitan Odoo ni MySQL (Odoo
simulado). Desde esta carpeta:  python -m unittest test_nc_wm
"""

import os
import unittest
from datetime import date, datetime
from importlib import import_module

os.environ['WM_ENTORNO'] = 'staging'
os.environ['WM_NC_DRY_RUN'] = '1'

m02 = import_module('02_clasificador_wm_refunds')
m03 = import_module('03_loader_wm_credit_notes')
m04 = import_module('04_conciliacion_wm_nc')
m05 = import_module('05_retornos_wm')

HOY = date(2027, 1, 10)


def odoo_falso(respuestas):
    """execute_kw que responde por (modelo, metodo)."""
    class Odoo:
        def execute_kw(self, modelo, metodo, args, kw=None):
            r = respuestas[(modelo, metodo)]
            return r(args) if callable(r) else r
    return Odoo()


class Clasificar(unittest.TestCase):
    def tipo(self, efectiva, retorno):
        so = {'id_odoo': 1, 'name': 'SO1', 'state': 'cancel', 'compra': None, 'effective_date': efectiva}
        r = {'mkp_order_id': 'P', 'compra': None, 'devolucion': 'R1', 'source_event': 'WM_RETURN'}
        c = m02.clasificar(r, {'P': [so]}, {1} if retorno else set())
        return c['status'], c['tipo']

    def test_por_fecha_efectiva(self):
        self.assertEqual(self.tipo('2026-12-01', True), ('CLASSIFIED', 'B'))
        self.assertEqual(self.tipo('2026-12-01', False), ('CLASSIFIED', 'B'))
        self.assertEqual(self.tipo(None, False), ('CLASSIFIED', 'A'))
        self.assertEqual(self.tipo(None, True), ('ON_HOLD', 'A'))


class TipoYLigaEnOdoo(unittest.TestCase):
    def tipo(self, efectiva, retornos):
        return m03.tipo_en_odoo(odoo_falso({('sale.order', 'read'): [{'effective_date': efectiva}],
                                            ('stock.picking', 'search_count'): retornos}), {'id': 1})

    def test_tipo(self):
        self.assertEqual(self.tipo('2026-12-01 10:00:00', 1), 'B')
        self.assertEqual(self.tipo(False, 0), 'A')
        with self.assertRaises(m03.NoEmitir) as e:
            self.tipo(False, 1)
        self.assertTrue(e.exception.causa.startswith('RETORNO_SIN_SALIDA'))

    def test_liga(self):
        so = {'id': 1, 'name': 'SO1'}
        lineas = [{'id': 7, 'product_id': [1, '[AAA] a']}, {'id': 8, 'product_id': [2, '[BBB] b']}]
        odoo = odoo_falso({('sale.order.line', 'search'): [5], ('sale.order.line', 'search_read'): lineas})
        self.assertEqual(m03.linea_de_venta(odoo, so, {'sale_line_ids': [4, 5]}, 'AAA'), 5)
        self.assertEqual(m03.linea_de_venta(odoo, so, {'sale_line_ids': []}, 'BBB'), 8)
        with self.assertRaises(m03.NoEmitir):
            m03.linea_de_venta(odoo, so, {'sale_line_ids': []}, 'CCC')


class Conciliar(unittest.TestCase):
    def tearDown(self):
        m04.REVERSO_DESDE = None

    def decidir(self, pagada, descuento, debe, desde='2026-12-16', nc=100.0, evento='WM_RETURN',
                completada=datetime(2027, 1, 5)):
        m04.REVERSO_DESDE = date.fromisoformat(desde) if desde else None
        r = {'fecha': completada, 'source_event': evento, 'refund_amount': 100.0}
        accion, causa = m04.decidir(r, {'venta_pagada': pagada, 'egreso_fecha': descuento}, debe, nc, HOY)
        return accion if accion != 'ESPERA' else causa.split(':')[0]

    def test_apagado_nunca_reversa(self):
        for pagada, descuento, debe in (('2026-12-16', '2026-12-23', 0), (None, None, 0), (None, '2026-12-23', 100)):
            self.assertEqual(self.decidir(pagada, descuento, debe, desde=None), 'COBRO_POR_REVERSAR')

    def test_reverso(self):
        self.assertEqual(self.decidir('2026-12-16', '2026-12-23', 0), 'REVERSO')
        self.assertEqual(self.decidir('2026-12-16', '2026-12-23', 100), 'COBRO_SIN_REGISTRAR')
        self.assertEqual(self.decidir('2026-12-09', '2026-12-23', 100), 'REVERSO')       # pagada antes del corte
        self.assertEqual(self.decidir('2026-12-16', None, 0), 'ESPERA_DESCUENTO')
        self.assertEqual(self.decidir('2026-12-16', '2026-12-23', 0, nc=99.9), 'REVERSO')
        self.assertEqual(self.decidir('2026-12-16', '2026-12-23', 0, nc=90.0), 'DIFERENCIA_REVERSO')

    def test_contra_la_factura(self):
        self.assertEqual(self.decidir('2026-12-02', '2026-12-09', 100), 'FACTURA')       # todo antes del corte
        self.assertEqual(self.decidir('2026-12-02', '2026-12-09', 50), 'SALDO_INSUFICIENTE')
        self.assertEqual(self.decidir('2026-12-16', '2026-12-09', 100), 'CORTES_CRUZADOS')
        self.assertEqual(self.decidir(None, None, 100), 'VENTA_POR_PAGAR')
        self.assertEqual(self.decidir(None, None, 100, completada=datetime(2026, 10, 1)), 'FACTURA')
        self.assertEqual(self.decidir(None, None, 100, evento='ORDER_CANCELLED'), 'FACTURA')

    def test_no_repite_un_reverso(self):
        odoo = odoo_falso({('account.payment', 'search_count'): 1})      # cualquier escritura daria KeyError
        causa = m04.reversar(odoo, {'mkp_order_id': 'P', 'refund_amount': 100.0},
                             {'name': 'RDEV/1', 'invoice_date': '2027-01-05'}, 100.0, date(2026, 12, 23), {'diario': 1})
        self.assertTrue(causa.startswith('REVERSO_SIN_CONFIRMAR'))


class Retornos(unittest.TestCase):
    def test_despacho_sin_facturar(self):
        filas = [{'so': 'SO1', 'pedido': 'P', 'importe': 10, 'fecha': datetime(2026, 12, 1)},
                 {'so': 'SO2', 'pedido': 'Q', 'importe': 10, 'fecha': datetime(2026, 12, 20)}]
        p = m05.despachos_sin_facturar(filas, datetime(2026, 12, 24))
        self.assertEqual([(x['so'], x['causa'], x['dias']) for x in p], [('SO1', 'DESPACHO_SIN_FACTURAR', 23)])


if __name__ == '__main__':
    unittest.main()
