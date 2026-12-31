"""
test_nc_wm.py
-------------
Pruebas de 01 a 05 que no necesitan Odoo ni MySQL (los dos simulados). Desde esta
carpeta:  python -m unittest test_nc_wm
"""

import logging
import os
import unittest
import xmlrpc.client
from datetime import date, datetime
from importlib import import_module
from unittest.mock import patch

os.environ['WM_ENTORNO'] = 'staging'
os.environ['WM_NC_DRY_RUN'] = '1'

m01 = import_module('01_miner_wm_refunds')
m02 = import_module('02_clasificador_wm_refunds')
m03 = import_module('03_loader_wm_credit_notes')
m04 = import_module('04_conciliacion_wm_nc')
m05 = import_module('05_retornos_wm')

HOY = date(2027, 1, 10)
logging.disable(logging.CRITICAL)
Fault, Incierta = xmlrpc.client.Fault, m03.OdooWriteUncertain


def odoo_falso(respuestas):
    """execute_kw que responde por (modelo, metodo)."""
    class Odoo:
        def execute_kw(self, modelo, metodo, args, kw=None):
            self.llamadas.append((modelo, metodo, args))
            r = respuestas[(modelo, metodo)]
            r = r(args) if callable(r) else r
            if isinstance(r, Exception):
                raise r
            return r

        def __init__(self):
            self.llamadas = []

        def hizo(self, metodo):
            return [a for _, m, a in self.llamadas if m == metodo]
    return Odoo()


def causa_de(prueba, f, *args):
    with prueba.assertRaises(m03.NoEmitir) as e:
        f(*args)
    return e.exception.status, e.exception.causa.split(':')[0]


class Clasificar(unittest.TestCase):
    def tipo(self, efectiva, retorno, previo=None):
        so = {'id_odoo': 1, 'name': 'SO1', 'state': 'cancel', 'compra': None, 'effective_date': efectiva}
        r = {'mkp_order_id': 'P', 'compra': None, 'devolucion': 'R1', 'source_event': 'WM_RETURN',
             'refund_type': previo}
        c = m02.clasificar(r, {'P': [so]}, {1} if retorno else set())
        return c['status'], c['tipo']

    def test_por_fecha_efectiva(self):
        self.assertEqual(self.tipo('2026-12-01', True), ('CLASSIFIED', 'B'))
        self.assertEqual(self.tipo('2026-12-01', False), ('CLASSIFIED', 'B'))
        self.assertEqual(self.tipo(None, False), ('CLASSIFIED', 'A'))
        self.assertEqual(self.tipo(None, True), ('ON_HOLD', 'A'))

    def test_una_bonificacion_se_conserva(self):
        self.assertEqual(self.tipo('2026-12-01', False, previo='C'), ('CLASSIFIED', 'C'))

    def test_una_bonificacion_retenida_sigue_siendo_c(self):
        r = {'mkp_order_id': 'P', 'compra': None, 'devolucion': 'R1', 'source_event': 'WM_RETURN', 'refund_type': 'C'}
        so = {'id_odoo': 1, 'name': 'SO1', 'state': 'sale', 'compra': None, 'effective_date': None}
        for sos, status in (({}, 'NO_SO'), ({'P': [so, dict(so, name='SO2')]}, 'ON_HOLD')):
            c = m02.clasificar(r, sos, set())
            self.assertEqual((c['status'], c['tipo']), (status, 'C'))
        with patch.object(m02, 'TIPO_C', {'R1'}):         # recien puesta en la lista
            self.assertEqual(m02.clasificar(dict(r, refund_type=None), {}, set())['tipo'], 'C')


class TipoYLigaEnOdoo(unittest.TestCase):
    def tipo(self, efectiva, retornos, por_hacer=()):
        return m03.tipo_en_odoo(odoo_falso({('sale.order', 'read'): [{'effective_date': efectiva}],
                                            ('stock.picking', 'search_count'): retornos,
                                            ('stock.picking', 'search_read'): list(por_hacer)}), {'id': 1})

    def test_tipo_a_con_salida_pendiente(self):
        """SO10439143: WLFL/OUT/11396 sin validar."""
        self.assertEqual(causa_de(self, self.tipo, False, 0, [{'name': 'WLFL/OUT/11396', 'state': 'confirmed'}]),
                         ('ON_HOLD', 'SALIDA_PENDIENTE'))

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
                completada=datetime(2027, 1, 5), descontado=100.0):
        m04.REVERSO_DESDE = date.fromisoformat(desde) if desde else None
        r = {'fecha': completada, 'source_event': evento, 'refund_amount': 100.0}
        accion, causa = m04.decidir(r, {'venta_pagada': pagada, 'egreso_fecha': descuento,
                                        'descontado': descontado if descuento else None}, debe, nc, HOY)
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
        # Manda lo que Walmart desconto, no el importe esperado de la devolucion.
        self.assertEqual(self.decidir('2026-12-16', '2026-12-23', 0, descontado=60.0), 'DIFERENCIA_REVERSO')

    def test_contra_la_factura(self):
        self.assertEqual(self.decidir('2026-12-02', '2026-12-09', 100), 'FACTURA')       # todo antes del corte
        self.assertEqual(self.decidir('2026-12-02', '2026-12-09', 50), 'SALDO_INSUFICIENTE')
        self.assertEqual(self.decidir('2026-12-16', '2026-12-09', 100), 'CORTES_CRUZADOS')
        self.assertEqual(self.decidir(None, None, 100), 'VENTA_POR_PAGAR')
        self.assertEqual(self.decidir(None, None, 100, completada=datetime(2026, 10, 1)), 'FACTURA')
        self.assertEqual(self.decidir(None, None, 100, evento='ORDER_CANCELLED'), 'FACTURA')

    NC = {'name': 'RDEV/1', 'invoice_date': '2027-01-05'}
    PAGOS = {'egreso_fecha': '2026-12-23', 'descontado': 100.0}

    def reversar(self, previos=(), bloqueo=False):
        self.odoo = odoo_falso({
            ('account.payment', 'search_read'): list(previos),
            ('res.company', 'search_read'): [{'fiscalyear_lock_date': '2026-03-31', 'tax_lock_date': False,
                                              'hard_lock_date': bloqueo}],
            ('account.payment.register', 'create'): 5,
            ('account.payment.register', 'action_create_payments'): Fault(1, 'cannot marshal None')})
        causa = m04.reversar(self.odoo, {'mkp_order_id': 'P', 'odoo_refund_id': 9, 'refund_amount': 999.0}, self.NC,
                             100.01, self.PAGOS, {'diario': 1, 'redondeo': 2})
        return causa and causa.split(':')[0]

    def test_reverso_por_lo_descontado(self):
        self.assertIsNone(self.reversar())
        vals = self.odoo.hizo('create')[0][0]
        self.assertEqual((vals['amount'], vals['payment_date'], vals['writeoff_account_id'], vals['communication']),
                         (100.0, '2027-01-05', 2, 'WMT 2026-12-23 / P / REV RDEV/1'))

    def test_no_repite_un_reverso_de_otro_corte(self):
        self.assertEqual(self.reversar([{'memo': 'WMT 2026-12-16 / P / REV RDEV/1'}]), 'REVERSO_SIN_CONFIRMAR')
        self.assertEqual(self.odoo.llamadas[0][2][0][0], ('memo', '=like', '%/ REV RDEV/1'))
        self.assertFalse(self.odoo.hizo('create'))

    def test_periodo_cerrado_no_reversa(self):
        self.assertEqual(self.reversar(bloqueo='2027-01-31'), 'PERIODO_CERRADO')
        self.assertFalse(self.odoo.hizo('create'))


class Pagos(unittest.TestCase):
    """01: el pago y el descuento de la LINEA devuelta."""
    def test_por_linea_y_por_pieza(self):
        def fila(sku, linea, importe, dev='R1'):
            return {'orden': 'P', 'devolucion': dev, 'linea': linea, 'importe': importe, 'fecha': datetime(2026, 12, 9),
                    'raw': {'sku': sku, 'orden_compra': 'OC', 'linea_venta': 'P-1-1'}}
        filas = [fila('AAA', '1', 50.0), fila('AAA', '2', 50.0), fila('BBB', '1', 80.0, 'R2')]
        pagos = [dict(order_line_number=l, return_number=r, income_outcome=t, amount=a, payment_date=f) for l, r, t, a, f in (
            ('P-3', None, 'Ingreso', 100, date(2026, 12, 2)), ('P-3', 'R1', 'Egreso', -40, date(2026, 12, 9)),
            ('P-3', 'R1', 'Egreso', -50, date(2026, 12, 9)))]
        lineas = [{'customer_order_id': 'P', 'purchase_order_id': 'OC', 'sku': s, 'so_prime_line_sub_line_no': n}
                  for s, n in (('AAA', 'P-3-1'), ('BBB', 'P-4'))]
        with patch.object(m01, 'leer', return_value=pagos), patch.object(m01, 'leer_en_lotes', return_value=lineas):
            self.assertEqual(m01.leer_pagos(None, filas), {'R1'})
        de = [f['raw']['pagos'] for f in filas]
        self.assertEqual([(p['venta_pagada'], p['descontado']) for p in de],
                         [(date(2026, 12, 2), 45.0), (date(2026, 12, 2), 45.0), (None, None)])


class PiezasYDuplicadas(unittest.TestCase):
    FACTURA = {'id': 1, 'l10n_mx_edi_cfdi_uuid': 'U1'}

    SUYAS = [{'product_id': [3, 'x'], 'sale_line_ids': [7], 'quantity': 2.0, 'price_total': 200.0}]

    def piezas(self, reversed_entry, origen, producto=3, ventas=(7,), importe=100.0):
        nc = {'id': 9, 'ref': 'AUTONC:P:R1:1', 'reversed_entry_id': reversed_entry, 'l10n_mx_edi_cfdi_origin': origen}
        odoo = odoo_falso({('account.move.line', 'search_read'): [{
            'product_id': [producto, 'x'], 'quantity': 1.0, 'price_total': importe, 'sale_line_ids': list(ventas)}]})
        return m03.piezas_acreditadas(odoo, [nc], self.FACTURA, self.SUYAS, 99)

    def test_una_bonificacion_cuenta_como_pieza(self):
        self.assertEqual(self.piezas([1, 'F'], '', producto=99), 1)
        self.assertEqual(self.piezas([1, 'F'], '', producto=99, importe=200.01), 2)
        self.assertEqual(self.piezas([1, 'F'], '', producto=99, ventas=()), 1)      # a medias, sin liga
        self.assertEqual(self.piezas([1, 'F'], '', producto=99, ventas=(8,)), 0)    # de otro producto
        self.assertEqual(self.piezas([2, 'G'], '', producto=99), 0)                 # de otra factura

    def test_nc_a_medias_cuenta(self):
        self.assertEqual(self.piezas([1, 'F'], ''), 1)
        self.assertEqual(self.piezas(False, '01|u1'), 1)
        self.assertEqual(self.piezas(False, False), 1)
        self.assertEqual(self.piezas(False, '01|U2'), 0)
        self.assertEqual(self.piezas([2, 'G'], '01|U1'), 0)

    def test_dos_nc_con_la_misma_ref_detienen(self):
        odoo = odoo_falso({('account.move', 'search_read'): [{'id': 1, 'name': 'A'}, {'id': 2, 'name': 'B'}]})
        self.assertEqual(causa_de(self, m03.buscar_nc, odoo, 'X'), ('NC_POR_COMPLETAR', 'NC_DUPLICADA'))


class Vigencia(unittest.TestCase):
    def revisar(self, estado='sent', sat='valid', doble=False, state='posted'):
        odoo = odoo_falso({('account.move', 'read'): [{
            'name': 'INV/1', 'state': state, 'l10n_mx_edi_cfdi_uuid': 'U', 'l10n_mx_edi_cfdi_state': estado,
            'l10n_mx_edi_cfdi_sat_state': sat}]})
        with patch.object(m03, 'leer', return_value=[{'1': 1}] if doble else []):
            return m03.revisar_vigencia(odoo, None, 'P', 1)

    def test_vigencia(self):
        self.assertIsNone(self.revisar())
        self.assertIsNone(self.revisar(False, False))        # FI importada: sin estado en Odoo
        for caso in ({'estado': 'cancel_requested'}, {'estado': 'cancel'}, {'sat': 'cancelled'}):
            self.assertEqual(causa_de(self, lambda: self.revisar(**caso)), ('ON_HOLD', 'FACTURA_EN_CANCELACION'))
        self.assertEqual(causa_de(self, lambda: self.revisar(doble=True)), ('ON_HOLD', 'DOBLE_CFDI'))
        self.assertEqual(causa_de(self, lambda: self.revisar(state='cancel')), ('NO_INVOICE', 'SIN_FACTURA'))


class Publicar(unittest.TestCase):
    def publicar(self, post, estado):
        self.odoo = odoo_falso({
            ('account.move', 'create'): 9, ('account.move.line', 'search'): [1], ('account.move', 'write'): True,
            ('account.move', 'read'): [{'amount_total': 100.0, 'state': estado}],
            ('account.move', 'action_post'): post, ('account.move', 'unlink'): True})
        return m03.crear_y_publicar(self.odoo, {'ref': 'X'}, {}, 100.0, 1, [])

    def test_rechazo_con_la_nc_publicada(self):
        self.assertEqual(self.publicar(Fault(1, 'ya esta publicada'), 'posted'), 9)
        self.assertFalse(self.odoo.hizo('unlink'))

    def test_rechazo_en_borrador_lo_borra(self):
        self.assertEqual(causa_de(self, self.publicar, Fault(1, 'no'), 'draft'), ('ERROR', 'POST_RECHAZADO'))
        self.assertEqual(self.odoo.hizo('unlink'), [[[9]]])

    def test_create_incierto_se_busca_despues(self):
        odoo = odoo_falso({('account.move', 'create'): Incierta('red'), ('account.move', 'search_read'): []})
        self.assertEqual(causa_de(self, m03.crear_y_publicar, odoo, {'ref': 'X'}, {}, 1.0, 1, []),
                         ('NC_POR_COMPLETAR', 'CREATE_INCIERTO'))


class Retomar(unittest.TestCase):
    FILA = {'id': 1, 'orden': 'P', 'ref': 'X', 'odoo_invoice_id': 5, 'raw': {'linea_so': 7}, 'odoo_refund_id': 9,
            'odoo_refund_name': 'RDEV/1'}

    def retomar(self, previas, **cambios):
        self.odoo = odoo_falso({
            ('account.move', 'search_read'): previas, ('account.move', 'unlink'): True, ('account.move', 'write'): True,
            ('account.move.line', 'search_read'): [{'id': 3}], ('account.move.line', 'write'): True,
            ('account.move', 'read'): lambda a: [{'id': a[0][0], 'name': 'N', 'state': 'posted',
                                                  'reversed_entry_id': False}]})
        with patch.object(m03, 'leer_filas', return_value=[dict(self.FILA, **cambios)]), \
                patch.object(m03, 'actualizar') as act:
            m03.retomar_incompletas(self.odoo, None)
        return act.call_args.args[2]

    def test_publicada_se_termina(self):
        nc = {'id': 9, 'name': 'RDEV/1', 'state': 'posted', 'reversed_entry_id': False}
        self.assertEqual(self.retomar([nc]), 'ODOO_NC_POSTED')
        self.assertEqual(self.odoo.hizo('write'), [[[3], {'sale_line_ids': [(4, 7)]}], [[9], {'reversed_entry_id': 5}]])

    def test_borrador_se_borra_y_sin_nc_se_reemite(self):
        self.assertEqual(self.retomar([{'id': 9, 'name': '/', 'state': 'draft', 'reversed_entry_id': False}]), 'CLASSIFIED')
        self.assertEqual(self.odoo.hizo('unlink'), [[[9]]])
        self.assertEqual(self.retomar([]), 'CLASSIFIED')

    def test_duplicada_o_sin_datos_sigue_pendiente(self):
        nc = {'id': 9, 'name': 'RDEV/1', 'state': 'posted', 'reversed_entry_id': False}
        self.assertEqual(self.retomar([nc, dict(nc, id=10)]), 'NC_POR_COMPLETAR')
        self.assertEqual(self.retomar([nc], raw={}), 'NC_POR_COMPLETAR')


class Retimbrar(unittest.TestCase):
    def retimbrar(self, timbres, filas=1, fecha=None, vigencia=None):
        nc = {'id': 9, 'state': 'posted', 'l10n_mx_edi_cfdi_uuid': False,
              'invoice_date': fecha or m03.ahora_cdmx().strftime('%Y-%m-%d')}
        odoo = odoo_falso({('account.move', 'read'): [nc]})
        with patch.object(m03, 'leer_filas', return_value=[dict(Retomar.FILA, id=i) for i in range(filas)]), \
                patch.object(m03, 'revisar_vigencia', side_effect=vigencia), \
                patch.object(m03, 'timbrar_si_falta', side_effect=timbres) as self.timbrar, \
                patch.object(m03, 'actualizar') as act:
            sigue = m03.retimbrar_pendientes(odoo, None)
        return sigue, [(c.args[3] or '').split(':')[0] for c in act.call_args_list]

    def test_un_error_no_frena_a_las_demas(self):
        self.assertEqual(self.retimbrar([Exception('x'), ('U', None)], 2), (True, ['TIMBRADO_FALLIDO', '']))

    def test_solo_la_red_cuenta_como_fallo_seguido(self):
        rechazo, red = (None, 'TIMBRADO_FALLIDO: CFDI40165'), (None, 'TIMBRADO_SIN_RESPUESTA: x')
        self.assertEqual(self.retimbrar([rechazo] * 5, 5), (True, ['TIMBRADO_FALLIDO'] * 5))
        self.assertEqual(self.retimbrar([red] * 5, 5), (False, ['TIMBRADO_SIN_RESPUESTA'] * 3))
        self.assertEqual(self.retimbrar([Incierta('x')] * 5, 5), (False, ['TIMBRADO_SIN_RESPUESTA'] * 3))
        self.assertTrue(self.retimbrar([red, red, rechazo, red, red], 5)[0])

    def test_que_es_un_rechazo_y_que_es_falta_de_servicio(self):
        for error, esperado in (("<Fault 2: 'CFDI40165 - connection'>", False), ("<Fault 2: 'Clave invalida'>", False),
                                ('el timbrado termino sin UUID', False), ("<Fault 2: 'Read timed out'>", True),
                                ('account.move.send.wizard.create: [WinError 10054]', True)):
            self.assertIs(m03.sin_servicio(error), esperado, error)

    def test_fuera_de_72_horas_o_con_la_factura_en_cancelacion_no_timbra(self):
        self.assertEqual(self.retimbrar([], fecha='2026-01-01')[1], ['TIMBRADO_VENCIDO'])
        self.assertEqual(self.retimbrar([], vigencia=m03.NoEmitir('ON_HOLD', 'DOBLE_CFDI: x'))[1], ['TIMBRADO_RETENIDO'])
        self.timbrar.assert_not_called()


class Corrida(unittest.TestCase):
    """run() de 03 con procesar() simulado."""
    def correr(self, resultados, tope=None, servicio=True):
        filas = [{'id': i, 'orden': f'P{i}', 'devolucion': 'R', 'linea': '1', 'source_event': 'WM_RETURN', 'motivo': '',
                  'fecha': datetime(2026, 12, 9), 'tipo': 'B', 'raw': {}, 'cantidad': 1, 'precio': 10.0, 'so': 'SO',
                  'ref': 'X'} for i in range(len(resultados))]

        def procesar(odoo, db, r, *_):
            x = resultados[r['id']]
            r['escribiendo'] = x[0]
            if isinstance(x[1], Exception):
                raise x[1]
            return 'ODOO_NC_POSTED', {}, {'id': 1, 'l10n_mx_edi_cfdi_uuid': False}
        finales = {}
        with patch.multiple(m03, DRY_RUN=False, DO_STAMPING=not servicio, MAX_NC=tope, notify_slack=lambda t: None,
                            retimbrar_pendientes=lambda *a: servicio, validar_entorno=lambda: None, get_db_connection=lambda: BD(),
                            OdooModelProxy=lambda: None, reset_stuck_processing=lambda db: None,
                            retomar_incompletas=lambda *a: None, cerrar_costos_a=lambda *a: None,
                            fetch_clasificadas=lambda db: filas, cargar_catalogos=lambda o: {'team': 1},
                            cargar_nc_sin_liga=lambda *a: [], claim=lambda *a: True, procesar=procesar,
                            avisar_sin_terminar=lambda db: None, avisar_retenidas=lambda db: None,
                            timbrar_si_falta=lambda *a: (None, None), REPORTE_DIR=os.environ.get('TEMP', '.'),
                            actualizar=lambda db, rid, status, *a, **k: finales.__setitem__(rid, status)):
            m03.run()
        return [finales[i] for i in sorted(finales)]

    def test_corte_de_red_segun_el_momento(self):
        self.assertEqual(self.correr([(True, Incierta('x')), (False, ConnectionError('x')), (False, ValueError('x'))]),
                         ['NC_POR_COMPLETAR', 'CLASSIFIED', 'ERROR'])

    def test_tres_fallos_seguidos_detienen(self):
        mal = (True, Incierta('x'))
        self.assertEqual(len(self.correr([mal] * 6)), 3)
        self.assertEqual(len(self.correr([mal, mal, (True, None), mal, mal, (True, None)])), 6)

    def test_sin_servicio_no_crea_ni_aborta(self):
        self.assertEqual(self.correr([(True, None)] * 2, servicio=False), [])       # y run() termina sin excepcion

    def test_el_tope_cuenta_lo_que_se_empezo_a_escribir(self):
        retenida = (False, m03.NoEmitir('ON_HOLD', 'X: x'))
        self.assertEqual(self.correr([(True, Incierta('x')), retenida, (True, None), (True, None)], tope=2),
                         ['NC_POR_COMPLETAR', 'ON_HOLD', 'ODOO_NC_POSTED'])


class BD:
    def close(self):
        pass


class CostoTipoA(unittest.TestCase):
    def test_solo_el_puente_de_su_venta_y_repetible(self):
        def lineas(args):
            campos = {c[0]: c[2] for c in args[0] if isinstance(c, tuple)}
            if 'cogs_origin_id' in campos:
                return [{'id': 30}] if campos['cogs_origin_id'] == [20] else []
            return [{'sale_line_ids': [7]}] if campos['display_type'] == 'product' else \
                [{'id': 11, 'account_id': [205, ''], 'product_id': [1, '']}] if self.abierta else []
        self.abierta = True
        odoo = odoo_falso({('account.move.line', 'search_read'): lineas, ('account.move.line', 'search'): [20],
                           ('account.move.line', 'reconcile'): True, ('account.move.line', 'read'): [{'reconciled': True}]})
        self.assertTrue(m03.conciliar_costo_a(odoo, 9, 5).startswith('CONCILIADO'))
        self.assertEqual(odoo.hizo('reconcile'), [[[11, 30]]])
        self.abierta = False
        m03.conciliar_costo_a(odoo, 9, 5)
        self.assertEqual(len(odoo.hizo('reconcile')), 1)


class Retornos(unittest.TestCase):
    def test_despacho_sin_facturar_lo_dice_odoo(self):
        filas = [{'so': f'SO{i}', 'pedido': f'P{i}', 'importe': 10, 'fecha': datetime(2026, 12, d)}
                 for i, d in ((1, 1), (2, 20), (3, 1), (4, 1), (5, 1))]
        odoo = odoo_falso({
            ('sale.order', 'search_read'): [{'id': i, 'name': f'SO{i}', 'invoice_ids': [50] if i == 3 else []}
                                            for i in (1, 3, 4, 5)],
            ('stock.picking', 'search_read'): [{'sale_id': [i, '']} for i in (1, 3, 4)],      # SO5 no regreso
            ('account.move', 'search_read'): [{'id': 50, 'invoice_origin': 'SO3, SO9', 'ref': False},
                                              {'id': 51, 'invoice_origin': 'SO4', 'ref': 'AUTOINV:SO4'}]})
        p = m05.despachos_sin_facturar(odoo, filas, datetime(2026, 12, 24))
        self.assertEqual([(x['so'], x['causa'], x['dias']) for x in p], [('SO1', 'DESPACHO_SIN_FACTURAR', 23)])

    def reclasificar(self, mias, contra, residuos):
        """Retorno ya conciliado con la salida: su AUTORET va contra la factura."""
        def buscar(args):
            return mias if ('reconciled', '=', False) in args[0] else []
        odoo = odoo_falso({('account.move.line', 'search'): buscar, ('account.move.line', 'reconcile'): True,
                           ('account.move.line', 'read'): residuos})
        linea = {'id': 1, 'reconciled': True, 'credit': 100.0, 'amount_residual': 0.0, 'date': '2026-12-01',
                 'product_id': [3, '']}
        so = {'name': 'SO1', 'partner_id': [1, ''], 'channel_order_reference': 'P'}
        with patch.object(m05, 'asiento', return_value=77) as self.asiento, \
                patch.object(m05, 'puente_de_factura', return_value=contra):
            self.resultado = m05.reclasificar(odoo, {'205': 205, '107': 107, '501': 501, 'diario': 1}, so, 'WH/DEV/1', [linea])
        return [c.args[1] for c in self.asiento.call_args_list], odoo.hizo('reconcile')

    def test_retoma_la_conciliacion_que_falto(self):
        cerrada = [{'amount_residual': 0.0, 'reconciled': True, 'debit': 100.0, 'credit': 0.0}] * 2
        self.assertEqual(self.reclasificar([8], [9], cerrada), (['AUTORET:WH/DEV/1'], [[[8, 9]]]))

    def test_retoma_los_centavos_que_faltaron(self):
        parcial = [{'amount_residual': -0.40, 'reconciled': False, 'debit': 0.0, 'credit': 100.40}]
        self.assertEqual(self.reclasificar([], [9], parcial)[0], ['AUTORET:WH/DEV/1', 'AUTORETAJ:WH/DEV/1'])

    def test_autoret_sin_contrapartida(self):
        abierta = [{'amount_residual': 100.0, 'reconciled': False, 'debit': 100.0, 'credit': 0.0}]
        self.assertEqual(self.reclasificar([8], [], abierta)[1], [])
        self.assertEqual(self.resultado[1], 100.0)

    def test_autoret_sin_contrapartida_sale_en_pendientes(self):
        fila = {'pedido': 'P', 'so': 'SO1', 'nc': 'RDEV/1', 'fecha': datetime(2026, 12, 1)}
        so = {'id': 1, 'name': 'SO1', 'partner_id': [1, ''], 'channel_order_reference': 'P'}
        odoo = odoo_falso({
            ('res.company', 'search_read'): [{'sale_lock_date': False}], ('account.journal', 'search'): [1],
            ('sale.order', 'search_read'): [so], ('account.move', 'search_read'): [],
            ('stock.picking', 'search_read'): [{'id': 4, 'name': 'WH/DEV/1', 'date_done': '2026-12-05'}],
            ('account.move.line', 'search_read'): [{'credit': 100.0, 'date': '2026-12-05'}]})
        with patch.multiple(m05, DRY_RUN=False, ORDER_IDS=[], validar_entorno=lambda: None, get_db_connection=lambda: BD(),
                            leer=lambda db, sql, p: [fila] if "'B'" in sql else [], OdooModelProxy=lambda: odoo,
                            despachos_sin_facturar=lambda *a: [], so_con_retorno=lambda o: {}, fecha_bloqueo=lambda o: '2026-03-31',
                            get_account_id=lambda *a: 1, por_reconciliar=lambda *a: set(),
                            reclasificar=lambda *a: ('x', 100.0), ligar_con_nc=lambda *a: 0.0,
                            escribir_pendientes=lambda p: self.__setattr__('pendientes', p)):
            m05.run()
        self.assertEqual([(p['causa'], p['retorno'], p['importe']) for p in self.pendientes],
                         [('AUTORET_SIN_CONTRAPARTIDA', 'WH/DEV/1', 100.0)])

    def test_una_linea_intacta_no_son_centavos(self):
        intacta = [{'amount_residual': -0.40, 'reconciled': False, 'debit': 0.0, 'credit': 0.40}]
        self.assertEqual(self.reclasificar([], [9], intacta)[0], ['AUTORET:WH/DEV/1'])

    def sin_nc(self, facturas):
        so = {'id': 1, 'name': 'SO1', 'partner_id': [1, ''], 'channel_order_reference': 'P', 'invoice_ids': []}
        odoo = odoo_falso({
            ('res.company', 'search_read'): [{'sale_lock_date': False}], ('account.journal', 'search'): [1],
            ('sale.order', 'search_read'): [so], ('account.move', 'search_read'): [],
            ('stock.picking', 'search_read'): [{'id': 3, 'name': 'WH/DEV/0', 'date_done': '2026-11-20 10:00:00'},
                                               {'id': 4, 'name': 'WH/DEV/1', 'date_done': '2026-12-05 10:00:00'}],
            ('account.move.line', 'search_read'): [{'credit': 100.0, 'date': '2026-12-05', 'amount_residual': -100.0}]})
        hechos = []
        with patch.multiple(m05, DRY_RUN=False, ORDER_IDS=[], validar_entorno=lambda: None, get_db_connection=lambda: BD(),
                            leer=lambda db, sql, p: [], OdooModelProxy=lambda: odoo, so_con_retorno=lambda o: {'SO1': 'P'},
                            facturas_existentes=lambda *a, **k: facturas, despachos_sin_facturar=lambda *a: [],
                            fecha_bloqueo=lambda o: '2026-03-31', get_account_id=lambda *a: 1,
                            por_reconciliar=lambda *a: set(),
                            reclasificar=lambda o, c, so, ret, l: hechos.append(ret) or ('x', 0.0),
                            escribir_pendientes=lambda p: self.__setattr__('pendientes', p)):
            m05.run()
        return hechos, [(p['causa'], p['retorno']) for p in self.pendientes]

    def test_retorno_sin_nc_pasa_a_la_107(self):
        """Jero, 30-dic-2026: exista o no la NC. Lo anterior a RET_DESDE no se toca."""
        self.assertEqual(self.sin_nc([{'state': 'posted'}]), (['WH/DEV/1'], [('RETORNO_SIN_NC', 'WH/DEV/1')]))

    def test_retorno_sin_factura_espera(self):
        self.assertEqual(self.sin_nc([{'state': 'draft'}]), ([], [('ESPERA_FACTURA', 'WH/DEV/1')]))


class Correccion(unittest.TestCase):
    """SO10437090: RDEV/2026/03697 corrige INV/2026/333123; la devolucion va contra una FI."""
    def quitar(self, nombre, relacion='01|FG', con_corregida=True):
        facturas = {1: {'id': 1, 'name': 'FI-4916', 'amount_total': 1899.0, 'l10n_mx_edi_cfdi_uuid': 'F1'},
                    2: {'id': 2, 'name': 'FI-4917', 'amount_total': 1899.0, 'l10n_mx_edi_cfdi_uuid': 'F2'}}
        if con_corregida:
            facturas[3] = {'id': 3, 'name': 'INV/2026/333123', 'amount_total': 1899.0, 'l10n_mx_edi_cfdi_uuid': 'FG'}
        nc = {'name': nombre, 'ref': 'NCCIERRE:X', 'reversed_entry_id': False, 'amount_total': 1899.0,
              'l10n_mx_edi_cfdi_origin': relacion}
        return len(m03.quitar_revertidas(facturas, [nc])), sorted(facturas)

    def test_la_correccion_y_su_factura_no_cuentan(self):
        self.assertEqual(self.quitar('RDEV/2026/03697'), (0, [1, 2]))
        self.assertEqual(self.quitar('RDEV/2026/03697', con_corregida=False), (0, [1, 2]))

    def test_si_la_nc_va_contra_otra_factura_detiene(self):
        self.assertEqual(self.quitar('RDEV/2026/03697', relacion='01|F1'), (1, [1, 2, 3]))

    def test_cualquier_otra_nc_sigue_deteniendo(self):
        self.assertEqual(self.quitar('RDEV/2026/09999'), (1, [1, 2, 3]))


class RespuestaDeFinanzas(unittest.TestCase):
    """Correo de Jero del 30-dic-2026."""
    def test_nc_de_otros_no_se_emite(self):
        for so, causa in (('SO10094841', 'NC_DE_WALMART'), ('SO10250722', 'NC_DE_FINANZAS')):
            self.assertEqual(causa_de(self, m03.procesar, None, None, {'so': so}, None, None, {}), ('ON_HOLD', causa))

    def test_pedido_partido_con_so_fijada(self):
        so = {'id_odoo': 1, 'name': 'SO10405061', 'state': 'sale', 'compra': None, 'effective_date': '2026-11-20'}
        r = {'mkp_order_id': '600000142740216', 'compra': None, 'devolucion': 'R1', 'source_event': 'WM_RETURN',
             'refund_type': None}
        c = m02.clasificar(r, {r['mkp_order_id']: [so, dict(so, name='SO10405370')]}, set())
        self.assertEqual((c['status'], c['so']), ('CLASSIFIED', 'SO10405370'))

    def test_global_sin_coma(self):
        f = {'id': 9, 'invoice_origin': '', 'partner_id': [m03.PARTNER_ID_PUBLICO_GENERAL, ''], 'journal_id': [1, '']}
        for otras, clase in (([5], 'GLOBAL'), ([], 'PG')):
            f['global'] = m03.es_global(odoo_falso({('sale.order.line', 'search'): otras}), f, {'id': 1})
            self.assertEqual(m03.clase_de_factura(f, {'diario_fi': 8}), clase)

    def test_uso_segun_regimen(self):
        cat = {'cuenta': {'402.01.001': 1}, 'diario': {'DEV': 2}, 'team': 3, 'posicion_b': 4}
        linea = {'price_total': 116.0, 'quantity': 1, 'product_id': [1, 'x'], 'name': 'x', 'product_uom_id': False,
                 'price_unit': 100.0, 'discount': 0, 'tax_ids': [14]}
        r = {'tipo': 'B', 'cantidad': 1, 'orden': 'P', 'ref': 'AUTONC:P:R:1'}
        for regimen, uso in (('605', 'S01'), ('612', 'G02'), (False, 'G02')):
            f = {'partner_id': [77, ''], 'regimen': regimen, 'l10n_mx_edi_payment_method_id': False,
                 'l10n_mx_edi_cfdi_uuid': False}
            self.assertEqual(m03.armar_vals(r, {'name': 'SO1'}, f, linea, cat, '2026-12-30')[0]['l10n_mx_edi_usage'], uso)


if __name__ == '__main__':
    unittest.main()
