"""
08_miner_wm_payments.py
-----------------------
MINER DE COBROS DE WALMART

Lee somos_reyes.wm_payments_report y deja en finance.mkp_payments_* una fila por
linea de venta liberada en cada corte semanal. No toca Odoo.

Perfil del reporte (24-dic-2026, detalle en test/.../DISENO_COBROS_WALMART.md):
  - Un renglon por pieza: 4 piezas son 4 renglones de 1,599.00. Se suman por
    linea y corte. No son duplicados.
  - Una linea puede liberarse en varios cortes (76 casos legitimos desde abril).
  - Walmart SI ha pagado dos veces: 52 lineas del 23-sep se repitieron el 30-sep
    y las reverso el 11-nov y el 9-dic. Por eso se compara lo acumulado contra la orden
    (EXCEDE_ORDEN) en vez de confiar en el reporte.
  - Los reversos son 'Venta' con importe negativo.

La venta de una linea con reverso NO se aplica: queda en CON_REVERSO hasta que
Finanzas defina como se registra el dinero que Walmart regreso.

Una fila ya aplicada nunca se reabre. Si Walmart la reversa despues, se reporta.

VARIABLES
  WM_COBROS_DESDE=AAAA-MM-DD   primer corte (obligatoria, la decide Finanzas)
  WM_COBROS_CORTE=AAAA-MM-DD   opcional: solo ese corte
  WM_COBROS_DRY_RUN=0          escribe en la tabla (por defecto solo reporta)
"""

import sys
import logging
from collections import defaultdict

from _wm_common import (MARKETPLACE, a_float, banner, configurar_log, get_db_connection, lotes)
from _wm_cobros_common import (
    COBROS_CORTE, DRY_RUN, ESTADOS_ESPERA, ESTADOS_MINER, ST_ALREADY_PAID, ST_CON_REVERSO,
    ST_EXCEDE_ORDEN, ST_PAID, ST_PENDING, ST_SIN_ORDEN, TBL_PAYMENTS, TOLERANCIA_CENTAVOS,
    armar_payment_id, linea_de, primer_corte, validar_fecha)

log = logging.getLogger(__name__)

# Todas las ventas, sin filtro de fecha: hace falta lo liberado ANTES del primer
# corte para saber si una linea ya estaba pagada.
QUERY_VENTAS = """
    SELECT payment_date, order_line_number, amount
    FROM somos_reyes.wm_payments_report
    WHERE concept = 'Venta'
    ORDER BY payment_date, fila_reporte
"""

# Total por concepto: el neto del corte es lo que debe llegar al banco.
QUERY_CORTES = """
    SELECT payment_date,
           SUM(IF(concept = 'Venta' AND amount > 0, amount, 0)) AS ventas,
           SUM(IF(concept = 'Venta' AND amount < 0, amount, 0)) AS reversos,
           SUM(IF(concept LIKE 'Retencion%', amount, 0))        AS retenciones,
           SUM(IF(concept <> 'Venta' AND concept NOT LIKE 'Retencion%', amount, 0)) AS cargos,
           SUM(amount) AS neto,
           MAX(fila_reporte) - COUNT(*) AS filas_faltantes
    FROM somos_reyes.wm_payments_report
    WHERE payment_date >= %s
    GROUP BY payment_date
    ORDER BY payment_date
"""


# =============================================================================
# CLASIFICACION (sin base de datos: es lo que prueba test_cobros_wm.py)
# =============================================================================

def lineas_de_la_ventana(ventas, desde, corte=None):
    """Lineas con venta liberada en los cortes que se van a minar."""
    return sorted({linea_de(v['order_line_number']) for v in ventas
                   if a_float(v['amount']) > 0 and v['payment_date'] >= desde
                   and (corte is None or v['payment_date'] == corte)})


def clasificar(ventas, ordenes, desde, corte=None):
    """Una fila por (corte, linea) con su importe y estado.

    ventas   renglones 'Venta' del reporte, de todas las fechas
    ordenes  {linea: total de la linea en wm_order_line}
    """
    liberado = defaultdict(lambda: defaultdict(float))   # linea -> corte -> importe
    reversado = defaultdict(float)
    for v in ventas:
        linea, importe = linea_de(v['order_line_number']), a_float(v['amount'])
        if importe > 0:
            liberado[linea][v['payment_date']] += importe
        else:
            reversado[linea] += importe

    filas = []
    for linea in lineas_de_la_ventana(ventas, desde, corte):
        acumulado = 0.0
        for fecha in sorted(liberado[linea]):
            importe = round(liberado[linea][fecha], 2)
            acumulado = round(acumulado + importe, 2)
            if fecha < desde or (corte and fecha != corte):
                continue
            estado, nota = ST_PENDING, None
            total = ordenes.get(linea)
            if reversado[linea]:
                estado = ST_CON_REVERSO
                nota = (f"Walmart libero {sum(liberado[linea].values()):.2f} y reverso "
                        f"{reversado[linea]:.2f} de esta linea.")
            elif total is None:
                estado, nota = ST_SIN_ORDEN, 'La linea no existe en wm_order_line.'
            elif acumulado > total + TOLERANCIA_CENTAVOS:
                estado = ST_EXCEDE_ORDEN
                nota = (f"Con este corte Walmart ha liberado {acumulado:.2f} y la linea vale "
                        f"{total:.2f}: posible pago repetido.")
            filas.append({'pedido': linea.split('-')[0], 'fecha': fecha, 'importe': importe,
                          'payment_id': armar_payment_id(fecha, linea),
                          'estado': estado, 'nota': nota})
    return filas


def decidir_cambio(existente, fila):
    """Que hacer con una fila que ya esta en la tabla: 'actualizar', 'nada' o
    'avisar' (ya se aplico y el reporte de Walmart cambio)."""
    estado = existente['status']
    distinto = abs(a_float(existente['amount']) - fila['importe']) > 0.005
    if estado in ESTADOS_MINER:
        return 'actualizar' if distinto or estado != fila['estado'] else 'nada'
    if estado in ESTADOS_ESPERA:
        # 09 la tiene en espera: solo cambia si aparecio un reverso o un exceso.
        return 'actualizar' if distinto or fila['estado'] != ST_PENDING else 'nada'
    if estado in (ST_PAID, ST_ALREADY_PAID) and (distinto or fila['estado'] != ST_PENDING):
        return 'avisar'
    return 'nada'      # PROCESSING, COBRO_INCIERTO, COBRO_REVISAR: son de 09


# =============================================================================
# BASE DE DATOS
# =============================================================================

def leer_ordenes(cursor, lineas):
    """{linea: precio unitario con IVA x cantidad}."""
    ordenes = {}
    for grupo in lotes(lineas, 500):
        cursor.execute(f"""
            SELECT so_prime_line_sub_line_no AS linea,
                   SUM(unit_price_amount * COALESCE(order_line_quantity, 1)) AS total
            FROM somos_reyes.wm_order_line
            WHERE so_prime_line_sub_line_no IN ({', '.join(['%s'] * len(grupo))})
            GROUP BY so_prime_line_sub_line_no
        """, tuple(grupo))
        ordenes.update({r['linea']: a_float(r['total']) for r in cursor.fetchall()
                        if r['total'] is not None})
    return ordenes


def leer_existentes(cursor):
    cursor.execute(f"SELECT id, payment_id, amount, status FROM {TBL_PAYMENTS} "
                   f"WHERE marketplace = %s", (MARKETPLACE,))
    return {r['payment_id']: r for r in cursor.fetchall()}


def guardar(db, filas, existentes):
    """Inserta lo nuevo y refresca lo que sigue abierto. El UPDATE exige el
    estado que se leyo: si 09 tomo la fila mientras tanto, no se toca."""
    res = {'nuevas': 0, 'actualizadas': 0, 'sin_cambio': 0, 'avisos': []}
    nuevas = []
    cursor = db.cursor()
    for f in filas:
        ya = existentes.get(f['payment_id'])
        accion = decidir_cambio(ya, f) if ya else 'insertar'
        if accion == 'insertar':
            res['nuevas'] += 1
            nuevas.append((MARKETPLACE, f['pedido'], f['payment_id'], f['importe'], f['fecha'],
                           f['estado'], f['nota']))
        elif accion == 'actualizar':
            res['actualizadas'] += 1
            if not DRY_RUN:
                cursor.execute(f"""
                    UPDATE {TBL_PAYMENTS} SET amount = %s, status = %s, error_log = %s
                    WHERE id = %s AND status = %s
                """, (f['importe'], f['estado'], f['nota'], ya['id'], ya['status']))
        elif accion == 'avisar':
            res['avisos'].append(f"{f['payment_id']}: aplicado por {a_float(ya['amount']):,.2f}; "
                                 f"ahora {f['importe']:,.2f}. {f['nota'] or ''}")
        else:
            res['sin_cambio'] += 1
    if not DRY_RUN:
        # Por lotes: un corte trae hasta 1,700 filas y la base es remota. Todo va
        # en una transaccion: se guarda la corrida completa o nada.
        for grupo in lotes(nuevas, 500):
            cursor.executemany(f"""
                INSERT INTO {TBL_PAYMENTS}
                    (marketplace, mkp_order_id, payment_id, amount, date_released, status, error_log)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, grupo)
        db.commit()
    cursor.close()
    return res


# =============================================================================
# REPORTE
# =============================================================================

def reportar(filas, cortes, res):
    log.info('')
    log.info('POR CORTE. El neto es lo que debe llegar al banco: cuadrarlo antes de aplicar.')
    log.info(f"  {'corte':<12}{'ventas':>14}{'reversos':>13}{'retenciones':>13}{'cargos':>14}"
             f"{'neto':>14}{'filas sin cargar':>18}")
    for c in cortes:
        log.info(f"  {str(c['payment_date']):<12}{a_float(c['ventas']):>14,.2f}"
                 f"{a_float(c['reversos']):>13,.2f}{a_float(c['retenciones']):>13,.2f}"
                 f"{a_float(c['cargos']):>14,.2f}{a_float(c['neto']):>14,.2f}"
                 f"{int(c['filas_faltantes'] or 0):>18}")
    log.info('')
    log.info('COBROS POR ESTADO:')
    for estado in ESTADOS_MINER:
        grupo = [f for f in filas if f['estado'] == estado]
        log.info(f"  {estado:<14}{len(grupo):>6}{sum(f['importe'] for f in grupo):>16,.2f}")
        if estado != ST_PENDING:
            for f in grupo[:5]:
                log.info(f"      {f['payment_id']}  {f['importe']:,.2f}  {f['nota']}")
    log.info('')
    log.info(f"{'[EN SECO] ' if DRY_RUN else ''}Nuevas {res['nuevas']} | actualizadas "
             f"{res['actualizadas']} | sin cambio {res['sin_cambio']}")
    if res['avisos']:
        log.warning(f"{len(res['avisos'])} cobro(s) YA APLICADOS cambiaron en el reporte de Walmart:")
        for a in res['avisos'][:20]:
            log.warning(f"  {a}")


def run():
    desde = primer_corte()
    corte = validar_fecha(COBROS_CORTE, 'WM_COBROS_CORTE') if COBROS_CORTE else None
    if corte and corte < desde:
        raise Exception(f"El corte {corte} es anterior a WM_COBROS_DESDE ({desde}).")

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    if DRY_RUN:
        cursor.execute('SET SESSION TRANSACTION READ ONLY')
    cursor.execute(QUERY_VENTAS)
    ventas = cursor.fetchall()
    lineas = lineas_de_la_ventana(ventas, desde, corte)
    if not lineas:
        log.info(f"Sin ventas liberadas desde {corte or desde}.")
        db.close()
        return
    ordenes = leer_ordenes(cursor, lineas)
    filas = clasificar(ventas, ordenes, desde, corte)
    cursor.execute(QUERY_CORTES, (corte or desde,))
    cortes = [c for c in cursor.fetchall() if not corte or c['payment_date'] == corte]
    existentes = leer_existentes(cursor)
    cursor.close()
    res = guardar(db, filas, existentes)
    db.close()
    reportar(filas, cortes, res)


if __name__ == '__main__':
    configurar_log()
    banner(f"08 - MINER DE COBROS DE WALMART{' | EN SECO' if DRY_RUN else ''}")
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el miner de cobros: {e}')
        sys.exit(1)
