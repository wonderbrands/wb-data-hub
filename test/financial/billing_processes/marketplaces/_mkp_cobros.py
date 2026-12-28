"""
_mkp_cobros.py
--------------
Lo que comparten 03 (miner) y 04 (loader) de los cobros de TikTok y Coppel:
fecha de arranque, estados, memo y lectura de lo que pago cada marketplace.

UNA FILA POR ORDEN Y LIQUIDACION en finance.mkp_payments_{staging|prod}:

    TIKTOK  payment_id = <statement_id>:<order_id>
            Fuente: tiktok_statements (solo PAID) + tiktok_order_transactions.
            amount = venta + envio que pago el cliente, antes de comisiones,
            envio y retenciones. INCLUYE el cupon que paga TikTok.
            date_released = payment_time del statement en hora de CDMX.
    COPPEL  payment_id = <fecha de corte>:<pedido>[:<n> si se repite en el corte]
            Fuente: somos_reyes.coppel_payment_report (la carga 02).
            amount = IMP CONTADO. date_released = FECHA CORTE.

No se usa tiktok_financial_transactions_master: pierde ordenes o importes
(796 de 12,098 cobros desde octubre no coinciden con el statement).

VARIABLES
    MKP_COBROS_DESDE=AAAA-MM-DD  primer dia de pago que aplica el flujo.
                                 OBLIGATORIA y sin valor por defecto.
    MKP_COBROS_DRY_RUN=0         escribe. Por defecto solo reporta.
    MKP_COPPEL_PREVIO=ruta       donde 02 deja, en seco, los renglones que leyo
                                 y no guardo, para que 03 y 04 los vean.
"""

import os
import json
from datetime import date, datetime, timedelta

from _mkp_common import ENTORNO, MKP, a_float, ahora_cdmx

# En seco salvo que se pida lo contrario.
DRY_RUN = os.getenv('MKP_COBROS_DRY_RUN', '1').strip().lower() not in ('0', 'false', 'no')

# Los depositos anteriores al arranque se registraron en global contra la cuenta
# por cobrar, sin conciliar factura por factura. Cobrar una factura de esos
# depositos abonaria la cuenta dos veces y el saldo de la factura NO lo delata.
COBROS_DESDE = os.getenv('MKP_COBROS_DESDE', '').strip()

COPPEL_PREVIO = os.getenv('MKP_COPPEL_PREVIO', '').strip()

COBRO = {
    'TIKTOK': {'diario': 'TTK', 'puente': '102.03.010', 'cupon': '403.01.004'},
    'COPPEL': {'diario': 'CPL', 'puente': '102.03.009', 'cupon': None},
}
if MKP not in COBRO:
    raise Exception(f"MKP={MKP} no tiene cobros. Opciones: {', '.join(COBRO)}.")
CFG = COBRO[MKP]

TOLERANCIA = 1.00            # por factura, contra 704.23.001 (playbook F-84 y F-87)
CENTAVO = 0.005
CORTES_COPPEL = (1, 8, 16, 24)
DIAS_ESPERA_CORTE = 3        # despues de la fecha de corte, antes de avisar que falta
DIAS_SIN_STATEMENT = 3       # TikTok liquida a diario

# --- Los pone 03 ---
ST_PENDING = 'PENDING'
ST_PAGO_DOBLE = 'PAGO_DOBLE'            # segundo pago de una orden ya pagada: no se aplica
ST_DEVOLUCION = 'DEVOLUCION'            # importe negativo: insumo del flujo de NC
ESTADOS_MINER = (ST_PENDING, ST_PAGO_DOBLE, ST_DEVOLUCION)

# --- Los pone 04 ---
ST_PROCESSING = 'PROCESSING'
ST_PAID = 'ODOO_PAID'
ST_ALREADY_PAID = 'ALREADY_PAID'        # la factura ya no tenia saldo
ST_NO_INVOICE = 'NO_INVOICE'            # sin SO, sin factura, en borrador o sin CFDI
ST_CXC = 'CXC_INCORRECTA'               # la factura no esta en la CxC del canal
ST_MONTO_DIFF = 'MONTO_DIFF'            # diferencia mayor a $1, con su causa
ST_FACTURA_REVISAR = 'FACTURA_REVISAR'  # varias facturas, global, con abonos o cancelada en el SAT
ST_PERIODO = 'PERIODO_CERRADO'          # la fecha del pago esta bloqueada en Odoo
ST_ERROR = 'ERROR'                      # Odoo rechazo la operacion; hasta 3 intentos
ST_INCIERTO = 'COBRO_INCIERTO'          # no se sabe si Odoo guardo el pago
ST_COBRO_REVISAR = 'COBRO_REVISAR'      # se escribio y no quedo como se esperaba. No se reintenta

# --- Lo pone 02 ---
ST_RETIRADO = 'RETIRADO'                # Finanzas corrigio el reporte y el renglon ya no viene

# 04 los vuelve a evaluar solo: no hay nada escrito en Odoo por ellos.
ESPERA_CORTA = (ST_NO_INVOICE, ST_PERIODO)
ESPERA_LARGA = (ST_CXC, ST_MONTO_DIFF, ST_FACTURA_REVISAR)
# Seguro que no hay pago en Odoo. ERROR y PERIODO_CERRADO no estan: pueden haber
# pagado y quedarse sin el cupon.
SIN_ESCRITURA = (ST_PENDING, ST_NO_INVOICE) + ESPERA_LARGA
NOTA_DOBLE = 'Orden ya pagada con'      # asi empieza la nota de un PAGO_DOBLE que puso 03


def primer_dia():
    """Fecha desde la que se cobra. Aborta si nadie la definio."""
    if not COBROS_DESDE:
        raise Exception("Falta MKP_COBROS_DESDE (primer dia de pago que aplica el flujo). La decide "
                        "Finanzas: los depositos anteriores ya estan contra la cuenta por cobrar.")
    try:
        return datetime.strptime(COBROS_DESDE, '%Y-%m-%d').date()
    except ValueError:
        raise Exception(f"MKP_COBROS_DESDE='{COBROS_DESDE}' no es una fecha AAAA-MM-DD.")


def memo_de(payment_id):
    """Memo del pago en Odoo. Es la llave contra el doble cobro y lo que busca
    el flujo de notas de credito para saber si la venta se cobro."""
    return f"{CFG['diario']} {payment_id}"


def id_coppel(fecha_corte, pedido, tipo, seq):
    return f"{fecha_corte}:{pedido}" + (':DEV' if tipo == 'DEVOLUCION' else '') + (f":{seq}" if seq > 1 else '')


def ref_cupon(payment_id):
    return f"AUTOCUPON:{payment_id}"


# =============================================================================
# CLASIFICACION (sin base de datos: es lo que prueba test_mkp_cobros.py)
# =============================================================================

def clasificar(pagos, desde):
    """Estado inicial de cada pago desde el arranque.

    pagos: TODOS los del marketplace, tambien los anteriores al arranque. Hacen
    falta para saber si una orden ya se habia pagado: ese primer pago entro en
    el deposito global y su factura sigue abierta en Odoo."""
    filas, primero = [], {}
    for p in sorted(pagos, key=lambda x: (x['fecha'], x['payment_id'])):
        estado, nota = ST_PENDING, None
        if p['amount'] < 0:
            estado = ST_DEVOLUCION
        elif p['order_id'] in primero:
            previo = primero[p['order_id']]
            estado = ST_PAGO_DOBLE
            nota = (f"{NOTA_DOBLE} {previo['payment_id']} (${previo['amount']:,.2f}, "
                    f"{str(previo['fecha'])[:10]}). No se aplica: Finanzas lo reclama.")
        else:
            primero[p['order_id']] = p
        if p['fecha'].date() >= desde:
            filas.append(dict(p, status=estado, nota=nota))
    return filas


def cortes_faltantes(cargados, desde, hoy):
    """Cortes de Coppel que ya debieron llegar y no estan en la tabla."""
    faltan, dia = [], desde
    while dia <= hoy - timedelta(days=DIAS_ESPERA_CORTE):
        if dia.day in CORTES_COPPEL and dia not in cargados:
            faltan.append(dia)
        dia += timedelta(days=1)
    return faltan


# =============================================================================
# LECTURA DE LAS FUENTES
# =============================================================================

def leer_tiktok(cur, desde):
    """(pagos, avisos, notas). Un statement entra solo si la suma de sus ordenes es
    igual a su venta: a medio cargar, faltarian cobros sin que nadie lo note."""
    cur.execute("SELECT id, seller_name, payment_status, payment_time, statement_time, revenue_amount "
                "FROM somos_reyes.tiktok_statements")
    statements = {s['id']: s for s in cur.fetchall()}
    cur.execute("""
        SELECT statement_id, order_id, SUM(revenue_amount) AS venta,
               SUM(customer_paid_shipping_fee) AS envio
        FROM somos_reyes.tiktok_order_transactions
        GROUP BY statement_id, order_id
    """)
    por_statement = {}
    for t in cur.fetchall():
        por_statement.setdefault(t['statement_id'], []).append(t)

    pagos, incompletos, sin_fecha, en_proceso = [], [], [], 0.0
    for sid, s in statements.items():
        # Manda la fecha de pago: un statement de noviembre pagado en diciembre es de diciembre.
        pagado = s['payment_time'] - timedelta(hours=6) if s['payment_time'] else None
        reciente = (pagado or s['statement_time']).date() >= desde
        if s['payment_status'] != 'PAID':
            en_proceso += a_float(s['revenue_amount']) if reciente else 0.0
            continue
        if not pagado:
            sin_fecha += [sid] if reciente else []
            continue
        ordenes = por_statement.get(sid, [])
        if abs(sum(a_float(t['venta']) for t in ordenes) - a_float(s['revenue_amount'])) > 0.02:
            incompletos += [sid] if reciente else []
            continue
        for t in ordenes:
            monto = round(a_float(t['venta']) + a_float(t['envio']), 2)
            if monto:       # en cero: venta y reembolso en el mismo statement
                pagos.append({'order_id': str(t['order_id']), 'payment_id': f"{sid}:{t['order_id']}",
                              'amount': monto, 'fecha': pagado})
    avisos, notas = [], []
    if incompletos:
        avisos.append(f"{len(incompletos)} statement(s) cuya venta no es la suma de sus ordenes; no se "
                      f"cobran hasta que Data los complete: {', '.join(incompletos[:10])}")
    if sin_fecha:
        avisos.append(f"{len(sin_fecha)} statement(s) pagados sin fecha de pago: {', '.join(sin_fecha[:10])}")
    if en_proceso:
        notas.append(f"${en_proceso:,.2f} de venta en statements que TikTok aun no deposita (PROCESSING).")
    ultimo = max((s['statement_time'] for s in statements.values()), default=None)
    if not ultimo or (ahora_cdmx() - ultimo).days > DIAS_SIN_STATEMENT:
        avisos.append(f"tiktok_statements no trae nada desde {ultimo}: revisar la carga de Data.")
    return pagos, avisos, notas


def con_previo(filas):
    """En seco (o en pruebas) agrega lo que 02 leyo del archivo y no guardo. Un
    archivo reemplazado sustituye a los renglones que ya estaban con su nombre."""
    if not COPPEL_PREVIO or not os.path.exists(COPPEL_PREVIO) or (ENTORNO == 'prod' and not DRY_RUN):
        return filas
    with open(COPPEL_PREVIO, encoding='utf-8') as fh:
        previo = json.load(fh)
    nuevas = [dict(r, fecha_corte=datetime.strptime(r['fecha_corte'], '%Y-%m-%d').date()) for r in previo['filas']]
    llave = lambda r: (r['fecha_corte'], r['pedido'], r['tipo'], r['seq'])
    vistas = {llave(r) for r in nuevas}
    return [r for r in filas if r['archivo'] not in previo['archivos'] and llave(r) not in vistas] + nuevas


def leer_coppel(cur, desde):
    """(pagos, avisos, notas). Solo VENTA y DEVOLUCION son dinero de un pedido; lo
    demas (excedente de retencion del 3%, comisiones, ajustes) se reporta."""
    cur.execute("SELECT fecha_corte, pedido, tipo, seq, imp_contado, total_a_pagar, archivo "
                "FROM somos_reyes.coppel_payment_report")
    pagos, otros, cargados, raros = [], {}, set(), []
    for r in con_previo(cur.fetchall()):
        cargados.add(r['fecha_corte'])
        if r['tipo'] not in ('VENTA', 'DEVOLUCION'):
            if r['fecha_corte'] >= desde:
                otros[r['tipo']] = otros.get(r['tipo'], 0.0) + a_float(r['total_a_pagar'])
            continue
        monto = round(a_float(r['imp_contado']), 2)
        if not monto:
            continue
        pid = id_coppel(r['fecha_corte'], r['pedido'], r['tipo'], r['seq'])
        if (r['tipo'] == 'VENTA') != (monto > 0):
            raros += [pid] if r['fecha_corte'] >= desde else []
            continue
        pagos.append({'order_id': r['pedido'], 'payment_id': pid, 'amount': monto,
                      'fecha': datetime.combine(r['fecha_corte'], datetime.min.time())})
    avisos, notas = [], []
    faltan = cortes_faltantes(cargados, desde, ahora_cdmx().date())
    if faltan:
        avisos.append(f"FALTA el reporte de pago de Coppel de {len(faltan)} corte(s): "
                      f"{', '.join(str(f) for f in faltan)}. Esos cobros no se aplican hasta que "
                      f"Finanzas deje el archivo en Drive.")
    if raros:
        avisos.append(f"{len(raros)} renglon(es) de Coppel con el signo al reves; no se toman: {', '.join(raros[:10])}")
    if otros:
        notas.append("Renglones del reporte que no son cobro de una factura (no se aplican): "
                     + ', '.join(f"{k} ${v:,.2f}" for k, v in sorted(otros.items())))
    return pagos, avisos, notas


def leer_cobros(cur, desde):
    """(filas desde el arranque, avisos para Slack, notas solo para el registro)."""
    pagos, avisos, notas = (leer_tiktok if MKP == 'TIKTOK' else leer_coppel)(cur, desde)
    return clasificar(pagos, desde), avisos, notas
