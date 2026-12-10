"""
26_envio_en_so.py -- USO UNICO. Inserta en la SO la linea de envio (C-ENVIO)
de las facturas de Amazon que la llevan suelta, y la liga a la factura.

Jero, 8-dic-2026, punto 8: "insertar la linea de envio en la SO y ligarla a
la factura, hacia adelante y para las 85 desde octubre. Coordinenlo con Will y
Demian". Hacia adelante lo hace 01 con AMZ_ENVIO_EN_SO=1. Este script cubre
las anteriores con la misma funcion (ligar_envio_a_so de 01):
  - si la SO ya trae una linea C-ENVIO sin facturar, liga la factura a esa;
  - si no, desbloquea la SO, crea la linea (mismo importe e impuesto que la
    factura), la marca entregada, la liga y vuelve a bloquear la SO.
El asiento de la factura no cambia.

NO CORRER EN PROD SIN EL OK DE TECH (Will y Demian): las SO son de Yuju.

Simulacion por defecto. --aplicar escribe. --limite N. --desde AAAA-MM-DD
(default 2026-10-01).
  $env:AMZ_ENTORNO='staging'; python 26_envio_en_so.py --aplicar --limite 3
Deja un CSV en lote_auditoria_nov/envio_en_so_<entorno>_<fecha>.csv
"""
import os
import sys
import csv
import importlib
import logging
from datetime import datetime

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(_dir)
amz = importlib.import_module('01_amz_billing')
from _amz_common import ENTORNO, OdooModelProxy, validar_entorno, get_amazon_team_ids  # noqa: E402

log = logging.getLogger('26_envio_en_so')
APLICAR = '--aplicar' in sys.argv
LIMITE = int(sys.argv[sys.argv.index('--limite') + 1]) if '--limite' in sys.argv else None
DESDE = sys.argv[sys.argv.index('--desde') + 1] if '--desde' in sys.argv else '2026-10-01'


def main():
    validar_entorno()
    log.info(f"26 | {ENTORNO} | {'APLICAR' if APLICAR else 'SIMULACION'} | desde {DESDE}")
    odoo = OdooModelProxy(timeout=300)
    producto = amz.cargar_catalogos(odoo).get('producto_envio')
    if not producto:
        raise Exception('No se encontro el producto C-ENVIO')
    equipos = get_amazon_team_ids(odoo)
    lineas = odoo.execute_kw('account.move.line', 'search_read',
                             [[('product_id', '=', producto), ('display_type', '=', 'product'),
                               ('sale_line_ids', '=', False), ('parent_state', '=', 'posted'),
                               ('move_id.move_type', '=', 'out_invoice'), ('date', '>=', DESDE),
                               ('move_id.team_id', 'in', equipos)]],
                             {'fields': ['move_id', 'price_total']})
    facturas = odoo.execute_kw('account.move', 'read', [list({l['move_id'][0] for l in lineas})],
                               {'fields': ['name', 'invoice_origin', 'invoice_date']}) if lineas else []
    total = {l['move_id'][0]: l['price_total'] for l in lineas}
    log.info(f"Facturas de Amazon con C-ENVIO sin ligar a la SO desde {DESDE}: {len(facturas)} "
             f"(${sum(total.values()):,.2f})")
    filas, hechos = [], 0
    for f in sorted(facturas, key=lambda x: (str(x['invoice_date']), x['name'])):
        fila = {'factura': f['name'], 'fecha': f['invoice_date'], 'so': f['invoice_origin'],
                'envio': round(total.get(f['id'], 0.0), 2)}
        so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', (f['invoice_origin'] or '').strip())]],
                             {'fields': ['id', 'state', 'locked', 'invoice_status']})
        if len(so) != 1:
            fila['estado'] = f"REVISAR: invoice_origin no es una sola SO ({f['invoice_origin']})"
        elif so[0]['state'] == 'cancel':
            fila['estado'] = 'OMITIDA: SO cancelada (la factura espera su NC tipo A)'
        elif not APLICAR or (LIMITE is not None and hechos >= LIMITE):
            fila['estado'] = f"SE_LIGARIA (SO {so[0]['state']}, bloqueada {so[0]['locked']})"
        else:
            try:
                sl, motivo = amz.ligar_envio_a_so(odoo, so[0]['id'], f['id'], producto)
                despues = odoo.execute_kw('sale.order', 'read', [[so[0]['id']]],
                                          {'fields': ['locked', 'invoice_status']})[0]
                fila['estado'] = (f"LIGADA linea {sl} | SO bloqueada {despues['locked']} "
                                  f"invoice_status {despues['invoice_status']}") if not motivo else f"REVISAR: {motivo}"
                hechos += 1
            except Exception as e:
                fila['estado'] = f"ERROR: {e}"
                log.error(f"{f['name']}: {e}")
        filas.append(fila)
    resumen = {}
    for x in filas:
        k = x['estado'].split(' ')[0].rstrip(':')
        resumen[k] = resumen.get(k, 0) + 1
    log.info(f"Resumen: {resumen}")
    os.makedirs(os.path.join(_dir, 'lote_auditoria_nov'), exist_ok=True)
    ruta = os.path.join(_dir, 'lote_auditoria_nov', f"envio_en_so_{ENTORNO}_{datetime.now():%Y%m%d_%H%M}.csv")
    with open(ruta, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=['factura', 'fecha', 'so', 'envio', 'estado'])
        w.writeheader()
        w.writerows(filas)
    log.info(f"CSV: {ruta}")
    return 1 if 'ERROR' in resumen else 0


if __name__ == '__main__':
    sys.exit(main())
