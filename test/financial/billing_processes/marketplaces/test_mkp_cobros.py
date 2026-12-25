"""
test_mkp_cobros.py
------------------
Pruebas de los cobros de TikTok y Coppel (_mkp_cobros, 02, 03 y 04) con datos
simulados. No toca Odoo, MySQL, Drive ni Slack: la red esta bloqueada. Odoo es
una clase en memoria a la que se le inyectan fallos.

    ..\\..\\..\\..\\.venv\\Scripts\\python.exe test_mkp_cobros.py
"""
import os
import re
import sys
import json
import shutil
import socket
import sqlite3
import logging
import tempfile
import unittest
import subprocess
import importlib.util
import xmlrpc.client
from collections import Counter
from datetime import date, datetime

AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.abspath(os.path.join(AQUI, *['..'] * 4))
for _k in ('ODOO_URL', 'DB_HOST', 'ODOO_TEST_URL'):
    os.environ[_k] = 'https://simulado.invalid'
os.environ.update(SLACK_WEBHOOK='', MKP_COBROS_DESDE='2026-12-01', MKP_COBROS_DRY_RUN='0')
sys.path.insert(0, AQUI)
sys.dont_write_bytecode = True


def _sin_red(*a, **k):
    raise AssertionError('Una prueba intento usar la red')


socket.socket.connect = _sin_red
socket.create_connection = _sin_red


def cargar(mkp, entorno='staging'):
    """(comun, cobros, miner, loader) con MKP y entorno: se fijan al importar."""
    os.environ.update(MKP=mkp, MKP_ENTORNO=entorno)
    for m in ('_mkp_common', '_mkp_cobros'):
        sys.modules.pop(m, None)
    mods = []
    for archivo in ('_mkp_common', '_mkp_cobros', '03_mkp_miner_cobros', '04_mkp_loader_cobros'):
        spec = importlib.util.spec_from_file_location(archivo, os.path.join(AQUI, archivo + '.py'))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[archivo] = mod
        spec.loader.exec_module(mod)
        mods.append(mod)
    return mods


TK = cargar('TIKTOK')
TK_PROD = cargar('TIKTOK', 'prod')
CP = cargar('COPPEL')


def cargar_02(entorno):
    cargar('COPPEL', entorno)
    spec = importlib.util.spec_from_file_location('c02', os.path.join(AQUI, '02_mkp_carga_pagos_coppel.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


C02, C02_PRUEBAS = cargar_02('prod'), cargar_02('staging')
logging.disable(logging.CRITICAL)

CXC, PUENTE, CENTAVOS, CUPON, IVA = 11, 3010, 704, 403, 208
CTX = {'cxc': CXC, 'puente': PUENTE, 'centavos': CENTAVOS, 'cupon': CUPON, 'iva_cobrado': IVA,
       'diario': 239, 'metodo': 89, 'bloqueo': ''}


class Odoo:
    """Lo minimo que usa 04. fallo = {'modelo.metodo': excepcion}; con
    despues=True la escritura SI se guarda y se pierde la respuesta."""

    def __init__(self, total=1000.0, al_cobro=True):
        self.factura = dict(fac(total))
        self.pagos, self.moves, self.wiz, self.escrituras = [], [], {}, []
        self.al_cobro, self.fallo, self.despues = al_cobro, {}, False
        self.con_cbmx, self.mover_fecha, self.mover_asiento, self.bloqueo = al_cobro, None, None, False

    def execute_kw(self, modelo, metodo, args, kwargs=None):
        clave = f'{modelo}.{metodo}'
        exc = self.fallo.get(clave)
        if exc and not self.despues:
            raise exc
        r = getattr(self, clave.replace('.', '_'))(args, kwargs or {})
        if exc:
            raise exc
        return r

    def account_payment_search_read(self, args, kw):
        memos = next(c[2] for c in args[0] if c[0] == 'memo')
        return [dict(p) for p in self.pagos if p['memo'] in memos and p['state'] != 'canceled']

    def res_company_search_read(self, args, kw):
        return [{c: self.bloqueo if c == 'user_tax_lock_date' else '1-01-01' for c in kw['fields']}]

    def account_move_read(self, args, kw):
        if args[0][0] >= 5000:
            return [dict(m) for m in self.moves if m['id'] == args[0][0]]
        return [dict(self.factura)]

    def account_payment_register_create(self, args, kw):
        self.wiz = args[0]
        return 1

    def account_payment_register_action_create_payments(self, args, kw):
        w = self.wiz
        self.escrituras.append('pago')
        resto = 0.0 if w.get('writeoff_account_id') else round(self.factura['amount_residual'] - w['amount'], 2)
        saldado = round(self.factura['amount_residual'] - resto, 2)
        lineas = [(PUENTE, w['amount'], 0), (CXC, 0, saldado)]
        dif = round(w['amount'] - saldado, 2)
        if dif:
            lineas.append((w['writeoff_account_id'], max(-dif, 0), max(dif, 0)))
        self.factura['amount_residual'] = resto
        self.pagos.append({'id': len(self.pagos) + 1, 'name': f'PTTK/{len(self.pagos) + 1}',
                           'memo': w['communication'], 'amount': w['amount'], 'state': 'paid',
                           'date': self.mover_fecha or w['payment_date'], 'move_id': [self._move(lineas, state='posted',
                                                  date=self.mover_asiento or w['payment_date']), '']})

    def _move(self, lineas, **k):
        self.moves.append(dict(k, id=5000 + len(self.moves), lineas=lineas))
        return self.moves[-1]['id']

    def account_move_create(self, args, kw):
        v = args[0][0] if isinstance(args[0], list) else args[0]
        self.escrituras.append('cupon')
        return self._move([(l[2]['account_id'], l[2]['debit'], l[2]['credit']) for l in v['line_ids']],
                          ref=v['ref'], state='draft', name='TTK/1', date=v['date'])

    def account_move_action_post(self, args, kw):
        next(m for m in self.moves if m['id'] == args[0][0])['state'] = 'posted'

    def account_move_search_read(self, args, kw):
        ref = next(c[2] for c in args[0] if c[0] == 'ref')
        return [dict(m) for m in self.moves if m.get('ref') == ref]

    def account_move_line_search_read(self, args, kw):
        m = next(m for m in self.moves if m['id'] == args[0][0][2])
        return [{'account_id': [c, ''], 'debit': d, 'credit': h} for c, d, h in m['lineas']]

    def account_move_search_count(self, args, kw):
        return int(self.con_cbmx)

    def account_move_line_search_count(self, args, kw):
        return int(self.al_cobro)

    def account_move_message_post(self, args, kw):
        return 1


def fac(total=1000.0, saldo=None, **k):
    return dict({'id': 1, 'name': 'INV/1', 'state': 'posted', 'ref': 'AUTOINV:SO1', 'invoice_origin': 'SO1',
                 'amount_total': total, 'amount_residual': total if saldo is None else saldo,
                 'payment_state': 'not_paid', 'l10n_mx_edi_cfdi_uuid': 'U', 'l10n_mx_edi_cfdi_sat_state': 'valid',
                 'cuentas': {(CXC, '105.01.011 TIKTOK')}, 'nc': 0.0}, **k)


def dato(cupon=0.0, envio=0.0, **k):
    return dict({'sos': {'SO1'}, 'cupon': cupon, 'envio': envio, 'sin_orden': False, 'cobros': [],
                 'reembolsos': {}, 'devoluciones': []}, **k)


def fila(monto=1000.0, pid='S1:O1'):
    return {'id': 7, 'mkp_order_id': 'O1', 'payment_id': pid, 'amount': monto,
            'date_released': datetime(2026, 12, 7, 1, 0), 'status': 'PENDING'}


def pago(oid, monto, dia, pid=None):
    f = datetime.combine(dia, datetime.min.time())
    return {'order_id': oid, 'payment_id': pid or f'{dia}:{oid}', 'amount': monto, 'fecha': f}


class Clasificacion(unittest.TestCase):
    D = date(2026, 12, 1)

    def test_antes_del_arranque_no_se_siembra(self):
        r = CP[1].clasificar([pago('A', 10, date(2026, 11, 24)), pago('B', 10, self.D)], self.D)
        self.assertEqual([(f['order_id'], f['status']) for f in r], [('B', 'PENDING')])

    def test_segundo_pago_con_el_primero_antes_del_arranque(self):
        r = CP[1].clasificar([pago('A', 10, date(2026, 11, 24)), pago('A', 10, date(2026, 12, 8))], self.D)
        self.assertEqual([f['status'] for f in r], ['PAGO_DOBLE'])
        self.assertIn('2026-11-24', r[0]['nota'])

    def test_pago_doble_en_el_mismo_corte(self):
        r = CP[1].clasificar([pago('A', 10, self.D, 'x:A:2'), pago('A', 10, self.D, 'x:A')], self.D)
        self.assertEqual([(f['payment_id'], f['status']) for f in r], [('x:A', 'PENDING'), ('x:A:2', 'PAGO_DOBLE')])

    def test_reembolso(self):
        r = CP[1].clasificar([pago('A', 10, self.D), pago('A', -10, date(2026, 12, 8))], self.D)
        self.assertEqual([f['status'] for f in r], ['PENDING', 'DEVOLUCION'])

    def test_cortes_faltantes(self):
        f = CP[1].cortes_faltantes({date(2026, 12, 8)}, self.D, date(2026, 12, 24))
        self.assertEqual(f, [date(2026, 12, 1), date(2026, 12, 16)])     # el 24 aun esta en plazo

    def test_arranque_obligatorio(self):
        previo, CP[1].COBROS_DESDE = CP[1].COBROS_DESDE, ''
        try:
            self.assertRaises(Exception, CP[1].primer_dia)
        finally:
            CP[1].COBROS_DESDE = previo

    def test_memo(self):
        self.assertEqual(CP[1].memo_de('2026-12-01:1-A'), 'CPL 2026-12-01:1-A')
        self.assertEqual(TK[1].memo_de('S:O'), 'TTK S:O')


class Cur:
    """Cursor que devuelve una respuesta por consulta."""

    def __init__(self, *r):
        self.r = list(r)

    def execute(self, *a):
        pass

    def fetchall(self):
        return self.r.pop(0)


class Fuentes(unittest.TestCase):
    def st(self, **k):
        return dict({'id': 'S', 'seller_name': 'T', 'payment_status': 'PAID', 'revenue_amount': 100,
                     'payment_time': datetime(2026, 12, 2, 3), 'statement_time': datetime(2026, 12, 1)}, **k)

    def leer(self, st, tx=None):
        return TK[1].leer_tiktok(Cur([st], tx or [{'statement_id': 'S', 'order_id': 'O', 'venta': 100, 'envio': 20}]),
                                 date(2026, 12, 1))

    def test_tiktok_suma_envio_y_pasa_a_hora_cdmx(self):
        p = self.leer(self.st())[0]
        self.assertEqual((p[0]['amount'], p[0]['fecha']), (120, datetime(2026, 12, 1, 21)))

    def test_statement_incompleto_no_se_cobra(self):
        p, avisos, _ = self.leer(self.st(revenue_amount=150))
        self.assertEqual(p, [])
        self.assertIn('Data los complete', avisos[0])

    def test_sin_depositar_no_se_cobra(self):
        p, _, notas = self.leer(self.st(payment_status='PROCESSING'))
        self.assertEqual((p, len(notas)), ([], 1))

    def test_pagado_sin_fecha_no_se_cobra(self):
        self.assertEqual(self.leer(self.st(payment_time=None))[0], [])

    def test_coppel_solo_ventas_y_devoluciones(self):
        c = date(2026, 12, 1)
        r = [dict(fecha_corte=c, pedido='A', tipo=t, seq=s, imp_contado=m, total_a_pagar=-5, archivo='x')
             for t, s, m in (('VENTA', 1, 10), ('VENTA', 2, 10), ('DEVOLUCION', 1, -10), ('EXCEDENTE_RET3', 1, 0))]
        p, _, notas = CP[1].leer_coppel(Cur(r), c)
        self.assertEqual([x['payment_id'] for x in p], ['2026-12-01:A', '2026-12-01:A:2', '2026-12-01:A:DEV'])
        self.assertIn('EXCEDENTE_RET3', notas[0])


class Miner(unittest.TestCase):
    def cambio(self, estado, monto=10, nuevo='PENDING', nota=None):
        return TK[2].decidir_cambio({'status': estado, 'amount': 10, 'error_log': nota}, {'amount': monto, 'status': nuevo})

    def test_aplicado_nunca_se_reabre(self):
        self.assertEqual(self.cambio('ODOO_PAID'), 'nada')
        self.assertEqual(self.cambio('ODOO_PAID', 12), 'avisar')

    def test_en_manos_del_loader_no_se_toca(self):
        for e in ('PROCESSING', 'COBRO_INCIERTO', 'COBRO_REVISAR'):
            self.assertEqual(self.cambio(e, 12), 'nada')

    def test_abierta_se_refresca(self):
        self.assertEqual(self.cambio('PENDING', 12), 'actualizar')
        self.assertEqual(self.cambio('MONTO_DIFF', 12), 'actualizar')
        self.assertEqual(self.cambio('MONTO_DIFF'), 'nada')

    def test_doble_que_marco_el_loader_no_vuelve_a_pendiente(self):
        self.assertEqual(self.cambio('PAGO_DOBLE', nota='La orden ya se cobro con S0:O1.'), 'nada')

    def test_doble_que_marco_el_miner_se_reabre_si_se_retira_el_primero(self):
        c1, c2 = date(2026, 12, 1), date(2026, 12, 8)
        pagos = [pago('A', 10, c1), pago('A', 10, c2)]
        doble = CP[1].clasificar(pagos, c1)[1]
        ya = {'status': 'PAGO_DOBLE', 'amount': 10, 'error_log': doble['nota']}
        self.assertEqual(CP[2].decidir_cambio(ya, doble), 'nada')                          # siguen los dos
        self.assertEqual(CP[2].decidir_cambio(ya, CP[1].clasificar(pagos[1:], c1)[0]), 'actualizar')


class Decision(unittest.TestCase):
    def rechazo(self, estado, texto, f=None, facturas=None, d=None, mod=TK):
        with self.assertRaises(mod[3].NoAplicar) as e:
            mod[3].decidir(f or fila(), d or dato(), [fac()] if facturas is None else facturas, CXC)
        self.assertEqual(e.exception.estado, estado)
        self.assertIn(texto, str(e.exception))

    def ok(self, monto, total, **k):
        r = TK[3].decidir(fila(monto), dato(**k), [fac(total)], CXC)
        return r['pago'], r['centavos'], r['cupon']

    def test_exacto(self):
        self.assertEqual(self.ok(1000, 1000), (1000, 0, 0))

    def test_centavos_hasta_un_peso(self):
        self.assertEqual(self.ok(1000.44, 1000), (1000.44, 0.44, 0))
        self.assertEqual(self.ok(999, 1000), (999, -1, 0))
        self.rechazo('MONTO_DIFF', 'PAGADO_DE_MAS', fila(1001.01))
        self.rechazo('MONTO_DIFF', 'PAGADO_DE_MENOS', fila(998.99))

    def test_cupon(self):
        self.assertEqual(self.ok(729, 656.10, cupon=72.90), (656.10, 0, 72.90))

    def test_cupon_facturado_se_retiene_o_se_aplica(self):
        self.rechazo('MONTO_DIFF', 'CUPON_FACTURADO', d=dato(cupon=50))
        TK[3].CUPON_FACTURADO = 'aplicar'
        try:
            self.assertEqual(self.ok(1000, 1000, cupon=50), (1000, 0, 0))
        finally:
            TK[3].CUPON_FACTURADO = 'retener'

    def test_envio_no_facturado(self):
        self.rechazo('MONTO_DIFF', 'ENVIO_NO_FACTURADO', fila(1199), d=dato(envio=199))

    def test_sin_so_sin_factura_y_borrador(self):
        self.rechazo('NO_INVOICE', 'Sin SO', d=dato(sos=set()))
        self.rechazo('NO_INVOICE', 'Sin factura', facturas=[])
        self.rechazo('NO_INVOICE', 'borrador', facturas=[fac(state='draft', name=False)])

    def test_varias_global_y_cancelada(self):
        self.rechazo('FACTURA_REVISAR', 'VARIAS', facturas=[fac(), fac(id=2)])
        self.rechazo('FACTURA_REVISAR', 'GLOBAL', facturas=[fac(invoice_origin='SO1, SO2')])
        self.rechazo('FACTURA_REVISAR', 'SAT', facturas=[fac(l10n_mx_edi_cfdi_sat_state='cancelled')])

    def test_refacturada_se_cobra_la_vigente(self):
        original = fac(saldo=0, payment_state='reversed')
        d = TK[3].decidir(fila(), dato(), [original, fac(id=2, name='INV/2')], CXC)
        self.assertEqual(d['factura']['name'], 'INV/2')

    def test_otra_cuenta_por_cobrar(self):
        self.rechazo('CXC_INCORRECTA', '105.01.001', facturas=[fac(cuentas={(1, '105.01.001 CLIENTES')})])
        self.rechazo('CXC_INCORRECTA', '105.01.001',
                     facturas=[fac(cuentas={(1, '105.01.001 CLIENTES'), (CXC, '105.01.011')})])

    def test_sin_cfdi_solo_se_exige_en_produccion(self):
        sin = [fac(l10n_mx_edi_cfdi_uuid=False)]
        self.assertTrue(TK[3].decidir(fila(), dato(), sin, CXC))
        self.rechazo('NO_INVOICE', 'FACTURA_SIN_CFDI', facturas=sin, mod=TK_PROD)

    def test_con_nota_de_credito(self):
        self.rechazo('ALREADY_PAID', 'reversed', facturas=[fac(saldo=0, payment_state='reversed')])
        self.rechazo('FACTURA_REVISAR', 'CON_ABONOS', facturas=[fac(saldo=600)])

    def test_segundo_pago_no_se_aplica_aunque_haya_saldo(self):
        self.rechazo('PAGO_DOBLE', 'S0:O1', d=dato(cobros=['S0:O1']))

    def test_orden_desconocida(self):
        self.rechazo('MONTO_DIFF', 'SIN_ORDEN', d=dato(sin_orden=True))


class Aplicacion(unittest.TestCase):
    def correr(self, odoo, monto=1000.0, d=None, facturas=None, mod=TK):
        pagos = [p for p in odoo.pagos if p['state'] != 'canceled']
        lectura = [dict(odoo.factura)] if facturas is None else facturas
        return mod[3].procesar_seguro(odoo, CTX, fila(monto), d or dato(), lectura, pagos)[:2]

    def test_exacto(self):
        o = Odoo()
        self.assertEqual(self.correr(o)[0], 'ODOO_PAID')
        self.assertEqual(o.pagos[0]['memo'], 'TTK S1:O1')
        self.assertEqual(o.pagos[0]['date'], '2026-12-07')
        self.assertEqual(o.escrituras, ['pago'])

    def test_centavos_van_a_su_cuenta(self):
        for monto, linea in ((1000.44, (CENTAVOS, 0, 0.44)), (999.6, (CENTAVOS, 0.4, 0))):
            o = Odoo()
            self.assertEqual(self.correr(o, monto)[0], 'ODOO_PAID')
            self.assertIn(linea, o.moves[0]['lineas'])

    def test_cupon_en_asiento_aparte(self):
        o = Odoo(656.10)
        self.assertEqual(self.correr(o, 729, dato(cupon=72.90))[0], 'ODOO_PAID')
        self.assertEqual(o.moves[1]['lineas'], [(PUENTE, 72.90, 0.0), (CUPON, 0.0, 62.84), (IVA, 0.0, 10.06)])
        self.assertEqual(o.moves[1]['ref'], 'AUTOCUPON:S1:O1')

    def test_repetir_no_duplica(self):
        o = Odoo(656.10)
        self.correr(o, 729, dato(cupon=72.90))
        self.assertEqual(self.correr(o, 729, dato(cupon=72.90))[0], 'ODOO_PAID')
        self.assertEqual(o.escrituras, ['pago', 'cupon'])

    def test_respuesta_perdida_no_se_paga_dos_veces(self):
        o = Odoo()
        o.fallo = {'account.payment.register.action_create_payments': TK[0].OdooWriteUncertain('502')}
        o.despues = True
        self.assertEqual(self.correr(o)[0], 'COBRO_INCIERTO')
        o.fallo = {}
        self.assertEqual(self.correr(o)[0], 'ODOO_PAID')
        self.assertEqual(o.escrituras, ['pago'])

    def test_502_sin_guardar_se_vuelve_a_aplicar(self):
        o = Odoo()
        o.fallo = {'account.payment.register.action_create_payments': TK[0].OdooWriteUncertain('502')}
        self.assertEqual(self.correr(o)[0], 'COBRO_INCIERTO')
        o.fallo = {}
        self.assertEqual(self.correr(o)[0], 'ODOO_PAID')
        self.assertEqual(o.escrituras, ['pago'])

    def test_cupon_que_falta_se_completa_sin_volver_a_pagar(self):
        for metodo in ('account.move.create', 'account.move.action_post'):
            o = Odoo(656.10)
            o.fallo = {metodo: xmlrpc.client.Fault(1, 'no')}
            self.assertEqual(self.correr(o, 729, dato(cupon=72.90))[0], 'ERROR')
            o.fallo = {}
            self.assertEqual(self.correr(o, 729, dato(cupon=72.90))[0], 'ODOO_PAID')
            self.assertEqual(o.escrituras, ['pago', 'cupon'])

    def test_si_falla_la_busqueda_del_memo_no_se_escribe(self):
        o = Odoo()
        o.fallo = {'account.payment.search_read': OSError('red')}
        self.assertEqual(self.correr(o)[0], 'COBRO_INCIERTO')
        self.assertEqual(o.escrituras, [])

    def test_pago_que_aparece_durante_la_corrida(self):
        o = Odoo()
        o.pagos.append({'id': 1, 'name': 'P', 'memo': 'TTK S1:O1', 'amount': 1000, 'state': 'paid',
                        'date': '2026-12-07', 'move_id': [1, '']})
        r = TK[3].procesar_seguro(o, CTX, fila(), dato(), [dict(o.factura)], [])
        self.assertEqual((r[0], o.escrituras), ('ERROR', []))

    def test_saldo_que_cambia_durante_la_corrida(self):
        o = Odoo()
        o.factura['amount_residual'] = 400.0
        self.assertEqual(self.correr(o, facturas=[fac()])[0], 'ERROR')
        self.assertEqual(o.escrituras, [])

    def test_periodo_cerrado_que_mueve_la_fecha(self):
        o = Odoo()
        o.mover_fecha = '2027-01-01'
        estado, nota = self.correr(o)
        self.assertEqual(estado, 'COBRO_REVISAR')
        self.assertIn('2027-01-01', nota)

    def test_traslado_de_iva(self):
        o = Odoo(al_cobro=True)
        o.con_cbmx = False
        self.assertEqual(self.correr(o)[0], 'COBRO_REVISAR')
        self.assertEqual(self.correr(Odoo(al_cobro=False))[0], 'ODOO_PAID')      # impuesto 38 del 1a1

    def test_dos_pagos_con_el_mismo_memo(self):
        o = Odoo()
        o.pagos = [{'id': i, 'name': f'P{i}', 'memo': 'TTK S1:O1', 'amount': 1000, 'state': 'paid',
                    'date': '2026-12-07', 'move_id': [1, '']} for i in (1, 2)]
        self.assertEqual(self.correr(o)[0], 'COBRO_REVISAR')

    def test_cancelado_se_reaplica(self):
        o = Odoo()
        self.correr(o)
        o.pagos[0]['state'], o.factura['amount_residual'] = 'canceled', 1000.0
        self.assertEqual(self.correr(o)[0], 'ODOO_PAID')
        self.assertEqual(Counter(p['state'] for p in o.pagos), {'canceled': 1, 'paid': 1})

    def test_en_seco_no_escribe(self):
        TK[3].DRY_RUN = True
        try:
            o = Odoo()
            self.assertIn('SE APLICARIA', self.correr(o)[1])
            self.assertEqual(o.escrituras, [])
        finally:
            TK[3].DRY_RUN = False


class Corrida(unittest.TestCase):
    """run() con la base simulada: tope, detencion y pago doble en el lote."""

    def correr(self, filas, odoo, tope=20, sin_factura=False, abiertos=(), slack=None, notas=None):
        L, cerradas = TK[3], []

        class Db:
            def cursor(self, **k): return self
            def commit(self): pass
            def close(self): pass
        cambios = {'validar_entorno': lambda: None, 'OdooModelProxy': lambda: odoo,
                   'cargar_contexto': lambda o: CTX, 'get_db_connection': Db,
                   'reabrir_cancelados': lambda o, d: [], 'leer_cola': lambda c, d: filas,
                   'tomar': lambda d, f: True, 'leer_abiertos': lambda c, d: list(abiertos),
                   'notify_slack': (slack if slack is not None else []).append,
                   'cerrar': lambda d, f, e, n: (cerradas.append((f['payment_id'], e)),
                                                 (notas if notas is not None else []).append(n)),
                   'leer_mysql': lambda c, l: {f['mkp_order_id']: dato() for f in l},
                   'leer_facturas': lambda o, d: {k: [] if sin_factura else [fac()] for k in d},
                   'MAX_COBROS': tope}
        previos = {k: getattr(L, k) for k in cambios}
        for k, v in cambios.items():
            setattr(L, k, v)
        try:
            L.run()
        except Exception as e:
            cerradas.append(str(e)[:20])
        finally:
            for k, v in previos.items():
                setattr(L, k, v)
        return cerradas

    def test_tres_fallos_seguidos_detienen(self):
        o = Odoo()
        o.fallo = {'account.payment.register.create': xmlrpc.client.Fault(1, 'no')}
        r = self.correr([dict(fila(pid=f'S:{i}'), mkp_order_id=str(i)) for i in range(6)], o)
        self.assertEqual(len([x for x in r if isinstance(x, tuple)]), 3)
        self.assertTrue(r[-1].startswith('3 fallos'))

    def test_las_esperas_no_detienen(self):
        r = self.correr([dict(fila(pid=f'S:{i}'), mkp_order_id=str(i)) for i in range(6)], Odoo(), sin_factura=True)
        self.assertEqual([e for _, e in r], ['NO_INVOICE'] * 6)

    def test_tope_y_segundo_pago_de_la_orden(self):
        r = self.correr([fila(pid='S1:O1'), fila(pid='S2:O1')], Odoo())
        self.assertEqual([e for _, e in r], ['ODOO_PAID', 'PAGO_DOBLE'])
        r = self.correr([fila(pid='S1:O1'), fila(pid='S2:O1')], Odoo(), tope=1)
        self.assertEqual(r, [('S1:O1', 'ODOO_PAID')])


class PeriodoCerrado(unittest.TestCase):
    def correr(self, o, **k):
        return Aplicacion().correr(o, **k)

    def test_no_se_paga_y_la_fila_espera(self):
        for bloqueo in ('2026-12-07', '2026-12-31'):
            o = Odoo()
            o.bloqueo = bloqueo
            estado, nota = self.correr(o)
            self.assertEqual((estado, o.escrituras), ('PERIODO_CERRADO', []))
            self.assertIn(bloqueo, nota)
        self.assertIn('PERIODO_CERRADO', TK[1].ESPERA_CORTA)

    def test_abierto_si_paga(self):
        o = Odoo()
        o.bloqueo = '2026-12-06'
        self.assertEqual(self.correr(o)[0], 'ODOO_PAID')

    def test_si_no_se_pueden_leer_los_bloqueos_no_se_escribe(self):
        o = Odoo()
        o.fallo = {'res.company.search_read': OSError('red')}
        self.correr(o)
        self.assertEqual(o.escrituras, [])

    def test_asiento_en_otra_fecha_aunque_el_pago_diga_la_correcta(self):
        o = Odoo()
        o.mover_asiento = '2027-01-02'
        estado, nota = self.correr(o)
        self.assertEqual(estado, 'COBRO_REVISAR')
        self.assertIn('2027-01-02', nota)

    def test_cupon_en_otra_fecha(self):
        o = Odoo(656.10)
        crear = o.account_move_create
        o.account_move_create = lambda a, k: (crear(a, k), o.moves[-1].update(date='2027-01-02'), o.moves[-1]['id'])[2]
        self.assertEqual(self.correr(o, monto=729, d=dato(cupon=72.90))[0], 'COBRO_REVISAR')

    def test_se_cierra_entre_el_pago_y_el_cupon(self):
        o = Odoo(656.10)
        o.fallo = {'account.move.create': xmlrpc.client.Fault(1, 'no')}
        self.correr(o, monto=729, d=dato(cupon=72.90))
        o.fallo, o.bloqueo = {}, '2026-12-31'
        self.assertEqual(self.correr(o, monto=729, d=dato(cupon=72.90))[0], 'PERIODO_CERRADO')
        self.assertEqual(o.escrituras, ['pago'])

    def test_un_cobro_completo_se_cierra_aunque_el_periodo_ya_no_este_abierto(self):
        o = Odoo(656.10)
        self.correr(o, monto=729, d=dato(cupon=72.90))
        o.bloqueo = '2026-12-31'
        self.assertEqual(self.correr(o, monto=729, d=dato(cupon=72.90))[0], 'ODOO_PAID')


class Retomar(unittest.TestCase):
    def cupon_pendiente(self, facturas=None, despues=72.90):
        o = Odoo(656.10)
        o.fallo = {'account.move.create': xmlrpc.client.Fault(1, 'no')}
        lectura = lambda: None if facturas is None else facturas + [dict(o.factura)]
        a = Aplicacion()
        self.assertEqual(a.correr(o, 729, dato(cupon=72.90), lectura())[0], 'ERROR')
        o.fallo = {}
        return a.correr(o, 729, dato(cupon=despues), lectura()), o

    def test_cupon_que_cambia_entre_intentos(self):
        for despues in (36.45, 0.0):
            (estado, nota), o = self.cupon_pendiente(despues=despues)
            self.assertEqual((estado, o.escrituras), ('COBRO_REVISAR', ['pago']))
            self.assertIn('72.90', nota)

    def test_refacturada(self):
        original = fac(656.10, saldo=0, payment_state='reversed', id=9, name='INV/9')
        (estado, _), o = self.cupon_pendiente(facturas=[original])
        self.assertEqual((estado, o.escrituras), ('ODOO_PAID', ['pago', 'cupon']))


class ReembolsoEnLaLiquidacion(unittest.TestCase):
    """587172470412707373: factura 2,639.00, cupon 30.00; TikTok desconto 266.90
    (263.90 del cliente y 3.00 de cupon) y pago 2,402.10."""
    DEV = (263.90, 0.0, 3.0)

    def dato(self, **k):
        return dato(**dict({'cupon': 30.0, 'reembolsos': {'S1:O1': 266.90}, 'devoluciones': [self.DEV]}, **k))

    def decidir(self, saldo=2375.10, nc=263.90, **k):
        f = fac(2639.0, saldo=saldo, nc=nc, payment_state='partial')
        return TK[3].decidir(fila(2402.10), self.dato(**k), [f], CXC)

    def rechazo(self, texto, **k):
        with self.assertRaises(TK[3].NoAplicar) as e:
            self.decidir(**k)
        self.assertIn(texto, str(e.exception))

    def test_espera_la_nota_de_credito(self):
        self.rechazo('REEMBOLSO_EN_LA_LIQUIDACION', saldo=2639.0, nc=0.0)

    def test_con_la_nota_se_cobra_el_resto(self):
        d = self.decidir()
        self.assertEqual((d['pago'], d['centavos'], d['cupon']), (2375.10, 0, 27.0))

    def test_la_nota_tiene_que_cubrir_la_diferencia(self):
        self.rechazo('REEMBOLSO_EN_LA_LIQUIDACION', saldo=2539.0, nc=100.0)

    def test_un_abono_que_no_es_nuestra_nota(self):
        self.rechazo('CON_ABONOS', nc=0.0)

    def test_sin_reembolso_en_esta_liquidacion(self):
        self.rechazo('CON_ABONOS', reembolsos={'OTRO:O1': 266.90})

    def test_devolucion_que_aun_no_se_carga(self):
        """Sin ella, los 266.90 se tomaban como cupon recuperado y se cobraba completa."""
        self.rechazo('REEMBOLSO_SIN_EXPLICAR', devoluciones=[], saldo=2639.0, nc=0.0)
        o = Odoo(1000.0)
        d = dato(cupon=100.0, reembolsos={'S1:O1': 80.0})
        self.assertEqual(Aplicacion().correr(o, 1020.0, d)[0], 'MONTO_DIFF')
        self.assertEqual(o.escrituras, [])

    def test_descuento_que_no_cuadra_al_centavo(self):
        self.rechazo('REEMBOLSO_SIN_EXPLICAR', devoluciones=[(263.90, 0.0, 2.0)])
        # Mas cupon que el que hubo: con una nota de 200 cuadraria con un cupon negativo.
        self.rechazo('REEMBOLSO_SIN_EXPLICAR', devoluciones=[(200.0, 0.0, 66.90)], saldo=2439.0, nc=200.0)

    def test_devolucion_posterior_en_otra_liquidacion(self):
        for otras in ([(500.0, 0.0, 5.0)], [(500.0, 0.0, 5.0), (90.0, 10.0, 0.0)]):
            self.assertEqual(self.decidir(devoluciones=otras + [self.DEV])['cupon'], 27.0)

    def test_dos_devoluciones_en_la_misma_liquidacion(self):
        self.assertEqual(self.decidir(devoluciones=[(200.0, 0.0, 2.0), (63.90, 0.0, 1.0)])['cupon'], 27.0)

    def test_si_dos_combinaciones_lo_explican_no_se_adivina(self):
        self.assertIsNone(TK[3].explicar_reembolso(100.0, [(100.0, 0.0, 0.0), (90.0, 0.0, 10.0)]))
        self.assertEqual(TK[3].explicar_reembolso(100.0, [(90.0, 0.0, 10.0)] * 2), (90.0, 10.0))

    def test_cupon_por_linea_no_proporcional(self):
        """587466136180786435: la proporcion daria 37.79 de cupon; TikTok recupero 88.72."""
        self.assertEqual(TK[3].explicar_reembolso(2158.99, [(2070.27, 0.0, 88.72)]), (2070.27, 88.72))

    def test_con_la_nota_completa_y_sin_cuadrar(self):
        self.rechazo('no cuadra', saldo=2370.10, nc=268.90)

    def test_se_aplica_y_se_retoma(self):
        o = Odoo(2639.0)
        o.factura.update(amount_residual=2375.10, nc=263.90)
        o.fallo = {'account.move.create': xmlrpc.client.Fault(1, 'no')}
        a = Aplicacion()
        self.assertEqual(a.correr(o, 2402.10, self.dato())[0], 'ERROR')
        o.fallo = {}
        self.assertEqual(a.correr(o, 2402.10, self.dato())[0], 'ODOO_PAID')
        self.assertEqual(o.escrituras, ['pago', 'cupon'])
        self.assertEqual(o.moves[1]['lineas'][0], (PUENTE, 27.0, 0.0))


class Avisos(unittest.TestCase):
    def test_pago_doble_del_miner_llega_a_slack_una_vez(self):
        m, filas = CP[2], CP[1].clasificar([pago('A', 10, date(2026, 12, 1), 'x:A'),
                                            pago('A', 10, date(2026, 12, 1), 'x:A:2')], date(2026, 12, 1))

        class Db:
            rowcount = 0
            def cursor(self, **k): return self
            def execute(self, *a): pass
            def executemany(self, *a): pass
            def commit(self): pass
            def close(self): pass
        r = m.guardar(Db(), filas, {})
        self.assertEqual([('PAGO DOBLE' in a, 'x:A:2' in a) for a in r['avisos']], [(True, True)])
        ya = {f['payment_id']: {'id': 1, 'amount': 10, 'status': f['status'], 'error_log': f['nota']} for f in filas}
        self.assertEqual(m.guardar(Db(), filas, ya)['avisos'], [])

    def test_abiertos_en_slack_y_csv_aunque_no_haya_cola(self):
        abiertos = [dict(fila(pid=f'S:{e}'), status=e, error_log='causa') for e in
                    ('PAGO_DOBLE', 'COBRO_REVISAR', 'NO_INVOICE')]
        slack, ruta = [], os.path.join(tempfile.mkdtemp(), 'r.csv')
        TK[3].REPORTE_CSV = ruta
        try:
            Corrida().correr([], Odoo(), abiertos=abiertos, slack=slack)
        finally:
            TK[3].REPORTE_CSV = ''
        with open(ruta, encoding='utf-8-sig') as fh:
            texto = fh.read()
        shutil.rmtree(os.path.dirname(ruta))
        for e in ('PAGO_DOBLE', 'COBRO_REVISAR', 'NO_INVOICE'):
            self.assertIn(f'1 {e}', slack[0])
            self.assertIn(f'S:{e}', texto)

    def test_sin_factura_de_mas_de_7_dias_que_se_reevalua_hoy(self):
        vieja = dict(fila(pid='S:V'), date_released=datetime(2020, 1, 1), status='NO_INVOICE', error_log='Sin factura')
        nueva = dict(fila(pid='S:N'), mkp_order_id='O2', date_released=datetime(2099, 1, 1))
        slack = []
        Corrida().correr([vieja, nueva], Odoo(), sin_factura=True, abiertos=[vieja], slack=slack)
        self.assertIn('sin factura: 1 ', slack[0])
        self.assertIn('S:V', slack[0])
        self.assertNotIn('S:N', slack[0])
        slack = []
        Corrida().correr([nueva], Odoo(), sin_factura=True, slack=slack)
        self.assertEqual(slack, [])

    def test_tope_de_intentos(self):
        L = TK[3]
        self.assertEqual(L.nota_de_error({'error_log': None}, 'x'), 'INTENTO 1/3 | x')
        self.assertEqual(L.nota_de_error({'error_log': 'INTENTO 2/3 | y'}, 'x'), 'INTENTO 3/3 | x')
        self.assertEqual(L.causa_de('MONTO_DIFF', 'INTENTO 1/3 | CUPON_FACTURADO: x'), 'MONTO_DIFF / CUPON_FACTURADO')
        o, notas = Odoo(), []
        o.fallo = {'account.payment.register.create': xmlrpc.client.Fault(1, 'no')}
        Corrida().correr([dict(fila(), status='ERROR', error_log='INTENTO 2/3 | y')], o, notas=notas)
        self.assertTrue(notas[0].startswith('INTENTO 3/3 | '))


class FuentesCorregidas(unittest.TestCase):
    def test_statement_de_noviembre_pagado_en_diciembre(self):
        F = Fuentes()
        _, avisos, _ = F.leer(F.st(revenue_amount=150, statement_time=datetime(2026, 11, 30, 12)))
        self.assertIn('Data los complete', avisos[0])
        _, avisos, _ = F.leer(F.st(revenue_amount=150, payment_time=datetime(2026, 12, 1, 3)))    # 30-nov en CDMX
        self.assertFalse([a for a in avisos if 'complete' in a])

    def leer(self, *filas):
        base = dict(tipo='VENTA', seq=1, total_a_pagar=0, archivo='viejo.xlsx')
        return CP[1].leer_coppel(Cur([dict(base, **f) for f in filas]), date(2026, 12, 1))

    def test_devolucion_en_cero_no_ocupa_el_lugar_de_la_venta(self):
        p, _, _ = self.leer(dict(fecha_corte=date(2026, 12, 1), pedido='A', tipo='DEVOLUCION', imp_contado=0),
                            dict(fecha_corte=date(2026, 12, 8), pedido='A', imp_contado=1000))
        self.assertEqual([f['status'] for f in CP[1].clasificar(p, date(2026, 12, 1))], ['PENDING'])

    def test_signo_al_reves_se_avisa(self):
        p, avisos, _ = self.leer(dict(fecha_corte=date(2026, 12, 1), pedido='A', tipo='DEVOLUCION', imp_contado=50))
        self.assertEqual(p, [])
        self.assertTrue(any('signo' in a for a in avisos))

    def test_en_seco_se_ve_el_corte_que_02_no_guardo(self):
        K, ruta = CP[1], os.path.join(tempfile.mkdtemp(), 'previo.json')
        nueva = dict(fecha_corte='2026-12-08', pedido='N', tipo='VENTA', seq=1, imp_contado=5, total_a_pagar=4,
                     archivo='nuevo.xlsx')
        with open(ruta, 'w', encoding='utf-8') as fh:
            json.dump({'archivos': ['nuevo.xlsx'], 'filas': [nueva]}, fh)
        vieja = dict(fecha_corte=date(2026, 12, 1), pedido='V', imp_contado=7)
        previos = K.COPPEL_PREVIO, K.DRY_RUN, K.ENTORNO
        try:
            K.COPPEL_PREVIO, K.DRY_RUN = ruta, True
            self.assertEqual([p['order_id'] for p in self.leer(vieja)[0]], ['V', 'N'])
            # El archivo reemplazado sustituye a los renglones que tenia.
            self.assertEqual([p['order_id'] for p in self.leer(dict(vieja, archivo='nuevo.xlsx'))[0]], ['N'])
            K.DRY_RUN, K.ENTORNO = False, 'prod'         # escribiendo en produccion nunca se usa
            self.assertEqual([p['order_id'] for p in self.leer(vieja)[0]], ['V'])
        finally:
            K.COPPEL_PREVIO, K.DRY_RUN, K.ENTORNO = previos
            shutil.rmtree(os.path.dirname(ruta))


class Lite:
    """MySQL sobre SQLite: ejecuta el SQL real de 02, traducido."""

    def __init__(self):
        self.c = sqlite3.connect(':memory:', isolation_level='DEFERRED')
        self.c.row_factory = sqlite3.Row
        self.c.execute('CREATE TABLE coppel_payment_report (id INTEGER PRIMARY KEY, fecha_corte TEXT, pedido TEXT, '
                       'tipo TEXT, seq INT, imp_contado REAL, retencion_3 REAL, retencion_isr REAL, retencion_iva REAL, '
                       'dev_retencion REAL, total_a_pagar REAL, comision REAL, cobro_guia REAL, penalizacion REAL, '
                       'total_a_cobrar REAL, comentarios TEXT, archivo TEXT, UNIQUE (fecha_corte, pedido, tipo, seq))')
        self.c.execute('CREATE TABLE mkp_payments_prod (marketplace TEXT, payment_id TEXT, status TEXT, '
                       'processed_at TEXT, error_log TEXT)')

    def _sql(self, sql):
        for a, b in (('somos_reyes.', ''), ('finance.', ''), (' FOR UPDATE', ''), ('NOW()', 'CURRENT_TIMESTAMP'),
                     ('ON DUPLICATE KEY UPDATE', 'ON CONFLICT (fecha_corte, pedido, tipo, seq) DO UPDATE SET'), ('%s', '?')):
            sql = sql.replace(a, b)
        return re.sub(r'= VALUES\((\w+)\)', r'= excluded.\1', sql)

    def cursor(self, **k): return self
    def execute(self, sql, p=()): self.r = self.c.execute(self._sql(sql), [str(x) if isinstance(x, date) else x for x in p])
    def executemany(self, sql, ps): [self.execute(sql, p) for p in ps]
    def fetchall(self): return [self._fila(r) for r in self.r.fetchall()]
    def fetchone(self): return next(iter(self.fetchall()), None)
    def commit(self): self.c.commit()
    def rollback(self): self.c.rollback()
    def close(self): pass

    @staticmethod
    def _fila(r):
        d = dict(r)
        if 'fecha_corte' in d:
            d['fecha_corte'] = datetime.strptime(d['fecha_corte'], '%Y-%m-%d').date()
        return d


class CargaCoppel(unittest.TestCase):
    def archivo(self, *filas):
        H = list(C02.COLUMNAS)
        return [H] + [[str(dict({'fecha_corte': '2026-12-08'}, **f).get(C02.COLUMNAS[h], '')) for h in H] for f in filas]

    def registros(self, *pedidos, nombre='dic.xlsx'):
        return C02.interpretar(self.archivo(*[{'pedido': p, 'imp_contado': 10, 'total_a_pagar': 9} for p in pedidos]),
                               nombre)

    def tabla(self, db):
        db.execute('SELECT pedido FROM coppel_payment_report ORDER BY pedido')
        return [r['pedido'] for r in db.fetchall()]

    def cobros(self, db):
        db.execute('SELECT payment_id, status FROM mkp_payments_prod')
        return {r['payment_id']: r['status'] for r in db.fetchall()}

    def test_archivo_corregido_retira_lo_que_ya_no_viene(self):
        db = Lite()
        C02.cargar(db, self.registros('A', 'B', 'C'), 'dic.xlsx')
        for p, e in (('A', 'PENDING'), ('B', 'ODOO_PAID'), ('C', 'PENDING')):
            db.execute("INSERT INTO mkp_payments_prod (marketplace, payment_id, status) VALUES ('COPPEL', %s, %s)",
                       (f'2026-12-08:{p}', e))
        db.commit()
        avisos = C02.cargar(db, self.registros('C'), 'dic.xlsx')
        self.assertEqual(self.tabla(db), ['B', 'C'])                     # B ya se aplico: no se toca
        self.assertEqual(self.cobros(db), {'2026-12-08:A': 'RETIRADO', '2026-12-08:B': 'ODOO_PAID',
                                           '2026-12-08:C': 'PENDING'})
        self.assertTrue(any('revisarlo en Odoo' in a for a in avisos))
        self.assertEqual(TK[2].decidir_cambio({'status': 'RETIRADO', 'amount': 10, 'error_log': ''}, {'amount': 10, 'status': 'PENDING'}),
                         'actualizar')

    def test_otro_archivo_no_retira_nada(self):
        db = Lite()
        C02.cargar(db, self.registros('A'), 'dic.xlsx')
        C02.cargar(db, self.registros('B', nombre='ene.xlsx'), 'ene.xlsx')
        self.assertEqual(self.tabla(db), ['A', 'B'])

    def test_reemplazo_sospechoso_no_carga_nada(self):
        db, antes = Lite(), [f'P{i:02}' for i in range(30)]
        C02.cargar(db, self.registros(*antes), 'dic.xlsx')
        with self.assertRaises(Exception):
            C02.cargar(db, self.registros('OTRO'), 'dic.xlsx')
        self.assertEqual(self.tabla(db), antes)

    def test_reemplazo_sin_ningun_renglon_en_comun_se_rechaza_aunque_sea_corto(self):
        for n in (1, 5):
            db, antes = Lite(), [f'V{i}' for i in range(n)]
            C02.cargar(db, self.registros(*antes), 'dic.xlsx')
            with self.assertRaises(Exception) as e:
                C02.cargar(db, self.registros(*[f'N{i}' for i in range(n)]), 'dic.xlsx')
            self.assertIn('fecha equivocada', str(e.exception))
            self.assertEqual(self.tabla(db), antes)

    def test_lo_que_pudo_pagarse_no_se_retira_ni_se_vuelve_a_cobrar(self):
        for estado in ('ERROR', 'PERIODO_CERRADO', 'COBRO_INCIERTO', 'PROCESSING'):
            db = Lite()
            C02.cargar(db, self.registros('A', 'B'), 'dic.xlsx')
            db.execute("INSERT INTO mkp_payments_prod (marketplace, payment_id, status) VALUES ('COPPEL', %s, %s)",
                       ('2026-12-08:A', estado))
            db.commit()
            avisos = C02.cargar(db, self.registros('B'), 'dic.xlsx')
            self.assertEqual(self.cobros(db), {'2026-12-08:A': 'COBRO_REVISAR'})
            self.assertEqual(self.tabla(db), ['A', 'B'])
            self.assertIn('CPL 2026-12-08:A', avisos[0])

    def test_carga_interrumpida_no_deja_nada_a_medias(self):
        db = Lite()
        C02.cargar(db, self.registros('A', 'B', 'C'), 'dic.xlsx')
        db.executemany = lambda *a: (_ for _ in ()).throw(OSError('se corto'))
        with self.assertRaises(OSError):
            C02.cargar(db, self.registros('C'), 'dic.xlsx')      # A y B ya se habian retirado
        self.assertEqual(self.tabla(db), ['A', 'B', 'C'])

    def test_importes_y_tipos(self):
        r = C02.interpretar(self.archivo(
            {'pedido': 'A', 'dev_retencion': 30, 'total_a_pagar': 30, 'comentarios': 'Devolución de retención 3%'},
            {'pedido': 'B', 'imp_contado': '(1,000.00)', 'total_a_pagar': -900},
            {'pedido': 'C', 'imp_contado': '$1,000.00', 'total_a_pagar': 900}), 'x')
        self.assertEqual([(x['tipo'], x['imp_contado']) for x in r],
                         [('DEV_RETENCION', 0.0), ('DEVOLUCION', -1000.0), ('VENTA', 1000.0)])
        with self.assertRaises(Exception):
            C02.interpretar(self.archivo({'pedido': 'A', 'imp_contado': 'mil'}), 'x')

    def correr(self, mod, archivos):
        """main() con esos {nombre: filas o excepcion}. (codigo, marcados, slack, tabla, previo)"""
        db, marcados, slack = Lite(), [], []
        ruta = os.path.join(tempfile.mkdtemp(), 'previo.json')
        cambios = {'get_db_connection': lambda: db, 'leer_xlsx': lambda c: c, 'notify_slack': slack.append,
                   'COPPEL_PREVIO': ruta,
                   'origenes': lambda d: [(n, lambda c=c: c, lambda n=n: marcados.append(n)) for n, c in archivos.items()]}
        previos = {k: getattr(mod, k) for k in cambios}
        for k, v in cambios.items():
            setattr(mod, k, v)
        codigo = 0
        try:
            mod.main()
        except SystemExit as e:
            codigo = e.code
        finally:
            for k, v in previos.items():
                setattr(mod, k, v)
        previo = None
        if os.path.exists(ruta):
            with open(ruta, encoding='utf-8') as fh:
                previo = [f['pedido'] for f in json.load(fh)['filas']]
        shutil.rmtree(os.path.dirname(ruta))
        return codigo, marcados, slack, self.tabla(db), previo

    BUENO = property(lambda s: s.archivo({'pedido': 'A', 'imp_contado': 10, 'total_a_pagar': 9}))

    def test_un_archivo_ajeno_no_frena_a_los_demas(self):
        codigo, marcados, slack, tabla, _ = self.correr(C02, {'menu.xlsx': [['hola']], 'dic.xlsx': self.BUENO})
        self.assertEqual((codigo, marcados, tabla), (0, ['dic.xlsx'], ['A']))
        self.assertIn('menu.xlsx', slack[0])

    def test_un_reporte_ilegible_falla_al_final(self):
        malo = [['PEDIDO', 'IMP CONTADO'], ['A', '10']]
        codigo, marcados, _, tabla, _ = self.correr(C02, {'malo.xlsx': malo, 'dic.xlsx': self.BUENO})
        self.assertEqual((codigo, marcados, tabla), (1, ['dic.xlsx'], ['A']))

    def test_fuera_de_produccion_no_escribe_y_deja_lo_leido(self):
        self.assertFalse(C02_PRUEBAS.DRY_RUN)
        _, marcados, slack, tabla, previo = self.correr(C02_PRUEBAS, {'dic.xlsx': self.BUENO})
        self.assertEqual((marcados, slack, tabla, previo), ([], [], [], ['A']))


class Flujo(unittest.TestCase):
    YML = os.path.join(RAIZ, 'flows', 'wonderbrands', 'financial', 'billing_processes', 'marketplaces',
                       'mkp_payments_flow.yml')

    def test_no_recupera_turnos_perdidos(self):
        with open(self.YML, encoding='utf-8') as fh:
            texto = fh.read()
        self.assertIn('recoverMissedSchedules: NONE', texto)
        self.assertIn('disabled: true', texto)

    @unittest.skipUnless(shutil.which('sh'), 'sin sh')
    def test_una_fuente_no_frena_a_la_otra(self):
        """Corre el bloque real del YAML con un python de mentira."""
        with open(self.YML, encoding='utf-8') as fh:
            bloque = re.search(r'          - \|\n(.*?)\n\ntriggers:', fh.read(), re.S).group(1)
        bloque = re.sub(r'^ {12}', '', bloque, flags=re.M).replace('{{ vars.scripts }}', 's')
        for falla, codigo, esperado in (
                ('nada', 0, ['TIKTOK 03', 'TIKTOK 04', ' 02', 'COPPEL 03', 'COPPEL 04']),
                ('TIKTOK 04', 1, ['TIKTOK 03', 'TIKTOK 04', ' 02', 'COPPEL 03', 'COPPEL 04']),
                ('TIKTOK 03', 1, ['TIKTOK 03', ' 02', 'COPPEL 03', 'COPPEL 04']),
                (' 02', 1, ['TIKTOK 03', 'TIKTOK 04', ' 02', 'COPPEL 03', 'COPPEL 04'])):
            guion = ('set -e\npython() { n=${1#s/}; n=${n%%_*}; echo "$MKP $n"; [ "$MKP $n" != "' + falla + '" ]; }\n'
                     + bloque)
            r = subprocess.run(['sh', '-c', guion], capture_output=True, text=True,
                               env={k: v for k, v in os.environ.items() if k != 'MKP'})
            self.assertEqual((r.returncode, r.stdout.splitlines()), (codigo, esperado), (falla, r.stderr))


if __name__ == '__main__':
    unittest.main()
