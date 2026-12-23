"""
42_ncab_historicas.py -- NCAB-11 a NCAB-52: notas de credito de Amazon Business
anteriores a octubre de 2026 (respuesta de Jero del 22-dic, punto 1).

QUE PIDE FINANZAS: importarlas en AMZB, cada una contra su AB. Todas acreditan un
AB completo (+-0.01). Cada NCAB cae en un camino:

  FLUJO   el AB lo registro 01 (lote 1): la orden esta en mkp_billing como
          ODOO_B2B_LINKED. Aqui solo se siembra su devolucion en mkp_refunds
          (con las funciones de 04) y el flujo de NC (06 -> 07 -> 08) la emite
          con su regla de costo y la fecha de la NCAB. Si el reembolso no es igual a la
          NCAB (promocion de Amazon), 06 la dejaria en espera: va por ESPEJO.
  ESPEJO  el AB lo registro 37 (lote 2), en diciembre y sin costo: el costo
          quedo en la global. Se crea la NCAB copiando las lineas de ese AB, sin
          costo y con fecha contable de diciembre (no puede ir antes que su AB).
  PAR     el AB no esta en Odoo (SO de Odoo 15, o SO cancelada que nunca se
          facturo). Se registran los dos, AB y NCAB, sin costo y con fecha
          contable de diciembre, y se concilian entre si: efecto neto cero.
          Lineas: las de la SO de Odoo 18 o, si es de Odoo 15, el SKU que Amazon
          reembolso (EQUIVALENTES cuando el SKU ya no existe en Odoo 18).

NO SE TIMBRA NADA: los CFDI son de Amazon. Fecha de factura = la del CFDI.
Los cobros quedan para el flujo recurrente (Jero, 22-dic).

BLINDAJES: antes de cada create se pregunta a Odoo por el UUID y por la ref; si
la consulta falla, no se crea. Un create incierto se resuelve leyendo por ref. El
borrador que no da el total del CFDI se borra. refs: AUTOINV:<SO>:<uuid> (AB) y
AUTONC:<orden>:<refund_id> (NCAB, la misma de 07: si 07 la viera, la adopta).

Uso (con el .env de produccion):
    42_ncab_historicas.py                          simulacion (solo lectura)
    42_ncab_historicas.py --aplicar --ncab 26      una NCAB
    42_ncab_historicas.py --aplicar [--camino ESPEJO|PAR|FLUJO] [--limite N]
No correr dentro del flujo de Amazon de Kestra (02:30-04:30 y 15:00-16:30).
Salida (barrido_dic/, no versionar): ncab_<entorno>_<simulacion|aplicar>_*.csv
"""
import importlib.util
import logging
import os
import sys
import xmlrpc.client
from collections import Counter, defaultdict

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('42_ncab')
_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy, OdooWriteUncertain,  # noqa: E402
                         get_db_connection, get_account_id, a_float, ejecutar_sin_retorno)
import _barrido_dic as B  # noqa: E402


def _arg(n):
    return sys.argv[sys.argv.index(n) + 1] if n in sys.argv else None


APLICAR = '--aplicar' in sys.argv
LIMITE = int(_arg('--limite')) if _arg('--limite') else None
CAMINO = _arg('--camino')
SOLO = {int(x) for x in _arg('--ncab').split(',')} if _arg('--ncab') else None
FOLIO_MAX = 52
FECHA = B.hoy_cdmx().strftime('%Y-%m-%d')
CENTAVO = 0.02
ESTADO = 'NC_BARRIDO'      # el mismo de las NC del barrido: 06, 07 y 08 no lo tocan
# SKU de Odoo 15 -> su producto archivado en Odoo 18 (Jero, 22-dic: producto
# equivalente). Misma tabla que SKU_EQUIVALENTE de 32.
EQUIVALENTES = {'KMEM35-AMZ': 'ARCH-KMEM35-AMZ', 'BATHG-MAD-DP': 'ARCH-BATHG-MAD-DP'}
COLUMNAS = ['ncab', 'ncab_uuid', 'ncab_fecha', 'ncab_total', 'orden_amazon', 'so', 'odoo_so', 'so_estado', 'tipo',
            'camino', 'ab', 'ab_total', 'ab_en_odoo', 'refund_id', 'productos', 'revision', 'resultado',
            'ab_odoo', 'ncab_odoo', 'conciliacion', 'motivo']


def cargar(nombre, ruta):
    spec = importlib.util.spec_from_file_location(nombre, ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def leer(db, sql, params=()):
    cur = db.cursor(dictionary=True)
    cur.execute(sql, tuple(params))
    filas = cur.fetchall()
    cur.close()
    return filas


# ---------------------------------------------------------------- lectura y plan

def planear(db, odoo, A01, A04):
    egresos = [e for e in leer(db, """
        SELECT uuid, order_id, series, invoice AS folio, total, subtotal, IFNULL(discount, 0) AS discount,
               total_charged_taxes AS taxes, date, status, cancellation_date, receiver_rfc, receiver_name,
               receiver_cfdi_key, receiver_tax_regime, receiver_tax_residence AS receiver_zip,
               payment_type AS forma_pago, payment_method AS metodo_pago,
               related_cfdi_relation_type AS relacion
        FROM somos_reyes.amz_b2b_invoices WHERE receipt_type = 'E' AND series = 'NCAB'""")
        if int(e['folio']) <= FOLIO_MAX and (not SOLO or int(e['folio']) in SOLO)]
    egresos.sort(key=lambda e: int(e['folio']))
    ordenes = sorted({e['order_id'] for e in egresos})
    ph = ','.join(['%s'] * len(ordenes))
    sos = {}
    for s in leer(db, f"""SELECT id, name, state, effective_date, channel_order_reference AS orden
                          FROM somos_reyes.odoo_new_sale_order_live
                          WHERE channel_order_reference IN ({ph})""", ordenes):
        previa = sos.get(s['orden'])
        if not previa or (s['name'].startswith(('SO10', 'S0')), s['id']) > (
                previa['name'].startswith(('SO10', 'S0')), previa['id']):
            sos[s['orden']] = s
    vinculadas = {r['o'] for r in leer(db, f"""SELECT mkp_order_id AS o FROM finance.mkp_billing_{ENTORNO}
        WHERE marketplace = 'AMAZON' AND status = 'ODOO_B2B_LINKED' AND mkp_order_id IN ({ph})""", ordenes)}
    filas_tx = leer(db, A04.QUERY_REFUNDS + f" AND a.order_id IN ({ph})", ['2025-12-01'] + ordenes)
    eventos, _ = A04.agrupar(filas_tx)
    refunds = defaultdict(list)
    for rid, txs in eventos.items():
        f = A04.construir_fila(rid, txs)
        if f:
            tx = next((t for (_, st), t in txs.items() if st == 'RELEASED'), next(iter(txs.values())))
            refunds[f['order_id']].append(dict(f, items=tx['items']))
    log.info(f"{len(egresos)} NCAB, {len(filas_tx)} filas de reembolso leidas")
    # En una sola lectura: los AB de las ordenes, los UUID que ya estan en Odoo y las
    # salidas. crear() vuelve a preguntar por cada UUID justo antes de escribir.
    abs_de = {o: leer(db, A01.QUERY_CFDIS_B2B, (o,)) for o in ordenes}
    uuids = [e['uuid'] for e in egresos] + [c['uuid'] for v in abs_de.values() for c in v]
    en_odoo = defaultdict(list)
    for m in odoo.execute_kw('account.move', 'search_read', [[
            ('l10n_mx_edi_cfdi_uuid', 'in', [v for u in uuids for v in (u.upper(), u.lower())]),
            ('state', '!=', 'cancel')]], {'fields': ['id', 'name', 'state', 'move_type', 'l10n_mx_edi_cfdi_uuid']}):
        en_odoo[(m['l10n_mx_edi_cfdi_uuid'].upper(), m['move_type'])].append(m)
    con_salida = {x['sale_id'][1].split(' ')[0] for x in odoo.execute_kw('stock.picking', 'search_read', [[
        ('sale_id.name', 'in', [s['name'] for s in sos.values()]), ('state', '=', 'done'),
        ('picking_type_code', '=', 'outgoing')]], {'fields': ['sale_id']})}
    plan, ab_usados, rf_usados = [], set(), set()
    for e in egresos:
        orden, total = e['order_id'], a_float(e['total'])
        so = sos.get(orden) or {}
        nombre_so = so.get('name') or ''
        es18 = nombre_so.startswith(('SO10', 'S0'))
        p = {'ncab': f"NCAB-{e['folio']}", 'ncab_uuid': e['uuid'], 'ncab_fecha': str(e['date'])[:10],
             'ncab_total': total, 'orden_amazon': orden, 'so': nombre_so, 'odoo_so': '18' if es18 else '15',
             'so_estado': so.get('state') or '', 'revision': 'LISTA', 'motivo': '', '_egreso': e}
        plan.append(p)

        def revisar(motivo):
            p.update(revision='REVISAR', motivo=motivo)

        if not so:
            revisar('SIN_SO')
            continue
        if e['status'] != 'AUTHORIZED' or e['cancellation_date']:
            revisar('NCAB_NO_VIGENTE')
            continue
        abs_ = abs_de[orden]
        ab = next((c for c in abs_ if c['uuid'] not in ab_usados and abs(a_float(c['total']) - total) <= CENTAVO), None)
        rf = next((r for r in sorted(refunds[orden], key=lambda r: r['refund_id'])
                   if r['refund_id'] not in rf_usados and abs(r['total'] - total) <= CENTAVO), None)
        if not rf and len(refunds[orden]) == 1 and sum(x['order_id'] == orden for x in egresos) == 1 \
                and refunds[orden][0]['total'] >= total:
            # Un solo reembolso y una sola NCAB: es el mismo. El reembolso trae ademas la
            # promocion que paga Amazon; la NC va por el importe del CFDI.
            rf = refunds[orden][0]
            p['motivo'] = f"reembolso {rf['total']:,.2f} contra NCAB {total:,.2f}: promocion de Amazon o centavos"
        if not ab:
            revisar(f"SIN_AB_DEL_MISMO_IMPORTE: {[(c['folio'], str(c['total'])) for c in abs_]}")
            continue
        if not rf:
            revisar(f"SIN_REEMBOLSO_DEL_MISMO_IMPORTE: {[r['total'] for r in refunds[orden]]}")
            continue
        ab_usados.add(ab['uuid'])
        rf_usados.add(rf['refund_id'])
        p.update(ab=f"{ab['series']}-{ab['folio']}", ab_total=a_float(ab['total']), refund_id=rf['refund_id'],
                 _ab=ab, _rf=rf)
        ya_nc, ya_ab = en_odoo[(e['uuid'].upper(), 'out_refund')], en_odoo[(ab['uuid'].upper(), 'out_invoice')]
        p['ab_en_odoo'] = ', '.join(m['name'] for m in ya_ab)
        if len(ya_ab) > 1 or any(m['state'] != 'posted' for m in ya_ab):
            revisar(f"AB_EN_ODOO: {p['ab_en_odoo']}")
            continue
        p['camino'] = 'PAR' if not ya_ab else ('FLUJO' if orden in vinculadas
                                                     and abs(rf['total'] - total) <= 0.01 else 'ESPEJO')
        p['_ab_id'] = ya_ab[0]['id'] if ya_ab else None
        # A = no salio del almacen; B = si salio (la regla de 06).
        salio = bool(so.get('effective_date'))
        if es18:
            salio = nombre_so in con_salida
        p['tipo'] = 'B' if salio else 'A'
        if ya_nc:
            p.update(revision='YA_REGISTRADA', ncab_odoo=', '.join(m['name'] for m in ya_nc))
            continue
        if p['camino'] == 'PAR':
            try:
                p['_cmds'] = lineas_del_par(odoo, p, ab, rf, es18)
            except ValueError as x:
                revisar(str(x))
                continue
            p['productos'] = ', '.join(c[2]['_sku'] for c in p['_cmds'])
    return plan


def vivos(odoo, uuid, tipo):
    """Documentos vivos con ese UUID. Si la consulta falla, la excepcion sube."""
    return odoo.execute_kw('account.move', 'search_read', [[
        ('l10n_mx_edi_cfdi_uuid', '=ilike', uuid), ('state', '!=', 'cancel'), ('move_type', '=', tipo)]],
        {'fields': ['id', 'name', 'state', 'ref']})


def lineas_del_par(odoo, p, ab, rf, es18):
    """Lineas del AB que no esta en Odoo. Solo pasan si suman lo que dice el CFDI."""
    desc = f"Orden Amazon {p['orden_amazon']} | {p['so']}"
    cmds = []
    if es18:
        so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', p['so'])]],
                             {'fields': ['order_line', 'state'], 'limit': 1})[0]
        for l in odoo.execute_kw('sale.order.line', 'read', [so['order_line']], {'fields': [
                'product_id', 'name', 'product_uom_qty', 'price_unit', 'discount', 'product_uom', 'display_type']}):
            if l['display_type'] or not l['product_id'] or l['product_uom_qty'] <= 0:
                continue
            v = {'_sku': l['product_id'][1].split(']')[0].strip('['), 'product_id': l['product_id'][0],
                 'quantity': l['product_uom_qty'], 'price_unit': l['price_unit'], 'discount': l['discount'] or 0.0,
                 'name': f"{l['name']} | {desc}", 'product_uom_id': l['product_uom'][0]}
            # La SO que ya tiene su factura no se liga: sus piezas ya estan facturadas.
            if so['state'] == 'cancel':
                v['sale_line_ids'] = [(6, 0, [l['id']])]
            cmds.append((0, 0, v))
    else:
        def linea(sku, qty, base):
            real = EQUIVALENTES.get(sku, sku)
            pr = odoo.execute_kw('product.product', 'search_read', [[('default_code', '=', real)]],
                                 {'fields': ['name', 'uom_id'], 'limit': 1, 'order': 'active desc, id',
                                  'context': {'active_test': False}})
            if not pr:
                raise ValueError(f"SKU_NO_EN_ODOO18: {sku}")
            nota = f" (SKU original {sku})" if real != sku else ''
            cmds.append((0, 0, {'_sku': real, 'product_id': pr[0]['id'], 'quantity': qty, 'discount': 0.0,
                                'price_unit': round(base / qty, 6), 'product_uom_id': pr[0]['uom_id'][0],
                                'name': f"[{real}] {pr[0]['name']}{nota} | {desc}"}))
        for i in rf['items']:
            envio = -(a_float(i['shipping']) + a_float(i['shipping_discount']))
            otros = -(a_float(i['product_charges']) + a_float(i['promo_rebates']) - a_float(i['shipping_discount']))
            linea(i['sku'], int(i['quantity_shipped'] or 1), otros)
            if envio > 0.01:
                linea('C-ENVIO', 1, envio)
    base = round(sum(v['quantity'] * v['price_unit'] * (1 - v['discount'] / 100) for _, _, v in cmds), 2)
    base_ab = round(a_float(ab['subtotal']) - a_float(ab['discount']), 2)
    if abs(base - base_ab) > 0.05:
        raise ValueError(f"LINEAS_NO_CUADRAN: base {base:,.2f} y el AB {base_ab:,.2f}")
    return cmds


# ---------------------------------------------------------------- escritura

def crear(A01, odoo, cat, p, cfdi, ref, vals, etiqueta):
    """Crea, cuadra con el CFDI y publica sin costo. Devuelve (id, nombre) o lanza."""
    tipo = vals['move_type']
    if vivos(odoo, cfdi['uuid'], tipo):
        raise Exception(f"{etiqueta} ya esta en Odoo")
    if odoo.execute_kw('account.move', 'search_count', [[('ref', '=', ref), ('state', '!=', 'cancel')]]):
        raise Exception(f"ref {ref} ya esta en Odoo")
    fecha_cfdi = str(cfdi['date'])[:10]
    vals.update({'ref': ref, 'journal_id': cat['01']['diario_b2b'], 'name': f"{cfdi['series']}-{cfdi['folio']}",
                 'invoice_origin': p['so'], 'invoice_date': fecha_cfdi, 'invoice_date_due': fecha_cfdi, 'date': FECHA,
                 'l10n_mx_edi_usage': cfdi['receiver_cfdi_key'] or ('G02' if tipo == 'out_refund' else 'S01'),
                 'l10n_mx_edi_payment_policy': cfdi['metodo_pago'] or 'PUE', 'team_id': cat['team'],
                 'invoice_payment_term_id': 1})
    forma = str(cfdi['forma_pago'] or '').strip()
    if forma in cat['01']['formas_pago']:
        vals['l10n_mx_edi_payment_method_id'] = cat['01']['formas_pago'][forma]
    try:
        mid = odoo.execute_kw('account.move', 'create', [vals])
    except OdooWriteUncertain:
        h = odoo.execute_kw('account.move', 'search', [[('ref', '=', ref), ('state', '!=', 'cancel')]])
        if len(h) != 1:
            raise
        mid = h[0]
    try:
        A01.cuadrar_base_con_cfdi(odoo, mid, cfdi, etiqueta)
        cxc = odoo.execute_kw('account.move.line', 'search', [[
            ('move_id', '=', mid), ('account_type', '=', 'asset_receivable')]])
        odoo.execute_kw('account.move', 'write', [[mid], {
            'line_ids': [(1, i, {'account_id': cat['cxc']}) for i in cxc], 'l10n_mx_edi_cfdi_uuid': cfdi['uuid'],
            'narration': f"CFDI Amazon Business {vals['name']} | UUID {cfdi['uuid']}"}],
            {'context': {'tracking_disable': True}})
        cuadrar_iva(odoo, mid, cfdi, tipo)
        m = odoo.execute_kw('account.move', 'read', [[mid]], {'fields': [
            'amount_total', 'l10n_mx_edi_cfdi_uuid', 'date', 'invoice_date']})[0]
        cuentas = odoo.execute_kw('account.move.line', 'search_read', [[
            ('move_id', '=', mid), ('account_type', '=', 'asset_receivable')]], {'fields': ['account_id']})
        mal = []
        if abs(a_float(m['amount_total']) - a_float(cfdi['total'])) > 0.005:
            mal.append(f"total {m['amount_total']} y el CFDI {cfdi['total']}")
        if (m['l10n_mx_edi_cfdi_uuid'] or '').upper() != cfdi['uuid'].upper():
            mal.append('sin UUID')
        if str(m['date']) != FECHA or str(m['invoice_date']) != fecha_cfdi:
            mal.append(f"fechas {m['date']} / {m['invoice_date']}")
        if not cuentas or any(c['account_id'][0] != cat['cxc'] for c in cuentas):
            mal.append('CxC distinta de 105.01.006')
        if mal:
            raise Exception('; '.join(mal))
        try:
            odoo.execute_kw('account.move', 'action_post', [[mid]], {'context': {'move_reverse_cancel': True}})
        except OdooWriteUncertain as x:
            log.warning(f"{etiqueta}: post incierto, se verifica leyendo: {x}")
        m = odoo.execute_kw('account.move', 'read', [[mid]], {'fields': ['name', 'state']})[0]
        if m['state'] != 'posted':
            raise Exception('no quedo publicada')
        return mid, m['name']
    except Exception as x:
        est = odoo.execute_kw('account.move', 'read', [[mid]], {'fields': ['state']})
        if est and est[0]['state'] == 'draft':
            odoo.execute_kw('account.move', 'unlink', [[mid]])
            raise Exception(f"{etiqueta}: {str(x)[:250]}; se borro el borrador")
        raise Exception(f"{etiqueta} (id {mid}, {est[0]['state'] if est else '?'}): {str(x)[:250]}")


def cuadrar_iva(odoo, mid, cfdi, tipo):
    """Iguala el IVA al del CFDI cuando la base coincide y solo difiere en centavos
    (cuadrar_con_cfdi de 01, que solo sirve para facturas: aqui el signo va por tipo)."""
    m = odoo.execute_kw('account.move', 'read', [[mid]], {'fields': ['amount_untaxed', 'amount_tax', 'amount_total']})[0]
    dif = round(a_float(cfdi['total']) - a_float(m['amount_total']), 2)
    base = round(a_float(cfdi['subtotal']) - a_float(cfdi['discount']), 2)
    if not dif or abs(dif) > 0.05 or round(a_float(m['amount_untaxed']), 2) != base:
        return
    imp = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', mid), ('display_type', '=', 'tax')]],
                          {'fields': ['balance']})
    if len(imp) == 1:
        nuevo = round(a_float(imp[0]['balance']) + (dif if tipo == 'out_refund' else -dif), 2)
        odoo.execute_kw('account.move', 'write', [[mid], {'line_ids': [(1, imp[0]['id'], {
            'amount_currency': nuevo, 'balance': nuevo})]}], {'context': {'tracking_disable': True}})


def limpio(v, **extra):
    return dict({k: x for k, x in v.items() if not k.startswith('_')}, **extra)


def aplicar_una(A01, A04, db, odoo, cat, p, cache):
    if p['camino'] == 'FLUJO':
        A04.upsert_refunds(db, [p['_rf']])
        p.update(resultado='SEMBRADA', motivo='la emite el flujo de NC en su siguiente corrida')
        return
    partner = None
    if p['camino'] == 'PAR':
        partner = A01.resolver_partner_b2b(odoo, p['_ab'], {}, cat['01'], cache)
        if not partner:
            raise Exception('SIN_CLIENTE')
        cmds = [(0, 0, limpio(v, tax_ids=[(6, 0, [A01.TAX_ID_MARKETPLACES])])) for _, _, v in p['_cmds']]
        p['_ab_id'], p['ab_odoo'] = crear(A01, odoo, cat, p, p['_ab'], f"{A01.IDEMPOTENCY_PREFIX}{p['so']}:{p['_ab']['uuid']}",
                                          {'move_type': 'out_invoice', 'partner_id': partner, 'invoice_line_ids': cmds},
                                          p['ab'])
    ab = odoo.execute_kw('account.move', 'read', [[p['_ab_id']]], {'fields': ['partner_id', 'name']})[0]
    p['ab_odoo'] = ab['name']
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', '=', p['_ab_id']), ('display_type', '=', 'product')]], {'fields': [
            'product_id', 'name', 'quantity', 'price_unit', 'discount', 'product_uom_id', 'tax_ids', 'sale_line_ids']})
    cuenta = cat['ingreso'][p['tipo']]
    cmds = [(0, 0, {'product_id': l['product_id'][0], 'name': l['name'], 'quantity': l['quantity'],
                    'price_unit': l['price_unit'], 'discount': l['discount'] or 0.0,
                    'product_uom_id': l['product_uom_id'][0], 'tax_ids': [(6, 0, l['tax_ids'])], 'account_id': cuenta,
                    'sale_line_ids': [(6, 0, l['sale_line_ids'])]}) for l in lineas]
    rel = p['_egreso']['relacion'] or '03'
    nc_id, p['ncab_odoo'] = crear(A01, odoo, cat, p, p['_egreso'], f"AUTONC:{p['orden_amazon']}:{p['refund_id']}", {
        'move_type': 'out_refund', 'partner_id': ab['partner_id'][0], 'invoice_line_ids': cmds,
        'l10n_mx_edi_cfdi_origin': f"{rel}|{p['_ab']['uuid']}"}, p['ncab'])
    p['resultado'] = 'REGISTRADA'
    # Ya publicada: la liga a su AB no dispara la conciliacion (como 07).
    odoo.execute_kw('account.move', 'write', [[nc_id], {'reversed_entry_id': p['_ab_id']}])
    if p['camino'] == 'PAR':
        ls = odoo.execute_kw('account.move.line', 'search', [[
            ('move_id', 'in', [p['_ab_id'], nc_id]), ('account_id', '=', cat['cxc'])]])
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', ls)
        saldos = odoo.execute_kw('account.move', 'read', [[p['_ab_id'], nc_id]], {'fields': ['amount_residual']})
        p['conciliacion'] = 'AB y NCAB en cero' if all(abs(s['amount_residual']) <= CENTAVO for s in saldos) else \
            f"REVISAR: saldos {[s['amount_residual'] for s in saldos]}"
    else:
        p['conciliacion'] = 'abierta: 08 no toma NC_BARRIDO; conciliar aparte contra su AB'
    texto = (f"Barrido historico Amazon (dic-2026). NC de Amazon Business {p['ncab']} contra {p['ab']}, orden "
             f"{p['orden_amazon']} ({p['so']}), reembolsada completa. Fecha contable {FECHA}; sin movimiento de costo.")
    for i in ([p['_ab_id'], nc_id] if p['camino'] == 'PAR' else [nc_id]):
        try:
            odoo.execute_kw('account.move', 'message_post', [[i]], {
                'body': texto, 'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
        except Exception as x:
            log.warning(f"{p['ncab']}: no se pudo anotar el chatter: {x}")
    A04.upsert_refunds(db, [p['_rf']])
    cur = db.cursor()
    cur.execute(f"""UPDATE finance.mkp_refunds_{ENTORNO}
        SET status = %s, refund_type = %s, odoo_so_name = %s, odoo_invoice_id = %s, odoo_invoice_name = %s,
            odoo_refund_id = %s, odoo_refund_name = %s, cfdi_uuid = %s, cfdi_uuid_related = %s, cfdi_date = %s,
            processed_at = NOW(), error_log = %s
        WHERE marketplace = 'AMAZON' AND mkp_order_id = %s AND mp_refund_id = %s""",
                (ESTADO, p['tipo'], p['so'], p['_ab_id'], ab['name'], nc_id, p['ncab_odoo'], p['ncab_uuid'],
                 p['_ab']['uuid'], str(p['_egreso']['date'])[:19], f"42: {p['camino']}", p['orden_amazon'], p['refund_id']))
    db.commit()
    cur.close()


def main():
    validar_entorno()
    os.environ['AMZ_ORDER_IDS'] = 'NINGUNA'      # 01 y 04 solo se usan como biblioteca
    A01 = cargar('amz_01', os.path.join(_dir, '01_amz_billing.py'))
    A04 = cargar('amz_04', os.path.join(_dir, '..', '..', 'credit_note_refund_processes', 'amazon',
                                        '04_miner_amz_refunds.py'))
    odoo_rw = OdooModelProxy(timeout=120)
    odoo = B.SoloLectura(odoo_rw)
    db = get_db_connection()
    plan = planear(db, odoo, A01, A04)
    if APLICAR:
        cat = {'01': A01.cargar_catalogos(odoo), 'cxc': get_account_id(odoo, '105.01.006'),
               'ingreso': {'A': get_account_id(odoo, '402.01.003'), 'B': get_account_id(odoo, '402.01.001')}}
        if not cat['01'].get('diario_b2b'):
            sys.exit('No existe el diario AMZB')
        team = odoo.execute_kw('crm.team', 'search', [[('name', '=', 'Team_Amazon')]], {'limit': 1})
        cat['team'] = team[0] if team else False
        cola = [p for p in plan if p['revision'] == 'LISTA' and (not CAMINO or p['camino'] == CAMINO)]
        cache = {}
        for p in cola[:LIMITE]:
            try:
                aplicar_una(A01, A04, db, odoo_rw, cat, p, cache)
            except Exception as x:
                p.update(resultado='ERROR' if not p.get('resultado') else p['resultado'], motivo=str(x)[:400])
            log.info(f"{p['ncab']} {p['camino']}: {p.get('resultado')} {p.get('ab_odoo') or ''} "
                     f"{p.get('conciliacion') or ''} {p.get('motivo') or ''}")
    db.close()
    ruta = B.ruta_salida(f"ncab_{ENTORNO}_{'aplicar' if APLICAR else 'simulacion'}", 'csv')
    B.escribir_csv(ruta, [{k: v for k, v in p.items() if not k.startswith('_')} for p in plan], COLUMNAS)
    log.info(f"=== 42 NCAB hasta la {FOLIO_MAX} ({'aplicar' if APLICAR else 'simulacion'}, {ENTORNO}) ===")
    suma, n = defaultdict(float), Counter()
    for p in plan:
        k = (p.get('camino') or '-', p['odoo_so'], p.get('tipo') or '-', p['revision'], p.get('resultado') or '')
        n[k] += 1
        suma[k] += p['ncab_total']
    for k in sorted(n):
        log.info(f"   {k[0]:<7} SO Odoo {k[1]}  tipo {k[2]}  {k[3]:<14}{k[4]:<11}{n[k]:>4}  ${suma[k]:>12,.2f}")
    for p in plan:
        if p['revision'] == 'REVISAR':
            log.warning(f"   {p['ncab']} {p['orden_amazon']}: {p['motivo']}")
    log.info(f"   TOTAL {len(plan)} NCAB ${sum(p['ncab_total'] for p in plan):,.2f}\nCSV: {ruta}")


if __name__ == '__main__':
    main()
