"""06b - Reclasifica el costo de las facturas trasladadas a WALM (uso unico, solo test/).

Por que existe: 06 regresa la factura a borrador y la vuelve a publicar. Al publicar,
Odoo regenera las lineas de costo (cogs) con la cuenta puente vigente del producto,
205.06.003. Las facturas de abril a septiembre tenian el costo en 107.05.001 (la
configuracion de entonces), conciliado con la valuacion de su salida de almacen, que
sigue en 107.05.001. Tras el traslado el costo queda en 205.06.003 sin conciliar y la
salida en 107.05.001 abierta. El costo (501.01.001) no cambia: solo la cuenta puente.

Que hace: un asiento por mes en el diario de ajustes, fechado el ultimo dia del mes de
las facturas, con dos lineas por factura:
    cargo 205.06.003  -> se concilia con la linea de costo de la factura
    abono 107.05.001  -> se concilia con la valuacion abierta de la salida de la SO
Si Odoo ademas recalculo el importe del costo y 06 guardo el original (columna
costo_antes, desde el 14-dic), el abono a 107.05.001 es por el original y la
diferencia va a 501.01.001. El resultado neto es el mismo que tenia la factura antes
del traslado.

Solo toca facturas de WALM que vengan en el CSV de 06 (estado TRASLADADA o REVISAR)
y cuya linea de costo en 205.06.003 siga sin conciliar. Si la SO ya tiene la salida en
205.06.003, no hace asiento: concilia directo (conciliar_salida). Volver a correrlo es
seguro: lo ya conciliado se salta.

Uso:
    python 06b_corregir_cogs_traslado.py --csv finanzas/traslado_walm_2026-04_prod_....csv [--aplicar]
"""
import os
import sys
import csv
import json
import argparse
from datetime import date, datetime, timedelta

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _wm_common import (configurar_log, log, banner, validar_entorno, OdooModelProxy,
                        OdooWriteUncertain, ejecutar_sin_retorno, get_account_id, postear_chatter,
                        conciliar_salida, a_float, ENTORNO, JOURNAL_WALMART_CODE,
                        ACCOUNT_MERC_NO_ENVIADA)

CUENTA_ANTERIOR = os.getenv('WM_COGS_CUENTA_ANTERIOR', '107.05.001').strip()
CUENTA_COSTO = os.getenv('WM_COGS_CUENTA_COSTO', '501.01.001').strip()
JOURNAL_AJUSTES = os.getenv('WM_JOURNAL_AJUSTES', '').strip()
PREFIJO_REF = 'WALM-COGS-TRASLADO:'
CARPETA = os.path.join(_dir, 'finanzas')
CAMPOS = ['id', 'product_id', 'balance', 'amount_residual', 'reconciled', 'partner_id']


def fin_de_mes(fecha):
    d = date.fromisoformat(str(fecha)[:10])
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def revisar(odoo, nombre, c205, c107, diario_walm):
    """Devuelve dict con lo que hay que hacer con una factura, o None si no aplica."""
    inv = odoo.execute_kw('account.move', 'search_read',
                          [[('name', '=', nombre), ('move_type', '=', 'out_invoice'),
                            ('journal_id', '=', diario_walm), ('state', '=', 'posted')]],
                          {'fields': ['id', 'name', 'invoice_origin', 'invoice_date', 'partner_id']})
    if not inv:
        return {'estado': 'NO_ENCONTRADA', 'detalle': f"{nombre} no esta publicada en {JOURNAL_WALMART_CODE}"}
    inv = inv[0]
    costo = odoo.execute_kw('account.move.line', 'search_read',
                            [[('move_id', '=', inv['id']), ('account_id', '=', c205),
                              ('display_type', '=', 'cogs')]], {'fields': CAMPOS})
    abiertas = [l for l in costo if not l['reconciled']]
    base = {'factura': inv['name'], 'inv_id': inv['id'], 'so': inv['invoice_origin'],
            'fecha': inv['invoice_date'], 'partner_id': inv['partner_id'][0] if inv['partner_id'] else False,
            'lineas_costo': [l['id'] for l in abiertas], 'costo': abiertas,
            'importe': round(-sum(a_float(l['amount_residual']) for l in abiertas), 2)}
    if not costo:
        return dict(base, estado='SIN_COSTO', detalle='la factura no tiene linea de costo en la 205.06.003')
    if not abiertas:
        return dict(base, estado='YA_CONCILIADA', detalle='')
    so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', inv['invoice_origin'])]],
                         {'fields': ['id', 'name']})
    if not so:
        return dict(base, estado='SIN_SO', detalle='')
    base['so_rec'] = so[0]
    dominio = [('parent_state', '=', 'posted'), ('reconciled', '=', False), ('balance', '>', 0),
               ('move_id.stock_move_id.sale_line_id.order_id', '=', so[0]['id'])]
    salida_205 = odoo.execute_kw('account.move.line', 'search_read', [dominio + [('account_id', '=', c205)]],
                                 {'fields': CAMPOS})
    salida_107 = odoo.execute_kw('account.move.line', 'search_read', [dominio + [('account_id', '=', c107)]],
                                 {'fields': CAMPOS})
    base['salidas_107'] = [l['id'] for l in salida_107]
    base['salidas_107_rec'] = salida_107
    abierto_107 = round(sum(a_float(l['amount_residual']) for l in salida_107), 2)
    if salida_205 and not salida_107:
        return dict(base, estado='CONCILIAR_DIRECTO', detalle='la salida ya esta en la 205.06.003')
    if not salida_107:
        return dict(base, estado='SIN_SALIDA_ABIERTA',
                    detalle=f"sin valuacion abierta en {CUENTA_ANTERIOR}; se reclasifica sin conciliar ese lado")
    return dict(base, estado='RECLASIFICAR',
                detalle=f"costo {base['importe']:,.2f} | salida abierta en {CUENTA_ANTERIOR} {abierto_107:,.2f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--csv', required=True, help='CSV de 06 con las facturas trasladadas')
    ap.add_argument('--aplicar', action='store_true')
    args = ap.parse_args()
    configurar_log()
    banner(f"06b - COSTO DE LAS FACTURAS TRASLADADAS | {'APLICAR' if args.aplicar else 'SIMULACION'}")
    validar_entorno()
    odoo = OdooModelProxy(timeout=300)
    c205, c107 = get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA), get_account_id(odoo, CUENTA_ANTERIOR)
    diario_walm = odoo.execute_kw('account.journal', 'search', [[('code', '=', JOURNAL_WALMART_CODE)]])[0]
    diario = odoo.execute_kw('account.journal', 'search',
                             [[('code', '=', JOURNAL_AJUSTES)] if JOURNAL_AJUSTES else [('type', '=', 'general')]],
                             {'limit': 1})
    if not diario:
        raise Exception('No hay diario de ajustes.')
    nombre_diario = odoo.execute_kw('account.journal', 'read', [diario], {'fields': ['code', 'name']})[0]
    log.info(f"Diario de ajustes: {nombre_diario['code']} {nombre_diario['name']}")

    c501 = get_account_id(odoo, CUENTA_COSTO)
    with open(args.csv, encoding='utf-8-sig') as fh:
        origen = {r['nombre_nuevo']: r for r in csv.DictReader(fh) if r['estado'] in ('TRASLADADA', 'REVISAR')}
    filas = [revisar(odoo, n, c205, c107, diario_walm) for n in origen]
    for f in filas:
        # Foto del costo antes del traslado (06 la guarda desde el 14-dic; abril no la tiene).
        antes = json.loads(origen.get(f.get('factura'), {}).get('costo_antes') or '{}')
        f['costo_antes'] = {int(k): v[1] for k, v in antes.items() if v[0] == CUENTA_ANTERIOR}
        # Si el costo ya estaba en la 205.06.003 antes del traslado y no hay salida en la
        # 107.05.001, no hay nada que reclasificar (15-dic: FI-3321 y otras 3 se revirtieron).
        if f['estado'] == 'SIN_SALIDA_ABIERTA' and any(v[0] == ACCOUNT_MERC_NO_ENVIADA for v in antes.values()):
            f['estado'], f['detalle'] = 'SIN_CAMBIO', 'el costo ya estaba en la 205.06.003 y no hay salida en la 107.05.001'
    for f in filas:
        log.info(f"{f['factura'] if 'factura' in f else ''} {f.get('so', '')}: {f['estado']} {f['detalle']}")

    hacer = [f for f in filas if f['estado'] in ('RECLASIFICAR', 'SIN_SALIDA_ABIERTA')]
    directas = [f for f in filas if f['estado'] == 'CONCILIAR_DIRECTO']
    log.info(f"A reclasificar: {len(hacer)} (${sum(f['importe'] for f in hacer):,.2f}) | "
             f"conciliar directo: {len(directas)}")

    if args.aplicar:
        for f in directas:
            r = conciliar_salida(odoo, f['so_rec'], f['inv_id'], c205)
            f['estado'], f['detalle'] = f"DIRECTO_{r['estado']}", r['detalle']
        por_mes = {}
        for f in hacer:
            por_mes.setdefault(fin_de_mes(f['fecha']), []).append(f)
        for fin, grupo in sorted(por_mes.items()):
            ref = f"{PREFIJO_REF}{fin:%Y-%m}:{datetime.now():%Y%m%d%H%M%S}"
            # Un par de lineas por linea de costo (por producto), para conciliar cada
            # producto con su propia salida, como estaba antes del traslado.
            # Si Odoo tambien recalculo el importe del costo y 06 guardo el original,
            # la 107.05.001 se abona por el original y la diferencia regresa a 501.01.001:
            # el costo queda exactamente como estaba antes del traslado.
            lineas = []
            for f in grupo:
                f['pares'], f['dif_costo'], usados = [], 0.0, set()
                por_prod = {}
                for lc in f['costo']:
                    pid = lc['product_id'][0] if lc['product_id'] else 0
                    por_prod[pid] = round(por_prod.get(pid, 0.0) - a_float(lc['amount_residual']), 2)
                for n, lc in enumerate(f['costo'], 1):
                    imp = round(-a_float(lc['amount_residual']), 2)
                    pid = lc['product_id'][0] if lc['product_id'] else 0
                    dif = 0.0
                    if pid in f['costo_antes'] and pid not in usados:
                        dif = round(por_prod[pid] - f['costo_antes'][pid], 2)
                        usados.add(pid)
                    f['dif_costo'] = round(f['dif_costo'] + dif, 2)
                    prod = lc['product_id'][1][:60] if lc['product_id'] else ''
                    etiqueta = (f"Traslado WALM {f['factura']} {f['so']} #{n}: costo de {CUENTA_ANTERIOR} "
                                f"a {ACCOUNT_MERC_NO_ENVIADA} {prod}")
                    f['pares'].append((etiqueta, lc))
                    lineas += [(0, 0, {'account_id': c205, 'name': etiqueta, 'partner_id': f['partner_id'],
                                       'debit': imp, 'credit': 0.0}),
                               (0, 0, {'account_id': c107, 'name': etiqueta, 'partner_id': f['partner_id'],
                                       'debit': 0.0, 'credit': round(imp - dif, 2)})]
                    if abs(dif) >= 0.005:
                        lineas.append((0, 0, {'account_id': c501, 'partner_id': f['partner_id'],
                                              'name': f"{etiqueta}: Odoo recalculo el costo; se regresa al original",
                                              'debit': -dif if dif < 0 else 0.0, 'credit': dif if dif > 0 else 0.0}))
            try:
                move_id = odoo.execute_kw('account.move', 'create', [{
                    'move_type': 'entry', 'journal_id': diario[0], 'date': fin.isoformat(),
                    'ref': ref, 'line_ids': lineas}])
            except OdooWriteUncertain:
                ya = odoo.execute_kw('account.move', 'search', [[('ref', '=', ref)]])
                if not ya:
                    raise
                move_id = ya[0]
            odoo.execute_kw('account.move', 'action_post', [[move_id]])
            asiento = odoo.execute_kw('account.move', 'read', [[move_id]], {'fields': ['name']})[0]['name']
            log.info(f"Asiento {asiento} ({ref}) {fin}: {len(grupo)} factura(s), "
                     f"${sum(f['importe'] for f in grupo):,.2f}")
            nuevas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', move_id)]],
                                     {'fields': ['id', 'name', 'account_id']})
            for f in grupo:
                l205, l107 = [], []
                for etiqueta, lc in f['pares']:
                    a = [l['id'] for l in nuevas if l['name'] == etiqueta and l['account_id'][0] == c205]
                    b = [l['id'] for l in nuevas if l['name'] == etiqueta and l['account_id'][0] == c107]
                    l205 += a; l107 += b
                    ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', [lc['id']] + a)
                    prod = lc['product_id'][0] if lc['product_id'] else False
                    suyas = [s['id'] for s in f.get('salidas_107_rec', [])
                             if (s['product_id'][0] if s['product_id'] else False) == prod]
                    suyas = suyas or f.get('salidas_107', [])
                    vivas = odoo.execute_kw('account.move.line', 'search',
                                            [[('id', 'in', suyas), ('reconciled', '=', False)]]) if suyas else []
                    if vivas:
                        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', b + vivas)
                est = odoo.execute_kw('account.move.line', 'read', [f['lineas_costo'] + l205 + l107],
                                      {'fields': ['reconciled', 'amount_residual']})
                costo_ok = all(e['reconciled'] for e in est[:len(f['lineas_costo']) + len(l205)])
                resto_107 = round(sum(a_float(e['amount_residual']) for e in est[-len(l107):]), 2)
                f['asiento'] = asiento
                f['estado'] = 'RECLASIFICADA' if costo_ok else 'REVISAR'
                f['detalle'] = (f"costo conciliado; {CUENTA_ANTERIOR} sin conciliar {resto_107:,.2f}"
                                + (f"; costo regresado al original ({f['dif_costo']:+,.2f} a {CUENTA_COSTO})"
                                   if f['dif_costo'] else '')
                                if costo_ok else 'la linea de costo no quedo conciliada')
                postear_chatter(odoo, f['inv_id'], [
                    f"Costo reclasificado tras el traslado a {JOURNAL_WALMART_CODE} (06b_corregir_cogs_traslado.py, Data): "
                    f"al volver a publicar, Odoo paso el costo de {CUENTA_ANTERIOR} a {ACCOUNT_MERC_NO_ENVIADA}.",
                    f"Asiento {asiento}: cargo {ACCOUNT_MERC_NO_ENVIADA} / abono {CUENTA_ANTERIOR} por "
                    f"{f['importe']:,.2f}, conciliado con esta factura y con la salida de almacen de {f['so']}."])
                log.info(f"  {f['factura']}: {f['estado']} {f['detalle']}")

    os.makedirs(CARPETA, exist_ok=True)
    ruta = os.path.join(CARPETA, f"cogs_traslado_{ENTORNO}_{datetime.now():%Y%m%d_%H%M}"
                                 f"{'' if args.aplicar else '_simulacion'}.csv")
    campos = ['factura', 'so', 'fecha', 'importe', 'dif_costo', 'estado', 'detalle', 'asiento']
    with open(ruta, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=campos, extrasaction='ignore')
        w.writeheader()
        w.writerows(filas)
    from collections import Counter
    log.info(f"Resumen: {dict(Counter(f['estado'] for f in filas))}")
    log.info(f"CSV: {ruta}")


if __name__ == '__main__':
    main()
