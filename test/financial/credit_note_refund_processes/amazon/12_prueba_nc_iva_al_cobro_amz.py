"""
12_prueba_nc_iva_al_cobro_amz.py
--------------------------------
PRUEBA EN ODOO DE PRUEBAS: NC de Amazon con IVA al cobro (regla 2.C del
Playbook, correo de Jero del 1-dic-2026). Solo corre contra ODOO_TEST_URL.

La copia de pruebas es del 13-nov: sus facturas de Amazon traen el impuesto 38
(IVA cobrado al facturar). Las de produccion desde el 29-nov traen el 14
(IVA al cobro, transitoria 209.01.001). Por eso cada caso crea una factura de
prueba con el impuesto 14 sobre una SO real (mismas lineas y liga a la SO que
su factura real) y despues corre el codigo REAL de 07 (NC) y de 08 (efecto en
el cobro). No toca MySQL: las escrituras de 07 y 08 van a una conexion nula.

Version 8-dic-2026 (correo de Jero): 07 publica la NC SIN CONCILIAR y 08 la
concilia segun lo que Amazon hizo con la venta (se simula por caso).

Casos (ref PRUEBA-NC-AMZ-V7B:<caso>:..., se puede volver a correr sin duplicar):
  C1  Factura sin cobrar + NC total tipo A, orden cancelada en Amazon:
      NC contra la factura SIN CBMX.
  C2  Factura cobrada + NC total tipo B + reverso.
  C3  Factura cobrada + NC parcial tipo C (bonificacion 30 %) + reverso.
  C4  Factura con cobro parcial (50 %) + NC total tipo A: espera
      (DIFERENCIA_MAYOR_A_1), la NC queda abierta.
  C5  Factura Amazon Business (AMZB, AB-...) con el centavo de IVA ajustado,
      cobrada + NC de Amazon (NCAB-...) con el mismo centavo + reverso.
  C6  Factura sin cobrar + NC tipo B, venta retenida por Amazon: la NC espera
      (VENTA_SIN_LIBERAR); despues llega el cobro y la NC va al reverso.
  T1  Factura real anterior al cambio (impuesto 38), cobrada + NC + reverso.

Por caso: saldos de 105.01.006, 208.01.001 y 209.01.001 sumando factura, NC,
cobros, reverso y bases de flujo (CBMX); si la NC quedo ligada a la SO; y el
CSV prueba_nc_iva_al_cobro_amz_<fecha>.csv con cada linea de cada asiento.
"""

import os
import sys
import csv
import json
import uuid
import logging
import importlib.util
from datetime import date, datetime

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('prueba_nc_iva_amz')

TAG = 'PRUEBA-NC-AMZ-V7B:'
HOY = date.today().isoformat()
TAX_AL_COBRO = 14
CUENTAS = ['105.01.006', '208.01.001', '209.01.001']


def cargar(nombre, archivo):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(HERE, archivo))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BDNula:
    """MySQL simulado para las escrituras de 07 y 08."""
    def cursor(self, *a, **k):
        return self

    def execute(self, *a, **k):
        pass

    def fetchall(self):
        return []

    def commit(self):
        pass

    def close(self):
        pass


m07 = cargar('m07', '07_loader_amz_credit_notes.py')
m08 = cargar('m08', '08_loader_amz_refund_payments.py')
import _amz_common as amz  # noqa: E402  (ya en sys.path por 07)

amz.validar_entorno()
if amz.ENTORNO != 'staging' or '.dev.odoo.com' not in amz.ODOO_URL:
    raise SystemExit(f"CANDADO: solo Odoo de pruebas; recibido {amz.ODOO_URL}")

ODOO = amz.OdooModelProxy()
BD = BDNula()
EGRESOS, FACTURA = {}, {}
m07.actualizar = lambda *a, **k: None
m07.leer_egreso = lambda db, u: EGRESOS.get(u)
m07.facturas_y_nc = lambda odoo, so: ([FACTURA['actual']], [])
m08.guardar = lambda *a, **k: None


def R(modelo, dominio, campos, **kw):
    return ODOO.execute_kw(modelo, 'search_read', [dominio], dict(fields=campos, **kw))


def llamar(modelo, metodo, ids, contexto=None):
    try:
        ODOO.execute_kw(modelo, metodo, [ids], {'context': contexto} if contexto else {})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            raise


def validar_impuesto():
    t = ODOO.execute_kw('account.tax', 'read', [[TAX_AL_COBRO]],
                        {'fields': ['name', 'amount', 'tax_exigibility', 'cash_basis_transition_account_id']})[0]
    if t['tax_exigibility'] != 'on_payment' or not t['cash_basis_transition_account_id'][1].startswith('209.01.001'):
        raise SystemExit(f"El impuesto {TAX_AL_COBRO} no es IVA al cobro con 209.01.001: {t}")


def plantilla(db, tipo, b2b=False, impuesto=None, usadas=()):
    """Una devolucion real CLASSIFIED con una sola factura publicada y ligada a su SO."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT mkp_order_id, odoo_so_name, refund_amount, raw_json
                    FROM {m07.TBL_REFUNDS} WHERE marketplace='AMAZON' AND status='CLASSIFIED'
                      AND refund_type=%s AND (cfdi_uuid IS NOT NULL) = %s
                    ORDER BY ml_money_taken_date DESC LIMIT 60""", (tipo, b2b))
    for row in cur.fetchall():
        if row['mkp_order_id'] in usadas:
            continue
        raw = json.loads(row['raw_json'] or '{}')
        if (raw.get('clasificacion') or {}).get('solo_envio'):
            continue
        so = R('sale.order', [('name', '=', row['odoo_so_name'])], ['id', 'name', 'team_id', 'invoice_ids'])
        if not so:
            continue
        facs = R('account.move', [('id', 'in', so[0]['invoice_ids']), ('move_type', '=', 'out_invoice'),
                                  ('state', '=', 'posted')],
                 ['id', 'name', 'partner_id', 'amount_total', 'payment_state', 'journal_id', 'narration'])
        if len(facs) != 1:
            continue
        lineas = R('account.move.line', [('move_id', '=', facs[0]['id']), ('display_type', '=', 'product')],
                   ['product_id', 'name', 'quantity', 'price_unit', 'discount', 'product_uom_id',
                    'tax_ids', 'sale_line_ids'])
        if not lineas or not all(l['sale_line_ids'] for l in lineas):
            continue
        if impuesto and any(l['tax_ids'] != [impuesto] for l in lineas):
            continue
        cur.close()
        return {'orden': row['mkp_order_id'], 'so': so[0], 'factura': facs[0], 'lineas': lineas, 'raw': raw}
    cur.close()
    raise SystemExit(f"Sin plantilla para tipo {tipo} {'B2B' if b2b else ''}")


def por_ref(ref, modelo='account.move'):
    r = R(modelo, [('ref', '=', ref), ('state', '!=', 'cancel')], ['id'])
    return r[0]['id'] if r else None


def factura_de_prueba(caso, p, b2b=False):
    """Copia de la factura real con el impuesto 14. En Business va a AMZB como
    AB-PRUEBA<n> con el UUID de un CFDI ficticio y el centavo de IVA ajustado
    como lo hace cuadrar_con_cfdi() de 01 (+0.01)."""
    ref = f"{TAG}{caso}:FAC"
    inv_id = por_ref(ref)
    if not inv_id:
        vals = {'move_type': 'out_invoice', 'partner_id': p['factura']['partner_id'][0], 'ref': ref,
                'invoice_origin': p['so']['name'], 'invoice_date': HOY, 'date': HOY,
                'team_id': p['so']['team_id'][0] if p['so']['team_id'] else False,
                'invoice_line_ids': [(0, 0, {
                    'product_id': l['product_id'][0], 'name': l['name'], 'quantity': l['quantity'],
                    'price_unit': l['price_unit'], 'discount': l['discount'],
                    'product_uom_id': l['product_uom_id'][0], 'tax_ids': [(6, 0, [TAX_AL_COBRO])],
                    'sale_line_ids': [(6, 0, l['sale_line_ids'])]}) for l in p['lineas']]}
        if b2b:
            vals.update({'journal_id': ODOO.execute_kw('account.journal', 'search',
                                                       [[('code', '=', m07.DIARIO_B2B)]])[0],
                         'name': f"AB-PV7B-{caso[-1]}"})
        inv_id = ODOO.execute_kw('account.move', 'create', [vals])
        cxc = ODOO.execute_kw('account.move.line', 'search',
                              [[('move_id', '=', inv_id), ('account_type', '=', 'asset_receivable')]])
        cambios = {'line_ids': [(1, i, {'account_id': amz.get_account_id(ODOO, amz.ACCOUNT_AMAZON_CXC)})
                                for i in cxc]}
        if b2b:
            cambios.update({'l10n_mx_edi_cfdi_uuid': str(uuid.uuid4()).upper(),
                            'narration': f"PRUEBA CFDI Amazon Business AB-PRUEBA{caso[-1]}"})
        ODOO.execute_kw('account.move', 'write', [[inv_id], cambios])
        if b2b:
            iva = R('account.move.line', [('move_id', '=', inv_id), ('display_type', '=', 'tax')],
                    ['id', 'balance'])[0]
            nuevo = round(iva['balance'] - 0.01, 2)
            ODOO.execute_kw('account.move', 'write', [[inv_id], {'line_ids': [(1, iva['id'], {
                'amount_currency': nuevo, 'balance': nuevo})]}])
        llamar('account.move', 'action_post', [inv_id])
    return R('account.move', [('id', '=', inv_id)],
             ['id', 'name', 'ref', 'invoice_origin', 'amount_total', 'amount_residual', 'amount_tax',
              'amount_untaxed', 'partner_id', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_payment_method_id',
              'reversed_entry_id', 'move_type', 'state'])[0]


def cobrar(inv, importe, caso, journal_id):
    memo = f"{TAG}{caso}:COBRO"
    if R('account.payment', [('memo', '=', memo), ('state', '!=', 'canceled')], ['id']):
        return
    ctx = {'active_model': 'account.move', 'active_ids': [inv['id']]}
    wiz = ODOO.execute_kw('account.payment.register', 'create', [{
        'journal_id': journal_id, 'amount': round(importe, 2), 'payment_date': HOY,
        'l10n_mx_edi_payment_method_id': amz.PAYMENT_METHOD_TRANSFERENCIA, 'communication': memo}],
        {'context': ctx})
    llamar('account.payment.register', 'action_create_payments', [wiz], ctx)


def venta(tipo, settlement=None):
    """Lo que Amazon hizo con la venta, como lo lee 08 de MySQL."""
    base = {'liberados': {}, 'diferida': False, 'registrados': set(), 'cancelada': False}
    if tipo == 'cobrada':
        base.update(liberados={settlement: datetime(2026, 12, 1)}, registrados={settlement})
    elif tipo == 'cancelada':
        base['cancelada'] = True
    elif tipo == 'retenida':
        base['diferida'] = True
    return base


def conciliar(caso, p, inv, nc_id, fila, total, v):
    """Corre 08 sobre la NC."""
    r8 = {'id': 0, 'mkp_order_id': p['orden'], 'odoo_so_name': p['so']['name'], 'odoo_invoice_id': inv['id'],
          'odoo_refund_id': nc_id, 'odoo_refund_name': fila['nc'], 'refund_amount': total,
          'raw_json': json.dumps({'liberacion': {'settlement_id': f"PRUEBA-{caso}"}})}
    f8 = m08.procesar(ODOO, BD, r8, v, CXC, J_AMZ, REDONDEO)
    return f"{f8['resultado']}{' ' + f8['motivo'] if f8['motivo'] else ''}"


def a_total(nc_id):
    return R('account.move', [('id', '=', nc_id)], ['amount_total'])[0]['amount_total']


def caso_nc(caso, p, inv, tipo, total, b2b=False, v=None):
    """Corre 07 (NC) y 08 (conciliacion) sobre la factura de prueba."""
    FACTURA['actual'] = R('account.move', [('id', '=', inv['id'])], list(inv.keys()))[0]
    egreso_uuid = None
    if b2b:
        egreso_uuid = f"PRUEBA-{caso}-{inv['id']}"
        EGRESOS[egreso_uuid] = {'uuid': egreso_uuid, 'series': 'NCAB', 'folio': f"PV7B-{caso[-1]}",
                                'total': inv['amount_total'], 'subtotal': inv['amount_untaxed'],
                                'discount': 0, 'iva': inv['amount_tax'], 'date': HOY, 'status': 'AUTHORIZED',
                                'cancellation_date': None, 'receiver_cfdi_key': 'G03', 'relacion': '03'}
    r = {'id': 0, 'mkp_order_id': p['orden'], 'mp_refund_id': f"PRUEBA-{caso}", 'ml_transaction_type': 'Refund',
         'refund_type': tipo, 'refund_amount': total, 'odoo_so_name': p['so']['name'],
         'egreso_uuid': egreso_uuid, 'cfdi_date': None, 'raw': p['raw'], 'canal': 'B2B' if b2b else 'B2C',
         'solo_envio': False, 'total': total, 'envio': 0.0, 'producto': total, 'ref': f"{TAG}{caso}:NC"}
    resultados = []
    estado = m07.procesar(ODOO, BD, r, CAT, resultados)
    fila = resultados[-1]
    nc_id = por_ref(r['ref'])
    if not nc_id:
        raise SystemExit(f"{caso}: 07 no creo la NC ({estado}: {fila['causa']})")
    al_publicar = m08.saldo_nc(ODOO, nc_id)
    fila['al_publicar'] = (f"abierta {al_publicar:,.2f}" if al_publicar >= a_total(nc_id) - 0.01
                           else f"CONCILIADA AL PUBLICAR (saldo {al_publicar:,.2f})")
    efecto = conciliar(caso, p, inv, nc_id, fila, total, v or venta('cobrada', f"PRUEBA-{caso}"))
    return nc_id, fila, efecto


def asientos(docs):
    ids = set(docs)
    for d in docs:
        for l in R('account.move.line', [('move_id', '=', d), ('account_type', '=', 'asset_receivable')],
                   ['matched_debit_ids', 'matched_credit_ids']):
            parciales = l['matched_debit_ids'] + l['matched_credit_ids']
            if parciales:
                for pr in ODOO.execute_kw('account.partial.reconcile', 'read', [parciales],
                                          {'fields': ['debit_move_id', 'credit_move_id']}):
                    for x in (pr['debit_move_id'][0], pr['credit_move_id'][0]):
                        ids.add(R('account.move.line', [('id', '=', x)], ['move_id'])[0]['move_id'][0])
    ids |= {m['id'] for m in R('account.move', [('tax_cash_basis_origin_move_id', 'in', list(ids))], ['id'])}
    return sorted(ids)


def main():
    global CAT, CXC, J_AMZ, REDONDEO
    validar_impuesto()
    CAT = m07.cargar_catalogos(ODOO)
    CXC = {amz.get_account_id(ODOO, amz.ACCOUNT_AMAZON_CXC), amz.get_account_id(ODOO, m08.ACCOUNT_CXC_PORTAL)}
    REDONDEO = amz.get_account_id(ODOO, amz.ACCOUNT_REDONDEO)
    J_AMZ = amz.find_journal_by_account(ODOO, amz.ACCOUNT_LIBERACIONES)
    db = amz.get_db_connection()

    # Ordenes que no se tocan (las del lote real que se este corriendo).
    usadas = {o.strip() for o in os.getenv('AMZ_PRUEBA_EXCLUIR', '').split(',') if o.strip()}
    casos = {}
    def toma(tipo, b2b=False, impuesto=None):
        p = plantilla(db, tipo, b2b, impuesto, usadas)
        usadas.add(p['orden'])
        return p

    p = toma('A'); inv = factura_de_prueba('C1', p)
    casos['C1'] = (p, inv) + caso_nc('C1', p, inv, 'A', inv['amount_total'], v=venta('cancelada'))
    p = toma('B'); inv = factura_de_prueba('C2', p); cobrar(inv, inv['amount_total'], 'C2', J_AMZ)
    casos['C2'] = (p, inv) + caso_nc('C2', p, inv, 'B', inv['amount_total'])
    p = toma('B'); inv = factura_de_prueba('C3', p); cobrar(inv, inv['amount_total'], 'C3', J_AMZ)
    casos['C3'] = (p, inv) + caso_nc('C3', p, inv, 'C', round(inv['amount_total'] * 0.30, 2))
    p = toma('A'); inv = factura_de_prueba('C4', p); cobrar(inv, round(inv['amount_total'] / 2, 2), 'C4', J_AMZ)
    casos['C4'] = (p, inv) + caso_nc('C4', p, inv, 'A', inv['amount_total'])
    p = toma('B'); inv = factura_de_prueba('C5', p, b2b=True); cobrar(inv, inv['amount_total'], 'C5', J_AMZ)
    casos['C5'] = (p, inv) + caso_nc('C5', p, inv, 'B', inv['amount_total'], b2b=True)
    p = toma('B'); inv = factura_de_prueba('C6', p)
    nc_id, fila, espera = caso_nc('C6', p, inv, 'B', inv['amount_total'], v=venta('retenida'))
    cobrar(inv, inv['amount_total'], 'C6', J_AMZ)
    efecto = conciliar('C6', p, inv, nc_id, fila, inv['amount_total'], venta('cobrada', 'PRUEBA-C6'))
    casos['C6'] = (p, inv, nc_id, fila, f"1a corrida: {espera} -> llega el cobro -> {efecto}")
    p = toma('B', impuesto=38)
    inv = R('account.move', [('id', '=', p['factura']['id'])],
            ['id', 'name', 'ref', 'invoice_origin', 'amount_total', 'amount_residual', 'amount_tax',
             'amount_untaxed', 'partner_id', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_payment_method_id',
             'reversed_entry_id', 'move_type', 'state', 'payment_state'])[0]
    if inv['payment_state'] not in ('paid', 'in_payment'):
        cobrar(inv, inv['amount_residual'], 'T1', J_AMZ)
    casos['T1'] = (p, inv) + caso_nc('T1', p, inv, 'B', inv['amount_total'])
    db.close()

    filas, resumen = [], []
    for caso, (p, inv, nc_id, fila, efecto) in casos.items():
        ids = asientos([inv['id'], nc_id])
        moves = {m['id']: m for m in R('account.move', [('id', 'in', ids)],
                                       ['name', 'journal_id', 'move_type', 'tax_cash_basis_origin_move_id'])}
        saldo = {c: 0.0 for c in CUENTAS}
        for l in R('account.move.line', [('move_id', 'in', ids)],
                   ['move_id', 'account_id', 'debit', 'credit', 'display_type', 'tax_ids'], order='move_id, id'):
            m, cuenta = moves[l['move_id'][0]], l['account_id'][1].split(' ')[0]
            if cuenta in saldo:
                saldo[cuenta] = round(saldo[cuenta] + l['debit'] - l['credit'], 2)
            filas.append({'caso': caso, 'asiento': m['name'], 'diario': m['journal_id'][1],
                          'base_de_flujo_de': (m['tax_cash_basis_origin_move_id'] or [0, ''])[1],
                          'cuenta': cuenta, 'tipo_linea': l['display_type'] or '',
                          'debe': l['debit'], 'haber': l['credit']})
        so = R('sale.order', [('id', '=', p['so']['id'])], ['invoice_ids', 'invoice_status'])[0]
        cbmx = sum(1 for m in moves.values() if m['tax_cash_basis_origin_move_id'])
        resumen.append((caso, inv['name'], fila['nc'], efecto, cbmx, saldo, nc_id in so['invoice_ids'],
                        so['invoice_status'], fila['so_ligada'], fila.get('ajuste_iva', ''),
                        fila.get('al_publicar', ''), fila.get('costo', '')))

    salida = os.path.join(HERE, f"prueba_nc_iva_al_cobro_amz_{datetime.now():%Y%m%d_%H%M}.csv")
    with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=list(filas[0]))
        w.writeheader()
        w.writerows(filas)
    log.info('')
    log.info(f"{'CASO':<5}{'FACTURA':<18}{'NC':<17}{'CBMX':>5}  {'105':>9}{'208':>10}{'209':>10}  SO")
    for caso, fac, nc, efecto, cbmx, s, en_so, inv_status, liga, ajuste, al_publicar, costo in resumen:
        log.info(f"{caso:<5}{fac:<18}{nc:<17}{cbmx:>5}  {s['105.01.006']:>9,.2f}{s['208.01.001']:>10,.2f}"
                 f"{s['209.01.001']:>10,.2f}  {'NC en la SO' if en_so else 'NC NO esta en la SO'} "
                 f"({inv_status}) | al publicar: {al_publicar} | costo: {costo} | {efecto}"
                 f"{f' | ajuste IVA {ajuste:+.2f}' if ajuste else ''}")
    log.info(f"Detalle: {salida}")


if __name__ == '__main__':
    main()
