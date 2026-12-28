"""
_wm_cobros_common.py
--------------------
Lo que comparten 08 (miner) y 09 (loader) de los cobros de Walmart.

Los corre wm_payments_flow, APAGADO hasta que Finanzas defina el primer corte.
Reglas y como encenderlo: README_WALMART.md, "Cobros". Perfil de los datos y
pruebas: test/.../walmart/DISENO_COBROS_WALMART.md

UNA FILA POR LINEA Y CORTE en finance.mkp_payments_{staging|prod}:

  marketplace     'WALMART'
  mkp_order_id    pedido del cliente (600...)
  payment_id      '<fecha del corte>:<pedido>-<linea>'  2026-12-16:600000146849727-1
  amount          venta liberada en ese corte (con IVA, antes de comisiones)
  date_released   fecha del corte (payment_date)

Va por linea y no por pedido porque Walmart timbra por linea y parte pedidos en
varias ordenes de compra (una SO cada una): la linea es lo unico que dice a que
factura corresponde el dinero.
"""

import os
import logging
from datetime import date, datetime

from _wm_common import ENTORNO

log = logging.getLogger(__name__)

TBL_PAYMENTS = f'finance.mkp_payments_{ENTORNO}'

# En seco salvo que se pida lo contrario (al reves que en 00-07, a proposito).
DRY_RUN = os.getenv('WM_COBROS_DRY_RUN', '1').strip().lower() not in ('0', 'false', 'no')

# Primer corte que aplica el flujo. SIN VALOR POR DEFECTO: lo decide Finanzas.
# Los depositos de Walmart anteriores se registraron globales contra 105.01.007,
# sin conciliar factura por factura; cobrar otra vez esos cortes abonaria la
# cuenta por cobrar dos veces, y el saldo de la factura no lo delata.
COBROS_DESDE = os.getenv('WM_COBROS_DESDE', '').strip()
# Tope contra una fecha mal tecleada (2026-01-06 por 2027-01-06): en produccion
# no se aplica ningun corte anterior a este, diga lo que diga la variable.
CORTE_MINIMO = date(2026, 12, 16)
# Opcional: un solo corte (AAAA-MM-DD), para arrancar con uno ya revisado.
COBROS_CORTE = os.getenv('WM_COBROS_CORTE', '').strip()

TOLERANCIA_CENTAVOS = 0.15      # por documento, contra 704.23.001 (playbook 3.4)

# --- Estados que pone 08 ---
ST_PENDING = 'PENDING'
ST_CON_REVERSO = 'CON_REVERSO'      # Walmart libero la venta y tambien la reverso
ST_EXCEDE_ORDEN = 'EXCEDE_ORDEN'    # con este corte la linea suma mas de lo que vale
ST_SIN_ORDEN = 'SIN_ORDEN'          # la linea no existe en wm_order_line
ST_CORTE_CAMBIO = 'CORTE_CAMBIO'    # un cobro ya aplicado de la linea desaparecio del reporte
ST_RETIRADO = 'RETIRADO'            # Data quito el renglon antes de aplicarlo. Si vuelve, se reabre
ESTADOS_MINER = (ST_PENDING, ST_CON_REVERSO, ST_EXCEDE_ORDEN, ST_SIN_ORDEN, ST_CORTE_CAMBIO, ST_RETIRADO)

# --- Estados que pone 09 ---
ST_PROCESSING = 'PROCESSING'
ST_PAID = 'ODOO_PAID'
ST_ALREADY_PAID = 'ALREADY_PAID'        # la factura ya no tenia saldo
ST_ESPERA = 'ESPERA_FACTURA'            # falta la factura, o esta por cambiar
ST_CXC = 'CXC_INCORRECTA'               # la factura no esta en 105.01.007
ST_NO_CUADRA = 'NO_CUADRA'              # diferencia sin explicacion: no se aplica nada
ST_FACTURA_REVISAR = 'FACTURA_REVISAR'  # varias facturas, global, con NC o cancelada en el SAT
ST_PERIODO = 'PERIODO_CERRADO'         # el corte cae en un periodo bloqueado de Odoo
ST_ERROR = 'ERROR'                      # Odoo rechazo o fallo una lectura: no se escribio
ST_INCIERTO = 'COBRO_INCIERTO'          # no se sabe si Odoo guardo el pago
ST_COBRO_REVISAR = 'COBRO_REVISAR'      # se escribio y no quedo como se esperaba. No se reintenta

# 09 los vuelve a evaluar; no se ha escrito nada en Odoo por ellos.
ESTADOS_ESPERA = (ST_ERROR, ST_ESPERA, ST_CXC, ST_NO_CUADRA, ST_FACTURA_REVISAR, ST_PERIODO)

# Puede haber un pago en Odoo: 08 nunca los cambia.
ESTADOS_ESCRITOS = (ST_PAID, ST_ALREADY_PAID, ST_PROCESSING, ST_INCIERTO, ST_COBRO_REVISAR)


def validar_fecha(valor, nombre):
    try:
        return datetime.strptime(valor, '%Y-%m-%d').date()
    except ValueError:
        raise Exception(f"{nombre}='{valor}' no es una fecha AAAA-MM-DD.")


def primer_corte():
    """Fecha desde la que se cobra. Aborta si nadie la definio."""
    if not COBROS_DESDE:
        raise Exception("Falta WM_COBROS_DESDE (primer corte que aplica el flujo). Lo decide "
                        "Finanzas: los depositos anteriores ya estan contra 105.01.007.")
    desde = validar_fecha(COBROS_DESDE, 'WM_COBROS_DESDE')
    if desde < CORTE_MINIMO:
        if ENTORNO == 'prod':
            raise Exception(f"WM_COBROS_DESDE={desde} es anterior al {CORTE_MINIMO}: esos depositos "
                            f"ya estan contra 105.01.007. Revisar el ano.")
        log.warning(f"WM_COBROS_DESDE={desde} es anterior al {CORTE_MINIMO}: solo se permite en pruebas.")
    return desde


def linea_de(order_line_number):
    """'600000108726581-2-1' -> '600000108726581-2'. Las devoluciones traen una
    tercera parte (sublinea); la linea de venta son las dos primeras."""
    return '-'.join(str(order_line_number).split('-')[:2])


def armar_payment_id(fecha, iderp):
    return f"{fecha}:{iderp}"


def fecha_de_payment_id(payment_id):
    return date.fromisoformat(payment_id.split(':', 1)[0])


def linea_de_payment_id(payment_id):
    return payment_id.split(':', 1)[1]
