"""
invoice_creation_1a1_local_V18.py  (RECONSTRUCCION - hotfix cierre de noviembre 2026)
-------------------------------------------------------------------------------------
Factura 1 a 1, a publico en general, las SO de Walmart que lista Finanzas en
facturacion_global.csv (columna so_name). Una factura por SO, timbrada desde Odoo.

Este script reconstruye el que se perdio (nunca se hizo push de su ultima version) a
partir de ANALISIS_FACTURACION_WALMART.md sec. 5 y de facturacion_automatica_1a1.py.
NO es el flujo nuevo de diciembre (00..05): no usa Fenix, SAT, gracia ni candado B2.
Las autofacturadas por Walmart (invoice_creation_qtyV18.py) NO se hacen aqui.

LOGICA ORIGINAL QUE SE MANTIENE
  * Cabecera: partner 13436 (publico en general), team Team_Walmart, CxC 105.01.007
    forzada en la linea asset_receivable, impuesto 38, uso S01, forma de pago 3, PUE,
    plazo de pago 1.
  * Restriccion de OUT: una SO con una linea no-envio con qty_delivered < qty_ordered
    NO se factura (IGNORED_NO_STOCK). La linea C-ENVIO se marca entregada.
  * Cantidad facturada = qty_ordered; se salta la linea ya facturada por completo.
  * Fecha: en el cierre de mes (hoy <= dia WM_DIAS_CIERRE, 3 por las 72 h del SAT) la
    factura sale con fecha del ultimo dia del mes anterior. Hoy 2-dic -> 2026-11-30.

BLINDAJES (CLAUDE.md sec. 6)
  1. Un solo proceso a la vez (archivo candado), en lugar del concurrency de Kestra.
  2. Revalidacion fail-closed justo antes del create (invoice_origin, ref AUTOINV:<SO> e
     invoice_ids de la SO). Si la consulta falla, no se crea.
  3. Idempotencia: account.move.ref = 'AUTOINV:<SO>'.
  4. Solo se reintentan lecturas; una escritura con red caida lanza OdooWriteUncertain y
     se reconcilia leyendo por ref.
  5. Duplicados como {origen: [facturas]}: mas de una factura viva -> DUPLICADO_FISCAL.

DIFERENCIAS CONTRA EL ORIGINAL (todas hacia mas seguridad)
  * Solo reanuda/timbra una factura existente si es PROPIA (ref == AUTOINV:<SO>). Una
    factura posteada sin UUID de otro proceso puede ser una de Walmart esperando su XML:
    timbrarla seria un doble CFDI.
  * El chatter se escribe DESPUES de publicar (un 502 en el chatter dejo un borrador
    huerfano en SO10292125).
  * No se escribe en finance.billing_audit_log: la bitacora es un CSV por corrida.
  * Con fecha del mes anterior se fija l10n_mx_edi_post_time a las 23:59:59 de ese dia
    (patron de Amazon/Walmart 04) para que las 72 h del SAT cuenten desde el cierre.

VARIABLES DE ENTORNO
  WM_ENTORNO            staging (por defecto) | prod. staging: Odoo de pruebas, timbrado
                        APAGADO y tope de 20 facturas. prod: timbra; exige
                        WM_CONFIRMAR_PROD=TIMBRAR.
  WM_DRY_RUN=1          solo lee y reporta que haria; no escribe nada en Odoo.
  WM_CSV                ruta del CSV (o primer argumento). Por defecto facturacion_global.csv
                        junto al script.
  WM_MAX_FACTURAS       tope de facturas nuevas por corrida.
  WM_FECHA_FACTURA      AAAA-MM-DD fecha de las facturas. Por defecto 2026-11-30 (este hotfix).
                        La fecha se fija al ARRANCAR: una corrida que cruza la medianoche
                        sigue con la misma. Pasada la ventana del SAT (72 h) el script aborta.
  WM_DIAS_CIERRE        dias del mes que cuentan como cierre (3).
  WM_TAX_ID             impuesto (38, el del proceso original).
  WM_OUT_DIR            carpeta de la bitacora CSV (por defecto, la del script).
  Odoo pruebas: ODOO_TEST_URL, ODOO_TEST_DB, ODOO_TEST_USER, ODOO_TEST_PASSWORD
  Odoo prod:    ODOO_URL, ODOO_DB, ODOO_USER, ODOO_PASSWORD
  (tambien se aceptan los nombres odoo_*V18 del .env)
"""

import os
import sys
import csv
import json
import logging
import urllib.request
import xmlrpc.client
import time as tm
from collections import Counter
from datetime import datetime, timedelta, timezone

try:
    from dotenv import load_dotenv
    load_dotenv(r"C:\Users\sergi\OneDrive - UNIVERSIDAD NACIONAL AUTÓNOMA DE MÉXICO\Documents\TRABAJO\WonderBrands\Repos\wb-data-hub\.env")
except ImportError:
    pass

log = logging.getLogger('wm_1a1')

# =============================================================================
# CONFIGURACION
# =============================================================================

_DIR = os.path.dirname(os.path.abspath(__file__))

ENTORNO = os.getenv('WM_ENTORNO', 'staging').lower().strip()
DO_STAMPING = (ENTORNO == 'prod')
DRY_RUN = os.getenv('WM_DRY_RUN', '').strip().lower() in ('1', 'true', 'si')

PARTNER_ID_PUBLICO_GENERAL = 13436
TAX_ID = int(os.getenv('WM_TAX_ID', '38'))
PAYMENT_METHOD_ID = 3            # transferencia
PAYMENT_TERM_ID = 1              # pago de inmediato: PUE
CODIGO_CXC_WALMART = '105.01.007'
NOMBRE_TEAM_WALMART = 'Team_Walmart'
IDEMPOTENCY_PREFIX = 'AUTOINV:'
DIAS_CIERRE = int(os.getenv('WM_DIAS_CIERRE', '3'))
FECHA_HOTFIX = '2026-11-30'   # fecha de TODAS las facturas de este hotfix (cierre de noviembre)

# Caidas de Odoo (502, timeouts): con ERRORES_SEGUIDOS errores seguidos se comprueba si Odoo
# responde; si no, la corrida espera (PAUSA_SEG entre pruebas, hasta ESPERA_MAX_SEG) y sigue.
ERRORES_SEGUIDOS = 5
PAUSA_SEG = 60
ESPERA_MAX_SEG = 1800
HORAS_SAT = 72

_tope = os.getenv('WM_MAX_FACTURAS', '').strip()
MAX_FACTURAS = int(_tope) if _tope else (None if ENTORNO == 'prod' else 20)

if ENTORNO == 'staging':
    ODOO_URL = os.getenv('ODOO_TEST_URL') or os.getenv('odoo_url_testV18')
    ODOO_DB = os.getenv('ODOO_TEST_DB') or os.getenv('odoo_db_testV18')
    ODOO_USER = os.getenv('ODOO_TEST_USER') or os.getenv('odoo_user_dataV18')
    ODOO_PWD = os.getenv('ODOO_TEST_PASSWORD') or os.getenv('odoo_password_dataV18')
else:
    ODOO_URL = os.getenv('ODOO_URL') or os.getenv('odoo_urlV18')
    ODOO_DB = os.getenv('ODOO_DB') or os.getenv('odoo_dbV18')
    # Primero las credenciales de Kestra (odoo_*_dataV18): un ODOO_USER/ODOO_PASSWORD
    # viejo en el .env no debe ganarles.
    ODOO_USER = os.getenv('odoo_user_dataV18') or os.getenv('ODOO_USER')
    ODOO_PWD = os.getenv('odoo_password_dataV18') or os.getenv('ODOO_PASSWORD')

SLACK_WEBHOOK = os.getenv('SLACK_WEBHOOK')
LOCK_PATH = os.path.join(_DIR, '.wm_1a1.lock')


class OdooWriteUncertain(Exception):
    """Una ESCRITURA fallo por red: no se sabe si Odoo hizo commit. Nunca se reintenta;
    se reconcilia leyendo."""


# =============================================================================
# UTILIDADES
# =============================================================================

def configurar_log():
    logging.basicConfig(level=os.getenv('LOG_LEVEL', 'INFO'),
                        format='%(asctime)s | %(levelname)s | %(message)s',
                        handlers=[logging.StreamHandler(sys.stdout)])


def notify_slack(texto):
    prefijo = '' if ENTORNO == 'prod' else '[PRUEBAS] '
    if not SLACK_WEBHOOK:
        log.warning(f"[SLACK no configurado] {prefijo}{texto}")
        return
    try:
        req = urllib.request.Request(SLACK_WEBHOOK, data=json.dumps({'text': prefijo + texto}).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        log.warning(f"No se pudo enviar la alerta a Slack: {e}")


def ahora_cdmx():
    """UTC-6 fijo (sin horario de verano desde 2022). Se calcula desde UTC porque el
    servidor puede estar en otra zona."""
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=6)


def validar_entorno():
    """Candado cruzado: staging exige URL de pruebas y prod lo contrario."""
    if ENTORNO not in ('staging', 'prod'):
        raise Exception(f"WM_ENTORNO='{ENTORNO}' no es valido (staging | prod).")
    if not all([ODOO_URL, ODOO_DB, ODOO_USER, ODOO_PWD]):
        raise Exception(f"Faltan credenciales de Odoo para WM_ENTORNO='{ENTORNO}' "
                        f"(URL={bool(ODOO_URL)} DB={bool(ODOO_DB)} USER={bool(ODOO_USER)} "
                        f"PASSWORD={bool(ODOO_PWD)}). Ver la lista de variables al inicio del script.")
    url = ODOO_URL.lower()
    parece_pruebas = ('test' in url) or ('.dev.odoo.com' in url)
    if ENTORNO == 'staging' and not parece_pruebas:
        raise Exception(f"ABORTADO: WM_ENTORNO='staging' pero la URL '{ODOO_URL}' no parece de pruebas.")
    if ENTORNO == 'prod' and parece_pruebas:
        raise Exception(f"ABORTADO: WM_ENTORNO='prod' pero la URL '{ODOO_URL}' parece de pruebas.")
    if ENTORNO == 'prod' and not DRY_RUN and os.getenv('WM_CONFIRMAR_PROD', '') != 'TIMBRAR':
        raise Exception("ABORTADO: en prod se timbra (no se puede deshacer). Para continuar define "
                        "WM_CONFIRMAR_PROD=TIMBRAR, o usa WM_DRY_RUN=1 para solo leer.")


def fecha_de_factura(hoy):
    """Fecha de las facturas: None = la de hoy. En el cierre de mes, el ultimo dia del
    mes anterior (el SAT no timbra con mas de 72 h). WM_FECHA_FACTURA la fuerza."""
    # Este hotfix es solo de noviembre: la fecha por defecto es FECHA_HOTFIX, asi una
    # corrida tardia (dia 4 en adelante) ABORTA por el limite de 72 h en vez de facturar
    # en diciembre sin avisar. WM_FECHA_FACTURA="" (vacia) vuelve a la regla de cierre.
    forzada = os.getenv('WM_FECHA_FACTURA', FECHA_HOTFIX).strip()
    if forzada:
        f = datetime.strptime(forzada, '%Y-%m-%d')
        if f.date() > hoy.date():
            raise Exception(f"WM_FECHA_FACTURA={forzada} es futura.")
        return None if f.date() == hoy.date() else forzada
    if hoy.day <= DIAS_CIERRE:
        return (hoy.replace(day=1) - timedelta(days=1)).strftime('%Y-%m-%d')
    return None


def limite_72h(fecha):
    """Hasta cuando se puede timbrar una factura con esa fecha (23:59:59 + 72 h)."""
    return datetime.strptime(fecha, '%Y-%m-%d').replace(hour=23, minute=59, second=59) \
        + timedelta(hours=HORAS_SAT)


def leer_csv(ruta):
    """Lista de so_name del CSV de Finanzas, sin repetidos y en su orden."""
    with open(ruta, newline='', encoding='utf-8-sig') as f:
        lector = csv.DictReader(f)
        columnas = [c.strip() for c in (lector.fieldnames or [])]
        if 'so_name' not in columnas:
            raise Exception(f"El CSV no tiene la columna so_name (trae: {columnas}).")
        vistas, ordenes, repetidas = set(), [], 0
        for fila in lector:
            so = (fila.get('so_name') or '').strip()
            if not so:
                continue
            if so in vistas:
                repetidas += 1
                continue
            vistas.add(so)
            ordenes.append(so)
    if repetidas:
        log.warning(f"El CSV trae {repetidas} so_name repetidos: se factura una vez cada uno.")
    return ordenes


# =============================================================================
# ODOO (XML-RPC con retry solo de lecturas)
# =============================================================================

class TimeoutTransport(xmlrpc.client.SafeTransport):
    def __init__(self, timeout=300, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn


class OdooModelProxy:
    # Lecturas: idempotentes, se pueden reintentar. Todo lo demas ESCRIBE y no se
    # reintenta (un 502 no dice si Odoo hizo commit: asi se duplicaron 549 CFDI).
    LECTURAS = frozenset({'search', 'search_read', 'read', 'search_count', 'read_group',
                          'fields_get', 'default_get', 'name_search', 'name_get'})

    def __init__(self, timeout=300):
        self.timeout = timeout
        self._conectar()

    def _conectar(self):
        self.common = xmlrpc.client.ServerProxy(f'{ODOO_URL}/xmlrpc/2/common',
                                                transport=TimeoutTransport(timeout=self.timeout))
        self.uid = self.common.authenticate(ODOO_DB, ODOO_USER, ODOO_PWD, {})
        if not self.uid:
            raise Exception('Odoo rechazo las credenciales.')
        self.models = xmlrpc.client.ServerProxy(f'{ODOO_URL}/xmlrpc/2/object',
                                                transport=TimeoutTransport(timeout=self.timeout))

    def execute_kw(self, model, method, args, kwargs=None, max_retries=3):
        es_escritura = method not in self.LECTURAS
        intentos = 1 if es_escritura else max_retries
        for intento in range(1, intentos + 1):
            try:
                return self.models.execute_kw(ODOO_DB, self.uid, ODOO_PWD, model, method, args, kwargs or {})
            except xmlrpc.client.Fault:
                raise   # error de negocio: hubo rollback
            except Exception as e:
                if es_escritura:
                    raise OdooWriteUncertain(f"{model}.{method}: {e}") from e
                if intento == intentos:
                    raise
                log.warning(f"Red/timeout en [{model}.{method}] intento {intento}/{intentos}: {e}")
                tm.sleep(2 * intento)
                try:
                    self._conectar()
                except Exception as auth_e:
                    log.warning(f"No se pudo reautenticar: {auth_e}")


def ejecutar_sin_retorno(odoo, model, method, args, kwargs=None):
    """Metodos de Odoo que hacen el trabajo y fallan al responder ('cannot marshal None')."""
    try:
        odoo.execute_kw(model, method, args, kwargs)
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in str(e):
            raise


def cargar_catalogos(odoo):
    cuentas = odoo.execute_kw('account.account', 'search', [[('code', '=', CODIGO_CXC_WALMART)]], {'limit': 1})
    if not cuentas:
        raise Exception(f"No existe la cuenta {CODIGO_CXC_WALMART} en Odoo.")
    teams = odoo.execute_kw('crm.team', 'search', [[('name', '=', NOMBRE_TEAM_WALMART)]], {'limit': 1})
    if not teams:
        raise Exception(f"No existe el equipo {NOMBRE_TEAM_WALMART} en Odoo.")
    imp = odoo.execute_kw('account.tax', 'read', [[TAX_ID]], {'fields': ['name', 'amount', 'active']})
    if not imp or not imp[0]['active']:
        raise Exception(f"El impuesto {TAX_ID} no existe o esta inactivo en este Odoo.")
    log.info(f"Impuesto {TAX_ID}: {imp[0]['name']} ({imp[0]['amount']}%) | CxC {CODIGO_CXC_WALMART} "
             f"id {cuentas[0]} | {NOMBRE_TEAM_WALMART} id {teams[0]}")
    return {'cuenta_cxc': cuentas[0], 'team_walmart': teams[0]}


# =============================================================================
# CONSULTAS DE LA SO Y SUS FACTURAS
# =============================================================================

CAMPOS_FACTURA = ['id', 'name', 'state', 'ref', 'amount_total', 'invoice_origin',
                  'payment_state', 'l10n_mx_edi_cfdi_uuid']


def buscar_so(odoo, so_name):
    """La SO por nombre exacto. Devuelve (so, None) o (None, motivo)."""
    r = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so_name)]],
                        {'fields': ['id', 'name', 'state', 'team_id', 'invoice_status', 'invoice_ids',
                                    'invoice_count', 'order_line', 'locked'], 'limit': 2})
    if not r:
        return None, 'NO_SO'
    if len(r) > 1:
        return None, 'SO_DUPLICADA'
    return r[0], None


def facturas_vivas(odoo, so):
    """Facturas vivas de la SO: por invoice_origin, por la ref AUTOINV:<SO> (y sus
    variantes :<uuid>) y por sale.order.invoice_ids, que es el unico camino que ve una
    factura global. Se descartan las revertidas por completo con NC. Lanza si la
    consulta falla (el llamador decide fail-closed)."""
    ref = f"{IDEMPOTENCY_PREFIX}{so['name']}"
    dominio = ['&', ('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'),
               '|', ('invoice_origin', '=', so['name']),
               '|', ('ref', '=', ref), ('ref', '=like', f"{ref}:%")]
    filas = odoo.execute_kw('account.move', 'search_read', [dominio],
                            {'fields': CAMPOS_FACTURA, 'order': 'id asc'})
    vistas = {f['id'] for f in filas}
    ligadas = [i for i in so.get('invoice_ids') or [] if i not in vistas]
    if ligadas:
        filas += odoo.execute_kw('account.move', 'search_read',
                                 [[('id', 'in', ligadas), ('move_type', '=', 'out_invoice'),
                                   ('state', '!=', 'cancel')]],
                                 {'fields': CAMPOS_FACTURA, 'order': 'id asc'})
    return [f for f in filas if f.get('payment_state') != 'reversed']


def tiene_uuid(f):
    u = f.get('l10n_mx_edi_cfdi_uuid')
    return bool(u and u != 'False')


def resumen(f):
    return f"{f.get('name')} [{f.get('state')}]{' ' + f['l10n_mx_edi_cfdi_uuid'] if tiene_uuid(f) else ''}"


# =============================================================================
# LINEAS DE LA FACTURA (logica del original, con restriccion de OUT)
# =============================================================================

def armar_lineas(odoo, so):
    """Devuelve (comandos, envios, None) o (None, None, detalle) si la SO no se puede
    facturar. 'envios' = {id de linea C-ENVIO: cantidad} por marcar como entregada.
    Restriccion de OUT: una linea que no es envio con qty_delivered < qty_ordered
    bloquea toda la SO (IGNORED_NO_STOCK)."""
    lineas = odoo.execute_kw('sale.order.line', 'search_read', [[('id', 'in', so['order_line'])]],
                             {'fields': ['id', 'name', 'sequence', 'display_type', 'product_id',
                                         'product_uom', 'product_uom_qty', 'qty_invoiced',
                                         'qty_delivered', 'price_unit', 'discount', 'tax_id']})
    comandos, envios = [], {}
    for l in lineas:
        if l.get('display_type') in ('line_section', 'line_note'):
            continue
        pedida, facturada, entregada = l['product_uom_qty'], l['qty_invoiced'], l['qty_delivered']
        nombre = l['product_id'][1].upper() if l.get('product_id') else ''
        es_envio = 'C-ENVIO' in nombre
        if es_envio and entregada < pedida:
            envios[l['id']] = pedida
        elif not es_envio and entregada < pedida:
            return None, None, f"Falta entrega: {l['name'][:60]} pedido {pedida}, entregado {entregada}"
        if facturada >= pedida:
            continue
        comandos.append((0, 0, {
            'display_type': l.get('display_type') or 'product',
            'sequence': int(l['sequence']) if l.get('sequence') else 10,
            'name': l['name'],
            'product_uom_id': l['product_uom'][0] if l.get('product_uom') else False,
            'product_id': l['product_id'][0] if l.get('product_id') else False,
            'quantity': pedida,
            'discount': l['discount'],
            'price_unit': l['price_unit'],
            'tax_ids': [(6, 0, [TAX_ID])] if l.get('tax_id') else False,
            'sale_line_ids': [(4, l['id'])],
        }))
    return comandos, envios, None


def total_estimado(comandos):
    total = 0.0
    for _, _, v in comandos:
        base = round(v['quantity'] * v['price_unit'] * (1 - (v['discount'] or 0) / 100.0), 2)
        total += base + (round(base * 0.16, 2) if v['tax_ids'] else 0)
    return round(total, 2)


# =============================================================================
# FACTURACION DE UNA SO
# =============================================================================

def fila_resultado(so_name, estado, detalle='', inv=None, creada=False, timbre=''):
    f = {'so_name': so_name, 'resultado': estado, 'detalle': detalle, 'factura': '', 'uuid': '',
         'total': '', 'fecha': '', 'timbre': timbre, 'creada': creada}
    if inv:
        f.update(factura=inv.get('name') or '', uuid=inv.get('l10n_mx_edi_cfdi_uuid') or '',
                 total=inv.get('amount_total', ''), fecha=inv.get('invoice_date') or '')
    return f


def fijar_cxc(odoo, inv_id, cuenta_cxc):
    """Lleva la CxC a la 105.01.007 (si no, queda en la del partner). Idempotente."""
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', inv_id)]],
                             {'fields': ['id', 'account_type', 'account_id']})
    cambios = [(1, l['id'], {'account_id': cuenta_cxc}) for l in lineas
               if l['account_type'] == 'asset_receivable' and l['account_id'][0] != cuenta_cxc]
    if cambios:
        odoo.execute_kw('account.move', 'write', [[inv_id], {'line_ids': cambios}],
                        {'context': {'tracking_disable': True}})


def timbrar(odoo, inv_id, etiqueta):
    """Timbra una factura publicada. Devuelve (uuid, error). Lo que manda es el UUID que
    queda en la factura, no si la llamada fallo."""
    error = None
    try:
        ctx = {'active_model': 'account.move', 'active_ids': [inv_id]}
        wiz = odoo.execute_kw('account.move.send.wizard', 'create', [{'is_download_only': False}],
                              {'context': ctx})
        ejecutar_sin_retorno(odoo, 'account.move.send.wizard', 'action_send_and_print', [[wiz]],
                             {'context': ctx})
    except Exception as e:
        error = str(e)
    uuid = odoo.execute_kw('account.move', 'read', [[inv_id]],
                           {'fields': ['l10n_mx_edi_cfdi_uuid']})[0]['l10n_mx_edi_cfdi_uuid']
    if not uuid:
        error = error or 'el timbrado termino sin UUID'
        log.warning(f"{etiqueta}: fallo el timbrado: {error}")
    return (uuid or None), (None if uuid else error)


def procesar(odoo, cat, so_name, fecha):
    """Factura una SO. Devuelve la fila de la bitacora."""
    # --- La SO ---
    so, motivo = buscar_so(odoo, so_name)
    if motivo:
        return fila_resultado(so_name, motivo, 'La SO no existe' if motivo == 'NO_SO'
                              else 'Hay mas de una SO con ese nombre')
    if so['state'] != 'sale':
        return fila_resultado(so_name, 'SO_NO_ELEGIBLE', f"state={so['state']} (se requiere 'sale')")
    if not so['team_id'] or so['team_id'][0] != cat['team_walmart']:
        return fila_resultado(so_name, 'SO_OTRO_EQUIPO', f"equipo {so['team_id']}")

    # --- Facturas que ya tiene ---
    ref = f"{IDEMPOTENCY_PREFIX}{so['name']}"
    try:
        vivas = facturas_vivas(odoo, so)
    except Exception as e:
        return fila_resultado(so_name, 'ERROR', f"No se pudieron leer las facturas de la SO: {e}")
    if len(vivas) > 1:
        return fila_resultado(so_name, 'DUPLICADO_FISCAL',
                              'Facturas vivas: ' + ' | '.join(resumen(f) for f in vivas), inv=vivas[0])
    inv_id, necesita_crear, necesita_publicar = None, True, True
    if vivas:
        f = vivas[0]
        if f['state'] == 'posted' and tiene_uuid(f):
            return fila_resultado(so_name, 'YA_FACTURADA', resumen(f), inv=f)
        if f.get('ref') != ref:
            # Posteada sin UUID puede ser una de Walmart esperando su XML; en borrador,
            # de otro proceso. En ambos casos timbrarla seria un doble CFDI.
            return fila_resultado(so_name, 'FACTURA_AJENA',
                                  f"Factura viva de otro proceso (ref '{f.get('ref')}'): {resumen(f)}", inv=f)
        inv_id, necesita_crear = f['id'], False
        necesita_publicar = (f['state'] == 'draft')

    # --- Lineas (solo si hay que crear) ---
    comandos, envios = None, {}
    if necesita_crear:
        if so['invoice_status'] != 'to invoice' or so['invoice_count'] != 0:
            return fila_resultado(so_name, 'SO_NO_ELEGIBLE',
                                  f"invoice_status={so['invoice_status']}, invoice_count={so['invoice_count']}")
        comandos, envios, detalle = armar_lineas(odoo, so)
        if detalle:
            return fila_resultado(so_name, 'IGNORED_NO_STOCK', detalle)
        if not comandos:
            return fila_resultado(so_name, 'SIN_LINEAS_PENDIENTES', 'Todas las lineas ya estan facturadas')

    if DRY_RUN:
        if necesita_crear:
            return fila_resultado(so_name, 'DRY_RUN_FACTURARIA',
                                  f"{len(comandos)} lineas, total estimado {total_estimado(comandos):,.2f}")
        return fila_resultado(so_name, 'DRY_RUN_REANUDARIA', resumen(vivas[0]), inv=vivas[0])

    # --- Crear ---
    if necesita_crear:
        for linea_id, cantidad in envios.items():   # C-ENVIO se marca entregado (logica original)
            try:
                odoo.execute_kw('sale.order.line', 'write', [[linea_id], {'qty_delivered': cantidad}])
            except Exception as e:
                log.error(f"{so_name}: no se pudo marcar entregado el C-ENVIO {linea_id}: {e}")
        vals = {
            'ref': ref, 'move_type': 'out_invoice', 'partner_id': PARTNER_ID_PUBLICO_GENERAL,
            'invoice_origin': so['name'], 'invoice_line_ids': comandos,
            'l10n_mx_edi_usage': 'S01', 'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_ID,
            'l10n_mx_edi_payment_policy': 'PUE', 'team_id': cat['team_walmart'],
            'invoice_payment_term_id': PAYMENT_TERM_ID,
        }
        if fecha:
            vals.update({'invoice_date': fecha, 'invoice_date_due': fecha})

        # REVALIDACION FAIL-CLOSED justo antes del create.
        try:
            ahora_vivas = facturas_vivas(odoo, so)
        except Exception as e:
            return fila_resultado(so_name, 'ERROR', f"Revalidacion previa al create fallida, no se crea: {e}")
        if ahora_vivas:
            return fila_resultado(so_name, 'DUPLICADO_EVITADO',
                                  'Aparecio una factura despues de la primera lectura: '
                                  + ' | '.join(resumen(f) for f in ahora_vivas), inv=ahora_vivas[0])
        try:
            inv_id = odoo.execute_kw('account.move', 'create', [vals])
        except OdooWriteUncertain as e:
            # El create pudo aplicarse aunque se perdiera la respuesta: se busca por ref.
            try:
                encontradas = odoo.execute_kw(
                    'account.move', 'search_read',
                    [[('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'), ('ref', '=', ref)]],
                    {'fields': CAMPOS_FACTURA, 'order': 'id asc'})
            except Exception as e2:
                return fila_resultado(so_name, 'ERROR', f"Create incierto y no se pudo reconciliar: {e} / {e2}")
            if not encontradas:
                return fila_resultado(so_name, 'ERROR', f"Create incierto y sin factura en Odoo: {e}")
            inv_id = encontradas[0]['id']
            necesita_publicar = (encontradas[0]['state'] == 'draft')
            log.warning(f"{so_name}: factura recuperada tras create incierto (id {inv_id}).")
        except xmlrpc.client.Fault as e:
            return fila_resultado(so_name, 'ERROR', f"Odoo rechazo el create: {e.faultString[:500]}")

    # --- CxC, fecha y publicacion ---
    if necesita_publicar:
        try:
            fijar_cxc(odoo, inv_id, cat['cuenta_cxc'])
        except (OdooWriteUncertain, xmlrpc.client.Fault) as e:
            return fila_resultado(so_name, 'ERROR', f"No se pudo fijar la CxC (queda en borrador): {e}",
                                  creada=necesita_crear)
        if fecha:
            leida = odoo.execute_kw('account.move', 'read', [[inv_id]], {'fields': ['invoice_date']})[0]['invoice_date']
            if str(leida) != fecha:
                return fila_resultado(so_name, 'ERROR', f"FECHA_INCORRECTA: trae {leida}, debe ser {fecha}. "
                                      f"Queda en borrador sin publicar.", creada=necesita_crear)
        try:
            odoo.execute_kw('account.move', 'action_post', [[inv_id]])
        except OdooWriteUncertain as e:
            log.warning(f"{so_name}: post incierto, se verifica leyendo: {e}")
        except xmlrpc.client.Fault as e:
            return fila_resultado(so_name, 'ERROR', f"Fallo el post: {e.faultString[:500]}", creada=necesita_crear)

    inv = odoo.execute_kw('account.move', 'read', [[inv_id]],
                          {'fields': CAMPOS_FACTURA + ['invoice_date']})[0]
    if inv['state'] != 'posted':
        return fila_resultado(so_name, 'ERROR', f"La factura {inv_id} quedo en {inv['state']}", inv=inv,
                              creada=necesita_crear)

    # Odoo arma la hora del CFDI con la de publicacion: con fecha del mes anterior se
    # lleva a 23:59:59 de ese dia para que las 72 h del SAT cuenten desde el cierre.
    if fecha and str(inv['invoice_date']) == fecha:
        try:
            odoo.execute_kw('account.move', 'write', [[inv_id], {'l10n_mx_edi_post_time': f"{fecha} 23:59:59"}],
                            {'context': {'tracking_disable': True}})
        except Exception as e:
            log.warning(f"{so_name}: no se pudo fijar la hora del CFDI: {e}")

    # --- Timbrado ---
    timbre, error_timbre = 'APAGADO', None
    if tiene_uuid(inv):
        timbre = 'YA_TIMBRADA'
    elif DO_STAMPING:
        if fecha and str(inv['invoice_date']) != fecha:
            timbre, error_timbre = 'FALLIDO', f"FECHA_INCORRECTA: debe ser {fecha}; no se timbro"
        else:
            uuid, error_timbre = timbrar(odoo, inv_id, so_name)
            timbre = 'OK' if uuid else 'FALLIDO'

    inv = odoo.execute_kw('account.move', 'read', [[inv_id]],
                          {'fields': CAMPOS_FACTURA + ['invoice_date']})[0]
    try:   # chatter DESPUES de publicar y sin que pueda romper el resultado
        odoo.execute_kw('account.move', 'message_post', [[inv_id]],
                        {'body': f"Factura 1 a 1 a publico en general para {so_name}. Creada via API "
                                 f"(facturacion Walmart, cierre de mes).", 'message_type': 'comment'})
    except Exception as e:
        log.warning(f"{so_name}: no se pudo escribir el chatter: {e}")

    estado = ('TIMBRADO_FALLIDO' if timbre == 'FALLIDO'
              else 'FACTURADA' if timbre in ('OK', 'YA_TIMBRADA') else 'POSTEADA_SIN_TIMBRAR')
    return fila_resultado(so_name, estado, (error_timbre or '')[:400], inv=inv, timbre=timbre,
                          creada=necesita_crear)


# =============================================================================
# CORRIDA
# =============================================================================

CAMPOS_BITACORA = ['so_name', 'resultado', 'detalle', 'factura', 'uuid', 'total', 'fecha', 'timbre', 'intento']
RESULTADOS_A_REVISAR = ('ERROR', 'TIMBRADO_FALLIDO', 'DUPLICADO_FISCAL', 'DUPLICADO_EVITADO', 'FACTURA_AJENA')
A_REINTENTAR = ('ERROR', 'TIMBRADO_FALLIDO')   # se vuelven a intentar una vez al final


def procesar_seguro(odoo, cat, so_name, fecha):
    """procesar() sin que una excepcion inesperada corte la corrida."""
    try:
        return procesar(odoo, cat, so_name, fecha)
    except Exception as e:
        log.exception(f"{so_name}: error inesperado")
        return fila_resultado(so_name, 'ERROR', f"Inesperado: {str(e)[:400]}")


def odoo_responde(odoo):
    """True si Odoo autentica y contesta una lectura barata."""
    try:
        odoo._conectar()
        odoo.execute_kw('res.users', 'search_count', [[('id', '=', odoo.uid)]], max_retries=1)
        return True
    except Exception as e:
        log.warning(f"Odoo no responde: {str(e)[:150]}")
        return False


def esperar_odoo(odoo, limite):
    """Si Odoo no responde, espera a que vuelva. False si se acaba la espera o la ventana del SAT."""
    if odoo_responde(odoo):
        return True
    notify_slack('Walmart 1a1 (hotfix nov): Odoo no responde; la corrida espera y reanuda sola.')
    espera = 0
    while espera < ESPERA_MAX_SEG:
        if limite and ahora_cdmx() >= limite:
            return False
        log.warning(f"Esperando a Odoo ({espera // 60} de {ESPERA_MAX_SEG // 60} min)...")
        tm.sleep(PAUSA_SEG)
        espera += PAUSA_SEG
        if odoo_responde(odoo):
            log.info('Odoo volvio: se reanuda.')
            return True
    return False


def main():
    ruta_csv = (sys.argv[1] if len(sys.argv) > 1 else os.getenv('WM_CSV')) \
        or os.path.join(_DIR, 'facturacion_global.csv')
    log.info('=' * 80)
    log.info(f"WALMART 1 A 1 (hotfix noviembre) | entorno {ENTORNO.upper()} | timbrado "
             f"{'SI' if DO_STAMPING else 'APAGADO'} | {'DRY RUN' if DRY_RUN else 'ESCRIBE EN ODOO'}")
    log.info('=' * 80)
    validar_entorno()
    ordenes = leer_csv(ruta_csv)
    log.info(f"CSV: {ruta_csv} | {len(ordenes)} SO | tope: {MAX_FACTURAS or 'sin tope'}")

    hoy = ahora_cdmx()
    fecha = fecha_de_factura(hoy)
    limite = None
    if fecha:
        limite = limite_72h(fecha)
        log.info(f"Fecha de las facturas: {fecha} (ahora {hoy:%Y-%m-%d %H:%M} CDMX; "
                 f"limite SAT {limite:%Y-%m-%d %H:%M})")
        if hoy >= limite:
            raise Exception(f"ABORTADO: ya paso el limite de 72 h del SAT para facturas con fecha {fecha}.")
    else:
        log.info('Fecha de las facturas: la de hoy.')

    # Un solo proceso a la vez (incidente del 26-jul-2026: dos corridas -> 549 CFDI dobles).
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, f"{os.getpid()} {hoy:%Y-%m-%d %H:%M:%S}".encode())
        os.close(fd)
    except FileExistsError:
        raise Exception(f"ABORTADO: existe {LOCK_PATH}. Hay otra corrida en curso o una anterior se "
                        f"corto. Si estas seguro de que no hay otra, borra ese archivo.")

    stats, creadas, salida, abortada = Counter(), 0, None, False
    fallidas = {}     # so_name -> resultado con ERROR / TIMBRADO_FALLIDO (para el reintento final)
    try:
        odoo = OdooModelProxy()
        cat = cargar_catalogos(odoo)
        salida = os.path.join(os.getenv('WM_OUT_DIR', _DIR), f"resultado_walmart_1a1_{hoy:%Y%m%d_%H%M%S}.csv")
        with open(salida, 'w', newline='', encoding='utf-8-sig') as f:
            bitacora = csv.DictWriter(f, fieldnames=CAMPOS_BITACORA, extrasaction='ignore')
            bitacora.writeheader()
            seguidos = 0      # ERROR consecutivos
            for i, so_name in enumerate(ordenes, 1):
                if MAX_FACTURAS and creadas >= MAX_FACTURAS:
                    log.info(f"Tope de {MAX_FACTURAS} facturas alcanzado.")
                    break
                if limite and ahora_cdmx() >= limite:
                    log.error('Se alcanzo el limite de 72 h del SAT: se detiene la corrida.')
                    break
                if seguidos >= ERRORES_SEGUIDOS:     # ¿Odoo caido? esperar en vez de marcar ERROR en cadena
                    if not esperar_odoo(odoo, limite):
                        log.error('Odoo no volvio a responder: se detiene la corrida. '
                                  'Relanza con el mismo CSV para retomar donde se quedo.')
                        abortada = True
                        break
                    seguidos = 0
                fila = procesar_seguro(odoo, cat, so_name, fecha)
                fila['intento'] = 1
                stats[fila['resultado']] += 1
                if fila['creada']:
                    creadas += 1
                if fila['resultado'] in A_REINTENTAR:
                    fallidas[so_name] = fila['resultado']
                seguidos = seguidos + 1 if fila['resultado'] == 'ERROR' else 0
                bitacora.writerow(fila)
                f.flush()
                log.info(f"[{i}/{len(ordenes)}] {so_name}: {fila['resultado']} {fila['factura']} "
                         f"{fila['detalle'][:120]}")
                tm.sleep(0.3)

            # Reintento final, una vez: procesar() es idempotente (retoma por ref AUTOINV:<SO>).
            if fallidas and not abortada and not (limite and ahora_cdmx() >= limite):
                log.info(f"Reintento final de {len(fallidas)} SO con ERROR / TIMBRADO_FALLIDO.")
                if not esperar_odoo(odoo, limite):
                    log.error('Odoo no respondio para el reintento final.')
                    abortada = True
                else:
                    for so_name, anterior in fallidas.items():
                        if MAX_FACTURAS and creadas >= MAX_FACTURAS:
                            break
                        if limite and ahora_cdmx() >= limite:
                            log.error('Se alcanzo el limite de 72 h del SAT durante el reintento.')
                            break
                        fila = procesar_seguro(odoo, cat, so_name, fecha)
                        fila['intento'] = 2
                        stats[anterior] -= 1                 # el resultado nuevo sustituye al anterior
                        stats[fila['resultado']] += 1
                        if fila['creada']:
                            creadas += 1
                        bitacora.writerow(fila)
                        f.flush()
                        log.info(f"[reintento] {so_name}: {anterior} -> {fila['resultado']} "
                                 f"{fila['factura']} {fila['detalle'][:120]}")
                        tm.sleep(0.3)
    finally:
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass

    log.info('-' * 80)
    for k, v in sorted(stats.items()):
        if v:
            log.info(f"  {k:<26} {v:>6}")
    log.info(f"Bitacora: {salida}")
    if abortada or any(stats[k] for k in RESULTADOS_A_REVISAR):
        notify_slack(f"Walmart 1a1 (hotfix nov): nuevas={creadas} | "
                     + ('CORRIDA INCOMPLETA (Odoo no respondio), relanzar con el mismo CSV | ' if abortada else '')
                     + ' | '.join(f"{k}={stats[k]}" for k in RESULTADOS_A_REVISAR if stats[k]))
    if abortada:
        raise Exception('Corrida incompleta: Odoo no respondio. Relanza con el mismo CSV para retomar.')


if __name__ == '__main__':
    configurar_log()
    try:
        main()
    except Exception as e:
        log.error(f"Fallo critico: {e}")
        sys.exit(1)
