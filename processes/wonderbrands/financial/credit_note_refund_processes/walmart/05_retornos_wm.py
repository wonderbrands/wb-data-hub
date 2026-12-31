"""
05_retornos_wm.py
-----------------
RETORNO DEL PRODUCTO EN LAS DEVOLUCIONES DE WALMART.

Cuando el producto regresa, el almacen ya hizo Dr Inventario / Cr 205.06.003.
Aqui se reclasifica, con la fecha del retorno:
    AUTORET:<retorno>     Dr 205.06.003 / Cr 107.06.001
La 205.06.003 se concilia con el asiento del retorno (o con la factura, si el
retorno ya se habia conciliado con la salida) y la 107.06.001 con la NC. Los
asientos y las tolerancias son los de 11_loader_amz_retornos.py.

QUE RETORNOS (Jero, 30-dic-2026: exista o no la NC, como en MeLi y Amazon)
  - Todos los de una SO con NC tipo B de 03.
  - Ademas, los de cualquier SO del equipo Walmart hechos desde WM_RET_DESDE
    (1-dic-2026; lo anterior no se toca). Si aun no hay NC, la 107.06.001 queda
    abierta: asi se ve un retorno sin NC. Cuando 03 emite la NC, se concilian.
  El AUTORET espera a la factura (Jero, 9-dic-2026, F-133): sin factura publicada
  el retorno se reintenta en cada corrida y sale como ESPERA_FACTURA.

CENTAVOS
  Residuo de hasta $1.00 en la 205.06.003 al conciliar contra la factura:
    AUTORETAJ:<retorno>   contra 501.01.001

REPORTE  retornos_wm_pendientes_<fecha>.csv
  SIN_RETORNO       la NC tipo B espera el producto, con los dias que lleva
  RETORNO_PARCIAL   regreso menos de lo que acredita la NC (p. ej. una de las
                    dos cajas de un kit, SO10428447)
  RETORNO_SIN_NC    reclasificado; la 107.06.001 espera la NC
  ESPERA_FACTURA    el retorno llego y la SO no tiene factura publicada
  SIN_VALUACION     el retorno no genero asiento en la 205.06.003
  PERIODO_CERRADO   el retorno cae en un periodo cerrado
  AUTORET_SIN_CONTRAPARTIDA  el AUTORET se publico y su 205.06.003 sigue abierta: no
                    hay (o no alcanza) puente de la factura contra que conciliarla.
                    Se reintenta en cada corrida; el importe es lo que falta
  DESPACHO_SIN_FACTURAR  el producto salio y regreso, y la venta sigue sin
                    factura mas de WM_NC_DIAS_SIN_FACTURA dias despues de la
                    devolucion. Se mira en Odoo, en todas las devoluciones sin NC
                    (no solo las que 03 alcanzo a evaluar). Primero la factura,
                    despues la NC

BLINDAJES: idempotente por ref; solo se concilia lo abierto; concurrencia 1. Un
AUTORET que quedo publicado y a medio conciliar se retoma en la siguiente corrida.
"""

import os
import sys
import csv
import logging
import xmlrpc.client
from datetime import datetime

from _wm_nc_common import (TBL_REFUNDS, NC_PREFIX, DRY_RUN, ORDER_IDS, ACCOUNT_DEV_TRANSITO,
                           ACCOUNT_COSTO_VENTA, fecha_bloqueo, leer, resumen_por_clave)
from _wm_common import (ENTORNO, MARKETPLACE, ACCOUNT_MERC_NO_ENVIADA, OdooModelProxy, configurar_log,
                        validar_entorno, banner, notify_slack, get_db_connection, get_account_id,
                        get_team_walmart, facturas_existentes, ejecutar_sin_retorno, a_float, ahora_cdmx, lotes)

configurar_log()
log = logging.getLogger(__name__)

RET_PREFIX, AJ_PREFIX = 'AUTORET:', 'AUTORETAJ:'
DIARIO_MISC = 'MISC'
# La gracia de facturacion son 7 dias desde la compra; desde la devolucion sobra.
DIAS_SIN_FACTURA = int(os.getenv('WM_NC_DIAS_SIN_FACTURA', '7'))
TOLERANCIA_CENTAVOS = 1.00
RET_DESDE = os.getenv('WM_RET_DESDE', '2026-12-01').strip()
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
    """Lleva a 501.01.001 un residuo de hasta $1.00 de la 205.06.003. Una linea
    intacta no es un residuo: no se ha conciliado con nada."""
    lineas = odoo.execute_kw('account.move.line', 'read', [ids], {
        'fields': ['amount_residual', 'reconciled', 'debit', 'credit']})
    abiertas = [l for l in lineas if not l['reconciled'] and abs(a_float(l['amount_residual'])) > 0.005
                and abs(a_float(l['amount_residual'])) < a_float(l['debit']) + a_float(l['credit']) - 0.005]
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
    """AUTORET de un retorno y conciliacion de su 205.06.003. Devuelve (texto, saldo que
    le queda abierto). Se puede repetir: el asiento se adopta por su ref y solo se
    concilia lo abierto."""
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
    if mias and contra:
        conciliar(odoo, mias + contra)
    # Tambien si no habia que conciliar: el corte pudo ser justo antes de este paso.
    centavos = cerrar_centavos(odoo, cfg, mias + contra, retorno, so, fecha) \
        if contra_factura and mias + contra else 0.0
    saldo = round(sum(a_float(l['amount_residual']) for l in odoo.execute_kw(
        'account.move.line', 'read', [mias], {'fields': ['amount_residual']})), 2) if mias else 0.0
    if saldo > 0.005:
        return f"{total:,.2f} reclasificado; la {ACCOUNT_MERC_NO_ENVIADA} queda abierta por {saldo:,.2f}", saldo
    return (f"{total:,.2f} reclasificado contra {'la factura' if contra_factura else 'el retorno'}"
            f"{f'; {centavos:+.2f} a {ACCOUNT_COSTO_VENTA}' if centavos else ''}"), 0.0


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


def por_reconciliar(odoo, cfg, hechos):
    """AUTORET publicados con algo abierto en la 205.06.003, y AUTORETAJ sin
    conciliar: se quedaron a medias. Devuelve los nombres de los retornos."""
    refs = [p + r for r in hechos for p in (RET_PREFIX, AJ_PREFIX)]
    return {l['ref'].split(':', 1)[1] for l in sr(odoo, 'account.move.line', [
        ('move_id.ref', 'in', refs), ('account_id', '=', cfg['205']), ('reconciled', '=', False),
        ('parent_state', '=', 'posted')], ['ref'])} if refs else set()


def con_residuo(odoo, cfg, so, retorno):
    """True si el AUTORET quedo conciliado y falta el asiento de centavos: el saldo
    abierto esta del lado de la factura."""
    if sr(odoo, 'account.move', [('ref', '=', AJ_PREFIX + retorno), ('state', '=', 'posted')], ['id'], limit=1):
        return False
    mias = sr(odoo, 'account.move.line', [('move_id.ref', '=', RET_PREFIX + retorno),
                                          ('account_id', '=', cfg['205'])], ['matched_credit_ids'])
    parciales = [p for l in mias for p in l['matched_credit_ids']]
    if not parciales:
        return False
    contra = [p['credit_move_id'][0] for p in sr(odoo, 'account.partial.reconcile', [('id', 'in', parciales)],
                                                 ['credit_move_id'])]
    return any(0.005 < abs(a_float(l['amount_residual'])) <= TOLERANCIA_CENTAVOS for l in sr(
        odoo, 'account.move.line', [('id', 'in', contra), ('reconciled', '=', False)], ['amount_residual']))


def so_con_retorno(odoo):
    """{SO: pedido} del equipo Walmart con un retorno hecho desde RET_DESDE.
    date_done esta en UTC: el dia de CDMX empieza a las 06:00."""
    ids = {p['sale_id'][0] for p in sr(odoo, 'stock.picking', [
        ('sale_id.team_id', '=', get_team_walmart(odoo)), ('state', '=', 'done'),
        ('location_id.usage', '=', 'customer'), ('date_done', '>=', f'{RET_DESDE} 06:00:00')], ['sale_id'])}
    return {s['name']: s['channel_order_reference'] or '' for s in sr(
        odoo, 'sale.order', [('id', 'in', list(ids))], ['name', 'channel_order_reference'])} if ids else {}


def despachos_sin_facturar(odoo, filas, hoy):
    """Devoluciones sin NC, pasado el plazo, cuyo producto salio y regreso en Odoo y
    cuya SO no tiene ninguna factura publicada."""
    viejas = {}
    for f in filas:
        if (hoy - f['fecha']).days > DIAS_SIN_FACTURA:
            viejas.setdefault(f['so'], []).append(f)
    salida = []
    for nombres in lotes(sorted(viejas), 200):
        sos = {s['id']: s for s in sr(odoo, 'sale.order', [('name', 'in', nombres)], ['name', 'invoice_ids'])}
        regresaron = {p['sale_id'][0] for p in sr(odoo, 'stock.picking', [
            ('sale_id', 'in', list(sos)), ('state', '=', 'done'), ('location_id.usage', '=', 'customer')], ['sale_id'])}
        # Por la liga con la SO (la unica que ve una global), por origen y por ref.
        facturas = sr(odoo, 'account.move', [
            ('move_type', '=', 'out_invoice'), ('state', '=', 'posted'), '|', '|',
            ('id', 'in', [i for s in sos.values() for i in s['invoice_ids']]), ('invoice_origin', 'in', nombres),
            ('ref', 'in', ['AUTOINV:' + n for n in nombres])], ['invoice_origin', 'ref'])
        ids = {m['id'] for m in facturas}
        textos = {m['invoice_origin'] for m in facturas} | {(m['ref'] or '').replace('AUTOINV:', '') for m in facturas}
        for s in sos.values():
            if s['id'] in regresaron and s['name'] not in textos and not ids & set(s['invoice_ids']):
                salida += [{'causa': 'DESPACHO_SIN_FACTURAR', 'so': f['so'], 'pedido': f['pedido'], 'nc': '',
                            'retorno': '', 'fecha': str(f['fecha'])[:10], 'importe': a_float(f['importe']),
                            'dias': (hoy - f['fecha']).days} for f in viejas[s['name']]]
    return salida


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
        WHERE marketplace = %s AND odoo_refund_id IS NULL AND odoo_so_name IS NOT NULL""",
                       (MARKETPLACE,))
    db.close()
    hoy = ahora_cdmx()
    if ORDER_IDS:
        filas = [f for f in filas if f['pedido'] in ORDER_IDS]
        sin_factura = [f for f in sin_factura if f['pedido'] in ORDER_IDS]
    odoo = OdooModelProxy()
    pendientes = despachos_sin_facturar(odoo, sin_factura, hoy)
    por_so = {}
    for f in filas:
        por_so.setdefault(f['so'], []).append(f)
    sin_nc = {so for so, pedido in so_con_retorno(odoo).items()
              if so not in por_so and (not ORDER_IDS or pedido in ORDER_IDS)}
    por_so.update({so: [] for so in sin_nc})
    log.info(f"{len(filas)} NC tipo B | {len(sin_nc)} SO con retorno desde {RET_DESDE} y sin NC | "
             f"{len(pendientes)} despacho(s) sin facturar{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")
    if not por_so:
        escribir_pendientes(pendientes)
        return

    venta = sr(odoo, 'res.company', [], ['sale_lock_date'], limit=1)[0]['sale_lock_date']
    cierre = max(fecha_bloqueo(odoo), str(venta or ''))
    cfg = {'205': get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA), '107': get_account_id(odoo, ACCOUNT_DEV_TRANSITO),
           '501': get_account_id(odoo, ACCOUNT_COSTO_VENTA),
           'diario': odoo.execute_kw('account.journal', 'search', [[('code', '=', DIARIO_MISC)]], {'limit': 1})[0]}

    acumulado, errores = {}, []

    def sumar(clave, importe=0.0):
        acc = acumulado.setdefault(clave, [0, 0.0])
        acc[0] += 1
        acc[1] += importe

    for nombres in lotes(sorted(por_so), 200):
        for so in sr(odoo, 'sale.order', [('name', 'in', nombres)], ['name', 'partner_id', 'channel_order_reference',
                                                                         'invoice_ids']):
            nc = ', '.join(sorted(f['nc'] or '' for f in por_so[so['name']]))
            base = {'so': so['name'], 'pedido': so['channel_order_reference'] or '', 'nc': nc}
            try:
                retornos = sr(odoo, 'stock.picking', [('sale_id', '=', so['id']), ('state', '=', 'done'),
                                                      ('location_id.usage', '=', 'customer')], ['name', 'date_done'])
                if so['name'] in sin_nc:
                    retornos = [p for p in retornos if str(p['date_done']) >= f'{RET_DESDE} 06:00:00']
                    if not any(f['state'] == 'posted' for f in facturas_existentes(
                            odoo, so['name'], so, con_devoluciones=True)):
                        for p in retornos:
                            pendientes.append(dict(base, causa='ESPERA_FACTURA', retorno=p['name'], importe='',
                                                   fecha=str(p['date_done'])[:10], dias=''))
                            sumar('ESPERA_FACTURA')
                        continue
                hechos = {m['ref'] for m in sr(odoo, 'account.move', [
                    ('ref', 'in', [RET_PREFIX + p['name'] for p in retornos]), ('state', '=', 'posted')], ['ref'])} \
                    if retornos else set()
                a_medias = por_reconciliar(odoo, cfg, [r.split(':', 1)[1] for r in hechos])
                for p in retornos:
                    hecho = RET_PREFIX + p['name'] in hechos
                    if hecho and p['name'] not in a_medias and not con_residuo(odoo, cfg, so, p['name']):
                        continue
                    lineas = sr(odoo, 'account.move.line', [
                        ('account_id', '=', cfg['205']), ('credit', '>', 0), ('parent_state', '=', 'posted'),
                        ('product_id', '!=', False), ('move_id.stock_move_id.picking_id', '=', p['id'])],
                        ['id', 'product_id', 'credit', 'amount_residual', 'reconciled', 'date'], order='id')
                    importe = round(sum(a_float(l['credit']) for l in lineas), 2)
                    causa = (None if hecho and lineas else 'SIN_VALUACION' if not lineas else 'PERIODO_CERRADO'
                             if cierre and max(str(l['date']) for l in lineas) <= cierre else None)
                    if causa:
                        pendientes.append(dict(base, causa=causa, retorno=p['name'], fecha=str(p['date_done'])[:10],
                                               importe=importe, dias=''))
                        sumar(causa, importe)
                        continue
                    texto, abierto = ('RECLASIFICARIA', 0.0) if DRY_RUN else reclasificar(
                        odoo, cfg, so, p['name'], lineas)
                    if abierto:
                        causa = 'AUTORET_SIN_CONTRAPARTIDA'
                        pendientes.append(dict(base, causa=causa, retorno=p['name'], fecha=str(p['date_done'])[:10],
                                               importe=abierto, dias=''))
                        sumar(causa, abierto)
                    sumar('retornos retomados' if hecho else 'retornos reclasificados', importe)
                    log.info(f"{so['name']} {p['name']}: {texto} ({importe:,.2f})")
                if so['name'] in sin_nc:
                    abierto = round(sum(-a_float(l['amount_residual']) for l in sr(odoo, 'account.move.line', [
                        ('move_id.ref', 'in', [RET_PREFIX + p['name'] for p in retornos]),
                        ('account_id', '=', cfg['107']), ('reconciled', '=', False),
                        ('parent_state', '=', 'posted')], ['amount_residual'])), 2)
                    if abierto > 0.005:
                        pendientes.append(dict(base, causa='RETORNO_SIN_NC', importe=abierto, dias='',
                                               retorno=', '.join(p['name'] for p in retornos),
                                               fecha=max(str(p['date_done'])[:10] for p in retornos)))
                        sumar('RETORNO_SIN_NC', abierto)
                    continue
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
