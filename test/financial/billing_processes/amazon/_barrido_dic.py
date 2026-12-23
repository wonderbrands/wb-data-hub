"""
_barrido_dic.py -- piezas comunes del barrido historico de Amazon de diciembre
(decisiones de Finanzas del 9-dic-2026 y calendario del correo de Sergio).

Criterios: correo del 9-dic y respuesta de Jero del 10-dic (cerrados; lo nuevo
se anota para la auditoria final). Seguimiento en finanzas_9dic/PLAN_BARRIDO.md.

Lo usan (los lotes salen en orden, cada uno cuando esta listo y probado):
  30_revalidar_barrido.py   lista revalidada de los lotes 1 y 2 (solo lectura)
  31_lote1_cancelar.py      lote 1: cancelacion motivo 02 (+ mover el cobro)
  32_lote2_nc.py            lote 2: NC por global y NC individuales
  33_lote3_globales.py      lote 3: cancelar lo no timbrado y timbrar las dos globales
  34_reporte_barrido.py     avisos por lote para Finanzas

Aqui solo hay lecturas: la base (xlsx de Finanzas), la conexion de SOLO
LECTURA a Odoo 15 y utilidades de archivos. Ninguna funcion de este modulo
escribe en Odoo ni en MySQL.

ENTRADA: base_barrido_diferencias_20261207.xlsx, hoja Diferencias (las 6,129
ordenes con diferencia de la corrida del 7-dic, con la columna lote_barrido).
Por defecto se busca en finanzas_9dic/ junto a este archivo y, si no esta, en
el checkout principal. AMZ_BARRIDO_BASE la cambia.

SALIDAS: carpeta barrido_dic/ junto a este archivo (CSV y xlsx: no se
versionan, traen datos de produccion).
"""
import os
import re
import csv
import json
import time as tm
import xmlrpc.client
from datetime import datetime, timedelta, timezone

_dir = os.path.dirname(os.path.abspath(__file__))

BASE_DEFAULT = [
    os.path.join(_dir, 'finanzas_9dic', 'base_barrido_diferencias_20261207.xlsx'),
    r'C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Claude_proyects\wb-data-hub\test'
    r'\financial\billing_processes\amazon\finanzas_9dic\base_barrido_diferencias_20261207.xlsx',
]
BASE_XLSX = os.getenv('AMZ_BARRIDO_BASE') or next((p for p in BASE_DEFAULT if os.path.exists(p)),
                                                  BASE_DEFAULT[0])
# La base COMPLETA de la corrida 22 (todas las ordenes, tambien las que cuadran).
# El xlsx solo trae Diferencias; lote 3 (15-dic) necesita las que cuadraban.
BASE_CSV_DEFAULT = [
    os.path.join(_dir, 'finanzas_9dic', 'base_historico_amazon_v2_20261207_1233.csv'),
    r'C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Claude_proyects\wb-data-hub\.claude\worktrees'
    r'\clever-almeida-746e9d\test\financial\billing_processes\amazon\base_historico_amazon_v2_20261207_1233.csv',
]
BASE_CSV = os.getenv('AMZ_BARRIDO_BASE_CSV') or next((p for p in BASE_CSV_DEFAULT if os.path.exists(p)),
                                                     BASE_CSV_DEFAULT[0])
# Momento de la lectura de Odoo de la base (corrida 22 del 7-dic, 12:02 CDMX).
# Lo que Odoo haya creado o cambiado despues es "nuevo desde la base".
BASE_LEIDA = os.getenv('AMZ_BARRIDO_BASE_LEIDA', '2026-12-07 18:00:00')   # UTC

SALIDA_DIR = os.path.join(_dir, 'barrido_dic')
ODOO15_ENV_PATH = os.getenv('ODOO15_ENV_PATH',
                            r'C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\main_repos'
                            r'\wb-data-hub\.env')

# Etiquetas de lote_barrido de la base (hoja Diferencias).
L1_CANCELAR = '1. Cancelar CFDI sobrante (motivo 02)'
L1_SIN_COBRO = '1. Amazon canceló sin cobrar'
L1_DUP_GLOBAL = '1. NC por global (duplicado)'
L2_DEV_GLOBAL = '2. NC por global (devolución)'
L2_DEV_INDIV = '2. NC individual (devolución)'
L3_GLOBAL_DIC = '3. Global de diciembre'
LOTES_1_2 = (L1_CANCELAR, L1_SIN_COBRO, L1_DUP_GLOBAL, L2_DEV_GLOBAL, L2_DEV_INDIV)

# Acciones del barrido (una por orden y documento).
CANCELAR = 'CANCELAR'                  # lote 1: CFDI individual de Odoo 18, motivo 02
NC_GLOBAL = 'NC_GLOBAL'                # lote 2: NC parcial a una global (Odoo 15 u 18)
NC_INDIVIDUAL = 'NC_INDIVIDUAL'        # lote 2: NC relacionada a su factura individual

DOC_RE = r'[A-Z]+/\d{4}/\d+'
TOL = 1.00

# Respuesta de Jero del 10-dic (criterio 5): SO que Finanzas ya esta
# cancelando a mano (duplicados entre dos nominativas y SO4140360). Salen de
# los lotes; el barrido no las toca.
SO_EXCLUIDAS_FINANZAS = {'SO10006495', 'SO10127281', 'SO10139664', 'SO10140247', 'SO10142198',
                         'SO10201349', 'SO10203279', 'SO10248732', 'SO10441095', 'SO4140360'}
# Criterio 4: CFDI de Odoo 15 que Jero cancelo en Odoo 15 el 10-dic. No llevan
# NC; su CFDI de Amazon (AB-465, AB-542 a 551) va en Odoo 15, a mano o con un
# usuario de escritura que todavia no hay.
ODOO15_CANCELADAS_POR_FINANZAS = {'INV/8202/126899', 'INV/8202/129037',
                                  'INV/8202/125541'}   # Jero, 11-dic: la cancela Finanzas


def hoy_cdmx():
    """Fecha y hora de CDMX calculada desde UTC (Kestra y el servidor no son CDMX)."""
    return datetime.now(timezone.utc) + timedelta(hours=-6)


def a_num(v):
    try:
        return round(float(v), 2) if v not in (None, '') else 0.0
    except (TypeError, ValueError):
        return 0.0


# =============================================================================
# BASE
# =============================================================================

def cargar_base(lotes=None, ruta=None):
    """Filas de la hoja Diferencias (dict por columna). lotes = filtro por
    lote_barrido. Cada fila lleva 'docs': {serie_folio: {tipo, emisor, odoo,
    uuid, fecha, total_doc, total_orden, alcance, estado_pago, estado_sat,
    vigente}}."""
    import openpyxl
    ruta = ruta or BASE_XLSX
    if not os.path.exists(ruta):
        raise SystemExit(f"No se encontro la base del barrido: {ruta}")
    wb = openpyxl.load_workbook(ruta, read_only=True)
    filas = wb['Diferencias'].iter_rows(values_only=True)
    columnas = next(filas)
    salida = []
    for valores in filas:
        d = dict(zip(columnas, valores))
        if lotes and d.get('lote_barrido') not in lotes:
            continue
        d['docs'] = {}
        for i in range(1, 9):
            folio = d.get(f'doc{i}_serie_folio')
            if folio:
                d['docs'][folio] = {k[len(f'doc{i}_'):]: d[k] for k in columnas
                                    if k.startswith(f'doc{i}_')}
        salida.append(d)
    wb.close()
    return salida


def cargar_base_completa(sos, ruta=None):
    """{so: fila} de la base COMPLETA (CSV de la corrida 22), con 'docs' como
    cargar_base(). Solo las SO pedidas: el CSV tiene ~106 mil filas."""
    ruta = ruta or BASE_CSV
    if not os.path.exists(ruta):
        raise SystemExit(f"No se encontro la base completa (CSV de la corrida 22): {ruta}. "
                         f"Indica la ruta con AMZ_BARRIDO_BASE_CSV.")
    salida = {}
    with open(ruta, newline='', encoding='utf-8-sig') as fh:
        lector = csv.DictReader(fh)
        n_docs = max(int(c[3:c.index('_')]) for c in lector.fieldnames
                     if c.startswith('doc') and c[3:4].isdigit())
        for d in lector:
            if d['so'] not in sos:
                continue
            d['docs'] = {}
            for i in range(1, n_docs + 1):
                folio = d.get(f'doc{i}_serie_folio')
                if folio:
                    pref = f'doc{i}_'
                    d['docs'][folio] = {k[len(pref):]: v for k, v in d.items() if k.startswith(pref)}
            salida[d['so']] = d
    return salida


def _importes_por_doc(texto, docs_en_orden, total, totales_doc):
    """Reparte el importe de la accion entre los documentos.
    'NC parcial a la global X por $N' trae el importe de cada global; 'NC por $T
    relacionada a A, B' trae el total: se llena cada documento hasta lo que
    facturo de la orden, en orden, y el ultimo se queda con el resto."""
    explicitos = {m.group(1): a_num(m.group(2).replace(',', ''))
                  for m in re.finditer(rf'({DOC_RE}) por \$([\d,]+\.\d+)', texto or '')}
    if all(doc in explicitos for doc in docs_en_orden):
        return {doc: explicitos[doc] for doc in docs_en_orden}
    resto, salida = round(total, 2), {}
    for i, doc in enumerate(docs_en_orden):
        if i == len(docs_en_orden) - 1:
            salida[doc] = round(resto, 2)
        else:
            salida[doc] = round(min(resto, totales_doc.get(doc, 0.0)), 2)
            resto -= salida[doc]
    return salida


def plan_de_fila(d):
    """Acciones de una fila de la base: [{accion, documento, importe, sobrevivientes,
    reclasificada}]. Lo que la base proponia y lo que este barrido hace pueden
    diferir; 'reclasificada' dice por que."""
    acc = d.get('accion_sugerida') or ''
    lote = d.get('lote_barrido')
    dif = a_num(d.get('diferencia'))
    docs = d['docs']
    salida = []

    def doc_odoo(f):
        return str((docs.get(f) or {}).get('odoo') or '')

    def es_global(f):
        return str((docs.get(f) or {}).get('alcance') or '').startswith('Global')

    def agregar(accion, folio, importe, sobrevivientes=None, nota=''):
        # Un CFDI individual de Odoo 15 no se puede cancelar desde aqui (solo
        # hay usuario de lectura en Odoo 15): va como NC individual relacionada
        # por UUID desde Odoo 18. Pendiente de confirmar con Finanzas.
        if accion == CANCELAR and doc_odoo(folio) == '15':
            accion, nota = NC_INDIVIDUAL, ('ODOO15_NO_SE_CANCELA: CFDI de Odoo 15 (solo lectura); '
                                           'NC relacionada por UUID desde Odoo 18')
        if accion == NC_INDIVIDUAL and es_global(folio):
            accion, nota = NC_GLOBAL, 'EL_DOCUMENTO_ES_GLOBAL: la base lo puso como individual'
        salida.append({'accion': accion, 'documento': folio, 'importe': round(importe, 2),
                       'sobrevivientes': sobrevivientes or [], 'reclasificada': nota})

    if lote == L1_CANCELAR:
        m = re.search(r'Conservar (.*?); cancelar (' + DOC_RE + ')', acc)
        if m:
            conservar = re.findall(r'[A-Z]+-\d+|' + DOC_RE, m.group(1))
            agregar(CANCELAR, m.group(2),
                    a_num((docs.get(m.group(2)) or {}).get('total_orden')) or dif, conservar)
    elif lote == L1_SIN_COBRO:
        folio = (d.get('documentos_motivo') or '').split(',')[0].strip()
        if folio:
            agregar(NC_GLOBAL if es_global(folio) else CANCELAR, folio, dif)
    elif lote == L1_DUP_GLOBAL:
        m = re.search(r'Conservar (.*?);', acc)
        conservar = re.findall(r'[A-Z]+-\d+|' + DOC_RE, m.group(1)) if m else []
        for c in re.findall(r'cancelar (' + DOC_RE + ')', acc):
            agregar(CANCELAR, c, a_num((docs.get(c) or {}).get('total_orden')), conservar,
                    'CANCELACION_DENTRO_DE_LOTE_GLOBAL: no estaba en las 235 del correo')
        globales = re.findall(r'NC parcial a la global (' + DOC_RE + ')', acc)
        if globales:
            importes = _importes_por_doc(acc, globales, dif,
                                         {g: a_num((docs.get(g) or {}).get('total_orden'))
                                          for g in globales})
            for g in globales:
                agregar(NC_GLOBAL, g, importes[g], conservar)
    elif lote in (L2_DEV_GLOBAL, L2_DEV_INDIV):
        m = re.search(r'NC por \$([\d,]+\.\d+) relacionada a ((?:' + DOC_RE + r')(?:, ' + DOC_RE + ')*)',
                      acc)
        if m:
            total = a_num(m.group(1).replace(',', ''))
            folios = [x.strip() for x in m.group(2).split(',')]
            importes = _importes_por_doc('', folios, total,
                                         {f: a_num((docs.get(f) or {}).get('total_orden'))
                                          for f in folios})
            for f in folios:
                agregar(NC_GLOBAL if (lote == L2_DEV_GLOBAL or es_global(f)) else NC_INDIVIDUAL,
                        f, importes[f])
    return salida


# =============================================================================
# ODOO 15 -- SOLO LECTURA
# =============================================================================

LECTURAS = ('search', 'search_read', 'read', 'search_count', 'fields_get')


class Odoo15Lectura:
    """Odoo 15 con el usuario de solo lectura (ODOO_15_RO_* del .env de
    main_repos; se leen por ruta y no se imprimen). Solo admite metodos de
    lectura y reintenta solo errores de red. Odoo 15 opero hasta el 16-abr-2026:
    aqui no se escribe nunca."""

    def __init__(self, timeout=300):
        from dotenv import dotenv_values
        from _amz_common import TimeoutTransport
        cfg = dotenv_values(ODOO15_ENV_PATH)
        self.url = (cfg.get('ODOO_15_RO_url') or '').rstrip('/')
        self.db, self.user, self._pwd = (cfg.get('ODOO_15_RO_db'), cfg.get('ODOO_15_RO_user'),
                                         cfg.get('ODOO_15_RO_pass'))
        if not all([self.url, self.db, self.user, self._pwd]):
            raise Exception(f"Faltan ODOO_15_RO_* en {ODOO15_ENV_PATH}")
        common = xmlrpc.client.ServerProxy(f'{self.url}/xmlrpc/2/common',
                                           transport=TimeoutTransport(timeout))
        self.uid = common.authenticate(self.db, self.user, self._pwd, {})
        if not self.uid:
            raise Exception("No se pudo autenticar contra Odoo 15 (ODOO_15_RO_*)")
        self.models = xmlrpc.client.ServerProxy(f'{self.url}/xmlrpc/2/object',
                                                transport=TimeoutTransport(timeout),
                                                allow_none=True)

    def execute_kw(self, model, method, args, kw=None):
        if method not in LECTURAS:
            raise Exception(f"Odoo 15 es de solo lectura: {model}.{method} no permitido")
        for intento in range(1, 4):
            try:
                return self.models.execute_kw(self.db, self.uid, self._pwd, model, method, args,
                                              kw or {})
            except xmlrpc.client.Fault:
                raise
            except Exception:
                if intento == 3:
                    raise
                tm.sleep(3 * intento)


class SoloLectura:
    """Envuelve OdooModelProxy (Odoo 18) para que un script de solo lectura no
    pueda escribir aunque se equivoque de metodo."""

    def __init__(self, odoo):
        self._odoo = odoo

    def execute_kw(self, model, method, args, kwargs=None, **kw):
        if method not in LECTURAS:
            raise Exception(f"Script de solo lectura: {model}.{method} no permitido")
        return self._odoo.execute_kw(model, method, args, kwargs, **kw)


def leer_en_tramos(odoo, model, dominio_base, campo, valores, fields, tramo=300, order=None):
    """search_read con 'campo in valores' por tramos."""
    salida = []
    valores = list(valores)
    for i in range(0, len(valores), tramo):
        kw = {'fields': fields}
        if order:
            kw['order'] = order
        salida += odoo.execute_kw(model, 'search_read',
                                  [dominio_base + [(campo, 'in', valores[i:i + tramo])]], kw)
    return salida


# =============================================================================
# ARCHIVOS
# =============================================================================

def ruta_salida(nombre, extension='csv'):
    os.makedirs(SALIDA_DIR, exist_ok=True)
    # Con segundos: dos corridas seguidas con --aplicar no se pisan el registro.
    return os.path.join(SALIDA_DIR, f"{nombre}_{datetime.now():%Y%m%d_%H%M%S}.{extension}")


def escribir_csv(ruta, filas, columnas):
    with open(ruta, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=columnas, extrasaction='ignore')
        w.writeheader()
        for f in filas:
            w.writerow({k: ('' if f.get(k) is None else f.get(k)) for k in columnas})


def escribir_xlsx(ruta, hojas):
    """hojas = [(nombre, columnas, filas)]. Encabezado en negritas, filtro y
    primera fila congelada."""
    import openpyxl
    from openpyxl.styles import Font
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for nombre, columnas, filas in hojas:
        ws = wb.create_sheet(nombre[:31])
        ws.append(columnas)
        for c in ws[1]:
            c.font = Font(bold=True)
        for f in filas:
            ws.append([f.get(k) if not isinstance(f.get(k), (list, dict)) else json.dumps(f.get(k))
                       for k in columnas])
        ws.freeze_panes = 'A2'
        if filas:
            ws.auto_filter.ref = ws.dimensions
    wb.save(ruta)


def leer_csv(ruta):
    with open(ruta, newline='', encoding='utf-8-sig') as fh:
        return list(csv.DictReader(fh))


def archivos_salida(prefijo, extension='csv'):
    """Rutas de barrido_dic/ que empiezan con prefijo, de la mas vieja a la mas nueva."""
    if not os.path.isdir(SALIDA_DIR):
        return []
    return [os.path.join(SALIDA_DIR, f) for f in sorted(os.listdir(SALIDA_DIR))
            if f.startswith(prefijo + '_') and f.endswith('.' + extension)]


def ultimo_archivo(prefijo, extension='csv'):
    candidatos = archivos_salida(prefijo, extension)
    return candidatos[-1] if candidatos else None
