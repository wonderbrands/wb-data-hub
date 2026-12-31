"""
_wm_nc_common.py
----------------
Lo que comparten los scripts de notas de credito (NC) de Walmart 3P (01 a 05).
La conexion, el conmutador WM_ENTORNO y las funciones de Odoo son los de
facturacion (billing_processes/walmart/_wm_common.py): aqui solo va lo propio
de las NC.

Tabla: finance.mkp_refunds_{staging|prod}, la misma de Amazon, con
marketplace = 'WALMART'. Una fila por PIEZA devuelta (linea de la devolucion):
Walmart siempre devuelve lineas de 1 pieza y factura una pieza por CFDI, asi
cada NC toca una sola factura.
    mkp_order_id          pedido de Walmart
    ml_claim_id           numero de devolucion (o CANCELADA)
    mp_refund_id          linea de la devolucion
    source_event          WM_RETURN | ORDER_CANCELLED
    ml_money_taken_date   fecha en que Walmart completo la devolucion

ESTADOS
    DETECTED              la dejo 01; falta clasificar
    CLASSIFIED            tipo asignado; la toma 03
    PROCESSING            tomada por una corrida de 03
    NC_POR_COMPLETAR      la red se corto mientras se escribia en Odoo: la NC puede
                          existir a medias. 03 la busca por ref y la termina al
                          empezar la siguiente corrida (72 h para timbrar)
    NO_SO                 sin SO en Odoo 18. Nunca creamos la SO
    NO_INVOICE            la SO no tiene factura publicada (o sin CFDI)
    ON_HOLD               retenida; error_log empieza con la causa
    ODOO_NC_POSTED        NC publicada, sin conciliar
    NC_APPLIED_INVOICE    NC conciliada con su factura (venta que no se cobro)
    NC_PAYMENT_REVERSED   NC conciliada con el reverso del cobro
    ERROR                 fallo de Odoo. Para reintentar: pasarla a CLASSIFIED
"""

import os
import sys

_dir = os.path.dirname(os.path.abspath(__file__))
for _p in (_dir, os.path.normpath(os.path.join(_dir, '..', '..', 'billing_processes', 'walmart'))):
    if os.path.exists(os.path.join(_p, '_wm_common.py')):
        if _p not in sys.path:
            sys.path.append(_p)
        break

from _wm_common import ENTORNO  # noqa: E402

TBL_REFUNDS = f'finance.mkp_refunds_{ENTORNO}'
NC_PREFIX = 'AUTONC:'
EVENTO_DEVOLUCION, EVENTO_CANCELADA = 'WM_RETURN', 'ORDER_CANCELLED'

# true = lee y reporta; no escribe en MySQL ni en Odoo.
DRY_RUN = os.getenv('WM_NC_DRY_RUN', 'false').lower().strip() in ('1', 'true', 'si')
# Devoluciones que se registran y devoluciones que se emiten (por la fecha en
# que Walmart las completo). Lo anterior a EMITIR_DESDE queda en la tabla y no
# se emite hasta que Finanzas cierre la auditoria de 2026.
MINAR_DESDE = os.getenv('WM_NC_MINAR_DESDE', '2026-04-01').strip()
EMITIR_DESDE = os.getenv('WM_NC_EMITIR_DESDE', '2026-12-01').strip()
ORDER_IDS = [o.strip() for o in os.getenv('WM_NC_ORDER_IDS', '').split(',') if o.strip()]

# Cuentas que en Walmart llevan la CxC de una factura: la de Walmart y, en las
# globales de 2026, CLIENTES NACIONALES. La NC va en la cuenta de su factura.
ACCOUNT_CXC_NACIONALES = '105.01.001'
ACCOUNT_DEV_TRANSITO = '107.06.001'
ACCOUNT_COSTO_VENTA = '501.01.001'

# Finanzas, 30-dic-2026. Ventas cuya NC la emite alguien mas: el flujo no las toca.
NC_DE_OTROS = {
    'SO10094841': 'NC_DE_WALMART: Walmart ya timbro FE-1 a FE-5 (20-jul); se importan en WMNC, no se emiten otras',
    'SO10250722': 'NC_DE_FINANZAS: Finanzas corrige la factura (FI-3679) y emite su NC',
}
# NC que corrige una factura de mas y no una devolucion: {NC: factura que corrige}.
# Ni la NC ni esa factura cuentan para la devolucion de la SO.
# SO10437090: el cierre fiscal facturo una pieza que la SO no tiene.
NC_CORRECCION = {'RDEV/2026/03697': 'INV/2026/333123'}
# Pedido partido en dos SO que la orden de compra no distingue: la SO de la devolucion.
SO_DE_PEDIDO = {'600000142740216': 'SO10405370'}

REEVALUABLES = ('DETECTED', 'NO_SO', 'NO_INVOICE', 'ON_HOLD', 'CLASSIFIED')


def leer(db, sql, params=()):
    cur = db.cursor(dictionary=True)
    cur.execute(sql, tuple(params))
    filas = cur.fetchall()
    cur.close()
    return filas


def leer_en_lotes(db, sql, valores, extra=(), lote=500):
    """Ejecuta sql, con un {marcas} para el IN, por lotes de valores."""
    filas, valores = [], sorted(v for v in valores if v)
    for i in range(0, len(valores), lote):
        parte = valores[i:i + lote]
        filas += leer(db, sql.format(marcas=','.join(['%s'] * len(parte))), list(extra) + parte)
    return filas


def fecha_bloqueo(odoo):
    """Ultimo dia bloqueado de la contabilidad ('' si no hay). Con una fecha
    bloqueada Odoo no rechaza el asiento: lo registra con fecha de hoy."""
    campos = ['fiscalyear_lock_date', 'tax_lock_date', 'hard_lock_date']
    c = odoo.execute_kw('res.company', 'search_read', [[]], {'fields': campos, 'limit': 1})[0]
    return max(str(c[x] or '') for x in campos)


def causa_corta(causa):
    return (causa or '').split(':')[0].strip()


def resumen_por_clave(log, titulo, acumulado):
    """acumulado = {clave: [n, importe]}"""
    if not acumulado:
        return
    log.info('')
    log.info(titulo)
    for clave, (n, importe) in sorted(acumulado.items(), key=lambda z: str(z[0])):
        texto = ' / '.join(str(c) for c in clave) if isinstance(clave, tuple) else str(clave)
        log.info(f"  {texto:<58}{n:>5}{importe:>16,.2f}")
