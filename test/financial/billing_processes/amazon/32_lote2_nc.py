"""
32_lote2_nc.py -- Lote 2 del barrido historico de Amazon: notas de credito de
diciembre contra las globales y contra las facturas individuales.

QUE SE EMITE (filas OK de la revalidacion de 30):
  NC_GLOBAL      una NC por global (Odoo 15 u 18), con el detalle por SO
  NC_INDIVIDUAL  una NC por factura individual
Una NC por documento, con fecha de diciembre (--fecha) y timbrada en produccion.

CRITERIOS (correo del 9-dic y respuesta de Jero del 10-dic):
  - Lineas (punto 2, en lugar del producto de servicio de D4): los productos de
    la orden tal como se facturaron en el documento. SO en Odoo 18: con
    sale_line_ids. SO solo de Odoo 15: el producto por SKU, sin liga. La orden
    de Amazon y la SO en la descripcion de cada linea.
      * importe = lo facturado de la orden: sus mismas lineas;
      * importe = N piezas de una linea: esa linea por N piezas;
      * otro importe parcial: una linea del producto principal de la orden por
        1 pieza y el importe (como la bonificacion de 07, que cuenta 1 pieza).
  - Cuenta (D3): devoluciones a 402.01.001; duplicados y canceladas sin cobro a
    402.01.003. Sin movimiento de costo: se publica con move_reverse_cancel,
    como 07, y Odoo no agrega lineas de costo.
  - Impuesto: el del documento. Global de Odoo 15: el 38 (IVA al facturar); no
    hay 209.01.001 de esa venta en Odoo 18.
  - CxC: la del documento en Odoo 18. Contra Odoo 15: 105.01.006, con saldo a
    favor que va al ajuste de la CxC de diciembre (D5, H-5).
  - SAT (punto 9): solo globales (y facturas de Odoo 15) que 36 dejo en SE_EMITE.

MECANICA (como 07: diario DEV, uso S01, PUE, relacion 01 con el UUID):
  1. Revalidacion FAIL-CLOSED: la NC no existe (ref AUTONC:BARRIDO:<documento>;
     si existe publicada se adopta), el documento sigue vigente y el mes de la
     fecha esta abierto.
  2. create; CxC del documento; el borrador debe dar lo esperado (+-$1.00 por
     orden) o se borra.
  3. action_post con move_reverse_cancel; luego reversed_entry_id (Odoo 18).
  4. Si el documento de Odoo 18 tiene saldo que cubre la NC, se concilian (es lo
     que haria Odoo al revertir). Si no, la NC queda con saldo a favor.
  5. Timbrado (solo produccion). Nota en el chatter de la NC y del documento.
  Ninguna escritura se reintenta: un 502 se resuelve leyendo (por la ref).

PASADAS
  (sin --aplicar)  simulacion: arma cada NC y no escribe. lote2_<entorno>_simulacion_*.csv
  --aplicar        ejecuta solo lo que la simulacion mas reciente (o --entrada)
                   dejo en SE_CREARIA con el mismo importe; lo que cambio va a REVISAR
  --limite N       N documentos;  --solo DOC1,DOC2  esos documentos
  --grupo global|individual

--resto (22-dic, respuesta de Jero): segunda pasada para las ordenes que la
  primera dejo en REVISAR. Solo toma las filas que ninguna corrida de --aplicar
  dejo en CREADA/ADOPTADA. Casi todos esos documentos ya tienen una NC con la
  ref AUTONC:BARRIDO:<documento> para las otras ordenes, asi que la NC nueva
  lleva AUTONC:BARRIDO:<documento>:RESTO (--sufijo cambia RESTO). Antes de crear
  (fail-closed) se leen TODAS las NC vivas del documento (la ref sola y con
  sufijo): una orden que ya este en alguna va a YA_EN_NC, y la suma de las NC
  (las nuestras y las relacionadas de Odoo 15/18) no puede pasar del total del
  documento (PASA_DEL_SALDO). Las filas ya emitidas no se tocan.

Correcciones del 22-dic (aplican a las dos pasadas):
  - Una orden con dos SO ("SO4110859, SO4110898", una cancelada): se buscan las
    lineas de todas sus SO.
  - Impuestos distintos por linea (producto con IVA y C-ENVIO sin IVA): se
    aceptan si la NC es la orden completa (cada linea con su impuesto).
  - SKU de Odoo 15 que no existe en Odoo 18: producto equivalente de Odoo 18
    (SKU_EQUIVALENTE) o, si no hay, el generico BON_SRV (SKU_A_GENERICO). Un SKU
    que no este en ninguna de las dos listas sigue en REVISAR. Importe, IVA y
    relacion con el UUID no cambian; la descripcion lleva el SKU de Odoo 15.
  - Cada producto y su unidad deben tener clave UNSPSC (SIN_UNSPSC).

ANTES DE APLICAR: 36 corrido el mismo dia, diciembre abierto y el flujo de
Amazon de Kestra parado (02:30-04:30 y 15:00-16:30). (30 no se vuelve a correr
para --resto: su revalidacion del 15-dic es la que dejo pendientes estas filas.)

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 32_lote2_nc.py                                    # simulacion
    & $py 32_lote2_nc.py --aplicar --limite 1 --grupo individual
    & $py 32_lote2_nc.py --aplicar
    & $py 32_lote2_nc.py --resto                            # simulacion de la segunda pasada
    & $py 32_lote2_nc.py --resto --aplicar --limite 1

Salida (barrido_dic/, no versionar): lote2_<entorno>_<pasada>_AAAAMMDD_HHMMSS.csv
"""
import os
import re
import sys
import logging
import xmlrpc.client
from collections import Counter, defaultdict

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('32_lote2')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy, OdooWriteUncertain,  # noqa: E402
                         ejecutar_sin_retorno, a_float, get_account_id)
import _barrido_dic as B  # noqa: E402

APLICAR = '--aplicar' in sys.argv


def _arg(nombre):
    return sys.argv[sys.argv.index(nombre) + 1] if nombre in sys.argv else None


LIMITE = int(_arg('--limite')) if _arg('--limite') else None
SOLO = set(_arg('--solo').split(',')) if _arg('--solo') else None
GRUPO = _arg('--grupo')
ENTRADA = _arg('--entrada')
FECHA = _arg('--fecha') or B.hoy_cdmx().strftime('%Y-%m-%d')
DO_STAMPING = (ENTORNO == 'prod')

REF_PREFIJO = 'AUTONC:BARRIDO:'
RESTO = '--resto' in sys.argv
SUFIJO = _arg('--sufijo') or 'RESTO'
DIARIO_NC = 'DEV'
PARTNER_PG = 13436
RFC_GENERICO = 'XAXX010101000'
CXC_AMAZON = '105.01.006'
TAX_ODOO15 = 38                      # IVA 16 % al facturar (208.01.001)
CUENTA_DEVOLUCION = '402.01.001'     # D3
CUENTA_DUPLICADO = '402.01.003'      # D3: duplicados y canceladas sin cobro
TOL = B.TOL

# SKU de Odoo 15 que no existe en Odoo 18 (decision de Finanzas, Jero 22-dic).
# Criterio: el producto migrado de Odoo 15 quedo archivado en Odoo 18 con el mismo
# SKU y el prefijo ARCH- (mismo nombre; el codigo de barras coincide en 11 de 18).
# DRESMULTI6-CAF: en Odoo 15 la orden se facturo con un duplicado archivado
# (ARCH-DRESMULTI6-CAF-AMZ, precio 1); el producto es el armario de 6 puertas
# cafe sin sufijo. Lo que no tiene equivalente claro va al generico.
SKU_EQUIVALENTE = {
    'PLUS2-AMZ': 'ARCH-PLUS2-AMZ', 'KING3000-AMZ': 'ARCH-KING3000-AMZ',
    'LIV-GARDEN4-NEG-AMZ': 'ARCH-LIV-GARDEN4-NEG-AMZ', 'KMEM35-AMZ': 'ARCH-KMEM35-AMZ',
    'KHLOUNGERLG-KIT2': 'ARCH-KHLOUNGERLG-KIT2', 'COMBO-RUMBO-1-FBM': 'ARCH-COMBO-RUMBO-1-FBM',
    'COMBO-RUMBO-1': 'ARCH-COMBO-RUMBO-1', 'FOLTA-180': 'ARCH-FOLTA-180', 'CEC2NVOLT': 'ARCH-CEC2NVOLT',
    'KHSOFARB': 'ARCH-KHSOFARB', 'SOLOSPRING20': 'ARCH-SOLOSPRING20', 'TOPPER2M': 'ARCH-TOPPER2M',
    'BATHG-MAD-DP': 'ARCH-BATHG-MAD-DP', 'DPMNTV220001': 'ARCH-DPMNTV220001', '300329': 'ARCH-300329',
    'KHGABH60M': 'ARCH-KHGABH60M', 'DPBMGR000101': 'ARCH-DPBMGR000101', 'KIND5200-AMZ': 'ARCH-KIND5200-AMZ',
    'ARCH-DRESMULTI6-CAF-AMZ': 'DRESMULTI6-CAF',
}
SKU_A_GENERICO = {'322-GON'}
PRODUCTO_GENERICO = 'BON_SRV'          # el de las NC tipo C (07): servicio, UNSPSC 84111506
COLUMNAS = ['documento', 'doc_odoo', 'grupo', 'orden_amazon', 'so', 'lote_base', 'importe', 'cuenta',
            'forma_lineas', 'lineas', 'total_lineas', 'estado', 'motivo', 'nc', 'nc_total', 'nc_fecha',
            'nc_uuid', 'conciliada', 'timbre', 'notas']


# =============================================================================
# ENTRADA
# =============================================================================

def cuenta_de(lote_base):
    return CUENTA_DEVOLUCION if lote_base.startswith('2.') else CUENTA_DUPLICADO


def cargar_plan():
    """{documento: [filas OK de la revalidacion]} de los dos grupos."""
    ruta = B.ultimo_archivo(f'revalidacion_lotes12_{ENTORNO}', 'csv')
    if not ruta:
        sys.exit(f"No hay revalidacion_lotes12_{ENTORNO}_*.csv: corre antes 30_revalidar_barrido.py")
    sat = B.ultimo_archivo(f'lote2_sat_globales_{ENTORNO}', 'csv')
    if not sat:
        sys.exit(f"No hay lote2_sat_globales_{ENTORNO}_*.csv: corre antes 36_lote2_sat_globales.py")
    log.info(f"Revalidacion: {ruta}")
    log.info(f"SAT: {sat}")
    decision_sat = {r['documento']: r for r in B.leer_csv(sat)}
    por_doc = defaultdict(list)
    for r in B.leer_csv(ruta):
        if r['estado_revalidacion'] != 'OK' or r['accion'] not in (B.NC_GLOBAL, B.NC_INDIVIDUAL):
            continue
        grupo = 'global' if r['accion'] == B.NC_GLOBAL else 'individual'
        if GRUPO and grupo != GRUPO:
            continue
        if SOLO and r['documento'] not in SOLO:
            continue
        r['grupo'] = grupo
        r['sat'] = decision_sat.get(r['documento'])
        por_doc[r['documento']].append(r)
    # La version de Odoo del documento puede faltar en alguna fila (la base de esa
    # orden no lo trae): se toma la de cualquier otra fila del mismo documento.
    for filas in por_doc.values():
        odoo_doc = next((x['doc_odoo'] for x in filas if x['doc_odoo']), '')
        for x in filas:
            x['doc_odoo'] = odoo_doc
    if RESTO:
        # Solo lo que ninguna corrida de --aplicar emitio.
        hechos = set()
        for ruta_ap in B.archivos_salida(f'lote2_{ENTORNO}_aplicar', 'csv'):
            for r in B.leer_csv(ruta_ap):
                if r.get('estado') in ('CREADA', 'ADOPTADA'):
                    hechos.add((r['documento'], r['orden_amazon']))
        antes = sum(len(v) for v in por_doc.values())
        por_doc = {d: [x for x in v if (d, x['orden_amazon']) not in hechos] for d, v in por_doc.items()}
        por_doc = {d: v for d, v in por_doc.items() if v}
        log.info(f"--resto: {antes} filas OK en la revalidacion, {len(hechos)} ya emitidas; "
                 f"quedan {sum(len(v) for v in por_doc.values())} en {len(por_doc)} documento(s)")
    docs = sorted(por_doc)
    if LIMITE is not None:
        docs = docs[:LIMITE]
    return {d: por_doc[d] for d in docs}


# =============================================================================
# LECTURAS
# =============================================================================

def leer_catalogos(odoo):
    cat = {'cuenta': {c: get_account_id(odoo, c) for c in (CXC_AMAZON, CUENTA_DEVOLUCION, CUENTA_DUPLICADO)}}
    j = odoo.execute_kw('account.journal', 'search', [[('code', '=', DIARIO_NC), ('type', '=', 'sale')]],
                        {'limit': 1})
    if not j:
        raise Exception(f"No existe el diario de ventas {DIARIO_NC}")
    cat['diario'] = j[0]
    t = odoo.execute_kw('account.tax', 'read', [[TAX_ODOO15]], {'fields': ['amount', 'type_tax_use']})
    if not t or float(t[0]['amount']) != 16 or t[0]['type_tax_use'] != 'sale':
        raise Exception(f"El impuesto {TAX_ODOO15} no es IVA 16% de venta")
    team = odoo.execute_kw('crm.team', 'search', [[('name', '=', 'Team_Amazon')]], {'limit': 1})
    cat['team'] = team[0] if team else False
    lock = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                            'limit': 1})[0]
    cat['candado'] = max(str(lock.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date',
                                                          'hard_lock_date'))
    cat['formas'] = {f['code']: f['id'] for f in odoo.execute_kw(
        'l10n_mx_edi.payment.method', 'search_read', [[]], {'fields': ['code']})}
    return cat


CAMPOS_DOC = ['id', 'name', 'state', 'move_type', 'partner_id', 'amount_total', 'amount_residual',
              'payment_state', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_sat_state',
              'l10n_mx_edi_payment_method_id', 'invoice_date']


def leer_doc18(odoo, nombre):
    r = odoo.execute_kw('account.move', 'search_read',
                        [[('name', '=', nombre), ('move_type', '=', 'out_invoice')]], {'fields': CAMPOS_DOC})
    if len(r) != 1:
        raise Exception(f"{len(r)} facturas con el nombre {nombre} en Odoo 18")
    return r[0]


def cxc_del_doc(odoo, doc):
    r = odoo.execute_kw('account.move.line', 'search_read',
                        [[('move_id', '=', doc['id']), ('account_type', '=', 'asset_receivable')]],
                        {'fields': ['id', 'account_id', 'reconciled', 'amount_residual']})
    return r


def sos_de(texto):
    """'SO4110859, SO4110898' -> ['SO4110859', 'SO4110898'] (una orden con dos SO)."""
    return [x.strip() for x in (texto or '').split(',') if x.strip()]


def lineas_doc18(odoo, doc, so_name):
    """Lineas de producto del documento de Odoo 18 que vienen de la(s) SO."""
    sos = sos_de(so_name)
    so = odoo.execute_kw('sale.order', 'search_read', [[('name', 'in', sos)]],
                         {'fields': ['id', 'order_line']})
    if not so:
        return None, f"SO_NO_EN_ODOO18: {so_name}"
    ls = odoo.execute_kw('account.move.line', 'search_read',
                         [[('move_id', '=', doc['id']), ('display_type', '=', 'product'),
                           ('sale_line_ids', 'in', [i for x in so for i in x['order_line']])]],
                         {'fields': ['product_id', 'name', 'quantity', 'price_unit', 'discount',
                                     'price_total', 'tax_ids', 'sale_line_ids']})
    if not ls:
        return None, f"SIN_LINEAS_DE_LA_SO: {doc['name']} no tiene lineas ligadas a {so_name}"
    return [{'product_id': l['product_id'][0] if l['product_id'] else False, 'name': l['name'],
             'qty': a_float(l['quantity']), 'price_unit': a_float(l['price_unit']),
             'discount': a_float(l['discount']), 'total': a_float(l['price_total']),
             'tax_ids': l['tax_ids'], 'sale_line': l['sale_line_ids'][0]} for l in ls], None


def lineas_doc15(o15, odoo, doc_name, so_name, prod18):
    """Lineas de la SO en el documento de Odoo 15; producto de Odoo 18 por SKU."""
    ls = o15.execute_kw('account.move.line', 'search_read',
                        [[('move_id.name', '=', doc_name), ('exclude_from_invoice_tab', '=', False),
                          ('sale_line_ids.order_id.name', 'in', sos_de(so_name))]],
                        {'fields': ['product_id', 'name', 'quantity', 'price_unit', 'discount',
                                    'price_total']})
    if not ls:
        return None, f"SIN_LINEAS_DE_LA_SO: {doc_name} (Odoo 15) no tiene lineas ligadas a {so_name}"
    ids15 = list({l['product_id'][0] for l in ls if l['product_id']})
    sku15 = {p['id']: (p['default_code'] or '').strip() for p in o15.execute_kw(
        'product.product', 'read', [ids15], {'fields': ['default_code'], 'context': {'active_test': False}})}
    faltan = sorted({s for s in sku15.values() if s and s not in prod18})
    buscar = set(faltan) | {SKU_EQUIVALENTE[s] for s in faltan if s in SKU_EQUIVALENTE}
    if any(s in SKU_A_GENERICO for s in faltan):
        buscar.add(PRODUCTO_GENERICO)
    buscar -= set(prod18)
    if buscar:
        encontrados = odoo.execute_kw('product.product', 'search_read',
                                      [[('default_code', 'in', sorted(buscar))]],
                                      {'fields': ['id', 'default_code'], 'context': {'active_test': False}})
        cuenta = Counter(p['default_code'] for p in encontrados)
        for p in encontrados:
            if cuenta[p['default_code']] == 1:       # un codigo con dos productos no se usa
                prod18[p['default_code']] = p['id']
    salida = []
    for l in ls:
        sku = sku15.get(l['product_id'][0]) if l['product_id'] else ''
        nota = ''
        if sku and sku in prod18:
            pid = prod18[sku]
        elif sku in SKU_EQUIVALENTE and SKU_EQUIVALENTE[sku] in prod18:
            pid = prod18[SKU_EQUIVALENTE[sku]]
            nota = f" (SKU Odoo 15 {sku}; en Odoo 18 {SKU_EQUIVALENTE[sku]})"
        elif sku in SKU_A_GENERICO and PRODUCTO_GENERICO in prod18:
            pid = prod18[PRODUCTO_GENERICO]
            nota = f" (SKU Odoo 15 {sku}, sin equivalente en Odoo 18)"
        else:
            return None, f"SKU_NO_EN_ODOO18: {sku or 'linea sin producto'} de {so_name}"
        salida.append({'product_id': pid, 'name': f"{l['name']}{nota}", 'qty': a_float(l['quantity']),
                       'price_unit': a_float(l['price_unit']), 'discount': a_float(l['discount']),
                       'total': a_float(l['price_total']), 'tax_ids': [TAX_ODOO15], 'sale_line': None})
    return salida, None


def sin_unspsc(odoo, product_ids, cache):
    """Codigos de los productos (o de su unidad) sin clave UNSPSC: el PAC rechaza la NC."""
    nuevos = [p for p in set(product_ids) if p and p not in cache]
    if nuevos:
        ps = odoo.execute_kw('product.product', 'read', [nuevos],
                             {'fields': ['default_code', 'unspsc_code_id', 'uom_id'],
                              'context': {'active_test': False}})
        uoms = {u['id']: u for u in odoo.execute_kw('uom.uom', 'read', [list({p['uom_id'][0] for p in ps})],
                                                     {'fields': ['name', 'unspsc_code_id']})}
        for p in ps:
            falta = []
            if not p['unspsc_code_id']:
                falta.append(f"producto {p['default_code']}")
            if not uoms[p['uom_id'][0]]['unspsc_code_id']:
                falta.append(f"unidad {uoms[p['uom_id'][0]]['name']} de {p['default_code']}")
            cache[p['id']] = falta
    return sorted({t for p in product_ids if p for t in cache.get(p, [])})


def ncs_del_doc(odoo, documento):
    """NC vivas del barrido para el documento: la ref sola y las de sufijo."""
    base = f"{REF_PREFIJO}{documento}"
    ncs = odoo.execute_kw('account.move', 'search_read',
                          [['&', '&', ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
                            '|', ('ref', '=', base), ('ref', '=like', base + ':%')]],
                          {'fields': ['id', 'name', 'ref', 'state', 'amount_total']})
    for nc in ncs:
        nc['lineas'] = odoo.execute_kw('account.move.line', 'search_read',
                                       [[('move_id', '=', nc['id']), ('display_type', '=', 'product')]],
                                       {'fields': ['name', 'price_total']})
    return ncs


def ordenes_en_ncs(ncs):
    """{orden: {'ncs': [nombres], 'total': importe}} de las lineas 'Orden Amazon <orden>'."""
    salida = {}
    for nc in ncs:
        for l in nc['lineas']:
            m = re.search(r'Orden Amazon (\d{3}-\d{7}-\d{7})', l['name'] or '')
            if not m:
                continue
            x = salida.setdefault(m.group(1), {'ncs': [], 'total': 0.0})
            if (nc['name'] or str(nc['id'])) not in x['ncs']:
                x['ncs'].append(nc['name'] or str(nc['id']))
            x['total'] = round(x['total'] + a_float(l['price_total']), 2)
    return salida


def saldo_fiscal(odoo, o15, cab, ncs):
    """Total del documento menos las NC vivas relacionadas: las del barrido (ncs) y,
    por relacion o UUID, las de Odoo 18 (documento de 18) o de Odoo 15."""
    if cab['doc_odoo'] == '18':
        doc = leer_doc18(odoo, cab['documento'])
        rel = odoo.execute_kw('account.move', 'search_read',
                              [[('move_type', '=', 'out_refund'), ('state', '=', 'posted'),
                                '|', ('reversed_entry_id', '=', doc['id']),
                                ('l10n_mx_edi_cfdi_origin', 'ilike', cab['uuid'])]],
                              {'fields': ['id', 'amount_total']})
        total = a_float(doc['amount_total'])
    else:
        d15 = o15.execute_kw('account.move', 'search_read', [[('name', '=', cab['documento'])]],
                             {'fields': ['id', 'amount_total']})
        rel = o15.execute_kw('account.move', 'search_read',
                             [[('move_type', '=', 'out_refund'), ('state', '=', 'posted'),
                               '|', ('reversed_entry_id', '=', d15[0]['id']),
                               ('l10n_mx_edi_origin', 'ilike', cab['uuid'])]],
                             {'fields': ['id', 'amount_total']})
        total = a_float(d15[0]['amount_total'])
    ids18 = {n['id'] for n in rel} if cab['doc_odoo'] == '18' else set()
    acreditado = sum(a_float(n['amount_total']) for n in rel) + \
        sum(a_float(n['amount_total']) for n in ncs if n['id'] not in ids18)
    return round(total - acreditado, 2), round(total, 2)


# =============================================================================
# LINEAS DE LA NC
# =============================================================================

def total_linea(price_unit, qty, discount):
    return round(round(price_unit * qty * (1 - discount / 100.0), 2) * 1.16, 2)


def elegir_lineas(lineas, importe):
    """(forma, [(linea, qty, price_unit)]) o (None, motivo)."""
    completo = round(sum(l['total'] for l in lineas), 2)
    if abs(completo - importe) <= TOL:
        return 'COMPLETA', [(l, l['qty'], l['price_unit']) for l in lineas]
    if importe > completo + TOL:
        return None, (f"IMPORTE_MAYOR: la NC es por {importe:,.2f} y la orden se facturo por "
                      f"{completo:,.2f} en el documento")
    for l in sorted(lineas, key=lambda x: -x['total']):
        if l['qty'] <= 0:
            continue
        unidad = l['total'] / l['qty']
        for k in range(int(l['qty']), 0, -1):
            if abs(unidad * k - importe) <= TOL:
                return f"PIEZAS ({k} de {l['qty']:g})", [(l, float(k), l['price_unit'])]
    principal = max(lineas, key=lambda x: x['total'])
    return 'PARCIAL_1_PIEZA', [(principal, 1.0, round(importe / 1.16, 2), 0.0)]


def comando(l, qty, price_unit, cuenta, orden, so, discount=None, prefijo=''):
    vals = {'product_id': l['product_id'], 'name': f"{prefijo}{l['name']} | Orden Amazon {orden} | {so}",
            'quantity': qty, 'price_unit': price_unit,
            'discount': l['discount'] if discount is None else discount,
            'tax_ids': [(6, 0, l['tax_ids'])], 'account_id': cuenta}
    if l.get('sale_line'):
        vals['sale_line_ids'] = [(6, 0, [l['sale_line']])]
    return (0, 0, vals)


# =============================================================================
# PLAN POR DOCUMENTO (solo lectura)
# =============================================================================

def planear(odoo, o15, cat, documento, filas, prod18):
    """Devuelve (cabecera, [filas de salida con su comando]) sin escribir."""
    f0 = filas[0]
    doc_odoo = f0['doc_odoo']
    cab = {'documento': documento, 'doc_odoo': doc_odoo, 'grupo': f0['grupo'], 'motivo': '',
           'uuid': (f0['doc_uuid'] or '').upper()}
    if f0['grupo'] == 'global' or doc_odoo == '15':
        sat = f0.get('sat') or {}
        if sat.get('decision') != 'SE_EMITE':
            cab['motivo'] = f"SAT_GLOBAL: {sat.get('estado_sat') or 'sin consulta en 36'}"
    doc = None
    if doc_odoo == '18':
        doc = leer_doc18(odoo, documento)
        cab['uuid'] = (doc['l10n_mx_edi_cfdi_uuid'] or '').upper()
        if doc['state'] != 'posted' or not doc['l10n_mx_edi_cfdi_uuid'] \
                or doc['l10n_mx_edi_cfdi_sat_state'] == 'cancelled':
            cab['motivo'] = (f"CAMBIO_EN_ODOO: {documento} esta {doc['state']}, SAT "
                             f"{doc['l10n_mx_edi_cfdi_sat_state']}")
        cab['partner'] = doc['partner_id'][0]
        cab['forma'] = doc['l10n_mx_edi_payment_method_id'][0] if doc['l10n_mx_edi_payment_method_id'] else False
        cxc = cxc_del_doc(odoo, doc)
        cab['cxc'] = cxc[0]['account_id'][0] if cxc else cat['cuenta'][CXC_AMAZON]
        cab['doc'] = doc
    else:
        cab['cxc'] = cat['cuenta'][CXC_AMAZON]
        f15 = o15.execute_kw('account.move', 'search_read', [[('name', '=', documento)]],
                             {'fields': ['l10n_mx_edi_payment_method_id', 'partner_id'], 'limit': 1})
        rfc = RFC_GENERICO
        if f0['grupo'] == 'individual' and f15 and f15[0]['partner_id']:
            p15 = o15.execute_kw('res.partner', 'read', [[f15[0]['partner_id'][0]]], {'fields': ['vat']})
            rfc = ((p15[0]['vat'] if p15 else '') or RFC_GENERICO).strip().upper()
        if f0['grupo'] == 'global' or rfc == RFC_GENERICO:
            cab['partner'] = PARTNER_PG
        else:
            p = odoo.execute_kw('res.partner', 'search', [[('vat', '=', rfc)]], {'limit': 1})
            cab['partner'] = p[0] if p else None
            if not p:
                cab['motivo'] = f"PARTNER_NO_EN_ODOO18: {rfc}"
        codigo = None
        if f15 and f15[0].get('l10n_mx_edi_payment_method_id'):
            m = o15.execute_kw('l10n_mx_edi.payment.method', 'read',
                               [[f15[0]['l10n_mx_edi_payment_method_id'][0]]], {'fields': ['code']})
            codigo = m[0]['code'] if m else None
        cab['forma'] = cat['formas'].get(codigo) or cat['formas'].get('99') or False
        cab['doc'] = None
    if not cab['uuid']:
        cab['motivo'] = cab['motivo'] or 'SIN_UUID del documento'

    salida = []
    cache_unspsc = {}
    # --resto: lo que ya acredita alguna NC viva del documento (cualquier ref) no se repite.
    ya_en_nc = ordenes_en_ncs(ncs_del_doc(odoo, documento)) if RESTO else {}
    cab['ncs'] = ya_en_nc
    for r in filas:
        importe = B.a_num(r['importe_accion'])
        if r['orden_amazon'] in ya_en_nc:
            x = ya_en_nc[r['orden_amazon']]
            salida.append({'documento': documento, 'doc_odoo': doc_odoo, 'grupo': r['grupo'],
                           'orden_amazon': r['orden_amazon'], 'so': r['so'], 'lote_base': r['lote_base'],
                           'importe': importe, 'cuenta': cuenta_de(r['lote_base']), 'comandos': [],
                           'estado': 'YA_EN_NC', 'motivo': '', 'nc': ', '.join(x['ncs']),
                           'total_lineas': x['total']})
            continue
        cuenta = cat['cuenta'][cuenta_de(r['lote_base'])]
        fila = {'documento': documento, 'doc_odoo': doc_odoo, 'grupo': r['grupo'],
                'orden_amazon': r['orden_amazon'], 'so': r['so'], 'lote_base': r['lote_base'],
                'importe': importe, 'cuenta': cuenta_de(r['lote_base']), 'comandos': []}
        if any(x in B.SO_EXCLUIDAS_FINANZAS for x in sos_de(r['so'])):
            fila.update(estado='EXCLUIDA', motivo='FINANZAS_LA_ATIENDE')
            salida.append(fila)
            continue
        if doc_odoo == '18':
            lineas, problema = lineas_doc18(odoo, doc, r['so'])
        else:
            lineas, problema = lineas_doc15(o15, odoo, documento, r['so'], prod18)
        if problema:
            fila.update(estado='REVISAR', motivo=problema)
            salida.append(fila)
            continue
        falta = sin_unspsc(odoo, [l['product_id'] for l in lineas], cache_unspsc)
        if falta:
            fila.update(estado='REVISAR', motivo=f"SIN_UNSPSC: {', '.join(falta)}")
            salida.append(fila)
            continue
        forma, elegidas = elegir_lineas(lineas, importe)
        if forma is None:
            fila.update(estado='REVISAR', motivo=elegidas)
            salida.append(fila)
            continue
        # Impuestos distintos por linea: solo si la NC es la orden completa (cada
        # linea con el suyo). Una parcial de 1 pieza no sabria que IVA llevar.
        juegos = {tuple(sorted(l['tax_ids'])) for l in lineas}
        if len(juegos) != 1 and forma != 'COMPLETA':
            fila.update(estado='REVISAR', motivo=f"IMPUESTO: {len(juegos)} juegos de impuestos en la orden")
            salida.append(fila)
            continue
        cmds, total = [], 0.0
        for e in elegidas:
            l, qty, pu = e[0], e[1], e[2]
            desc = e[3] if len(e) > 3 else None
            prefijo = 'Importe parcial de la orden. ' if forma == 'PARCIAL_1_PIEZA' else ''
            cmds.append(comando(l, qty, pu, cuenta, r['orden_amazon'], r['so'], desc, prefijo))
            # Orden completa: la linea de la NC es la del documento (mismo impuesto).
            total += l['total'] if forma == 'COMPLETA' else total_linea(pu, qty, l['discount'] if desc is None else desc)
        total = round(total, 2)
        if abs(total - importe) > TOL:
            fila.update(estado='REVISAR', motivo=f"LINEAS_NO_CUADRAN: dan {total:,.2f} y la NC es {importe:,.2f}")
        else:
            fila.update(estado='SE_CREARIA', motivo='')
        fila.update(forma_lineas=forma, lineas=len(cmds), total_lineas=total, comandos=cmds)
        salida.append(fila)
    if cab['motivo']:
        for f in salida:
            if f['estado'] == 'SE_CREARIA':
                f.update(estado='REVISAR', motivo=cab['motivo'])
    return cab, salida


# =============================================================================
# ESCRITURA POR DOCUMENTO
# =============================================================================

def buscar_nc(odoo, ref):
    return odoo.execute_kw('account.move', 'search_read',
                           [[('ref', '=', ref), ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel')]],
                           {'fields': ['id', 'name', 'state', 'amount_total', 'l10n_mx_edi_cfdi_uuid',
                                       'invoice_date', 'reversed_entry_id']})


def timbrar(odoo, move_id, etiqueta):
    """El de 07 (y 01): decide el UUID que queda en el documento, no la llamada."""
    error = None
    try:
        ctx = {'active_model': 'account.move', 'active_ids': [move_id]}
        wiz = odoo.execute_kw('account.move.send.wizard', 'create', [{'is_download_only': False}],
                              {'context': ctx})
        odoo.execute_kw('account.move.send.wizard', 'action_send_and_print', [[wiz]], {'context': ctx})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            error = str(e)
    uuid = odoo.execute_kw('account.move', 'read', [[move_id]],
                           {'fields': ['l10n_mx_edi_cfdi_uuid']})[0]['l10n_mx_edi_cfdi_uuid']
    if not uuid:
        error = error or 'el timbrado termino sin UUID'
        log.warning(f"{etiqueta}: fallo el timbrado: {error}")
    return uuid or None, (None if uuid else error)


def conciliar(odoo, nc_id, cab):
    """NC contra su documento de Odoo 18 si el saldo del documento la cubre."""
    doc = cab.get('doc')
    if not doc:
        return 'NO (documento de Odoo 15: saldo a favor, ajuste de CxC)'
    doc = leer_doc18(odoo, doc['name'])
    nc = odoo.execute_kw('account.move', 'read', [[nc_id]], {'fields': ['amount_residual', 'amount_total']})[0]
    if a_float(doc['amount_residual']) < a_float(nc['amount_total']) - 0.01:
        return f"NO (saldo del documento {a_float(doc['amount_residual']):,.2f}: la NC queda con saldo a favor)"
    de_nc = [l for l in cxc_del_doc(odoo, {'id': nc_id}) if not l['reconciled']]
    de_doc = [l for l in cxc_del_doc(odoo, doc) if not l['reconciled'] and
              l['account_id'][0] == (de_nc[0]['account_id'][0] if de_nc else None)]
    if not de_nc or not de_doc:
        return 'NO (sin lineas de CxC abiertas en la misma cuenta)'
    ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', [l['id'] for l in de_nc + de_doc])
    leida = odoo.execute_kw('account.move', 'read', [[nc_id]], {'fields': ['amount_residual']})[0]
    return 'SI' if a_float(leida['amount_residual']) <= 0.01 else 'PARCIAL (revisar)'


def ejecutar_doc(odoo, cat, cab, filas, o15=None):
    """Crea, publica, liga, concilia y timbra la NC del documento. Escribe en filas."""
    vivas = [f for f in filas if f['estado'] == 'SE_CREARIA']
    if not vivas:
        return
    documento = cab['documento']
    ref = f"{REF_PREFIJO}{documento}" + (f":{SUFIJO}" if RESTO else '')
    esperado = round(sum(f['total_lineas'] for f in vivas), 2)

    def marcar(**k):
        for f in vivas:
            f.update(k)

    # --- Revalidacion FAIL-CLOSED ---
    try:
        previas = buscar_nc(odoo, ref)
    except Exception as e:
        return marcar(estado='REVISAR', motivo=f"NO_SE_PUDO_REVALIDAR: {e}")
    if FECHA <= cat['candado']:
        return marcar(estado='REVISAR', motivo=f"PERIODO_CERRADO: la fecha {FECHA} no es posterior al candado {cat['candado']}")
    if previas and previas[0]['state'] != 'posted':
        return marcar(estado='REVISAR', motivo=f"NC_EN_BORRADOR: {previas[0]['id']} con {ref}; resolver a mano")
    if RESTO:
        # Fail-closed: todas las NC del documento, la orden en ninguna otra y sin pasar del saldo.
        try:
            ncs = ncs_del_doc(odoo, documento)
            otras = ordenes_en_ncs([n for n in ncs if n['ref'] != ref])
            propia = ordenes_en_ncs([n for n in ncs if n['ref'] == ref])
            saldo, total_doc = saldo_fiscal(odoo, o15, cab, [n for n in ncs if n['ref'] != ref])
        except Exception as e:
            return marcar(estado='REVISAR', motivo=f"NO_SE_PUDO_REVALIDAR: {str(e)[:200]}")
        repetidas = sorted(f['orden_amazon'] for f in vivas if f['orden_amazon'] in otras)
        if repetidas:
            return marcar(estado='REVISAR', motivo=f"ORDEN_YA_EN_NC: {', '.join(repetidas)} ya esta en "
                                                   f"{', '.join(sorted({n for o in repetidas for n in otras[o]['ncs']}))}")
        if previas and set(propia) != {f['orden_amazon'] for f in vivas}:
            return marcar(estado='REVISAR', motivo=f"NC_PREVIA_CON_OTRAS_ORDENES: {previas[0]['name']} ({ref})")
        if not previas and esperado > saldo + TOL:
            return marcar(estado='REVISAR', motivo=(f"PASA_DEL_SALDO: la NC es por {esperado:,.2f} y al documento "
                                                    f"(total {total_doc:,.2f}) le quedan {saldo:,.2f} sin NC"))

    adoptada = bool(previas)
    if adoptada:
        nc_id = previas[0]['id']
        log.info(f"{documento}: ya existia {previas[0]['name']}; se adopta.")
    else:
        vals = {'ref': ref, 'move_type': 'out_refund', 'journal_id': cat['diario'],
                'partner_id': cab['partner'], 'invoice_origin': documento,
                'invoice_date': FECHA, 'date': FECHA, 'team_id': cat['team'],
                'l10n_mx_edi_usage': 'S01', 'l10n_mx_edi_payment_policy': 'PUE',
                'l10n_mx_edi_cfdi_origin': f"01|{cab['uuid']}",
                'narration': f"Barrido historico Amazon (dic-2026), lote 2{' (segunda NC, ' + ref + ')' if RESTO else ''}. "
                             f"NC de {documento} (Odoo {cab['doc_odoo']}) por {len(vivas)} orden(es).",
                'invoice_line_ids': [c for f in vivas for c in f['comandos']]}
        if cab.get('forma'):
            vals['l10n_mx_edi_payment_method_id'] = cab['forma']
        try:
            nc_id = odoo.execute_kw('account.move', 'create', [vals])
        except OdooWriteUncertain as e:
            encontrada = buscar_nc(odoo, ref)
            if not encontrada:
                return marcar(estado='ERROR', motivo=f"WRITE_UNCERTAIN en create y no aparece por la ref: {e}")
            nc_id = encontrada[0]['id']
        except xmlrpc.client.Fault as e:
            return marcar(estado='ERROR', motivo=f"Odoo rechazo el create: {e.faultString[:300]}")

        # CxC del documento (o 105.01.006 contra Odoo 15).
        cxc = odoo.execute_kw('account.move.line', 'search',
                              [[('move_id', '=', nc_id), ('account_type', '=', 'asset_receivable')]])
        try:
            odoo.execute_kw('account.move', 'write',
                            [[nc_id], {'line_ids': [(1, i, {'account_id': cab['cxc']}) for i in cxc]}],
                            {'context': {'tracking_disable': True}})
        except OdooWriteUncertain as e:
            log.warning(f"{documento}: write incierto de la CxC, se verifica leyendo: {e}")
        borrador = odoo.execute_kw('account.move', 'read', [[nc_id]], {'fields': ['amount_total']})[0]
        malas = odoo.execute_kw('account.move.line', 'search_count',
                                [[('move_id', '=', nc_id), ('account_type', '=', 'asset_receivable'),
                                  ('account_id', '!=', cab['cxc'])]])
        if abs(a_float(borrador['amount_total']) - esperado) > max(TOL, 0.01 * len(vivas)) or malas:
            odoo.execute_kw('account.move', 'unlink', [[nc_id]])
            return marcar(estado='REVISAR', motivo=(f"BORRADOR_NO_CUADRA: daba {a_float(borrador['amount_total']):,.2f} "
                                                    f"y se esperaba {esperado:,.2f} (o la CxC no quedo); se borro"))
        # Sin lineas de costo: D3 (como 07, que despues pone el suyo).
        try:
            odoo.execute_kw('account.move', 'action_post', [[nc_id]], {'context': {'move_reverse_cancel': True}})
        except OdooWriteUncertain as e:
            log.warning(f"{documento}: post incierto, se verifica leyendo: {e}")
        except xmlrpc.client.Fault as e:
            return marcar(estado='ERROR', motivo=f"Fallo el post de la NC {nc_id} (queda en borrador): {e.faultString[:300]}")

    nc = odoo.execute_kw('account.move', 'read', [[nc_id]],
                         {'fields': ['name', 'state', 'amount_total', 'invoice_date', 'l10n_mx_edi_cfdi_uuid',
                                     'reversed_entry_id']})[0]
    if nc['state'] != 'posted':
        return marcar(estado='ERROR', nc=nc['name'], motivo=f"la NC no quedo publicada ({nc['state']})")
    costo = odoo.execute_kw('account.move.line', 'search_count',
                            [[('move_id', '=', nc_id), ('display_type', '=', 'cogs')]])
    notas = [f"LINEAS_DE_COSTO: {costo}"] if costo else []
    if cab.get('doc') and not nc['reversed_entry_id']:
        try:
            odoo.execute_kw('account.move', 'write', [[nc_id], {'reversed_entry_id': cab['doc']['id']}])
        except Exception as e:
            notas.append(f"SIN_REVERSED_ENTRY: {str(e)[:120]}")
    try:
        conciliada = conciliar(odoo, nc_id, cab)
    except Exception as e:
        conciliada = f"ERROR: {str(e)[:150]}"

    timbre, uuid = 'APAGADO', nc['l10n_mx_edi_cfdi_uuid']
    if uuid:
        timbre = 'OK'
    elif DO_STAMPING:
        uuid, error = timbrar(odoo, nc_id, documento)
        timbre = 'OK' if uuid else f"FALLIDO: {(error or '')[:200]}"

    if not adoptada:
        detalle = '\n'.join(f"- {f['orden_amazon']} {f['so']}: {f['importe']:,.2f} ({f['forma_lineas']}, "
                            f"{f['cuenta']})" for f in vivas)
        texto = (f"Barrido historico Amazon (dic-2026), lote 2. NC {nc['name']} de {documento} "
                 f"por {a_float(nc['amount_total']):,.2f}, sin movimiento de costo. Ordenes:\n{detalle}")
        for res_id in [nc_id] + ([cab['doc']['id']] if cab.get('doc') else []):
            try:
                odoo.execute_kw('account.move', 'message_post', [[res_id]],
                                {'body': texto, 'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
            except Exception as e:
                log.warning(f"{documento}: no se pudo anotar el chatter: {e}")

    marcar(estado='ADOPTADA' if adoptada else 'CREADA', nc=nc['name'],
           nc_total=a_float(nc['amount_total']), nc_fecha=nc['invoice_date'], nc_uuid=uuid or '',
           conciliada=conciliada, timbre=timbre, notas=' | '.join(notas))
    log.info(f"{documento}: {nc['name']} {a_float(nc['amount_total']):,.2f} | conciliada {conciliada} | timbre {timbre}")


# =============================================================================

def main():
    validar_entorno()
    if not FECHA.startswith('2026-12'):
        sys.exit(f"--fecha {FECHA}: el lote 2 va con fecha de diciembre de 2026")
    plan = cargar_plan()
    log.info(f"{len(plan)} documento(s), {sum(len(v) for v in plan.values())} orden(es). Fecha {FECHA}")
    odoo_rw = OdooModelProxy(timeout=300)
    lectura = B.SoloLectura(odoo_rw)
    cat = leer_catalogos(lectura)
    o15 = B.Odoo15Lectura() if any(v[0]['doc_odoo'] == '15' for v in plan.values()) else None

    previa = {}
    if APLICAR:
        ruta = ENTRADA or B.ultimo_archivo(f'lote2_{ENTORNO}_simulacion', 'csv')
        if not ruta:
            sys.exit("--aplicar necesita una simulacion previa (corre sin --aplicar)")
        previa = {(r['documento'], r['orden_amazon']): r for r in B.leer_csv(ruta)}
        log.info(f"Simulacion de referencia: {ruta}")

    salida, prod18 = [], {}
    for i, (documento, filas) in enumerate(plan.items(), 1):
        try:
            cab, res = planear(lectura, o15, cat, documento, filas, prod18)
        except Exception as e:
            res = [{'documento': documento, 'doc_odoo': f['doc_odoo'], 'grupo': f['grupo'],
                    'orden_amazon': f['orden_amazon'], 'so': f['so'], 'lote_base': f['lote_base'],
                    'importe': B.a_num(f['importe_accion']), 'estado': 'REVISAR',
                    'motivo': f"ERROR_DE_LECTURA: {str(e)[:200]}"} for f in filas]
            salida += res
            continue
        if APLICAR:
            for f in res:
                p = previa.get((documento, f['orden_amazon']))
                if f['estado'] == 'SE_CREARIA' and (not p or p['estado'] != 'SE_CREARIA'
                                                    or abs(B.a_num(p['total_lineas']) - f['total_lineas']) > 0.01):
                    f.update(estado='REVISAR', motivo='CAMBIO_DESDE_LA_SIMULACION')
            ejecutar_doc(odoo_rw, cat, cab, res, o15)
        salida += res
        if i % 10 == 0:
            log.info(f"  ...{i}/{len(plan)} documentos")

    pasada = 'aplicar' if APLICAR else 'simulacion'
    ruta = B.ruta_salida(f'lote2_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, salida, COLUMNAS)
    log.info('')
    log.info(f"=== 32 lote 2, NC ({pasada}{', resto :' + SUFIJO if RESTO else ''}, {ENTORNO}, fecha {FECHA}) ===")
    por = defaultdict(lambda: [0, 0.0, set()])
    for f in salida:
        k = por[(f['grupo'], f['doc_odoo'], f['estado'], clave_motivo(f.get('motivo')), f.get('forma_lineas') or '')]
        k[0] += 1
        k[1] += f['importe']
        k[2].add(f['documento'])
    for (g, o, e, m, forma), (n, imp, docs) in sorted(por.items()):
        log.info(f"   {g:<10} Odoo {o:<3} {e:<11} {m:<24} {forma:<18} {n:>5} ordenes {len(docs):>4} docs ${imp:>14,.2f}")
    log.info(f"CSV: {ruta}")


def clave_motivo(motivo):
    m = re.match(r'[A-Z][A-Z0-9_]{3,}', motivo or '')
    return m.group(0)[:24] if m else ''


if __name__ == '__main__':
    main()
