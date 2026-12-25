"""
03_loader_mkp_credit_notes.py
-----------------------------
LOADER DE NOTAS DE CREDITO DE TIKTOK Y COPPEL (MKP=TIKTOK | COPPEL).

Toma las devoluciones CLASSIFIED y crea en Odoo una NC (out_refund) por
devolucion, contra la factura que la ampara. La NC queda publicada, timbrada
(solo produccion) y SIN CONCILIAR; la concilia 04. Mismo mecanismo que Amazon
(07) y Walmart (03).

REGLAS (playbook 4.2.1, 4.5 y F-77, F-84, F-101)
  Tipo  Diario  Ingreso      Costo (copiado de la factura, por pieza)
  A     DEV     402.01.003   regresa a la 205.06.003 y se concilia con la factura
  B     DEV     402.01.001   107.06.001, con la posicion fiscal tipo B
  C     BON     402.01.002   sin costo (producto BON_SRV)
  - Importe: lo que se le devolvio al cliente. El cupon de TikTok no va en la NC.
    Hasta $1.00 de diferencia, manda la factura.
  - IVA: el mismo impuesto de la factura (39, 38 o 14).
  - CxC, receptor y forma de pago: los de la factura. A publico general, uso S01.
  - Fecha: la de emision. Relacion 01 al UUID de la factura.
  - Ligada a la linea de la SO y a la factura (F-101).

QUE FACTURA
  La unica publicada y viva de la SO. Si una NC manual ya la revirtio (p. ej. una
  refacturacion a nombre del cliente), se usa la que quedo vigente.
  Devolucion por el total: todas las lineas de la factura.
  Devolucion de algunas piezas: su linea, por SKU.

NO SE EMITE (queda en la tabla y se reevalua en cada corrida)
  NO_INVOICE  SIN_FACTURA, FACTURA_SIN_CFDI
  ON_HOLD     NC_MANUAL_PREVIA    una NC manual ya acredito la venta
              VARIAS_FACTURAS     mas de una factura viva
              FACTURA_GLOBAL      la factura ampara varias SO
              TOTAL_DISTINTO      se devolvio todo lo pagado y la factura es por
                                  otro importe (p. ej. las del 1a1 con el cupon
                                  de TikTok sumado): Finanzas define
              YA_ACREDITADA       la factura no tiene saldo por acreditar
              SKU_NO_FACTURADO    la pieza no esta en la factura
              CXC_INCORRECTA, IMPUESTO_FACTURA

BLINDAJES (CLAUDE.md seccion 6)
  ref = AUTONC:<orden>:<devolucion>. Antes del create se busca por ref y se relee
  la factura; si la lectura falla, no se crea. Las escrituras no se reintentan:
  un create incierto se resuelve leyendo. Cinco timbrados fallidos seguidos
  detienen la corrida. Kestra: concurrency 1.

VARIABLES
  MKP_NC_DRY_RUN       por defecto 1: lee Odoo y dice que haria
  MKP_NC_ORDER_IDS     solo esas ordenes (ignora MKP_NC_EMITIR_DESDE)
  MKP_NC_EMITIR_DESDE  fecha minima de la devolucion
  MKP_NC_MAX           tope de NC creadas por corrida (en pruebas, 20)
"""

import os
import sys
import json
import logging
import xmlrpc.client
from datetime import timedelta

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

from _mkp_nc_common import (TBL_REFUNDS, NC_PREFIX, DRY_RUN, EMITIR_DESDE, ORDER_IDS, CFG, TOLERANCIA,
                            ACCOUNT_DEV_TRANSITO, leer, sr, sumar, causa_corta, resumen_por_clave,
                            escribir_csv, mismo_sku, sku_de_producto)
from _mkp_common import (ENTORNO, MARKETPLACE, FUENTE, IDEMPOTENCY_PREFIX, PARTNER_ID_PUBLICO_GENERAL,
                         KESTRA_EXECUTION_ID, OdooModelProxy, OdooWriteUncertain, validar_entorno, banner,
                         notify_slack, get_db_connection, get_account_id, ejecutar_sin_retorno, a_float,
                         ahora_cdmx)

DIARIO = {'A': 'DEV', 'B': 'DEV', 'C': 'BON'}
CUENTA_INGRESO = {'A': '402.01.003', 'B': '402.01.001', 'C': '402.01.002'}
# Mapea 205.06.003 -> 107.06.001. Es la que ya usa Amazon en produccion.
POSICION_FISCAL_B = 'AMZ NC Devolución (tipo B)'
PRODUCTO_BONIFICACION, PRODUCTO_ENVIO = 'BON_SRV', 'C-ENVIO'
DO_STAMPING = (ENTORNO == 'prod')
STUCK_PROCESSING_HORAS = 6
MAX_TIMBRES_FALLIDOS = 5
_tope = os.getenv('MKP_NC_MAX', '').strip()
MAX_NC = int(_tope) if _tope else (None if ENTORNO == 'prod' else 20)

# En seco no se crea nada: lo que se acreditaria se recuerda aqui para que la
# siguiente devolucion de la misma factura lo vea. {factura_id: importe}
EN_SECO = {}


class NoEmitir(Exception):
    """La devolucion no se emite: status y causa (mismo patron que Walmart)."""
    def __init__(self, status, causa):
        super().__init__(causa)
        self.status, self.causa = status, causa


# =============================================================================
# MYSQL
# =============================================================================

def reset_stuck_processing(db):
    """PROCESSING viejo (corrida que murio) -> CLASSIFIED. Es seguro: antes de
    crear se busca la NC por su ref."""
    cur = db.cursor()
    cur.execute(f"""UPDATE {TBL_REFUNDS} SET status = 'CLASSIFIED'
                    WHERE marketplace = %s AND status = 'PROCESSING'
                      AND processed_at < (NOW() - INTERVAL %s HOUR)""", (MARKETPLACE, STUCK_PROCESSING_HORAS))
    db.commit()
    if cur.rowcount:
        log.warning(f"Liberadas {cur.rowcount} devoluciones atoradas en PROCESSING.")
    cur.close()


def fetch_clasificadas(db):
    filas = leer(db, f"""
        SELECT id, mkp_order_id AS orden, ml_claim_id AS devolucion, source_event, refund_type AS tipo,
               refund_scope AS alcance, refund_amount, odoo_so_name AS so, ml_money_taken_date AS fecha, raw_json
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status = 'CLASSIFIED'
        ORDER BY ml_money_taken_date, id""", (MARKETPLACE,))
    filas = [r for r in filas if (r['orden'] in ORDER_IDS if ORDER_IDS else str(r['fecha'])[:10] >= EMITIR_DESDE)]
    for r in filas:
        r['raw'], r['importe'] = json.loads(r['raw_json']), a_float(r['refund_amount'])
        r['ref'] = f"{NC_PREFIX}{r['orden']}:{r['devolucion']}"
    return filas


def claim(db, rid):
    cur = db.cursor()
    cur.execute(f"""UPDATE {TBL_REFUNDS} SET status = 'PROCESSING', processed_at = NOW()
                    WHERE id = %s AND status = 'CLASSIFIED'""", (rid,))
    db.commit()
    ganado = cur.rowcount > 0
    cur.close()
    return ganado


def actualizar(db, rid, status, error_log=None, factura=None, nc=None, uuid=None):
    factura, nc = factura or {}, nc or {}
    cur = db.cursor()
    cur.execute(f"""
        UPDATE {TBL_REFUNDS}
        SET status = %s, error_log = %s, processed_at = NOW(),
            retry_count_loader = COALESCE(retry_count_loader, 0) + %s,
            odoo_invoice_id = COALESCE(%s, odoo_invoice_id), odoo_invoice_name = COALESCE(%s, odoo_invoice_name),
            original_amount = COALESCE(%s, original_amount), cfdi_uuid_related = COALESCE(%s, cfdi_uuid_related),
            odoo_refund_id = COALESCE(%s, odoo_refund_id), odoo_refund_name = COALESCE(%s, odoo_refund_name),
            cfdi_uuid = COALESCE(%s, cfdi_uuid)
        WHERE id = %s
    """, (status, error_log, 1 if status == 'ERROR' else 0, factura.get('id'), factura.get('name') or None,
          factura.get('amount_total'), factura.get('l10n_mx_edi_cfdi_uuid') or None,
          nc.get('id'), nc.get('name') or None, uuid or None, rid))
    db.commit()
    cur.close()


# =============================================================================
# ODOO: LECTURAS
# =============================================================================

CAMPOS_MOVE = ['id', 'name', 'ref', 'state', 'move_type', 'amount_total', 'invoice_origin', 'invoice_date',
               'partner_id', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_payment_method_id', 'reversed_entry_id']
CAMPOS_LINEA = ['id', 'move_id', 'product_id', 'product_uom_id', 'name', 'quantity', 'price_unit', 'discount',
                'price_total', 'tax_ids', 'sale_line_ids']


def cargar_catalogos(odoo):
    cat = {'cuenta': {c: get_account_id(odoo, c) for c in
                      set(CUENTA_INGRESO.values()) | {FUENTE['cxc'], ACCOUNT_DEV_TRANSITO}},
           'diario': {}, 'impuestos': {}}
    for codigo in sorted(set(DIARIO.values())):
        j = odoo.execute_kw('account.journal', 'search', [[('code', '=', codigo)]], {'limit': 1})
        if not j:
            raise Exception(f"No existe el diario {codigo} en Odoo.")
        cat['diario'][codigo] = j[0]
    for clave, codigo in (('bonificacion', PRODUCTO_BONIFICACION), ('envio', PRODUCTO_ENVIO)):
        p = sr(odoo, 'product.product', [('default_code', '=', codigo)], ['id', 'uom_id', 'type'], limit=1)
        if not p or p[0]['type'] != 'service':
            raise Exception(f"No existe el producto de servicio {codigo} en Odoo.")
        cat[clave] = p[0]
    # La posicion fiscal solo sirve si mapea hacia la 107.06.001.
    fp = odoo.execute_kw('account.fiscal.position', 'search', [[('name', '=', POSICION_FISCAL_B)]], {'limit': 1})
    if not fp or not odoo.execute_kw('account.fiscal.position.account', 'search_count', [[
            ('position_id', '=', fp[0]), ('account_dest_id', '=', cat['cuenta'][ACCOUNT_DEV_TRANSITO])]]):
        raise Exception(f"No existe la posicion fiscal '{POSICION_FISCAL_B}' hacia la {ACCOUNT_DEV_TRANSITO}.")
    cat['posicion_b'] = fp[0]
    return cat


def es_nuestra(nc):
    return (nc['ref'] or '').startswith(NC_PREFIX)


def documentos_de_so(odoo, so):
    """(facturas vivas, NC vivas) de la SO. Facturas: las ligadas a la SO y las que
    la traen como origen o referencia exactos. NC: tambien las que solo la nombran
    en el texto (las manuales no traen la liga). La busqueda por texto va solo
    sobre las NC: en todas las facturas tarda ~9 s por SO."""
    nombre, viva = so['name'], ('state', '!=', 'cancel')
    facturas = sr(odoo, 'account.move', [
        '&', '&', ('move_type', '=', 'out_invoice'), viva,
        '|', '|', ('id', 'in', so['invoice_ids']), ('invoice_origin', '=', nombre),
        ('ref', '=', f"{IDEMPOTENCY_PREFIX}{nombre}")], CAMPOS_MOVE, order='id asc')
    ncs = sr(odoo, 'account.move', [
        '&', '&', ('move_type', '=', 'out_refund'), viva,
        '|', '|', '|', ('id', 'in', so['invoice_ids']), ('reversed_entry_id', 'in', [f['id'] for f in facturas]),
        ('invoice_origin', 'ilike', nombre), ('ref', 'ilike', nombre)], CAMPOS_MOVE, order='id asc')
    return facturas, ncs


def quitar_revertidas(facturas, ncs):
    """Descarta la factura que revirtio completa cada NC manual: la que dice la NC
    o, si no dice (refacturacion del portal), la de publico general por el mismo
    total. Devuelve (facturas vigentes, NC manuales sin explicar)."""
    vigentes, sin_explicar = {f['id']: f for f in facturas}, []
    for nc in ncs:
        if es_nuestra(nc):
            continue
        origen = nc['reversed_entry_id'][0] if nc['reversed_entry_id'] else None
        candidatas = [f for f in vigentes.values() if (f['id'] == origen if origen else
                      f['partner_id'][0] == PARTNER_ID_PUBLICO_GENERAL and len(vigentes) > 1)
                      and abs(a_float(f['amount_total']) - a_float(nc['amount_total'])) <= TOLERANCIA]
        if candidatas:
            vigentes.pop(candidatas[0]['id'])
        else:
            sin_explicar.append(nc)
    return list(vigentes.values()), sin_explicar


def elegir_factura(facturas, ncs):
    """La unica factura publicada que ampara la venta, o lanza NoEmitir."""
    if not facturas:
        raise NoEmitir('NO_INVOICE', 'SIN_FACTURA: la SO no tiene factura en Odoo')
    globales = [f['name'] for f in facturas if ',' in (f['invoice_origin'] or '')]
    if globales:
        raise NoEmitir('ON_HOLD', f"FACTURA_GLOBAL: {', '.join(globales)} ampara varias SO")
    vigentes, manuales = quitar_revertidas(facturas, ncs)
    if manuales or not vigentes:
        nombres = ', '.join(str(n['name'] or n['id']) for n in ncs if not es_nuestra(n))
        raise NoEmitir('ON_HOLD', f"NC_MANUAL_PREVIA: la SO ya tiene {nombres}")
    publicadas = [f for f in vigentes if f['state'] == 'posted']
    if not publicadas:
        raise NoEmitir('NO_INVOICE', 'SIN_FACTURA: la SO solo tiene un borrador')
    if len(vigentes) > 1:
        raise NoEmitir('ON_HOLD', f"VARIAS_FACTURAS: {', '.join(str(f['name'] or f['id']) for f in vigentes)}")
    if DO_STAMPING and not publicadas[0]['l10n_mx_edi_cfdi_uuid']:
        raise NoEmitir('NO_INVOICE', f"FACTURA_SIN_CFDI: {publicadas[0]['name']} no tiene UUID")
    return publicadas[0]


def impuesto_de(odoo, factura, lineas, cat):
    """El impuesto de la factura ({id, price_include}); tiene que ser uno solo e
    IVA 16 % de venta."""
    ids = {t for l in lineas for t in l['tax_ids']}
    if len(ids) != 1 or any(len(l['tax_ids']) != 1 for l in lineas):
        raise NoEmitir('ON_HOLD', f"IMPUESTO_FACTURA: {factura['name']} no lleva un solo impuesto en sus lineas")
    tax = ids.pop()
    if tax not in cat['impuestos']:
        cat['impuestos'][tax] = odoo.execute_kw('account.tax', 'read', [[tax]], {
            'fields': ['id', 'amount', 'type_tax_use', 'price_include']})[0]
    t = cat['impuestos'][tax]
    if t['type_tax_use'] != 'sale' or a_float(t['amount']) != 16:
        raise NoEmitir('ON_HOLD', f"IMPUESTO_FACTURA: el impuesto de {factura['name']} no es IVA 16% de venta")
    return t


def revisar_cxc(odoo, factura, cat):
    cuentas = {l['account_id'][0] for l in sr(odoo, 'account.move.line', [
        ('move_id', '=', factura['id']), ('account_type', '=', 'asset_receivable')], ['account_id'])}
    if cuentas != {cat['cuenta'][FUENTE['cxc']]}:
        raise NoEmitir('ON_HOLD', f"CXC_INCORRECTA: {factura['name']} no esta en la {FUENTE['cxc']}")


def buscar_nc(odoo, ref):
    return sr(odoo, 'account.move', [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
                                     ('ref', '=', ref)], CAMPOS_MOVE, order='id asc')


# =============================================================================
# QUE SE ACREDITA (sin Odoo: es lo que prueba test_mkp_nc.py)
# =============================================================================

def precio(total, impuesto):
    """Precio unitario que da ese total con IVA."""
    return round(total, 2) if impuesto['price_include'] else round(total / 1.16, 2)


def renglon_de(linea, piezas, unitario=None):
    """Linea de NC a partir de una de la factura. unitario = otro precio."""
    return {'origen': linea, 'piezas': piezas,
            'vals': {'product_id': linea['product_id'][0], 'name': linea['name'], 'quantity': piezas,
                     'product_uom_id': linea['product_uom_id'][0] if linea['product_uom_id'] else False,
                     'price_unit': linea['price_unit'] if unitario is None else unitario,
                     'discount': linea['discount'] if unitario is None else 0.0}}


def armar_renglones(r, factura, lineas, acreditado, usadas, impuesto, cat):
    """(renglones, total esperado con IVA). acreditado = importe de nuestras NC
    previas de esta factura; usadas = {product_id: piezas} de esas NC."""
    raw, total_f = r['raw'], round(a_float(factura['amount_total']), 2)
    envio_f = [l for l in lineas if l['product_id'] and l['product_id'][0] == cat['envio']['id']]
    productos = [l for l in lineas if l['product_id'] and l not in envio_f and a_float(l['quantity']) > 0]
    # El 1a1 no siempre facturo el envio: lo que no se facturo no se acredita.
    importe = r['importe'] if envio_f else round(raw['producto'], 2)
    if acreditado > 0.005 and acreditado >= total_f - 0.005:
        raise NoEmitir('ON_HOLD', f"YA_ACREDITADA: nuestras NC ya cubren {factura['name']}")

    if r['tipo'] == 'C':
        if importe > total_f - acreditado + 0.005:
            raise NoEmitir('ON_HOLD', f"YA_ACREDITADA: la bonificacion de {importe:,.2f} no cabe en lo que queda "
                                      f"de {factura['name']} ({total_f - acreditado:,.2f})")
        ligas = productos[0] if productos else lineas[0]
        bon = cat['bonificacion']
        return [{'origen': ligas, 'piezas': 0, 'vals': {
            'product_id': bon['id'], 'product_uom_id': bon['uom_id'][0], 'quantity': 1, 'discount': 0.0,
            'name': f"{PRODUCTO_BONIFICACION}-{r['orden']}", 'price_unit': precio(importe, impuesto)}}], importe

    # Devolucion por el total de la factura.
    if acreditado <= 0.005 and abs(importe - total_f) <= TOLERANCIA:
        return [renglon_de(l, a_float(l['quantity'])) for l in lineas if a_float(l['quantity']) > 0], total_f
    if not raw['lineas'] or (raw.get('pagado') and abs(r['importe'] - raw['pagado']) <= 0.02 and acreditado <= 0.005):
        raise NoEmitir('ON_HOLD', f"TOTAL_DISTINTO: se devolvio todo lo pagado ({r['importe']:,.2f}) y "
                                  f"{factura['name']} es de {total_f:,.2f} (cupon {a_float(raw.get('cupon')):,.2f})")

    # Devolucion de algunas piezas: cada una contra su linea, por SKU.
    renglones, total, libres = [], 0.0, {}
    for l in productos:
        ya = min(usadas.get(l['product_id'][0], 0), a_float(l['quantity']))
        usadas[l['product_id'][0]] = usadas.get(l['product_id'][0], 0) - ya
        libres[l['id']] = a_float(l['quantity']) - ya
    por_sku = {}
    for x in raw['lineas']:
        g = por_sku.setdefault(x['sku'], [0, 0.0])
        g[0] += x['piezas']
        g[1] += x['importe']
    for sku, (piezas, monto) in por_sku.items():
        suyas = [l for l in productos if mismo_sku(sku_de_producto(l['product_id']), sku)]
        if not suyas:
            raise NoEmitir('ON_HOLD', f"SKU_NO_FACTURADO: {sku} no esta en {factura['name']}")
        linea = next((l for l in suyas if libres[l['id']] >= piezas - 0.001), None)
        if not linea:
            raise NoEmitir('ON_HOLD', f"YA_ACREDITADA: {factura['name']} no tiene {piezas} pieza(s) de {sku} "
                                      f"sin acreditar")
        libres[linea['id']] -= piezas
        facturado = round(a_float(linea['price_total']) * piezas / a_float(linea['quantity']), 2)
        if abs(facturado - monto) <= TOLERANCIA:
            renglones.append(renglon_de(linea, piezas))
            total += facturado
        else:
            renglones.append(renglon_de(linea, piezas, precio(monto / piezas, impuesto)))
            total += monto
    if envio_f and raw['envio'] > 0:
        renglones.append(renglon_de(envio_f[0], 1, precio(raw['envio'], impuesto)))
        total += raw['envio']
    total = round(total, 2)
    if total > total_f - acreditado + 0.005:
        raise NoEmitir('ON_HOLD', f"YA_ACREDITADA: la devolucion de {total:,.2f} no cabe en lo que queda de "
                                  f"{factura['name']} ({total_f - acreditado:,.2f})")
    return renglones, total


def lineas_de_costo(tipo, renglones, cogs, partner_id, cat):
    """Costo de la NC: el de la factura, al reves y por pieza. B: la 205.06.003 se
    cambia por la 107.06.001. A: la misma cuenta. C: nada. cogs = lineas de costo
    de la factura por linea de origen. Devuelve (comandos, importe)."""
    comandos, importe = [], 0.0
    if tipo == 'C':
        return comandos, importe
    for g in renglones:
        for c in cogs.get(g['origen']['id'], []):
            monto = round(max(a_float(c['debit']), a_float(c['credit'])) / (a_float(c['quantity']) or 1)
                          * g['piezas'], 2)
            if monto <= 0:
                continue
            puente = a_float(c['credit']) > 0      # el puente va al haber en la factura
            cuenta = cat['cuenta'][ACCOUNT_DEV_TRANSITO] if puente and tipo == 'B' else c['account_id'][0]
            comandos.append((0, 0, {
                'display_type': 'cogs', 'account_id': cuenta, 'partner_id': partner_id, 'quantity': g['piezas'],
                'product_id': c['product_id'][0] if c['product_id'] else False, 'name': (c['name'] or '')[:64],
                'debit': monto if puente else 0, 'credit': 0 if puente else monto}))
            importe += monto if puente else 0
    return comandos, round(importe, 2)


# =============================================================================
# ODOO: ESCRITURAS
# =============================================================================

def armar_vals(r, so, factura, renglones, impuesto, cat, fecha):
    cuenta = cat['cuenta'][CUENTA_INGRESO[r['tipo']]]
    publico = factura['partner_id'][0] == PARTNER_ID_PUBLICO_GENERAL
    vals = {
        'ref': r['ref'], 'move_type': 'out_refund', 'journal_id': cat['diario'][DIARIO[r['tipo']]],
        'partner_id': factura['partner_id'][0], 'invoice_origin': so['name'],
        'invoice_date': fecha, 'date': fecha, 'team_id': so['team_id'][0],
        'invoice_line_ids': [(0, 0, dict(g['vals'], tax_ids=[(6, 0, [impuesto['id']])], account_id=cuenta))
                             for g in renglones],
        'l10n_mx_edi_payment_policy': 'PUE',
        # Publico general solo admite S01; un cliente con RFC, G02 (devoluciones).
        'l10n_mx_edi_usage': 'S01' if publico else 'G02',
    }
    if r['tipo'] == 'B':
        vals['fiscal_position_id'] = cat['posicion_b']
    if factura['l10n_mx_edi_payment_method_id']:
        vals['l10n_mx_edi_payment_method_id'] = factura['l10n_mx_edi_payment_method_id'][0]
    if factura['l10n_mx_edi_cfdi_uuid']:
        vals['l10n_mx_edi_cfdi_origin'] = f"01|{factura['l10n_mx_edi_cfdi_uuid']}"
    return vals


def crear_y_publicar(odoo, r, vals, total, costo_cmds, cat):
    """Crea, completa, verifica y publica. Devuelve el id de la NC."""
    try:
        nc_id = odoo.execute_kw('account.move', 'create', [vals])
    except OdooWriteUncertain as e:
        encontrada = buscar_nc(odoo, r['ref'])
        if not encontrada:
            raise NoEmitir('ERROR', f"WRITE_UNCERTAIN en create: {e}")
        nc_id = encontrada[0]['id']
    except xmlrpc.client.Fault as e:
        raise NoEmitir('ERROR', f"CREATE_RECHAZADO: {e.faultString[-400:]}")

    de_cxc = odoo.execute_kw('account.move.line', 'search', [[
        ('move_id', '=', nc_id), ('account_type', '=', 'asset_receivable')]])
    odoo.execute_kw('account.move', 'write', [[nc_id], {
        'line_ids': [(1, i, {'account_id': cat['cuenta'][FUENTE['cxc']]}) for i in de_cxc] + costo_cmds}],
        {'context': {'tracking_disable': True}})
    borrador = a_float(odoo.execute_kw('account.move', 'read', [[nc_id]],
                                       {'fields': ['amount_total']})[0]['amount_total'])
    if abs(borrador - total) > 0.05:
        odoo.execute_kw('account.move', 'unlink', [[nc_id]])
        raise NoEmitir('ON_HOLD', f"IMPORTE_BORRADOR: la NC daba {borrador:,.2f} y debe ser {total:,.2f}. Se borro "
                                  f"el borrador")
    # move_reverse_cancel: Odoo no recalcula el costo copiado de la factura. Sin
    # reversed_entry_id todavia, no la concilia con la factura.
    try:
        odoo.execute_kw('account.move', 'action_post', [[nc_id]], {'context': {'move_reverse_cancel': True}})
    except OdooWriteUncertain as e:
        log.warning(f"{r['ref']}: post incierto, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        raise NoEmitir('ERROR', f"NC_EN_BORRADOR: fallo el post de la NC {nc_id}: {e.faultString[-400:]}")
    return nc_id


def completar(odoo, nc_id, factura, renglones):
    """Ligas que se escriben ya publicada: linea de venta (para que la SO muestre
    la NC) y factura (sin disparar la conciliacion). La factura va al final: una
    NC con factura es una NC completa."""
    nc = odoo.execute_kw('account.move', 'read', [[nc_id]], {'fields': CAMPOS_MOVE})[0]
    if nc['state'] != 'posted':
        raise NoEmitir('ERROR', f"NC_NO_PUBLICADA: la NC {nc_id} quedo en {nc['state']}")
    sueltas = sr(odoo, 'account.move.line', [('move_id', '=', nc_id), ('display_type', '=', 'product'),
                                             ('sale_line_ids', '=', False)], ['id', 'product_id'])
    for g in renglones:
        linea = next((l for l in sueltas if l['product_id'] and l['product_id'][0] == g['vals']['product_id']), None)
        if linea and g['origen']['sale_line_ids']:
            sueltas.remove(linea)
            odoo.execute_kw('account.move.line', 'write', [[linea['id']], {
                'sale_line_ids': [(4, g['origen']['sale_line_ids'][0])]}])
    if not nc['reversed_entry_id']:
        odoo.execute_kw('account.move', 'write', [[nc_id], {'reversed_entry_id': factura['id']}])
    return nc


def conciliar_costo_a(odoo, nc_id, renglones, cogs):
    """Tipo A: el producto nunca salio, asi que el puente de la factura sigue
    abierto. Se concilia con el de la NC, cuenta por cuenta."""
    de_factura = [c for g in renglones for c in cogs.get(g['origen']['id'], []) if a_float(c['credit']) > 0]
    if any(c['reconciled'] for c in de_factura):
        return 'ABIERTO: el puente de la factura ya estaba conciliado'
    for cuenta in {c['account_id'][0] for c in de_factura}:
        de_nc = odoo.execute_kw('account.move.line', 'search', [[
            ('move_id', '=', nc_id), ('display_type', '=', 'cogs'), ('account_id', '=', cuenta)]])
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile',
                             de_nc + [c['id'] for c in de_factura if c['account_id'][0] == cuenta])
    abiertas = odoo.execute_kw('account.move.line', 'search_count', [[
        ('id', 'in', [c['id'] for c in de_factura]), ('reconciled', '=', False)]])
    return 'PARCIAL contra la factura' if abiertas else 'CONCILIADO con la factura'


def postear_log(odoo, nc, r, so, factura, costo):
    raw = r['raw']
    texto = '\n'.join([
        f"Nota de credito por devolucion de {FUENTE['etiqueta']} (03_loader_mkp_credit_notes.py)",
        f"Orden: {r['orden']} | SO: {so['name']} | Devolucion: {raw.get('order_refund_id') or r['devolucion']}",
        f"Tipo {r['tipo']} | Motivo: {raw.get('motivo')} | {raw.get('tipo_mkp')} | "
        f"{', '.join(str(l['sku']) + ' x ' + str(l['piezas']) for l in raw['lineas']) or 'orden completa'}",
        f"Devuelto al cliente el {str(r['fecha'])[:10]}: producto {a_float(raw['producto']):,.2f} + envio "
        f"{a_float(raw['envio']):,.2f} | NC: {a_float(nc['amount_total']):,.2f}",
        f"Cupon del marketplace (no va en la NC): {a_float(raw.get('cupon')):,.2f}",
        f"Factura: {factura['name']} | UUID {factura['l10n_mx_edi_cfdi_uuid'] or 'n/d'}",
        f"Costo: {costo}", "Se publica sin conciliar; la concilia 04_conciliacion_mkp_nc.py.",
        f"Ejecucion Kestra: {KESTRA_EXECUTION_ID}"])
    for modelo, rid in (('account.move', nc['id']), ('sale.order', so['id']), ('account.move', factura['id'])):
        try:
            odoo.execute_kw(modelo, 'message_post', [rid], {'body': texto, 'message_type': 'comment'})
        except Exception as e:
            log.warning(f"No se pudo escribir el log en {modelo} {rid}: {e}")


# =============================================================================
# UNA DEVOLUCION
# =============================================================================

def procesar(odoo, r, cat, fila):
    so = sr(odoo, 'sale.order', [('name', '=', r['so'])],
            ['id', 'name', 'state', 'team_id', 'invoice_ids', 'effective_date'])
    if not so:
        raise NoEmitir('NO_SO', f"SIN_SO: {r['so']} no existe en Odoo")
    so = so[0]
    fila['so_estado'] = so['state']

    previas = buscar_nc(odoo, r['ref'])
    if previas and previas[0]['state'] != 'posted':
        raise NoEmitir('ERROR', f"NC_EN_BORRADOR: {previas[0]['id']} ya existe para {r['ref']}; publicarla o "
                                f"borrarla a mano")
    if previas and previas[0]['reversed_entry_id']:
        # Corrida anterior que no alcanzo a guardar en MySQL: se adopta.
        nc = previas[0]
        factura = odoo.execute_kw('account.move', 'read', [[nc['reversed_entry_id'][0]]], {'fields': CAMPOS_MOVE})[0]
        fila.update(factura=factura['name'], nc=nc['name'], nc_total=a_float(nc['amount_total']), costo='adoptada')
        return 'ADOPTARIA' if DRY_RUN else 'ODOO_NC_POSTED', factura, nc

    # El tipo manda segun Odoo al correr la NC (Jero, 10-dic): la replica puede ir atras.
    if r['tipo'] in ('A', 'B') and bool(so['effective_date']) != (r['tipo'] == 'B'):
        raise NoEmitir('CLASSIFIED', f"SALIDA_CAMBIO: la SO {'ya' if so['effective_date'] else 'no'} tiene salida en "
                                     f"Odoo; se vuelve a clasificar")

    facturas, ncs = documentos_de_so(odoo, so)
    factura = elegir_factura(facturas, ncs)
    fila.update(factura=factura['name'], factura_total=a_float(factura['amount_total']),
                factura_uuid=factura['l10n_mx_edi_cfdi_uuid'] or '')
    lineas = sr(odoo, 'account.move.line', [('move_id', '=', factura['id']), ('display_type', '=', 'product')],
                CAMPOS_LINEA, order='id asc')
    impuesto = impuesto_de(odoo, factura, lineas, cat)
    revisar_cxc(odoo, factura, cat)

    nuestras = [n for n in ncs if es_nuestra(n) and n['reversed_entry_id']
                and n['reversed_entry_id'][0] == factura['id'] and n['ref'] != r['ref']]
    acreditado = round(sum(a_float(n['amount_total']) for n in nuestras) + EN_SECO.get(factura['id'], 0.0), 2)
    usadas = {}
    for l in (sr(odoo, 'account.move.line', [('move_id', 'in', [n['id'] for n in nuestras]),
                                             ('display_type', '=', 'product')], ['product_id', 'quantity'])
              if nuestras else []):
        usadas[l['product_id'][0]] = usadas.get(l['product_id'][0], 0) + a_float(l['quantity'])

    renglones, total = armar_renglones(r, factura, lineas, acreditado, usadas, impuesto, cat)
    cogs = {}
    if r['tipo'] != 'C':
        for c in sr(odoo, 'account.move.line', [
                ('cogs_origin_id', 'in', [g['origen']['id'] for g in renglones]), ('display_type', '=', 'cogs')],
                ['id', 'cogs_origin_id', 'account_id', 'product_id', 'name', 'debit', 'credit', 'quantity',
                 'reconciled'], order='id asc'):
            cogs.setdefault(c['cogs_origin_id'][0], []).append(c)
    fecha = ahora_cdmx().strftime('%Y-%m-%d')
    vals = armar_vals(r, so, factura, renglones, impuesto, cat, fecha)
    costo_cmds, costo_importe = lineas_de_costo(r['tipo'], renglones, cogs, factura['partner_id'][0], cat)
    destino = ('sin costo (bonificacion)' if r['tipo'] == 'C' else 'SIN_COSTO en la factura' if not costo_cmds
               else ACCOUNT_DEV_TRANSITO if r['tipo'] == 'B' else '205.06.003')
    fila.update(nc_total=total, diferencia=round(total - r['importe'], 2), fecha=fecha,
                cuenta_ingreso=CUENTA_INGRESO[r['tipo']], cuenta_costo=destino, costo_importe=costo_importe,
                impuesto=impuesto['id'], relacion_cfdi=vals.get('l10n_mx_edi_cfdi_origin', ''))

    # --- REVALIDACION FAIL-CLOSED: si esta lectura falla, no se crea ---
    try:
        previas = buscar_nc(odoo, r['ref'])
        vigente = odoo.execute_kw('account.move', 'read', [[factura['id']]],
                                  {'fields': ['state', 'l10n_mx_edi_cfdi_uuid']})[0]
    except Exception as e:
        raise NoEmitir('CLASSIFIED', f"SIN_REVALIDAR: no se pudo leer Odoo, no se crea: {str(e)[:200]}")
    if vigente['state'] != 'posted' or (DO_STAMPING and not vigente['l10n_mx_edi_cfdi_uuid']):
        raise NoEmitir('NO_INVOICE', f"SIN_FACTURA: {factura['name']} dejo de estar publicada o con CFDI")

    if DRY_RUN:
        EN_SECO[factura['id']] = EN_SECO.get(factura['id'], 0.0) + total
        fila['nc'] = f"(nueva en {DIARIO[r['tipo']]})"
        return 'CREARIA', factura, None

    nc_id = previas[0]['id'] if previas else crear_y_publicar(odoo, r, vals, total, costo_cmds, cat)
    nc = completar(odoo, nc_id, factura, renglones)
    costo = f"{costo_importe:,.2f} en {destino}"
    if r['tipo'] == 'A' and costo_cmds:
        try:
            costo += f" | {conciliar_costo_a(odoo, nc_id, renglones, cogs)}"
        except Exception as e:
            costo += f" | ERROR al conciliar: {str(e)[:150]}"
    fila.update(nc=nc['name'], nc_total=a_float(nc['amount_total']), costo=costo,
                diferencia=round(a_float(nc['amount_total']) - r['importe'], 2))
    postear_log(odoo, nc, r, so, factura, costo)
    return 'ODOO_NC_POSTED', factura, nc


def timbrar_si_falta(odoo, nc, etiqueta):
    """(uuid, causa). En pruebas el timbrado esta apagado. Decide el UUID que
    queda en Odoo, no la respuesta."""
    uuid = nc['l10n_mx_edi_cfdi_uuid']
    if uuid or not DO_STAMPING:
        return uuid or None, None
    error = None
    try:
        ctx = {'active_model': 'account.move', 'active_ids': [nc['id']]}
        wiz = odoo.execute_kw('account.move.send.wizard', 'create', [{'is_download_only': False}], {'context': ctx})
        odoo.execute_kw('account.move.send.wizard', 'action_send_and_print', [[wiz]], {'context': ctx})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            error = str(e)
    uuid = odoo.execute_kw('account.move', 'read', [[nc['id']]],
                           {'fields': ['l10n_mx_edi_cfdi_uuid']})[0]['l10n_mx_edi_cfdi_uuid']
    if uuid:
        return uuid, None
    log.warning(f"{etiqueta}: fallo el timbrado: {error}")
    return None, f"TIMBRADO_FALLIDO: {str(error or 'termino sin UUID')[:400]}"


def retimbrar_pendientes(odoo, db):
    """NC publicadas sin UUID (timbrado fallido en otra corrida). El SAT no timbra
    con mas de 72 h: las mas viejas se avisan y las atiende Finanzas."""
    limite = (ahora_cdmx() - timedelta(days=2)).strftime('%Y-%m-%d')
    vencidas, fallidos = [], 0
    for r in leer(db, f"""SELECT id, odoo_refund_id, odoo_refund_name FROM {TBL_REFUNDS}
                          WHERE marketplace = %s AND cfdi_uuid IS NULL AND odoo_refund_id IS NOT NULL
                            AND status = 'ODOO_NC_POSTED'""", (MARKETPLACE,)):
        nc = odoo.execute_kw('account.move', 'read', [[r['odoo_refund_id']]],
                             {'fields': ['id', 'state', 'invoice_date', 'l10n_mx_edi_cfdi_uuid']})[0]
        if nc['state'] != 'posted':
            continue
        if not nc['l10n_mx_edi_cfdi_uuid'] and str(nc['invoice_date']) < limite:
            vencidas.append(r['odoo_refund_name'])
            continue
        uuid, causa = timbrar_si_falta(odoo, nc, r['odoo_refund_name'])
        actualizar(db, r['id'], 'ODOO_NC_POSTED', causa, uuid=uuid)
        fallidos = 0 if uuid else fallidos + 1
        if fallidos >= MAX_TIMBRES_FALLIDOS:
            raise Exception(f"{fallidos} timbrados fallidos seguidos: el PAC no responde. No se crea ninguna NC.")
    if vencidas:
        log.warning(f"{len(vencidas)} NC sin timbrar con mas de 72 h: {', '.join(vencidas[:20])}")
        notify_slack(f":warning: NC {MARKETPLACE}: {len(vencidas)} sin timbrar y fuera de las 72 h del SAT: "
                     f"{', '.join(vencidas[:10])}")


COLUMNAS = ['orden', 'devolucion', 'evento', 'motivo', 'fecha_devolucion', 'tipo', 'alcance', 'sku', 'devuelto',
            'cupon', 'so', 'so_estado', 'factura', 'factura_total', 'factura_uuid', 'nc', 'nc_total', 'diferencia',
            'fecha', 'cuenta_ingreso', 'impuesto', 'cuenta_costo', 'costo_importe', 'relacion_cfdi', 'uuid',
            'costo', 'estado', 'causa']


def run():
    validar_entorno()
    db = get_db_connection()
    if not DRY_RUN:
        reset_stuck_processing(db)
    pendientes = fetch_clasificadas(db)
    log.info(f"{len(pendientes)} devolucion(es) "
             f"{'de MKP_NC_ORDER_IDS' if ORDER_IDS else 'desde ' + EMITIR_DESDE}"
             f" | tope: {MAX_NC or 'sin tope'} | timbrado: {'ENCENDIDO' if DO_STAMPING else 'APAGADO'}"
             f"{' | CORRIDA EN SECO' if DRY_RUN else ''}")
    odoo = OdooModelProxy()
    if DO_STAMPING and not DRY_RUN:
        retimbrar_pendientes(odoo, db)
    if not pendientes:
        db.close()
        return
    cat = cargar_catalogos(odoo)

    filas, acumulado, creadas, fallidos = [], {}, 0, 0
    for r in pendientes:
        if MAX_NC is not None and not DRY_RUN and creadas >= MAX_NC:
            log.info(f"Tope de {MAX_NC} NC alcanzado; el resto queda para la siguiente corrida.")
            break
        if fallidos >= MAX_TIMBRES_FALLIDOS:
            log.error(f"{fallidos} timbrados fallidos seguidos: el PAC no responde. No se crean mas NC.")
            break
        if not DRY_RUN and not claim(db, r['id']):
            continue
        fila = dict.fromkeys(COLUMNAS, '')
        fila.update(orden=r['orden'], devolucion=r['devolucion'], evento=r['source_event'],
                    motivo=r['raw'].get('motivo'), fecha_devolucion=str(r['fecha'])[:10], tipo=r['tipo'],
                    alcance=r['alcance'], sku=', '.join(str(l['sku']) for l in r['raw']['lineas']),
                    devuelto=r['importe'], cupon=r['raw'].get('cupon'), so=r['so'])
        factura = nc = uuid = causa = None
        try:
            status, factura, nc = procesar(odoo, r, cat, fila)
            if status == 'ODOO_NC_POSTED':
                creadas += 1
                # La NC ya existe: se guarda antes de timbrar, por si la corrida se corta.
                actualizar(db, r['id'], status, 'falta timbrar' if DO_STAMPING else None, factura=factura, nc=nc)
                uuid, causa = timbrar_si_falta(odoo, nc, r['ref'])
                fallidos = 0 if not causa else fallidos + 1
        except NoEmitir as e:
            status, causa = e.status, e.causa
        except Exception as e:
            # Con la NC publicada la fila conserva su estado: se perderia el timbrado.
            status = 'ODOO_NC_POSTED' if nc else 'ERROR'
            causa = f"{'WRITE_UNCERTAIN' if isinstance(e, OdooWriteUncertain) else 'EXCEPCION'}: {str(e)[-900:]}"
        fila.update(estado=status, causa=causa or '', uuid=uuid or '')
        filas.append(fila)
        if not DRY_RUN:
            actualizar(db, r['id'], status, causa, factura=factura, nc=nc, uuid=uuid)
        (log.info if status in ('ODOO_NC_POSTED', 'CREARIA', 'ADOPTARIA') else log.warning)(
            f"{r['orden']} [{r['tipo']}] {status} {fila['nc']} {causa or ''}".strip())
        sumar(acumulado, (status, r['tipo'], causa_corta(causa)), fila['nc_total'] or r['importe'])
    db.close()

    resumen_por_clave(log, 'ESTADO / TIPO / CAUSA', acumulado)
    escribir_csv(log, 'corrida_en_seco_nc' if DRY_RUN else 'lote_nc', COLUMNAS, filas)
    errores = [f for f in filas if f['estado'] == 'ERROR' or f['causa'].startswith('TIMBRADO_FALLIDO')]
    if errores and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: NC {MARKETPLACE}: {len(errores)} con error o sin timbrar ({TBL_REFUNDS}).")


if __name__ == '__main__':
    banner(f'LOADER DE NOTAS DE CREDITO -- {MARKETPLACE}')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el loader de notas de credito: {e}')
        sys.exit(1)
