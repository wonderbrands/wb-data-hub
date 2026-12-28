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

SI EL REPORTE CAMBIA (Data recarga cortes: el 21-nov recargo siete)
  - Pieza = linea + envio + renglon del envio. Es unica en un corte; si aparece en
    dos cortes es un pago repetido (asi salen los 53 que hubo desde abril).
  - Renglon que desaparece sin haberse aplicado: RETIRADO. Si vuelve, se reabre.
  - Cobro YA APLICADO que desaparece (p. ej. Data corrige la fecha del corte): se
    avisa, y lo nuevo de esa linea queda en CORTE_CAMBIO. Sin esto la misma venta
    se cobraria dos veces, una por fecha.
  - Cobro ya aplicado cuyo importe cambia: se avisa por Slack.

CORTE SOSPECHOSO: no se toca ninguna de sus filas y se avisa. Ver revisar_corte().
Si es legitimo, se corre una vez con WM_COBROS_CORTE y WM_COBROS_DEPOSITO: cuando
el neto cuadra con el banco el corte se acepta, y queda aceptado mientras sus
lineas no cambien.
Los renglones sueltos que faltan (de 4 a 20 por corte) son normales: cortes con
faltantes sueltos cuadran con el banco al centavo.

VARIABLES
  WM_COBROS_DESDE=AAAA-MM-DD   primer corte (obligatoria, la decide Finanzas)
  WM_COBROS_CORTE=AAAA-MM-DD   opcional: solo ese corte
  WM_COBROS_DEPOSITO=747431.76 opcional, con WM_COBROS_CORTE: importe del deposito en el
                               banco. Si el neto del corte difiere mas de $1, aborta
  WM_COBROS_DRY_RUN=0          escribe en la tabla (por defecto solo reporta)
"""

import os
import sys
import logging
from collections import defaultdict

from _wm_common import (KESTRA_EXECUTION_ID, MARKETPLACE, a_float, banner, configurar_log,
                        get_db_connection, lotes, notify_slack)
from _wm_cobros_common import (
    COBROS_CORTE, DRY_RUN, ESTADOS_ESCRITOS, ESTADOS_ESPERA, ESTADOS_MINER, ST_CON_REVERSO,
    ST_CORTE_CAMBIO, ST_EXCEDE_ORDEN, ST_PENDING, ST_RETIRADO, ST_SIN_ORDEN, TBL_PAYMENTS,
    TOLERANCIA_CENTAVOS, armar_payment_id, fecha_de_payment_id, linea_de, linea_de_payment_id,
    primer_corte, validar_fecha)

log = logging.getLogger(__name__)

DEPOSITO = os.getenv('WM_COBROS_DEPOSITO', '').strip()      # acepta 747,431.76 y $747,431.76

# Corte sospechoso. En los 15 cortes de sep a dic solo faltan renglones sueltos, y
# cada venta trae su comision (difieren en 1 como mucho), salvo el 23 y el 30-sep:
# los dos en que Walmart pago ventas viejas repetidas (28 ventas sin comision).
MINUTOS_REPOSO = 120          # la carga dura menos de un minuto; a medias, no se lee
MAX_BLOQUE_FALTANTE = 5       # renglones seguidos que faltan: se perdio un lote de la carga
MAX_VENTAS_SIN_COMISION = 5

# Todas las ventas, sin filtro de fecha: hace falta lo liberado ANTES del primer
# corte para saber si una linea ya estaba pagada.
QUERY_VENTAS = """
    SELECT payment_date, order_line_number, amount, shipment_number, fulfillment_lineid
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
           MAX(fila_reporte) - COUNT(*) AS filas_faltantes,
           MAX(fila_reporte - anterior - 1) AS mayor_bloque,
           SUM(concept = 'Venta' AND amount > 0) AS n_ventas,
           SUM(concept = 'Comision' AND amount < 0) AS n_comisiones,
           TIMESTAMPDIFF(MINUTE, MAX(COALESCE(updated_at, inserted_at)), NOW()) AS minutos
    FROM (SELECT payment_date, fila_reporte, concept, amount, inserted_at, updated_at,
                 LAG(fila_reporte, 1, 0) OVER (PARTITION BY payment_date ORDER BY fila_reporte) AS anterior
          FROM somos_reyes.wm_payments_report
          WHERE payment_date >= %s) r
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


def pieza_de(v):
    """Identidad de la pieza vendida, o None si el renglon no trae envio."""
    if not v.get('shipment_number'):
        return None
    return linea_de(v['order_line_number']), v['shipment_number'], v.get('fulfillment_lineid')


def piezas_repetidas(ventas):
    """{(linea, corte): [corte en que salio antes, importe repetido]}. Si se repite
    dentro del mismo corte, el corte anterior es el propio."""
    primera, repetidas = {}, {}
    for v in ventas:
        pieza, fecha = pieza_de(v), v['payment_date']
        if pieza is None or a_float(v['amount']) <= 0:
            continue
        if pieza in primera:
            r = repetidas.setdefault((pieza[0], fecha), [primera[pieza], 0.0])
            r[1] = round(r[1] + a_float(v['amount']), 2)
        else:
            primera[pieza] = fecha
    return repetidas


def revisar_corte(c, repetidas, aceptado=False):
    """Por que no confiar todavia en un corte; None si esta bien.

    aceptado: su neto cuadro con el deposito. Entonces esta completo aunque falle
    otra senal, y las piezas repetidas las aparta clasificar() linea por linea."""
    if int(c['minutos'] or 0) < MINUTOS_REPOSO:
        return f"se cargo o cambio hace {c['minutos']} min; se espera a que quede estable"
    if aceptado:
        return None
    if int(c['mayor_bloque'] or 0) > MAX_BLOQUE_FALTANTE:
        return f"faltan {c['mayor_bloque']} renglones seguidos: carga incompleta"
    if abs(int(c['n_ventas'] or 0) - int(c['n_comisiones'] or 0)) > MAX_VENTAS_SIN_COMISION:
        return f"trae {c['n_ventas']} ventas y {c['n_comisiones']} comisiones: carga incompleta o ventas de otro corte"
    if repetidas:
        return f"{repetidas} linea(s) con piezas repetidas: carga duplicada"
    return None


def corte_ya_tomado(fecha, existentes, publicadas):
    """True si la tabla ya tiene exactamente las lineas que el reporte trae de ese
    corte: ya se acepto y no ha cambiado. Con una linea de mas o de menos, no."""
    en_tabla = {i for i, r in existentes.items() if fecha_de_payment_id(i) == fecha and r['status'] != ST_RETIRADO}
    return bool(en_tabla) and en_tabla == {i for i in publicadas if fecha_de_payment_id(i) == fecha}


def leer_deposito(texto):
    try:
        return float(texto.replace(',', '').replace('$', '').strip())
    except ValueError:
        raise Exception(f"WM_COBROS_DEPOSITO='{texto}' no es un importe. Ejemplo: 747,431.76")


def cobros_perdidos(existentes, publicadas, desde):
    """Filas de la tabla que el reporte ya no trae: (por retirar, escritas en Odoo)."""
    retirar, escritas = [], []
    for payment_id, r in existentes.items():
        if fecha_de_payment_id(payment_id) < desde or payment_id in publicadas:
            continue
        if r['status'] in ESTADOS_ESCRITOS:
            escritas.append(r)
        elif r['status'] != ST_RETIRADO:
            retirar.append(r)
    return retirar, escritas


def clasificar(ventas, ordenes, desde, corte=None, escritas=()):
    """Una fila por (corte, linea) con su importe y estado.

    ventas    renglones 'Venta' del reporte, de todas las fechas
    ordenes   {linea: total de la linea en wm_order_line}
    escritas  cobros con pago en Odoo que el reporte ya no trae
    """
    repetidas = piezas_repetidas(ventas)
    perdidos = {linea_de_payment_id(r['payment_id']): r['payment_id'] for r in escritas}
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
            if linea in perdidos:
                estado = ST_CORTE_CAMBIO
                nota = (f"El cobro {perdidos[linea]} ya se aplico y el reporte ya no lo trae: puede ser "
                        f"la misma venta con otra fecha. Como resolverlo: README, Cobros.")
            elif (linea, fecha) in repetidas:
                estado = ST_EXCEDE_ORDEN
                antes, repetido = repetidas[(linea, fecha)]
                nota = f"Pago repetido por {repetido:.2f}: la misma pieza ya salio en el corte {antes}."
                if importe - repetido > 0.005:
                    nota += f" Otros {importe - repetido:.2f} son de piezas nuevas y quedan retenidos."
            elif reversado[linea]:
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
    """Que hacer con una fila que ya esta en la tabla: 'actualizar', 'nada',
    'avisar' (ya se aplico y cambio su importe) o 'posterior' (ya se aplico y
    Walmart la reverso o la repitio despues: es de las NC, no un error)."""
    estado = existente['status']
    distinto = abs(a_float(existente['amount']) - fila['importe']) > 0.005
    if estado in ESTADOS_MINER:
        return 'actualizar' if distinto or estado != fila['estado'] else 'nada'
    if estado in ESTADOS_ESPERA:
        # 09 la tiene en espera: solo cambia si aparecio un reverso o un exceso.
        return 'actualizar' if distinto or fila['estado'] != ST_PENDING else 'nada'
    if distinto:       # ESTADOS_ESCRITOS: son de 09
        return 'avisar'
    return 'posterior' if fila['estado'] != ST_PENDING else 'nada'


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


def guardar(db, filas, existentes, retirar=()):
    """Inserta lo nuevo y refresca lo que sigue abierto. El UPDATE exige el
    estado que se leyo: si 09 tomo la fila mientras tanto, no se toca."""
    res = {'nuevas': 0, 'actualizadas': 0, 'sin_cambio': 0, 'posterior': 0, 'retiradas': len(retirar),
           'avisos': []}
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
        elif accion == 'posterior':
            res['posterior'] += 1
        elif accion == 'avisar':
            res['avisos'].append(f"{f['payment_id']}: aplicado por {a_float(ya['amount']):,.2f}; "
                                 f"ahora {f['importe']:,.2f}. {f['nota'] or ''}")
        else:
            res['sin_cambio'] += 1
    for r in retirar:
        if not DRY_RUN:
            cursor.execute(f"""
                UPDATE {TBL_PAYMENTS} SET status = %s, error_log = %s WHERE id = %s AND status = %s
            """, (ST_RETIRADO, f"El reporte de Walmart ya no trae este renglon (estaba en {r['status']}).",
                  r['id'], r['status']))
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

def reportar(filas, cortes, res, sospechosos, escritas):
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
             f"{res['actualizadas']} | sin cambio {res['sin_cambio']} | retiradas {res['retiradas']} | "
             f"ya aplicadas con reverso o repeticion posterior {res['posterior']}")
    avisos = ([f"Corte {f} SIN TOMAR: {motivo}" for f, motivo in sospechosos.items()]
              + [f"{r['payment_id']}: aplicado por {a_float(r['amount']):,.2f} y ya no esta en el reporte"
                 for r in escritas] + res['avisos'])
    for a in avisos:
        log.warning(f"  {a}")
    if avisos and not DRY_RUN:
        notify_slack(f":warning: *El reporte de pagos de Walmart requiere revision: {len(avisos)}* "
                     f"(`{KESTRA_EXECUTION_ID}`)\n" + '\n'.join(avisos[:15]))


def run():
    desde = primer_corte()
    corte = validar_fecha(COBROS_CORTE, 'WM_COBROS_CORTE') if COBROS_CORTE else None
    if corte and corte < desde:
        raise Exception(f"El corte {corte} es anterior a WM_COBROS_DESDE ({desde}).")
    if DEPOSITO and not corte:
        raise Exception('WM_COBROS_DEPOSITO necesita WM_COBROS_CORTE.')

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    if DRY_RUN:
        cursor.execute('SET SESSION TRANSACTION READ ONLY')
    cursor.execute(QUERY_VENTAS)
    ventas = cursor.fetchall()
    ordenes = leer_ordenes(cursor, lineas_de_la_ventana(ventas, desde, corte))
    cursor.execute(QUERY_CORTES, (desde,))
    cortes = cursor.fetchall()
    existentes = leer_existentes(cursor)
    cursor.close()

    publicadas = {armar_payment_id(v['payment_date'], linea_de(v['order_line_number'])) for v in ventas
                  if a_float(v['amount']) > 0}
    if DEPOSITO:
        deposito = leer_deposito(DEPOSITO)
        neto = sum(a_float(c['neto']) for c in cortes if c['payment_date'] == corte)
        if abs(neto - deposito) > 1:
            raise Exception(f"El neto del corte {corte} es {neto:,.2f} y el deposito {deposito:,.2f}.")
    en_el_mismo = [fecha for (_, fecha), (antes, _) in piezas_repetidas(ventas).items() if antes == fecha]
    sospechosos = {}
    for c in cortes:
        fecha = c['payment_date']
        aceptado = bool(DEPOSITO and fecha == corte) or corte_ya_tomado(fecha, existentes, publicadas)
        motivo = revisar_corte(c, en_el_mismo.count(fecha), aceptado)
        if motivo:
            sospechosos[fecha] = motivo
    cortes = [c for c in cortes if not corte or c['payment_date'] == corte]
    retirar, escritas = cobros_perdidos(existentes, publicadas, desde)
    filas = [f for f in clasificar(ventas, ordenes, desde, corte, escritas) if f['fecha'] not in sospechosos]
    # De un corte sospechoso no se deduce que un renglon desaparecio.
    retirar = [r for r in retirar if fecha_de_payment_id(r['payment_id']) not in sospechosos]
    res = guardar(db, filas, existentes, retirar)
    db.close()
    reportar(filas, cortes, res, sospechosos, escritas)


if __name__ == '__main__':
    configurar_log()
    banner(f"08 - MINER DE COBROS DE WALMART{' | EN SECO' if DRY_RUN else ''}")
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en el miner de cobros: {e}')
        sys.exit(1)
