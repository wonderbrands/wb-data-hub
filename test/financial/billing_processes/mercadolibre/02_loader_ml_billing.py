import http.client
import xmlrpc.client
import mysql.connector
import os
import logging
import time
import base64
import xml.etree.ElementTree as ET
from xml.parsers.expat import ExpatError
import concurrent.futures
import threading
import sys
from ml_stores import get_store_config

# Almacenamiento local por hilo para manejar sesiones TLS independientes si MAX_WORKERS > 1
thread_local_proxy = threading.local()

# Almacenamiento global para rastrear IDs con estados especiales ya reintentados en esta ejecución completa
retried_special_ids = set()
retried_lock = threading.Lock()

# ── Configuración de Logs ──────────────────────────────────────
# Sin tqdm: la barra de progreso escribe con \r sobre stderr y Kestra la interpreta
# como miles de líneas de log por lote. El avance se reporta como resumen por lote.
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger(__name__)


# Filtro personalizado para mostrar únicamente errores y el resumen del lote
class ErrorsAndSummaryFilter(logging.Filter):
    def filter(self, record):
        # Permitir logs de nivel ERROR o superior
        if record.levelno >= logging.ERROR:
            return True
        # Permitir el mensaje de resumen (aunque sea INFO)
        if 'Resumen lote:' in record.getMessage():
            return True
        return False


# ── Parámetros por variables de entorno ────────────────────────
# Credenciales Odoo (definidas en flows/wonderbrands/financial/billing_processes/mercadolibre/ml_billing_process_flow.yml
# y ml_oficiales_billing_process_flow.yml)
ODOO_URL      = os.getenv("ODOO_URL")
ODOO_DB       = os.getenv("ODOO_DB")
ODOO_USER     = os.getenv("ODOO_USER")
ODOO_PASSWORD = os.getenv("ODOO_PASSWORD")

# Credenciales de la BD de staging
DB_HOST     = os.getenv("DB_HOST")
DB_USER     = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_NAME     = os.getenv("DB_NAME")

# Filtro de logs (True = solo errores + resumen, False = todo)
LOG_ERRORS_AND_SUMMARY = os.getenv("LOG_ERRORS_AND_SUMMARY", "false").lower() == "true"

if LOG_ERRORS_AND_SUMMARY:
    log.addFilter(ErrorsAndSummaryFilter())

# ----------------------------------------------------------------------------
# Tienda de Mercado Libre (Kestra inyecta ML_SELLER_ID; el resto sale de ml_stores.py)
STORE                   = get_store_config()
MKP_MARKETPLACE         = STORE['marketplace']
ACCOUNT_CODE_CXC_ML     = STORE['account_code_cxc']
# Finanzas (12/24-nov): los CFDI de terceros entran a su diario (MELI / MLOF) con nombre = serie-folio del CFDI,
# nunca al diario de facturas de Somos Reyes (Odoo numera el diario desde el folio más alto). Sin serie-folio
# en el XML, la factura entra al diario por defecto como hasta hoy y se reporta. THIRD_PARTY_JOURNAL=false lo apaga.
INVOICE_JOURNAL_CODE    = os.getenv("INVOICE_JOURNAL_CODE", STORE.get('invoice_journal_code') or '')
THIRD_PARTY_JOURNAL     = os.getenv("THIRD_PARTY_JOURNAL", "true").strip().lower() == "true"

PARTNER_ID_PUBLICO_GENERAL = int(os.getenv("PARTNER_ID_PUBLICO_GENERAL", "13436"))
# IVA 16% de venta AL COBRO (Finanzas, correo de Jero del 25-nov-2026, A1): el IVA de la factura queda en la
# transitoria 209.01.001 (trasladado NO cobrado) y Odoo lo pasa a la 208.01.001 cuando 04 concilia el cobro
# (asiento de base de flujo). Antes era el 38 "IVA(16%) Marketplaces", directo a la 208.01.001 al facturar.
# validar_impuesto() aborta la corrida si el impuesto no es así en Odoo.
TAX_ID_MARKETPLACES     = int(os.getenv("TAX_ID_MARKETPLACES", "14"))
# Envío pagado por el comprador dentro de la orden (Finanzas 3-dic, TOTAL_DIFF con envío): MeLi lo factura como
# concepto "Servicios de transporte terrestre de entrega de bienes" y la SO de Yuju no trae la línea. Se agrega
# la línea de envío (producto C-ENVIO -> 401.01.002) por el importe del CFDI cuando esa es la diferencia exacta.
ENVIO_PRODUCT_CODE      = os.getenv("ENVIO_PRODUCT_CODE", "C-ENVIO")
ENVIO_CLAVES_SAT        = ("78102203", "78101800", "78101801", "78101802", "78102200")
BILLING_TABLE           = os.getenv("BILLING_TABLE", "finance.mkp_billing_prod")   # pruebas: finance.mkp_billing_staging
NOMBRE_OCUPADO_SUFIJO   = os.getenv("NOMBRE_OCUPADO_SUFIJO", "true").strip().lower() == "true"   # ver traslado
ONLY_ORDER_IDS          = [o.strip() for o in os.getenv("ONLY_ORDER_IDS", "").split(",") if o.strip()]   # vacío = todas
ACCOUNT_IVA_NO_COBRADO  = "209.01.001"
BATCH_LIMIT             = int(os.getenv("BATCH_LIMIT", "40"))            # Facturas por lote
MAX_WORKERS             = int(os.getenv("MAX_WORKERS", "1"))             # Hilos concurrentes
SLEEP_BETWEEN_BATCHES   = int(os.getenv("SLEEP_BETWEEN_BATCHES", "10"))  # Segundos de respiro tras cada lote
MAX_EMPTY_RUNS          = int(os.getenv("MAX_EMPTY_RUNS", "2"))          # Intentos vacíos antes de terminar
SLEEP_SECONDS           = int(os.getenv("SLEEP_SECONDS", "15"))          # Espera entre intentos vacíos
ODOO_TIMEOUT            = int(os.getenv("ODOO_TIMEOUT", "120"))          # Timeout XML-RPC en segundos
WRITE_RECHECK_SECONDS   = int(os.getenv("WRITE_RECHECK_SECONDS", "10"))  # Espera antes de leer si una escritura incierta quedó
MAX_ACTION_POST_RETRIES = 5                                              # Intentos de publicar el lote si falla la red
# ----------------------------------------------------------------------------

ERROR_502_COUNTER = 0
# ----------------Reintentos para registros en estado ERROR -----------------------------
# Solo se vuelven a tomar si NO han
# fallado demasiadas veces Y si el registro no es demasiado viejo. Evita que una
# orden con un error permanente (p.ej. "SO no encontrada en Odoo", que jamás va
# a resolverse sola) se reintente para siempre. Confirmado que la tabla
# finance.mkp_billing_prod tiene las columnas retry_count_loader y created_at.
MAX_ERROR_RETRIES        = int(os.getenv("MAX_ERROR_RETRIES", "2"))          # "cierto número de veces"
ERROR_RETRY_WINDOW_DAYS  = int(os.getenv("ERROR_RETRY_WINDOW_DAYS", "30"))   # "lapso de tiempo de creación"
# -----------------------------------------------------------------------------


def get_db_connection():
    """Conexión a la BD de staging usando las variables de entorno del flujo."""
    return mysql.connector.connect(
        host=DB_HOST, user=DB_USER,
        password=DB_PASSWORD, database=DB_NAME
    )


def validate_env():
    """Aborta temprano si el flujo no inyectó alguna variable obligatoria."""
    required = {
        "ODOO_URL": ODOO_URL, "ODOO_DB": ODOO_DB,
        "ODOO_USER": ODOO_USER, "ODOO_PASSWORD": ODOO_PASSWORD,
        "DB_HOST": DB_HOST, "DB_USER": DB_USER,
        "DB_PASSWORD": DB_PASSWORD, "DB_NAME": DB_NAME
    }
    missing = [k for k, v in required.items() if not v]
    if missing:
        log.error(f"Faltan variables de entorno obligatorias: {', '.join(missing)}")
        raise SystemExit(1)


class TimeoutTransport(xmlrpc.client.SafeTransport):
    """Transporte personalizado para forzar un timeout en XML-RPC."""
    def __init__(self, timeout=ODOO_TIMEOUT, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeout = timeout

    def make_connection(self, host):
        # Python 3.8+ permite pasar el timeout en la creación de la conexión HTTPS
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn

    ultimo_uso = 0

    def request(self, host, handler, request_body, verbose=False):
        """xmlrpc repite la petición una vez si el servidor corta la conexión, aunque sea una escritura: un create
        podría quedar dos veces en Odoo. Aquí se envía una sola vez, y tras 20 s sin uso se abre conexión nueva."""
        if time.monotonic() - self.ultimo_uso > 20:
            self.close()
        try:
            return self.single_request(host, handler, request_body, verbose)
        finally:
            self.ultimo_uso = time.monotonic()


class OdooWriteUncertain(Exception):
    """Una escritura falló por red (502, timeout): no se sabe si Odoo hizo commit. No se repite a ciegas,
    se reconcilia leyendo (CLAUDE.md, sección 6)."""


def es_error_de_red(e):
    """502, timeout, conexión cortada o respuesta que no es XML-RPC. Se decide por el tipo y no buscando "502" en el
    texto: hay órdenes y SO con 502 en su número."""
    if isinstance(e, xmlrpc.client.Fault):
        return False
    return isinstance(e, (OdooWriteUncertain, xmlrpc.client.Error, OSError, http.client.HTTPException, ExpatError))


METODOS_LECTURA = ('search', 'search_read', 'search_count', 'read', 'fields_get')


class OdooModelProxy:
    """
    Proxy para envolver las llamadas a Odoo con reintentos automáticos (solo lecturas),
    renovación de sesión TLS y un TIMEOUT estricto para evitar procesos colgados.
    """
    def __init__(self, url, db, user, pwd, timeout=ODOO_TIMEOUT, max_retries_init=3, delay_init=2):
        global ERROR_502_COUNTER
        self.url = url
        self.db = db
        self.user = user
        self.pwd = pwd
        self.timeout = timeout
        self.max_retries_init = max_retries_init
        self.delay_init = delay_init

        # Bucle de reintentos para la conexión inicial y autenticación
        for attempt in range(1, self.max_retries_init + 1):
            try:
                # Instanciamos un transporte con timeout para evitar que la conexión se quede zombi
                transport = TimeoutTransport(timeout=self.timeout)
                self.common = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common', transport=transport)
                self.uid = self.common.authenticate(db, user, pwd, {})

                transport_models = TimeoutTransport(timeout=self.timeout)
                self.models = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/object', transport=transport_models)
                log.debug(f"Conectado a Odoo correctamente (intento {attempt}).")
                return  # Salir del bucle si todo fue bien
            except (xmlrpc.client.ProtocolError, TimeoutError, OSError, ConnectionError) as e:
                log.warning(f"Error de red/Timeout en conexión inicial (intento {attempt}/{self.max_retries_init}): {e}")
                ERROR_502_COUNTER += 1
                if attempt == self.max_retries_init:
                    raise  # Re-lanzar la excepción para que el script falle tras agotar reintentos
                time.sleep(self.delay_init * attempt)
            except Exception as e:
                # Otros errores (autenticación fallida, etc.) no se reintentan
                log.error(f"Error fatal en conexión inicial (no reintentable): {e}")
                raise

    def reauthenticate(self):
        log.debug("Cerrando sesión TLS y abriendo una nueva conexión con Odoo...")
        transport = TimeoutTransport(timeout=self.timeout)
        self.common = xmlrpc.client.ServerProxy(f'{self.url}/xmlrpc/2/common', transport=transport)
        self.uid = self.common.authenticate(self.db, self.user, self.pwd, {})

        transport_models = TimeoutTransport(timeout=self.timeout)
        self.models = xmlrpc.client.ServerProxy(f'{self.url}/xmlrpc/2/object', transport=transport_models)

    def execute_kw(self, db, uid, pwd, model, method, args, kwargs=None, max_retries=3, delay=2):
        global ERROR_502_COUNTER
        for attempt in range(1, max_retries + 1):
            try:
                if kwargs is not None:
                    return self.models.execute_kw(self.db, self.uid, self.pwd, model, method, args, kwargs)
                else:
                    return self.models.execute_kw(self.db, self.uid, self.pwd, model, method, args)
            except (xmlrpc.client.Fault, TypeError) as e:
                # Errores de negocio de Odoo no se reintentan (TypeError: un valor que XML-RPC no puede enviar)
                raise e
            except Exception as e:
                if method not in METODOS_LECTURA:
                    ERROR_502_COUNTER += 1
                    log.warning(f"Escritura incierta en Odoo [{model}.{method}]: {e}. No se repite: se reconcilia leyendo.")
                    try:
                        self.reauthenticate()
                    except Exception as auth_e:
                        log.warning(f"Error al reautenticar con Odoo: {auth_e}")
                    raise OdooWriteUncertain(f"Escritura incierta en {model}.{method}: {e}")
                # Capturamos ProtocolError (502), TimeoutError y caídas de socket (OSError)
                ERROR_502_COUNTER += 1
                log.warning(f"Error de red/Timeout: {e.errcode if hasattr(e, 'errcode') else ''} / {e.errmsg if hasattr(e, 'errmsg') else ''}) en Odoo [{model}.{method}]: {str(e)}. Intento {attempt}/{max_retries}...")
                if attempt == max_retries:
                    raise e
                time.sleep(delay * attempt)
                try:
                    self.reauthenticate()
                except Exception as auth_e:
                    log.warning(f"Error al reautenticar con Odoo: {str(auth_e)}")


def get_account_id(models, db, uid, pwd, code):
    acc = models.execute_kw(db, uid, pwd, 'account.account', 'search', [[('code', '=', code)]], {'limit': 1})
    if not acc:
        raise Exception(f"¡ALERTA! No se encontró la cuenta contable con código {code} en Odoo.")
    return acc[0]


def validar_impuesto(models):
    """El IVA tiene que ser al cobro y pasar por la 209.01.001 (A1 de Finanzas). Si alguien cambia el
    impuesto en Odoo, no se factura con el equivocado: la corrida se detiene antes de tomar registros."""
    t = models.execute_kw(ODOO_DB, models.uid, ODOO_PASSWORD, 'account.tax', 'read', [[TAX_ID_MARKETPLACES]],
                          {'fields': ['name', 'amount', 'type_tax_use', 'tax_exigibility',
                                      'cash_basis_transition_account_id']})
    if not t:
        raise Exception(f"No existe el impuesto {TAX_ID_MARKETPLACES} (TAX_ID_MARKETPLACES) en {ODOO_DB}.")
    t = t[0]
    transitoria = (t['cash_basis_transition_account_id'] or [None, ''])[1] or ''
    if (t['type_tax_use'] != 'sale' or float(t['amount']) != 16 or t['tax_exigibility'] != 'on_payment'
            or not transitoria.startswith(ACCOUNT_IVA_NO_COBRADO)):
        raise Exception(f"El impuesto {TAX_ID_MARKETPLACES} ({t['name']}) no es IVA 16% de venta al cobro "
                        f"con transitoria {ACCOUNT_IVA_NO_COBRADO} (exigibilidad {t['tax_exigibility']}, "
                        f"transitoria {transitoria or 'ninguna'}). Revisar TAX_ID_MARKETPLACES.")
    return t


def es_factura_envio(inv):
    """Factura del envío acordado que emite el 07 (ref AUTOINV:<SO>:ENVIO). Lleva la SO en invoice_origin, pero
    no es la factura del producto."""
    return str(inv.get('ref') or '').endswith(':ENVIO')


def es_producto_envio(product):
    """product = [id, '[C-ENVIO] ...']. Por el código, no por el nombre: hay productos "... Envío Gratis"."""
    code = str(product[1]).split(']')[0] if product and str(product[1]).startswith('[') else ''
    return 'ENVIO' in code.upper()


def ids_facturas_envio(models, invoices):
    """Ids de las facturas que son solo del envío: la del 07 (por ref) y las hechas a mano, cuyas líneas de producto son
    todas C-ENVIO."""
    ids = {inv['id'] for inv in invoices if es_factura_envio(inv)}
    others = [inv['id'] for inv in invoices if inv['id'] not in ids]
    if others:
        lines = models.execute_kw(ODOO_DB, models.uid, ODOO_PASSWORD, 'account.move.line', 'search_read',
                                  [[('move_id', 'in', others), ('display_type', '=', 'product')]],
                                  {'fields': ['move_id', 'product_id']})
        by_move = {}
        for line in lines:
            by_move.setdefault(line['move_id'][0], []).append(es_producto_envio(line['product_id']))
        ids.update(move_id for move_id, flags in by_move.items() if all(flags))
    return ids


def create_invoice(models, invoice_vals):
    """Crea el borrador. Si la escritura queda incierta, lee si Odoo lo creó antes de darla por fallida: el lote ya
    comprobó que la SO no tenía factura, así que un borrador nuevo con ese origen es este. Si no aparece, no se crea
    otro: la orden queda en ERROR_BG y la siguiente corrida reanuda el borrador si llegó tarde."""
    try:
        return models.execute_kw(ODOO_DB, models.uid, ODOO_PASSWORD, 'account.move', 'create', [invoice_vals])
    except OdooWriteUncertain:
        time.sleep(WRITE_RECHECK_SECONDS)
        found = models.execute_kw(ODOO_DB, models.uid, ODOO_PASSWORD, 'account.move', 'search_read',
                                  [[('invoice_origin', '=', invoice_vals['invoice_origin']),
                                    ('move_type', '=', 'out_invoice'), ('state', '=', 'draft')]],
                                  {'fields': ['id', 'ref']})
        envio_ids = ids_facturas_envio(models, found)
        found = [inv for inv in found if inv['id'] not in envio_ids]
        if len(found) != 1:
            raise
        return found[0]['id']


def facturas_publicadas(models, inv_ids):
    rows = models.execute_kw(ODOO_DB, models.uid, ODOO_PASSWORD, 'account.move', 'read', [inv_ids], {'fields': ['state']})
    return {r['id'] for r in rows if r['state'] == 'posted'}


def post_invoices(models, inv_ids):
    """Publica el lote en una sola llamada. Devuelve {inv_id: None si quedó publicada, o (status, motivo)}.
      - Red (502, timeout): antes de volver a intentar se lee cuáles ya quedaron publicadas.
      - Rechazo de Odoo (la transacción se revierte completa) o intentos de red agotados: se publica una por una, para que
        una sola factura no detenga a las demás. La rechazada queda en ERROR con su motivo; la que falla por red, en ERROR_BG.
      - Lote de varias en el que no se publicó ninguna: la causa es común (permiso, periodo, configuración), no de cada
        factura. Queda en ERROR_BG, que no gasta reintentos, y entra sola cuando la causa se resuelve."""
    result, pending, error, verify = {}, list(inv_ids), '', False
    for attempt in range(1, MAX_ACTION_POST_RETRIES + 1):
        try:
            if verify:
                posted = facturas_publicadas(models, pending)
                result.update({i: None for i in posted})
                pending = [i for i in pending if i not in posted]
                verify = False
                if not pending:
                    return result
            models.execute_kw(ODOO_DB, models.uid, ODOO_PASSWORD, 'account.move', 'action_post', [pending])
            result.update({i: None for i in pending})
            return result
        except xmlrpc.client.Fault as ex:
            if "cannot marshal None" in str(ex):   # Odoo sí publicó; solo falla al responder
                result.update({i: None for i in pending})
                return result
            error = str(ex)
            break
        except Exception as ex:
            error, verify = str(ex), True
            wait = min(5 * attempt, 60)
            log.warning(f"Error de red en action_post (intento {attempt}/{MAX_ACTION_POST_RETRIES}). "
                        f"Se revisa qué quedó publicado en {wait}s...")
            time.sleep(wait)

    if verify:   # se agotaron los intentos por red: solo se sigue si Odoo responde y sobre las que no quedaron
        try:
            posted = facturas_publicadas(models, pending)
        except Exception:
            result.update({i: ('ERROR_BG', f"Error de red en action_post() por lote: {error}") for i in pending})
            return result
        result.update({i: None for i in posted})
        pending = [i for i in pending if i not in posted]
        if not pending:
            return result

    log.warning(f"El lote de {len(pending)} factura(s) no se publicó; se publican una por una. Motivo: {error[:300]}")
    network_errors = 0
    for inv_id in pending:
        if network_errors >= 3:   # Odoo no responde: no se insiste con el resto
            result[inv_id] = ('ERROR_BG', "Sin intentar: Odoo dejó de responder al publicar una por una")
            continue
        try:
            models.execute_kw(ODOO_DB, models.uid, ODOO_PASSWORD, 'account.move', 'action_post', [[inv_id]])
            result[inv_id] = None
            continue
        except xmlrpc.client.Fault as ex:
            if "cannot marshal None" in str(ex):
                result[inv_id] = None
                continue
            failure = ('ERROR', f"Odoo rechazó la publicación: {ex}")
        except Exception as ex:
            network_errors += 1
            failure = ('ERROR_BG', f"Error de red en action_post(): {ex}")
            time.sleep(WRITE_RECHECK_SECONDS)
        try:
            result[inv_id] = None if facturas_publicadas(models, [inv_id]) else failure
        except Exception:
            result[inv_id] = failure
    if len(inv_ids) > 1 and all(result.values()):
        result = {i: ('ERROR_BG', f"No se publicó ninguna de las {len(inv_ids)} del lote (causa común probable). {reason}")
                  for i, (_, reason) in result.items()}
    return result


# -------------------------------------------------------------------------------
def reset_stuck_processing_records(marketplace=MKP_MARKETPLACE):
    """
    Si una corrida anterior murió a la mitad de un lote (Bad Gateway, kill -9,
    caída del servidor, la excepción que se dispara en process_batch_concurrently
    ANTES de llegar a los hilos, etc.), los registros que ya se marcaron como
    'PROCESSING' se quedan así para siempre, porque nadie los regresa a 'PENDING'.
    Esto se ejecuta UNA sola vez, al arrancar el script, antes de entrar al while
    loop principal — no dentro de cada iteración (dentro de una misma corrida no
    hace falta: si process_batch_concurrently lanza una excepción no controlada,
    se cae al except de __main__ y el script termina, así que no hay una "próxima
    iteración" en la que reaparezcan registros trabados de ESTA misma corrida).
    """
    try:
        db = get_db_connection()
        cursor = db.cursor()
        cursor.execute(f"""
            UPDATE {BILLING_TABLE}
            SET status = 'PENDING'
            WHERE status = 'PROCESSING' AND marketplace = %s
        """, (marketplace,))
        affected = cursor.rowcount
        db.commit()
        cursor.close()
        db.close()
        if affected:
            log.warning(f"Limpieza inicial: {affected} registro(s) trabados en 'PROCESSING' regresados a 'PENDING'.")
    except Exception as e:
        log.error(f"No se pudo ejecutar la limpieza de registros 'PROCESSING': {e}")
# -------------------------------------------------------------------------------


def leer_cashback(cursor, order_ids):
    """{orden: cashback} que MeLi paga al comprador, por pieza x piezas. Solo el que paga MeLi: lo que pone el
    vendedor sí baja el precio del CFDI. cursor de diccionario."""
    out = {}
    ids = [str(o) for o in order_ids]
    for i in range(0, len(ids), 500):
        ch = ids[i:i + 500]
        cursor.execute(f"""SELECT order_id, SUM(amount_meli * quantity) AS cashback FROM somos_reyes.ml_order_discounts
                           WHERE type = 'cashback' AND amount_meli > 0 AND IFNULL(amount_seller, 0) = 0
                             AND order_id IN ({','.join(['%s'] * len(ch))}) GROUP BY order_id""", tuple(ch))
        out.update({str(r['order_id']): float(r['cashback']) for r in cursor.fetchall()})
    return out


def reabrir_total_diff_cashback(marketplace=MKP_MARKETPLACE):
    """TOTAL_DIFF no se reintenta. Vuelven a PENDING, una sola vez, las que tienen cashback de MeLi y se detuvieron sin
    tomarlo en cuenta: las anteriores a esta regla y las que llegaron antes que su dato (la tabla de descuentos se
    carga aparte). Si aun así no cuadran, su nota nombra el cashback y ya no se abren. Se ejecuta al arrancar."""
    try:
        db = get_db_connection()
        cursor = db.cursor(dictionary=True)
        cursor.execute(f"""SELECT id, mkp_order_id FROM {BILLING_TABLE} WHERE marketplace = %s AND status = 'TOTAL_DIFF'
                           AND IFNULL(error_log, '') NOT LIKE '%%cashback%%'""", (marketplace,))
        rows = cursor.fetchall()
        cashback = leer_cashback(cursor, [r['mkp_order_id'] for r in rows]) if rows else {}
        ids = [r['id'] for r in rows if cashback.get(str(r['mkp_order_id']))]
        for i in range(0, len(ids), 500):
            ch = ids[i:i + 500]
            cursor.execute(f"""UPDATE {BILLING_TABLE} SET status = 'PENDING'
                               WHERE status = 'TOTAL_DIFF' AND id IN ({','.join(['%s'] * len(ch))})""", tuple(ch))
        db.commit()
        db.close()
        if ids:
            log.info(f"{len(ids)} orden(es) en TOTAL_DIFF con cashback de MeLi vuelven a PENDING.")
    except Exception as e:
        log.warning(f"No se pudieron reabrir las TOTAL_DIFF con cashback: {e}")


def process_single_invoice(record, context):
    """
    Procesa una factura. NO loguea el detalle por registro (Kestra): devuelve un
    dict con el resultado y process_batch_concurrently lo agrega al resumen del lote.
    """
    global ERROR_502_COUNTER
    envio_note = None

    odoo_db = context['odoo_db']
    uid = context['uid']
    odoo_pwd = context['odoo_pwd']
    acc_cxc_ml = context['acc_cxc_ml']
    odoo_url = context.get('odoo_url')
    odoo_user = context.get('odoo_user')

    # Antes se creaba un xmlrpc.client.ServerProxy NUEVO en
    # cada llamada a esta función (es decir, una vez por CADA factura procesada).
    # Cada ServerProxy nuevo implica una conexión HTTP/TLS nueva contra Odoo. Ahora
    # se reutiliza el MISMO ServerProxy que ya se creó una vez en
    # process_batch_concurrently (Python cachea la conexión HTTP subyacente entre
    # llamadas de un mismo ServerProxy), lo que reduce handshakes TLS repetidos
    # contra el proxy/nginx de Odoo.sh.

    # Advertencia si algún día subes MAX_WORKERS por encima de 1: compartir un
    # mismo ServerProxy/socket entre hilos que llaman a la vez SÍ puede corromper
    # el tráfico HTTP (no es thread-safe para uso concurrente real). Con
    # MAX_WORKERS=1 (uso secuencial) esto es seguro. Si subes los workers, cada
    # hilo necesitaría su propio ServerProxy.

    # -------------------------------------------------------------------------------
    # MODIFICACIÓN PARA MAX_WORKERS > 1 (Manejo de múltiples sesiones TLS):
    # Se utiliza threading.local() para garantizar que cada hilo trabajador del pool
    # tenga y reutilice su propia instancia independiente de ServerProxy (y por ende su
    # propia sesión/socket TLS), evitando colisiones y corrupción de tráfico HTTP.

    # if odoo_url and odoo_user:
    #     if not hasattr(thread_local_proxy, 'models'):
    #         thread_local_proxy.models = OdooModelProxy(odoo_url, odoo_db, odoo_user, odoo_pwd)
    #     models = thread_local_proxy.models
    # else:
    #     models = context['models']

    # -------------------------------------------------------------------------------
    models = context['models']   # Usa el proxy creado en process_batch_concurrently

    # Datos cacheados del lote (batch fetching)
    so_data = context['so_map'].get(record['mkp_order_id'])
    lines_map = context['lines_map']
    existing_invoices = context['invoice_map']
    partner_map = context['partner_map']
    xml_parsed = context['xml_parsed_map'].get(record['id'], {})
    payment_methods_cache = context['payment_methods_cache']

    mkp_order = record['mkp_order_id']
    uuid = record['cfdi_uuid']
    xml_data = record['xml_data']
    record_id = record['id']

    try:
        db = get_db_connection()
        cursor = db.cursor(dictionary=True)
    except Exception as e:
        log.error(f"Error de BD en Hilo (Orden {mkp_order}): {e}")
        return {'status': 'DB_ERROR', 'mkp_order': mkp_order}

    try:
        if not so_data:
            raise Exception(f"Orden de venta con referencia {mkp_order} no encontrada en Odoo.")

        inv_id = None
        resuming_draft = False

        # Validación de bucle cacheada
        if so_data['name'] in existing_invoices:
            existing_inv = existing_invoices[so_data['name']]
            inv_name = existing_inv.get('name')
            inv_state = existing_inv.get('state')

            # ---------------------------------------------------
            # Antes: CUALQUIER account.move encontrado con ese invoice_origin (aunque
            # fuera un borrador que nunca se posteó porque el script se cortó a la
            # mitad) se marcaba como ALREADY_ODOO_INVOICED y se abandonaba tal cual,
            # dejando en Odoo una factura huérfana: sin CxC redirigida, sin XML
            # adjunto, sin EDI y sin postear.
            # Odoo solo asigna el folio/"name" real al hacer action_post; mientras
            # sigue en borrador, ese name viaja como False (booleano) por XML-RPC —
            # exactamente el "YA TIENE la factura False".
            # Si detectamos ese caso, NO se crea una factura nueva: se reutiliza el
            # ID existente y se retoma el flujo justo en "Buscar líneas para CxC".
            invoice_is_orphan_draft = (inv_name is False or inv_name == 'False' or inv_state == 'draft')

            if not invoice_is_orphan_draft:
                # CAMBIO adicional: ahora también se guarda odoo_so_name aquí. Antes
                # esta rama NO lo guardaba, y eso deja el registro en mkp_billing_prod
                # sin so_name -> el script 04 luego busca la factura con so_name=NULL
                # y falla con "Factura publicada para None no encontrada" (justo el
                # patrón de error que confirmaste que ya habías notado).
                cursor.execute(
                    f"UPDATE {BILLING_TABLE} SET status = 'ALREADY_ODOO_INVOICED', odoo_so_name = %s, processed_at = NOW() WHERE id = %s",
                    (so_data['name'], record_id)
                )
                db.commit()
                return {'status': 'ALREADY_ODOO_INVOICED', 'mkp_order': mkp_order}
            else:
                resuming_draft = True
                inv_id = existing_inv['id']
            # -----------------------------------------------------------------------

        if not resuming_draft:
            # --- XML BASE64 ---
            # El XML ya viene decodificado/parseado desde el
            # batch (xml_parsed_map).
            uso_cfdi = xml_parsed.get('uso_cfdi', 'S01')
            forma_pago_code = xml_parsed.get('forma_pago_code', '03')
            metodo_pago = xml_parsed.get('metodo_pago', 'PUE')
            fecha_timbrado_str = xml_parsed.get('fecha_timbrado_str', False)
            rfc_receptor = xml_parsed.get('rfc_receptor', False)

            payment_method_id = payment_methods_cache.get(forma_pago_code, 3)
            invoice_date = fecha_timbrado_str.split('T')[0] if fecha_timbrado_str else False

            # --- LÓGICA DE PARTNER ---
            # CAMBIO (punto 1): antes esto hacía SIEMPRE una llamada
            # res.partner.search_read por factura (y a veces una segunda de
            # 'create'). Ahora se resuelve contra partner_map, armado UNA sola vez
            # para TODO el lote en process_batch_concurrently (búsqueda con 'vat'
            # 'in' [...] + creación de los faltantes, también agrupada). Esto reduce
            # hasta 2 llamadas a Odoo por factura a, en el peor caso, 2 llamadas
            # para el LOTE COMPLETO.
            partner_invoice_id = so_data['partner_id'][0]
            if rfc_receptor and rfc_receptor == 'XAXX010101000':
                partner_invoice_id = PARTNER_ID_PUBLICO_GENERAL
            elif rfc_receptor in context.get('uncertain_rfcs', ()):
                raise OdooWriteUncertain(f"Alta del cliente {rfc_receptor} sin confirmar en Odoo")
            else:
                partner_invoice_id = partner_map.get(rfc_receptor, partner_invoice_id)

            # Armar líneas desde caché
            invoice_lines = []
            total_odoo = 0.0
            total_xml = float(xml_parsed.get('total_xml', 0.0))

            envio_pid = context.get('envio_product_id')
            for line_id in so_data['order_line']:
                line = lines_map.get(line_id)
                if not line: continue

                # Se excluyen las líneas ya facturadas en otra factura (p. ej. la C-ENVIO en una factura global o del
                # envío acordado; Finanzas 10-dic). El filtro anterior buscaba 'ENVIO' en el nombre de la línea, que no
                # se lee de Odoo, así que nunca excluía nada: una C-ENVIO sin facturar sigue entrando como antes.
                if line.get('display_type') in ('line_section', 'line_note'):
                    continue
                if line.get('qty_invoiced') and line['qty_invoiced'] >= line['product_uom_qty']:
                    continue

                inv_line = {
                    'display_type': line.get('display_type') or 'product',
                    'product_id': line['product_id'][0] if line.get('product_id') else False,
                    'quantity': line['product_uom_qty'],
                    'price_unit': line['price_unit'],
                    'tax_ids': [(6, 0, [TAX_ID_MARKETPLACES])],
                    'sale_line_ids': [(4, line['id'])]
                }
                invoice_lines.append((0, 0, inv_line))

                # Calcular total estimado (Costo * Qty * 1.16 de IVA marketplace)
                total_odoo += (line['product_uom_qty'] * line['price_unit']) * 1.16

            # Diferencias explicadas por el CFDI de MeLi (Finanzas 3 y 9-dic). Se prueban, en este orden, las
            # combinaciones que cuadren al peso (±$1.00) el total de la SO con el del CFDI:
            #   - ENVÍO pagado por el comprador: el CFDI trae el concepto de envío y la SO no trae línea de envío ->
            #     línea C-ENVIO (401.01.002) por el importe del CFDI, sin ligar a la SO.
            #   - CUPÓN DEL VENDEDOR (coupon_amount < 0 en la fila SETTLEMENT): MeLi factura el producto neto del
            #     cupón -> las líneas de producto se ajustan en proporción para quedar con los importes del CFDI.
            #     El cobro se aplica con tope al saldo, así que queda aplicado el neto del cupón.
            #   - CASHBACK que MeLi le regala al comprador (24-dic): desde el 18-dic la SO llega con ese importe sumado
            #     al precio (casi siempre $15). El CFDI y el cobro van sin él: se quita de las líneas igual que el cupón.
            ship_base, ship_total = xml_parsed.get('ship_base', 0.0), xml_parsed.get('ship_total', 0.0)
            # La SO ya trae envío si tiene el producto C-ENVIO o un producto con ENVIO en su código ([C-ENVIO] ...);
            # no por el nombre: hay productos "... Envío Gratis" (Finanzas 10-dic, combo de punzones)
            def _es_envio(pid):
                return bool(pid) and (pid[0] == envio_pid or es_producto_envio(pid))
            so_has_ship = any(_es_envio(lines_map[i].get('product_id')) for i in so_data['order_line'] if lines_map.get(i))
            # Cupón del vendedor (negativo): el de la orden y, en carritos, el de todo el paquete (Finanzas 10-dic:
            # el CFDI del carrito descuenta los cupones de todas sus órdenes)
            coupons = []
            for c in (context.get('coupon_map', {}).get(record['mkp_order_id'], 0.0),
                      context.get('pack_coupon_map', {}).get(record['mkp_order_id'], 0.0)):
                c = round(float(c or 0.0), 2)
                if c < 0 and c not in coupons:
                    coupons.append(c)
            # (importe, nota) que se resta de la SO: cupón, cashback o los dos
            cashbacks = []
            for c in (context.get('cashback_map', {}).get(record['mkp_order_id'], 0.0),
                      context.get('pack_cashback_map', {}).get(record['mkp_order_id'], 0.0)):
                c = round(float(c or 0.0), 2)
                if c > 0 and c not in cashbacks:
                    cashbacks.append(c)
            ajustes = [(c, f"cupón del vendedor ${-c:,.2f}") for c in coupons]
            ajustes += [(-b, f"cashback de MeLi ${b:,.2f} sumado en la SO") for b in cashbacks]
            ajustes += [(c - b, f"cupón del vendedor ${-c:,.2f}; cashback de MeLi ${b:,.2f} sumado en la SO")
                        for c in coupons for b in cashbacks]
            can_ship = ship_base > 0 and not so_has_ship and bool(envio_pid)
            # ENVÍO ACORDADO (playbook 4.1.2, situación D): la SO trae una C-ENVIO sin facturar que el CFDI de MeLi no
            # cubre. Si sin ella el total cuadra (solo o con el cupón), se importa el producto y la C-ENVIO se queda
            # en la SO para el 07. La nota no lleva "(C-ENVIO)": con esa marca el 03 registra cobros de envío.
            # Solo en la tienda donde corre el 07; en las demás nadie facturaría ese envío y debe seguir en la alerta.
            if STORE.get('envio_acordado') and total_xml > 0 and abs(total_odoo - total_xml) > 1.0 and ship_base <= 0 and so_has_ship:
                ship_pids = {lines_map[i]['product_id'][0] for i in so_data['order_line']
                             if lines_map.get(i) and _es_envio(lines_map[i].get('product_id'))}
                product_lines = [cmd for cmd in invoice_lines if cmd[2]['product_id'] not in ship_pids]
                product_total = sum(cmd[2]['quantity'] * cmd[2]['price_unit'] for cmd in product_lines) * 1.16
                if product_lines and len(product_lines) < len(invoice_lines) and any(
                        abs(product_total + c - total_xml) <= 1.0 for c in [0.0] + [a for a, _ in ajustes]):
                    invoice_lines, total_odoo = product_lines, product_total
                    envio_note = "línea C-ENVIO de la SO sin incluir: el CFDI de MeLi no trae el envío"
            if abs(total_odoo - total_xml) > 1.0:
                for add_ship, ajuste, nota in [(True, 0.0, '')] + [(s_, a_, n_) for a_, n_ in ajustes for s_ in (False, True)]:
                    if add_ship and not can_ship:
                        continue
                    if abs(total_odoo + (ship_total if add_ship else 0) + ajuste - total_xml) <= 1.0:
                        notes = [envio_note] if envio_note else []
                        if ajuste and total_odoo > 0:
                            factor = (total_odoo + ajuste) / total_odoo
                            for cmd in invoice_lines:
                                cmd[2]['price_unit'] = round(cmd[2]['price_unit'] * factor, 6)
                            total_odoo += ajuste
                            notes.append(nota)
                        if add_ship:
                            invoice_lines.append((0, 0, {'display_type': 'product', 'product_id': context['envio_product_id'],
                                                         'quantity': 1, 'price_unit': ship_base,
                                                         'tax_ids': [(6, 0, [TAX_ID_MARKETPLACES])]}))
                            total_odoo += ship_base * 1.16
                            notes.append(f"envío ${ship_total:,.2f} del CFDI (C-ENVIO)")
                        envio_note = "; ".join(notes)
                        break

            # Validación de tolerancia +- $1.00 peso contra el XML
            diff = abs(total_odoo - total_xml)
            if total_xml > 0 and diff > 1.0:
                mensaje_log = (
                    f"Total no coincide: XML ML (${total_xml:,.2f}) vs "
                    f"Odoo sin envío (${total_odoo:,.2f}). "
                    f"Diferencia: ${total_odoo - total_xml:,.2f}"
                )
                if cashbacks:   # con esta marca no se vuelve a abrir sola (reabrir_total_diff_cashback)
                    mensaje_log += f". No la explica el cashback de MeLi (${max(cashbacks):,.2f})"

                # Actualizamos al estado TOTAL_DIFF sin tocar retry_count_loader
                cursor.execute(f"""
                    UPDATE {BILLING_TABLE}
                    SET status = 'TOTAL_DIFF', error_log = %s, processed_at = NOW()
                    WHERE id = %s
                """, (mensaje_log, record_id))
                db.commit()
                # Detenemos el flujo aquí para no crear ni postear la factura en Odoo.
                # El detalle se reporta agregado al final del lote.
                return {'status': 'TOTAL_DIFF', 'mkp_order': mkp_order, 'detail': mensaje_log}
            # ------------------------------------------------------------------
            # Crear Factura
            invoice_vals = {
                'move_type': 'out_invoice',
                'invoice_origin': so_data['name'],
                'partner_id': partner_invoice_id,
                'team_id': so_data['team_id'][0],
                'invoice_line_ids': invoice_lines,
                'l10n_mx_edi_usage': uso_cfdi,
                'l10n_mx_edi_payment_method_id': payment_method_id,
                'l10n_mx_edi_payment_policy': metodo_pago,
            }

            if context.get('invoice_journal_id') and xml_parsed.get('serie') and xml_parsed.get('folio'):
                invoice_vals['journal_id'] = context['invoice_journal_id']
                invoice_vals['name'] = f"{xml_parsed['serie']}-{xml_parsed['folio']}"   # serie-folio del CFDI de MeLi
                # Folio repetido (MeLi reinició el folio el 13-nov): si el nombre ya existe en el diario, con
                # NOMBRE_OCUPADO_SUFIJO=true entra como serie-AAAAMM-folio; si no, Odoo rechaza el create (ERROR).
                # No serie-folio-AAAAMM: Odoo deduce la fecha del nombre y lee MELI-23-202606 como 2023 y
                # MELI-2065-202606 como 2020, y rechaza publicar el lote completo (15-dic).
                if NOMBRE_OCUPADO_SUFIJO and invoice_date and models.execute_kw(
                        odoo_db, uid, odoo_pwd, 'account.move', 'search_count',
                        [[('journal_id', '=', invoice_vals['journal_id']), ('name', '=', invoice_vals['name'])]]):
                    invoice_vals['name'] = f"{xml_parsed['serie']}-{str(invoice_date)[:7].replace('-', '')}-{xml_parsed['folio']}"
            if invoice_date:
                invoice_vals['invoice_date'] = invoice_date
                invoice_vals['date'] = invoice_date
            if metodo_pago == 'PUE':
                invoice_vals['invoice_payment_term_id'] = False
                if invoice_date:
                    invoice_vals['invoice_date_due'] = invoice_date

            # --- context 'tracking_disable': True -----------------
            # Le indica a Odoo que NO ejecute las funciones de mail.thread (chatter):
            # auto-suscripción, historial de "campo X cambió de A a B", mensaje de
            # "creado por...", etc. account.move hereda mail.thread y tiene bastantes
            # campos marcados como "tracked"; ese tracking se recalcula en cada
            # create/write. Esto NO toca contabilidad ni el resultado de la factura —
            # solo evita el cálculo/escritura de mensajes de chatter. Confirmado
            # vigente en Odoo (documentación oficial de mail.thread, Odoo 18/19).
            # MODIFICACIÓN: Se retira tracking_disable en la creación (create) para
            # permitir el mensaje inicial en el chatter, y se agrega un mensaje custom.
            inv_id = create_invoice(models, invoice_vals)

            # ---------------------------------------------------------------------------------
        # Buscar líneas para CxC (se ejecuta SIEMPRE: factura nueva O reanudada)
        move_lines = models.execute_kw(odoo_db, uid, odoo_pwd, 'account.move.line', 'search_read',
                                       [[('move_id', '=', inv_id)]], {'fields': ['id', 'account_type', 'product_id']})
        # Borrador reanudado con el envío del CFDI: se repone la nota que usa el 03 para registrar el cobro del envío
        if resuming_draft and xml_parsed.get('ship_base', 0.0) > 0 and any(
                m['product_id'] and m['product_id'][0] == context.get('envio_product_id') for m in move_lines):
            envio_note = f"envío ${xml_parsed['ship_total']:,.2f} del CFDI (C-ENVIO)"

        # Consolidamos la escritura de CxC, UUID y narration en una sola llamada a account.move
        lines_to_update = [(1, m_line['id'], {'account_id': acc_cxc_ml}) for m_line in move_lines if m_line['account_type'] == 'asset_receivable']

        update_vals = {
            'l10n_mx_edi_cfdi_uuid': uuid,
            'narration': uuid
        }
        if lines_to_update:
            update_vals['line_ids'] = lines_to_update

        models.execute_kw(
            odoo_db, uid, odoo_pwd, 'account.move', 'write', [[inv_id], update_vals],
            {'context': {'tracking_disable': True}}
        )

        # Adjuntar XML
        # --- Si estamos reanudando una factura
        # huérfana, puede que el intento anterior ya haya alcanzado a crear este
        # adjunto antes de morir. Revisamos si ya existe para no duplicarlo. ---
        attachment_id = None
        if resuming_draft:
            existing_attachment = models.execute_kw(
                odoo_db, uid, odoo_pwd, 'ir.attachment', 'search_read',
                [[('res_model', '=', 'account.move'), ('res_id', '=', inv_id), ('name', '=', f"{uuid}.xml")]],
                {'fields': ['id'], 'limit': 1}
            )
            if existing_attachment:
                attachment_id = existing_attachment[0]['id']

        if not attachment_id:
            attachment_id = models.execute_kw(odoo_db, uid, odoo_pwd, 'ir.attachment', 'create', [{
                'name': f"{uuid}.xml",
                'datas': xml_data,
                'res_model': 'account.move',
                'res_id': inv_id
            }])

        try:
            models.execute_kw(odoo_db, uid, odoo_pwd, 'account.edi.document', 'create', [{
                'move_id': inv_id, 'edi_format_id': 2, 'attachment_id': attachment_id, 'state': 'sent'
            }])
        except OdooWriteUncertain:
            raise
        except Exception:
            pass  # Aviso EDI no bloqueante

        # Publicar Factura (Operación pesada) - Se remueve tracking_disable para ver la confirmación action_post en el chatter
        # OPTIMIZACIÓN: Se retira la ejecución individual de action_post() y la actualización de BD aquí.
        # En su lugar, retornamos un dict con la información para que process_batch_concurrently lo ejecute en un solo llamado.
        return {
            'status': 'READY_TO_POST',
            'inv_id': inv_id,
            'record_id': record_id,
            'so_name': so_data['name'],
            'mkp_order': mkp_order,
            'resumed_draft': resuming_draft,
            'envio_note': envio_note
        }

    except Exception as e:
        db.rollback()
        error_str = str(e)

        # 1.1 ERROR DE RED (lectura con reintentos agotados o escritura incierta): no gasta reintentos ni se repite en esta
        # corrida. El borrador, si quedó, se reanuda en la siguiente.
        if es_error_de_red(e):
            ERROR_502_COUNTER += 1

            cursor.execute(f"""
            UPDATE {BILLING_TABLE}
            SET status = 'ERROR_BG', error_log = %s, processed_at = NOW()
            WHERE id = %s
            """, (error_str, record_id))
            with retried_lock:
                retried_special_ids.add(record_id)
            result = {'status': 'ERROR_BG', 'mkp_order': mkp_order}
            time.sleep(1)

        # 1.2 ORDEN AÚN NO EXISTENTE EN ODOO
        elif "no encontrada en odoo" in error_str.lower() or "not found in odoo" in error_str.lower():
            cursor.execute(f"""
            UPDATE {BILLING_TABLE}
            SET status = 'ORDER_NOT_ODOO_YET', error_log = %s, processed_at = NOW()
            WHERE id = %s
            """, (error_str, record_id))
            with retried_lock:
                retried_special_ids.add(record_id)
            result = {'status': 'ORDER_NOT_ODOO_YET', 'mkp_order': mkp_order}

        # 1.5 CUALQUIER OTRO ERROR (Conserva lógica de retry_count_loader)
        else:
            cursor.execute(f"""
            UPDATE {BILLING_TABLE}
            SET status = 'ERROR', error_log = %s, retry_count_loader = retry_count_loader + 1, processed_at = NOW()
            WHERE id = %s
            """, (error_str, record_id))
            log.error(f"ERROR en orden ML {mkp_order}: {e}")
            result = {'status': 'ERROR', 'mkp_order': mkp_order}

        db.commit()
        return result
    finally:
        cursor.close()
        db.close()


def process_batch_concurrently():
    global ERROR_502_COUNTER

    # Forzar renovación del proxy para el hilo actual
    if hasattr(thread_local_proxy, 'models'):
        del thread_local_proxy.models

    try:
        models = OdooModelProxy(ODOO_URL, ODOO_DB, ODOO_USER, ODOO_PASSWORD)
        odoo_db = ODOO_DB
        odoo_pwd = ODOO_PASSWORD
        uid = models.uid

        acc_cxc_ml = get_account_id(models, odoo_db, uid, odoo_pwd, ACCOUNT_CODE_CXC_ML)
        mx_country_search = models.execute_kw(odoo_db, uid, odoo_pwd, 'res.country', 'search', [[('code', '=', 'MX')]], {'limit': 1})
        mx_country_id = mx_country_search[0] if mx_country_search else False

        # Cache de Métodos de pago
        pm_data = models.execute_kw(odoo_db, uid, odoo_pwd, 'l10n_mx_edi.payment.method', 'search_read', [[]], {'fields': ['id', 'code']})
        payment_methods_cache = {pm['code']: pm['id'] for pm in pm_data}

        invoice_journal_id = False
        if THIRD_PARTY_JOURNAL and INVOICE_JOURNAL_CODE:
            j = models.execute_kw(odoo_db, uid, odoo_pwd, 'account.journal', 'search',
                                  [[('code', '=', INVOICE_JOURNAL_CODE), ('type', '=', 'sale')]], {'limit': 1})
            invoice_journal_id = j[0] if j else False
            if not j:
                log.warning(f"No existe el diario {INVOICE_JOURNAL_CODE}: las facturas entran al diario por defecto.")
        ep = models.execute_kw(odoo_db, uid, odoo_pwd, 'product.product', 'search',
                               [[('default_code', '=', ENVIO_PRODUCT_CODE)]], {'limit': 1})
        envio_product_id = ep[0] if ep else False
        if not ep:
            log.warning(f"No existe el producto {ENVIO_PRODUCT_CODE}: las facturas con envío seguirán en TOTAL_DIFF.")

    except Exception as e:
        log.error(f"Error de conexión inicial con Odoo: {e}")
        return 0

    try:
        db_main = get_db_connection()
        cursor_main = db_main.cursor(dictionary=True)
    except Exception as e:
        log.error(f"Error conectando a BD principal: {e}")
        return 0

    # 1.4 Caso B: Expiración automática de órdenes aún no existentes en Odoo (> 10 días / 240 horas)
    try:
        cursor_main.execute(f"""
            UPDATE {BILLING_TABLE}
            SET status = 'ORDER_NEVER_IN_ODOO', processed_at = NOW()
            WHERE  marketplace = %s
              AND status = 'ORDER_NOT_ODOO_YET'
              AND created_at < (UTC_TIMESTAMP() - INTERVAL 10 DAY)
        """, (MKP_MARKETPLACE,))
        expired_orders = cursor_main.rowcount
        db_main.commit()
    except Exception as e:
        expired_orders = 0
        log.warning(f"Aviso al expirar registros ORDER_NOT_ODOO_YET: {e}")

    # --- Ordenes pendientes ---------------------------------------------------------------
    # Antes solo se tomaban registros 'PENDING'. Ahora también se toman los 'ERROR' que:
    #   a) no llevan más de MAX_ERROR_RETRIES reintentos, Y
    #   b) el registro se creó dentro de los últimos ERROR_RETRY_WINDOW_DAYS días.
    # Se exige AMBAS condiciones (AND): así, una orden con error PERMANENTE (ej. "SO no
    # encontrada en Odoo", que nunca se va a resolver sola) deja de reintentarse en
    # cuanto se cumple CUALQUIERA de los dos límites, en vez de reintentarse para siempre.

    # También: ya no se usa SELECT * -> solo se piden las columnas que el resto del
    # script realmente usa (antes se traía, por ejemplo, raw_json completo -- el dump
    # de todo el XML a JSON -- para cada registro, sin usarlo en ningún lado de este
    # archivo).

    # 1.3 CAMBIOS EN LOS REINTENTOS: Excluir IDs de estados especiales ya procesados en esta ejecución completa
    query_params = [MKP_MARKETPLACE, MAX_ERROR_RETRIES, ERROR_RETRY_WINDOW_DAYS]
    exclude_sql = ""
    with retried_lock:
        if retried_special_ids:
            placeholders = ','.join(['%s'] * len(retried_special_ids))
            exclude_sql = f" AND id NOT IN ({placeholders}) "
            query_params.extend(list(retried_special_ids))
    if ONLY_ORDER_IDS:
        exclude_sql += f" AND mkp_order_id IN ({','.join(['%s'] * len(ONLY_ORDER_IDS))}) "
        query_params.extend(ONLY_ORDER_IDS)
    query_params.append(BATCH_LIMIT)

    cursor_main.execute(f"""
        SELECT id, mkp_order_id, cfdi_uuid, xml_data, retry_count_loader, status
        FROM {BILLING_TABLE}
        WHERE marketplace = %s
          AND (
                status = 'PENDING'
                OR (
                     status = 'ERROR'
                     AND IFNULL(retry_count_loader, 0) < %s
                     AND created_at >= (UTC_TIMESTAMP() - INTERVAL %s DAY)
                   )
                OR status = 'ERROR_BG'
                OR (
                     status = 'ORDER_NOT_ODOO_YET'
                     AND created_at >= (UTC_TIMESTAMP() - INTERVAL 10 DAY)
                   )
              )
          {exclude_sql}
        ORDER BY id ASC LIMIT %s
    """, tuple(query_params))
    records = cursor_main.fetchall()
    # Cupón del vendedor por orden (fila SETTLEMENT de la tabla financiera, negativo): regla de TOTAL_DIFF
    # y cashback que MeLi paga al comprador (positivo), que la SO trae sumado al precio
    coupon_map, pack_coupon_map, cashback_map, pack_cashback_map = {}, {}, {}, {}
    if records:
        try:
            ids = [r['mkp_order_id'] for r in records]
            cursor_main.execute(f"""
                SELECT order_id, SUM(coupon_amount) AS coupon FROM somos_reyes.ml_financial_transactions_master
                WHERE transaction_type = 'SETTLEMENT' AND coupon_amount < 0
                  AND order_id IN ({','.join(['%s'] * len(ids))}) GROUP BY order_id
            """, tuple(ids))
            coupon_map = {str(r['order_id']): float(r['coupon']) for r in cursor_main.fetchall()}
            cashback_map = leer_cashback(cursor_main, ids)
            # Carritos: cupón de todas las órdenes del paquete, por orden del lote
            cursor_main.execute(f"""SELECT DISTINCT order_id, pack_id FROM somos_reyes.ml_order_update
                                    WHERE order_id IN ({','.join(['%s'] * len(ids))}) AND pack_id IS NOT NULL
                                      AND pack_id NOT IN ('', 'None')""", tuple(ids))
            pack_of = {str(r['order_id']): str(r['pack_id']) for r in cursor_main.fetchall()}
            if pack_of:
                packs = sorted(set(pack_of.values()))
                cursor_main.execute(f"""SELECT DISTINCT order_id, pack_id FROM somos_reyes.ml_order_update
                                        WHERE pack_id IN ({','.join(['%s'] * len(packs))})""", tuple(packs))
                members = {}
                for r in cursor_main.fetchall():
                    members.setdefault(str(r['pack_id']), set()).add(str(r['order_id']))
                all_orders = sorted({o for m in members.values() for o in m})
                cursor_main.execute(f"""SELECT order_id, SUM(coupon_amount) AS coupon FROM somos_reyes.ml_financial_transactions_master
                                        WHERE transaction_type = 'SETTLEMENT' AND coupon_amount < 0
                                          AND order_id IN ({','.join(['%s'] * len(all_orders))}) GROUP BY order_id""", tuple(all_orders))
                by_order = {str(r['order_id']): float(r['coupon']) for r in cursor_main.fetchall()}
                pack_coupon_map = {o: sum(by_order.get(m, 0.0) for m in members.get(p, ())) for o, p in pack_of.items()}
                by_order = leer_cashback(cursor_main, all_orders)
                pack_cashback_map = {o: sum(by_order.get(m, 0.0) for m in members.get(p, ())) for o, p in pack_of.items()}
        except Exception as e:
            log.warning(f"No se pudo leer el cupón del vendedor o el cashback: {e}")
    # ---------------------------------------------------------------------------------------

    if not records:
        cursor_main.close()
        db_main.close()
        if expired_orders:
            log.info(f"Expiradas {expired_orders} órdenes de ORDER_NOT_ODOO_YET a ORDER_NEVER_IN_ODOO (>10 días).")
        return 0

    # Registrar IDs que ya vienen como ERROR_BG u ORDER_NOT_ODOO_YET para no repetirlos en otro batch de esta corrida
    with retried_lock:
        for r in records:
            if r['status'] in ('ERROR_BG', 'ORDER_NOT_ODOO_YET'):
                retried_special_ids.add(r['id'])

    record_ids = tuple(r['id'] for r in records)
    format_strings = ','.join(['%s'] * len(record_ids))
    cursor_main.execute(f"UPDATE {BILLING_TABLE} SET status = 'PROCESSING' WHERE id IN ({format_strings})", record_ids)
    db_main.commit()
    cursor_main.close()
    db_main.close()

    # ── OPTIMIZACIÓN: Búsquedas en Lote (Batch Fetching) antes de los hilos ──
    mkp_orders = [r['mkp_order_id'] for r in records]

    # 1. Buscar todas las SO de golpe
    so_search = models.execute_kw(odoo_db, uid, odoo_pwd, 'sale.order', 'search_read',
                                  [[('channel_order_reference', 'in', mkp_orders)]],
                                  {'fields': ['id', 'name', 'partner_id', 'team_id', 'order_line', 'channel_order_reference']})

    so_map = {so['channel_order_reference']: so for so in so_search}

    # 2. Buscar todas las líneas de golpe
    # --- Antes se pedían TODOS los campos de sale.order.line (no
    # se pasaba 'fields'), lo que obliga a Odoo a leer/computar cada campo -- incluidos
    # posibles campos calculados de módulos custom -- para cada línea del lote. Se
    # limita a los 5 campos que el resto del script realmente usa. ---
    all_line_ids = [line_id for so in so_search for line_id in so.get('order_line', [])]
    lines_search = []
    if all_line_ids:
        lines_search = models.execute_kw(odoo_db, uid, odoo_pwd, 'sale.order.line', 'search_read',
                                         [[('id', 'in', all_line_ids)]],
                                         {'fields': ['id', 'display_type', 'product_id', 'product_uom_qty', 'price_unit', 'qty_invoiced']})
    lines_map = {line['id']: line for line in lines_search}

    # 3. Buscar facturas existentes de golpe (Anti-bucle)
    # --- Se agrega 'state' a los campos, para poder distinguir una
    # factura ya posteada de un borrador huérfano (ver process_single_invoice). ---
    so_names = [so['name'] for so in so_search]
    invoice_map = {}
    if so_names:
        existing_inv_search = models.execute_kw(odoo_db, uid, odoo_pwd, 'account.move', 'search_read',
                                          [[('invoice_origin', 'in', so_names),
                                            ('move_type', '=', 'out_invoice'),
                                            ('state', '!=', 'cancel')]],
                                          {'fields': ['id', 'name', 'invoice_origin', 'state', 'ref']})
        envio_ids = ids_facturas_envio(models, existing_inv_search)
        for inv in existing_inv_search:
            if inv['id'] in envio_ids:   # la del envío acordado (07 o a mano) no es la factura del producto
                continue
            # Con varias, manda la publicada: nunca se reanuda un borrador si la SO ya tiene su factura
            if invoice_map.get(inv['invoice_origin'], {}).get('state') != 'posted':
                invoice_map[inv['invoice_origin']] = inv

    # ------------------- Registros PARTNER en map --------------------------------------------------
    # Parseamos el XML de cada registro del lote UNA vez, aquí (es trabajo local, no
    # llamadas a Odoo, así que no penaliza el batch), y con eso armamos la lista de RFCs
    # distintos para buscarlos/crearlos en Odoo EN BLOQUE -- en vez de una búsqueda (y a
    # veces una creación) de res.partner POR CADA factura del lote, como hacía antes.
    xml_parsed_map = {}
    rfcs_needed = set()
    xml_parse_errors = 0

    for r in records:
        parsed = {
            'uso_cfdi': 'S01', 'forma_pago_code': '03', 'metodo_pago': 'PUE',
            'fecha_timbrado_str': False, 'rfc_receptor': False, 'nombre_receptor': False,
            'regimen_fiscal_receptor': False, 'cp_receptor': False
        }
        if r['xml_data']:
            try:
                decoded_xml = base64.b64decode(r['xml_data']).decode('utf-8')
                root = ET.fromstring(decoded_xml)
                ns = {'cfdi': 'http://www.sat.gob.mx/cfd/4', 'tfd': 'http://www.sat.gob.mx/TimbreFiscalDigital'}

                parsed['forma_pago_code'] = root.get('FormaPago', '03')
                parsed['serie'] = root.get('Serie') or ''
                parsed['folio'] = root.get('Folio') or ''
                parsed['metodo_pago'] = root.get('MetodoPago', 'PUE')
                parsed['total_xml'] = float(root.get('Total', 0.0))
                # Envío facturado por MeLi (concepto de transporte): importe sin IVA y su IVA
                ship_base, ship_tax = 0.0, 0.0
                for con in root.findall('cfdi:Conceptos/cfdi:Concepto', ns):
                    desc = (con.get('Descripcion') or '').lower()
                    if con.get('ClaveProdServ') in ENVIO_CLAVES_SAT or 'transporte' in desc or 'envío' in desc or 'envio' in desc:
                        ship_base += float(con.get('Importe', 0) or 0) - float(con.get('Descuento', 0) or 0)
                        for tr in con.findall('cfdi:Impuestos/cfdi:Traslados/cfdi:Traslado', ns):
                            ship_tax += float(tr.get('Importe', 0) or 0)
                parsed['ship_base'], parsed['ship_total'] = round(ship_base, 2), round(ship_base + ship_tax, 2)

                receptor = root.find('cfdi:Receptor', ns)
                if receptor is not None:
                    parsed['uso_cfdi'] = receptor.get('UsoCFDI', 'S01')
                    parsed['rfc_receptor'] = receptor.get('Rfc')
                    parsed['nombre_receptor'] = receptor.get('Nombre')
                    parsed['regimen_fiscal_receptor'] = receptor.get('RegimenFiscalReceptor')
                    parsed['cp_receptor'] = receptor.get('DomicilioFiscalReceptor')

                tfd = root.find('.//tfd:TimbreFiscalDigital', ns)
                if tfd is not None:
                    parsed['fecha_timbrado_str'] = tfd.get('FechaTimbrado')
            except Exception:
                # Se contabiliza y se reporta agregado; se usan los defaults
                xml_parse_errors += 1

        xml_parsed_map[r['id']] = parsed
        if parsed['rfc_receptor'] and parsed['rfc_receptor'] != 'XAXX010101000':
            rfcs_needed.add(parsed['rfc_receptor'])

    if xml_parse_errors:
        log.warning(f"{xml_parse_errors} XML(s) del lote no se pudieron parsear. Se usaron valores por defecto.")

    # Búsqueda en lote de partners existentes por RFC + creación de los faltantes
    # (secuencial, ANTES de lanzar los hilos, para no crear el mismo RFC dos veces)
    partner_map = {}
    partners_created = 0
    partners_failed = 0
    uncertain_rfcs = set()
    if rfcs_needed:
        partner_search = models.execute_kw(odoo_db, uid, odoo_pwd, 'res.partner', 'search_read',
                                            [[('vat', 'in', list(rfcs_needed))]], {'fields': ['id', 'vat']})
        partner_map = {p['vat']: p['id'] for p in partner_search}

        missing_rfcs = rfcs_needed - set(partner_map.keys())
        for rfc in missing_rfcs:
            sample = next(p for p in xml_parsed_map.values() if p['rfc_receptor'] == rfc)
            new_partner_vals = {
                'name': sample['nombre_receptor'] or f'Cliente {rfc}',
                'vat': rfc,
                'zip': sample['cp_receptor'],
                'l10n_mx_edi_fiscal_regime': sample['regimen_fiscal_receptor'],
                'country_id': mx_country_id,
                'company_type': 'person' if len(rfc) == 13 else 'company'
            }
            try:
                new_id = models.execute_kw(odoo_db, uid, odoo_pwd, 'res.partner', 'create', [new_partner_vals],
                                            {'context': {'tracking_disable': True}})
                partner_map[rfc] = new_id
                partners_created += 1
            except OdooWriteUncertain:
                # Se lee si el cliente quedó; si no se confirma, sus facturas esperan a la siguiente corrida (ERROR_BG)
                time.sleep(WRITE_RECHECK_SECONDS)
                try:
                    found = models.execute_kw(odoo_db, uid, odoo_pwd, 'res.partner', 'search', [[('vat', '=', rfc)]], {'limit': 1})
                except Exception:
                    found = []
                if found:
                    partner_map[rfc] = found[0]
                    partners_created += 1
                else:
                    uncertain_rfcs.add(rfc)
            except Exception as e:
                partners_failed += 1
                log.warning(f"No se pudo crear el cliente {rfc}. Error: {e}")
    # -----------------------------------------------------------------------------------------

    # Contexto enriquecido para los hilos
    context = {
        'odoo_url': ODOO_URL,
        'odoo_db': odoo_db, 'uid': uid, 'odoo_user': ODOO_USER, 'odoo_pwd': odoo_pwd,
        'acc_cxc_ml': acc_cxc_ml,
        'models': models,
        'so_map': so_map, 'lines_map': lines_map, 'invoice_map': invoice_map,
        'partner_map': partner_map, 'uncertain_rfcs': uncertain_rfcs, 'xml_parsed_map': xml_parsed_map,
        'payment_methods_cache': payment_methods_cache,
        'invoice_journal_id': invoice_journal_id,
        'envio_product_id': envio_product_id,
        'coupon_map': coupon_map,
        'pack_coupon_map': pack_coupon_map,
        'cashback_map': cashback_map,
        'pack_cashback_map': pack_cashback_map,
    }

    ready_to_post_list = []
    # Mantenemos 1 worker para no estresar el CPU de Odoo con el action_post simultáneo
    # Sin tqdm: el resultado de cada hilo se acumula y se reporta como resumen del lote.
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(process_single_invoice, rec, context) for rec in records]
        for f in concurrent.futures.as_completed(futures):
            try:
                res = f.result()
                if res and res.get('status') == 'READY_TO_POST':
                    ready_to_post_list.append(res)
            except Exception as ex:
                log.error(f"Error inesperado al recuperar resultado de hilo: {ex}")

    resumed_drafts = sum(1 for item in ready_to_post_list if item.get('resumed_draft'))

    # 3. OPTIMIZACIÓN EL ACTION_POST() Y MANEJO DE ERRORES POR LOTE
    if ready_to_post_list:
        post_result = post_invoices(models, [item['inv_id'] for item in ready_to_post_list])
        # ODOO_INVOICED a las publicadas; a cada una que no se publicó, su motivo (sin arrastrar al resto del lote)
        try:
            db_post = get_db_connection()
            cursor_post = db_post.cursor()
            for item in ready_to_post_list:
                failure = post_result[item['inv_id']]
                if failure is None:
                    cursor_post.execute(f"""
                        UPDATE {BILLING_TABLE}
                        SET status = 'ODOO_INVOICED', odoo_so_name = %s, processed_at = NOW(),
                            error_log = COALESCE(%s, error_log)
                        WHERE id = %s
                    """, (item['so_name'], item.get('envio_note'), item['record_id']))
                    continue
                status, reason = failure
                log.error(f"Factura sin publicar: orden {item['mkp_order']} ({item['so_name']}, borrador {item['inv_id']}) "
                          f"-> {status}: {reason[:300]}")
                # El borrador se conserva: la siguiente corrida lo reanuda (no se repite dentro de esta)
                cursor_post.execute(f"""
                    UPDATE {BILLING_TABLE}
                    SET status = %s, odoo_so_name = %s, error_log = %s,
                        retry_count_loader = IFNULL(retry_count_loader, 0) + %s, processed_at = NOW()
                    WHERE id = %s
                """, (status, item['so_name'], reason[:2000], 1 if status == 'ERROR' else 0, item['record_id']))
                with retried_lock:
                    retried_special_ids.add(item['record_id'])
            db_post.commit()
            cursor_post.close()
            db_post.close()
        except Exception as db_ex:
            log.error(f"Error guardando en BD el resultado de action_post(): {db_ex}")

    # --- Resumen de estados del lote ---
    try:
        db_summary = get_db_connection()
        cursor_summary = db_summary.cursor(dictionary=True)
        format_strings = ','.join(['%s'] * len(record_ids))
        cursor_summary.execute(f"""
            SELECT status, COUNT(*) as count
            FROM {BILLING_TABLE}
            WHERE id IN ({format_strings})
            GROUP BY status
        """, record_ids)
        summary = cursor_summary.fetchall()
        cursor_summary.close()
        db_summary.close()
        status_counts = {row['status']: row['count'] for row in summary}
        total = len(record_ids)
        success = status_counts.get('ODOO_INVOICED', 0)
        already = status_counts.get('ALREADY_ODOO_INVOICED', 0)
        error_bg = status_counts.get('ERROR_BG', 0)
        order_not = status_counts.get('ORDER_NOT_ODOO_YET', 0)
        total_diff = status_counts.get('TOTAL_DIFF', 0)
        error = status_counts.get('ERROR', 0)
        processing = status_counts.get('PROCESSING', 0)
        log.info(
            f"[{MKP_MARKETPLACE}] Resumen lote: Total={total}, Éxitos publicados={success}, Ya facturadas={already}, "
            f"ERROR_BG={error_bg}, ORDER_NOT_ODOO_YET={order_not}, TOTAL_DIFF={total_diff}, "
            f"ERROR={error}, PROCESSING={processing} | Borradores reanudados={resumed_drafts}, "
            f"Clientes nuevos={partners_created}, Clientes fallidos={partners_failed}, "
            f"Expiradas a ORDER_NEVER_IN_ODOO={expired_orders}, 502 acumulados={ERROR_502_COUNTER}"
        )
    except Exception as e:
        log.warning(f"No se pudo obtener resumen de estados del lote: {e}")

    # Aumentamos ligeramente el respiro para que el Garbage Collector de Odoo actúe
    time.sleep(SLEEP_BETWEEN_BATCHES)

    return len(records)


if __name__ == "__main__":
    log.info(f"=== Iniciando Inyección CONCURRENTE de Facturas ML a Odoo "
             f"| {STORE['seller_name']} ({STORE['seller_id']}) -> {MKP_MARKETPLACE}, CxC {ACCOUNT_CODE_CXC_ML} ===")
    validate_env()

    # IVA al cobro (209.01.001): FAIL-CLOSED. Si no se puede confirmar, no se factura.
    try:
        validar_impuesto(OdooModelProxy(ODOO_URL, ODOO_DB, ODOO_USER, ODOO_PASSWORD))
    except Exception as e:
        log.error(f"ABORTADO antes de facturar: {e}")
        raise SystemExit(1)

    # Al arrancar la ejecución, se limpia el set de IDs especiales reintentados
    with retried_lock:
        retried_special_ids.clear()

    # --- Limpieza de registros trabados de una corrida anterior ---
    reset_stuck_processing_records()
    reabrir_total_diff_cashback()

    try:
        empty_runs = 0
        batches = 0
        total_processed = 0
        while empty_runs < MAX_EMPTY_RUNS:
            processed_count = process_batch_concurrently()

            if processed_count == 0:
                empty_runs += 1
                time.sleep(SLEEP_SECONDS)
            else:
                empty_runs = 0
                batches += 1
                total_processed += processed_count

        log.info(
            f"=== Proceso de Inyección Finalizado (Sin registros pendientes) === "
            f"Lotes procesados={batches}, Registros tomados={total_processed}, "
            f"ERROR_502_COUNTER FINAL={ERROR_502_COUNTER}"
        )

    except Exception:
        log.exception("Error general durante la orquestación de la inyección.")
        raise SystemExit(1)
