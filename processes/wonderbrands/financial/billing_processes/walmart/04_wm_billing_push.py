"""
04_wm_billing_push.py
---------------------
Emite (y en produccion timbra) la factura de las ventas de Walmart que el
cliente NO facturo con Walmart: una factura por SO, a publico en general
(XAXX010101000), CxC 105.01.007, sin restriccion de OUT.

Toma las filas PENDING_WB_INVOICE. Candados, en orden:

  A. FENIX AL DIA (fail-closed). Si la ultima corrida completa del ETL de la
     API de Fenix (00b, marca ETL:ULTIMA_CORRIDA) tiene mas de
     WM_FENIX_MAX_HORAS, no se emite NADA: no sabriamos si el cliente pidio
     factura a Walmart y saldria un doble CFDI. Ya no depende del crawler.
  B. ULTIMA MIRADA A FENIX. Justo antes de emitir se buscan, por las ordenes
     del lote, peticiones de factura de la API (filas PRECFDI / BLOQUEADO de
     cualquier estado) y filas del crawler. Si aparece cualquiera, la orden
     pasa a RECLASIFICAR y no se emite. Si la consulta falla, se aborta.
  B2. CFDI DE WALMART SIN LIGAR. La API de Fenix no lista todas las peticiones
     (el pedido 600000121084541 tiene CFDI vigente y no sale en la API). Si en
     el repositorio hay un CFDI de Walmart SIN_LIGAR timbrado entre la venta y
     WM_B2_DIAS dias despues, con total = precio de una linea x piezas del CFDI
     (+-0.02) y el mismo UPC que la linea, la orden pasa a RECLASIFICAR: puede
     ser suyo. Se resuelve cuando ese CFDI se liga (por folio, crawler o
     Finanzas). El UPC de la linea sale de wm_order_line (API de Walmart), que
     coincide con el NoIdentificacion del CFDI (232 de 232 en octubre).
  C. GRACIA. El cliente tiene 30 dias para pedir factura a Walmart. Se espera
     WM_GRACE_DAYS desde order_date: 7 dias (Finanzas lo dejo a criterio de
     Data el 25-nov). En los datos el 94% de las peticiones llega en 3 dias, el
     99.8% en 5 y el 100% en 10 (434 peticiones de ventas hasta el 9-oct).
     Mas gracia casi no evita dobles CFDI y amontona el cierre de mes, donde
     todo lo pendiente se timbra en los dias 1-2. En el cierre de mes (dias 1..WM_DIAS_CIERRE_MES) la venta del mes
     anterior se emite sin gracia con fecha del ultimo dia de ese mes.
  D. 72 HORAS. Con fecha del mes anterior, no se crea despues de
     limite_72h(): el SAT ya no la timbraria.
  E. REVALIDACION FAIL-CLOSED justo antes del create: cualquier factura viva
     de la SO (1a1, proceso manual, global, CFDI de Walmart) -> no se crea
     (ALREADY_ODOO_INVOICED). Si la consulta falla, no se crea.
  F. TOTAL: lo que Odoo va a facturar contra lo que vendio Walmart (+-$1). Si
     no cuadra porque a la SO le falta un SKU que Walmart vendio ->
     SO_INCOMPLETA (no se factura incompleta; se reevalua al agregar la linea).
     Si no, TOTAL_DIFF.

Idempotencia: ref = AUTOINV:<SO>. Un create con respuesta perdida se busca por
esa ref y se adopta; nunca se reintenta.

  E2. BACKLOG: si la SO tuvo un CFDI a nombre del cliente (de Walmart) que se
     cancelo y no tiene factura viva -> WM_BACKLOG_CFDI_CANCELADO, no se factura
     a publico general (Finanzas, 7-dic, punto 11).

Variables: WM_ENTORNO, WM_MAX_FACTURAS, WM_GRACE_DAYS, WM_FENIX_MAX_HORAS,
WM_DIAS_CIERRE_MES, WM_PUSH_DESDE (primer dia de venta que se factura).
"""

import os
import sys
import json
import xmlrpc.client
from collections import Counter
from datetime import timedelta

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _wm_common import (configurar_log, log, banner, validar_entorno, notify_slack,
                        get_db_connection, OdooModelProxy, OdooWriteUncertain,
                        cargar_catalogos, buscar_so, facturas_existentes, resumen_factura,
                        confirmar_so, buscar_por_ref, leer_lineas_so, comando_linea,
                        total_estimado, fijar_cxc, timbrar, conciliar_salida, postear_chatter,
                        reset_stuck_processing, claim, update_fila, frescura_etl_fenix, MKP_FENIX,
                        CFDI_SIN_LIGAR, upc_por_linea,
                        ahora_cdmx, inicio_de_mes, en_cierre_de_mes, limite_72h, a_datetime,
                        a_float, lotes, HOY_CORRIDA, DO_STAMPING,
                        TBL_BILLING, MARKETPLACE, IDEMPOTENCY_PREFIX,
                        PARTNER_ID_PUBLICO_GENERAL, PAYMENT_METHOD_TRANSFERENCIA,
                        TOLERANCIA_TOTAL, MAX_FACTURAS, ACCOUNT_MERC_NO_ENVIADA,
                        ST_PENDING_WB, ST_WB_INVOICED, ST_ALREADY, ST_NO_SO,
                        ST_SO_CANCELADA, ST_SO_OTRO_EQUIPO, ST_TOTAL_DIFF,
                        ST_RECLASIFICAR, ST_ERROR, ST_BORRADOR_AJENO, ST_SO_INCOMPLETA,
                        sku_de_producto, mismo_sku, descuento_con_iva,
                        cfdis_cliente_cancelados, ST_WM_BACKLOG, ST_SIN_FACTURA_ANTES)

GRACE_DAYS = int(os.getenv('WM_GRACE_DAYS', '7'))
# Primer dia de venta que 04 factura. Arranque del 7-dic-2026: noviembre ya lo
# timbro el proceso manual (hotfix, con fecha de noviembre); el flujo barre
# noviembre solo para importar los CFDI de Walmart (01-03). Lo de noviembre que
# quede para publico general se lista en el control y lo decide Finanzas: con
# fecha de diciembre ya no es su mes. Vacio = sin limite.
PUSH_DESDE = os.getenv('WM_PUSH_DESDE', '').strip()
FENIX_MAX_HORAS = float(os.getenv('WM_FENIX_MAX_HORAS', '48'))
B2_DIAS = int(os.getenv('WM_B2_DIAS', '7'))   # 0 = candado B2 apagado


def fetch_pendientes(db):
    cur = db.cursor(dictionary=True)
    cur.execute(f"""
        SELECT id, mkp_order_id, odoo_so_name, total_amount, raw_json
        FROM {TBL_BILLING}
        WHERE marketplace = %s AND status = %s AND retry_count_loader < 3
        ORDER BY id ASC
    """, (MARKETPLACE, ST_PENDING_WB))
    filas = cur.fetchall()
    cur.close()
    for f in filas:
        f['raw'] = json.loads(f['raw_json']) if isinstance(f['raw_json'], str) else (f['raw_json'] or {})
    return filas


def fecha_y_turno(fila):
    """Decide si a la fila ya le toca y con que fecha.
    Devuelve (le_toca, fecha_factura o None, motivo)."""
    venta = a_datetime(fila['raw']['order_date'])       # ya en hora de Mexico
    if PUSH_DESDE and venta < a_datetime(f"{PUSH_DESDE[:10]} 00:00:00"):
        return False, None, 'ANTES_DE_WM_PUSH_DESDE'
    mes_anterior = venta < inicio_de_mes()
    if mes_anterior and en_cierre_de_mes():
        fecha = (inicio_de_mes() - timedelta(days=1)).strftime('%Y-%m-%d')
        if ahora_cdmx() >= limite_72h():
            return False, fecha, 'FUERA_72H'
        return True, fecha, 'CIERRE_MES'
    if venta + timedelta(days=GRACE_DAYS) > HOY_CORRIDA:
        return False, None, 'GRACIA'
    return True, None, ('MES_ANTERIOR_FUERA_DE_CIERRE' if mes_anterior else 'NORMAL')


def ordenes_con_fenix(db, pedidos):
    """Ultima mirada a Fenix: ordenes con peticion de factura en la API (00b) o
    con fila en el crawler. Lanza si falla (fail-closed)."""
    con_fila = set()
    buscados = set(pedidos)
    cur = db.cursor()
    cur.execute(f"""SELECT JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.orderno')) FROM {TBL_BILLING}
                    WHERE marketplace = %s AND (mkp_order_id LIKE 'PRECFDI:%%' OR mkp_order_id LIKE 'BLOQUEADO:%%')""",
                (MKP_FENIX,))
    con_fila.update(r[0] for r in cur.fetchall() if r[0] in buscados)
    for chunk in lotes(pedidos, 500):
        cur.execute(f"""SELECT DISTINCT pedido FROM somos_reyes.wm_fenix_invoices_report
                        WHERE tipo_documento = 'I' AND pedido IN ({','.join(['%s'] * len(chunk))})""",
                    tuple(chunk))
        con_fila.update(r[0] for r in cur.fetchall())
    cur.close()
    return con_fila


def cfdi_sin_ligar_posible(db, filas):
    """{id de fila: uuid} de las ordenes del lote para las que hay un CFDI de
    Walmart SIN_LIGAR que podria ser suyo (B2). Lanza si falla (fail-closed)."""
    if B2_DIAS <= 0 or not filas:
        return {}
    cur = db.cursor()
    cur.execute(f"""SELECT cfdi_uuid, raw_json FROM {TBL_BILLING}
                    WHERE marketplace = %s AND mkp_order_id LIKE 'CFDI:%%' AND status = %s""",
                (MKP_FENIX, CFDI_SIN_LIGAR))
    sueltos = []
    for uuid, raw in cur.fetchall():
        raw = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or {})
        if raw.get('fecha'):
            # Total antes del descuento de Walmart: es el que se compara con el precio.
            sueltos.append((uuid, a_datetime(str(raw['fecha']).replace('T', ' ')),
                            round(a_float(raw.get('total')) + descuento_con_iva(raw.get('descuento')), 2),
                            a_float(raw.get('cantidad')) or 1.0,
                            str(raw.get('upc') or '').lstrip('0')))
    # UPC de cada linea (API de Walmart): es el NoIdentificacion del CFDI.
    upcs = upc_por_linea(cur, {l.get('iderp') for f in filas for l in f['raw'].get('lineas', [])}) if sueltos else {}
    cur.close()
    posibles = {}
    for f in filas:
        venta = a_datetime(f['raw']['order_date'])
        for l in f['raw'].get('lineas', []):
            unit = a_float(l.get('price_amount')) / max(int(l.get('quantity') or 1), 1)
            upc_linea = upcs.get(l.get('iderp'))
            for uuid, fecha, total, cant, upc in sueltos:
                if (venta <= fecha <= venta + timedelta(days=B2_DIAS)
                        and abs(unit * cant - total) <= 0.02
                        and (not upc_linea or not upc or upc == upc_linea)):
                    posibles[f['id']] = uuid
                    break
            if f['id'] in posibles:
                break
    return posibles


def revisar_anteriores(odoo, db, filas, stats):
    """Ventas anteriores a WM_PUSH_DESDE (noviembre, que timbro el proceso
    manual): 04 no las factura; solo las cierra. Con factura viva ->
    ALREADY_ODOO_INVOICED; con CFDI de cliente cancelado -> backlog; sin
    ninguna -> WM_SIN_FACTURA_ANTES_ARRANQUE, para que Finanzas decida (con
    fecha de hoy ya no seria su mes). La replica descarta primero las SO ya
    facturadas; Odoo solo se consulta para el resto. Solo lee Odoo."""
    if not filas:
        return
    cur = db.cursor()
    facturadas = set()
    nombres = sorted({f['odoo_so_name'] for f in filas if f['odoo_so_name']})
    for chunk in lotes(nombres, 500):
        cur.execute(f"""SELECT name FROM somos_reyes.odoo_new_sale_order_live
                        WHERE invoice_status = 'invoiced' AND name IN ({','.join(['%s'] * len(chunk))})""",
                    tuple(chunk))
        facturadas.update(r[0] for r in cur.fetchall())
    cur.close()
    for f in filas:
        so_name = f['odoo_so_name']
        if so_name in facturadas:
            update_fila(db, f['id'], ST_ALREADY, 'Venta anterior a WM_PUSH_DESDE: la SO ya esta facturada '
                                                 '(replica)')
            stats['anterior_ya_facturada'] += 1
            continue
        try:
            so = buscar_so(odoo, so_name) if so_name else None
            vivas = facturas_existentes(odoo, so_name, so) if so else []
            canceladas = cfdis_cliente_cancelados(odoo, so_name, so) if so and not vivas else []
        except Exception as e:
            log.warning(f"{so_name}: no se pudo revisar ({e}); se deja para la siguiente corrida")
            stats['anterior_error'] += 1
            continue
        if vivas:
            update_fila(db, f['id'], ST_ALREADY, 'Venta anterior a WM_PUSH_DESDE con factura viva',
                        facturas=[resumen_factura(x) for x in vivas])
            stats['anterior_ya_facturada'] += 1
        elif canceladas:
            update_fila(db, f['id'], ST_WM_BACKLOG, 'CFDI del cliente cancelado sin reemplazo: backlog',
                        facturas=[resumen_factura(x) for x in canceladas])
            stats['anterior_backlog'] += 1
        else:
            update_fila(db, f['id'], ST_SIN_FACTURA_ANTES,
                        f"Venta anterior a WM_PUSH_DESDE ({PUSH_DESDE}) sin factura"
                        f"{'' if so else ' y sin SO en Odoo'}: decide Finanzas")
            stats['anterior_sin_factura'] += 1


def procesar(odoo, db, fila, fecha, catalogos, stats):
    rid = fila['id']
    raw = fila['raw']
    so_name = fila['odoo_so_name']
    pedido = fila['mkp_order_id'].split(':', 1)[0]

    so = buscar_so(odoo, so_name) if so_name else None
    if not so:
        update_fila(db, rid, ST_NO_SO, f"SO {so_name} no existe en Odoo")
        return 'no_so'
    if so['state'] == 'cancel':
        update_fila(db, rid, ST_SO_CANCELADA, 'SO cancelada en Odoo (decision pendiente de Finanzas)')
        return 'so_cancelada'
    if not so['team_id'] or so['team_id'][0] != catalogos['team_walmart']:
        update_fila(db, rid, ST_SO_OTRO_EQUIPO, f"equipo {so['team_id']}")
        return 'otro_equipo'
    confirmada_aqui = False
    if so['state'] in ('draft', 'sent'):
        motivo = confirmar_so(odoo, so)
        if motivo:
            update_fila(db, rid, ST_ERROR, motivo, sumar_retry=True)
            return 'error'
        stats['so_confirmadas'] += 1
        confirmada_aqui = True

    lineas = leer_lineas_so(odoo, so)
    comandos = [comando_linea(l, l['product_uom_qty'] - l['qty_invoiced']) for l in lineas]

    # --- E. REVALIDACION FAIL-CLOSED ---
    ref = f"{IDEMPOTENCY_PREFIX}{so['name']}"
    try:
        vivas = facturas_existentes(odoo, so['name'], so)
    except Exception as e:
        update_fila(db, rid, ST_ERROR, f"Revalidacion fallida, no se crea: {e}", sumar_retry=True)
        return 'error'
    propias_borrador = [f for f in vivas if f.get('ref') == ref and f['state'] == 'draft']
    otras = [f for f in vivas if f not in propias_borrador]
    if otras and all(f['state'] == 'draft' for f in otras):
        update_fila(db, rid, ST_BORRADOR_AJENO,
                    'La SO tiene un borrador sin CFDI de otro proceso: cancelarlo',
                    facturas=[resumen_factura(f) for f in otras])
        return 'borrador_ajeno'
    if otras:
        update_fila(db, rid, ST_ALREADY, 'La SO ya tiene factura viva',
                    facturas=[resumen_factura(f) for f in vivas])
        return 'ya_facturada'
    if not comandos and not propias_borrador:
        update_fila(db, rid, ST_ALREADY, 'La SO no tiene lineas pendientes de facturar')
        return 'ya_facturada'
    # CFDI de Walmart cancelado sin reemplazo vigente: backlog, no publico general
    # (Finanzas, 7-dic, punto 11). Fail-closed como la revalidacion.
    if not propias_borrador:
        try:
            canceladas = cfdis_cliente_cancelados(odoo, so['name'], so)
        except Exception as e:
            update_fila(db, rid, ST_ERROR, f"Revision de CFDI cancelados fallida, no se crea: {e}",
                        sumar_retry=True)
            return 'error'
        if canceladas:
            update_fila(db, rid, ST_WM_BACKLOG,
                        'La SO tuvo un CFDI a nombre del cliente que se cancelo y no hay reemplazo vigente: '
                        'backlog de Finanzas (cierre anual); no se factura a publico general',
                        facturas=[resumen_factura(f) for f in canceladas])
            return 'backlog'

    if propias_borrador:
        inv_id = propias_borrador[0]['id']
        stats['retomadas'] += 1
    else:
        # --- F. TOTAL ---
        estimado = total_estimado(comandos)
        if abs(estimado - a_float(fila['total_amount'])) > TOLERANCIA_TOTAL:
            # A la SO le falta un producto que Walmart vendio (SO10167285,
            # SO10302611): se reevalua sola cuando se agrega la linea.
            en_so = {sku_de_producto(l.get('product_id')) for l in lineas}
            faltan = [l for l in raw.get('lineas', []) if not any(mismo_sku(s, l.get('sku')) for s in en_so)]
            if faltan:
                update_fila(db, rid, ST_SO_INCOMPLETA,
                            'A la SO le faltan lineas que Walmart vendio: ' + ', '.join(
                                f"{l.get('sku')} x{l.get('quantity')} ${a_float(l.get('price_amount')):,.2f}"
                                for l in faltan) + f" (Odoo {estimado:,.2f} vs Walmart "
                            f"{a_float(fila['total_amount']):,.2f}). Agregar la linea a la SO")
                return 'so_incompleta'
            update_fila(db, rid, ST_TOTAL_DIFF,
                        f"Odoo estimado {estimado:,.2f} vs Walmart {a_float(fila['total_amount']):,.2f}")
            return 'total_diff'

        vals = {
            'ref': ref,
            'move_type': 'out_invoice',
            'partner_id': PARTNER_ID_PUBLICO_GENERAL,
            'invoice_origin': so['name'],
            'invoice_line_ids': comandos,
            'team_id': catalogos['team_walmart'],
            'l10n_mx_edi_usage': 'S01',
            'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA,
            'l10n_mx_edi_payment_policy': 'PUE',
            'invoice_payment_term_id': 1,
        }
        if fecha:
            vals.update({'invoice_date': fecha, 'date': fecha})
        try:
            inv_id = odoo.execute_kw('account.move', 'create', [vals])
        except OdooWriteUncertain as e:
            encontradas = buscar_por_ref(odoo, ref)
            if not encontradas:
                update_fila(db, rid, ST_ERROR, f"WRITE_UNCERTAIN en create y sin factura: {e}",
                            sumar_retry=True)
                return 'error'
            inv_id = encontradas[0]['id']
            stats['adoptadas_incierto'] += 1
        except xmlrpc.client.Fault as e:
            update_fila(db, rid, ST_ERROR, f"Odoo rechazo el create: {e.faultString[:500]}",
                        sumar_retry=True)
            return 'error'

    try:
        fijar_cxc(odoo, inv_id, catalogos['cuenta_cxc'])
    except OdooWriteUncertain as e:
        log.warning(f"{so['name']}: write incierto de CxC: {e}")

    # Candado de fecha (incidente del 3-nov-2026 en Amazon).
    if fecha:
        leida = odoo.execute_kw('account.move', 'read', [[inv_id]],
                                {'fields': ['invoice_date']})[0]['invoice_date']
        if str(leida) != fecha:
            odoo.execute_kw('account.move', 'unlink', [[inv_id]])
            update_fila(db, rid, ST_ERROR, f"FECHA_INCORRECTA: traia {leida}, debe ser {fecha}. "
                                           f"Se borro el borrador.", sumar_retry=True)
            return 'error'

    try:
        odoo.execute_kw('account.move', 'action_post', [[inv_id]])
    except OdooWriteUncertain as e:
        log.warning(f"{so['name']}: post incierto, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        update_fila(db, rid, ST_ERROR, f"Fallo el post: {e.faultString[:500]}", sumar_retry=True)
        return 'error'

    inv = odoo.execute_kw('account.move', 'read', [[inv_id]],
                          {'fields': ['name', 'state', 'invoice_date']})[0]
    if inv['state'] != 'posted':
        update_fila(db, rid, ST_ERROR, f"La factura {inv_id} quedo en {inv['state']}", sumar_retry=True)
        return 'error'

    fecha_ok = (not fecha) or str(inv['invoice_date']) == fecha
    if fecha and fecha_ok:
        # Odoo arma la hora del CFDI con la de publicacion; con fecha del mes
        # anterior se lleva a 23:59:59 de ese dia para no adelantar las 72 h.
        try:
            odoo.execute_kw('account.move', 'write',
                            [[inv_id], {'l10n_mx_edi_post_time': f"{fecha} 23:59:59"}],
                            {'context': {'tracking_disable': True}})
        except Exception as e:
            log.warning(f"{so['name']}: no se pudo fijar la hora del CFDI: {e}")

    timbre, error_timbre, uuid_wb = 'APAGADO', None, None
    if DO_STAMPING and fecha_ok:
        uuid_wb, error_timbre = timbrar(odoo, inv_id, so['name'])
        timbre = 'OK' if uuid_wb else 'FALLIDO'
    elif DO_STAMPING:
        timbre, error_timbre = 'FALLIDO', f"FECHA_INCORRECTA: debe ser {fecha}; no se timbro"

    inv = odoo.execute_kw('account.move', 'read', [[inv_id]],
                          {'fields': ['name', 'state', 'ref', 'amount_total', 'invoice_date',
                                      'l10n_mx_edi_cfdi_uuid']})[0]
    conc = conciliar_salida(odoo, so, inv_id, catalogos['cuenta_merc_no_enviada'])
    stats[f"205_{conc['estado']}"] += 1
    postear_chatter(odoo, inv_id, [
        'Factura 1 a 1 a publico en general creada por Data via API: Facturacion Walmart.',
        f"customer_order_id {pedido} | purchase_order_id {raw.get('purchase_order_id')} | "
        f"fulfillment {','.join(sorted({l.get('fulfillment_type') or '' for l in raw.get('lineas', [])}))}",
        f"Mercancias facturadas - no enviadas ({ACCOUNT_MERC_NO_ENVIADA}): {conc['estado']} {conc['detalle']}",
    ] + (['SO en borrador confirmada para facturar (Walmart ya vendio).']
         if confirmada_aqui else []))

    dif = round(a_float(inv['amount_total']) - a_float(fila['total_amount']), 2)
    update_fila(db, rid, ST_WB_INVOICED,
                f"TIMBRADO_FALLIDO: {error_timbre[:400]}" if timbre == 'FALLIDO' else None,
                cfdi_uuid=uuid_wb, facturas=[resumen_factura(dict(inv, id=inv_id))],
                extra_json={'timbre': timbre, 'fecha': inv['invoice_date'],
                            'total_odoo': a_float(inv['amount_total']),
                            'total_walmart': a_float(fila['total_amount']), 'diferencia': dif,
                            'conciliacion_205': conc['estado']})
    if timbre == 'FALLIDO':
        stats['timbrado_fallido'] += 1
    log.info(f"{so['name']}: {inv['name']} [{timbre}] Odoo {a_float(inv['amount_total']):,.2f} "
             f"Walmart {a_float(fila['total_amount']):,.2f} dif {dif:+.2f}")
    return 'creada'


def main():
    banner(f"04 - FACTURACION WB A PUBLICO GENERAL (PUSH) | gracia {GRACE_DAYS} d | "
           f"cierre de mes: {'SI' if en_cierre_de_mes() else 'no'} | timbrado: "
           f"{'SI' if DO_STAMPING else 'APAGADO'}")
    validar_entorno()
    db = get_db_connection()

    # --- A. Fenix al dia (ETL de la API, 00b) ---
    cur = db.cursor()
    horas = frescura_etl_fenix(cur)
    cur.close()
    if horas is None or horas > FENIX_MAX_HORAS:
        msg = (f"Walmart 04: NO se emitio ninguna factura. La ultima corrida buena del ETL de la API de "
               f"Fenix fue hace {horas} h (maximo {FENIX_MAX_HORAS} h): no sabemos si el cliente pidio "
               f"factura a Walmart.")
        log.error(msg)
        notify_slack(msg)
        db.close()
        return

    reset_stuck_processing(db)
    filas = fetch_pendientes(db)
    stats = Counter()
    turno, anteriores = [], []
    for f in filas:
        le_toca, fecha, motivo = fecha_y_turno(f)
        stats[f"turno_{motivo}"] += 1
        if le_toca:
            turno.append((f, fecha))
        elif motivo == 'ANTES_DE_WM_PUSH_DESDE':
            anteriores.append(f)
    log.info(f"Pendientes: {len(filas)} | les toca hoy: {len(turno)} | anteriores a WM_PUSH_DESDE: "
             f"{len(anteriores)} | tope: {MAX_FACTURAS or 'sin tope'}")
    if anteriores:
        revisar_anteriores(OdooModelProxy(), db, anteriores, stats)
    if not turno:
        for k, v in sorted(stats.items()):
            log.info(f"  {k:<32} {v:>6}")
        return

    # --- B. Ultima mirada a Fenix (fail-closed: si falla, la excepcion aborta) ---
    # Pedido partido: la clave es <pedido>:PO<orden de compra>; Fenix habla del pedido.
    def pedido_de(f):
        return f['mkp_order_id'].split(':', 1)[0]
    con_fenix = ordenes_con_fenix(db, sorted({pedido_de(f) for f, _ in turno}))
    for f, _ in turno:
        if pedido_de(f) in con_fenix:
            update_fila(db, f['id'], ST_RECLASIFICAR,
                        'Fenix tiene fila para la orden: el cliente pidio factura a Walmart.')
            stats['reclasificadas'] += 1
    turno = [(f, fecha) for f, fecha in turno if pedido_de(f) not in con_fenix]

    # --- B2. CFDI de Walmart sin ligar que podria ser de la orden ---
    posibles = cfdi_sin_ligar_posible(db, [f for f, _ in turno])
    for f, _ in turno:
        if f['id'] in posibles:
            update_fila(db, f['id'], ST_RECLASIFICAR,
                        f"Hay un CFDI de Walmart sin ligar ({posibles[f['id']]}) con el precio de esta orden: "
                        f"puede ser suyo. Se reevalua cuando se ligue.")
            stats['cfdi_sin_ligar_posible'] += 1
    turno = [(f, fecha) for f, fecha in turno if f['id'] not in posibles]

    odoo = OdooModelProxy()
    catalogos = cargar_catalogos(odoo)
    creadas = 0
    for f, fecha in turno:
        if MAX_FACTURAS and creadas >= MAX_FACTURAS:
            log.info(f"Tope de {MAX_FACTURAS} facturas alcanzado.")
            break
        if fecha and ahora_cdmx() >= limite_72h():
            log.error('Se alcanzo el limite de 72 h del cierre de mes: se detiene la corrida.')
            break
        if not claim(db, f['id'], ST_PENDING_WB):
            continue
        try:
            resultado = procesar(odoo, db, f, fecha, catalogos, stats)
        except Exception as e:
            log.exception(f"{f['mkp_order_id']}: error inesperado")
            update_fila(db, f['id'], ST_ERROR, f"Inesperado: {str(e)[:500]}", sumar_retry=True)
            resultado = 'error'
        stats[resultado] += 1
        if resultado == 'creada':
            creadas += 1
    db.close()

    for k, v in sorted(stats.items()):
        log.info(f"  {k:<32} {v:>6}")
    if (stats['error'] or stats['timbrado_fallido'] or stats['turno_MES_ANTERIOR_FUERA_DE_CIERRE']
            or stats['so_incompleta']):
        notify_slack(f"Walmart 04 (push): creadas={stats['creada']} errores={stats['error']} "
                     f"timbrado_fallido={stats['timbrado_fallido']} so_incompleta={stats['so_incompleta']} "
                     f"mes_anterior_fuera_de_cierre={stats['turno_MES_ANTERIOR_FUERA_DE_CIERRE']}")


if __name__ == '__main__':
    configurar_log()
    main()
