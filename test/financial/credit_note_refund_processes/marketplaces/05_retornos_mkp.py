"""
05_retornos_mkp.py
------------------
RETORNO DEL PRODUCTO EN LAS NC TIPO B DE TIKTOK Y COPPEL (MKP=TIKTOK | COPPEL).

Cuando el producto regresa, el almacen ya hizo Dr Inventario / Cr 205.06.003.
Aqui se reclasifica, con la fecha del retorno:
    AUTORET:<retorno>     Dr 205.06.003 / Cr 107.06.001
La 205.06.003 se concilia con el asiento del retorno (o con la factura, si el
retorno ya se habia conciliado con la salida: factura posterior al retorno) y la
107.06.001 con la NC. Mismos asientos que Amazon (11) y Walmart (05).

Solo se revisan las SO que ya tienen una NC tipo B de 03: asi un retorno cuya
devolucion quedo retenida no deja un abono suelto en la 107.06.001, y la espera
a la factura (F-133) se cumple sola, porque sin factura no hay NC.

DIFERENCIA DE COSTO entre el retorno y la factura, en la 205.06.003
    hasta $1.00   AUTORETAJ:<retorno> contra 501.01.001
    mayor         queda abierta y sale en el reporte como COSTO_DISTINTO: TikTok
                  y Coppel aun no tienen el ajuste mensual de Amazon (AUTOCOGS)

REPORTE  retornos_pendientes_<mkp>_<fecha>.csv
  SIN_RETORNO       la NC tipo B espera el producto, con los dias que lleva
  RETORNO_PARCIAL   regreso menos producto del que acredita la NC
  SIN_VALUACION     el retorno no genero asiento en la 205.06.003
  PERIODO_CERRADO   el retorno cae en un periodo cerrado
  COSTO_DISTINTO    ver arriba
  RETORNO_DE_BONIFICACION  el producto regreso y la NC es tipo C: se bonifico una
                    parte del precio y nadie esperaba el producto. No se
                    reclasifica; lo revisa Finanzas

CONCILIACION A MEDIAS: un AUTORET publicado con su 205.06.003 abierta (la corrida se
corto despues de crearlo) se vuelve a conciliar en cada corrida.

BLINDAJES: idempotente por ref; solo se concilia lo abierto; concurrencia 1.
"""

import sys
import logging
import xmlrpc.client

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

from _mkp_nc_common import (TBL_REFUNDS, NC_PREFIX, DRY_RUN, ORDER_IDS, CON_NC, TOLERANCIA, ACCOUNT_DEV_TRANSITO,
                            ACCOUNT_COSTO_VENTA, leer, sr, sumar, resumen_por_clave, escribir_csv)
from _mkp_common import (ENTORNO, MARKETPLACE, ACCOUNT_MERC_NO_ENVIADA, OdooModelProxy, OdooWriteUncertain,
                         validar_entorno, banner, notify_slack, get_db_connection, get_account_id,
                         ejecutar_sin_retorno, a_float, ahora_cdmx)

RET_PREFIX, AJ_PREFIX = 'AUTORET:', 'AUTORETAJ:'
DIARIO_MISC = 'MISC'
COLUMNAS = ['causa', 'so', 'orden', 'nc', 'motivo', 'retorno', 'fecha', 'importe', 'dias']


def conciliar(odoo, ids):
    ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', ids)


def asiento(odoo, ref, diario, fecha, lineas):
    """Asiento idempotente por ref. Devuelve su id, publicado."""
    def buscar():
        return odoo.execute_kw('account.move', 'search', [[('ref', '=', ref), ('state', '!=', 'cancel')]], {'limit': 1})
    existe = buscar()
    if not existe:
        try:
            existe = [odoo.execute_kw('account.move', 'create', [{
                'move_type': 'entry', 'journal_id': diario, 'date': fecha, 'ref': ref,
                'line_ids': [(0, 0, l) for l in lineas]}])]
        except OdooWriteUncertain:
            existe = buscar()
            if not existe:
                raise
    if odoo.execute_kw('account.move', 'read', [existe], {'fields': ['state']})[0]['state'] == 'draft':
        try:
            odoo.execute_kw('account.move', 'action_post', [existe])
        except xmlrpc.client.Fault as e:
            if 'cannot marshal None' not in (e.faultString or ''):
                raise
    return existe[0]


def puente_de_factura(odoo, cfg, so, productos):
    """205.06.003 (Haber) abierta de las facturas de la SO. Primero las de los
    mismos productos; si no hay (la factura trae el kit y el retorno sus
    componentes), las demas, si la SO ya no tiene salidas pendientes."""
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
    """Lleva a 501.01.001 un residuo de hasta $1.00 de la 205.06.003. Devuelve lo
    que quedo abierto."""
    lineas = odoo.execute_kw('account.move.line', 'read', [ids], {'fields': ['amount_residual', 'reconciled']})
    abiertas = [l for l in lineas if not l['reconciled'] and abs(a_float(l['amount_residual'])) > 0.005]
    residuo = round(sum(a_float(l['amount_residual']) for l in abiertas), 2)
    if not abiertas or abs(residuo) < 0.005 or abs(residuo) > TOLERANCIA:
        return residuo
    comun = {'partner_id': so['partner_id'][0],
             'name': f"Ajuste al COGS por diferencia de costo entre retorno y factura | {retorno} | {so['name']}"}
    move_id = asiento(odoo, AJ_PREFIX + retorno, cfg['diario'], fecha, [
        dict(comun, account_id=cfg['205'], debit=max(-residuo, 0), credit=max(residuo, 0)),
        dict(comun, account_id=cfg['501'], debit=max(residuo, 0), credit=max(-residuo, 0))])
    mia = odoo.execute_kw('account.move.line', 'search', [[
        ('move_id', '=', move_id), ('account_id', '=', cfg['205']), ('reconciled', '=', False)]])
    if mia:
        conciliar(odoo, [l['id'] for l in abiertas] + mia)
    return 0.0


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
    queda = cerrar_centavos(odoo, cfg, mias + contra, retorno, so, fecha) if contra_factura else 0.0
    return (f"{total:,.2f} reclasificado contra {'la factura' if contra_factura else 'el retorno'}"
            f"{f'; quedan {queda:+,.2f} abiertos en la {ACCOUNT_MERC_NO_ENVIADA}' if abs(queda) > 0.005 else ''}")


def ligar_con_nc(odoo, cfg, so, retornos):
    """Concilia la 107.06.001 de las NC tipo B de la SO (Debe) con la de sus
    retornos (Haber). Devuelve el saldo: positivo = falta retorno o costo por
    cerrar; negativo = regreso mas de lo que acredita la NC."""
    filtro = [('account_id', '=', cfg['107']), ('reconciled', '=', False), ('parent_state', '=', 'posted')]
    de_nc = sr(odoo, 'account.move.line', filtro + [
        ('debit', '>', 0), ('move_id.move_type', '=', 'out_refund'), ('move_id.ref', '=like', NC_PREFIX + '%'),
        ('move_id.invoice_origin', '=', so['name'])], ['id', 'amount_residual'])
    de_ret = sr(odoo, 'account.move.line', filtro + [
        ('credit', '>', 0), ('move_id.ref', 'in', [RET_PREFIX + n for n in retornos])],
        ['id', 'amount_residual']) if retornos else []
    if de_nc and de_ret and not DRY_RUN:
        conciliar(odoo, [l['id'] for l in de_nc + de_ret])
        de_nc, de_ret = (odoo.execute_kw('account.move.line', 'read', [[l['id'] for l in x]],
                                         {'fields': ['amount_residual']}) for x in (de_nc, de_ret))
    return round(sum(a_float(l['amount_residual']) for l in de_nc + de_ret), 2)


def run():
    validar_entorno()
    db = get_db_connection()
    filas = leer(db, f"""
        SELECT mkp_order_id AS orden, odoo_so_name AS so, odoo_refund_name AS nc, ml_money_taken_date AS fecha,
               ml_transaction_type AS motivo, refund_type AS tipo
        FROM {TBL_REFUNDS}
        WHERE marketplace = %s AND refund_type IN ('B', 'C') AND odoo_refund_id IS NOT NULL
          AND status IN {CON_NC}""", (MARKETPLACE,))
    db.close()
    if ORDER_IDS:
        filas = [f for f in filas if f['orden'] in ORDER_IDS]
    log.info(f"{sum(f['tipo'] == 'B' for f in filas)} NC tipo B y {sum(f['tipo'] == 'C' for f in filas)} tipo C{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not filas:
        return
    por_so = {}
    for f in filas:
        por_so.setdefault(f['so'], []).append(f)

    odoo, hoy = OdooModelProxy(), ahora_cdmx()
    compania = sr(odoo, 'res.company', [], ['fiscalyear_lock_date', 'sale_lock_date'], limit=1)[0]
    cierre = max([str(d) for d in (compania['fiscalyear_lock_date'], compania['sale_lock_date']) if d] or [''])
    cfg = {'205': get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA), '107': get_account_id(odoo, ACCOUNT_DEV_TRANSITO),
           '501': get_account_id(odoo, ACCOUNT_COSTO_VENTA),
           'diario': odoo.execute_kw('account.journal', 'search', [[('code', '=', DIARIO_MISC)]], {'limit': 1})[0]}

    pendientes, acumulado, errores, nombres = [], {}, [], sorted(por_so)
    for i in range(0, len(nombres), 200):
        for so in sr(odoo, 'sale.order', [('name', 'in', nombres[i:i + 200])],
                     ['name', 'partner_id', 'channel_order_reference']):
            suyas = por_so[so['name']]
            base = {'so': so['name'], 'orden': suyas[0]['orden'], 'motivo': suyas[0]['motivo'],
                    'nc': ', '.join(sorted(f['nc'] or '' for f in suyas))}

            def pendiente(causa, retorno, fecha, importe, dias=''):
                pendientes.append(dict(base, causa=causa, retorno=retorno, fecha=str(fecha)[:10], importe=importe,
                                       dias=dias))
                sumar(acumulado, causa, importe)
            try:
                retornos = sr(odoo, 'stock.picking', [('sale_id', '=', so['id']), ('state', '=', 'done'),
                                                      ('location_id.usage', '=', 'customer')], ['name', 'date_done'])
                if all(f['tipo'] == 'C' for f in suyas):
                    for p in retornos:
                        pendiente('RETORNO_DE_BONIFICACION', p['name'], p['date_done'], 0.0)
                    continue
                hechos = {m['ref'] for m in sr(odoo, 'account.move', [
                    ('ref', 'in', [RET_PREFIX + p['name'] for p in retornos]), ('state', '=', 'posted')], ['ref'])} \
                    if retornos else set()
                for p in retornos:
                    if RET_PREFIX + p['name'] in hechos and not odoo.execute_kw('account.move.line', 'search_count', [[
                            ('move_id.ref', '=', RET_PREFIX + p['name']), ('parent_state', '=', 'posted'),
                            ('account_id', '=', cfg['205']), ('reconciled', '=', False)]]):
                        continue
                    lineas = sr(odoo, 'account.move.line', [
                        ('account_id', '=', cfg['205']), ('credit', '>', 0), ('parent_state', '=', 'posted'),
                        ('product_id', '!=', False), ('move_id.stock_move_id.picking_id', '=', p['id'])],
                        ['id', 'product_id', 'credit', 'amount_residual', 'reconciled', 'date'], order='id')
                    importe = round(sum(a_float(l['credit']) for l in lineas), 2)
                    if not lineas:
                        pendiente('SIN_VALUACION', p['name'], p['date_done'], importe)
                        continue
                    if cierre and max(str(l['date']) for l in lineas) <= cierre:
                        pendiente('PERIODO_CERRADO', p['name'], p['date_done'], importe)
                        continue
                    texto = 'RECLASIFICARIA' if DRY_RUN else reclasificar(odoo, cfg, so, p['name'], lineas)
                    sumar(acumulado, 'AUTORET que habian quedado sin conciliar' if RET_PREFIX + p['name'] in hechos
                          else 'retornos reclasificados', importe)
                    log.info(f"{so['name']} {p['name']}: {texto} ({importe:,.2f})")
                queda = ligar_con_nc(odoo, cfg, so, [p['name'] for p in retornos])
                sumar(acumulado, 'SO con la NC cerrada en 107.06.001' if abs(queda) <= 0.005
                      else 'SO con saldo en 107.06.001', queda)
                if abs(queda) > 0.005 and not DRY_RUN:
                    # Si la factura tambien conserva su puente abierto, el producto volvio y
                    # lo que falta es costo; si no, falta producto.
                    costo = queda < 0 or abs(queda) <= TOLERANCIA or puente_de_factura(odoo, cfg, so, set())
                    causa = 'SIN_RETORNO' if not retornos else 'COSTO_DISTINTO' if costo else 'RETORNO_PARCIAL'
                    primera = min(f['fecha'] for f in suyas)
                    pendiente(causa, ', '.join(p['name'] for p in retornos), primera, queda, (hoy - primera).days)
            except Exception as e:
                errores.append(so['name'])
                log.error(f"{so['name']}: {str(e)[-500:]}")

    resumen_por_clave(log, 'RESULTADO', acumulado)
    if pendientes:
        escribir_csv(log, 'retornos_pendientes', COLUMNAS, sorted(pendientes, key=lambda p: (p['causa'], p['fecha'])))
    if errores:
        log.error(f"{len(errores)} SO con error: {', '.join(errores[:20])}")
        if ENTORNO == 'prod' and not DRY_RUN:
            notify_slack(f":warning: Retornos {MARKETPLACE}: {len(errores)} SO con error (05_retornos_mkp.py).")


if __name__ == '__main__':
    banner(f'RETORNOS DE NC TIPO B -- {MARKETPLACE}')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en los retornos: {e}')
        sys.exit(1)
