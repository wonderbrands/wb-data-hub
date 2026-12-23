"""
39_lote3_global_b.py -- Lote 3 del barrido historico de Amazon, global B: una
factura de diciembre por SO de lo que Amazon cobro y nunca se facturo. Esas
facturas no se timbran una por una: forman la global B de diciembre (40).

CRITERIOS (Jero, 10-dic, puntos 2 y 8; PLAN_BARRIDO.md, criterio 11):
  - Entran las 860 SO sin documento (FALTA_FACTURAR), las 46 facturadas de
    menos (FACTURADO_DE_MENOS), el envio no facturado (ENVIO_NO_FACTURADO, 571)
    y las SO que Yuju creo despues de la base (listas del 9-dic).
  - Se factura por lo que COBRO Amazon, no por la SO. Una orden con cobro neto
    cero (Business con reembolso total) no entra.
  - Se excluye lo que ya se facturo: revalidacion fail-closed justo antes de
    crear (ref AUTOINV:<SO>..., facturas vivas de la SO).
  - Publico en general, CxC 105.01.006, impuesto 14, fecha de diciembre, uso
    S01, PUE. Cada linea lleva la orden de Amazon y la SO en la descripcion.

TIPOS DE FACTURA:
  COMPLETA (FALTA_FACTURAR y Yuju), ref AUTOINV:<SO>
    - SO de Odoo 18: lineas pendientes de la SO, ligadas (sale_line_ids). Si lo
      cobrado es menos que la SO, solo las piezas que lo cuadran; si no cuadra,
      REVISAR. SO en borrador o cancelada: lineas sin ligar (no se confirma una
      SO de hace meses: crearia una entrega nueva).
    - SO de Odoo 15: lineas de la SO de Odoo 15 (solo lectura), producto de
      Odoo 18 por SKU, sin ligar.
  ENVIO (ENVIO_NO_FACTURADO), ref AUTOINV:<SO>:ENVIO
    - Una linea C-ENVIO por lo cobrado. En SO de Odoo 18 se liga despues de
      publicar, como 01 (ligar_envio_a_so).
  DIFERENCIA (FACTURADO_DE_MENOS), ref AUTOINV:<SO>:DIF
    - Una linea por la diferencia, con el producto principal de la orden, sin
      ligar ni costo (es precio, no piezas). Va a la auditoria.

COSTO:
  - SO de Odoo 18 con salida hecha: la factura lleva el costo DE ESA SALIDA (la
    partida puente que la salida dejo abierta, 107.05.001 o 205.06.003, contra
    501.01.001) y se concilia con ella. Se publica con move_reverse_cancel para
    que Odoo no lo recalcule al costo de hoy. Es la misma mecanica de la global A.
  - SO de Odoo 18 sin salida hecha: Odoo pone el costo al publicar (205.06.003,
    como 01) y se concilia cuando salga.
  - Unas lineas con salida y otras sin: REVISAR.
  - Odoo 15, envio y diferencia: sin costo en Odoo 18 (la salida de Odoo 15 esta
    en Odoo 15).

FASES: simulacion (sin --aplicar, solo lectura) y --aplicar (solo lo que la
ultima simulacion dejo en SE_FACTURARIA). No timbra.

Uso (lo corre Sergio con el .env de produccion, despues de las facturas de la global A):
    $env:AMZ_ENTORNO = 'prod'
    & $py 39_lote3_global_b.py                       # simulacion
    & $py 39_lote3_global_b.py --aplicar --limite 1
    & $py 39_lote3_global_b.py --aplicar

  --limite N   N SO
  --solo A,B   esas SO
  --tipo T     solo COMPLETA, ENVIO o DIFERENCIA
  --fecha      fecha de las facturas (por omision hoy en CDMX; debe ser de dic-2026)

Salida (barrido_dic/, no versionar): lote3_global_b_<entorno>_<simulacion|aplicar>_*.csv
"""
import os
import re
import sys
import csv
import logging
import importlib.util
import xmlrpc.client
from collections import defaultdict

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('39_global_b')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy, OdooWriteUncertain,  # noqa: E402
                         get_db_connection, get_account_id, ejecutar_sin_retorno, a_float)
import _barrido_dic as B  # noqa: E402


def _arg(nombre):
    return sys.argv[sys.argv.index(nombre) + 1] if nombre in sys.argv else None


APLICAR = '--aplicar' in sys.argv
LIMITE = int(_arg('--limite')) if _arg('--limite') else None
SOLO = set(_arg('--solo').split(',')) if _arg('--solo') else None
TIPO = _arg('--tipo')
FECHA = _arg('--fecha') or B.hoy_cdmx().strftime('%Y-%m-%d')
PARTNER_PG = 13436
CXC_AMAZON = '105.01.006'
CUENTA_COSTO = '501.01.001'
FORMA_PAGO = 3          # la de 01 para B2C
TOL = B.TOL
TIPO_DE = {'FALTA_FACTURAR': 'COMPLETA', 'ENVIO_NO_FACTURADO': 'ENVIO', 'FACTURADO_DE_MENOS': 'DIFERENCIA'}
SUFIJO_REF = {'COMPLETA': '', 'ENVIO': ':ENVIO', 'DIFERENCIA': ':DIF'}
YUJU_CSV = [os.path.join(d, n) for d in (os.path.join(_dir, 'finanzas_9dic'),
                                         r'C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Claude_proyects'
                                         r'\wb-data-hub\test\financial\billing_processes\amazon\finanzas_9dic')
            for n in ('Ordenes_Amazon_SO_ya_creadas_por_Yuju_9dic.csv',
                      'Ordenes_Amazon_sin_SO_para_Yuju_9dic.csv')]
COLUMNAS = ['so', 'orden_amazon', 'odoo_so', 'fuente', 'motivo_base', 'tipo', 'business', 'importe',
            'docs_base', 'so_estado', 'forma', 'lineas', 'lineas_ligadas', 'total_estimado', 'costo_modo',
            'costo', 'resultado', 'motivo', 'factura', 'estado_factura', 'total_factura', 'lineas_costo',
            'costo_conciliado', 'envio_ligado', 'notas']


def cargar_01():
    os.environ['AMZ_ORDER_IDS'] = 'NINGUNA'
    spec = importlib.util.spec_from_file_location('amz_01', os.path.join(_dir, '01_amz_billing.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# =============================================================================
# ENTRADA
# =============================================================================

def entrada_base():
    salida = []
    for d in B.cargar_base([B.L3_GLOBAL_DIC]):
        if d['motivo'] not in TIPO_DE or d['so'] in B.SO_EXCLUIDAS_FINANZAS:
            continue
        salida.append({'orden': d['orden_amazon'], 'so': d['so'], 'odoo_so': d['odoo_base'], 'fuente': 'base',
                       'motivo_base': d['motivo'], 'tipo': TIPO_DE[d['motivo']], 'business': d['business'],
                       'importe': round(-B.a_num(d['diferencia']), 2),
                       'docs_base': [x.strip() for x in (d.get('documentos_motivo') or '').split(',') if x.strip()]})
    return salida


def entrada_yuju(db, ya):
    """Ordenes sin SO en la base (listas del 9-dic) a las que Yuju ya les creo SO."""
    filas = {}
    for ruta in YUJU_CSV:
        if os.path.exists(ruta):
            with open(ruta, encoding='utf-8-sig', newline='') as fh:
                for r in csv.DictReader(fh):
                    filas.setdefault(r['orden_amazon'], r)
    ordenes = sorted(o for o in filas if o not in ya)
    if not ordenes:
        return [], 0
    cur = db.cursor(dictionary=True)
    so_de = defaultdict(list)
    for i in range(0, len(ordenes), 300):
        lote = ordenes[i:i + 300]
        cur.execute(f"""SELECT channel_order_reference AS orden, name, state
                        FROM somos_reyes.odoo_new_sale_order_live
                        WHERE channel_order_reference IN ({', '.join(['%s'] * len(lote))})""", tuple(lote))
        for r in cur.fetchall():
            so_de[r['orden']].append(r)
    cur.close()
    salida = []
    for o in ordenes:
        r = filas[o]
        sos = so_de.get(o, [])
        salida.append({'orden': o, 'so': ', '.join(sorted(x['name'] for x in sos)), 'odoo_so': '18',
                       'fuente': 'yuju', 'motivo_base': 'SIN_SO_EN_LA_BASE', 'tipo': 'COMPLETA',
                       'business': r.get('business') or '', 'importe': round(B.a_num(r.get('cobrado')), 2),
                       'docs_base': [], 'n_so': len(sos)})
    return salida, len(ordenes)


# =============================================================================
# LECTURAS
# =============================================================================

def candado(odoo):
    comp = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'], 'limit': 1})[0]
    return max(str(comp.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'))


CAMPOS_SO = ['id', 'name', 'state', 'order_line', 'team_id', 'invoice_ids']
CAMPOS_LINEA = ['id', 'name', 'display_type', 'product_id', 'product_uom', 'product_uom_qty', 'qty_invoiced',
                'price_unit', 'discount', 'price_total', 'tax_id', 'order_id']
CACHE = {'so': {}, 'lineas': {}, 'salidas': {}, 'tipo': {}}


def precargar(odoo, sos):
    """Lecturas por lotes: SO, lineas, tipo de producto y salidas hechas. La
    revalidacion de crear() no las usa: relee la SO y sus facturas justo antes."""
    sos = sorted(sos)
    for i in range(0, len(sos), 200):
        for s in odoo.execute_kw('sale.order', 'search_read', [[('name', 'in', sos[i:i + 200])]],
                                 {'fields': CAMPOS_SO}):
            CACHE['so'][s['name']] = s
    lids = [l for s in CACHE['so'].values() for l in s['order_line']]
    for i in range(0, len(lids), 500):
        for l in odoo.execute_kw('sale.order.line', 'read', [lids[i:i + 500]], {'fields': CAMPOS_LINEA}):
            CACHE['lineas'][l['id']] = l
    prods = sorted({l['product_id'][0] for l in CACHE['lineas'].values() if l['product_id']})
    for i in range(0, len(prods), 500):
        for p in odoo.execute_kw('product.product', 'read', [prods[i:i + 500]], {'fields': ['type']}):
            CACHE['tipo'][p['id']] = p['type']
    for i in range(0, len(lids), 500):
        for m in odoo.execute_kw('stock.move', 'search_read',
                                 [[('sale_line_id', 'in', lids[i:i + 500]), ('state', '=', 'done'),
                                   ('location_dest_id.usage', '=', 'customer')]],
                                 {'fields': ['id', 'product_id', 'quantity', 'sale_line_id']}):
            CACHE['salidas'].setdefault(m['sale_line_id'][0], []).append(m)
    for l in lids:
        CACHE['salidas'].setdefault(l, [])
    log.info(f"Precarga: {len(CACHE['so'])} SO, {len(CACHE['lineas'])} lineas, "
             f"{sum(len(v) for v in CACHE['salidas'].values())} salidas hechas")


def leer_so18(odoo, so):
    if so in CACHE['so']:
        s = CACHE['so'][so]
        ls = [CACHE['lineas'][x] for x in s['order_line'] if x in CACHE['lineas']]
        return s, [l for l in ls if not l['display_type'] and l['product_id'] and l['product_uom_qty'] > 0]
    s = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so)]],
                        {'fields': ['id', 'name', 'state', 'order_line', 'team_id', 'invoice_ids'], 'limit': 1})
    if not s:
        return None, []
    s = s[0]
    ls = odoo.execute_kw('sale.order.line', 'read', [s['order_line']],
                         {'fields': ['id', 'name', 'display_type', 'product_id', 'product_uom', 'product_uom_qty',
                                     'qty_invoiced', 'price_unit', 'discount', 'price_total', 'tax_id']})
    return s, [l for l in ls if not l['display_type'] and l['product_id'] and l['product_uom_qty'] > 0]


def lineas_so18(s, ls, ligar):
    """Lineas pendientes de facturar de la SO de Odoo 18."""
    salida = []
    for l in ls:
        pend = round(l['product_uom_qty'] - l['qty_invoiced'], 4)
        if pend <= 0:
            continue
        salida.append({'product_id': l['product_id'][0], 'producto': l['product_id'][1], 'name': l['name'],
                       'qty': pend, 'price_unit': a_float(l['price_unit']), 'discount': a_float(l['discount']),
                       'total': round(a_float(l['price_total']) * pend / l['product_uom_qty'], 2),
                       'uom': l['product_uom'][0] if l['product_uom'] else False,
                       'sale_line': l['id'] if ligar else None, 'sale_line_origen': l['id']})
    return salida


def lineas_so15(o15, odoo, so, prod18):
    """Lineas de la SO de Odoo 15 (solo lectura); producto de Odoo 18 por SKU, sin ligar."""
    s = o15.execute_kw('sale.order', 'search_read', [[('name', '=', so)]], {'fields': ['order_line'], 'limit': 1})
    if not s:
        return None, f"SO_NO_EN_ODOO15: {so}"
    ls = [l for l in o15.execute_kw('sale.order.line', 'read', [s[0]['order_line']],
                                    {'fields': ['name', 'display_type', 'product_id', 'product_uom_qty',
                                                'price_unit', 'discount', 'price_total']})
          if not l['display_type'] and l['product_id'] and l['product_uom_qty'] > 0]
    if not ls:
        return None, f"SO_SIN_LINEAS_EN_ODOO15: {so}"
    ids15 = list({l['product_id'][0] for l in ls})
    sku15 = {p['id']: (p['default_code'] or '').strip() for p in o15.execute_kw(
        'product.product', 'read', [ids15], {'fields': ['default_code'], 'context': {'active_test': False}})}
    faltan = sorted({x for x in sku15.values() if x and x not in prod18})
    if faltan:
        for p in odoo.execute_kw('product.product', 'search_read', [[('default_code', 'in', faltan)]],
                                 {'fields': ['id', 'default_code'], 'context': {'active_test': False}}):
            prod18[p['default_code']] = p['id']
    salida = []
    for l in ls:
        sku = sku15.get(l['product_id'][0])
        if not sku or sku not in prod18:
            return None, f"SKU_NO_EN_ODOO18: {sku or 'linea sin producto'} de {so}"
        salida.append({'product_id': prod18[sku], 'producto': l['product_id'][1], 'name': l['name'],
                       'qty': a_float(l['product_uom_qty']), 'price_unit': a_float(l['price_unit']),
                       'discount': a_float(l['discount']), 'total': round(a_float(l['price_total']), 2),
                       'uom': False, 'sale_line': None, 'sale_line_origen': None})
    return salida, None


def elegir(lineas, importe):
    """(forma, [(linea, qty)]) o (None, motivo). Por lo cobrado."""
    completo = round(sum(l['total'] for l in lineas), 2)
    if abs(completo - importe) <= TOL:
        return 'COMPLETA', [(l, l['qty']) for l in lineas]
    if importe > completo + TOL:
        return None, f"COBRADO_MAYOR_QUE_LA_SO: Amazon cobro {importe:,.2f} y la SO tiene pendiente {completo:,.2f}"
    for l in sorted(lineas, key=lambda x: -x['total']):
        unidad = l['total'] / l['qty'] if l['qty'] else 0
        for k in range(int(l['qty']), 0, -1):
            if unidad and abs(unidad * k - importe) <= TOL:
                return f"PIEZAS ({k} de {l['qty']:g})", [(l, float(k))]
    return None, (f"COBRADO_NO_CUADRA_CON_LA_SO: Amazon cobro {importe:,.2f} y la SO tiene pendiente "
                  f"{completo:,.2f}; ninguna combinacion de piezas lo cuadra")


def costo_de_salidas(odoo, elegidas, cuenta_gasto):
    """(modo, [costo]) con el costo de las salidas hechas de las lineas elegidas.
    modo: SALIDA (todas las lineas de bienes con salida), ODOO (ninguna),
    SIN_COSTO (solo servicios) o None con el motivo (mezcla)."""
    faltan = [p for p in {l['product_id'] for l, _ in elegidas} if p not in CACHE['tipo']]
    if faltan:
        for p in odoo.execute_kw('product.product', 'read', [faltan], {'fields': ['type']}):
            CACHE['tipo'][p['id']] = p['type']
    servicio = {p for p, t in CACHE['tipo'].items() if t == 'service'}
    con_salida, sin_salida, costo = 0, 0, []
    for l, qty in elegidas:
        # Bienes (incluye kits: su salida es de los componentes, ligada a la linea del kit).
        if l['product_id'] in servicio:
            continue
        if not l.get('sale_line_origen'):
            sms = []
        elif l['sale_line_origen'] in CACHE['salidas']:
            sms = CACHE['salidas'][l['sale_line_origen']]
        else:
            sms = odoo.execute_kw('stock.move', 'search_read',
                                  [[('sale_line_id', '=', l['sale_line_origen']), ('state', '=', 'done'),
                                    ('location_dest_id.usage', '=', 'customer')]],
                                  {'fields': ['id', 'product_id', 'quantity']})
        if not sms:
            sin_salida += 1
            continue
        con_salida += 1
        asientos = odoo.execute_kw('account.move', 'search_read',
                                   [[('stock_move_id', 'in', [m['id'] for m in sms]), ('state', '=', 'posted')]],
                                   {'fields': ['id', 'stock_move_id']})
        partidas = odoo.execute_kw('account.move.line', 'search_read',
                                   [[('move_id', 'in', [a['id'] for a in asientos]), ('debit', '>', 0),
                                     ('reconciled', '=', False)]],
                                   {'fields': ['id', 'account_id', 'product_id', 'amount_residual', 'quantity',
                                               'move_id']}) if asientos else []
        salio = sum(a_float(m['quantity']) for m in sms)
        prop = min(qty / l['qty'], 1.0) if l['qty'] else 1.0
        # Kits: la salida es de los componentes; se respeta la proporcion de la linea.
        for p in partidas:
            importe = round(a_float(p['amount_residual']) * prop, 2)
            if importe <= 0:
                continue
            costo.append({'product_id': p['product_id'][0] if p['product_id'] else l['product_id'],
                          'quantity': round(a_float(p['quantity']) * prop, 4), 'importe': importe,
                          'cuenta_puente': p['account_id'][0], 'cuenta_gasto': cuenta_gasto,
                          'contrapartidas': [p['id']], 'name': (l['producto'] or '')[:64]})
        if not partidas:
            costo.append({'sin_partida': True, 'salio': salio})
    if any(c.get('sin_partida') for c in costo):
        return None, 'SALIDA_SIN_PARTIDA_ABIERTA: la salida ya esta conciliada con otro documento'
    if con_salida and sin_salida:
        return None, f"SALIDA_PARCIAL: {con_salida} lineas con salida y {sin_salida} sin"
    if con_salida:
        return 'SALIDA', costo
    return ('ODOO' if sin_salida else 'SIN_COSTO'), []


def vivas_de_la_so(odoo, so):
    """Facturas vivas de la SO (por origen, ref AUTOINV y liga). Fail-closed: si
    la consulta falla, la excepcion sube y no se crea."""
    s = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so)]], {'fields': ['invoice_ids'], 'limit': 1})
    ligadas = s[0]['invoice_ids'] if s else []
    return odoo.execute_kw('account.move', 'search_read', [[
        '&', '&', ('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'),
        '|', '|', ('invoice_origin', '=', so), ('ref', '=like', f'AUTOINV:{so}%'), ('id', 'in', ligadas)]],
        {'fields': ['id', 'name', 'state', 'ref', 'amount_total']})


def revalidar(odoo, A01, o, ref, envio_id):
    """None si se puede crear; si no, (resultado, motivo)."""
    if A01.buscar_por_ref(odoo, ref):
        return 'YA_FACTURADA', f"REF_YA_EN_ODOO: {ref}"
    vivas = vivas_de_la_so(odoo, o['so'])
    if o['tipo'] == 'COMPLETA':
        if vivas:
            return 'YA_FACTURADA', ', '.join(v['name'] or str(v['id']) for v in vivas)
        return None
    # ENVIO y DIFERENCIA: solo pueden estar vivos los documentos de la base.
    nuevas = [v for v in vivas if v['name'] not in o['docs_base']]
    if nuevas:
        return 'REVISAR', f"FACTURAS_NUEVAS_DESDE_LA_BASE: {', '.join(v['name'] or str(v['id']) for v in nuevas)}"
    for doc in o['docs_base']:
        if o['odoo_so'] == '18' and not doc.startswith('INV/8202/'):
            d = odoo.execute_kw('account.move', 'search_read', [[('name', '=', doc)]], {'fields': ['state'], 'limit': 1})
            if not d or d[0]['state'] != 'posted':
                return 'REVISAR', f"DOC_BASE_NO_VIGENTE: {doc} ({d[0]['state'] if d else 'no existe'})"
    if o['tipo'] == 'ENVIO' and envio_id and vivas:
        ya = odoo.execute_kw('account.move.line', 'search_count',
                             [[('move_id', 'in', [v['id'] for v in vivas]), ('product_id', '=', envio_id),
                               ('sale_line_ids.order_id.name', '=', o['so'])]])
        if ya:
            return 'YA_FACTURADA', 'ENVIO_YA_FACTURADO en una factura viva de la SO'
    return None


# =============================================================================
# PLAN POR SO (solo lectura)
# =============================================================================

def planear(odoo, o15, A01, cat, o, prod18):
    """Devuelve (fila, plan) con plan = {'cmds', 'costo', 'modo', 'so18'} o None."""
    fila = {'so': o['so'], 'orden_amazon': o['orden'], 'odoo_so': o['odoo_so'], 'fuente': o['fuente'],
            'motivo_base': o['motivo_base'], 'tipo': o['tipo'], 'business': o['business'],
            'importe': o['importe'], 'docs_base': ', '.join(o['docs_base'])}
    sufijo = f" | Orden Amazon {o['orden']} | {o['so']}"
    if o['fuente'] == 'yuju' and o.get('n_so', 0) != 1:
        fila.update(resultado='ESPERA_SO_DE_YUJU' if not o.get('n_so') else 'REVISAR',
                    motivo='SIN_SO: Yuju todavia no la crea' if not o.get('n_so')
                    else f"VARIAS_SO: {o['so']}")
        return fila, None
    if o['importe'] <= TOL:
        fila.update(resultado='EXCLUIDA', motivo='COBRO_NETO_CERO: Amazon no cobro nada neto (reembolso total)')
        return fila, None

    so18, ls18 = (None, [])
    if o['odoo_so'] == '18':
        so18, ls18 = leer_so18(odoo, o['so'])
        if not so18:
            fila.update(resultado='REVISAR', motivo=f"SO_NO_EN_ODOO18: {o['so']}")
            return fila, None
        fila['so_estado'] = so18['state']

    if o['tipo'] == 'ENVIO':
        if not cat['envio']:
            fila.update(resultado='REVISAR', motivo='SIN_PRODUCTO_C-ENVIO')
            return fila, None
        cmds = [(0, 0, {'product_id': cat['envio'], 'quantity': 1.0, 'discount': 0.0,
                        'price_unit': round(o['importe'] / 1.16, 2), 'tax_ids': [(6, 0, [cat['tax']])],
                        'name': f"Costo de envio cobrado por Amazon{sufijo}"})]
        fila.update(forma='C-ENVIO', lineas=1, lineas_ligadas=0, costo_modo='SIN_COSTO')
        return fila, {'cmds': cmds, 'costo': [], 'modo': 'SIN_COSTO', 'so18': so18}

    # Lineas de la orden: COMPLETA las cobra, DIFERENCIA toma de ahi el producto principal.
    if o['odoo_so'] == '18':
        ligar = so18['state'] in ('sale', 'done')
        lineas = lineas_so18(so18, ls18, ligar) if o['tipo'] == 'COMPLETA' else [
            {'product_id': l['product_id'][0], 'total': a_float(l['price_total']), 'producto': l['product_id'][1]}
            for l in ls18]
    else:
        lineas, motivo = lineas_so15(o15, odoo, o['so'], prod18)
        if lineas is None:
            fila.update(resultado='REVISAR', motivo=motivo)
            return fila, None
    lineas = [l for l in lineas if 'C-ENVIO' not in (l.get('producto') or '').upper()] \
        if o['tipo'] == 'DIFERENCIA' else lineas
    if not lineas:
        fila.update(resultado='REVISAR', motivo='SO_SIN_LINEAS_PENDIENTES' if o['tipo'] == 'COMPLETA'
                    else 'SO_SIN_PRODUCTO')
        return fila, None

    if o['tipo'] == 'DIFERENCIA':
        principal = max(lineas, key=lambda x: x['total'])
        cmds = [(0, 0, {'product_id': principal['product_id'], 'quantity': 1.0, 'discount': 0.0,
                        'price_unit': round(o['importe'] / 1.16, 2), 'tax_ids': [(6, 0, [cat['tax']])],
                        'name': f"Diferencia cobrada por Amazon no facturada{sufijo}"})]
        fila.update(forma='DIFERENCIA', lineas=1, lineas_ligadas=0, costo_modo='SIN_COSTO')
        return fila, {'cmds': cmds, 'costo': [], 'modo': 'SIN_COSTO', 'so18': so18}

    forma, elegidas = elegir(lineas, o['importe'])
    if forma is None:
        fila.update(resultado='REVISAR', motivo=elegidas)
        return fila, None
    cmds = []
    for l, qty in elegidas:
        v = {'product_id': l['product_id'], 'quantity': qty, 'price_unit': l['price_unit'],
             'discount': l['discount'], 'tax_ids': [(6, 0, [cat['tax']])],
             'name': (l['name'] or l['producto'] or '') + sufijo}
        if l.get('uom'):
            v['product_uom_id'] = l['uom']
        if l.get('sale_line'):
            v['sale_line_ids'] = [(6, 0, [l['sale_line']])]
        cmds.append((0, 0, v))
    if o['odoo_so'] == '15':
        modo, costo = 'ODOO15', []
    else:
        modo, costo = costo_de_salidas(odoo, elegidas, cat['gasto'])
        if modo is None:
            fila.update(resultado='REVISAR', motivo=costo)
            return fila, None
    fila.update(forma=forma, lineas=len(cmds), lineas_ligadas=sum(1 for c in cmds if c[2].get('sale_line_ids')),
                costo_modo=modo, costo=round(sum(c['importe'] for c in costo), 2))
    if o['odoo_so'] == '18' and so18['state'] not in ('sale', 'done'):
        fila['notas'] = f"SO en {so18['state']}: lineas sin ligar (no se confirma una SO historica)"
    return fila, {'cmds': cmds, 'costo': costo, 'modo': modo, 'so18': so18}


def total_estimado(cmds):
    return round(sum(round(c[2]['quantity'] * c[2]['price_unit'] * (1 - (c[2].get('discount') or 0) / 100.0), 2)
                     * 1.16 for c in cmds), 2)


# =============================================================================
# ESCRITURA
# =============================================================================

def comandos_costo(costo):
    cmds = []
    for c in costo:
        comun = {'display_type': 'cogs', 'product_id': c['product_id'], 'quantity': c['quantity'],
                 'name': c['name'], 'partner_id': PARTNER_PG}
        cmds += [(0, 0, dict(comun, account_id=c['cuenta_puente'], debit=0, credit=c['importe'])),
                 (0, 0, dict(comun, account_id=c['cuenta_gasto'], debit=c['importe'], credit=0))]
    return cmds


def conciliar_costo(odoo, inv_id, costo):
    """Concilia cada partida puente nueva con la salida que la origino."""
    if not costo:
        return 'SIN_COSTO'
    nuevas = odoo.execute_kw('account.move.line', 'search_read',
                             [[('move_id', '=', inv_id), ('display_type', '=', 'cogs'), ('credit', '>', 0)]],
                             {'fields': ['id', 'product_id', 'credit', 'reconciled']})
    usadas, ocupadas = set(), 0
    for c in costo:
        n = next((x for x in nuevas if x['id'] not in usadas and x['product_id']
                  and x['product_id'][0] == c['product_id'] and abs(x['credit'] - c['importe']) < 0.005), None)
        if not n:
            continue
        usadas.add(n['id'])
        if n['reconciled']:
            continue
        libres = [x['id'] for x in odoo.execute_kw('account.move.line', 'read', [c['contrapartidas']],
                                                   {'fields': ['reconciled', 'account_id']})
                  if not x['reconciled'] and x['account_id'][0] == c['cuenta_puente']]
        if not libres:
            ocupadas += 1
            continue
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', [n['id']] + libres)
    final = odoo.execute_kw('account.move.line', 'read', [list(usadas)], {'fields': ['reconciled']}) if usadas else []
    ok = sum(1 for x in final if x['reconciled'])
    estado = 'CONCILIADO' if ok == len(costo) else ('PARCIAL' if ok else 'SIN_CONCILIAR')
    return f"{estado} {ok}/{len(costo)}" + (f" ({ocupadas} salidas ya conciliadas)" if ocupadas else '')


def crear(odoo, A01, cat, o, fila, plan):
    ref = f"AUTOINV:{o['so']}{SUFIJO_REF[o['tipo']]}"
    # 1. Revalidacion fail-closed, justo antes de crear.
    r = revalidar(odoo, A01, o, ref, cat['envio'])
    if r:
        fila.update(resultado=r[0], motivo=r[1])
        return
    so18 = plan['so18']
    team = (so18['team_id'][0] if so18 and so18.get('team_id') else cat['team'])
    vals = {'ref': ref, 'move_type': 'out_invoice', 'partner_id': PARTNER_PG, 'invoice_origin': o['so'],
            'invoice_date': FECHA, 'date': FECHA, 'invoice_line_ids': plan['cmds'],
            'l10n_mx_edi_usage': 'S01', 'l10n_mx_edi_payment_policy': 'PUE', 'invoice_payment_term_id': 1,
            'l10n_mx_edi_payment_method_id': FORMA_PAGO, 'team_id': team}
    try:
        inv_id = odoo.execute_kw('account.move', 'create', [vals])
    except OdooWriteUncertain as e:
        h = A01.buscar_por_ref(odoo, ref)
        if not h:
            fila.update(resultado='ERROR', motivo=f"WRITE_UNCERTAIN en create sin factura: {e}")
            return
        inv_id = h[0]['id']
    except xmlrpc.client.Fault as e:
        fila.update(resultado='ERROR', motivo=f"Odoo rechazo el create: {str(e)[:200]}")
        return

    def borrar(motivo):
        try:
            odoo.execute_kw('account.move', 'unlink', [[inv_id]])
        except Exception as e:
            motivo += f" | no se pudo borrar el borrador {inv_id}: {e}"
        fila.update(resultado='REVISAR', motivo=motivo)

    # 2. CxC del marketplace y, si viene de la salida, su costo.
    rec = odoo.execute_kw('account.move.line', 'search', [[('move_id', '=', inv_id),
                                                           ('account_type', '=', 'asset_receivable')]])
    try:
        odoo.execute_kw('account.move', 'write',
                        [[inv_id], {'line_ids': [(1, i, {'account_id': cat['cxc']}) for i in rec]
                                    + comandos_costo(plan['costo'])}],
                        {'context': {'tracking_disable': True}})
    except (OdooWriteUncertain, xmlrpc.client.Fault) as e:
        log.warning(f"{o['so']}: write de CxC/costo incierto o rechazado: {e}")
    m = odoo.execute_kw('account.move', 'read', [[inv_id]], {'fields': ['amount_total']})[0]
    cxc_ok = all(x['account_id'][0] == cat['cxc'] for x in odoo.execute_kw(
        'account.move.line', 'read', [rec], {'fields': ['account_id']}))
    n_costo = odoo.execute_kw('account.move.line', 'search_count', [[('move_id', '=', inv_id),
                                                                     ('display_type', '=', 'cogs')]])
    total = a_float(m['amount_total'])
    if abs(total - o['importe']) > TOL or not cxc_ok or n_costo != 2 * len(plan['costo']):
        borrar(f"BORRADOR_NO_CUADRA: total {total:,.2f} vs cobrado {o['importe']:,.2f}, CxC "
               f"{'ok' if cxc_ok else 'mal'}, costo {n_costo}/{2 * len(plan['costo'])}; se borro")
        return

    # 3. Publicar. Con el costo de la salida (o sin costo) Odoo no debe recalcularlo.
    ctx = {} if plan['modo'] == 'ODOO' else {'context': {'move_reverse_cancel': True}}
    try:
        odoo.execute_kw('account.move', 'action_post', [[inv_id]], ctx)
    except OdooWriteUncertain as e:
        log.warning(f"{o['so']}: post incierto, se verifica leyendo: {e}")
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
    fila['resultado'] = 'FACTURADA'

    # 4. Costo conciliado con la salida; envio ligado a la SO de Odoo 18.
    if plan['modo'] == 'SALIDA':
        try:
            fila['costo_conciliado'] = conciliar_costo(odoo, inv_id, plan['costo'])
        except Exception as e:
            fila['costo_conciliado'] = f"ERROR: {str(e)[:150]}"
    if o['tipo'] == 'ENVIO' and so18:
        try:
            sl, motivo = A01.ligar_envio_a_so(odoo, so18['id'], inv_id, cat['envio'])
            fila['envio_ligado'] = f"linea {sl}" if sl else f"NO: {motivo}"
        except Exception as e:
            fila['envio_ligado'] = f"ERROR: {str(e)[:150]}"
    texto = (f"Barrido historico Amazon (dic-2026), lote 3, global B. Factura de diciembre de {o['so']} "
             f"(orden {o['orden']}) por lo que cobro Amazon ({o['importe']:,.2f}), motivo {o['motivo_base']}"
             f"{' (SO creada por Yuju despues de la base)' if o['fuente'] == 'yuju' else ''}. "
             f"Costo: {plan['modo']}{' ' + fila['costo_conciliado'] if fila.get('costo_conciliado') else ''}. "
             f"Se timbra dentro de la global B de diciembre.")
    try:
        odoo.execute_kw('account.move', 'message_post', [[inv_id]],
                        {'body': texto, 'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
    except Exception as e:
        log.warning(f"{o['so']}: no se pudo anotar el chatter: {e}")


# =============================================================================

def main():
    validar_entorno()
    if not FECHA.startswith('2026-12'):
        sys.exit(f"--fecha {FECHA}: la global B va con fecha de diciembre de 2026")
    odoo_rw = OdooModelProxy(timeout=600)
    lectura = B.SoloLectura(odoo_rw)
    lock = candado(lectura)
    if FECHA <= lock:
        sys.exit(f"PERIODO_CERRADO: candado en {lock} y la fecha es {FECHA}")
    A01 = cargar_01()
    cat01 = A01.cargar_catalogos(lectura)
    team = lectura.execute_kw('crm.team', 'search', [[('name', '=', 'Team_Amazon')]], {'limit': 1})
    cat = {'cxc': get_account_id(lectura, CXC_AMAZON), 'gasto': get_account_id(lectura, CUENTA_COSTO),
           'envio': cat01['producto_envio'], 'tax': A01.TAX_ID_MARKETPLACES, 'team': team[0] if team else False}

    db = get_db_connection()
    ordenes = entrada_base()
    yuju, n_yuju = entrada_yuju(db, {o['orden'] for o in ordenes})
    db.close()
    ordenes += yuju
    log.info(f"Entrada: {len(ordenes) - len(yuju)} SO de la base y {n_yuju} ordenes de las listas de Yuju")
    ordenes = [o for o in ordenes if (not SOLO or o['so'] in SOLO) and (not TIPO or o['tipo'] == TIPO)]
    ordenes.sort(key=lambda x: (x['tipo'], x['so'], x['orden']))
    if LIMITE is not None:
        ordenes = ordenes[:LIMITE]
    o15 = B.Odoo15Lectura() if any(o['odoo_so'] == '15' for o in ordenes) else None
    # Precarga por lotes. No sustituye la revalidacion: crear() relee la SO y sus facturas justo antes.
    precargar(lectura, {o['so'] for o in ordenes if o['odoo_so'] == '18' and o['so'] and ',' not in o['so']})

    previa = set()
    if APLICAR:
        ruta = B.ultimo_archivo(f'lote3_global_b_{ENTORNO}_simulacion', 'csv')
        if not ruta:
            sys.exit("--aplicar necesita una simulacion previa (corre sin --aplicar)")
        previa = {(r['so'], r['tipo']) for r in B.leer_csv(ruta) if r['resultado'] == 'SE_FACTURARIA'}
        log.info(f"Simulacion de referencia: {ruta}")

    filas, prod18 = [], {}
    for i, o in enumerate(ordenes, 1):
        try:
            fila, plan = planear(lectura, o15, A01, cat, o, prod18)
        except Exception as e:
            fila, plan = ({'so': o['so'], 'orden_amazon': o['orden'], 'odoo_so': o['odoo_so'],
                           'fuente': o['fuente'], 'motivo_base': o['motivo_base'], 'tipo': o['tipo'],
                           'importe': o['importe'], 'resultado': 'REVISAR',
                           'motivo': f"ERROR_DE_LECTURA: {str(e)[:200]}"}, None)
        filas.append(fila)
        if plan:
            fila['total_estimado'] = total_estimado(plan['cmds'])
            if abs(fila['total_estimado'] - o['importe']) > TOL:
                fila.update(resultado='REVISAR', motivo=f"TOTAL_ESTIMADO: {fila['total_estimado']:,.2f} vs "
                                                        f"cobrado {o['importe']:,.2f}")
            elif not APLICAR:
                try:
                    r = revalidar(lectura, A01, o, f"AUTOINV:{o['so']}{SUFIJO_REF[o['tipo']]}", cat['envio'])
                except Exception as e:
                    r = ('REVISAR', f"NO_SE_PUDO_REVALIDAR: {str(e)[:150]}")
                fila.update(resultado=r[0], motivo=r[1]) if r else fila.update(resultado='SE_FACTURARIA')
            elif (o['so'], o['tipo']) not in previa:
                fila.update(resultado='REVISAR', motivo='CAMBIO_DESDE_LA_SIMULACION')
            else:
                try:
                    crear(odoo_rw, A01, cat, o, fila, plan)
                except Exception as e:
                    fila.update(resultado='ERROR', motivo=str(e)[:300])
                log.info(f"{o['so']} {o['tipo']}: {fila.get('resultado')} {fila.get('factura') or ''} "
                         f"{fila.get('motivo') or ''}")
        if i % 50 == 0:
            log.info(f"  ...{i}/{len(ordenes)}")

    pasada = 'aplicar' if APLICAR else 'simulacion'
    ruta = B.ruta_salida(f'lote3_global_b_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, filas, COLUMNAS)
    log.info('')
    log.info(f"=== 39 lote 3, global B ({pasada}, {ENTORNO}, fecha {FECHA}) ===")
    c = defaultdict(lambda: [0, 0.0])
    for f in filas:
        k = c[(f.get('tipo'), f.get('odoo_so'), f.get('resultado') or '', clave_motivo(f.get('motivo')),
               f.get('costo_modo') or '')]
        k[0] += 1
        k[1] += B.a_num(f.get('importe'))
    for (t, so, r, m, cm), (n, imp) in sorted(c.items(), key=lambda x: [str(v) for v in x[0]]):
        log.info(f"   {t:<10} Odoo {so:<3} {r:<17} {m:<26} {cm:<9} {n:>5} ${imp:>14,.2f}")
    log.info(f"CSV: {ruta}")


def clave_motivo(motivo):
    m = re.match(r'[A-Z][A-Z0-9_]{3,}', motivo or '')
    return m.group(0)[:26] if m else ''


if __name__ == '__main__':
    main()
