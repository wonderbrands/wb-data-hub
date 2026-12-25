"""
test_mkp_nc.py
--------------
Pruebas de las NC de TikTok y Coppel con datos simulados: sin red, sin Odoo y sin
MySQL. Correr: python -m unittest test_mkp_nc
"""
import os
import unittest
import importlib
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
    return {'orden': '58', 'devolucion': '40', 'ref': 'AUTONC:58:40', 'tipo': tipo, 'importe': round(producto + envio, 2),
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


class Clasificador(unittest.TestCase):
    SO = [{'name': 'SO1', 'state': 'sale', 'id_odoo': 1, 'con_factura': True}]

    def tipo(self, entera=True, salida=True, retorno=False, so=None, evento='MKP_REFUND', **raw):
        r = {'source_event': evento, 'devolucion': '40',
             'raw': dict({'estado': 'REEMBOLSADA', 'motivo': 'Defective item', 'lineas': [{'entera': entera}]}, **raw)}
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
        # Yuju cancelo una y creo otra: vale la vigente.
        dos[0]['state'] = 'cancel'
        self.assertEqual(self.tipo(so=dos)[:2], ('CLASSIFIED', 'B'))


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
        r = devolucion('B', [], pagado=0)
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
        self.assertEqual(e.exception.status, 'ERROR')
        self.assertEqual(odoo.escrituras.count(('account.move', 'create')), 1)

    def test_borrador_con_otro_total_se_borra_y_no_se_publica(self):
        odoo = OdooFalso({('account.move', 'create'): 9, ('account.move', 'read'): [{'amount_total': 50.0}],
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
        odoo = OdooFalso({('sale.order', 'search_read'): [so],
                          ('account.move.line', 'search_read'): lambda a: [linea(10, 'A', 1, 100.0)] if ('display_type', '=', 'product') in a[0] else []})
        with mock.patch.object(loader, 'buscar_nc', buscar), mock.patch.object(loader, 'DRY_RUN', False), \
             mock.patch.object(loader, 'documentos_de_so', lambda *a: ([factura(100.0)], [])), \
             mock.patch.object(loader, 'impuesto_de', lambda *a: INCLUIDO), mock.patch.object(loader, 'revisar_cxc'), \
             self.assertRaises(loader.NoEmitir) as e:
            loader.procesar(odoo, r, CAT, {})
        self.assertEqual((e.exception.status, e.exception.causa.split(':')[0]), ('CLASSIFIED', 'SIN_REVALIDAR'))
        self.assertEqual(odoo.escrituras, [])

    def test_tipo_se_confirma_con_la_salida_de_odoo(self):
        so = {'id': 1, 'name': 'SO1', 'state': 'cancel', 'team_id': [33, 'T'], 'invoice_ids': [1], 'effective_date': '2026-12-01'}
        r = dict(devolucion('A', [('A', 1, 100.0)]), so='SO1')
        with self.assertRaises(loader.NoEmitir) as e:
            loader.procesar(OdooFalso({('sale.order', 'search_read'): [so]}), r, CAT, {})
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


class Retornos(unittest.TestCase):
    def test_diferencia_de_costo(self):
        cfg, so = {'205': 1, '501': 2, 'diario': 3}, {'name': 'SO1', 'partner_id': [1, 'x']}
        for residuo, queda, asientos in ((0.80, 0.0, 1), (575.85, 575.85, 0)):
            odoo = OdooFalso({('account.move.line', 'read'): [{'id': 1, 'amount_residual': residuo, 'reconciled': False}],
                              ('account.move', 'create'): 9, ('account.move', 'read'): [{'state': 'posted'}],
                              ('account.move.line', 'search'): [4]})
            self.assertEqual(ret.cerrar_centavos(odoo, cfg, [1], 'WH/DEV/1', so, '2026-12-01'), queda)
            self.assertEqual(odoo.escrituras.count(('account.move', 'create')), asientos)


if __name__ == '__main__':
    unittest.main()
