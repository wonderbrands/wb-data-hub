"""
07_cancelar_dobles_pg.py
------------------------
Saneamiento de dobles de 2026 (Finanzas, 14-dic): cuando Walmart timbro una
venta y ademas hay una factura nuestra a publico general (filas DOBLE_CFDI),
se cancela la nuestra ante el SAT con MOTIVO 02 y en la misma corrida se
importan los CFDI de Walmart en WALM (03.procesar). Sin pedir autorizacion
caso por caso hasta WM_DOBLES_AUTO_HASTA (31-dic-2026); desde 2027 rige otra
regla (mismo mes: cancelar; mes posterior: NC), todavia sin desarrollar, y
este script solo reporta.

Por SO con filas DOBLE_CFDI se cancela SOLO si se cumple todo (Finanzas a-e):
  a) todos los CFDI de Walmart de la SO estan Vigentes en el SAT en ese
     momento; si el SAT no responde, no se cancela;
  b) esos CFDI cubren todas las piezas de la factura, por SKU (el envio no es
     pieza);
  c) el periodo del CFDI de Walmart y el de la factura estan abiertos
     (posteriores al candado de Odoo);
  d) la factura no tiene cobro;
  e) primero se confirma que cada CFDI se puede importar (las mismas
     validaciones de 03: XML, total, UPC, SO, linea con piezas, total estimado). Si Odoo acaba de rechazar un segundo
     CFDI nominativo por pedido (03, o esta misma corrida), no se cancela una SO
     que quedaria con mas de uno: los demas CFDI no podrian entrar y la venta
     quedaria sin soporte (SO10098173 y SO10146639, 23-dic).
Ademas: la factura es a publico general, esta publicada y timbrada, y es de esa
SO sola (una global no se toca). Una SO con un CFDI de Walmart que no esta en
DOBLE_CFDI ni WM_LINKED (no vigente, sin ligar, sin XML) no se toca.

ORDEN (Finanzas, 24-dic): PRIMERO SE PUBLICA, DESPUES SE CANCELA. Los CFDI de
Walmart se importan con 03 (cancelar_despues = la factura a publico general) y
solo si TODOS quedan publicados se pide la cancelacion. Si alguno no se publica,
no se cancela nada y la venta conserva su factura. La factura pendiente de
cancelar queda en la fila CANCELACION:<factura> (POR_CANCELAR, EN_CANCELACION o
RECHAZADA) y las siguientes corridas la retoman aunque sus CFDI ya no esten en
DOBLE_CFDI. Al quedar cancelada se vuelve a conciliar la 205.06.003 de las
facturas de Walmart de la SO (la salida estaba conciliada con la nuestra).
Una SO cuya cancelacion ya agoto sus intentos (RECHAZADA x MAX_RECHAZOS): se
publican sus CFDI y la cancelacion queda para una persona (no se pide otra).

Cancelacion: button_request_cancel -> asistente con motivo 02 -> se confirma
leyendo -> l10n_mx_edi_cfdi_try_sat. Si el SAT ya la dio cancelada y el
asiento sigue publicado, borrador y cancelar. Si queda en cancelacion
(SAT/PAC lento), la siguiente corrida la termina.
Una cancelacion rechazada (PAC u Odoo) se reintenta en la siguiente corrida:
varios rechazos son pasajeros (305, 708, 302; F-147). A los MAX_RECHAZOS deja de
pedirse y avisa por Slack. La cuenta vive en la fila CANCELACION:<factura>
(marketplace WALMART_DOBLES). Para insistir: --pedidos o --autorizadas.
Al vencer la regla, si hay dobles avisa por Slack que solo esta reportando. Las
cancelaciones que ya se habian pedido si se terminan (cerrar el asiento cuando el
SAT la acepto e importar los CFDI); no se pide ninguna nueva.

Dobles sin fila DOBLE_CFDI (Finanzas, F-140 h): si la venta ya tenia el CFDI de
Walmart en Odoo cuando se armo la tabla, nunca paso por 03 y 07 no la veia. Se
buscan en Odoo las SO con factura en WALM y ademas otra viva a publico general,
cuando entre las dos suman mas que la SO. SOLO SE REPORTAN (DOBLE_SIN_FILA): las
cancela Finanzas o el barrido.

Uso:
  simulacion (por defecto) | --aplicar | --limite N | --pedidos a,b
  --autorizadas archivo: solo esas facturas (lista de Finanzas), aun fuera de
  la vigencia de la regla.
Reporte (solo si se cancelo o importo algo): WM_REPORTE_DIR/dobles_wm.csv y
email_dobles_wm.html (el flujo los manda por correo a Finanzas). Copia con
fecha en finanzas/.
"""

import os
import sys
import csv
import json
import time
import shutil
import argparse
import importlib
import xmlrpc.client
from collections import defaultdict, Counter

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _wm_common import (configurar_log, log, banner, validar_entorno, get_db_connection,
                        OdooModelProxy, buscar_so, facturas_existentes, postear_chatter,
                        ejecutar_sin_retorno, normalizar_uuid, a_float, ahora_cdmx, claim,
                        leer_cfdi_b64, sku_de_producto, mismo_sku, comando_linea, total_estimado,
                        descuento_con_iva, cargar_catalogos, notify_slack,
                        TBL_BILLING, MARKETPLACE, ENTORNO, IDEMPOTENCY_PREFIX, RFC_EMISOR,
                        PARTNER_ID_PUBLICO_GENERAL, TOLERANCIA_TOTAL, TOLERANCIA_CUADRE_CFDI,
                        DESCUENTO_WALMART, MAX_FACTURAS, ST_DOBLE_CFDI, ST_WM_LINKED,
                        ST_NOMINATIVA_UNICA, RFC_GENERICOS, nominativas_vivas,
                        JOURNAL_WALMART_CODE, get_journal_id, lotes, conciliar_salida)
import _sat_descarga as sat

m03 = importlib.import_module('03_wm_loader_pull')

MOTIVO_SAT = '02'
REGLA_HASTA = os.getenv('WM_DOBLES_AUTO_HASTA', '2026-12-31')
REPORTE_DIR = os.getenv('WM_REPORTE_DIR', os.path.join(_dir, 'finanzas'))
CARPETA_COPIA = os.path.join(_dir, 'finanzas')
MKP_DOBLES = 'WALMART_DOBLES'      # filas CANCELACION:<factura> con lo que rechazo el PAC
MAX_RECHAZOS = 3                   # corridas en las que se pide antes de dejarla para una persona
ARCHIVO_CSV = 'dobles_wm.csv'
ARCHIVO_HTML = 'email_dobles_wm.html'


def candado(odoo):
    co = odoo.execute_kw('res.company', 'search_read', [[]],
                         {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                          'limit': 1})[0]
    fechas = [str(co[k]) for k in ('fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date') if co.get(k)]
    return max(fechas) if fechas else ''


def filas_de_so(db, pedidos=None):
    # Con --pedidos (a mano) tambien vuelven las que agotaron sus intentos.
    """{so: {'pedidos': set, 'filas': [filas con UUID de esos pedidos]}} para las SO
    con alguna fila DOBLE_CFDI."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT DISTINCT odoo_so_name, SUBSTRING_INDEX(mkp_order_id, ':', 1) pedido
                    FROM {TBL_BILLING} WHERE marketplace = %s AND status = %s""",
                (MARKETPLACE, ST_DOBLE_CFDI))
    por_so = defaultdict(lambda: {'pedidos': set(), 'filas': []})
    filas = cur.fetchall()
    # SO cuyos CFDI ya se publicaron y la nuestra sigue por cancelar (07 publica primero).
    cur.execute(f"""SELECT DISTINCT odoo_so_name FROM {TBL_BILLING}
                    WHERE marketplace = %s AND (status IN ('POR_CANCELAR', 'EN_CANCELACION')
                                                OR (status = 'RECHAZADA' AND retry_count < %s))""",
                (MKP_DOBLES, 10 ** 6 if pedidos else MAX_RECHAZOS))
    pendientes = [r['odoo_so_name'] for r in cur.fetchall() if r['odoo_so_name']]
    for so in pendientes:
        cur.execute(f"""SELECT DISTINCT SUBSTRING_INDEX(mkp_order_id, ':', 1) pedido FROM {TBL_BILLING}
                        WHERE marketplace = %s AND odoo_so_name = %s AND cfdi_uuid IS NOT NULL""",
                    (MARKETPLACE, so))
        filas += [{'odoo_so_name': so, 'pedido': r['pedido']} for r in cur.fetchall()]
    for r in filas:
        if pedidos and r['pedido'] not in pedidos:
            continue
        por_so[r['odoo_so_name']]['pedidos'].add(r['pedido'])
    for so, d in por_so.items():
        for pedido in d['pedidos']:
            cur.execute(f"""SELECT id, mkp_order_id, odoo_so_name, cfdi_uuid, total_amount, raw_json,
                                   xml_data, status
                            FROM {TBL_BILLING} WHERE marketplace = %s AND mkp_order_id LIKE %s
                              AND cfdi_uuid IS NOT NULL AND odoo_so_name = %s""",
                        (MARKETPLACE, f"{pedido}:%", so))
            # Un pedido de Walmart puede repartirse en varias SO (600000105958903:
            # SO10209654 y SO10209935): solo cuentan los CFDI de esta SO.
            d['filas'] += cur.fetchall()
    cur.close()
    return por_so


def nominativa_rechazada(db):
    """True si 03, que corre justo antes, recibio de Odoo el rechazo a un segundo
    CFDI nominativo por pedido (la regla se apago el 24-dic, puede volver)."""
    cur = db.cursor()
    cur.execute(f"""SELECT COUNT(*) FROM {TBL_BILLING} WHERE marketplace = %s AND status = %s
                    AND processed_at >= NOW() - INTERVAL 12 HOUR""", (MARKETPLACE, ST_NOMINATIVA_UNICA))
    n = cur.fetchone()[0]
    cur.close()
    return bool(n)


def leer_rechazadas(db):
    """{factura: detalle} de las cancelaciones que agotaron sus intentos."""
    cur = db.cursor()
    cur.execute(f"""SELECT mkp_order_id, error_log FROM {TBL_BILLING}
                    WHERE marketplace = %s AND status = 'RECHAZADA' AND retry_count >= %s""",
                (MKP_DOBLES, MAX_RECHAZOS))
    salida = {clave.split(':', 1)[1]: detalle or '' for clave, detalle in cur.fetchall()}
    cur.close()
    return salida


def guardar_rechazo(db, so_name, factura, detalle):
    cur = db.cursor()
    cur.execute(f"""INSERT INTO {TBL_BILLING} (marketplace, mkp_order_id, odoo_so_name, status, error_log,
                                              retry_count, retry_count_loader, processed_at)
                    VALUES (%s, %s, %s, 'RECHAZADA', %s, 1, 0, NOW())
                    ON DUPLICATE KEY UPDATE status = 'RECHAZADA', error_log = VALUES(error_log),
                                            retry_count = retry_count + 1, processed_at = NOW()""",
                (MKP_DOBLES, f"CANCELACION:{factura}", so_name, detalle[:900]))
    db.commit()
    cur.execute(f"SELECT retry_count FROM {TBL_BILLING} WHERE marketplace = %s AND mkp_order_id = %s",
                (MKP_DOBLES, f"CANCELACION:{factura}"))
    intentos = cur.fetchone()[0]
    cur.close()
    if intentos == MAX_RECHAZOS:
        notify_slack(f"Walmart 07: la cancelacion de {factura} ({so_name}) fue rechazada en {intentos} corridas y "
                     f"ya no se pide sola: revisarla a mano. Ultimo motivo: {detalle[:200]}")


def marcar_cancelacion(db, so_name, factura, status):
    """Estado de la cancelacion pendiente en CANCELACION:<factura>. No toca la
    cuenta de rechazos (retry_count), que solo sube guardar_rechazo."""
    cur = db.cursor()
    cur.execute(f"""INSERT INTO {TBL_BILLING} (marketplace, mkp_order_id, odoo_so_name, status, error_log,
                                              retry_count, retry_count_loader, processed_at)
                    VALUES (%s, %s, %s, %s, NULL, 0, 0, NOW())
                    ON DUPLICATE KEY UPDATE status = VALUES(status), processed_at = NOW()""",
                (MKP_DOBLES, f"CANCELACION:{factura}", so_name, status))
    db.commit()
    cur.close()


def cerrar_pendientes(db, so_name):
    """La SO ya no tiene factura que cancelar (07 la cancelo o Finanzas a mano)."""
    cur = db.cursor()
    cur.execute(f"""UPDATE {TBL_BILLING} SET status = 'CERRADA', processed_at = NOW()
                    WHERE marketplace = %s AND odoo_so_name = %s
                      AND status IN ('POR_CANCELAR', 'EN_CANCELACION', 'RECHAZADA')""", (MKP_DOBLES, so_name))
    n = cur.rowcount
    db.commit()
    cur.close()
    return n


def rechazo_en_odoo(odoo, inv_id):
    """Mensaje del PAC en el documento CFDI de la factura, para el reporte. No
    decide nada: no dice cuantas veces se intento."""
    try:
        docs = odoo.execute_kw('l10n_mx_edi.document', 'search_read', [[('move_id', '=', inv_id)]],
                               {'fields': ['state', 'message'], 'order': 'id desc'})
    except Exception as e:
        log.warning(f"No se leyo el documento CFDI de la factura {inv_id}: {str(e)[:150]}")
        return ''
    fallidas = [d for d in docs if 'cancel' in (d['state'] or '') and 'failed' in (d['state'] or '')]
    return ' '.join((fallidas[0]['message'] or 'cancelacion fallida').split())[:300] if fallidas else ''


def raw_de(fila):
    return json.loads(fila['raw_json']) if isinstance(fila['raw_json'], str) else (fila['raw_json'] or {})


def revisar_cfdi(db, fila, so, lock):
    """Validaciones a), c) y la parte de e) que no depende de la SO, de un CFDI de
    Walmart. Devuelve (cfdi, None) o (None, motivo)."""
    uuid = normalizar_uuid(fila['cfdi_uuid'])
    if fila['status'] not in (ST_DOBLE_CFDI, ST_WM_LINKED):
        return None, f"CFDI {uuid[:8]} en {fila['status']}"
    if not fila['xml_data']:
        return None, f"CFDI {uuid[:8]} sin XML"
    try:
        cfdi = leer_cfdi_b64(fila['xml_data'])
    except Exception as e:
        return None, f"CFDI {uuid[:8]} XML ilegible ({str(e)[:80]})"
    if cfdi['uuid'] != uuid or cfdi['emisor_rfc'] != RFC_EMISOR or cfdi['tipo'] != 'I' \
            or len(cfdi['conceptos']) != 1:
        return None, f"CFDI {uuid[:8]} XML no importable (uuid/emisor/tipo/conceptos)"
    fecha = (cfdi['fecha'] or '')[:10]
    if lock and fecha <= lock:
        return None, f"c) CFDI {uuid[:8]} del {fecha}: periodo cerrado (candado {lock})"
    # a) estado en el SAT en este momento (una lectura: se reintenta una vez)
    est, error = None, ''
    for intento in range(2):
        try:
            est = sat.consultar_estado(cfdi['emisor_rfc'], cfdi['receptor_rfc'], cfdi['total'], uuid)
            break
        except Exception as e:
            error = str(e)[:80]
            if intento == 0:
                time.sleep(5)
    if est is None:
        return None, f"a) el SAT no respondio por {uuid[:8]} ({error})"
    if est['estado'] != 'Vigente':
        return None, f"a) CFDI {uuid[:8]} {est['estado']} en el SAT"
    if fila['status'] == ST_WM_LINKED:
        return cfdi, None
    # e) lo que valida 03 antes de crear
    raw = raw_de(fila)
    linea_wm = raw.get('linea') or {}
    piezas = cfdi['conceptos'][0]['cantidad'] or 1
    precio_pieza = a_float(linea_wm.get('price_amount')) / max(int(linea_wm.get('quantity') or 1), 1)
    esperado = round(precio_pieza * piezas, 2)
    if abs(cfdi['total'] - esperado) > TOLERANCIA_TOTAL:
        desc = descuento_con_iva(cfdi['descuento']) if cfdi['descuento'] > TOLERANCIA_CUADRE_CFDI else 0.0
        if not (desc and DESCUENTO_WALMART == 'replicar'
                and abs(cfdi['total'] + desc - esperado) <= TOLERANCIA_TOTAL):
            return None, f"e) CFDI {uuid[:8]} {cfdi['total']:,.2f} vs Walmart {esperado:,.2f}"
    upc_cfdi = (cfdi['conceptos'][0].get('no_identificacion') or '').lstrip('0')
    upc_wm = m03.upc_de_linea(db, linea_wm.get('iderp'))
    if upc_cfdi and upc_wm and upc_cfdi != upc_wm:
        return None, f"e) CFDI {uuid[:8]} del UPC {upc_cfdi}, la linea es del UPC {upc_wm}"
    return cfdi, None


def lineas_so_tras_cancelar(odoo, so, ids_a_cancelar):
    """Lineas de producto de la SO con las piezas que quedarian por facturar si se
    cancelan esas facturas (qty_invoiced menos lo que ellas facturaron)."""
    lineas = odoo.execute_kw('sale.order.line', 'search_read', [[('id', 'in', so['order_line'])]],
                             {'fields': ['id', 'name', 'sequence', 'display_type', 'product_id', 'product_uom',
                                         'product_uom_qty', 'qty_invoiced', 'price_unit', 'discount']})
    liberadas = defaultdict(float)
    for ln in odoo.execute_kw('account.move.line', 'search_read',
                              [[('move_id', 'in', ids_a_cancelar), ('display_type', '=', 'product')]],
                              {'fields': ['quantity', 'sale_line_ids']}):
        for sl in ln['sale_line_ids'] or []:
            liberadas[sl] += ln['quantity'] or 0
    salida = []
    for l in lineas:
        if l.get('display_type') in ('line_section', 'line_note') or not l.get('product_id'):
            continue
        l['libres'] = l['product_uom_qty'] - l['qty_invoiced'] + liberadas.get(l['id'], 0)
        salida.append(l)
    return salida


def evaluar_so(odoo, db, so_name, d, lock, varias_nominativas=True, rechazadas=None):
    """Devuelve (facturas_a_cancelar, filas_a_importar, motivo). motivo None = se puede.
    varias_nominativas: False si Odoo acaba de rechazar un segundo CFDI
    nominativo. rechazadas: {factura: detalle} que ya agotaron sus intentos;
    None para insistir (corrida manual)."""
    so = buscar_so(odoo, so_name)
    if not so:
        return [], [], 'SIN_SO'
    if so['state'] == 'cancel':
        return [], [], 'SO_CANCELADA'
    uuids = {normalizar_uuid(f['cfdi_uuid']) for f in d['filas']}
    vivas = facturas_existentes(odoo, so_name, so)
    ajenas = [f for f in vivas if normalizar_uuid(f.get('l10n_mx_edi_cfdi_uuid')) not in uuids
              and not (f.get('ref') or '').startswith(f"{IDEMPOTENCY_PREFIX}{so_name}:")]
    if not ajenas:
        return [], [f for f in d['filas'] if f['status'] == ST_DOBLE_CFDI], None
    info = {x['id']: x for x in odoo.execute_kw(
        'account.move', 'read', [[f['id'] for f in ajenas]],
        {'fields': ['invoice_date', 'invoice_origin', 'partner_id', 'l10n_mx_edi_cfdi_state']})}
    for f in ajenas:
        f['invoice_date'] = str(info[f['id']]['invoice_date'] or '')
        f['ya_pedida'] = info[f['id']]['l10n_mx_edi_cfdi_state'] in ('cancel_requested', 'cancel')
    for f in ajenas:
        x = info[f['id']]
        if f['state'] != 'posted':
            return ajenas, [], f"{f['name']}: NO_PUBLICADA"
        if (x['partner_id'] or [0])[0] != PARTNER_ID_PUBLICO_GENERAL:
            return ajenas, [], f"{f['name']}: NO_ES_PUBLICO_GENERAL"
        if (x['invoice_origin'] or '').strip() != so_name:
            return ajenas, [], f"{f['name']}: GLOBAL_U_OTRA_SO"
        if f.get('payment_state') not in ('not_paid', None, False):
            return ajenas, [], f"d) {f['name']}: CON_COBRO ({f.get('payment_state')})"
        if lock and str(x['invoice_date']) <= lock:
            return ajenas, [], f"c) {f['name']} del {x['invoice_date']}: periodo cerrado (candado {lock})"
        if x['l10n_mx_edi_cfdi_state'] not in ('sent', 'cancel_requested', 'cancel'):
            return ajenas, [], f"{f['name']}: SIN_CFDI ({x['l10n_mx_edi_cfdi_state']})"
    # Las que habria que pedir al SAT ahora (las ya pedidas siguen su camino).
    por_pedir = [f for f in ajenas if not f['ya_pedida']]
    # Una factura con NC no se cancela: la NC se quedaria sin factura. Mientras la NC
    # no se concilie, payment_state sigue en not_paid y la validacion d) no la ve.
    # Una sin liga cuenta por su SO; la que ya es de otra factura, no.
    if por_pedir:
        ncs = odoo.execute_kw('account.move', 'search_read', [[
            ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'), '|',
            ('reversed_entry_id', 'in', [f['id'] for f in por_pedir]),
            '&', ('reversed_entry_id', '=', False), ('invoice_origin', '=', so_name)]],
            {'fields': ['name']})
        if ncs:
            return ajenas, [], (f"{', '.join(f['name'] for f in por_pedir)}: CON_NOTA_DE_CREDITO "
                                f"({', '.join(str(n['name'] or n['id']) for n in ncs)})")
    # Cancelacion que ya agoto sus intentos: se publican los CFDI, no se pide otra.
    agotadas = [f['name'] for f in por_pedir if rechazadas is not None and f['name'] in rechazadas]
    for f in ajenas:
        f['agotada'] = f['name'] in agotadas

    # a), c), e) por CFDI
    cfdis = {}
    for fila in d['filas']:
        cfdi, motivo = revisar_cfdi(db, fila, so, lock)
        if motivo:
            return ajenas, [], motivo
        cfdis[fila['id']] = cfdi

    # e) si Odoo esta rechazando el segundo CFDI nominativo por pedido: cuentan los
    # que ya estan en la SO y los que faltan por importar.
    faltan = [f for f in d['filas'] if f['status'] == ST_DOBLE_CFDI
              and cfdis[f['id']]['receptor_rfc'] not in RFC_GENERICOS]
    if por_pedir and faltan and not varias_nominativas:
        nominativas = {normalizar_uuid(f.get('l10n_mx_edi_cfdi_uuid')) or f['name']
                       for f in nominativas_vivas(odoo, vivas)} | {normalizar_uuid(f['cfdi_uuid']) for f in faltan}
        if len(nominativas) > 1:
            return ajenas, [], (f"e) la SO tendria {len(nominativas)} CFDI nominativos y Odoo acaba de rechazar "
                                f"un segundo: no se cancela")

    # b) piezas por SKU: los CFDI de Walmart cubren todo lo que factura la nuestra
    piezas_wm = Counter()
    for fila in d['filas']:
        sku = ((raw_de(fila).get('linea') or {}).get('sku') or '').upper()
        piezas_wm[sku] += cfdis[fila['id']]['conceptos'][0]['cantidad'] or 1
    piezas_pg = Counter()
    for ln in odoo.execute_kw('account.move.line', 'search_read',
                              [[('move_id', 'in', [f['id'] for f in ajenas]), ('display_type', '=', 'product')]],
                              {'fields': ['product_id', 'quantity']}):
        sku = sku_de_producto(ln['product_id']) or ''
        if 'C-ENVIO' in sku:
            continue
        piezas_pg[sku] += ln['quantity'] or 0
    for sku_pg, n in piezas_pg.items():
        cubiertas = sum(v for s, v in piezas_wm.items() if mismo_sku(sku_pg, s))
        if n > cubiertas + 0.001:
            return ajenas, [], f"b) {sku_pg}: la factura tiene {n:g} pieza(s) y los CFDI de Walmart {cubiertas:g}"

    # e) despues de cancelar, cada CFDI por importar tiene linea con piezas y cuadra
    lineas = lineas_so_tras_cancelar(odoo, so, [f['id'] for f in ajenas])
    unica_wm_skus = {((raw_de(f).get('linea') or {}).get('sku') or '').upper() for f in d['filas']}
    por_importar = [f for f in d['filas'] if f['status'] == ST_DOBLE_CFDI]
    for fila in por_importar:
        cfdi = cfdis[fila['id']]
        concepto = cfdi['conceptos'][0]
        piezas = concepto['cantidad'] or 1
        sku = (raw_de(fila).get('linea') or {}).get('sku')
        del_sku = [l for l in lineas if mismo_sku(sku_de_producto(l['product_id']), sku)]
        if not del_sku and len(unica_wm_skus) == 1 and len(lineas) == 1:
            del_sku = lineas
        linea = next((l for l in del_sku if l['libres'] >= piezas), None)
        if not linea:
            return ajenas, [], f"e) CFDI {normalizar_uuid(fila['cfdi_uuid'])[:8]}: la SO no tendria piezas del SKU {sku}"
        linea['libres'] -= piezas
        precio = round((concepto['importe'] - concepto['descuento']) / piezas, 6)
        estimado = total_estimado([comando_linea(linea, piezas, price_unit=precio, discount=0)])
        if abs(estimado - cfdi['total']) > TOLERANCIA_TOTAL:
            return ajenas, [], f"e) CFDI {cfdi['uuid'][:8]}: Odoo estimado {estimado:,.2f} vs CFDI {cfdi['total']:,.2f}"
    return ajenas, por_importar, None


def dobles_sin_fila(odoo, excluir):
    """Renglones de reporte de los dobles vivos en Odoo que no estan en la tabla
    como DOBLE_CFDI. Solo lectura. Una factura parcial (CFDI de Walmart por unas
    piezas y publico general por el resto) no pasa del total de la SO."""
    vivas = [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'), ('payment_state', '!=', 'reversed')]
    campos = {'fields': ['name', 'invoice_origin', 'amount_total', 'invoice_date']}
    walm = defaultdict(list)
    for f in odoo.execute_kw('account.move', 'search_read',
                             [vivas + [('journal_id', '=', get_journal_id(odoo, JOURNAL_WALMART_CODE))]], campos):
        so = (f['invoice_origin'] or '').strip()
        if so and so not in excluir:
            walm[so].append(f)
    salida = []
    for bloque in lotes(sorted(walm), 200):
        pg = odoo.execute_kw('account.move', 'search_read',
                             [vivas + [('partner_id', '=', PARTNER_ID_PUBLICO_GENERAL),
                                       ('invoice_origin', 'in', bloque)]], campos)
        if not pg:
            continue
        total_so = {s['name']: a_float(s['amount_total']) for s in odoo.execute_kw(
            'sale.order', 'search_read', [[('name', 'in', sorted({f['invoice_origin'] for f in pg}))]],
            {'fields': ['name', 'amount_total']})}
        for f in pg:
            so = f['invoice_origin']
            facturado = sum(a_float(x['amount_total']) for x in walm[so]) \
                + sum(a_float(x['amount_total']) for x in pg if x['invoice_origin'] == so)
            if so in total_so and facturado > total_so[so] + TOLERANCIA_TOTAL:
                salida.append({'so': so, 'pedidos': '', 'factura': f['name'], 'fecha': str(f['invoice_date'] or ''),
                               'total': a_float(f['amount_total']), 'estado': 'DOBLE_SIN_FILA',
                               'detalle': 'Viva a publico general junto a ' + ', '.join(x['name'] for x in walm[so])
                                          + f"; facturado {facturado:,.2f} vs SO {total_so[so]:,.2f}. No se cancela sola"})
    return salida


def solicitar_cancelacion(odoo, inv_id):
    """De amazon/12: asistente de button_request_cancel con motivo 02."""
    try:
        accion = odoo.execute_kw('account.move', 'button_request_cancel', [[inv_id]])
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            raise
        accion = None
    if not isinstance(accion, dict) or not accion.get('res_model'):
        raise Exception(f"button_request_cancel no abrio asistente ({accion!r})")
    modelo, ctx = accion['res_model'], accion.get('context') or {}
    campos = odoo.execute_kw(modelo, 'fields_get', [], {'attributes': ['type', 'selection']})
    if 'cancellation_reason' not in campos:
        raise Exception(f"{modelo} no tiene cancellation_reason")
    claves = [s[0] for s in campos['cancellation_reason'].get('selection') or []]
    if MOTIVO_SAT not in claves:
        raise Exception(f"Motivo {MOTIVO_SAT} no esta en {claves}")
    wiz = odoo.execute_kw(modelo, 'create', [{'cancellation_reason': MOTIVO_SAT}], {'context': ctx})
    for metodo in ('action_cancel_invoice', 'action_cancel'):
        try:
            odoo.execute_kw(modelo, metodo, [[wiz]], {'context': ctx})
            return
        except Exception as e:
            if 'cannot marshal None' in str(e):
                return
            if 'has no attribute' in str(e) or 'does not exist' in str(e):
                continue
            raise
    raise Exception(f"{modelo}: no se encontro el metodo para confirmar la cancelacion")


def leer(odoo, inv_id):
    return odoo.execute_kw('account.move', 'read', [[inv_id]],
                           {'fields': ['name', 'state', 'l10n_mx_edi_cfdi_state', 'payment_state']})[0]


def cancelar(odoo, f, uuids_wm, autorizacion, pedir=True):
    """Devuelve (estado, detalle). Con pedir=False solo termina una cancelacion que
    ya se habia solicitado."""
    est = leer(odoo, f['id'])
    if est['l10n_mx_edi_cfdi_state'] == 'sent' and not pedir:
        return 'EN_CANCELACION', 'la solicitud ya no esta en curso y la regla vencio: no se pide otra'
    if est['l10n_mx_edi_cfdi_state'] == 'sent':
        solicitar_cancelacion(odoo, f['id'])
        est = leer(odoo, f['id'])
        if est['state'] != 'cancel' and est['l10n_mx_edi_cfdi_state'] not in ('cancel_requested', 'cancel'):
            return 'ERROR', f"la solicitud no quedo registrada (cfdi_state={est['l10n_mx_edi_cfdi_state']})"
        postear_chatter(odoo, f['id'], [
            f"Cancelacion ante el SAT con motivo {MOTIVO_SAT} solicitada por Data via API: Facturacion Walmart.",
            'Doble CFDI: el cliente facturo con Walmart. CFDI de Walmart: ' + ', '.join(sorted(uuids_wm)),
            autorizacion + ' El CFDI de Walmart se importa en el diario WALM en la misma corrida.',
        ])
    if est['state'] != 'cancel':
        ejecutar_sin_retorno(odoo, 'account.move', 'l10n_mx_edi_cfdi_try_sat', [f['id']])
        est = leer(odoo, f['id'])
    if est['state'] != 'cancel' and est['l10n_mx_edi_cfdi_state'] == 'cancel':
        # El SAT ya la cancelo y el asiento sigue publicado.
        ejecutar_sin_retorno(odoo, 'account.move', 'button_draft', [f['id']])
        ejecutar_sin_retorno(odoo, 'account.move', 'button_cancel', [f['id']])
        est = leer(odoo, f['id'])
    if est['state'] == 'cancel':
        return 'CANCELADA', f"cfdi_state={est['l10n_mx_edi_cfdi_state']}"
    return 'EN_CANCELACION', f"state={est['state']} cfdi_state={est['l10n_mx_edi_cfdi_state']}"


def importar(odoo, db, filas, catalogos, cache, stats, cancelar_despues=()):
    """03.procesar sobre las filas DOBLE_CFDI de la SO, con la factura a publico
    general todavia viva (cancelar_despues). [(uuid, factura, resultado)]"""
    salida = []
    for fila in filas:
        if not claim(db, fila['id'], fila['status']):
            salida.append((normalizar_uuid(fila['cfdi_uuid']), '', 'OCUPADA'))
            continue
        try:
            r = m03.procesar(odoo, db, fila, catalogos, cache, stats, cancelar_despues=cancelar_despues)
        except Exception as e:
            log.exception(f"{fila['mkp_order_id']}: error al importar")
            m03.update_fila(db, fila['id'], 'ERROR', f"Inesperado en 07: {str(e)[:400]}", sumar_retry=True)
            r = 'error'
        nombre = ''
        if r in ('creada', 'adoptada'):
            cur = db.cursor(dictionary=True)
            cur.execute(f"SELECT JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.facturas_odoo[0].name')) n "
                        f"FROM {TBL_BILLING} WHERE id = %s", (fila['id'],))
            nombre = (cur.fetchone() or {}).get('n') or ''
            cur.close()
        salida.append((normalizar_uuid(fila['cfdi_uuid']), nombre, r))
    return salida


def reconciliar_205(odoo, db, so_name, catalogos):
    """205.06.003 de las facturas de Walmart de la SO contra la salida. Solo
    concilia; si falla, lo avisa el log (Finanzas lo ve en el cierre)."""
    so = buscar_so(odoo, so_name)
    if not so or not catalogos:
        return
    try:
        walm = odoo.execute_kw('account.move', 'search_read', [[
            ('invoice_origin', '=', so_name), ('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
            ('journal_id', '=', get_journal_id(odoo, JOURNAL_WALMART_CODE))]], {'fields': ['name']})
        for f in walm:
            conc = conciliar_salida(odoo, so, f['id'], catalogos['cuenta_merc_no_enviada'])
            log.info(f"{so_name} {f['name']}: 205.06.003 {conc['estado']} {conc.get('detalle') or ''}")
    except Exception as e:
        log.warning(f"{so_name}: no se pudo conciliar la 205.06.003 ({str(e)[:200]})")


def escribir_reporte(filas, aplicar, para_correo):
    """Copia con fecha en finanzas/ siempre; el CSV del correo solo si hay correo."""
    campos = ['so', 'pedidos', 'factura', 'fecha', 'total', 'estado', 'detalle',
              'cfdi_walmart_uuid', 'cfdi_walmart_factura', 'cfdi_walmart_total', 'importacion']
    os.makedirs(CARPETA_COPIA, exist_ok=True)
    copia = os.path.join(CARPETA_COPIA, f"dobles_wm_{ENTORNO}_{ahora_cdmx():%Y-%m-%d_%H%M}"
                                        f"{'' if aplicar else '_simulacion'}.csv")
    with open(copia, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=campos, extrasaction='ignore')
        w.writeheader()
        w.writerows(filas)
    log.info(f"CSV: {copia}")
    if para_correo:
        os.makedirs(REPORTE_DIR, exist_ok=True)
        shutil.copyfile(copia, os.path.join(REPORTE_DIR, ARCHIVO_CSV))


def escribir_correo(filas):
    """HTML para Finanzas: lo cancelado y lo importado (con UUID) y lo que no se cancelo."""
    canceladas = [r for r in filas if r['estado'] in ('CANCELADA', 'EN_CANCELACION') and r.get('factura')]
    importadas = [r for r in filas if r.get('importacion') == 'creada' or r.get('importacion') == 'adoptada']
    otras = [r for r in filas if r['estado'] not in ('CANCELADA', 'EN_CANCELACION', 'SIN_FACTURA_QUE_CANCELAR',
                                                     'IMPORTACION')]
    if not canceladas and not importadas:
        return False
    td = 'style="border:1px solid #d0d7de;padding:4px 6px;"'
    th = 'style="border:1px solid #d0d7de;padding:4px 6px;background:#f3f4f6;text-align:left;"'

    def tabla(encabezados, renglones):
        h = ''.join(f"<th {th}>{e}</th>" for e in encabezados)
        b = ''.join('<tr>' + ''.join(f"<td {td}>{c}</td>" for c in r) + '</tr>' for r in renglones)
        return f'<table cellspacing="0" style="border-collapse:collapse;font-size:13px;margin:4px 0 12px;">' \
               f'<tr>{h}</tr>{b}</table>'

    vistas, ren_c = set(), []
    for r in canceladas:
        if r['factura'] in vistas:
            continue
        vistas.add(r['factura'])
        ren_c.append([r['so'], r['factura'], r['fecha'], f"${a_float(r['total']):,.2f}",
                      'Cancelada' if r['estado'] == 'CANCELADA' else 'En cancelacion (SAT)'])
    ren_i = [[r['so'], r['cfdi_walmart_factura'], r['cfdi_walmart_uuid'], f"${a_float(r['cfdi_walmart_total']):,.2f}"]
             for r in importadas]
    ren_o = []
    vistas = set()
    for r in otras:
        clave = (r['so'], r['estado'])
        if clave in vistas:
            continue
        vistas.add(clave)
        ren_o.append([r['so'], r.get('factura') or '', f"{r['estado']} {r.get('detalle') or ''}".strip()])
    total_c = sum(a_float(x[3].replace('$', '').replace(',', '')) for x in ren_c)
    html = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1f2328;max-width:760px;">'
        f"<p>Saneamiento de dobles Walmart 2026 (regla del 14-dic, vigente al {REGLA_HASTA}). "
        f"Corrida del {ahora_cdmx():%d-%m-%Y %H:%M}.</p>"
        f"<h3 style=\"font-size:15px;margin:12px 0 4px;\">Cancelacion con motivo 02 solicitada: {len(ren_c)} "
        f"(${total_c:,.2f})</h3>" + tabla(['SO', 'Factura', 'Fecha', 'Total', 'Estado'], ren_c) +
        f"<h3 style=\"font-size:15px;margin:12px 0 4px;\">CFDI de Walmart importados en WALM: {len(ren_i)}</h3>"
        + tabla(['SO', 'Factura', 'UUID', 'Total'], ren_i)
        + ((f"<h3 style=\"font-size:15px;margin:12px 0 4px;\">Pendientes o no cancelados: {len(ren_o)}</h3>"
            + tabla(['SO', 'Factura', 'Motivo'], ren_o)) if ren_o else '')
        + '<p style="color:#57606a;font-size:12px;">Validaciones antes de cancelar: a) CFDI de Walmart '
          'vigentes en el SAT; b) cubren todas las piezas; c) periodos abiertos; d) sin cobro; e) importables. '
          'Detalle en el CSV adjunto.</p></div>')
    with open(os.path.join(REPORTE_DIR, ARCHIVO_HTML), 'w', encoding='utf-8') as fh:
        fh.write(html)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--aplicar', action='store_true', help='cancela e importa (sin esto, simula)')
    ap.add_argument('--limite', type=int, default=0, help='maximo de SO a sanear')
    ap.add_argument('--pedidos', default='', help='solo estos customer_order_id (coma)')
    ap.add_argument('--autorizadas', default='',
                    help='archivo con los nombres de factura que Finanzas autorizo (uno por linea)')
    args = ap.parse_args()
    pedidos = {p.strip() for p in args.pedidos.split(',') if p.strip()}
    autorizadas = None
    if args.autorizadas:
        with open(args.autorizadas, encoding='utf-8') as fh:
            autorizadas = {x.strip() for x in fh if x.strip()}
    hoy = f"{ahora_cdmx():%Y-%m-%d}"
    regla_vigente = hoy <= REGLA_HASTA
    aplicar = args.aplicar and (regla_vigente or autorizadas is not None)
    limite = args.limite or MAX_FACTURAS or 0
    if autorizadas is not None:
        autorizacion = 'Autorizado por Finanzas (lista de facturas).'
    else:
        autorizacion = (f"Regla de saneamiento 2026 de Finanzas (correo del 14-dic-2026, vigente al "
                        f"{REGLA_HASTA}): validaciones a) a e).")

    banner(f"07 - DOBLES A PUBLICO GENERAL (motivo {MOTIVO_SAT}) | {ENTORNO} | "
           f"{'APLICAR' if aplicar else 'SIMULACION'}")
    if args.aplicar and not aplicar:
        log.info(f"La regla de saneamiento vence el {REGLA_HASTA}: sin --autorizadas solo se reporta.")
    validar_entorno()
    db = get_db_connection()
    odoo = OdooModelProxy()
    lock = candado(odoo)
    catalogos = cargar_catalogos(odoo) if args.aplicar else None
    por_so = filas_de_so(db, pedidos)
    log.info(f"SO con DOBLE_CFDI: {len(por_so)} | candado de periodo: {lock or 'sin candado'}")

    varias = not nominativa_rechazada(db)
    if not varias:
        log.warning('Odoo acaba de rechazar un segundo CFDI nominativo por pedido: no se cancelan SO con varios')
    rechazadas = None if (pedidos or autorizadas is not None) else leer_rechazadas(db)

    filas, hechas, stats, cache, terminadas = [], 0, Counter(), {}, 0
    for so_name in sorted(por_so):
        d = por_so[so_name]
        base = {'so': so_name, 'pedidos': ','.join(sorted(d['pedidos']))}
        try:
            ajenas, por_importar, motivo = evaluar_so(odoo, db, so_name, d, lock,
                                                      varias and not stats['rechazo_nominativa'], rechazadas)
        except Exception as e:
            log.exception(f"{so_name}: error al evaluar")
            filas.append(dict(base, estado='ERROR_AL_EVALUAR', detalle=str(e)[:300]))
            continue
        if not motivo and autorizadas is not None and any(f['name'] not in autorizadas for f in ajenas):
            motivo = 'NO_ESTA_EN_LISTA_DE_FINANZAS'
        # Regla vencida: solo se termina lo que ya se habia pedido al SAT.
        terminar = args.aplicar and not aplicar and bool(ajenas) and all(f.get('ya_pedida') for f in ajenas)
        if not motivo and ajenas and not regla_vigente and autorizadas is None and not terminar:
            motivo = f"REGLA_VENCIDA ({REGLA_HASTA})"
        info_f = [dict(base, factura=f['name'], total=a_float(f['amount_total']), fecha=f.get('invoice_date', ''))
                  for f in ajenas] \
            or [dict(base, factura='', total=0, fecha='')]
        if motivo:
            for x in info_f:
                filas.append(dict(x, estado='NO_SE_CANCELA', detalle=motivo))
            log.info(f"{so_name}: no se cancela: {motivo}")
            continue
        if not aplicar and not terminar:
            for x in info_f:
                agotada = any(f.get('agotada') for f in ajenas)
                filas.append(dict(x, estado=('A_PUBLICAR' if agotada else 'A_PUBLICAR_Y_CANCELAR') if ajenas
                                  else 'SIN_FACTURA_QUE_CANCELAR',
                                  detalle=f"{len(por_importar)} CFDI de Walmart por publicar"
                                          + ('; la cancelacion queda a mano' if agotada else
                                             '; despues se cancela la nuestra')))
            continue
        if limite and hechas >= limite:
            for x in info_f:
                filas.append(dict(x, estado='TOPE', detalle=''))
            continue
        hechas += 1
        terminadas += terminar
        uuids_wm = {normalizar_uuid(f['cfdi_uuid']) for f in d['filas']}

        # 1) PRIMERO SE PUBLICAN los CFDI de Walmart (Finanzas, 24-dic). 03 deja la
        #    factura en 'posted' antes de responder 'creada'; 'adoptada' ya lo esta.
        publicados = True
        for uuid, nombre, r in importar(odoo, db, por_importar, catalogos, cache, stats,
                                        cancelar_despues=[f['id'] for f in ajenas]):
            total = next((a_float(x['total_amount']) for x in por_importar
                          if normalizar_uuid(x['cfdi_uuid']) == uuid), 0)
            log.info(f"{so_name} CFDI {uuid}: {r} {nombre}")
            ok = r in ('creada', 'adoptada')
            publicados = publicados and ok
            filas.append(dict(base, factura='', estado='IMPORTACION' if ok else 'IMPORTACION_PENDIENTE',
                              detalle='' if ok else f"CFDI {uuid[:8]}: {r}; " + (
                                  'Odoo rechazo el segundo CFDI nominativo; ' if r == 'nominativa_unica' else '')
                                  + 'se reintenta en la siguiente corrida',
                              cfdi_walmart_uuid=uuid, cfdi_walmart_factura=nombre, cfdi_walmart_total=total,
                              importacion=r))
        if not ajenas:
            filas.append(dict(base, factura='', total=0, estado='SIN_FACTURA_QUE_CANCELAR', detalle=''))
            if publicados and cerrar_pendientes(db, so_name):
                reconciliar_205(odoo, db, so_name, catalogos)
            continue
        if not publicados:
            for f in ajenas:
                filas.append(dict(base, factura=f['name'], total=a_float(f['amount_total']),
                                  fecha=f.get('invoice_date', ''), estado='NO_SE_CANCELA',
                                  detalle='Primero se publica el CFDI de Walmart: no quedo publicado, la '
                                          'factura sigue viva'))
            continue
        for f in ajenas:
            if not f.get('ya_pedida') and not f.get('agotada'):
                marcar_cancelacion(db, so_name, f['name'], 'POR_CANCELAR')

        # 2) DESPUES se cancela la nuestra.
        estados = []
        for f in ajenas:
            if f.get('agotada'):
                estado, detalle = 'CANCELAR_A_MANO', (f"CFDI de Walmart publicados; la cancelacion se rechazo en "
                                                      f"{MAX_RECHAZOS} corridas y no se vuelve a pedir "
                                                      f"({(rechazadas or {}).get(f['name'], '')[:150]})")
            else:
                try:
                    estado, detalle = cancelar(odoo, f, uuids_wm, autorizacion, pedir=aplicar)
                    if estado == 'ERROR':   # el PAC no acepto la solicitud
                        detalle = f"{rechazo_en_odoo(odoo, f['id'])} | {detalle}".strip(' |')
                        guardar_rechazo(db, so_name, f['name'], detalle)
                except Exception as e:
                    estado, detalle = 'ERROR', str(e)[:300]
                    if isinstance(e, xmlrpc.client.Fault):   # Odoo respondio que no; un corte de red no cuenta
                        guardar_rechazo(db, so_name, f['name'], detalle)
                if estado in ('CANCELADA', 'EN_CANCELACION'):
                    marcar_cancelacion(db, so_name, f['name'], estado)
            log.info(f"{so_name} {f['name']}: {estado} {detalle}")
            estados.append(estado)
            filas.append(dict(base, factura=f['name'], total=a_float(f['amount_total']),
                              fecha=f.get('invoice_date', ''), estado=estado, detalle=detalle))

        # 3) Cancelada la nuestra, la salida queda libre: se concilia con las de Walmart.
        if estados and all(e == 'CANCELADA' for e in estados):
            reconciliar_205(odoo, db, so_name, catalogos)
    db.close()
    sin_fila = []
    if not pedidos and autorizadas is None:
        try:
            sin_fila = dobles_sin_fila(odoo, set(por_so))
        except Exception as e:   # es solo reporte: no detiene lo demas
            log.exception('No se pudieron buscar los dobles sin fila')
            notify_slack(f"Walmart 07: no se pudieron buscar los dobles fuera de la tabla ({str(e)[:200]}).")
    filas += sin_fila

    resumen = Counter(r['estado'] for r in filas)
    for k, n in sorted(resumen.items()):
        log.info(f"  {k:<28} {n:>5}")
    correo = (aplicar or (terminadas and resumen.get('CANCELADA'))) and escribir_correo(filas)
    # Regla vencida: no hay correo a Finanzas, pero el CSV queda en la ejecucion
    # de Kestra y Slack avisa (antes se quedaba en simulacion sin decir nada).
    vencida = args.aplicar and not aplicar
    escribir_reporte(filas, aplicar or terminadas, correo or vencida or bool(sin_fila))
    if sin_fila and args.aplicar:
        notify_slack(f"Walmart 07: {len(sin_fila)} factura(s) a publico general vivas por "
                     f"${sum(r['total'] for r in sin_fila):,.2f} en SO que ya tienen su CFDI de Walmart en WALM. "
                     f"07 no las cancela: revisarlas con Finanzas (DOBLE_SIN_FILA en {ARCHIVO_CSV}).")
    if vencida and por_so:
        facturas = {r['factura']: a_float(r.get('total')) for r in filas
                    if r.get('factura') and r['estado'] != 'DOBLE_SIN_FILA'}
        listas = {r['factura'] for r in filas if r.get('factura') and 'REGLA_VENCIDA' in (r.get('detalle') or '')}
        notify_slack(f"Walmart 07 (dobles): la regla de Finanzas para cancelar dobles vencio el {REGLA_HASTA}. "
                     f"Desde entonces 07 SOLO REPORTA: no pide cancelaciones nuevas (termino {terminadas} que ya "
                     f"estaban pedidas). Hoy hay {len(por_so)} SO con "
                     f"doble y {len(facturas)} factura(s) a publico general por ${sum(facturas.values()):,.2f}; "
                     f"{len(listas)} cumplian las validaciones. Falta que Finanzas defina la regla de 2027 "
                     f"(detalle en {ARCHIVO_CSV}).")
    if correo:
        log.info(f"Correo para Finanzas: {os.path.join(REPORTE_DIR, ARCHIVO_HTML)}")
    errores = resumen.get('ERROR', 0) + resumen.get('ERROR_AL_EVALUAR', 0) \
        + sum(1 for r in filas if r.get('importacion') not in (None, 'creada', 'adoptada'))
    if (aplicar or terminadas) and (resumen.get('CANCELADA') or errores):
        notify_slack(f"Walmart 07 (dobles): canceladas={resumen.get('CANCELADA', 0)} "
                     f"en_cancelacion={resumen.get('EN_CANCELACION', 0)} "
                     f"importadas={sum(1 for r in filas if r.get('importacion') in ('creada', 'adoptada'))} "
                     f"no_cumplen={resumen.get('NO_SE_CANCELA', 0)} errores={errores}")


if __name__ == '__main__':
    configurar_log()
    main()
