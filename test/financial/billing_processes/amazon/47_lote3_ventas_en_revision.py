"""
47_lote3_ventas_en_revision.py -- Lote 3, global B: factura las ventas cobradas que
39 dejo en REVISAR el 17-dic y que ya se resuelven con reglas de Finanzas (22 de 32,
$41,662.40). Reutiliza 39 completo (revalidacion, creacion, costo); aqui solo se
agregan estas reglas:

  EQUIVALENTE  15 SO de Odoo 15 cuyo SKU no existe en Odoo 18: el producto migrado
               ARCH-<SKU> (Jero, 22-dic: producto equivalente). Tabla de 32.
  ENVIO        2 ordenes en las que Amazon cobro un envio que la SO no trae: se
               agrega una linea C-ENVIO por la diferencia. En S00241 la SO trae el
               envio sin IVA: se factura con IVA y da lo cobrado.
  SO_DUPLICADA 1 orden con dos SO, una cancelada: se factura la viva.

  LINEAS       3 ordenes en las que la SO trae mas de lo que se vendio; se factura
               lo cobrado (Jero, 10-dic, punto 8):
               SO10072648: la pieza que salio y el envio (hay 2 lineas repetidas
               sin salida). SO10000766: el combo que salio (la otra linea vale
               $0.01). SO10070710: el producto baja $20.97 porque Amazon puso parte
               del precio como promocion; el envio, completo.

--parciales (Jero, 30-dic, punto 1): las 8 con reembolso parcial, por la
  venta completa ($28,301.30). La NC por lo reembolsado ($2,840.73) va aparte, despues
  de timbrar: SO10258808 y SO10259128 las emite el flujo de NC.

--devueltas (Jero, 30-dic, punto 1): SO10119983 y SO10162412 ($2,053.00). Salieron, se
  cobraron y regresaron al almacen sin que Amazon reembolsara. Van SIN costo: la salida
  y el retorno ya se conciliaron entre si y la pieza esta en inventario. SO10119983 esta
  cancelada en Odoo: sus lineas van sin ligar.

Las lineas de Odoo 15 (congelado desde el 16-abr) se guardan en
barrido_dic/lineas_odoo15_47.json la primera vez que se leen, para no depender de que
Odoo 15 responda el dia de aplicar.

No timbra: las facturas entran despues en una global (40).

Uso:
    & $py 47_lote3_ventas_en_revision.py                       # simulacion
    & $py 47_lote3_ventas_en_revision.py --aplicar --solo SO3994865
    & $py 47_lote3_ventas_en_revision.py --aplicar
    & $py 47_lote3_ventas_en_revision.py --parciales           # simulacion de las 8
    & $py 47_lote3_ventas_en_revision.py --devueltas           # simulacion de las 2
"""
import importlib.util
import json
import os
import sys

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _dir)

SKUS = ['TOPPER2M', 'KHLOUNGERLG-KIT2', '300163', 'PLUS2-AMZ', 'KING3000-AMZ']      # -> ARCH-<SKU>
SO_EQUIVALENTE = ['SO3994865', 'SO3995245', 'SO3995644', 'SO3998113', 'SO3999335', 'SO3999721', 'SO4001674',
                  'SO4002481', 'SO4002760', 'SO4008930', 'SO4019023', 'SO4049693', 'SO4092676', 'SO4093700',
                  'SO4104691']
ENVIO = {'SO4010847': 29.00, 'SO4011099': 29.00}
ENVIO_SIN_IVA = ['S00241']      # la SO trae el envio sin IVA; con el impuesto 14 da lo cobrado
DUPLICADA = {'SO10229924, SO10229995': 'SO10229924'}
SOLO_CON_SALIDA = ['SO10072648', 'SO10000766']      # lineas con salida, mas el envio
PROMO_AMAZON = {'SO10070710': 194.80}               # total del producto: 273.13 menos 78.33 de envio
# venta completa de las que tienen reembolso parcial
PARCIALES = {'SO10000784': 1499.00, 'SO10001514': 2420.04, 'SO10141450': 2599.00, 'SO10145336': 3125.06,
             'SO10146630': 3040.20, 'SO10146698': 3471.00, 'SO10258808': 6998.00, 'SO10259128': 5149.00}
DEVUELTAS = ['SO10119983', 'SO10162412']
ALCANCE = list(PARCIALES) if '--parciales' in sys.argv else DEVUELTAS if '--devueltas' in sys.argv else (
    SO_EQUIVALENTE + list(ENVIO) + ENVIO_SIN_IVA + list(DUPLICADA.values()) + SOLO_CON_SALIDA + list(PROMO_AMAZON))

if '--solo' not in sys.argv:
    sys.argv += ['--solo', ','.join(ALCANCE)]
elif set(sys.argv[sys.argv.index('--solo') + 1].split(',')) - set(ALCANCE):
    sys.exit('--solo solo admite las SO de este script')

spec = importlib.util.spec_from_file_location('g39', os.path.join(_dir, '39_lote3_global_b.py'))
g39 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g39)

_entrada, _lineas15, _elegir = g39.entrada_base, g39.lineas_so15, g39.elegir
_planear, _costo = g39.planear, g39.costo_de_salidas
actual = {}
RUTA_L15 = os.path.join(_dir, 'barrido_dic', 'lineas_odoo15_47.json')
L15 = json.load(open(RUTA_L15, encoding='utf-8')) if os.path.exists(RUTA_L15) else {}
if set(SO_EQUIVALENTE) | set(ENVIO) <= set(L15):
    g39.B.Odoo15Lectura = lambda: None


def entrada_base():
    filas = _entrada()
    for o in filas:
        o['so'] = DUPLICADA.get(o['so'], o['so'])
        o['importe'] = PARCIALES.get(o['so'], o['importe'])
    return filas


def lineas_so15(o15, odoo, so, prod18):
    if so in L15:
        return [dict(l) for l in L15[so]], None
    if not actual.get('equivalentes'):
        actual['equivalentes'] = {p['default_code'][5:]: p['id'] for p in odoo.execute_kw(
            'product.product', 'search_read', [[('default_code', 'in', [f'ARCH-{s}' for s in SKUS])]],
            {'fields': ['id', 'default_code'], 'context': {'active_test': False}})}
    prod18.update(actual['equivalentes'])
    lineas, motivo = _lineas15(o15, odoo, so, prod18)
    if lineas:
        L15[so] = [dict(l) for l in lineas]
        with open(RUTA_L15, 'w', encoding='utf-8') as fh:
            json.dump(L15, fh, ensure_ascii=False, indent=1)
    return lineas, motivo


def elegir(lineas, importe):
    if actual['o']['so'] in ENVIO_SIN_IVA:      # el total lo valida TOTAL_ESTIMADO y crear()
        return 'COMPLETA (envio con IVA)', [(l, l['qty']) for l in lineas]
    so = actual['o']['so']
    if so in SOLO_CON_SALIDA:
        lineas = [l for l in lineas if g39.CACHE['salidas'].get(l['sale_line_origen'])
                  or l['product_id'] == actual['cat']['envio']]
        return _elegir(lineas, importe)
    if so in PROMO_AMAZON:
        lineas = [dict(l) for l in lineas]
        prod = [l for l in lineas if l['product_id'] != actual['cat']['envio']]
        if len(prod) != 1 or prod[0]['qty'] != 1:
            return None, 'PROMO_AMAZON: se esperaba un solo producto por 1 pieza'
        prod[0].update(total=PROMO_AMAZON[so], price_unit=round(PROMO_AMAZON[so] / 1.16, 2), discount=0.0)
        return _elegir(lineas, importe)
    envio = ENVIO.get(so)
    if envio:
        completo = round(sum(l['total'] for l in lineas), 2)
        if abs(completo + envio - importe) > g39.TOL:
            return None, f"ENVIO_NO_CUADRA: SO {completo:,.2f} + envio {envio:,.2f} contra {importe:,.2f}"
        linea = {'product_id': actual['cat']['envio'], 'producto': 'C-ENVIO', 'qty': 1.0, 'discount': 0.0,
                 'name': 'Costo de envio cobrado por Amazon', 'price_unit': round(envio / 1.16, 2), 'total': envio,
                 'uom': False, 'sale_line': None, 'sale_line_origen': None}
        return 'COMPLETA + C-ENVIO', [(l, l['qty']) for l in lineas] + [(linea, 1.0)]
    return _elegir(lineas, importe)


def costo_de_salidas(odoo, elegidas, cuenta_gasto):
    """En las devueltas no hay costo, y solo si cada salida tiene su retorno hecho."""
    if actual['o']['so'] not in DEVUELTAS:
        return _costo(odoo, elegidas, cuenta_gasto)
    for l, _ in elegidas:
        salio = sum(m['quantity'] for m in g39.CACHE['salidas'][l['sale_line_origen']])
        volvio = sum(m['quantity'] for m in odoo.execute_kw(
            'stock.move', 'search_read', [[('sale_line_id', '=', l['sale_line_origen']), ('state', '=', 'done'),
                                           ('location_id.usage', '=', 'customer')]], {'fields': ['quantity']}))
        if not salio or salio != volvio:
            return None, f"RETORNO_NO_CUADRA: salieron {salio:g} y regresaron {volvio:g}"
    return 'SIN_COSTO', []


def planear(odoo, o15, A01, cat, o, prod18):
    actual.update(o=o, cat=cat)
    return _planear(odoo, o15, A01, cat, o, prod18)


g39.entrada_base, g39.lineas_so15, g39.elegir = entrada_base, lineas_so15, elegir
g39.planear, g39.costo_de_salidas = planear, costo_de_salidas
g39.entrada_yuju = lambda db, ya: ([], 0)

if __name__ == '__main__':
    g39.main()
