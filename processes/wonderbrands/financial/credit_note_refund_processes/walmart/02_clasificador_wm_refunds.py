"""
02_clasificador_wm_refunds.py
-----------------------------
CLASIFICADOR DE DEVOLUCIONES DE WALMART. Solo MySQL; no toca Odoo.

Asigna a cada fila su SO de Odoo 18 y su tipo. La factura NO se busca aqui:
mkp_billing_* no tiene las ventas anteriores al flujo propio. La busca 03
directo en Odoo.

ENTRADA
  finance.mkp_refunds_*                   filas reevaluables
  somos_reyes.odoo_new_sale_order_live    SO por channel_order_reference
  odoo18.live_psql_stock_picking          retornos que entraron desde el cliente
SALIDA
  refund_type, refund_scope, has_out_validated, has_physical_return,
  classification_reason, odoo_so_name y status: CLASSIFIED, NO_SO u ON_HOLD.

TIPO (playbook de Finanzas)
  A  la SO no tiene fecha efectiva: nada salio hacia el cliente. El estado de
     la SO no cuenta (Jero, 10-dic-2026). Un pedido preparado que regreso del
     anden al estante, con la salida cancelada, es A
  B  con fecha efectiva. Walmart devuelve siempre piezas enteras
  C  bonificacion: el cliente se queda el producto. Walmart no lo informa de
     forma confiable (keepIt viene siempre en falso y customer_keeps_product
     marca devoluciones que si regresaron), asi que solo se asigna con la lista
     WM_NC_TIPO_C = devoluciones separadas por coma. Una C ya asignada se
     conserva aunque la siguiente corrida no traiga la lista.
  Canceladas: la salida define A o B (Jero, 9-dic-2026).
  La replica puede ir atrasada: 03 confirma el tipo en Odoo antes de emitir.

Una fila que 03 dejo en NO_INVOICE u ON_HOLD vuelve a CLASSIFIED y se evalua
de nuevo en la misma corrida.
"""

import os
import sys
import logging

from _wm_nc_common import (TBL_REFUNDS, EVENTO_CANCELADA, DRY_RUN, REEVALUABLES, SO_DE_PEDIDO, leer, leer_en_lotes,
                           resumen_por_clave)
from _wm_common import MARKETPLACE, TEAM_WALMART, configurar_log, banner, get_db_connection, a_float

configurar_log()
log = logging.getLogger(__name__)

TIPO_C = {d.strip() for d in os.getenv('WM_NC_TIPO_C', '').split(',') if d.strip()}
# odoo_new_sale_order_live numera las SO de Odoo 18 con este desfase.
OFFSET_ODOO18 = 180000000


def cargar_so(db, ordenes):
    """{pedido: [SO de Odoo 18 del equipo Walmart]}."""
    so = {}
    for s in leer_en_lotes(db, """
            SELECT id, name, state, team_name, effective_date, channel_order_reference AS orden,
                   channel_order_id AS compra
            FROM somos_reyes.odoo_new_sale_order_live
            WHERE channel_order_reference IN ({marcas})""", ordenes):
        if int(s['id']) > OFFSET_ODOO18 and s['team_name'] == TEAM_WALMART:
            s['id_odoo'] = int(s['id']) - OFFSET_ODOO18
            so.setdefault(s['orden'], []).append(s)
    return so


def cargar_retornos(db, ids):
    """Ids de las SO con producto que regreso desde el cliente. Un movimiento
    interno del anden al estante no es un retorno."""
    return {p['sale_id'] for p in leer_en_lotes(db, """
            SELECT DISTINCT p.sale_id
            FROM odoo18.live_psql_stock_picking p
            JOIN odoo18.live_psql_stock_location l ON l.id = p.location_id
            WHERE p.state = 'done' AND l.usage = 'customer' AND p.sale_id IN ({marcas})""", ids)}


def elegir_so(candidatas, compra):
    """La SO de la orden de compra si el pedido se partio; si no, la unica
    vigente. Devuelve (so, motivo)."""
    exactas = [s for s in candidatas if compra and s['compra'] == compra]
    vivas = [s for s in (exactas or candidatas) if s['state'] != 'cancel'] or exactas or candidatas
    if len(vivas) > 1:
        return None, f"SO_DUPLICADA: {', '.join(sorted(s['name'] for s in vivas))}"
    return vivas[0], None


def clasificar(r, so_de, retornos):
    # La C no se deduce de ningun dato: se conserva aunque la fila quede retenida.
    es_c = r['devolucion'] in TIPO_C or r.get('refund_type') == 'C'
    c = {'status': 'CLASSIFIED', 'tipo': 'C' if es_c else None, 'alcance': None, 'salida': None, 'retorno': None,
         'motivo': '', 'so': None}
    candidatas = so_de.get(r['mkp_order_id'])
    if not candidatas:
        c.update(status='NO_SO', motivo='SIN_SO: el pedido no tiene SO de Walmart en Odoo 18')
        return c
    fijada = [s for s in candidatas if s['name'] == SO_DE_PEDIDO.get(r['mkp_order_id'])]
    so, problema = elegir_so(fijada or candidatas, r['compra'])
    if problema:
        c.update(status='ON_HOLD', motivo=problema)
        return c
    salida, retorno = bool(so['effective_date']), so['id_odoo'] in retornos
    c.update(so=so['name'], salida=salida, retorno=retorno, alcance='PARTIAL')
    if es_c:
        c.update(motivo='bonificacion, por lista WM_NC_TIPO_C')
    elif not salida:
        c.update(tipo='A', alcance='TOTAL', motivo=f"SO {so['state']} sin salida de almacen")
        if retorno:
            c.update(status='ON_HOLD', motivo='RETORNO_SIN_SALIDA: revisar los movimientos de la SO')
    else:
        c.update(tipo='B', alcance='TOTAL',
                 motivo=f"con salida, {'con' if retorno else 'sin'} retorno registrado")
    if r['source_event'] == EVENTO_CANCELADA:
        c['motivo'] = 'cancelada por Walmart; ' + c['motivo'] if c['status'] == 'CLASSIFIED' else c['motivo']
    return c


def run():
    db = get_db_connection()
    filas = leer(db, f"""
        SELECT id, mkp_order_id, ml_claim_id AS devolucion, source_event, refund_amount, refund_type, status, error_log,
               JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.orden_compra')) AS compra
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status IN {REEVALUABLES}""", (MARKETPLACE,))
    log.info(f"{len(filas)} devolucion(es) por clasificar{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not filas:
        return
    so_de = cargar_so(db, {r['mkp_order_id'] for r in filas})
    retornos = cargar_retornos(db, {s['id_odoo'] for lista in so_de.values() for s in lista})

    acumulado, cur = {}, db.cursor()
    for r in filas:
        c = clasificar(r, so_de, retornos)
        clave = (c['status'], c['tipo'] or '-', c['motivo'].split(':')[0] if c['status'] != 'CLASSIFIED' else '')
        acc = acumulado.setdefault(clave, [0, 0.0])
        acc[0] += 1
        acc[1] += a_float(r['refund_amount'])
        if not DRY_RUN:
            cur.execute(f"""
                UPDATE {TBL_REFUNDS}
                SET refund_type = %s, refund_scope = %s, has_out_validated = %s, has_physical_return = %s,
                    classification_reason = %s, odoo_so_name = %s, status = %s, error_log = %s
                WHERE id = %s AND status IN {REEVALUABLES}
            """, (c['tipo'], c['alcance'], c['salida'], c['retorno'], c['motivo'][:255], c['so'], c['status'],
                  None if c['status'] == 'CLASSIFIED' else c['motivo'], r['id']))
    db.commit()
    cur.close()
    db.close()
    resumen_por_clave(log, 'ESTADO / TIPO / CAUSA', acumulado)


if __name__ == '__main__':
    banner('CLASIFICADOR DE DEVOLUCIONES -- WALMART')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el clasificador de devoluciones: {e}')
        sys.exit(1)
