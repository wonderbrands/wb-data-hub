"""
01_wm_miner.py
--------------
Decide, orden por orden, QUIEN factura cada venta de Walmart 3P y la deja en
finance.mkp_billing_{entorno} con marketplace='WALMART'. Solo lee MySQL; no
toca Odoo.

Fuentes, ninguna sola (CLAUDE.md regla 6):
  * Que se vendio       FTM type='Order' (una fila por linea de orden).
  * Pidio factura?      API de Fenix (filas PRECFDI de 00b): la linea tiene
                        una peticion de factura RECIBIDA, CON_ERROR o NUEVA.
  * Con que CFDI        CFDI de Walmart del repositorio ya ligados a la linea
                        (CFDI:<UUID>, XML del SAT, 02) y, si WM_USAR_CRAWLER,
                        el crawler (wm_fenix_invoices_report). Un CFDI por
                        pieza (cantidad=1 por UUID).
  * Hay SO              odoo_new_sale_order_live por channel_order_reference
                        (= customer_order_id) y por FTM.so. PEDIDO PARTIDO (varias
                        ordenes de compra, 609..., por nodo de envio): una fila
                        <orden>:PO<purchase_order_id> por orden de compra, con la
                        SO cuyo channel_order_id es esa orden de compra (Finanzas,
                        7-dic, punto 7). FTM.so no sirve ahi.
  * De quien es         wm_order_line: la linea es nuestra si su seller_id es el
                        de la cuenta (WM_SELLER_IDS, nodo propio) o su vendedor
                        es SOMOS-REYES (nodos WFS). Las de otro vendedor no se
                        facturan (Finanzas, 7-dic punto 9 y 9-dic).

Clasificacion de cada LINEA (iderp = so_prime_line_sub_line_no):
  piezas con CFDI vigente de Walmart (CON_XML_PDF, tipo I) = q_wm
    q_wm == cantidad vendida                   -> WM   (la timbro Walmart)
    0 < q_wm < cantidad, cada peticion RECIBIDA ya con su CFDI y nada mas
      pendiente en la API (CON_ERROR solo con el mes cerrado)
                                               -> PARCIAL (el cliente facturo
                                                  unas piezas; el resto, WB)
    q_wm < cantidad y peticion RECIBIDA        -> FALTA_UUID (Walmart timbro;
                                                  falta ligar su CFDI)
    q_wm == 0 y peticion CON_ERROR/NUEVA/BLOQUEADA,
      o el crawler en ERROR, NUEVO, CANCELADO  -> REVISAR (el cliente pidio factura).
                                                  Si solo son API:CON_ERROR/NUEVO
                                                  y el mes ya cerro -> WB.
    q_wm == 0 y nadie dice nada                -> WB   (la timbramos nosotros)
    0 < q_wm < cantidad sin peticion           -> MIXTA
    q_wm > cantidad                            -> EXCEDENTE (Walmart emitio de mas)
  REEMPLAZADO y ERROR junto a un CFDI vigente se ignoran: en los datos los 51
  REEMPLAZADO tienen su sustituto vigente en la misma linea.

Clasificacion de la ORDEN:
  todas WM        -> una fila por UUID: <orden>:<UUID>  PENDING_WM_XML / _LINK
  WM/PARCIAL/WB, con algo de Walmart y algo sin pedir (Finanzas, 9-dic, punto 8)
                  -> una fila por UUID (como WM) y una <orden>:RESTO
                     PENDING_WB_INVOICE con las piezas sin pedir; 04 la emite
                     cuando los CFDI de Walmart de la orden ya estan en Odoo
  WM + FALTA_UUID -> una fila: <orden>  PENDING_WM_UUID (02 baja y liga el XML)
  todas WB        -> una fila: <orden>  PENDING_WB_INVOICE
  si no           -> una fila: <orden> en espera (ORDEN_MIXTA, WM_CFDI_REVISAR...)
  Antes que todo, la SO: NO_SO, SO_DUPLICADA, SO_OTRO_EQUIPO, SO_CANCELADA.
  Y las cancelaciones de Walmart (wm_order_line, sin CFDI vigente):
    todas las lineas Cancelled y SO cancelada -> DESCARTADA (nada que hacer)
    todas las lineas Cancelled y SO viva      -> WM_PEDIDO_CANCELADO (no se factura)
    algunas lineas Cancelled                  -> WM_CANCELACION_PARCIAL (ajustar la SO)

Las filas en estado final (facturadas, TOTAL_DIFF...) no se tocan. Las que
siguen abiertas se reescriben en cada corrida; si la orden cambio de
clasificacion, las que sobran pasan a DESCARTADA. Un ERROR con menos de 3
intentos cuenta como abierto: vuelve a su pendiente y conserva el contador.

Variables:
  WM_START_DATE  AAAA-MM-DD. Vacio = dia 1 del mes anterior (CDMX).
  WM_ABIERTAS_DESDE  AAAA-MM-DD (2026-11-01). Las ventas anteriores a la ventana
                 y posteriores a esta fecha que sigan abiertas se reevaluan en
                 cada corrida; las cerradas no. Lo mas viejo es del barrido.
  WM_END_DATE    AAAA-MM-DD exclusivo. Vacio = sin tope.
  WM_SOLO_PEDIDOS  lista de customer_order_id separada por comas: solo esos
                 pedidos, sin importar la fecha (reemplazos de CFDI, barrido).
  WM_DRY_RUN=1   no escribe: solo reporta lo que haria.
"""

import os
import sys
from collections import Counter, defaultdict
from datetime import timedelta

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _wm_common import (configurar_log, log, banner, get_db_connection, notify_slack,
                        TBL_BILLING, MARKETPLACE, TEAM_WALMART, REFRESCABLES,
                        ST_PENDING_WB, ST_PENDING_WM_UUID, ST_PENDING_WM_XML, ST_PENDING_WM_LINK,
                        ST_NO_SO, ST_SO_DUPLICADA, ST_SO_OTRO_EQUIPO, ST_SO_CANCELADA,
                        ST_ORDEN_MIXTA, ST_WM_REVISAR, ST_WM_EXCEDENTE, ST_DESCARTADA,
                        ST_MANUAL_SERIE, SKUS_FACTURA_MANUAL, USAR_CRAWLER, PRE_RECIBIDO,
                        ST_WM_CANCELADO, ST_WM_CANCELADO_PARCIAL, PRE_CON_ERROR,
                        ST_ERROR, MAX_REINTENTOS, ST_WM_NO_VIGENTE,
                        precfdi_por_linea, cfdis_ligados_por_linea, recibidos_por_linea,
                        peticiones_por_orden, es_linea_propia, SUFIJO_RESTO,
                        inicio_de_mes, a_float, a_json, normalizar_uuid, lotes, a_datetime,
                        llenar_xml_desde_repositorio)

DRY_RUN = os.getenv('WM_DRY_RUN', '0').strip() in ('1', 'true', 'TRUE')

WM_START_DATE = os.getenv('WM_START_DATE', '').strip()
if not WM_START_DATE:
    WM_START_DATE = f"{inicio_de_mes() - timedelta(days=1):%Y-%m}-01"
WM_END_DATE = os.getenv('WM_END_DATE', '').strip() or None
SOLO_PEDIDOS = sorted({p.strip() for p in os.getenv('WM_SOLO_PEDIDOS', '').split(',') if p.strip()})

ABIERTAS_DESDE = os.getenv('WM_ABIERTAS_DESDE', '2026-11-01').strip()

ESTADO_VIGENTE = 'CON_XML_PDF'


# =============================================================================
# LECTURAS
# =============================================================================

def pedidos_abiertos_viejos(cur):
    """Pedidos con una fila abierta cuya venta ya salio de la ventana (el 1-ene las
    de noviembre). Sin esto dejan de revisarse y no se facturan nunca. Cuenta
    tambien el CFDI cancelado en el SAT: puede llegar su reemplazo."""
    abiertos = REFRESCABLES + (ST_WM_NO_VIGENTE,)
    cur.execute(f"""
        SELECT DISTINCT SUBSTRING_INDEX(mkp_order_id, ':', 1) AS pedido FROM {TBL_BILLING}
        WHERE marketplace = %s
          AND (status IN ({','.join(['%s'] * len(abiertos))})
               OR (status = %s AND COALESCE(retry_count_loader, 0) < %s))
          AND JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.order_date')) >= %s
          AND JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.order_date')) < %s
    """, (MARKETPLACE, *abiertos, ST_ERROR, MAX_REINTENTOS, ABIERTAS_DESDE, WM_START_DATE))
    return sorted(r['pedido'] for r in cur.fetchall())


def leer_ftm(cur, pedidos=None):
    pedidos = pedidos or SOLO_PEDIDOS
    sql = """
        SELECT customer_order_id, purchase_order_id, so_prime_line_sub_line_no AS iderp,
               so, sku, quantity, price_without_tax_amount, tax_amount, price_amount,
               fulfillment_type, order_status, order_date
        FROM somos_reyes.wm_financial_transactions_master
        WHERE type = 'Order' AND order_date >= %s
    """
    params = [WM_START_DATE]
    if pedidos:
        # Pedidos puntuales fuera de la ventana (reemplazos de CFDI, barrido).
        sql = sql.replace('AND order_date >= %s',
                          f"AND customer_order_id IN ({','.join(['%s'] * len(pedidos))})")
        params = list(pedidos)
    elif WM_END_DATE:
        sql += " AND order_date < %s"
        params.append(WM_END_DATE)
    cur.execute(sql, tuple(params))
    ordenes = defaultdict(list)
    for r in cur.fetchall():
        ordenes[r['customer_order_id']].append(r)
    return ordenes


def leer_fenix(cur, pedidos):
    """CFDI de Walmart por iderp: los del repositorio ya ligados (XML del SAT)
    mas, si WM_USAR_CRAWLER, los del crawler. Sin duplicar UUID. Solo
    comprobantes de ingreso (las NC de Walmart, tipo E, van al flujo de
    devoluciones)."""
    por_linea = defaultdict(list)
    for iderp, filas in cfdis_ligados_por_linea(cur).items():
        por_linea[iderp].extend(filas)
    if not USAR_CRAWLER:
        return por_linea
    vistos = {f['uuid'] for fs in por_linea.values() for f in fs}
    for chunk in lotes(pedidos, 500):
        cur.execute(f"""
            SELECT UPPER(uuid) AS uuid, tipo_documento, pedido, iderp, cantidad, subtotal,
                   descuento, total_factura, estado_cfdi, rfc_receptor, fecha_creacion
            FROM somos_reyes.wm_fenix_invoices_report
            WHERE pedido IN ({','.join(['%s'] * len(chunk))}) AND tipo_documento = 'I'
        """, tuple(chunk))
        for r in cur.fetchall():
            if r['uuid'] and normalizar_uuid(r['uuid']) in vistos:
                continue
            r['origen'] = 'crawler'
            por_linea[r['iderp']].append(r)
    return por_linea


def leer_estados_walmart(cur, pedidos):
    """({pedido: {iderp: status}}, {iderp: vendedor}) de wm_order_line (API de
    Walmart). FTM no actualiza el estado (no tiene ni un Cancelled; correo de
    Finanzas del 29-nov, C4): las cancelaciones solo se ven aqui. El vendedor
    separa las lineas que no son nuestras (Finanzas, 7-dic, punto 9)."""
    estados, vendedores = defaultdict(dict), {}
    for chunk in lotes(pedidos, 500):
        cur.execute(f"""
            SELECT customer_order_id, so_prime_line_sub_line_no AS iderp, status, seller_id, seller_name
            FROM somos_reyes.wm_order_line
            WHERE customer_order_id IN ({','.join(['%s'] * len(chunk))})
        """, tuple(chunk))
        for r in cur.fetchall():
            estados[r['customer_order_id']][r['iderp']] = r['status']
            vendedores[r['iderp']] = (r['seller_id'], r['seller_name'])
    return estados, vendedores


def partir_por_po(lineas):
    """{purchase_order_id: [lineas]}. Walmart parte el pedido del cliente (600...)
    en ordenes de compra (609...) por nodo de envio, y Yuju crea una SO por
    orden de compra con channel_order_id = purchase_order_id (Finanzas, 7-dic,
    punto 7: 127 pedidos partidos en 2026)."""
    grupos = defaultdict(list)
    for l in lineas:
        grupos[l['purchase_order_id'] or ''].append(l)
    return dict(grupos)


def leer_sos(cur, pedidos, so_names, pos=()):
    """SO de la replica por referencia del marketplace, por nombre y, para los
    pedidos partidos, por orden de compra (channel_order_id, indexada)."""
    por_ref, por_nombre, por_po = defaultdict(list), {}, defaultdict(list)
    campos = 'name, state, team_name, invoice_status, channel_order_reference, channel_order_id'
    for chunk in lotes(pedidos, 500):
        cur.execute(f"""
            SELECT {campos} FROM somos_reyes.odoo_new_sale_order_live
            WHERE channel_order_reference IN ({','.join(['%s'] * len(chunk))})
        """, tuple(chunk))
        for r in cur.fetchall():
            por_ref[r['channel_order_reference']].append(r)
            por_nombre[r['name']] = r
            if r['channel_order_id'] in pos:
                por_po[r['channel_order_id']].append(r)
    faltan_po = [p for p in pos if p not in por_po]
    for chunk in lotes(faltan_po, 200):
        cur.execute(f"""
            SELECT {campos} FROM somos_reyes.odoo_new_sale_order_live
            WHERE channel_order_id IN ({','.join(['%s'] * len(chunk))})
        """, tuple(chunk))
        for r in cur.fetchall():
            por_po[r['channel_order_id']].append(r)
            por_nombre[r['name']] = r
    faltan = [n for n in so_names if n and n not in por_nombre]
    for chunk in lotes(faltan, 500):
        cur.execute(f"""
            SELECT {campos} FROM somos_reyes.odoo_new_sale_order_live
            WHERE name IN ({','.join(['%s'] * len(chunk))})
        """, tuple(chunk))
        for r in cur.fetchall():
            por_nombre[r['name']] = r
    return por_ref, por_nombre, por_po


def leer_filas_existentes(cur):
    cur.execute(f"""SELECT id, mkp_order_id, status, retry_count_loader FROM {TBL_BILLING}
                    WHERE marketplace = %s""", (MARKETPLACE,))
    por_orden = defaultdict(list)
    for r in cur.fetchall():
        por_orden[r['mkp_order_id'].split(':', 1)[0]].append(r)
    return por_orden


def es_refrescable(fila):
    """La misma condicion que sql_upsert(): estados abiertos y ERROR con
    reintentos disponibles. Un ERROR agotado se queda para revisarlo a mano."""
    return fila['status'] in REFRESCABLES or (
        fila['status'] == ST_ERROR and (fila['retry_count_loader'] or 0) < MAX_REINTENTOS)


# =============================================================================
# CLASIFICACION
# =============================================================================

def resolver_so(pedido, lineas, por_ref, por_nombre, por_po=None, po=None):
    """Devuelve (so, estado_espera). so es un dict de la replica o un dict
    minimo con el nombre de FTM cuando la replica aun no la trae (el loader la
    valida en Odoo). Con po (pedido partido) la SO es la de esa orden de
    compra; el campo so de FTM no sirve ahi (pone la misma SO en las dos)."""
    if po:
        candidatas = {r['name']: r for r in (por_po or {}).get(po, [])}
        if not candidatas:
            return None, ST_NO_SO
    else:
        candidatas = {r['name']: r for r in por_ref.get(pedido, [])}
        for l in lineas:
            if l['so'] and l['so'] in por_nombre:
                candidatas[l['so']] = por_nombre[l['so']]
    if not candidatas:
        nombre_ftm = next((l['so'] for l in lineas if l['so']), None)
        if nombre_ftm:
            return {'name': nombre_ftm, 'state': None, 'team_name': None}, None
        return None, ST_NO_SO

    vivas = [s for s in candidatas.values() if s['state'] != 'cancel']
    if len(vivas) > 1:
        return {'name': ','.join(sorted(s['name'] for s in vivas)), 'state': None,
                'team_name': None}, ST_SO_DUPLICADA
    if not vivas:
        so = sorted(candidatas.values(), key=lambda s: s['name'])[-1]
        return so, ST_SO_CANCELADA
    so = vivas[0]
    if so['team_name'] != TEAM_WALMART:
        return so, ST_SO_OTRO_EQUIPO
    return so, None


def clasificar_linea(linea, filas_fenix, peticiones, n_recibidos=0, mes_cerrado=False):
    """peticiones = estados de la API de Fenix para la linea (RECIBIDO, CON_ERROR...).
    n_recibidos = cuantas peticiones RECIBIDO tiene la linea (una por pieza)."""
    vigentes = [f for f in filas_fenix if f['estado_cfdi'] == ESTADO_VIGENTE and f['uuid']]
    q_wm = sum(int(f['cantidad'] or 0) for f in vigentes)
    qty = int(linea['quantity'] or 0)
    otros = sorted({f['estado_cfdi'] for f in filas_fenix if f['estado_cfdi'] != ESTADO_VIGENTE}
                   | {f"API:{p}" for p in peticiones if p != PRE_RECIBIDO})
    if q_wm > qty:
        return 'EXCEDENTE', vigentes
    if q_wm == qty and qty > 0:
        return 'WM', vigentes
    # Factura parcial: cada pieza que el cliente pidio ya tiene su CFDI y no
    # queda nada en camino (una peticion CON_ERROR espera a que cierre el mes,
    # como en la orden completa: Finanzas, 7-dic, punto 10). El resto de piezas
    # no las pidio nadie: las factura WB (Finanzas, 9-dic, punto 8).
    en_camino = {p for p in peticiones if p not in (PRE_RECIBIDO, PRE_CON_ERROR)}
    if (0 < q_wm < qty and n_recibidos <= q_wm and not en_camino
            and (PRE_CON_ERROR not in peticiones or mes_cerrado)
            and all(f['estado_cfdi'] == ESTADO_VIGENTE for f in filas_fenix)):
        return 'PARCIAL', vigentes
    if PRE_RECIBIDO in peticiones:
        return 'FALTA_UUID', vigentes
    if q_wm == 0:
        return ('REVISAR', otros) if otros else ('WB', [])
    return 'MIXTA', vigentes


def linea_para_json(l):
    return {k: l[k] for k in ('iderp', 'sku', 'quantity', 'price_without_tax_amount',
                              'tax_amount', 'price_amount', 'fulfillment_type',
                              'order_status', 'order_date', 'purchase_order_id')}


def filas_cfdi(pedido, so_name, base_json, lineas, clases, extra=None):
    """Una fila <pedido>:<UUID> por CFDI vigente de Walmart de las lineas."""
    filas = []
    for l in lineas:
        if clases[l['iderp']][0] not in ('WM', 'PARCIAL'):
            continue
        precio_pieza = a_float(l['price_amount']) / max(int(l['quantity'] or 1), 1)
        for f in clases[l['iderp']][1]:
            uuid = normalizar_uuid(f['uuid'])
            filas.append({
                'mkp_order_id': f"{pedido}:{uuid}", 'odoo_so_name': so_name,
                'cfdi_uuid': uuid, 'total_amount': round(a_float(f['total_factura']), 2),
                'status': ST_PENDING_WM_XML, 'error_log': None,
                'raw_json': dict(base_json, tipo='WM', linea=linea_para_json(l), fenix=f,
                                 dif_vs_walmart=round(a_float(f['total_factura'])
                                                      - precio_pieza * int(f['cantidad'] or 1), 2),
                                 **(extra or {})),
            })
    return filas


def lineas_resto(lineas, clases):
    """Las piezas que nadie pidio facturar a Walmart: las lineas WB completas y,
    de las PARCIAL, las piezas sin CFDI (importes prorrateados por pieza)."""
    salida = []
    for l in lineas:
        tipo, vigentes = clases[l['iderp']]
        qty = int(l['quantity'] or 0)
        if tipo == 'WB':
            salida.append(linea_para_json(l))
        elif tipo == 'PARCIAL':
            resto = qty - sum(int(f['cantidad'] or 0) for f in vigentes)
            linea = linea_para_json(l)
            for campo in ('price_without_tax_amount', 'tax_amount', 'price_amount'):
                linea[campo] = round(a_float(l[campo]) * resto / qty, 2)
            linea['quantity'] = resto
            salida.append(linea)
    return salida


def filas_deseadas(pedido, lineas, fenix, peticiones, por_ref, por_nombre, estados=None,
                   por_po=None, po=None, recibidos=None, n_peticiones=0):
    """Lista de filas (dict) que la tabla de control debe tener para la orden.
    estados = {iderp: status de wm_order_line} de la orden. Con po (pedido
    partido en varias ordenes de compra) la fila de la orden es <pedido>:PO<po>
    y su SO la de esa orden de compra; las filas de CFDI siguen <pedido>:<UUID>."""
    so, espera = resolver_so(pedido, lineas, por_ref, por_nombre, por_po, po)
    so_name = so['name'] if so else None
    clave = f"{pedido}:PO{po}" if po else pedido
    total = round(sum(a_float(l['price_amount']) for l in lineas), 2)
    base_json = {
        'customer_order_id': pedido,
        'purchase_order_id': lineas[0]['purchase_order_id'],
        'order_date': lineas[0]['order_date'],
        'so': so,
        'lineas': [linea_para_json(l) for l in lineas],
    }

    def fila_orden(status, motivo=None, tipo='WB'):
        return {'mkp_order_id': clave, 'odoo_so_name': so_name, 'cfdi_uuid': None,
                'total_amount': total, 'status': status, 'error_log': motivo,
                'raw_json': dict(base_json, tipo=tipo,
                                 fenix={l['iderp']: fenix.get(l['iderp'], []) for l in lineas},
                                 peticiones_fenix={l['iderp']: sorted(peticiones.get(l['iderp'], set()))
                                                   for l in lineas})}

    # Cancelaciones de Walmart (solo si no hay CFDI vigente de Walmart: si lo
    # hay, la orden sigue su camino y el CFDI manda).
    estados = estados or {}
    canceladas = [l['iderp'] for l in lineas if estados.get(l['iderp']) == 'Cancelled']
    con_cfdi = any(f.get('estado_cfdi') == ESTADO_VIGENTE for l in lineas for f in fenix.get(l['iderp'], []))
    if canceladas and not con_cfdi:
        if len(canceladas) == len(lineas):
            if espera == ST_SO_CANCELADA:
                return [fila_orden(ST_DESCARTADA, 'Walmart cancelo el pedido y la SO esta cancelada: '
                                                  'no se factura', tipo='ESPERA')]
            if not espera:
                return [fila_orden(ST_WM_CANCELADO, f"Walmart cancelo el pedido (wm_order_line) y la SO "
                                                    f"{so_name} sigue viva: cancelar la SO; no se factura",
                                   tipo='ESPERA')]
        elif not espera:
            return [fila_orden(ST_WM_CANCELADO_PARCIAL, f"Walmart cancelo {len(canceladas)} de {len(lineas)} "
                                                        f"lineas ({', '.join(canceladas)}): ajustar la SO "
                                                        f"{so_name} antes de facturar", tipo='ESPERA')]

    if espera:
        return [fila_orden(espera, f"SO: {espera}", tipo='ESPERA')]

    clases = {}
    mes_cerrado = a_datetime(lineas[0]['order_date']) < inicio_de_mes()
    for l in lineas:
        clases[l['iderp']] = clasificar_linea(l, fenix.get(l['iderp'], []), peticiones.get(l['iderp'], set()),
                                              (recibidos or {}).get(l['iderp'], 0), mes_cerrado)
    tipos = {c[0] for c in clases.values()}

    # Algo lo facturo Walmart y algo no lo pidio nadie (Finanzas, 9-dic, punto 8).
    if tipos <= {'WM', 'PARCIAL', 'WB'} and tipos & {'WM', 'PARCIAL'} and tipos & {'PARCIAL', 'WB'}:
        resto = lineas_resto(lineas, clases)
        total_resto = round(sum(a_float(x['price_amount']) for x in resto), 2)
        uuids = sorted(normalizar_uuid(f['uuid']) for k, v in clases.items() for f in v[1])
        filas = filas_cfdi(pedido, so_name, base_json, lineas, clases,
                           extra={'parcial': True, 'total_resto': total_resto})
        filas.append({'mkp_order_id': f"{clave}{SUFIJO_RESTO}", 'odoo_so_name': so_name, 'cfdi_uuid': None,
                      'total_amount': total_resto, 'status': ST_PENDING_WB, 'error_log': None,
                      'raw_json': dict(base_json, tipo='WB', parcial=True, lineas=resto,
                                       lineas_orden=base_json['lineas'], uuids_walmart=uuids,
                                       n_peticiones=n_peticiones, total_resto=total_resto)})
        return filas

    if 'FALTA_UUID' in tipos and tipos <= {'WM', 'FALTA_UUID'}:
        faltan = [k for k, v in clases.items() if v[0] == 'FALTA_UUID']
        return [fila_orden(ST_PENDING_WM_UUID, f"Walmart facturo; falta ligar el CFDI de: {', '.join(faltan)}"[:900],
                           tipo='WM')]

    if tipos == {'WB'}:
        manuales = sorted({l['sku'] for l in lineas
                           if (l['sku'] or '').upper().startswith(SKUS_FACTURA_MANUAL)})
        if manuales:
            return [fila_orden(ST_MANUAL_SERIE, f"Bici electrica ({', '.join(manuales)}): la factura "
                                                f"CS/Finanzas con numero de serie", tipo='ESPERA')]
        return [fila_orden(ST_PENDING_WB)]

    if tipos == {'WM'}:
        return filas_cfdi(pedido, so_name, base_json, lineas, clases)

    # Peticion a Walmart con error o sin atender (API:CON_ERROR / API:NUEVO) y
    # sin CFDI vigente: espera todo el mes por si el cliente la corrige; con el
    # mes cerrado se factura a publico general como cualquier venta de WB (04
    # pone la fecha). Si Walmart timbra despues, 03 lo marca DOBLE_CFDI
    # (Finanzas, 7-dic, punto 10). El crawler llama ERROR / NUEVO a lo mismo: si
    # Data lo carga antes del cierre no debe volver a detener la orden.
    if tipos <= {'WB', 'REVISAR'} and 'REVISAR' in tipos:
        motivos = {m for v in clases.values() if v[0] == 'REVISAR' for m in v[1]}
        if motivos & {'API:CON_ERROR', 'API:NUEVO'} and mes_cerrado \
                and motivos <= {'API:CON_ERROR', 'API:NUEVO', 'ERROR', 'NUEVO'}:
            return [fila_orden(ST_PENDING_WB, f"Peticion a Walmart sin CFDI ({', '.join(sorted(motivos))}) y "
                                              f"el mes ya cerro: se factura a publico general")]

    if 'EXCEDENTE' in tipos:
        status = ST_WM_EXCEDENTE
    elif 'REVISAR' in tipos:
        status = ST_WM_REVISAR
    else:
        status = ST_ORDEN_MIXTA
    detalle = '; '.join(f"{k}={v[0]}" + (f"({','.join(v[1])})" if v[0] == 'REVISAR' else '')
                        for k, v in clases.items())
    if 'FALTA_UUID' in tipos and status == ST_ORDEN_MIXTA:
        detalle = 'Hay lineas facturadas por Walmart (falta ligar su CFDI) y lineas sin peticion: ' + detalle
    return [fila_orden(status, detalle[:900], tipo='ESPERA')]


# =============================================================================
# ESCRITURA
# =============================================================================

def sql_upsert():
    r = ', '.join(f"'{s}'" for s in REFRESCABLES)
    cond = f"(status IN ({r}) OR (status = '{ST_ERROR}' AND COALESCE(retry_count_loader, 0) < {MAX_REINTENTOS}))"
    return f"""
        INSERT INTO {TBL_BILLING}
            (marketplace, mkp_order_id, odoo_so_name, cfdi_uuid, total_amount, raw_json,
             status, error_log, retry_count, retry_count_loader)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, 0)
        ON DUPLICATE KEY UPDATE
            odoo_so_name = IF({cond}, VALUES(odoo_so_name), odoo_so_name),
            cfdi_uuid    = IF({cond}, VALUES(cfdi_uuid), cfdi_uuid),
            total_amount = IF({cond}, VALUES(total_amount), total_amount),
            raw_json     = IF({cond}, VALUES(raw_json), raw_json),
            error_log    = IF({cond}, VALUES(error_log), error_log),
            status       = IF({cond},
                              IF(VALUES(status) = '{ST_PENDING_WM_XML}' AND xml_data IS NOT NULL,
                                 '{ST_PENDING_WM_LINK}', VALUES(status)),
                              status)
    """
    # status va AL FINAL: MySQL evalua las asignaciones en orden y las de
    # arriba tienen que ver el status anterior.


def main():
    banner(f"01 - MINER WALMART | ventana {WM_START_DATE} -> {WM_END_DATE or 'hoy'}"
           f"{' | DRY RUN' if DRY_RUN else ''}")

    db = get_db_connection()
    cur = db.cursor(dictionary=True)

    ordenes = leer_ftm(cur)
    if not SOLO_PEDIDOS:
        viejos = [p for p in pedidos_abiertos_viejos(cur) if p not in ordenes]
        for chunk in lotes(viejos, 500):
            ordenes.update(leer_ftm(cur, chunk))
        log.info(f"Ventas anteriores a {WM_START_DATE} que siguen abiertas y se reevaluan: {len(viejos)}")
    pedidos = list(ordenes.keys())
    log.info(f"FTM: {sum(len(v) for v in ordenes.values())} lineas en {len(pedidos)} ordenes.")
    if not pedidos:
        log.info('Sin ordenes en la ventana.')
        return

    fenix = leer_fenix(cur, pedidos)
    peticiones = precfdi_por_linea(cur)
    recibidos = recibidos_por_linea(cur)
    n_pet = peticiones_por_orden(cur)
    estados, vendedores = leer_estados_walmart(cur, pedidos)
    # Lineas de otro vendedor: no son nuestras (Finanzas, 7-dic punto 9 y 9-dic).
    ajenas = 0
    for p in pedidos:
        propias = [l for l in ordenes[p] if es_linea_propia(*vendedores.get(l['iderp'], ('', '')))]
        ajenas += len(ordenes[p]) - len(propias)
        ordenes[p] = propias
    pedidos = [p for p in pedidos if ordenes[p]]
    grupos = {p: partir_por_po(ordenes[p]) for p in pedidos}
    pos = sorted({po for p, g in grupos.items() if len(g) > 1 for po in g if po})
    so_names = sorted({l['so'] for p in pedidos for l in ordenes[p] if l['so']})
    por_ref, por_nombre, por_po = leer_sos(cur, pedidos, so_names, pos)
    existentes = leer_filas_existentes(cur)
    log.info(f"Lineas de otro vendedor (no se facturan): {ajenas} | pedidos partidos en varias ordenes de "
             f"compra: {sum(1 for g in grupos.values() if len(g) > 1)}")
    origenes = Counter(f.get('origen') for v in fenix.values() for f in v)
    log.info(f"CFDI de Walmart por linea: {dict(origenes)} (crawler {'SI' if USAR_CRAWLER else 'NO'}) | "
             f"lineas con peticion en la API de Fenix: {len(peticiones)} | "
             f"SO en replica: {len(por_nombre)} | filas de control previas: "
             f"{sum(len(v) for v in existentes.values())}")
    if not peticiones:
        log.warning('No hay filas de la API de Fenix (00b no ha corrido): la clasificacion depende solo del '
                    'crawler. 04 no emitira sin la marca del ETL.')

    deseadas = []
    for pedido in pedidos:
        if len(grupos[pedido]) == 1:
            deseadas.extend(filas_deseadas(pedido, ordenes[pedido], fenix, peticiones, por_ref, por_nombre,
                                           estados.get(pedido), recibidos=recibidos,
                                           n_peticiones=n_pet.get(pedido, 0)))
            continue
        for po, lineas_po in sorted(grupos[pedido].items()):
            deseadas.extend(filas_deseadas(pedido, lineas_po, fenix, peticiones, por_ref, por_nombre,
                                           estados.get(pedido), por_po, po, recibidos=recibidos,
                                           n_peticiones=n_pet.get(pedido, 0)))

    # Filas abiertas de estas ordenes que ya no corresponden.
    claves = {f['mkp_order_id'] for f in deseadas}
    descartar = [r for p in pedidos for r in existentes.get(p, [])
                 if r['mkp_order_id'] not in claves and es_refrescable(r)]
    cerradas_conflicto = [r for p in pedidos for r in existentes.get(p, [])
                          if r['mkp_order_id'] not in claves and not es_refrescable(r)
                          and r['status'] != ST_DESCARTADA]

    resumen = Counter(f['status'] for f in deseadas)
    for status, n in sorted(resumen.items()):
        log.info(f"  {status:<22} {n:>6}")
    log.info(f"  {'(a DESCARTADA)':<22} {len(descartar):>6}")
    if cerradas_conflicto:
        log.warning(f"{len(cerradas_conflicto)} fila(s) cerradas ya no coinciden con la "
                    f"clasificacion actual (p. ej. factura de WB y ahora CFDI de Walmart). "
                    f"03 las detecta como DOBLE_CFDI. Ej.: "
                    f"{[r['mkp_order_id'] for r in cerradas_conflicto[:5]]}")

    if DRY_RUN:
        log.info('DRY RUN: no se escribio nada.')
        return

    wcur = db.cursor()
    sql = sql_upsert()
    # Por bloques de 200 con commit: una corrida cortada a la mitad deja lo ya
    # escrito (cada fila es idempotente por la clave unica).
    for bloque in lotes(deseadas, 200):
        wcur.executemany(sql, [(MARKETPLACE, f['mkp_order_id'], f['odoo_so_name'], f['cfdi_uuid'],
                                f['total_amount'], a_json(f['raw_json']), f['status'], f['error_log'])
                               for f in bloque])
        db.commit()
    for r in descartar:
        wcur.execute(f"""UPDATE {TBL_BILLING} SET status = %s, processed_at = NOW(),
                         error_log = 'La orden cambio de clasificacion en el miner.'
                         WHERE id = %s AND status = %s""", (ST_DESCARTADA, r['id'], r['status']))
    db.commit()
    wcur.close()
    cur.close()
    # Las filas <orden>:<UUID> de lo que 02 acaba de ligar toman el XML del
    # repositorio aqui mismo; si no, 03 no las veria hasta la corrida siguiente.
    con_xml = llenar_xml_desde_repositorio(db)
    db.close()
    log.info(f"Escritas {len(deseadas)} fila(s); {len(descartar)} descartada(s); "
             f"{con_xml} CFDI de Walmart tomaron su XML del repositorio.")

    normales = (ST_PENDING_WB, ST_PENDING_WM_UUID, ST_PENDING_WM_XML, ST_PENDING_WM_LINK, ST_DESCARTADA)
    espera = sum(n for s, n in resumen.items() if s not in normales)
    if espera:
        notify_slack(f"Walmart miner: {espera} orden(es) en espera de revision "
                     f"({', '.join(f'{s}={n}' for s, n in resumen.items() if s not in normales)}).")


if __name__ == '__main__':
    configurar_log()
    main()
