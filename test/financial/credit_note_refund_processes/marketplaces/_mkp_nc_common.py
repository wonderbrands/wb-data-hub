"""
_mkp_nc_common.py
-----------------
Lo que comparten los scripts de notas de credito (NC) de TikTok y Coppel (01 a
05). La conexion, los conmutadores MKP y MKP_ENTORNO y las funciones de Odoo son
los de facturacion (billing_processes/marketplaces/_mkp_common.py): aqui solo va
lo propio de las NC.

Tabla: finance.mkp_refunds_{staging|prod}, la misma de Amazon y Walmart, con
marketplace = 'TIKTOK' o 'COPPEL'. Una fila por devolucion:
    mkp_order_id          orden del marketplace
    ml_claim_id           TikTok: return_id. Coppel: id del reembolso, el que da
                          Coppel en su API (no es un consecutivo nuestro): uno por
                          linea de la orden. order_refund_id agrupa varias lineas
                          y es un UUID que no cabe: va en raw_json y en el log de
                          Odoo. CANCELADA = orden cancelada
    source_event          MKP_REFUND | ORDER_CANCELLED
    refund_amount         lo que se le devolvio al cliente: producto + envio
    ml_money_taken_date   fecha de la devolucion, hora de CDMX

ESTADOS
    DETECTED              la dejo 01; falta clasificar
    CLASSIFIED            tipo asignado; la toma 03
    PROCESSING            tomada por una corrida de 03
    NC_POR_COMPLETAR      la red se corto mientras se escribia en Odoo: la NC puede
                          existir, incluso publicada y sin timbrar. 03 la termina
                          al empezar la siguiente corrida
    SIN_FACTURA_NI_NC     reembolso sin salida y sin factura: no lleva NC (F-76)
    NO_SO                 sin SO en Odoo 18. Nunca creamos la SO
    NO_INVOICE            la SO no tiene factura publicada con CFDI
    ON_HOLD               retenida; error_log empieza con la causa
    ODOO_NC_POSTED        NC publicada, sin conciliar
    NC_APPLIED_INVOICE    NC conciliada con su factura (venta que no se cobro)
    NC_PAYMENT_REVERSED   NC conciliada con el reverso del cobro
    ERROR                 fallo de Odoo. Para reintentar: pasarla a CLASSIFIED
"""

import os
import sys

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)
_facturacion = os.path.normpath(os.path.join(_dir, '..', '..', 'billing_processes', 'marketplaces'))
if _facturacion not in sys.path:
    sys.path.append(_facturacion)

from _mkp_common import ENTORNO, MKP, a_float  # noqa: E402

TBL_REFUNDS = f'finance.mkp_refunds_{ENTORNO}'
NC_PREFIX = 'AUTONC:'
EVENTO_REEMBOLSO, EVENTO_CANCELADA = 'MKP_REFUND', 'ORDER_CANCELLED'

# diario y puente: donde entra el cobro de cada canal y de donde sale su reverso.
# cupon: cuenta de la promocion que paga el marketplace.
NC = {
    'TIKTOK': {'equipo': 'Team_TikTok', 'diario_cobro': 'TTK', 'puente': '102.03.010', 'cupon': '403.01.004',
               'frescura': ('tiktok_returns', 'updated_at')},
    'COPPEL': {'equipo': 'Team_Coppel', 'diario_cobro': 'CPL', 'puente': '102.03.009', 'cupon': None,
               'frescura': ('coppel_refunds', 'updated_at')},
}
if MKP not in NC:
    raise Exception(f"MKP={MKP} no tiene notas de credito. Opciones: {', '.join(NC)}.")
CFG = NC[MKP]

# Por defecto solo lee y reporta. MKP_NC_DRY_RUN=0 escribe.
DRY_RUN = os.getenv('MKP_NC_DRY_RUN', '1').lower().strip() not in ('0', 'false', 'no')
# Devoluciones que se registran y devoluciones que se emiten, por su fecha. Lo
# anterior a EMITIR_DESDE queda en la tabla hasta que Finanzas autorice abrirlo.
MINAR_DESDE = os.getenv('MKP_NC_MINAR_DESDE', '').strip() or '2026-04-01'
EMITIR_DESDE = os.getenv('MKP_NC_EMITIR_DESDE', '').strip() or '2026-12-01'
ORDER_IDS = [o.strip() for o in os.getenv('MKP_NC_ORDER_IDS', '').split(',') if o.strip()]
REPORTE_DIR = os.getenv('MKP_NC_REPORTE_DIR', '').strip() or _dir

ACCOUNT_DEV_TRANSITO = '107.06.001'
ACCOUNT_COSTO_VENTA = '501.01.001'
ACCOUNT_REDONDEO = '704.23.001'
ACCOUNT_IVA_COBRADO = '208.01.001'
DIAS_AVISO = int(os.getenv('MKP_NC_DIAS_AVISO', '').strip() or '7')   # retenidas: aviso a Slack
TOLERANCIA = 1.00            # por documento (playbook F-84 y F-87)

REEVALUABLES = ('DETECTED', 'NO_SO', 'NO_INVOICE', 'ON_HOLD', 'CLASSIFIED', 'SIN_FACTURA_NI_NC')
CON_NC = ('ODOO_NC_POSTED', 'NC_APPLIED_INVOICE', 'NC_PAYMENT_REVERSED')


def leer(db, sql, params=()):
    cur = db.cursor(dictionary=True)
    cur.execute(sql, tuple(params))
    filas = cur.fetchall()
    cur.close()
    return filas


def leer_en_lotes(db, sql, valores, extra=(), lote=1000):
    """Ejecuta sql, con un {marcas} para el IN, por lotes de valores."""
    filas, valores = [], sorted({v for v in valores if v})
    for i in range(0, len(valores), lote):
        parte = valores[i:i + lote]
        filas += leer(db, sql.format(marcas=','.join(['%s'] * len(parte))), list(extra) + parte)
    return filas


def sr(odoo, modelo, dominio, campos, **kw):
    return odoo.execute_kw(modelo, 'search_read', [dominio], dict(fields=campos, **kw))


def lineas_incompletas(raw):
    """Motivo si el detalle por pieza de un reembolso no es confiable; None si lo es.
    Con el detalle a medias la NC saldria como bonificacion (C) o por menos."""
    lineas = raw.get('lineas') or []
    if not lineas:
        return 'el reembolso no trae el detalle de piezas'
    if any(l['entera'] is None for l in lineas):
        return 'falta el precio de venta de una pieza'
    suma = round(sum(a_float(l['importe']) for l in lineas), 2)
    if abs(suma - a_float(raw['producto'])) > 0.02:
        return f"las piezas suman {suma:,.2f} y el reembolso es de {a_float(raw['producto']):,.2f}"
    return None


def causa_corta(causa):
    return (causa or '').split(':')[0].strip()


def sumar(acumulado, clave, importe=0.0):
    acc = acumulado.setdefault(clave, [0, 0.0])
    acc[0] += 1
    acc[1] += a_float(importe)


def resumen_por_clave(log, titulo, acumulado):
    """acumulado = {clave: [n, importe]}"""
    if not acumulado:
        return
    log.info('')
    log.info(titulo)
    for clave, (n, importe) in sorted(acumulado.items(), key=lambda z: str(z[0])):
        texto = ' / '.join(str(c) for c in clave) if isinstance(clave, tuple) else str(clave)
        log.info(f"  {texto:<70}{n:>5}{importe:>16,.2f}")


def escribir_csv(log, nombre, columnas, filas):
    import csv
    from datetime import datetime
    salida = os.path.join(REPORTE_DIR, f"{nombre}_{MKP.lower()}_{datetime.now():%Y%m%d_%H%M%S}.csv")
    with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=columnas, extrasaction='ignore')
        w.writeheader()
        w.writerows(filas)
    log.info(f"Detalle ({len(filas)}): {salida}")


def mismo_sku(sku_odoo, sku_mkp):
    """El SKU del marketplace es el codigo del producto en Odoo. Excepciones:
    producto renombrado con -OLD, combo con prefijo ARCH- y paquetes con '#'
    (misma regla que Walmart)."""
    a, b = (sku_odoo or '').strip().upper(), (sku_mkp or '').strip().upper()
    base = b.split('#')[0].strip()
    return bool(b) and a in (b, f"{b}-OLD", f"ARCH-{b}", base, f"{base}-OLD", f"ARCH-{base}")


def sku_de_producto(producto):
    """[id, '[KH3PLGBL] Nombre'] -> 'KH3PLGBL'."""
    nombre = producto[1] if producto else ''
    return nombre[1:nombre.index(']')].strip().upper() if nombre.startswith('[') and ']' in nombre else None
