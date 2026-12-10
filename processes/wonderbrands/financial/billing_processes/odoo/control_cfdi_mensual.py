"""
control_cfdi_mensual.py -- Control mensual de CFDI (Finanzas, Jero, 8-dic-2026,
hoja de ruta, puntos 6 y 8). SOLO LECTURA de Odoo 18 y de MySQL.

CONTROL 1. ESTADO SAT DE LOS CFDI DE TERCEROS
  Facturas y NC de Odoo publicadas con UUID que NO timbro Odoo: Mercado Libre
  (MELI, MLNC, MLOF, MLONC y las viejas en INV), Amazon Business (AMZB) y
  Walmart (WALM, WMNC y las del proceso manual en INV). Se reconocen porque
  tienen l10n_mx_edi_cfdi_uuid y no tienen documento EDI de Odoo
  (l10n_mx_edi_cfdi_state vacio).

  Odoo 18 NO las revisa: su cron de estado SAT solo recorre sus documentos EDI
  (l10n_mx_edi.document), que estas no tienen. En la copia del 7-dic las
  215,197 de 2026 tienen l10n_mx_edi_cfdi_sat_state vacio. Por eso
  22_alerta_sat_cancelado.py (que lee ese campo) no las ve, y amz_b2b_invoices
  no actualiza cancelaciones.

  Se consulta el servicio publico del SAT (el del QR, el mismo de
  _sat_descarga.consultar_estado), uno por UUID. Aqui va con una conexion
  HTTPS persistente por hilo (keep-alive) y timeout de 10 s: abriendo una
  conexion por consulta, ~10% tarda 21 s en fallar al conectar y el ritmo es
  0.4/s; con keep-alive son ~5/s por hilo y sin errores (prueba del 8-dic).
  Pide RFC emisor, RFC receptor y el total
  EXACTO del CFDI (con un centavo de diferencia responde "No Encontrado"). El
  total de Odoo puede diferir del CFDI (ML acepta +-$1.00), asi que se prueban
  en orden: lo que funciono la vez pasada, el total de la tabla de control
  (finance.mkp_billing_prod) o de amz_b2b_invoices, el total de Odoo, con el
  RFC del cliente y con XAXX010101000. Si nada funciona, se lee el XML adjunto
  en Odoo (si existe).

  Volumen: ~210,000 UUID en el ejercicio (enero-noviembre de 2026). Se
  consulta con CFDI_SAT_HILOS hilos, por lotes, con pausa entre lotes, y cada
  lote se guarda en el cache. Los que fallan por red se reintentan al final
  en una segunda pasada. Es REANUDABLE: lo consultado en los ultimos
  CFDI_SAT_RECONSULTAR_DIAS dias no se repite, y un CFDI cancelado no se vuelve
  a consultar. Si se acaba CFDI_SAT_MAX_MINUTOS, el reporte sale parcial (lo
  dice) y la siguiente corrida sigue donde se quedo.

  Alerta: CFDI cancelado ante el SAT con el asiento publicado. NUNCA se cancela
  nada: Finanzas lo aprueba y lo hace. Van tambien los "No Encontrado" (total o
  receptor que no cuadra con el CFDI, o un UUID que no existe) y, como
  referencia, los propios que Odoo ya marca cancelados (los de la alerta diaria
  22).

CONTROL 2. CFDI DUPLICADOS (TODOS LOS EQUIPOS)
  Por SO, con el criterio del barrido historico de Amazon (base v2, Jero
  7-dic): lo que cada documento factura de la SO sale de sus LINEAS ligadas a
  la SO (sale_line_ids), tambien dentro de una global. Una factura sin lineas
  ligadas entra por invoice_origin = SO exacto (portal). Vigente = publicado,
  con UUID y no cancelado ante el SAT; una factura revertida por NC sigue
  vigente: la NC la netea en la suma (generaliza netear_con_nc de 01).

    neto = facturas vigentes - NC vigentes        (de la SO)
    sobra = neto - total de la SO

  Con 2 o mas facturas vigentes y sobra > $1:
    GENERICO_Y_NOMINATIVO  una a XAXX010101000 y otra nominativa por el mismo
                           importe. Regla de Finanzas: sobrevive la nominativa,
                           nunca la generica.
    DUPLICADO              la sobra cubre al menos una factura completa. Se
                           conserva primero el CFDI de tercero, luego la
                           individual nuestra y al final la global.
    FACTURADO_DE_MAS       sobra parcial (no alcanza una factura entera).
  La accion sugerida dice que cancelar o a que global hacer NC parcial.

CONTROL 3. CFDI A PUBLICO EN GENERAL VIGENTE SIN IMPORTAR (Jero, 9-dic-2026)
  "Si un CFDI a Publico en General vigente quedara sin importar, tiene que
  aparecer en ese control." Lo emitio el marketplace, no esta en Odoo y el SAT
  lo da por vigente. Solo Amazon puede dejar uno: 01 ignora el generico si la
  orden trae un nominativo (sobrevive el nominativo) y espera 72 h antes de
  vincular un generico solo. Fuente: somos_reyes.amz_b2b_invoices (todos los
  CFDI que emite Amazon), fecha del CFDI dentro del periodo.
    GENERICO_VIGENTE_CON_NOMINATIVO  Amazon tiene que cancelar el generico.
    GENERICO_SIN_IMPORTAR            la orden solo tiene el generico.
  Walmart (Fenix) solo emite nominativos, y Mercado Libre refactura
  sustituyendo (relacion 04): los dos CFDI quedan en Odoo y los ven los
  controles 1 y 2.

SALIDA (en CFDI_SALIDA, por defecto esta carpeta):
  control_cfdi.xlsx              Resumen + una hoja por control y canal
  email_body_control_cfdi.html   cuerpo del correo
  (sin openpyxl: una carpeta control_cfdi_csv/ con un CSV por hoja)

CACHE DEL SAT (CFDI_CACHE)
  'mysql' -> tabla finance.cfdi_sat_estado (la usa Kestra). Si no existe, el
             script se detiene. DDL al final de este docstring; la crea Sergio.
  ruta    -> un CSV local (pruebas). Por defecto: cfdi_sat_cache.csv en
             CFDI_SALIDA. Un CSV de una corrida en la copia de pruebas sirve
             para la de produccion: el estado SAT es el mismo.

ENTORNO: AMZ_ENTORNO (patron de _amz_common): 'staging' = copia de Odoo de
pruebas, 'prod' = produccion. Las lecturas de produccion las corre Sergio.

  $env:AMZ_ENTORNO='prod'
  ..\\..\\..\\..\\.venv\\Scripts\\python.exe control_cfdi_mensual.py

Variables (todas opcionales):
  CFDI_DESDE / CFDI_HASTA   AAAA-MM-DD, HASTA exclusivo. Por defecto: del 1-ene
                            del ejercicio del mes cerrado al dia 1 del mes en
                            curso (en enero, todo el ejercicio anterior).
  CFDI_CONTROL_SAT=1, CFDI_CONTROL_DUP=1, CFDI_CONTROL_GEN=1   apagar uno con 0
  CFDI_SAT_HILOS=4  CFDI_SAT_LOTE=1000  CFDI_SAT_PAUSA_SEG=1
  CFDI_SAT_RECONSULTAR_DIAS=20  CFDI_SAT_MAX_MINUTOS=420  CFDI_SAT_MAX_XML=1000
  CFDI_SAT_MAX_CONSULTAS=0 (0 = sin limite; para pruebas)

DDL del cache (MySQL, una vez):
  CREATE TABLE finance.cfdi_sat_estado (
    uuid               varchar(36)  NOT NULL PRIMARY KEY,
    estado             varchar(20)  NOT NULL,   -- Vigente | Cancelado | No Encontrado | ERROR
    codigo             varchar(150) NULL,
    es_cancelable      varchar(60)  NULL,
    estatus_cancelacion varchar(60) NULL,
    rfc_receptor       varchar(13)  NULL,       -- con el que respondio el SAT
    total              decimal(14,2) NULL,      -- idem
    consultado_at      datetime     NOT NULL,
    KEY idx_estado (estado)
  );
"""
import os
import sys
import csv
import html
import time
import base64
import logging
import re
import threading
import http.client
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from xml.sax.saxutils import escape

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('control_cfdi_mensual')

_dir = os.path.dirname(os.path.abspath(__file__))
_p = os.path.join(os.path.dirname(_dir), 'amazon')
if _p not in sys.path:
    sys.path.append(_p)

from _amz_common import (ENTORNO, ODOO_DB, OdooModelProxy, validar_entorno, a_float,
                         get_db_connection, notify_slack)

TOL = 1.00
RFC_GENERICO = 'XAXX010101000'
RFC_EXTRANJERO = 'XEXX010101000'


def env_int(nombre, defecto):
    v = os.getenv(nombre, '').strip()
    return int(v) if v else defecto


SALIDA = os.getenv('CFDI_SALIDA', _dir)
CONTROL_SAT = os.getenv('CFDI_CONTROL_SAT', '1') != '0'
CONTROL_DUP = os.getenv('CFDI_CONTROL_DUP', '1') != '0'
CONTROL_GEN = os.getenv('CFDI_CONTROL_GEN', '1') != '0'
SAT_HILOS = env_int('CFDI_SAT_HILOS', 4)
SAT_LOTE = env_int('CFDI_SAT_LOTE', 1000)
SAT_PAUSA = float(os.getenv('CFDI_SAT_PAUSA_SEG', '1') or 1)
SAT_RECONSULTAR_DIAS = env_int('CFDI_SAT_RECONSULTAR_DIAS', 20)
SAT_MAX_MINUTOS = env_int('CFDI_SAT_MAX_MINUTOS', 420)
SAT_MAX_XML = env_int('CFDI_SAT_MAX_XML', 1000)
SAT_MAX_CONSULTAS = env_int('CFDI_SAT_MAX_CONSULTAS', 0)
CACHE = os.getenv('CFDI_CACHE', '').strip() or os.path.join(SALIDA, 'cfdi_sat_cache.csv')
TBL_CACHE = 'finance.cfdi_sat_estado'
PAGINA = 5000

# Diarios de los CFDI de terceros (ml_stores.py, _wm_common, 01 de Amazon)
DIARIOS_TERCEROS = {'AMZB': 'Amazon', 'MELI': 'Mercado Libre', 'MLNC': 'Mercado Libre',
                    'MLOF': 'ML Oficiales', 'MLONC': 'ML Oficiales',
                    'WALM': 'Walmart', 'WMNC': 'Walmart'}


# =============================================================================
# PERIODO
# =============================================================================

def periodo():
    """(desde, hasta) como texto; hasta exclusivo. Por defecto el ejercicio
    acumulado al cierre del mes anterior."""
    hoy = date.today()
    hasta = os.getenv('CFDI_HASTA', '').strip() or hoy.replace(day=1).isoformat()
    ultimo = date.fromisoformat(hasta) - timedelta(days=1)
    desde = os.getenv('CFDI_DESDE', '').strip() or ultimo.replace(month=1, day=1).isoformat()
    return desde, hasta


# =============================================================================
# LECTURA DE ODOO (solo search_read / read / fields_get)
# =============================================================================

def leer_paginado(odoo, modelo, dominio, campos, etiqueta):
    """search_read por paginas de id ascendente (sin offset)."""
    filas, ultimo = [], 0
    while True:
        pag = odoo.execute_kw(modelo, 'search_read', [dominio + [('id', '>', ultimo)]],
                              {'fields': campos, 'order': 'id asc', 'limit': PAGINA})
        if not pag:
            break
        filas += pag
        ultimo = pag[-1]['id']
        if len(filas) % (PAGINA * 10) == 0:
            log.info(f"  {etiqueta}: {len(filas):,}")
        if len(pag) < PAGINA:
            break
    log.info(f"  {etiqueta}: {len(filas):,}")
    return filas


def m2o(v, i=1):
    return v[i] if v else ('' if i else None)


def leer_documentos(odoo, desde, hasta):
    """Facturas y NC de cliente publicadas o canceladas del periodo, con lo
    necesario para los dos controles."""
    hay = odoo.execute_kw('account.move', 'fields_get', [], {'attributes': ['type']})
    for c in ('l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_state', 'l10n_mx_edi_cfdi_sat_state'):
        if c not in hay:
            raise Exception(f"account.move no tiene {c} en {ODOO_DB}.")
    campos = ['name', 'move_type', 'state', 'date', 'invoice_date', 'amount_total', 'partner_id',
              'commercial_partner_id', 'journal_id', 'team_id', 'invoice_origin', 'ref',
              'payment_state', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_state',
              'l10n_mx_edi_cfdi_sat_state']
    dominio = [('move_type', 'in', ['out_invoice', 'out_refund']), ('state', '=', 'posted'),
               ('date', '>=', desde), ('date', '<', hasta)]
    docs = leer_paginado(odoo, 'account.move', dominio, campos, 'documentos publicados')

    diarios = {j['id']: j['code'] for j in odoo.execute_kw(
        'account.journal', 'search_read', [[('type', '=', 'sale')]], {'fields': ['code']})}
    socios = sorted({d['commercial_partner_id'][0] for d in docs if d['commercial_partner_id']})
    rfc = {}
    for i in range(0, len(socios), PAGINA):
        for p in odoo.execute_kw('res.partner', 'read', [socios[i:i + PAGINA]], {'fields': ['vat']}):
            rfc[p['id']] = (p['vat'] or '').strip().upper()

    # Un UUID compartido por varios asientos = CFDI global de Odoo 18
    por_uuid = Counter((d['l10n_mx_edi_cfdi_uuid'] or '').split('@')[0].strip().upper()
                       for d in docs if d['l10n_mx_edi_cfdi_uuid'])
    for d in docs:
        # 245 facturas del proceso manual de Walmart (jul-2026) traen el UUID
        # con un sufijo '@3000000000XX0': se quita para consultar y comparar.
        d['uuid'] = (d['l10n_mx_edi_cfdi_uuid'] or '').split('@')[0].strip().upper()
        d['diario'] = diarios.get(m2o(d['journal_id'], 0), m2o(d['journal_id']))
        d['equipo'] = m2o(d['team_id']) or ''
        d['rfc_receptor'] = rfc.get(m2o(d['commercial_partner_id'], 0), '')
        d['tercero'] = bool(d['uuid']) and not d['l10n_mx_edi_cfdi_state']
        d['canal'] = canal(d)
        d['tipo'] = 'NC' if d['move_type'] == 'out_refund' else 'Factura'
        d['global_uuid'] = por_uuid.get(d['uuid'], 0) > 1 or d['l10n_mx_edi_cfdi_state'] == 'global_sent'
        d['generico'] = (d['rfc_receptor'] in ('', RFC_GENERICO) or d['global_uuid'])
    return docs


def canal(d):
    eq = (d['equipo'] or '').lower()
    for clave, nombre in (('amazon', 'Amazon'), ('mercadolibreoficiales', 'ML Oficiales'),
                          ('mercadolibre', 'Mercado Libre'), ('walmart', 'Walmart')):
        if clave in eq.replace(' ', '').replace('_', ''):
            return nombre
    if d['diario'] in DIARIOS_TERCEROS:
        return DIARIOS_TERCEROS[d['diario']]
    return (d['equipo'] or 'Sin equipo').replace('Team_', '')


# =============================================================================
# CONTROL 1. ESTADO SAT
# =============================================================================

def totales_mysql():
    """UUID -> (total, rfc_receptor o None) de las fuentes de los CFDI de
    terceros. Solo lectura; no toca xml_data (es pesado).

    El receptor de ML sale del raw_json (el XML parseado: Comprobante ->
    _children, uno con _tag 'Receptor'). Hace falta: ~105k de ~213k CFDI de
    ML son nominativos y en Odoo tienen el partner "Publico en General" (la
    consulta al SAT con XAXX010101000 da "No Encontrado"). Tarda ~10 min."""
    conn = get_db_connection()
    cur = conn.cursor()
    mapa = {}
    rec = "JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$._children[{i}]._{c}'))"
    receptor = 'CASE ' + ' '.join(
        f"WHEN {rec.format(i=i, c='tag')} = 'Receptor' THEN {rec.format(i=i, c='attrs.Rfc')}"
        for i in (1, 2, 0)) + ' END'
    cur.execute(f"""SELECT UPPER(TRIM(cfdi_uuid)), total_amount,
                           CASE WHEN marketplace LIKE 'MERCADO_LIBRE%' THEN {receptor} END
                    FROM finance.mkp_billing_prod
                    WHERE cfdi_uuid IS NOT NULL AND cfdi_uuid <> '' AND total_amount IS NOT NULL""")
    for u, t, r in cur.fetchall():
        mapa[u] = (a_float(t), (r or '').strip().upper() or None)
    n_billing = len(mapa)
    cur.execute("""SELECT UPPER(TRIM(uuid)), total, UPPER(TRIM(receiver_rfc))
                   FROM somos_reyes.amz_b2b_invoices WHERE uuid IS NOT NULL AND uuid <> ''""")
    for u, t, r in cur.fetchall():
        mapa[u] = (a_float(t), r or None)
    cur.close()
    conn.close()
    log.info(f"Totales de CFDI en MySQL: {n_billing:,} de mkp_billing_prod, "
             f"{len(mapa) - n_billing:,} mas de amz_b2b_invoices")
    return mapa


# --- cache -------------------------------------------------------------------

CAMPOS_CACHE = ['uuid', 'estado', 'codigo', 'es_cancelable', 'estatus_cancelacion',
                'rfc_receptor', 'total', 'consultado_at']


def cache_es_mysql():
    return CACHE.lower() == 'mysql'


def cargar_cache():
    datos = {}
    if cache_es_mysql():
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute(f"SELECT {', '.join(CAMPOS_CACHE)} FROM {TBL_CACHE}")
        for f in cur.fetchall():
            f['consultado_at'] = str(f['consultado_at'])
            datos[f['uuid']] = f
        cur.close()
        conn.close()
    elif os.path.exists(CACHE):
        with open(CACHE, newline='', encoding='utf-8') as fh:
            for f in csv.DictReader(fh):
                datos[f['uuid']] = f   # la ultima fila de un UUID gana
    log.info(f"Cache SAT ({'MySQL ' + TBL_CACHE if cache_es_mysql() else CACHE}): {len(datos):,} UUID")
    return datos


def guardar_cache(resultados):
    if not resultados:
        return
    if cache_es_mysql():
        conn = get_db_connection()
        cur = conn.cursor()
        cur.executemany(
            f"""INSERT INTO {TBL_CACHE} ({', '.join(CAMPOS_CACHE)})
                VALUES ({', '.join(['%s'] * len(CAMPOS_CACHE))})
                ON DUPLICATE KEY UPDATE estado=VALUES(estado), codigo=VALUES(codigo),
                  es_cancelable=VALUES(es_cancelable), estatus_cancelacion=VALUES(estatus_cancelacion),
                  rfc_receptor=VALUES(rfc_receptor), total=VALUES(total),
                  consultado_at=VALUES(consultado_at)""",
            [[r.get(c) for c in CAMPOS_CACHE] for r in resultados])
        conn.commit()
        cur.close()
        conn.close()
        return
    nuevo = not os.path.exists(CACHE)
    with open(CACHE, 'a', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=CAMPOS_CACHE, extrasaction='ignore')
        if nuevo:
            w.writeheader()
        w.writerows(resultados)


def pendiente(previo, ahora):
    """True si hay que consultar (de nuevo) este UUID."""
    if not previo:
        return True
    if previo['estado'] == 'Cancelado':
        return False          # una cancelacion es definitiva
    if previo['estado'] != 'Vigente':
        return True           # No Encontrado / ERROR: se reintenta
    consultado = datetime.fromisoformat(str(previo['consultado_at'])[:19])
    return ahora - consultado > timedelta(days=SAT_RECONSULTAR_DIAS)


def candidatos(d, previo, fuente):
    """(rfc_receptor, total) a probar, en orden y sin repetir."""
    lista = []
    if previo and previo.get('rfc_receptor') and previo.get('total') not in (None, ''):
        lista.append((previo['rfc_receptor'], a_float(previo['total'])))
    t_odoo = round(a_float(d['amount_total']), 2)
    t_src, r_src = fuente if fuente else (None, None)
    receptores = [r for r in (r_src, d['rfc_receptor'] or None, RFC_GENERICO) if r]
    totales = [t for t in (t_src, t_odoo) if t is not None]
    for r in receptores:
        for t in totales:
            lista.append((r, round(t, 2)))
    vistos, salida = set(), []
    for c in lista:
        if c not in vistos:
            vistos.add(c)
            salida.append(c)
    return salida


SAT_HOST = 'consultaqr.facturaelectronica.sat.gob.mx'
SAT_RUTA = '/ConsultaCFDIService.svc'
SAT_ACCION = 'http://tempuri.org/IConsultaCFDIService/Consulta'
_hilo = threading.local()


def estado_sat(emisor, rr, tt, uuid):
    """Una consulta al servicio publico, con la conexion persistente del hilo.
    Devuelve {'estado', 'codigo', 'es_cancelable', 'estatus_cancelacion'};
    lanza si la red falla dos veces seguidas."""
    expresion = f"?re={emisor}&rr={rr}&tt={float(tt):.6f}&id={uuid}"
    sobre = ('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
             '<Consulta xmlns="http://tempuri.org/"><expresionImpresa>' + escape(expresion) +
             '</expresionImpresa></Consulta></s:Body></s:Envelope>').encode('utf-8')
    error = None
    for _ in range(2):
        try:
            if getattr(_hilo, 'conn', None) is None:
                _hilo.conn = http.client.HTTPSConnection(SAT_HOST, timeout=10)
            _hilo.conn.request('POST', SAT_RUTA, sobre, {'Content-Type': 'text/xml; charset=utf-8',
                                                         'SOAPAction': SAT_ACCION})
            resp = _hilo.conn.getresponse()
            texto = resp.read().decode('utf-8', 'replace')
            campos = dict(re.findall(
                r'<a:(CodigoEstatus|Estado|EsCancelable|EstatusCancelacion)>([^<]*)<', texto))
            if 'Estado' not in campos:
                raise Exception(f"HTTP {resp.status} sin Estado")
            return {'estado': campos['Estado'], 'codigo': campos.get('CodigoEstatus'),
                    'es_cancelable': campos.get('EsCancelable'),
                    'estatus_cancelacion': campos.get('EstatusCancelacion')}
        except Exception as e:
            error = e
            try:
                _hilo.conn.close()
            except Exception:
                pass
            _hilo.conn = None
    raise Exception(f"SAT sin respuesta: {str(error)[:120]}")


def consultar(uuid, emisor, cands):
    """Prueba los candidatos hasta que el SAT reconozca el CFDI. Un error de
    red corta: el UUID queda en ERROR y se reintenta despues."""
    ultimo = None
    for rr, tt in cands:
        try:
            est = estado_sat(emisor, rr, tt, uuid)
        except Exception as e:
            return {'estado': 'ERROR', 'codigo': str(e)[:150]}
        if est['estado'] != 'No Encontrado':
            return dict(est, rfc_receptor=rr, total=tt)
        ultimo = dict(est)
    return ultimo or {'estado': 'ERROR', 'codigo': 'sin candidatos'}


def fila_cache(uuid, r):
    return {'uuid': uuid, 'estado': r.get('estado') or 'ERROR', 'codigo': (r.get('codigo') or '')[:150],
            'es_cancelable': (r.get('es_cancelable') or '')[:60],
            'estatus_cancelacion': (r.get('estatus_cancelacion') or '')[:60],
            'rfc_receptor': r.get('rfc_receptor'), 'total': r.get('total'),
            'consultado_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}


def leer_xml_adjunto(odoo, move_id):
    """(rfc_receptor, total) del XML adjunto en Odoo, o None."""
    adj = odoo.execute_kw('ir.attachment', 'search_read',
                          [[('res_model', '=', 'account.move'), ('res_id', '=', move_id),
                            ('name', 'ilike', '.xml')]],
                          {'fields': ['datas'], 'limit': 1, 'order': 'id desc'})
    if not adj or not adj[0].get('datas'):
        return None
    xml = base64.b64decode(adj[0]['datas']).decode('utf-8', 'replace')
    rr = re.search(r'<cfdi:Receptor[^>]*\sRfc="([^"]+)"', xml)
    tt = re.search(r'<cfdi:Comprobante[^>]*\sTotal="([^"]+)"', xml)
    if not rr or not tt:
        return None
    return rr.group(1).upper(), round(float(tt.group(1)), 2)


def consultar_lista(uuids, terceros, cache, fuente, emisor, inicio, etiqueta):
    """Consulta por lotes con SAT_HILOS hilos; guarda cada lote en el cache.
    Devuelve (cuantos se consultaron, motivo del corte o '')."""
    hechos, lotes_malos = 0, 0
    with ThreadPoolExecutor(max_workers=SAT_HILOS) as pool:
        for i in range(0, len(uuids), SAT_LOTE):
            lote = uuids[i:i + SAT_LOTE]
            tareas = [(u, emisor, candidatos(terceros[u], cache.get(u), fuente.get(u))) for u in lote]
            res = list(pool.map(lambda t: consultar(*t), tareas))
            filas = [fila_cache(u, r) for u, r in zip(lote, res)]
            guardar_cache(filas)
            for f in filas:
                cache[f['uuid']] = f
            hechos += len(lote)
            minutos = (time.time() - inicio) / 60
            log.info(f"  {etiqueta}: {hechos:,}/{len(uuids):,} en {minutos:.1f} min "
                     f"({Counter(f['estado'] for f in filas).most_common()})")
            if sum(1 for f in filas if f['estado'] == 'ERROR') > len(lote) / 2:
                lotes_malos += 1
                if lotes_malos >= 3:
                    return hechos, (f"el SAT no respondio a mas de la mitad de 3 lotes seguidos "
                                    f"({hechos:,} consultados)")
                log.warning("  Mas de la mitad del lote sin respuesta del SAT: pausa de 120 s")
                time.sleep(120)
            else:
                lotes_malos = 0
            if minutos > SAT_MAX_MINUTOS:
                return hechos, f"se acabo el tiempo ({SAT_MAX_MINUTOS} min, {hechos:,} consultados)"
            time.sleep(SAT_PAUSA)
    return hechos, ''


def control_sat(odoo, docs, emisor):
    """Consulta el SAT para los CFDI de terceros. Devuelve (estado por UUID,
    estadisticas)."""
    terceros = {}
    for d in docs:
        if d['tercero'] and d['uuid'] not in terceros:
            terceros[d['uuid']] = d
    log.info(f"CFDI de terceros en el periodo: {len(terceros):,} UUID "
             f"({Counter(d['diario'] for d in terceros.values()).most_common()})")
    cache = cargar_cache()
    fuente = totales_mysql()
    ahora = datetime.now()
    pend = [u for u in terceros if pendiente(cache.get(u), ahora)]
    log.info(f"Por consultar en el SAT: {len(pend):,} de {len(terceros):,} "
             f"(los demas estan en el cache: cancelados o vigentes de menos de "
             f"{SAT_RECONSULTAR_DIAS} dias)")
    if SAT_MAX_CONSULTAS:
        pend = pend[:SAT_MAX_CONSULTAS]
        log.info(f"  Tope de prueba CFDI_SAT_MAX_CONSULTAS: {len(pend):,}")

    inicio = time.time()
    hechos, cortado = consultar_lista(pend, terceros, cache, fuente, emisor, inicio, 'SAT')
    errores = [u for u in pend[:hechos] if cache[u]['estado'] == 'ERROR']
    if errores and not cortado:
        log.info(f"Segunda pasada: {len(errores):,} sin respuesta del SAT")
        time.sleep(30)
        _, cortado = consultar_lista(errores, terceros, cache, fuente, emisor, inicio, 'SAT 2a')

    # No Encontrado con todos los candidatos: el XML adjunto en Odoo dice el
    # receptor y el total exactos (ML los adjunta; Amazon Business no).
    no_enc = [u for u in pend[:hechos] if cache[u]['estado'] == 'No Encontrado'][:SAT_MAX_XML]
    if no_enc and not cortado:
        log.info(f"No Encontrado: {len(no_enc):,}. Se prueba con el XML adjunto en Odoo")
        filas = []
        for u in no_enc:
            try:
                par = leer_xml_adjunto(odoo, terceros[u]['id'])
            except Exception as e:
                log.warning(f"  {u}: no se pudo leer el XML ({str(e)[:100]})")
                continue
            if par:
                r = consultar(u, emisor, [par])
                if r['estado'] not in ('No Encontrado', 'ERROR'):
                    filas.append(fila_cache(u, r))
        guardar_cache(filas)
        for f in filas:
            cache[f['uuid']] = f
        log.info(f"  Resueltos con el XML: {len(filas):,}")

    faltan = sum(1 for u in terceros if (cache.get(u) or {}).get('estado') in (None, 'ERROR'))
    stats = {'terceros': len(terceros), 'consultados_hoy': hechos, 'sin_consultar': faltan,
             'cortado': cortado,
             'estados': Counter((cache.get(u) or {}).get('estado', 'Sin consultar') for u in terceros)}
    return cache, stats


def filas_sat(docs, cache):
    """Filas del reporte SAT: terceros cancelados / no encontrados / sin
    consultar, y propios que Odoo ya marca cancelados (referencia)."""
    filas = []
    for d in docs:
        if d['tercero']:
            c = cache.get(d['uuid']) or {}
            estado = c.get('estado') or 'Sin consultar'
            # Vigente solo interesa con solicitud de cancelacion "En proceso";
            # "Solicitud rechazada" (el receptor la rechazo) sigue vigente sin pendiente.
            if estado == 'Vigente' and 'proceso' not in (c.get('estatus_cancelacion') or '').lower():
                continue
            motivo = {'Cancelado': 'CANCELADO_SAT_ASIENTO_PUBLICADO',
                      'Vigente': 'CANCELACION_EN_PROCESO',
                      'No Encontrado': 'NO_ENCONTRADO_EN_SAT'}.get(estado, 'SIN_RESPUESTA_SAT')
            accion = {'CANCELADO_SAT_ASIENTO_PUBLICADO':
                      'Finanzas: aprobar y cancelar el asiento en Odoo (no se hace automatico)',
                      'CANCELACION_EN_PROCESO':
                      'Hay una solicitud de cancelacion pendiente de aceptar: seguimiento',
                      'NO_ENCONTRADO_EN_SAT':
                      'Revisar el UUID, el receptor y el total contra el XML',
                      'SIN_RESPUESTA_SAT': 'Se consulta en la siguiente corrida'}[motivo]
            if motivo == 'CANCELADO_SAT_ASIENTO_PUBLICADO' and d['canal'].startswith('Mercado Libre'):
                # Validado dic-2026 (857 de 859): ML sustituye el CFDI (relacion 04,
                # mismo total, casi siempre a RFC nominativo) cuando el comprador pide
                # factura, y el miner 01 se quedo con el original. La venta sigue viva.
                accion = ('ML lo sustituyo (relacion 04): registrar en esta factura el CFDI '
                          'vigente de ML; no cancelar el asiento sin revisar')
        elif d['l10n_mx_edi_cfdi_sat_state'] == 'cancelled':
            c, estado = {}, 'Cancelado (Odoo)'
            motivo = 'CANCELADO_SAT_PROPIO'
            accion = 'Ya sale en la alerta diaria (22): cancelar el asiento en Odoo'
        else:
            continue
        filas.append({
            'motivo': motivo, 'canal': d['canal'], 'equipo': d['equipo'], 'diario': d['diario'],
            'documento': d['name'], 'tipo': d['tipo'], 'fecha': d['date'],
            'total_odoo': round(a_float(d['amount_total']), 2), 'uuid': d['uuid'],
            'rfc_receptor_odoo': d['rfc_receptor'], 'origen': d['invoice_origin'] or '',
            'estado_sat': estado, 'estatus_cancelacion': c.get('estatus_cancelacion') or '',
            'detalle_sat': c.get('codigo') or '', 'consultado': c.get('consultado_at') or '',
            'accion': accion})
    return filas


# =============================================================================
# CONTROL 2. DUPLICADOS
# =============================================================================

def vigente(d, cache):
    if not d['uuid']:
        return False
    if d['l10n_mx_edi_cfdi_state'] in ('cancel', 'global_cancel'):
        return False
    if d['tercero']:
        return (cache.get(d['uuid']) or {}).get('estado') != 'Cancelado'
    return d['l10n_mx_edi_cfdi_sat_state'] != 'cancelled'


def importes_por_so(odoo, docs, desde, hasta):
    """{move_id: {SO: importe}} por las lineas ligadas a la SO. Las facturas
    sin lineas ligadas entran por invoice_origin = SO exacto."""
    lineas = leer_paginado(
        odoo, 'account.move.line',
        [('parent_state', '=', 'posted'), ('move_id.move_type', 'in', ['out_invoice', 'out_refund']),
         ('date', '>=', desde), ('date', '<', hasta), ('sale_line_ids', '!=', False)],
        ['move_id', 'price_total', 'sale_line_ids'], 'lineas de factura ligadas a SO')
    ids_linea = sorted({x for l in lineas for x in l['sale_line_ids']})
    so_de_linea = {}
    for i in range(0, len(ids_linea), PAGINA):
        for s in odoo.execute_kw('sale.order.line', 'read', [ids_linea[i:i + PAGINA]],
                                 {'fields': ['order_id']}):
            so_de_linea[s['id']] = m2o(s['order_id'])
        if (i // PAGINA) % 20 == 0:
            log.info(f"  lineas de SO: {min(i + PAGINA, len(ids_linea)):,}/{len(ids_linea):,}")
    por_mov = defaultdict(dict)
    for l in lineas:
        so = next((so_de_linea[x] for x in l['sale_line_ids'] if so_de_linea.get(x)), None)
        if so:
            d = por_mov[l['move_id'][0]]
            d[so] = round(d.get(so, 0.0) + (l['price_total'] or 0.0), 2)
    # NC: price_total viene positivo en la linea; el signo lo da el tipo
    sueltas = 0
    for d in docs:
        if d['id'] not in por_mov:
            o = (d['invoice_origin'] or '').strip()
            if o and ',' not in o and ' ' not in o:
                por_mov[d['id']] = {o: round(a_float(d['amount_total']), 2)}
                d['por_origen'] = True
                sueltas += 1
    log.info(f"Documentos con importe por SO: {len(por_mov):,} ({sueltas:,} solo por origen)")
    return por_mov


def es_global(d):
    return d['n_so'] > 1 or d['global_uuid']


def prioridad(f):
    """Cual se conserva: CFDI de tercero > individual nominativa > individual
    generica > global (Finanzas: sobrevive el nominativo, nunca el generico)."""
    if f['tercero']:
        return (0, f['date'])
    if es_global(f):
        return (3, f['date'])
    return (2 if f['generico'] else 1, f['date'])


def netear(fact, ncs):
    """Como netear_con_nc de 01: cada NC del mismo importe que una factura la
    neutraliza (primero una generica, luego la mas vieja). Devuelve (facturas
    netas, NC que no netearon ninguna factura completa)."""
    netas, libres = list(fact), []
    for nc in ncs:
        orden = sorted(netas, key=lambda x: (not x[0]['generico'], x[0]['date']))
        par = next((f for f in orden if abs(f[1] - nc[1]) <= 0.05), None)
        if par:
            netas.remove(par)
        else:
            libres.append(nc)
    return netas, libres


def control_duplicados(odoo, docs, cache, desde, hasta):
    por_mov = importes_por_so(odoo, docs, desde, hasta)
    by_id = {d['id']: d for d in docs}
    for d in docs:
        d['n_so'] = len(por_mov.get(d['id'], {}))
        # En un CFDI de tercero manda el receptor que confirmo el SAT: hay
        # facturas de ML nominativas con el partner "Publico en General".
        rr = (cache.get(d['uuid']) or {}).get('rfc_receptor') if d['tercero'] else None
        if rr:
            d['rfc_receptor'] = rr
            d['generico'] = rr == RFC_GENERICO or d['global_uuid']
    por_so = defaultdict(list)
    for mid, sos in por_mov.items():
        d = by_id.get(mid)
        if not d or not vigente(d, cache):
            continue
        for so, imp in sos.items():
            por_so[so].append((d, imp))

    candidatas = {so: lst for so, lst in por_so.items()
                  if sum(1 for d, _ in lst if d['tipo'] == 'Factura') >= 2}
    log.info(f"SO con 2 o mas facturas vigentes: {len(candidatas):,}")
    nombres = sorted(candidatas)
    sos = {}
    for i in range(0, len(nombres), 1000):
        for s in odoo.execute_kw('sale.order', 'search_read', [[('name', 'in', nombres[i:i + 1000])]],
                                 {'fields': ['name', 'state', 'amount_total', 'team_id',
                                             'invoice_status', 'client_order_ref']}):
            sos[s['name']] = s

    filas = []
    for so, lst in candidatas.items():
        s = sos.get(so)
        if not s:
            continue
        fact = [(d, imp) for d, imp in lst if d['tipo'] == 'Factura']
        ncs = [(d, imp) for d, imp in lst if d['tipo'] == 'NC']
        suma_f = round(sum(imp for _, imp in fact), 2)
        suma_nc = round(sum(imp for _, imp in ncs), 2)
        neto = round(suma_f - suma_nc, 2)
        total_so = round(a_float(s['amount_total']), 2)
        sobra = round(neto - total_so, 2)
        # Refacturacion del portal (generica + NC + nominativa): la NC netea
        # la generica y queda una sola factura viva.
        netas, libres = netear(fact, ncs)
        if sobra <= TOL or len(netas) < 2:
            continue      # facturas parciales o refacturacion neteada por NC

        gen = [(d, imp) for d, imp in netas if d['generico']]
        nom = [(d, imp) for d, imp in netas if not d['generico']]
        par = next(((g, n) for g in gen for n in nom if abs(g[1] - n[1]) <= TOL), None)
        if par and sobra >= par[0][1] - TOL:
            motivo = 'GENERICO_Y_NOMINATIVO'
            sobran = [par[0]]
            conservar = [x for x in netas if x[0]['id'] != par[0][0]['id']]
        else:
            meta = total_so + sum(imp for _, imp in libres)
            conservar, sobran, acum = [], [], 0.0
            for d, imp in sorted(netas, key=lambda x: prioridad(x[0])):
                if acum + imp <= meta + TOL:
                    conservar.append((d, imp))
                    acum += imp
                else:
                    sobran.append((d, imp))
            completo = sobran and sobra >= min(imp for _, imp in sobran) - TOL
            motivo = 'DUPLICADO' if completo else 'FACTURADO_DE_MAS'
        pasos = []
        for d, imp in sobran:
            otra = next((c for c, _ in conservar if not c['generico'] and not d['generico']
                         and c['rfc_receptor'] != d['rfc_receptor']), None)
            if motivo == 'FACTURADO_DE_MAS':
                pasos.append(f"NC parcial a la global {d['name']} por ${sobra:,.2f}" if es_global(d)
                             else f"revisar {d['name']} (sobran ${sobra:,.2f})")
            elif d['tercero']:
                pasos.append(f"revisar CFDI de tercero {d['name']}")
            elif otra:
                pasos.append(f"Finanzas decide entre {otra['name']} y {d['name']} "
                             f"(RFC distintos); cancelar una")
            elif es_global(d):
                pasos.append(f"NC parcial a la global {d['name']} por ${imp:,.2f}")
            else:
                pasos.append(f"cancelar {d['name']}")

        def doc(x):
            d, imp = x
            sat_odoo = d['l10n_mx_edi_cfdi_sat_state']
            extra = ''.join([', tercero' if d['tercero'] else '', ', global' if es_global(d) else '',
                             f", SAT Odoo {sat_odoo}" if sat_odoo and sat_odoo != 'valid' else ''])
            return f"{d['name']} ({'generica' if d['generico'] else d['rfc_receptor']}{extra}, ${imp:,.2f})"
        equipo = m2o(s['team_id']) or (fact[0][0]['equipo'] if fact else '')
        filas.append({
            'motivo': motivo, 'canal': canal({'equipo': equipo, 'diario': fact[0][0]['diario']}),
            'equipo': equipo, 'so': so, 'orden_marketplace': s.get('client_order_ref') or '',
            'estado_so': s['state'], 'total_so': total_so, 'facturas_vigentes': len(fact),
            'facturado': suma_f, 'nc_vigentes': len(ncs), 'nc_importe': suma_nc, 'neto_fiscal': neto,
            'sobra': sobra, 'fecha_ultima': max(d['date'] for d, _ in fact),
            'facturas': '; '.join(doc(x) for x in fact),
            'ncs': '; '.join(doc(x) for x in ncs),
            'conservar': ', '.join(d['name'] for d, _ in conservar) or '-',
            'accion': '; '.join(pasos)})
    filas.sort(key=lambda f: (f['canal'], f['motivo'], -f['sobra']))
    return filas


# =============================================================================
# SALIDA
# =============================================================================

# =============================================================================
# CONTROL 3. CFDI A PUBLICO EN GENERAL VIGENTE SIN IMPORTAR
# =============================================================================

def control_genericos(docs, cache, emisor, desde, hasta):
    """CFDI genericos que emitio Amazon, que no estan en Odoo y que el SAT da
    por vigentes (ver CONTROL 3 en el docstring). Consulta el SAT solo para
    los que no esten en el cache (o esten vencidos) y los guarda ahi."""
    en_odoo = {d['uuid'] for d in docs if d['uuid']}
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    cur.execute("""SELECT order_id, series, invoice, UPPER(TRIM(uuid)) AS uuid, total, date
                   FROM somos_reyes.amz_b2b_invoices
                   WHERE receipt_type = 'I' AND UPPER(TRIM(receiver_rfc)) = %s
                     AND status <> 'CANCELED' AND date >= %s AND date < %s""",
                (RFC_GENERICO, str(desde), str(hasta)))
    gens = [g for g in cur.fetchall() if g['uuid'] and g['uuid'] not in en_odoo]
    nominativos = defaultdict(list)
    if gens:
        ordenes = sorted({g['order_id'] for g in gens})
        cur.execute(f"""SELECT order_id, series, invoice, UPPER(TRIM(uuid)) AS uuid
                        FROM somos_reyes.amz_b2b_invoices
                        WHERE receipt_type = 'I' AND UPPER(TRIM(receiver_rfc)) <> %s
                          AND status <> 'CANCELED'
                          AND order_id IN ({', '.join(['%s'] * len(ordenes))})""",
                    [RFC_GENERICO] + ordenes)
        for n in cur.fetchall():
            nominativos[n['order_id']].append(n)
    cur.close()
    conn.close()

    ahora = datetime.now()
    pend = [g for g in gens if pendiente(cache.get(g['uuid']), ahora)]
    nuevas = [fila_cache(g['uuid'], consultar(g['uuid'], emisor,
                                              [(RFC_GENERICO, round(a_float(g['total']), 2))]))
              for g in pend]
    guardar_cache(nuevas)
    for f in nuevas:
        cache[f['uuid']] = f
    log.info(f"Control 3: {len(gens):,} CFDI genericos de Amazon sin importar en Odoo "
             f"({len(pend):,} consultados hoy en el SAT)")

    filas = []
    for g in gens:
        est = (cache.get(g['uuid']) or {}).get('estado', 'Sin consultar')
        if est == 'Cancelado':
            continue
        noms = nominativos.get(g['order_id'], [])
        if noms:
            motivo = 'GENERICO_VIGENTE_CON_NOMINATIVO'
            accion = 'Pedir a Amazon que cancele el generico: sobrevive el nominativo'
        else:
            motivo = 'GENERICO_SIN_IMPORTAR'
            accion = 'La orden solo tiene el generico: 01 lo vincula pasadas 72 h; si no, revisar la orden'
        filas.append({'canal': 'Amazon', 'motivo': motivo, 'orden': g['order_id'],
                      'cfdi': f"{g['series'] or ''}-{g['invoice'] or ''}".strip('-'),
                      'uuid': g['uuid'], 'fecha': str(g['date'])[:10],
                      'total': round(a_float(g['total']), 2), 'estado_sat': est,
                      'nominativos': ', '.join(f"{n['series'] or ''}-{n['invoice'] or ''}".strip('-')
                                               for n in noms),
                      'nominativo_en_odoo': ('Si' if any(n['uuid'] in en_odoo for n in noms) else 'No')
                      if noms else '',
                      'accion': accion})
    return filas


def nombre_hoja(texto, usados):
    base = re.sub(r'[\[\]:*?/\\]', '', texto)[:31]
    nombre, n = base, 2
    while nombre in usados:
        nombre = f"{base[:28]}_{n}"
        n += 1
    usados.add(nombre)
    return nombre


def escribir_reporte(hojas):
    """hojas: lista de (nombre, filas). xlsx si hay openpyxl; si no, CSV."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:
        carpeta = os.path.join(SALIDA, 'control_cfdi_csv')
        os.makedirs(carpeta, exist_ok=True)
        for nombre, filas in hojas:
            if filas:
                with open(os.path.join(carpeta, f"{nombre}.csv"), 'w', newline='', encoding='utf-8-sig') as fh:
                    w = csv.DictWriter(fh, fieldnames=list(filas[0]))
                    w.writeheader()
                    w.writerows(filas)
        log.warning(f"Sin openpyxl: reporte en CSV en {carpeta}")
        return carpeta
    wb = Workbook()
    wb.remove(wb.active)
    usados = set()
    for nombre, filas in hojas:
        ws = wb.create_sheet(nombre_hoja(nombre, usados))
        if not filas:
            ws.append(['Sin casos'])
            continue
        cols = list(filas[0])
        ws.append(cols)
        for c in ws[1]:
            c.font = Font(bold=True)
        for f in filas:
            ws.append([f.get(c) for c in cols])
        ws.freeze_panes = 'A2'
        for i, c in enumerate(cols, 1):
            ancho = max([len(str(c))] + [len(str(f.get(c) or '')) for f in filas[:300]])
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(ancho + 2, 10), 60)
    ruta = os.path.join(SALIDA, 'control_cfdi.xlsx')
    wb.save(ruta)
    return ruta


def tabla_html(encabezado, renglones):
    th = ''.join(f"<th>{html.escape(str(h))}</th>" for h in encabezado)
    tr = ''.join('<tr>' + ''.join(
        f"<td{' align=right' if isinstance(v, (int, float)) else ''}>"
        f"{html.escape(f'{v:,.2f}' if isinstance(v, float) else f'{v:,}' if isinstance(v, int) else str(v))}</td>"
        for v in r) + '</tr>' for r in renglones)
    return ('<table border="1" cellpadding="4" cellspacing="0" style="border-collapse:collapse;'
            f'font-family:Arial;font-size:12px"><tr style="background:#eee">{th}</tr>{tr}</table>')


def main():
    validar_entorno()
    desde, hasta = periodo()
    log.info(f"Control mensual de CFDI | {ENTORNO} | Odoo {ODOO_DB} | {desde} a {hasta} (exclusivo)")
    odoo = OdooModelProxy(timeout=600)
    emisor = (odoo.execute_kw('res.company', 'search_read', [[]], {'fields': ['vat'], 'limit': 1})[0]['vat']
              or '').upper()
    docs = leer_documentos(odoo, desde, hasta)
    terceros = [d for d in docs if d['tercero']]
    log.info(f"Documentos publicados: {len(docs):,}; de terceros: {len(terceros):,}; "
             f"sin UUID: {sum(1 for d in docs if not d['uuid']):,}")

    cache, st_sat = ({}, None)
    if CONTROL_SAT:
        cache, st_sat = control_sat(odoo, docs, emisor)
    else:
        cache = cargar_cache()
    sat_filas = filas_sat(docs, cache) if CONTROL_SAT else []
    dup_filas = control_duplicados(odoo, docs, cache, desde, hasta) if CONTROL_DUP else []
    gen_filas = control_genericos(docs, cache, emisor, desde, hasta) if CONTROL_GEN else []

    # --- Resumen -------------------------------------------------------------
    resumen = []
    if st_sat:
        resumen.append({'control': 'SAT terceros', 'canal': 'Todos', 'motivo': 'CFDI de terceros en el periodo',
                        'casos': st_sat['terceros'], 'importe': ''})
        for e, n in st_sat['estados'].most_common():
            resumen.append({'control': 'SAT terceros', 'canal': 'Todos', 'motivo': f"Estado SAT: {e}",
                            'casos': n, 'importe': ''})
        if st_sat['cortado']:
            resumen.append({'control': 'SAT terceros', 'canal': 'Todos',
                            'motivo': f"REPORTE PARCIAL: {st_sat['cortado']}", 'casos': st_sat['sin_consultar'],
                            'importe': ''})
    for (ctl, filas, campo) in (('SAT', sat_filas, 'total_odoo'), ('Duplicados', dup_filas, 'sobra'),
                                ('PG sin importar', gen_filas, 'total')):
        agg = defaultdict(lambda: [0, 0.0])
        for f in filas:
            a = agg[(f['canal'], f['motivo'])]
            a[0] += 1
            a[1] += f[campo]
        for (c, m), (n, imp) in sorted(agg.items()):
            resumen.append({'control': ctl, 'canal': c, 'motivo': m, 'casos': n, 'importe': round(imp, 2)})
    resumen.append({'control': 'Info', 'canal': '', 'motivo':
                    f"Odoo {ODOO_DB}, documentos con fecha contable del {desde} al {hasta} (exclusivo); "
                    f"generado {datetime.now():%Y-%m-%d %H:%M}", 'casos': len(docs), 'importe': ''})

    hojas = [('Resumen', resumen)]
    for c in sorted({f['canal'] for f in sat_filas}):
        hojas.append((f"SAT {c}", [f for f in sat_filas if f['canal'] == c]))
    for c in sorted({f['canal'] for f in dup_filas}):
        hojas.append((f"Dup {c}", [f for f in dup_filas if f['canal'] == c]))
    if CONTROL_GEN:
        hojas.append(('PG sin importar', gen_filas))
    ruta = escribir_reporte(hojas)
    log.info(f"Reporte: {ruta}")

    # --- Correo y Slack ------------------------------------------------------
    alerta = [f for f in sat_filas if f['motivo'] == 'CANCELADO_SAT_ASIENTO_PUBLICADO']
    ren_res = [(r['control'], r['canal'], r['motivo'], r['casos'], r['importe'] if r['importe'] != '' else '')
               for r in resumen if r['control'] != 'Info']
    cuerpo = f"""
<p>Control mensual de CFDI (Odoo 18, documentos del {desde} al {hasta} exclusivo).</p>
<p><b>1. CFDI de terceros cancelados ante el SAT con el asiento publicado: {len(alerta)}</b>
(Mercado Libre, Amazon Business y Walmart; Odoo no consulta el SAT para estos CFDI).
No se cancela nada automáticamente: Finanzas aprueba y cancela el asiento.</p>
{tabla_html(['Documento', 'Canal', 'Fecha', 'Total', 'UUID', 'Estatus cancelación'],
            [(f['documento'], f['canal'], f['fecha'], f['total_odoo'], f['uuid'], f['estatus_cancelacion'])
             for f in alerta[:40]]) if alerta else ''}
{'<p>(Se muestran 40; el resto está en el adjunto.)</p>' if len(alerta) > 40 else ''}
<p><b>2. Duplicados por SO: {len(dup_filas)}</b> (detalle y acción sugerida en el adjunto, una hoja por canal).</p>
<p><b>3. CFDI a Público en General vigentes sin importar a Odoo: {len(gen_filas)}</b>
(los emite Amazon; sobrevive el nominativo. Hoja "PG sin importar").</p>
<p><b>Resumen</b></p>
{tabla_html(['Control', 'Canal', 'Motivo', 'Casos', 'Importe'], ren_res)}
{'<p><b>Reporte parcial:</b> ' + html.escape(st_sat['cortado']) + '. La siguiente corrida continúa.</p>'
 if st_sat and st_sat['cortado'] else ''}
<p>Saludos,<br><b>Data team</b></p>
"""
    with open(os.path.join(SALIDA, 'email_body_control_cfdi.html'), 'w', encoding='utf-8') as fh:
        fh.write(cuerpo)
    notify_slack(f":clipboard: *Control mensual de CFDI* ({desde} a {hasta}): "
                 f"{len(alerta)} CFDI de terceros cancelados en el SAT con asiento publicado; "
                 f"{len(dup_filas)} SO con CFDI duplicado o de más; "
                 f"{len(gen_filas)} CFDI a Público en General vigentes sin importar."
                 + (f" _Parcial: {st_sat['cortado']}_" if st_sat and st_sat['cortado'] else ''))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
