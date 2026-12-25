"""
05_retornos_wm.py
-----------------
RETORNO DEL PRODUCTO EN LAS NC TIPO B DE WALMART.

Cuando el producto regresa, el almacen ya hizo Dr Inventario / Cr 205.06.003.
Aqui se reclasifica, con la fecha del retorno:
    AUTORET:<retorno>     Dr 205.06.003 / Cr 107.06.001
La 205.06.003 se concilia con el asiento del retorno (o con la factura, si el
retorno ya se habia conciliado con la salida) y la 107.06.001 con la NC. Los
asientos y las tolerancias son los de 11_loader_amz_retornos.py.

DIFERENCIA CON AMAZON
  Solo se revisan las SO que ya tienen una NC tipo B de 03. Asi un retorno cuya
  devolucion quedo retenida (NC manual previa, doble CFDI...) no deja un abono
  suelto en la 107.06.001. Es la regla "el AUTORET espera a la factura" (Jero,
  9-dic-2026, F-133): si hay NC, hay factura; si no, el retorno se reintenta en
  cada corrida y, pasado el plazo, sale como DESPACHO_SIN_FACTURAR.

CENTAVOS
  Residuo de hasta $1.00 en la 205.06.003 al conciliar contra la factura:
    AUTORETAJ:<retorno>   contra 501.01.001

REPORTE  retornos_wm_pendientes_<fecha>.csv
  SIN_RETORNO       la NC tipo B espera el producto, con los dias que lleva
  RETORNO_PARCIAL   regreso menos de lo que acredita la NC (p. ej. una de las
                    dos cajas de un kit, SO10428447)
  SIN_VALUACION     el retorno no genero asiento en la 205.06.003
  PERIODO_CERRADO   el retorno cae en un periodo cerrado
  DESPACHO_SIN_FACTURAR  el producto salio y regreso, y la venta sigue sin
                    factura mas de WM_NC_DIAS_SIN_FACTURA dias despues de la
                    devolucion. Primero la factura, despues la NC

BLINDAJES: idempotente por ref; solo se concilia lo abierto; concurrencia 1.
"""

import os
import sys
import csv
import logging
import xmlrpc.client
from datetime import datetime

from _wm_nc_common import (TBL_REFUNDS, NC_PREFIX, DRY_RUN, ORDER_IDS, ACCOUNT_DEV_TRANSITO,
                           ACCOUNT_COSTO_VENTA, leer, resumen_por_clave)
from _wm_common import (ENTORNO, MARKETPLACE, ACCOUNT_MERC_NO_ENVIADA, OdooModelProxy, configurar_log,
                        validar_entorno, banner, notify_slack, get_db_connection, get_account_id,
                        ejecutar_sin_retorno, a_float, ahora_cdmx, lotes)

configurar_log()
log = logging.getLogger(__name__)

RET_PREFIX, AJ_PREFIX = 'AUTORET:', 'AUTORETAJ:'
DIARIO_MISC = 'MISC'
# La gracia de facturacion son 7 dias desde la compra; desde la devolucion sobra.
DIAS_SIN_FACTURA = int(os.getenv('WM_NC_DIAS_SIN_FACTURA', '7'))
TOLERANCIA_CENTAVOS = 1.00
REPORTE_DIR = os.getenv('WM_REPORTE_DIR', os.path.dirname(os.path.abspath(__file__)))
COLUMNAS = ['causa', 'so', 'pedido', 'nc', 'retorno', 'fecha', 'importe', 'dias']


def sr(odoo, modelo, dominio, campos, **kw):
    return odoo.execute_kw(modelo, 'search_read', [dominio], dict(fields=campos, **kw))


def conciliar(odoo, ids):
    ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', ids)


def asiento(odoo, ref, diario, fecha, lineas):
    """Asiento idempotente por ref. Devuelve su id, publicado."""
    existe = odoo.execute_kw('account.move', 'search', [[('ref', '=', ref), ('state', '!=', 'cancel')]], {'limit': 1})
    move_id = existe[0] if existe else odoo.execute_kw('account.move', 'create', [{
        'move_type': 'entry', 'journal_id': diario, 'date': fecha, 'ref': ref,
        'line_ids': [(0, 0, l) for l in lineas]}])
    if odoo.execute_kw('account.move', 'read', [[move_id]], {'fields': ['state']})[0]['state'] == 'draft':
        try:
            odoo.execute_kw('account.move', 'action_post', [[move_id]])
        except xmlrpc.client.Fault as e:
            if 'cannot marshal None' not in (e.faultString or ''):
                raise
    return move_id


def puente_de_factura(odoo, cfg, so, productos):
    """205.06.003 (Haber) abierta de las facturas de la SO, solo de sus lineas:
    en una global las demas piezas son de otras SO. Primero las de los mismos
    productos; si no hay (la factura trae el kit y el retorno sus componentes),
    las demas, si la SO ya no tiene salidas pendientes."""
    ligadas = {i for l in sr(odoo, 'sale.order.line', [('order_id', '=', so['id'])], ['invoice_lines'])
               for i in l['invoice_lines']}
    lineas = sr(odoo, 'account.move.line', [
        ('cogs_origin_id', 'in', list(ligadas)), ('account_id', '=', cfg['205']), ('credit', '>', 0),
        ('reconciled', '=', False), ('parent_state', '=', 'posted'), ('move_id.move_type', '=', 'out_invoice')],
        ['id', 'product_id']) if ligadas else []
    mismas = [l['id'] for l in lineas if l['product_id'] and l['product_id'][0] in productos]
    if mismas or not lineas:
        return mismas
    pendientes = odoo.execute_kw('stock.picking', 'search_count', [[
        ('sale_id', '=', so['id']), ('picking_type_code', '=', 'outgoing'), ('state', 'not in', ['done', 'cancel'])]])
    return [] if pendientes else [l['id'] for l in lineas]


def cerrar_centavos(odoo, cfg, ids, retorno, so, fecha):
    """Lleva a 501.01.001 un residuo de hasta $1.00 de la 205.06.003."""
    lineas = odoo.execute_kw('account.move.line', 'read', [ids], {'fields': ['amount_residual', 'reconciled']})
    abiertas = [l for l in lineas if not l['reconciled'] and abs(a_float(l['amount_residual'])) > 0.005]
    residuo = round(sum(a_float(l['amount_residual']) for l in abiertas), 2)
    if not abiertas or abs(residuo) < 0.005 or abs(residuo) > TOLERANCIA_CENTAVOS:
        return 0.0
    comun = {'partner_id': so['partner_id'][0],
             'name': f"Ajuste al COGS por diferencia de costo entre retorno y factura | {retorno} | {so['name']}"}
    move_id = asiento(odoo, AJ_PREFIX + retorno, cfg['diario'], fecha, [
        dict(comun, account_id=cfg['205'], debit=max(-residuo, 0), credit=max(residuo, 0)),
        dict(comun, account_id=cfg['501'], debit=max(residuo, 0), credit=max(-residuo, 0))])
    mia = odoo.execute_kw('account.move.line', 'search', [[
        ('move_id', '=', move_id), ('account_id', '=', cfg['205']), ('reconciled', '=', False)]])
    if mia:
        conciliar(odoo, [l['id'] for l in abiertas] + mia)
    return residuo


def reclasificar(odoo, cfg, so, retorno, lineas):
    """AUTORET de un retorno y conciliacion de su 205.06.003. Devuelve el texto."""
    abiertas = [l for l in lineas if not l['reconciled']]
    contra_factura = not abiertas          # ya conciliado con la salida
    usar = abiertas or lineas
    importes = {l['id']: round(a_float(l['credit']) if contra_factura else -a_float(l['amount_residual']), 2)
                for l in usar}
    total, fecha = round(sum(importes.values()), 2), max(str(l['date']) for l in usar)
    comun = {'partner_id': so['partner_id'][0],
             'name': f"Retorno {retorno} - {so['name']} ({so['channel_order_reference']})"}
    move_id = asiento(odoo, RET_PREFIX + retorno, cfg['diario'], fecha, [
        dict(comun, account_id=cfg['205'], product_id=l['product_id'][0], debit=importes[l['id']], credit=0)
        for l in usar] + [dict(comun, account_id=cfg['107'], debit=0, credit=total)])
    mias = odoo.execute_kw('account.move.line', 'search', [[
        ('move_id', '=', move_id), ('account_id', '=', cfg['205']), ('reconciled', '=', False)]])
    contra = (puente_de_factura(odoo, cfg, so, {l['product_id'][0] for l in usar})
              if contra_factura else [l['id'] for l in usar])
    if not mias or not contra:
        return f"{total:,.2f} reclasificado; la {ACCOUNT_MERC_NO_ENVIADA} queda abierta"
    conciliar(odoo, mias + contra)
    centavos = cerrar_centavos(odoo, cfg, mias + contra, retorno, so, fecha) if contra_factura else 0.0
    return (f"{total:,.2f} reclasificado contra {'la factura' if contra_factura else 'el retorno'}"
            f"{f'; {centavos:+.2f} a {ACCOUNT_COSTO_VENTA}' if centavos else ''}")


def ligar_con_nc(odoo, cfg, so, retornos):
    """Concilia la 107.06.001 de las NC tipo B de la SO (Debe) con la de sus
    retornos (Haber). Devuelve el saldo que le queda a las NC."""
    filtro = [('account_id', '=', cfg['107']), ('reconciled', '=', False), ('parent_state', '=', 'posted')]
    de_nc = sr(odoo, 'account.move.line', filtro + [
        ('debit', '>', 0), ('move_id.move_type', '=', 'out_refund'), ('move_id.ref', '=like', NC_PREFIX + '%'),
        ('move_id.invoice_origin', '=', so['name'])], ['id', 'amount_residual'])
    de_ret = sr(odoo, 'account.move.line', filtro + [
        ('credit', '>', 0), ('move_id.ref', 'in', [RET_PREFIX + n for n in retornos])], ['id']) if retornos else []
    if de_nc and de_ret and not DRY_RUN:
        conciliar(odoo, [l['id'] for l in de_nc + de_ret])
        de_nc = odoo.execute_kw('account.move.line', 'read', [[l['id'] for l in de_nc]],
                                {'fields': ['amount_residual']})
    return round(sum(a_float(l['amount_residual']) for l in de_nc), 2)


def despachos_sin_facturar(filas, hoy):
    """Devoluciones con retorno que 03 dejo sin factura, pasado el plazo."""
    return [{'causa': 'DESPACHO_SIN_FACTURAR', 'so': f['so'], 'pedido': f['pedido'], 'nc': '', 'retorno': '',
             'fecha': str(f['fecha'])[:10], 'importe': a_float(f['importe']), 'dias': (hoy - f['fecha']).days}
            for f in filas if (hoy - f['fecha']).days > DIAS_SIN_FACTURA]


def escribir_pendientes(pendientes):
    if not pendientes:
        return
    salida = os.path.join(REPORTE_DIR, f"retornos_wm_pendientes_{datetime.now():%Y%m%d_%H%M%S}.csv")
    with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNAS)
        w.writeheader()
        w.writerows(sorted(pendientes, key=lambda p: (p['causa'], p['fecha'])))
    log.info(f"PENDIENTES ({len(pendientes)}): {salida}")


def run():
    validar_entorno()
    db = get_db_connection()
    filas = leer(db, f"""
        SELECT mkp_order_id AS pedido, odoo_so_name AS so, odoo_refund_name AS nc, ml_money_taken_date AS fecha
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND refund_type = 'B' AND odoo_refund_id IS NOT NULL
          AND status IN ('ODOO_NC_POSTED', 'NC_APPLIED_INVOICE', 'NC_PAYMENT_REVERSED')""", (MARKETPLACE,))
    sin_factura = leer(db, f"""
        SELECT mkp_order_id AS pedido, odoo_so_name AS so, refund_amount AS importe, ml_money_taken_date AS fecha
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND refund_type = 'B' AND has_physical_return = 1 AND status = 'NO_INVOICE'""",
                       (MARKETPLACE,))
    db.close()
    hoy = ahora_cdmx()
    if ORDER_IDS:
        filas = [f for f in filas if f['pedido'] in ORDER_IDS]
        sin_factura = [f for f in sin_factura if f['pedido'] in ORDER_IDS]
    pendientes = despachos_sin_facturar(sin_factura, hoy)
    log.info(f"{len(filas)} NC tipo B | {len(pendientes)} despacho(s) sin facturar"
             f"{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not filas:
        escribir_pendientes(pendientes)
        return
    por_so = {}
    for f in filas:
        por_so.setdefault(f['so'], []).append(f)

    odoo = OdooModelProxy()
    compania = sr(odoo, 'res.company', [], ['fiscalyear_lock_date', 'sale_lock_date'], limit=1)[0]
    cierre = max([str(d) for d in (compania['fiscalyear_lock_date'], compania['sale_lock_date']) if d] or [''])
    cfg = {'205': get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA), '107': get_account_id(odoo, ACCOUNT_DEV_TRANSITO),
           '501': get_account_id(odoo, ACCOUNT_COSTO_VENTA),
           'diario': odoo.execute_kw('account.journal', 'search', [[('code', '=', DIARIO_MISC)]], {'limit': 1})[0]}

    acumulado, errores = {}, []

    def sumar(clave, importe=0.0):
        acc = acumulado.setdefault(clave, [0, 0.0])
        acc[0] += 1
        acc[1] += importe

    for nombres in lotes(sorted(por_so), 200):
        for so in sr(odoo, 'sale.order', [('name', 'in', nombres)], ['name', 'partner_id', 'channel_order_reference']):
            nc = ', '.join(sorted(f['nc'] or '' for f in por_so[so['name']]))
            base = {'so': so['name'], 'pedido': so['channel_order_reference'] or '', 'nc': nc}
            try:
                retornos = sr(odoo, 'stock.picking', [('sale_id', '=', so['id']), ('state', '=', 'done'),
                                                      ('location_id.usage', '=', 'customer')], ['name', 'date_done'])
                hechos = {m['ref'] for m in sr(odoo, 'account.move', [
                    ('ref', 'in', [RET_PREFIX + p['name'] for p in retornos]), ('state', '=', 'posted')], ['ref'])} \
                    if retornos else set()
                for p in retornos:
                    if RET_PREFIX + p['name'] in hechos:
                        continue
                    lineas = sr(odoo, 'account.move.line', [
                        ('account_id', '=', cfg['205']), ('credit', '>', 0), ('parent_state', '=', 'posted'),
                        ('product_id', '!=', False), ('move_id.stock_move_id.picking_id', '=', p['id'])],
                        ['id', 'product_id', 'credit', 'amount_residual', 'reconciled', 'date'], order='id')
                    importe = round(sum(a_float(l['credit']) for l in lineas), 2)
                    causa = ('SIN_VALUACION' if not lineas else 'PERIODO_CERRADO'
                             if cierre and max(str(l['date']) for l in lineas) <= cierre else None)
                    if causa:
                        pendientes.append(dict(base, causa=causa, retorno=p['name'], fecha=str(p['date_done'])[:10],
                                               importe=importe, dias=''))
                        sumar(causa, importe)
                        continue
                    texto = 'RECLASIFICARIA' if DRY_RUN else reclasificar(odoo, cfg, so, p['name'], lineas)
                    sumar('retornos reclasificados', importe)
                    log.info(f"{so['name']} {p['name']}: {texto} ({importe:,.2f})")
                queda = ligar_con_nc(odoo, cfg, so, [p['name'] for p in retornos])
                sumar('SO con la NC cerrada en 107.06.001' if abs(queda) <= 0.005
                      else 'SO con saldo en 107.06.001', queda)
                if queda > 0.005 and not DRY_RUN:
                    primera = min(f['fecha'] for f in por_so[so['name']])
                    causa = 'RETORNO_PARCIAL' if retornos else 'SIN_RETORNO'
                    pendientes.append(dict(base, causa=causa, retorno=', '.join(p['name'] for p in retornos),
                                           fecha=str(primera)[:10], importe=queda, dias=(hoy - primera).days))
                    sumar(causa, queda)
            except Exception as e:
                errores.append(so['name'])
                log.error(f"{so['name']}: {str(e)[-500:]}")

    resumen_por_clave(log, 'RESULTADO', acumulado)
    escribir_pendientes(pendientes)
    if errores:
        log.error(f"{len(errores)} SO con error: {', '.join(errores[:20])}")
        if ENTORNO == 'prod' and not DRY_RUN:
            notify_slack(f":warning: Retornos Walmart: {len(errores)} SO con error (05_retornos_wm.py).")


if __name__ == '__main__':
    banner('RETORNOS DE NC TIPO B -- WALMART')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en los retornos: {e}')
        sys.exit(1)
