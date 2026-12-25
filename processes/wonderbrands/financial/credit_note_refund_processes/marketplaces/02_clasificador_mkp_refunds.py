"""
02_clasificador_mkp_refunds.py
------------------------------
CLASIFICADOR DE DEVOLUCIONES DE TIKTOK Y COPPEL. Solo MySQL; no toca Odoo.

Asigna a cada fila su SO de Odoo 18 y su tipo. La factura la busca 03 en Odoo.

ENTRADA
  finance.mkp_refunds_*                   filas reevaluables
  somos_reyes.odoo_new_sale_order_live    SO por channel_order_reference
  odoo18.live_psql_stock_picking(_type)   salidas y retornos hechos

TIPO (playbook 4.2.1, criterio de Ingresos 5.3)
  A  la SO no tiene salida de almacen hecha. No se usa rts_time de TikTok: es
     "listo para enviar", no la salida
  B  con salida y se devolvio el precio completo de cada pieza
  C  con salida y se devolvio solo una parte del precio: bonificacion

NO PASA A 03
  SIN_FACTURA_NI_NC   sin salida y sin factura en la replica (F-76). Se revisa en
                      cada corrida: si despues se factura, pasa a CLASSIFIED
  NO_INVOICE          SIN_FACTURA: salio y aun no se factura. Primero la factura
  NO_SO               SIN_SO
  ON_HOLD             REEMBOLSO_POR_PAGAR   Coppel lo aprobo y aun no lo paga
                      MUESTRA_REEMBOLSABLE  TikTok le devuelve su compra al
                                            creador de contenido, que se queda el
                                            producto. No es devolucion ni
                                            bonificacion: falta que Finanzas diga
                                            como se registra
                      SO_DUPLICADA, PARCIAL_SIN_SALIDA, RETORNO_SIN_SALIDA

Una fila que 03 dejo en NO_INVOICE u ON_HOLD vuelve a evaluarse en la corrida.
"""

import os
import re
import sys
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

import json
from _mkp_nc_common import (TBL_REFUNDS, DRY_RUN, REEVALUABLES, CFG, EVENTO_CANCELADA, leer, leer_en_lotes,
                            sumar, resumen_por_clave)
from _mkp_common import MARKETPLACE, banner, get_db_connection, a_float

# Devoluciones que Finanzas ya decidio tratar como bonificacion (ids por coma).
TIPO_C = {d.strip() for d in os.getenv('MKP_NC_TIPO_C', '').split(',') if d.strip()}
MUESTRA_REEMBOLSABLE = 'refundable sample'
# odoo_new_sale_order_live numera las SO de Odoo 18 con este desfase.
OFFSET_ODOO18 = 180000000


def cargar_so(db, ordenes):
    """{orden: [SO de Odoo 18 del equipo]}."""
    so = {}
    for s in leer_en_lotes(db, """
            SELECT id, name, state, team_name, channel_order_reference AS orden, invoice_ids
            FROM somos_reyes.odoo_new_sale_order_live
            WHERE channel_order_reference IN ({marcas})""", ordenes):
        if int(s['id']) > OFFSET_ODOO18 and s['team_name'] == CFG['equipo']:
            s['id_odoo'] = int(s['id']) - OFFSET_ODOO18
            s['con_factura'] = bool(re.search(r'\d', s['invoice_ids'] or ''))
            so.setdefault(s['orden'], []).append(s)
    return so


def cargar_movimientos(db, ids):
    """{id de SO: {'salida', 'retorno'}} de los movimientos hechos. Lotes grandes:
    la tabla no tiene indice por sale_id."""
    mov = {}
    for p in leer_en_lotes(db, """
            SELECT p.sale_id, p.return_id, t.code, t.sequence_code
            FROM odoo18.live_psql_stock_picking p
            JOIN odoo18.live_psql_stock_picking_type t ON t.id = p.picking_type_id
            WHERE p.state = 'done' AND p.sale_id IN ({marcas})""", ids, lote=5000):
        m = mov.setdefault(p['sale_id'], {'salida': False, 'retorno': False})
        if p['return_id'] or p['code'] == 'incoming' or p['sequence_code'] in ('DEV', 'RET'):
            m['retorno'] = True
        elif p['code'] == 'outgoing':
            m['salida'] = True
    return mov


def elegir_so(candidatas):
    """(so, motivo). La vigente; si todas estan canceladas, la que tenga factura."""
    vivas = [s for s in candidatas if s['state'] != 'cancel'] or candidatas
    if len(vivas) > 1:
        vivas = [s for s in vivas if s['con_factura']] or vivas
    if len(vivas) > 1:
        return None, f"SO_DUPLICADA: {', '.join(sorted(s['name'] for s in vivas))}"
    return vivas[0], None


def clasificar(r, candidatas, mov):
    """r = {source_event, devolucion, raw}. Devuelve status, tipo, alcance..."""
    raw = r['raw']
    c = {'status': 'CLASSIFIED', 'tipo': None, 'alcance': None, 'salida': None, 'retorno': None,
         'motivo': '', 'so': None}
    if not candidatas:
        c.update(status='NO_SO', motivo='SIN_SO: la orden no tiene SO en Odoo 18')
        return c
    so, problema = elegir_so(candidatas)
    if problema:
        c.update(status='ON_HOLD', motivo=problema)
        return c
    m = mov.get(so['id_odoo'], {'salida': False, 'retorno': False})
    enteras = r['source_event'] == EVENTO_CANCELADA or (bool(raw['lineas']) and all(l['entera'] for l in raw['lineas']))
    c.update(so=so['name'], salida=m['salida'], retorno=m['retorno'], alcance='TOTAL' if enteras else 'PARTIAL')
    if not so['con_factura']:
        if m['salida']:
            c.update(status='NO_INVOICE', motivo='SIN_FACTURA: salio del almacen y aun no se factura')
        else:
            c.update(status='SIN_FACTURA_NI_NC', motivo='sin salida y sin factura: no lleva NC (F-76)')
    elif raw['estado'] != 'REEMBOLSADA':
        c.update(status='ON_HOLD', motivo='REEMBOLSO_POR_PAGAR: el marketplace lo aprobo y aun no lo paga')
    elif r['devolucion'] in TIPO_C:
        c.update(tipo='C', motivo='bonificacion, por lista MKP_NC_TIPO_C')
    elif MUESTRA_REEMBOLSABLE in (raw.get('motivo') or '').lower():
        c.update(status='ON_HOLD', motivo='MUESTRA_REEMBOLSABLE: el creador se queda el producto; falta la '
                                          'regla de Finanzas')
    elif not m['salida']:
        c.update(tipo='A', motivo=f"SO {so['state']} sin salida de almacen")
        if m['retorno']:
            c.update(status='ON_HOLD', motivo='RETORNO_SIN_SALIDA: revisar los movimientos de la SO')
        elif not enteras:
            c.update(status='ON_HOLD', motivo='PARCIAL_SIN_SALIDA: reembolso parcial de una venta que no salio')
    elif enteras:
        c.update(tipo='B', motivo=f"con salida, {'con' if m['retorno'] else 'sin'} retorno registrado")
    else:
        c.update(tipo='C', motivo='se devolvio solo una parte del precio')
    return c


def guardar(db, cambios):
    """Actualiza por lotes. Es un INSERT por id de filas que ya existen, asi que
    siempre cae en el UPDATE. MySQL asigna de izquierda a derecha: status va al
    final para que las demas condiciones lean el estado anterior."""
    campos = ('refund_type', 'refund_scope', 'has_out_validated', 'has_physical_return', 'classification_reason',
              'odoo_so_name', 'error_log', 'status')
    cur = db.cursor()
    for i in range(0, len(cambios), 500):
        lote = cambios[i:i + 500]
        cur.execute(f"""
            INSERT INTO {TBL_REFUNDS} (id, marketplace, mkp_order_id, source_event, {', '.join(campos)})
            VALUES {', '.join(['(' + ', '.join(['%s'] * (4 + len(campos))) + ')'] * len(lote))}
            ON DUPLICATE KEY UPDATE
                {', '.join(f"{c} = IF(status IN {REEVALUABLES}, VALUES({c}), {c})" for c in campos)}""",
                    [v for fila in lote for v in fila])
        db.commit()
    cur.close()


def run():
    db = get_db_connection()
    filas = leer(db, f"""
        SELECT id, mkp_order_id, ml_claim_id AS devolucion, source_event, refund_amount, raw_json
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status IN {REEVALUABLES}""", (MARKETPLACE,))
    log.info(f"{len(filas)} devolucion(es) por clasificar{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not filas:
        return
    so_de = cargar_so(db, {r['mkp_order_id'] for r in filas})
    mov = cargar_movimientos(db, {s['id_odoo'] for lista in so_de.values() for s in lista})

    acumulado, cambios = {}, []
    for r in filas:
        r['raw'] = json.loads(r['raw_json'])
        c = clasificar(r, so_de.get(r['mkp_order_id']), mov)
        sumar(acumulado, (c['status'], c['tipo'] or '-',
                          c['motivo'].split(':')[0] if c['status'] != 'CLASSIFIED' else ''), r['refund_amount'])
        cambios.append((r['id'], MARKETPLACE, r['mkp_order_id'], r['source_event'], c['tipo'], c['alcance'],
                        c['salida'], c['retorno'], c['motivo'][:255], c['so'],
                        None if c['status'] in ('CLASSIFIED', 'SIN_FACTURA_NI_NC') else c['motivo'], c['status']))
    if not DRY_RUN:
        guardar(db, cambios)
    db.close()
    resumen_por_clave(log, 'ESTADO / TIPO / CAUSA', acumulado)


if __name__ == '__main__':
    banner(f'CLASIFICADOR DE DEVOLUCIONES -- {MARKETPLACE}')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el clasificador de devoluciones: {e}')
        sys.exit(1)
