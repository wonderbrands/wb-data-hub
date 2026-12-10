"""
07_cancelar_dobles_pg.py  (USO UNICO, solo en test/)
----------------------------------------------------
Cancela ante el SAT, con MOTIVO 02, las facturas a publico general que
estorban a un CFDI de Walmart (filas DOBLE_CFDI): Finanzas, 9-dic, punto 2 de
la hoja de ruta ("se cancelan con motivo 02, no 01: el CFDI de Walmart no
relaciona la factura nuestra"). Despues 03 importa el CFDI de Walmart solo
(desde el 9-dic revisa los DOBLE_CFDI en cada corrida).

Por SO con filas DOBLE_CFDI, las facturas vivas que no son de Walmart. Cada una
se cancela solo si:
  * es a publico general (XAXX010101000) y esta publicada;
  * es de esa SO sola (invoice_origin = SO; una global no se toca);
  * no tiene cobro aplicado (payment_state not_paid);
  * su fecha es posterior al candado de periodo (si no: PERIODO_CERRADO, hasta
    que Finanzas reabra);
  * el CFDI esta timbrado (cfdi_state 'sent') o ya en cancelacion.
Lo demas se reporta y no se toca.

Cancelacion: button_request_cancel -> asistente con motivo 02 -> se confirma
leyendo que Odoo registro la solicitud (patron de amazon/12, usado en prod) ->
l10n_mx_edi_cfdi_try_sat. Publico general no necesita aceptacion del receptor.
Si el SAT ya la da cancelada y el asiento sigue publicado, se pasa a borrador y
se cancela. Nota en el chatter. No se timbra nada.

Simulacion por defecto. --aplicar escribe; --limite N facturas; --pedidos
lista separada por comas.
CSV: finanzas/cancelar_dobles_pg_<entorno>_<fecha>.csv
"""

import os
import sys
import csv
import json
import argparse
from collections import defaultdict

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _wm_common import (configurar_log, log, banner, validar_entorno, get_db_connection,
                        OdooModelProxy, buscar_so, facturas_existentes, postear_chatter,
                        ejecutar_sin_retorno, normalizar_uuid, a_float, ahora_cdmx,
                        TBL_BILLING, MARKETPLACE, ENTORNO, IDEMPOTENCY_PREFIX,
                        PARTNER_ID_PUBLICO_GENERAL, ST_DOBLE_CFDI)

MOTIVO_SAT = '02'
CARPETA = os.path.join(_dir, 'finanzas')


def candado(odoo):
    co = odoo.execute_kw('res.company', 'search_read', [[]],
                         {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                          'limit': 1})[0]
    fechas = [str(co[k]) for k in ('fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date') if co.get(k)]
    return max(fechas) if fechas else ''


def dobles_por_so(db, pedidos=None):
    """{so: {'pedidos': set, 'uuids': set, 'filas': n}} de las filas DOBLE_CFDI."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT mkp_order_id, odoo_so_name, cfdi_uuid FROM {TBL_BILLING}
                    WHERE marketplace = %s AND status = %s""", (MARKETPLACE, ST_DOBLE_CFDI))
    por_so = defaultdict(lambda: {'pedidos': set(), 'uuids': set(), 'filas': 0, 'total_wm': 0.0,
                                  'piezas_wm': 0})
    for r in cur.fetchall():
        pedido = r['mkp_order_id'].split(':', 1)[0]
        if pedidos and pedido not in pedidos:
            continue
        d = por_so[r['odoo_so_name']]
        d['pedidos'].add(pedido)
        d['filas'] += 1
    # Todos los UUID de Walmart de esos pedidos (cualquier estado): no se cancelan.
    for so, d in por_so.items():
        for pedido in d['pedidos']:
            cur.execute(f"""SELECT cfdi_uuid, total_amount, raw_json FROM {TBL_BILLING} WHERE marketplace = %s
                            AND mkp_order_id LIKE %s AND cfdi_uuid IS NOT NULL""",
                        (MARKETPLACE, f"{pedido}:%"))
            for x in cur.fetchall():
                u = normalizar_uuid(x['cfdi_uuid'])
                if u not in d['uuids']:
                    d['uuids'].add(u)
                    d['total_wm'] += a_float(x['total_amount'])
                    raw = json.loads(x['raw_json'] or '{}')
                    d['piezas_wm'] += int((raw.get('fenix') or {}).get('cantidad') or 1)
    cur.close()
    return por_so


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


def cancelar(odoo, f, uuids_wm):
    """Devuelve (estado, detalle)."""
    est = leer(odoo, f['id'])
    if est['l10n_mx_edi_cfdi_state'] == 'sent':
        solicitar_cancelacion(odoo, f['id'])
        est = leer(odoo, f['id'])
        if est['state'] != 'cancel' and est['l10n_mx_edi_cfdi_state'] not in ('cancel_requested', 'cancel'):
            return 'ERROR', f"la solicitud no quedo registrada (cfdi_state={est['l10n_mx_edi_cfdi_state']})"
        postear_chatter(odoo, f['id'], [
            f"Cancelacion ante el SAT con motivo {MOTIVO_SAT} solicitada por Data via API: Facturacion Walmart.",
            'Doble CFDI: el cliente facturo con Walmart. CFDI de Walmart: ' + ', '.join(sorted(uuids_wm)),
            'Autorizado por Finanzas (correo del 9-dic-2026, hoja de ruta punto 2). '
            'El CFDI de Walmart lo importa el flujo en el diario WALM.',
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--aplicar', action='store_true', help='cancela en Odoo/SAT (sin esto, simula)')
    ap.add_argument('--limite', type=int, default=0, help='maximo de facturas a cancelar')
    ap.add_argument('--pedidos', default='', help='solo estos customer_order_id (coma)')
    ap.add_argument('--autorizadas', default='',
                    help='archivo con los nombres de factura que Finanzas autorizo (uno por linea)')
    args = ap.parse_args()
    pedidos = {p.strip() for p in args.pedidos.split(',') if p.strip()}
    autorizadas = None
    if args.autorizadas:
        with open(args.autorizadas, encoding='utf-8') as fh:
            autorizadas = {x.strip() for x in fh if x.strip()}

    banner(f"07 - CANCELAR FACTURAS PG DOBLES (motivo {MOTIVO_SAT}) | {ENTORNO} | "
           f"{'APLICAR' if args.aplicar else 'SIMULACION'}")
    validar_entorno()
    db = get_db_connection()
    odoo = OdooModelProxy()
    lock = candado(odoo)
    por_so = dobles_por_so(db, pedidos)
    log.info(f"SO con DOBLE_CFDI: {len(por_so)} | candado de periodo: {lock or 'sin candado'}")

    filas, hechas, vistas = [], 0, set()
    for so_name in sorted(por_so):
        d = por_so[so_name]
        so = buscar_so(odoo, so_name)
        if not so:
            filas.append({'so': so_name, 'factura': '', 'estado': 'SIN_SO', 'detalle': ''})
            continue
        vivas = facturas_existentes(odoo, so_name, so)
        ajenas = [f for f in vivas if normalizar_uuid(f.get('l10n_mx_edi_cfdi_uuid')) not in d['uuids']
                  and not (f.get('ref') or '').startswith(f"{IDEMPOTENCY_PREFIX}{so_name}:")]
        if not ajenas:
            filas.append({'so': so_name, 'factura': '', 'estado': 'SIN_FACTURA_QUE_CANCELAR',
                          'detalle': 'ya no hay otra factura viva: 03 importa el CFDI de Walmart'})
            continue
        detalle_inv = odoo.execute_kw('account.move', 'read', [[f['id'] for f in ajenas]],
                                      {'fields': ['invoice_date', 'invoice_origin', 'partner_id',
                                                  'l10n_mx_edi_cfdi_state']})
        info = {x['id']: x for x in detalle_inv}
        # Piezas facturadas por factura (sin el envio, que no es pieza).
        piezas = defaultdict(int)
        for ln in odoo.execute_kw('account.move.line', 'search_read',
                                  [[('move_id', 'in', [f['id'] for f in ajenas]),
                                    ('display_type', '=', 'product'),
                                    ('product_id.default_code', '!=', 'C-ENVIO')]],
                                  {'fields': ['move_id', 'quantity']}):
            piezas[ln['move_id'][0]] += int(round(ln['quantity'] or 0))
        for f in ajenas:
            x = info[f['id']]
            base = {'so': so_name, 'pedidos': ','.join(sorted(d['pedidos'])), 'factura': f['name'],
                    'fecha': x['invoice_date'], 'total': a_float(f['amount_total']),
                    'uuid_factura': normalizar_uuid(f.get('l10n_mx_edi_cfdi_uuid')),
                    'cfdi_walmart': len(d['uuids'])}
            if f['id'] in vistas:
                continue
            vistas.add(f['id'])
            motivo = None
            if f['state'] != 'posted':
                motivo = 'NO_PUBLICADA'
            elif (x['partner_id'] or [0])[0] != PARTNER_ID_PUBLICO_GENERAL:
                motivo = 'NO_ES_PUBLICO_GENERAL'
            elif (x['invoice_origin'] or '').strip() != so_name:
                motivo = 'GLOBAL_U_OTRA_SO'
            elif f.get('payment_state') not in ('not_paid', None, False):
                motivo = f"CON_COBRO ({f.get('payment_state')})"
            elif lock and str(x['invoice_date']) <= lock:
                motivo = f"PERIODO_CERRADO (candado {lock})"
            elif x['l10n_mx_edi_cfdi_state'] not in ('sent', 'cancel_requested', 'cancel'):
                motivo = f"SIN_CFDI ({x['l10n_mx_edi_cfdi_state']})"
            elif piezas.get(f['id'], 0) > d['piezas_wm']:
                # Comparar piezas, no importes: el CFDI de Walmart trae su descuento.
                motivo = (f"CUBRE_PIEZAS_SIN_CFDI_WALMART ({piezas.get(f['id'], 0)} piezas vs "
                          f"{d['piezas_wm']} con CFDI)")
            elif autorizadas is not None and f['name'] not in autorizadas:
                motivo = 'NO_ESTA_EN_LISTA_DE_FINANZAS'
            if motivo:
                filas.append(dict(base, estado=motivo, detalle=''))
                continue
            if not args.aplicar:
                filas.append(dict(base, estado='A_CANCELAR', detalle=''))
                continue
            if args.limite and hechas >= args.limite:
                filas.append(dict(base, estado='TOPE', detalle=''))
                continue
            try:
                estado, detalle = cancelar(odoo, f, d['uuids'])
            except Exception as e:
                estado, detalle = 'ERROR', str(e)[:300]
            hechas += 1
            log.info(f"{so_name} {f['name']}: {estado} {detalle}")
            filas.append(dict(base, estado=estado, detalle=detalle))
    db.close()

    resumen = defaultdict(lambda: [0, 0.0])
    for r in filas:
        resumen[r['estado']][0] += 1
        resumen[r['estado']][1] += a_float(r.get('total'))
    for k, (n, t) in sorted(resumen.items()):
        log.info(f"  {k:<40} {n:>5}  ${t:,.2f}")
    os.makedirs(CARPETA, exist_ok=True)
    ruta = os.path.join(CARPETA, f"cancelar_dobles_pg_{ENTORNO}_{ahora_cdmx():%Y-%m-%d_%H%M}"
                                 f"{'' if args.aplicar else '_simulacion'}.csv")
    campos = ['so', 'pedidos', 'factura', 'fecha', 'total', 'uuid_factura', 'cfdi_walmart', 'estado', 'detalle']
    with open(ruta, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=campos, extrasaction='ignore')
        w.writeheader()
        w.writerows(filas)
    log.info(f"CSV: {ruta}")


if __name__ == '__main__':
    configurar_log()
    main()
