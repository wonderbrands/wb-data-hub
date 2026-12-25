"""
test_mkp_nc.py
--------------
Pruebas de las NC de TikTok y Coppel con datos simulados: sin red, sin Odoo y sin
MySQL. Correr: python -m unittest test_mkp_nc
"""
import os
import re
import unittest
import importlib
import xmlrpc.client
from datetime import datetime
from unittest import mock

os.environ.update(MKP='TIKTOK', MKP_ENTORNO='staging', MKP_NC_DRY_RUN='1', MKP_NC_ORDER_IDS='', MKP_NC_TIPO_C='',
                  SLACK_WEBHOOK='')
comun = importlib.import_module('_mkp_nc_common')
miner = importlib.import_module('01_miner_mkp_refunds')
clas = importlib.import_module('02_clasificador_mkp_refunds')
loader = importlib.import_module('03_loader_mkp_credit_notes')
conc = importlib.import_module('04_conciliacion_mkp_nc')
ret = importlib.import_module('05_retornos_mkp')
facturacion = importlib.import_module('01_mkp_billing')

INCLUIDO, APARTE = {'id': 39, 'price_include': True}, {'id': 38, 'price_include': False}
CAT = {'envio': {'id': 900}, 'bonificacion': {'id': 901, 'uom_id': [1, 'pza']}, 'posicion_b': 6,
       'diario': {'DEV': 215, 'BON': 214},
       'cuenta': {'402.01.001': 1, '402.01.002': 2, '402.01.003': 3, '105.01.011': 5, '107.06.001': 7}}


def linea(id_, sku, piezas, total, producto=None, unitario=None):
    return {'id': id_, 'product_id': [producto or id_, f'[{sku}] Producto {sku}'], 'product_uom_id': [1, 'pza'],
            'name': sku, 'quantity': piezas, 'price_unit': unitario or round(total / piezas, 2), 'discount': 0.0,
            'price_total': total, 'tax_ids': [39], 'sale_line_ids': [id_ * 10]}


def factura(total, **kw):
    return dict({'id': 1, 'name': 'INV/1', 'ref': 'AUTOINV:SO1', 'state': 'posted', 'amount_total': total,
                 'invoice_origin': 'SO1', 'partner_id': [13436, 'PG'], 'l10n_mx_edi_cfdi_uuid': 'U-1',
                 'l10n_mx_edi_payment_method_id': [3, 'Transferencia'], 'reversed_entry_id': False}, **kw)


def devolucion(tipo, lineas, envio=0.0, pagado=None, cupon=0.0):
    producto = round(sum(l[2] for l in lineas), 2)
    return {'orden': '58', 'devolucion': '40', 'ref': 'AUTONC:58:40', 'tipo': tipo, 'source_event': 'MKP_REFUND', 'id': 7, 'sos': [1],
            'importe': round(producto + envio, 2),
            'raw': {'producto': producto, 'envio': envio, 'cupon': cupon, 'pagado': pagado,
                    'lineas': [{'sku': s, 'piezas': p, 'importe': i, 'entera': True} for s, p, i in lineas]}}


def armar(r, f, lineas, acreditado=0.0, usadas=None, impuesto=INCLUIDO):
    return loader.armar_renglones(r, f, lineas, acreditado, usadas or {}, impuesto, CAT)


class Miner(unittest.TestCase):
    def test_cupon_sale_del_json_de_descuentos(self):
        self.assertEqual(miner.cupon_de('[{"product_platform_discount": "120", "shipping_fee_platform_discount": "107"}]'), 120)
        self.assertEqual(miner.cupon_de(None), 0)

    def leer_tiktok(self, devoluciones, lineas, canceladas=(), con_factura=()):
        tablas = {'tiktok_returns': devoluciones, "status = 'CANCELLED'": canceladas}
        with mock.patch.object(miner, 'leer', lambda db, sql, p=(): next(v for k, v in tablas.items() if k in sql)), \
             mock.patch.object(miner, 'leer_en_lotes', lambda db, sql, ids, *a, **k: list(lineas) if 'return_line' in sql
                               else [{'orden': o, 'invoice_ids': '[77]' if o in con_factura else '[]'} for o in ids]):
            return miner.leer_tiktok(None)

    def test_importe_sin_cargo_por_tarjeta(self):
        # Caso real 4039772061653042376: refund_total 2,776.83 trae 323.80 de handling_fee.
        d = {'return_id': 40, 'order_id': '58', 'return_type': 'REFUND', 'return_reason_text': 'x', 'seller_name': 't',
             'refund_subtotal': 2353.03, 'refund_shipping_fee': 100, 'discount_amount': None, 'sub_total': 2353.03,
             'shipping_fee': 100, 'status': 'COMPLETED', 'update_time': datetime(2026, 12, 1, 3)}
        f = self.leer_tiktok([d], [{'return_id': 40, 'seller_sku': 'A', 'refund_subtotal': 2353.03, 'sale_price': 2353.03}])[0]
        self.assertEqual(f['importe'], 2453.03)
        self.assertEqual(f['fecha'], datetime(2026, 11, 30, 21))      # UTC -> CDMX cambia de mes
        self.assertTrue(f['raw']['lineas'][0]['entera'])

    def test_cancelada_solo_si_tenia_factura_y_no_tiene_devolucion(self):
        d = {'return_id': 40, 'order_id': '1', 'return_type': 'REFUND', 'return_reason_text': 'x', 'seller_name': 't',
             'refund_subtotal': 10, 'refund_shipping_fee': 0, 'discount_amount': None, 'sub_total': 10,
             'shipping_fee': 0, 'status': 'CANCELLED', 'update_time': datetime(2026, 12, 1)}
        canc = [{'id': i, 'cancel_reason': 'Paquete perdido', 'cancel_time': datetime(2026, 12, 2), 'update_time': None,
                 'sub_total': 100, 'shipping_fee': 5, 'platform_discount': 3, 'seller_name': 't'} for i in '123']
        filas = self.leer_tiktok([d], [], canc, con_factura='12')
        self.assertEqual([(f['orden'], f['evento'], f['importe']) for f in filas],
                         [('1', 'MKP_REFUND', 10), ('2', 'ORDER_CANCELLED', 105)])


    # Punto 1
    def test_precio_de_venta_desconocido(self):
        d = {'return_id': 40, 'order_id': '58', 'return_type': 'REFUND', 'return_reason_text': 'x', 'seller_name': 't',
             'refund_subtotal': 10, 'refund_shipping_fee': 0, 'discount_amount': None, 'sub_total': 10,
             'shipping_fee': 0, 'status': 'COMPLETED', 'update_time': datetime(2026, 12, 1)}
        f = self.leer_tiktok([d], [{'return_id': 40, 'seller_sku': 'A', 'refund_subtotal': 10, 'sale_price': None}])[0]
        self.assertIsNone(f['raw']['lineas'][0]['entera'])
        c = {'id': 5, 'order_refund_id': 'u', 'order_id': '3-A', 'order_line_id': '1', 'amount': 10, 'shipping_amount': 0,
             'quantity': 1, 'state': 'REFUNDED', 'reason_code': '1', 'created_date': None, 'transaction_date': None,
             'label_code': None, 'offer_sku': None, 'vendidas': None, 'total_price': None, 'debited_date': None}
        with mock.patch.object(miner, 'leer', lambda *a: [c]):
            self.assertIsNone(miner.leer_coppel(None)[0]['raw']['lineas'][0]['entera'])


class Clasificador(unittest.TestCase):
    SO = [{'name': 'SO1', 'state': 'sale', 'id_odoo': 1, 'con_factura': True}]

    def tipo(self, entera=True, salida=True, retorno=False, so=None, evento='MKP_REFUND', **raw):
        fecha = raw.pop('fecha', datetime(2026, 12, 1))
        r = {'source_event': evento, 'devolucion': '40', 'fecha': fecha,
             'raw': dict({'estado': 'REEMBOLSADA', 'motivo': 'Defective item', 'producto': 10.0, 'envio': 0.0,
                          'lineas': [{'entera': entera, 'importe': 10.0}]}, **raw)}
        c = clas.clasificar(r, self.SO if so is None else so, {1: {'salida': salida, 'retorno': retorno}})
        return c['status'], c['tipo'], c['motivo'].split(':')[0]

    def test_tipos(self):
        self.assertEqual(self.tipo(salida=False)[:2], ('CLASSIFIED', 'A'))
        self.assertEqual(self.tipo()[:2], ('CLASSIFIED', 'B'))
        self.assertEqual(self.tipo(entera=False)[:2], ('CLASSIFIED', 'C'))
        self.assertEqual(self.tipo(evento='ORDER_CANCELLED', lineas=[])[:2], ('CLASSIFIED', 'B'))

    def test_sin_salida_y_sin_factura_no_lleva_nc(self):
        so = [dict(self.SO[0], con_factura=False)]
        self.assertEqual(self.tipo(salida=False, so=so)[0], 'SIN_FACTURA_NI_NC')
        self.assertEqual(self.tipo(so=so)[0], 'NO_INVOICE')

    def test_retenidas(self):
        self.assertEqual(self.tipo(estado='POR_PAGAR')[2], 'REEMBOLSO_POR_PAGAR')
        self.assertEqual(self.tipo(motivo='Congrats on meeting your refundable sample criteria!')[2], 'MUESTRA_REEMBOLSABLE')
        self.assertEqual(self.tipo(salida=False, entera=False)[2], 'PARCIAL_SIN_SALIDA')
        self.assertEqual(self.tipo(so=[])[0], 'NO_SO')

    def test_so_duplicada(self):
        dos = [dict(self.SO[0], name='SO1'), dict(self.SO[0], name='SO2')]
        self.assertEqual(self.tipo(so=dos)[2], 'SO_DUPLICADA')
        # Yuju cancelo una y creo otra, las dos con factura: vale la vigente.
        dos[0]['state'] = 'cancel'
        self.assertEqual(self.tipo(so=dos)[:2], ('CLASSIFIED', 'B'))

    # Punto 1
    def test_detalle_incompleto_se_retiene_y_no_sale_como_bonificacion(self):
        for raw in ({'lineas': []}, {'lineas': [{'entera': None, 'importe': 10.0}]},
                    {'lineas': [{'entera': True, 'importe': 7.0}]}):
            self.assertEqual(self.tipo(**raw)[::2], ('ON_HOLD', 'LINEAS_INCOMPLETAS'))
        self.assertEqual(self.tipo(evento='ORDER_CANCELLED', lineas=[])[0], 'CLASSIFIED')
        self.assertEqual(self.tipo(lineas=[], producto=0.0, envio=35.0)[2], 'SOLO_ENVIO')

    # Punto 2
    def test_se_elige_la_so_que_tiene_la_factura(self):
        con = {'name': 'SO1', 'state': 'cancel', 'id_odoo': 1, 'con_factura': True}
        sin = {'name': 'SO2', 'state': 'sale', 'id_odoo': 2, 'con_factura': False}
        salio = {'salida': True, 'retorno': False}
        self.assertEqual(clas.elegir_so([sin, con], {1: salio})[0]['name'], 'SO1')
        so, motivo = clas.elegir_so([sin, con], {2: salio})
        self.assertIsNone(so)
        self.assertIn('SO_DUPLICADA: SO1 y la salida esta en SO2', motivo)
        self.assertEqual(clas.elegir_so([sin, dict(con, con_factura=False)], {})[0]['name'], 'SO2')

    # Punto 11
    def test_sin_fecha_se_retiene(self):
        self.assertEqual(self.tipo(fecha=None)[::2], ('ON_HOLD', 'SIN_FECHA'))


class Factura(unittest.TestCase):
    def causa(self, facturas, ncs=()):
        try:
            return loader.elegir_factura(facturas, list(ncs))['id']
        except loader.NoEmitir as e:
            return e.causa.split(':')[0]

    def nc(self, total, ref='NC manual', origen=False):
        return {'id': 50, 'name': 'RINV/1', 'ref': ref, 'amount_total': total,
                'reversed_entry_id': [origen, 'x'] if origen else False}

    def test_refacturada_a_nombre_del_cliente(self):
        nominativa = factura(100, id=2, name='INV/2', partner_id=[77, 'Cliente'])
        self.assertEqual(self.causa([factura(100), nominativa], [self.nc(100)]), 2)
        self.assertEqual(self.causa([factura(100), nominativa], [self.nc(100, origen=1)]), 2)

    def test_retenidas(self):
        self.assertEqual(self.causa([]), 'SIN_FACTURA')
        self.assertEqual(self.causa([factura(100, state='draft')]), 'SIN_FACTURA')
        self.assertEqual(self.causa([factura(100)], [self.nc(100, origen=1)]), 'NC_MANUAL_PREVIA')
        self.assertEqual(self.causa([factura(100)], [self.nc(40)]), 'NC_MANUAL_PREVIA')
        self.assertEqual(self.causa([factura(100), factura(100, id=2)]), 'VARIAS_FACTURAS')
        self.assertEqual(self.causa([factura(100, invoice_origin='SO1,SO2')]), 'FACTURA_GLOBAL')

    def test_nuestra_nc_no_libera_la_factura(self):
        self.assertEqual(self.causa([factura(100)], [self.nc(100, ref='AUTONC:58:40', origen=1)]), 1)

    def test_sin_cfdi_en_produccion(self):
        with mock.patch.object(loader, 'DO_STAMPING', True):
            self.assertEqual(self.causa([factura(100, l10n_mx_edi_cfdi_uuid=False)]), 'FACTURA_SIN_CFDI')


class Renglones(unittest.TestCase):
    def falla(self, *a, **k):
        with self.assertRaises(loader.NoEmitir) as e:
            armar(*a, **k)
        return e.exception.causa.split(':')[0]

    def test_total_con_envio_copia_la_factura(self):
        lineas = [linea(10, 'A', 2, 185.0), linea(11, 'ENV', 1, 35.0, producto=900)]
        ren, total = armar(devolucion('B', [('A', 1, 92.5), ('A', 1, 92.5)], envio=35.0, pagado=220.0), factura(220.0), lineas)
        self.assertEqual((total, [g['piezas'] for g in ren]), (220.0, [2, 1]))

    def test_hasta_un_peso_manda_la_factura(self):
        self.assertEqual(armar(devolucion('B', [('A', 1, 999.40)], pagado=999.40), factura(1000.0), [linea(10, 'A', 1, 1000.0)])[1], 1000.0)

    def test_factura_con_el_cupon_sumado_se_retiene(self):
        r = devolucion('B', [('A', 1, 900.0)], pagado=900.0, cupon=100.0)
        self.assertEqual(self.falla(r, factura(1000.0), [linea(10, 'A', 1, 1000.0)]), 'TOTAL_DISTINTO')

    def test_envio_que_no_se_facturo_no_se_acredita(self):
        r = devolucion('B', [('A', 1, 900.0)], envio=50.0, pagado=950.0)
        self.assertEqual(armar(r, factura(900.0), [linea(10, 'A', 1, 900.0)])[1], 900.0)

    def test_una_pieza_de_tres(self):
        r = devolucion('B', [('A', 1, 1189.0)])
        ren, total = armar(r, factura(3567.0), [linea(10, 'A', 3, 3567.0)])
        self.assertEqual((ren[0]['piezas'], ren[0]['vals']['price_unit'], total), (1, 1189.0, 1189.0))

    def test_segunda_devolucion_de_la_misma_factura(self):
        lineas = [linea(10, 'A', 1, 100.0), linea(11, 'B', 1, 60.0)]
        self.assertEqual(armar(devolucion('B', [('B', 1, 60.0)]), factura(160.0), lineas, 100.0, {10: 1})[1], 60.0)
        self.assertEqual(self.falla(devolucion('B', [('A', 1, 100.0)]), factura(160.0), lineas, 100.0, {10: 1}), 'YA_ACREDITADA')
        self.assertEqual(self.falla(devolucion('B', [('A', 1, 100.0)]), factura(160.0), lineas, 160.0, {10: 1, 11: 1}), 'YA_ACREDITADA')

    # Punto 1
    def test_el_loader_tambien_exige_el_detalle(self):
        r = devolucion('C', [('A', 1, 100.0)])
        r['raw']['lineas'][0]['entera'] = None
        self.assertEqual(self.falla(r, factura(1160.0), [linea(10, 'A', 1, 1160.0)]), 'LINEAS_INCOMPLETAS')

    # Punto 8
    def test_mismo_sku_en_dos_lineas_se_reparte(self):
        lineas = [linea(10, 'A', 1, 100.0, producto=5), linea(11, 'A', 1, 100.0, producto=5), linea(12, 'B', 1, 50.0)]
        ren, total = armar(devolucion('B', [('A', 1, 100.0), ('A', 1, 100.0)]), factura(250.0), lineas)
        self.assertEqual(([(g['origen']['id'], g['piezas']) for g in ren], total), ([(10, 1), (11, 1)], 200.0))
        # Con precios distintos toma la linea del precio devuelto.
        lineas[1] = linea(11, 'A', 1, 80.0, producto=5)
        ren, total = armar(devolucion('B', [('A', 1, 80.0)]), factura(230.0), lineas)
        self.assertEqual((ren[0]['origen']['id'], total), (11, 80.0))
        self.assertEqual(self.falla(devolucion('B', [('A', 3, 300.0)]), factura(350.0), lineas), 'YA_ACREDITADA')

    def test_bonificacion(self):
        r = devolucion('C', [('A', 1, 116.0)])
        ren, total = armar(r, factura(1160.0), [linea(10, 'A', 1, 1160.0)])
        self.assertEqual((ren[0]['vals']['product_id'], ren[0]['vals']['price_unit'], total), (901, 116.0, 116.0))
        self.assertEqual(armar(r, factura(1160.0), [linea(10, 'A', 1, 1160.0)], impuesto=APARTE)[0][0]['vals']['price_unit'], 100.0)
        self.assertEqual(self.falla(r, factura(1160.0), [linea(10, 'A', 1, 1160.0)], 1100.0), 'YA_ACREDITADA')

    def test_sku(self):
        self.assertEqual(self.falla(devolucion('B', [('Z', 1, 10.0)]), factura(100.0), [linea(10, 'A', 1, 100.0)]), 'SKU_NO_FACTURADO')
        for odoo, mkp in (('A-OLD', 'A'), ('ARCH-A', 'a'), ('KIT', 'KIT#2')):
            self.assertTrue(comun.mismo_sku(odoo, mkp))
        self.assertFalse(comun.mismo_sku(None, 'A'))

    def test_cancelada_por_otro_importe_se_retiene(self):
        r = dict(devolucion('B', [], pagado=0), source_event='ORDER_CANCELLED')
        r['importe'] = r['raw']['producto'] = r['raw']['pagado'] = 900.0
        self.assertEqual(self.falla(r, factura(1000.0), [linea(10, 'A', 1, 1000.0)]), 'TOTAL_DISTINTO')


class Costo(unittest.TestCase):
    COGS = {10: [{'account_id': [205, 'x'], 'product_id': [10, 'A'], 'name': 'A', 'debit': 0, 'credit': 90.0, 'quantity': 3},
                 {'account_id': [501, 'x'], 'product_id': [10, 'A'], 'name': 'A', 'debit': 90.0, 'credit': 0, 'quantity': 3}]}

    def costo(self, tipo):
        cmds, importe = loader.lineas_de_costo(tipo, [{'origen': {'id': 10}, 'piezas': 1}], self.COGS, 13436, CAT)
        return [(c[2]['account_id'], c[2]['debit'], c[2]['credit']) for c in cmds], importe

    def test_por_tipo(self):
        self.assertEqual(self.costo('A'), ([(205, 30.0, 0), (501, 0, 30.0)], 30.0))
        self.assertEqual(self.costo('B'), ([(7, 30.0, 0), (501, 0, 30.0)], 30.0))
        self.assertEqual(self.costo('C'), ([], 0.0))


class Vals(unittest.TestCase):
    def test_uso_relacion_y_diario(self):
        so = {'name': 'SO1', 'team_id': [33, 'Team_TikTok']}
        ren = [{'origen': linea(10, 'A', 1, 100.0), 'piezas': 1, 'vals': {'product_id': 10}}]
        v = loader.armar_vals(devolucion('B', []), so, factura(100.0), ren, INCLUIDO, CAT, '2026-12-24')
        self.assertEqual((v['l10n_mx_edi_cfdi_origin'], v['l10n_mx_edi_usage'], v['journal_id'], v['fiscal_position_id']),
                         ('01|U-1', 'S01', 215, 6))
        self.assertEqual((v['invoice_line_ids'][0][2]['account_id'], v['invoice_line_ids'][0][2]['tax_ids']), (1, [(6, 0, [39])]))
        v = loader.armar_vals(devolucion('C', []), so, factura(100.0, partner_id=[77, 'C']), ren, INCLUIDO, CAT, '2026-12-24')
        self.assertEqual((v['l10n_mx_edi_usage'], v['journal_id'], 'fiscal_position_id' in v), ('G02', 214, False))


class OdooFalso:
    """Responde por (modelo, metodo) y anota las escrituras."""
    def __init__(self, respuestas):
        self.respuestas, self.escrituras = respuestas, []

    def execute_kw(self, modelo, metodo, args, kwargs=None):
        if metodo in ('create', 'write', 'action_post', 'unlink', 'reconcile', 'message_post'):
            self.escrituras.append((modelo, metodo))
        r = self.respuestas.get((modelo, metodo))
        if isinstance(r, Exception):
            raise r
        return r(args) if callable(r) else ([] if r is None else r)


class Blindajes(unittest.TestCase):
    def test_create_incierto_se_busca_por_ref_y_no_se_repite(self):
        odoo = OdooFalso({('account.move', 'create'): loader.OdooWriteUncertain('502')})
        with self.assertRaises(loader.NoEmitir) as e:
            loader.crear_y_publicar(odoo, devolucion('B', []), {}, 100.0, [], CAT)
        self.assertEqual(e.exception.status, 'NC_POR_COMPLETAR')
        self.assertEqual(odoo.escrituras.count(('account.move', 'create')), 1)

    def test_borrador_con_otro_total_se_borra_y_no_se_publica(self):
        odoo = OdooFalso({('account.move', 'create'): 9, ('account.move', 'read'): [{'amount_total': 50.0, 'state': 'draft',
                                                                                  'l10n_mx_edi_cfdi_uuid': False}],
                          ('account.move.line', 'search'): [1]})
        with self.assertRaises(loader.NoEmitir):
            loader.crear_y_publicar(odoo, devolucion('B', []), {}, 100.0, [], CAT)
        self.assertIn(('account.move', 'unlink'), odoo.escrituras)
        self.assertNotIn(('account.move', 'action_post'), odoo.escrituras)

    def test_si_falla_la_revalidacion_no_se_crea(self):
        r = dict(devolucion('B', [('A', 1, 100.0)], pagado=100.0), so='SO1', fecha=datetime(2026, 12, 1))
        llamadas = []

        def buscar(odoo, ref):
            llamadas.append(ref)
            if len(llamadas) > 1:
                raise OSError('red')
            return []
        so = {'id': 1, 'name': 'SO1', 'state': 'sale', 'team_id': [33, 'T'], 'invoice_ids': [1], 'effective_date': '2026-11-01'}
        odoo = OdooFalso({('sale.order', 'read'): [so],
                          ('account.move.line', 'search_read'): lambda a: [linea(10, 'A', 1, 100.0)] if ('display_type', '=', 'product') in a[0] else []})
        with mock.patch.object(loader, 'buscar_nc', buscar), mock.patch.object(loader, 'DRY_RUN', False), \
             mock.patch.object(loader, 'documentos_de_so', lambda *a: ([factura(100.0)], [])), \
             mock.patch.object(loader, 'impuesto_de', lambda *a: INCLUIDO), mock.patch.object(loader, 'revisar_cxc'), \
             self.assertRaises(loader.NoEmitir) as e:
            loader.procesar(odoo, None, r, dict(CAT, textos_nc={}), {})
        self.assertEqual((e.exception.status, e.exception.causa.split(':')[0]), ('CLASSIFIED', 'SIN_REVALIDAR'))
        self.assertEqual(odoo.escrituras, [])

    def test_tipo_se_confirma_con_la_salida_de_odoo(self):
        so = {'id': 1, 'name': 'SO1', 'state': 'cancel', 'team_id': [33, 'T'], 'invoice_ids': [1], 'effective_date': '2026-12-01'}
        r = dict(devolucion('A', [('A', 1, 100.0)]), so='SO1')
        with self.assertRaises(loader.NoEmitir) as e:
            loader.procesar(OdooFalso({('sale.order', 'read'): [so]}), None, r, CAT, {})
        self.assertIn('SALIDA_CAMBIO', e.exception.causa)

    def test_en_seco_por_defecto(self):
        with mock.patch.dict(os.environ):
            os.environ.pop('MKP_NC_DRY_RUN')
            self.assertTrue(importlib.reload(comun).DRY_RUN)

    def test_facturacion_cuenta_la_factura_revertida(self):
        # 01_mkp_billing no debe refacturar una venta devuelta: no filtra payment_state.
        dominios = []

        def buscar(args):
            dominios.append(args[0])
            return [{'id': 1, 'name': 'INV/1', 'payment_state': 'reversed', 'state': 'posted'}]
        odoo = OdooFalso({('account.move', 'search_read'): buscar})
        self.assertEqual(len(facturacion.facturas_existentes(odoo, 'SO1', {'invoice_ids': [1]})), 1)
        self.assertFalse(any('payment_state' in str(d) for d in dominios))


class Retomar(unittest.TestCase):
    """Punto 4: corte de red a media escritura."""
    NC = {'id': 9, 'name': 'RDEV/1', 'state': 'posted', 'reversed_entry_id': False, 'l10n_mx_edi_cfdi_uuid': False}

    def retomar(self, ncs):
        fila = {'id': 7, 'orden': '58', 'devolucion': '40', 'tipo': 'B', 'refund_amount': 10, 'odoo_invoice_id': 77,
                'raw_json': '{}'}
        odoo = OdooFalso({('account.move', 'read'): lambda a: ncs or [self.NC]})
        with mock.patch.object(loader, 'leer', lambda *a: [fila]), mock.patch.object(loader, 'actualizar') as act, \
             mock.patch.object(loader, 'buscar_nc', lambda *a: ncs):
            loader.retomar_incompletas(odoo, None)
        return act.call_args[0][2], odoo.escrituras

    def test_publicada_se_termina_y_queda_lista_para_timbrar(self):
        status, escrituras = self.retomar([self.NC])
        self.assertEqual((status, escrituras), ('ODOO_NC_POSTED', [('account.move', 'write')]))

    def test_borrador_se_borra_y_se_rehace(self):
        self.assertEqual(self.retomar([dict(self.NC, state='draft')]), ('CLASSIFIED', [('account.move', 'unlink')]))

    # Segunda revision, punto 6
    def test_borrador_con_uuid_no_se_borra(self):
        with mock.patch.multiple(loader, ENTORNO='prod', notify_slack=mock.DEFAULT) as m:
            self.assertEqual(self.retomar([dict(self.NC, state='draft', l10n_mx_edi_cfdi_uuid='U')]), ('ERROR', []))
        self.assertIn('BORRADOR_CON_CFDI', m['notify_slack'].call_args[0][0])

    def test_no_existe_o_duplicada(self):
        self.assertEqual(self.retomar([]), ('CLASSIFIED', []))
        with mock.patch.multiple(loader, ENTORNO='prod', notify_slack=mock.DEFAULT) as m:
            self.assertEqual(self.retomar([self.NC, dict(self.NC, id=10)]), ('ERROR', []))
        self.assertIn('NC_DUPLICADA', m['notify_slack'].call_args[0][0])

    def test_si_no_se_puede_retomar_se_avisa(self):
        with mock.patch.multiple(loader, ENTORNO='prod', notify_slack=mock.DEFAULT, completar=mock.DEFAULT) as m:
            m['completar'].side_effect = OSError('red')
            self.assertEqual(self.retomar([self.NC])[0], 'NC_POR_COMPLETAR')
        self.assertIn('revisar en Odoo hoy', m['notify_slack'].call_args[0][0])

    def correr(self, falla, escribiendo, n=1, tope=None):
        """Estado final de n devoluciones cuyo procesar() truena. falla = una para
        todas o una por devolucion (None = sale bien)."""
        self.procesadas, fallas = [], falla if isinstance(falla, list) else [falla] * n
        rs = [dict(devolucion('B', [('A', 1, 100.0)]), id=i, so='SO1', alcance='TOTAL', fecha=datetime(2026, 12, 1))
              for i in range(len(fallas))]

        def procesar(odoo, db, r, cat, fila):
            r['escribiendo'] = escribiendo
            self.procesadas.append(r['id'])
            if fallas[r['id']]:
                raise fallas[r['id']]
            return 'ODOO_NC_POSTED', {}, {'id': 9, 'l10n_mx_edi_cfdi_uuid': 'U'}
        with mock.patch.multiple(loader, DRY_RUN=False, ENTORNO='prod', DO_STAMPING=False, procesar=procesar, MAX_NC=tope,
                                 validar_entorno=mock.DEFAULT, get_db_connection=mock.DEFAULT, OdooModelProxy=mock.DEFAULT,
                                 reset_stuck_processing=mock.DEFAULT, retomar_incompletas=lambda *a: 0,
                                 fetch_clasificadas=lambda db: rs, cargar_catalogos=lambda o: {},
                                 cargar_textos_nc=lambda o: {}, ubicar_sos=mock.DEFAULT, claim=lambda *a: True, avisar_retenidas=mock.DEFAULT,
                                 escribir_csv=mock.DEFAULT, actualizar=mock.DEFAULT, notify_slack=mock.DEFAULT) as m:
            loader.run()
        return m['actualizar'].call_args[0][2], ' '.join(c[0][0] for c in m['notify_slack'].call_args_list)

    def test_corte_al_escribir_avisa_de_las_72_horas(self):
        for falla in (loader.OdooWriteUncertain('502'), OSError('red'), xmlrpc.client.Fault(1, 'x')):
            status, aviso = self.correr(falla, True)
            self.assertEqual(status, 'NC_POR_COMPLETAR')
            self.assertIn('PUBLICADAS SIN TIMBRAR', aviso)
            self.assertIn('72 h', aviso)

    # Segunda revision, punto 1
    def test_una_falla_permanente_no_se_salta_el_tope(self):
        corte = loader.OdooWriteUncertain('502')
        self.correr(corte, True, n=10, tope=2)
        self.assertEqual(self.procesadas, [0, 1])

    def test_tres_a_medias_seguidas_detienen_la_corrida(self):
        corte = loader.OdooWriteUncertain('502')
        _, aviso = self.correr(corte, True, n=10)
        self.assertEqual(self.procesadas, [0, 1, 2])
        self.assertIn('CORRIDA DETENIDA', aviso)
        # Salteadas no detienen; las que no llegaron a escribir no gastan el tope.
        self.correr([corte, corte, None, corte, corte], True)
        self.assertEqual(len(self.procesadas), 5)
        self.correr(OSError('red'), False, n=4, tope=2)
        self.assertEqual(len(self.procesadas), 4)

    def test_si_no_se_pueden_retomar_tres_no_se_crea_ninguna(self):
        with mock.patch.multiple(loader, DRY_RUN=False, DO_STAMPING=False, validar_entorno=mock.DEFAULT,
                                 get_db_connection=mock.DEFAULT, OdooModelProxy=mock.DEFAULT,
                                 reset_stuck_processing=mock.DEFAULT, retomar_incompletas=lambda *a: 3,
                                 fetch_clasificadas=mock.DEFAULT) as m, self.assertRaises(Exception):
            loader.run()
        self.assertFalse(m['fetch_clasificadas'].called)

    def test_corte_al_leer_se_reintenta(self):
        self.assertEqual(self.correr(OSError('red'), False)[0], 'CLASSIFIED')
        self.assertEqual(self.correr(xmlrpc.client.Fault(1, 'x'), False)[0], 'ERROR')

    # Punto 11
    def test_sin_fecha_no_se_salta_el_limite(self):
        filas = [dict(orden=o, devolucion='1', refund_amount=1, raw_json='{}', fecha=f)
                 for o, f in (('a', None), ('b', datetime(2026, 11, 30)), ('c', datetime(2026, 12, 2)))]
        with mock.patch.object(loader, 'leer', lambda *a: [dict(f) for f in filas]):
            self.assertEqual([r['orden'] for r in loader.fetch_clasificadas(None)], ['c'])
            with mock.patch.object(loader, 'ORDER_IDS', ['a', 'b']):
                self.assertEqual([r['orden'] for r in loader.fetch_clasificadas(None)], ['b'])


class Candados(unittest.TestCase):
    # Punto 2
    def test_factura_viva_en_otra_so_de_la_orden(self):
        base = {'state': 'sale', 'team_id': [33, 'T'], 'invoice_ids': [], 'effective_date': '2026-12-01'}
        sos = [dict(base, id=1, name='SO1'), dict(base, id=2, name='SO2')]
        r = dict(devolucion('B', [('A', 1, 100.0)]), so='SO1', fecha=datetime(2026, 12, 1))
        with mock.patch.object(loader, 'documentos_de_so', lambda o, so: ([factura(100.0, name='INV/' + so['name'])], [])), \
             self.assertRaises(loader.NoEmitir) as e:
            loader.procesar(OdooFalso({('sale.order', 'read'): sos}), None, r, dict(CAT, textos_nc={}), {})
        self.assertIn('SO_DUPLICADA: la orden tambien esta facturada en SO2', e.exception.causa)

    # Segunda revision, punto 5
    def test_factura_revertida_en_otra_so_no_cuenta(self):
        base = {'state': 'sale', 'team_id': [33, 'T'], 'invoice_ids': [], 'effective_date': '2026-12-01'}
        sos = [dict(base, id=1, name='SO1'), dict(base, id=2, name='SO2', state='cancel')]
        nc = {'id': 50, 'name': 'RINV/1', 'ref': 'a mano', 'amount_total': 100.0, 'reversed_entry_id': [2, 'INV/2']}
        docs = {'SO1': ([], []), 'SO2': ([factura(100.0, id=2)], [nc])}
        r = dict(devolucion('B', [('A', 1, 100.0)]), so='SO1', fecha=datetime(2026, 12, 1))
        with mock.patch.object(loader, 'documentos_de_so', lambda o, so: docs[so['name']]), \
             self.assertRaises(loader.NoEmitir) as e:
            loader.procesar(OdooFalso({('sale.order', 'read'): sos}), None, r, dict(CAT, textos_nc={}), {})
        self.assertIn('SIN_FACTURA', e.exception.causa)      # paso el candado; SO1 aun no se factura

    # Segunda revision, punto 4
    def test_costo_de_una_pieza_no_concilia_toda_la_factura(self):
        lineas = [{'id': i, 'move_id': [m, 'x'], 'account_id': [205, 'x'], 'product_id': [p, 'x']}
                  for i, m, p in ((1, 9, 5), (2, 1, 5), (3, 1, 6))]
        pedidas = []
        with mock.patch.object(loader, 'ejecutar_sin_retorno', lambda o, m, f, ids: pedidas.append(ids)):
            loader.conciliar_costo_a(OdooFalso({('account.move.line', 'search_read'): lineas,
                                                ('account.move.line', 'search_count'): 0}), 9, 1)
        self.assertEqual(pedidas, [[1, 2]])

    def test_nc_previa_sin_producto_cuenta_en_el_importe(self):
        so = {'id': 1, 'name': 'SO1', 'state': 'sale', 'team_id': [33, 'T'], 'invoice_ids': [], 'effective_date': '2026-12-01'}
        previa = {'id': 50, 'name': 'RDEV/1', 'ref': 'AUTONC:58:39', 'amount_total': 90.0, 'reversed_entry_id': [1, 'INV/1']}
        odoo = OdooFalso({('sale.order', 'read'): [so], ('account.move.line', 'search_read'): lambda a: (
            [{'product_id': False, 'quantity': 1}] if ('move_id', 'in', [50]) in a[0] else [linea(10, 'A', 1, 100.0)])})
        r = dict(devolucion('C', [('A', 1, 20.0)]), so='SO1', fecha=datetime(2026, 12, 1))
        with mock.patch.object(loader, 'documentos_de_so', lambda *a: ([factura(100.0)], [previa])), \
             mock.patch.object(loader, 'impuesto_de', lambda *a: INCLUIDO), mock.patch.object(loader, 'revisar_cxc'), \
             self.assertRaises(loader.NoEmitir) as e:
            loader.procesar(odoo, None, r, dict(CAT, textos_nc={}), {})
        self.assertIn('YA_ACREDITADA', e.exception.causa)

    def test_se_ubican_todas_las_so_de_la_orden(self):
        filas = [{'so': 'SO1', 'orden': '58'}, {'so': 'SO9', 'orden': '99'}]
        loader.ubicar_sos(OdooFalso({('sale.order', 'search_read'): [
            {'id': 1, 'name': 'SO1', 'channel_order_reference': '58'}, {'id': 2, 'name': 'SO2', 'channel_order_reference': '58'}]}), filas)
        self.assertEqual([f['sos'] for f in filas], [[1, 2], []])

    # Punto 13
    def test_nc_manual_que_nombra_la_orden(self):
        textos = {1: ('RINV/1', 'devolucion coppel 315952893'), 2: ('RINV/2', 'ver SO99'), 3: ('RINV/3', 'otra cosa')}
        self.assertEqual(loader.nc_que_la_nombra(textos, set(), '315952893-A', 'SO1'), ['RINV/1'])
        self.assertEqual(loader.nc_que_la_nombra(textos, set(), '777-A', 'SO99'), ['RINV/2'])
        self.assertEqual(loader.nc_que_la_nombra(textos, {1}, '315952893-A', 'SO1'), [])

    # Segunda revision, punto 3
    def test_la_nc_de_otra_suborden_no_la_retiene(self):
        def retiene(texto, orden='314429316-A', so='SO1'):
            return bool(loader.nc_que_la_nombra({1: ('RINV/1', texto)}, set(), orden, so))
        self.assertFalse(retiene('devolucion 314429316-B'))
        self.assertTrue(retiene('devolucion 314429316-A'))
        self.assertTrue(retiene('devolucion 314429316, cliente'))
        self.assertTrue(retiene('314429316 - devuelta'))
        self.assertTrue(retiene('314429316-B y 314429316-A'))
        self.assertFalse(retiene('9314429316'))
        self.assertFalse(retiene('ver SO12'))

    def test_textos_incluyen_narracion_y_lineas(self):
        odoo = OdooFalso({('account.move', 'search_read'): [
            {'id': 1, 'name': 'RINV/1', 'ref': False, 'invoice_origin': False, 'narration': '<p>orden 58</p>'},
            {'id': 2, 'name': 'RDEV/2', 'ref': 'AUTONC:58:40', 'invoice_origin': 'SO1', 'narration': False}],
            ('account.move.line', 'search_read'): [{'move_id': [1, 'x'], 'name': 'linea 99'}]})
        self.assertEqual(loader.cargar_textos_nc(odoo), {1: ('RINV/1', 'RINV/1 <p>orden 58</p> linea 99')})

    # Punto 6
    def test_resumen_de_retenidas(self):
        filas = [{'status': s, 'refund_amount': 10, 'error_log': e} for s, e in (
            ('ON_HOLD', 'TOTAL_DISTINTO: x'), ('ON_HOLD', 'TOTAL_DISTINTO: y'), ('CLASSIFIED', 'SALIDA_CAMBIO: z'))]
        with mock.patch.multiple(loader, leer=lambda *a: filas, ENTORNO='prod', notify_slack=mock.DEFAULT) as m:
            loader.avisar_retenidas(None)
        aviso = m['notify_slack'].call_args[0][0]
        self.assertIn('3 devoluciones', aviso)
        self.assertIn('TOTAL_DISTINTO 2 ($20)', aviso)
        self.assertIn('SALIDA_CAMBIO 1', aviso)


class Conciliacion(unittest.TestCase):
    F = datetime(2026, 12, 1)

    def pago(self, tipo, monto, fecha='2026-12-10'):
        return {'payment_id': f'9:{tipo}', 'tipo': tipo, 'monto': monto, 'fecha': fecha}

    def decide(self, pagos, debe=100.0, saldo=100.0, desde='2026-12-01', evento='MKP_REFUND', **raw):
        liq = {'pagos': pagos, 'corte': raw.pop('corte', None), 'devoluciones_orden': raw.pop('n', 1),
               'devuelto_orden': raw.pop('total', saldo)}
        accion, detalle = conc.decidir(evento, self.F, dict(raw, liquidacion=liq), debe, saldo, desde)
        return accion, detalle if isinstance(detalle, dict) else detalle.split(':')[0]

    def test_misma_liquidacion_va_contra_la_factura(self):
        self.assertEqual(self.decide([self.pago('NETO', 0.0)])[0], 'APLICAR')

    def test_cobrada_se_reversa_con_cupon(self):
        pagos = [self.pago('VENTA', 120.0), self.pago('DEVOLUCION', -120.0)]
        self.assertEqual(self.decide(pagos, debe=0.0, cupon=20.0)[0], 'REVERSAR')
        self.assertEqual(self.decide(pagos, debe=0.0)[1], 'DIFERENCIA_REEMBOLSO')

    def test_esperas(self):
        self.assertEqual(self.decide([self.pago('VENTA', 100.0)])[1], 'COBRO_SIN_REGISTRAR')
        self.assertEqual(self.decide([self.pago('VENTA', 100.0)], debe=0.0)[1], 'REEMBOLSO_SIN_LIQUIDAR')
        self.assertEqual(self.decide([self.pago('DEVOLUCION', -100.0)])[1], 'COBRO_SIN_REGISTRAR')
        self.assertEqual(self.decide([])[1], 'VENTA_POR_PAGAR')
        self.assertEqual(self.decide([self.pago('NETO', 0.0)], debe=50.0)[1], 'SALDO_INSUFICIENTE')

    def test_varias_devoluciones_de_la_orden_se_comparan_juntas(self):
        otro = dict(self.pago('DEVOLUCION', -60.0), payment_id='otro')
        for pagos in ([otro, self.pago('DEVOLUCION', -100.0)], [self.pago('DEVOLUCION', -160.0)]):
            accion, p = self.decide(pagos, debe=0.0, n=2, total=160.0)
            self.assertEqual((accion, p['monto']), ('REVERSAR', -100.0))
        # Dos devoluciones iguales y solo una descontada: ninguna se revierte dos veces.
        self.assertEqual(self.decide([self.pago('DEVOLUCION', -100.0)], debe=0.0, n=2, total=200.0)[1], 'DIFERENCIA_REEMBOLSO')

    # Segunda revision, punto 2
    def test_un_reembolso_dentro_de_la_venta_y_otro_despues(self):
        neto = dict(self.pago('NETO', 70.0), reembolsado=30.0)
        def d(saldo, **kw):
            accion, x = conc.decidir('MKP_REFUND', self.F, {'liquidacion': {
                'pagos': kw.get('pagos', [neto, self.pago('DEVOLUCION', -40.0)]), 'devoluciones_orden': 2,
                'devuelto_orden': kw.get('total', 70.0)}}, kw['debe'], saldo, '2026-12-01', kw.get('abonado', 0.0))
            return accion, x if isinstance(x, dict) else x.split(':')[0]
        self.assertEqual(d(30.0, debe=100.0)[0], 'APLICAR')                       # la de adentro, contra la factura
        self.assertEqual(d(40.0, debe=100.0)[1], 'COBRO_SIN_REGISTRAR')           # la de despues espera el cobro
        accion, p = d(40.0, debe=0.0, abonado=100.0)                              # cobrado el resto: se revierte
        self.assertEqual((accion, p['monto']), ('REVERSAR', -40.0))
        # Las dos por el mismo importe: la segunda no se aplica a la factura.
        iguales = [neto, self.pago('DEVOLUCION', -30.0)]
        self.assertEqual(d(30.0, debe=100.0, pagos=iguales, total=60.0)[0], 'APLICAR')
        self.assertEqual(d(30.0, debe=70.0, abonado=30.0, pagos=iguales, total=60.0)[1], 'COBRO_SIN_REGISTRAR')
        # Las dos dentro de la liquidacion de la venta: las dos contra la factura.
        dentro = [dict(neto, reembolsado=70.0)]
        self.assertEqual(d(40.0, debe=70.0, abonado=30.0, pagos=dentro)[0], 'APLICAR')

    def test_cancelada_sin_pago(self):
        self.assertEqual(self.decide([], evento='ORDER_CANCELLED')[0], 'APLICAR')

    def test_arranque_de_cobros(self):
        venta, dev = self.pago('VENTA', 100.0, '2026-11-01'), self.pago('DEVOLUCION', -100.0, '2026-12-10')
        self.assertEqual(self.decide([venta, dev])[0], 'REVERSAR')
        self.assertEqual(self.decide([venta, dict(dev, fecha='2026-11-20')])[0], 'APLICAR')
        self.assertEqual(self.decide([venta, dev], desde='')[1], 'COBRO_SIN_REGISTRAR')

    def test_coppel_no_paga_si_hay_cortes_posteriores(self):
        with mock.patch.object(conc, 'MKP', 'COPPEL'):
            self.assertEqual(self.decide([], corte='2026-12-24')[0], 'APLICAR')
            self.assertEqual(self.decide([], corte='2026-12-16')[1], 'VENTA_POR_PAGAR')


class Reverso(unittest.TestCase):
    """Puntos 3, 5 y 9."""
    CAT4 = {'cxc': 5, 'puente': 6, 'diario': 239, 'metodo': 90, 'redondeo': 8, 'iva': 9, 'cupon': 10}

    def procesar(self, pagos_previos=(), cupon=0.0, venta='2026-12-05', cupones=0):
        r = {'orden': '58', 'devolucion': '40', 'so': 'SO1', 'odoo_refund_id': 9, 'odoo_invoice_id': 1, 'error_log': None,
             'source_event': 'MKP_REFUND', 'fecha': datetime(2026, 12, 1), 'raw': {'cupon': cupon, 'liquidacion': {'pagos': [
                 {'payment_id': '1:58', 'tipo': 'VENTA', 'monto': 100.0 + cupon, 'fecha': venta},
                 {'payment_id': '2:58', 'tipo': 'DEVOLUCION', 'monto': -100.0 - cupon, 'fecha': '2026-12-10'}]}}}
        cxc = lambda a: [{'id': 1, 'account_id': [5, 'x'], 'reconciled': False, 'matched_debit_ids': [], 'balance': 0.0,
                          'amount_residual': -100.0 if ('move_id', '=', 9) in a[0] else 0.0}]
        odoo = OdooFalso({('account.move', 'read'): [{'id': 9, 'name': 'RDEV/1', 'state': 'posted', 'date': '2026-12-11',
                                                      'l10n_mx_edi_cfdi_uuid': 'U'}],
                          ('account.move.line', 'search_read'): cxc, ('account.move', 'search_count'): cupones,
                          ('account.payment', 'search_read'): [{'id': 3, 'name': p} for p in pagos_previos],
                          ('account.payment.register', 'create'): 4})
        with mock.patch.multiple(conc, COBROS_DESDE='2026-12-01', DRY_RUN=False):
            status, causa, _ = conc.procesar(odoo, r, {}, self.CAT4, datetime(2026, 12, 12).date(), {})
        return status, (causa or '').split(':')[0], odoo.escrituras

    def test_reverso_existente_no_se_repite(self):
        self.assertEqual(self.procesar(['PTTK/1']), (None, 'REVERSO_SIN_CONFIRMAR', []))
        self.assertIn(('account.payment.register', 'create'), self.procesar()[2])

    def test_cupon_de_venta_anterior_al_arranque(self):
        self.assertEqual(self.procesar(cupon=20.0, venta='2026-11-05')[:2], (None, 'CUPON_EN_DEPOSITO_GLOBAL'))
        self.assertEqual(self.procesar(cupon=20.0)[:2], (None, 'CUPON_SIN_REGISTRAR'))

    def catalogos(self, cuenta_del_metodo):
        odoo = OdooFalso({('account.journal', 'search_read'): [{'id': 239, 'default_account_id': [6, 'x'],
                                                                'outbound_payment_method_line_ids': [90]}],
                          ('account.payment.method.line', 'search_read'): [{'id': 90, 'payment_account_id': cuenta_del_metodo}]})
        with mock.patch.object(conc, 'get_account_id', lambda o, c: 6):
            return conc.catalogos(odoo)

    def test_metodo_saliente_con_la_cuenta_puente(self):
        self.assertEqual(self.catalogos([6, 'x'])['metodo'], 90)
        for mala in (False, [7, 'x']):
            with self.assertRaises(Exception):
                self.catalogos(mala)

    def test_valida_los_diarios_aunque_no_haya_nc(self):
        with mock.patch.multiple(conc, validar_entorno=mock.DEFAULT, get_db_connection=mock.DEFAULT, leer=lambda *a: [],
                                 OdooModelProxy=mock.DEFAULT, catalogos=mock.DEFAULT) as m:
            conc.run()
        self.assertTrue(m['catalogos'].called)


class Retornos(unittest.TestCase):
    def correr(self, tipo, abiertas):
        """Una SO con un retorno que ya tiene su AUTORET publicado."""
        fila = {'orden': '58', 'so': 'SO1', 'nc': 'RDEV/1', 'fecha': datetime(2026, 12, 1), 'motivo': 'x', 'tipo': tipo}
        odoo = OdooFalso({('sale.order', 'search_read'): [{'id': 1, 'name': 'SO1', 'partner_id': [1, 'x'], 'channel_order_reference': '58'}],
                          ('res.company', 'search_read'): [{'fiscalyear_lock_date': False, 'sale_lock_date': False}],
                          ('account.journal', 'search'): [11],
                          ('stock.picking', 'search_read'): [{'id': 2, 'name': 'WH/DEV/1', 'date_done': '2026-12-02'}],
                          ('account.move', 'search_read'): [{'ref': 'AUTORET:WH/DEV/1'}],
                          ('account.move.line', 'search_count'): abiertas,
                          ('account.move.line', 'search_read'): [{'id': 5, 'product_id': [1, 'A'], 'credit': 10.0, 'reconciled': False,
                                                                  'amount_residual': -10.0, 'date': '2026-12-02'}]})
        with mock.patch.multiple(ret, validar_entorno=mock.DEFAULT, get_db_connection=mock.DEFAULT, leer=lambda *a: [fila],
                                 OdooModelProxy=lambda: odoo, get_account_id=lambda o, c: 1, DRY_RUN=False,
                                 ligar_con_nc=lambda *a: 0.0, reclasificar=mock.DEFAULT, escribir_csv=mock.DEFAULT) as m:
            m['reclasificar'].return_value = 'ok'
            ret.run()
        causas = [p['causa'] for c in m['escribir_csv'].call_args_list for p in c[0][3]]
        return m['reclasificar'].call_count, causas

    # Punto 7
    def test_autoret_sin_conciliar_se_retoma(self):
        self.assertEqual(self.correr('B', 1), (1, []))
        self.assertEqual(self.correr('B', 0), (0, []))

    # Punto 10
    def test_retorno_de_una_bonificacion_sale_en_el_reporte(self):
        self.assertEqual(self.correr('C', 0), (0, ['RETORNO_DE_BONIFICACION']))

    def test_diferencia_de_costo(self):
        cfg, so = {'205': 1, '501': 2, 'diario': 3}, {'name': 'SO1', 'partner_id': [1, 'x']}
        for residuo, queda, asientos in ((0.80, 0.0, 1), (575.85, 575.85, 0)):
            odoo = OdooFalso({('account.move.line', 'read'): [{'id': 1, 'amount_residual': residuo, 'reconciled': False}],
                              ('account.move', 'create'): 9, ('account.move', 'read'): [{'state': 'posted'}],
                              ('account.move.line', 'search'): [4]})
            self.assertEqual(ret.cerrar_centavos(odoo, cfg, [1], 'WH/DEV/1', so, '2026-12-01'), queda)
            self.assertEqual(odoo.escrituras.count(('account.move', 'create')), asientos)


class Migracion(unittest.TestCase):
    # Punto 14: lo que hay hoy en produccion se conserva, en orden, y solo se agrega uno.
    HOY = ['ORDER_CANCELLED', 'CLAIM', 'DISPUTE', 'AUTOMATIC_RETURN', 'MP_REFUND', 'AMZ_REFUND', 'WM_RETURN']

    def test_conserva_los_valores_de_produccion(self):
        with open(os.path.join('migrations', '001_mkp_refunds_source_event.sql'), encoding='utf8') as fh:
            sql = ' '.join(l for l in fh if not l.startswith('--'))
        alters = [a for a in sql.split(';') if a.strip()]
        self.assertEqual(len(alters), 2)
        for a in alters:
            self.assertEqual(re.findall(r"'(\w+)'", a), self.HOY + ['MKP_REFUND'])
            self.assertRegex(' '.join(a.split()), r"\) NOT NULL, ALGORITHM=INSTANT$")


if __name__ == '__main__':
    unittest.main()