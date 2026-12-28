"""
04_mkp_loader_cobros.py
-----------------------
APLICACION DE COBROS DE TIKTOK Y COPPEL EN ODOO

MKP=TIKTOK | COPPEL. Toma las filas que dejo 03 en finance.mkp_payments_* y
registra UN pago por factura con el asistente nativo, con la fecha en que pago
el marketplace. Playbook 3.4, 4.5.2, F-77, F-81, F-84 y F-87.

ASIENTOS
    Cobro            Dr puente del canal    Cr cuenta por cobrar del canal
                     TIKTOK diario TTK  102.03.010 / 105.01.011
                     COPPEL diario CPL  102.03.009 / 105.01.009
    Centavos         hasta $1.00 por factura, en el mismo pago, a 704.23.001
    Cupon de TikTok  TikTok deposita el precio completo y el cliente pago menos.
                     La factura es por lo que pago el cliente; el cupon va en un
                     asiento aparte, ref AUTOCUPON:<statement>:<orden>:
                         Dr 102.03.010          cupon
                             Cr 403.01.004      cupon / 1.16
                             Cr 208.01.001      su IVA
    IVA              lo mueve Odoo al conciliar (asiento CBMX, 209.01.001 a
                     208.01.001) si el impuesto de la factura es al cobro. Las
                     del 1a1 llevan el 38 (al facturar) y no lo generan.

TODO O NADA. El cobro salda la factura completa o no se aplica: no hay pagos
parciales ni reparto entre facturas. Lo que no cuadra queda con su causa.

REEMBOLSO PARCIAL EN LA MISMA LIQUIDACION (TikTok). TikTok deposita solo la
diferencia: pagado + reembolso = factura + cupon. El cobro espera la nota de
credito AUTONC: por la parte del cliente; con ella salda el resto de la factura, y
el cupon se asienta sin la parte que TikTok recupero. Las dos partes salen de
tiktok_returns: descontado = refund_subtotal + product_platform_discount, exacto en
las 207 liquidaciones con devolucion desde octubre. No se reparte en proporcion: el
cupon va por linea. Sin una devolucion que lo explique al centavo, no se aplica.

CONTRA EL DOBLE COBRO
    1. Memo unico: '<TTK|CPL> <payment_id>'.
    2. Antes de escribir, SIEMPRE, se busca ese memo en Odoo y se relee el saldo.
       Si la lectura falla, no se escribe.
    3. Una escritura sin respuesta deja la fila en COBRO_INCIERTO. Se retoma en
       otra corrida, pasadas HORAS_INCIERTO, y siempre por el punto 2.
    4. Una orden que ya tiene un cobro aplicado no recibe otro (PAGO_DOBLE).
    5. Despues de escribir se comprueba leyendo: pago, fechas, asiento, saldo,
       traslado del IVA y cupon. Si algo no es lo esperado, COBRO_REVISAR.
    6. MAX_FALLOS seguidos detienen la corrida.

PERIODO CERRADO. Odoo no rechaza un pago con fecha bloqueada: lo registra con
fecha de hoy. Se leen los bloqueos justo antes de escribir y la fila espera en
PERIODO_CERRADO hasta que Finanzas abra el periodo.

Un cobro que Finanzas cancela en Odoo se vuelve a aplicar solo (REAPLICAR_DIAS),
como en Amazon.

VARIABLES
    MKP_COBROS_DESDE=AAAA-MM-DD   obligatoria, la decide Finanzas
    MKP_COBROS_DRY_RUN=0          escribe. En seco evalua la cola y lo que 03
                                  sembraria, sin escribir en Odoo ni en MySQL
    MKP_COBROS_MAX=20             cobros que se aplican por corrida
    MKP_COBROS_PAYMENT_IDS=a,b    opcional: solo esos
    MKP_CUPON_FACTURADO=retener   o 'aplicar': que hacer si la factura del 1a1
                                  ya incluye el cupon (decision de Finanzas)
    MKP_COBROS_REINTENTAR=1       vuelve a intentar los ERROR que agotaron sus 3
                                  intentos, despues de corregir la causa
    MKP_COBROS_CSV=archivo.csv    reporte, una linea por cobro
"""

import os
import re
import sys
import csv
import json
import logging
import xmlrpc.client
from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import combinations

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _mkp_common import (ENTORNO, FUENTE, IDEMPOTENCY_PREFIX, KESTRA_EXECUTION_ID, MARKETPLACE, MKP, ODOO_DB,
                         TBL_BILLING, TBL_PAYMENTS, OdooModelProxy, OdooWriteUncertain, a_float,
                         ahora_cdmx, get_account_id, get_db_connection, notify_slack, validar_entorno)
from mkp_sources import RETURN_DECIDIDO
from _mkp_cobros import (CENTAVO, CFG, DRY_RUN, ESPERA_CORTA, ESPERA_LARGA, ST_ALREADY_PAID,
                         ST_COBRO_REVISAR, ST_CXC, ST_ERROR, ST_FACTURA_REVISAR, ST_INCIERTO,
                         ST_MONTO_DIFF, ST_NO_INVOICE, ST_PAGO_DOBLE, ST_PAID, ST_PENDING, ST_PERIODO,
                         ST_PROCESSING, TOLERANCIA, leer_cobros, memo_de, primer_dia, ref_cupon)

ACCOUNT_CXC = FUENTE['cxc']
ACCOUNT_CENTAVOS = '704.23.001'
ACCOUNT_IVA_COBRADO = '208.01.001'
PAYMENT_METHOD_TRANSFERENCIA = 3      # l10n_mx_edi_payment_method_id, igual que ML y Amazon

MAX_COBROS = int(os.getenv('MKP_COBROS_MAX', '20') or 20)
SOLO_IDS = [p.strip() for p in os.getenv('MKP_COBROS_PAYMENT_IDS', '').split(',') if p.strip()]
CUPON_FACTURADO = os.getenv('MKP_CUPON_FACTURADO', 'retener').strip().lower()
REINTENTAR = os.getenv('MKP_COBROS_REINTENTAR', '0').strip() == '1'
REPORTE_CSV = os.getenv('MKP_COBROS_CSV', '').strip()

HORAS_INCIERTO = 2          # antes de resolver un cobro del que no se sabe el resultado
HORAS_ESPERA_CORTA = 12     # ERROR, NO_INVOICE y PERIODO_CERRADO
HORAS_ESPERA_LARGA = 72     # lo que alguien tiene que corregir
REAPLICAR_DIAS = 30
MAX_FALLOS = 3              # seguidos: algo esta mal en general, se detiene
MAX_INTENTOS = 3            # rechazos de Odoo a un mismo cobro
DIAS_SIN_FACTURA = 7        # pagado hace mas que esto y sin factura: se avisa
LOTE = 200                  # filas que se leen de Odoo por consulta; antes de escribir se relee cada una
PAGO_CANCELADO = ('canceled', 'cancel', 'rejected')
FALLOS = (ST_ERROR, ST_INCIERTO, ST_COBRO_REVISAR)


class NoAplicar(Exception):
    """La fila no se cobra: (estado, motivo). No se ha escrito nada en Odoo."""

    def __init__(self, estado, motivo):
        super().__init__(motivo)
        self.estado = estado


class CobroRevisar(Exception):
    """Lo que hay en Odoo no es lo esperado. No se reintenta."""


# =============================================================================
# CONFIGURACION EN ODOO (si algo no esta como Finanzas lo definio, se aborta)
# =============================================================================

def cargar_contexto(odoo):
    if CUPON_FACTURADO not in ('retener', 'aplicar'):
        raise Exception(f"MKP_CUPON_FACTURADO='{CUPON_FACTURADO}' invalido (retener | aplicar).")
    ctx = {'cxc': get_account_id(odoo, ACCOUNT_CXC), 'puente': get_account_id(odoo, CFG['puente']),
           'centavos': get_account_id(odoo, ACCOUNT_CENTAVOS)}
    if CFG['cupon']:
        ctx['cupon'] = get_account_id(odoo, CFG['cupon'])
        ctx['iva_cobrado'] = get_account_id(odoo, ACCOUNT_IVA_COBRADO)
    diario = odoo.execute_kw('account.journal', 'search_read', [[('code', '=', CFG['diario'])]],
                             {'fields': ['id', 'default_account_id', 'inbound_payment_method_line_ids']})
    if len(diario) != 1 or (diario[0]['default_account_id'] or [None])[0] != ctx['puente']:
        raise Exception(f"Se esperaba un diario {CFG['diario']} con la cuenta {CFG['puente']}: {diario}.")
    metodos = odoo.execute_kw('account.payment.method.line', 'read',
                              [diario[0]['inbound_payment_method_line_ids']], {'fields': ['payment_account_id']})
    metodos = [m['id'] for m in metodos if (m['payment_account_id'] or [None])[0] == ctx['puente']]
    if not metodos:
        raise Exception(f"El diario {CFG['diario']} no tiene un pago entrante con la cuenta {CFG['puente']}.")
    ctx['diario'], ctx['metodo'] = diario[0]['id'], metodos[0]
    ctx['bloqueo'] = fecha_bloqueada(odoo)
    log.info(f"Odoo cerrado hasta: {ctx['bloqueo'] or 'sin bloqueo'}")
    return ctx


# =============================================================================
# TABLA DE CONTROL
# =============================================================================

def leer_cola(cur, desde):
    """Primero lo que quedo a medias, luego lo nuevo y al final lo que espera."""
    corta, larga = ', '.join(['%s'] * len(ESPERA_CORTA)), ', '.join(['%s'] * len(ESPERA_LARGA))
    cur.execute(f"""
        SELECT id, mkp_order_id, payment_id, amount, date_released, status, error_log
        FROM {TBL_PAYMENTS}
        WHERE marketplace = %s AND date_released >= %s
          AND (status = %s
               OR (status = %s AND (%s OR (COALESCE(error_log, '') NOT LIKE %s
                                           AND processed_at < NOW() - INTERVAL %s HOUR)))
               OR (status IN (%s, %s) AND processed_at < NOW() - INTERVAL %s HOUR)
               OR (status IN ({corta}) AND (processed_at IS NULL OR processed_at < NOW() - INTERVAL %s HOUR))
               OR (status IN ({larga}) AND (processed_at IS NULL OR processed_at < NOW() - INTERVAL %s HOUR)))
        ORDER BY FIELD(status, %s, %s, %s) DESC, date_released, payment_id
    """, (MARKETPLACE, desde, ST_PENDING, ST_ERROR, REINTENTAR, f'INTENTO {MAX_INTENTOS}/%', HORAS_ESPERA_CORTA,
          ST_INCIERTO, ST_PROCESSING, HORAS_INCIERTO,
          *ESPERA_CORTA, HORAS_ESPERA_CORTA, *ESPERA_LARGA, HORAS_ESPERA_LARGA,
          ST_PENDING, ST_PROCESSING, ST_INCIERTO))
    return cur.fetchall()


def cola_en_seco(cur, desde, cola):
    """(cola, pagos dobles) con lo que 03 sembraria, para ver en seco la corrida completa."""
    cur.execute(f"SELECT payment_id FROM {TBL_PAYMENTS} WHERE marketplace = %s", (MARKETPLACE,))
    en_tabla = {r['payment_id'] for r in cur.fetchall()}
    filas, _, _ = leer_cobros(cur, desde)
    nuevas = [{'id': None, 'mkp_order_id': f['order_id'], 'payment_id': f['payment_id'], 'amount': f['amount'],
               'date_released': f['fecha'], 'status': f['status'], 'error_log': f['nota']}
              for f in filas if f['payment_id'] not in en_tabla]
    return cola + [f for f in nuevas if f['status'] == ST_PENDING], [f for f in nuevas if f['status'] == ST_PAGO_DOBLE]


def leer_abiertos(cur, desde):
    """Lo que 04 ya no toma solo y alguien tiene que resolver. Se lista en cada
    corrida: pagos dobles (F-81), cobros por revisar, rechazos agotados y pagos
    que llevan mas de DIAS_SIN_FACTURA sin factura."""
    cur.execute(f"""
        SELECT id, mkp_order_id, payment_id, amount, date_released, status, error_log
        FROM {TBL_PAYMENTS}
        WHERE marketplace = %s AND date_released >= %s
          AND (status IN (%s, %s) OR (status = %s AND error_log LIKE %s)
               OR (status = %s AND date_released < NOW() - INTERVAL %s DAY))
        ORDER BY status, date_released, payment_id
    """, (MARKETPLACE, desde, ST_PAGO_DOBLE, ST_COBRO_REVISAR, ST_ERROR, f'INTENTO {MAX_INTENTOS}/%',
          ST_NO_INVOICE, DIAS_SIN_FACTURA))
    return cur.fetchall()


def tomar(db, fila):
    """Candado: solo sigue quien logra pasar la fila a PROCESSING."""
    cur = db.cursor()
    cur.execute(f"UPDATE {TBL_PAYMENTS} SET status = %s, processed_at = NOW(), error_log = %s "
                f"WHERE id = %s AND status = %s AND (status <> %s OR processed_at < NOW() - INTERVAL %s HOUR)",
                (ST_PROCESSING, f"Ejecucion {KESTRA_EXECUTION_ID}", fila['id'], fila['status'],
                 ST_PROCESSING, HORAS_INCIERTO))
    db.commit()
    ganada = cur.rowcount > 0
    cur.close()
    return ganada


def cerrar(db, fila, estado, nota):
    cur = db.cursor()
    cur.execute(f"UPDATE {TBL_PAYMENTS} SET status = %s, error_log = %s, processed_at = NOW() WHERE id = %s",
                (estado, (nota or '')[:4000] or None, fila['id']))
    db.commit()
    cur.close()


def nota_de_error(fila, nota):
    """'INTENTO 2/3 | ...': el contador va en la nota, la tabla no tiene columna."""
    previo = None if REINTENTAR else re.match(r'INTENTO (\d+)/', fila.get('error_log') or '')
    return f"INTENTO {int(previo.group(1)) + 1 if previo else 1}/{MAX_INTENTOS} | {nota}"


def en_consulta(cur, sql, ids):
    """SELECT ... IN ({}) que no falla con la lista vacia."""
    if not ids:
        return []
    cur.execute(sql.format(', '.join(['%s'] * len(ids))), tuple(ids))
    return cur.fetchall()


def leer_mysql(cur, filas):
    """{orden: {sos, cupon, envio, cobros, reembolsos, devoluciones}}.
    cobros        pagos de la orden ya aplicados
    reembolsos    {payment_id: lo que TikTok desconto en esa misma liquidacion}
    devoluciones  [(producto, envio, cupon)] de cada devolucion ya resuelta"""
    ordenes = sorted({str(f['mkp_order_id']) for f in filas})
    datos = {o: {'sos': set(), 'cupon': 0.0, 'envio': 0.0, 'sin_orden': MKP == 'TIKTOK', 'cobros': [],
                 'reembolsos': {}, 'devoluciones': []}
             for o in ordenes}
    for b in en_consulta(cur, f"SELECT mkp_order_id, odoo_so_name FROM {TBL_BILLING} "
                              f"WHERE marketplace = '{MARKETPLACE}' AND odoo_so_name IS NOT NULL "
                              f"AND mkp_order_id IN ({{}})", ordenes):
        datos[b['mkp_order_id']]['sos'].add(b['odoo_so_name'])
    for p in en_consulta(cur, f"SELECT mkp_order_id, payment_id FROM {TBL_PAYMENTS} "
                              f"WHERE marketplace = '{MARKETPLACE}' AND status = '{ST_PAID}' "
                              f"AND mkp_order_id IN ({{}})", ordenes):
        datos[p['mkp_order_id']]['cobros'].append(p['payment_id'])
    if MKP == 'TIKTOK':
        for o in en_consulta(cur, "SELECT id, platform_discount, shipping_fee FROM somos_reyes.tiktok_orders "
                                  "WHERE id IN ({})", ordenes):
            datos[str(o['id'])].update(cupon=round(a_float(o['platform_discount']), 2),
                                       envio=round(a_float(o['shipping_fee']), 2), sin_orden=False)
        for t in en_consulta(cur, "SELECT statement_id, order_id, SUM(COALESCE(refund_subtotal, 0) + "
                                  "COALESCE(seller_discount_refund, 0)) AS reembolso "
                                  "FROM somos_reyes.tiktok_order_transactions WHERE order_id IN ({}) "
                                  "GROUP BY statement_id, order_id HAVING reembolso < 0", ordenes):
            datos[str(t['order_id'])]['reembolsos'][f"{t['statement_id']}:{t['order_id']}"] = \
                -round(a_float(t['reembolso']), 2)
        decididas = ', '.join(f"'{e}'" for e in RETURN_DECIDIDO)
        for r in en_consulta(cur, "SELECT order_id, refund_subtotal, refund_shipping_fee, discount_amount "
                                  f"FROM somos_reyes.tiktok_returns WHERE return_status IN ({decididas}) "
                                  "AND order_id IN ({})", ordenes):
            descuentos = json.loads(r['discount_amount'] or '[]') or []
            datos[str(r['order_id'])]['devoluciones'].append((
                round(a_float(r['refund_subtotal']), 2), round(a_float(r['refund_shipping_fee']), 2),
                round(sum(a_float(x.get('product_platform_discount')) for x in descuentos), 2)))
    return datos


# =============================================================================
# LECTURA DE ODOO, POR LOTE
# =============================================================================

CAMPOS_FACTURA = ['id', 'name', 'state', 'ref', 'invoice_origin', 'amount_total', 'amount_residual',
                  'payment_state', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_sat_state']


def pagos_con_memo(odoo, memos):
    """Pagos vivos con alguno de esos memos."""
    return odoo.execute_kw('account.payment', 'search_read',
                           [[('memo', 'in', list(memos)), ('state', 'not in', list(PAGO_CANCELADO))]],
                           {'fields': ['id', 'name', 'memo', 'amount', 'date', 'state', 'move_id']})


def leer_facturas(odoo, datos):
    """{orden: [facturas vivas]}, por los mismos caminos que 01: el origen, la
    referencia AUTOINV y la liga con la SO. Las de $0 no cuentan."""
    ordenes = list(datos)
    conocidas = {so: o for o, d in datos.items() for so in d['sos']}
    sos = odoo.execute_kw('sale.order', 'search_read',
                          [['|', ('channel_order_reference', 'in', ordenes), ('name', 'in', list(conocidas))]],
                          {'fields': ['name', 'channel_order_reference', 'invoice_ids']})
    orden_de_so, orden_de_factura = {}, {}
    for so in sos:
        orden = so['channel_order_reference'] if so['channel_order_reference'] in datos else conocidas.get(so['name'])
        if orden:
            orden_de_so[so['name']] = orden
            datos[orden]['sos'].add(so['name'])
            for i in so['invoice_ids']:
                orden_de_factura.setdefault(i, set()).add(orden)
    if not orden_de_so:
        return {o: [] for o in ordenes}
    nombres = list(orden_de_so)
    encontradas = odoo.execute_kw('account.move', 'search_read', [[
        ('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'), ('amount_total', '>', 0),
        '|', '|', ('invoice_origin', 'in', nombres), ('ref', 'in', [IDEMPOTENCY_PREFIX + n for n in nombres]),
        ('id', 'in', list(orden_de_factura))]], {'fields': CAMPOS_FACTURA, 'order': 'id asc'})
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', 'in', [f['id'] for f in encontradas]), ('account_type', '=', 'asset_receivable')]],
        {'fields': ['move_id', 'account_id']}) if encontradas else []
    cuentas = {}
    for l in lineas:
        cuentas.setdefault(l['move_id'][0], set()).add(tuple(l['account_id']))

    con_abono = [f['id'] for f in encontradas
                 if abs(a_float(f['amount_total']) - a_float(f['amount_residual'])) > CENTAVO]
    notas = odoo.execute_kw('account.move', 'search_read', [[
        ('move_type', '=', 'out_refund'), ('state', '=', 'posted'), ('reversed_entry_id', 'in', con_abono),
        ('ref', '=like', 'AUTONC:%')]],
        {'fields': ['reversed_entry_id', 'amount_total', 'amount_residual']}) if con_abono else []

    facturas = {o: [] for o in ordenes}
    for f in encontradas:
        f['cuentas'] = cuentas.get(f['id'], set())
        # Lo que ya conciliaron nuestras notas de credito de esta factura.
        f['nc'] = round(sum(a_float(n['amount_total']) - a_float(n['amount_residual'])
                            for n in notas if n['reversed_entry_id'][0] == f['id']), 2)
        duenas = set(orden_de_factura.get(f['id'], ()))
        for nombre in (f['invoice_origin'] or '', (f['ref'] or '')[len(IDEMPOTENCY_PREFIX):]):
            if nombre in orden_de_so:
                duenas.add(orden_de_so[nombre])
        for o in duenas:
            facturas[o].append(f)
    return facturas


# =============================================================================
# DECISION (sin Odoo ni MySQL: es lo que prueba test_mkp_cobros.py)
# =============================================================================

def vigentes(facturas):
    """Sin las que quedaron en cero por su nota de credito (refacturacion). Si
    todas lo estan, se devuelven todas."""
    if len(facturas) < 2:
        return facturas
    return [f for f in facturas if f['payment_state'] != 'reversed'] or facturas


def explicar_reembolso(reembolso, devoluciones):
    """(parte del cliente, cupon recuperado) de lo que TikTok desconto en UNA
    liquidacion, o None. La orden puede tener devoluciones de otra liquidacion: se
    buscan las que suman exactamente lo descontado. Si dos combinaciones distintas
    lo explican, no se adivina."""
    opciones = set()
    for n in range(1, len(devoluciones) + 1):
        for grupo in combinations(devoluciones[:10], n):
            producto, envio, cupon = (round(sum(x), 2) for x in zip(*grupo))
            if abs(producto + cupon - reembolso) <= 0.02:
                opciones.add((round(producto + envio, 2), cupon))
    return opciones.pop() if len(opciones) == 1 else None


def cupon_neto(fila, dato):
    """(cupon por asentar, parte del cliente). El cupon va sin lo que TikTok
    recupero en esta liquidacion."""
    reembolso = dato['reembolsos'].get(fila['payment_id'], 0.0)
    if not reembolso:
        return dato['cupon'], 0.0
    partes = explicar_reembolso(reembolso, dato['devoluciones'])
    if not partes or partes[1] > dato['cupon'] + CENTAVO:
        raise NoAplicar(ST_MONTO_DIFF, f"REEMBOLSO_SIN_EXPLICAR: TikTok desconto ${reembolso:,.2f} de este pago y "
                                       f"ninguna devolucion registrada da ese importe (hay {len(dato['devoluciones'])}).")
    return round(dato['cupon'] - partes[1], 2), partes[0]


def elegir_factura(facturas, dato, cxc):
    """La unica factura que puede recibir el cobro, o NoAplicar con la causa."""
    if not dato['sos']:
        raise NoAplicar(ST_NO_INVOICE, 'Sin SO en Odoo para la orden.')
    if not facturas:
        raise NoAplicar(ST_NO_INVOICE, f"Sin factura para {', '.join(sorted(dato['sos']))}.")
    facturas = vigentes(facturas)
    nombres = ', '.join(str(f['name'] or f"borrador {f['id']}") for f in facturas)
    if len(facturas) > 1:
        raise NoAplicar(ST_FACTURA_REVISAR, f"VARIAS_FACTURAS: {nombres}. Definir cual queda vigente.")
    f = facturas[0]
    if f['state'] != 'posted':
        raise NoAplicar(ST_NO_INVOICE, f"Factura en borrador: {nombres}.")
    if ',' in (f['invoice_origin'] or ''):
        raise NoAplicar(ST_FACTURA_REVISAR, f"FACTURA_GLOBAL: {nombres} es de varias SO.")
    # Una factura sin CFDI se va a cancelar y reemitir: el cobro quedaria colgado.
    if ENTORNO == 'prod' and not f['l10n_mx_edi_cfdi_uuid']:
        raise NoAplicar(ST_NO_INVOICE, f"FACTURA_SIN_CFDI: {nombres}. Se cobra cuando tenga timbre.")
    if str(f['l10n_mx_edi_cfdi_sat_state'] or '').startswith('cancel'):
        raise NoAplicar(ST_FACTURA_REVISAR, f"CANCELADA_EN_SAT: {nombres}.")
    fuera = sorted(nombre for cuenta, nombre in f['cuentas'] if cuenta != cxc)
    if fuera or not f['cuentas']:
        raise NoAplicar(ST_CXC, f"{nombres} esta en {', '.join(fuera) or 'ninguna cuenta por cobrar'}, "
                                f"no en {ACCOUNT_CXC}.")
    return f


def decidir(fila, dato, facturas, cxc):
    """{factura, pago, centavos, cupon, nota} o NoAplicar. pago = saldo + centavos."""
    f = elegir_factura(facturas, dato, cxc)
    monto, saldo = round(a_float(fila['amount']), 2), round(a_float(f['amount_residual']), 2)
    total = round(a_float(f['amount_total']), 2)
    otros = [c for c in dato['cobros'] if c != fila['payment_id']]
    if otros:
        raise NoAplicar(ST_PAGO_DOBLE, f"La orden ya se cobro con {', '.join(otros)}. Este pago de "
                                       f"${monto:,.2f} no se aplica: Finanzas lo reclama.")
    if saldo <= CENTAVO:
        raise NoAplicar(ST_ALREADY_PAID, f"{f['name']} ya no tiene saldo ({f['payment_state']}).")
    reembolso = dato['reembolsos'].get(fila['payment_id'], 0.0)
    abonado = round(total - saldo, 2)
    if abs(abonado) > CENTAVO and not (reembolso and abs(abonado - f['nc']) <= CENTAVO):
        raise NoAplicar(ST_FACTURA_REVISAR, f"CON_ABONOS: {f['name']} tiene saldo ${saldo:,.2f} de "
                                            f"${total:,.2f}: ya le aplicaron un pago o una nota de credito.")
    if dato['sin_orden']:
        raise NoAplicar(ST_MONTO_DIFF, 'SIN_ORDEN: no esta en tiktok_orders y no se sabe si llevo cupon.')

    cupon, devuelto = cupon_neto(fila, dato)
    dif = round(monto - cupon - saldo, 2)
    if abs(dif) <= TOLERANCIA:
        return {'factura': f, 'pago': round(saldo + dif, 2), 'centavos': dif, 'cupon': cupon, 'nota': ''}
    sin_restar = round(monto - saldo, 2)
    if reembolso and abonado < devuelto - TOLERANCIA:
        causa = (f"REEMBOLSO_EN_LA_LIQUIDACION: TikTok desconto ${reembolso:,.2f} de este mismo pago; espera la nota "
                 f"de credito por ${devuelto:,.2f}")
    elif reembolso:
        causa = f"REEMBOLSO_SIN_EXPLICAR: ya hay ${abonado:,.2f} en notas de credito y no cuadra"
    elif cupon and abs(sin_restar) <= TOLERANCIA:
        if CUPON_FACTURADO == 'aplicar':
            return {'factura': f, 'pago': monto, 'centavos': sin_restar, 'cupon': 0.0,
                    'nota': f"CUPON_FACTURADO ${cupon:,.2f}: ya esta en la venta, no se asienta aparte"}
        causa = f"CUPON_FACTURADO: la factura incluye el cupon de ${cupon:,.2f} que pago TikTok"
    elif dato['envio'] and abs(dif - dato['envio']) <= TOLERANCIA:
        causa = f"ENVIO_NO_FACTURADO: falta facturar ${dato['envio']:,.2f} de envio"
    else:
        causa = 'PAGADO_DE_MAS' if dif > 0 else 'PAGADO_DE_MENOS'
    raise NoAplicar(ST_MONTO_DIFF, f"{causa}. Pagado ${monto:,.2f} - cupon ${cupon:,.2f}; {f['name']} "
                                   f"${saldo:,.2f}; diferencia ${dif:+,.2f}.")


def partir_cupon(cupon):
    """(base, IVA) del cupon."""
    base = round(cupon / 1.16, 2)
    return base, round(cupon - base, 2)


# =============================================================================
# ESCRITURA
# =============================================================================

def pagar(odoo, ctx, d, fecha, memo):
    """Asistente nativo (como ML y Amazon): crea, publica y concilia en una sola
    transaccion, asi que el pago queda completo o no existe."""
    contexto = {'active_model': 'account.move', 'active_ids': [d['factura']['id']]}
    vals = {'journal_id': ctx['diario'], 'payment_method_line_id': ctx['metodo'], 'amount': d['pago'],
            'payment_date': fecha, 'communication': memo,
            'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA}
    if d['centavos']:
        vals.update({'payment_difference_handling': 'reconcile', 'writeoff_account_id': ctx['centavos'],
                     'writeoff_label': f'Centavos {memo}'})
    asistente = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': contexto})
    odoo.execute_kw('account.payment.register', 'action_create_payments', [[asistente]], {'context': contexto})


def buscar_cupon(odoo, payment_id):
    return odoo.execute_kw('account.move', 'search_read',
                           [[('ref', '=', ref_cupon(payment_id)), ('state', '!=', 'cancel')]],
                           {'fields': ['id', 'name', 'state', 'date']})


def asentar_cupon(odoo, ctx, fila, d, fecha):
    """Crea y publica el asiento del cupon, o termina uno que quedo en borrador."""
    previos = buscar_cupon(odoo, fila['payment_id'])
    if not previos:
        base, iva = partir_cupon(d['cupon'])
        texto = f"Cupon TikTok {fila['mkp_order_id']} | {d['factura']['name']}"
        move_id = odoo.execute_kw('account.move', 'create', [{
            'move_type': 'entry', 'journal_id': ctx['diario'], 'date': fecha, 'ref': ref_cupon(fila['payment_id']),
            'line_ids': [
                (0, 0, {'account_id': ctx['puente'], 'name': texto, 'debit': d['cupon'], 'credit': 0.0}),
                (0, 0, {'account_id': ctx['cupon'], 'name': texto, 'debit': 0.0, 'credit': base}),
                (0, 0, {'account_id': ctx['iva_cobrado'], 'name': texto, 'debit': 0.0, 'credit': iva})]}])
        odoo.execute_kw('account.move', 'action_post', [[move_id]])
    elif len(previos) == 1 and previos[0]['state'] == 'draft':
        odoo.execute_kw('account.move', 'action_post', [[previos[0]['id']]])


def fecha_bloqueada(odoo):
    """Ultima fecha cerrada en Odoo ('' si no hay). Los campos user_* ya traen las
    excepciones de bloqueo del usuario con el que corre el flujo."""
    campos = ['user_fiscalyear_lock_date', 'user_tax_lock_date', 'user_sale_lock_date', 'user_hard_lock_date']
    compania = odoo.execute_kw('res.company', 'search_read', [[]], {'fields': campos, 'order': 'id', 'limit': 1})[0]
    # Odoo manda '1-01-01' cuando no hay bloqueo.
    return max([str(compania[c])[:10].zfill(10) for c in campos if compania[c]] or [''])


def saldos_por_cuenta(odoo, move_id):
    """{cuenta: cargo - abono} de un asiento."""
    saldos = Counter()
    for l in odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', move_id)]],
                             {'fields': ['account_id', 'debit', 'credit']}):
        if l['account_id']:
            saldos[l['account_id'][0]] += a_float(l['debit']) - a_float(l['credit'])
    return {c: round(s, 2) for c, s in saldos.items() if abs(s) > CENTAVO}


def iva_al_cobro(odoo, factura_id):
    """True si alguna linea de la factura lleva IVA exigible al cobro."""
    return bool(odoo.execute_kw('account.move.line', 'search_count', [[
        ('move_id', '=', factura_id), ('display_type', '=', 'product'),
        ('tax_ids.tax_exigibility', '=', 'on_payment')]]))


def comprobar(odoo, ctx, fila, d, fecha, memo):
    """Lee lo que quedo en Odoo y lo compara con lo que se queria registrar."""
    factura = d['factura']
    pagos = pagos_con_memo(odoo, [memo])
    if len(pagos) != 1:
        raise CobroRevisar(f"{factura['name']}: {len(pagos)} pagos con el memo '{memo}'.")
    pago = pagos[0]
    if pago['state'] == 'draft' or not pago['move_id']:
        raise CobroRevisar(f"{pago['name']} quedo en {pago['state']}, sin asiento.")
    if str(pago['date'])[:10] != fecha:
        raise CobroRevisar(f"{pago['name']} quedo con fecha {pago['date']} y se pidio {fecha} (periodo cerrado?).")
    asiento = odoo.execute_kw('account.move', 'read', [[pago['move_id'][0]]], {'fields': ['state', 'date']})[0]
    if asiento['state'] != 'posted' or str(asiento['date'])[:10] != fecha:
        raise CobroRevisar(f"{pago['name']}: su asiento quedo {asiento['state']} con fecha {asiento['date']} y se "
                           f"pidio {fecha} (periodo cerrado?).")
    esperado = {ctx['puente']: d['pago'], ctx['cxc']: -round(d['pago'] - d['centavos'], 2)}
    if d['centavos']:
        esperado[ctx['centavos']] = -d['centavos']
    real = saldos_por_cuenta(odoo, pago['move_id'][0])
    if real != esperado:
        raise CobroRevisar(f"{pago['name']}: el asiento es {real} y se esperaba {esperado}.")
    saldo = a_float(odoo.execute_kw('account.move', 'read', [[factura['id']]],
                                    {'fields': ['amount_residual']})[0]['amount_residual'])
    if abs(saldo) > CENTAVO:
        raise CobroRevisar(f"{factura['name']} quedo con saldo ${saldo:,.2f} despues de {pago['name']}.")
    traslados = odoo.execute_kw('account.move', 'search_count', [[
        ('tax_cash_basis_origin_move_id', '=', factura['id']), ('state', '=', 'posted')]])
    al_cobro = iva_al_cobro(odoo, factura['id'])
    if al_cobro != bool(traslados):
        raise CobroRevisar(f"{factura['name']}: IVA {'al cobro sin' if al_cobro else 'al facturar con'} "
                           f"asiento de traslado a {ACCOUNT_IVA_COBRADO}.")

    nota = f"{pago['name']} {factura['name']} ${d['pago']:,.2f}"
    if d['centavos']:
        nota += f" | centavos {d['centavos']:+.2f}"
    if d['cupon']:
        cupones = buscar_cupon(odoo, fila['payment_id'])
        if len(cupones) != 1 or cupones[0]['state'] != 'posted':
            raise CobroRevisar(f"{pago['name']}: {len(cupones)} asientos de cupon {ref_cupon(fila['payment_id'])}.")
        if str(cupones[0]['date'])[:10] != fecha:
            raise CobroRevisar(f"{cupones[0]['name']}: el cupon quedo con fecha {cupones[0]['date']}, no {fecha}.")
        base, iva = partir_cupon(d['cupon'])
        real = saldos_por_cuenta(odoo, cupones[0]['id'])
        esperado = {c: m for c, m in ((ctx['puente'], d['cupon']), (ctx['cupon'], -base),
                                      (ctx['iva_cobrado'], -iva)) if m}
        if real != esperado:
            raise CobroRevisar(f"{cupones[0]['name']}: el asiento del cupon es {real}, no {esperado}.")
        nota += f" | cupon ${d['cupon']:,.2f} {cupones[0]['name']}"
    nota += f" | IVA {'al cobro' if al_cobro else 'al facturar'}"
    return nota + (f" | {d['nota']}" if d['nota'] else '')


def postear(odoo, factura_id, lineas):
    try:
        odoo.execute_kw('account.move', 'message_post', [factura_id],
                        {'body': '\n'.join(lineas), 'message_type': 'comment'})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            log.warning(f"No se pudo escribir la nota en la factura {factura_id}: {e}")


# =============================================================================
# UNA FILA
# =============================================================================

def retomar(odoo, ctx, fila, dato, facturas, pago):
    """El pago ya existe en Odoo (se perdio la respuesta o la corrida murio).
    No se vuelve a pagar: se completa el cupon si falta y se comprueba."""
    facturas = vigentes(facturas)
    if len(facturas) != 1 or abs(a_float(facturas[0]['amount_residual'])) > CENTAVO:
        raise CobroRevisar(f"{pago['name']} ya existe con el memo '{memo_de(fila['payment_id'])}' y no salda "
                           f"una unica factura de la orden.")
    f, monto = facturas[0], a_float(pago['amount'])
    saldado = a_float(f['amount_total']) - (f['nc'] if dato['reembolsos'].get(fila['payment_id']) else 0.0)
    # Pago + cupon tiene que ser todo lo que pago el marketplace. Si no (cambio
    # el cupon en la fuente entre un intento y otro), el dinero no esta completo.
    cupon = round(a_float(fila['amount']) - monto, 2)
    if abs(cupon) > CENTAVO:
        try:
            esperado, _ = cupon_neto(fila, dato)
        except NoAplicar as e:
            raise CobroRevisar(f"{pago['name']} ya existe y falta su cupon: {e}")
        if abs(cupon - esperado) > CENTAVO:
            raise CobroRevisar(f"{pago['name']} es de ${monto:,.2f} y pagaron ${a_float(fila['amount']):,.2f}: falta "
                               f"asentar ${cupon:,.2f} de cupon, pero hoy la fuente dice ${esperado:,.2f}.")
    return {'factura': f, 'pago': monto, 'centavos': round(monto - saldado, 2),
            'cupon': cupon if cupon > CENTAVO else 0.0, 'nota': 'YA_ESTABA_EN_ODOO'}


def procesar(odoo, ctx, fila, dato, facturas, pagos):
    """(estado, nota, decision). NoAplicar, CobroRevisar y OdooWriteUncertain
    los cierra run()."""
    memo, fecha = memo_de(fila['payment_id']), str(fila['date_released'])[:10]
    if len(pagos) > 1:
        raise CobroRevisar(f"{len(pagos)} pagos vivos con el memo '{memo}': {', '.join(p['name'] for p in pagos)}.")
    if pagos:
        d = retomar(odoo, ctx, fila, dato, facturas, pagos[0])
    else:
        d = decidir(fila, dato, facturas, ctx['cxc'])
    # Solo importa si falta escribir algo: un cobro completo se cierra igual.
    falta = not pagos or (d['cupon'] and not any(c['state'] == 'posted' for c in
                                                 buscar_cupon(odoo, fila['payment_id'])))
    if falta:
        bloqueo = ctx['bloqueo'] if DRY_RUN else fecha_bloqueada(odoo)
        if fecha <= bloqueo:
            raise NoAplicar(ST_PERIODO, f"El pago es del {fecha} y Odoo esta cerrado hasta el {bloqueo}. Se aplica "
                                        f"solo cuando Finanzas abra el periodo.")
    if DRY_RUN:
        return ST_PAID, f"SE APLICARIA {d['factura']['name']} ${d['pago']:,.2f} {d['nota']}".strip(), d

    if not pagos:
        # Revalidacion: lo leido por lote puede tener minutos. Sin estas dos
        # lecturas no se escribe.
        if pagos_con_memo(odoo, [memo]):
            raise NoAplicar(ST_ERROR, f"Aparecio un pago con el memo '{memo}' durante la corrida.")
        ahora = odoo.execute_kw('account.move', 'read', [[d['factura']['id']]],
                                {'fields': ['state', 'amount_residual']})[0]
        if ahora['state'] != 'posted' or abs(a_float(ahora['amount_residual'])
                                             - a_float(d['factura']['amount_residual'])) > CENTAVO:
            raise NoAplicar(ST_ERROR, f"{d['factura']['name']} cambio durante la corrida: {ahora}.")
        pagar(odoo, ctx, d, fecha, memo)
    if d['cupon']:
        asentar_cupon(odoo, ctx, fila, d, fecha)
    nota = comprobar(odoo, ctx, fila, d, fecha, memo)
    postear(odoo, d['factura']['id'], [
        f"COBRO DE {FUENTE['etiqueta'].upper()} APLICADO", memo, nota,
        f"Pagado por el marketplace (antes de comisiones y retenciones): ${a_float(fila['amount']):,.2f}",
        f'Ejecucion: {KESTRA_EXECUTION_ID}'])
    return ST_PAID, nota, d


def procesar_seguro(odoo, ctx, fila, dato, facturas, pagos):
    """procesar() con cada fallo traducido a su estado."""
    try:
        return procesar(odoo, ctx, fila, dato, facturas, pagos)
    except NoAplicar as e:
        return e.estado, str(e), None
    except CobroRevisar as e:
        return ST_COBRO_REVISAR, str(e), None
    except OdooWriteUncertain as e:
        return ST_INCIERTO, f"Odoo no respondio: {e}. Se busca el pago antes de seguir.", None
    except xmlrpc.client.Fault as e:
        # Odoo deshizo ESA llamada. Si antes ya se habia pagado, el memo lo dice
        # en la siguiente corrida y se retoma sin volver a pagar.
        return ST_ERROR, f"Odoo rechazo la operacion: {(e.faultString or '')[-600:]}", None
    except Exception as e:
        # Pudo fallar una lectura despues de escribir: se trata como incierto.
        return ST_INCIERTO, f"Error no controlado: {type(e).__name__}: {e}", None


# =============================================================================
# COBROS CANCELADOS EN ODOO
# =============================================================================

def reabrir_cancelados(odoo, db):
    """Un cobro que Finanzas cancelo en Odoo, sin otro pago vivo con el mismo
    memo, vuelve a la cola para aplicarse contra la factura vigente."""
    desde = (datetime.now(timezone.utc) - timedelta(days=REAPLICAR_DIAS)).strftime('%Y-%m-%d %H:%M:%S')
    cancelados = {p['memo'] for p in odoo.execute_kw('account.payment', 'search_read', [[
        ('state', 'in', list(PAGO_CANCELADO)), ('write_date', '>=', desde),
        ('memo', '=like', memo_de('') + '%')]], {'fields': ['memo']})}
    if not cancelados:
        return []
    vivos = {p['memo'] for p in pagos_con_memo(odoo, cancelados)}
    reabiertos, cur = [], db.cursor()
    for memo in sorted(cancelados - vivos):
        payment_id = memo[len(memo_de('')):]
        if DRY_RUN:
            reabiertos.append(payment_id)
            continue
        cur.execute(f"UPDATE {TBL_PAYMENTS} SET status = %s, error_log = %s "
                    f"WHERE marketplace = %s AND payment_id = %s AND status = %s",
                    (ST_PENDING, 'REAPLICAR: el pago se cancelo en Odoo.', MARKETPLACE, payment_id, ST_PAID))
        reabiertos += [payment_id] if cur.rowcount else []
    db.commit()
    cur.close()
    return reabiertos


# =============================================================================
# CORRIDA
# =============================================================================

def run():
    validar_entorno()
    desde = primer_dia()
    log.info('=' * 82)
    log.info(f"Loader de cobros {MARKETPLACE} | {ENTORNO.upper()} | Odoo {ODOO_DB} | {TBL_PAYMENTS} | "
             f"pagos desde {desde}{' | EN SECO' if DRY_RUN else f' | tope {MAX_COBROS}'}")
    log.info('=' * 82)
    odoo = OdooModelProxy()
    ctx = cargar_contexto(odoo)
    db = get_db_connection()
    resultados, aplicados, seguidos, detenida = [], 0, 0, False
    try:
        reabiertos = reabrir_cancelados(odoo, db)
        if reabiertos:
            log.info(f"Cancelados en Odoo que se vuelven a aplicar: {', '.join(reabiertos)}")
        cur = db.cursor(dictionary=True)
        cola, dobles = leer_cola(cur, desde), []
        if DRY_RUN:
            cola, dobles = cola_en_seco(cur, desde, cola)
        if SOLO_IDS:
            cola = [f for f in cola if f['payment_id'] in SOLO_IDS]
        log.info(f"{len(cola)} cobro(s) en la cola.")
        for i in range(0, len(cola), LOTE):
            if detenida or (not DRY_RUN and aplicados >= MAX_COBROS):
                break
            lote = cola[i:i + LOTE]
            datos = leer_mysql(cur, lote)
            db.commit()                      # siguiente lote: lectura fresca
            facturas = leer_facturas(odoo, datos)
            pagos = {}
            for p in pagos_con_memo(odoo, [memo_de(f['payment_id']) for f in lote]):
                pagos.setdefault(p['memo'], []).append(p)
            for fila in lote:
                if not DRY_RUN and aplicados >= MAX_COBROS:
                    break
                if not DRY_RUN and not tomar(db, fila):
                    continue
                orden = str(fila['mkp_order_id'])
                estado, nota, d = procesar_seguro(odoo, ctx, fila, datos[orden], facturas[orden],
                                                  pagos.get(memo_de(fila['payment_id']), []))
                if estado == ST_ERROR:
                    nota = nota_de_error(fila, nota)
                if not DRY_RUN:
                    cerrar(db, fila, estado, nota)
                    log.info(f"{fila['payment_id']} ${a_float(fila['amount']):,.2f} -> {estado}: {nota}")
                if estado == ST_PAID:
                    aplicados += 1
                    datos[orden]['cobros'].append(fila['payment_id'])
                resultados.append((fila, estado, nota, d))
                seguidos = seguidos + 1 if estado in FALLOS else 0
                if seguidos >= MAX_FALLOS and not DRY_RUN:
                    detenida = True
                    break
        db.commit()
        vistos = {f['payment_id'] for f, _, _, _ in resultados}
        abiertos = [f for f in leer_abiertos(cur, desde) + dobles if f['payment_id'] not in vistos]
        cur.close()
    finally:
        db.close()
    reportar(resultados, detenida, abiertos)
    if detenida:
        raise Exception(f"{MAX_FALLOS} fallos seguidos: se detuvo la corrida. Ultimo: {resultados[-1][2]}")


def causa_de(estado, nota):
    """'MONTO_DIFF / ENVIO_NO_FACTURADO': para agrupar el resumen."""
    marca = re.sub(r'^INTENTO \d+/\d+ \| ', '', nota or '').split(':')[0].split('.')[0]
    return f"{estado} / {marca}" if marca.isupper() and ' ' not in marca else estado


def reportar(resultados, detenida, abiertos=()):
    log.info('')
    log.info(f"{'[EN SECO] ' if DRY_RUN else ''}RESUMEN {MARKETPLACE}")
    cuenta, montos = Counter(), Counter()
    for fila, estado, nota, _ in resultados:
        cuenta[causa_de(estado, nota)] += 1
        montos[causa_de(estado, nota)] += a_float(fila['amount'])
    lineas = [f"{causa}: {n} (${montos[causa]:,.2f})" for causa, n in cuenta.most_common()]
    for l in lineas:
        log.info(f"  {l}")
    # Se reevaluan en cada corrida, pero si la factura no llega alguien tiene que verlo.
    limite = str((ahora_cdmx() - timedelta(days=DIAS_SIN_FACTURA)).date())
    viejos = [f for f, e, _, _ in resultados if e == ST_NO_INVOICE and str(f['date_released'])[:10] < limite]
    if viejos:
        lineas.append(f"Pagados hace mas de {DIAS_SIN_FACTURA} dias y sin factura: {len(viejos)} "
                      f"(${sum(a_float(f['amount']) for f in viejos):,.2f})")
        log.warning(f"  {lineas[-1]}")
    # Abiertos de otras corridas: nadie los vuelve a tomar solo, hay que recordarlos.
    por_resolver = Counter()
    for a in abiertos:
        por_resolver[a['status']] += 1
    pendientes = ', '.join(f'{n} {e}' for e, n in por_resolver.most_common())
    if pendientes:
        log.warning(f"  Abiertos de corridas anteriores: {pendientes}")
    hechos = [d for _, estado, _, d in resultados if estado == ST_PAID and d]
    log.info(f"  Pagos ${sum(d['pago'] for d in hechos):,.2f} | cupones ${sum(d['cupon'] for d in hechos):,.2f} "
             f"| centavos ${sum(d['centavos'] for d in hechos):+,.2f}")
    if REPORTE_CSV:
        with open(REPORTE_CSV, 'w', newline='', encoding='utf-8-sig') as fh:
            w = csv.writer(fh)
            w.writerow(['marketplace', 'orden', 'payment_id', 'fecha_pago', 'pagado', 'resultado', 'factura',
                        'pago_factura', 'cupon', 'centavos', 'nota'])
            for fila, estado, nota, d in resultados:
                w.writerow([MARKETPLACE, fila['mkp_order_id'], fila['payment_id'], str(fila['date_released'])[:10],
                            f"{a_float(fila['amount']):.2f}", ('SE_APLICARIA' if DRY_RUN and estado == ST_PAID
                                                              else estado),
                            d['factura']['name'] if d else '', f"{d['pago']:.2f}" if d else '',
                            f"{d['cupon']:.2f}" if d else '', f"{d['centavos']:.2f}" if d else '', nota])
            for a in abiertos:
                w.writerow([MARKETPLACE, a['mkp_order_id'], a['payment_id'], str(a['date_released'])[:10],
                            f"{a_float(a['amount']):.2f}", a['status'], '', '', '', '', a['error_log'] or ''])
    antiguos = {f['payment_id'] for f in viejos}
    revisar = [f"{f['payment_id']} {e}: {n}" for f, e, n, _ in resultados if f['payment_id'] in antiguos][:5]
    revisar += [f"{f['payment_id']} {e}: {n}" for f, e, n, _ in resultados
               if e in (ST_CXC, ST_FACTURA_REVISAR, ST_PAGO_DOBLE, ST_MONTO_DIFF, ST_PERIODO, *FALLOS)]
    revisar += [f"{a['payment_id']} ${a_float(a['amount']):,.2f} {a['status']}: {a['error_log'] or ''}" for a in abiertos]
    if revisar and not DRY_RUN:
        notify_slack(f":warning: *Cobros de {MARKETPLACE}: {len(revisar)} por revisar* (`{KESTRA_EXECUTION_ID}`)"
                     f"{' - CORRIDA DETENIDA' if detenida else ''}\n" + '\n'.join(lineas) + '\n'
                     + (f'Abiertos de corridas anteriores: {pendientes}\n' if pendientes else '')
                     + '\n'.join(revisar[:10]))


if __name__ == '__main__':
    try:
        run()
    except Exception as e:
        log.error(f'Fallo en el loader de cobros: {e}')
        sys.exit(1)
