"""
01_mkp_billing.py
-----------------
FACTURACION DE MARKETPLACES (TikTok, Coppel) -- MINER + LOADER

Un solo script para los marketplaces en los que NOSOTROS emitimos el CFDI a
publico general (ninguno tiene autofacturador). Kestra inyecta MKP=TIKTOK,
MKP=COPPEL o MKP=MUESTRAS; lo que cambia entre ellos vive en mkp_sources.py.

Reemplaza a facturacion_automatica_1a1.py para Team_TikTok, Team_Coppel y
Team_Muestras: el 1a1 los excluye EN EL MISMO RELEASE (como con Amazon el 1-oct).


===============================================================================
QUE HACE
===============================================================================
  MINER   Lee las ventas del marketplace (mkp_sources), les cruza la SO por la
          replica de Odoo en MySQL (odoo_new_sale_order_live, al dia) y las
          siembra en finance.mkp_billing_{entorno}, una fila por orden. Relee
          tambien las REEMBOLSADA_SIN_FACTURA de cualquier fecha: siguen en
          revision hasta que el reembolso se pague o desaparezca.
  LOADER  Control de integridad: si la tabla del marketplace no esta al dia,
          no factura nada. Despues, por cada orden pendiente, contra Odoo:
            1. SO por nombre. Sin SO -> NO_SO_IN_ODOO (solo alerta: la crea Yuju).
            2. La SO tiene que ser del equipo del marketplace.
            3. Re-validacion FAIL-CLOSED: si ya hay factura viva (de este
               script, del 1a1 o global) -> ALREADY_ODOO_INVOICED. Una factura
               con NC sigue contando: la venta ya se facturo. Se revisa que
               este en la CxC del marketplace (CXC_INCORRECTA) y que su total
               sea lo pagado (TOTAL_DISTINTO). Publicada SIN CFDI no cuenta
               como facturada: se timbra solo si es de este proceso (impuesto con
               precio incluido) y por el total correcto; las del 1a1 se reportan,
               FACTURA_SIN_TIMBRE. Se buscan las facturas de TODAS las SO de la
               orden, tambien las canceladas. Tambien cuentan las del cierre 2026
               (ref NCCIERRE:<clave>:<orden>, Grupos 3 y 5): no estan ligadas a la
               SO. Su UUID es el del CFDI global; antes de timbrarse no tienen.
            4. Reembolso del 100% decidido y SIN salida en Odoo -> no se
               factura (REEMBOLSADA_SIN_FACTURA, se reevalua). Con salida se
               factura y la NC sale por devoluciones.
            5. Sin salida en Odoo (Finanzas, 9-dic): estado EN VIVO por la API
               del marketplace si hay credenciales (solo para NO facturar); SO
               cancelada solo si el marketplace la da por enviada; y pasados 3
               dias desde la fecha del marketplace, con el estado leido DESPUES
               de cumplido el plazo. Si no, sigue pendiente.
            6. SO en borrador -> se confirma. SO cancelada -> se factura igual.
            7. Lineas con PRECIO CON IVA INCLUIDO (impuesto al cobro, 209.01.001)
               mas C-ENVIO si el cliente pago envio y la SO no lo trae. El total
               tiene que ser EXACTAMENTE producto + envio del marketplace; hasta
               $1 de diferencia se ajusta en una linea de 1 pieza, mas que eso
               -> TOTAL_DIFF (no se factura). Si la SO trae sumado el cupon de
               TikTok (asi llegan desde el 17-dic-2026), se le quita.
            8. Factura a publico general, CxC del marketplace, publicada (el
               costo va a la 205.06.003 y se concilia con la salida). Timbra
               solo en produccion. Sin UUID -> TIMBRADO_PENDIENTE, nunca
               ODOO_INVOICED; se reintenta en la siguiente corrida.


===============================================================================
REGLAS (Playbook 4.5 a 4.5.2 + respuestas de Finanzas del 7, 9 y 15-dic-2026)
===============================================================================
  * Toda venta cobrada se factura, haya salida o no (sin restriccion de OUT).
  * Cierre: los dias 1 a MKP_DIAS_CIERRE_MES (3) del mes, las ventas del mes
    anterior (por fecha del marketplace) que van calificando salen con fecha
    del ultimo dia del mes anterior. El ultimo dia de cierre se barre el
    remanente sin esperar la gracia: al cierre, toda venta confirmada y no
    reembolsada tiene su factura.
  * Muestras de $0 de Team_TikTok y Team_Muestras con salida: $0.01 por pieza
    (MKP=MUESTRAS). Las demas SO de $0 no se facturan.
  * El cupon de TikTok NO va en el CFDI: se registra al aplicar el cobro.


===============================================================================
BLINDAJES (incidente del 26-jul-2026)
===============================================================================
  1. concurrency limit 1 en Kestra (vive en el YAML).
  2. Candado en BD: el paso a PROCESSING es un UPDATE condicionado.
  3. ref = 'AUTOINV:<SO>', el mismo prefijo del 1a1 y de Amazon.
  4. Re-validacion FAIL-CLOSED antes del create.
  5. Escrituras sin reintento ciego (OdooWriteUncertain -> se busca por ref).
  6. Impuesto validado al arrancar (al cobro, 209.01.001, precio incluido).
  7. Fuente al dia (validar_frescura) o no se factura.
  8. Un rechazo de Odoo borra su borrador: nunca queda uno que la corrida
     siguiente tome por factura ni se acumulan. Tres rechazos y se detiene
     (MKP_REINTENTAR_ERRORES=1 lo reabre). Un fallo de red no gasta intento.
  9. Cinco timbrados fallidos seguidos detienen la corrida (PAC caido): no se
     publican cientos de facturas sin CFDI.
 10. Antes de reintentar un timbrado se revisa de nuevo que la orden no tenga
     otra factura y que no se haya cancelado o reembolsado.
 11. Una venta anterior a la ventana normal solo se factura con la marca
     raw_json.aprobada: 'VENTANA' (se sembro a tiempo) o 'FINANZAS' (aprobar_lista).
     En produccion aprobar_lista exige MKP_ORDER_IDS: sin lista aprobaria TODA la
     LISTA_PREVIA (31-dic-2026: 1,228 de esas ventas ya las facturo el cierre).
 12. MKP_REEMITIR_MUESTRAS (Finanzas, 31-dic): cancela la factura en $0 sin CFDI de
     una muestra y emite la de $0.01 enseguida, SO por SO. Antes de cancelar valida
     que la nueva se pueda emitir, y que caiga en el mismo ano: si no, el costo de
     la muestra se iria al ano siguiente. A las 5 canceladas sin reemitir se detiene.


===============================================================================
ESTADOS EN finance.mkp_billing_{staging|prod}
===============================================================================
  PENDING                  por facturar (incluye las que esperan salida o gracia)
  PROCESSING               tomada por una corrida (candado)
  ODOO_INVOICED            facturada y timbrada (raw_json.facturas_odoo)
  TIMBRADO_PENDIENTE       factura publicada sin UUID. Se reintenta el timbrado de
                           ESA factura (hasta 3 veces, dentro de las 72 h).
  FACTURA_SIN_TIMBRE       otra factura publicada sin CFDI y con otro total (las de
                           $0 del 1a1), o de otro proceso. La resuelve Finanzas.
                           Se reevalua.
  LISTA_PREVIA             paso las validaciones, pero es anterior a la ventana
                           normal: espera el OK de Finanzas (aprobar_lista).
  BORRADOR_EN_ODOO         la SO tiene un borrador que no es de este script. Se
                           reevalua.
  ALREADY_ODOO_INVOICED    ya tenia factura viva (1a1, global u otra corrida)
  REEMBOLSADA_SIN_FACTURA  reembolso del 100% decidido y sin salida. Se reevalua
                           en cada corrida, sin limite de fecha.
  MUESTRA                  importe $0 o pedido de muestra en TIKTOK/COPPEL. No se
                           factura ahi: las de Team_TikTok y Team_Muestras con
                           salida las factura MKP=MUESTRAS a $0.01 por pieza.
  SO_CANCELADA_SIN_SALIDA  SO cancelada en Odoo, sin salida, y el marketplace no la
                           da por enviada. Se reevalua.
  FUERA_DE_FUENTE          la tabla financiera ya no trae la orden. Se reevalua.
  NO_VENTA                 el marketplace no la cobro. Se reevalua.
  NO_SO_IN_ODOO            sin SO. Solo alerta. Se reevalua.
  SO_MULTIPLE              mas de una SO vigente. Se reevalua.
  EQUIPO_DISTINTO          la SO es de otro equipo de ventas. Se reevalua.
  SO_DRAFT                 SO en borrador que Odoo no dejo confirmar. Se reevalua.
  TOTAL_DIFF               la SO no cuadra con el marketplace. Se reevalua.
  ERROR                    fallo recuperable: red, sin limite; rechazo de Odoo,
                           hasta 3 intentos.

Uso:
  MKP=TIKTOK MKP_ENTORNO=staging python 01_mkp_billing.py
  Variables: MKP_START_DATE, MKP_END_DATE (AAAA-MM-DD, fin exclusivo),
  MKP_ORDER_IDS (alcance: pruebas, o las ordenes que se aprueban de la lista),
  MKP_MAX_FACTURAS (staging 10 por defecto),
  MKP_HOY (solo staging: simula el dia de la corrida, ej. '2026-12-03 08:00').
"""

import os
import sys
import json
import logging
from datetime import datetime, timedelta
import xmlrpc.client

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _mkp_common import (
    ENTORNO, TBL_BILLING, MARKETPLACE, FUENTE,
    PARTNER_ID_PUBLICO_GENERAL, ACCOUNT_MERC_NO_ENVIADA,
    IDEMPOTENCY_PREFIX, KESTRA_EXECUTION_ID, UTC_local,
    validar_entorno, banner, notify_slack, get_db_connection, ahora_cdmx,
    OdooModelProxy, OdooWriteUncertain, get_account_id, a_float,
    ejecutar_sin_retorno, resolver_impuesto, validar_frescura, MAX_HORAS_FUENTE,
)
from _mkp_api import estado_en_vivo


# =============================================================================
# CONFIGURACION
# =============================================================================
RUN_MINER = os.getenv('MKP_RUN_MINER', '1') == '1'
RUN_LOADER = os.getenv('MKP_RUN_LOADER', '1') == '1'

# El dia de la corrida se fija una sola vez (incidente del 3-nov-2026 en
# Amazon: una corrida que pasa la medianoche no cambia de fecha). En staging
# MKP_HOY lo simula para probar el cierre de mes; el reloj avanza desde ahi.
_ARRANQUE_REAL = ahora_cdmx()
_HOY_PRUEBA = os.getenv('MKP_HOY', '').strip() if ENTORNO == 'staging' else ''
HOY_CORRIDA = datetime.strptime(_HOY_PRUEBA, '%Y-%m-%d %H:%M') if _HOY_PRUEBA else _ARRANQUE_REAL


def ahora():
    return HOY_CORRIDA + (ahora_cdmx() - _ARRANQUE_REAL)


def inicio_de_mes(hoy=None):
    return (hoy or HOY_CORRIDA).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


# Ventana. Produccion: desde el dia 1 del mes anterior hasta hoy. Staging: la
# base de Odoo de pruebas es una copia de produccion; se prueba por alcance.
START_DATE = os.getenv('MKP_START_DATE', '').strip() \
    or f"{inicio_de_mes() - timedelta(days=1):%Y-%m}-01"
END_DATE = os.getenv('MKP_END_DATE', '').strip() \
    or f"{HOY_CORRIDA + timedelta(days=1):%Y-%m-%d}"

ORDER_IDS = [o.strip() for o in os.getenv('MKP_ORDER_IDS', '').split(',') if o.strip()]

_DEFECTO_MAX = '0' if ENTORNO == 'prod' else '10'
MAX_FACTURAS = int(os.getenv('MKP_MAX_FACTURAS', _DEFECTO_MAX) or 0) or None

DIAS_CIERRE_MES = int(os.getenv('MKP_DIAS_CIERRE_MES', '3'))
if not 0 <= DIAS_CIERRE_MES <= 3:
    raise Exception("MKP_DIAS_CIERRE_MES debe estar entre 0 y 3 (72 h del SAT).")
# Barrido del remanente: el ultimo dia de cierre, o cuando se pide a mano.
BARRIDO = os.getenv('MKP_BARRIDO', '0') == '1'

# Corrida de revision (Finanzas, 15-dic, punto 7): hace todas las validaciones
# de una corrida normal pero no confirma SO ni crea facturas. Deja en el CSV lo
# que se facturaria, para que Finanzas lo revise antes de timbrar.
SOLO_LISTA = os.getenv('MKP_SOLO_LISTA', '0') == '1'
# Reporte de la corrida: una fila por orden revisada (facturada, en lista,
# esperando o cerrada con su motivo). Kestra lo guarda como salida.
REPORTE_CSV = os.getenv('MKP_REPORTE_CSV', '').strip()

GRACE_DAYS = int(os.getenv('MKP_GRACE_DAYS', str(FUENTE['grace_days'])))
# Diferencia maxima que se ajusta en una linea para que la factura de
# EXACTAMENTE lo que pago el cliente (tolerancia de +-1 de todos los canales).
AJUSTE_MAXIMO = float(os.getenv('MKP_AJUSTE_MAXIMO', '1.00'))
DO_STAMPING = (ENTORNO == 'prod')
STUCK_PROCESSING_HORAS = 6
PRODUCTO_ENVIO = 'C-ENVIO'
MAX_INTENTOS = 3                # rechazos de Odoo o del PAC antes de detenerse
MAX_TIMBRES_FALLIDOS = 5        # seguidos: el PAC no responde, se detiene la corrida
LOTE_PREVIAS = 200              # SO por consulta al descartar las ya facturadas
# Corrida manual despues de corregir la causa: reabre lo que agoto sus intentos.
REINTENTAR_ERRORES = os.getenv('MKP_REINTENTAR_ERRORES', '0') == '1'

# Estados que el miner refresca con los datos nuevos del marketplace, y los que
# ademas regresa a PENDING (todos menos ERROR, que tiene su conteo de reintentos).
REFRESCABLES = ('PENDING', 'NO_VENTA', 'NO_SO_IN_ODOO', 'SO_MULTIPLE', 'EQUIPO_DISTINTO',
                'SO_DRAFT', 'TOTAL_DIFF', 'REEMBOLSADA_SIN_FACTURA', 'SO_CANCELADA_SIN_SALIDA',
                'FUERA_DE_FUENTE', 'FACTURA_SIN_TIMBRE', 'BORRADOR_EN_ODOO', 'LISTA_PREVIA', 'ERROR')
# TIMBRADO_PENDIENTE solo refresca raw_json (el estado de la orden, para no timbrar
# una cancelada); conserva su SO, su estado y la factura que falta timbrar.
# LISTA_PREVIA no se reabre sola: espera el OK de Finanzas (MKP_APROBAR_LISTA=1).
REABRIBLES = tuple(s for s in REFRESCABLES if s not in ('ERROR', 'LISTA_PREVIA'))

# Aprobacion de la lista de revision: las LISTA_PREVIA regresan a PENDING y se
# facturan en esta corrida con las mismas validaciones.
APROBAR_LISTA = os.getenv('MKP_APROBAR_LISTA', '0') == '1'
if SOLO_LISTA and APROBAR_LISTA:
    raise Exception("MKP_SOLO_LISTA y MKP_APROBAR_LISTA no van juntas.")
if APROBAR_LISTA and ENTORNO == 'prod' and not ORDER_IDS:
    raise Exception("En produccion MKP_APROBAR_LISTA exige MKP_ORDER_IDS con las ordenes aprobadas: "
                    "sin lista se aprobaria toda la LISTA_PREVIA, tambien lo que ya facturo el cierre.")
# Muestras que el 1a1 publico en $0 sin CFDI: cancelar y emitir a $0.01 en la misma
# corrida. Sin MKP_ORDER_IDS toma todas las FACTURA_SIN_TIMBRE de MUESTRAS.
REEMITIR_MUESTRAS = os.getenv('MKP_REEMITIR_MUESTRAS', '0') == '1'
if REEMITIR_MUESTRAS and (SOLO_LISTA or APROBAR_LISTA):
    raise Exception("MKP_REEMITIR_MUESTRAS va sola: ni con MKP_SOLO_LISTA ni con MKP_APROBAR_LISTA.")
# Facturas del cierre 2026 (Grupos 3 y 5): una por orden, ref NCCIERRE:<clave>:<orden>,
# sin liga a la SO (invoice_ids no las ve) y timbradas en un CFDI global.
REF_CIERRE = 'NCCIERRE:'
# Inicio de la ventana normal (dia 1 del mes anterior). Una venta anterior solo se
# factura si esta aprobada (ver aprobada()); si no, queda en LISTA_PREVIA, la
# encuentre la corrida de revision o la diaria.
INICIO_VENTANA_NORMAL = inicio_de_mes(inicio_de_mes() - timedelta(days=1))


# Estados que cierra el miner sin pasar por el loader y que alguien tiene que ver.
AVISOS_MINER = ('NO_SO_IN_ODOO', 'SO_MULTIPLE', 'FUERA_DE_FUENTE')


def aprobada(raw):
    """Se puede facturar sin el OK de Finanzas? La marca se guarda en raw_json y
    sobrevive a las corridas: 'VENTANA' si se sembro dentro de la ventana normal,
    'FINANZAS' si paso por aprobar_lista."""
    return bool(raw.get('aprobada')) or fecha_venta(raw) >= INICIO_VENTANA_NORMAL


# =============================================================================
# CIERRE DE MES (la venta se factura en su mes; fecha del marketplace)
# =============================================================================
def en_cierre_de_mes(hoy=None):
    return (hoy or HOY_CORRIDA).day <= DIAS_CIERRE_MES


def es_barrido(hoy=None):
    """Ultimo dia de cierre (o MKP_BARRIDO=1): el remanente del mes anterior se
    factura sin esperar la gracia."""
    return BARRIDO or (en_cierre_de_mes(hoy) and (hoy or HOY_CORRIDA).day == DIAS_CIERRE_MES)


def fecha_venta(raw):
    return datetime.strptime(str(raw.get('fecha_venta'))[:19], '%Y-%m-%d %H:%M:%S')


def venta_de_mes_anterior(raw, hoy=None):
    return fecha_venta(raw) < inicio_de_mes(hoy)


def fecha_factura(raw, hoy=None):
    """invoice_date. None = la de la corrida (Odoo la pone al publicar).
    Solo la venta del MES ANTERIOR sale con fecha de su ultimo dia. Una mas
    vieja ya no puede ir en su mes (72 h del SAT): sale con la del dia y se
    reporta como fuera de cierre, en vez de caer en un mes que no es el suyo."""
    if not en_cierre_de_mes(hoy) or not venta_de_mes_anterior(raw, hoy):
        return None
    ultimo_dia = inicio_de_mes(hoy) - timedelta(days=1)
    if fecha_venta(raw) < ultimo_dia.replace(day=1):
        return None
    return ultimo_dia.strftime('%Y-%m-%d')


def limite_72h(hoy=None):
    """Ultimo momento para timbrar con fecha del ultimo dia del mes anterior
    (23:59:59 + 72 h), con 20 min de margen."""
    return inicio_de_mes(hoy) + timedelta(days=3) - timedelta(minutes=20)


# =============================================================================
# FASE A -- MINER
# =============================================================================
def buscar_so_replica(cur, ordenes):
    """{order_id: [SO]} desde odoo_new_sale_order_live: por el numero de orden
    (channel_order_reference, indexado) y por la SO que trae el marketplace."""
    campos = "name, state, invoice_status, team_name, channel_order_reference"
    filas, ids = [], list(ordenes)
    for i in range(0, len(ids), 1000):
        ch = ids[i:i + 1000]
        cur.execute(f"SELECT {campos} FROM somos_reyes.odoo_new_sale_order_live "
                    f"WHERE channel_order_reference IN ({','.join(['%s'] * len(ch))})", tuple(ch))
        filas += cur.fetchall()
    nombres = sorted({n for o in ordenes.values() for n in o['so_mkp']})
    for i in range(0, len(nombres), 1000):
        ch = nombres[i:i + 1000]
        cur.execute(f"SELECT {campos} FROM somos_reyes.odoo_new_sale_order_live "
                    f"WHERE name IN ({','.join(['%s'] * len(ch))})", tuple(ch))
        filas += cur.fetchall()

    por_nombre = {f['name']: f for f in filas}
    so_por_orden = {}
    for f in filas:
        if f['channel_order_reference'] in ordenes:
            so_por_orden.setdefault(f['channel_order_reference'], {})[f['name']] = f
    for oid, o in ordenes.items():
        for n in o['so_mkp']:
            if n in por_nombre:
                so_por_orden.setdefault(oid, {})[n] = por_nombre[n]
    return {k: list(v.values()) for k, v in so_por_orden.items()}


def clasificar_miner(orden, sos):
    """(status, so_name, nota) con lo que se sabe sin tocar Odoo."""
    if not orden['cobrada']:
        return 'NO_VENTA', None, f"El marketplace no la cobro ({orden['estado_mkp']})"
    if orden['sin_fuente']:
        return ('FUERA_DE_FUENTE', (sos[0]['name'] if sos else None),
                f"Falta en las tablas de la fuente (estado {orden['estado_mkp']}): no se factura")
    if orden['muestra']:
        return 'MUESTRA', (sos[0]['name'] if sos else None), 'Importe $0 o muestra: no se factura'
    vigentes = [s for s in sos if s['state'] in ('sale', 'done')]
    if len(vigentes) > 1:
        return 'SO_MULTIPLE', None, f"SO vigentes: {', '.join(s['name'] for s in vigentes)}"
    if vigentes:
        # Tampoco en el historico se descarta por el invoice_status de la replica: el
        # 1a1 publico facturas sin CFDI y su SO figura facturada (Finanzas, 24-dic,
        # F-80 y F-150). Lo decide descartar_en_bloque(), que mira el UUID en Odoo.
        return 'PENDING', vigentes[0]['name'], None
    if sos:
        # Cancelada o en borrador: el loader decide (se factura o se confirma).
        # Si hay de las dos, la que sigue en pie es el borrador.
        return 'PENDING', min(sos, key=lambda s: s['state'] == 'cancel')['name'], None
    return 'NO_SO_IN_ODOO', None, 'Sin SO en la replica de Odoo'


def ordenes_en_revision(cur):
    """Ordenes abiertas de cualquier fecha (pendientes, reembolsadas, SO
    cancelada, fuera de fuente...). Se releen en cada corrida aunque salgan de
    la ventana: una reembolsada sigue en revision hasta que el reembolso se
    pague o desaparezca (Finanzas, 7-dic, punto 2), y una que la tabla
    financiera dejo de traer se revisa contra la tabla cruda. Las ERROR tambien:
    el reintento se decide con el estado de hoy, no con el del dia que fallo; y las
    TIMBRADO_PENDIENTE, para no timbrar una orden que ya se cancelo."""
    marcas = ','.join(f"'{s}'" for s in REABRIBLES + ('ERROR', 'TIMBRADO_PENDIENTE'))
    cur.execute(f"SELECT mkp_order_id FROM {TBL_BILLING} "
                f"WHERE marketplace = %s AND status IN ({marcas})", (MARKETPLACE,))
    return [r['mkp_order_id'] for r in cur.fetchall()]


def datos_a_conservar(cur):
    """{order_id: {...}} de lo que raw_json no puede perder al refrescarse: la
    aprobacion, la marca de reabierta y la factura que falta timbrar."""
    marcas = ','.join(f"'{s}'" for s in REFRESCABLES + ('TIMBRADO_PENDIENTE',))
    cur.execute(f"SELECT mkp_order_id, status, raw_json FROM {TBL_BILLING} "
                f"WHERE marketplace = %s AND status IN ({marcas})", (MARKETPLACE,))
    conservar = {}
    for r in cur.fetchall():
        raw = json.loads(r['raw_json']) if r['raw_json'] else {}
        campos = ['aprobada', 'reabierta'] + (['facturas_odoo'] if r['status'] == 'TIMBRADO_PENDIENTE' else [])
        conservar[r['mkp_order_id']] = {c: raw[c] for c in campos if raw.get(c)}
    return conservar


def buscar_so_sin_venta(cur, ordenes):
    """SO por facturar de estos equipos que ninguna fuente trae: el 1a1 ya no las
    toma y este proceso no las ve. No se facturan; se avisan. En MUESTRAS son las
    SO de Team_Muestras con precio. Dos dias de margen: es lo que tarda en cargar
    la tabla financiera."""
    equipos = FUENTE['equipos_aviso']
    cur.execute("SELECT name, amount_total, date_order, channel_order_reference "
                "FROM somos_reyes.odoo_new_sale_order_live "
                f"WHERE team_name IN ({','.join(['%s'] * len(equipos))}) AND state IN ('sale', 'done') "
                "AND invoice_status = 'to invoice' AND amount_total > 0 AND date_order >= %s AND date_order < %s",
                tuple(equipos) + (f"{INICIO_VENTANA_NORMAL + timedelta(days=1):%Y-%m-%d}",
                                  f"{HOY_CORRIDA - timedelta(days=2):%Y-%m-%d}"))
    conocidas = {n for o in ordenes.values() for n in o['so_mkp']}
    return [fila_csv({'mkp_order_id': s['channel_order_reference'] or '', 'odoo_so_name': s['name']}, {},
                     'SO_SIN_VENTA', f"SO por facturar del {str(s['date_order'])[:10]} que no esta en la "
                                     f"fuente: nadie la factura. Revisarla", total=a_float(s['amount_total']))
            for s in cur.fetchall()
            if s['channel_order_reference'] not in ordenes and s['name'] not in conocidas]


def run_miner(db_conn):
    """Siembra y refresca la tabla de control. Devuelve los avisos de SO sin venta."""
    cur = db_conn.cursor(dictionary=True)
    conservar, avisos = datos_a_conservar(cur), []
    if ORDER_IDS:
        log.info(f"[MINER] Alcance de pruebas: {len(ORDER_IDS)} orden(es) de MKP_ORDER_IDS.")
        ordenes = FUENTE['leer'](cur, None, None, ORDER_IDS)
    else:
        log.info(f"[MINER] Ventana {START_DATE} a {END_DATE} (exclusivo).")
        ordenes = FUENTE['leer'](cur, START_DATE, END_DATE)
        revision = [o for o in ordenes_en_revision(cur) if o not in ordenes]
        if revision:
            ordenes.update(FUENTE['leer'](cur, None, None, revision))
            log.info(f"[MINER] {len(revision)} orden(es) abiertas fuera de la ventana, en revision.")
    sos = buscar_so_replica(cur, ordenes) if ordenes else {}
    log.info(f"[MINER] {len(ordenes)} orden(es) leidas de {FUENTE['etiqueta']}.")

    if not ORDER_IDS:
        avisos = buscar_so_sin_venta(cur, ordenes)

    marcas_r = ','.join(f"'{s}'" for s in REFRESCABLES)
    marcas_a = ','.join(f"'{s}'" for s in REABRIBLES)
    # Una ERROR conserva su estado (y su conteo) mientras siga siendo facturable;
    # si el marketplace ya la cancelo o dejo de traerla, toma el estado nuevo.
    abrir = f"(status IN ({marcas_a}) OR (status = 'ERROR' AND VALUES(status) <> 'PENDING'))"
    # MySQL evalua las asignaciones de izquierda a derecha: status va al final
    # para que las condiciones de arriba lean el estado anterior.
    sql = f"""
        INSERT INTO {TBL_BILLING}
            (marketplace, mkp_order_id, odoo_so_name, total_amount, raw_json, status, error_log)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            odoo_so_name = IF(status IN ({marcas_r}), VALUES(odoo_so_name), odoo_so_name),
            total_amount = IF(status IN ({marcas_r}), VALUES(total_amount), total_amount),
            raw_json     = IF(status IN ({marcas_r},'TIMBRADO_PENDIENTE'), VALUES(raw_json), raw_json),
            error_log    = IF({abrir}, VALUES(error_log), error_log),
            status       = IF({abrir}, VALUES(status), status)
    """
    conteo = {}
    w = db_conn.cursor()
    for oid, o in ordenes.items():
        status, so_name, nota = clasificar_miner(o, sos.get(oid, []))
        raw = {
            'marketplace': MARKETPLACE, 'fecha_venta': str(o['fecha'])[:19],
            'estado_mkp': o['estado_mkp'], 'cobrada': o['cobrada'], 'muestra': o['muestra'],
            'reembolso_decidido': o['reembolso_decidido'], 'enviada': o['enviada'],
            'lectura_estado': str(o['lectura_estado'])[:19] if o['lectura_estado'] else None,
            'precio_simbolico': o['precio_simbolico'], 'seller_name': o['seller_name'],
            'producto': o['producto'], 'envio': o['envio'], 'cupon': o['cupon'],
            'referencia': o['referencia'], 'sin_fuente': o['sin_fuente'],
            'sos': [s['name'] for s in sos.get(oid, [])],
            'so_replica': [f"{s['name']}:{s['state']}/{s['invoice_status']}/{s['team_name']}"
                           for s in sos.get(oid, [])],
            'detalle': o['detalle'],
        }
        if o['fecha'] and fecha_venta(raw) >= INICIO_VENTANA_NORMAL:
            raw['aprobada'] = 'VENTANA'
        if APROBAR_LISTA and oid in ORDER_IDS:
            raw['aprobada'] = 'FINANZAS'
        raw.update(conservar.get(oid, {}))
        w.execute(sql, (MARKETPLACE, oid, so_name, o['referencia'],
                        json.dumps(raw, ensure_ascii=False, default=str), status, nota))
        conteo[status] = conteo.get(status, 0) + 1
    db_conn.commit()
    w.close()
    cur.close()
    log.info(f"[MINER] Sembradas/refrescadas por estado: {conteo}")
    return avisos


# =============================================================================
# FASE B -- LOADER: tabla de control
# =============================================================================
def reset_stuck_processing(db_conn):
    cur = db_conn.cursor()
    cur.execute(f"""
        UPDATE {TBL_BILLING} SET status = 'ERROR',
               error_log = CONCAT('PROCESSING atorado; revisar en Odoo antes de reintentar. ',
                                  COALESCE(error_log, ''))
        WHERE marketplace = %s AND status = 'PROCESSING'
          AND processed_at < NOW() - INTERVAL %s HOUR""", (MARKETPLACE, STUCK_PROCESSING_HORAS))
    if cur.rowcount:
        log.warning(f"[LOADER] {cur.rowcount} registro(s) PROCESSING atorados pasan a ERROR.")
    db_conn.commit()
    cur.close()


def fetch_pendientes(db_conn):
    """PENDING siempre; ERROR mientras le queden intentos; TIMBRADO_PENDIENTE
    siempre (aunque ya no se reintente, se lee si alguien la timbro a mano). Una
    corrida de revision no timbra nada."""
    cur = db_conn.cursor(dictionary=True)
    timbre = '' if SOLO_LISTA else " OR status = 'TIMBRADO_PENDIENTE'"
    sql = f"""
        SELECT id, mkp_order_id, odoo_so_name, total_amount, raw_json, status, retry_count_loader
        FROM {TBL_BILLING}
        WHERE marketplace = %s
          AND (status = 'PENDING' OR (status = 'ERROR' AND retry_count_loader < %s){timbre})"""
    params = [MARKETPLACE, MAX_INTENTOS]
    if ORDER_IDS:
        sql += f" AND mkp_order_id IN ({','.join(['%s'] * len(ORDER_IDS))})"
        params += ORDER_IDS
    cur.execute(sql + " ORDER BY id ASC", tuple(params))
    filas = cur.fetchall()
    cur.close()
    return filas


def contar_agotadas(db_conn):
    """Ordenes detenidas tras MAX_INTENTOS rechazos: nadie las factura hasta que
    se corrija la causa, asi que se avisan en cada corrida."""
    cur = db_conn.cursor()
    cur.execute(f"SELECT COUNT(*) FROM {TBL_BILLING} WHERE marketplace = %s "
                f"AND status IN ('ERROR', 'TIMBRADO_PENDIENTE') AND retry_count_loader >= %s",
                (MARKETPLACE, MAX_INTENTOS))
    n = cur.fetchone()[0]
    cur.close()
    return n


def claim(db_conn, record_id):
    """Candado: True solo si esta corrida gano el registro."""
    cur = db_conn.cursor()
    cur.execute(f"""
        UPDATE {TBL_BILLING} SET status = 'PROCESSING', processed_at = NOW()
        WHERE id = %s AND status IN ('PENDING', 'ERROR', 'TIMBRADO_PENDIENTE')""", (record_id,))
    db_conn.commit()
    ganado = cur.rowcount > 0
    cur.close()
    return ganado


def update_control(db_conn, record_id, status, error_log=None, cfdi_uuid=None,
                   sumar_retry=False, facturas=None, reiniciar=False):
    """El conteo de intentos vive solo mientras la orden este en ERROR o sin
    timbrar: cualquier otro estado lo regresa a 0. Si no, tres fallos sueltos en
    meses distintos sacarian a la orden de la cola para siempre."""
    cur = db_conn.cursor()
    conserva = 1 if status in ('ERROR', 'TIMBRADO_PENDIENTE') and not reiniciar else 0
    sql_facturas, extra = '', []
    if facturas is not None:
        sql_facturas = (", raw_json = JSON_SET(COALESCE(raw_json, JSON_OBJECT()), "
                        "'$.facturas_odoo', CAST(%s AS JSON))")
        extra = [json.dumps(facturas, ensure_ascii=False, default=str)]
    cur.execute(f"""
        UPDATE {TBL_BILLING}
        SET status = %s, error_log = %s, cfdi_uuid = COALESCE(%s, cfdi_uuid),
            retry_count_loader = retry_count_loader * %s + %s, processed_at = NOW()
            {sql_facturas}
        WHERE id = %s""",
        tuple([status, error_log, cfdi_uuid, conserva, 1 if sumar_retry else 0] + extra + [record_id]))
    db_conn.commit()
    cur.close()


# =============================================================================
# FASE B -- LOADER: Odoo
# =============================================================================
def buscar_sos(odoo, nombres, order_id=None):
    """Las SO de una orden, como estan AHORA en Odoo: las que cruzo el miner y
    cualquier otra con el mismo numero de orden (la replica puede ir atrasada)."""
    dominio = [('name', 'in', nombres)]
    if order_id:
        dominio = ['|'] + dominio + [('channel_order_reference', '=', order_id)]
    return odoo.execute_kw('sale.order', 'search_read', [dominio],
                           {'fields': ['id', 'name', 'state', 'team_id', 'invoice_status',
                                       'invoice_ids', 'order_line', 'date_order',
                                       'effective_date', 'amount_total']})


def sos_de_la_orden(odoo, record, raw):
    """(so de la fila o None, todas las SO de la orden)."""
    nombres = sorted({record['odoo_so_name'], *(raw.get('sos') or [])})
    # Una muestra se identifica por su SO: no tiene numero de orden que cruzar.
    sos = buscar_sos(odoo, nombres, None if raw.get('precio_simbolico') else record['mkp_order_id'])
    return next((s for s in sos if s['name'] == record['odoo_so_name']), None), sos


CAMPOS_FACTURA = ['id', 'name', 'state', 'ref', 'amount_total', 'invoice_origin',
                  'payment_state', 'l10n_mx_edi_cfdi_uuid']


def facturas_existentes(odoo, so_name, so):
    """Facturas vivas de la SO por tres caminos (igual que Amazon):
    invoice_origin, ref AUTOINV:<SO> y las ligadas a la SO (ve las globales).
    Una factura revertida con NC TAMBIEN cuenta: la venta ya se facturo y se
    devolvio, pero Odoo baja la cantidad facturada y la SO vuelve a verse por
    facturar (misma leccion que Walmart con sus NC)."""
    ref = f'{IDEMPOTENCY_PREFIX}{so_name}'
    filas = odoo.execute_kw('account.move', 'search_read', [[
        '&', ('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'),
        '|', '|', ('invoice_origin', '=', so_name), ('ref', '=', ref), ('ref', '=like', f'{ref}:%')]],
        {'fields': CAMPOS_FACTURA, 'order': 'id asc'})
    vistas = {f['id'] for f in filas}
    ligadas = [i for i in so.get('invoice_ids') or [] if i not in vistas]
    if ligadas:
        filas += odoo.execute_kw('account.move', 'search_read', [[
            ('id', 'in', ligadas), ('move_type', '=', 'out_invoice'),
            ('state', '!=', 'cancel')]], {'fields': CAMPOS_FACTURA, 'order': 'id asc'})
    return filas


def facturas_cierre(odoo, ordenes):
    """{orden: [facturas]} del cierre 2026: ref NCCIERRE:<clave>:<orden>. Su
    invoice_origin puede ser otra SO de la orden, por eso se buscan por la ref."""
    ordenes = sorted({o for o in ordenes if o})
    if not ordenes:
        return {}
    # El prefijo va aparte para que la base descarte rapido las demas facturas.
    dominio = [('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'), ('ref', '=like', f'{REF_CIERRE}%')]
    dominio += ['|'] * (len(ordenes) - 1) + [('ref', '=like', f'{REF_CIERRE}%:{o}') for o in ordenes]
    por_orden = {}
    for f in odoo.execute_kw('account.move', 'search_read', [dominio],
                             {'fields': CAMPOS_FACTURA, 'order': 'id asc'}):
        orden = (f['ref'] or '').rsplit(':', 1)[-1]
        if orden in ordenes:
            por_orden.setdefault(orden, []).append(f)
    return por_orden


def facturas_de_la_orden(odoo, sos, orden=None):
    """Facturas vivas de todas las SO de la orden, mas las del cierre 2026. Yuju a
    veces cancela la SO y crea otra: el CFDI de la cancelada tambien factura esta venta."""
    filas = {}
    for so in sos:
        for f in facturas_existentes(odoo, so['name'], so):
            filas[f['id']] = f
    for f in facturas_cierre(odoo, [orden]).get(orden, []):
        filas[f['id']] = f
    return [filas[i] for i in sorted(filas)]


def facturas_propias(odoo, facturas, ctx):
    """Ids de las facturas sin CFDI que creo este proceso: nuestra ref y el impuesto
    con precio incluido, que ningun otro usa (el 1a1 comparte la ref, no el impuesto)."""
    ids = [f['id'] for f in facturas if not f.get('l10n_mx_edi_cfdi_uuid')
           and f['ref'] == f"{IDEMPOTENCY_PREFIX}{f['invoice_origin']}"]
    if not ids:
        return set()
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', 'in', ids), ('tax_ids', 'in', [ctx['impuesto']])]], {'fields': ['move_id']})
    return {l['move_id'][0] for l in lineas}


def cxc_de_facturas(odoo, ids):
    """{move_id: codigo de la CxC}."""
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', 'in', ids), ('account_type', '=', 'asset_receivable')]],
        {'fields': ['move_id', 'account_id']})
    return {l['move_id'][0]: l['account_id'][1].split(' ')[0] for l in lineas}


def cxc_de_orden(raw):
    """CxC de la factura: la del marketplace; en una muestra sin canal, la 105.01.001."""
    if raw.get('precio_simbolico') and not (raw.get('detalle') or {}).get('canal'):
        return FUENTE['cxc_sin_canal']
    return FUENTE['cxc']


def clasificar_previas(existentes, cuentas, raw, propias):
    """(status, nota) de una orden que ya tiene facturas en Odoo:
      ALREADY_ODOO_INVOICED  hay una con CFDI
      TIMBRADO_PENDIENTE     una sola, de este proceso, publicada sin CFDI y por el
                             total correcto: solo le falta el timbre (corrida cortada)
      FACTURA_SIN_TIMBRE     cualquier otra publicada sin CFDI. Las del 1a1 no se
                             timbran aqui: llevan el IVA directo a cobrado y su
                             total puede no ser lo que pago el cliente
      BORRADOR_EN_ODOO       solo hay borradores
    En staging nada se timbra: una publicada cuenta como factura. Una del cierre
    2026 (NCCIERRE:) cuenta aunque aun no traiga el UUID de su CFDI global."""
    nombres = ', '.join(str(f['name'] or f"borrador {f['id']}") for f in existentes)
    referencia, cxc_codigo = a_float(raw.get('referencia')), cxc_de_orden(raw)
    publicadas = [f for f in existentes if f['state'] == 'posted']
    cierre = [f for f in publicadas if (f.get('ref') or '').startswith(REF_CIERRE)]
    if cierre:
        detalle = ', '.join(f"{f['name']} ({f['ref']})" for f in cierre)
        nota = f"Facturada en el cierre 2026: {detalle}"
        if len(existentes) > len(cierre):
            nota += f" | MAS_DE_UNA_FACTURA: {nombres}"
        return 'ALREADY_ODOO_INVOICED', nota
    if not publicadas:
        return 'BORRADOR_EN_ODOO', f"Tiene un borrador que no es de este proceso: {nombres}. " \
                                   f"Publicarlo o borrarlo; no se crea otra factura"
    if DO_STAMPING and not any(f.get('l10n_mx_edi_cfdi_uuid') for f in publicadas):
        total = a_float(publicadas[0]['amount_total'])
        correcto = total > 0 and (raw.get('precio_simbolico') or abs(total - referencia) < 0.005)
        if len(existentes) == 1 and correcto and publicadas[0]['id'] in propias:
            return 'TIMBRADO_PENDIENTE', f"{nombres} publicada sin CFDI: solo falta timbrarla"
        return 'FACTURA_SIN_TIMBRE', f"Publicada sin CFDI: {nombres}, total {total:,.2f}. " \
                                     f"Al cancelarla en Odoo, el proceso la vuelve a emitir"
    nota = f"Ya tenia factura viva: {nombres}"
    globales = any(',' in (f.get('invoice_origin') or '') for f in existentes)
    if globales:
        nota += ' (factura global)'
    malas = [f"{f['name']}={cuentas.get(f['id'])}" for f in existentes
             if cuentas.get(f['id']) and cuentas.get(f['id']) != cxc_codigo]
    if malas:
        nota += f" | CXC_INCORRECTA: {', '.join(malas)} (debe ser {cxc_codigo})"
    if len(existentes) > 1:
        nota += ' | MAS_DE_UNA_FACTURA'
    elif not globales and referencia and abs(a_float(existentes[0]['amount_total']) - referencia) > AJUSTE_MAXIMO:
        nota += f" | TOTAL_DISTINTO: {a_float(existentes[0]['amount_total']):,.2f} vs pagado {referencia:,.2f}"
    return 'ALREADY_ODOO_INVOICED', nota


def contar_previa(stats, so_name, nota):
    """Excepciones de una factura previa, para el resumen y el aviso."""
    for marca, lista in (('CXC_INCORRECTA', 'cxc_incorrecta'), ('MAS_DE_UNA_FACTURA', 'duplicadas'),
                         ('TOTAL_DISTINTO', 'total_distinto')):
        if marca in nota:
            stats[lista].append(so_name)


def descartar_borrador(odoo, inv_id):
    """Borra el borrador de un intento fallido. Solo si sigue en borrador: una
    factura publicada no se toca. Devuelve el texto para la nota."""
    try:
        estado = odoo.execute_kw('account.move', 'read', [[inv_id]], {'fields': ['state']})
        if not estado:
            return 'El borrador ya no existe.'
        if estado[0]['state'] != 'draft':
            return f"La factura {inv_id} esta en '{estado[0]['state']}': no se borro."
        odoo.execute_kw('account.move', 'unlink', [[inv_id]])
        return 'Se borro el borrador.'
    except Exception as e:
        log.warning(f"No se pudo borrar el borrador {inv_id}: {e}")
        return f"NO se pudo borrar el borrador {inv_id}."


def confirmar_so(odoo, so):
    """Confirma una SO en borrador. None si quedo confirmada; si no, el motivo."""
    try:
        odoo.execute_kw('sale.order', 'action_confirm', [[so['id']]])
    except OdooWriteUncertain as e:
        log.warning(f"{so['name']}: confirmacion incierta, se verifica leyendo: {e}")
    except xmlrpc.client.Fault as e:
        return f"Odoo no permitio confirmar la SO: {e.faultString[:300]}"
    estado = odoo.execute_kw('sale.order', 'read', [[so['id']]], {'fields': ['state']})[0]['state']
    if estado != 'sale':
        return f"La SO sigue en '{estado}' despues de confirmarla."
    so['state'] = estado
    return None


def preparar_borrador(odoo, inv_id, cxc_codigo, referencia, fecha, ctx):
    """Pone la CxC del marketplace y revisa el borrador contra lo que se pidio.
    Devuelve el motivo si no se debe publicar. La CxC se confirma leyendo: un
    write que se perdio dejaria la factura en la 105.01.001."""
    if cxc_codigo not in ctx['cuentas']:
        ctx['cuentas'][cxc_codigo] = get_account_id(odoo, cxc_codigo)
    cuenta = ctx['cuentas'][cxc_codigo]
    dominio = [('move_id', '=', inv_id), ('account_type', '=', 'asset_receivable')]
    lineas = odoo.execute_kw('account.move.line', 'search_read', [dominio], {'fields': ['id', 'account_id']})
    try:
        odoo.execute_kw('account.move', 'write', [[inv_id], {'line_ids': [
            (1, l['id'], {'account_id': cuenta}) for l in lineas]}], {'context': {'tracking_disable': True}})
    except OdooWriteUncertain as e:
        log.warning(f"Factura {inv_id}: write incierto de la CxC, se verifica leyendo: {e}")
    lineas = odoo.execute_kw('account.move.line', 'search_read', [dominio], {'fields': ['id', 'account_id']})
    borrador = odoo.execute_kw('account.move', 'read', [[inv_id]],
                               {'fields': ['amount_total', 'invoice_date']})[0]
    if not lineas or any(l['account_id'][0] != cuenta for l in lineas):
        return f"CXC_INCORRECTA: el borrador no quedo en la {cxc_codigo}"
    if abs(a_float(borrador['amount_total']) - referencia) >= 0.005:
        return (f"TOTAL_INEXACTO: el borrador dio {a_float(borrador['amount_total']):,.2f} "
                f"y el cliente pago {referencia:,.2f}")
    if fecha and str(borrador['invoice_date']) != fecha:
        return f"FECHA_INCORRECTA: traia {borrador['invoice_date']} y debe ser {fecha}"
    return None


def buscar_por_ref(odoo, ref):
    return odoo.execute_kw('account.move', 'search_read', [[
        ('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'), ('ref', '=', ref)]],
        {'fields': ['id', 'name'], 'order': 'id asc'})


def armar_lineas(odoo, so, ctx, escribir):
    """Lineas de factura sobre la cantidad PEDIDA (sin restriccion de OUT), con
    PRECIO CON IVA INCLUIDO: precio de la SO (neto de descuento) x 1.16,
    redondeado al centavo. escribir=False en una revision: no toca la SO.
    Devuelve (comandos, total_producto, total_envio, lineas con precio sin IVA)."""
    lineas = odoo.execute_kw('sale.order.line', 'search_read', [[('id', 'in', so['order_line'])]],
                             {'fields': ['id', 'name', 'sequence', 'display_type', 'product_id',
                                         'product_uom', 'product_uom_qty', 'qty_invoiced',
                                         'qty_delivered', 'price_unit', 'discount', 'tax_id']})
    comandos, producto, envio, sin_iva = [], 0.0, 0.0, []
    for l in lineas:
        qty = l['product_uom_qty'] - l['qty_invoiced']
        if l['display_type'] or qty <= 0:
            continue
        es_envio = bool(l.get('product_id')) and l['product_id'][0] == ctx['producto_envio']
        # C-ENVIO no genera movimiento de inventario: se marca entregado.
        if es_envio and escribir and l['qty_delivered'] < l['product_uom_qty']:
            try:
                odoo.execute_kw('sale.order.line', 'write',
                                [[l['id']], {'qty_delivered': l['product_uom_qty']}])
            except Exception as e:
                log.warning(f"{so['name']}: no se pudo marcar C-ENVIO: {e}")
        precio = round(l['price_unit'] * (1 - (l['discount'] or 0) / 100.0)
                       * (1.16 if l.get('tax_id') else 1.0), 2)
        comandos.append((0, 0, {
            'display_type': 'product',
            'sequence': int(l['sequence']) if l.get('sequence') else 10,
            'name': l['name'],
            'product_uom_id': l['product_uom'][0] if l.get('product_uom') else False,
            'product_id': l['product_id'][0] if l.get('product_id') else False,
            'quantity': qty,
            'discount': 0.0,
            'price_unit': precio,
            'tax_ids': [(6, 0, [ctx['impuesto']])] if l.get('tax_id') else False,
            'sale_line_ids': [(4, l['id'])],
        }))
        if precio and not l.get('tax_id'):
            sin_iva.append(l['name'])
        if es_envio:
            envio += qty * precio
        else:
            producto += qty * precio
    return comandos, round(producto, 2), round(envio, 2), sin_iva


def comando_envio(total, ctx):
    """Linea C-ENVIO (401.01.002 por la cuenta del producto) por el envio que
    pago el cliente, con IVA incluido. La SO no se toca: es de Yuju."""
    return (0, 0, {
        'display_type': 'product',
        'sequence': 999,
        'name': f"Costo de envio cobrado por {FUENTE['etiqueta']}",
        'product_id': ctx['producto_envio'],
        'quantity': 1.0,
        'discount': 0.0,
        'price_unit': total,
        'tax_ids': [(6, 0, [ctx['impuesto']])],
    })


def total_de(comandos):
    """Total de la factura: con precio incluido es exactamente la suma."""
    return round(sum(c[2]['quantity'] * c[2]['price_unit'] for c in comandos), 2)


def quitar_cupon(comandos, cupon, ctx):
    """Desde el 17-dic-2026 la SO de TikTok llega con el cupon (platform_discount)
    sumado al precio del producto. El cupon lo paga TikTok y no va en el CFDI
    (Finanzas, F-77 y F-78): se descuenta de las lineas de producto en
    proporcion a su importe. El centavo que quede lo cierra ajustar_centavos."""
    lineas = [c for c in comandos if c[2]['product_id'] != ctx['producto_envio']]
    total = sum(c[2]['quantity'] * c[2]['price_unit'] for c in lineas)
    for c in lineas:
        c[2]['price_unit'] = round(c[2]['price_unit'] * (total - cupon) / total, 2)


def ajustar_centavos(comandos, diferencia, ctx):
    """Lleva el total a lo que pago el cliente moviendo el precio de UNA pieza de
    producto. Si todas las lineas son de 2 o mas, separa una pieza en su propia
    linea (2 x 92.50 -> 1 x 92.50 + 1 x 92.49). Devuelve el nombre o None."""
    lineas = sorted((c for c in comandos if c[2]['product_id'] != ctx['producto_envio']
                     and c[2]['quantity'] >= 1 and c[2]['price_unit'] + diferencia > 0),
                    key=lambda c: (c[2]['quantity'] != 1, -c[2]['price_unit']))
    if not lineas:
        return None
    c = lineas[0]
    if c[2]['quantity'] != 1:
        c[2]['quantity'] -= 1
        c = (0, 0, dict(c[2], quantity=1.0))
        comandos.append(c)
    c[2]['price_unit'] = round(c[2]['price_unit'] + diferencia, 2)
    return c[2]['name']


def es_kit(odoo, product_id, cache):
    if product_id not in cache:
        tmpl = odoo.execute_kw('product.product', 'read', [[product_id]],
                               {'fields': ['product_tmpl_id']})[0]['product_tmpl_id'][0]
        cache[product_id] = bool(odoo.execute_kw('mrp.bom', 'search_count', [[
            '|', ('product_id', '=', product_id),
            '&', ('product_id', '=', False), ('product_tmpl_id', '=', tmpl),
            ('type', '=', 'phantom')]]))
    return cache[product_id]


def religar_kits(odoo, inv_id, religar, so_name):
    """Liga a su linea de SO las lineas de kit de una factura ya publicada
    (en SO cancelada se crean sueltas para que tomen costo)."""
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', '=', inv_id), ('display_type', '=', 'product'), ('sale_line_ids', '=', False)]],
        {'fields': ['id', 'product_id']})
    for product_id, sale_line_id in religar:
        linea = next((l for l in lineas if l['product_id'] and l['product_id'][0] == product_id), None)
        if not linea:
            continue
        lineas.remove(linea)
        try:
            odoo.execute_kw('account.move.line', 'write',
                            [[linea['id']], {'sale_line_ids': [(4, sale_line_id)]}])
        except Exception as e:
            log.warning(f"{so_name}: no se pudo religar la linea de kit {linea['id']}: {e}")


def timbrar(odoo, inv_id, etiqueta):
    """Timbra una factura publicada. Decide el UUID que queda, no la respuesta."""
    error = None
    try:
        ctx = {'active_model': 'account.move', 'active_ids': [inv_id]}
        wiz = odoo.execute_kw('account.move.send.wizard', 'create',
                              [{'is_download_only': False}], {'context': ctx})
        odoo.execute_kw('account.move.send.wizard', 'action_send_and_print', [[wiz]],
                        {'context': ctx})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            error = str(e)
    uuid = odoo.execute_kw('account.move', 'read', [[inv_id]],
                           {'fields': ['l10n_mx_edi_cfdi_uuid']})[0]['l10n_mx_edi_cfdi_uuid']
    if not uuid:
        error = error or 'el timbrado termino sin UUID'
        log.warning(f"{etiqueta}: fallo el timbrado: {error}")
    return uuid or None, (None if uuid else error)


def conciliar_salida(odoo, so, inv_id, cuenta):
    """Concilia la 205.06.003 de la factura con la de la salida de almacen.
      CONCILIADA | SIN_SALIDA | PARCIAL | SIN_LINEAS | ERROR"""
    try:
        de_factura = odoo.execute_kw('account.move.line', 'search_read', [[
            ('move_id', '=', inv_id), ('account_id', '=', cuenta)]],
            {'fields': ['id', 'product_id', 'reconciled']})
        if not de_factura:
            return 'SIN_LINEAS'
        if all(l['reconciled'] for l in de_factura):
            return 'CONCILIADA'
        dominio = [('account_id', '=', cuenta), ('parent_state', '=', 'posted'),
                   ('move_id.stock_move_id.sale_line_id.order_id', '=', so['id']),
                   ('balance', '>', 0), ('reconciled', '=', False)]
        salidas = odoo.execute_kw('account.move.line', 'search_read', [dominio],
                                  {'fields': ['id', 'product_id']})
        if not salidas:
            return 'SIN_SALIDA'
        for l in de_factura:
            if l['reconciled']:
                continue
            prod = l['product_id'][0] if l['product_id'] else False
            suyas = [s['id'] for s in salidas
                     if (s['product_id'][0] if s['product_id'] else False) == prod]
            if suyas:
                ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', [l['id']] + suyas)
        # Kits: la factura lleva el kit y la salida sus componentes. Se
        # concilian juntos solo si lo abierto de los dos lados es igual.
        restos_fac = odoo.execute_kw('account.move.line', 'search_read', [[
            ('move_id', '=', inv_id), ('account_id', '=', cuenta), ('reconciled', '=', False)]],
            {'fields': ['id', 'amount_residual']})
        restos_sal = odoo.execute_kw('account.move.line', 'search_read', [dominio],
                                     {'fields': ['id', 'amount_residual']})
        if restos_fac and restos_sal:
            neto = sum(a_float(r['amount_residual']) for r in restos_fac + restos_sal)
            if abs(neto) <= 0.01 * (len(restos_fac) + len(restos_sal)):
                ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile',
                                     [r['id'] for r in restos_fac + restos_sal])
        final = odoo.execute_kw('account.move.line', 'read', [[l['id'] for l in de_factura]],
                                {'fields': ['reconciled']})
        return 'CONCILIADA' if all(f['reconciled'] for f in final) else 'PARCIAL'
    except Exception as e:
        log.warning(f"{so['name']}: conciliacion 205.06.003 fallo: {e}")
        return 'ERROR'


def postear_chatter(odoo, inv_id, record, raw, inv, notas):
    """Log de conciliacion en el chatter, en texto plano (Odoo escapa el HTML
    que llega por XML-RPC)."""
    det = raw.get('detalle', {})
    lineas = [
        f"FACTURACION AUTOMATICA {FUENTE['etiqueta'].upper()}",
        f"order_id: {record['mkp_order_id']}",
        f"SO Odoo: {record['odoo_so_name']}",
        f"Fecha de la venta (marketplace, hora CDMX): {raw.get('fecha_venta')}",
        f"Estado en el marketplace: {raw.get('estado_mkp')}",
        f"Factura Odoo: base {a_float(inv.get('amount_untaxed')):,.2f} | IVA "
        f"{a_float(inv.get('amount_tax')):,.2f} | total {a_float(inv.get('amount_total')):,.2f}",
        f"Pagado por el cliente: producto {a_float(raw.get('producto')):,.2f} + envio "
        f"{a_float(raw.get('envio')):,.2f} = {a_float(raw.get('referencia')):,.2f}",
    ]
    if MARKETPLACE == 'TIKTOK':
        lineas.append(f"Tienda TikTok: {det.get('tienda')}")
        lineas.append(f"Cupon pagado por TikTok (platform_discount): {a_float(raw.get('cupon')):,.2f}"
                      f" (no va en el CFDI; se registra al aplicar el cobro)")
        if det.get('statement_id'):
            lineas.append(f"statement_id: {det['statement_id']}")
    if MARKETPLACE == 'COPPEL':
        lineas.append(f"order_line_id: {', '.join(det.get('order_line_ids') or [])}")
        lineas.append(f"debited_date: {det.get('debited_date') or 'n/d'}")
    lineas += notas
    lineas.append(f"Ejecucion Kestra: {KESTRA_EXECUTION_ID}")
    try:
        odoo.execute_kw('account.move', 'message_post', [inv_id],
                        {'body': '\n'.join(lineas), 'message_type': 'comment'})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            log.warning(f"{record['odoo_so_name']}: no se pudo escribir el chatter: {e}")


# =============================================================================
# FASE B -- LOADER: descarte en bloque
# =============================================================================
def descartar_en_bloque(odoo, db_conn, records, ctx, stats):
    """Cierra en lotes lo que Odoo ya tiene resuelto y devuelve lo que falta.
    La primera corrida trae ~13,500 ordenes que facturo el 1a1: una por una son
    horas de consultas. Se pregunta a Odoo (no a la replica) y solo sirve para NO
    facturar; lo que no quede claro (o tenga varias SO) sigue a procesar()."""
    quedan, por_mes = [], {}
    for i in range(0, len(records), LOTE_PREVIAS):
        lote = records[i:i + LOTE_PREVIAS]
        nombres = [r['odoo_so_name'] for r in lote if r['odoo_so_name'] and r['status'] != 'TIMBRADO_PENDIENTE']
        sos = {s['name']: s for s in odoo.execute_kw('sale.order', 'search_read', [[
            ('name', 'in', nombres)]], {'fields': ['name', 'invoice_ids', 'effective_date']})}
        ids = [f for s in sos.values() for f in s['invoice_ids']]
        moves = {f['id']: f for f in odoo.execute_kw('account.move', 'search_read', [[
            ('id', 'in', ids), ('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel')]],
            {'fields': CAMPOS_FACTURA, 'order': 'id asc'})} if ids else {}
        cuentas = cxc_de_facturas(odoo, list(moves)) if moves else {}
        propias = facturas_propias(odoo, list(moves.values()), ctx)
        # Las del cierre 2026 no estan en invoice_ids: se buscan por la orden en la ref.
        cierre = facturas_cierre(odoo, [r['mkp_order_id'] for r in lote if r['status'] != 'TIMBRADO_PENDIENTE'])
        for r in lote:
            so = sos.get(r['odoo_so_name'])
            so_name = so['name'] if so else (r['odoo_so_name'] or '-')
            raw = json.loads(r['raw_json']) if r.get('raw_json') else {}
            previas = [moves[f] for f in sorted(so['invoice_ids']) if f in moves] if so else []
            del_cierre = [f for f in cierre.get(r['mkp_order_id'], []) if f['id'] not in moves]
            status = nota = None
            if r['status'] == 'TIMBRADO_PENDIENTE':
                pass
            elif del_cierre:
                status, nota = clasificar_previas(previas + del_cierre, cuentas, raw, propias)
            elif not so or len(raw.get('sos') or []) > 1:
                pass
            elif previas:
                status, nota = clasificar_previas(previas, cuentas, raw, propias)
            elif raw.get('reembolso_decidido') and not so.get('effective_date'):
                status, nota = 'REEMBOLSADA_SIN_FACTURA', nota_reembolso(raw)
            if status == 'FACTURA_SIN_TIMBRE' and REEMITIR_MUESTRAS:
                status = None           # procesar() la cancela y la emite de nuevo
            if status not in ('ALREADY_ODOO_INVOICED', 'FACTURA_SIN_TIMBRE', 'REEMBOLSADA_SIN_FACTURA') \
                    or not claim(db_conn, r['id']):
                quedan.append(r)
                continue
            update_control(db_conn, r['id'], status, error_log=nota)
            stats['estados'][status] = stats['estados'].get(status, 0) + 1
            stats['detalle'].setdefault(status, []).append(f"{r['mkp_order_id']} | {so_name} | {nota}")
            contar_previa(stats, so_name, nota)
            stats['filas'].append(fila_csv(r, raw, status, nota))
            mes = str(raw.get('fecha_venta') or 'sin fecha')[:7]
            por_mes[(mes, status)] = por_mes.get((mes, status), 0) + 1
    # Finanzas (F-80): cuantas ventas saca el descarte, por mes.
    for (mes, status), n in sorted(por_mes.items()):
        log.info(f"[DESCARTE] {mes} {status}: {n}")
    return quedan


def nota_reembolso(raw):
    return (f"Reembolso del 100% decidido y sin salida en Odoo ({raw.get('estado_mkp')}). "
            f"Sin factura ni NC; se reevalua.")


def fila_csv(record, raw, decision, nota, **extra):
    return dict({
        'marketplace': MARKETPLACE, 'order_id': record['mkp_order_id'],
        'so': record['odoo_so_name'] or '', 'decision': decision,
        'fecha_venta': str(raw.get('fecha_venta') or '')[:10], 'fecha_factura': '', 'factura': '',
        'total': '', 'pagado_cliente': raw.get('referencia', ''), 'nota': nota or ''}, **extra)


# =============================================================================
# FASE B -- LOADER: facturas que se cancelaron en Odoo
# =============================================================================
def reabrir_canceladas(odoo, db_conn):
    """Una orden cerrada como facturada cuya factura se cancelo vuelve a la cola: el
    proceso la emite de nuevo por lo que pago el cliente (las del 1a1 con el cupon
    dentro, las nuestras). La replica dice cuales SO volvieron a 'to invoice' y Odoo
    confirma que no queda ninguna factura viva. Se espera un dia desde la
    cancelacion, por si Finanzas esta por emitir una a nombre del cliente. Va antes
    del miner, para que la orden se evalue con el estado de hoy."""
    cur = db_conn.cursor(dictionary=True)
    cur.execute(f"SELECT id, mkp_order_id, odoo_so_name FROM {TBL_BILLING} WHERE marketplace = %s "
                f"AND status IN ('ODOO_INVOICED', 'ALREADY_ODOO_INVOICED') AND odoo_so_name IS NOT NULL",
                (MARKETPLACE,))
    cerradas, reabiertas = {r['odoo_so_name']: r for r in cur.fetchall()
                            if not ORDER_IDS or r['mkp_order_id'] in ORDER_IDS}, 0
    nombres, por_facturar = list(cerradas), []
    for i in range(0, len(nombres), 1000):
        ch = nombres[i:i + 1000]
        cur.execute(f"SELECT name FROM somos_reyes.odoo_new_sale_order_live WHERE invoice_status = 'to invoice' "
                    f"AND name IN ({','.join(['%s'] * len(ch))})", tuple(ch))
        por_facturar += [r['name'] for r in cur.fetchall()]
    hace_un_dia = f"{ahora() - timedelta(hours=UTC_local) - timedelta(days=1):%Y-%m-%d %H:%M:%S}"
    for nombre in por_facturar:
        r = cerradas[nombre]
        order_id = None if MARKETPLACE == 'MUESTRAS' else r['mkp_order_id']
        sos = buscar_sos(odoo, [nombre], order_id)
        if not sos or facturas_de_la_orden(odoo, sos, r['mkp_order_id']):
            continue
        canceladas = odoo.execute_kw('account.move', 'search_read', [[
            ('invoice_origin', '=', nombre), ('move_type', '=', 'out_invoice'), ('state', '=', 'cancel')]],
            {'fields': ['name', 'write_date']})
        if not canceladas or max(str(f['write_date']) for f in canceladas) > hace_un_dia:
            continue
        cur.execute(f"UPDATE {TBL_BILLING} SET status = 'PENDING', retry_count_loader = 0, error_log = %s, "
                    f"raw_json = JSON_SET(raw_json, '$.reabierta', 1) WHERE id = %s",
                    (f"Se cancelo {', '.join(str(f['name']) for f in canceladas)}: se vuelve a evaluar", r['id']))
        reabiertas += 1
    db_conn.commit()
    cur.close()
    log.info(f"[REABRIR] {len(por_facturar)} cerradas que Odoo da por facturar; {reabiertas} sin factura "
             f"viva vuelven a la cola.")
    return reabiertas


# =============================================================================
# FASE B -- LOADER: orden sin salida de almacen
# =============================================================================
def revisar_sin_salida(db_conn, oid, raw, so, stats):
    """(status, nota, vivo). status None = se puede facturar aunque no haya salido.
    Lo usan la factura nueva y el reintento de timbrado."""
    # Reembolso del 100% decidido (Finanzas 7-dic, punto 2).
    if raw.get('reembolso_decidido'):
        return 'REEMBOLSADA_SIN_FACTURA', nota_reembolso(raw), None
    # Estado EN VIVO (Finanzas 9-dic, punto 1). Solo sirve para NO facturar. Sin
    # credenciales o con la API caida decide la regla de la lectura.
    vivo = estado_en_vivo(MARKETPLACE, db_conn, oid, raw.get('seller_name'))
    stats['consulta_vivo']['API' if vivo else 'tablas'] += 1
    if vivo and vivo['cancelada']:
        return 'NO_VENTA', f"Cancelada en el marketplace ({vivo['fuente']}: {vivo['estado']})", vivo
    if vivo and vivo['reembolso']:
        return ('REEMBOLSADA_SIN_FACTURA', f"Reembolso del 100% decidido ({vivo['fuente']}) y sin salida en "
                                           f"Odoo. Sin factura ni NC; se reevalua.", vivo)
    # SO cancelada en Odoo: solo si el marketplace la da por enviada.
    enviada = vivo['enviada'] if vivo else bool(raw.get('enviada'))
    if so['state'] == 'cancel' and not enviada:
        return ('SO_CANCELADA_SIN_SALIDA',
                f"SO cancelada en Odoo y sin salida; el marketplace no la da por enviada "
                f"({vivo['estado'] if vivo else raw.get('estado_mkp')}). Se reevalua.", vivo)
    return None, None, vivo


# =============================================================================
# FASE B -- LOADER: timbrado pendiente
# =============================================================================
def motivo_para_no_timbrar(odoo, db_conn, record, raw, inv_id, stats):
    """Entre publicar y reintentar pudo pasar un dia: se revisa lo mismo que antes de
    crear. FAIL-CLOSED: si una lectura falla, la excepcion deja la orden sin timbrar."""
    so, sos = sos_de_la_orden(odoo, record, raw)
    if not so:
        return f"la SO {record['odoo_so_name']} ya no existe en Odoo"
    otras = [f for f in facturas_de_la_orden(odoo, sos, record['mkp_order_id']) if f['id'] != inv_id]
    if otras:
        return f"la orden ya tiene otra factura ({', '.join(str(f['name'] or f['id']) for f in otras)})"
    if raw.get('precio_simbolico'):
        return None
    if not raw.get('cobrada', True) or raw.get('sin_fuente'):
        return f"el marketplace ya no la da por vendida ({raw.get('estado_mkp')})"
    if so.get('effective_date'):
        return None         # ya salio: va factura y la NC sale por devoluciones
    return revisar_sin_salida(db_conn, record['mkp_order_id'], raw, so, stats)[1]


def timbrar_y_contar(odoo, inv_id, etiqueta, stats):
    """Todo timbrado pasa por aqui: cuenta para el freno del PAC caido."""
    uuid, error = timbrar(odoo, inv_id, etiqueta)
    stats['timbres_fallidos_seguidos'] = 0 if uuid else stats['timbres_fallidos_seguidos'] + 1
    return uuid, error


def reintentar_timbrado(odoo, db_conn, record, ctx, stats):
    """Factura publicada sin CFDI: se lee en Odoo y, si sigue sin UUID, se timbra
    ESA factura. Nunca se crea otra. Un timbrado de respuesta incierta se resuelve
    aqui: si el PAC lo hizo, el UUID ya esta."""
    raw = json.loads(record['raw_json'])
    if not raw.get('facturas_odoo'):
        # Sin el id no se adivina: procesar() busca las facturas de la SO en Odoo.
        return procesar(odoo, db_conn, record, ctx, stats)
    previa = raw['facturas_odoo'][0]
    so_name, intentos = record['odoo_so_name'], record['retry_count_loader']
    r = odoo.execute_kw('account.move', 'search_read', [[('id', '=', previa['id'])]],
                        {'fields': ['name', 'state', 'invoice_date', 'amount_total', 'l10n_mx_edi_cfdi_uuid']})
    inv = r[0] if r else None

    def cerrar(status, nota, uuid=None, retry=False):
        previa.update({'uuid': uuid, 'timbre': 'OK' if uuid else previa.get('timbre')})
        update_control(db_conn, record['id'], status, error_log=nota, cfdi_uuid=uuid,
                       sumar_retry=retry, facturas=[previa])
        stats['estados'][status] = stats['estados'].get(status, 0) + 1
        stats['detalle'].setdefault(status, []).append(f"{record['mkp_order_id']} | {so_name} | {nota}")
        stats['filas'].append(fila_csv(record, raw, status, nota, factura=previa['factura'],
                                       fecha_factura=previa.get('fecha', ''), total=previa.get('total', '')))

    if not inv or inv['state'] == 'cancel':
        return cerrar('PENDING', f"{previa['factura']} se cancelo o se borro sin timbrar: se vuelve a evaluar")
    previa.update({'fecha': inv['invoice_date'], 'total': a_float(inv['amount_total'])})
    uuid = inv['l10n_mx_edi_cfdi_uuid'] or None
    error = None
    exigida = previa.get('fecha_exigida')
    if not uuid and exigida and str(inv['invoice_date']) != exigida:
        return cerrar('TIMBRADO_PENDIENTE', f"{inv['name']}: FECHA_INCORRECTA {inv['invoice_date']}, debe ser "
                                            f"{exigida}. Cancelarla en Odoo: el proceso la vuelve a emitir")
    if not uuid and inv['state'] == 'posted' and DO_STAMPING:
        # El SAT acepta hasta 72 h desde la fecha del CFDI (fin de ese dia).
        limite = datetime.strptime(str(inv['invoice_date']), '%Y-%m-%d') + timedelta(days=4, minutes=-20)
        motivo = motivo_para_no_timbrar(odoo, db_conn, record, raw, previa['id'], stats)
        if motivo:
            return cerrar('TIMBRADO_PENDIENTE', f"NO_TIMBRAR {inv['name']}: {motivo}. Cancelarla en Odoo")
        if intentos >= MAX_INTENTOS:
            return cerrar('TIMBRADO_PENDIENTE', f"{inv['name']}: {intentos} intentos sin CFDI. "
                                                f"Corregir la causa y timbrarla en Odoo")
        if ahora() >= limite:
            return cerrar('TIMBRADO_PENDIENTE', f"{inv['name']}: fuera de las 72 h del SAT "
                                                f"({inv['invoice_date']}). Cancelarla en Odoo: el proceso "
                                                f"la vuelve a emitir con fecha del dia")
        stats['emitidas'] += 1
        uuid, error = timbrar_y_contar(odoo, previa['id'], so_name, stats)
    if not uuid and DO_STAMPING:
        return cerrar('TIMBRADO_PENDIENTE', f"TIMBRADO_FALLIDO {inv['name']} ({inv['state']}): "
                                            f"{(error or 'no esta publicada')[:300]}", retry=bool(error))
    so, _ = sos_de_la_orden(odoo, record, raw)
    conc = conciliar_salida(odoo, so, previa['id'], ctx['cuenta_205']) if so else 'ERROR'
    cerrar('ODOO_INVOICED', f"{inv['name']} timbrada en un reintento | {ACCOUNT_MERC_NO_ENVIADA}: {conc}", uuid=uuid)


# =============================================================================
# FASE B -- LOADER: muestras en $0 sin CFDI (MKP_REEMITIR_MUESTRAS)
# =============================================================================
def sin_unspsc(odoo, inv_id, cache):
    """Productos (o unidades) de la factura sin clave del SAT: el PAC rechazaria la nueva."""
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[
        ('move_id', '=', inv_id), ('display_type', '=', 'product')]],
        {'fields': ['product_id', 'product_uom_id']})
    malos = [] if lineas else ['factura sin lineas de producto']
    for l in lineas:
        for modelo, valor in (('product.product', l['product_id']), ('uom.uom', l['product_uom_id'])):
            if not valor:
                malos.append(f'linea sin {modelo}')
                continue
            if (modelo, valor[0]) not in cache:
                r = odoo.execute_kw(modelo, 'read', [[valor[0]]], {'fields': ['unspsc_code_id']})
                cache[(modelo, valor[0])] = bool(r and r[0]['unspsc_code_id'])
            if not cache[(modelo, valor[0])]:
                malos.append(valor[1])
    return sorted(set(malos))


def motivo_para_no_reemitir(odoo, so, sos, existentes, ctx):
    """None si la factura en $0 se puede cancelar Y la de $0.01 se puede emitir hoy."""
    if len(existentes) != 1:
        return f"la SO tiene {len(existentes)} facturas"
    f = existentes[0]
    if a_float(f['amount_total']) != 0 or f.get('l10n_mx_edi_cfdi_uuid'):
        return 'no es una factura en $0 sin CFDI'
    if f['invoice_origin'] != so['name'] or f['ref'] not in (False, '', f"{IDEMPOTENCY_PREFIX}{so['name']}"):
        return f"no es del 1a1 (origen {f['invoice_origin']}, ref {f['ref']})"
    if so['state'] not in ('sale', 'done') or len(sos) != 1:
        return f"la SO esta en '{so['state']}' o la orden tiene varias"
    if not so.get('effective_date'):
        return 'la SO no tiene salida'
    m = odoo.execute_kw('account.move', 'read', [[f['id']]],
                        {'fields': ['invoice_date', 'l10n_mx_edi_cfdi_state']})[0]
    if m.get('l10n_mx_edi_cfdi_state'):
        return f"tiene estado de CFDI ({m['l10n_mx_edi_cfdi_state']})"
    # La nueva sale con la fecha del dia: en otro ano, el costo cambiaria de ejercicio.
    if ahora().date() != HOY_CORRIDA.date() or str(m['invoice_date'])[:4] != f'{HOY_CORRIDA:%Y}':
        return f"la factura nueva no saldria en {str(m['invoice_date'])[:4]}"
    if odoo.execute_kw('account.move', 'search_read', [[
            ('reversed_entry_id', '=', f['id']), ('state', '!=', 'cancel')]], {'fields': ['name']}):
        return 'tiene nota de credito'
    malos = sin_unspsc(odoo, f['id'], ctx.setdefault('unspsc', {}))
    return f"sin clave UNSPSC: {', '.join(malos)}" if malos else None


def cancelar_en_cero(odoo, f):
    """Cancela una factura sin CFDI (no hay nada que cancelar en el SAT). Decide el
    estado que se LEE, no la respuesta. Devuelve el error o None."""
    error = ''
    try:
        if f['state'] == 'posted':
            ejecutar_sin_retorno(odoo, 'account.move', 'button_draft', [f['id']])
        ejecutar_sin_retorno(odoo, 'account.move', 'button_cancel', [f['id']])
    except Exception as e:
        error = str(e)[:300]
    estado = odoo.execute_kw('account.move', 'read', [[f['id']]], {'fields': ['state']})[0]['state']
    if estado != 'cancel':
        return f"{f['name']} quedo en '{estado}': {error}"
    try:
        odoo.execute_kw('account.move', 'message_post', [f['id']], {
            'body': 'Cancelada por Data via API (Finanzas, 31-dic-2026): muestra que el 1a1 publico en $0 '
                    'sin CFDI. Se emite de nuevo a $0.01 por pieza.', 'message_type': 'comment'})
    except Exception as e:
        if 'cannot marshal None' not in str(e):
            log.warning(f"{f['name']}: cancelada, pero no se pudo escribir la nota: {e}")
    return None


def canceladas_sin_factura(stats):
    """SO a las que esta corrida les cancelo la de $0 y no les timbro la nueva."""
    hechas = {f['so'] for f in stats['facturadas']}
    return [so for so in stats['canceladas_en_cero'] if so not in hechas]


# =============================================================================
# FASE B -- LOADER: una orden
# =============================================================================
def procesar(odoo, db_conn, record, ctx, stats):
    so_name = record['odoo_so_name']
    oid = record['mkp_order_id']
    raw = json.loads(record['raw_json']) if record.get('raw_json') else {}

    def fila(decision, nota, **extra):
        stats['filas'].append(fila_csv(record, raw, decision, nota, **extra))

    def cerrar(status, nota=None, retry=False):
        update_control(db_conn, record['id'], status, error_log=nota, sumar_retry=retry)
        stats['estados'][status] = stats['estados'].get(status, 0) + 1
        stats['detalle'].setdefault(status, []).append(f"{oid} | {so_name or '-'} | {nota or ''}")
        fila(status, nota)

    def esperar(nota, contador):
        update_control(db_conn, record['id'], 'PENDING', error_log=nota)
        stats[contador] += 1
        fila('PENDING', nota)

    if not so_name:
        return cerrar('NO_SO_IN_ODOO', 'Sin SO cruzada')
    so, sos = sos_de_la_orden(odoo, record, raw)
    if not so:
        return cerrar('NO_SO_IN_ODOO', f'SO {so_name} no existe en Odoo')
    # Revision: corrida solo_lista, o venta historica sin el OK de Finanzas. Hace
    # las mismas validaciones y no escribe nada en Odoo.
    revision = SOLO_LISTA or not aprobada(raw)

    equipo = so['team_id'][1] if so.get('team_id') else ''
    if equipo not in FUENTE['equipos']:
        return cerrar('EQUIPO_DISTINTO', f"La SO es de '{equipo}', no de {'/'.join(FUENTE['equipos'])}")
    simbolico = bool(raw.get('precio_simbolico'))
    cxc_codigo = cxc_de_orden(raw)
    # Hasta unos centavos sigue siendo muestra: algunas SO ya traen el $0.01.
    if simbolico and a_float(so['amount_total']) >= 0.05:
        return cerrar('TOTAL_DIFF', f"La SO ya no es de $0 ({a_float(so['amount_total']):,.2f}): no es muestra")

    # --- Re-validacion FAIL-CLOSED: ya hay factura viva? ---
    cancelada = None
    try:
        existentes = facturas_de_la_orden(odoo, sos, oid)
        propias = facturas_propias(odoo, existentes, ctx)
        borradores = [f['id'] for f in existentes if f['state'] == 'draft' and f['id'] in propias]
        if borradores and not revision:
            for i in borradores:
                log.warning(f"{so_name}: borrador {i} de una corrida cortada. {descartar_borrador(odoo, i)}")
            existentes = facturas_de_la_orden(odoo, sos, oid)
    except Exception as e:
        return cerrar('ERROR', f'No se pudo re-validar duplicidad: {e}')
    if existentes:
        cuentas = cxc_de_facturas(odoo, [f['id'] for f in existentes])
        status, nota = clasificar_previas(existentes, cuentas, raw, propias)
        # Un borrador del 1a1 en $0 es una cancelacion que se quedo a medias.
        reemitir = (REEMITIR_MUESTRAS and simbolico and not revision
                    and status in ('FACTURA_SIN_TIMBRE', 'BORRADOR_EN_ODOO'))
        if reemitir:
            motivo = motivo_para_no_reemitir(odoo, so, sos, existentes, ctx)
            if motivo:
                return cerrar(status, f"NO_REEMITIDA: {motivo}. {nota}")
            error = cancelar_en_cero(odoo, existentes[0])
            if error:
                return cerrar('ERROR', f"No se cancelo la factura en $0: {error}", retry=True)
            stats['canceladas_en_cero'].append(so_name)
            cancelada = existentes[0]['name']
            # Con la cancelacion cambian lo facturado de la SO y sus facturas: se relee.
            so, sos = sos_de_la_orden(odoo, record, raw)
            if facturas_de_la_orden(odoo, sos, oid):
                return cerrar('ERROR', f"{cancelada} cancelada, pero la SO aun tiene factura viva")
        else:
            contar_previa(stats, so_name, nota)
        if not reemitir and status != 'TIMBRADO_PENDIENTE':
            return cerrar(status, nota)
    if existentes and not cancelada:
        if revision:
            # La corrida diaria la encuentra otra vez en Odoo y la timbra.
            return cerrar('PENDING', nota)
        f = existentes[0]
        raw['facturas_odoo'] = [{'factura': f['name'], 'id': f['id'], 'timbre': 'PENDIENTE'}]
        update_control(db_conn, record['id'], status, error_log=nota,
                       facturas=raw['facturas_odoo'], reiniciar=True)
        record.update(status=status, raw_json=json.dumps(raw), retry_count_loader=0)
        return reintentar_timbrado(odoo, db_conn, record, ctx, stats)

    vigentes = [x['name'] for x in sos if x['state'] in ('sale', 'done')]
    if [n for n in vigentes if n != so_name]:
        return cerrar('SO_MULTIPLE', f"La orden tiene otra SO vigente en Odoo: {', '.join(vigentes)}")

    con_salida = bool(so.get('effective_date'))
    so_cancelada = so['state'] == 'cancel'
    notas = [f"Sustituye a {cancelada}, en $0 y sin CFDI (cancelada)"] if cancelada else []
    vivo = None

    if simbolico:
        # --- Muestras $0 (Finanzas 9-dic, punto 5): solo con la salida hecha ---
        if not con_salida:
            return esperar('SIN_SALIDA: SO de $0 sin salida hecha; se factura a $0.01 cuando salga',
                           'en_gracia')
    else:
        # --- Finanzas cancelo la factura de una venta reembolsada: no se reemite ---
        if raw.get('reabierta') and raw.get('reembolso_decidido'):
            return cerrar('REEMBOLSADA_SIN_FACTURA', 'Su factura se cancelo en Odoo y la venta esta '
                                                     'reembolsada al 100%: no se vuelve a emitir')
        if not con_salida:
            status, nota, vivo = revisar_sin_salida(db_conn, oid, raw, so, stats)
            if status:
                return cerrar(status, nota)
            if vivo:
                notas.append(f"Estado confirmado en vivo ({vivo['fuente']}): {vivo['estado']}")
        elif raw.get('reembolso_decidido'):
            notas.append('Reembolso del 100% decidido con salida de almacen: se factura y la NC '
                         'sale por el flujo de devoluciones')

    # --- Lista para facturar: salida de Odoo o 3 dias desde la fecha del marketplace ---
    fecha = fecha_factura(raw)
    venta = fecha_venta(raw)
    if not con_salida and not simbolico:
        barrido = bool(fecha and es_barrido())
        if not barrido and (HOY_CORRIDA - venta) < timedelta(days=GRACE_DAYS):
            return esperar(f"EN_GRACIA: sin salida en Odoo; venta del {venta:%Y-%m-%d %H:%M}",
                           'en_gracia')
        # El estado tiene que haberse leido DESPUES de cumplido el plazo (en el
        # barrido, en la carga del dia). Con consulta en vivo ya esta fresco.
        if not vivo:
            leido = raw.get('lectura_estado')
            leido = datetime.strptime(leido[:19], '%Y-%m-%d %H:%M:%S') if leido else None
            exigido = (inicio_de_mes(HOY_CORRIDA).replace(day=HOY_CORRIDA.day) if barrido
                       else venta + timedelta(days=GRACE_DAYS))
            if leido and HOY_CORRIDA - leido > timedelta(hours=MAX_HORAS_FUENTE):
                stats['lectura_vieja'].add(raw.get('seller_name') or FUENTE['etiqueta'])
            if not leido or leido < exigido:
                return esperar(f"ESPERANDO_LECTURA: el estado del marketplace se leyo "
                               f"{leido:%Y-%m-%d %H:%M} y tiene que ser posterior a "
                               f"{exigido:%Y-%m-%d %H:%M}" if leido else
                               "ESPERANDO_LECTURA: no se sabe cuando se leyo el estado",
                               'esperando_lectura')
            notas.append(f"Estado leido en la carga del {leido:%Y-%m-%d %H:%M}, despues del plazo")
    if fecha and ahora() >= limite_72h():
        stats['fuera_72h'].append(so_name)
        return esperar(f"FUERA_72H: ya no se puede timbrar con fecha {fecha}", 'en_gracia')
    if not fecha and venta_de_mes_anterior(raw):
        notas.append(f"Venta del mes anterior ({venta:%Y-%m-%d}) facturada fuera del cierre")
        stats['mes_anterior_fuera_cierre'].append(so_name)

    # --- Estado de la SO: toda venta cobrada se factura ---
    if so_cancelada:
        notas.append('SO cancelada en Odoo con venta enviada: se factura; la NC sale por el '
                     'flujo de devoluciones')
    if so['state'] in ('draft', 'sent'):
        if revision:
            notas.append('La SO esta en borrador: se confirmaria para facturarla')
        else:
            motivo = confirmar_so(odoo, so)
            if motivo:
                return cerrar('SO_DRAFT', motivo)
            notas.append('La SO estaba en borrador y se confirmo para facturarla')

    lineas, producto_so, envio_so, sin_iva = armar_lineas(odoo, so, ctx, escribir=not revision)
    if not lineas:
        return cerrar('ALREADY_ODOO_INVOICED', 'Sin lineas pendientes de facturar')

    envio_mkp = a_float(raw.get('envio'))
    if simbolico:
        # $0.01 por pieza: el SAT no acepta conceptos en $0. Una factura por SO.
        for c in lineas:
            c[2]['price_unit'] = 0.01
            c[2]['tax_ids'] = [(6, 0, [ctx['impuesto']])]
        raw['referencia'] = total_de(lineas)
        notas.append(f"Muestra con salida: precio simbolico $0.01 por pieza (Finanzas, 9-dic). "
                     f"Canal: {(raw.get('detalle') or {}).get('canal') or 'sin canal'}")
    else:
        # --- Importe $0 que no es muestra: no se factura ---
        if a_float(raw.get('referencia')) < 0.01:
            return cerrar('TOTAL_DIFF', 'El cliente pago $0 (cupon del 100%): no hay CFDI posible en $0')
        if total_de(lineas) == 0:
            return cerrar('TOTAL_DIFF', f"La SO suma $0 y el cliente pago {a_float(raw.get('referencia')):,.2f}")

        if sin_iva:
            return cerrar('TOTAL_DIFF', f"SIN_IVA: la SO tiene lineas con precio y sin impuesto "
                                        f"({', '.join(sin_iva)}). Corregir la SO")

        # --- Envio que pago el cliente (Finanzas 7-dic, punto 4) ---
        if envio_mkp > 0 and envio_so == 0:
            lineas.append(comando_envio(envio_mkp, ctx))
            notas.append(f"Envio pagado por el cliente agregado a la factura: C-ENVIO {envio_mkp:,.2f}")
            envio_so = envio_mkp

    # --- Importe EXACTO: lo que pago el cliente (punto 1) ---
    referencia = a_float(raw.get('referencia'))
    dif = round(referencia - total_de(lineas), 2)
    consistencia = (f"SO producto {producto_so:,.2f} / envio {envio_so:,.2f} vs {MARKETPLACE} "
                    f"producto {a_float(raw.get('producto')):,.2f} / envio {envio_mkp:,.2f}"
                    f" / cupon {a_float(raw.get('cupon')):,.2f}")
    cupon = a_float(raw.get('cupon'))
    if cupon > AJUSTE_MAXIMO and abs(dif + cupon) <= AJUSTE_MAXIMO:
        quitar_cupon(lineas, cupon, ctx)
        dif = round(referencia - total_de(lineas), 2)
        notas.append(f"CUPON_FUERA_DEL_CFDI: la SO traia sumado el cupon de {FUENTE['etiqueta']} "
                     f"({cupon:,.2f}); se factura lo que pago el cliente")
        stats['cupon_en_so'].append(so_name)
    if abs(dif) >= 0.005:
        linea = ajustar_centavos(lineas, dif, ctx) if abs(dif) <= AJUSTE_MAXIMO else None
        if not linea:
            return cerrar('TOTAL_DIFF', f"Factura {total_de(lineas):,.2f} vs pagado por el cliente "
                                        f"{referencia:,.2f} (dif {dif:+,.2f}). {consistencia}")
        notas.append(f"AJUSTE_CENTAVOS {dif:+.2f} en '{linea}' para que la factura de exactamente "
                     f"lo que pago el cliente")
        stats['ajuste_centavos'].append(f"{so_name} {dif:+.2f}")

    # --- Kits de SO cancelada: sin la liga a la SO el costo sale en 0 ---
    religar = []
    if so_cancelada:
        for cmd in lineas:
            if cmd[2].get('product_id') and cmd[2].get('sale_line_ids') \
                    and es_kit(odoo, cmd[2]['product_id'], ctx['kits']):
                religar += [(cmd[2]['product_id'], l[1]) for l in cmd[2].pop('sale_line_ids')]

    # --- Revision: hasta aqui llegan las validaciones; no se crea nada ---
    if revision:
        nota = ' | '.join(notas + [f"Consistencia: {consistencia}"])
        status = 'PENDING' if aprobada(raw) else 'LISTA_PREVIA'
        update_control(db_conn, record['id'], status, error_log=f"LISTA_PREVIA: {nota}"[:1000])
        stats['lista'].append(so_name)
        fila('SE_FACTURARIA', nota, fecha_factura=fecha or f"{HOY_CORRIDA:%Y-%m-%d} (del dia)",
             total=total_de(lineas), pagado_cliente=referencia)
        return

    ref = f'{IDEMPOTENCY_PREFIX}{so_name}'
    vals = {
        'ref': ref,
        'move_type': 'out_invoice',
        'partner_id': PARTNER_ID_PUBLICO_GENERAL,
        'invoice_origin': so_name,
        'invoice_line_ids': lineas,
        'l10n_mx_edi_usage': 'S01',
        'l10n_mx_edi_payment_method_id': 3,
        'l10n_mx_edi_payment_policy': 'PUE',
        'team_id': so['team_id'][0],
        'invoice_payment_term_id': 1,
    }
    if fecha:
        vals['invoice_date'] = vals['date'] = fecha

    # --- CREATE ---
    try:
        inv_id = odoo.execute_kw('account.move', 'create', [vals])
    except OdooWriteUncertain as e:
        encontrada = buscar_por_ref(odoo, ref)
        if not encontrada:
            return cerrar('ERROR', f'WRITE_UNCERTAIN en create, sin factura en Odoo: {e}')
        inv_id = encontrada[0]['id']
        log.warning(f"{so_name}: create incierto; se adopta {encontrada[0]['name']}.")
    except xmlrpc.client.Fault as e:
        return cerrar('ERROR', f'Odoo rechazo el create: {e.faultString[:300]}', retry=True)

    # --- CxC del marketplace y candados antes de publicar ---
    # Lo que falle aqui borra el borrador: ninguno sobrevive a la corrida.
    error_previo, rechazo = None, True
    try:
        error_previo = preparar_borrador(odoo, inv_id, cxc_codigo, referencia, fecha, ctx)
    except Exception as e:
        rechazo = isinstance(e, xmlrpc.client.Fault)
        error_previo = f"No se pudo preparar el borrador: {str(e)[:300]}"
    if error_previo:
        return cerrar('ERROR', f"{error_previo}. {descartar_borrador(odoo, inv_id)}", retry=rechazo)

    # --- POST: decide el estado que queda en Odoo, no la respuesta ---
    error_post, rechazo = '', False
    try:
        odoo.execute_kw('account.move', 'action_post', [[inv_id]])
    except OdooWriteUncertain as e:
        log.warning(f"{so_name}: post incierto, se verifica leyendo: {e}")
        error_post = str(e)[:300]
    except xmlrpc.client.Fault as e:
        error_post, rechazo = e.faultString[:300], True
    campos = ['name', 'state', 'amount_untaxed', 'amount_tax', 'amount_total', 'invoice_date']
    inv = odoo.execute_kw('account.move', 'read', [[inv_id]], {'fields': campos})[0]
    if inv['state'] != 'posted':
        return cerrar('ERROR', f"No se publico: {error_post}. {descartar_borrador(odoo, inv_id)}",
                      retry=rechazo)

    # Desde aqui la factura EXISTE: si algo truena, la orden queda en
    # TIMBRADO_PENDIENTE con su id y la siguiente corrida la termina.
    factura = {'factura': inv['name'], 'id': inv_id, 'fecha': inv['invoice_date'],
               'total': a_float(inv['amount_total']), 'timbre': 'PENDIENTE', 'uuid': None}
    update_control(db_conn, record['id'], 'TIMBRADO_PENDIENTE', facturas=[factura],
                   error_log=f"{inv['name']} publicada; falta timbrar", reiniciar=True)
    record['publicada'] = inv['name']
    stats['emitidas'] += 1

    if religar:
        religar_kits(odoo, inv_id, religar, so_name)
    fecha_ok = not fecha or str(inv['invoice_date']) == fecha
    if fecha and fecha_ok:
        try:
            odoo.execute_kw('account.move', 'write',
                            [[inv_id], {'l10n_mx_edi_post_time': f"{fecha} 23:59:59"}],
                            {'context': {'tracking_disable': True}})
        except Exception as e:
            log.warning(f"{so_name}: no se pudo fijar la hora del CFDI: {e}")

    # --- TIMBRADO: solo produccion ---
    timbre, error_timbre, uuid = 'APAGADO', None, None
    if DO_STAMPING and fecha_ok:
        uuid, error_timbre = timbrar_y_contar(odoo, inv_id, so_name, stats)
        timbre = 'OK' if uuid else 'FALLIDO'
    elif DO_STAMPING:
        timbre, factura['fecha_exigida'] = 'FALLIDO', fecha
        error_timbre = f"FECHA_INCORRECTA: al publicar quedo {inv['invoice_date']} y debe ser {fecha}"

    conc = conciliar_salida(odoo, so, inv_id, ctx['cuenta_205'])
    if so_cancelada and conc == 'SIN_SALIDA':
        conc = 'SO_CANCELADA'      # la 205.06.003 se concilia con la NC tipo A
    stats['conciliacion_205'][conc] = stats['conciliacion_205'].get(conc, 0) + 1
    notas.append(f"Mercancias facturadas no enviadas ({ACCOUNT_MERC_NO_ENVIADA}): {conc}")
    notas.append(f"Consistencia: {consistencia}")
    if timbre == 'FALLIDO':
        notas.insert(0, f"TIMBRADO_FALLIDO: {(error_timbre or '')[:300]}")
    postear_chatter(odoo, inv_id, record, raw, inv, notas)

    total = a_float(inv['amount_total'])
    status = 'TIMBRADO_PENDIENTE' if timbre == 'FALLIDO' else 'ODOO_INVOICED'
    if status == 'ODOO_INVOICED':
        stats['facturadas'].append({
            'order_id': oid, 'so': so_name, 'so_estado': so['state'], 'con_out': con_salida,
            'factura': inv['name'], 'fecha': inv['invoice_date'], 'total_odoo': total,
            'referencia': referencia, 'envio': envio_so, 'dif': round(total - referencia, 2),
            'conciliacion_205': conc, 'timbre': timbre})
    else:
        stats['detalle'].setdefault(status, []).append(f"{oid} | {so_name} | {inv['name']} {error_timbre}")
    factura.update({'timbre': timbre, 'uuid': uuid})
    update_control(db_conn, record['id'], status, error_log=' | '.join(notas), cfdi_uuid=uuid,
                   facturas=[factura], sumar_retry=(timbre == 'FALLIDO'))
    stats['estados'][status] = stats['estados'].get(status, 0) + 1
    fila(status, ' | '.join(notas), factura=inv['name'], fecha_factura=inv['invoice_date'],
         total=total, pagado_cliente=referencia)
    log.info(f"{so_name}: {inv['name']} {inv['invoice_date']} total {total:,.2f} "
             f"(cliente {referencia:,.2f}) | 205.06.003 {conc} | timbre {timbre}")


def nuevas_stats():
    return {'facturadas': [], 'estados': {}, 'detalle': {}, 'en_gracia': 0,
            'esperando_lectura': 0, 'consulta_vivo': {'API': 0, 'tablas': 0},
            'fuera_72h': [], 'cxc_incorrecta': [], 'duplicadas': [], 'ajuste_centavos': [],
            'mes_anterior_fuera_cierre': [], 'conciliacion_205': {}, 'lista': [], 'filas': [],
            'total_distinto': [], 'cupon_en_so': [], 'emitidas': 0, 'lectura_vieja': set(),
            'timbres_fallidos_seguidos': 0, 'detenida': None, 'agotadas': 0,
            'reabiertas': 0, 'so_sin_venta': 0, 'canceladas_en_cero': []}


def run_loader(db_conn, odoo, stats):
    reset_stuck_processing(db_conn)
    stats['agotadas'] = contar_agotadas(db_conn)

    # --- Control de integridad de la fuente (FAIL-CLOSED) ---
    motivo = validar_frescura(db_conn, *FUENTE['frescura']) if FUENTE['frescura'] else None
    if motivo:
        log.error(f"[LOADER] {motivo}")
        stats['detenida'] = motivo
        return

    # Los timbrados pendientes van al final: si el PAC sigue rechazando los mismos,
    # no frenan a las ventas nuevas.
    records = sorted(fetch_pendientes(db_conn), key=lambda r: r['status'] == 'TIMBRADO_PENDIENTE')
    if not records:
        log.info("[LOADER] Sin registros pendientes.")
        return
    log.info(f"[LOADER] {len(records)} registro(s) por procesar. Dia de la corrida "
             f"{HOY_CORRIDA:%Y-%m-%d %H:%M}{' (simulado)' if _HOY_PRUEBA else ''}"
             f"{' | cierre de mes' if en_cierre_de_mes() else ''}{' | barrido' if es_barrido() else ''}.")

    envio = odoo.execute_kw('product.product', 'search', [[('default_code', '=', PRODUCTO_ENVIO)]],
                            {'limit': 1})
    if not envio:
        raise Exception(f"No existe el producto {PRODUCTO_ENVIO} en Odoo.")
    ctx = {'cuentas': {FUENTE['cxc']: get_account_id(odoo, FUENTE['cxc'])},
           'cuenta_205': get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA),
           'impuesto': resolver_impuesto(odoo),
           'producto_envio': envio[0],
           'kits': {}}
    if SOLO_LISTA:
        log.info("[LOADER] CORRIDA DE REVISION (MKP_SOLO_LISTA=1): no se confirma ni se factura nada.")

    total = len(records)
    records = descartar_en_bloque(odoo, db_conn, records, ctx, stats)
    log.info(f"[LOADER] {total - len(records)} ya resueltas en Odoo (en bloque); quedan {len(records)}.")

    for i, record in enumerate(records, 1):
        # El tope es por fuente y cuenta todo lo que puede acabar en CFDI: cada
        # factura publicada y cada reintento de timbrado, salgan bien o no.
        hechas = len(stats['lista']) if SOLO_LISTA else stats['emitidas']
        if MAX_FACTURAS and hechas >= MAX_FACTURAS:
            log.info(f"[LOADER] Tope de {MAX_FACTURAS} facturas de {FUENTE['etiqueta']} alcanzado "
                     f"(MKP_MAX_FACTURAS).")
            break
        if stats['timbres_fallidos_seguidos'] >= MAX_TIMBRES_FALLIDOS:
            stats['detenida'] = f"{MAX_TIMBRES_FALLIDOS} timbrados fallidos seguidos"
            log.error(f"[LOADER] Corrida detenida: {stats['detenida']}. No se publica nada mas.")
            break
        if len(canceladas_sin_factura(stats)) >= MAX_TIMBRES_FALLIDOS:
            stats['detenida'] = f"{MAX_TIMBRES_FALLIDOS} muestras canceladas sin poder emitir la nueva"
            log.error(f"[LOADER] Corrida detenida: {stats['detenida']}. No se cancela nada mas.")
            break
        if not claim(db_conn, record['id']):
            continue
        try:
            if record['status'] == 'TIMBRADO_PENDIENTE':
                reintentar_timbrado(odoo, db_conn, record, ctx, stats)
            else:
                procesar(odoo, db_conn, record, ctx, stats)
        except Exception as e:
            # Con la factura ya publicada la orden NO vuelve a ERROR: se perderia
            # su id. Solo un rechazo de Odoo gasta intento; la red no.
            log.error(f"{record['odoo_so_name']}: error no controlado: {e}")
            con_factura = record.get('publicada') or record['status'] == 'TIMBRADO_PENDIENTE'
            status = 'TIMBRADO_PENDIENTE' if con_factura else 'ERROR'
            nota = f"{record.get('publicada') or ''} {e}".strip()[:1000]
            update_control(db_conn, record['id'], status, error_log=nota,
                           sumar_retry=isinstance(e, xmlrpc.client.Fault))
            stats['estados'][status] = stats['estados'].get(status, 0) + 1
            stats['detalle'].setdefault(status, []).append(
                f"{record['mkp_order_id']} | {record['odoo_so_name']} | {nota}")
            stats['filas'].append(fila_csv(record, {}, status, nota[:300]))
        if i % 25 == 0:
            log.info(f"  ...{i}/{len(records)}")
    stats['agotadas'] = contar_agotadas(db_conn)


def agregar_avisos_miner(db_conn, stats):
    """Ordenes que el miner cerro sin pasar por el loader (sin SO, varias SO, fuera
    de la fuente): al CSV y al aviso, como las demas."""
    vistas = {f['order_id'] for f in stats['filas']}
    cur = db_conn.cursor(dictionary=True)
    cur.execute(f"SELECT mkp_order_id, odoo_so_name, raw_json, status, error_log FROM {TBL_BILLING} "
                f"WHERE marketplace = %s AND status IN ({','.join(['%s'] * len(AVISOS_MINER))})",
                (MARKETPLACE,) + AVISOS_MINER)
    for r in cur.fetchall():
        if r['mkp_order_id'] in vistas:
            continue
        stats['estados'][r['status']] = stats['estados'].get(r['status'], 0) + 1
        stats['detalle'].setdefault(r['status'], []).append(f"{r['mkp_order_id']} | {r['error_log']}")
        stats['filas'].append(fila_csv(r, json.loads(r['raw_json']), r['status'], r['error_log']))
    cur.close()


# =============================================================================
# REPORTE
# =============================================================================
COLUMNAS_CSV = ['marketplace', 'order_id', 'so', 'decision', 'fecha_venta', 'fecha_factura',
                'factura', 'total', 'pagado_cliente', 'nota']


def escribir_csv(filas):
    if not REPORTE_CSV:
        return
    import csv
    with open(REPORTE_CSV, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNAS_CSV, extrasaction='ignore')
        w.writeheader()
        w.writerows(filas)
    log.info(f"Reporte de la corrida: {REPORTE_CSV} ({len(filas)} fila(s)).")


def reportar(stats):
    escribir_csv(stats['filas'])
    if SOLO_LISTA:
        log.info(f"CORRIDA DE REVISION: {len(stats['lista'])} SO se facturarian. Estados: {stats['estados']}")
        notify_slack(f"Facturacion {FUENTE['etiqueta']} (REVISION, sin facturar): "
                     f"{len(stats['lista'])} SO se facturarian. Otros estados: {stats['estados']}. "
                     f"{'DETENIDA por ' + stats['detenida'] + '. ' if stats['detenida'] else ''}"
                     f"Lista en el CSV de la ejecucion {KESTRA_EXECUTION_ID}.")
        return
    log.info('')
    log.info('=' * 108)
    log.info(f"FACTURACION {FUENTE['etiqueta'].upper()} -- RESUMEN ({ENTORNO})")
    log.info('=' * 108)
    f = stats['facturadas']
    if f:
        log.info(f"{'ORDEN':<21}{'SO':<12}{'SO':<7}{'OUT':<4}{'FACTURA':<17}{'FECHA':<11}"
                 f"{'TOTAL':>10}{'CLIENTE':>10}{'ENVIO':>7}{'DIF':>6}  205.06.003")
        for r in f:
            log.info(f"{r['order_id']:<21}{r['so']:<12}{r['so_estado']:<7}"
                     f"{'si' if r['con_out'] else 'no':<4}{r['factura']:<17}{str(r['fecha']):<11}"
                     f"{r['total_odoo']:>10,.2f}{r['referencia']:>10,.2f}{r['envio']:>7,.2f}"
                     f"{r['dif']:>+6.2f}  {r['conciliacion_205']}")
    log.info(f"Estados: {stats['estados']} | esperando salida/gracia: {stats['en_gracia']} | "
             f"esperando lectura fresca: {stats['esperando_lectura']}")
    log.info(f"Estado sin salida confirmado por: {stats['consulta_vivo']}")
    log.info(f"Conciliacion 205.06.003: {stats['conciliacion_205']}")
    if stats['ajuste_centavos']:
        log.info(f"Ajuste de centavos: {stats['ajuste_centavos']}")
    if stats['cupon_en_so']:
        log.info(f"SO con el cupon sumado, facturadas por lo que pago el cliente: {len(stats['cupon_en_so'])}")
    for estado in ('TIMBRADO_PENDIENTE', 'ERROR', 'BORRADOR_EN_ODOO', 'NO_SO_IN_ODOO', 'TOTAL_DIFF',
                   'EQUIPO_DISTINTO', 'SO_DRAFT', 'SO_MULTIPLE', 'FUERA_DE_FUENTE', 'FACTURA_SIN_TIMBRE',
                   'REEMBOLSADA_SIN_FACTURA', 'MUESTRA', 'ALREADY_ODOO_INVOICED'):
        for linea in stats['detalle'].get(estado, [])[:10]:
            log.info(f"  {estado}: {linea}")
    alertas = []
    if stats['detenida']:
        alertas.append(f"CORRIDA DETENIDA por {stats['detenida']}")
    if canceladas_sin_factura(stats):
        alertas.append(f"REEMITIR HOY {len(canceladas_sin_factura(stats))} muestra(s): se cancelo la de $0 y "
                       f"falta la nueva ({', '.join(canceladas_sin_factura(stats)[:10])})")
    if stats['agotadas']:
        alertas.append(f"{stats['agotadas']} orden(es) detenidas tras {MAX_INTENTOS} intentos")
    if stats['reabiertas']:
        alertas.append(f"{stats['reabiertas']} orden(es) reabiertas: su factura se cancelo en Odoo")
    if stats['lista']:
        alertas.append(f"{len(stats['lista'])} venta(s) historicas en LISTA_PREVIA: esperan el OK de Finanzas")
    if stats['so_sin_venta']:
        alertas.append(f"{stats['so_sin_venta']} SO por facturar que no estan en la fuente (SO_SIN_VENTA)")
    if stats['conciliacion_205'].get('SIN_LINEAS'):
        alertas.append(f"{stats['conciliacion_205']['SIN_LINEAS']} factura(s) sin costo (kit con la lista de "
                       f"materiales en 0)")
    if stats['lectura_vieja']:
        alertas.append(f"sin lectura en {MAX_HORAS_FUENTE} h: {', '.join(sorted(stats['lectura_vieja']))}")
    if stats['total_distinto']:
        alertas.append(f"{len(stats['total_distinto'])} factura(s) previas con total distinto a lo pagado")
    if stats['cxc_incorrecta']:
        alertas.append(f"{len(stats['cxc_incorrecta'])} factura(s) previas en otra CxC")
    if stats['duplicadas']:
        alertas.append(f"{len(stats['duplicadas'])} SO con mas de una factura viva")
    for estado in ('TIMBRADO_PENDIENTE', 'FACTURA_SIN_TIMBRE', 'BORRADOR_EN_ODOO', 'NO_SO_IN_ODOO',
                   'SO_MULTIPLE', 'FUERA_DE_FUENTE', 'EQUIPO_DISTINTO', 'TOTAL_DIFF', 'SO_DRAFT', 'ERROR'):
        # Las muestras que el 1a1 publico en $0 son un pendiente conocido de
        # Finanzas: van en el CSV, no en el aviso de cada dia.
        if estado == 'FACTURA_SIN_TIMBRE' and MARKETPLACE == 'MUESTRAS':
            continue
        if stats['estados'].get(estado):
            alertas.append(f"{stats['estados'][estado]} en {estado}")
    if stats['fuera_72h']:
        alertas.append(f"{len(stats['fuera_72h'])} venta(s) del mes anterior fuera de las 72 h")
    if stats['mes_anterior_fuera_cierre']:
        alertas.append(f"{len(stats['mes_anterior_fuera_cierre'])} venta(s) del mes anterior "
                       f"facturadas fuera del cierre")
    if alertas:
        notify_slack(f"Facturacion {FUENTE['etiqueta']}: {len(f)} factura(s). "
                     f"Revisar: {'; '.join(alertas)}.")


def main():
    validar_entorno()
    banner(f"FACTURACION {FUENTE['etiqueta'].upper()} -- 01_mkp_billing")
    if REEMITIR_MUESTRAS and MARKETPLACE != 'MUESTRAS':
        log.info("MKP_REEMITIR_MUESTRAS=1: esta corrida es solo de MUESTRAS; esta fuente se salta.")
        return
    db_conn = get_db_connection()
    try:
        if REEMITIR_MUESTRAS:
            cur = db_conn.cursor()
            sql, params = (f"UPDATE {TBL_BILLING} SET status = 'PENDING', retry_count_loader = 0, "
                           f"raw_json = JSON_SET(raw_json, '$.aprobada', 'FINANZAS') "
                           f"WHERE marketplace = %s AND status = 'FACTURA_SIN_TIMBRE'"), [MARKETPLACE]
            if ORDER_IDS:
                sql += f" AND mkp_order_id IN ({','.join(['%s'] * len(ORDER_IDS))})"
                params += ORDER_IDS
            cur.execute(sql, tuple(params))
            db_conn.commit()
            log.info(f"[MUESTRAS] {cur.rowcount} factura(s) en $0 sin CFDI por cancelar y emitir de nuevo.")
            cur.close()
        if APROBAR_LISTA:
            cur = db_conn.cursor()
            sql, params = (f"UPDATE {TBL_BILLING} SET status = 'PENDING', "
                           f"raw_json = JSON_SET(raw_json, '$.aprobada', 'FINANZAS') "
                           f"WHERE marketplace = %s AND status = 'LISTA_PREVIA'"), [MARKETPLACE]
            if ORDER_IDS:
                sql += f" AND mkp_order_id IN ({','.join(['%s'] * len(ORDER_IDS))})"
                params += ORDER_IDS
            cur.execute(sql, tuple(params))
            db_conn.commit()
            log.info(f"[APROBACION] {cur.rowcount} orden(es) de la lista de revision regresan a PENDING.")
            cur.close()
        if REINTENTAR_ERRORES:
            cur = db_conn.cursor()
            cur.execute(f"UPDATE {TBL_BILLING} SET retry_count_loader = 0 WHERE marketplace = %s "
                        f"AND status IN ('ERROR', 'TIMBRADO_PENDIENTE')", (MARKETPLACE,))
            db_conn.commit()
            log.info(f"[REINTENTO] {cur.rowcount} orden(es) con los intentos agotados vuelven a la cola.")
            cur.close()
        stats = nuevas_stats()
        odoo = OdooModelProxy(timeout=300) if RUN_LOADER else None
        if RUN_LOADER and not SOLO_LISTA:
            stats['reabiertas'] = reabrir_canceladas(odoo, db_conn)
        if RUN_MINER:
            avisos = run_miner(db_conn)
            stats['filas'] += avisos
            stats['so_sin_venta'] = len(avisos)
        if RUN_LOADER:
            run_loader(db_conn, odoo, stats)
            agregar_avisos_miner(db_conn, stats)
            reportar(stats)
    finally:
        db_conn.close()


if __name__ == '__main__':
    main()
