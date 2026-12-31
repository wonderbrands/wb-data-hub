"""
48_lote3_nc_parciales.py -- Lote 3: NC de 6 ventas con reembolso parcial que 47
--parciales factura por la venta completa ($2,432.46). Reutiliza 32 completo
(revalidacion, creacion, conciliacion y timbrado); aqui solo se arma el plan con las
facturas nuevas. Corre despues de timbrar la global (40): sin UUID en la factura, 32
no emite.

SO10258808 y SO10259128 no van aqui: su NC la emite el flujo de NC, que ya tiene esos
reembolsos en NO_INVOICE.

Visto bueno de Finanzas: Jero, 30-dic, punto 1. SO10146630 va por $304.02 (no 277.44):
lo que Amazon desconto, $262.09 + $41.93 de IVA; esa promocion la pagamos nosotros.

Uso:
    & $py 48_lote3_nc_parciales.py                          # simulacion
    & $py 48_lote3_nc_parciales.py --aplicar --limite 1
    & $py 48_lote3_nc_parciales.py --aplicar
"""
import importlib.util
import os
import sys

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _dir)

REEMBOLSOS = {'SO10000784': 749.50, 'SO10001514': 121.00, 'SO10141450': 259.90, 'SO10145336': 303.84,
              'SO10146630': 304.02, 'SO10146698': 694.20}

if '--resto' in sys.argv or '--entrada' in sys.argv:
    sys.exit('48 no usa --resto ni --entrada')
spec = importlib.util.spec_from_file_location('n32', os.path.join(_dir, '32_lote2_nc.py'))
n32 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n32)


def cargar_plan():
    """{factura: [fila]} con las facturas que creo 47 --parciales --aplicar."""
    facturas = {}
    for ruta in n32.B.archivos_salida(f'lote3_global_b_{n32.ENTORNO}_aplicar', 'csv'):
        for r in n32.B.leer_csv(ruta):
            if r.get('resultado') == 'FACTURADA' and r['so'] in REEMBOLSOS:
                facturas[r['so']] = r
    faltan = sorted(set(REEMBOLSOS) - set(facturas))
    if faltan:
        n32.log.warning(f"Sin factura todavia (correr 47 --parciales --aplicar y 40): {', '.join(faltan)}")
    plan = {}
    for so, r in sorted(facturas.items()):
        if n32.SOLO and r['factura'] not in n32.SOLO:
            continue
        plan[r['factura']] = [{'documento': r['factura'], 'doc_odoo': '18', 'grupo': 'individual', 'doc_uuid': '',
                               'orden_amazon': r['orden_amazon'], 'so': so, 'lote_base': '2. reembolso parcial',
                               'importe_accion': REEMBOLSOS[so]}]
    docs = sorted(plan)[:n32.LIMITE] if n32.LIMITE is not None else sorted(plan)
    return {d: plan[d] for d in docs}


_lineas18 = n32.lineas_doc18


def lineas_doc18(odoo, doc, so_name):
    """La descripcion de 39 ya trae la orden y la SO, y 32 las vuelve a poner: se quitan."""
    lineas, problema = _lineas18(odoo, doc, so_name)
    for l in lineas or []:
        l['name'] = l['name'].split(' | Orden Amazon ')[0]
    return lineas, problema


n32.cargar_plan, n32.lineas_doc18 = cargar_plan, lineas_doc18

if __name__ == '__main__':
    n32.main()
