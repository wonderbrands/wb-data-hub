"""
_mkp_common.py
--------------
Configuracion y conexiones compartidas del motor de facturacion de
marketplaces (TikTok, Coppel).

Es la misma idea que _amz_common.py: que el cambio de PRUEBAS a PRODUCCION
sea UNA variable en UN lugar. MKP_ENTORNO conmuta a la vez:

    * las tablas      finance.mkp_billing_staging  -> _prod
    * la base de Odoo ODOO_TEST_URL/ODOO_TEST_DB    -> produccion
    * el timbrado     apagado en staging
    * el candado      en 'staging' la URL tiene que ser de pruebas, y al reves

MKP elige el marketplace (TIKTOK | COPPEL). Lo que cambia entre uno y otro
(equipo, CxC, fuente de datos) vive en mkp_sources.py, igual que las tiendas
de Mercado Libre en ml_stores.py.

OdooModelProxy, OdooWriteUncertain y ejecutar_sin_retorno son copia literal
de _amz_common.py: son los blindajes del incidente del 26-jul-2026.
"""

import os
import sys
import json
import time as tm
import logging
import urllib.request
import xmlrpc.client
from datetime import datetime, timedelta, timezone
import mysql.connector
from dotenv import load_dotenv

# Busca el .env subiendo desde este archivo. En Kestra no hay .env: mandan
# las variables del flujo.
load_dotenv()

log = logging.getLogger(__name__)

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from mkp_sources import FUENTES


# =============================================================================
# EL INTERRUPTOR
# =============================================================================
ENTORNO = os.getenv('MKP_ENTORNO', 'staging').lower().strip()
if ENTORNO not in ('staging', 'prod'):
    raise Exception(f"MKP_ENTORNO invalido: '{ENTORNO}'. Usar 'staging' o 'prod'.")

TBL_BILLING = f'finance.mkp_billing_{ENTORNO}'
TBL_PAYMENTS = f'finance.mkp_payments_{ENTORNO}'

MKP = os.getenv('MKP', '').upper().strip()
if MKP not in FUENTES:
    raise Exception(f"MKP invalido: '{MKP}'. Opciones: {', '.join(FUENTES)}.")
FUENTE = FUENTES[MKP]
MARKETPLACE = FUENTE['marketplace']      # valor de la columna marketplace


# =============================================================================
# CONFIGURACION CONTABLE (comun a todos los marketplaces)
# =============================================================================
PARTNER_ID_PUBLICO_GENERAL = 13436       # XAXX010101000

# IVA (Finanzas, 7-dic, punto 1): el criterio de MeLi, Amazon y Walmart. IVA
# 16% exigible AL COBRO: al facturar va a la 209.01.001 IVA TRASLADADO NO
# COBRADO y Odoo lo pasa a la 208.01.001 al conciliar el cobro. En Odoo es el
# impuesto 14 ("16%"); el 38 de la primera prueba era exigible al facturar.
#
# PRECIO CON IVA INCLUIDO: TikTok y Coppel venden con IVA incluido y la factura
# tiene que dar EXACTAMENTE lo que pago el cliente (punto 1: "la factura de
# Coppel por exactamente total_price"). Con el IVA aparte no siempre se puede:
# 6,199.00 no sale con ninguna base de 2 decimales (5,343.97 -> 6,199.01;
# 5,343.96 -> 6,198.99). Por eso las lineas llevan el precio con IVA y un
# impuesto que es copia del 14 con "precio incluido": mismo IVA al cobro, misma
# 209.01.001. En produccion el flujo lo fija por id (MKP_TAX_ID_INCLUIDO=39,
# "IVA(16% incluido) VENTAS"); en pruebas se localiza por su configuracion. En
# los dos casos se validan sus propiedades y si no cuadran NO se factura.
TAX_ID_AL_COBRO = int(os.getenv('MKP_TAX_ID', '14'))
TAX_ID_INCLUIDO_ENV = os.getenv('MKP_TAX_ID_INCLUIDO', '').strip()
ACCOUNT_IVA_NO_COBRADO = '209.01.001'

# Control de integridad de la fuente (Finanzas, insumos): si el dato mas
# reciente de la tabla del marketplace es mas viejo que esto, no se factura y
# se avisa. Las tablas _master se cargan una vez al dia (~05:30) y traen las
# ordenes hasta la madrugada del dia anterior: lo normal son 24-42 h. 48 h
# deja pasar ese rezago y detiene una carga que no corrio.
MAX_HORAS_FUENTE = int(os.getenv('MKP_MAX_HORAS_FUENTE', '48'))

# Transitoria del costo: la factura la acredita y la salida de almacen (OUT)
# la debita. Igual que Amazon: se factura sin esperar el OUT.
ACCOUNT_MERC_NO_ENVIADA = os.getenv('MKP_ACCOUNT_MERC_NO_ENVIADA', '205.06.003').strip()

# Prefijo de idempotencia. DELIBERADAMENTE el mismo de facturacion_automatica_1a1.py
# y de 01_amz_billing.py: los procesos se ven entre si y ninguno factura lo
# que otro ya facturo.
IDEMPOTENCY_PREFIX = 'AUTOINV:'

UTC_local = -6   # CDMX. Mexico no aplica horario de verano desde 2022.


# =============================================================================
# ENTORNO DE ODOO
# =============================================================================
if ENTORNO == 'staging':
    ODOO_URL = (os.getenv('ODOO_TEST_URL') or '').strip()
    ODOO_DB = (os.getenv('ODOO_TEST_DB') or '').strip()
    ODOO_USER = os.getenv('ODOO_TEST_USER') or os.getenv('odoo_user_dataV18')
    ODOO_PWD = os.getenv('ODOO_TEST_PASSWORD') or os.getenv('odoo_password_dataV18')
else:
    ODOO_URL = (os.getenv('ODOO_URL') or os.getenv('odoo_urlV18') or '').strip()
    ODOO_DB = (os.getenv('ODOO_DB') or os.getenv('odoo_dbV18') or '').strip()
    ODOO_USER = os.getenv('ODOO_USER') or os.getenv('odoo_user_dataV18')
    ODOO_PWD = os.getenv('ODOO_PASSWORD') or os.getenv('odoo_password_dataV18')

DB_HOST = os.getenv('DB_HOST', 'localhost')
DB_USER = os.getenv('DB_USER', 'root')
DB_PASS = os.getenv('DB_PASSWORD', '')

SLACK_WEBHOOK = os.getenv('SLACK_WEBHOOK')
KESTRA_EXECUTION_ID = os.getenv('KESTRA_EXECUTION_ID', 'local')


def validar_entorno():
    """Candado: staging solo contra un Odoo de pruebas; prod nunca contra uno."""
    if not all([ODOO_URL, ODOO_DB, ODOO_USER, ODOO_PWD]):
        raise Exception(f"Faltan credenciales de Odoo para ENTORNO='{ENTORNO}'.")
    url = ODOO_URL.lower()
    parece_pruebas = ('test' in url) or ('.dev.odoo.com' in url)
    if ENTORNO == 'staging' and not parece_pruebas:
        raise Exception(f"ABORTADO: ENTORNO='staging' pero la URL '{ODOO_URL}' no "
                        f"parece de pruebas. Revisar ODOO_TEST_URL.")
    if ENTORNO == 'prod' and parece_pruebas:
        raise Exception(f"ABORTADO: ENTORNO='prod' pero la URL '{ODOO_URL}' parece "
                        f"de pruebas. Revisar ODOO_URL.")


def banner(titulo):
    log.info('=' * 82)
    log.info(titulo)
    log.info(f"Marketplace: {MARKETPLACE} | Entorno: {ENTORNO.upper()} | Odoo: {ODOO_DB}")
    log.info(f"Tabla: {TBL_BILLING}")
    log.info('=' * 82)


def notify_slack(text):
    prefijo = '' if ENTORNO == 'prod' else '[PRUEBAS] '
    if not SLACK_WEBHOOK:
        log.warning(f"[SLACK no configurado] {prefijo}{text}")
        return
    try:
        req = urllib.request.Request(
            SLACK_WEBHOOK,
            data=json.dumps({'text': prefijo + text}).encode('utf-8'),
            headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        log.error(f"No se pudo notificar a Slack: {e}")


def get_db_connection():
    return mysql.connector.connect(host=DB_HOST, user=DB_USER, password=DB_PASS,
                                   database='finance')


def ahora_cdmx():
    """Hora de CDMX sin depender de la zona del servidor (Kestra corre en UTC)."""
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=UTC_local)


def a_float(v):
    """Decimal / str / None -> float."""
    if v is None or v is False:
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# =============================================================================
# ODOO (copia de _amz_common.py)
# =============================================================================

class OdooWriteUncertain(Exception):
    """Una ESCRITURA en Odoo fallo por red: se desconoce si hubo commit. Nunca
    se reintenta a ciegas; se reconcilia leyendo."""


class TimeoutTransport(xmlrpc.client.SafeTransport):
    """Fuerza un timeout en XML-RPC para evitar procesos colgados."""

    def __init__(self, timeout=300, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn

    ultimo_uso = 0

    def request(self, host, handler, request_body, verbose=False):
        """xmlrpc repite la petición una vez si el servidor corta la conexión, aunque sea una escritura: un create
        podría quedar dos veces en Odoo. Aquí se envía una sola vez, y tras 20 s sin uso se abre conexión nueva."""
        if tm.monotonic() - self.ultimo_uso > 20:
            self.close()
        try:
            return self.single_request(host, handler, request_body, verbose)
        finally:
            self.ultimo_uso = tm.monotonic()


class OdooModelProxy:
    """Llamadas a Odoo con timeout, renovacion de sesion y reintento SOLO de
    lecturas. Reintentar una escritura tras un 502 puede generar una segunda
    factura (incidente del 26-jul-2026)."""

    READ_METHODS = ('search', 'search_read', 'read', 'search_count',
                    'read_group', 'fields_get')

    def __init__(self, timeout=300):
        self.timeout = timeout
        self._connect()

    def _connect(self):
        self.common = xmlrpc.client.ServerProxy(
            f'{ODOO_URL}/xmlrpc/2/common', transport=TimeoutTransport(self.timeout))
        self.uid = self.common.authenticate(ODOO_DB, ODOO_USER, ODOO_PWD, {})
        if not self.uid:
            raise Exception(f"No se pudo autenticar contra Odoo ({ODOO_DB}).")
        self.models = xmlrpc.client.ServerProxy(
            f'{ODOO_URL}/xmlrpc/2/object', transport=TimeoutTransport(self.timeout))

    def reauthenticate(self):
        log.info("Renovando sesion con Odoo...")
        self._connect()

    def execute_kw(self, model, method, args, kwargs=None, max_retries=3, delay=2):
        is_read = method in self.READ_METHODS
        for attempt in range(1, max_retries + 1):
            try:
                if kwargs is not None:
                    return self.models.execute_kw(ODOO_DB, self.uid, ODOO_PWD,
                                                  model, method, args, kwargs)
                return self.models.execute_kw(ODOO_DB, self.uid, ODOO_PWD,
                                              model, method, args)
            except xmlrpc.client.Fault as e:
                raise e          # error de negocio: Odoo hizo rollback
            except (xmlrpc.client.ProtocolError, TimeoutError, OSError) as e:
                if not is_read:
                    raise OdooWriteUncertain(f"{model}.{method}: {e}")
                log.warning(f"Red en lectura [{model}.{method}] {attempt}/{max_retries}: {e}")
                if attempt == max_retries:
                    raise e
                tm.sleep(delay * attempt)
                try:
                    self.reauthenticate()
                except Exception as auth_e:
                    log.warning(f"Fallo al reautenticar: {auth_e}")
            except Exception as e:
                if not is_read:
                    raise OdooWriteUncertain(f"{model}.{method}: {e}")
                if attempt == max_retries:
                    raise e
                tm.sleep(delay * attempt)


def get_account_id(odoo, code):
    acc = odoo.execute_kw('account.account', 'search', [[('code', '=', code)]], {'limit': 1})
    if not acc:
        raise Exception(f"No existe la cuenta contable {code} en {ODOO_DB}.")
    return acc[0]


def _es_iva_al_cobro(t):
    transitoria = (t.get('cash_basis_transition_account_id') or [None, ''])[1] or ''
    return (t['type_tax_use'] == 'sale' and a_float(t['amount']) == 16
            and t['tax_exigibility'] == 'on_payment'
            and transitoria.startswith(ACCOUNT_IVA_NO_COBRADO))


def resolver_impuesto(odoo):
    """Id del impuesto de las facturas: IVA 16% al cobro (209.01.001) con
    precio incluido. FAIL-CLOSED: si no existe o hay mas de uno, no se factura.
    En produccion el flujo lo fija por id (MKP_TAX_ID_INCLUIDO=39, "IVA(16% incluido)
    VENTAS"; Finanzas, 15-dic) y aqui se validan sus propiedades: venta, 16%, al
    cobro con la 209.01.001, precio incluido y sin afectar la base de otros impuestos."""
    campos = ['id', 'name', 'amount', 'type_tax_use', 'tax_exigibility',
              'cash_basis_transition_account_id', 'price_include', 'include_base_amount', 'active']
    base = odoo.execute_kw('account.tax', 'read', [[TAX_ID_AL_COBRO]], {'fields': campos})
    if not base or not _es_iva_al_cobro(base[0]):
        raise Exception(f"El impuesto {TAX_ID_AL_COBRO} no es IVA 16% de venta al cobro con "
                        f"transitoria {ACCOUNT_IVA_NO_COBRADO}. Revisar MKP_TAX_ID.")
    if TAX_ID_INCLUIDO_ENV:
        cand = odoo.execute_kw('account.tax', 'read', [[int(TAX_ID_INCLUIDO_ENV)]], {'fields': campos})
    else:
        cand = odoo.execute_kw('account.tax', 'search_read', [[
            ('type_tax_use', '=', 'sale'), ('amount', '=', 16),
            ('tax_exigibility', '=', 'on_payment')]], {'fields': campos})
    cand = [t for t in cand if t['active'] and t['price_include'] and not t.get('include_base_amount')
            and _es_iva_al_cobro(t)]
    if len(cand) != 1:
        raise Exception(
            f"Se necesita UN impuesto IVA 16% al cobro (209.01.001) con precio incluido "
            f"(copia del {TAX_ID_AL_COBRO}); hay {len(cand)} en {ODOO_DB}. Sin el, la factura no "
            f"puede dar exactamente lo que pago el cliente. Crearlo o fijar MKP_TAX_ID_INCLUIDO.")
    log.info(f"Impuesto de las facturas: {cand[0]['name']} (id {cand[0]['id']}), al cobro, "
             f"precio incluido.")
    return cand[0]['id']


def validar_frescura(db_conn, tabla, columna):
    """Control de integridad: la tabla del marketplace tiene que haberse
    actualizado en las ultimas MAX_HORAS_FUENTE horas. Devuelve el motivo si no."""
    cur = db_conn.cursor()
    cur.execute(f"SELECT MAX({columna}) FROM somos_reyes.{tabla}")
    ultima = cur.fetchone()[0]
    cur.close()
    if not ultima:
        return f"{tabla} vacia"
    horas = (datetime.now() - ultima).total_seconds() / 3600
    log.info(f"Frescura de {tabla}: ultima actualizacion {ultima} ({horas:.0f} h).")
    if horas > MAX_HORAS_FUENTE:
        return (f"{tabla} no se actualiza desde {ultima} ({horas:.0f} h > "
                f"{MAX_HORAS_FUENTE} h). No se factura con datos viejos.")
    return None


def ejecutar_sin_retorno(odoo, model, method, ids):
    """reconcile / remove_move_reconcile hacen su trabajo y fallan al responder
    ("cannot marshal None"). Ese Fault se toma como exito; quien llama
    confirma leyendo."""
    try:
        odoo.execute_kw(model, method, [ids])
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            raise
    return True
