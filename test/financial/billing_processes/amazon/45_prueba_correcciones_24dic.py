"""
45_prueba_correcciones_24dic.py -- Pruebas con datos simulados de las correcciones
del 24-dic-2026. No se conecta a Odoo ni a MySQL: los scripts reales corren contra
un Odoo en memoria (FakeOdoo) y un cursor falso.

    python 45_prueba_correcciones_24dic.py              # todas
    python 45_prueba_correcciones_24dic.py cobro cierre # solo esos grupos
Grupos: cobro (03), tardio (02), cierre (11), cfdi (01), nc (08).

Para correr las mismas pruebas contra otra version de los scripts (por ejemplo main,
y ver que ahi fallan): AMZ_PRUEBA_RAIZ=<carpeta con billing_processes/ y
credit_note_refund_processes/>.
"""
import copy
import importlib.util
import json
import logging
import os
import sys
import tempfile
import xmlrpc.client
from datetime import datetime, timedelta

_dir = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.getenv('AMZ_PRUEBA_RAIZ', os.path.normpath(os.path.join(_dir, '..', '..')))
FACT = os.path.join(RAIZ, 'billing_processes', 'amazon')
NC = os.path.join(RAIZ, 'credit_note_refund_processes', 'amazon')
sys.path.insert(0, FACT)
sys.dont_write_bytecode = True
os.environ['AMZ_ENTORNO'] = 'staging'
CXC, REDONDEO, C205, C501 = 10, 11, 205, 501


def cargar(ruta, nombre):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(ruta, nombre + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# --- Odoo en memoria ---------------------------------------------------------
RELACION = {('account.move.line', 'move_id'): 'account.move',
            ('account.move', 'stock_move_id'): 'stock.move',
            ('stock.move', 'sale_line_id'): 'sale.order.line',
            ('sale.order.line', 'order_id'): 'sale.order'}


class FakeOdoo:
    def __init__(self, **tablas):
        self.t = {k.replace('__', '.'): {r['id']: r for r in v} for k, v in tablas.items()}
        self.llamadas, self.falla = [], {}
        self.sig = 9000

    def valor(self, modelo, r, ruta):
        campo, _, resto = ruta.partition('.')
        v = r.get(campo, False)
        if not resto:
            return v[0] if isinstance(v, (list, tuple)) and len(v) == 2 and isinstance(v[1], str) else v
        if not v:
            return False
        otro = RELACION[(modelo, campo)]
        return self.valor(otro, self.t[otro][v[0]], resto)

    def cumple(self, modelo, r, c):
        campo, op, val = c
        v = self.valor(modelo, r, campo)
        return {'=': lambda: v == val, '!=': lambda: v != val,
                'in': lambda: (bool(set(v) & set(val)) if isinstance(v, list) else v in val),
                'not in': lambda: v not in val,
                '<=': lambda: str(v) <= str(val), '>=': lambda: str(v) >= str(val),
                '>': lambda: v > val,
                'like': lambda: str(val).strip('%') in str(v or ''),
                '=like': lambda: str(v or '').startswith(str(val).strip('%'))}[op]()

    def filtra(self, modelo, dom):
        def ev(r):
            pila = []
            for c in reversed(dom):
                if c in ('&', '|'):
                    a, b = pila.pop(), pila.pop()
                    pila.append((a and b) if c == '&' else (a or b))
                else:
                    pila.append(self.cumple(modelo, r, c))
            return all(pila)
        return [r for _, r in sorted(self.t.get(modelo, {}).items()) if ev(r)]

    def nuevo(self, modelo, vals):
        self.sig += 1
        self.t.setdefault(modelo, {})[self.sig] = dict(vals, id=self.sig)
        return self.sig

    def execute_kw(self, modelo, metodo, args, kw=None):
        self.llamadas.append((modelo, metodo, copy.deepcopy(args)))
        f = self.falla.get((modelo, metodo))
        if f:
            f(self, args)
        propio = getattr(self, f"{modelo.replace('.', '_')}__{metodo}", None)
        if propio:
            return propio(args, kw or {})
        if metodo in ('search_read', 'search', 'search_count'):
            rs = self.filtra(modelo, args[0])[:(kw or {}).get('limit')]
            return ([r['id'] for r in rs] if metodo == 'search' else
                    len(rs) if metodo == 'search_count' else [dict(r) for r in rs])
        if metodo == 'read':
            return [dict(self.t[modelo][i]) for i in args[0]]
        if metodo == 'create':
            return self.nuevo(modelo, args[0])
        if metodo == 'write':
            for i in args[0]:
                self.t[modelo][i].update({k: v for k, v in args[1].items() if not k.endswith('_ids')})
            return True
        if metodo in ('message_post', 'reconcile'):
            return True
        raise AssertionError(f'sin simular: {modelo}.{metodo}')

    def account_move__action_post(self, a, k):
        self.t['account.move'][a[0][0]].update(state='posted', name=f'AMZ/{a[0][0]}')

    def veces(self, modelo, metodo):
        return sum(1 for a, b, _ in self.llamadas if (a, b) == (modelo, metodo))

    # Cobro: el asistente crea el pago y baja el saldo de la factura.
    def account_payment__fields_get(self, a, k):
        return {'memo': {'type': 'char'}}

    def account_payment_register__create(self, a, k):
        return self.nuevo('wiz', dict(a[0], factura=k['context']['active_ids'][0]))

    def account_payment_register__action_create_payments(self, a, k):
        w = self.t['wiz'][a[0][0]]
        f = self.t['account.move'][w['factura']]
        self.nuevo('account.payment', {'name': f"PAMZ/{self.sig}", 'journal_id': [w['journal_id'], 'AMZ'],
                                       'state': 'in_process', 'memo': w['communication'],
                                       'amount': w['amount'], 'reconciled_invoice_ids': [f['id']]})
        f['amount_residual'] = 0.0 if w.get('writeoff_account_id') else \
            round(f['amount_residual'] - w['amount'], 2)
        if self.falla.pop('502_despues_del_commit', None):
            from _amz_common import OdooWriteUncertain
            raise OdooWriteUncertain('account.payment.register: 502')
        return True


# --- Resultado ---------------------------------------------------------------
FALLOS, TOTAL = [], [0]


def revisa(nombre, ok, extra=''):
    TOTAL[0] += 1
    print(f"  {'OK   ' if ok else 'FALLA'} {nombre}{'' if ok else '  -> ' + str(extra)}")
    if not ok:
        FALLOS.append(nombre)


# --- 03: posible doble cobro -------------------------------------------------
def grupo_cobro():
    m = cargar(FACT, '03_loader_amz_payments')
    m.desglose_del_cobro = lambda *a: None
    m.settlements_de_la_orden = lambda db, o: {'111'}
    m.piezas_del_settlement = lambda db, o, s: {'P1', 'P2'}
    m.cxc_fuera_de_amazon = lambda *a: []

    def factura(i, total, saldo, uuid=''):
        return {'id': i, 'name': f'INV/{i}', 'invoice_origin': 'SO1', 'move_type': 'out_invoice',
                'state': 'posted', 'amount_total': total, 'amount_residual': saldo, 'ref': 'AUTOINV:SO1',
                'l10n_mx_edi_cfdi_uuid': uuid, 'create_uid': [1, 'x'], 'invoice_date': '2026-12-01'}

    def corre(odoo, importe=500.0, raw=None, veces=1, status='PENDING', order='702-1', stl='111', billing='ODOO_INVOICED'):
        estados = []
        m.update_payment = lambda db, i, st, error_log=None: estados.append((st, error_log or ''))
        ctx = {'cuenta_redondeo': REDONDEO, 'cuenta_cxc': CXC, 'usuario_portal': None,
               'cuenta_nacionales': None, 'memo': 'memo',
               'cuentas': {'liberaciones': 1, 'cupones': 2, 'iva': 3}}
        vacio = lambda: {k: [] for k in ('sin_so', 'sin_factura', 'multi_factura', 'inciertos', 'ajustados',
                                         'parciales', 'sin_envio', 'promos', 'redondeos', 'cxc_incorrecta',
                                         'espera_b2b', 'ya_en_odoo', 'pago_suelto')} | {
            'aplicados': 0, 'ya_pagadas': 0, 'monto': 0.0, 'por_settlement': {}}
        for _ in range(veces):
            m.procesar(odoo, None, 7, {'id': 1, 'mkp_order_id': order, 'odoo_so_name': 'SO1',
                                       'settlement_id': stl, 'payment_id': f'{stl}:{order}', 'amount': importe,
                                       'date_released': datetime(2026, 12, 18), 'status': status,
                                       'billing_status': billing, 'is_business': 0,
                                       'raw_json': json.dumps(raw or {})}, vacio(), ctx)
        return estados

    def pagado(o):
        return round(sum(p['amount'] for p in o.t.get('account.payment', {}).values()
                         if p['state'] != 'canceled'), 2)

    o = FakeOdoo(account__move=[factura(1, 1000, 1000)])
    o.falla['502_despues_del_commit'] = True
    e = corre(o, veces=2)
    revisa('502 con pago ya creado, factura en partes: no se aplica dos veces',
           pagado(o) == 500 and e[0][0] == 'ERROR' and e[1][0] == 'ODOO_PAID', (pagado(o), e))

    o = FakeOdoo(account__move=[factura(1, 1000, 1000)])

    def corta(odoo, args):
        from _amz_common import OdooWriteUncertain
        odoo.falla.pop(('account.payment.register', 'create'))
        raise OdooWriteUncertain('502 antes de crear')
    o.falla[('account.payment.register', 'create')] = corta
    e = corre(o, veces=2)
    revisa('502 sin pago creado: la corrida siguiente si lo aplica',
           pagado(o) == 500 and e[-1][0] == 'ODOO_PAID', (pagado(o), e))

    o = FakeOdoo(account__move=[factura(1, 1000, 1000)])

    def lee_mal(odoo, args):
        raise OSError('sin red')
    o.falla[('account.payment', 'search_read')] = lee_mal
    e = corre(o)
    revisa('la busqueda del pago falla: no se aplica nada', pagado(o) == 0 and e[0][0] == 'ERROR', (pagado(o), e))

    pago = {'id': 50, 'name': 'PAMZ/1', 'journal_id': [7, 'AMZ'], 'amount': 500.0}
    o = FakeOdoo(account__move=[factura(1, 1000, 1000)],
                 account__payment=[dict(pago, state='canceled', memo='AMZ 111 / 702-1'),
                                   dict(pago, id=51, state='paid', memo='AMZ 111 / 702-1 / REV DEV/1'),
                                   dict(pago, id=52, state='paid', memo='AMZ 222 / 702-1')])
    e = corre(o)
    revisa('pago cancelado, reverso de NC y otro settlement no cuentan: el cobro se aplica',
           o.veces('account.payment.register', 'action_create_payments') == 1 and e[0][0] == 'ODOO_PAID', e)

    raw = {'desglose_b2b': [{'cfdi': {'uuid': u}, 'envio': {'pieza': p}} for u, p in (('U1', 'P1'), ('U2', 'P2'))]}
    o = FakeOdoo(account__move=[factura(1, 300, 0, 'U1'), factura(2, 700, 700, 'U2')],
                 account__payment=[dict(pago, state='paid', memo='AMZ 111 / 702-1', amount=300.0,
                                        reconciled_invoice_ids=[1])])
    e = corre(o, importe=1000.0, raw=raw, billing='ODOO_B2B_LINKED')
    revisa('varias facturas, corrida cortada a la mitad: solo se aplica lo que falta',
           pagado(o) == 1000 and o.t['account.move'][2]['amount_residual'] == 0 and e[0][0] == 'ODOO_PAID'
           and 'PAGO_YA_EN_ODOO' in e[0][1] and 'EXCEDENTE' not in e[0][1], (pagado(o), e))

    for titulo, monto in (('por todo el cobro', 500.0), ('por una parte', 200.0)):
        o = FakeOdoo(account__move=[factura(1, 1000, 1000)],
                     account__payment=[dict(pago, state='in_process', memo='AMZ 111 / 702-1', amount=monto,
                                            reconciled_invoice_ids=[])])
        e = corre(o)
        revisa(f'pago vivo sin conciliar {titulo}, factura con saldo: ERROR con aviso, ni se cierra ni se repite',
               e[0][0] == 'ERROR' and 'PAGO_SIN_CONCILIAR PAMZ/1' in e[0][1]
               and o.veces('account.payment.register', 'create') == 0, e)

    o = FakeOdoo(account__move=[factura(1, 500, 500)])
    e = corre(o)
    revisa('sin cambios: cobro normal que salda la factura', pagado(o) == 500 and e == [('ODOO_PAID', '')], e)
    o = FakeOdoo(account__move=[factura(1, 500, 500)])
    e = corre(o, importe=499.6)
    revisa('sin cambios: centavos a redondeo', pagado(o) == 499.6 and 'REDONDEO -0.40' in e[0][1], e)
    o = FakeOdoo(account__move=[factura(1, 500, 500)])
    e = corre(o, importe=600, raw={'amazon': {'order_total_cliente': 500}, 'importes': {'cfdi_total': 600}})
    revisa('sin cambios: promocion de Amazon se asienta',
           'EXCEDENTE_PROMO_ASENTADO liberado 600.00 aplicado 500.00 promo 100.00' in e[0][1], e)
    o = FakeOdoo(account__move=[factura(1, 500, 0)])
    e = corre(o)
    revisa('sin cambios: factura ya saldada por otro cobro', e[0][0] == 'ALREADY_PAID' and pagado(o) == 0, e)


# --- 02: settlement tardio ---------------------------------------------------
def grupo_tardio():
    m = cargar(FACT, '02_miner_amz_payments')
    d = datetime(2026, 10, 28)
    reporte = [('27640987311', 'MXN', datetime(2026, 10, 9)), ('27700000000', 'MXN', datetime(2026, 9, 1)),
               ('28000000001', 'USD', d), ('28000000002', 'CAD', d),
               ('27868960051', 'MXN', d), ('28400000000', 'MXN', datetime(2026, 12, 18))]
    leidas, guardadas = [], []
    # (transaccion, orden, settlement, posted, pieza) e importe de cada una
    ventas = [('t1', '702-9', '28400000000', d, 'p1')] + \
             [(f't{i}', f'702-{i}', '27868960051', d, f'p{i}') for i in (10, 11, 12)] + \
             [('t20', '702-20', '28000000001', d, 'p20'), ('t21', '702-21', '27640987311', d, 'p21')]
    importes = {}
    registrados = {'28400000000:702-9'}

    class Cur:
        def __init__(self, dictionary=False):
            self.f = []

        def execute(self, sql, p=()):
            if 'FROM somos_reyes.amz_settlement_report' in sql and 'currency' in sql:
                self.f = [(s, f) for s, c, f in reporte if c == 'MXN' and str(f) >= p[0]]
            elif 'DISTINCT SUBSTRING_INDEX' in sql:      # version anterior
                self.f = [(s,) for s in {r.split(':')[0] for r in registrados}]
            elif 'FROM somos_reyes.amz_transactions' in sql and 'AS mkp_order_id' not in sql:
                self.f = ventas
            elif 'FROM somos_reyes.amz_transaction_items' in sql and 'AS mkp_order_id' not in sql:
                self.f = [(t, importes.get(t, 100.0)) for t in p]
            elif 'SELECT payment_id' in sql:
                self.f = [(r,) for r in registrados]
            elif 'MAX(date_released)' in sql:
                self.f = [(datetime(2026, 12, 18),)]
            elif 'mkp_order_id' in sql:
                quiere = '27868960051' if "IN ('27868960051')" in sql else '28400000000'
                leidas.append((quiere, p[0]))
                self.f = [{'settlement_id': quiere, 'mkp_order_id': '702-9', 'cfdi_total': 1, 'fees_total': 0,
                           'amount_deposited': 1, 'deposit_date': d, 'odoo_so_name': 'S'}]
            else:
                raise AssertionError(sql)

        def fetchall(self):
            return self.f

        def fetchone(self):
            return self.f[0]

        def close(self):
            pass

    class Db:
        def cursor(self, dictionary=False):
            return Cur()

        def close(self):
            pass
    m.get_db_connection = Db
    m.SOLO_FACTURADAS = False
    m.upsert_cobros = lambda db, rows: guardadas.extend(r['settlement_id'] for r in rows) or {
        k: [] if k in ('parciales', 'sin_so', 'envio_oculto') else 0
        for k in ('insertados', 'refrescados', 'protegidos', 'parciales', 'sin_so', 'envio_oculto')}
    m.run()
    revisa('settlement que llego 7 semanas tarde: se lee', '27868960051' in guardadas, guardadas)
    revisa('se lee desde su deposito y solo ese (ni USD, CAD, 27640987311 ni antes del 8-oct)',
           leidas[1:] == [('27868960051', '2026-10-28 00:00:00')], leidas)
    registrados.add('27868960051:702-10')
    leidas.clear(), guardadas.clear()
    m.run()
    revisa('settlement leido a medias (1 de 3 cobros): se vuelve a leer', '27868960051' in guardadas, leidas)
    if hasattr(m, 'settlements_incompletos'):
        revisa('dice cuantos faltan', m.settlements_incompletos(Db()) == [('27868960051', d, 2)],
               m.settlements_incompletos(Db()))
        importes.update({'t11': 0.0, 't12': 0.0})
        revisa('una venta liberada en 0.00 no es un faltante', m.settlements_incompletos(Db()) == [])
        importes.clear()
        ventas.append(('t13', '702-12', '28400000000', d + timedelta(days=9), 'p12'))
        revisa('pieza re-publicada en otro settlement: se espera solo en el ultimo',
               m.settlements_incompletos(Db()) == [('27868960051', d, 1), ('28400000000', datetime(2026, 12, 18), 1)],
               m.settlements_incompletos(Db()))
        ventas.pop()
    registrados.update({'27868960051:702-11', '27868960051:702-12'})
    leidas.clear(), guardadas.clear()
    m.run()
    revisa('sin cambios: si no falta ninguno, solo la lectura de siempre',
           len(leidas) == 1 and guardadas == ['28400000000'], leidas)


# --- 11: cierre de la 205.06.003 ---------------------------------------------
def grupo_cierre():
    m = cargar(FACT, '11_ajuste_cogs_205')

    def escena(nombre, tipo, origen_tipo='entry', kit=False, prod_sal=1, extra=None, devuelta=0):
        lin = [{'id': 1, 'move_id': [100, nombre], 'account_id': [C205, 'x'], 'parent_state': 'posted',
                'reconciled': False, 'date': '2026-12-10', 'product_id': [1, 'P1'], 'amount_residual': -100.0,
                'balance': -100.0, 'display_type': 'cogs', 'quantity': 1},
               {'id': 2, 'move_id': [101, 'STJ/2026/1'], 'account_id': [C205, 'x'], 'parent_state': 'posted',
                'reconciled': False, 'date': '2026-12-11', 'product_id': [prod_sal, 'P'], 'amount_residual': 110.0,
                'balance': 110.0, 'display_type': 'product', 'quantity': 1},
               {'id': 3, 'move_id': [100, nombre], 'account_id': [401, 'x'], 'parent_state': 'posted',
                'reconciled': False, 'date': '2026-12-10', 'product_id': [1, 'P1'], 'amount_residual': 0.0,
                'balance': 0.0, 'display_type': 'product', 'quantity': 1}] + (extra or [])
        return FakeOdoo(
            account__move=[{'id': 100, 'name': nombre, 'move_type': tipo, 'state': 'posted', 'team_id': [5, 'A'],
                            'invoice_origin': 'SO1', 'stock_move_id': False},
                           {'id': 101, 'name': 'STJ/2026/1', 'move_type': origen_tipo, 'state': 'posted',
                            'team_id': False, 'invoice_origin': False, 'stock_move_id': [70, 'm']}],
            account__move__line=lin,
            stock__move=[{'id': 70, 'sale_line_id': [80, 'l'], 'product_id': [prod_sal, 'P'], 'quantity': 1,
                          'state': 'done', 'picking_code': 'outgoing', 'bom_line_id': False}],
            sale__order__line=[{'id': 80, 'order_id': [90, 'SO1'], 'product_id': [1, 'P1'], 'product_uom_qty': 1,
                                'qty_delivered': 1 - devuelta, 'qty_invoiced': 1, 'display_type': False}],
            sale__order=[{'id': 90, 'name': 'SO1', 'team_id': [5, 'A'], 'state': 'sale', 'invoice_status': 'invoiced',
                          'delivery_status': 'full', 'picking_ids': [60]}],
            stock__picking=[{'id': 60, 'name': 'OUT/1', 'picking_type_code': 'outgoing', 'state': 'done'}],
            product__product=[{'id': 1, 'product_tmpl_id': [1, 't'], 'default_code': 'P1', 'standard_price': 1},
                              {'id': 2, 'product_tmpl_id': [2, 't'], 'default_code': 'C2', 'standard_price': 1}],
            mrp__bom=[{'id': 1, 'product_id': [1, 'P1'], 'product_tmpl_id': [1, 't'], 'type': 'phantom',
                       'product_qty': 1, 'bom_line_ids': [1]}] if kit else [],
            mrp__bom__line=[{'id': 1, 'product_id': [2, 'C2'], 'product_qty': 1, 'bom_id': [1, 'b']}])

    def corre(odoo):
        m.OdooModelProxy = lambda timeout=300: odoo
        m.get_account_id = lambda o, c: {'205.06.003': C205, '501.01.001': C501}[c]
        m.get_amazon_team_ids = lambda o: [5]
        m.SECO, m.notify_slack = True, lambda t: None
        m._dir = tempfile.mkdtemp()
        lineas, tomar = [], logging.Handler()
        tomar.emit = lambda r: lineas.append(r.getMessage())
        m.log.setLevel(logging.INFO)
        m.log.addHandler(tomar)
        m.run('2026-12')
        m.log.removeHandler(tomar)
        return '\n'.join(lineas)

    s = corre(escena('AB-1245', 'out_invoice'))
    revisa('Amazon Business (AB-1245) con costo distinto: entra al ajuste',
           'SO a ajustar: 1 | neto 10.00' in s and 'costeo de producto' in s and 'AB-1245' in s, s[-400:])
    s = corre(escena('AB-1300', 'out_invoice', kit=True, prod_sal=2))
    revisa('kit de Amazon Business: no se reporta como "Factura sin costo"',
           'SO a ajustar: 1' in s and 'Diferencia de costo' in s and 'Factura sin costo' not in s, s[-400:])
    s = corre(escena('INV/2026/1', 'out_invoice'))
    revisa('sin cambios: factura normal INV/', 'SO a ajustar: 1 | neto 10.00' in s, s[-300:])
    s = corre(escena('AB-1301', 'out_invoice', prod_sal=2))
    revisa('sin cambios: productos distintos sin kit no se ajustan',
           'SO a ajustar: 0' in s and 'productos distintos sin kit 1' in s, s[-300:])
    s = corre(escena('AB-1302', 'out_invoice', devuelta=1))
    revisa('sin cambios: devolucion pendiente de NC no se ajusta',
           'SO a ajustar: 0' in s and 'devolucion o entrega incompleta 1' in s, s[-300:])
    # SO de 2 piezas: un AB publicado, otro en borrador (Odoo lo cuenta en qty_invoiced).
    for liga in ('origen', 'solo ligado a la SO'):
        o = escena('AB-1479', 'out_invoice')
        o.t['account.move'][102] = {'id': 102, 'name': 'AB-1493', 'move_type': 'out_invoice', 'state': 'draft',
                                    'team_id': [5, 'A'], 'stock_move_id': False,
                                    'invoice_origin': 'SO1' if liga == 'origen' else False}
        o.t['sale.order'][90]['invoice_ids'] = [100, 102]
        s = corre(o)
        revisa(f'SO con otro AB en borrador ({liga}): no se ajusta y se reporta',
               'SO a ajustar: 0' in s and 'factura en borrador 1' in s and 'SO1 (AB-1493)' in s, s[-500:])
    # Un asiento manual con nombre de factura no debe tomarse por factura.
    s = corre(escena('AB-MANUAL', 'entry'))
    revisa('un asiento que no es factura no entra aunque se llame AB-', 'SO a ajustar: 0' in s, s[-300:])
    if hasattr(m, 'movs_de_factura'):
        tipos = ['out_invoice', 'out_refund', 'entry', 'in_invoice', 'in_refund', 'out_receipt']
        o = FakeOdoo(account__move=[{'id': i, 'move_type': t} for i, t in enumerate(tipos, 1)])
        revisa('solo factura y NC de cliente cuentan como factura',
               m.movs_de_factura(o, [{'move_id': [i, 'x']} for i in range(1, 7)]) == {1, 2})


# --- 01: pedidos con mas de un CFDI de Amazon --------------------------------
class OdooFacturas(FakeOdoo):
    """create/post de facturas con la regla de un CFDI nominativo por pedido."""
    excepcion_amzb = False

    def sale_order_line__search_read(self, a, k):
        filas = [dict(r) for r in self.filtra('sale.order.line', a[0])]
        for r in filas:      # Odoo cuenta tambien los borradores
            r['qty_invoiced'] = round(sum(
                v['quantity'] for f in self.t['account.move'].values() if f['state'] != 'cancel'
                for v in f['lineas'] if v['sale_line_ids'][0][1] == r['id']), 2)
        return filas

    def account_move__create(self, a, k):
        v = a[0]
        lineas = [c[2] for c in v['invoice_line_ids']]
        base = round(sum(round(l['quantity'] * l['price_unit'], 2) for l in lineas), 2)
        i = self.nuevo('account.move', {
            'name': v.get('name') or '/', 'state': 'draft', 'ref': v['ref'], 'move_type': v['move_type'],
            'invoice_origin': v['invoice_origin'], 'payment_state': 'not_paid', 'journal_id': v.get('journal_id'),
            'invoice_date': v.get('invoice_date'), 'amount_untaxed': base, 'amount_tax': round(base * .16, 2),
            'amount_total': round(base * 1.16, 2), 'l10n_mx_edi_cfdi_uuid': False, 'partner_id': v['partner_id'],
            'lineas': lineas})
        self.nuevo('account.move.line', {'move_id': [i, 'x'], 'account_type': 'asset_receivable',
                                         'account_id': [CXC, 'cxc'], 'display_type': 'payment_term'})
        self.t['sale.order'][1]['invoice_ids'].append(i)
        return i

    def account_move__action_post(self, a, k):
        f = self.t['account.move'][a[0][0]]
        otras = [x for x in self.t['account.move'].values()
                 if x['state'] == 'posted' and x['invoice_origin'] == f['invoice_origin']]
        if otras and not self.excepcion_amzb:
            raise xmlrpc.client.Fault(2, f"El pedido {f['invoice_origin']} ya tiene la factura nominativa "
                                         f"{otras[0]['name']} vigente.\n\nSolo se permite un CFDI nominativo "
                                         f"vigente por pedido.")
        f['state'] = 'posted'


def grupo_cfdi():
    m = cargar(FACT, '01_amz_billing')
    m.conciliar_salida = lambda *a: {'estado': 'SIN_SALIDA', 'detalle': ''}
    m.postear_chatter = lambda *a, **k: None
    cat = {'formas_pago': {}, 'mx_country_id': 1, 'cuenta_merc_no_enviada': C205, 'producto_envio': 99,
           'diario_b2b': 77}

    def cfdi(folio, total, rfc='ABC010101AB1', fecha='2026-12-08 10:00:00'):
        base = round(total / 1.16, 2)
        return {'uuid': f'UUID-{folio}', 'series': 'AB', 'folio': folio, 'total': total, 'subtotal': base,
                'discount': 0, 'taxes': round(total - base, 2), 'date': fecha, 'receiver_rfc': rfc}

    def odoo_con(lineas):
        o = OdooFacturas(
            account__move=[], res__partner=[{'id': 3, 'vat': 'ABC010101AB1'}],
            sale__order=[{'id': 1, 'name': 'SO1', 'state': 'sale', 'team_id': [5, 'A'], 'invoice_ids': [],
                          'order_line': [i for i, *_ in lineas], 'partner_id': [3, 'x'],
                          'date_order': '2026-12-07 00:00:00'}],
            sale__order__line=[{'id': i, 'name': sku, 'product_id': [i, sku], 'product_uom': [1, 'u'],
                                'product_uom_qty': q, 'qty_delivered': 0, 'price_unit': p / 1.16, 'discount': 0,
                                'tax_id': [14], 'sequence': 1, 'display_type': False} for i, sku, q, p in lineas],
            product__product=[{'id': i, 'default_code': sku} for i, sku, *_ in lineas])
        return o

    def corre(o, desglose, total):
        res = []
        m.update_staging = lambda db, i, st, **k: res.append((st, k))
        raw = {'desglose_b2b': desglose, 'cfdi_amazon_business': (desglose or [{'cfdi': cfdi('1', total)}])[0]['cfdi'],
               'importes': {}}
        m.procesar(o, None, {'id': 1, 'mkp_order_id': '701-1', 'odoo_so_name': 'SO1', 'status': 'PENDING_B2B_LINK',
                             'total_amount': total, 'cfdi_uuid': (desglose or [{'cfdi': {'uuid': 'UUID-1'}}])[0]['cfdi']['uuid'],
                             'raw_json': json.dumps(raw)}, CXC, m.nuevos_stats(), cat, {})
        return res[-1]

    m.conciliadas = []
    m.conciliar_salida = lambda od, so, i, c: m.conciliadas.append(i) or {'estado': 'CONCILIADA', 'detalle': ''}

    def vivas(o):
        return sorted((f['name'], f['state']) for f in o.t['account.move'].values())

    # AB-1489 / AB-1509: dos SKU, dos envios.
    lineas = [(1, 'SHM', 1, 1589.0), (2, 'KME', 1, 1399.0)]
    por_envio = [{'cfdi': cfdi('1489', 1589.0), 'envio': {'pieza': 'a', 'items': [{'sku': 'SHM', 'qty': 1}]}},
                 {'cfdi': cfdi('1509', 1399.0), 'envio': {'pieza': 'b', 'items': [{'sku': 'KME', 'qty': 1}]}}]
    o = odoo_con(lineas)
    st, k = corre(o, por_envio, 2988.0)
    revisa('Odoo rechaza el segundo CFDI nominativo: queda en espera, no en ERROR',
           st == 'B2B_NOMINATIVA_UNICA' and 'AB-1509' in k['error_log'], (st, k))
    corre(o, por_envio, 2988.0)
    st, k = corre(o, por_envio, 2988.0)
    revisa('tres corridas sin la excepcion: un solo borrador y sigue en espera',
           st == 'B2B_NOMINATIVA_UNICA' and vivas(o) == [('AB-1489', 'posted'), ('AB-1509', 'draft')], (st, vivas(o)))
    o.excepcion_amzb = True
    st, k = corre(o, por_envio, 2988.0)
    revisa('con la excepcion de AMZB se publica ESE borrador y la orden queda vinculada',
           st == 'ODOO_B2B_LINKED' and vivas(o) == [('AB-1489', 'posted'), ('AB-1509', 'posted')]
           and o.veces('account.move', 'create') == 2, (st, vivas(o)))
    revisa('las dos facturas quedan en el registro de la orden',
           sorted(f['factura'] for f in k.get('facturas', [])) == ['AB-1489', 'AB-1509'], k)
    st, k = corre(o, por_envio, 2988.0)
    revisa('una corrida mas no crea nada', st == 'ODOO_B2B_LINKED' and len(vivas(o)) == 2, (st, vivas(o)))

    # Finanzas publica el borrador a mano antes de la corrida.
    for titulo, cambio in (('tal cual', {}), ('con la referencia cambiada', {'ref': 'publicada por Finanzas'}),
                           ('con referencia y origen cambiados', {'ref': 'X', 'invoice_origin': 'otro'})):
        o = odoo_con(lineas)
        corre(o, por_envio, 2988.0)
        b = next(f for f in o.t['account.move'].values() if f['state'] == 'draft')
        b.update(state='posted', **cambio)
        m.conciliadas.clear()
        st, k = corre(o, por_envio, 2988.0)
        revisa(f'borrador publicado a mano ({titulo}): ODOO_B2B_LINKED, sin factura nueva',
               st == 'ODOO_B2B_LINKED' and len(vivas(o)) == 2 and len(k['facturas']) == 2, (st, k, vivas(o)))
        revisa(f'  y se concilia la 205.06.003 de los dos', sorted(m.conciliadas) == sorted(o.t['account.move']),
               m.conciliadas)
    o = odoo_con(lineas)
    corre(o, por_envio, 2988.0)
    next(f for f in o.t['account.move'].values() if f['state'] == 'draft')['ref'] = 'editada'
    o.excepcion_amzb = True
    st, k = corre(o, por_envio, 2988.0)
    revisa('borrador con la referencia cambiada: se publica ese, no se crea otro',
           st == 'ODOO_B2B_LINKED' and vivas(o) == [('AB-1489', 'posted'), ('AB-1509', 'posted')], (st, vivas(o)))
    o = odoo_con(lineas)
    corre(o, por_envio, 2988.0)
    b = next(f for f in o.t['account.move'].values() if f['state'] == 'draft')
    b.update(state='posted', amount_total=1300.0)
    st, k = corre(o, por_envio, 2988.0)
    revisa('publicado a mano por otro importe: se vincula y queda la nota para revisar',
           st == 'ODOO_B2B_LINKED' and 'REVISAR AB-1509' in k['error_log'], (st, k))

    o = odoo_con(lineas)
    corre(o, por_envio, 2988.0)
    b = next(f for f in o.t['account.move'].values() if f['state'] == 'draft')
    b['amount_total'] = 900.0
    o.excepcion_amzb = True
    st, k = corre(o, por_envio, 2988.0)
    revisa('borrador editado a mano que ya no cuadra con el CFDI: no se publica',
           st == 'ERROR' and 'BORRADOR_NO_CUADRA' in k['error_log'] and b['state'] == 'draft', (st, k))

    o = odoo_con(lineas)
    o.excepcion_amzb = True
    st, k = corre(o, por_envio, 2988.0)
    revisa('sin cambios: dos CFDI repartidos por envio', st == 'ODOO_B2B_LINKED' and len(vivas(o)) == 2
           and all(len(f['lineas']) == 1 for f in o.t['account.move'].values()), (st, vivas(o)))

    # Sin reparto por envio.
    sin = [{'cfdi': cfdi(f, t), 'envio': None} for f, t in (('1', 1000.0), ('2', 1000.0), ('3', 1000.0))]
    o = odoo_con([(1, 'A', 1, 1799.0), (2, 'B', 2, 600.5)])
    o.excepcion_amzb = True
    st, k = corre(o, sin, 3000.0)
    fs = list(o.t['account.move'].values())
    qty = {s: round(sum(v['quantity'] for f in fs for v in f['lineas'] if v['product_id'] == s), 2) for s in (1, 2)}
    revisa('no se puede repartir por envio: se registran los tres, cada uno por su importe',
           st == 'ODOO_B2B_LINKED' and [abs(f['amount_total'] - 1000) <= .02 for f in fs] == [True] * 3
           and 'SIN_REPARTO' in k['error_log'], (st, k, [f['amount_total'] for f in fs]))
    revisa('entre todas facturan las piezas exactas de la SO, ligadas a sus lineas', qty == {1: 1.0, 2: 2.0}
           and all(v['sale_line_ids'] for f in fs for v in f['lineas']), qty)
    for nombre, totales, palabra in (('suman mas que la SO (generico y nominativo, F-122)', (3000.0, 1500.0, 1500.0), 'sobra'),
                                     ('suman menos que la SO (falta un CFDI)', (1000.0, 1000.0), 'falta')):
        o = odoo_con([(1, 'A', 1, 3000.0)])
        o.excepcion_amzb = True
        st, k = corre(o, [{'cfdi': cfdi(str(i), t), 'envio': None} for i, t in enumerate(totales, 1)], sum(totales))
        revisa(f'{nombre}: no se registra ninguno',
               st == 'B2B_SPLIT_MISMATCH' and palabra in k['error_log'] and not vivas(o), (st, k))

    o = odoo_con([(1, 'A', 1, 500.0)])
    st, k = corre(o, None, 500.0)
    revisa('sin cambios: Business de un solo CFDI', st == 'ODOO_B2B_LINKED' and vivas(o) == [('AB-1', 'posted')], (st, vivas(o)))
    o = odoo_con([(1, 'A', 1, 500.0)])
    o.nuevo('account.move', {'name': 'INV/9', 'state': 'posted', 'ref': 'AUTOINV:SO1', 'move_type': 'out_invoice',
                             'invoice_origin': 'SO1', 'payment_state': 'not_paid', 'amount_total': 500.0,
                             'l10n_mx_edi_cfdi_uuid': 'NUESTRO', 'lineas': []})
    st, k = corre(o, None, 500.0)
    revisa('sin cambios: con factura nuestra viva no se vincula el CFDI', st == 'B2B_FACTURADA_PG' and len(vivas(o)) == 1, st)

    # Recorrido completo del loader con la fila como esta hoy: ERROR, retry 1, un AB
    # publicado y el otro en borrador (AB-1509 / SO10475728 y AB-864 / SO10171287).
    def loader(o, n_cfdi=2, desglose=por_envio, log='Solo se permite un CFDI nominativo vigente por pedido.'):
        tabla = {'id': 1, 'mkp_order_id': '701-1', 'odoo_so_name': 'SO1', 'cfdi_uuid': 'UUID-1489', 'total_amount': 2988.0,
                 'status': 'ERROR', 'retry_count_loader': 1, 'error_log': f"Fallo el post: <Fault 2: '{log}'>",
                 'raw_json': json.dumps({'desglose_b2b': desglose, 'importes': {}, 'log_conciliacion': {'tipo': 'B2B'},
                                         'cfdi_amazon_business': dict(por_envio[0]['cfdi'], n_cfdi=n_cfdi)})}

        class C:
            rowcount = 0

            def execute(self, sql, p=()):
                self.f, self.rowcount = [], 0
                if "status = 'ERROR'" in sql and 'UPDATE' in sql:        # reabrir_nominativa_unica
                    if tabla['status'] == 'ERROR' and p[1].strip('%') in tabla['error_log'].lower():
                        tabla.update(status='PENDING_B2B_LINK', retry_count_loader=0)
                        self.rowcount = 1
                elif 'SELECT id, mkp_order_id, odoo_so_name, cfdi_uuid' in sql:
                    if tabla['status'] == p[1] and tabla['retry_count_loader'] < 3:
                        self.f = [dict(tabla)]
                elif "SET status = 'PROCESSING'" in sql and tabla['status'].startswith('PENDING'):
                    tabla['status'], self.rowcount = 'PROCESSING', 1

            def fetchall(self):
                return self.f

            def close(self):
                pass

        class D:
            def cursor(self, dictionary=False):
                return C()

            def commit(self):
                pass
        for f in ('alertar_sat_cancelado_vivo', 'alertar_generico_reemplazado', 'marcar_business_en_so'):
            setattr(m, f, lambda *a: None)
        m.reabrir_facturas_canceladas = lambda *a: []
        m.OdooModelProxy, m.get_account_id = lambda timeout=300: o, lambda *a: CXC
        m.cargar_catalogos = lambda od: cat
        m.QUOTA_B2B = m.QUOTA_B2C = m.PROD_MAX_FACTURAS = None
        m.update_staging = lambda db, i, st, **k: tabla.update(status=st, error_log=k.get('error_log') or '',
                                                               facturas=k.get('facturas'))
        m.run_loader(D())
        return tabla

    def como_hoy():
        o = odoo_con(lineas)
        corre(o, por_envio, 2988.0)
        o.llamadas.clear()
        m.conciliadas.clear()
        o.excepcion_amzb = True          # Will apago la regla
        return o, next(f['id'] for f in o.t['account.move'].values() if f['state'] == 'draft')
    o, borrador = como_hoy()
    t = loader(o)
    revisa('fila en ERROR con retry 1: la primera corrida la retoma y queda ODOO_B2B_LINKED',
           t['status'] == 'ODOO_B2B_LINKED' and len(t['facturas']) == 2, t)
    revisa('  publica ESE borrador, sin crear otro', o.veces('account.move', 'create') == 0
           and o.t['account.move'][borrador]['state'] == 'posted' and len(vivas(o)) == 2, vivas(o))
    revisa('  y concilia la 205.06.003 de la que publica', borrador in m.conciliadas, m.conciliadas)
    o, borrador = como_hoy()
    o.t['account.move'][borrador]['state'] = 'posted'
    t = loader(o)
    revisa('la misma fila si alguien ya lo publico: se adopta', t['status'] == 'ODOO_B2B_LINKED'
           and o.veces('account.move', 'create') == 0, t)
    o, borrador = como_hoy()
    t = loader(o, desglose=None)
    revisa('dos CFDI y sin reparto en esta corrida: espera, no se cierra con uno solo',
           t['status'] == 'B2B_SPLIT_MISMATCH' and o.t['account.move'][borrador]['state'] == 'draft', t)
    o, borrador = como_hoy()
    t = loader(o, log='El periodo esta cerrado')
    revisa('sin cambios: un ERROR por otra causa no se retoma', t['status'] == 'ERROR', t)

    if not hasattr(m, 'desglose_sin_reparto'):
        revisa('01 tiene el registro sin reparto', False, 'version anterior')
        return

    # Miner: cuando se espera y cuando no.
    class Cur:
        def __init__(self, retenidos, cfdis):
            self.r, self.c = retenidos, cfdis

        def execute(self, sql, p=()):
            pass

        def fetchone(self):
            return {'n': self.r}

        def fetchall(self):
            return self.c
    viejo, hoy = (m.HOY_CORRIDA - timedelta(days=5)), m.HOY_CORRIDA - timedelta(hours=2)
    dos = lambda f, rfcs=('X', 'X'): [cfdi(str(i), 100.0, r, f'{f:%Y-%m-%d %H:%M:%S}') for i, r in enumerate(rfcs)]
    revisa('Amazon aun retiene un envio: se espera', 'retiene' in (m.desglose_sin_reparto(Cur(1, dos(viejo)), 'o')[1] or ''))
    revisa('CFDI de menos de 72 h: se espera', '72 h' in (m.desglose_sin_reparto(Cur(0, dos(hoy)), 'o')[1] or ''))
    revisa('receptores distintos: se espera',
           'receptores' in (m.desglose_sin_reparto(Cur(0, dos(viejo, ('X', 'XAXX010101000'))), 'o')[1] or ''))
    revisa('nada pendiente: se registran sin reparto', len(m.desglose_sin_reparto(Cur(0, dos(viejo)), 'o')[0]) == 2)

    revisa('sin CFDI vigentes: se espera, no revienta', m.desglose_sin_reparto(Cur(0, []), 'o')[0] == [])
    revisa('CFDI sin fecha: se espera, no revienta',
           'sin fecha' in m.desglose_sin_reparto(Cur(0, [dict(c, date=None) for c in dos(viejo)]), 'o')[1])
    iso = [dict(c, date=f'{viejo:%Y-%m-%dT%H:%M:%SZ}') for c in dos(viejo)]
    revisa('fecha ISO con T: se acepta', len(m.desglose_sin_reparto(Cur(0, iso), 'o')[0]) == 2)

    # Miner completo de reevaluacion: filas en la tabla de control y sus CFDI.
    def reevalua(filas, cfdis, envios=None):
        escrito = []

        class C:
            def execute(self, sql, p=()):
                self.q = sql
                if sql.strip().startswith('UPDATE'):
                    escrito.append((p[-1] if "status = 'PENDING_B2B_LINK'" not in sql else 'PENDIENTE', p))
                elif 'amz_b2b_invoices' in sql:
                    self.f = cfdis[p[0]]
                    if isinstance(self.f, Exception):
                        raise self.f
                elif 'n_cfdi' in sql:
                    self.f = filas

            def fetchall(self):
                return self.f

            def fetchone(self):
                return {'n': 0}

            def close(self):
                pass

        class D:
            def cursor(self, dictionary=False):
                return C()

            def commit(self):
                pass
        m.leer_envios = lambda c, o: (envios or {}).get(o, [])
        m.reevaluar_varios_cfdi(D(), set())
        return escrito

    def fila(i, orden, status='B2B_SPLIT_MISMATCH', n=2):
        return {'id': i, 'mkp_order_id': orden, 'odoo_so_name': f'SO{i}', 'status': status, 'n_cfdi': n}
    dos_envios = [{'pieza': 'a', 'total': 100.0, 'items': []}, {'pieza': 'b', 'total': 100.0, 'items': []}]
    e = reevalua([fila(1, 'malo'), fila(2, 'cancelados'), fila(3, 'bueno')],
                 {'malo': ValueError('dato raro'), 'cancelados': [], 'bueno': dos(viejo)}, {'bueno': dos_envios})
    revisa('un pedido con error y otro con sus CFDI cancelados no detienen al siguiente',
           [x[0] for x in e] == [1, 2, 'PENDIENTE'], e)
    gen = ('XAXX010101000',) * 2
    e = reevalua([fila(1, 'g', 'TOTAL_DIFF', 1)], {'g': dos(hoy, gen)}, {'g': dos_envios})
    revisa('CFDI genericos de menos de 72 h en TOTAL_DIFF: se espera la refactura nominativa', e == [], e)
    e = reevalua([fila(1, 'g', 'TOTAL_DIFF', 1)], {'g': dos(viejo, gen)}, {'g': dos_envios})
    revisa('los mismos con mas de 72 h: se registran', [x[0] for x in e] == ['PENDIENTE'], e)
    e = reevalua([fila(1, 'n', 'TOTAL_DIFF', 1)], {'n': dos(hoy)}, {'n': dos_envios})
    revisa('nominativos repartibles: no esperan', [x[0] for x in e] == ['PENDIENTE'], e)
    e = reevalua([fila(1, 'n', 'TOTAL_DIFF', 2)], {'n': dos(viejo)}, {'n': dos_envios})
    revisa('TOTAL_DIFF sin CFDI nuevos: sigue para Finanzas', e == [], e)
    m = cargar(FACT, '01_amz_billing')

    visto = []

    class CurE(Cur):
        def execute(self, sql, p=()):
            visto.append((sql.count('posted_date >= DATE_SUB'), p))

        def fetchall(self):
            return []
    m.leer_envios(CurE(0, []), 'o')
    revisa('los envios se leen por pedido, sin ventana de fechas', visto == [(0, ('o', 'o'))], visto)


# --- 08: NC sin timbrar y correo ---------------------------------------------
def grupo_nc():
    m = cargar(NC, '08_loader_amz_refund_payments')
    m.DRY_RUN = False
    m.pago_de_reverso = lambda *a: 1
    venta = {'liberados': {'111': datetime(2026, 11, 1)}, 'diferida': False, 'registrados': {'111'}, 'cancelada': False}
    ctx = {'journal_id': 7, 'redondeo': REDONDEO}

    def corre(uuid, error_log=None, saldo=100.0, entorno='prod'):
        m.ENTORNO = entorno
        o = FakeOdoo(account__move=[
            {'id': 1, 'name': 'DEV/1', 'state': 'posted', 'date': '2026-12-01', 'amount_total': 100.0,
             'l10n_mx_edi_cfdi_uuid': uuid, 'amount_residual': saldo},
            {'id': 2, 'name': 'INV/2', 'state': 'posted', 'amount_total': 100.0, 'amount_residual': 0.0}])
        m.lineas_cxc = lambda od, i: [{'id': i, 'account_id': [CXC, 'c'], 'reconciled': False, 'matched_debit_ids': [],
                                       'amount_residual': o.t['account.move'][i]['amount_residual']}]
        guardado = []
        m.guardar = lambda db, i, status=None, error_log=None, **k: guardado.append((status, error_log))
        r = {'id': 1, 'mkp_order_id': '702-1', 'mp_refund_id': 'R', 'odoo_so_name': 'SO1', 'odoo_invoice_id': 2,
             'odoo_refund_id': 1, 'odoo_refund_name': 'DEV/1', 'refund_amount': 100.0, 'error_log': error_log,
             'raw_json': json.dumps({'liberacion': {'settlement_id': '222'}})}
        fila = m.procesar(o, None, r, venta, {CXC}, ctx, datetime(2026, 12, 9))
        return o, guardado[-1], fila

    fallo = 'TIMBRADO_FALLIDO: CFDI40119 del PAC'
    o, g, fila = corre(False, fallo)
    revisa('NC sin UUID: no se concilia y conserva el error del timbrado',
           o.veces('account.payment.register', 'create') == 0 and g == (None, fallo), g)
    revisa('aparece en el reporte como NC sin timbrar', fila['categoria'] == 'NC sin timbrar', fila)
    o, g, _ = corre(False, None)
    revisa('NC sin UUID y sin nota previa: tampoco se concilia',
           o.veces('account.payment.register', 'create') == 0 and (g[1] or '').startswith('TIMBRADO_FALLIDO'), g)
    o, g, _ = corre(False, fallo, saldo=0.0)
    revisa('ya conciliada a mano pero sin UUID: no se cierra ni pierde el error', g == (None, fallo), g)
    o, g, _ = corre('UUID-1', fallo)
    revisa('timbrada despues a mano: se concilia y se limpia el error', g == ('NC_PAYMENT_REVERSED', None), g)
    o, g, _ = corre('UUID-1')
    revisa('sin cambios: NC timbrada se concilia con su reverso', g == ('NC_PAYMENT_REVERSED', None)
           and o.t['account.payment'], g)
    o, g, _ = corre(False, None, entorno='staging')
    revisa('sin cambios: en pruebas (timbrado apagado) se concilia sin UUID', g[0] == 'NC_PAYMENT_REVERSED', g)
    if not hasattr(m, 'escribir_correo'):
        revisa('08 deja los archivos del correo', False, 'version anterior')
        return
    # Corrida en seco completa: lo que conciliaria hoy sigue abierto y va al correo.
    def en_seco(uuid):
        m.CORREO_DIR = m._dir = tempfile.mkdtemp()
        m.ENTORNO, m.DRY_RUN = 'prod', True
        o = FakeOdoo(account__move=[
            {'id': 1, 'name': 'DEV/1', 'state': 'posted', 'date': '2026-12-01', 'amount_total': 100.0,
             'l10n_mx_edi_cfdi_uuid': uuid, 'amount_residual': 100.0},
            {'id': 2, 'name': 'INV/2', 'state': 'posted', 'amount_total': 100.0, 'amount_residual': 0.0}])
        m.lineas_cxc = lambda od, i: [{'id': i, 'account_id': [CXC, 'c'], 'reconciled': False, 'matched_debit_ids': [],
                                       'amount_residual': o.t['account.move'][i]['amount_residual']}]
        m.validar_entorno, m.OdooModelProxy = lambda: None, lambda: o
        m.get_db_connection = lambda: type('D', (), {'close': lambda s: None})()
        m.leer = lambda *a: [{'id': 1, 'mkp_order_id': '702-1', 'mp_refund_id': 'R', 'odoo_so_name': 'SO1',
                              'odoo_invoice_id': 2, 'odoo_refund_id': 1, 'odoo_refund_name': 'DEV/1',
                              'refund_amount': 100.0, 'error_log': None,
                              'raw_json': json.dumps({'liberacion': {'settlement_id': '222'}})}]
        m.ventas_en_amazon = lambda *a: {'702-1': venta}
        m.depositos_de = lambda *a: {'222': datetime(2026, 12, 9)}
        m.get_account_id = lambda *a: CXC
        m.find_journal_by_account = lambda *a: 7
        guardado = []
        m.guardar = lambda *a, **k: guardado.append(a)
        m.run()
        ruta = os.path.join(m.CORREO_DIR, 'nc_sin_conciliar.csv')
        texto = open(ruta, encoding='utf-8-sig').read() if os.path.exists(ruta) else ''
        return texto, guardado, o
    texto, guardado, o = en_seco('UUID-1')
    revisa('correo: incluye la NC que 08 conciliaria en la siguiente corrida, sin escribir nada',
           'DEV/1' in texto and 'se concilia en la siguiente corrida' in texto and '100.0' in texto
           and not guardado and o.veces('account.payment.register', 'create') == 0, texto)
    m.CORREO_DIR = tempfile.mkdtemp()
    m.escribir_correo([{'nc': 'DEV/1', 'saldo_nc': 1350.44, 'dias_abierta': 20, 'categoria': 'NC sin timbrar',
                        'detalle': '<b>PAC</b>', 'so': 'SO1'}], {'NC sin timbrar': [1, 1350.44]})
    with open(os.path.join(m.CORREO_DIR, 'email_body_nc.html'), encoding='utf-8') as fh:
        cuerpo = fh.read()
    revisa('correo: total, motivo y texto escapado', '1 NC por $1,350.44' in cuerpo and '&lt;b&gt;PAC' in cuerpo
           and os.path.exists(os.path.join(m.CORREO_DIR, 'nc_sin_conciliar.csv')))


GRUPOS = {'cobro': grupo_cobro, 'tardio': grupo_tardio, 'cierre': grupo_cierre, 'cfdi': grupo_cfdi, 'nc': grupo_nc}

if __name__ == '__main__':
    logging.getLogger().handlers = []
    logging.getLogger().addHandler(logging.NullHandler())
    for g in sys.argv[1:] or GRUPOS:
        print(f'[{g}]')
        try:
            GRUPOS[g]()
        except Exception as e:
            if os.getenv('AMZ_PRUEBA_TRAZA'):
                raise
            revisa(f'{g}: termina sin excepcion', False, f'{type(e).__name__}: {e}')
    print(f'\n{TOTAL[0] - len(FALLOS)} de {TOTAL[0]} en verde')
    sys.exit(1 if FALLOS else 0)
