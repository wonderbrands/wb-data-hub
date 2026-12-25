"""
test_mkp_cobros.py
------------------
Pruebas de los cobros de TikTok y Coppel (_mkp_cobros, 02, 03 y 04) con datos
simulados. No toca Odoo, MySQL, Drive ni Slack: la red esta bloqueada. Odoo es
una clase en memoria a la que se le inyectan fallos.

    ..\\..\\..\\..\\.venv\\Scripts\\python.exe test_mkp_cobros.py
"""
import os
import sys
import socket
import logging
import unittest
import importlib.util
import xmlrpc.client
from collections import Counter
from datetime import date, datetime

AQUI = os.path.dirname(os.path.abspath(__file__))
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
logging.disable(logging.CRITICAL)

CXC, PUENTE, CENTAVOS, CUPON, IVA = 11, 3010, 704, 403, 208
CTX = {'cxc': CXC, 'puente': PUENTE, 'centavos': CENTAVOS, 'cupon': CUPON, 'iva_cobrado': IVA,
       'diario': 239, 'metodo': 89}


class Odoo:
    """Lo minimo que usa 04. fallo = {'modelo.metodo': excepcion}; con
    despues=True la escritura SI se guarda y se pierde la respuesta."""

    def __init__(self, total=1000.0, al_cobro=True):
        self.factura = dict(fac(total))
        self.pagos, self.moves, self.wiz, self.escrituras = [], [], {}, []
        self.al_cobro, self.fallo, self.despues = al_cobro, {}, False
        self.con_cbmx, self.mover_fecha = al_cobro, None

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

    def account_move_read(self, args, kw):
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
                           'date': self.mover_fecha or w['payment_date'], 'move_id': [self._move(lineas), '']})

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
                 'cuentas': {(CXC, '105.01.011 TIKTOK')}}, **k)


def dato(cupon=0.0, envio=0.0, **k):
    return dict({'sos': {'SO1'}, 'cupon': cupon, 'envio': envio, 'sin_orden': False, 'cobros': []}, **k)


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
        r = [dict(fecha_corte=c, pedido='A', tipo=t, seq=s, imp_contado=m, total_a_pagar=-5)
             for t, s, m in (('VENTA', 1, 10), ('VENTA', 2, 10), ('DEVOLUCION', 1, -10), ('EXCEDENTE_RET3', 1, 0))]
        p, _, notas = CP[1].leer_coppel(Cur(r), c)
        self.assertEqual([x['payment_id'] for x in p], ['2026-12-01:A', '2026-12-01:A:2', '2026-12-01:A:DEV'])
        self.assertIn('EXCEDENTE_RET3', notas[0])


class Miner(unittest.TestCase):
    def cambio(self, estado, monto=10, nuevo='PENDING'):
        return TK[2].decidir_cambio({'status': estado, 'amount': 10}, {'amount': monto, 'status': nuevo})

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
        self.assertEqual(self.cambio('PAGO_DOBLE'), 'nada')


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

    def correr(self, filas, odoo, tope=20, sin_factura=False):
        L, cerradas = TK[3], []

        class Db:
            def cursor(self, **k): return self
            def commit(self): pass
            def close(self): pass
        cambios = {'validar_entorno': lambda: None, 'OdooModelProxy': lambda: odoo,
                   'cargar_contexto': lambda o: CTX, 'get_db_connection': Db,
                   'reabrir_cancelados': lambda o, d: [], 'leer_cola': lambda c, d: filas,
                   'tomar': lambda d, f: True, 'cerrar': lambda d, f, e, n: cerradas.append((f['payment_id'], e)),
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


if __name__ == '__main__':
    unittest.main()
