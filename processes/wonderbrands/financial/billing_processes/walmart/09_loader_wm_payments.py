"""
09_loader_wm_payments.py
------------------------
APLICACION DE COBROS DE WALMART EN ODOO

Toma las filas de finance.mkp_payments_* que dejo 08 y registra un pago por
factura en el diario WMT, con la fecha del corte de Walmart.

ASIENTOS (playbook de Finanzas 4.4)

  Normal           Dr 102.03.008   Cr 105.01.007
  Centavos         la diferencia, hasta $0.15 por documento, a 704.23.001
  Descuento de     Walmart le dio el descuento al cliente y a nosotros nos paga
  Walmart (F-91)   el precio completo. FI-4482:
                     Dr 102.03.008  1,599.00
                         Cr 105.01.007  1,359.16   total del CFDI
                         Cr 401.01.001    206.76   diferencia sin IVA
                         Cr 208.01.001     33.08   su IVA

  Cualquier otra diferencia NO se aplica: la fila queda en NO_CUADRA con su
  causa. O se explica el importe completo, o no se registra nada. Un pago parcial
  solo vale si faltan piezas u otras lineas por liberar (validar_importes).

IVA. Lo mueve Odoo al conciliar, segun el impuesto de la factura:
  - al cobro (209.01.001): Odoo crea el asiento CBMX que lo pasa a 208.01.001.
  - al facturar (las 5,456 de noviembre a publico general, F-119): no hay CBMX.
  09 no escribe ese traslado; comprueba que exista cuando toca y que no cuando no.

A QUE FACTURA VA EL DINERO
  La fila es de una linea del pedido. Va a los CFDI de Walmart ligados a esa
  linea (tabla de control) y, si no cubren todas sus piezas, a la factura a
  publico general de la SO. Nunca mas que el saldo.

CONTRA EL DOBLE COBRO
  1. Memo unico por corte, linea y factura: "WMT <corte> / <linea> / <factura>".
  2. ANTES de escribir, siempre, se buscan en Odoo los pagos con ese memo. Lo
     que ya exista se descuenta, venga de donde venga la fila. Si la busqueda
     falla, no se escribe.
  3. Una escritura sin respuesta deja la fila en COBRO_INCIERTO. No se retoma en
     la misma corrida (Odoo puede seguir guardando el pago) sino pasadas
     HORAS_INCIERTO, y siempre por el paso 2. Lo mismo una fila en PROCESSING de
     una corrida que murio.
  4. El saldo y el periodo bloqueado se vuelven a leer justo antes de cada pago.
  5. Solo se reintentan lecturas (OdooModelProxy).
  6. Los pagos de la linea en TODOS los cortes no pueden sumar mas que su precio,
     aunque el corte cambie de fecha. Tampoco puede haber en Odoo mas dinero de la
     linea que el que la tabla da por aplicado: seria un pago sin su fila.
  7. Si algo falla cuando ya hay un pago escrito, la fila nunca vuelve a la cola
     normal: COBRO_INCIERTO si es pasajero (se retoma por el paso 2) o
     COBRO_REVISAR si no se arregla solo. 08 no toca ninguna de las dos.

PERIODO CERRADO. Odoo no rechaza un pago con fecha bloqueada: lo registra con
fecha de hoy. 09 no lo intenta (PERIODO_CERRADO) y despues de cada pago compara
la fecha del asiento con la del corte.

SALIDA
  cobros_walmart_pendientes_<fecha>.csv: todo lo que no esta aplicado, con su
  causa y antiguedad. El resumen por estado va a Slack en cada corrida que escribe.

VARIABLES
  WM_COBROS_DESDE=AAAA-MM-DD   primer corte (obligatoria, la decide Finanzas)
  WM_COBROS_CORTE=AAAA-MM-DD   opcional: solo ese corte
  WM_COBROS_DRY_RUN=0          escribe en Odoo (por defecto solo dice que haria)
  WM_COBROS_MAX=20             filas por corrida
  WM_COBROS_PEDIDOS=600...,600...   opcional: solo esos pedidos (piloto y pruebas)
"""

import os
import csv
import sys
import json
import logging
import xmlrpc.client
from collections import Counter
from datetime import date

from _wm_common import (
    ACCOUNT_IVA_NO_COBRADO, ACCOUNT_WALMART_CXC, ENTORNO, IDEMPOTENCY_PREFIX, IVA_TASA, KESTRA_EXECUTION_ID,
    MARKETPLACE, PAYMENT_METHOD_TRANSFERENCIA, SUFIJO_RESTO, ST_ALREADY, ST_DESCARTADA, ST_DOBLE_CFDI,
    ST_WB_INVOICED, ST_WM_BACKLOG, ST_WM_LINKED, ST_WM_NO_VIGENTE, TBL_BILLING, OdooModelProxy, OdooWriteUncertain, a_float,
    ahora_cdmx, banner,
    buscar_so, configurar_log, descuento_con_iva, ejecutar_sin_retorno, facturas_existentes,
    get_account_id, get_db_connection, leer_cfdi_b64, normalizar_uuid, notify_slack, postear_chatter,
    validar_entorno)
from _wm_cobros_common import (
    COBROS_CORTE, DRY_RUN, ESTADOS_ESPERA, ST_ALREADY_PAID, ST_COBRO_REVISAR, ST_CXC, ST_ERROR,
    ST_ESPERA, ST_FACTURA_REVISAR, ST_INCIERTO, ST_NO_CUADRA, ST_PAID, ST_PENDING,
    ST_PERIODO, ST_PROCESSING, ST_RETIRADO,
    TBL_PAYMENTS, TOLERANCIA_CENTAVOS, linea_de_payment_id, primer_corte, validar_fecha)

log = logging.getLogger(__name__)

JOURNAL_COBROS = 'WMT'
ACCOUNT_PUENTE = '102.03.008'
ACCOUNT_CENTAVOS = '704.23.001'
ACCOUNT_VENTAS = '401.01.001'
ACCOUNT_IVA_COBRADO = '208.01.001'

MAX_COBROS = int(os.getenv('WM_COBROS_MAX', '20'))
SOLO_PEDIDOS = [p.strip() for p in os.getenv('WM_COBROS_PEDIDOS', '').split(',') if p.strip()]
HORAS_INCIERTO = 2       # antes de resolver un cobro del que no se sabe el resultado
HORAS_ESPERA = 12        # antes de volver a evaluar una fila en espera
PAGO_CANCELADO = ('canceled', 'cancel', 'rejected')
# Cobros vivos. 'inbound' deja fuera los reversos que registra el flujo de NC en el
# mismo diario ('WMT <fecha> / <pedido> / REV <NC>'), que son salidas.
COBRO_VIVO = [('payment_type', '=', 'inbound'), ('state', 'not in', list(PAGO_CANCELADO))]
CENTAVO = 0.005

REPORTE_DIR = os.getenv('WM_REPORTE_DIR', os.path.dirname(os.path.abspath(__file__)))
PARCIAL_MINIMO = 1.00    # un pago parcial que deja menos que esto no es parcial: es una diferencia

# Con estos estados en la tabla de facturacion la linea ya tiene su factura.
FACTURADA = (ST_WB_INVOICED, ST_WM_LINKED, ST_ALREADY)
# CFDI de Walmart que el SAT da por cancelado: no cuenta si la linea tiene otra factura.
CFDI_CANCELADO = (ST_WM_NO_VIGENTE, ST_WM_BACKLOG)


class NoAplicar(Exception):
    """La fila no se cobra: (estado, motivo). No se ha escrito nada en Odoo."""

    def __init__(self, estado, motivo):
        super().__init__(motivo)
        self.estado = estado


class CobroRevisar(Exception):
    """Se escribio en Odoo y el resultado no es el esperado."""


# =============================================================================
# CONFIGURACION EN ODOO (si algo no esta como Finanzas lo definio, se aborta)
# =============================================================================

def cargar_contexto(odoo):
    ctx = {'cxc': get_account_id(odoo, ACCOUNT_WALMART_CXC),
           'puente': get_account_id(odoo, ACCOUNT_PUENTE),
           'centavos': get_account_id(odoo, ACCOUNT_CENTAVOS),
           'ventas': get_account_id(odoo, ACCOUNT_VENTAS),
           'iva_cobrado': get_account_id(odoo, ACCOUNT_IVA_COBRADO),
           'exigibilidad': {}}
    diario = odoo.execute_kw('account.journal', 'search_read', [[('code', '=', JOURNAL_COBROS)]],
                             {'fields': ['id', 'default_account_id', 'inbound_payment_method_line_ids',
                                         'company_id']})
    if len(diario) != 1:
        raise Exception(f"Se esperaba un diario {JOURNAL_COBROS}; hay {len(diario)}.")
    diario = diario[0]
    if (diario['default_account_id'] or [None])[0] != ctx['puente']:
        raise Exception(f"El diario {JOURNAL_COBROS} no tiene {ACCOUNT_PUENTE} como cuenta por defecto.")
    metodos = odoo.execute_kw('account.payment.method.line', 'search_read',
                              [[('id', 'in', diario['inbound_payment_method_line_ids'])]],
                              {'fields': ['id', 'payment_account_id']})
    metodos = [m for m in metodos if (m['payment_account_id'] or [None])[0] == ctx['puente']]
    if not metodos:
        raise Exception(f"El diario {JOURNAL_COBROS} no tiene un pago entrante con la cuenta {ACCOUNT_PUENTE}.")
    ctx['diario'], ctx['metodo'] = diario['id'], metodos[0]['id']
    ctx['compania'], ctx['escrito'] = diario['company_id'][0], False
    return ctx


def exigir_periodo_abierto(odoo, ctx, fecha):
    """Con una fecha bloqueada Odoo NO rechaza el pago: lo registra con fecha de
    hoy sin avisar (visto en pruebas el 24-dic). Se lee justo antes de cada
    escritura: Finanzas puede cerrar el periodo durante la corrida."""
    campos = ['fiscalyear_lock_date', 'tax_lock_date', 'hard_lock_date']
    c = odoo.execute_kw('res.company', 'read', [[ctx['compania']]], {'fields': campos})[0]
    bloqueo = max(str(c[x] or '') for x in campos)
    if fecha <= bloqueo:
        raise NoAplicar(ST_PERIODO, f"El corte {fecha} cae en un periodo bloqueado (hasta {bloqueo}).")


# =============================================================================
# TABLAS DE CONTROL
# =============================================================================

def leer_cola(db):
    """Primero lo que quedo a medias, luego lo nuevo y al final lo que espera."""
    esperas = ', '.join(['%s'] * len(ESTADOS_ESPERA))
    pedidos = f"AND mkp_order_id IN ({', '.join(['%s'] * len(SOLO_PEDIDOS))})" if SOLO_PEDIDOS else ''
    cursor = db.cursor(dictionary=True)
    cursor.execute(f"""
        SELECT id, mkp_order_id, payment_id, amount, date_released, status
        FROM {TBL_PAYMENTS}
        WHERE marketplace = %s AND date_released >= %s
          AND (%s = '' OR date_released = %s) {pedidos}
          AND (status = %s
               OR (status IN (%s, %s) AND processed_at < NOW() - INTERVAL %s HOUR)
               OR (status IN ({esperas})
                   AND (processed_at IS NULL OR processed_at < NOW() - INTERVAL %s HOUR)))
        ORDER BY FIELD(status, %s, %s, %s) DESC,
                 -- entre las que esperan, la que lleva mas tiempo sin evaluarse
                 IF(status IN ({esperas}), processed_at, NULL), date_released, payment_id
        LIMIT %s
    """, (MARKETPLACE, primer_corte(), COBROS_CORTE, COBROS_CORTE or None, *SOLO_PEDIDOS, ST_PENDING,
          ST_INCIERTO, ST_PROCESSING, HORAS_INCIERTO, *ESTADOS_ESPERA, HORAS_ESPERA,
          ST_PENDING, ST_PROCESSING, ST_INCIERTO, *ESTADOS_ESPERA, MAX_COBROS))
    filas = cursor.fetchall()
    cursor.close()
    return filas


def tomar(db, fila):
    """Candado: solo sigue quien logra pasar la fila a PROCESSING."""
    cursor = db.cursor()
    cursor.execute(f"""UPDATE {TBL_PAYMENTS} SET status = %s, processed_at = NOW(),
                              error_log = %s
                       WHERE id = %s AND status = %s
                         AND (status <> %s OR processed_at < NOW() - INTERVAL %s HOUR)""",
                   (ST_PROCESSING, f"Ejecucion {KESTRA_EXECUTION_ID}", fila['id'], fila['status'],
                    ST_PROCESSING, HORAS_INCIERTO))
    db.commit()
    ganada = cursor.rowcount > 0
    cursor.close()
    return ganada


def cerrar(db, fila, estado, nota):
    cursor = db.cursor()
    cursor.execute(f"""UPDATE {TBL_PAYMENTS} SET status = %s, error_log = %s, processed_at = NOW()
                       WHERE id = %s""", (estado, nota, fila['id']))
    db.commit()
    cursor.close()


def leer_facturacion(db, pedido):
    """Filas de facturacion del pedido: <pedido>, <pedido>:<UUID>, <pedido>:PO..."""
    cursor = db.cursor(dictionary=True)
    cursor.execute(f"""
        SELECT mkp_order_id, status, odoo_so_name, cfdi_uuid, raw_json, xml_data
        FROM {TBL_BILLING}
        WHERE marketplace = %s AND status <> %s
          AND (mkp_order_id = %s OR mkp_order_id LIKE %s)
    """, (MARKETPLACE, ST_DESCARTADA, pedido, f"{pedido}:%"))
    filas = cursor.fetchall()
    cursor.close()
    for f in filas:
        f['raw'] = json.loads(f['raw_json'] or '{}')
    return filas


def aplicado_en_tabla(db, iderp, payment_id):
    """Lo que la tabla da por cobrado de la linea en los demas cortes."""
    cursor = db.cursor(dictionary=True)
    cursor.execute(f"""
        SELECT COALESCE(SUM(amount), 0) AS total FROM {TBL_PAYMENTS}
        WHERE marketplace = %s AND payment_id LIKE %s AND payment_id <> %s
          AND status IN (%s, %s, %s, %s)
    """, (MARKETPLACE, f'%:{iderp}', payment_id, ST_PAID, ST_PROCESSING, ST_INCIERTO, ST_COBRO_REVISAR))
    total = a_float(cursor.fetchone()['total'])
    cursor.close()
    return total


# =============================================================================
# A QUE FACTURA VA EL DINERO (sin Odoo: es lo que prueba test_cobros_wm.py)
# =============================================================================

def es_cfdi_de_walmart(fila):
    return bool(fila['raw'].get('linea'))


def lineas_de_la_fila(fila):
    if es_cfdi_de_walmart(fila):
        return [fila['raw']['linea'].get('iderp')]
    return [l.get('iderp') for l in fila['raw'].get('lineas') or []]


def quitar_reemplazadas(facturacion):
    """Si existe '<clave>:RESTO' (las piezas que Walmart no facturo), la fila
    '<clave>' de la orden completa ya no dice lo que ampara la factura."""
    con_resto = {f['mkp_order_id'][:-len(SUFIJO_RESTO)] for f in facturacion
                 if f['mkp_order_id'].endswith(SUFIJO_RESTO)}
    return [f for f in facturacion if f['mkp_order_id'] not in con_resto]


def piezas_del_cfdi(fila):
    return a_float((fila['raw'].get('fenix') or {}).get('cantidad')) or 1.0


def descuento_del_cfdi(fila):
    """Descuento de Walmart con IVA: lo que nos paga por encima del CFDI."""
    # 03 guarda 0 cuando el descuento es menor a $1 (su tolerancia): ahi manda el XML.
    guardado = a_float((fila['raw'].get('resultado') or {}).get('descuento_walmart'))
    if guardado:
        return guardado
    if fila.get('xml_data'):
        descuento = descuento_con_iva(leer_cfdi_b64(fila['xml_data'])['descuento'])
        if descuento > TOLERANCIA_CENTAVOS:
            return descuento
    return 0.0       # un "descuento" de $0.01 (10 CFDI del 2-dic) son centavos: van a 704.23.001


def ubicar_linea(facturacion, iderp):
    """(SO, filas de la linea). NoAplicar si la factura falta o puede cambiar."""
    filas = [f for f in facturacion if iderp in lineas_de_la_fila(f)]
    if not filas:
        raise NoAplicar(ST_ESPERA, 'La linea no esta en la tabla de facturacion.')
    vigentes = [f for f in filas if f['status'] not in CFDI_CANCELADO]
    if any(f['status'] in FACTURADA for f in vigentes):
        filas = vigentes          # el CFDI cancelado ya tiene quien lo reemplace
    abiertas = sorted({f['status'] for f in filas if f['status'] not in FACTURADA})
    if abiertas:
        raise NoAplicar(ST_ESPERA, f"Facturacion sin terminar: {', '.join(abiertas)}.")
    ordenes = sorted({f['odoo_so_name'] for f in filas if f['odoo_so_name']})
    if len(ordenes) != 1:
        raise NoAplicar(ST_FACTURA_REVISAR, f"La linea apunta a {len(ordenes)} SO: {', '.join(ordenes)}.")
    if any(f['status'] == ST_DOBLE_CFDI and f['odoo_so_name'] == ordenes[0] for f in facturacion):
        raise NoAplicar(ST_ESPERA, f"{ordenes[0]} tiene doble CFDI: una de sus facturas se va a cancelar.")
    return ordenes[0], filas


def elegir_destinos(so_name, filas, facturacion, facturas):
    """Facturas que paga la linea, cada una con el descuento de su CFDI.

    Primero los CFDI de Walmart de la linea. La factura a publico general solo
    entra si esos CFDI no cubren todas las piezas: si entrara siempre, una
    diferencia sin explicar terminaria pagando otra linea del pedido."""
    wm_linea = {normalizar_uuid(f['cfdi_uuid']): f for f in filas if es_cfdi_de_walmart(f)}
    wm_pedido = {normalizar_uuid(f['cfdi_uuid']) for f in facturacion if es_cfdi_de_walmart(f)}

    destinos, otras = [], []
    for inv in facturas:
        uuid = normalizar_uuid(inv.get('l10n_mx_edi_cfdi_uuid'))
        if uuid in wm_linea:
            destinos.append(dict(inv, descuento=descuento_del_cfdi(wm_linea[uuid])))
        elif uuid not in wm_pedido:
            otras.append(dict(inv, descuento=0.0))
    # Piezas que cubren los CFDI que SI estan en Odoo. Uno ligado que ya no esta
    # (se cancelo y Walmart emitio otro) no detiene el cobro si los demas alcanzan.
    en_odoo = {normalizar_uuid(d['l10n_mx_edi_cfdi_uuid']) for d in destinos}
    piezas = max([a_float(f['raw']['linea'].get('quantity')) for f in wm_linea.values()] or [1.0])
    con_cfdi = sum(piezas_del_cfdi(wm_linea[u]) for u in en_odoo)
    if con_cfdi < piezas and len(en_odoo) < len(wm_linea):
        raise NoAplicar(ST_ESPERA, f"{so_name}: {len(wm_linea)} CFDI de Walmart en la linea y "
                                   f"{len(destinos)} factura(s) en Odoo.")
    if con_cfdi < piezas:
        destinos += otras
        if len(otras) > 1:
            raise NoAplicar(ST_FACTURA_REVISAR, f"{so_name} tiene {len(otras)} facturas vivas a publico "
                                                f"general: {', '.join(str(o['name']) for o in otras)}.")
        for o in otras:
            propia = (o.get('ref') or '').startswith(f'{IDEMPOTENCY_PREFIX}{so_name}')
            if not propia and (o.get('invoice_origin') or '').strip() != so_name:
                raise NoAplicar(ST_FACTURA_REVISAR, f"{o['name']} no es solo de {so_name} (factura global).")
    if not destinos:
        raise NoAplicar(ST_ESPERA, f"{so_name} no tiene factura en Odoo.")
    borradores = [str(d['name']) for d in destinos if d['state'] != 'posted']
    if borradores:
        raise NoAplicar(ST_ESPERA, f"Factura en borrador: {', '.join(borradores)}.")
    # En pruebas el timbrado va apagado. En produccion, sin UUID no hay CFDI.
    sin_timbre = [str(d['name']) for d in destinos if not normalizar_uuid(d.get('l10n_mx_edi_cfdi_uuid'))]
    if sin_timbre and ENTORNO == 'prod':
        raise NoAplicar(ST_ESPERA, f"Factura sin timbrar: {', '.join(sin_timbre)}.")
    return destinos


def precio_de_linea(filas, iderp):
    """(precio con IVA, piezas) de la linea, segun la tabla de facturacion."""
    lineas = [f['raw']['linea'] if es_cfdi_de_walmart(f)
              else next(l for l in f['raw']['lineas'] if l.get('iderp') == iderp) for f in filas]
    mayor = max(lineas, key=lambda l: a_float(l.get('price_amount')))
    return a_float(mayor.get('price_amount')), a_float(mayor.get('quantity')) or 1.0


def validar_importes(importe, so_name, filas, facturacion, destinos, iderp):
    """NoAplicar si un importe no es lo que deberia: sin esto, una diferencia se
    registraba como pago parcial y la factura quedaba abierta sin aviso."""
    precio, piezas = precio_de_linea(filas, iderp)
    unitario = precio / piezas
    n = round(importe / unitario) if unitario else 0
    if not 1 <= n <= piezas or abs(importe - n * unitario) > TOLERANCIA_CENTAVOS + CENTAVO:
        raise NoAplicar(ST_NO_CUADRA, f"Walmart libero {importe:.2f} y la linea son {piezas:.0f} pieza(s) "
                                      f"de {unitario:.2f}.")
    cfdis = {normalizar_uuid(f['cfdi_uuid']): f for f in filas if es_cfdi_de_walmart(f)}
    # Lo que ampara la factura a publico general: todas las lineas de sus filas.
    de_pg = {l['iderp']: a_float(l.get('price_amount')) for f in facturacion
             if f['odoo_so_name'] == so_name and not es_cfdi_de_walmart(f) for l in f['raw'].get('lineas') or []}
    for d in destinos:
        cfdi = cfdis.get(normalizar_uuid(d.get('l10n_mx_edi_cfdi_uuid')))
        vale = piezas_del_cfdi(cfdi) * unitario if cfdi else sum(de_pg.values())
        total = a_float(d['amount_total']) + d['descuento']
        if abs(total - vale) > TOLERANCIA_CENTAVOS + CENTAVO:
            raise NoAplicar(ST_NO_CUADRA, f"{d['name']} vale {total:.2f} y Walmart paga {vale:.2f} por lo mismo.")


def meta_de(d):
    """(lo que cierra la factura, descuento). El descuento va con el primer pago."""
    saldo = a_float(d['amount_residual'])
    intacta = abs(saldo - a_float(d['amount_total'])) <= CENTAVO
    descuento = d['descuento'] if intacta else 0.0
    return round(saldo + descuento, 2), descuento


def repartir(importe, destinos):
    """[{factura, pago, descuento, centavos}] que explica el importe completo.

    centavos > 0: Walmart pago de mas; < 0: de menos. Siempre
    pago = saldo que se salda + descuento + centavos."""
    importe = round(importe, 2)
    metas = [meta_de(d) for d in destinos]

    # Las primeras n facturas se cierran con el importe completo: la diferencia se
    # reparte por igual, sin pasar del tope por documento.
    for n in range(1, len(destinos) + 1):
        diferencia = round(importe - sum(m for m, _ in metas[:n]), 2)
        if abs(diferencia) <= TOLERANCIA_CENTAVOS * n + CENTAVO:
            pagos = []
            for i, (d, (meta, descuento)) in enumerate(zip(destinos[:n], metas)):
                centavos = round(diferencia / (n - i), 2)
                diferencia = round(diferencia - centavos, 2)
                pagos.append({'factura': d, 'pago': round(meta + centavos, 2), 'descuento': descuento,
                              'centavos': centavos})
            return pagos

    # Si no, se cierran las que alcancen y la siguiente recibe un pago parcial.
    pagos, resto = [], importe
    for d, (meta, descuento) in zip(destinos, metas):
        parcial = resto < meta
        if parcial and (descuento or meta - resto < PARCIAL_MINIMO):
            raise NoAplicar(ST_NO_CUADRA, f"{d['name']}: hay {resto:.2f} por aplicar y la factura "
                                          f"{'con su descuento ' if descuento else ''}pide {meta:.2f}.")
        pago = min(resto, meta)
        pagos.append({'factura': d, 'pago': pago, 'descuento': descuento, 'centavos': 0.0})
        resto = round(resto - pago, 2)
        if resto <= CENTAVO:
            return pagos
    saldos = ' + '.join(f"{d['name']} {a_float(d['amount_residual']):.2f}" for d in destinos)
    raise NoAplicar(ST_NO_CUADRA, f"Walmart libero {importe:.2f}; saldos {saldos}. Sin explicar: {resto:.2f}.")


def partir_descuento(descuento):
    """(base, IVA). FI-4482: 239.84 -> 206.76 + 33.08."""
    base = round(descuento / (1 + IVA_TASA), 2)
    return base, round(descuento - base, 2)


# =============================================================================
# LECTURAS DE ODOO
# =============================================================================

def leer_facturas(odoo, so_name):
    """Facturas vivas de la SO con saldo, estado en el SAT y cuenta por cobrar."""
    so = buscar_so(odoo, so_name)
    if not so:
        raise NoAplicar(ST_ESPERA, f"{so_name} no existe en Odoo.")
    facturas = facturas_existentes(odoo, so_name, so, con_devoluciones=True)
    if not facturas:
        raise NoAplicar(ST_ESPERA, f"{so_name} no tiene factura viva en Odoo.")
    ids = [f['id'] for f in facturas]
    detalle = {d['id']: d for d in odoo.execute_kw('account.move', 'read', [ids], {
        'fields': ['amount_residual', 'payment_state', 'l10n_mx_edi_cfdi_sat_state', 'currency_id']})}
    return [dict(f, **detalle[f['id']]) for f in facturas]


def lineas_cxc(odoo, move_id):
    return odoo.execute_kw('account.move.line', 'search_read',
                           [[('move_id', '=', move_id), ('account_type', '=', 'asset_receivable')]],
                           {'fields': ['id', 'account_id', 'reconciled', 'amount_residual']})


def validar_destinos(odoo, ctx, destinos):
    for d in destinos:
        if d.get('payment_state') == 'reversed':
            raise NoAplicar(ST_FACTURA_REVISAR, f"{d['name']} tiene nota de credito por el total.")
        if str(d.get('l10n_mx_edi_cfdi_sat_state') or '').startswith('cancel'):
            raise NoAplicar(ST_FACTURA_REVISAR, f"{d['name']}: el SAT la da por cancelada.")
        cuentas = {tuple(l['account_id']) for l in lineas_cxc(odoo, d['id'])}
        fuera = [nombre for cuenta, nombre in cuentas if cuenta != ctx['cxc']]
        if fuera or not cuentas:
            raise NoAplicar(ST_CXC, f"{d['name']} esta en {', '.join(fuera) or 'ninguna cuenta por cobrar'}, "
                                    f"no en {ACCOUNT_WALMART_CXC}.")


def pagos_de_linea(odoo, iderp):
    """Pagos vivos de la linea en cualquier corte: 'WMT <corte> / <linea> / ...'."""
    pagos = odoo.execute_kw('account.payment', 'search_read',
                            [[('memo', '=like', f'WMT % / {iderp} / %')] + COBRO_VIVO],
                            {'fields': ['id', 'name', 'memo', 'amount', 'state', 'date', 'move_id']})
    return [p for p in pagos if (p['memo'] or '')[14:].startswith(f' / {iderp} / ')]


def pagos_con_memo(odoo, prefijo):
    """Pagos vivos cuyo memo empieza asi. El 'like' solo acerca; decide startswith."""
    pagos = odoo.execute_kw('account.payment', 'search_read',
                            [[('memo', '=like', f'{prefijo}%')] + COBRO_VIVO],
                            {'fields': ['id', 'name', 'memo', 'amount', 'state', 'date', 'move_id']})
    return [p for p in pagos if (p['memo'] or '').startswith(prefijo)]


def saldo_de(odoo, factura_id):
    return a_float(odoo.execute_kw('account.move', 'read', [[factura_id]],
                                   {'fields': ['amount_residual']})[0]['amount_residual'])


def iva_al_cobro(odoo, ctx, factura_id):
    """True si la factura lleva IVA exigible al cobro (209.01.001 hasta cobrar)."""
    lineas = odoo.execute_kw('account.move.line', 'search_read',
                             [[('move_id', '=', factura_id), ('display_type', '=', 'product')]],
                             {'fields': ['tax_ids']})
    ids = sorted({t for l in lineas for t in l['tax_ids']})
    nuevos = [t for t in ids if t not in ctx['exigibilidad']]
    if nuevos:
        for t in odoo.execute_kw('account.tax', 'read', [nuevos], {'fields': ['tax_exigibility']}):
            ctx['exigibilidad'][t['id']] = t['tax_exigibility']
    return any(ctx['exigibilidad'][t] == 'on_payment' for t in ids)


# =============================================================================
# ESCRITURA
# =============================================================================

def pagar_con_asistente(odoo, ctx, factura, pago, centavos, fecha, memo):
    """Asistente nativo (como ML y Amazon): crea, publica y concilia en una sola
    transaccion, asi que el pago queda completo o no existe."""
    contexto = {'active_model': 'account.move', 'active_ids': [factura['id']]}
    vals = {'journal_id': ctx['diario'], 'payment_method_line_id': ctx['metodo'], 'amount': pago,
            'payment_date': fecha, 'communication': memo,
            'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA}
    if centavos:
        vals.update({'payment_difference_handling': 'reconcile', 'writeoff_account_id': ctx['centavos'],
                     'writeoff_label': f'Centavos {memo}'})
    asistente = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': contexto})
    odoo.execute_kw('account.payment.register', 'action_create_payments', [[asistente]], {'context': contexto})


def crear_pago_con_descuento(odoo, ctx, factura, p, fecha, memo):
    """El asistente solo admite una cuenta para la diferencia y el descuento
    lleva dos (ventas e IVA). Se crea el pago en borrador con sus lineas."""
    base, iva = partir_descuento(p['descuento'])
    diferencias = [(ctx['ventas'], base, 'Descuento de Walmart'),
                   (ctx['iva_cobrado'], iva, 'IVA del descuento de Walmart'),
                   (ctx['centavos'], p['centavos'], 'Centavos')]
    moneda, cliente = factura['currency_id'][0], factura['partner_id'][0]
    return odoo.execute_kw('account.payment', 'create', [{
        'payment_type': 'inbound', 'partner_type': 'customer', 'partner_id': cliente,
        'journal_id': ctx['diario'], 'payment_method_line_id': ctx['metodo'],
        'destination_account_id': ctx['cxc'], 'currency_id': moneda,
        'amount': p['pago'], 'date': fecha, 'memo': memo,
        'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA,
        'write_off_line_vals': [
            {'account_id': cuenta, 'name': f'{texto} {memo}', 'partner_id': cliente,
             'currency_id': moneda, 'amount_currency': -monto, 'balance': -monto}
            for cuenta, monto, texto in diferencias if monto]}])


def terminar_pago(odoo, ctx, pago_id, factura, esperado):
    """Publica y concilia un pago con descuento. Se puede repetir: continua donde
    se quedo. Antes de publicar compara el asiento, cuenta por cuenta."""
    leer = lambda: odoo.execute_kw('account.payment', 'read', [[pago_id]],
                                   {'fields': ['name', 'state', 'move_id']})[0]
    pago = leer()
    if not pago['move_id']:
        raise CobroRevisar(f"El pago {pago_id} no genero asiento.")
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', pago['move_id'][0])]],
                             {'fields': ['id', 'account_id', 'debit', 'credit', 'reconciled']})
    real = Counter()
    for l in lineas:
        real[l['account_id'][0]] += round(a_float(l['debit']) - a_float(l['credit']), 2)
    if {c: round(m, 2) for c, m in real.items()} != esperado:
        raise CobroRevisar(f"El asiento del pago {pago_id} no es el esperado: {dict(real)} contra "
                           f"{esperado}. Estado {pago['state']}, sin conciliar.")
    if pago['state'] == 'draft':
        ejecutar_sin_retorno(odoo, 'account.payment', 'action_post', [pago_id])
    # Odoo 18: publicar un pago creado con lineas propias NO publica su asiento
    # (visto en pruebas el 24-dic: pago 'in_process' y asiento en borrador).
    asiento = pago['move_id'][0]
    estado = lambda: odoo.execute_kw('account.move', 'read', [[asiento]], {'fields': ['state']})[0]['state']
    if estado() == 'draft':
        ejecutar_sin_retorno(odoo, 'account.move', 'action_post', [asiento])
    if estado() != 'posted' or leer()['state'] == 'draft':
        raise CobroRevisar(f"El pago {pago_id} o su asiento siguen en borrador despues de publicarlos.")
    del_pago = [l['id'] for l in lineas if l['account_id'][0] == ctx['cxc'] and not l['reconciled']]
    de_factura = [l['id'] for l in lineas_cxc(odoo, factura['id']) if not l['reconciled']]
    if del_pago and de_factura:
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', del_pago + de_factura)


def asiento_esperado(ctx, p):
    """{cuenta: cargo - abono} de un pago con descuento."""
    base, iva = partir_descuento(p['descuento'])
    esperado = {ctx['puente']: p['pago'], ctx['ventas']: -base, ctx['iva_cobrado']: -iva,
                ctx['cxc']: -round(p['pago'] - p['descuento'] - p['centavos'], 2)}
    if p['centavos']:
        esperado[ctx['centavos']] = -p['centavos']
    return {c: round(m, 2) for c, m in esperado.items()}


def aplicar(odoo, ctx, p, fecha, memo):
    """Un pago sobre una factura, comprobado contra Odoo. Devuelve su resumen."""
    factura = p['factura']
    exigir_periodo_abierto(odoo, ctx, fecha)
    saldo = saldo_de(odoo, factura['id'])
    if abs(saldo - a_float(factura['amount_residual'])) > CENTAVO:
        raise NoAplicar(ST_ERROR, f"El saldo de {factura['name']} cambio de {factura['amount_residual']} "
                                  f"a {saldo} durante la corrida.")
    if p['descuento']:
        pago_id = crear_pago_con_descuento(odoo, ctx, factura, p, fecha, memo)
        ctx['escrito'] = True
        terminar_pago(odoo, ctx, pago_id, factura, asiento_esperado(ctx, p))
    else:
        pagar_con_asistente(odoo, ctx, factura, p['pago'], p['centavos'], fecha, memo)
        ctx['escrito'] = True
    esperado = round(saldo - (p['pago'] - p['descuento'] - p['centavos']), 2)
    return comprobar(odoo, ctx, factura, memo, esperado, p)


def comprobar(odoo, ctx, factura, memo, saldo_esperado, p):
    # Igualdad exacta: 'FI-536' tambien es el principio de 'FI-5364'.
    hechos = [h for h in pagos_con_memo(odoo, memo) if h['memo'] == memo]
    if len(hechos) != 1:
        raise CobroRevisar(f"{factura['name']}: {len(hechos)} pagos con el memo '{memo}'.")
    if str(hechos[0]['date']) != memo[4:14] or not hechos[0]['move_id']:
        raise CobroRevisar(f"{hechos[0]['name']}: fecha {hechos[0]['date']} o sin asiento; el corte es {memo[4:14]}.")
    asiento = odoo.execute_kw('account.move', 'read', [[hechos[0]['move_id'][0]]], {'fields': ['date']})[0]
    if str(asiento['date']) != memo[4:14]:
        raise CobroRevisar(f"{hechos[0]['name']}: Odoo puso el asiento con fecha {asiento['date']}, no {memo[4:14]}.")
    saldo = saldo_de(odoo, factura['id'])
    if abs(saldo - saldo_esperado) > CENTAVO:
        raise CobroRevisar(f"{factura['name']}: quedo con saldo {saldo:.2f} y se esperaba {saldo_esperado:.2f}.")
    al_cobro = iva_al_cobro(odoo, ctx, factura['id'])
    traslados = odoo.execute_kw('account.move', 'search_count',
                                [[('tax_cash_basis_origin_move_id', '=', factura['id']), ('state', '=', 'posted')]])
    if al_cobro != bool(traslados):
        raise CobroRevisar(f"{factura['name']}: IVA {'al cobro sin' if al_cobro else 'al facturar con'} asiento "
                           f"de traslado {ACCOUNT_IVA_NO_COBRADO} -> {ACCOUNT_IVA_COBRADO}.")

    texto = f"{hechos[0]['name']} {factura['name']} {p['pago']:.2f}"
    if p['descuento']:
        base, iva = partir_descuento(p['descuento'])
        texto += f" DESCUENTO {base:.2f}+{iva:.2f}"
    if p['centavos']:
        texto += f" CENTAVOS {p['centavos']:+.2f}"
    if saldo > CENTAVO:
        texto += f" PARCIAL resta {saldo:.2f}"
    postear_chatter(odoo, factura['id'], ['COBRO DE WALMART APLICADO', memo, texto,
                                          f"IVA {'al cobro' if al_cobro else 'al facturar'}",
                                          f'Ejecucion: {KESTRA_EXECUTION_ID}'])
    return texto


# =============================================================================
# UNA FILA
# =============================================================================

def procesar(odoo, db, ctx, fila):
    """(estado, nota). NoAplicar, CobroRevisar y OdooWriteUncertain los cierra run()."""
    iderp = linea_de_payment_id(fila['payment_id'])
    fecha = str(fila['date_released'])[:10]
    prefijo = f'WMT {fecha} / {iderp} / '
    importe = a_float(fila['amount'])

    # Siempre lo primero: que hay ya en Odoo de esta linea.
    de_la_linea = pagos_de_linea(odoo, iderp)
    previos = [p for p in de_la_linea if p['memo'].startswith(prefijo)]
    ctx['escrito'] = bool(previos)
    if not previos:
        exigir_periodo_abierto(odoo, ctx, fecha)

    facturacion = quitar_reemplazadas(leer_facturacion(db, fila['mkp_order_id']))
    try:
        so_name, filas = ubicar_linea(facturacion, iderp)
        destinos = elegir_destinos(so_name, filas, facturacion, leer_facturas(odoo, so_name))
    except NoAplicar as e:
        if previos:
            raise CobroRevisar(f"Ya existe {', '.join(p['name'] for p in previos)} y su factura cambio: {e}")
        raise
    precio, _ = precio_de_linea(filas, iderp)
    otros = [p for p in de_la_linea if p not in previos]
    if otros and sum(a_float(p['amount']) for p in otros) + importe > precio + TOLERANCIA_CENTAVOS + CENTAVO:
        raise NoAplicar(ST_NO_CUADRA, f"La linea vale {precio:.2f} y ya tiene "
                                      f"{', '.join(p['name'] + ' (' + p['memo'][4:14] + ')' for p in otros)}: "
                                      f"este cobro de {importe:.2f} la pagaria dos veces.")
    if otros:
        # Un pago cuya fila alguien marco RETIRADO sin pasar la nueva a ODOO_PAID.
        en_odoo, en_tabla = sum(a_float(p['amount']) for p in otros), aplicado_en_tabla(db, iderp, fila['payment_id'])
        if en_odoo > en_tabla + CENTAVO:
            raise NoAplicar(ST_NO_CUADRA, f"Odoo tiene {en_odoo:.2f} cobrados de la linea "
                                          f"({', '.join(p['memo'][4:14] + ' ' + p['name'] for p in otros)}) y la tabla "
                                          f"{en_tabla:.2f}: hay un pago sin su fila. README, Cobros.")
    por_nombre = {d['name']: d for d in destinos}

    notas = []
    for previo in previos:
        nombre = previo['memo'][len(prefijo):]
        factura = por_nombre.pop(nombre, None)
        if not factura:
            raise CobroRevisar(f"{previo['name']} ya existe con el memo '{previo['memo']}' y su factura "
                               f"no es destino de esta linea (o tiene dos pagos).")
        if DRY_RUN:
            notas.append(f"YA EXISTE {previo['name']} {nombre} {a_float(previo['amount']):.2f}")
            continue
        notas.append(retomar(odoo, ctx, previo, factura))
    resto = round(importe - sum(a_float(p['amount']) for p in previos), 2)
    if resto < -CENTAVO:
        raise CobroRevisar(f"Los pagos en Odoo suman {-resto:.2f} mas que lo liberado ({importe:.2f}).")
    if previos and resto <= CENTAVO:
        return ST_PAID, 'YA ESTABA EN ODOO | ' + ' | '.join(notas)

    pendientes = list(por_nombre.values())
    validar_destinos(odoo, ctx, pendientes)
    con_saldo = [d for d in pendientes if a_float(d['amount_residual']) > CENTAVO]
    if not con_saldo:
        if previos:
            raise CobroRevisar(f"Walmart libero {importe:.2f}, ya hay {importe - resto:.2f} cobrados de este corte "
                               f"({', '.join(p['name'] for p in previos)}) y los {resto:.2f} que faltan no tienen "
                               f"otra factura. Si el importe del corte subio, el resto se registra a mano.")
        return ST_ALREADY_PAID, f"Sin saldo antes de cobrar: {', '.join(por_nombre)}."

    validar_importes(importe, so_name, filas, facturacion, destinos, iderp)
    pagos = repartir(resto, con_saldo)
    for p in pagos:
        if DRY_RUN:
            notas.append(f"{p['factura']['name']} {p['pago']:.2f} descuento {p['descuento']:.2f} "
                         f"centavos {p['centavos']:+.2f}")
        else:
            notas.append(aplicar(odoo, ctx, p, fecha, prefijo + p['factura']['name']))
    return ST_PAID, ' | '.join(notas)


def retomar(odoo, ctx, previo, factura):
    """Un pago que ya estaba en Odoo. El del asistente nace completo; el de
    descuento puede haberse quedado en borrador o sin conciliar."""
    saldo = a_float(factura['amount_residual'])
    sin_cobrar = abs(saldo - a_float(factura['amount_total'])) <= CENTAVO
    if previo['state'] != 'draft' and not sin_cobrar:
        return f"{previo['name']} {factura['name']} {a_float(previo['amount']):.2f} (ya aplicado)"
    if not factura['descuento']:
        raise CobroRevisar(f"{previo['name']} existe ({previo['state']}) y {factura['name']} sigue sin cobrar.")
    pago = a_float(previo['amount'])
    p = {'factura': factura, 'pago': pago, 'descuento': factura['descuento'],
         'centavos': round(pago - factura['descuento'] - saldo, 2)}
    exigir_periodo_abierto(odoo, ctx, previo['memo'][4:14])
    terminar_pago(odoo, ctx, previo['id'], factura, asiento_esperado(ctx, p))
    return comprobar(odoo, ctx, factura, previo['memo'], 0.0, p)


# =============================================================================
# CORRIDA
# =============================================================================

def run():
    validar_entorno()
    primer_corte()
    if COBROS_CORTE:
        validar_fecha(COBROS_CORTE, 'WM_COBROS_CORTE')
    db = get_db_connection()
    filas = leer_cola(db)
    if not filas:
        log.info('No hay cobros por aplicar.')
        reportar([], leer_pendientes(db))
        db.close()
        return
    odoo = OdooModelProxy()
    ctx = cargar_contexto(odoo)
    resultados = []
    for fila in filas:
        if not DRY_RUN and not tomar(db, fila):
            continue
        ctx['escrito'] = False
        try:
            estado, nota = procesar(odoo, db, ctx, fila)
        except NoAplicar as e:
            estado, nota = e.estado, str(e)
        except CobroRevisar as e:
            estado, nota = ST_COBRO_REVISAR, str(e)
        except OdooWriteUncertain as e:
            estado, nota = ST_INCIERTO, f"Odoo no respondio: {e}. Se busca el pago antes de seguir."
        except xmlrpc.client.Fault as e:
            estado, nota = ST_ERROR, f"Odoo rechazo la operacion: {e.faultString[-500:]}"
        except Exception as e:
            # Pudo fallar una lectura despues de escribir: se trata como incierto.
            estado, nota = ST_INCIERTO, f"Error no controlado: {e}"
        if ctx['escrito'] and estado not in (ST_PAID, ST_COBRO_REVISAR, ST_INCIERTO):
            nota = f"Hay un pago en Odoo y no se pudo terminar. {estado}: {nota}"
            estado = ST_INCIERTO if estado in (ST_ERROR, ST_PERIODO) else ST_COBRO_REVISAR
        if not DRY_RUN:
            cerrar(db, fila, estado, nota)
        resultados.append((fila, estado, nota))
        log.info(f"{fila['payment_id']} {a_float(fila['amount']):,.2f} -> {estado}: {nota}")
    pendientes = leer_pendientes(db)
    db.close()
    reportar(resultados, pendientes)


def leer_pendientes(db):
    """Todo lo que no esta aplicado, tambien lo que esta corrida no toco."""
    cursor = db.cursor(dictionary=True)
    cursor.execute(f"""
        SELECT status, payment_id, mkp_order_id, amount, date_released, processed_at, error_log
        FROM {TBL_PAYMENTS}
        WHERE marketplace = %s AND date_released >= %s AND status NOT IN (%s, %s, %s)
        ORDER BY status, date_released, payment_id
    """, (MARKETPLACE, primer_corte(), ST_PAID, ST_ALREADY_PAID, ST_RETIRADO))
    filas = cursor.fetchall()
    cursor.close()
    return filas


def resumir(pendientes, hoy):
    """[(estado, cobros, importe, dias del mas antiguo)], por importe."""
    grupos = {}
    for p in pendientes:
        g = grupos.setdefault(p['status'], [0, 0.0, 0])
        g[0] += 1
        g[1] = round(g[1] + a_float(p['amount']), 2)
        g[2] = max(g[2], (hoy - date.fromisoformat(str(p['date_released'])[:10])).days)
    return sorted(((e, *g) for e, g in grupos.items()), key=lambda x: -x[2])


def reportar(resultados, pendientes):
    log.info('')
    log.info(f"{'[EN SECO] ' if DRY_RUN else ''}ESTA CORRIDA")
    for estado, n in Counter(e for _, e, _ in resultados).most_common():
        monto = sum(a_float(f['amount']) for f, e, _ in resultados if e == estado)
        log.info(f"  {estado:<16}{n:>6}{monto:>16,.2f}")

    resumen = [f"{estado}: {n} por ${monto:,.2f}, el mas antiguo de hace {dias} dias"
               for estado, n, monto, dias in resumir(pendientes, ahora_cdmx().date())]
    log.info('SIN APLICAR EN LA TABLA')
    for r in resumen:
        log.info(f"  {r}")
    if pendientes:
        ruta = os.path.join(REPORTE_DIR, f"cobros_walmart_pendientes_{ahora_cdmx():%Y%m%d_%H%M%S}.csv")
        with open(ruta, 'w', newline='', encoding='utf-8-sig') as archivo:
            hoja = csv.DictWriter(archivo, fieldnames=list(pendientes[0]))
            hoja.writeheader()
            hoja.writerows(pendientes)
        log.info(f"Detalle: {ruta}")
    if DRY_RUN or not (resumen or resultados):
        return
    urgentes = [f"{f['payment_id']} {e}: {n}" for f, e, n in resultados
                if e in (ST_CXC, ST_PERIODO, ST_COBRO_REVISAR, ST_INCIERTO)]
    aplicados = [f for f, e, _ in resultados if e == ST_PAID]
    texto = [f"*Cobros de Walmart* (`{KESTRA_EXECUTION_ID}`): {len(aplicados)} aplicados por "
             f"${sum(a_float(f['amount']) for f in aplicados):,.2f}."]
    if resumen:
        texto += ['Sin aplicar (detalle en el CSV de la ejecucion):'] + [f"- {r}" for r in resumen]
    if urgentes:
        texto += [f":warning: Por revisar en esta corrida: {len(urgentes)}"] + urgentes[:15]
    notify_slack('\n'.join(texto))


if __name__ == '__main__':
    configurar_log()
    banner(f"09 - APLICACION DE COBROS DE WALMART{' | EN SECO' if DRY_RUN else ''}")
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el loader de cobros: {e}')
        sys.exit(1)
