"""
37_lote2_registrar_ab.py -- Lote 2 del barrido historico de Amazon: registrar en
Odoo 18, con fecha contable de diciembre, el CFDI de Amazon (AB) de las ordenes
que estaban duplicadas en una global y que 32 acredita con la NC de diciembre.

CRITERIO (respuesta de Jero del 10-dic, punto 3): si nuestro documento recibe NC
de diciembre, el AB va en diciembre en Odoo 18. Punto 2: lineas ligadas a la
linea de venta de la SO (SO de Odoo 18) o producto por SKU sin liga (SO de Odoo
15), con la orden de Amazon y la SO en la descripcion.

POR QUE NO CON 01 (como 35 en el lote 1):
  - 01 deja que Odoo ponga la fecha contable desde la del CFDI; aqui va en
    diciembre (la fecha de factura sigue siendo la del CFDI).
  - 01 publica con costo y concilia la 205.06.003 con la salida. El costo de
    estas ventas ya lo asento la global (o Odoo 15) y la NC de 32 no lo revierte
    (D3): el AB se publica sin costo, con el mismo contexto que la NC.
  - Las SO de Odoo 15 no existen en Odoo 18.
  Se reusan de 01 sus piezas: la consulta de CFDI vigentes, el cliente por RFC,
  el emparejamiento CFDI-envio y el cuadre de base e IVA con el CFDI.

LINEAS: las de la NC de 32 para esa orden (producto, piezas, precio, descuento,
descripcion y liga a la SO), con el IVA al cobro (impuesto 14) como cualquier
B2B, y la cuenta de ingreso del producto. Una orden con varios CFDI se reparte
por SKU y piezas con el emparejamiento CFDI-envio de 01; si no cuadra, REVISAR.

ENTRADA: la revalidacion mas reciente (filas OK del grupo "NC por global
(duplicado)") y, para saber que NC sale y por cuanto, la simulacion mas
reciente de 32.

SIMULACION (sin --aplicar, solo lectura), por orden:
  - los AB que 01 considera vigentes son los que espera la base;
  - ninguno esta ya en Odoo (por UUID);
  - la suma de los AB cuadra con lo que acredita la NC (TOL por AB);
  - con varios AB, el emparejamiento con los envios funciona.
  LISTA / YA_REGISTRADO / REVISAR (motivo en la columna).

CON --aplicar (Sergio aprueba la corrida), solo ordenes cuya NC de 32 ya esta
publicada, por AB:
  1. Revalidacion fail-closed: el UUID y la ref no estan en Odoo. Si la
     consulta falla, no se crea.
  2. create: diario AMZB, nombre AB-folio, cliente del RFC, uso y forma del
     CFDI, fecha de factura = la del CFDI, fecha contable = --fecha (diciembre),
     ref AUTOINV:<SO>:<UUID> (el prefijo que ve 01).
  3. CxC 105.01.006 + UUID + narracion, confirmado leyendo.
  4. Cuadre de base e IVA con el CFDI (funciones de 01). Si el total queda a
     mas de TOL del CFDI, el borrador se borra y la orden va a REVISAR.
  5. action_post con move_reverse_cancel (sin lineas de costo) y chatter.
  6. Solo ordenes de Odoo 15: en la 105.01.006 se concilia la linea del AB
     (cargo) contra la de la NC (abono), la NC completa o la parte de la NC
     por global de esa orden. Con montos distintos queda parcial; el residuo
     es para el ajuste global de CxC de Finanzas (pedido del 14-dic). En Odoo 18
     la NC ya se concilia con nuestra factura.

--conciliar: solo el paso 6, para AB ya registrados (idempotente: no repite
una conciliacion que ya existe).

CAMBIOS DEL 22-DIC (respuesta de Jero; las ordenes que el 15-dic quedaron en REVISAR):
  - Los AB esperados salen de la base COMPLETA (CSV de la corrida 22). La hoja
    Diferencias del XLSX solo trae 8 documentos por orden: las ordenes de 9-10 AB
    salian CFDI_DISTINTOS_A_LA_BASE.
  - Una orden se procesa una vez aunque 32 la acredite en dos globales (producto
    en una, envio en otra): el AB se compara con la SUMA de sus NC.
  - Las NC se leen de Odoo con la ref AUTONC:BARRIDO:<documento> y con sufijo
    (:RESTO, la segunda pasada de 32). Una orden que todavia no tiene NC usa, solo
    en la simulacion, el importe que 32 dejo en SE_CREARIA.
  - AB mayor que la NC (un solo CFDI): Amazon cobro un envio que nuestra SO no
    traia (envio_cobrado de la base). El AB es un CFDI vivo: se registra por su
    importe, con una linea C-ENVIO por la diferencia, y lo que la NC no cubre queda
    como residuo en la 105.01.006 (columna residuo_orden y notas). No hay doble
    CFDI: ese envio nunca lo facturamos. AB menor que la NC, o varios AB que no
    cuadran: REVISAR.
  - Conciliacion contra varias NC: en cada NC solo hasta lo que acredita a la
    orden. Como Odoo concilia por el menor de los dos saldos (no acepta un
    importe), si el AB y la NC tienen ambos mas que esa porcion no se concilia en
    ese paso. Al final, las ordenes que quedaron asi y comparten NC se concilian
    JUNTAS, solo si el saldo de cada NC es exactamente lo que acredita a esas
    ordenes (no hay credito de otra orden en juego): el total cuadra al centavo y
    lo que sobra es el envio del AB (residuo). Si no, SIN_CONCILIAR y se reporta.
  - Linea de la NC con el producto generico (BON_SRV, SKU de Odoo 15 sin
    equivalente): en el AB lleva la cuenta de ventas 401.01.001.
  - Ningun AB se registra dos veces: la revalidacion por UUID sigue antes de cada
    create.

ANTES DE APLICAR: que 32 --aplicar haya publicado las NC, y que no corra el
flujo de Amazon de Kestra (02:30-04:30 y 15:00-16:30).

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 37_lote2_registrar_ab.py                       # simulacion
    & $py 37_lote2_registrar_ab.py --aplicar --limite 1  # una orden
    & $py 37_lote2_registrar_ab.py --aplicar
    & $py 37_lote2_registrar_ab.py --conciliar            # AB ya registrados

  --ordenes A,B   solo esas ordenes
  --fecha AAAA-MM-DD  fecha contable (por omision hoy en CDMX; debe ser de dic-2026)

Salida (barrido_dic/, no versionar): lote2_ab_<entorno>_<simulacion|aplicar|conciliar>_*.csv
"""
import os
import re
import sys
import logging
import importlib.util
import xmlrpc.client
from collections import Counter, defaultdict

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('37_lote2_ab')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy,  # noqa: E402
                         OdooWriteUncertain, get_db_connection, get_account_id, a_float,
                         ejecutar_sin_retorno)
import _barrido_dic as B  # noqa: E402


def _arg(nombre):
    return sys.argv[sys.argv.index(nombre) + 1] if nombre in sys.argv else None


APLICAR = '--aplicar' in sys.argv
CONCILIAR = '--conciliar' in sys.argv
LIMITE = int(_arg('--limite')) if _arg('--limite') else None
ORDENES = set(_arg('--ordenes').split(',')) if _arg('--ordenes') else None
FECHA = _arg('--fecha') or B.hoy_cdmx().strftime('%Y-%m-%d')
TOL = B.TOL
CXC_AMAZON = '105.01.006'
REF_NC = 'AUTONC:BARRIDO:'
PRODUCTO_GENERICO = 'BON_SRV'
CUENTA_VENTAS = '401.01.001'
COLUMNAS = ['orden_amazon', 'so', 'odoo_so', 'documento', 'nc', 'nc_orden', 'ab', 'ab_uuid', 'ab_fecha',
            'ab_total', 'receptor_rfc', 'revision', 'motivo', 'factura_odoo', 'estado_odoo', 'fecha_factura',
            'fecha_contable', 'total_odoo', 'lineas', 'lineas_ligadas_so', 'lineas_costo', 'resultado',
            'conciliacion', 'conciliado', 'residuo_orden', 'notas']


def cargar_01(ordenes):
    """01_amz_billing.py como modulo. AMZ_ORDER_IDS y AMZ_START_DATE se fijan
    ANTES de cargarlo: 01 decide al importar el alcance y la fecha desde la que
    lee los envios (el emparejamiento CFDI-envio de ordenes de enero a octubre)."""
    os.environ['AMZ_ORDER_IDS'] = ','.join(sorted(ordenes)) or 'NINGUNA'
    os.environ['AMZ_START_DATE'] = '2026-01-01'
    spec = importlib.util.spec_from_file_location('amz_01', os.path.join(_dir, '01_amz_billing.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# =============================================================================
# ENTRADA
# =============================================================================

def sos_de(texto):
    """'SO4110859, SO4110898' -> ['SO4110859', 'SO4110898'] (una orden con dos SO)."""
    return [x.strip() for x in (texto or '').split(',') if x.strip()]


def cargar_ordenes():
    """[{orden, so, odoo_so, documentos, documento, abs_base, plan32: {documento: fila}}]
    de las filas OK del grupo duplicado, UNA por orden (una orden puede ir en dos globales)."""
    ruta = B.ultimo_archivo(f'revalidacion_lotes12_{ENTORNO}', 'csv')
    if not ruta:
        sys.exit(f"No hay revalidacion_lotes12_{ENTORNO}_*.csv: corre antes 30_revalidar_barrido.py")
    sim = B.ultimo_archivo(f'lote2_{ENTORNO}_simulacion', 'csv')
    if not sim:
        sys.exit(f"No hay lote2_{ENTORNO}_simulacion_*.csv: corre antes 32_lote2_nc.py")
    log.info(f"Revalidacion: {ruta}")
    log.info(f"Simulacion de 32: {sim}")
    plan32 = {(r['documento'], r['orden_amazon']): r for r in B.leer_csv(sim)}
    filas = [r for r in B.leer_csv(ruta)
             if r['lote_base'] == B.L1_DUP_GLOBAL and r['accion'] == B.NC_GLOBAL
             and r['estado_revalidacion'] == 'OK' and (not ORDENES or r['orden_amazon'] in ORDENES)]
    # AB esperados: base COMPLETA (la hoja del XLSX corta en 8 documentos por orden).
    sos = {r['so'] for r in filas} | {x for r in filas for x in sos_de(r['so'])}
    abs_por_orden = defaultdict(dict)
    for d in B.cargar_base_completa(sos).values():
        for k, v in d['docs'].items():
            if k.startswith('AB-') and (v.get('vigente') or '').strip().lower() in ('si', 'sí'):
                abs_por_orden[d.get('orden_amazon')][k] = v
    por_orden = {}
    for r in filas:
        o = por_orden.setdefault(r['orden_amazon'], {'orden': r['orden_amazon'], 'so': r['so'],
                                                     'odoo_so': r['odoo_base'], 'documentos': [], 'plan32': {}})
        if r['documento'] not in o['documentos']:
            o['documentos'].append(r['documento'])
        o['plan32'][r['documento']] = plan32.get((r['documento'], r['orden_amazon']))
    salida = []
    for orden, o in sorted(por_orden.items()):
        o['abs_base'] = abs_por_orden.get(orden, {})
        o['documento'] = ', '.join(o['documentos'])
        if o['abs_base']:
            salida.append(o)
    if LIMITE is not None:
        salida = salida[:LIMITE]
    return salida


# =============================================================================
# LECTURAS
# =============================================================================

def candado(odoo):
    comp = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                            'limit': 1})[0]
    return max(str(comp.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'))


def cfdis_vigentes(A01, db, orden):
    cur = db.cursor(dictionary=True)
    cur.execute(A01.QUERY_CFDIS_B2B, (orden,))
    filas = cur.fetchall()
    cur.close()
    return filas


def nombre_ab(c):
    return f"{(c.get('series') or '').strip()}-{(c.get('folio') or '').strip()}"


def ab_en_odoo(odoo, uuid):
    """Movimientos vivos con ese UUID. Si la consulta falla, la excepcion sube:
    fail-closed, no se crea."""
    return odoo.execute_kw('account.move', 'search_read',
                           [[('l10n_mx_edi_cfdi_uuid', '=ilike', uuid), ('state', '!=', 'cancel')]],
                           {'fields': ['id', 'name', 'state', 'ref', 'move_type']})


def ncs_orden(odoo, documento, orden):
    """[(nc, lineas de la orden)] de las NC vivas de 32 para el documento: la ref sola
    y las de sufijo (:RESTO). Solo las NC que traen lineas de la orden."""
    base = f'{REF_NC}{documento}'
    ncs = odoo.execute_kw('account.move', 'search_read',
                          [['&', '&', ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
                            '|', ('ref', '=', base), ('ref', '=like', base + ':%')]],
                          {'fields': ['id', 'name', 'state', 'date', 'ref']})
    salida = []
    for nc in ncs:
        lineas = odoo.execute_kw('account.move.line', 'search_read',
                                 [[('move_id', '=', nc['id']), ('display_type', '=', 'product'),
                                   ('name', 'ilike', f'Orden Amazon {orden}')]],
                                 {'fields': ['product_id', 'quantity', 'price_unit', 'discount', 'name',
                                             'sale_line_ids', 'product_uom_id', 'price_total',
                                             'price_subtotal']})
        if lineas:
            salida.append((nc, lineas))
    return salida


def porciones_nc(odoo, o, publicadas):
    """({documento: {'total', 'ncs': [(nc, lineas)], 'fuente'}}, None) o (None, motivo).
    publicadas=True (--aplicar/--conciliar): solo NC publicadas en Odoo. Si no, una orden
    sin NC todavia usa el importe que la simulacion de 32 dejo en SE_CREARIA."""
    salida = {}
    for doc in o['documentos']:
        ncs = ncs_orden(odoo, doc, o['orden'])
        if ncs:
            malas = [nc['name'] or str(nc['id']) for nc, _ in ncs if nc['state'] != 'posted']
            if malas:
                return None, f"NC_NO_PUBLICADA: {', '.join(malas)}"
            salida[doc] = {'total': round(sum(a_float(l['price_total']) for _, ls in ncs for l in ls), 2),
                           'ncs': ncs, 'fuente': ', '.join(nc['name'] for nc, _ in ncs)}
            continue
        p = o['plan32'].get(doc)
        if p and p['estado'] == 'SE_CREARIA':
            if publicadas:
                return None, f"ESPERA_NC: 32 todavia no publica la NC de {doc} para la orden"
            salida[doc] = {'total': B.a_num(p['total_lineas']), 'ncs': [], 'fuente': f"32 SE_CREARIA ({doc})"}
            continue
        return None, (f"SIN_NC_EN_32: {doc} {(p or {}).get('estado', 'sin fila')} "
                      f"{(p or {}).get('motivo', '')}").strip()
    return salida, None


# =============================================================================
# LINEAS POR AB
# =============================================================================

def comando(l, qty):
    nombre = re.sub(r'^Importe parcial de la orden\. ', '', l['name'] or '')
    v = {'product_id': l['product_id'][0], 'quantity': qty, 'price_unit': l['price_unit'],
         'discount': l['discount'] or 0.0, 'name': nombre,
         'tax_ids': [(6, 0, [TAX_ID])]}
    if GENERICO and l['product_id'][0] == GENERICO['producto']:
        v['account_id'] = GENERICO['cuenta']     # el generico es de bonificaciones (402); el AB es venta
    if l.get('product_uom_id'):
        v['product_uom_id'] = l['product_uom_id'][0]
    if l['sale_line_ids']:
        v['sale_line_ids'] = [(6, 0, l['sale_line_ids'])]
    return (0, 0, v)


def repartir(A01, db, odoo, orden, cfdis, lineas):
    """[(cfdi, [comandos])] o (None, motivo). Un AB: todas las lineas. Varios: por
    SKU y piezas segun el emparejamiento CFDI-envio de 01."""
    if len(cfdis) == 1:
        return [(cfdis[0], [comando(l, l['quantity']) for l in lineas])], None
    cur = db.cursor(dictionary=True)
    parejas, motivo = A01.emparejar_cfdi_con_envios(cur, orden)
    cur.close()
    if not parejas:
        return None, f"VARIOS_CFDI_SIN_REPARTO: {motivo}"
    prods = odoo.execute_kw('product.product', 'read', [list({l['product_id'][0] for l in lineas})],
                            {'fields': ['default_code'], 'context': {'active_test': False}})
    # El equivalente de un SKU de Odoo 15 es el producto archivado ARCH-<SKU>.
    sku = {p['id']: re.sub(r'^ARCH-', '', (p['default_code'] or '').strip().upper()) for p in prods}
    restante = [l['quantity'] for l in lineas]
    por_sku = defaultdict(list)
    for i, l in enumerate(lineas):
        por_sku[sku.get(l['product_id'][0], '')].append(i)
    partes = []
    for par in parejas:
        cmds = []
        for it in par['envio']['items']:
            s = (it['sku'] or '').strip().upper()
            falta = float(it['qty'])
            for i in por_sku.get(s, []):
                toma = min(restante[i], falta)
                if toma <= 0:
                    continue
                restante[i] -= toma
                falta -= toma
                cmds.append(comando(lineas[i], toma))
            if falta > 0.001:
                return None, f"VARIOS_CFDI_SIN_REPARTO: el SKU {s} de {nombre_ab(par['cfdi'])} no esta en la NC"
        partes.append((par['cfdi'], cmds))
    sobra = [sku.get(lineas[i]['product_id'][0], '?') for i, q in enumerate(restante) if q > 0.001]
    if sobra:
        return None, f"VARIOS_CFDI_SIN_REPARTO: lineas de la NC sin CFDI ({', '.join(sobra)})"
    return partes, None


def total_comandos(cmds):
    return round(sum(v['quantity'] * v['price_unit'] * (1 - (v['discount'] or 0) / 100.0) * 1.16
                     for _, _, v in cmds), 2)


# =============================================================================
# CREACION
# =============================================================================

def crear_ab(A01, odoo, cat, o, cfdi, cmds, nc, so18, cache, fila):
    """Crea, cuadra y publica la factura de un AB. Llena fila (resultado y lectura)."""
    uuid = cfdi['uuid']
    ref = f"{A01.IDEMPOTENCY_PREFIX}{o['so']}:{uuid}"
    etiqueta = f"{o['orden']} {nombre_ab(cfdi)}"

    # 1. Revalidacion fail-closed, justo antes de crear.
    vivos = ab_en_odoo(odoo, uuid)
    if vivos:
        propio = [v for v in vivos if v['ref'] == ref]
        if propio and propio[0]['state'] == 'posted':
            fila.update(resultado='YA_REGISTRADO', factura_odoo=propio[0]['name'])
        else:
            fila.update(resultado='REVISAR', motivo=f"AB_YA_EN_ODOO: {', '.join(v['name'] or str(v['id']) for v in vivos)}")
        return
    if A01.buscar_por_ref(odoo, ref):
        fila.update(resultado='REVISAR', motivo=f"REF_YA_EN_ODOO: {ref}")
        return

    partner = A01.resolver_partner_b2b(odoo, cfdi, so18 or {}, cat['01'], cache)
    if not partner:
        fila.update(resultado='REVISAR', motivo=f"SIN_CLIENTE: RFC {cfdi.get('receiver_rfc')}")
        return
    fecha_cfdi = str(cfdi.get('date') or '')[:10]
    vals = {
        'ref': ref, 'move_type': 'out_invoice', 'partner_id': partner,
        'journal_id': cat['01']['diario_b2b'], 'name': nombre_ab(cfdi),
        'invoice_origin': o['so'], 'invoice_line_ids': cmds,
        'invoice_date': fecha_cfdi, 'invoice_date_due': fecha_cfdi, 'date': FECHA,
        'l10n_mx_edi_usage': cfdi.get('receiver_cfdi_key') or 'S01',
        'l10n_mx_edi_payment_policy': cfdi.get('metodo_pago') or 'PUE',
        'team_id': cat['team'], 'invoice_payment_term_id': 1,
    }
    forma = str(cfdi.get('forma_pago') or '').strip()
    if forma in cat['01']['formas_pago']:
        vals['l10n_mx_edi_payment_method_id'] = cat['01']['formas_pago'][forma]

    # 2. create. Un create incierto se resuelve leyendo por ref, nunca reintentando.
    try:
        inv_id = odoo.execute_kw('account.move', 'create', [vals])
    except OdooWriteUncertain as e:
        hallada = A01.buscar_por_ref(odoo, ref)
        if not hallada:
            fila.update(resultado='ERROR', motivo=f"WRITE_UNCERTAIN en create sin factura: {e}")
            return
        inv_id = hallada[0]['id']
    except xmlrpc.client.Fault as e:
        fila.update(resultado='ERROR', motivo=f"Odoo rechazo el create: {str(e)[:200]}")
        return

    def borrar(motivo):
        try:
            odoo.execute_kw('account.move', 'unlink', [[inv_id]])
        except Exception as e:
            motivo += f" | no se pudo borrar el borrador {inv_id}: {e}"
        fila.update(resultado='REVISAR', motivo=motivo)

    # 3. Base del CFDI, luego CxC + UUID + narracion (cambiar un precio recalcula lineas).
    A01.cuadrar_base_con_cfdi(odoo, inv_id, cfdi, etiqueta)
    lineas = odoo.execute_kw('account.move.line', 'search_read',
                             [[('move_id', '=', inv_id), ('account_type', '=', 'asset_receivable')]],
                             {'fields': ['id']})
    upd = {'line_ids': [(1, l['id'], {'account_id': cat['cxc']}) for l in lineas],
           'l10n_mx_edi_cfdi_uuid': uuid,
           'narration': f"CFDI Amazon Business {nombre_ab(cfdi)} | UUID {uuid}"}
    try:
        odoo.execute_kw('account.move', 'write', [[inv_id], upd], {'context': {'tracking_disable': True}})
    except (OdooWriteUncertain, xmlrpc.client.Fault) as e:
        log.warning(f"{etiqueta}: write de CxC/UUID incierto o rechazado: {e}")
    A01.cuadrar_con_cfdi(odoo, inv_id, cfdi, etiqueta)
    cab = odoo.execute_kw('account.move', 'read', [[inv_id]],
                          {'fields': ['l10n_mx_edi_cfdi_uuid', 'amount_total', 'date', 'invoice_date']})[0]
    cxc = odoo.execute_kw('account.move.line', 'search_read',
                          [[('move_id', '=', inv_id), ('account_type', '=', 'asset_receivable')]],
                          {'fields': ['account_id']})
    if (cab['l10n_mx_edi_cfdi_uuid'] or '').upper() != uuid.upper() or \
            not cxc or any(c['account_id'][0] != cat['cxc'] for c in cxc):
        borrar('ESCRITURA_INCOMPLETA: no quedo el UUID o la CxC 105.01.006; se borro el borrador')
        return
    dif = round(a_float(cab['amount_total']) - a_float(cfdi['total']), 2)
    if abs(dif) > TOL:
        borrar(f"TOTAL_DIFF: Odoo {a_float(cab['amount_total']):,.2f} vs CFDI {a_float(cfdi['total']):,.2f}; "
               f"se borro el borrador")
        return
    if str(cab['date']) != FECHA or str(cab['invoice_date']) != fecha_cfdi:
        borrar(f"FECHAS: contable {cab['date']} (debe {FECHA}), factura {cab['invoice_date']} "
               f"(debe {fecha_cfdi}); se borro el borrador")
        return

    # 4. Publicar sin costo (D3: el costo ya esta en la global).
    try:
        odoo.execute_kw('account.move', 'action_post', [[inv_id]], {'context': {'move_reverse_cancel': True}})
    except OdooWriteUncertain as e:
        log.warning(f"{etiqueta}: post incierto, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        borrar(f"POST_RECHAZADO: {str(e)[:200]}")
        return
    leer_factura(odoo, inv_id, fila)
    if fila['estado_odoo'] != 'posted':
        fila.update(resultado='REVISAR', motivo='NO_SE_PUBLICO: la factura quedo en borrador')
        return
    fila['resultado'] = 'REGISTRADO'
    if dif:
        fila['notas'] = f"diferencia de centavos con el CFDI {dif:+.2f} (la absorbe el cobro)"
    texto = (f"Barrido historico Amazon (dic-2026), lote 2. CFDI de Amazon {nombre_ab(cfdi)} (UUID {uuid}) "
             f"de la orden {o['orden']} ({o['so']}), registrado con fecha contable {FECHA}. "
             f"La global {o['documento']} lo tenia duplicado y lleva la NC {nc['name']}. "
             f"Sin movimiento de costo: el costo quedo en la global.")
    try:
        odoo.execute_kw('account.move', 'message_post', [[inv_id]],
                        {'body': texto, 'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
    except Exception as e:
        log.warning(f"{etiqueta}: no se pudo anotar el chatter: {e}")


def leer_factura(odoo, inv_id, fila):
    m = odoo.execute_kw('account.move', 'read', [[inv_id]],
                        {'fields': ['name', 'state', 'date', 'invoice_date', 'amount_total']})[0]
    ls = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', inv_id)]],
                         {'fields': ['display_type', 'sale_line_ids']})
    prod = [l for l in ls if l['display_type'] == 'product']
    fila.update(factura_odoo=m['name'], estado_odoo=m['state'], fecha_factura=m['invoice_date'],
                fecha_contable=m['date'], total_odoo=a_float(m['amount_total']), lineas=len(prod),
                lineas_ligadas_so=sum(1 for l in prod if l['sale_line_ids']),
                lineas_costo=sum(1 for l in ls if l['display_type'] == 'cogs'))


# =============================================================================
# POR ORDEN
# =============================================================================

def procesar(A01, db, odoo, odoo_rw, cat, o, cache):
    filas = []

    def fila(**kw):
        f = {'orden_amazon': o['orden'], 'so': o['so'], 'odoo_so': o['odoo_so'], 'documento': o['documento']}
        f.update(kw)
        filas.append(f)
        return f

    def todas(revision, motivo):
        for nombre, d in sorted(o['abs_base'].items()):
            fila(ab=nombre, ab_uuid=d.get('uuid'), ab_fecha=d.get('fecha'), ab_total=B.a_num(d.get('total_doc')),
                 revision=revision, motivo=motivo)
        return filas

    cfdis = cfdis_vigentes(A01, db, o['orden'])
    vigentes = {nombre_ab(c): c for c in cfdis}
    if set(vigentes) != set(o['abs_base']):
        return todas('REVISAR', f"CFDI_DISTINTOS_A_LA_BASE: 01 toma {', '.join(sorted(vigentes)) or 'ninguno'}")
    publicadas = APLICAR or CONCILIAR
    porciones, falta = porciones_nc(odoo, o, publicadas)
    if falta and not (CONCILIAR or 'NC_NO_PUBLICADA' in falta or 'ESPERA_NC' in falta):
        return todas('REVISAR', falta)

    # Ya registrados (por UUID). Si la consulta falla, la excepcion sube: la orden va a ERROR.
    ya = {}
    for nombre, c in vigentes.items():
        v = ab_en_odoo(odoo, c['uuid'])
        if v:
            ya[nombre] = v
    if ya and len(ya) == len(vigentes):
        for nombre, c in sorted(vigentes.items()):
            fila(ab=nombre, ab_uuid=c['uuid'], ab_fecha=str(c['date'])[:10], ab_total=a_float(c['total']),
                 receptor_rfc=c.get('receiver_rfc'), revision='YA_REGISTRADO',
                 factura_odoo=', '.join(x['name'] or str(x['id']) for x in ya[nombre]))
        if (APLICAR or CONCILIAR) and o['odoo_so'] == '15':
            if falta:
                for f in filas:
                    f['conciliacion'] = f"REVISAR: {falta}"
            else:
                conciliar_orden(odoo_rw, odoo, cat, o, porciones, filas)
        return filas
    if ya:
        return todas('REVISAR', f"AB_PARCIALMENTE_EN_ODOO: {', '.join(sorted(ya))}")
    if falta:
        return todas('REVISAR', falta)

    total_abs = round(sum(a_float(c['total']) for c in cfdis), 2)
    total_nc = round(sum(p['total'] for p in porciones.values()), 2)
    dif = round(total_abs - total_nc, 2)
    envio = 0.0
    if abs(dif) > TOL * len(cfdis):
        if dif > 0 and len(cfdis) == 1:
            # El CFDI de Amazon trae un cargo que nuestra SO no tenia (el envio que
            # cobro Amazon). El AB va por su importe; la diferencia es residuo.
            envio = dif
        else:
            return todas('REVISAR', f"AB_NO_CUADRA_CON_NC: AB {total_abs:,.2f} vs NC de la orden {total_nc:,.2f}")
    if min(str(c['date'])[:10] for c in cfdis) < '2026-01-01':
        return todas('REVISAR', 'AB_DE_OTRO_ANIO')

    nc, lineas = (None, None)
    so18 = None
    if APLICAR:
        lineas = [l for p in porciones.values() for _, ls in p['ncs'] for l in ls]
        nc = {'name': ', '.join(p['fuente'] for p in porciones.values())}
        if o['odoo_so'] == '18':
            s = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', o['so'])]],
                                {'fields': ['id', 'partner_id'], 'limit': 1})
            so18 = s[0] if s else None
    elif len(cfdis) > 1:
        cur = db.cursor(dictionary=True)
        parejas, motivo = A01.emparejar_cfdi_con_envios(cur, o['orden'])
        cur.close()
        if not parejas:
            return todas('REVISAR', f"VARIOS_CFDI_SIN_REPARTO: {motivo}")

    if APLICAR:
        partes, motivo = repartir(A01, db, odoo, o['orden'], cfdis, lineas)
        if partes is None:
            return todas('REVISAR', motivo)
        if envio:
            c0 = cfdis[0]
            base_envio = round(a_float(c0['subtotal']) - a_float(c0['discount'])
                               - sum(a_float(l['price_subtotal']) for l in lineas), 2)
            if base_envio <= 0:
                return todas('REVISAR', f"AB_NO_CUADRA_CON_NC: el envio daria base {base_envio:,.2f}")
            partes[0][1].append(A01.comando_envio(base_envio, cat['01']))
    else:
        partes = [(c, None) for c in cfdis]

    nota_envio = (f"AB_MAYOR_QUE_NC: el CFDI trae {envio:,.2f} de envio que la SO no tenia (C-ENVIO); "
                  f"residuo en 105.01.006" if envio else '')
    for c, cmds in partes:
        f = fila(ab=nombre_ab(c), ab_uuid=c['uuid'], ab_fecha=str(c['date'])[:10], ab_total=a_float(c['total']),
                 receptor_rfc=c.get('receiver_rfc'), revision='LISTA', motivo='',
                 nc=nc['name'] if nc else ', '.join(p['fuente'] for p in porciones.values()),
                 nc_orden=total_nc, residuo_orden=dif if envio else '', notas=nota_envio)
        if APLICAR:
            if abs(total_comandos(cmds) - a_float(c['total'])) > TOL:
                f.update(resultado='REVISAR', motivo=f"LINEAS_NO_CUADRAN: lineas {total_comandos(cmds):,.2f} vs "
                                                     f"CFDI {a_float(c['total']):,.2f}")
                continue
            try:
                crear_ab(A01, odoo_rw, cat, o, c, cmds, nc, so18, cache, f)
            except Exception as e:
                f.update(resultado='ERROR', motivo=str(e)[:300])
            log.info(f"{o['orden']} {f['ab']}: {f.get('resultado')} {f.get('factura_odoo') or ''} {f.get('motivo') or ''}")
    if APLICAR and o['odoo_so'] == '15' and any(f.get('resultado') == 'REGISTRADO' for f in filas):
        try:
            conciliar_orden(odoo_rw, odoo, cat, o, porciones, filas)
        except Exception as e:
            for f in filas:
                f['conciliacion'] = f"ERROR: {str(e)[:200]}"
    return filas


def conciliar_orden(odoo_rw, odoo, cat, o, porciones, filas):
    """Orden de Odoo 15: concilia en la 105.01.006 el cargo de cada AB registrado
    contra el abono de cada NC de 32 que acredita la orden (una o dos globales, la
    NC de la primera pasada o la :RESTO). En cada NC, solo hasta lo que acredita a
    esa orden (la NC por global lleva varias). Odoo concilia por el menor de los
    dos saldos: si los dos pasan de esa porcion no se concilia (seria credito de
    otra orden) y queda SIN_CONCILIAR. Se confirma leyendo; no se reintenta."""
    ncs = [(nc, ls) for p in porciones.values() for nc, ls in p['ncs']]
    porcion_total = round(sum(a_float(l['price_total']) for _, ls in ncs for l in ls), 2)
    regs = [f for f in filas if f.get('resultado') in ('REGISTRADO', 'YA_REGISTRADO')
            or f.get('revision') == 'YA_REGISTRADO']
    for f in regs:
        f.update(nc=', '.join(nc['name'] for nc, _ in ncs), nc_orden=porcion_total)

    def cxc(move_id):
        return odoo.execute_kw('account.move.line', 'search_read',
                               [[('move_id', '=', move_id), ('account_id', '=', cat['cxc']),
                                 ('parent_state', '=', 'posted')]],
                               {'fields': ['id', 'amount_residual', 'reconciled']})

    def parciales(debitos, credito):
        if not debitos:
            return []
        return odoo.execute_kw('account.partial.reconcile', 'search_read',
                               [[('debit_move_id', 'in', debitos), ('credit_move_id', '=', credito)]],
                               {'fields': ['debit_move_id', 'amount']})

    lineas_nc = []
    for nc, ls in ncs:
        l = cxc(nc['id'])
        if len(l) != 1:
            for f in regs:
                f['conciliacion'] = f"REVISAR: NC_SIN_UNA_LINEA_EN_105.01.006 ({nc['name']}: {len(l)} lineas)"
            return
        lineas_nc.append({'nc': nc['name'], 'linea': l[0]['id'],
                          'porcion': round(sum(a_float(x['price_total']) for x in ls), 2)})
    lineas_ab = {}
    for f in regs:
        m = ab_en_odoo(odoo, f['ab_uuid'])
        m = [x for x in m if x['move_type'] == 'out_invoice']
        ls = cxc(m[0]['id']) if len(m) == 1 else []
        if len(ls) != 1:
            f['conciliacion'] = f"REVISAR: AB_SIN_UNA_LINEA_EN_105.01.006 ({len(m)} facturas, {len(ls)} lineas)"
            continue
        lineas_ab[f['ab']] = ls[0]

    def saldo(linea_id):
        return a_float(odoo.execute_kw('account.move.line', 'read', [[linea_id]],
                                       {'fields': ['amount_residual']})[0]['amount_residual'])

    ids_ab = [x['id'] for x in lineas_ab.values()]
    for f in regs:
        ln = lineas_ab.get(f['ab'])
        if not ln:
            continue
        estados, conciliado = [], 0.0
        for x in lineas_nc:
            previas = parciales(ids_ab, x['linea'])
            propia = round(sum(a_float(p['amount']) for p in previas if p['debit_move_id'][0] == ln['id']), 2)
            if propia:
                estados.append(f"YA_CONCILIADA {x['nc']} {propia:,.2f}")
                conciliado += propia
                continue
            restante = round(x['porcion'] - sum(a_float(p['amount']) for p in previas), 2)
            residuo_ab, residuo_nc = saldo(ln['id']), -saldo(x['linea'])
            if residuo_ab <= 0.005:
                break
            if restante <= 0.005:
                continue                       # la porcion de la orden en esa NC ya esta conciliada
            if residuo_nc <= 0.005:
                estados.append(f"NC_SIN_SALDO {x['nc']}")
                continue
            if min(residuo_ab, residuo_nc) > restante + TOL:
                estados.append(f"SIN_CONCILIAR {x['nc']}: AB {residuo_ab:,.2f} y NC {residuo_nc:,.2f} pasan de "
                               f"lo que acredita a la orden ({restante:,.2f})")
                pend = o.setdefault('pend_conc', {'abs': [], 'ncs': {}})
                if (f, ln['id']) not in pend['abs']:
                    pend['abs'].append((f, ln['id']))
                pend['ncs'][x['linea']] = restante
                continue
            try:
                ejecutar_sin_retorno(odoo_rw, 'account.move.line', 'reconcile', [ln['id'], x['linea']])
            except OdooWriteUncertain as e:
                log.warning(f"{o['orden']} {f['ab']}: conciliacion incierta, se verifica leyendo: {e}")
            except xmlrpc.client.Fault as e:
                estados.append(f"CONCILIACION_RECHAZADA {x['nc']}: {str(e)[:120]}")
                continue
            hecho = round(sum(a_float(p['amount']) for p in parciales([ln['id']], x['linea'])), 2)
            estados.append(f"CONCILIADA {x['nc']} {hecho:,.2f}" if hecho else f"NO_QUEDO_CONCILIADA {x['nc']}")
            conciliado += hecho
            log.info(f"{o['orden']} {f['ab']}: {estados[-1]}")
        malos = [e for e in estados if not e.startswith(('CONCILIADA', 'YA_CONCILIADA'))]
        if not estados:
            estado = 'SIN_PORCION: la NC de la orden ya estaba conciliada con otro AB'
        elif malos:
            estado = 'REVISAR: ' + '; '.join(estados)
        elif all(e.startswith('YA_CONCILIADA') for e in estados):
            estado = 'YA_CONCILIADA'
        else:
            estado = 'CONCILIADA'
        f.update(conciliacion=estado, conciliado=round(conciliado, 2))
    total = round(sum(B.a_num(f.get('conciliado')) for f in regs), 2)
    total_ab = round(sum(B.a_num(f.get('ab_total')) for f in regs), 2)
    for f in regs:
        f['residuo_orden'] = round(total_ab - total, 2)
        if abs(total_ab - total) > 0.005 or abs(porcion_total - total) > 0.005:
            nota = (f"abierto en 105.01.006: AB {total_ab - total:,.2f}, NC de la orden "
                    f"{porcion_total - total:,.2f}")
            f['notas'] = f"{f.get('notas') or ''} | {nota}".strip(' |')


def conciliar_grupos(odoo_rw, odoo, ordenes):
    """Segundo paso: ordenes con SIN_CONCILIAR que comparten NC. Se concilian juntas
    (AB + NC en una llamada) solo si el saldo de cada NC del grupo es exactamente lo
    que acredita a esas ordenes: ningun credito de otra orden entra. Confirma leyendo."""
    def saldo(linea_id):
        return a_float(odoo.execute_kw('account.move.line', 'read', [[linea_id]],
                                       {'fields': ['amount_residual']})[0]['amount_residual'])
    grupos = []
    for o in ordenes:
        ncs = set(o['pend_conc']['ncs'])
        nuevo = {'ordenes': [o], 'ncs': set(ncs)}
        for g in [g for g in grupos if g['ncs'] & ncs]:
            nuevo['ordenes'] += g['ordenes']
            nuevo['ncs'] |= g['ncs']
            grupos.remove(g)
        grupos.append(nuevo)
    for g in grupos:
        filas_ab = [(f, l) for o in g['ordenes'] for f, l in o['pend_conc']['abs']]
        etiqueta = ', '.join(o['orden'] for o in g['ordenes'])
        porcion = defaultdict(float)
        for o in g['ordenes']:
            for l, r in o['pend_conc']['ncs'].items():
                porcion[l] += r
        # Solo las NC "limpias": su saldo es exactamente lo que acreditan a estas ordenes.
        # Una NC con saldo de otras ordenes (devoluciones sin AB) no entra.
        limpias = sorted(l for l in g['ncs'] if abs(-saldo(l) - porcion[l]) <= 0.01)
        if not limpias:
            for f, _ in filas_ab:
                f['conciliacion'] += " | GRUPO: la NC tiene saldo de otras ordenes; no se concilia"
            continue
        lineas_ab = sorted({l for _, l in filas_ab})
        try:
            ejecutar_sin_retorno(odoo_rw, 'account.move.line', 'reconcile', lineas_ab + limpias)
        except OdooWriteUncertain as e:
            log.warning(f"Grupo {etiqueta}: conciliacion incierta, se verifica leyendo: {e}")
        except xmlrpc.client.Fault as e:
            for f, _ in filas_ab:
                f['conciliacion'] += f" | GRUPO: CONCILIACION_RECHAZADA {str(e)[:100]}"
            continue
        parc = odoo.execute_kw('account.partial.reconcile', 'search_read',
                               [[('debit_move_id', 'in', lineas_ab), ('credit_move_id', 'in', limpias)]],
                               {'fields': ['debit_move_id', 'amount']})
        por_ab = defaultdict(float)
        for p in parc:
            por_ab[p['debit_move_id'][0]] += a_float(p['amount'])
        fuera = round(sum(porcion[l] for l in g['ncs'] if l not in limpias), 2)
        for f, l in filas_ab:
            f['conciliado'] = round(B.a_num(f.get('conciliado')) + por_ab[l], 2)
            f['conciliacion'] = (f"CONCILIADA_EN_GRUPO ({len(g['ordenes'])} ordenes, "
                                 f"{sum(porcion[x] for x in limpias):,.2f} de NC)")
            if fuera:
                f['conciliacion'] = (f"REVISAR: CONCILIADA_EN_GRUPO_PARCIAL ({len(g['ordenes'])} ordenes, "
                                     f"{sum(porcion[x] for x in limpias):,.2f} de NC; {fuera:,.2f} en NC con "
                                     f"saldo de otras ordenes quedan SIN_CONCILIAR)")
        for o in g['ordenes']:
            regs = [f for f, _ in o['pend_conc']['abs']]
            total = round(sum(B.a_num(f.get('conciliado')) for f in regs), 2)
            total_ab = round(sum(B.a_num(f.get('ab_total')) for f in regs), 2)
            for f in regs:
                f['residuo_orden'] = round(total_ab - total, 2)
                nota = re.split(r'\s*\|?\s*abierto en 105', f.get('notas') or '')[0]
                if abs(total_ab - total) > 0.005:
                    nota = f"{nota} | abierto en 105.01.006 tras el grupo: AB {total_ab - total:,.2f}".strip(' |')
                f['notas'] = nota
        log.info(f"Grupo {etiqueta}: conciliado {sum(por_ab.values()):,.2f} de {sum(porcion.values()):,.2f} de NC")


# =============================================================================

def main():
    global TAX_ID, GENERICO
    validar_entorno()
    if not FECHA.startswith('2026-12'):
        sys.exit(f"--fecha {FECHA}: el AB del lote 2 va con fecha contable de diciembre de 2026")
    ordenes = cargar_ordenes()
    log.info(f"{len(ordenes)} orden(es) con CFDI de Amazon. Fecha contable {FECHA}")
    A01 = cargar_01({o['orden'] for o in ordenes})
    TAX_ID = A01.TAX_ID_MARKETPLACES
    odoo_rw = OdooModelProxy(timeout=300)
    lectura = B.SoloLectura(odoo_rw)
    db = get_db_connection()

    lock = candado(lectura)
    if FECHA <= lock:
        sys.exit(f"PERIODO_CERRADO: el candado de Odoo esta en {lock} y la fecha contable es {FECHA}")
    cat = {'01': A01.cargar_catalogos(lectura), 'cxc': get_account_id(lectura, CXC_AMAZON)}
    if not cat['01'].get('diario_b2b'):
        sys.exit("No existe el diario AMZB")
    team = lectura.execute_kw('crm.team', 'search', [[('name', '=', 'Team_Amazon')]], {'limit': 1})
    cat['team'] = team[0] if team else False
    gen = lectura.execute_kw('product.product', 'search', [[('default_code', '=', PRODUCTO_GENERICO)]],
                             {'context': {'active_test': False}})
    GENERICO = {'producto': gen[0], 'cuenta': get_account_id(lectura, CUENTA_VENTAS)} if len(gen) == 1 else None
    if not cat['01'].get('producto_envio'):
        sys.exit("No existe el producto C-ENVIO")

    previa = set()
    if APLICAR:
        ruta = B.ultimo_archivo(f'lote2_ab_{ENTORNO}_simulacion', 'csv')
        if not ruta:
            sys.exit("--aplicar necesita una simulacion previa (corre sin --aplicar)")
        previa = {(r['orden_amazon'], r['ab']) for r in B.leer_csv(ruta) if r['revision'] == 'LISTA'}
        log.info(f"Simulacion de referencia: {ruta}")

    salida, cache = [], {}
    procesadas = []
    for i, o in enumerate(ordenes, 1):
        if APLICAR and not any((o['orden'], ab) in previa for ab in o['abs_base']):
            continue
        try:
            salida += procesar(A01, db, lectura, odoo_rw, cat, o, cache)
            procesadas.append(o)
        except Exception as e:
            salida += [{'orden_amazon': o['orden'], 'so': o['so'], 'odoo_so': o['odoo_so'],
                        'documento': o['documento'], 'ab': ab, 'revision': 'REVISAR',
                        'motivo': f"ERROR_DE_LECTURA: {str(e)[:200]}"} for ab in o['abs_base']]
        if i % 25 == 0:
            log.info(f"  ...{i}/{len(ordenes)} ordenes")
    db.close()
    if APLICAR or CONCILIAR:
        grupo = [o for o in procesadas if o.get('pend_conc')]
        if grupo:
            try:
                conciliar_grupos(odoo_rw, lectura, grupo)
            except Exception as e:
                log.error(f"Conciliacion por grupo: {e}")

    pasada = 'aplicar' if APLICAR else ('conciliar' if CONCILIAR else 'simulacion')
    ruta = B.ruta_salida(f'lote2_ab_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, salida, COLUMNAS)
    log.info('')
    log.info(f"=== 37 lote 2, AB en diciembre ({pasada}, {ENTORNO}, fecha {FECHA}) ===")
    por = defaultdict(lambda: [set(), 0, 0.0])
    for f in salida:
        k = por[(f.get('odoo_so'), f.get('revision'), f.get('resultado') or '', clave_motivo(f.get('motivo')))]
        k[0].add(f['orden_amazon'])
        k[1] += 1
        k[2] += B.a_num(f.get('ab_total'))
    for (so, rev, res, mot), (ords, n, imp) in sorted(por.items(), key=lambda x: [str(v) for v in x[0]]):
        log.info(f"   SO Odoo {so:<3} {rev:<13} {res:<13} {mot:<26} {len(ords):>4} ordenes {n:>4} AB ${imp:>13,.2f}")
    conc = defaultdict(lambda: [0, 0.0])
    for f in salida:
        if f.get('conciliacion'):
            k = conc[clave_motivo(f['conciliacion']) or f['conciliacion'][:26]]
            k[0] += 1
            k[1] += B.a_num(f.get('conciliado'))
    for estado, (n, imp) in sorted(conc.items()):
        log.info(f"   Conciliacion NC-AB (Odoo 15): {estado:<28} {n:>4} AB  conciliado ${imp:>13,.2f}")
    log.info(f"CSV: {ruta}")


def clave_motivo(motivo):
    m = re.match(r'[A-Z][A-Z0-9_]{3,}', motivo or '')
    return m.group(0)[:26] if m else ''


TAX_ID = None
GENERICO = None

if __name__ == '__main__':
    main()
