"""
03_loader_wm_credit_notes.py
----------------------------
LOADER DE NOTAS DE CREDITO DE WALMART.

Toma las devoluciones CLASSIFIED y crea en Odoo una NC (out_refund) por pieza
devuelta, contra la factura que la ampara. La NC queda publicada y SIN
CONCILIAR; la concilia 04. Mismo mecanismo que 07_loader_amz_credit_notes.py.

REGLAS (playbook de Finanzas y correos de Jero para Amazon)
  Tipo  Diario  Ingreso      Costo (copiado de la factura)
  A     DEV     402.01.003   regresa a la cuenta puente de la factura y se
                             concilia con ella
  B     DEV     402.01.001   107.06.001, con la posicion fiscal tipo B
  C     BON     402.01.002   sin costo
  - Importe: el de la linea facturada, por pieza. Nunca el de Walmart.
  - IVA: el mismo impuesto de la factura (14 o 38).
  - CxC: la misma cuenta de la factura (105.01.007 o, en globales, 105.01.001).
  - Fecha: la de emision. Relacion 01 al UUID de la factura.
  - Receptor: el de la factura (publico general o el cliente del CFDI FI).
  - Tipo A o B: se confirma en Odoo al emitir, por la fecha efectiva de la SO
    (Jero, 10-dic-2026). Si 02 lo asigno con la replica atrasada, se corrige.
  - SO: toda NC queda ligada a su linea de venta (F-101). Si la linea de la
    factura no trae la liga, se usa la linea de la SO del mismo SKU; si no hay
    una sola, SIN_LINEA_SO y no se emite.
  - El diario WMNC es solo para NC que timbre Walmart: aqui no se usa.

QUE FACTURA
  La linea de factura ligada a la SO, con el SKU devuelto y el mismo precio
  (+-$1.00, antes de descuento) que aun tenga piezas sin acreditar.

NO SE EMITE (queda en la tabla y se reevalua en cada corrida)
  NO_INVOICE  SIN_FACTURA, FACTURA_SIN_CFDI
  ON_HOLD     NC_MANUAL_PREVIA       la SO ya tiene una NC que no es nuestra
              POSIBLE_NC_MANUAL      hay una NC manual sin SO ni factura, del
                                     mismo producto y precio, posterior a la
                                     devolucion
              DOBLE_CFDI             la SO tiene mas piezas facturadas que
                                     vendidas, o el pedido tiene un CFDI de
                                     Walmart sin importar por estar doble (lo
                                     resuelve 07 de facturacion)
              FACTURA_EN_CANCELACION el CFDI de la factura esta cancelado o en
                                     proceso
              PIEZA_NO_FACTURADA     la factura no incluye esa pieza (en las
                                     globales, linea en cantidad cero): no
                                     lleva NC
              SKU_NO_FACTURADO, PRECIO_DISTINTO, PIEZA_YA_ACREDITADA
              FI_POR_CONFIRMAR       factura que timbro Walmart
              GLOBAL_POR_CONFIRMAR   factura global
              FI_NO_VIGENTE          el SAT no da por vigente el CFDI FI
              FI_RECEPTOR_DISTINTO   la factura esta en Odoo a nombre de otro
                                     (p. ej. el contacto generico 'Walmart' del
                                     proceso manual) y no del cliente del CFDI:
                                     la NC saldria con el RFC equivocado
              CXC_INCORRECTA, IMPUESTO_FACTURA, TOTAL_DISTINTO
              SIN_LINEA_SO           no se puede ligar la NC a la SO
              RETORNO_SIN_SALIDA     sin fecha efectiva y con producto que
                                     regreso del cliente
              SALIDA_PENDIENTE       sin fecha efectiva y con un movimiento de
                                     almacen por hacer: si se valida despues de
                                     una NC tipo A, el costo queda mal
  Las FI y las globales esperan la respuesta de Finanzas: se encienden con
  WM_NC_SOBRE_FI=1 y WM_NC_SOBRE_GLOBAL=1 (en pruebas ya van encendidas).

BLINDAJES (CLAUDE.md seccion 6)
  ref = AUTONC:<pedido>:<devolucion>:<linea>. Antes del create se busca por ref
  y se relee la factura; si la lectura falla, no se crea. Las escrituras no se
  reintentan: un create incierto se resuelve leyendo. Kestra: concurrency 1.
  Corte a media escritura: la fila queda en NC_POR_COMPLETAR. La siguiente corrida
  empieza por ahi (retomar_incompletas), sin filtro de fechas ni de pedidos: la NC
  publicada se termina y se timbra; un borrador se borra y se vuelve a emitir. Con
  mas de una NC de la misma ref (NC_DUPLICADA) no se toca ninguna.
  Tres fallos seguidos al crear detienen la creacion. Cuenta para WM_NC_MAX toda
  NC que se empezo a escribir. Al retimbrar lo de otras corridas solo cuentan los de
  red (TIMBRADO_SIN_RESPUESTA): con tres, hoy no se crean NC nuevas, pero 04 y 05
  corren. Una NC que el PAC rechaza por su contenido (TIMBRADO_FALLIDO) no frena.
  Slack, en cada corrida: NC a medias o sin timbrar, y lo retenido con mas de
  WM_NC_DIAS_AVISO dias, por causa.

VARIABLES
  WM_NC_DRY_RUN       lee Odoo y dice que haria; no escribe nada
  WM_NC_ORDER_IDS     solo esos pedidos (ignora WM_NC_EMITIR_DESDE)
  WM_NC_EMITIR_DESDE  fecha minima en que se completo la devolucion
  WM_NC_MAX           tope de NC creadas por corrida (en pruebas, 20)
  WM_NC_TBL_BILLING   tabla con los CFDI de Walmart (solo lectura). En pruebas
                      se puede leer finance.mkp_billing_prod

SALIDA
  lote_nc_wm_<fecha>.csv o corrida_en_seco_nc_wm_<fecha>.csv en WM_REPORTE_DIR.
"""

import os
import re
import sys
import csv
import json
import logging
import xmlrpc.client
from datetime import datetime, timedelta

from _wm_nc_common import (TBL_REFUNDS, NC_PREFIX, DRY_RUN, EMITIR_DESDE, ORDER_IDS,
                           ACCOUNT_CXC_NACIONALES, ACCOUNT_DEV_TRANSITO,
                           NC_CORRECCION, NC_DE_OTROS, REEVALUABLES, leer, causa_corta, resumen_por_clave)
import _sat_descarga as sat
from _wm_common import (
    ENTORNO, MARKETPLACE, MKP_FENIX, TBL_BILLING, DO_STAMPING, ODOO_URL, ACCOUNT_WALMART_CXC, JOURNAL_WALMART_CODE,
    ST_DOBLE_CFDI,
    PARTNER_ID_PUBLICO_GENERAL, RFC_EMISOR, TOLERANCIA_TOTAL, STUCK_PROCESSING_MIN_AGE_HOURS,
    OdooModelProxy, OdooWriteUncertain, configurar_log, validar_entorno, banner, notify_slack,
    get_db_connection, get_account_id, get_journal_id, get_team_walmart, buscar_so, timbrar,
    facturas_existentes, ejecutar_sin_retorno, normalizar_uuid, mismo_sku, sku_de_producto,
    a_float, ahora_cdmx, descuento_con_iva,
)

configurar_log()
log = logging.getLogger(__name__)

DIARIO = {'A': 'DEV', 'B': 'DEV', 'C': 'BON'}
CUENTA_INGRESO = {'A': '402.01.003', 'B': '402.01.001', 'C': '402.01.002'}
# Mapea 205.06.003 -> 107.06.001. Es la que ya usa Amazon en produccion.
POSICION_FISCAL_B = os.getenv('WM_NC_FP_TIPO_B', 'AMZ NC Devolución (tipo B)').strip()
PRODUCTO_BONIFICACION = 'BON_SRV'
# NC manuales sin SO ni factura creadas hasta este dia: Finanzas ya las identifico
# (57, correo del 30-dic-2026) y ninguna es de una devolucion. No detienen nada.
NC_MANUALES_REVISADAS = '2026-12-23 23:59:59'
# Regimenes que admiten el uso G02 (catalogo c_UsoCFDI del SAT). Con otro, como el
# 605, el PAC rechaza la NC: va S01.
REGIMENES_G02 = {'601', '603', '606', '612', '616', '620', '621', '622', '623', '624', '625', '626'}


def encendido(variable):
    valor = os.getenv(variable, '').strip() or ('1' if ENTORNO == 'staging' else '0')
    return valor.lower() in ('1', 'true', 'si')


SOBRE_FI, SOBRE_GLOBAL = encendido('WM_NC_SOBRE_FI'), encendido('WM_NC_SOBRE_GLOBAL')
_tope = os.getenv('WM_NC_MAX', '').strip()
MAX_NC = int(_tope) if _tope else (None if ENTORNO == 'prod' else 20)
TBL_CFDI = os.getenv('WM_NC_TBL_BILLING', '').strip() or TBL_BILLING
if TBL_CFDI not in ('finance.mkp_billing_staging', 'finance.mkp_billing_prod'):
    raise Exception(f"WM_NC_TBL_BILLING invalida: '{TBL_CFDI}'")
REPORTE_DIR = os.getenv('WM_REPORTE_DIR', os.path.dirname(os.path.abspath(__file__)))

MAX_FALLOS_SEGUIDOS = 3
DIAS_AVISO = int(os.getenv('WM_NC_DIAS_AVISO', '7'))
# Errores de red: no dicen que hizo Odoo. Un xmlrpc.client.Fault si: hizo rollback.
ERRORES_RED = (OdooWriteUncertain, xmlrpc.client.ProtocolError, OSError)
# Odoo contesto, pero lo que fallo fue su conexion con el PAC.
PAC_SIN_SERVICIO = re.compile(r'time[d ]*out|conne(ct|x)ion|conexi[oó]n|HTTPS?Con|\b50[0234]\b|unavailable|no disponible',
                              re.IGNORECASE)

# En seco no se crea nada: las piezas que se acreditarian se recuerdan aqui
# para que la siguiente devolucion de la misma linea las vea.
EN_SECO = {}


class NoEmitir(Exception):
    """La devolucion no se emite: status y causa."""
    def __init__(self, status, causa):
        super().__init__(causa)
        self.status, self.causa = status, causa


def sr(odoo, modelo, dominio, campos, **kw):
    return odoo.execute_kw(modelo, 'search_read', [dominio], dict(fields=campos, **kw))


# =============================================================================
# MYSQL
# =============================================================================

def reset_stuck_processing(db):
    """PROCESSING viejo (corrida que murio) -> NC_POR_COMPLETAR: no se sabe si
    alcanzo a crear la NC. retomar_incompletas() lo averigua en Odoo."""
    cur = db.cursor()
    cur.execute(f"""UPDATE {TBL_REFUNDS} SET status = 'NC_POR_COMPLETAR'
                    WHERE marketplace = %s AND status = 'PROCESSING'
                      AND processed_at < (NOW() - INTERVAL %s HOUR)""",
                (MARKETPLACE, STUCK_PROCESSING_MIN_AGE_HOURS))
    db.commit()
    if cur.rowcount:
        log.warning(f"Liberadas {cur.rowcount} devoluciones atoradas en PROCESSING.")
    cur.close()


def leer_filas(db, condicion):
    filas = leer(db, f"""
        SELECT id, mkp_order_id AS orden, ml_claim_id AS devolucion, mp_refund_id AS linea, source_event,
               ml_transaction_type AS motivo, refund_type AS tipo, refund_amount, odoo_so_name AS so,
               ml_money_taken_date AS fecha, raw_json, error_log, odoo_invoice_id, odoo_refund_id, odoo_refund_name
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND {condicion}
        ORDER BY ml_money_taken_date, id""", (MARKETPLACE,))
    for r in filas:
        r['raw'] = json.loads(r['raw_json'])
        r['cantidad'] = int(r['raw'].get('cantidad') or 1)
        r['precio'] = a_float(r['refund_amount'])
        r['ref'] = f"{NC_PREFIX}{r['orden']}:{r['devolucion']}:{r['linea']}"
    return filas


def fetch_clasificadas(db):
    filas = leer_filas(db, "status = 'CLASSIFIED'")
    if ORDER_IDS:
        filas = [r for r in filas if r['orden'] in ORDER_IDS]
    else:
        filas = [r for r in filas if str(r['fecha'])[:10] >= EMITIR_DESDE]
    return filas


def claim(db, rid):
    cur = db.cursor()
    cur.execute(f"""UPDATE {TBL_REFUNDS} SET status = 'PROCESSING', processed_at = NOW()
                    WHERE id = %s AND status = 'CLASSIFIED'""", (rid,))
    db.commit()
    ganado = cur.rowcount > 0
    cur.close()
    return ganado


def corregir_tipo(db, r, tipo):
    """El tipo que dice Odoo manda sobre el que 02 asigno con la replica."""
    log.info(f"{r['orden']}: tipo {r['tipo']} -> {tipo}, segun la fecha efectiva de {r['so']} en Odoo")
    r['tipo'] = tipo
    if DRY_RUN:
        return
    cur = db.cursor()
    cur.execute(f"""UPDATE {TBL_REFUNDS} SET refund_type = %s, has_out_validated = %s, classification_reason = %s
                    WHERE id = %s""", (tipo, tipo == 'B', 'tipo corregido por 03 con la fecha efectiva de Odoo', r['id']))
    db.commit()
    cur.close()


def anotar_inicio(db, r, factura, linea_so):
    """Antes de escribir en Odoo: con que factura y linea de venta va la NC. Es lo
    que necesita retomar_incompletas() si la corrida se corta."""
    cur = db.cursor()
    cur.execute(f"""UPDATE {TBL_REFUNDS} SET raw_json = JSON_SET(raw_json, '$.linea_so', %s) WHERE id = %s""",
                (linea_so, r['id']))
    cur.close()
    actualizar(db, r['id'], 'PROCESSING', factura=factura)
    r['escribiendo'] = True


def tiene_doble(db, orden):
    """El pedido tiene un CFDI de Walmart en DOBLE_CFDI: 07 va a cancelar nuestra
    factura, o no la ha podido cancelar."""
    return bool(leer(db, f"""SELECT 1 FROM {TBL_CFDI} WHERE marketplace = %s AND status = %s
                              AND (mkp_order_id = %s OR mkp_order_id LIKE %s) LIMIT 1""",
                     (MARKETPLACE, ST_DOBLE_CFDI, orden, f"{orden}:%")))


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
          factura.get('amount_total'), normalizar_uuid(factura.get('l10n_mx_edi_cfdi_uuid')),
          nc.get('id'), nc.get('name') or None, uuid, rid))
    db.commit()
    cur.close()


def leer_cfdi_fi(db, uuid):
    """Receptor, total y descuento reales del CFDI que timbro Walmart: del
    repositorio de facturacion o, si no esta, del crawler. None si en ninguno."""
    for c in leer(db, f"""SELECT raw_json FROM {TBL_CFDI}
                          WHERE marketplace = %s AND mkp_order_id = %s""", (MKP_FENIX, f"CFDI:{uuid}")):
        raw = json.loads(c['raw_json'])
        return {'rfc': raw.get('receptor_rfc'), 'total': a_float(raw.get('total')),
                'descuento': descuento_con_iva(raw.get('descuento'))}
    for c in leer(db, """SELECT rfc_receptor, total_factura, descuento FROM somos_reyes.wm_fenix_invoices_report
                         WHERE uuid = %s LIMIT 1""", (uuid,)):
        return {'rfc': c['rfc_receptor'], 'total': a_float(c['total_factura']),
                'descuento': descuento_con_iva(c['descuento'])}
    return None


# =============================================================================
# ODOO: LECTURAS
# =============================================================================

CAMPOS_MOVE = ['id', 'name', 'ref', 'state', 'move_type', 'journal_id', 'amount_total', 'amount_residual',
               'invoice_origin', 'invoice_date', 'partner_id', 'l10n_mx_edi_cfdi_uuid',
               'l10n_mx_edi_payment_method_id', 'reversed_entry_id', 'narration', 'l10n_mx_edi_cfdi_origin']
CAMPOS_LINEA = ['id', 'move_id', 'product_id', 'product_uom_id', 'name', 'quantity', 'price_unit', 'discount',
                'price_total', 'price_subtotal', 'tax_ids', 'sale_line_ids']


def cargar_catalogos(odoo):
    cat = {'cuenta': {c: get_account_id(odoo, c) for c in
                      set(CUENTA_INGRESO.values()) | {ACCOUNT_WALMART_CXC, ACCOUNT_CXC_NACIONALES,
                                                      ACCOUNT_DEV_TRANSITO}},
           'diario': {c: get_journal_id(odoo, c) for c in set(DIARIO.values())},
           'diario_fi': get_journal_id(odoo, JOURNAL_WALMART_CODE), 'team': get_team_walmart(odoo)}
    p = sr(odoo, 'product.product', [('default_code', '=', PRODUCTO_BONIFICACION)], ['id', 'uom_id', 'type'], limit=1)
    if not p or p[0]['type'] != 'service':
        raise Exception(f"No existe el producto de servicio {PRODUCTO_BONIFICACION} en Odoo.")
    cat['bonificacion'] = p[0]
    # La posicion fiscal solo sirve si mapea hacia la 107.06.001.
    fp = odoo.execute_kw('account.fiscal.position', 'search', [[('name', '=', POSICION_FISCAL_B)]], {'limit': 1})
    if not fp or not odoo.execute_kw('account.fiscal.position.account', 'search_count', [[
            ('position_id', '=', fp[0]), ('account_dest_id', '=', cat['cuenta'][ACCOUNT_DEV_TRANSITO])]]):
        raise Exception(f"No existe la posicion fiscal '{POSICION_FISCAL_B}' hacia la {ACCOUNT_DEV_TRANSITO}.")
    cat['posicion_b'] = fp[0]
    return cat


def es_nuestra(nc):
    return (nc['ref'] or '').startswith(NC_PREFIX)


def cargar_nc_sin_liga(odoo, team):
    """NC manuales del equipo Walmart que no dicen a que SO ni a que factura
    corresponden: [{sku, precio, fecha, nombre}]."""
    ncs = [n for n in sr(odoo, 'account.move', [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
                                                ('team_id', '=', team), ('reversed_entry_id', '=', False),
                                                ('create_date', '>', NC_MANUALES_REVISADAS)],
                         CAMPOS_MOVE) if not es_nuestra(n)]
    lineas = sr(odoo, 'account.move.line', [('move_id', 'in', [n['id'] for n in ncs]),
                                            ('display_type', '=', 'product')], CAMPOS_LINEA) if ncs else []
    texto = {n['id']: f"{n['ref'] or ''} {n['invoice_origin'] or ''} {n['narration'] or ''}" for n in ncs}
    for l in lineas:
        texto[l['move_id'][0]] += f" {l['name'] or ''}"
    datos = {n['id']: n for n in ncs if not re.search(r'SO\d{7,}|\b6000\d{11}\b', texto[n['id']])}
    return [{'sku': sku_de_producto(l['product_id']), 'nombre': datos[l['move_id'][0]]['name'],
             'precio': a_float(l['price_total']) / (a_float(l['quantity']) or 1),
             'fecha': str(datos[l['move_id'][0]]['invoice_date'] or '')}
            for l in lineas if l['move_id'][0] in datos]


def es_global(odoo, factura, so):
    """Factura a publico general con piezas de varias SO. No basta la coma en
    invoice_origin: INV/2026/00459 trae 98 SO y ninguna coma."""
    if ',' in (factura['invoice_origin'] or ''):
        return True
    return factura['partner_id'][0] == PARTNER_ID_PUBLICO_GENERAL and bool(odoo.execute_kw(
        'sale.order.line', 'search', [[('invoice_lines.move_id', '=', factura['id']), ('order_id', '!=', so['id'])]],
        {'limit': 1}))


def documentos_de_so(odoo, so):
    """(lineas de factura de la SO, {id: factura}, [NC vivas de la SO]). Las
    lineas salen de la liga con la SO, que es lo unico que distingue su pieza
    dentro de una factura global; sin liga, de las facturas propias de la SO."""
    ligadas = set()
    for l in sr(odoo, 'sale.order.line', [('order_id', '=', so['id'])], ['invoice_lines']):
        ligadas |= set(l['invoice_lines'])
    lineas = sr(odoo, 'account.move.line', [('id', 'in', list(ligadas)), ('display_type', '=', 'product')],
                CAMPOS_LINEA) if ligadas else []
    propias = [f['id'] for f in facturas_existentes(odoo, so['name'], so)
               if ',' not in (f['invoice_origin'] or '')]
    vistas = {l['move_id'][0] for l in lineas}
    sueltas = [i for i in propias if i not in vistas]
    if sueltas:
        lineas += sr(odoo, 'account.move.line', [('move_id', 'in', sueltas), ('display_type', '=', 'product')],
                     CAMPOS_LINEA)
    ids = sorted({l['move_id'][0] for l in lineas})
    moves = {m['id']: m for m in sr(odoo, 'account.move', [('id', 'in', ids), ('state', '!=', 'cancel')],
                                    CAMPOS_MOVE)} if ids else {}
    facturas = {i: m for i, m in moves.items() if m['move_type'] == 'out_invoice'}
    for f in facturas.values():
        f['global'] = es_global(odoo, f, so)
    unicas = [i for i, f in facturas.items() if not f['global']]
    ncs = {i: m for i, m in moves.items() if m['move_type'] == 'out_refund'}
    for m in sr(odoo, 'account.move', [
            '&', '&', ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
            '|', '|', '|', '|', ('reversed_entry_id', 'in', unicas), ('invoice_origin', 'ilike', so['name']),
            ('ref', 'ilike', so['name']), ('narration', 'ilike', so['name']),
            ('invoice_line_ids.name', 'ilike', so['name'])], CAMPOS_MOVE):
        ncs[m['id']] = m
    return [l for l in lineas if l['move_id'][0] in facturas], facturas, list(ncs.values())


def quitar_revertidas(facturas, ncs):
    """Descarta las facturas que una NC manual ya revirtio completas (p. ej.
    las duplicadas 'Facturado por Walmart'). Devuelve las NC manuales que
    quedan sin explicar."""
    pendientes, revertidas = [], set()
    for nc in ncs:
        if es_nuestra(nc):
            continue
        if nc['name'] in NC_CORRECCION:
            corregida = next((f for f in facturas.values() if f['name'] == NC_CORRECCION[nc['name']]), None)
            if not corregida or es_contra(nc, corregida):
                revertidas |= {corregida['id']} if corregida else set()
                continue
        origen = nc['reversed_entry_id'][0] if nc['reversed_entry_id'] else None
        f = facturas.get(origen)
        if f and a_float(nc['amount_total']) >= a_float(f['amount_total']) - TOLERANCIA_TOTAL:
            revertidas.add(origen)
        elif origen not in revertidas:
            pendientes.append(nc)
    for i in revertidas:
        facturas.pop(i)
    return pendientes


def es_contra(nc, factura):
    """True si nuestra NC es contra esa factura. Una que se quedo a medias no trae
    reversed_entry_id: decide el UUID relacionado y, sin el, cuenta para todas."""
    if nc['reversed_entry_id']:
        return nc['reversed_entry_id'][0] == factura['id']
    relacion = normalizar_uuid((nc.get('l10n_mx_edi_cfdi_origin') or '').split('|')[-1])
    return not relacion or relacion == normalizar_uuid(factura['l10n_mx_edi_cfdi_uuid'])


def piezas_acreditadas(odoo, ncs, factura, suyas, bonificacion_id):
    """Piezas que nuestras NC ya acreditaron a la factura, solo de esta SO (ncs son
    las de la SO). suyas: las lineas de la factura con el producto devuelto.
    Una bonificacion (tipo C) lleva BON_SRV: su pieza la dice la linea de venta, y
    cuantas son, el importe. Sin liga (NC a medias) cuenta para cualquier producto."""
    ids = [n['id'] for n in ncs if es_nuestra(n) and es_contra(n, factura)]
    lineas = sr(odoo, 'account.move.line', [('move_id', 'in', ids), ('display_type', '=', 'product')],
                ['product_id', 'quantity', 'price_total', 'sale_line_ids']) if ids else []
    producto_id, ventas = suyas[0]['product_id'][0], {s for l in suyas for s in l['sale_line_ids']}
    piezas = 0.0
    for l in lineas:
        producto = l['product_id'][0] if l['product_id'] else None
        if producto == producto_id:
            piezas += a_float(l['quantity'])
        elif producto == bonificacion_id and (not l['sale_line_ids'] or not ventas or ventas & set(l['sale_line_ids'])):
            de = next((x for x in suyas if set(x['sale_line_ids']) & set(l['sale_line_ids'])), suyas[0])
            unitario = a_float(de['price_total']) / a_float(de['quantity'])
            piezas += round(a_float(l['price_total']) / unitario, 2) if unitario else 1.0
    return piezas


def elegir_linea(odoo, db, r, so, cat):
    """(factura, linea) de la pieza devuelta, o lanza NoEmitir."""
    lineas, facturas, ncs = documentos_de_so(odoo, so)
    tenia = bool(facturas)
    manuales = quitar_revertidas(facturas, ncs)
    if manuales or (tenia and not facturas):
        nombres = ', '.join(str(n['name'] or n['id']) for n in ncs if not es_nuestra(n))
        raise NoEmitir('ON_HOLD', f"NC_MANUAL_PREVIA: la SO ya tiene {nombres}")
    hay_borrador = any(f['state'] != 'posted' for f in facturas.values())
    facturas = {i: f for i, f in facturas.items() if f['state'] == 'posted'}
    lineas = [l for l in lineas if l['move_id'][0] in facturas]
    if not facturas:
        raise NoEmitir('NO_INVOICE', f"SIN_FACTURA: la SO ({so['state']}) no tiene factura publicada"
                                     f"{'; hay un borrador' if hay_borrador else ''}")

    sku = r['raw'].get('sku')
    del_sku = [l for l in lineas if mismo_sku(sku_de_producto(l['product_id']), sku)]
    if not del_sku:
        raise NoEmitir('ON_HOLD', f"SKU_NO_FACTURADO: {sku} no esta en "
                                  f"{', '.join(f['name'] for f in facturas.values())}")
    # Finanzas dejo en cero, dentro de las globales, piezas que se devolvieron
    # antes de facturar: nunca se facturaron y no llevan NC.
    en_cero = sorted({facturas[l['move_id'][0]]['name'] for l in del_sku if a_float(l['quantity']) <= 0})
    del_sku = [l for l in del_sku if a_float(l['quantity']) > 0]
    if not del_sku:
        raise NoEmitir('ON_HOLD', f"PIEZA_NO_FACTURADA: {', '.join(en_cero)} trae {sku} en cantidad cero")

    pedidas = {l['id']: a_float(l['product_uom_qty']) for l in sr(
        odoo, 'sale.order.line', [('order_id', '=', so['id'])], ['product_uom_qty'])}
    vendidas = sum(pedidas.get(s, 0) for s in {s for l in del_sku for s in l['sale_line_ids']})
    facturadas = sum(a_float(l['quantity']) for l in del_sku)
    if vendidas and facturadas > vendidas + 0.001:
        nombres = ', '.join(sorted({facturas[l['move_id'][0]]['name'] for l in del_sku}))
        raise NoEmitir('ON_HOLD', f"DOBLE_CFDI: {facturadas:g} pieza(s) de {sku} facturadas y {vendidas:g} "
                                  f"vendidas: {nombres}")

    # Precio de la pieza antes de descuento: el CFDI de Walmart puede traer uno
    # (03 de facturacion lo importa ya restado) y Walmart devuelve el precio
    # completo. La NC sale por lo facturado.
    for f in facturas.values():
        es_fi = clase_de_factura(f, cat) == 'FI' and f['l10n_mx_edi_cfdi_uuid']
        f['cfdi'] = leer_cfdi_fi(db, normalizar_uuid(f['l10n_mx_edi_cfdi_uuid'])) if es_fi else None
    unitario = r['precio'] / r['cantidad']
    precios = {l['id']: round(a_float(l['price_unit']) * 1.16
                              + a_float((facturas[l['move_id'][0]]['cfdi'] or {}).get('descuento'))
                              / a_float(l['quantity']), 2) for l in del_sku}
    mismo_precio = [l for l in del_sku if abs(precios[l['id']] - unitario) <= TOLERANCIA_TOTAL]
    if not mismo_precio:
        raise NoEmitir('ON_HOLD', f"PRECIO_DISTINTO: Walmart devolvio {unitario:,.2f} por pieza y se facturo a "
                                  f"{', '.join(format(p, ',.2f') for p in sorted(set(precios.values())))}")
    # La SO puede traer una linea por pieza: lo ya acreditado a una factura se
    # reparte entre sus lineas, en orden, y se toma la primera con saldo.
    usadas = {}
    for l in sorted(mismo_precio, key=lambda x: x['id']):
        clave = (l['move_id'][0], l['product_id'][0])
        if clave not in usadas:
            suyas = [x for x in del_sku if (x['move_id'][0], x['product_id'][0]) == clave]
            usadas[clave] = (piezas_acreditadas(odoo, ncs, facturas[clave[0]], suyas, cat['bonificacion']['id'])
                             + EN_SECO.get((so['id'],) + clave, 0))
        consumidas = min(usadas[clave], a_float(l['quantity']))
        usadas[clave] -= consumidas
        if a_float(l['quantity']) - consumidas >= r['cantidad'] - 0.001:
            return facturas[l['move_id'][0]], l
    if facturadas < vendidas - 0.001:
        raise NoEmitir('ON_HOLD', f"PIEZA_NO_FACTURADA: se facturaron {facturadas:g} de {vendidas:g} pieza(s) "
                                  f"de {sku} y las facturadas ya tienen NC")
    raise NoEmitir('ON_HOLD', f"PIEZA_YA_ACREDITADA: nuestras NC ya cubren las piezas de {sku}")


def clase_de_factura(factura, cat):
    """FI = la timbro Walmart a nombre del cliente (tambien las que el proceso
    manual dejo en INV); GLOBAL = varias SO; PG = individual a publico general."""
    if factura.get('global') or ',' in (factura['invoice_origin'] or ''):
        return 'GLOBAL'
    if (factura['journal_id'][0] == cat['diario_fi']
            or factura['partner_id'][0] != PARTNER_ID_PUBLICO_GENERAL):
        return 'FI'
    return 'PG'


def revisar_factura(odoo, r, factura, linea, cat, nc_sin_liga, clase):
    """Candados sobre la factura elegida. Devuelve el id de su CxC."""
    uuid = normalizar_uuid(factura['l10n_mx_edi_cfdi_uuid'])
    if clase == 'FI' and not SOBRE_FI:
        raise NoEmitir('ON_HOLD', f"FI_POR_CONFIRMAR: {factura['name']} la timbro Walmart; falta que Finanzas "
                                  f"confirme quien emite la NC")
    if clase == 'GLOBAL' and not SOBRE_GLOBAL:
        raise NoEmitir('ON_HOLD', f"GLOBAL_POR_CONFIRMAR: {factura['name']} es global; falta que Finanzas "
                                  f"confirme la NC parcial")
    if not uuid and (DO_STAMPING or clase == 'FI'):
        raise NoEmitir('NO_INVOICE', f"FACTURA_SIN_CFDI: {factura['name']} no tiene UUID")
    if len(linea['tax_ids']) != 1:
        raise NoEmitir('ON_HOLD', f"IMPUESTO_FACTURA: {factura['name']} trae {len(linea['tax_ids'])} impuestos")
    t = odoo.execute_kw('account.tax', 'read', [linea['tax_ids']], {'fields': ['amount', 'type_tax_use']})[0]
    if t['type_tax_use'] != 'sale' or a_float(t['amount']) != 16:
        raise NoEmitir('ON_HOLD', f"IMPUESTO_FACTURA: el impuesto de {factura['name']} no es IVA 16% de venta")
    cuentas = {l['account_id'][0] for l in sr(odoo, 'account.move.line', [
        ('move_id', '=', factura['id']), ('account_type', '=', 'asset_receivable')], ['account_id'])}
    permitidas = {cat['cuenta'][ACCOUNT_WALMART_CXC], cat['cuenta'][ACCOUNT_CXC_NACIONALES]}
    if len(cuentas) != 1 or not cuentas <= permitidas:
        raise NoEmitir('ON_HOLD', f"CXC_INCORRECTA: {factura['name']} no esta en la {ACCOUNT_WALMART_CXC} "
                                  f"ni en la {ACCOUNT_CXC_NACIONALES}")
    # NC manual sin ninguna liga que podria ser de esta misma devolucion.
    parecidas = sorted({n['nombre'] for n in nc_sin_liga
                        if mismo_sku(n['sku'], r['raw'].get('sku')) and n['fecha'] >= str(r['fecha'])[:10]
                        and abs(n['precio'] - r['precio'] / r['cantidad']) <= 0.05})
    if parecidas:
        raise NoEmitir('ON_HOLD', f"POSIBLE_NC_MANUAL: {', '.join(parecidas)} es del mismo producto y precio, "
                                  f"sin SO ni factura; Finanzas confirma")
    if clase == 'FI':
        cfdi = factura.get('cfdi')
        if not cfdi:
            raise NoEmitir('ON_HOLD', f"FI_SIN_CFDI: no se encontro el CFDI de {factura['name']} ({uuid}) para "
                                      f"validar su receptor")
        socio = odoo.execute_kw('res.partner', 'read', [[factura['partner_id'][0]]], {
            'fields': ['vat', 'name', 'l10n_mx_edi_fiscal_regime']})[0]
        factura['regimen'] = socio['l10n_mx_edi_fiscal_regime']
        if (socio['vat'] or '').strip().upper() != (cfdi['rfc'] or '').strip().upper():
            raise NoEmitir('ON_HOLD', f"FI_RECEPTOR_DISTINTO: {factura['name']} esta a nombre de {socio['name']} "
                                      f"({socio['vat']}) y el CFDI es de {cfdi['rfc']}")
        try:
            estado = sat.consultar_estado(RFC_EMISOR, cfdi['rfc'], cfdi['total'], uuid)['estado']
        except sat.ErrorSAT as e:
            raise NoEmitir('CLASSIFIED', f"SAT_SIN_RESPUESTA: {str(e)[:200]}")
        if estado != 'Vigente':
            raise NoEmitir('ON_HOLD', f"FI_NO_VIGENTE: el SAT da {factura['name']} como {estado}")
    return cuentas.pop()


def costo_de_linea(odoo, linea):
    """(linea del puente, linea del gasto) del costo de esa linea de factura, o
    (None, None). cogs_origin_id las distingue dentro de una global."""
    cogs = sr(odoo, 'account.move.line', [('cogs_origin_id', '=', linea['id']), ('display_type', '=', 'cogs')],
              ['id', 'account_id', 'debit', 'credit', 'quantity', 'reconciled'], order='id asc')
    return (next((l for l in cogs if l['credit'] > 0), None), next((l for l in cogs if l['debit'] > 0), None))


def tipo_en_odoo(odoo, so):
    """A si nada salio hacia el cliente (SO sin fecha efectiva); B si salio. Un A
    con movimientos por hacer se detiene: el producto aun puede salir."""
    if odoo.execute_kw('sale.order', 'read', [[so['id']]], {'fields': ['effective_date']})[0]['effective_date']:
        return 'B'
    if odoo.execute_kw('stock.picking', 'search_count', [[
            ('sale_id', '=', so['id']), ('state', '=', 'done'), ('location_id.usage', '=', 'customer')]]):
        raise NoEmitir('ON_HOLD', 'RETORNO_SIN_SALIDA: revisar los movimientos de la SO')
    por_hacer = sr(odoo, 'stock.picking', [('sale_id', '=', so['id']), ('state', 'not in', ['done', 'cancel'])],
                   ['name', 'state'])
    if por_hacer:
        raise NoEmitir('ON_HOLD', f"SALIDA_PENDIENTE: {', '.join(p['name'] for p in por_hacer)} sin hacer en Odoo; "
                                  f"cancelarla antes de la NC")
    return 'A'


def revisar_vigencia(odoo, db, orden, factura_id):
    """Se llama justo antes de crear y antes de timbrar: la factura sigue publicada
    y con su CFDI vigente, y el pedido no espera la cancelacion de un doble."""
    f = odoo.execute_kw('account.move', 'read', [[factura_id]], {'fields': [
        'name', 'state', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_state', 'l10n_mx_edi_cfdi_sat_state']})[0]
    if f['state'] != 'posted' or (DO_STAMPING and not f['l10n_mx_edi_cfdi_uuid']):
        raise NoEmitir('NO_INVOICE', f"SIN_FACTURA: {f['name']} dejo de estar publicada o con CFDI")
    # Una FI importada no trae estado en Odoo: la suya se consulta al SAT.
    if f['l10n_mx_edi_cfdi_state'] in ('cancel_requested', 'cancel') \
            or str(f['l10n_mx_edi_cfdi_sat_state'] or '').startswith('cancel'):
        raise NoEmitir('ON_HOLD', f"FACTURA_EN_CANCELACION: {f['name']} ({f['l10n_mx_edi_cfdi_state']}, SAT "
                                  f"{f['l10n_mx_edi_cfdi_sat_state']})")
    if tiene_doble(db, orden):
        raise NoEmitir('ON_HOLD', 'DOBLE_CFDI: el pedido tiene un CFDI de Walmart doble con nuestra factura')


def linea_de_venta(odoo, so, linea, sku):
    """Id de la linea de la SO a la que se liga la NC (F-101)."""
    if linea['sale_line_ids']:
        propias = odoo.execute_kw('sale.order.line', 'search', [[
            ('id', 'in', linea['sale_line_ids']), ('order_id', '=', so['id'])]])
        return (propias or linea['sale_line_ids'])[0]
    del_sku = [l['id'] for l in sr(odoo, 'sale.order.line', [('order_id', '=', so['id'])], ['product_id'])
               if l['product_id'] and mismo_sku(sku_de_producto(l['product_id']), sku)]
    if len(del_sku) != 1:
        raise NoEmitir('ON_HOLD', f"SIN_LINEA_SO: {so['name']} tiene {len(del_sku)} lineas de {sku} y la factura "
                                  f"no dice a cual corresponde")
    return del_sku[0]


def buscar_nc(odoo, ref):
    """Las NC vivas con esa ref: ninguna o una. Con mas, alguien tiene que cancelar
    la que sobra: la fila queda en NC_POR_COMPLETAR, que se avisa en cada corrida."""
    ncs = sr(odoo, 'account.move', [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
                                    ('ref', '=', ref)], CAMPOS_MOVE, order='id asc')
    if len(ncs) > 1:
        raise NoEmitir('NC_POR_COMPLETAR', f"NC_DUPLICADA: {', '.join(str(n['name'] or n['id']) for n in ncs)} con la misma "
                                  f"ref; cancelar la que sobra")
    return ncs


# =============================================================================
# ODOO: ESCRITURAS
# =============================================================================

def armar_vals(r, so, factura, linea, cat, fecha):
    """(vals del create, total esperado con IVA)."""
    tipo, cuenta = r['tipo'], cat['cuenta'][CUENTA_INGRESO[r['tipo']]]
    total = round(a_float(linea['price_total']) * r['cantidad'] / a_float(linea['quantity']), 2)
    if tipo == 'C':
        renglon = {'product_id': cat['bonificacion']['id'], 'product_uom_id': cat['bonificacion']['uom_id'][0],
                   'name': f"{PRODUCTO_BONIFICACION}-{r['orden']}", 'quantity': 1,
                   'price_unit': round(total / 1.16, 2)}
    else:
        renglon = {'product_id': linea['product_id'][0], 'name': linea['name'], 'quantity': r['cantidad'],
                   'product_uom_id': linea['product_uom_id'][0] if linea['product_uom_id'] else False,
                   'price_unit': linea['price_unit'], 'discount': linea['discount']}
    renglon.update(tax_ids=[(6, 0, linea['tax_ids'])], account_id=cuenta)
    vals = {
        'ref': r['ref'], 'move_type': 'out_refund', 'journal_id': cat['diario'][DIARIO[tipo]],
        'partner_id': factura['partner_id'][0], 'invoice_origin': so['name'],
        'invoice_date': fecha, 'date': fecha, 'team_id': cat['team'],
        'invoice_line_ids': [(0, 0, renglon)], 'l10n_mx_edi_payment_policy': 'PUE',
        # Publico general solo admite S01; un cliente con RFC, G02 (devoluciones) si
        # su regimen lo permite.
        'l10n_mx_edi_usage': 'S01' if (factura['partner_id'][0] == PARTNER_ID_PUBLICO_GENERAL
                                       or (factura.get('regimen') or '601') not in REGIMENES_G02) else 'G02',
    }
    if tipo == 'B':
        vals['fiscal_position_id'] = cat['posicion_b']
    if factura['l10n_mx_edi_payment_method_id']:
        vals['l10n_mx_edi_payment_method_id'] = factura['l10n_mx_edi_payment_method_id'][0]
    uuid = normalizar_uuid(factura['l10n_mx_edi_cfdi_uuid'])
    if uuid:
        vals['l10n_mx_edi_cfdi_origin'] = f"01|{uuid}"
    return vals, total


def lineas_de_costo(r, linea, puente, gasto, partner_id, cat):
    """Costo de la NC, al costo unitario de la factura. B: 107.06.001. A: la
    cuenta puente de la factura. C: nada. Devuelve (comandos, importe)."""
    if r['tipo'] == 'C' or not puente or not gasto:
        return [], 0.0
    importe = round(a_float(puente['credit']) / a_float(puente['quantity']) * r['cantidad'], 2)
    if importe <= 0:
        return [], 0.0
    destino = cat['cuenta'][ACCOUNT_DEV_TRANSITO] if r['tipo'] == 'B' else puente['account_id'][0]
    comun = {'display_type': 'cogs', 'product_id': linea['product_id'][0], 'quantity': r['cantidad'],
             'name': (linea['name'] or '')[:64], 'partner_id': partner_id}
    return [(0, 0, dict(comun, account_id=destino, debit=importe, credit=0)),
            (0, 0, dict(comun, account_id=gasto['account_id'][0], debit=0, credit=importe))], importe


def conciliar_costo_a(odoo, nc_id, factura_id):
    """Tipo A: el producto nunca salio, asi que el puente de la factura sigue
    abierto. Se concilia solo con el costo de las lineas de esa venta (en una global,
    las demas piezas son de otras SO). Se puede repetir."""
    de_nc = sr(odoo, 'account.move.line', [('move_id', '=', nc_id), ('display_type', '=', 'cogs'), ('debit', '>', 0),
                                           ('reconciled', '=', False)], ['id', 'account_id', 'product_id'])
    if not de_nc:
        return 'CONCILIADO con la factura'
    ventas = [s for l in sr(odoo, 'account.move.line', [('move_id', '=', nc_id), ('display_type', '=', 'product')],
                            ['sale_line_ids']) for s in l['sale_line_ids']]
    origen = odoo.execute_kw('account.move.line', 'search', [[
        ('move_id', '=', factura_id), ('display_type', '=', 'product'), ('sale_line_ids', 'in', ventas)]])
    puente = sr(odoo, 'account.move.line', [
        ('cogs_origin_id', 'in', origen), ('display_type', '=', 'cogs'), ('credit', '>', 0),
        ('reconciled', '=', False), ('account_id', '=', de_nc[0]['account_id'][0])], ['id'], order='id asc')
    if not puente:
        return 'ABIERTO: el puente de la factura ya estaba conciliado'
    ids = [l['id'] for l in de_nc]
    ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', ids + [l['id'] for l in puente])
    quedo = odoo.execute_kw('account.move.line', 'read', [ids], {'fields': ['reconciled']})
    return 'CONCILIADO con la factura' if all(l['reconciled'] for l in quedo) else 'PARCIAL contra la factura'


def cerrar_costos_a(odoo, db):
    """NC tipo A cuyo costo no se alcanzo a conciliar con la factura."""
    filas = {r['odoo_refund_id']: r for r in leer_filas(
        db, "refund_type = 'A' AND odoo_refund_id IS NOT NULL AND status IN "
            "('ODOO_NC_POSTED', 'NC_APPLIED_INVOICE', 'NC_PAYMENT_REVERSED')")}
    abiertas = {l['move_id'][0] for l in sr(odoo, 'account.move.line', [
        ('move_id', 'in', list(filas)), ('display_type', '=', 'cogs'), ('debit', '>', 0),
        ('reconciled', '=', False), ('parent_state', '=', 'posted')], ['move_id'])} if filas else set()
    for nc_id in sorted(abiertas):
        r = filas[nc_id]
        try:
            log.info(f"{r['odoo_refund_name']}: costo {conciliar_costo_a(odoo, nc_id, r['odoo_invoice_id'])}")
        except Exception as e:
            log.warning(f"{r['odoo_refund_name']}: no se pudo conciliar el costo: {str(e)[-200:]}")


def postear_log(odoo, nc, r, so, factura, costo):
    texto = '\n'.join([
        "Nota de credito por devolucion de Walmart (03_loader_wm_credit_notes.py)",
        f"Pedido: {r['orden']} | SO: {so['name']} | Devolucion: {r['devolucion']} linea {r['linea']}",
        f"Tipo {r['tipo']} | Motivo de Walmart: {r['motivo']} | SKU {r['raw'].get('sku')} x {r['cantidad']}",
        f"Completada en Walmart: {str(r['fecha'])[:10]} por {r['precio']:,.2f} | NC: {a_float(nc['amount_total']):,.2f}",
        f"Factura: {factura['name']} | UUID {normalizar_uuid(factura['l10n_mx_edi_cfdi_uuid']) or 'n/d'}",
        f"Costo: {costo}", "Se publica sin conciliar; la concilia 04_conciliacion_wm_nc.py."])
    # En una factura global no se deja un mensaje por cada pieza.
    destinos = [('account.move', nc['id']), ('sale.order', so['id'])]
    if not factura.get('global'):
        destinos.append(('account.move', factura['id']))
    for modelo, rid in destinos:
        try:
            odoo.execute_kw(modelo, 'message_post', [rid], {'body': texto, 'message_type': 'comment'})
        except Exception as e:
            log.warning(f"No se pudo escribir el log en {modelo} {rid}: {e}")


def crear_y_publicar(odoo, r, vals, total, cxc, costo_cmds):
    """Crea, completa, verifica y publica. Devuelve el id de la NC."""
    try:
        nc_id = odoo.execute_kw('account.move', 'create', [vals])
    except OdooWriteUncertain as e:
        encontrada = buscar_nc(odoo, r['ref'])
        if not encontrada:       # Odoo puede guardarla despues: se busca en la siguiente corrida
            raise NoEmitir('NC_POR_COMPLETAR', f"CREATE_INCIERTO: {e}")
        nc_id = encontrada[0]['id']
    except xmlrpc.client.Fault as e:
        raise NoEmitir('ERROR', f"CREATE_RECHAZADO: {e.faultString[-400:]}")

    de_cxc = odoo.execute_kw('account.move.line', 'search', [[
        ('move_id', '=', nc_id), ('account_type', '=', 'asset_receivable')]])
    odoo.execute_kw('account.move', 'write', [[nc_id], {
        'line_ids': [(1, i, {'account_id': cxc}) for i in de_cxc] + costo_cmds}],
        {'context': {'tracking_disable': True}})
    borrador = a_float(odoo.execute_kw('account.move', 'read', [[nc_id]],
                                       {'fields': ['amount_total']})[0]['amount_total'])
    if abs(borrador - total) > 0.05:
        odoo.execute_kw('account.move', 'unlink', [[nc_id]])
        raise NoEmitir('ON_HOLD', f"TOTAL_DISTINTO: la NC daba {borrador:,.2f} y la pieza se facturo en "
                                  f"{total:,.2f}. Se borro el borrador")
    # move_reverse_cancel: Odoo no recalcula el costo copiado de la factura. Sin
    # reversed_entry_id todavia, no la concilia con la factura.
    try:
        odoo.execute_kw('account.move', 'action_post', [[nc_id]], {'context': {'move_reverse_cancel': True}})
    except OdooWriteUncertain as e:
        log.warning(f"{r['ref']}: post incierto, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        # Un rechazo no prueba que siga en borrador (p. ej. 'ya esta publicada').
        if odoo.execute_kw('account.move', 'read', [[nc_id]], {'fields': ['state']})[0]['state'] != 'posted':
            odoo.execute_kw('account.move', 'unlink', [[nc_id]])
            raise NoEmitir('ERROR', f"POST_RECHAZADO: {e.faultString[-400:]}. Se borro el borrador")
        log.warning(f"{r['ref']}: Odoo rechazo el post y la NC esta publicada: {e.faultString[-200:]}")
    return nc_id


def completar(odoo, nc_id, factura_id, linea_so):
    """Ligas que se escriben ya publicada: linea de venta (para que la SO
    muestre la NC) y factura (sin disparar la conciliacion). La factura va al
    final: una NC con factura es una NC completa. Se puede repetir."""
    nc = odoo.execute_kw('account.move', 'read', [[nc_id]], {'fields': CAMPOS_MOVE})[0]
    if nc['state'] != 'posted':
        raise NoEmitir('NC_POR_COMPLETAR', f"NC_NO_PUBLICADA: la NC {nc_id} quedo en {nc['state']}")
    for l in sr(odoo, 'account.move.line', [('move_id', '=', nc_id), ('display_type', '=', 'product'),
                                            ('sale_line_ids', '=', False)], ['id']):
        odoo.execute_kw('account.move.line', 'write', [[l['id']], {'sale_line_ids': [(4, linea_so)]}])
    if not nc['reversed_entry_id']:
        odoo.execute_kw('account.move', 'write', [[nc_id], {'reversed_entry_id': factura_id}])
    return nc


# =============================================================================
# UNA DEVOLUCION
# =============================================================================

def procesar(odoo, db, r, cat, nc_sin_liga, fila):
    if r['so'] in NC_DE_OTROS:
        raise NoEmitir('ON_HOLD', NC_DE_OTROS[r['so']])
    so = buscar_so(odoo, r['so'])
    if not so:
        raise NoEmitir('NO_SO', f"SIN_SO: {r['so']} no existe en Odoo")
    fila['so_estado'] = so['state']

    previas = buscar_nc(odoo, r['ref'])
    if previas and (previas[0]['state'] != 'posted' or not previas[0]['reversed_entry_id']):
        raise NoEmitir('NC_POR_COMPLETAR', f"NC_A_MEDIAS: {previas[0]['name'] or previas[0]['id']} de otra corrida")
    if previas:
        # Corrida anterior que no alcanzo a guardar en MySQL: se adopta.
        nc = previas[0]
        factura = odoo.execute_kw('account.move', 'read', [[nc['reversed_entry_id'][0]]], {'fields': CAMPOS_MOVE})[0]
        fila.update(clase=clase_de_factura(factura, cat), factura=factura['name'], nc=nc['name'],
                    nc_total=a_float(nc['amount_total']), costo='adoptada')
        return 'ADOPTARIA' if DRY_RUN else 'ODOO_NC_POSTED', factura, nc

    if r['tipo'] != 'C':
        tipo = tipo_en_odoo(odoo, so)
        if tipo != r['tipo']:
            corregir_tipo(db, r, tipo)
            fila['tipo'] = tipo

    factura, linea = elegir_linea(odoo, db, r, so, cat)
    clase = clase_de_factura(factura, cat)
    fila.update(clase=clase, factura=factura['name'], factura_total=a_float(factura['amount_total']),
                factura_uuid=normalizar_uuid(factura['l10n_mx_edi_cfdi_uuid']) or '')
    cxc = revisar_factura(odoo, r, factura, linea, cat, nc_sin_liga, clase)
    linea_so = linea_de_venta(odoo, so, linea, r['raw'].get('sku'))
    puente, gasto = costo_de_linea(odoo, linea)
    fecha = ahora_cdmx().strftime('%Y-%m-%d')
    vals, total = armar_vals(r, so, factura, linea, cat, fecha)
    costo_cmds, costo_importe = lineas_de_costo(r, linea, puente, gasto, factura['partner_id'][0], cat)
    destino = ('sin costo (bonificacion)' if r['tipo'] == 'C' else 'SIN_COSTO en la factura' if not costo_cmds
               else ACCOUNT_DEV_TRANSITO if r['tipo'] == 'B' else puente['account_id'][1].split(' ')[0])
    fila.update(nc_total=total, diferencia=round(total - r['precio'], 2), fecha=fecha,
                cuenta_ingreso=CUENTA_INGRESO[r['tipo']], cuenta_costo=destino, costo_importe=costo_importe,
                impuesto=linea['tax_ids'][0], linea_so=linea_so,
                iva=round((a_float(linea['price_total']) - a_float(linea['price_subtotal'])) * r['cantidad']
                          / a_float(linea['quantity']), 2),
                relacion_cfdi=vals.get('l10n_mx_edi_cfdi_origin', ''),
                cxc=next(c for c, i in cat['cuenta'].items() if i == cxc))

    # --- REVALIDACION FAIL-CLOSED: si esta lectura falla, no se crea ---
    try:
        previas = buscar_nc(odoo, r['ref'])
        revisar_vigencia(odoo, db, r['orden'], factura['id'])
    except NoEmitir:
        raise
    except Exception as e:
        raise NoEmitir('CLASSIFIED', f"SIN_REVALIDAR: no se pudo leer Odoo o MySQL, no se crea: {str(e)[:200]}")
    if previas:
        raise NoEmitir('NC_POR_COMPLETAR', 'NC_A_MEDIAS: aparecio una NC con esta ref durante la corrida')

    if DRY_RUN:
        clave = (so['id'], factura['id'], linea['product_id'][0])
        EN_SECO[clave] = EN_SECO.get(clave, 0) + r['cantidad']
        fila['nc'] = f"(nueva en {DIARIO[r['tipo']]})"
        return 'CREARIA', factura, None

    # Desde aqui se escribe: si la red se corta, retomar_incompletas() la termina.
    anotar_inicio(db, r, factura, linea_so)
    nc_id = crear_y_publicar(odoo, r, vals, total, cxc, costo_cmds)
    nc = completar(odoo, nc_id, factura['id'], linea_so)
    costo = f"{costo_importe:,.2f} en {destino}"
    if r['tipo'] == 'A' and costo_cmds:
        try:
            costo += f" | {conciliar_costo_a(odoo, nc_id, factura['id'])}"
        except Exception as e:
            costo += f" | ERROR al conciliar: {str(e)[:150]}"
    fila.update(nc=nc['name'], nc_total=a_float(nc['amount_total']), costo=costo,
                diferencia=round(a_float(nc['amount_total']) - r['precio'], 2),
                liga=f"{ODOO_URL}/odoo/action-account.action_move_out_refund_type/{nc_id}")
    postear_log(odoo, nc, r, so, factura, costo)
    return 'ODOO_NC_POSTED', factura, nc


def sin_servicio(error):
    """True si no hubo respuesta del PAC. Un codigo del SAT (CFDI40165) es un rechazo
    por el contenido de esa NC. timbrar() devuelve el Fault de Odoo como texto; sin
    '<Fault', el corte fue entre este script y Odoo."""
    if re.search(r'CFDI\d{5}', error) or error.startswith('el timbrado termino sin UUID'):
        return False
    return not error.startswith('<Fault') or bool(PAC_SIN_SERVICIO.search(error))


def timbrar_si_falta(odoo, nc, etiqueta):
    """(uuid, causa). En pruebas el timbrado esta apagado."""
    uuid = nc['l10n_mx_edi_cfdi_uuid']
    if uuid or not DO_STAMPING:
        return normalizar_uuid(uuid), None
    uuid, error = timbrar(odoo, nc['id'], etiqueta)
    return normalizar_uuid(uuid), None if uuid else (
        f"{'TIMBRADO_SIN_RESPUESTA' if sin_servicio(str(error)) else 'TIMBRADO_FALLIDO'}: {str(error)[:400]}")


def retomar_incompletas(odoo, db):
    """NC_POR_COMPLETAR: la red se corto o la corrida murio mientras se escribia.
      publicada    se termina y pasa a ODOO_NC_POSTED; la timbra retimbrar_pendientes()
      borrador     se borra y la devolucion vuelve a CLASSIFIED
      no existe    vuelve a CLASSIFIED"""
    for r in leer_filas(db, "status = 'NC_POR_COMPLETAR'"):
        try:
            previas = buscar_nc(odoo, r['ref'])
            if previas and previas[0]['state'] == 'posted':
                factura_id = (previas[0]['reversed_entry_id'] or [r['odoo_invoice_id']])[0]
                linea_so = int(r['raw'].get('linea_so') or 0)
                if not factura_id or not (linea_so or previas[0]['reversed_entry_id']):
                    raise Exception(f"{previas[0]['name']} no dice contra que factura o linea de venta va")
                nc = completar(odoo, previas[0]['id'], factura_id, linea_so)
                factura = odoo.execute_kw('account.move', 'read', [[factura_id]], {'fields': CAMPOS_MOVE})[0]
                actualizar(db, r['id'], 'ODOO_NC_POSTED', 'TIMBRADO_PENDIENTE: se termino en otra corrida'
                           if DO_STAMPING else None, factura=factura, nc=nc)
                log.info(f"{r['orden']}: se termino {nc['name']}, que habia quedado a medias")
                continue
            if previas:
                odoo.execute_kw('account.move', 'unlink', [[previas[0]['id']]])
            actualizar(db, r['id'], 'CLASSIFIED')
            log.info(f"{r['orden']}: no habia NC publicada; se vuelve a emitir")
        except Exception as e:
            causa = e.causa if isinstance(e, NoEmitir) else f"NO_RETOMADA: {str(e)[-400:]}"
            log.error(f"{r['orden']}: no se pudo retomar: {causa}")
            actualizar(db, r['id'], 'NC_POR_COMPLETAR', causa)


def retimbrar_pendientes(odoo, db):
    """NC publicadas sin UUID (timbrado fallido en otra corrida). El SAT no
    timbra con mas de 72 h: las mas viejas las atiende Finanzas. Antes de timbrar se
    vuelve a mirar la factura. Lo que siga sin timbre lo avisa avisar_sin_terminar().
    False si no hay servicio: tres fallos de red seguidos. Un rechazo por contenido no
    cuenta: se repetiria cada dia y frenaria a todas las demas."""
    limite, fallos = (ahora_cdmx() - timedelta(days=2)).strftime('%Y-%m-%d'), 0
    for r in leer_filas(db, "cfdi_uuid IS NULL AND odoo_refund_id IS NOT NULL AND status = 'ODOO_NC_POSTED'"):
        uuid = None
        try:
            nc = odoo.execute_kw('account.move', 'read', [[r['odoo_refund_id']]],
                                 {'fields': ['id', 'state', 'invoice_date', 'l10n_mx_edi_cfdi_uuid']})[0]
            if nc['state'] != 'posted':
                causa = f"TIMBRADO_RETENIDO: la NC esta en {nc['state']}"
            elif not nc['l10n_mx_edi_cfdi_uuid'] and str(nc['invoice_date']) < limite:
                causa = f"TIMBRADO_VENCIDO: es del {nc['invoice_date']}, fuera de las 72 h del SAT"
            else:
                if not nc['l10n_mx_edi_cfdi_uuid']:
                    revisar_vigencia(odoo, db, r['orden'], r['odoo_invoice_id'])
                uuid, causa = timbrar_si_falta(odoo, nc, r['odoo_refund_name'])
                fallos = fallos + 1 if (causa or '').startswith('TIMBRADO_SIN_RESPUESTA') else 0
        except NoEmitir as e:
            causa = f"TIMBRADO_RETENIDO: {e.causa}"
        except Exception as e:
            de_red = isinstance(e, ERRORES_RED)
            causa = f"{'TIMBRADO_SIN_RESPUESTA' if de_red else 'TIMBRADO_FALLIDO'}: {str(e)[-400:]}"
            fallos = fallos + 1 if de_red else 0
        if causa:
            log.warning(f"{r['odoo_refund_name']}: {causa}")
        actualizar(db, r['id'], 'ODOO_NC_POSTED', causa, uuid=uuid)
        if fallos >= MAX_FALLOS_SEGUIDOS:
            return False
    return True


def avisar_sin_terminar(db):
    """Las NC que pueden estar publicadas en Odoo y sin CFDI, en cada corrida."""
    filas = leer_filas(db, "(status = 'NC_POR_COMPLETAR' OR (status = 'ODOO_NC_POSTED' AND cfdi_uuid IS NULL))")
    if not DO_STAMPING:       # en pruebas ninguna se timbra
        filas = [r for r in filas if not r['odoo_refund_id']]
    if not filas:
        return
    textos = [f"{r['odoo_refund_name'] or r['orden']} ({causa_corta(r['error_log']) or 'SIN_TIMBRE'})" for r in filas]
    log.error(f"{len(filas)} NC a medias o sin timbrar: {', '.join(textos[:20])}")
    if ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":rotating_light: NC Walmart: {len(filas)} a medias o sin timbrar. El SAT da 72 h desde la "
                     f"fecha de la NC: {', '.join(textos[:10])}")


def avisar_retenidas(db):
    """Resumen por causa de lo que lleva mas de DIAS_AVISO dias sin NC."""
    causas = {}
    for r in leer(db, f"""SELECT refund_amount, error_log FROM {TBL_REFUNDS}
                          WHERE marketplace = %s AND error_log IS NOT NULL AND (status = 'ERROR' OR status IN {REEVALUABLES})
                            AND ml_money_taken_date BETWEEN %s AND NOW() - INTERVAL %s DAY""",
                  (MARKETPLACE, EMITIR_DESDE, DIAS_AVISO)):
        acc = causas.setdefault(causa_corta(r['error_log']), [0, 0.0])
        acc[0] += 1
        acc[1] += a_float(r['refund_amount'])
    if not causas:
        return
    resumen_por_clave(log, f"SIN NC DESPUES DE {DIAS_AVISO} DIAS", causas)
    if ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: NC Walmart: {sum(n for n, _ in causas.values())} devoluciones sin NC con mas de "
                     f"{DIAS_AVISO} dias: " + ', '.join(f"{c} {n} (${m:,.0f})" for c, (n, m) in sorted(causas.items())))


COLUMNAS = ['pedido', 'devolucion', 'linea', 'evento', 'motivo', 'completada', 'tipo', 'sku', 'cantidad',
            'importe_walmart', 'so', 'so_estado', 'clase', 'factura', 'factura_total', 'factura_uuid', 'cxc',
            'nc', 'nc_total', 'iva', 'diferencia', 'fecha', 'cuenta_ingreso', 'impuesto', 'cuenta_costo', 'costo_importe',
            'linea_so', 'relacion_cfdi', 'uuid', 'costo', 'estado', 'causa', 'liga']


def run():
    validar_entorno()
    db, odoo = get_db_connection(), OdooModelProxy()
    # Primero lo que otra corrida dejo a medias: lo que haya que rehacer entra en esta.
    hay_servicio = True
    if not DRY_RUN:
        reset_stuck_processing(db)
        retomar_incompletas(odoo, db)
        cerrar_costos_a(odoo, db)
        if DO_STAMPING:
            hay_servicio = retimbrar_pendientes(odoo, db)
    pendientes = fetch_clasificadas(db)
    if not hay_servicio:
        # Sin excepcion: 04 y 05 no dependen del PAC y tienen que correr.
        texto = f"{MAX_FALLOS_SEGUIDOS} timbrados seguidos sin respuesta: hoy no se crean NC ({len(pendientes)} esperan)"
        log.error(texto)
        notify_slack(f":warning: NC Walmart: {texto}.")
        pendientes = []
    log.info(f"{len(pendientes)} devolucion(es) "
             f"{'de WM_NC_ORDER_IDS' if ORDER_IDS else 'completadas desde ' + EMITIR_DESDE}"
             f" | tope: {MAX_NC or 'sin tope'} | timbrado: {'ENCENDIDO' if DO_STAMPING else 'APAGADO'}"
             f" | FI: {'si' if SOBRE_FI else 'no'} | globales: {'si' if SOBRE_GLOBAL else 'no'}"
             f"{' | CORRIDA EN SECO' if DRY_RUN else ''}")
    if not pendientes:
        avisar_sin_terminar(db)
        avisar_retenidas(db)
        db.close()
        return
    cat = cargar_catalogos(odoo)
    nc_sin_liga = cargar_nc_sin_liga(odoo, cat['team'])
    log.info(f"{len(nc_sin_liga)} linea(s) de NC manuales sin SO ni factura, a vigilar")

    filas, acumulado, creadas, fallos = [], {}, 0, 0
    for r in pendientes:
        if MAX_NC is not None and not DRY_RUN and creadas >= MAX_NC:
            log.info(f"Tope de {MAX_NC} NC alcanzado; el resto queda para la siguiente corrida.")
            break
        if fallos >= MAX_FALLOS_SEGUIDOS:
            log.error(f"{fallos} fallos seguidos: se detiene la corrida.")
            break
        if not DRY_RUN and not claim(db, r['id']):
            continue
        fila = dict.fromkeys(COLUMNAS, '')
        fila.update(pedido=r['orden'], devolucion=r['devolucion'], linea=r['linea'], evento=r['source_event'],
                    motivo=r['motivo'], completada=str(r['fecha'])[:10], tipo=r['tipo'], sku=r['raw'].get('sku'),
                    cantidad=r['cantidad'], importe_walmart=r['precio'], so=r['so'])
        factura = nc = uuid = causa = None
        try:
            status, factura, nc = procesar(odoo, db, r, cat, nc_sin_liga, fila)
            if status == 'ODOO_NC_POSTED':
                # La NC ya existe: se guarda antes de timbrar, por si la corrida se corta.
                actualizar(db, r['id'], status, 'TIMBRADO_PENDIENTE' if DO_STAMPING else None, factura=factura, nc=nc)
                if DO_STAMPING and not r.get('escribiendo') and not nc['l10n_mx_edi_cfdi_uuid']:
                    # Adoptada: la timbra retimbrar_pendientes(), que revisa antes la factura.
                    causa = 'TIMBRADO_PENDIENTE: adoptada de otra corrida'
                else:
                    uuid, causa = timbrar_si_falta(odoo, nc, r['ref'])
        except NoEmitir as e:
            status, causa = e.status, e.causa
        except Exception as e:
            # nc: completa, solo falta el timbre. escribiendo: puede haber una NC a medias.
            # Si no se escribio nada, un fallo de red se reintenta en la siguiente corrida.
            status = ('ODOO_NC_POSTED' if nc else 'NC_POR_COMPLETAR' if r.get('escribiendo')
                      else 'CLASSIFIED' if isinstance(e, ERRORES_RED) else 'ERROR')
            causa = (f"{'TIMBRADO_PENDIENTE' if nc else 'SIN_RESPUESTA' if isinstance(e, ERRORES_RED) else 'EXCEPCION'}"
                     f": {str(e)[-900:]}")
        # Cuenta para el tope todo lo que se empezo a escribir: pudo quedar publicado.
        if r.get('escribiendo') or status == 'ODOO_NC_POSTED':
            creadas += 1
        if status in ('ERROR', 'NC_POR_COMPLETAR') or (causa or '').startswith(('TIMBRADO_', 'SIN_RE')):
            fallos += 1
        elif status in ('ODOO_NC_POSTED', 'CREARIA', 'ADOPTARIA'):
            fallos = 0
        fila.update(estado=status, causa=causa or '', uuid=uuid or '')
        filas.append(fila)
        if not DRY_RUN:
            actualizar(db, r['id'], status, causa, factura=factura, nc=nc, uuid=uuid)
        (log.info if status in ('ODOO_NC_POSTED', 'CREARIA', 'ADOPTARIA') else log.warning)(
            f"{r['orden']} [{r['tipo']}/{fila['clase'] or '-'}] {status} {fila['nc']} {causa or ''}".strip())
        acc = acumulado.setdefault((status, r['tipo'], fila['clase'] or '-', causa_corta(causa)), [0, 0.0])
        acc[0] += 1
        acc[1] += r['precio']
    avisar_sin_terminar(db)
    avisar_retenidas(db)
    db.close()

    resumen_por_clave(log, 'ESTADO / TIPO / FACTURA / CAUSA', acumulado)
    nombre = 'corrida_en_seco_nc_wm' if DRY_RUN else 'lote_nc_wm'
    salida = os.path.join(REPORTE_DIR, f"{nombre}_{datetime.now():%Y%m%d_%H%M%S}.csv")
    with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNAS)
        w.writeheader()
        w.writerows(filas)
    log.info(f"Detalle: {salida}")
    errores = [f for f in filas if f['estado'] == 'ERROR']
    if (errores or fallos >= MAX_FALLOS_SEGUIDOS) and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: NC Walmart: {len(errores)} con error ({TBL_REFUNDS})."
                     f"{' La corrida se detuvo por fallos seguidos.' if fallos >= MAX_FALLOS_SEGUIDOS else ''}")


if __name__ == '__main__':
    banner('LOADER DE NOTAS DE CREDITO -- WALMART')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el loader de notas de credito: {e}')
        sys.exit(1)
