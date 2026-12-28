"""
04_wm_billing_push.py
---------------------
Emite (y en produccion timbra) la factura de las ventas de Walmart que el
cliente NO facturo con Walmart: una factura por SO, a publico en general
(XAXX010101000), CxC 105.01.007, sin restriccion de OUT.

Toma las filas PENDING_WB_INVOICE y las ERROR con menos de 3 intentos (un fallo
pasajero del dia 1 se reintenta el dia 2, dentro de las 72 h). Un reintento pasa
por los mismos candados y, antes de crear, busca en Odoo la factura del intento
anterior: el borrador se retoma y la publicada se da por hecha. Candados, en orden:

  A. FENIX AL DIA (fail-closed). Si la ultima corrida completa del ETL de la
     API de Fenix (00b, marca ETL:ULTIMA_CORRIDA) tiene mas de
     WM_FENIX_MAX_HORAS, no se emite NADA: no sabriamos si el cliente pidio
     factura a Walmart y saldria un doble CFDI. Ya no depende del crawler.
  B. ULTIMA MIRADA A FENIX. Justo antes de emitir se buscan, por las ordenes
     del lote, peticiones de factura de la API (filas PRECFDI / BLOQUEADO) y
     filas del crawler. Si aparece alguna, la orden pasa a RECLASIFICAR y no se
     emite. Unica excepcion (Finanzas, 7 y 9-dic): con el mes de la venta ya
     cerrado no estorba una peticion CON_ERROR, ni una NUEVO publicada hace mas
     de WM_FENIX_NUEVO_HORAS (sin atender; una mas reciente esta viva: Fenix
     timbra en tandas). Una RECIBIDO, BLOQUEADO o de otro estado siempre
     detiene la orden. En un pedido partido (<pedido>:PO<orden de compra>) solo
     cuentan las peticiones de las lineas de esa orden de compra. Si la consulta
     falla, se aborta.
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

TIMBRADO FALLIDO: la factura queda publicada y la fila en WB_INVOICED con
TIMBRADO_FALLIDO. Antes de emitir, cada corrida vuelve a timbrar esas facturas,
hasta 3 intentos y dentro de las 72 h del SAT, con los mismos candados que una
emision: Fenix (B, B2 y pieza nueva en un RESTO) y otra factura viva en la SO. Si
alguno se cumple, o no se puede consultar, no se timbra. Nunca crea facturas, y
si la factura ya tiene UUID solo lo anota. Una factura propia publicada que
quedo sin registrar (corrida cortada) se reconoce por su ref y se timbra en la
misma corrida.

Idempotencia: ref = AUTOINV:<SO>. Un create con respuesta perdida se busca por
esa ref y se adopta; nunca se reintenta.

  E2. BACKLOG: si la SO tuvo un CFDI a nombre del cliente (de Walmart) que se
     cancelo y no tiene factura viva -> WM_BACKLOG_CFDI_CANCELADO, no se factura
     a publico general (Finanzas, 7-dic, punto 11).

VENTA ANTERIOR A WM_PUSH_DESDE (noviembre y pedidos puntuales de WM_SOLO_PEDIDOS):
se factura con fecha del dia, sin gracia, con todos los candados (Finanzas,
9-dic, punto 2). Antes del 9-dic se dejaba en WM_SIN_FACTURA_ANTES_ARRANQUE.

FACTURA PARCIAL (fila <clave>:RESTO de 01; Finanzas, 9-dic, punto 8): las
piezas que nadie pidio a Walmart. Solo se emite cuando todos los CFDI de
Walmart de la orden en esa SO estan WM_LINKED (si no, espera). En la
revalidacion las facturas de Walmart de la SO no cuentan como "otra factura", y
Odoo factura lo que la SO tiene pendiente (las piezas de Walmart ya estan
facturadas), que tiene que cuadrar con el total del resto. En el candado B, si
la API de Fenix tiene mas peticiones de la orden que cuando 01 armo la fila, el
cliente pidio otra pieza: RECLASIFICAR.

Variables: WM_ENTORNO, WM_MAX_FACTURAS, WM_GRACE_DAYS, WM_FENIX_MAX_HORAS,
WM_FENIX_NUEVO_HORAS, WM_DIAS_CIERRE_MES, WM_PUSH_DESDE (primer dia de venta con fecha normal).
"""

import os
import sys
import json
import xmlrpc.client
from collections import Counter, defaultdict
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
                        cfdis_cliente_cancelados, ST_WM_BACKLOG, ST_WM_LINKED,
                        peticiones_por_orden, normalizar_uuid, SUFIJO_RESTO,
                        MAX_REINTENTOS, PRE_CON_ERROR, PRE_NUEVO, UTC_local)

GRACE_DAYS = int(os.getenv('WM_GRACE_DAYS', '7'))
# Arranque del 7-dic-2026: noviembre lo timbro el proceso manual (hotfix, con
# fecha de noviembre). Una venta anterior a esta fecha que siga sin factura se
# emite con fecha del dia (Finanzas, 9-dic, punto 2). Vacio = sin corte.
PUSH_DESDE = os.getenv('WM_PUSH_DESDE', '').strip()
FENIX_MAX_HORAS = float(os.getenv('WM_FENIX_MAX_HORAS', '48'))
NUEVO_HORAS = float(os.getenv('WM_FENIX_NUEVO_HORAS', '24'))
B2_DIAS = int(os.getenv('WM_B2_DIAS', '7'))   # 0 = candado B2 apagado


def fetch_pendientes(db):
    cur = db.cursor(dictionary=True)
    # Las filas de CFDI de Walmart en ERROR (con cfdi_uuid) son de 03.
    cur.execute(f"""
        SELECT id, mkp_order_id, odoo_so_name, total_amount, raw_json, status, retry_count_loader
        FROM {TBL_BILLING}
        WHERE marketplace = %s AND COALESCE(retry_count_loader, 0) < %s
          AND (status = %s
               OR (status = %s AND cfdi_uuid IS NULL
                   AND JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.tipo')) = 'WB'))
        ORDER BY id ASC
    """, (MARKETPLACE, MAX_REINTENTOS, ST_PENDING_WB, ST_ERROR))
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
        return True, None, 'ANTES_DE_ARRANQUE_FECHA_DEL_DIA'
    mes_anterior = venta < inicio_de_mes()
    if mes_anterior and en_cierre_de_mes():
        fecha = (inicio_de_mes() - timedelta(days=1)).strftime('%Y-%m-%d')
        if ahora_cdmx() >= limite_72h():
            return False, fecha, 'FUERA_72H'
        return True, fecha, 'CIERRE_MES'
    if venta + timedelta(days=GRACE_DAYS) > HOY_CORRIDA:
        return False, None, 'GRACIA'
    return True, None, ('MES_ANTERIOR_FUERA_DE_CIERRE' if mes_anterior else 'NORMAL')


def peticion_detiene(estado, publicada, mes_cerrado):
    """True si una peticion de factura a Walmart impide facturar la orden a
    publico general (candado B). Ante la duda, detiene."""
    if not mes_cerrado:
        return True
    if estado == PRE_CON_ERROR:
        return False
    if estado == PRE_NUEVO and publicada:
        try:
            return a_datetime(publicada) > ahora_cdmx() - timedelta(hours=NUEVO_HORAS)
        except ValueError:
            return True
    return True


def ordenes_con_fenix(db, filas):
    """Ultima mirada a Fenix: {id de fila: estado} de las filas con una peticion de
    factura que detiene la emision, en la API (00b) o en el crawler. Lanza si
    falla (fail-closed)."""
    por_pedido = defaultdict(list)
    for f in filas:
        por_pedido[f['mkp_order_id'].split(':', 1)[0]].append(f)
    pedidos, detienen = sorted(por_pedido), {}
    cur = db.cursor()
    # Pedidos partidos: a que orden de compra pertenece cada linea.
    partidos = [p for p in pedidos if any(':PO' in f['mkp_order_id'] for f in por_pedido[p])]
    po_de_linea = {}
    for chunk in lotes(partidos, 500):
        cur.execute(f"""SELECT so_prime_line_sub_line_no, purchase_order_id
                        FROM somos_reyes.wm_financial_transactions_master
                        WHERE type = 'Order' AND customer_order_id IN ({','.join(['%s'] * len(chunk))})""",
                    tuple(chunk))
        po_de_linea.update(cur.fetchall())

    def revisar(pedido, iderp, estado, publicada=None, del_crawler=False):
        for f in por_pedido.get(pedido, []):
            _, partido, po = f['mkp_order_id'].partition(':PO')
            # Una linea que no se conoce detiene todas las ordenes de compra.
            if partido and po_de_linea.get(iderp) and po_de_linea[iderp] != po.split(':', 1)[0]:
                continue
            cerrado = a_datetime(f['raw']['order_date']) < inicio_de_mes()
            if del_crawler:   # ERROR y NUEVO del crawler son la misma peticion que ya se vio en la API
                if not (cerrado and estado in ('ERROR', 'NUEVO')):
                    detienen[f['id']] = f"crawler {estado}"
            elif peticion_detiene(estado, publicada, cerrado):
                detienen[f['id']] = estado

    cur.execute(f"""SELECT JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.orderno')),
                           JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.iderp')), status,
                           JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.fechapublicacion')) FROM {TBL_BILLING}
                    WHERE marketplace = %s AND (mkp_order_id LIKE 'PRECFDI:%%' OR mkp_order_id LIKE 'BLOQUEADO:%%')""",
                (MKP_FENIX,))
    for pedido, iderp, estado, publicada in cur.fetchall():
        revisar(pedido, iderp, estado,
                None if publicada in (None, '', 'null') else str(publicada).replace('T', ' '))
    for chunk in lotes(pedidos, 500):
        cur.execute(f"""SELECT DISTINCT pedido, iderp, estado_cfdi FROM somos_reyes.wm_fenix_invoices_report
                        WHERE tipo_documento = 'I' AND pedido IN ({','.join(['%s'] * len(chunk))})""",
                    tuple(chunk))
        for pedido, iderp, estado in cur.fetchall():
            revisar(pedido, iderp, estado, del_crawler=True)
    cur.close()
    return detienen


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


def restos_con_peticion_nueva(db, restos):
    """{id} de las filas RESTO cuyo cliente pidio a Walmart otra pieza despues de
    que 01 armo la fila."""
    if not restos:
        return set()
    cur = db.cursor()
    n_pet = peticiones_por_orden(cur)
    cur.close()
    return {f['id'] for f in restos
            if n_pet.get(f['mkp_order_id'].split(':', 1)[0], 0) > int(f['raw'].get('n_peticiones') or 0)}


def sin_las_de_walmart(facturas, raw, ref):
    """En una fila RESTO, las facturas de los CFDI de Walmart de la orden no
    estorban; en las demas filas la lista no cambia."""
    if not raw.get('parcial'):
        return facturas
    uuids_wm = {normalizar_uuid(u) for u in raw.get('uuids_walmart') or []}
    return [f for f in facturas if normalizar_uuid(f.get('l10n_mx_edi_cfdi_uuid')) not in uuids_wm
            and not (f.get('ref') or '').startswith(f"{ref}:")]


def limite_timbrado(inv):
    """Ultimo momento (CDMX) en que el SAT acepta timbrar la factura: 72 h desde la
    hora de su CFDI, con 20 min de margen. Odoo guarda la hora en UTC; sin ella
    se cuenta desde el inicio del dia de la factura."""
    base = a_datetime(f"{inv['invoice_date']} 00:00:00")
    if inv.get('l10n_mx_edi_post_time'):
        base = min(a_datetime(f"{inv['invoice_date']} 23:59:59"),
                   a_datetime(inv['l10n_mx_edi_post_time']) + timedelta(hours=UTC_local))
    return base + timedelta(hours=72) - timedelta(minutes=20)


def timbrar_publicada(odoo, inv_id, so_name, fecha=None):
    """(uuid, error) de una factura ya publicada. Si ya tiene UUID no la timbra."""
    inv = odoo.execute_kw('account.move', 'read', [[inv_id]],
                          {'fields': ['state', 'invoice_date', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_post_time']})[0]
    if inv['l10n_mx_edi_cfdi_uuid']:
        return inv['l10n_mx_edi_cfdi_uuid'], None
    if inv['state'] != 'posted':
        return None, f"la factura esta en {inv['state']}"
    if fecha and str(inv['invoice_date']) > fecha:
        return None, f"FECHA_INCORRECTA: trae {inv['invoice_date']}, debe ser {fecha}; no se timbro"
    if ahora_cdmx() >= limite_timbrado(inv):
        return None, f"FUERA_72H: el SAT ya no acepta la fecha {inv['invoice_date']}"
    hora = inv.get('l10n_mx_edi_post_time')
    if hora and f"{a_datetime(hora) + timedelta(hours=UTC_local):%Y-%m-%d}" > str(inv['invoice_date']):
        # La corrida se corto antes de llevar la hora del CFDI al dia de la factura.
        odoo.execute_kw('account.move', 'write',
                        [[inv_id], {'l10n_mx_edi_post_time': f"{inv['invoice_date']} 23:59:59"}],
                        {'context': {'tracking_disable': True}})
    return timbrar(odoo, inv_id, so_name)


def motivo_no_timbrar(odoo, fila, inv_id):
    """Revalidacion fail-closed antes de timbrar una factura que ya estaba
    publicada: None si se puede; si no, el motivo."""
    try:
        so = buscar_so(odoo, fila['odoo_so_name'])
        if not so or so['state'] == 'cancel':
            return 'la SO no existe o esta cancelada'
        vivas = facturas_existentes(odoo, so['name'], so, con_devoluciones=True)
    except Exception as e:
        return f"no se pudo revalidar en Odoo ({str(e)[:150]})"
    propia = [f for f in vivas if f['id'] == inv_id]
    if not propia or propia[0].get('payment_state') == 'reversed':
        return 'la factura ya no esta viva o tiene nota de credito'
    otras = sin_las_de_walmart([f for f in vivas if f['id'] != inv_id], fila['raw'],
                               f"{IDEMPOTENCY_PREFIX}{so['name']}")
    if otras:
        return (f"la SO tiene otra factura viva ({', '.join(str(f['name']) for f in otras)}): "
                f"revisar cual se cancela")
    return None


def reintentar_timbrado(odoo, db, stats):
    """Vuelve a timbrar las facturas de 04 que se publicaron sin CFDI. Nunca crea
    facturas. Una con fecha incorrecta no se timbra: la revisa una persona."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT id, mkp_order_id, odoo_so_name, raw_json FROM {TBL_BILLING}
                    WHERE marketplace = %s AND status = %s AND COALESCE(retry_count_loader, 0) < %s
                      AND error_log LIKE 'TIMBRADO_FALLIDO%%' AND error_log NOT LIKE '%%FECHA_INCORRECTA%%'
                    ORDER BY id ASC""", (MARKETPLACE, ST_WB_INVOICED, MAX_REINTENTOS))
    filas = cur.fetchall()
    cur.close()
    if not filas:
        return
    for f in filas:
        f['raw'] = json.loads(f['raw_json']) if isinstance(f['raw_json'], str) else (f['raw_json'] or {})
    # Candados B y B2, los mismos que antes de emitir.
    restos = [f for f in filas if f['mkp_order_id'].endswith(SUFIJO_RESTO)]
    normales = [f for f in filas if not f['mkp_order_id'].endswith(SUFIJO_RESTO)]
    detenidas = {i: f"el cliente pidio factura a Walmart ({estado})"
                 for i, estado in ordenes_con_fenix(db, normales).items()}
    detenidas.update({i: 'el cliente pidio a Walmart otra pieza' for i in restos_con_peticion_nueva(db, restos)})
    detenidas.update({i: f"hay un CFDI de Walmart sin ligar que podria ser suyo ({uuid})"
                      for i, uuid in cfdi_sin_ligar_posible(db, filas).items()})
    for f in filas:
        so_name, facturas = f['odoo_so_name'], f['raw'].get('facturas_odoo') or []
        if len(facturas) != 1:
            stats['timbrado_sin_factura'] += 1
            continue
        inv_id = facturas[0]['id']
        campos = {'fields': ['id', 'name', 'state', 'ref', 'amount_total', 'l10n_mx_edi_cfdi_uuid',
                             'invoice_date', 'l10n_mx_edi_post_time']}
        inv = odoo.execute_kw('account.move', 'read', [[inv_id]], campos)[0]
        uuid, error = inv['l10n_mx_edi_cfdi_uuid'] or None, None
        if not uuid:
            motivo = None
            if ahora_cdmx() < limite_timbrado(inv):
                motivo = detenidas.get(f['id']) or motivo_no_timbrar(odoo, f, inv_id)
            if motivo:   # no gasta intento: se revisa en cada corrida hasta el limite del SAT
                update_fila(db, f['id'], ST_WB_INVOICED, f"TIMBRADO_FALLIDO: detenido, {motivo}"[:900])
                stats['timbrado_detenido'] += 1
                log.warning(f"{so_name}: {inv['name']} no se timbra: {motivo}")
                continue
            uuid, error = timbrar_publicada(odoo, inv_id, so_name)
        update_fila(db, f['id'], ST_WB_INVOICED, None if uuid else f"TIMBRADO_FALLIDO: {error[:400]}",
                    cfdi_uuid=uuid, sumar_retry=not uuid,
                    facturas=[resumen_factura(dict(inv, l10n_mx_edi_cfdi_uuid=uuid))],
                    extra_json=dict(f['raw'].get('resultado') or {}, timbre='OK' if uuid else 'FALLIDO'))
        stats['timbrado_recuperado' if uuid else 'timbrado_fuera_de_72h' if error.startswith('FUERA_72H')
              else 'timbrado_fallido'] += 1
        log.info(f"{so_name}: {inv['name']} timbrado en reintento: {uuid or error}")


def resto_listo(db, fila):
    """Fila RESTO: True si todos los CFDI de Walmart de la orden (los que 01
    anoto en uuids_walmart) ya estan replicados en Odoo (WM_LINKED). Mientras
    no, Odoo aun no los tiene facturados y la factura del resto saldria por
    piezas de mas."""
    pedido = fila['mkp_order_id'].split(':', 1)[0]
    claves = [f"{pedido}:{normalizar_uuid(u)}" for u in fila['raw'].get('uuids_walmart') or []]
    if not claves:
        return False
    cur = db.cursor()
    cur.execute(f"""SELECT status FROM {TBL_BILLING} WHERE marketplace = %s
                    AND mkp_order_id IN ({','.join(['%s'] * len(claves))})""",
                tuple([MARKETPLACE] + claves))
    estados = [r[0] for r in cur.fetchall()]
    cur.close()
    return len(estados) == len(claves) and all(s == ST_WM_LINKED for s in estados)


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
        vivas = facturas_existentes(odoo, so['name'], so, con_devoluciones=True)
    except Exception as e:
        update_fila(db, rid, ST_ERROR, f"Revalidacion fallida, no se crea: {e}", sumar_retry=True)
        return 'error'
    propias_borrador = [f for f in vivas if f.get('ref') == ref and f['state'] == 'draft']
    otras = [f for f in vivas if f not in propias_borrador]
    otras = sin_las_de_walmart(otras, raw, ref)
    # Factura propia que ya se publico y no quedo registrada: fallo o corrida
    # cortada entre publicar y timbrar. No se crea otra; si le falta el CFDI se
    # timbra ahora (los candados ya se revisaron para esta fila).
    if len(otras) == 1 and otras[0].get('ref') == ref and otras[0]['state'] == 'posted' \
            and otras[0].get('payment_state') != 'reversed' \
            and (otras[0].get('partner_id') or [0])[0] == PARTNER_ID_PUBLICO_GENERAL:
        uuid_wb, error = normalizar_uuid(otras[0].get('l10n_mx_edi_cfdi_uuid')), None
        if DO_STAMPING and not uuid_wb:
            uuid_wb, error = timbrar_publicada(odoo, otras[0]['id'], so['name'], fecha)
        conc = conciliar_salida(odoo, so, otras[0]['id'], catalogos['cuenta_merc_no_enviada'])
        update_fila(db, rid, ST_WB_INVOICED, f"TIMBRADO_FALLIDO: {error[:400]}" if error else None,
                    cfdi_uuid=uuid_wb, facturas=[resumen_factura(dict(otras[0], l10n_mx_edi_cfdi_uuid=uuid_wb))],
                    extra_json={'timbre': 'FALLIDO' if error else 'OK' if uuid_wb else 'APAGADO', 'adoptada': True,
                                'total_odoo': a_float(otras[0]['amount_total']),
                                'total_walmart': a_float(fila['total_amount']),
                                'conciliacion_205': conc['estado']})
        if error:
            stats['timbrado_fallido'] += 1
        return 'adoptada'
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
        # El borrador puede traer la fecha de otro dia (cierre de mes): se le pone
        # la que toca hoy. Sin fecha, Odoo pone la del dia al publicar.
        leida = odoo.execute_kw('account.move', 'read', [[inv_id]],
                                {'fields': ['invoice_date']})[0]['invoice_date']
        toca = fecha or (f"{HOY_CORRIDA:%Y-%m-%d}" if leida else None)
        if toca and str(leida) != toca:
            odoo.execute_kw('account.move', 'write', [[inv_id], {'invoice_date': toca, 'date': toca}])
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
    stats = Counter()
    if DO_STAMPING:
        try:
            reintentar_timbrado(OdooModelProxy(), db, stats)
        except Exception as e:   # no detiene la emision del dia
            log.exception('Fallo el reintento de timbrado')
            notify_slack(f"Walmart 04: fallo el reintento de timbrado ({str(e)[:200]}).")
        sin_timbrar = {k: n for k, n in stats.items() if k.startswith('timbrado_') and k != 'timbrado_recuperado'}
        if sin_timbrar:
            notify_slack('Walmart 04: facturas publicadas sin timbrar que siguen pendientes: '
                         + ', '.join(f"{k}={n}" for k, n in sorted(sin_timbrar.items())))
        stats['timbrado_fallido'] = 0   # abajo cuenta solo las de esta corrida
    filas = fetch_pendientes(db)
    turno = []
    for f in filas:
        le_toca, fecha, motivo = fecha_y_turno(f)
        stats[f"turno_{motivo}"] += 1
        if le_toca:
            turno.append((f, fecha))
    log.info(f"Pendientes: {len(filas)} | les toca hoy: {len(turno)} | tope: {MAX_FACTURAS or 'sin tope'}")
    if not turno:
        for k, v in sorted(stats.items()):
            log.info(f"  {k:<32} {v:>6}")
        return

    # --- B. Ultima mirada a Fenix (fail-closed: si falla, la excepcion aborta) ---
    def es_resto(f):
        return f['mkp_order_id'].endswith(SUFIJO_RESTO)
    normales = [(f, fecha) for f, fecha in turno if not es_resto(f)]
    restos = [(f, fecha) for f, fecha in turno if es_resto(f)]
    con_fenix = ordenes_con_fenix(db, [f for f, _ in normales]) if normales else {}
    for f, _ in normales:
        if f['id'] in con_fenix:
            update_fila(db, f['id'], ST_RECLASIFICAR,
                        f"Fenix tiene fila para la orden ({con_fenix[f['id']]}): el cliente pidio "
                        f"factura a Walmart.")
            stats['reclasificadas'] += 1
    turno = [(f, fecha) for f, fecha in normales if f['id'] not in con_fenix]
    # Fila RESTO: la orden ya tiene peticiones (las de sus CFDI de Walmart); solo
    # estorba una peticion nueva. Y espera a que sus CFDI de Walmart esten en Odoo.
    if restos:
        con_nueva = restos_con_peticion_nueva(db, [f for f, _ in restos])
        for f, fecha in restos:
            if f['id'] in con_nueva:
                update_fila(db, f['id'], ST_RECLASIFICAR,
                            'El cliente pidio a Walmart factura de otra pieza de la orden: se reevalua.')
                stats['reclasificadas'] += 1
            elif not resto_listo(db, f):
                stats['resto_espera_cfdi_walmart'] += 1
            else:
                turno.append((f, fecha))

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
        if not claim(db, f['id'], f['status']):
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
