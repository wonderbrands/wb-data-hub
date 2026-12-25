"""
03_mkp_miner_cobros.py
----------------------
MINER DE COBROS DE TIKTOK Y COPPEL -> finance.mkp_payments_{staging|prod}

MKP=TIKTOK | COPPEL. Lee lo que pago el marketplace (_mkp_cobros.py) y deja una
fila por orden y liquidacion para que 04 la aplique. No toca Odoo.

    PENDING      venta pagada, por aplicar
    PAGO_DOBLE   segundo pago de la misma orden, tambien si el primero es
                 anterior al arranque. No se aplica; Finanzas lo reclama
    DEVOLUCION   importe negativo. No se aplica; es insumo de las NC

Una fila ya aplicada nunca se reabre: si el marketplace cambia su reporte
despues, se avisa. MKP_COBROS_DESDE es obligatoria. Por defecto corre en seco
(MKP_COBROS_DRY_RUN=0 escribe).
"""

import os
import sys
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _mkp_common import (ENTORNO, MARKETPLACE, TBL_PAYMENTS, a_float, get_db_connection, notify_slack)
from _mkp_cobros import (CENTAVO, DRY_RUN, ESPERA_CORTA, ESPERA_LARGA, ESTADOS_MINER, NOTA_DOBLE,
                         ST_ALREADY_PAID, ST_ERROR, ST_PAGO_DOBLE, ST_PAID, ST_PENDING, ST_RETIRADO, leer_cobros, primer_dia)


def decidir_cambio(existente, fila):
    """Que hacer con una fila que ya esta en la tabla: 'actualizar', 'nada' o
    'avisar' (ya se aplico y el reporte del marketplace cambio)."""
    estado = existente['status']
    distinto = abs(a_float(existente['amount']) - fila['amount']) > CENTAVO
    if estado == ST_RETIRADO:
        return 'actualizar'          # el renglon volvio al reporte
    if estado in (ST_ERROR,) + ESPERA_CORTA + ESPERA_LARGA:
        return 'actualizar' if distinto or fila['status'] == ST_PAGO_DOBLE else 'nada'
    if estado == ST_PAGO_DOBLE and fila['status'] == ST_PENDING:
        # Si lo marco 03 y el primer pago ya no viene en el reporte, este es el
        # bueno. Si lo marco 04, la factura ya esta cobrada en Odoo: se queda.
        return 'actualizar' if (existente['error_log'] or '').startswith(NOTA_DOBLE) else 'nada'
    if estado in ESTADOS_MINER:
        return 'actualizar' if distinto or estado != fila['status'] else 'nada'
    if estado in (ST_PAID, ST_ALREADY_PAID) and (distinto or fila['status'] != ST_PENDING):
        return 'avisar'
    return 'nada'            # PROCESSING, COBRO_INCIERTO, COBRO_REVISAR: son de 04


def leer_existentes(cur):
    cur.execute(f"SELECT id, payment_id, amount, status, error_log FROM {TBL_PAYMENTS} WHERE marketplace = %s",
                (MARKETPLACE,))
    return {r['payment_id']: r for r in cur.fetchall()}


def guardar(db, filas, existentes):
    """Inserta lo nuevo y refresca lo que sigue abierto. El UPDATE exige el
    estado que se leyo: si 04 tomo la fila mientras tanto, no se toca."""
    res = {'nuevas': 0, 'actualizadas': 0, 'sin_cambio': 0, 'avisos': []}
    nuevas, cur = [], db.cursor()
    for f in filas:
        ya = existentes.get(f['payment_id'])
        accion = decidir_cambio(ya, f) if ya else 'insertar'
        # Se avisa una vez, al detectarlo; 04 lo lista en su CSV en cada corrida.
        if f['status'] == ST_PAGO_DOBLE and accion in ('insertar', 'actualizar'):
            res['avisos'].append(f"PAGO DOBLE para reclamar: {f['payment_id']} ${f['amount']:,.2f}. {f['nota']}")
        if accion == 'insertar':
            res['nuevas'] += 1
            nuevas.append((MARKETPLACE, f['order_id'], f['payment_id'], f['amount'], f['fecha'],
                           f['status'], f['nota']))
        elif accion == 'actualizar':
            res['actualizadas'] += 1
            if not DRY_RUN:
                cur.execute(f"UPDATE {TBL_PAYMENTS} SET amount = %s, date_released = %s, status = %s, "
                            f"error_log = %s WHERE id = %s AND status = %s",
                            (f['amount'], f['fecha'], f['status'], f['nota'], ya['id'], ya['status']))
        elif accion == 'avisar':
            res['avisos'].append(f"{f['payment_id']}: aplicado por ${a_float(ya['amount']):,.2f} y ahora el "
                                 f"reporte dice ${f['amount']:,.2f} ({f['status']})")
        else:
            res['sin_cambio'] += 1
    if not DRY_RUN:
        # INSERT IGNORE: la llave unica (marketplace, payment_id) impide duplicar.
        for i in range(0, len(nuevas), 500):
            cur.executemany(f"INSERT IGNORE INTO {TBL_PAYMENTS} (marketplace, mkp_order_id, payment_id, "
                            f"amount, date_released, status, error_log) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                            nuevas[i:i + 500])
        db.commit()
    cur.close()
    return res


def main():
    desde = primer_dia()
    log.info(f"Miner de cobros {MARKETPLACE} | {ENTORNO.upper()} | {TBL_PAYMENTS} | pagos desde {desde}"
             f"{' | EN SECO' if DRY_RUN else ''}")
    db = get_db_connection()
    try:
        cur = db.cursor(dictionary=True)
        if DRY_RUN:
            cur.execute('SET SESSION TRANSACTION READ ONLY')
        filas, avisos, notas = leer_cobros(cur, desde)
        existentes = leer_existentes(cur)
        cur.close()
        res = guardar(db, filas, existentes)
    finally:
        db.close()
    for estado in ESTADOS_MINER:
        grupo = [f for f in filas if f['status'] == estado]
        log.info(f"  {estado:<12}{len(grupo):>6}{sum(f['amount'] for f in grupo):>16,.2f}")
    log.info(f"Nuevas {res['nuevas']} | actualizadas {res['actualizadas']} | sin cambio {res['sin_cambio']}")
    for n in notas:
        log.info(n)
    avisos += res['avisos'][:20]
    for a in avisos:
        log.warning(a)
    if avisos and not DRY_RUN:
        notify_slack(f":warning: *Cobros de {MARKETPLACE}*\n" + '\n'.join(avisos))


if __name__ == '__main__':
    main()
