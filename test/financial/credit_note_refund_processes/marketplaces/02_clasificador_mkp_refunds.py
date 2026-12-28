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
                      LINEAS_INCOMPLETAS    falta el detalle por pieza, un precio
                                            de venta, o las piezas no suman lo
                                            devuelto. Se libera sola cuando Data
                                            completa la tabla
                      SOLO_ENVIO            se devolvio envio y ningun producto
                      SO_DUPLICADA          dos SO con factura, o la factura y la
                                            salida en SO distintas
                      SIN_FECHA, PARCIAL_SIN_SALIDA, RETORNO_SIN_SALIDA

QUE SO
  La que tiene la factura, aunque este cancelada: Yuju a veces cancela la SO y
  crea otra, y la factura viva se quedaria sin NC.

Una fila que 03 dejo en NO_INVOICE u ON_HOLD vuelve a evaluarse en la corrida.

REPORTE  devoluciones_retenidas_<mkp>_<fecha>.csv: lo que no pasa a 03 y su causa,
de EMITIR_DESDE en adelante. El aviso a Slack lo manda 03, que retiene mas.
"""

import os
import re
import sys
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

import json
from _mkp_nc_common import (TBL_REFUNDS, DRY_RUN, REEVALUABLES, CFG, EVENTO_CANCELADA, EMITIR_DESDE, leer,
                            leer_en_lotes, lineas_incompletas, sumar, resumen_por_clave, escribir_csv)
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


def elegir_so(candidatas, mov):
    """(so, motivo). La que tiene factura; si no hay, la vigente."""
    def salio(s):
        return mov.get(s['id_odoo'], {}).get('salida', False)
    elegibles = [s for s in candidatas if s['con_factura']] or candidatas
    elegibles = [s for s in elegibles if s['state'] != 'cancel'] or elegibles
    if len(elegibles) > 1:
        return None, f"SO_DUPLICADA: {', '.join(sorted(s['name'] for s in elegibles))}"
    so = elegibles[0]
    otras = sorted(s['name'] for s in candidatas if s is not so and salio(s))
    if otras and not salio(so):
        return None, f"SO_DUPLICADA: {so['name']} y la salida esta en {', '.join(otras)}"
    return so, None


def clasificar(r, candidatas, mov):
    """r = {source_event, devolucion, raw}. Devuelve status, tipo, alcance..."""
    raw = r['raw']
    c = {'status': 'CLASSIFIED', 'tipo': None, 'alcance': None, 'salida': None, 'retorno': None,
         'motivo': '', 'so': None}
    if not candidatas:
        c.update(status='NO_SO', motivo='SIN_SO: la orden no tiene SO en Odoo 18')
        return c
    so, problema = elegir_so(candidatas, mov)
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
    elif not r['fecha']:
        c.update(status='ON_HOLD', motivo='SIN_FECHA: el marketplace no da la fecha de la devolucion')
    elif raw['estado'] != 'REEMBOLSADA':
        c.update(status='ON_HOLD', motivo='REEMBOLSO_POR_PAGAR: el marketplace lo aprobo y aun no lo paga')
    elif r['source_event'] != EVENTO_CANCELADA and a_float(raw['producto']) <= 0 < a_float(raw['envio']):
        c.update(status='ON_HOLD', motivo='SOLO_ENVIO: se devolvio envio y ningun producto; la hace Finanzas')
    elif r['source_event'] != EVENTO_CANCELADA and lineas_incompletas(raw):
        c.update(status='ON_HOLD', motivo=f"LINEAS_INCOMPLETAS: {lineas_incompletas(raw)}")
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
        c.update(tipo='C', motivo=f"se devolvio solo una parte del precio, {'con' if m['retorno'] else 'sin'} "
                                  f"retorno registrado")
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
        SELECT id, mkp_order_id, ml_claim_id AS devolucion, source_event, refund_amount, raw_json,
               ml_money_taken_date AS fecha
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND status IN {REEVALUABLES}""", (MARKETPLACE,))
    log.info(f"{len(filas)} devolucion(es) por clasificar{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not filas:
        return
    so_de = cargar_so(db, {r['mkp_order_id'] for r in filas})
    mov = cargar_movimientos(db, {s['id_odoo'] for lista in so_de.values() for s in lista})

    acumulado, cambios, retenidas = {}, [], []
    for r in filas:
        r['raw'] = json.loads(r['raw_json'])
        c = clasificar(r, so_de.get(r['mkp_order_id']), mov)
        sumar(acumulado, (c['status'], c['tipo'] or '-',
                          c['motivo'].split(':')[0] if c['status'] != 'CLASSIFIED' else ''), r['refund_amount'])
        if c['status'] in ('NO_SO', 'NO_INVOICE', 'ON_HOLD') and (not r['fecha'] or str(r['fecha'])[:10] >= EMITIR_DESDE):
            retenidas.append({'orden': r['mkp_order_id'], 'devolucion': r['devolucion'], 'so': c['so'] or '',
                              'fecha_devolucion': str(r['fecha'] or '')[:10], 'importe': r['refund_amount'],
                              'motivo_mkp': r['raw'].get('motivo') or '', 'estado': c['status'], 'causa': c['motivo']})
        cambios.append((r['id'], MARKETPLACE, r['mkp_order_id'], r['source_event'], c['tipo'], c['alcance'],
                        c['salida'], c['retorno'], c['motivo'][:255], c['so'],
                        None if c['status'] in ('CLASSIFIED', 'SIN_FACTURA_NI_NC') else c['motivo'], c['status']))
    if not DRY_RUN:
        guardar(db, cambios)
    db.close()
    resumen_por_clave(log, 'ESTADO / TIPO / CAUSA', acumulado)
    if retenidas:
        escribir_csv(log, 'devoluciones_retenidas', list(retenidas[0]),
                     sorted(retenidas, key=lambda f: (f['causa'], f['fecha_devolucion'])))


if __name__ == '__main__':
    banner(f'CLASIFICADOR DE DEVOLUCIONES -- {MARKETPLACE}')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el clasificador de devoluciones: {e}')
        sys.exit(1)
