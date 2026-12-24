# ── Un solo uso: ligar a la línea de la SO las NC de MeLi que ya están en Odoo (F-101 de Finanzas) ──
# El 06 liga las NC nuevas cuando LIGAR_SO está encendido. Este script hace lo mismo con las que cargó antes (~15,800: ref MLNC:<UUID>,
# diarios MLNC y MLONC) y usa la MISMA regla (destinos_so del 06). Solo escribe sale_line_ids en las líneas de la NC: no
# toca el asiento, el costo, el nombre, la fecha ni la conciliación, y no regresa nada a borrador.
# Efecto en Odoo: la SO baja su cantidad facturada; las que no están canceladas pueden quedar "por facturar". El CSV
# trae ese efecto por NC ANTES de escribir ("SO queda por facturar").
#
# NO correr en real hasta que LIGAR_SO esté encendido en los flujos (Tech confirma antes el portal y "Crear factura").
# Cómo se corre (una tienda a la vez, ML_SELLER_ID = 25523702 | 160190870):
#   1. En seco (por defecto):  MAX_NC=0  -> CSV de todo el universo en finanzas/.
#   2. Piloto:                 MAX_NC=10 DRY_RUN=false CONFIRMAR_PROD=LIGAR  -> Finanzas revisa las 10 en Odoo.
#   3. Lotes:                  MAX_NC=2000 ...  Se puede cortar y repetir: solo toma NC sin ninguna línea ligada.
# Fuera del horario de las cadenas de MeLi (00, 06, 12 y 18 h) y de Oficiales (03, 09, 15 y 21 h).
import os
import sys
import csv
import logging
import importlib.util
from datetime import datetime

os.environ.setdefault("RUN_MODE", "orders")      # el 06 valida RUN_MODE al importarse; aquí no corre su main
os.environ.setdefault("ODOO_TARGET", "test")
_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("nc06", os.path.join(_HERE, "06_loader_ml_credit_notes.py"))
if os.environ["ODOO_TARGET"] == "test":
    os.environ.setdefault("NC_TABLE", "finance.mkp_credit_notes_staging")   # candado del 06 (aquí no se usa la tabla)
nc06 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nc06)

log = logging.getLogger(__name__)
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() != "false"
MAX_NC = int(os.getenv("MAX_NC", "10"))                    # NC por corrida; 0 = todas
DESDE, HASTA = os.getenv("DESDE", "2026-06-01"), os.getenv("HASTA", "2099-12-31")   # fecha de la NC
LOTE = 200
if nc06.ODOO_TARGET == "prod" and not DRY_RUN and os.getenv("CONFIRMAR_PROD") != "LIGAR":
    raise SystemExit("Escritura en producción: falta CONFIRMAR_PROD=LIGAR")
if nc06.ODOO_TARGET == "test" and ".dev.odoo.com" not in nc06.ODOO_URL:
    raise SystemExit(f"CANDADO: ODOO_TARGET=test pero la URL no es de pruebas ({nc06.ODOO_URL})")
COLS = ["NC", "Fecha", "Factura", "SO", "Estado SO", "Líneas", "SO queda por facturar", "Resultado"]


def por_movimiento(odoo, move_ids):
    out = {}
    for ln in odoo.read('account.move.line', [('move_id', 'in', move_ids), ('display_type', '=', 'product')],
                        ['move_id', *nc06.LIGA_CAMPOS], order='id'):
        out.setdefault(ln['move_id'][0], []).append(ln)
    return out


def main():
    odoo = nc06.Odoo()
    codigos = sorted({c for c, _ in nc06.CLASS_CONFIG.values()})
    diarios = odoo.call('account.journal', 'search', [('code', 'in', codigos)])
    envio = odoo.call('product.product', 'search', [('default_code', '=', 'C-ENVIO')], limit=1)
    envio = envio[0] if envio else False
    ncs = odoo.read('account.move', [('move_type', '=', 'out_refund'), ('state', '=', 'posted'), ('ref', '=like', nc06.PREFIX + '%'),
                                     ('journal_id', 'in', diarios), ('date', '>=', DESDE), ('date', '<=', HASTA),
                                     ('invoice_line_ids.sale_line_ids', '=', False)],
                    ['id', 'name', 'date', 'reversed_entry_id', 'invoice_origin'], order='date, id')
    log.info(f"=== Ligar NC históricas | {nc06.MKP_MARKETPLACE} {codigos} | {nc06.ODOO_URL} | {'EN SECO' if DRY_RUN else 'REAL'} | "
             f"candidatas {len(ncs)} | tope {MAX_NC or 'sin tope'} ===")
    counts, tomadas, saldo = {}, 0, {}   # saldo: unidades por acreditar por línea de venta, entre todas las NC de la corrida
    path = os.path.join(_HERE, "finanzas", f"Ligar_NC_SO_{'seco_' if DRY_RUN else ''}{nc06.MKP_MARKETPLACE}_{datetime.now():%Y-%m-%d_%H%M%S}.csv")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        for i in range(0, len(ncs), LOTE):
            if MAX_NC and tomadas >= MAX_NC:
                break
            lote = ncs[i:i + LOTE]
            lineas = por_movimiento(odoo, [n['id'] for n in lote] + [n['reversed_entry_id'][0] for n in lote if n['reversed_entry_id']])
            nuevas = nc06.saldo_so(odoo, [ln for ls in lineas.values() for ln in ls])
            saldo.update({k: v for k, v in nuevas.items() if k not in saldo})
            planes = []
            for nc in lote:
                nc_lines = lineas.get(nc['id'], [])
                inv_lines = lineas.get(nc['reversed_entry_id'][0], []) if nc['reversed_entry_id'] else []
                if any(ln['sale_line_ids'] for ln in nc_lines):
                    planes.append((nc, nc_lines, {}, "YA_LIGADA"))
                elif not any(ln['sale_line_ids'] for ln in inv_lines):
                    planes.append((nc, nc_lines, {}, "FACTURA_SIN_LIGA"))   # F1 de refactura: se carga así a propósito
                else:
                    dest = nc06.destinos_so(nc_lines, inv_lines, envio, saldo)
                    planes.append((nc, nc_lines, dest, "POR_LIGAR" if dest else "SIN_UNIDADES"))   # otras NC de la SO ya usaron lo facturado
            ids = sorted({x for _, _, d, _ in planes for x in d.values()})
            sol = {s['id']: s for s in odoo.read('sale.order.line', [('id', 'in', ids)], ['id', 'order_id', 'product_uom_qty', 'qty_invoiced', 'state'])} if ids else {}
            for nc, nc_lines, dest, res in planes:
                if res == "YA_LIGADA":
                    continue
                if MAX_NC and tomadas >= MAX_NC:
                    break
                tomadas += 1 if dest else 0   # las que no se pueden ligar no gastan el tope: saldrían primero en cada corrida
                cant = {ln['id']: ln['quantity'] for ln in nc_lines}
                baja = {}
                for ln_id, s in dest.items():
                    baja[s] = baja.get(s, 0) + cant[ln_id]
                reabre = any(sol[s]['state'] in ('sale', 'done') and sol[s]['qty_invoiced'] - q < sol[s]['product_uom_qty'] for s, q in baja.items() if s in sol)
                if dest and not DRY_RUN:
                    try:
                        for ln_id, s in dest.items():
                            odoo.call('account.move.line', 'write', [ln_id], {'sale_line_ids': [(4, s)]})
                        res = "LIGADA"
                    except Exception as e:   # sigue con la siguiente; repetir la corrida la retoma
                        res = f"ERROR: {str(e)[:200]}"
                counts[res.split(':')[0]] = counts.get(res.split(':')[0], 0) + 1
                if reabre:
                    counts['SO por facturar'] = counts.get('SO por facturar', 0) + 1
                w.writerow({"NC": nc['name'], "Fecha": nc['date'], "Factura": nc['reversed_entry_id'][1] if nc['reversed_entry_id'] else '',
                            "SO": nc['invoice_origin'], "Estado SO": next((sol[s]['state'] for s in baja if s in sol), ''),
                            "Líneas": f"{len(dest)}/{len(nc_lines)}", "SO queda por facturar": 'Sí' if reabre else 'No', "Resultado": res})
            f.flush()
    log.info(f"=== Resumen: {tomadas} NC por ligar o ligadas | {counts} | CSV: {path} ===")
    return counts


if __name__ == "__main__":
    main()
