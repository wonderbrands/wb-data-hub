"""
33_lote3_globales.py -- Lote 3 del barrido historico de Amazon: lo que se
publico sin timbre se cancela en Odoo y se factura de nuevo, en diciembre, en
una factura por SO que entra en la global A de diciembre.

CRITERIOS (correo del 9-dic, D8; respuesta de Jero del 10-dic, puntos 2 y 7):
  - Se cancelan en Odoo, sin SAT (no tienen UUID): las globales INV/2026/03617 e
    INV/2026/01076, la NC RINV/2026/02185 y las 45 facturas individuales
    publicadas sin UUID ($110,687.75).
  - Cada SO se factura de nuevo en diciembre (`ref AUTOINV:<SO>`), a publico en
    general, con sus mismas lineas ligadas a la SO y la orden de Amazon y la SO
    en la descripcion. Esas facturas forman la global A (asistente de Odoo,
    periodicidad 04, mes 12).
  - La global B (las que nunca se facturaron, por lo que cobro Amazon) va en
    otra fase de este script (pendiente).

COSTO: cancelar una factura en Odoo 18 borra sus lineas de costo (cogs). Las de
estas facturas estan conciliadas con la salida de almacen (107.05.001 en mayo y
junio). La factura nueva lleva el MISMO costo: las mismas cuentas e importes,
copiados de la cancelada y asignados a la SO por su salida, y se publica con
move_reverse_cancel (Odoo no lo recalcula al costo de hoy). Despues su partida
puente se concilia con la misma salida. Asi el costo y la cuenta puente quedan
como estaban; solo cambia el documento de ingreso.

COBROS (15-dic): al cancelar, ninguna conciliacion se pierde ni queda colgada.
  - NC del lote conciliada con una factura del lote (RINV/2026/02185 con
    INV/2026/03617): la pareja se cancela completa o no se toca. Primero la NC
    (al desconciliarla, la factura vuelve a su saldo) y despues la factura.
  - Cobro real de Amazon (account.payment, memo 'AMZ ...'): se desconcilia del
    documento (remove_move_reconcile, confirmado leyendo) y solo entonces se
    cancela el documento. En --fase facturas el cobro pasa a la factura de
    diciembre de su SO:
      * misma CxC que la factura nueva (105.01.006): se concilia la misma linea
        del pago (CONCILIAR);
      * otra CxC (factura del portal en la 105.01.001, cobro hibrido de 03): Odoo
        no concilia cuentas distintas; el cobro se cancela y se registra igual
        (diario, fecha, importe y memo) contra la factura nueva (REREGISTRAR, como
        31). Con el mismo memo, 03 ve un cobro vivo y no reabre el cancelado.
  - Cualquier otra conciliacion, o un cobro que no se puede mover, deja el
    documento en REVISAR (no se cancela).
  - Guarda: --fase cobros (y el final de cancelar y facturas) dice donde esta
    cada cobro de la foto. LIBRE = desconciliado y todavia sin factura nueva.

FASES (cada una con simulacion; con --aplicar escribe):
  --fase foto       solo lectura. Lee los documentos a cancelar: lineas por SO,
                    costo por SO (via la salida conciliada) y conciliaciones de
                    la CxC (cobros y NC). Deja barrido_dic/lote3_foto_<entorno>_*.json.
                    HAY QUE TOMARLA ANTES DE CANCELAR: despues el costo ya no existe.
  --fase cancelar   desconcilia (si hace falta) y hace button_draft + button_cancel
                    de cada documento (la NC primero). Antes relee: publicado, sin
                    UUID, mes abierto, foto completa y conciliaciones iguales a la foto.
  --fase facturas   una factura por SO de la global A (grupo A), con la foto, y
                    el cobro liberado de esa SO. Revalidacion fail-closed: la SO no
                    tiene otra factura viva.
  --fase cobros     solo lectura: la guarda de cobros.

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 33_lote3_globales.py --fase foto
    & $py 33_lote3_globales.py --fase cancelar             # simulacion
    & $py 33_lote3_globales.py --fase cancelar --aplicar --solo RINV/2026/02185
    & $py 33_lote3_globales.py --fase cancelar --aplicar
    & $py 33_lote3_globales.py --fase facturas             # simulacion
    & $py 33_lote3_globales.py --fase facturas --aplicar --limite 1
    & $py 33_lote3_globales.py --fase facturas --aplicar
    & $py 33_lote3_globales.py --fase cobros               # guarda: ningun cobro LIBRE

  --limite N   facturas: N SO
  --solo A,B   cancelar: esos documentos; facturas: esas SO
  --fecha      fecha de las facturas (por omision hoy en CDMX; debe ser de dic-2026)
  --prueba-sin-cancelar   solo staging: factura aunque el documento siga vivo

Salida (barrido_dic/, no versionar): lote3_<fase>_<entorno>_<simulacion|aplicar>_*.csv
"""
import os
import re
import sys
import json
import logging
import xmlrpc.client
from collections import Counter, defaultdict

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('33_lote3')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy, OdooWriteUncertain,  # noqa: E402
                         get_account_id, ejecutar_sin_retorno, a_float, PAYMENT_METHOD_TRANSFERENCIA)
import _barrido_dic as B  # noqa: E402


def _arg(nombre):
    return sys.argv[sys.argv.index(nombre) + 1] if nombre in sys.argv else None


FASE = _arg('--fase')
APLICAR = '--aplicar' in sys.argv
LIMITE = int(_arg('--limite')) if _arg('--limite') else None
SOLO = set(_arg('--solo').split(',')) if _arg('--solo') else None
FECHA = _arg('--fecha') or B.hoy_cdmx().strftime('%Y-%m-%d')
SIN_CANCELAR = '--prueba-sin-cancelar' in sys.argv
GLOBALES = ['INV/2026/03617', 'INV/2026/01076']
NC_A_CANCELAR = ['RINV/2026/02185']
PARTNER_PG = 13436
CXC_AMAZON = '105.01.006'
CUENTA_REDONDEO = '704.23.001'
TOL = B.TOL
CANCELADO = ('canceled', 'cancel')


# =============================================================================
# ENTRADA
# =============================================================================

def ordenes_grupo_a():
    """{so: {orden, documento, total_orden}} de las DOCUMENTO_SIN_TIMBRE de la base."""
    salida = {}
    for d in B.cargar_base([B.L3_GLOBAL_DIC]):
        if d['motivo'] != 'DOCUMENTO_SIN_TIMBRE':
            continue
        if d['so'] in B.SO_EXCLUIDAS_FINANZAS:
            continue
        doc = (d.get('docs_sin_timbre') or '').split(',')[0].strip()
        salida[d['so']] = {'orden': d['orden_amazon'], 'documento': doc,
                           'neto_amazon': B.a_num(d.get('neto_amazon'))}
    return salida


def candado(odoo):
    comp = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                            'limit': 1})[0]
    return max(str(comp.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'))


def leer_doc(odoo, nombre):
    m = odoo.execute_kw('account.move', 'search_read', [[('name', '=', nombre)]],
                        {'fields': ['id', 'name', 'state', 'move_type', 'date', 'amount_total',
                                    'amount_residual', 'payment_state', 'l10n_mx_edi_cfdi_uuid',
                                    'l10n_mx_edi_payment_method_id', 'journal_id', 'invoice_origin']})
    return m[0] if m else None


# =============================================================================
# FASE FOTO
# =============================================================================

def en_tramos(ids, n=200):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def foto_doc(odoo, doc):
    """Lineas y costo por SO de un documento a cancelar."""
    prod = odoo.execute_kw('account.move.line', 'search_read',
                           [[('move_id', '=', doc['id']), ('display_type', '=', 'product')]],
                           {'fields': ['product_id', 'quantity', 'price_unit', 'discount', 'tax_ids',
                                       'sale_line_ids', 'name', 'product_uom_id', 'price_total']})
    sl_ids = {i for l in prod for i in l['sale_line_ids']}
    so_de_linea = {}
    for t in en_tramos(sl_ids):
        for s in odoo.execute_kw('sale.order.line', 'read', [t], {'fields': ['order_id']}):
            so_de_linea[s['id']] = s['order_id'][1]
    por_so = defaultdict(lambda: {'lineas': [], 'costo': []})
    sin_so = []
    for l in prod:
        sos = {so_de_linea.get(i) for i in l['sale_line_ids']}
        if len(sos) != 1 or None in sos:
            sin_so.append({'tipo': 'linea', 'producto': l['product_id'] and l['product_id'][1],
                           'importe': l['price_total']})
            continue
        por_so[sos.pop()]['lineas'].append({
            'product_id': l['product_id'][0], 'quantity': l['quantity'], 'price_unit': l['price_unit'],
            'discount': l['discount'], 'tax_ids': l['tax_ids'], 'sale_line_ids': l['sale_line_ids'],
            'name': l['name'], 'product_uom_id': l['product_uom_id'] and l['product_uom_id'][0],
            'price_total': l['price_total']})

    # Costo: la partida puente (credito) se asigna a la SO de la salida con que esta conciliada;
    # la de gasto (debito) es su pareja por producto e importe.
    cogs = odoo.execute_kw('account.move.line', 'search_read',
                           [[('move_id', '=', doc['id']), ('display_type', '=', 'cogs')]],
                           {'fields': ['product_id', 'quantity', 'account_id', 'debit', 'credit',
                                       'matched_debit_ids', 'matched_credit_ids', 'name']})
    puente = [l for l in cogs if l['credit'] > 0]
    gasto = [l for l in cogs if l['debit'] > 0]
    partials = {}
    for t in en_tramos({p for l in puente for p in l['matched_debit_ids']}):
        for p in odoo.execute_kw('account.partial.reconcile', 'read', [t], {'fields': ['debit_move_id', 'amount']}):
            partials[p['id']] = p
    contra_ids = {p['debit_move_id'][0] for p in partials.values()}
    contra = {}
    for t in en_tramos(contra_ids):
        for c in odoo.execute_kw('account.move.line', 'read', [t], {'fields': ['move_id']}):
            contra[c['id']] = c
    moves = {}
    for t in en_tramos({c['move_id'][0] for c in contra.values()}):
        for m in odoo.execute_kw('account.move', 'read', [t], {'fields': ['stock_move_id']}):
            moves[m['id']] = m
    sms = {}
    for t in en_tramos({m['stock_move_id'][0] for m in moves.values() if m['stock_move_id']}):
        for s in odoo.execute_kw('stock.move', 'read', [t], {'fields': ['sale_line_id', 'origin']}):
            sms[s['id']] = s
    sl_sin = {s['sale_line_id'][0] for s in sms.values() if s['sale_line_id']} - set(so_de_linea)
    for t in en_tramos(sl_sin):
        for s in odoo.execute_kw('sale.order.line', 'read', [t], {'fields': ['order_id']}):
            so_de_linea[s['id']] = s['order_id'][1]
    # Una partida de costo de la global puede estar conciliada con salidas de varias SO
    # (Odoo concilia por producto): se reparte por conciliacion parcial, cada parte con
    # su importe, su salida y su SO. La pareja de gasto se reparte en la misma proporcion.
    usados = set()
    for l in puente:
        par = next((g for g in gasto if g['id'] not in usados and g['product_id'] == l['product_id']
                    and abs(g['debit'] - l['credit']) < 0.005), None)
        if par:
            usados.add(par['id'])
        partes = []
        for pid in l['matched_debit_ids']:
            cid = partials[pid]['debit_move_id'][0]
            m = moves.get(contra[cid]['move_id'][0]) or {}
            sm = sms.get(m['stock_move_id'][0]) if m.get('stock_move_id') else None
            so = None
            if sm and sm['sale_line_id']:
                so = so_de_linea.get(sm['sale_line_id'][0])
            elif sm:
                so = (sm['origin'] or '').strip() or None
            partes.append((so, partials[pid]['amount'], cid))
        libre = round(l['credit'] - sum(x[1] for x in partes), 2)
        if libre > 0.005:
            # Parte sin salida conciliada: a la SO del documento que tenga el producto, si es una sola.
            cand = [x for x, v in por_so.items()
                    if any(y['product_id'] == (l['product_id'] and l['product_id'][0]) for y in v['lineas'])]
            partes.append((cand[0] if len(cand) == 1 else None, libre, None))
        for so, importe, cid in partes:
            entrada = {'product_id': l['product_id'] and l['product_id'][0],
                       'quantity': round(l['quantity'] * importe / l['credit'], 4) if l['credit'] else 0,
                       'importe': round(importe, 2), 'cuenta_puente': l['account_id'][0],
                       'cuenta_gasto': par['account_id'][0] if par else None,
                       'contrapartidas': [cid] if cid else [], 'name': (l['name'] or '')[:64]}
            if so and so in por_so and par:
                por_so[so]['costo'].append(entrada)
            else:
                sin_so.append(dict(entrada, tipo='costo', sos=[so] if so else []))
    return {'id': doc['id'], 'name': doc['name'], 'move_type': doc['move_type'], 'date': doc['date'],
            'total': doc['amount_total'], 'residual': doc['amount_residual'],
            'uuid': doc['l10n_mx_edi_cfdi_uuid'] or '',
            'forma': doc['l10n_mx_edi_payment_method_id'] and doc['l10n_mx_edi_payment_method_id'][0],
            'por_so': dict(por_so), 'sin_so': sin_so}


def fase_foto(odoo):
    ordenes = ordenes_grupo_a()
    docs = sorted({o['documento'] for o in ordenes.values()} | set(GLOBALES) | set(NC_A_CANCELAR))
    lote = set(docs)
    por_orden = {o['orden']: so for so, o in ordenes.items()}
    log.info(f"Grupo A: {len(ordenes)} SO en {len(docs)} documentos")
    foto = {'entorno': ENTORNO, 'tomada': B.hoy_cdmx().strftime('%Y-%m-%d %H:%M'), 'docs': {}}
    filas = []
    for i, nombre in enumerate(docs, 1):
        d = leer_doc(odoo, nombre)
        if not d:
            filas.append({'documento': nombre, 'estado_foto': 'NO_EXISTE'})
            continue
        f = foto_doc(odoo, d)
        concs, _ = conciliaciones_doc(odoo, d['id'], lote)
        for e in concs:
            if e['tipo'] == 'PAGO':
                e['so'] = so_del_cobro(e, set(f['por_so']), por_orden)
        f['conciliaciones'] = concs
        foto['docs'][nombre] = f
        filas.append({'documento': nombre, 'estado_doc': d['state'], 'fecha': d['date'], 'total': d['amount_total'],
                      'residual': d['amount_residual'], 'uuid': f['uuid'], 'sos': len(f['por_so']),
                      'lineas': sum(len(v['lineas']) for v in f['por_so'].values()),
                      'costos': sum(len(v['costo']) for v in f['por_so'].values()),
                      'sin_so': len(f['sin_so']), 'conciliaciones': texto_conciliaciones(concs),
                      'estado_foto': 'OK' if not f['sin_so'] else 'REVISAR'})
        if i % 10 == 0:
            log.info(f"  ...{i}/{len(docs)}")
    # Cada SO del grupo tiene que estar en su documento.
    for so, o in sorted(ordenes.items()):
        f = foto['docs'].get(o['documento'], {}).get('por_so', {}).get(so)
        if not f or not f['lineas']:
            filas.append({'documento': o['documento'], 'so': so, 'orden': o['orden'],
                          'estado_foto': 'REVISAR', 'notas': 'SO_SIN_LINEAS_EN_EL_DOCUMENTO'})
    ruta = B.ruta_salida(f'lote3_foto_{ENTORNO}', 'json')
    with open(ruta, 'w', encoding='utf-8') as fh:
        json.dump(foto, fh, ensure_ascii=False)
    csv = B.ruta_salida(f'lote3_foto_{ENTORNO}', 'csv')
    B.escribir_csv(csv, filas, ['documento', 'so', 'orden', 'estado_doc', 'fecha', 'total', 'residual', 'uuid',
                                'sos', 'lineas', 'costos', 'sin_so', 'conciliaciones', 'estado_foto', 'notas'])
    c = Counter((f.get('estado_foto'), f.get('notas') or '') for f in filas)
    for k, n in sorted(c.items()):
        log.info(f"   {k[0]:<10} {k[1]:<32} {n:>5}")
    for nombre, f in sorted(foto['docs'].items()):
        if f['conciliaciones']:
            log.info(f"   {nombre}: {texto_conciliaciones(f['conciliaciones'])}")
    log.info(f"Foto: {ruta}")
    log.info(f"CSV:  {csv}")


def cargar_foto():
    ruta = B.ultimo_archivo(f'lote3_foto_{ENTORNO}', 'json')
    if not ruta:
        sys.exit(f"No hay lote3_foto_{ENTORNO}_*.json: corre antes --fase foto (antes de cancelar)")
    log.info(f"Foto: {ruta}")
    with open(ruta, encoding='utf-8') as fh:
        return json.load(fh)


# =============================================================================
# CONCILIACIONES Y COBROS
# =============================================================================

def conciliaciones_doc(odoo, move_id, lote):
    """([conciliacion], [lineas de CxC del documento]), una por conciliacion
    parcial de la CxC. tipo: PAGO (un account.payment), DOC (otro documento del
    lote, como la NC RINV/2026/02185 con INV/2026/03617) u OTRA."""
    rec = odoo.execute_kw('account.move.line', 'search_read',
                          [[('move_id', '=', move_id), ('account_type', '=', 'asset_receivable')]],
                          {'fields': ['id', 'matched_debit_ids', 'matched_credit_ids']})
    propias = {l['id'] for l in rec}
    pids = sorted({p for l in rec for p in l['matched_debit_ids'] + l['matched_credit_ids']})
    if not pids:
        return [], sorted(propias)
    pares = []
    for p in odoo.execute_kw('account.partial.reconcile', 'read', [pids],
                             {'fields': ['debit_move_id', 'credit_move_id', 'amount']}):
        deb, cre = p['debit_move_id'][0], p['credit_move_id'][0]
        pares.append((p, cre if deb in propias else deb, deb if deb in propias else cre))
    contras = {c['id']: c for c in odoo.execute_kw(
        'account.move.line', 'read', [sorted({x[1] for x in pares})],
        {'fields': ['move_id', 'account_id', 'payment_id']})}
    movs = {m['id']: m for m in odoo.execute_kw(
        'account.move', 'read', [sorted({c['move_id'][0] for c in contras.values()})], {'fields': ['name']})}
    pagos = {}
    pago_ids = sorted({c['payment_id'][0] for c in contras.values() if c['payment_id']})
    if pago_ids:
        for pg in odoo.execute_kw('account.payment', 'read', [pago_ids],
                                  {'fields': ['name', 'state', 'amount', 'date', 'memo', 'journal_id', 'move_id',
                                              'outstanding_account_id', 'l10n_mx_edi_cfdi_uuid']}):
            pagos[pg['id']] = pg
    salida = []
    for p, cid, lid in pares:
        c = contras[cid]
        nombre = movs[c['move_id'][0]]['name']
        pg = pagos.get(c['payment_id'][0]) if c['payment_id'] else None
        e = {'partial': p['id'], 'linea_doc': lid, 'linea_contra': cid, 'importe': round(a_float(p['amount']), 2),
             'cuenta': c['account_id'][0], 'cuenta_nombre': c['account_id'][1], 'contra_doc': nombre,
             'tipo': 'PAGO' if pg else ('DOC' if nombre in lote else 'OTRA')}
        if pg:
            e.update(pago_id=pg['id'], pago=pg['name'], pago_estado=pg['state'], memo=pg['memo'] or '',
                     pago_importe=round(a_float(pg['amount']), 2), pago_fecha=str(pg['date'])[:10],
                     diario=pg['journal_id'][0], pago_uuid=pg['l10n_mx_edi_cfdi_uuid'] or '',
                     pago_move=pg['move_id'][0],
                     liquidez=pg['outstanding_account_id'] and pg['outstanding_account_id'][0])
        salida.append(e)
    return salida, sorted(propias)


def texto_conciliaciones(concs):
    return '; '.join(f"{e['tipo']} {e.get('pago') or e['contra_doc']} ${e['importe']:,.2f}"
                     + (f" -> {e.get('so')}" if e['tipo'] == 'PAGO' else '') for e in concs)


def so_del_cobro(e, sos_doc, por_orden):
    """SO a la que va el cobro: la unica del documento, o la de la orden del memo."""
    if len(sos_doc) == 1:
        return next(iter(sos_doc))
    m = re.search(r'\d{3}-\d{7}-\d{7}', e.get('memo') or '')
    so = por_orden.get(m.group(0)) if m else None
    return so if so in sos_doc else None


def modo_cobro(e, cxc):
    """CONCILIAR si la linea del pago esta en la CxC de la factura nueva; si no, REREGISTRAR."""
    return 'CONCILIAR' if e['cuenta'] == cxc else 'REREGISTRAR'


def plan_cobro(odoo, e, d, cxc, sos_lote):
    """None si el cobro se puede liberar del documento y poner en la factura de
    diciembre de su SO; si no, el motivo."""
    if not e.get('so'):
        return f"{e['pago']}: no se sabe a que SO del documento va (memo {e.get('memo')!r})"
    if e['so'] not in sos_lote:
        return f"{e['pago']}: su SO {e['so']} no se factura de nuevo en este lote"
    if e['pago_estado'] not in ('paid', 'in_process'):
        return f"{e['pago']} esta en {e['pago_estado']}"
    if e['pago_uuid']:
        return f"{e['pago']} esta timbrado (complemento de pago)"
    if not e['memo'].startswith('AMZ '):
        return f"{e['pago']} no es un cobro de Amazon (memo {e['memo']!r})"
    if modo_cobro(e, cxc) == 'CONCILIAR':
        return None
    # Otra CxC: el cobro se cancelara y se registrara contra la factura nueva.
    linea = odoo.execute_kw('account.move.line', 'read', [[e['linea_contra']]],
                            {'fields': ['matched_debit_ids', 'matched_credit_ids']})[0]
    if len(linea['matched_debit_ids'] + linea['matched_credit_ids']) != 1:
        return f"{e['pago']} esta aplicado a mas de un documento y esta en otra CxC ({e['cuenta_nombre']})"
    liq = odoo.execute_kw('account.move.line', 'search_read',
                          [[('move_id', '=', e['pago_move']), ('account_id', '=', e['liquidez'])]],
                          {'fields': ['reconciled', 'matched_debit_ids', 'matched_credit_ids']})
    if not liq or any(l['reconciled'] or l['matched_debit_ids'] or l['matched_credit_ids'] for l in liq):
        return f"{e['pago']}: su linea de banco esta conciliada; no se puede cancelar y registrar de nuevo"
    dif = round(e['pago_importe'] - e['importe'], 2)
    if abs(dif) > 0.005 and (abs(e['importe'] - a_float(d['amount_total'])) > 0.005 or abs(dif) > 1.0):
        return f"{e['pago']} por {e['pago_importe']:,.2f} y aplicado {e['importe']:,.2f}"
    return None


def revisar_doc(odoo, nombre, foto, lote, lock, cxc, sos_lote):
    """Revalida un documento a cancelar. r['fila']['resultado'] = OK si se puede."""
    f = foto['docs'].get(nombre)
    d = leer_doc(odoo, nombre)
    r = {'d': d, 'concs': [], 'rec': [], 'parejas': set(), 'cobros': [],
         'fila': {'documento': nombre, 'fecha': d and d['date'], 'total': d and d['amount_total'],
                  'residual': d and d['amount_residual']}}

    def fuera(motivo, resultado='REVISAR'):
        r['fila'].update(resultado=resultado, motivo=motivo)
        return r
    if not d or not f:
        return fuera('NO_EXISTE_O_SIN_FOTO')
    if d['state'] == 'cancel':
        return fuera('', 'YA_CANCELADO')
    if d['state'] != 'posted':
        return fuera(f"ESTADO_{d['state'].upper()}")
    if d['l10n_mx_edi_cfdi_uuid']:
        return fuera(f"TIENE_UUID: {d['l10n_mx_edi_cfdi_uuid']} (se cancela ante el SAT, no aqui)")
    if str(d['date']) <= lock:
        return fuera(f"PERIODO_CERRADO: el documento es del {d['date']} y el candado esta en {lock}")
    if f['sin_so']:
        return fuera(f"FOTO_INCOMPLETA: {len(f['sin_so'])} partidas sin SO; se perderian al cancelar")
    concs, rec = conciliaciones_doc(odoo, d['id'], lote)
    r['concs'], r['rec'] = concs, rec
    if not concs:
        if abs(a_float(d['amount_residual']) - a_float(d['amount_total'])) > 0.01:
            return fuera(f"SALDO_SIN_CONCILIACION: saldo {d['amount_residual']:,.2f} de {d['amount_total']:,.2f}")
        r['fila']['resultado'] = 'OK'
        return r
    if 'conciliaciones' not in f:
        return fuera('FOTO_SIN_CONCILIACIONES: la foto es anterior al 15-dic; toma la foto de nuevo')
    en_foto = {e['linea_contra']: e for e in f['conciliaciones']}
    nuevas = [e for e in concs if e['linea_contra'] not in en_foto
              or abs(en_foto[e['linea_contra']]['importe'] - e['importe']) > 0.01]
    if nuevas:
        return fuera(f"CONCILIACION_NUEVA_DESDE_LA_FOTO: {texto_conciliaciones(nuevas)}; toma la foto de nuevo")
    otras = [e for e in concs if e['tipo'] == 'OTRA']
    if otras:
        return fuera(f"CONCILIACION_NO_MOVIBLE: {texto_conciliaciones(otras)}")
    for e in concs:
        if e['tipo'] == 'DOC':
            r['parejas'].add(e['contra_doc'])
            continue
        e['so'] = en_foto[e['linea_contra']].get('so')
        motivo = plan_cobro(odoo, e, d, cxc, sos_lote)
        if motivo:
            return fuera(f"COBRO_NO_MOVIBLE: {motivo}")
        e['modo'] = modo_cobro(e, cxc)
        r['cobros'].append(e)
    r['fila'].update(conciliaciones=texto_conciliaciones(concs), cobros=len(r['cobros']),
                     importe_cobros=round(sum(e['importe'] for e in r['cobros']), 2), resultado='OK')
    return r


def ubicar_cobro(odoo, e, doc_id):
    """(estado, detalle) de un cobro de la foto: EN_EL_DOCUMENTO (sin tocar),
    MOVIDO (en la factura AUTOINV de su SO), LIBRE (desconciliado, sin factura
    nueva), COLGADO (conciliado con un documento cancelado), CANCELADO_SIN_REEMPLAZO
    u OTRO."""
    p = odoo.execute_kw('account.payment', 'read', [[e['pago_id']]], {'fields': ['state']})[0]
    if p['state'] in CANCELADO:
        vivos = odoo.execute_kw('account.payment', 'search_read',
                                [[('memo', '=', e['memo']), ('journal_id', '=', e['diario']),
                                  ('state', 'not in', list(CANCELADO))]],
                                {'fields': ['name', 'reconciled_invoice_ids']})
        facts = odoo.execute_kw('account.move', 'read', [sorted({i for v in vivos for i in v['reconciled_invoice_ids']})],
                                {'fields': ['name', 'ref', 'state']}) if vivos else []
        if any((x['ref'] or '').startswith(f"AUTOINV:{e['so']}") and x['state'] == 'posted' for x in facts):
            return 'MOVIDO', f"{e['pago']} -> {', '.join(v['name'] for v in vivos)} en {', '.join(x['name'] for x in facts)}"
        if vivos:
            return 'OTRO', f"{e['pago']} cancelado; vivo {', '.join(v['name'] for v in vivos)}"
        return 'CANCELADO_SIN_REEMPLAZO', f"{e['pago']} cancelado sin cobro vivo con su memo (03 lo reabre)"
    l = odoo.execute_kw('account.move.line', 'read', [[e['linea_contra']]],
                        {'fields': ['amount_residual', 'matched_debit_ids', 'matched_credit_ids']})[0]
    pids = l['matched_debit_ids'] + l['matched_credit_ids']
    movs = []
    if pids:
        otras = set()
        for p in odoo.execute_kw('account.partial.reconcile', 'read', [pids],
                                 {'fields': ['debit_move_id', 'credit_move_id']}):
            otras |= {p['debit_move_id'][0], p['credit_move_id'][0]} - {e['linea_contra']}
        ids = sorted({x['move_id'][0] for x in odoo.execute_kw('account.move.line', 'read', [sorted(otras)],
                                                               {'fields': ['move_id']})})
        movs = odoo.execute_kw('account.move', 'read', [ids], {'fields': ['name', 'ref', 'state']})
    if any(m['state'] == 'cancel' for m in movs):
        return 'COLGADO', f"{e['pago']} conciliado con {', '.join(m['name'] for m in movs if m['state'] == 'cancel')} (cancelado)"
    if any(m['id'] == doc_id for m in movs):
        return 'EN_EL_DOCUMENTO', f"{e['pago']} sigue en el documento original"
    if any((m['ref'] or '').startswith(f"AUTOINV:{e['so']}") and m['state'] == 'posted' for m in movs):
        return 'MOVIDO', f"{e['pago']} en {', '.join(m['name'] for m in movs)}"
    if abs(a_float(l['amount_residual'])) >= e['importe'] - 0.01:
        return 'LIBRE', f"{e['pago']} desconciliado, sin factura nueva todavia ({e['so']})"
    return 'OTRO', f"{e['pago']} conciliado con {', '.join(m['name'] for m in movs) or '?'}"


def guarda_cobros(odoo, foto):
    """Donde esta cada cobro de la foto. Escribe el CSV y avisa si alguno quedo
    LIBRE, COLGADO, CANCELADO_SIN_REEMPLAZO u OTRO."""
    filas = []
    for nombre, f in sorted(foto['docs'].items()):
        for e in f.get('conciliaciones') or []:
            if e['tipo'] != 'PAGO':
                continue
            try:
                estado, detalle = ubicar_cobro(odoo, e, f['id'])
            except Exception as ex:
                estado, detalle = 'ERROR', str(ex)[:150]
            filas.append({'documento': nombre, 'so': e.get('so'), 'pago': e['pago'], 'memo': e['memo'],
                          'importe': e['importe'], 'cuenta': e['cuenta_nombre'], 'estado': estado, 'detalle': detalle})
    if not filas:
        log.info("Guarda de cobros: la foto no tiene cobros")
        return
    ruta = B.ruta_salida(f'lote3_cobros_{ENTORNO}', 'csv')
    B.escribir_csv(ruta, filas, ['documento', 'so', 'pago', 'memo', 'importe', 'cuenta', 'estado', 'detalle'])
    c = defaultdict(lambda: [0, 0.0])
    for x in filas:
        c[x['estado']][0] += 1
        c[x['estado']][1] += x['importe']
    log.info(f"Guarda de cobros ({len(filas)} de la foto por ${sum(x['importe'] for x in filas):,.2f}):")
    for k, (n, imp) in sorted(c.items()):
        log.info(f"   {k:<24} {n:>4} ${imp:>13,.2f}")
    for x in filas:
        if x['estado'] not in ('EN_EL_DOCUMENTO', 'MOVIDO'):
            (log.info if x['estado'] == 'LIBRE' else log.error)(
                f"   {x['estado']}: {x['documento']} {x['detalle']}"
                + (" -> correr --fase facturas" if x['estado'] == 'LIBRE' else ''))
    log.info(f"CSV cobros: {ruta}")


# =============================================================================
# FASE CANCELAR
# =============================================================================

def fase_cancelar(odoo, foto):
    lock = candado(odoo)
    cxc = get_account_id(odoo, CXC_AMAZON)
    lote = set(foto['docs'])
    sos_lote = set(ordenes_grupo_a())
    docs = NC_A_CANCELAR + [d for d in sorted(foto['docs']) if d not in NC_A_CANCELAR]
    # Se revisan todos, aun con --solo: una pareja se cancela completa o no se toca.
    rev = {n: revisar_doc(odoo, n, foto, lote, lock, cxc, sos_lote) for n in docs}
    cambio = True
    while cambio:
        cambio = False
        for n, r in rev.items():
            if r['fila'].get('resultado') != 'OK':
                continue
            malas = sorted(p for p in r['parejas'] if (rev.get(p) or {}).get('fila', {}).get('resultado') != 'OK')
            if malas:
                r['fila'].update(resultado='REVISAR', motivo=f"PAREJA_EN_REVISAR: {', '.join(malas)}")
                cambio = True
    filas = []
    for n in docs:
        if SOLO and n not in SOLO:
            continue
        r = rev[n]
        fila = r['fila']
        filas.append(fila)
        if fila['resultado'] != 'OK':
            continue
        notas = []
        if r['parejas']:
            notas.append(f"se desconcilia de {', '.join(sorted(r['parejas']))}")
        if r['cobros']:
            notas.append(f"COBRO_A_MOVER: {texto_conciliaciones(r['cobros'])}")
        if not APLICAR:
            fila.update(resultado='SE_CANCELARIA', motivo='; '.join(notas))
            continue
        # Revalidacion justo antes de escribir (fail-closed).
        try:
            r = revisar_doc(odoo, n, foto, lote, lock, cxc, sos_lote)
        except Exception as e:
            fila.update(resultado='REVISAR', motivo=f"NO_SE_PUDO_REVALIDAR: {str(e)[:150]}")
            continue
        if r['fila']['resultado'] != 'OK':
            fila.update(resultado=r['fila']['resultado'] if r['fila']['resultado'] == 'YA_CANCELADO' else 'REVISAR',
                        motivo=r['fila'].get('motivo'))
            continue
        if r['parejas'] and r['d']['move_type'] != 'out_refund':
            fila.update(resultado='REVISAR',
                        motivo=f"PAREJA_SIN_CANCELAR: cancela antes {', '.join(sorted(r['parejas']))}")
            continue
        fila.update({k: v for k, v in r['fila'].items() if k in ('conciliaciones', 'cobros', 'importe_cobros')})
        cancelar_doc(odoo, n, r, fila)
        log.info(f"{n}: {fila['resultado']} {fila.get('motivo') or ''}")
    return filas, ['documento', 'fecha', 'total', 'residual', 'conciliaciones', 'cobros', 'importe_cobros',
                   'resultado', 'motivo']


def cancelar_doc(odoo, nombre, r, fila):
    """Desconcilia (si hace falta), confirma leyendo y cancela."""
    d = r['d']
    if r['concs']:
        try:
            ejecutar_sin_retorno(odoo, 'account.move.line', 'remove_move_reconcile', r['rec'])
        except OdooWriteUncertain as e:
            log.warning(f"{nombre}: respuesta incierta al desconciliar ({e}); se confirma leyendo")
        quedan, _ = conciliaciones_doc(odoo, d['id'], set())
        if quedan:
            fila.update(resultado='REVISAR',
                        motivo=f"NO_SE_DESCONCILIO: siguen {texto_conciliaciones(quedan)}; no se cancelo")
            return
        for e in r['cobros']:
            l = odoo.execute_kw('account.move.line', 'read', [[e['linea_contra']]],
                                {'fields': ['amount_residual']})[0]
            if abs(a_float(l['amount_residual'])) < e['importe'] - 0.01:
                fila.update(resultado='REVISAR', motivo=(f"COBRO_NO_QUEDO_LIBRE: {e['pago']} saldo "
                                                         f"{l['amount_residual']}; no se cancelo"))
                return
    try:
        ejecutar_sin_retorno(odoo, 'account.move', 'button_draft', [d['id']])
        ejecutar_sin_retorno(odoo, 'account.move', 'button_cancel', [d['id']])
    except Exception as e:
        log.warning(f"{nombre}: error al cancelar, se verifica leyendo: {e}")
    final = leer_doc(odoo, nombre)
    libres = (f"COBRO_LIBERADO: {texto_conciliaciones(r['cobros'])} (pasa a la factura de diciembre en "
              f"--fase facturas)") if r['cobros'] else ''
    if final['state'] == 'cancel':
        fila.update(resultado='CANCELADO', motivo=libres)
    else:
        fila.update(resultado='REVISAR', motivo=f"QUEDO_EN_{final['state'].upper()}" + (f"; {libres}" if libres else ''))


# =============================================================================
# FASE FACTURAS (grupo A)
# =============================================================================

def otras_facturas(odoo, so, excluir_ids):
    """Facturas vivas de la SO, salvo el documento que se cancela. Si la consulta
    falla, la excepcion sube: fail-closed."""
    s = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so)]],
                        {'fields': ['id', 'invoice_ids', 'team_id'], 'limit': 1})
    ligadas = s[0]['invoice_ids'] if s else []
    vivas = odoo.execute_kw('account.move', 'search_read', [[
        '&', '&', ('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'),
        '|', '|', ('invoice_origin', '=', so), ('ref', '=like', f'AUTOINV:{so}%'), ('id', 'in', ligadas)]],
        {'fields': ['id', 'name', 'state', 'ref']})
    return (s[0] if s else None), [v for v in vivas if v['id'] not in excluir_ids]


def comandos_factura(lineas, orden, so):
    sufijo = f" | Orden Amazon {orden} | {so}"
    cmds = []
    for l in lineas:
        nombre = l['name'] or ''
        v = {'product_id': l['product_id'], 'quantity': l['quantity'], 'price_unit': l['price_unit'],
             'discount': l['discount'] or 0.0, 'name': nombre if sufijo in nombre else nombre + sufijo,
             'tax_ids': [(6, 0, l['tax_ids'])], 'sale_line_ids': [(6, 0, l['sale_line_ids'])]}
        if l.get('product_uom_id'):
            v['product_uom_id'] = l['product_uom_id']
        cmds.append((0, 0, v))
    return cmds


def comandos_costo(costo):
    cmds = []
    for c in costo:
        comun = {'display_type': 'cogs', 'product_id': c['product_id'], 'quantity': c['quantity'],
                 'name': c['name'], 'partner_id': PARTNER_PG}
        cmds += [(0, 0, dict(comun, account_id=c['cuenta_puente'], debit=0, credit=c['importe'])),
                 (0, 0, dict(comun, account_id=c['cuenta_gasto'], debit=c['importe'], credit=0))]
    return cmds


def conciliar_costo(odoo, inv_id, costo):
    """Concilia la partida puente nueva con la misma salida que tenia la cancelada."""
    if not costo:
        return 'SIN_COSTO'
    nuevas = odoo.execute_kw('account.move.line', 'search_read',
                             [[('move_id', '=', inv_id), ('display_type', '=', 'cogs'), ('credit', '>', 0)]],
                             {'fields': ['id', 'product_id', 'credit', 'account_id', 'reconciled']})
    hechas, ocupadas, usadas = 0, 0, set()
    for c in costo:
        n = next((x for x in nuevas if x['id'] not in usadas and x['product_id']
                  and x['product_id'][0] == c['product_id'] and abs(x['credit'] - c['importe']) < 0.005), None)
        if not n:
            continue
        usadas.add(n['id'])
        if n['reconciled']:
            continue   # Odoo ya la concilio con la salida al publicar (liga a la SO)
        libres = [x['id'] for x in odoo.execute_kw('account.move.line', 'read', [c['contrapartidas']],
                                                   {'fields': ['reconciled', 'account_id']})
                  if not x['reconciled'] and x['account_id'][0] == c['cuenta_puente']]
        if not libres:
            ocupadas += 1
            continue
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', [n['id']] + libres)
        hechas += 1
    final = odoo.execute_kw('account.move.line', 'read', [list(usadas)], {'fields': ['reconciled']}) if usadas else []
    ok = sum(1 for x in final if x['reconciled'])
    estado = 'CONCILIADO' if ok == len(costo) else ('PARCIAL' if ok else 'SIN_CONCILIAR')
    return f"{estado} {ok}/{len(costo)}" + (f" ({ocupadas} salidas ya conciliadas con otro documento)"
                                            if ocupadas else '')


def cobros_por_so(foto):
    """{so: [cobro]} de la foto: los cobros que se liberan al cancelar y van a la
    factura de diciembre de su SO."""
    salida = defaultdict(list)
    for nombre, f in foto['docs'].items():
        for e in f.get('conciliaciones') or []:
            if e['tipo'] == 'PAGO' and e.get('so'):
                salida[e['so']].append(dict(e, documento=nombre))
    return salida


def conciliado_entre(odoo, linea_a, linea_b):
    """Importe ya conciliado entre dos lineas."""
    p = odoo.execute_kw('account.partial.reconcile', 'search_read', [[
        '|', '&', ('debit_move_id', '=', linea_a), ('credit_move_id', '=', linea_b),
        '&', ('debit_move_id', '=', linea_b), ('credit_move_id', '=', linea_a)]], {'fields': ['amount']})
    return round(sum(a_float(x['amount']) for x in p), 2)


def colocar_cobro(odoo, inv_id, e, cxc):
    """Pone en la factura nueva el cobro que se libero al cancelar el documento.
    (ok, texto). Todo se confirma leyendo; si algo no cuadra, no se fuerza."""
    rec = odoo.execute_kw('account.move.line', 'search_read',
                          [[('move_id', '=', inv_id), ('account_type', '=', 'asset_receivable')]],
                          {'fields': ['id', 'account_id']})
    if len(rec) != 1:
        return False, f"COBRO_PENDIENTE {e['pago']}: la factura nueva tiene {len(rec)} lineas de CxC"
    inv_l = rec[0]['id']
    if modo_cobro(e, cxc) == 'CONCILIAR':
        hecho = conciliado_entre(odoo, inv_l, e['linea_contra'])
        if hecho:
            return True, f"COBRO_MOVIDO {e['pago']} ${hecho:,.2f} (ya estaba conciliado)"
        l = odoo.execute_kw('account.move.line', 'read', [[e['linea_contra']]],
                            {'fields': ['amount_residual', 'reconciled', 'account_id']})[0]
        if l['account_id'][0] != rec[0]['account_id'][0]:
            return False, f"COBRO_PENDIENTE {e['pago']}: esta en {l['account_id'][1]} y la factura en {rec[0]['account_id'][1]}"
        if l['reconciled'] or abs(a_float(l['amount_residual'])) < e['importe'] - 0.01:
            return False, f"COBRO_PENDIENTE {e['pago']}: ya no esta libre (saldo {l['amount_residual']})"
        try:
            ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', [inv_l, e['linea_contra']])
        except OdooWriteUncertain as ex:
            log.warning(f"{e['pago']}: respuesta incierta al conciliar ({ex}); se confirma leyendo")
        hecho = conciliado_entre(odoo, inv_l, e['linea_contra'])
        if abs(hecho - e['importe']) > 0.01:
            return False, f"COBRO_PENDIENTE {e['pago']}: se concilio {hecho:,.2f} de {e['importe']:,.2f}"
        return True, f"COBRO_MOVIDO {e['pago']} ${hecho:,.2f} (conciliado)"

    # REREGISTRAR: el cobro esta en otra CxC; se cancela y se registra igual contra la factura nueva.
    def vivos():
        return odoo.execute_kw('account.payment', 'search_read',
                               [[('memo', '=', e['memo']), ('journal_id', '=', e['diario']),
                                 ('state', 'not in', list(CANCELADO))]],
                               {'fields': ['id', 'name', 'reconciled_invoice_ids']})
    ya = [v for v in vivos() if inv_id in v['reconciled_invoice_ids']]
    if ya:
        return True, f"COBRO_MOVIDO {e['pago']} -> {ya[0]['name']} ${e['pago_importe']:,.2f} (ya estaba)"
    p = odoo.execute_kw('account.payment', 'read', [[e['pago_id']]], {'fields': ['state']})[0]
    if p['state'] not in CANCELADO:
        l = odoo.execute_kw('account.move.line', 'read', [[e['linea_contra']]],
                            {'fields': ['amount_residual', 'reconciled']})[0]
        if l['reconciled'] or abs(a_float(l['amount_residual'])) < e['importe'] - 0.01:
            return False, f"COBRO_PENDIENTE {e['pago']}: ya no esta libre (saldo {l['amount_residual']})"
        liq = odoo.execute_kw('account.move.line', 'search_read',
                              [[('move_id', '=', e['pago_move']), ('account_id', '=', e['liquidez'])]],
                              {'fields': ['reconciled', 'matched_debit_ids', 'matched_credit_ids']})
        if not liq or any(x['reconciled'] or x['matched_debit_ids'] or x['matched_credit_ids'] for x in liq):
            return False, f"COBRO_PENDIENTE {e['pago']}: su linea de banco se concilio; moverlo a mano"
        otros = [v for v in vivos() if v['id'] != e['pago_id']]
        if otros:
            return False, f"COBRO_PENDIENTE {e['pago']}: hay otro cobro vivo con su memo ({otros[0]['name']})"
        try:
            ejecutar_sin_retorno(odoo, 'account.payment', 'action_draft', [e['pago_id']])
            ejecutar_sin_retorno(odoo, 'account.payment', 'action_cancel', [e['pago_id']])
        except OdooWriteUncertain as ex:
            log.warning(f"{e['pago']}: respuesta incierta al cancelar ({ex}); se confirma leyendo")
        estado = odoo.execute_kw('account.payment', 'read', [[e['pago_id']]], {'fields': ['state']})[0]['state']
        if estado not in CANCELADO:
            return False, f"COBRO_PENDIENTE {e['pago']}: quedo en {estado}; no se registro otro"
    elif vivos():
        return False, f"COBRO_PENDIENTE {e['pago']}: cancelado y con otro cobro vivo con su memo fuera de la factura"
    saldo = a_float(odoo.execute_kw('account.move', 'read', [[inv_id]], {'fields': ['amount_residual']})[0]['amount_residual'])
    ctx = {'active_model': 'account.move', 'active_ids': [inv_id]}
    vals = {'journal_id': e['diario'], 'amount': e['pago_importe'], 'payment_date': e['pago_fecha'],
            'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA, 'communication': e['memo']}
    if abs(e['pago_importe'] - e['importe']) > 0.005 and abs(saldo - e['pago_importe']) <= 1.0:
        vals.update(payment_difference_handling='reconcile',
                    writeoff_account_id=get_account_id(odoo, CUENTA_REDONDEO),
                    writeoff_label=f"Redondeo Amazon {e['memo'][4:]}")
    try:
        wiz = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': ctx})
        odoo.execute_kw('account.payment.register', 'action_create_payments', [[wiz]], {'context': ctx})
    except OdooWriteUncertain as ex:
        log.warning(f"{e['pago']}: respuesta incierta al registrar ({ex}); se confirma leyendo")
    except xmlrpc.client.Fault as ex:
        return False, (f"COBRO_PENDIENTE {e['pago']} cancelado y Odoo rechazo registrarlo: {str(ex)[:150]}. "
                       f"03 lo reabre por su memo")
    nuevo = [v for v in vivos() if inv_id in v['reconciled_invoice_ids']]
    if not nuevo:
        return False, f"COBRO_PENDIENTE {e['pago']} cancelado y no se ve el nuevo en la factura; 03 lo reabre por su memo"
    return True, f"COBRO_MOVIDO {e['pago']} -> {nuevo[0]['name']} ${e['pago_importe']:,.2f} (registrado de nuevo)"


def mover_cobros(odoo, fila, inv_id, cobros, cxc):
    textos, todo = [], True
    for e in cobros:
        try:
            ok, texto = colocar_cobro(odoo, inv_id, e, cxc)
        except Exception as ex:
            ok, texto = False, f"COBRO_PENDIENTE {e['pago']}: ERROR {str(ex)[:150]}"
        todo &= ok
        textos.append(texto)
        if ok:
            try:
                odoo.execute_kw('account.move', 'message_post', [[inv_id]], {
                    'body': (f"Cobro de Amazon {e['memo']} movido desde {e['documento']}, cancelado en Odoo "
                             f"(barrido historico de Amazon, lote 3, dic-2026): {texto}."),
                    'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
            except Exception as ex:
                log.warning(f"chatter del cobro {e['pago']}: {ex}")
    fila['cobro'] = '; '.join(textos)
    if not todo:
        log.error(f"{fila['so']}: {fila['cobro']}")


def fase_facturas(odoo, foto):
    if not FECHA.startswith('2026-12'):
        sys.exit(f"--fecha {FECHA}: el lote 3 va con fecha de diciembre de 2026")
    lock = candado(odoo)
    if FECHA <= lock:
        sys.exit(f"PERIODO_CERRADO: candado en {lock}")
    cxc = get_account_id(odoo, CXC_AMAZON)
    team = odoo.execute_kw('crm.team', 'search', [[('name', '=', 'Team_Amazon')]], {'limit': 1})
    ordenes = ordenes_grupo_a()
    sos = sorted(so for so in ordenes if not SOLO or so in SOLO)
    if LIMITE is not None:
        sos = sos[:LIMITE]
    previa = set()
    if APLICAR:
        ruta = B.ultimo_archivo(f'lote3_facturas_{ENTORNO}_simulacion', 'csv')
        if not ruta:
            sys.exit("--aplicar necesita una simulacion previa")
        previa = {r['so'] for r in B.leer_csv(ruta) if r['resultado'] == 'SE_FACTURARIA'}
    estado_doc = {}
    cobros = cobros_por_so(foto)
    filas = []
    for i, so in enumerate(sos, 1):
        o = ordenes[so]
        f = foto['docs'].get(o['documento'], {})
        datos = f.get('por_so', {}).get(so)
        fila = {'so': so, 'orden_amazon': o['orden'], 'documento': o['documento']}
        filas.append(fila)
        if not datos or not datos['lineas']:
            fila.update(resultado='REVISAR', motivo='SIN_FOTO: la SO no esta en la foto del documento')
            continue
        total = round(sum(a_float(l['price_total']) for l in datos['lineas']), 2)
        fila.update(total=total, lineas=len(datos['lineas']), costos=len(datos['costo']),
                    neto_amazon=o['neto_amazon'])
        if o['documento'] not in estado_doc:
            d = leer_doc(odoo, o['documento'])
            estado_doc[o['documento']] = d and d['state']
        if estado_doc[o['documento']] != 'cancel' and not (SIN_CANCELAR and ENTORNO != 'prod'):
            fila.update(resultado='ESPERA_CANCELACION', motivo=f"{o['documento']} esta en {estado_doc[o['documento']]}")
            continue
        if any(c['cuenta_gasto'] is None for c in datos['costo']):
            fila.update(resultado='REVISAR', motivo='COSTO_SIN_PAREJA')
            continue
        try:
            s, otras = otras_facturas(odoo, so, {f.get('id')})
        except Exception as e:
            fila.update(resultado='REVISAR', motivo=f"NO_SE_PUDO_REVALIDAR: {str(e)[:150]}")
            continue
        if otras:
            fila.update(resultado='YA_FACTURADA', motivo=', '.join(v['name'] or str(v['id']) for v in otras))
            if cobros.get(so):
                # Reintento: la factura de diciembre ya existe (corrida anterior) y el cobro sigue libre.
                propia = [v for v in otras if v['ref'] == f'AUTOINV:{so}']
                if len(otras) == 1 and propia and propia[0]['state'] == 'posted':
                    if APLICAR:
                        mover_cobros(odoo, fila, propia[0]['id'], cobros[so], cxc)
                    else:
                        fila['cobro'] = f"SE_MOVERIA a {propia[0]['name']}: {texto_conciliaciones(cobros[so])}"
                else:
                    fila['cobro'] = (f"COBRO_PENDIENTE: la SO tiene otra factura; mover a mano "
                                     f"{texto_conciliaciones(cobros[so])}")
            continue
        if not APLICAR:
            fila['resultado'] = 'SE_FACTURARIA'
            if cobros.get(so):
                fila['cobro'] = f"SE_MOVERIA: {texto_conciliaciones(cobros[so])}"
            continue
        if so not in previa:
            fila.update(resultado='REVISAR', motivo='CAMBIO_DESDE_LA_SIMULACION')
            continue
        inv_id = crear_factura(odoo, fila, so, o, f, datos, total, s, cxc, team)
        if inv_id and cobros.get(so):
            mover_cobros(odoo, fila, inv_id, cobros[so], cxc)
        log.info(f"{so}: {fila['resultado']} {fila.get('factura') or ''} {fila.get('motivo') or ''} "
                 f"{fila.get('cobro') or ''}")
        if i % 25 == 0:
            log.info(f"  ...{i}/{len(sos)}")
    return filas, ['so', 'orden_amazon', 'documento', 'total', 'neto_amazon', 'lineas', 'costos', 'resultado',
                   'motivo', 'factura', 'estado_factura', 'total_factura', 'lineas_costo', 'costo_conciliado',
                   'cobro']


def crear_factura(odoo, fila, so, o, f, datos, total, s, cxc, team):
    """Crea, publica y concilia el costo. Devuelve el id si quedo FACTURADA."""
    ref = f'AUTOINV:{so}'
    vals = {'ref': ref, 'move_type': 'out_invoice', 'partner_id': PARTNER_PG, 'invoice_origin': so,
            'invoice_date': FECHA, 'date': FECHA, 'invoice_line_ids': comandos_factura(datos['lineas'], o['orden'], so),
            'l10n_mx_edi_usage': 'S01', 'l10n_mx_edi_payment_policy': 'PUE', 'invoice_payment_term_id': 1,
            'team_id': (s['team_id'][0] if s and s['team_id'] else (team[0] if team else False))}
    if f.get('forma'):
        vals['l10n_mx_edi_payment_method_id'] = f['forma']
    try:
        inv_id = odoo.execute_kw('account.move', 'create', [vals])
    except OdooWriteUncertain as e:
        h = odoo.execute_kw('account.move', 'search', [[('ref', '=', ref), ('state', '!=', 'cancel')]])
        if not h:
            fila.update(resultado='ERROR', motivo=f"WRITE_UNCERTAIN en create sin factura: {e}")
            return
        inv_id = h[0]
    except xmlrpc.client.Fault as e:
        fila.update(resultado='ERROR', motivo=f"Odoo rechazo el create: {str(e)[:200]}")
        return

    def borrar(motivo):
        try:
            odoo.execute_kw('account.move', 'unlink', [[inv_id]])
        except Exception as e:
            motivo += f" | no se pudo borrar el borrador {inv_id}: {e}"
        fila.update(resultado='REVISAR', motivo=motivo)

    rec = odoo.execute_kw('account.move.line', 'search', [[('move_id', '=', inv_id),
                                                           ('account_type', '=', 'asset_receivable')]])
    try:
        odoo.execute_kw('account.move', 'write',
                        [[inv_id], {'line_ids': [(1, i, {'account_id': cxc}) for i in rec]
                                    + comandos_costo(datos['costo'])}],
                        {'context': {'tracking_disable': True}})
    except (OdooWriteUncertain, xmlrpc.client.Fault) as e:
        log.warning(f"{so}: write de CxC/costo incierto o rechazado: {e}")
    m = odoo.execute_kw('account.move', 'read', [[inv_id]], {'fields': ['amount_total']})[0]
    cxc_ok = all(x['account_id'][0] == cxc for x in odoo.execute_kw(
        'account.move.line', 'read', [rec], {'fields': ['account_id']}))
    n_costo = odoo.execute_kw('account.move.line', 'search_count', [[('move_id', '=', inv_id),
                                                                     ('display_type', '=', 'cogs')]])
    if abs(a_float(m['amount_total']) - total) > 0.02 or not cxc_ok or n_costo != 2 * len(datos['costo']):
        borrar(f"BORRADOR_NO_CUADRA: total {a_float(m['amount_total']):,.2f} vs {total:,.2f}, CxC "
               f"{'ok' if cxc_ok else 'mal'}, costo {n_costo}/{2 * len(datos['costo'])}; se borro")
        return
    try:
        odoo.execute_kw('account.move', 'action_post', [[inv_id]], {'context': {'move_reverse_cancel': True}})
    except OdooWriteUncertain as e:
        log.warning(f"{so}: post incierto, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        borrar(f"POST_RECHAZADO: {str(e)[:200]}")
        return
    m = odoo.execute_kw('account.move', 'read', [[inv_id]], {'fields': ['name', 'state', 'amount_total']})[0]
    fila.update(factura=m['name'], estado_factura=m['state'], total_factura=a_float(m['amount_total']),
                lineas_costo=odoo.execute_kw('account.move.line', 'search_count',
                                             [[('move_id', '=', inv_id), ('display_type', '=', 'cogs')]]))
    if m['state'] != 'posted':
        fila.update(resultado='REVISAR', motivo='NO_SE_PUBLICO')
        return
    try:
        fila['costo_conciliado'] = conciliar_costo(odoo, inv_id, datos['costo'])
    except Exception as e:
        fila['costo_conciliado'] = f"ERROR: {str(e)[:150]}"
    fila['resultado'] = 'FACTURADA'
    texto = (f"Barrido historico Amazon (dic-2026), lote 3, global A. Factura de diciembre de {so} "
             f"(orden {o['orden']}): sustituye a {o['documento']}, publicada sin timbre y cancelada en Odoo. "
             f"Mismas lineas y mismo costo que el documento cancelado ({fila['costo_conciliado']}). "
             f"Se timbra dentro de la global A de diciembre.")
    try:
        odoo.execute_kw('account.move', 'message_post', [[inv_id]],
                        {'body': texto, 'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
    except Exception as e:
        log.warning(f"{so}: no se pudo anotar el chatter: {e}")
    return inv_id


# =============================================================================

def main():
    validar_entorno()
    if FASE not in ('foto', 'cancelar', 'facturas', 'cobros'):
        sys.exit("Uso: 33_lote3_globales.py --fase foto|cancelar|facturas|cobros [--aplicar]")
    if SIN_CANCELAR and ENTORNO == 'prod':
        sys.exit("--prueba-sin-cancelar es solo para staging")
    odoo_rw = OdooModelProxy(timeout=600)
    lectura = B.SoloLectura(odoo_rw)
    if FASE == 'foto':
        return fase_foto(lectura)
    foto = cargar_foto()
    if FASE == 'cobros':
        return guarda_cobros(lectura, foto)
    odoo = odoo_rw if APLICAR else lectura
    filas, columnas = fase_cancelar(odoo, foto) if FASE == 'cancelar' else fase_facturas(odoo, foto)
    pasada = 'aplicar' if APLICAR else 'simulacion'
    ruta = B.ruta_salida(f'lote3_{FASE}_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, filas, columnas)
    log.info('')
    log.info(f"=== 33 lote 3, {FASE} ({pasada}, {ENTORNO}) ===")
    c = defaultdict(lambda: [0, 0.0])
    for f in filas:
        k = c[(f.get('resultado') or '', clave_motivo(f.get('motivo')))]
        k[0] += 1
        k[1] += B.a_num(f.get('total'))
    for (r, m), (n, imp) in sorted(c.items()):
        log.info(f"   {r:<20} {m:<26} {n:>5} ${imp:>15,.2f}")
    cob = defaultdict(lambda: [0, 0.0])
    for f in filas:
        for t in (f.get('cobro') or '').split('; '):
            if t:
                cob[clave_motivo(t)][0] += 1
                m = re.search(r'\$([\d,]+\.\d{2})', t)
                cob[clave_motivo(t)][1] += float(m.group(1).replace(',', '')) if m else 0.0
    for k, (n, imp) in sorted(cob.items()):
        log.info(f"   cobros {k:<20} {n:>5} ${imp:>15,.2f}")
    log.info(f"CSV: {ruta}")
    log.info('')
    guarda_cobros(lectura, foto)


def clave_motivo(motivo):
    m = re.match(r'[A-Z][A-Z0-9_]{3,}', motivo or '')
    return m.group(0)[:26] if m else ''


if __name__ == '__main__':
    main()
