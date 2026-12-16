"""
Pruebas locales (sin red, sin Odoo) de _shared/contrato_guia.py.

Correr desde la raíz del repo:  python test/shipping_labels/_shared/test_contrato_guia.py -v
"""
import os
import sys
import unittest

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..')
LABELS = os.path.join(REPO, 'processes', 'wonderbrands', 'shipping_labels')
sys.path.insert(0, os.path.join(LABELS, '_shared'))

import contrato_guia as cg  # noqa: E402


class FakeModels:
    """execute_kw simulado: fields_get y write."""
    def __init__(self, campos=None, falla_fields_get=False, falla_write=False):
        self.campos = campos or {}
        self.falla_fields_get = falla_fields_get
        self.falla_write = falla_write
        self.calls = []

    def execute_kw(self, db, uid, pwd, model, method, args, kwargs=None):
        self.calls.append(method)
        if method == 'fields_get':
            if self.falla_fields_get:
                raise RuntimeError('boom')
            return {k: {'type': v} for k, v in self.campos.items() if k in args[0]}
        if method == 'write':
            if self.falla_write:
                raise RuntimeError('Invalid field')
            return True


class TestResolve(unittest.TestCase):
    def test_codigos(self):
        casos = {'ESHIP_G/G': 'eShip', 'ESHIP_5/V': 'eShip',
                 'FEDEX_DIRECTO_STD': 'Fedex directo', 'DHL_5': 'DHL directo',
                 'PAQUETEEXPRESS_ST': 'Paquetexpress', 'eship_x': 'eShip'}
        for code, esperado in casos.items():
            self.assertEqual(cg.resolve_contrato_guia(code), esperado, code)

    def test_respaldo_por_nombre(self):
        self.assertEqual(cg.resolve_contrato_guia('', 'DHL - Express'), 'DHL directo')

    def test_vacio_o_desconocido(self):
        self.assertEqual(cg.resolve_contrato_guia(None), 'N/D')
        self.assertEqual(cg.resolve_contrato_guia('XYZ_1', 'Otra'), 'N/D')

    def test_contrato_de_labels(self):
        self.assertEqual(cg.contrato_de_labels([{'service_code': 'ESHIP_G/G'}]), 'eShip')
        self.assertEqual(cg.contrato_de_labels([]), 'N/D')
        self.assertEqual(cg.contrato_de_labels([{'service_level': 'DHL - X'}]), 'DHL directo')

    def test_sufijo(self):
        self.assertEqual(cg.sufijo_chatter('eShip'), ' // Contrato de guía: eShip')


class TestCampo(unittest.TestCase):
    def setUp(self):
        cg._cache_campo.clear()
        cg.CAMPO_ODOO = 'x_contrato_guia'
        cg.MODO = 'auto'

    def test_sin_nombre_no_llama_a_odoo(self):
        cg.CAMPO_ODOO = ''
        m = FakeModels()
        self.assertFalse(cg.escribir_contrato(m, 'db', 1, 'p', 7, 'eShip'))
        self.assertEqual(m.calls, [])

    def test_campo_existe(self):
        m = FakeModels({'x_contrato_guia': 'char'})
        self.assertTrue(cg.escribir_contrato(m, 'db', 1, 'p', 7, 'eShip'))
        self.assertTrue(cg.escribir_contrato(m, 'db', 1, 'p', 8, 'DHL directo'))
        self.assertEqual(m.calls.count('fields_get'), 1)  # una sola lectura por corrida

    def test_campo_no_existe(self):
        m = FakeModels({})
        self.assertFalse(cg.escribir_contrato(m, 'db', 1, 'p', 7, 'eShip'))
        self.assertNotIn('write', m.calls)

    def test_tipo_incorrecto(self):
        m = FakeModels({'x_contrato_guia': 'many2one'})
        self.assertFalse(cg.escribir_contrato(m, 'db', 1, 'p', 7, 'eShip'))

    def test_fields_get_falla(self):
        m = FakeModels(falla_fields_get=True)
        self.assertFalse(cg.escribir_contrato(m, 'db', 1, 'p', 7, 'eShip'))

    def test_write_falla_degrada_y_no_insiste(self):
        m = FakeModels({'x_contrato_guia': 'char'}, falla_write=True)
        self.assertFalse(cg.escribir_contrato(m, 'db', 1, 'p', 7, 'eShip'))
        self.assertFalse(cg.escribir_contrato(m, 'db', 1, 'p', 8, 'eShip'))
        self.assertEqual(m.calls.count('write'), 1)  # sin reintentos

    def test_modo_chatter(self):
        cg.MODO = 'chatter'
        m = FakeModels({'x_contrato_guia': 'char'})
        self.assertFalse(cg.escribir_contrato(m, 'db', 1, 'p', 7, 'eShip'))
        self.assertEqual(m.calls, [])


if __name__ == '__main__':
    unittest.main()
