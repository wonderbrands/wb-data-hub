"""
02_mkp_carga_pagos_coppel.py
----------------------------
CARGA DEL REPORTE DE PAGO DE COPPEL -> somos_reyes.coppel_payment_report

Coppel no tiene API de liquidaciones. Finanzas recibe por WhatsApp, despues de
cada corte (dias 1, 8, 16 y 24), un Excel "REPORTE DE PAGO" con una fila por
pedido y corte. Este script lo carga a MySQL para que el miner de cobros
(03_mkp_miner_cobros.py, MKP=COPPEL) lo lea como cualquier otra fuente.

De donde sale el archivo:
    COPPEL_PAGOS_ARCHIVO   ruta local a un .xlsx (respaldo manual, pruebas)
    sin archivo            los .xlsx / hojas de Google de la carpeta de Drive
                           COPPEL_PAGOS_DRIVE_FOLDER modificados en los ultimos
                           COPPEL_PAGOS_DRIVE_DIAS dias que no se hayan cargado
                           (se revisa a diario; cada archivo se carga una vez,
                           marca en finance.mkp_sync_watermarks con
                           sweep_name COPPEL_PAGOS:<id>). Cuenta de servicio en
                           GOOGLE_CREDS_JSON (JSON en linea o ruta). Se usa la
                           API REST de Drive con AuthorizedSession porque
                           googleapiclient no esta en la imagen de Kestra.

El .xlsx se lee con la biblioteca estandar (zipfile + xml): openpyxl no esta en
la imagen ni en el venv, y un .xlsx es un zip de XML. Solo se lee la primera
hoja (o la que se llame "Reporte de pago").

Columnas del reporte (se ubican por el nombre del encabezado, sin acentos):
    FECHA CORTE, PEDIDO, IMP CONTADO, RETENCION 3%, RETENCION ISR,
    RETENCION IVA, DEV. RETENCION, TOTAL A PAGAR, COMISION, COBRO DE GUIA,
    PENALIZACION, TOTAL A COBRAR, COMENTARIOS

Tipos de fila (columna `tipo`):
    VENTA              IMP CONTADO > 0. TOTAL A PAGAR = IMP - ISR - IVA.
                       La comision NO se descuenta en la fila: se acumula en
                       TOTAL A COBRAR y se cobra en un corte posterior.
    DEVOLUCION         "Devolucion/Reembolso": IMP negativo; Coppel devuelve
                       la comision en la misma fila (TOTAL = IMP - COMISION).
    DEV_RETENCION      IMP en cero y DEV. RETENCION positiva: devolucion de la
                       retencion del 3% (esquema anterior).
    EXCEDENTE_RET3     "Pago excedente de dev de retencion del 3%": Coppel
                       recupera lo que devolvio de mas (negativo).
    DEUDA_COMISIONES   "Deuda comisiones y guias": descuento de la comision,
                       guias y penalizaciones de uno o varios cortes.
    AJUSTE             cualquier otra fila con importe (se reporta).
Las filas en cero (repiten pedidos de cortes anteriores) no se cargan.

Idempotencia: UNIQUE (fecha_corte, pedido, tipo, seq). seq numera las filas
repetidas del mismo pedido, tipo y corte en el orden del archivo. Recargar el
mismo reporte, o uno que se traslape (oct-nov y luego nov-dic), actualiza las
filas en lugar de duplicarlas.

Al final imprime por corte la suma de TOTAL A PAGAR: es el deposito esperado
de Coppel, el numero que Finanzas cruza contra el estado de cuenta.

Variables:
    COPPEL_PAGOS_ARCHIVO, COPPEL_PAGOS_DRIVE_FOLDER, COPPEL_PAGOS_DRIVE_DIAS,
    GOOGLE_CREDS_JSON, DB_HOST/DB_USER/DB_PASSWORD
    MKP_COBROS_DRY_RUN=0  escribe en MySQL. Por defecto solo lee y valida
    MKP_ENTORNO=prod      sin esto NUNCA escribe: la tabla es la real, no hay
                          una de pruebas
    MKP_COPPEL_PREVIO     cuando no escribe, archivo donde deja lo leido para
                          que 03 y 04 en seco vean el corte nuevo

Un archivo que no es un reporte de Coppel se ignora con aviso; uno que si lo es
y no se puede leer se reporta y hace fallar la corrida AL FINAL, despues de
cargar los demas.

ARCHIVO CORREGIDO. Si Finanzas reemplaza un reporte con el mismo nombre, los
renglones que ya no vienen se retiran en la misma transaccion, junto con su cobro
si todavia no se aplico (RETIRADO). Si ya se aplico no se toca y se avisa. Si
pudo aplicarse (ERROR, COBRO_INCIERTO, PERIODO_CERRADO) pasa a COBRO_REVISAR: ni se
retira ni se aplica. Si no coincide ningun renglon, o desaparece mas del 10%, no
se carga nada: parece otro reporte.
"""

import os
import re
import sys
import json
import zipfile
import logging
import unicodedata
import xml.etree.ElementTree as ET
from io import BytesIO
from datetime import date, datetime, timedelta, timezone
from collections import OrderedDict, defaultdict

os.environ.setdefault('MKP', 'COPPEL')
_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _mkp_common import ENTORNO, TBL_PAYMENTS, get_db_connection, notify_slack
from _mkp_cobros import (COPPEL_PREVIO, DRY_RUN, SIN_ESCRITURA, ST_ALREADY_PAID, ST_COBRO_REVISAR,
                         ST_DEVOLUCION, ST_ERROR, ST_INCIERTO, ST_PAGO_DOBLE, ST_PERIODO, ST_PROCESSING,
                         ST_RETIRADO, id_coppel, memo_de)

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

TABLA = 'somos_reyes.coppel_payment_report'
ARCHIVO = (os.getenv('COPPEL_PAGOS_ARCHIVO') or '').strip()
DRIVE_FOLDER = (os.getenv('COPPEL_PAGOS_DRIVE_FOLDER') or '14P2mEK3twJAko5Ralz3WTr3YmhAK8OhK').strip()
DRIVE_DIAS = int(os.getenv('COPPEL_PAGOS_DRIVE_DIAS', '60'))
ESCRIBE = ENTORNO == 'prod' and not DRY_RUN
MAX_RETIRADAS = 0.10       # del archivo: mas que eso no es una correccion

TBL_MARCAS = 'finance.mkp_sync_watermarks'
MARCA_PREFIJO = 'COPPEL_PAGOS:'

MIME_XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
MIME_SHEET = 'application/vnd.google-apps.spreadsheet'

# encabezado normalizado -> columna de la tabla
COLUMNAS = OrderedDict([
    ('FECHA CORTE', 'fecha_corte'), ('PEDIDO', 'pedido'), ('IMP CONTADO', 'imp_contado'),
    ('RETENCION 3%', 'retencion_3'), ('RETENCION ISR', 'retencion_isr'),
    ('RETENCION IVA', 'retencion_iva'), ('DEV. RETENCION', 'dev_retencion'),
    ('TOTAL A PAGAR', 'total_a_pagar'), ('COMISION', 'comision'),
    ('COBRO DE GUIA', 'cobro_guia'), ('PENALIZACION', 'penalizacion'),
    ('TOTAL A COBRAR', 'total_a_cobrar'), ('COMENTARIOS', 'comentarios'),
])
IMPORTES = [c for c in COLUMNAS.values() if c not in ('fecha_corte', 'pedido', 'comentarios')]

# La tabla ya existe (dic-2026). Se deja como referencia; el flujo no la crea.
DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLA} (
    id INT NOT NULL AUTO_INCREMENT,
    fecha_corte DATE NOT NULL,
    pedido VARCHAR(60) NOT NULL,
    tipo VARCHAR(20) NOT NULL,
    seq SMALLINT NOT NULL DEFAULT 1,
    imp_contado DECIMAL(12,2), retencion_3 DECIMAL(12,2), retencion_isr DECIMAL(12,2),
    retencion_iva DECIMAL(12,2), dev_retencion DECIMAL(12,2), total_a_pagar DECIMAL(12,2),
    comision DECIMAL(12,2), cobro_guia DECIMAL(12,2), penalizacion DECIMAL(12,2),
    total_a_cobrar DECIMAL(12,2),
    comentarios VARCHAR(255),
    archivo VARCHAR(255),
    cargado_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_fila (fecha_corte, pedido, tipo, seq),
    KEY idx_pedido (pedido)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


# =============================================================================
# LECTURA DEL XLSX (biblioteca estandar)
# =============================================================================
NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
      'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}


class ArchivoAjeno(Exception):
    """No es un reporte de pago de Coppel."""


def _col(ref):
    n = 0
    for ch in re.match(r'[A-Z]+', ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def leer_xlsx(contenido):
    """Filas (listas de texto) de la hoja 'Reporte de pago' o de la primera."""
    z = zipfile.ZipFile(BytesIO(contenido))
    compartidas = []
    if 'xl/sharedStrings.xml' in z.namelist():
        for si in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('m:si', NS):
            compartidas.append(''.join(t.text or '' for t in si.iter('{%s}t' % NS['m'])))
    libro = ET.fromstring(z.read('xl/workbook.xml'))
    rels = {r.get('Id'): r.get('Target') for r in ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))}
    hojas = list(libro.find('m:sheets', NS))
    hoja = next((h for h in hojas if normalizar(h.get('name')) == 'REPORTE DE PAGO'), hojas[0])
    destino = rels[hoja.get('{%s}id' % NS['r'])].lstrip('/')
    ruta = destino if destino.startswith('xl/') else 'xl/' + destino
    filas = []
    for row in ET.fromstring(z.read(ruta)).iter('{%s}row' % NS['m']):
        valores = {}
        for c in row.findall('m:c', NS):
            v, t = c.find('m:v', NS), c.get('t')
            if t == 'inlineStr':
                val = ''.join(x.text or '' for x in c.iter('{%s}t' % NS['m']))
            elif v is None:
                val = ''
            elif t == 's':
                val = compartidas[int(v.text)]
            else:
                val = v.text or ''
            valores[_col(c.get('r'))] = val
        if valores:
            filas.append([valores.get(i, '') for i in range(max(valores) + 1)])
    return filas


def normalizar(texto):
    sin_acentos = unicodedata.normalize('NFKD', str(texto or '')).encode('ascii', 'ignore').decode()
    return re.sub(r'\s+', ' ', sin_acentos).strip().upper()


def a_fecha(valor):
    """Serial de Excel (46296) o texto (2026-10-01, 01/10/2026)."""
    valor = str(valor or '').strip()
    if not valor:
        return None
    try:
        return date(1899, 12, 30) + timedelta(days=int(float(valor)))
    except ValueError:
        pass
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(valor, fmt).date()
        except ValueError:
            pass
    return None


def a_num(valor):
    texto = str(valor or '').replace('$', '').replace(',', '').strip()
    if texto in ('', '-'):
        return 0.0
    negativo = texto.startswith('(') and texto.endswith(')')      # formato contable
    try:
        numero = round(float(texto.strip('()')), 2)
    except ValueError:
        raise Exception(f"importe ilegible: '{valor}'")           # nunca se toma como cero
    return -numero if negativo else numero


def clasificar(f):
    comentario = normalizar(f['comentarios'])
    if all(f[c] == 0 for c in IMPORTES):
        return None
    if 'DEUDA' in normalizar(f['pedido']) or 'DEUDA' in comentario:
        return 'DEUDA_COMISIONES'
    if f['imp_contado'] < 0 or (f['imp_contado'] and 'DEVOLUCION' in comentario):
        return 'DEVOLUCION'
    if 'EXCEDENTE' in comentario:
        return 'EXCEDENTE_RET3'
    if f['imp_contado'] > 0:
        return 'VENTA'
    if f['dev_retencion'] != 0:
        return 'DEV_RETENCION'
    return 'AJUSTE'


def interpretar(filas, nombre):
    """Filas del archivo -> registros con tipo y seq. Aborta si falta una columna."""
    inicio = next((i for i, f in enumerate(filas[:20])
                   if 'PEDIDO' in [normalizar(x) for x in f]), None)
    if inicio is None:
        raise ArchivoAjeno(f"{nombre}: no tiene la columna PEDIDO.")
    encabezado = [normalizar(x) for x in filas[inicio]]
    faltan = [h for h in COLUMNAS if h not in encabezado]
    if faltan:
        raise Exception(f"{nombre}: faltan columnas {faltan}. Encabezado: {encabezado}")
    pos = {COLUMNAS[h]: encabezado.index(h) for h in COLUMNAS}

    registros, ceros, sin_fecha, contador = [], 0, 0, defaultdict(int)
    for f in filas[inicio + 1:]:
        f = f + [''] * (len(encabezado) - len(f))
        r = {c: f[i] for c, i in pos.items()}
        r['fecha_corte'] = a_fecha(r['fecha_corte'])
        r['pedido'] = str(r['pedido'] or '').strip()
        r['comentarios'] = str(r['comentarios'] or '').strip()[:255]
        for c in IMPORTES:
            r[c] = a_num(r[c])
        if not r['pedido'] and all(r[c] == 0 for c in IMPORTES):
            continue                      # renglon vacio
        r['tipo'] = clasificar(r)
        if r['tipo'] is None:
            ceros += 1
            continue
        if not r['fecha_corte']:
            sin_fecha += 1
            continue
        clave = (r['fecha_corte'], r['pedido'], r['tipo'])
        contador[clave] += 1
        r['seq'] = contador[clave]
        r['archivo'] = nombre[:255]
        registros.append(r)
    if sin_fecha:
        raise Exception(f"{nombre}: {sin_fecha} fila(s) con importe y sin FECHA CORTE legible.")
    log.info(f"{nombre}: {len(registros)} filas con importe, {ceros} en cero (no se cargan).")
    return registros


# =============================================================================
# ORIGEN: ARCHIVO LOCAL O DRIVE
# =============================================================================

def sesion_drive():
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    raw = (os.getenv('GOOGLE_CREDS_JSON') or '').strip()
    if not raw:
        raise Exception("GOOGLE_CREDS_JSON vacia y sin COPPEL_PAGOS_ARCHIVO: no hay de donde leer.")
    info = json.loads(raw) if raw.startswith('{') else json.load(open(raw, encoding='utf-8'))
    creds = Credentials.from_service_account_info(
        info, scopes=['https://www.googleapis.com/auth/drive.readonly'])
    return AuthorizedSession(creds), info.get('client_email')


def listar_drive(s, cuenta):
    """Reportes (.xlsx u hoja de Google) de la carpeta modificados en la ventana."""
    desde = (datetime.now(timezone.utc) - timedelta(days=DRIVE_DIAS)).strftime('%Y-%m-%dT%H:%M:%S')
    q = (f"'{DRIVE_FOLDER}' in parents and trashed = false and modifiedTime > '{desde}' "
         f"and (mimeType = '{MIME_XLSX}' or mimeType = '{MIME_SHEET}')")
    r = s.get('https://www.googleapis.com/drive/v3/files',
              params={'q': q, 'fields': 'files(id,name,mimeType,modifiedTime)', 'pageSize': 200,
                      'orderBy': 'modifiedTime', 'supportsAllDrives': 'true',
                      'includeItemsFromAllDrives': 'true'}, timeout=60)
    if r.status_code == 404:
        raise Exception(f"La carpeta {DRIVE_FOLDER} no existe o no esta compartida con {cuenta}.")
    r.raise_for_status()
    archivos = r.json().get('files', [])
    if not archivos:
        log.warning(f"Sin reportes en la carpeta {DRIVE_FOLDER} de los ultimos {DRIVE_DIAS} dias "
                    f"(o no esta compartida con {cuenta}).")
    return archivos


def descargar_drive(s, a):
    if a['mimeType'] == MIME_SHEET:
        url = f"https://www.googleapis.com/drive/v3/files/{a['id']}/export"
        params = {'mimeType': MIME_XLSX}
    else:
        url = f"https://www.googleapis.com/drive/v3/files/{a['id']}"
        params = {'alt': 'media', 'supportsAllDrives': 'true'}
    d = s.get(url, params=params, timeout=120)
    d.raise_for_status()
    log.info(f"Drive: {a['name']} ({a['modifiedTime']}, {len(d.content):,} bytes)")
    return d.content


# Cada reporte se carga UNA vez (Finanzas, 15-dic: la frecuencia aun no se
# conoce, asi que se revisa la carpeta a diario). La marca va en la tabla
# generica finance.mkp_sync_watermarks: sweep_name = COPPEL_PAGOS:<id de Drive>,
# last_watermark_value = modifiedTime del archivo. Si Finanzas reemplaza el
# archivo (cambia modifiedTime) se vuelve a cargar; la carga es idempotente.
def _marca(a):
    return f"{MARCA_PREFIJO}{a['id']}", datetime.strptime(a['modifiedTime'][:19], '%Y-%m-%dT%H:%M:%S')


def ya_cargados(db_conn, archivos):
    if not archivos:
        return {}
    cur = db_conn.cursor()
    claves = [_marca(a)[0] for a in archivos]
    cur.execute(f"SELECT sweep_name, last_watermark_value FROM {TBL_MARCAS} "
                f"WHERE sweep_name IN ({','.join(['%s'] * len(claves))})", claves)
    marcas = dict(cur.fetchall())
    cur.close()
    return marcas


def marcar(db_conn, a):
    clave, modificado = _marca(a)
    cur = db_conn.cursor()
    cur.execute(f"INSERT INTO {TBL_MARCAS} (sweep_name, last_watermark_value) VALUES (%s, %s) "
                f"ON DUPLICATE KEY UPDATE last_watermark_value = VALUES(last_watermark_value)",
                (clave, modificado))
    db_conn.commit()
    cur.close()


# =============================================================================
# CARGA
# =============================================================================

def retirar_ausentes(cur, registros, nombre):
    """Renglones que el archivo traia antes y ya no trae. Devuelve los avisos."""
    llave = lambda r: (r['fecha_corte'], r['pedido'], r['tipo'], r['seq'])
    vigentes = {llave(r) for r in registros}
    cur.execute(f"SELECT id, fecha_corte, pedido, tipo, seq, imp_contado FROM {TABLA} WHERE archivo = %s",
                (nombre[:255],))
    antes = cur.fetchall()
    ausentes = [r for r in antes if llave(r) not in vigentes]
    if ausentes and (len(ausentes) == len(antes)
                     or (len(ausentes) > MAX_RETIRADAS * len(antes) and len(ausentes) > 5)):
        raise Exception(f"{nombre}: faltan {len(ausentes)} de los {len(antes)} renglones que ya tenia; no se cargo. "
                        f"Si es OTRO corte, subirlo con otro nombre. Si es el MISMO con la fecha corregida, no basta "
                        f"con otro nombre: los renglones con la fecha equivocada seguirian vivos y se cobrarian. "
                        f"Pedir a Data que los retire antes.")
    libres = SIN_ESCRITURA + (ST_DEVOLUCION, ST_PAGO_DOBLE)
    dudosos = (ST_ERROR, ST_PERIODO, ST_INCIERTO, ST_PROCESSING)
    avisos = []
    for r in ausentes:
        pid = id_coppel(r['fecha_corte'], r['pedido'], r['tipo'], r['seq'])
        cur.execute(f"SELECT status FROM {TBL_PAYMENTS} WHERE marketplace = 'COPPEL' AND payment_id = %s FOR UPDATE",
                    (pid,))
        cobro = cur.fetchone()
        if cobro and cobro['status'] in dudosos:
            cur.execute(f"UPDATE {TBL_PAYMENTS} SET status = %s, processed_at = NOW(), error_log = %s "
                        f"WHERE marketplace = 'COPPEL' AND payment_id = %s AND status = %s",
                        (ST_COBRO_REVISAR, f"Ya no viene en {nombre} y estaba en {cobro['status']}: buscar en Odoo el "
                                           f"pago '{memo_de(pid)}'. Si no existe, marcar RETIRADO.", pid, cobro['status']))
            avisos.append(f"{pid} ${r['imp_contado']:,.2f}: ya no viene en {nombre} y pudo haberse pagado "
                          f"({cobro['status']}). Queda en {ST_COBRO_REVISAR}: buscar '{memo_de(pid)}' en Odoo.")
            continue
        if cobro and cobro['status'] not in libres + (ST_ALREADY_PAID, ST_RETIRADO):
            avisos.append(f"{pid} ${r['imp_contado']:,.2f}: ya no viene en {nombre} y su cobro esta en "
                          f"{cobro['status']}. No se toco: revisarlo en Odoo.")
            continue
        cur.execute(f"DELETE FROM {TABLA} WHERE id = %s", (r['id'],))
        cur.execute(f"UPDATE {TBL_PAYMENTS} SET status = %s, processed_at = NOW(), error_log = %s "
                    f"WHERE marketplace = 'COPPEL' AND payment_id = %s AND status IN "
                    f"({', '.join(['%s'] * len(libres))})",
                    (ST_RETIRADO, f"Ya no viene en {nombre}", pid) + libres)
        avisos.append(f"{pid} ${r['imp_contado']:,.2f}: retirado, ya no viene en {nombre}.")
    return avisos


def cargar(db_conn, registros, nombre):
    """Todo el archivo en una transaccion: entra completo o no entra."""
    columnas = ['fecha_corte', 'pedido', 'tipo', 'seq'] + IMPORTES + ['comentarios', 'archivo']
    actualizar = ', '.join(f"{c} = VALUES({c})" for c in IMPORTES + ['comentarios', 'archivo'])
    sql = (f"INSERT INTO {TABLA} ({', '.join(columnas)}) VALUES ({', '.join(['%s'] * len(columnas))}) "
           f"ON DUPLICATE KEY UPDATE {actualizar}")
    cur = db_conn.cursor(dictionary=True)
    try:
        avisos = retirar_ausentes(cur, registros, nombre)
        for i in range(0, len(registros), 500):
            cur.executemany(sql, [[r[c] for c in columnas] for r in registros[i:i + 500]])
        db_conn.commit()
    except Exception:
        db_conn.rollback()
        raise
    finally:
        cur.close()
    return avisos


def reportar(registros):
    """Deposito esperado por corte y filas que no cuadran."""
    por_corte = OrderedDict()
    for r in sorted(registros, key=lambda x: x['fecha_corte']):
        c = por_corte.setdefault(r['fecha_corte'], defaultdict(float))
        c[r['tipo']] += r['total_a_pagar']
        c['DEPOSITO'] += r['total_a_pagar']
        c['COMISIONES_DEL_CORTE'] += r['total_a_cobrar']
    log.info("Deposito esperado por corte (suma de TOTAL A PAGAR):")
    for corte, c in por_corte.items():
        detalle = ', '.join(f"{k} {v:,.2f}" for k, v in sorted(c.items())
                            if k not in ('DEPOSITO', 'COMISIONES_DEL_CORTE') and v)
        log.info(f"  {corte}: ${c['DEPOSITO']:,.2f}  ({detalle}; comision+guia+penalizacion "
                 f"del corte ${c['COMISIONES_DEL_CORTE']:,.2f})")
    malas = [r for r in registros if r['tipo'] == 'VENTA' and abs(
        r['imp_contado'] - r['retencion_isr'] - r['retencion_iva'] - r['retencion_3']
        + r['dev_retencion'] - r['total_a_pagar']) > 0.02]
    ajustes = [r for r in registros if r['tipo'] == 'AJUSTE']
    if malas:
        log.warning(f"{len(malas)} venta(s) donde TOTAL A PAGAR != IMP - retenciones: "
                    + ', '.join(f"{r['fecha_corte']}/{r['pedido']}" for r in malas[:20]))
    if ajustes:
        log.warning(f"{len(ajustes)} fila(s) sin tipo conocido (AJUSTE), ${sum(r['total_a_pagar'] for r in ajustes):,.2f}: "
                    + ', '.join(f"{r['fecha_corte']}/{r['pedido']} {r['total_a_pagar']}" for r in ajustes[:20]))
    tipos = defaultdict(int)
    for r in registros:
        tipos[r['tipo']] += 1
    log.info("Filas por tipo: " + ', '.join(f"{k} {v}" for k, v in sorted(tipos.items())))


def procesar_archivo(db_conn, nombre, contenido):
    """(registros, avisos)."""
    registros = interpretar(leer_xlsx(contenido), nombre)
    if not registros:
        return [], [f"{nombre}: sin renglones con importe."]
    reportar(registros)
    if not ESCRIBE:
        return registros, []
    avisos = cargar(db_conn, registros, nombre)
    log.info(f"{TABLA}: {len(registros)} filas de {nombre}.")
    return registros, avisos


def guardar_previo(leidos):
    """Lo leido y no guardado, para que 03 y 04 en seco lo tomen en cuenta."""
    if not COPPEL_PREVIO:
        return
    filas = [{'fecha_corte': str(r['fecha_corte']), 'pedido': r['pedido'], 'tipo': r['tipo'], 'seq': r['seq'],
              'imp_contado': r['imp_contado'], 'total_a_pagar': r['total_a_pagar'], 'archivo': r['archivo']}
             for registros in leidos.values() for r in registros]
    with open(COPPEL_PREVIO, 'w', encoding='utf-8') as fh:
        json.dump({'archivos': sorted(leidos), 'filas': filas}, fh)
    log.info(f"En seco: {len(filas)} filas de {len(leidos)} archivo(s) en {COPPEL_PREVIO} para 03 y 04.")


def origenes(db_conn):
    """[(nombre, funcion que da el contenido, funcion que lo marca cargado)]."""
    if ARCHIVO:
        def local():
            with open(ARCHIVO, 'rb') as fh:
                return fh.read()
        return [(os.path.basename(ARCHIVO), local, lambda: None)]
    s, cuenta = sesion_drive()
    archivos = listar_drive(s, cuenta)
    marcas = ya_cargados(db_conn, archivos)
    nuevos = [a for a in archivos if marcas.get(_marca(a)[0]) != _marca(a)[1]]
    log.info(f"{len(archivos)} reporte(s) en la carpeta, {len(archivos) - len(nuevos)} ya cargado(s), "
             f"{len(nuevos)} por cargar.")
    return [(a['name'], lambda a=a: descargar_drive(s, a), lambda a=a: marcar(db_conn, a)) for a in nuevos]


def main():
    log.info('=' * 82)
    log.info(f"Carga del reporte de pago de Coppel -> {TABLA} | {ENTORNO.upper()}{'' if ESCRIBE else ' | SIN ESCRIBIR'}")
    log.info(f"Origen: {ARCHIVO or f'Drive {DRIVE_FOLDER} (ultimos {DRIVE_DIAS} dias)'}")
    log.info('=' * 82)
    db = get_db_connection()
    leidos, avisos, fallos = {}, [], []
    try:
        for nombre, contenido, marcar_cargado in origenes(db):
            try:
                registros, nuevos = procesar_archivo(db, nombre, contenido())
                avisos += nuevos
                leidos[nombre] = registros
                if ESCRIBE:
                    marcar_cargado()
            except (ArchivoAjeno, zipfile.BadZipFile) as e:
                avisos.append(f"Archivo que no es un reporte de Coppel, se ignora: {nombre} ({e})")
            except Exception as e:
                fallos.append(f"{nombre}: {e}")
    finally:
        db.close()
    if leidos and not ESCRIBE:
        guardar_previo(leidos)
    for a in avisos + fallos:
        log.warning(a)
    if (avisos or fallos) and ESCRIBE:
        notify_slack(":warning: *Reporte de pago de Coppel*\n" + '\n'.join((fallos + avisos)[:20]))
    if fallos:
        sys.exit(1)


if __name__ == '__main__':
    main()
