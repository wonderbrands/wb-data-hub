# ── Pruebas con Odoo, MySQL, MeLi y SAT simulados (no se conecta a nada) ──
# Corre los scripts reales (06, sustituciones, traslado, alerta y 23) contra un Odoo en memoria: publicar, conciliar,
# cancelar y regresar a borrador mueven saldos, costo y cantidad facturada de la SO como en Odoo 18. La simulación
# reproduce el comportamiento conocido; NO sustituye una prueba en una base de pruebas de Odoo.
#   python 24_prueba_simulada_nc_ml.py            -> todos los casos
#   python 24_prueba_simulada_nc_ml.py traslado   -> los casos cuyo nombre contiene "traslado"
import os
import re
import sys
import json
import base64
import sqlite3
import tempfile
import importlib.util
import traceback
import xmlrpc.client
from datetime import datetime, timedelta, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
HOY = (datetime.now(timezone.utc) - timedelta(hours=6)).date()
PG = 13436
M2O = {'journal_id': 'account.journal', 'partner_id': 'res.partner', 'team_id': 'crm.team', 'move_id': 'account.move', 'product_id': 'product.product',
       'account_id': 'account.account', 'reversed_entry_id': 'account.move', 'order_id': 'sale.order', 'sale_id': 'sale.order',
       'picking_id': 'stock.picking', 'stock_move_id': 'stock.move', 'location_id': 'stock.location', 'location_dest_id': 'stock.location',
       'debit_move_id': 'account.move.line', 'credit_move_id': 'account.move.line', 'fiscal_position_id': 'account.fiscal.position',
       'company_id': 'res.company', 'payment_id': 'account.payment', 'position_id': 'account.fiscal.position',
       'account_src_id': 'account.account', 'account_dest_id': 'account.account', 'cash_basis_transition_account_id': 'account.account',
       'tax_line_id': 'account.tax'}
X2M = {'invoice_line_ids': 'account.move.line', 'sale_line_ids': 'sale.order.line'}


class Odoo:
    """Lo mínimo de Odoo 18 que usan los scripts."""

    def __init__(self):
        self.db, self.seq, self.falla, self.escrituras, self.hooks = {}, 100, None, 0, []

    def add(self, model, /, **v):
        self.seq += 1
        v.setdefault('id', self.seq)
        self.db.setdefault(model, {})[v['id']] = v
        return v['id']

    # ── lectura ──
    def val(self, model, r, f):
        if model == 'account.move' and r.get('move_type') != 'entry':
            ls = [x for x in self.db.get('account.move.line', {}).values() if x['move_id'] == r['id']]
            prod = [x for x in ls if x.get('display_type') == 'product']
            tax = [x for x in ls if x.get('display_type') == 'tax']
            if f == 'amount_tax':
                return round(sum(abs(x['debit'] - x['credit']) for x in tax), 2)
            if f == 'amount_total':
                return round(sum(abs(x['debit'] - x['credit']) for x in prod + tax), 2)
            if f == 'amount_residual':
                return round(abs(sum(self.val('account.move.line', x, 'amount_residual') for x in ls if x.get('account_type') == 'asset_receivable')), 2)
            if f == 'payment_state':
                res = self.val(model, r, 'amount_residual')
                return 'not_paid' if r['state'] != 'posted' or res >= self.val(model, r, 'amount_total') else 'paid' if res < 0.005 else 'partial'
            if f == 'tax_totals':
                return {'subtotals': [{'tax_groups': [{'tax_amount_currency': self.val(model, r, 'amount_tax')}]}]}
            if f == 'invoice_line_ids':
                return [x['id'] for x in prod]
        if model == 'account.move.line':
            parts = self.db.get('account.partial.reconcile', {}).values()
            if f == 'matched_debit_ids':
                return [p['id'] for p in parts if p['credit_move_id'] == r['id']]
            if f == 'matched_credit_ids':
                return [p['id'] for p in parts if p['debit_move_id'] == r['id']]
            if f == 'amount_residual':
                if not self.acc(r).get('reconcile'):
                    return 0.0
                usado = sum(p['amount'] * (-1 if p['debit_move_id'] == r['id'] else 1) for p in parts if r['id'] in (p['debit_move_id'], p['credit_move_id']))
                return round(r['debit'] - r['credit'] + usado, 2)
            if f == 'reconciled':
                return bool(self.acc(r).get('reconcile')) and abs(self.val(model, r, 'amount_residual')) < 0.005
            if f == 'parent_state':
                return self.db['account.move'][r['move_id']]['state']
            if f == 'account_type':
                return r.get('account_type', self.acc(r).get('account_type'))
            if f == 'price_total':
                return round(r.get('quantity', 0) * r.get('price_unit', 0) * 1.16, 2)
            if f == 'date':
                return self.db['account.move'][r['move_id']]['date']
        if model == 'sale.order.line':
            if f == 'qty_invoiced':   # Odoo 18: borrador y publicado cuentan; la NC resta
                tot = 0
                for x in self.db['account.move.line'].values():
                    mv = self.db['account.move'][x['move_id']]
                    if r['id'] in (x.get('sale_line_ids') or []) and mv['state'] != 'cancel':
                        tot += x['quantity'] * (1 if mv['move_type'] == 'out_invoice' else -1)
                return tot
            if f == 'state':
                return self.db['sale.order'][r['order_id']]['state']
        return r.get(f, False if f != 'sale_line_ids' else [])

    def acc(self, line):
        return self.db['account.account'][line['account_id']]

    def paths(self, model, r, path):
        f, _, rest = path.partition('.')
        v = self.val(model, r, f)
        if not rest:
            return [v]
        sub = M2O.get(f) or X2M.get(f)
        ids = v if isinstance(v, list) else [v] if v else []
        return [y for i in ids for y in self.paths(sub, self.db[sub][i], rest)] or [False]

    def cumple(self, model, r, leaf):
        f, op, x = leaf
        f0 = f
        vals = self.paths(model, r, f)
        x = str(x) if f.split('.')[-1] == 'date' and isinstance(x, str) else x

        def ok(v):
            if isinstance(v, list):
                return (bool(v) == (op == '!=')) if x is False else any(ok(i) for i in v)
            if op == '=':
                return v == x or (x is False and not v)
            if op == '!=':
                return bool(v) if x is False else v != x
            if op == 'in':
                return v in x
            if op == '=like' or op == '=ilike' or op == 'ilike':
                pat = re.escape(str(x)).replace('%', '.*').replace(r'\.*', '.*')
                pat = pat if op != 'ilike' else f'.*{pat}.*'
                return bool(v) and re.fullmatch(pat, str(v), re.S | (re.I if 'i' in op[1:] or op == 'ilike' else 0)) is not None
            v, y = (str(v), str(x)) if isinstance(x, str) else (v, x)
            return {'>': v > y, '<': v < y, '>=': v >= y, '<=': v <= y}[op]
        assert f0
        return any(ok(v) for v in vals)

    def buscar(self, model, domain):
        def ev(toks, r):
            t = toks.pop(0)
            if t == '|':
                a, b = ev(toks, r), ev(toks, r)
                return a or b
            if t == '&':
                a, b = ev(toks, r), ev(toks, r)
                return a and b
            return self.cumple(model, r, t)
        out = []
        for r in self.db.get(model, {}).values():
            toks, good = list(domain), True
            while toks:
                good = ev(toks, r) and good
            if good:
                out.append(r)
        return sorted(out, key=lambda r: r['id'])

    def leer(self, model, r, fields):
        out = {'id': r['id']}
        for f in fields:
            v = self.val(model, r, f)
            if f in M2O:
                rec = self.db.get(M2O[f], {}).get(v, {})
                v = [v, f"{rec.get('code', '')} {rec.get('name', '')}".strip()] if v else False
            out[f] = v
        return json.loads(json.dumps(out))

    # ── escritura ──
    def linea(self, mid, vals):
        v = {'debit': 0.0, 'credit': 0.0, 'quantity': 1, 'price_unit': 0.0, 'product_id': False, 'partner_id': self.db['account.move'][mid].get('partner_id'),
             'name': '', 'display_type': 'product' if 'price_unit' in vals and 'debit' not in vals else 'entry', **vals, 'move_id': mid}
        v['sale_line_ids'] = self.cmd([], vals.get('sale_line_ids', []))
        if v['display_type'] == 'product':
            amt = round(v['quantity'] * v['price_unit'], 2)
            v.setdefault('account_id', self.cta('401.01.001'))
            v['debit' if self.db['account.move'][mid]['move_type'] == 'out_refund' else 'credit'] = amt
        return self.add('account.move.line', **v)

    @staticmethod
    def cmd(cur, cmds):
        for c in cmds or []:
            cur = [*cur, c[1]] if c[0] == 4 else list(c[2]) if c[0] == 6 else cur
        return cur

    def cta(self, code):
        return next(a['id'] for a in self.db['account.account'].values() if a['code'] == code)

    def cuadrar(self, mid, iva=None):
        """Líneas de IVA y por cobrar de una factura o NC a partir de sus productos."""
        mv, L = self.db['account.move'][mid], self.db['account.move.line']
        nc = mv['move_type'] == 'out_refund'
        base = sum(x['debit'] + x['credit'] for x in L.values() if x['move_id'] == mid and x['display_type'] == 'product')
        iva = round(base * 0.16, 2) if iva is None else iva
        for tipo, code, amt, debe in (('tax', '209.01.001', iva, nc), ('payment_term', '105.01.001', round(base + iva, 2), not nc)):
            ln = next((x for x in L.values() if x['move_id'] == mid and x['display_type'] == tipo), None)
            if not ln:
                ln = L[self.linea(mid, {'display_type': tipo, 'account_id': self.cta(code), 'debit': 0.0})]
                if tipo == 'payment_term':
                    ln['account_type'] = 'asset_receivable'
                else:
                    ln['tax_line_id'] = 14
            ln['debit'], ln['credit'] = (amt, 0.0) if debe else (0.0, amt)

    def conciliar(self, ids, solo_cuenta=None):
        L = self.db['account.move.line']
        while True:
            deb = [i for i in ids if self.val('account.move.line', L[i], 'amount_residual') > 0.004]
            cre = [i for i in ids if self.val('account.move.line', L[i], 'amount_residual') < -0.004]
            if not deb or not cre:
                return
            assert L[deb[0]]['account_id'] == L[cre[0]]['account_id'], "conciliación entre cuentas distintas"
            amt = min(self.val('account.move.line', L[deb[0]], 'amount_residual'), -self.val('account.move.line', L[cre[0]], 'amount_residual'))
            self.add('account.partial.reconcile', debit_move_id=deb[0], credit_move_id=cre[0], amount=round(amt, 2))

    def publicar(self, mid, ctx):
        mv, L = self.db['account.move'][mid], self.db['account.move.line']
        assert mv['state'] == 'draft', 'solo se publica un borrador'
        if mv['move_type'] != 'entry':
            assert mv.get('l10n_mx_edi_cfdi_uuid'), 'sin UUID'
            dup = [m for m in self.db['account.move'].values() if m['id'] != mid and m['journal_id'] == mv['journal_id'] and m['name'] == mv['name'] and m['state'] == 'posted' and m['name'] != '/']
            assert not dup, 'nombre repetido en el diario'
            nc = mv['move_type'] == 'out_refund'
            fp_b = bool(mv.get('fiscal_position_id'))
            if not (ctx or {}).get('move_reverse_cancel'):   # costo del día (o de la factura, si es NC)
                for x in [x for x in L.values() if x['move_id'] == mid and x['display_type'] == 'product' and x['product_id']]:
                    c = self.db['product.product'][x['product_id']].get('costo_hoy', 0)
                    if nc and mv.get('reversed_entry_id'):
                        c = next((o['credit'] for o in L.values() if o['move_id'] == mv['reversed_entry_id'] and o['display_type'] == 'cogs'
                                  and o['product_id'] == x['product_id'] and o['credit']), 0)
                    if c:
                        a205 = self.cta('107.06.001' if fp_b else '205.06.003')
                        for acc, d in ((a205, nc), (self.cta('501.01.001'), not nc)):
                            self.linea(mid, {'display_type': 'cogs', 'account_id': acc, 'product_id': x['product_id'], 'debit': c if d else 0.0, 'credit': 0.0 if d else c})
        mv['state'] = 'posted'
        if mv['name'] in ('/', False, None):
            self.seq += 1
            mv['name'] = f"AUTO/{self.seq}"
        if mv.get('reversed_entry_id') and mv['move_type'] == 'out_refund':
            self.conciliar([x['id'] for x in L.values() if x['move_id'] in (mid, mv['reversed_entry_id']) and x.get('account_type') == 'asset_receivable'])

    def execute_kw(self, _db, _uid, _pwd, model, method, args, kw=None):
        kw = kw or {}
        args = json.loads(json.dumps(args))
        for h in self.hooks:
            h(model, method, args)
        if method in ('search_read', 'search', 'search_count'):
            rs = self.buscar(model, args[0])
            if kw.get('limit'):
                rs = rs[:kw['limit']]
            return len(rs) if method == 'search_count' else [r['id'] for r in rs] if method == 'search' else [self.leer(model, r, kw['fields']) for r in rs]
        if method == 'read':
            ids = args[0] if isinstance(args[0], list) else [args[0]]
            return [self.leer(model, self.db[model][i], kw['fields']) for i in ids]
        if method == 'fields_get':
            return {'l10n_mx_edi_usage': {'selection': [['S01', ''], ['G02', ''], ['G03', '']]}}
        self.escrituras += 1
        if self.falla and self.falla(model, method, args):
            raise xmlrpc.client.Fault(1, 'falla simulada')
        if method == 'create':
            v = dict(args[0])
            if model != 'account.move':
                return self.add(model, **v)
            inv, lin = v.pop('invoice_line_ids', []), v.pop('line_ids', [])
            mid = self.add(model, **{'state': 'draft', 'name': '/', 'move_type': 'entry', 'ref': False, **v})
            for c in inv + lin:
                self.linea(mid, c[2])
            if v.get('move_type') != 'entry':
                self.cuadrar(mid)
            return mid
        if method == 'write':
            for i in args[0]:
                r, v = self.db[model][i], dict(args[1])
                if 'tax_totals' in v:
                    self.cuadrar(i, v.pop('tax_totals')['subtotals'][0]['tax_groups'][0]['tax_amount_currency'])
                for c in v.pop('line_ids', []):
                    if c[0] == 0:
                        self.linea(i, c[2])
                    elif c[0] == 1:
                        self.db['account.move.line'][c[1]].update(c[2])
                    elif c[0] == 2:
                        del self.db['account.move.line'][c[1]]
                if model == 'account.move' and 'journal_id' in v and v['journal_id'] != r['journal_id']:
                    r['fiscal_position_id'] = False   # Odoo la borra al cambiar de diario
                if 'sale_line_ids' in v:
                    v['sale_line_ids'] = self.cmd(r.get('sale_line_ids') or [], v['sale_line_ids'])
                r.update(v)
            return True
        if method == 'unlink':
            for i in args[0]:
                del self.db[model][i]
            return True
        if method == 'message_post':
            return self.add('mail.message', model=model, res_id=args[0][0], body='<p>' + kw['body'].replace('"', '&quot;') + '</p>')
        if method in ('button_draft', 'button_cancel'):
            for i in args[0]:
                L = self.db['account.move.line']
                mias = {x['id'] for x in L.values() if x['move_id'] == i}
                P = self.db.setdefault('account.partial.reconcile', {})
                for p in [p for p in P.values() if {p['debit_move_id'], p['credit_move_id']} & mias]:
                    del P[p['id']]
                for x in [x for x in L.values() if x['id'] in mias and x.get('display_type') == 'cogs']:
                    del L[x['id']]
                self.db['account.move'][i]['state'] = 'draft' if method == 'button_draft' else 'cancel'
            return True
        if method == 'action_post':
            for i in args[0]:
                self.publicar(i, kw.get('context'))
            return True
        if method == 'reconcile':
            self.conciliar(args[0])
            raise xmlrpc.client.Fault(1, 'cannot marshal None unless allow_none is enabled')
        raise AssertionError(f'método sin simular: {model}.{method}')

    def authenticate(self, *a):
        return 7


# ── MySQL en memoria (SQLite) ──
class Cur:
    def __init__(self, con, dic):
        self.c, self.dic = con.cursor(), dic

    def execute(self, sql, params=None):
        sql = sql.replace('%%', '%') if params is not None else sql
        sql = re.sub(r"ON DUPLICATE KEY UPDATE", "ON CONFLICT(marketplace, mkp_order_id) DO UPDATE SET", sql)
        sql = re.sub(r"VALUES\((\w+)\)", r"excluded.\1", sql) if 'ON CONFLICT' in sql else sql
        sql = re.sub(r"(UTC_TIMESTAMP|NOW)\(\) - INTERVAL (\d+) DAY", r"datetime('now', '-\2 days')", sql)
        sql = re.sub(r"(UTC_TIMESTAMP|NOW)\(\)", "datetime('now')", sql)
        sql = re.sub(r"DATE_FORMAT\((\w+), '%Y-%m'\)", r"substr(\1, 1, 7)", sql)
        sql = re.sub(r"\bLEFT\((\w+), (\d+)\)", r"substr(\1, 1, \2)", sql).replace(' IF(', ' IIF(')
        self.c.execute(sql.replace('%s', '?'), [str(p) if type(p).__name__ in ('date', 'datetime') else p for p in (params or ())])
        return self.c.rowcount

    def _row(self, r):
        if not self.dic or r is None:
            return r
        d = dict(zip([x[0] for x in self.c.description], r))
        if d.get('fecha_timbrado'):
            d['fecha_timbrado'] = datetime.fromisoformat(d['fecha_timbrado'])
        return d

    def fetchall(self):
        return [self._row(r) for r in self.c.fetchall()]

    def fetchone(self):
        return self._row(self.c.fetchone())

    def close(self):
        pass


class MySQL:
    def __init__(self):
        self.con = sqlite3.connect(':memory:', isolation_level=None)
        for s in ('finance', 'somos_reyes'):
            self.con.execute(f"ATTACH ':memory:' AS {s}")
        self.con.create_function('CONCAT', -1, lambda *a: ''.join(str(x) for x in a))
        x = self.con.execute
        x("""CREATE TABLE finance.mkp_billing_prod (id INTEGER PRIMARY KEY, marketplace, mkp_order_id, odoo_so_name, cfdi_uuid, status, error_log,
             created_at DEFAULT CURRENT_TIMESTAMP, processed_at, UNIQUE(marketplace, mkp_order_id))""")
        x("""CREATE TABLE finance.mkp_payments_prod (id INTEGER PRIMARY KEY, marketplace, mkp_order_id, payment_id, amount, status, error_log, created_at, processed_at)""")
        x("""CREATE TABLE finance.mkp_credit_notes_prod (id INTEGER PRIMARY KEY, marketplace, mkp_order_id, cfdi_uuid, related_invoice_uuid, serie, folio, subtotal,
             tax_amount, total_amount, fecha_timbrado, xml_data, nc_scope, status DEFAULT 'PENDING', rfc_receptor DEFAULT 'XAXX010101000', error_log, retry_count_loader DEFAULT 0,
             odoo_refund_id, odoo_refund_name, odoo_invoice_id, odoo_so_name, operation_class, invoice_payment_state, processed_at)""")
        x("CREATE TABLE finance.mkp_credit_notes_scan (marketplace, mkp_order_id)")
        x("CREATE TABLE somos_reyes.tokens (seller_id, token)")
        x("CREATE TABLE somos_reyes.ml_financial_transactions_master (order_id, transaction_type)")
        x("CREATE TABLE somos_reyes.ml_order_payments (order_id, refunded_amt)")
        x("INSERT INTO somos_reyes.tokens VALUES ('25523702', 'x'), ('160190870', 'x')")

    def cursor(self, cls=None):
        return Cur(self.con, cls is not None)

    def commit(self):
        pass

    def close(self):
        pass

    def q(self, sql, *p):
        return self.con.execute(sql, p).fetchall()


def cfdi(uuid, serie, folio, fecha, conceptos, rfc='XAXX010101000', tipo='I', rel=None, iva=None):
    sub = sum(q * u for q, u, _ in conceptos)
    iva = round(sub * 0.16, 2) if iva is None else iva
    rels = f'<cfdi:CfdiRelacionados TipoRelacion="{rel[0]}"><cfdi:CfdiRelacionado UUID="{rel[1]}"/></cfdi:CfdiRelacionados>' if rel else ''
    cs = ''.join(f'<cfdi:Concepto Cantidad="{q}" ValorUnitario="{u}" Importe="{round(q * u, 2)}" Descripcion="{d}"><cfdi:Impuestos><cfdi:Traslados>'
                 f'<cfdi:Traslado Importe="{round(q * u * 0.16, 2)}"/></cfdi:Traslados></cfdi:Impuestos></cfdi:Concepto>' for q, u, d in conceptos)
    return (f'<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" xmlns:tfd="http://www.sat.gob.mx/TimbreFiscalDigital" TipoDeComprobante="{tipo}" Serie="{serie}" '
            f'Folio="{folio}" Fecha="{fecha}T10:00:00" Total="{round(sub + iva, 2)}" FormaPago="03" MetodoPago="PUE" Sello="SELLO{uuid[:8]}">{rels}<cfdi:Emisor Rfc="SRE"/>'
            f'<cfdi:Receptor Rfc="{rfc}" Nombre="CLIENTE" DomicilioFiscalReceptor="01000" RegimenFiscalReceptor="601" UsoCFDI="S01"/><cfdi:Conceptos>{cs}</cfdi:Conceptos>'
            f'<cfdi:Impuestos TotalImpuestosTrasladados="{iva}"/><cfdi:Complemento><tfd:TimbreFiscalDigital UUID="{uuid}"/></cfdi:Complemento></cfdi:Comprobante>').encode()


class Mundo:
    """Una tienda con su Odoo, su MySQL, su MeLi y su SAT."""

    def __init__(self, seller='25523702', lock='2026-05-31'):
        self.seller, self.of = seller, seller != '25523702'
        self.o, self.my, self.meli, self.sat, self.consultas, self.n = Odoo(), MySQL(), {}, {}, [], 0
        o = self.o
        self.mkp = 'MERCADO_LIBRE_OFICIALES' if self.of else 'MERCADO_LIBRE'
        self.cxc = '105.01.005' if self.of else '105.01.004'
        for c in ('105.01.001', '105.01.004', '105.01.005', '205.06.003', '107.06.001', '102.03.001', '102.03.007', '102.02.009', '209.01.001'):
            o.add('account.account', code=c, name=c, reconcile=True)
        for c in ('401.01.001', '401.01.006', '402.01.001', '402.01.002', '402.01.003', '501.01.001', '704.23.001', '401.01.002'):
            o.add('account.account', code=c, name=c, reconcile=False)
        emp = o.add('res.company', name='SR', fiscalyear_lock_date=lock, tax_lock_date=False, sale_lock_date=False, hard_lock_date=False)
        self.j = {c: o.add('account.journal', code=c, name=c, type='sale', company_id=emp) for c in
                  ('INV', 'DEV', 'BON', 'MELI', 'MLNC', 'MLOF', 'MLONC', 'MLREM', 'MLORM')}
        self.j.update({c: o.add('account.journal', code=c, name=c, type='general', company_id=emp) for c in ('MISC', 'MP', 'MPO')})
        self.team = o.add('crm.team', name='Team_MercadoLibreOficiales' if self.of else 'Team_MercadoLibre')
        o.add('res.partner', id=PG, name='PUBLICO')
        o.add('account.tax', id=14, name='IVA 16', amount=16, type_tax_use='sale', tax_exigibility='on_payment', cash_basis_transition_account_id=o.cta('209.01.001'))
        self.prod = o.add('product.product', default_code='SKU1', name='Silla', costo_hoy=99.0)
        self.prod2 = o.add('product.product', default_code='SKU2', name='Mesa', costo_hoy=88.0)
        self.bon = o.add('product.product', default_code='BON_SRV', name='Bonificacion')
        self.envio = o.add('product.product', default_code='C-ENVIO', name='Envio')
        o.add('l10n_mx_edi.payment.method', code='03')
        o.add('res.country', code='MX')
        self.fp = o.add('account.fiscal.position', name='ML NC Devolución (tipo B)')
        o.add('account.fiscal.position.account', position_id=self.fp, account_src_id=o.cta('205.06.003'), account_dest_id=o.cta('107.06.001'))
        self.cli = o.add('stock.location', usage='customer')

    def uuid(self):
        self.n += 1
        return f"{self.n:08X}-0000-4000-8000-{int(self.seller) % 10 ** 12:012d}"

    def venta(self, lineas=None, fecha='2026-12-10', diario=None, nombre=None, folio=None, estado='posted', salida=60.0, cobrada=True, envio_cfdi=0, entregada=True, liga=True,
              memo=None, estado_so='sale'):
        """SO + factura de MeLi publicada, con su salida y su cobro conciliados."""
        o, u = self.o, self.uuid()
        self.n += 1
        lineas = lineas or [(self.prod, 1, 100.0)]
        so = o.add('sale.order', name=f"SO10{self.n:06d}", state=estado_so, channel_order_reference=f"20000{int(self.of)}{self.n:010d}", team_id=self.team, partner_id=PG,
                   effective_date='2026-12-11 10:00:00' if entregada else False)
        s = o.db['sale.order'][so]
        sols = [o.add('sale.order.line', order_id=so, product_id=p, product_uom_qty=q, price_unit=x) for p, q, x in lineas]
        serie = 'MELIOF' if self.of else 'MELI'
        folio = folio or str(5000 + self.n)
        cab = {'move_type': 'out_invoice', 'journal_id': self.j[diario or ('MLOF' if self.of else 'MELI')], 'name': nombre or f"{serie}-{folio}", 'partner_id': PG, 'team_id': self.team,
               'invoice_origin': s['name'], 'invoice_date': fecha, 'date': fecha, 'l10n_mx_edi_cfdi_uuid': u, 'l10n_mx_edi_cfdi_state': False, 'fiscal_position_id': False,
               'payment_reference': nombre or f"{serie}-{folio}"}
        lin = [(0, 0, {'product_id': p, 'name': o.db['product.product'][p]['name'], 'quantity': q, 'price_unit': x, 'tax_ids': [(6, 0, [14])],
                       'account_id': o.cta('401.01.001'), 'sale_line_ids': [(4, sl)] if liga else []}) for (p, q, x), sl in zip(lineas, sols)]
        if envio_cfdi:   # C-ENVIO que el 02 agrega del CFDI: sin ligar a la SO
            lin.append((0, 0, {'product_id': self.envio, 'name': 'Envio', 'quantity': 1, 'price_unit': envio_cfdi, 'account_id': o.cta('401.01.002')}))
        x = lambda m, *a, **k: o.execute_kw(0, 0, 0, 'account.move', m, list(a), k)
        inv = x('create', {**cab, 'invoice_line_ids': lin})
        rl = next(i for i in o.db['account.move.line'].values() if i['move_id'] == inv and i['display_type'] == 'payment_term')
        rl['account_id'] = o.cta(self.cxc)
        xml = cfdi(u, serie, folio, fecha, [(q, p, 'x') for _, q, p in lineas] + ([(1, envio_cfdi, 'envio')] if envio_cfdi else []))
        o.add('ir.attachment', res_model='account.move', res_id=inv, name=f"{u}.xml", datas=base64.b64encode(xml).decode())
        out_line = None
        if salida:
            a205, a501 = o.cta('205.06.003'), o.cta('501.01.001')
            for acc, d, c in ((a205, 0.0, salida), (a501, salida, 0.0)):
                o.linea(inv, {'display_type': 'cogs', 'account_id': acc, 'product_id': lineas[0][0], 'debit': d, 'credit': c, 'price_unit': salida if c else -salida})
            pick = o.add('stock.picking', name=f"WH/OUT/{self.n}", sale_id=so, state='done', location_dest_id=self.cli, location_id=False)
            sm = o.add('stock.move', picking_id=pick, product_id=lineas[0][0], state='done')
            val = o.add('account.move', move_type='entry', state='posted', name=f"STJ/{self.n}", journal_id=self.j['MISC'], date=fecha, stock_move_id=sm, ref=False)
            out_line = o.linea(val, {'account_id': a205, 'debit': salida, 'credit': 0.0, 'product_id': lineas[0][0], 'name': 'salida'})
        x('action_post', [inv], context={'move_reverse_cancel': True})
        total = o.val('account.move', o.db['account.move'][inv], 'amount_total')
        pay_line = None
        if cobrada:
            pay = o.add('account.payment', memo=memo or nombre or f"{serie}-{folio}", state='paid')
            pm = o.add('account.move', move_type='entry', state='posted', name=f"PMP/{self.n}", journal_id=self.j['MP'], date=fecha, ref=False)
            pay_line = o.linea(pm, {'account_id': o.cta(self.cxc), 'debit': 0.0, 'credit': total, 'payment_id': pay})
            o.conciliar([rl['id'], pay_line])
        if out_line:
            o.conciliar([out_line] + [i['id'] for i in o.db['account.move.line'].values() if i['move_id'] == inv and i['display_type'] == 'cogs' and i['credit']])
        self.my.q("INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, odoo_so_name, cfdi_uuid, status) VALUES (?,?,?,?, 'ODOO_INVOICED')",
                  self.mkp, s['channel_order_reference'], s['name'], u)
        self.my.q("INSERT INTO finance.mkp_credit_notes_scan VALUES (?,?)", self.mkp, s['channel_order_reference'])
        self.meli[s['channel_order_reference']], self.sat[u] = xml, 'Vigente'
        if estado == 'draft':
            x('button_draft', [inv])
        return {'inv': inv, 'so': so, 'orden': s['channel_order_reference'], 'uuid': u, 'sols': sols, 'total': total, 'pay_line': pay_line, 'out_line': out_line, 'so_name': s['name'],
                'folio': folio}

    def nc(self, v, conceptos, fecha='2026-12-15', rel=None, reembolso=True):
        u, self.n = self.uuid(), self.n + 1
        serie = 'MELIOFNC' if self.of else 'MELINC'
        xml = cfdi(u, serie, self.n, fecha, conceptos, tipo='E')
        sub = sum(q * p for q, p, _ in conceptos)
        self.my.q("""INSERT INTO finance.mkp_credit_notes_prod (marketplace, mkp_order_id, cfdi_uuid, related_invoice_uuid, serie, folio, subtotal, tax_amount, total_amount,
                     fecha_timbrado, xml_data) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", self.mkp, v['orden'], u, rel or v['uuid'], serie, str(self.n), sub, round(sub * .16, 2), round(sub * 1.16, 2),
                  f"{fecha} 10:00:00", base64.b64encode(xml).decode())
        if reembolso:
            self.my.q("INSERT INTO somos_reyes.ml_financial_transactions_master VALUES (?, 'REFUND')", v['orden'])
        return u

    def sustituir_en_meli(self, v, fecha, sat='Cancelado', conceptos=None):
        u = self.uuid()
        serie = 'MELIOF' if self.of else 'MELI'
        self.meli[v['orden']] = cfdi(u, serie, 90000 + self.n, fecha, conceptos or [(1, 100.0, 'x')], rfc='AAA010101AAA', rel=('04', v['uuid']))
        self.sat[v['uuid']], self.sat[u] = sat, 'Vigente'
        return u

    def mv(self, i):
        return self.o.leer('account.move', self.o.db['account.move'][i], ['name', 'state', 'journal_id', 'date', 'payment_state', 'amount_total', 'amount_tax', 'amount_residual', 'fiscal_position_id'])

    def lineas(self, i, tipo='product'):
        return [x for x in self.o.db['account.move.line'].values() if x['move_id'] == i and x['display_type'] == tipo]

    def facturado(self, v):
        return [self.o.val('sale.order.line', self.o.db['sale.order.line'][s], 'qty_invoiced') for s in v['sols']]

    # ── módulos ──
    def cargar(self, archivo, **env):
        import MySQLdb
        import MySQLdb.cursors
        import requests
        base = {'ML_SELLER_ID': self.seller, 'RUN_MODE': 'pending', 'ODOO_TARGET': 'prod', 'LOCAL_ODOO': 'prod', 'ODOO_URL': 'https://sim', 'ODOO_DB': 'sim', 'odoo_urlV18': 'https://sim',
                'odoo_dbV18': 'sim', 'ODOO_USER': 'u', 'ODOO_PASSWORD': 'p', 'DB_HOST': 'sim', 'DB_USER': 'sim', 'DB_PASSWORD': 'sim', 'DB_NAME': 'sim', 'DOTENV_PATHS': 'no-existe',
                'RECONSULTA': 'true', 'MAX_NC_PER_RUN': '100', 'PREFLIGHT_CSV': 'false', 'CORRIDAS_HECHAS_HASTA': dia(1), 'LIGAR_SO': 'true'}
        for k in ('MODO', 'DRY_RUN', 'CONFIRMAR_PROD', 'FECHAS_F1', 'MAX_CASOS', 'EDADES', 'DOCUMENTOS', 'CONFIRMAR_RECUPERAR', 'PART', 'MOVE_IDS', 'LIGAR_SO', 'MAX_NC', 'NC_TABLE',
                  'DATE_FROM', 'DATE_TO', 'BATCH_LIMIT', 'SERIES', 'JOURNAL_CODE_DEV', 'JOURNAL_CODE_BON', 'MAX_PENDIENTES', 'MAX_FALLAS'):
            os.environ.pop(k, None)
        os.environ.update({**base, **{k: str(x) for k, x in env.items()}})
        xmlrpc.client.ServerProxy = lambda *a, **k: self.o
        MySQLdb.connect = lambda **k: self.my

        def get(url, **k):
            orden = url.split('/order/')[1].split('/')[0]
            if (k.get('params') or {}).get('transaction_type'):
                self.consultas.append(orden)
            doc = self.meli.get(orden)
            r = requests.Response()
            r.status_code = doc if isinstance(doc, int) else 200 if doc else 404
            r._content = b'' if isinstance(doc, int) or not doc else doc
            return r

        def post(url, data=None, **k):
            u = re.search(rb'&id=([0-9A-Fa-f-]+)', data).group(1).decode().upper()
            est = self.sat.get(u, 'No Encontrado')
            if est == 'CAIDO':
                raise requests.ConnectionError('SAT caído')
            r = requests.Response()
            r.status_code, r._content = 200, f'<a:Estado>{est}</a:Estado>'.encode()
            return r
        requests.get, requests.post = get, post
        import time
        time.sleep = lambda s: None
        # ml_stores.py por ruta corta: con '..' la de un worktree de Windows pasa de 260 caracteres y no se encuentra
        for p in (os.path.abspath(os.path.join(_HERE, *['..'] * 4, 'processes', 'wonderbrands', 'financial', 'billing_processes', 'mercadolibre')), _HERE):
            if p not in sys.path:
                sys.path.insert(0, p)
        spec = importlib.util.spec_from_file_location('sim_' + re.sub(r'\W', '_', archivo), os.path.join(_HERE, archivo))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        tmp = tempfile.mkdtemp(prefix='sim_nc_')
        if hasattr(m, 'OUT_DIR'):
            m.OUT_DIR = tmp
            if hasattr(m, 'STOP_FILE'):
                m.STOP_FILE = os.path.join(tmp, 'DETENER')
        m._HERE = tmp
        return m

    def correr06(self, **env):
        self.cargar('06_loader_ml_credit_notes.py', **env).main()

    def sust(self, dry=False, **env):
        m = self.cargar('sustituciones_relacion04.py', **{'MODO': 'detectar', 'DRY_RUN': str(dry).lower(), 'CONFIRMAR_PROD': 'SUSTITUIR', **env})
        self.consultas.clear()
        m.main()

    def traslado(self, dry=False, **env):
        m = self.cargar('traslado_diarios_terceros.py', **{'DRY_RUN': str(dry).lower(), 'CONFIRMAR_PROD': 'TRASLADAR', 'DATE_FROM': '2026-10-01', 'DATE_TO': '2026-12-31', **env})
        return m.recuperar_dirigido() if m.MODO == 'recuperar' else m.main()

    def nc_status(self, u):
        return self.my.q("SELECT status, error_log, odoo_refund_id FROM finance.mkp_credit_notes_prod WHERE cfdi_uuid = ?", u)[0]

    def control(self, orden):
        r = self.my.q("SELECT status, error_log FROM finance.mkp_billing_prod WHERE marketplace = ? AND mkp_order_id = ?", self.mkp.replace('MERCADO_LIBRE', 'MERCADO_LIBRE_SUST', 1), orden)
        return r[0] if r else None

    def avance(self, edad):
        r = self.my.q("SELECT error_log FROM finance.mkp_billing_prod WHERE marketplace = ? AND mkp_order_id = ?",
                      self.mkp.replace('MERCADO_LIBRE', 'MERCADO_LIBRE_REVSUST', 1), f"EDAD:{edad}")
        return json.loads(r[0][0]) if r else None


def dia(n):
    return str(HOY - timedelta(days=n))


TIENDAS = ('25523702', '160190870')


# ══ CASOS ══
def caso_nc_ligada_a_la_so_en_las_dos_tiendas():
    for t in TIENDAS:
        m = Mundo(t)
        b, a, c = m.venta(), m.venta(entregada=False), m.venta([(m.prod, 2, 100.0), (m.prod2, 1, 50.0)])
        ub, ua, uc = m.nc(b, [(1, 100.0, 'silla')]), m.nc(a, [(1, 100.0, 'silla')]), m.nc(c, [(1, 10.0, 'silla')])
        m.correr06()
        for u in (ub, ua, uc):
            assert m.nc_status(u)[:2] == ('ODOO_CREDITED', None), (t, m.nc_status(u))
        assert m.facturado(b) == [0] and m.facturado(a) == [0]
        assert m.facturado(c) == [1, 1], m.facturado(c)          # bonificación: 1 unidad de una línea, no de las dos
        nc_b = m.nc_status(ub)[2]
        assert sum(x['debit'] for x in m.lineas(nc_b, 'cogs')) == 60.0   # el costo es el de la factura, no el del día
        assert m.mv(b['inv'])['state'] == 'posted'
        # Repetir la corrida no crea ni liga nada de nuevo
        antes = (len(m.o.db['account.move']), json.dumps(m.o.db['account.move.line'], sort_keys=True, default=str))
        m.correr06()
        assert antes == (len(m.o.db['account.move']), json.dumps(m.o.db['account.move.line'], sort_keys=True, default=str))


def caso_nc_con_envio_del_cfdi():
    m = Mundo()
    v, w = m.venta(envio_cfdi=30.0), m.venta(envio_cfdi=30.0)
    u, solo = m.nc(v, [(1, 100.0, 'silla'), (1, 30.0, 'envio')]), m.nc(w, [(1, 30.0, 'envio')])
    m.correr06()
    assert m.nc_status(u)[0] == 'ODOO_CREDITED' and m.facturado(v) == [0], m.facturado(v)   # no baja a -1 por el envío
    assert m.nc_status(solo)[0] == 'ODOO_CREDITED' and any(x['sale_line_ids'] for x in m.lineas(m.nc_status(solo)[2]))


def caso_liga_que_falla_no_pierde_la_nc_y_se_reintenta():
    m = Mundo()
    v = m.venta()
    u = m.nc(v, [(1, 100.0, 'silla')])
    m.o.falla = lambda mod, met, a: mod == 'account.move.line' and met == 'write' and 'sale_line_ids' in a[1]
    m.correr06()
    st = m.nc_status(u)
    # el mismo 06 reintenta al final de la corrida; como sigue fallando, queda anotada para la siguiente
    assert st[0] == 'ODOO_CREDITED' and st[1].startswith('SIN_LIGA_SO'), st
    n = len(m.o.db['account.move'])
    m.o.falla = None
    m.correr06()
    assert m.nc_status(u)[1] is None and m.facturado(v) == [0] and len(m.o.db['account.move']) == n


def caso_refactura_y_apagador():
    m = Mundo()
    v = m.venta(liga=False)
    m.lineas(v['inv'])[0]['account_id'] = m.o.cta('401.01.006')
    u = m.nc(v, [(1, 100.0, 'silla')], reembolso=False)
    m.correr06()
    st = m.nc_status(u)
    assert st[0] == 'ODOO_CREDITED_CHECK' and 'no está ligada a la SO' in st[1], st
    w = m.venta()
    u = m.nc(w, [(1, 100.0, 'silla')])
    m.correr06(LIGAR_SO='false')
    assert m.nc_status(u)[:2] == ('ODOO_CREDITED', None) and m.facturado(w) == [1]


def caso_06_no_cancela_la_f1_sin_el_sat():
    for t in TIENDAS:
        for sat, esperado in (('Vigente', 'F1_VIGENTE_SAT'), ('No Encontrado', 'SAT_SIN_RESPUESTA'), ('CAIDO', 'SAT_SIN_RESPUESTA')):
            m = Mundo(t)
            v = m.venta(fecha='2026-12-10')
            f2 = m.sustituir_en_meli(v, '2026-12-12', sat=sat)
            u = m.nc(v, [(1, 100.0, 'silla')], rel=f2)
            m.correr06()
            assert m.nc_status(u)[0] == esperado, (t, sat, m.nc_status(u))
            assert m.mv(v['inv'])['state'] == 'posted' and m.mv(v['inv'])['payment_state'] == 'paid'
            m.sat[v['uuid']] = 'Cancelado'   # MeLi la cancela después: la siguiente corrida la toma sola
            m.correr06()
            assert m.nc_status(u)[0] == 'ODOO_CREDITED', m.nc_status(u)
            assert m.mv(v['inv'])['state'] == 'cancel' and m.facturado(v) == [0]


def caso_sustitucion_a_medias_del_06_se_termina():
    m = Mundo()
    v = m.venta()
    f2 = m.sustituir_en_meli(v, '2026-12-12')
    u = m.nc(v, [(1, 100.0, 'silla')], rel=f2)
    m.o.falla = lambda mod, met, a: mod == 'account.move' and met == 'action_post'
    m.correr06()
    assert m.mv(v['inv'])['state'] == 'cancel' and m.control(v['orden'])[0] == 'ERROR'
    m.o.falla = None
    m.sust()
    assert m.control(v['orden'])[0] == 'SUSTITUIDA', m.control(v['orden'])
    nueva = next(x for x in m.o.db['account.move'].values() if x.get('l10n_mx_edi_cfdi_uuid') == f2)
    assert nueva['state'] == 'posted' and m.mv(nueva['id'])['payment_state'] == 'paid'
    m.my.q("UPDATE finance.mkp_credit_notes_prod SET status = 'WAIT_INVOICE_IN_ODOO'")
    m.correr06()
    assert m.nc_status(u)[0] == 'ODOO_CREDITED'


def caso_sustituciones_recupera_dias_perdidos():
    for t in TIENDAS:
        m = Mundo(t)
        ventas = {d: m.venta(fecha=dia(d)) for d in (3, 4, 5, 6)}
        m.sust(EDADES='3')
        assert m.consultas == [ventas[3]['orden']] and m.avance(3) == {'hasta': dia(3), 'ultimo_id': 0}   # sin avance guardado: desde la última corrida buena
        # El flujo no corrió tres días: se sigue desde donde se quedó
        m.my.q("UPDATE finance.mkp_billing_prod SET error_log = ? WHERE mkp_order_id = 'EDAD:3'", json.dumps({'hasta': dia(6), 'ultimo_id': 0}))
        f2 = m.sustituir_en_meli(ventas[5], dia(4))
        m.sust(EDADES='3')
        assert m.consultas == [ventas[d]['orden'] for d in (5, 4, 3)], m.consultas
        assert m.control(ventas[5]['orden'])[0] == 'SUSTITUIDA' and m.mv(ventas[5]['inv'])['state'] == 'cancel', m.control(ventas[5]['orden'])
        assert m.my.q("SELECT cfdi_uuid FROM finance.mkp_billing_prod WHERE marketplace = ? AND mkp_order_id = ?", m.mkp, ventas[5]['orden'])[0][0] == f2
        m.sust(EDADES='3')
        assert m.consultas == []   # misma fecha: nada se vuelve a consultar


def caso_sustituciones_tope_y_cortes():
    m = Mundo()
    ventas = [m.venta(fecha=dia(3)) for _ in range(5)]
    m.sust(EDADES='3', MAX_CASOS=2)
    assert len(m.consultas) == 2 and m.avance(3) == {'hasta': dia(4), 'ultimo_id': ventas[1]['inv']}
    m.sust(EDADES='3', MAX_CASOS=2)
    m.meli[ventas[4]['orden']] = 500   # MeLi no responde: no se da por revisada
    m.sust(EDADES='3', MAX_CASOS=2)
    assert m.avance(3)['hasta'] == dia(3) and m.control(ventas[4]['orden'])[0] == 'MELI_SIN_RESPUESTA'
    m.meli[ventas[4]['orden']] = None
    m.sust(EDADES='3')
    assert m.consultas == [ventas[4]['orden']] and m.control(ventas[4]['orden'])[0] == 'SIN_SUSTITUCION'
    # MeLi caído del todo: se detiene y la siguiente corrida sigue desde ahí
    m = Mundo()
    ventas = [m.venta(fecha=dia(3)) for _ in range(5)]
    for v in ventas[1:]:
        m.meli[v['orden']] = 503
    try:
        m.sust(EDADES='3', MAX_FALLAS=3)
        raise AssertionError('debió detenerse')
    except RuntimeError as e:
        assert 'MeLi no respondió' in str(e)
    assert m.avance(3)['hasta'] == dia(4) and m.avance(3)['ultimo_id'] == ventas[2]['inv']


def caso_sustituciones_retoma_pendientes():
    m = Mundo(lock=dia(5))
    cerrada, vigente = m.venta(fecha=dia(10)), m.venta(fecha=dia(3))
    m.sustituir_en_meli(cerrada, dia(8))
    m.sustituir_en_meli(vigente, dia(2), sat='Vigente')
    m.sust()
    assert m.control(cerrada['orden'])[0] == 'PERIODO_CERRADO' and m.control(vigente['orden'])[0] == 'F1_VIGENTE_SAT'
    m.sust()
    assert m.consultas == []   # nada cambió: ni una consulta a MeLi
    m.sat[vigente['uuid']] = 'Cancelado'
    next(iter(m.o.db['res.company'].values()))['fiscalyear_lock_date'] = dia(40)
    m.sust(dry=True)
    assert len(m.consultas) == 2 and m.control(cerrada['orden'])[0] == 'PERIODO_CERRADO' and m.mv(cerrada['inv'])['state'] == 'posted'
    m.sust()
    assert m.control(cerrada['orden'])[0] == m.control(vigente['orden'])[0] == 'SUSTITUIDA'


def caso_sustituciones_repaso_manual():
    m = Mundo()
    v = [m.venta(fecha=dia(d)) for d in (20, 21, 30)]
    m.sustituir_en_meli(v[1], dia(15))
    m.sust(dry=True, FECHAS_F1=f"{dia(21)}..{dia(20)}")
    assert sorted(m.consultas) == sorted([v[0]['orden'], v[1]['orden']]) and m.avance(3) is None and m.control(v[1]['orden']) is None
    m.sust(FECHAS_F1=f"{dia(21)}..{dia(20)}")
    assert m.control(v[1]['orden'])[0] == 'SUSTITUIDA' and m.avance(3) is None
    m.sust(FECHAS_F1=dia(30), MAX_CASOS=0)
    assert m.consultas == []


def corte_en(metodo, cond=lambda a: True):
    return lambda mod, met, a: met == metodo and cond(a)


def caso_traslado_se_recupera_en_cada_paso():
    cortes = {'nombre': lambda mod, met, a: mod == 'account.move' and met == 'write' and a[1] == {'name': '/'},
              'diario': lambda mod, met, a: mod == 'account.move' and met == 'write' and 'journal_id' in a[1],
              'costo': lambda mod, met, a: mod == 'account.move' and met == 'write' and any(c[0] == 0 for c in a[1].get('line_ids', [])),
              'publicar': corte_en('action_post'), 'conciliar': corte_en('reconcile'), 'borrador': corte_en('button_draft'), 'fin': corte_en('unlink')}
    for t in TIENDAS:
        for nombre, falla in cortes.items():
            m = Mundo(t)
            v = m.venta(diario='INV', nombre='INV/2026/000001', fecha='2026-11-05')
            antes = (m.mv(v['inv']), sum(x['debit'] for x in m.lineas(v['inv'], 'cogs')))
            m.o.falla = falla
            assert m.traslado() == 1, nombre
            m.o.falla = None
            assert m.traslado(dry=True, DATE_FROM='2026-12-01') == 0   # en seco solo lo reporta
            assert m.traslado(DATE_FROM='2026-10-01') == 0, nombre
            fin = m.mv(v['inv'])
            assert fin['state'] == 'posted' and fin['payment_state'] == 'paid' and fin['journal_id'][0] == m.j['MLOF' if m.of else 'MELI'], (t, nombre, fin)
            assert fin['name'] == f"{'MELIOF' if m.of else 'MELI'}-{v['folio']}" and fin['amount_total'] == antes[0]['amount_total']
            assert sum(x['debit'] for x in m.lineas(v['inv'], 'cogs')) == antes[1] == 60.0, (nombre, m.lineas(v['inv'], 'cogs'))
            assert m.o.val('account.move.line', m.o.db['account.move.line'][v['out_line']], 'reconciled'), nombre
            assert not [a for a in m.o.db['ir.attachment'].values() if a['name'].startswith('TRASLADO-RESPALDO')]
            n = m.o.escrituras
            m.traslado()
            assert m.o.escrituras == n, f'{nombre}: repetir la corrida no escribe nada'


def caso_traslado_nc_tipo_b_y_lineas_en_paralelo():
    m = Mundo()
    v = m.venta()
    u = m.nc(v, [(1, 100.0, 'silla')])
    m.correr06()
    nc = m.nc_status(u)[2]
    m.o.db['account.move'][nc].update(journal_id=m.j['DEV'], name='RDEV/2026/1')
    m.o.falla = corte_en('action_post')
    m.traslado()
    m.o.falla = None
    assert m.mv(nc)['state'] == 'draft'
    otra = f"{(nc + 1) % 2}/2"
    m.traslado(PART=otra)
    assert m.mv(nc)['state'] == 'draft'   # cada línea retoma solo lo suyo
    m.traslado(PART=f"{nc % 2}/2")
    assert m.mv(nc)['state'] == 'posted' and m.mv(nc)['fiscal_position_id'][0] == m.fp
    assert {m.o.acc(x)['code'] for x in m.lineas(nc, 'cogs')} == {'107.06.001', '501.01.001'}


def caso_traslado_a_medias_en_periodo_cerrado_espera():
    m = Mundo()
    v = m.venta(diario='INV', nombre='INV/2026/000001', fecha='2026-11-05')
    m.o.falla = corte_en('action_post')
    m.traslado()
    m.o.falla = None
    emp = next(iter(m.o.db['res.company'].values()))
    emp['fiscalyear_lock_date'] = '2026-11-30'
    m.traslado()
    assert m.mv(v['inv'])['state'] == 'draft'
    emp['fiscalyear_lock_date'] = '2026-10-31'
    m.traslado()
    assert m.mv(v['inv'])['state'] == 'posted'


def caso_recuperar_dirigido():
    for t in TIENDAS:
        m = Mundo(t)
        v = m.venta(diario='INV', nombre='INV/2026/223496', fecha='2026-11-05', estado='draft')
        doc = f"{v['so_name']}=INV/2026/223496"
        n = m.o.escrituras
        # Sin CONFIRMAR_RECUPERAR va en seco aunque DRY_RUN sea false
        assert m.traslado(MODO='recuperar', DOCUMENTOS=doc) == 0 and m.o.escrituras == n and m.mv(v['inv'])['state'] == 'draft'
        # Se corta a la mitad y se repite
        m.o.falla = corte_en('action_post')
        assert m.traslado(MODO='recuperar', DOCUMENTOS=doc, CONFIRMAR_RECUPERAR='PUBLICAR') == 1
        m.o.falla = None
        assert m.traslado(MODO='recuperar', DOCUMENTOS=doc, CONFIRMAR_RECUPERAR='PUBLICAR') == 0
        fin = m.mv(v['inv'])
        assert fin['state'] == 'posted' and fin['payment_state'] == 'paid' and fin['date'] == '2026-11-05' and fin['name'].endswith(v['folio']), fin
        assert sum(x['debit'] for x in m.lineas(v['inv'], 'cogs')) == 60.0   # el costo de su salida, no el del día (99)
        assert m.o.val('account.move.line', m.o.db['account.move.line'][v['out_line']], 'reconciled')
        n = m.o.escrituras
        m.traslado(MODO='recuperar', DOCUMENTOS=doc, CONFIRMAR_RECUPERAR='PUBLICAR')
        assert m.o.escrituras == n


def caso_recuperar_dirigido_no_publica_si_algo_no_cuadra():
    def cancelada(m, v): m.sat[v['uuid']] = 'Cancelado'
    def sin_sat(m, v): m.sat[v['uuid']] = 'CAIDO'
    def cerrado(m, v): next(iter(m.o.db['res.company'].values()))['fiscalyear_lock_date'] = '2026-11-30'
    def sin_cobro(m, v): next(iter(m.o.db['account.payment'].values()))['memo'] = 'otra'
    def otra_factura(m, v): m.o.add('account.move', move_type='out_invoice', state='posted', name='INV/9', journal_id=m.j['INV'], invoice_origin=v['so_name'], ref=False, date='2026-12-01')
    def otro_total(m, v): m.o.execute_kw(0, 0, 0, 'account.move', 'write', [[v['inv']], {'tax_totals': {'subtotals': [{'tax_groups': [{'tax_amount_currency': 40.0}]}]}}])
    for romper in (cancelada, sin_sat, cerrado, sin_cobro, otra_factura, otro_total):
        m = Mundo()
        v = m.venta(diario='INV', nombre='INV/2026/223496', fecha='2026-11-05', estado='draft')
        romper(m, v)
        n = m.o.escrituras
        m.traslado(MODO='recuperar', DOCUMENTOS=f"{v['so_name']}=INV/2026/223496", CONFIRMAR_RECUPERAR='PUBLICAR')
        assert m.o.escrituras == n and m.mv(v['inv'])['state'] == 'draft', romper.__name__


def caso_ligar_historicas():
    for t in TIENDAS:
        m = Mundo(t)
        vs = [m.venta(), m.venta(), m.venta(estado_so='cancel')]
        us = [m.nc(v, [(1, 100.0, 'silla')]) for v in vs]
        m.correr06(LIGAR_SO='false')
        n = m.o.escrituras
        c = m.cargar('23_ligar_nc_historicas_so.py', MAX_NC=0).main()
        assert c == {'POR_LIGAR': 3, 'SO por facturar': 2} and m.o.escrituras == n, c
        c = m.cargar('23_ligar_nc_historicas_so.py', MAX_NC=2, DRY_RUN='false', CONFIRMAR_PROD='LIGAR').main()
        assert c['LIGADA'] == 2
        c = m.cargar('23_ligar_nc_historicas_so.py', MAX_NC=0, DRY_RUN='false', CONFIRMAR_PROD='LIGAR').main()
        assert c['LIGADA'] == 1 and all(m.facturado(v) == [0] for v in vs)
        assert m.cargar('23_ligar_nc_historicas_so.py', MAX_NC=0, DRY_RUN='false', CONFIRMAR_PROD='LIGAR').main() == {}
        assert all(m.nc_status(u)[0] == 'ODOO_CREDITED' for u in us)


# ── Hallazgos de la revisión del PR 108 (24-dic) ──
def corte_a_medias(m):
    """Una sustitución del 06 que se corta al publicar: F1 cancelada, F2 en borrador."""
    v = m.venta()
    f2 = m.sustituir_en_meli(v, '2026-12-12')
    u = m.nc(v, [(1, 100.0, 'silla')], rel=f2)
    m.o.falla = corte_en('action_post')
    m.correr06()
    m.o.falla = None
    assert m.mv(v['inv'])['state'] == 'cancel' and m.control(v['orden'])[0] == 'ERROR'
    return v, u


def pendiente(m, v, status):
    m.my.q("INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, status, error_log, processed_at) VALUES (?, ?, ?, 'x', '2026-12-01 00:00:00')",
           m.mkp.replace('MERCADO_LIBRE', 'MERCADO_LIBRE_SUST', 1), v['orden'], status)


def caso_rev_a_medias_no_se_cierra_si_meli_no_entrega_la_f2():
    for t in TIENDAS:
        m = Mundo(t)
        v, _ = corte_a_medias(m)
        bien = m.meli[v['orden']]
        vieja = cfdi(v['uuid'], 'MELI', 1, '2026-12-10', [(1, 100.0, 'x')])
        for respuesta in (404, 403, None, vieja):
            m.meli[v['orden']] = respuesta
            m.sust()
            assert m.control(v['orden'])[0] == 'ERROR' and 'sin factura' in m.control(v['orden'])[1], (respuesta, m.control(v['orden']))
        m.meli[v['orden']] = 500
        m.sust()
        assert m.control(v['orden'])[0] == 'MELI_SIN_RESPUESTA'
        m.meli[v['orden']] = bien
        m.sust()
        assert m.control(v['orden'])[0] == 'SUSTITUIDA'


def caso_rev_los_pendientes_rotan_y_lo_que_quedo_a_medias_va_primero():
    m = Mundo()
    for _ in range(5):
        x = m.venta(fecha=dia(40))
        m.sustituir_en_meli(x, dia(30), sat='Vigente')
        pendiente(m, x, 'F1_VIGENTE_SAT')
    v, _ = corte_a_medias(m)
    ultimo = m.venta(fecha=dia(40))   # ya cancelada en el SAT, pero última de la fila
    m.sustituir_en_meli(ultimo, dia(30))
    pendiente(m, ultimo, 'F1_VIGENTE_SAT')
    m.sust(MAX_PENDIENTES=5)
    assert m.control(v['orden'])[0] == 'SUSTITUIDA' and m.control(ultimo['orden'])[0] == 'F1_VIGENTE_SAT'
    m.sust(MAX_PENDIENTES=5)
    assert m.control(ultimo['orden'])[0] == 'SUSTITUIDA'


def caso_rev_pendientes_con_falla_fija_no_detienen_las_edades():
    m = Mundo()
    for _ in range(12):
        x = m.venta(fecha=dia(20))
        m.meli[x['orden']] = 500
        pendiente(m, x, 'MELI_SIN_RESPUESTA')
    hoy = m.venta(fecha=dia(3))
    m.sust()
    assert hoy['orden'] in m.consultas and m.avance(3)['hasta'] == dia(3) and len(m.consultas) == 11


def caso_rev_liga_nunca_baja_de_cero_y_elige_por_precio():
    def facturado(lineas, ncs, **k):
        m = Mundo()
        v = m.venta(lineas(m), **k)
        us = [m.nc(v, c) for c in ncs]
        m.correr06()
        assert all(m.nc_status(u)[0] == 'ODOO_CREDITED' and 'SIN_LIGA_SO' not in (m.nc_status(u)[1] or '') for u in us), [m.nc_status(u) for u in us]
        c = Mundo()   # la misma regla en el script 23
        w = c.venta(lineas(c), **k)
        for x in ncs:
            c.nc(w, x)
        c.correr06(LIGAR_SO='false')
        c.cargar('23_ligar_nc_historicas_so.py', MAX_NC=0, DRY_RUN='false', CONFIRMAR_PROD='LIGAR').main()
        assert sorted(c.facturado(w)) == sorted(m.facturado(v)), (c.facturado(w), m.facturado(v))
        return m.facturado(v)
    una = lambda m: [(m.prod, 1, 100.0)]
    assert facturado(una, [[(1, 10.0, 'a')], [(1, 10.0, 'b')], [(1, 10.0, 'c')]]) == [0]
    assert facturado(una, [[(1, 10.0, 'bonif')], [(1, 90.0, 'resto')]]) == [0]
    assert facturado(lambda m: [(m.prod, 1, 100.0), (m.prod, 1, 100.0)], [[(1, 100.0, 'a')], [(1, 100.0, 'b')]]) == [0, 0]
    assert facturado(lambda m: [(m.prod, 1, 100.0), (m.prod, 1, 70.0)], [[(1, 70.0, 'a')]]) == [1, 0]
    assert facturado(lambda m: [(m.prod, 3, 100.0)], [[(2, 100.0, 'a')], [(1, 100.0, 'b')]]) == [0]


def caso_rev_23_las_que_no_se_pueden_ligar_no_gastan_el_tope():
    m = Mundo()
    v = m.venta()
    for c in 'abc':
        m.nc(v, [(1, 10.0, c)], fecha='2026-12-11')
    w = m.venta()
    m.nc(w, [(1, 100.0, 'silla')], fecha='2026-12-15')
    m.correr06(LIGAR_SO='false')
    for _ in range(2):
        m.cargar('23_ligar_nc_historicas_so.py', MAX_NC=1, DRY_RUN='false', CONFIRMAR_PROD='LIGAR').main()
    assert m.facturado(v) == [0] and m.facturado(w) == [0]


def caso_rev_documento_publicado_a_mano_conserva_su_respaldo():
    for costo_hoy, ajeno in ((99.0, 'costo'), (60.0, 'conciliación')):
        m = Mundo()
        m.o.db['product.product'][m.prod]['costo_hoy'] = costo_hoy
        v = m.venta(diario='INV', nombre='INV/2026/000001', fecha='2026-11-05')
        m.o.falla = lambda mod, met, a: mod == 'account.move' and met == 'write' and a[1] == {'name': '/'}
        m.traslado()
        m.o.falla = None
        m.o.execute_kw(0, 0, 0, 'account.move', 'action_post', [[v['inv']]], {})
        antes, n = m.mv(v['inv']), m.o.escrituras
        for dry in (True, False, False):
            m.traslado(dry=dry)
        assert m.o.escrituras == n and m.mv(v['inv']) == antes, ajeno
        assert [a for a in m.o.db['ir.attachment'].values() if a['name'].startswith('TRASLADO-RESPALDO')], ajeno
        if costo_hoy == 60.0:   # Finanzas vuelve a conciliar el cobro y la salida: ya está como al principio
            m.o.conciliar([x['id'] for x in m.lineas(v['inv'], 'payment_term')] + [v['pay_line']])
            m.o.conciliar([v['out_line']] + [x['id'] for x in m.lineas(v['inv'], 'cogs') if x['credit']])
            m.traslado()
            fin = m.mv(v['inv'])
            assert fin['name'] == f"MELI-{v['folio']}" and fin['payment_state'] == 'paid', fin
            assert not [a for a in m.o.db['ir.attachment'].values() if a['name'].startswith('TRASLADO-RESPALDO')]


def caso_rev_error_502_no_se_confunde_con_un_numero_de_orden():
    m = Mundo()
    mod = m.cargar('06_loader_ml_credit_notes.py')
    assert mod.classify_error(RuntimeError('Orden 2000016745028068 rechazada'))[0] == 'ERROR'
    assert mod.classify_error(RuntimeError('502 Bad Gateway'))[0] == 'ERROR_BG'


def caso_rev_liga_apagada_por_defecto():
    m = Mundo()
    v = m.venta()
    m.nc(v, [(1, 100.0, 'silla')])
    mod = m.cargar('06_loader_ml_credit_notes.py')
    os.environ.pop('LIGAR_SO')
    codigo = open(os.path.join(_HERE, '06_loader_ml_credit_notes.py'), encoding='utf-8').read()
    assert mod.LIGAR_SO and 'os.getenv("LIGAR_SO", "false")' in codigo
    flujos = os.path.abspath(os.path.join(_HERE, *['..'] * 4, 'flows', 'wonderbrands', 'financial', 'credit_note_refund_processes', 'mercadolibre'))
    for f in ('ml_credit_notes_flow.yml', 'ml_oficiales_credit_notes_flow.yml'):
        assert 'LIGAR_SO: "false"' in open(os.path.join(flujos, f), encoding='utf-8').read()


def caso_alerta_incluye_los_estados_que_faltaban():
    m = Mundo()
    q = m.my.q
    viejo, nuevo = "datetime('now', '-40 days')", "datetime('now')"
    for st, creado in (('ERROR', viejo), ('PROCESSING', viejo), ('PROCESSING', nuevo), ('ERROR_BG', viejo), ('ERROR_BG', nuevo), ('NEVER_BILLED_BY_ML', "datetime('now', '-32 days')"), ('NEVER_BILLED_BY_ML', "datetime('now', '-90 days')"), ('ODOO_INVOICED', nuevo)):
        m.n += 1
        q(f"INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, status, created_at) VALUES ('MERCADO_LIBRE_OFICIALES', ?, ?, {creado})", str(m.n), st)
    q(f"INSERT INTO finance.mkp_payments_prod (marketplace, mkp_order_id, payment_id, status, processed_at) VALUES ('MERCADO_LIBRE', '1', '1', 'MULTIPLE_INVOICES', {viejo})")
    for st, e in (('MLREM_DOUBLE_EGRESS', None), ('AMOUNT_EXCEEDS_INVOICE', None), ('ODOO_CREDITED_CHECK', None), ('F1_VIGENTE_SAT', None), ('ODOO_CREDITED', 'SIN_LIGA_SO: x'), ('ODOO_CREDITED', None)):
        q("INSERT INTO finance.mkp_credit_notes_prod (marketplace, mkp_order_id, serie, folio, status, error_log) VALUES ('MERCADO_LIBRE', '2', 'MELINC', '1', ?, ?)", st, e)
    q("INSERT INTO finance.mkp_credit_notes_prod (marketplace, mkp_order_id, serie, folio, status, operation_class) VALUES ('MERCADO_LIBRE', '2', 'MELINC', '1', 'ODOO_CREDITED_CHECK', 'R')")
    for i, st in enumerate(('PERIODO_CERRADO', 'SUSTITUIDA', 'SIN_SUSTITUCION')):
        q("INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, status) VALUES ('MERCADO_LIBRE_SUST', ?, ?)", str(i), st)
    q("INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, status) VALUES ('MERCADO_LIBRE_REVSUST', 'EDAD:3', 'REVISADO_HASTA')")
    tmp = tempfile.mkdtemp(prefix='sim_nc_')
    os.environ['OUT_DIR'] = tmp
    m.cargar('alerta_excepciones_ml.py')
    import csv
    rows = list(csv.DictReader(open(os.path.join(tmp, 'excepciones_ml.csv'), encoding='utf-8-sig')))
    got = sorted((r['Área'], r['Estado']) for r in rows)
    assert got == sorted([('Factura', 'ERROR'), ('Factura', 'PROCESSING'), ('Factura', 'ERROR_BG'), ('Factura', 'NEVER_BILLED_BY_ML'), ('Cobro', 'MULTIPLE_INVOICES'), ('NC', 'MLREM_DOUBLE_EGRESS'),
                          ('NC', 'AMOUNT_EXCEEDS_INVOICE'), ('NC', 'ODOO_CREDITED_CHECK'), ('NC', 'F1_VIGENTE_SAT'), ('NC', 'SIN_LIGA_SO'), ('Sustitución', 'PERIODO_CERRADO')]), got
    assert all(r['Qué significa'] and 'Revisar el detalle en' not in r['Qué significa'] for r in rows)
    assert 'mes cerrado' in open(os.path.join(tmp, 'email_body.html'), encoding='utf-8').read()


if __name__ == '__main__':
    filtro = sys.argv[1] if len(sys.argv) > 1 else ''
    import logging
    logging.disable(logging.CRITICAL if not os.getenv('VER_LOG') else logging.NOTSET)
    mal = 0
    for nombre, f in [(k, x) for k, x in list(globals().items()) if k.startswith('caso_') and filtro in k]:
        try:
            f()
            print(f"OK    {nombre}")
        except Exception:
            mal += 1
            print(f"FALLA {nombre}")
            traceback.print_exc()
    print('TODO EN VERDE' if not mal else f'{mal} caso(s) con falla')
    sys.exit(1 if mal else 0)
