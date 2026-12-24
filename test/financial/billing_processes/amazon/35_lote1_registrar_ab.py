"""
35_lote1_registrar_ab.py -- Lote 1 del barrido historico de Amazon: registrar en
Odoo 18 el CFDI de Amazon (AB) que sobrevive cuando ya se cancelo el nuestro.

CRITERIO (respuesta de Jero del 10-dic, punto 3): el AB se registra dentro del
lote y, si nuestro documento se cancelo, con su propia fecha (abril a
septiembre). El punto 2 pide la liga a la linea de venta de la SO y la orden de
Amazon y la SO en la descripcion de cada linea.

COMO: con 01_amz_billing.py, el camino B2B de produccion: lineas de la SO con
sale_line_ids, cliente del RFC del CFDI, diario AMZB con nombre serie-folio,
UUID de Amazon (no se timbra), CxC 105.01.006, fecha del CFDI y conciliacion de
la 205.06.003. Una orden con varios CFDI sale en varias facturas, como en
produccion. 35 elige las ordenes, revisa antes y verifica despues.

ENTRADA: las filas CANCELADA con vincular_cfdi_amazon de los CSV
lote1_<entorno>_confirmar_*.csv de 31 (el mas reciente por documento).
--ordenes A,B toma esas ordenes del mismo CSV.

REVISION (solo lectura), por orden:
  - el documento que cancelamos esta cancelado en Odoo;
  - la SO existe en Odoo 18 y tiene lineas por facturar;
  - los CFDI que 01 tomaria (su misma consulta) son los AB que espera la base,
    y ninguno esta ya en Odoo;
  - la fecha del AB es posterior al candado de Odoo (si no, Odoo lo pasaria al
    primer dia abierto y saldria en otro mes);
  - la orden no esta en mkp_billing_<entorno>.
  LISTA = se registra; YA_REGISTRADO; REVISAR (motivo en la columna).

CON --aplicar (Sergio aprueba la corrida). 01 corre en este mismo proceso, con
AMZ_ORDER_IDS = las ordenes LISTAS:
  1. Solo miner: siembra las ordenes en mkp_billing.
  2. Toda orden que el miner NO dejo en PENDING_B2B_LINK y quedo pendiente de
     publico general (PENDING_WB_INVOICE, SKIPPED_GRACE) pasa a BARRIDO_REVISAR:
     si se quedara asi, la corrida normal de 01 le timbraria una factura a
     publico general, que es el doble CFDI que el barrido quita.
  3. Solo loader, para las que quedaron en PENDING_B2B_LINK. Corre tambien lo
     que 01 hace en cada corrida antes de facturar (reaperturas y alertas), igual
     que a las 02:30 y 15:00.
  4. Verificacion leyendo Odoo: publicada, diario AMZB, fecha del CFDI, fecha
     contable en el mes del CFDI, lineas ligadas a la SO.

Dos ajustes a 01 SOLO dentro de este proceso (el archivo no cambia):
  - DO_STAMPING = False. El camino B2B no timbra; asi, aunque algo saliera
    como publico general, aqui no se timbraria.
  - comando_linea agrega a la descripcion de cada linea "Orden Amazon <orden> |
    <SO>" (criterio 2). 01 arma las lineas en esa sola funcion y no tiene
    parametro para la descripcion: se reemplaza en el modulo cargado, envolviendo
    la original, en lugar de copiar el camino B2B de 01.

--verificar: solo el paso 4, sobre las ordenes LISTAS de la ultima corrida.

LOTE 3 (--lote3, 15-dic): las SO de las globales sin timbre que cancelo 33
(INV/2026/01076 e INV/2026/03617) y que NO estaban en el grupo A. La base 22 las
dejo fuera de Diferencias porque cuadraban; 7 son Business con su AB vigente en
amz_b2b_invoices (la base lo cuenta aunque no este en Odoo). Al cancelar la global
quedaron sin factura en Odoo, pero fiscalmente estan facturadas por Amazon: NO
llevan factura de diciembre (seria doble CFDI); se registra su AB con su fecha,
igual que en el lote 1. Entrada: la foto mas reciente de 33 (lote3_foto_<entorno>)
menos el grupo A; los AB esperados salen de la base COMPLETA (CSV de la corrida
22, AMZ_BARRIDO_BASE_CSV) y se cruzan con la consulta de 01. El documento
cancelado es la global. Las que no tienen CFDI de Amazon salen NO_APLICA (las
atiende 41). Salida: lote3_ab_<entorno>_<pasada>_*.csv. El costo (la salida de
mayo/junio quedo en la 107.05.001 y el AB lo lleva a la 205.06.003) lo concilia
41 --fase costo despues.

ANTES DE APLICAR: que 31 --confirmar haya dejado las cancelaciones en CANCELADA
y que no corra el flujo de Amazon de Kestra (02:30-04:30 y 15:00-16:30): 01 aqui
no esta cubierto por su exclusion mutua.

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 35_lote1_registrar_ab.py                       # revision (solo lectura)
    & $py 35_lote1_registrar_ab.py --aplicar --limite 1  # una orden
    & $py 35_lote1_registrar_ab.py --aplicar             # todas las LISTAS
    & $py 35_lote1_registrar_ab.py --verificar           # relee lo registrado
    & $py 35_lote1_registrar_ab.py --lote3               # lote 3: revision
    & $py 35_lote1_registrar_ab.py --lote3 --aplicar --limite 1
    & $py 35_lote1_registrar_ab.py --lote3 --aplicar
    & $py 35_lote1_registrar_ab.py --lote3 --verificar

Salida (barrido_dic/, no versionar): lote1_ab_<entorno>_<pasada>_AAAAMMDD_HHMMSS.csv
(lote3_ab_... con --lote3)
"""
import os
import re
import sys
import json
import logging
import importlib.util
from collections import Counter

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('35_lote1_ab')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy,  # noqa: E402
                         get_db_connection, a_float)
import _barrido_dic as B  # noqa: E402

APLICAR = '--aplicar' in sys.argv
VERIFICAR = '--verificar' in sys.argv
LIMITE = int(sys.argv[sys.argv.index('--limite') + 1]) if '--limite' in sys.argv else None
ORDENES = set(sys.argv[sys.argv.index('--ordenes') + 1].split(',')) if '--ordenes' in sys.argv else None
# Solo pruebas: la copia de Odoo no puede cancelar (candado y PAC de pruebas), asi
# que se permite registrar el AB de una orden cuyo documento sigue vivo.
SIN_DOC = '--prueba-sin-doc' in sys.argv
LOTE3 = '--lote3' in sys.argv
PREFIJO = f"lote3_ab_{ENTORNO}" if LOTE3 else f"lote1_ab_{ENTORNO}"
LOTES = (B.L1_CANCELAR, B.L1_SIN_COBRO, B.L1_DUP_GLOBAL)
MARKETPLACE = 'AMAZON'
TBL_BILLING = f'finance.mkp_billing_{ENTORNO}'
ESTADO_BARRIDO = 'BARRIDO_REVISAR'
PENDIENTES_PG = ('PENDING_WB_INVOICE', 'SKIPPED_GRACE')
COLUMNAS = ['orden_amazon', 'so', 'documento_cancelado', 'ab', 'ab_uuid', 'ab_fecha', 'ab_total',
            'revision', 'motivo', 'estado_mkp', 'error_mkp', 'factura_odoo', 'estado_odoo', 'diario',
            'fecha_factura', 'fecha_contable', 'total_odoo', 'lineas', 'lineas_ligadas_so',
            'total_so', 'facturado_so', 'resultado', 'notas']


def cargar_01(ordenes):
    """01_amz_billing.py como modulo, con AMZ_ORDER_IDS fijado ANTES de cargarlo:
    01 decide al importar si hay alcance (y con alcance no aplica cuotas)."""
    os.environ['AMZ_ORDER_IDS'] = ','.join(sorted(ordenes)) or 'NINGUNA'
    spec = importlib.util.spec_from_file_location('amz_01', os.path.join(_dir, '01_amz_billing.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def candado(odoo):
    comp = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                            'limit': 1})[0]
    return max(str(comp.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date',
                                                'hard_lock_date'))


def leer_mkp(db, ordenes):
    """{orden: fila de mkp_billing} de las ordenes dadas."""
    if not ordenes:
        return {}
    # Cierra la transaccion de lectura: con REPEATABLE READ esta conexion seguiria
    # viendo la tabla como antes de que el miner de 01 (otra conexion) sembrara.
    db.commit()
    cur = db.cursor(dictionary=True)
    ordenes = sorted(ordenes)
    filas = {}
    for i in range(0, len(ordenes), 500):
        tramo = ordenes[i:i + 500]
        cur.execute(f"SELECT id, mkp_order_id, status, error_log FROM {TBL_BILLING} "
                    f"WHERE marketplace = %s AND mkp_order_id IN ({', '.join(['%s'] * len(tramo))})",
                    tuple([MARKETPLACE] + tramo))
        for r in cur.fetchall():
            filas[r['mkp_order_id']] = r
    cur.close()
    return filas


# =============================================================================
# ENTRADA Y REVISION (solo lectura)
# =============================================================================

def candidatos_lote3(db):
    """Lote 3: las SO de los documentos de la foto de 33 que no estan en el grupo A,
    con la global cancelada como documento y los AB vigentes de la base completa."""
    ruta = B.ultimo_archivo(f'lote3_foto_{ENTORNO}', 'json')
    if not ruta:
        sys.exit(f"No hay lote3_foto_{ENTORNO}_*.json (la toma 33 --fase foto).")
    log.info(f"Foto de 33: {ruta}")
    with open(ruta, encoding='utf-8') as fh:
        foto = json.load(fh)
    grupo_a = {d['so'] for d in B.cargar_base([B.L3_GLOBAL_DIC]) if d['motivo'] == 'DOCUMENTO_SIN_TIMBRE'}
    so_doc = {}
    for nombre in sorted(foto['docs']):
        if foto['docs'][nombre]['move_type'] != 'out_invoice':
            continue   # una SO de una NC del lote (RINV/2026/02185) tambien esta en su global
        for so in foto['docs'][nombre]['por_so']:
            if so not in grupo_a:
                so_doc.setdefault(so, nombre)
    base = B.cargar_base_completa(set(so_doc))
    filas = []
    for so, doc in sorted(so_doc.items()):
        b = base.get(so) or {}
        orden = b.get('orden_amazon')
        if not orden:
            cur = db.cursor(dictionary=True)
            cur.execute("SELECT channel_order_reference AS orden FROM somos_reyes.odoo_new_sale_order_live "
                        "WHERE name = %s LIMIT 1", (so,))
            x = cur.fetchone()
            cur.close()
            orden = x['orden'] if x else f"SIN_ORDEN:{so}"
        ab = {k: v for k, v in (b.get('docs') or {}).items()
              if v.get('emisor') == 'Amazon AB' and v.get('tipo') == 'Factura' and v.get('vigente') == 'Si'}
        filas.append({'orden_amazon': orden, 'so': so, 'documento': doc,
                      'vincular_cfdi_amazon': ', '.join(sorted(ab)), 'base_docs': ab,
                      'base_motivo': b.get('motivo', 'SIN_FILA_EN_BASE')})
    log.info(f"Lote 3: {len(filas)} SO de la foto fuera del grupo A; "
             f"{sum(1 for f in filas if f['vincular_cfdi_amazon'])} con AB vigente en la base")
    if ORDENES:
        filas = [r for r in filas if r['orden_amazon'] in ORDENES]
    return filas


def candidatos(db):
    """Filas CANCELADA con AB por vincular, del CSV mas reciente de cada documento."""
    if LOTE3:
        return candidatos_lote3(db)
    ultimas = {}
    for ruta in B.archivos_salida(f'lote1_{ENTORNO}_confirmar', 'csv'):
        for r in B.leer_csv(ruta):
            ultimas[r['documento']] = r
    filas = [r for r in ultimas.values()
             if r.get('vincular_cfdi_amazon') and (r['resultado'] == 'CANCELADA' or SIN_DOC)]
    if SIN_DOC and ORDENES:
        # Pruebas: las ordenes pedidas aunque no esten en la pasada 2.
        base = {d['orden_amazon']: d for d in B.cargar_base(LOTES)}
        vistas = {r['orden_amazon'] for r in filas}
        for o in ORDENES - vistas:
            d = base.get(o)
            if d:
                ab = [k for k in d['docs'] if k.startswith('AB-')]
                filas.append({'orden_amazon': o, 'so': d.get('so'), 'documento': '',
                              'vincular_cfdi_amazon': ', '.join(ab)})
            else:
                # Fuera de la base: la SO de la replica y los AB de 01 (revisar()).
                cur = db.cursor(dictionary=True)
                cur.execute("SELECT name FROM somos_reyes.odoo_new_sale_order_live "
                            "WHERE channel_order_reference = %s ORDER BY id DESC LIMIT 1", (o,))
                so = cur.fetchone()
                cur.close()
                filas.append({'orden_amazon': o, 'so': so['name'] if so else '', 'documento': '',
                              'vincular_cfdi_amazon': ''})
    if ORDENES:
        filas = [r for r in filas if r['orden_amazon'] in ORDENES]
    return filas


def revisar(odoo, db, A01, filas):
    """Una fila por AB, con revision LISTA / YA_REGISTRADO / REVISAR por orden.
    Devuelve (salida, {sale_line_id: 'Orden Amazon X | SO'})."""
    base = {d['orden_amazon']: d for d in B.cargar_base(LOTES)}
    lock = candado(odoo)
    mkp = leer_mkp(db, {r['orden_amazon'] for r in filas})
    cur = db.cursor(dictionary=True)
    salida, por_linea = [], {}
    for r in sorted(filas, key=lambda x: x['orden_amazon']):
        orden, so_name = r['orden_amazon'], r['so']
        d = base.get(orden) or {'docs': r.get('base_docs') or {}}
        cur.execute(A01.QUERY_CFDIS_B2B, (orden,))
        de_01 = {(c['uuid'] or '').upper(): c for c in cur.fetchall()}
        esperados = [s.strip() for s in r['vincular_cfdi_amazon'].split(',') if s.strip()]
        if LOTE3 and not esperados and not de_01:
            salida.append({'orden_amazon': orden, 'so': so_name, 'documento_cancelado': r['documento'],
                           'ab': '', 'ab_uuid': '', 'ab_fecha': '', 'ab_total': 0.0, 'revision': 'NO_APLICA',
                           'motivo': f"SIN_CFDI_DE_AMAZON (base: {r.get('base_motivo')}); lo atiende 41"})
            continue
        filas_ab = []
        for ab in esperados:
            doc = d['docs'].get(ab) or {}
            filas_ab.append({'orden_amazon': orden, 'so': so_name, 'documento_cancelado': r['documento'],
                             'ab': ab, 'ab_uuid': (doc.get('uuid') or '').upper(),
                             'ab_fecha': str(doc.get('fecha') or '')[:10],
                             'ab_total': B.a_num(doc.get('total_doc'))})
        if not esperados and SIN_DOC:
            for u, c in de_01.items():
                filas_ab.append({'orden_amazon': orden, 'so': so_name, 'documento_cancelado': '',
                                 'ab': f"{c['series']}-{c['folio']}", 'ab_uuid': u,
                                 'ab_fecha': str(c['date'] or '')[:10], 'ab_total': B.a_num(c['total'])})
        motivos, ya = [], False
        if not filas_ab:
            motivos.append('SIN_AB: no hay CFDI de Amazon vigente que registrar')
            filas_ab.append({'orden_amazon': orden, 'so': so_name, 'documento_cancelado': r['documento'],
                             'ab': '', 'ab_uuid': '', 'ab_fecha': '', 'ab_total': 0.0})

        if r['documento']:
            m = odoo.execute_kw('account.move', 'search_read', [[('name', '=', r['documento'])]],
                                {'fields': ['state'], 'limit': 1})
            if not m or m[0]['state'] != 'cancel':
                motivos.append(f"DOC_NO_CANCELADO: {r['documento']} esta "
                               f"{m[0]['state'] if m else 'sin encontrar'} en Odoo")
        elif not SIN_DOC:
            motivos.append('SIN_DOCUMENTO_CANCELADO')

        so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so_name)]],
                             {'fields': ['id', 'state', 'order_line'], 'limit': 1})
        if not so:
            motivos.append(f"SO_NO_EN_ODOO18: {so_name or 'sin SO en la replica'}")
        else:
            lineas = odoo.execute_kw('sale.order.line', 'read', [so[0]['order_line']],
                                     {'fields': ['id', 'display_type', 'product_uom_qty', 'qty_invoiced']})
            pend = [ln for ln in lineas if not ln['display_type']
                    and ln['qty_invoiced'] < ln['product_uom_qty']]
            if not pend:
                motivos.append(f"SO_SIN_LINEAS_POR_FACTURAR: {so_name} ya esta facturada")
            for ln in lineas:
                por_linea[ln['id']] = f"Orden Amazon {orden} | {so_name}"

        faltan = [f['ab'] for f in filas_ab if f['ab'] and f['ab_uuid'] not in de_01]
        sobran = [f"{c['series']}-{c['folio']}" for u, c in de_01.items()
                  if u not in {f['ab_uuid'] for f in filas_ab}]
        if faltan:
            motivos.append(f"AB_NO_VIGENTE_PARA_01: {', '.join(faltan)} (cancelado o generico en "
                           f"amz_b2b_invoices)")
        if sobran:
            motivos.append(f"01_TOMARIA_OTROS_CFDI: {', '.join(sobran)}")

        en_odoo = cfdi_en_odoo(odoo, de_01.keys() | {f['ab_uuid'] for f in filas_ab})
        if en_odoo:
            ya = all(f['ab_uuid'] in en_odoo for f in filas_ab)
            if not ya:
                motivos.append(f"AB_PARCIALMENTE_EN_ODOO: {', '.join(sorted(en_odoo.values()))}")

        cerrados = [f['ab'] for f in filas_ab if f['ab_fecha'] and f['ab_fecha'] <= lock]
        if cerrados:
            motivos.append(f"PERIODO_CERRADO: {', '.join(cerrados)} con fecha al o antes del candado {lock}")
        if orden in mkp:
            motivos.append(f"YA_EN_MKP_BILLING: {mkp[orden]['status']} (lo decide la corrida normal de 01)")

        if ya:
            # Ya registrado: lo demas (SO facturada, orden en mkp_billing) es consecuencia.
            revision, motivo = 'YA_REGISTRADO', ', '.join(sorted(en_odoo.values()))
        elif motivos:
            revision, motivo = 'REVISAR', ' | '.join(motivos)
        else:
            revision, motivo = 'LISTA', ''
        for f in filas_ab:
            f.update({'revision': revision, 'motivo': motivo})
            salida.append(f)
    cur.close()
    return salida, por_linea


def cfdi_en_odoo(odoo, uuids):
    """{UUID: nombre} de los UUID que ya estan en un documento vivo de Odoo."""
    vistos = {}
    uuids = sorted({u.upper() for u in uuids if u})
    for i in range(0, len(uuids), 40):
        tramo = uuids[i:i + 40]
        dominio = [('state', '!=', 'cancel')] + ['|'] * (len(tramo) - 1) + \
                  [('l10n_mx_edi_cfdi_uuid', '=ilike', u) for u in tramo]
        for m in odoo.execute_kw('account.move', 'search_read', [dominio],
                                 {'fields': ['name', 'l10n_mx_edi_cfdi_uuid']}):
            vistos[(m['l10n_mx_edi_cfdi_uuid'] or '').upper()] = m['name']
    return vistos


# =============================================================================
# APLICAR (01 en este proceso)
# =============================================================================

def instalar_descripcion(A01, por_linea):
    """Envuelve comando_linea de 01: la linea de producto lleva la orden y la SO."""
    original = A01.comando_linea

    def comando_linea(line, qty):
        cmd = original(line, qty)
        vals = cmd[2]
        ref = por_linea.get(line['id'])
        if ref and vals.get('display_type') == 'product' and ref not in (vals.get('name') or ''):
            vals['name'] = f"{vals.get('name') or ''} | {ref}".strip(' |')
        return cmd

    A01.comando_linea = comando_linea


def correr_01(A01, db, ordenes):
    """Miner, candado contra publico general y loader. Devuelve {orden: nota}."""
    notas = {}
    A01.AMZ_ORDER_IDS = sorted(ordenes)
    A01.DO_STAMPING = False
    if ENTORNO != 'prod':
        # En pruebas no se avisa al canal del equipo.
        A01.notify_slack = lambda texto: log.info(f"[Slack omitido en pruebas] {texto[:300]}")

    log.info(f"--- 01, solo miner: {len(ordenes)} orden(es) ---")
    A01.RUN_MINER, A01.RUN_LOADER = True, False
    A01.main()

    mkp = leer_mkp(db, ordenes)
    al_loader = set()
    for o in ordenes:
        fila = mkp.get(o)
        if not fila:
            notas[o] = 'EL_MINER_NO_LA_SEMBRO (sin Order Payment o sin SO en la replica)'
        elif fila['status'] == 'PENDING_B2B_LINK':
            al_loader.add(o)
        elif fila['status'] in PENDIENTES_PG:
            motivo = (f"Barrido dic (35): el miner la dejo en {fila['status']} y se esperaba B2B "
                      f"(su CFDI de Amazon sobrevive). Se aparta para que 01 no le emita una factura "
                      f"a publico general. Revisar a mano.")
            A01.update_staging(db, fila['id'], ESTADO_BARRIDO, error_log=motivo)
            notas[o] = f"{ESTADO_BARRIDO}: el miner la dejo en {fila['status']}"
            log.warning(f"{o}: {notas[o]}")
        else:
            notas[o] = f"EL_MINER_LA_DEJO_EN {fila['status']}"

    if not al_loader:
        log.warning("Ninguna orden quedo en PENDING_B2B_LINK: no corre el loader.")
        return notas
    log.info(f"--- 01, solo loader: {len(al_loader)} orden(es) ---")
    A01.ORDENES_DEL_ALCANCE.clear()
    A01.ORDENES_DEL_ALCANCE.update(al_loader)
    A01.RUN_MINER, A01.RUN_LOADER = False, True
    A01.main()
    return notas


# =============================================================================
# VERIFICACION (solo lectura)
# =============================================================================

def verificar(odoo, db, salida):
    ordenes = {f['orden_amazon'] for f in salida}
    mkp = leer_mkp(db, ordenes)
    diario_b2b = odoo.execute_kw('account.journal', 'search_read', [[('code', '=', 'AMZB')]],
                                 {'fields': ['id'], 'limit': 1})
    diario_b2b = diario_b2b[0]['id'] if diario_b2b else None
    # Aviso del lote 1 (Jero, 11-dic): la suma de los AB contra lo facturado en la SO.
    so_tot = {}
    for so in sorted({f['so'] for f in salida if f.get('so')}):
        s = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so)]],
                            {'fields': ['amount_total', 'invoice_ids'], 'limit': 1})
        if not s:
            continue
        movs = odoo.execute_kw('account.move', 'read', [s[0]['invoice_ids']],
                               {'fields': ['move_type', 'state', 'amount_total']}) if s[0]['invoice_ids'] else []
        fact = sum((1 if m['move_type'] == 'out_invoice' else -1) * a_float(m['amount_total'])
                   for m in movs if m['state'] == 'posted')
        so_tot[so] = (a_float(s[0]['amount_total']), round(fact, 2))
    for f in salida:
        f['total_so'], f['facturado_so'] = so_tot.get(f.get('so'), ('', ''))
        fila = mkp.get(f['orden_amazon']) or {}
        f['estado_mkp'] = fila.get('status', '')
        f['error_mkp'] = (fila.get('error_log') or '')[:300]
        m = odoo.execute_kw('account.move', 'search_read',
                            [[('l10n_mx_edi_cfdi_uuid', '=ilike', f['ab_uuid']), ('state', '!=', 'cancel')]],
                            {'fields': ['id', 'name', 'state', 'journal_id', 'invoice_date', 'date',
                                        'amount_total', 'invoice_line_ids', 'invoice_origin']})
        if not f['ab_uuid'] or len(m) != 1:
            f['resultado'] = 'NO_REGISTRADO' if not m else 'DUPLICADO_EN_ODOO'
            f['factura_odoo'] = ', '.join(x['name'] for x in m)
            continue
        m = m[0]
        lineas = odoo.execute_kw('account.move.line', 'read', [m['invoice_line_ids']],
                                 {'fields': ['display_type', 'name', 'sale_line_ids']})
        prod = [ln for ln in lineas if ln['display_type'] == 'product']
        ligadas = [ln for ln in prod if ln['sale_line_ids']]
        notas = []
        if m['state'] != 'posted':
            notas.append(f"NO_PUBLICADA: {m['state']}")
        if diario_b2b and (m['journal_id'] or [0])[0] != diario_b2b:
            notas.append(f"DIARIO: {m['journal_id'][1]}")
        if str(m['invoice_date']) != f['ab_fecha']:
            notas.append(f"FECHA_FACTURA: {m['invoice_date']} y el CFDI es del {f['ab_fecha']}")
        if str(m['date'])[:7] != f['ab_fecha'][:7]:
            notas.append(f"FECHA_CONTABLE_OTRO_MES: {m['date']}")
        if len(ligadas) < len(prod):
            notas.append(f"SIN_LIGA_A_LA_SO: {len(prod) - len(ligadas)} de {len(prod)} lineas")
        if abs(a_float(m['amount_total']) - f['ab_total']) > B.TOL:
            notas.append(f"TOTAL: Odoo {m['amount_total']:,.2f} y el CFDI {f['ab_total']:,.2f}")
        f.update({'factura_odoo': m['name'], 'estado_odoo': m['state'],
                  'diario': (m['journal_id'] or [0, ''])[1], 'fecha_factura': m['invoice_date'],
                  'fecha_contable': m['date'], 'total_odoo': m['amount_total'],
                  'lineas': len(prod), 'lineas_ligadas_so': len(ligadas),
                  'resultado': 'REGISTRADO' if not notas else 'REGISTRADO_CON_NOTAS',
                  'notas': agregar(f.get('notas'), ' | '.join(notas))})


def agregar(a, b):
    return ' | '.join(x for x in (a, b) if x)


def clave_motivo(motivo):
    m = re.match(r'[A-Z][A-Z0-9_]{3,}', motivo or '')
    return m.group(0)[:28] if m else ''


# =============================================================================

def main():
    validar_entorno()
    if SIN_DOC and ENTORNO == 'prod':
        sys.exit('--prueba-sin-doc es solo para la copia de pruebas.')
    db = get_db_connection()
    filas = candidatos(db)
    log.info(f"Entrada: {len(filas)} orden(es)" + ("" if LOTE3 else
             " con el documento cancelado y CFDI de Amazon por registrar"))
    if not filas:
        log.info("Nada que registrar: corre antes 33 --fase foto." if LOTE3
                 else "Nada que registrar: corre antes 31 --confirmar --aplicar.")
        return
    odoo = OdooModelProxy(timeout=300)
    lectura = B.SoloLectura(odoo)
    A01 = cargar_01({r['orden_amazon'] for r in filas})
    salida, por_linea = revisar(lectura, db, A01, filas)

    pasada = 'revision'
    if VERIFICAR:
        pasada = 'verificar'
        previa = B.ultimo_archivo(f'{PREFIJO}_aplicar', 'csv')
        hechas = {r['orden_amazon'] for r in B.leer_csv(previa)} if previa else set()
        salida = [f for f in salida if f['orden_amazon'] in hechas or f['revision'] == 'YA_REGISTRADO']
        verificar(lectura, db, salida)
    elif APLICAR:
        pasada = 'aplicar'
        listas = sorted({f['orden_amazon'] for f in salida if f['revision'] == 'LISTA'})
        if LIMITE is not None:
            listas = listas[:LIMITE]
        salida = [f for f in salida if f['orden_amazon'] in listas]
        if not listas:
            log.info("Ninguna orden LISTA.")
        else:
            instalar_descripcion(A01, por_linea)
            notas = correr_01(A01, db, set(listas))
            for f in salida:
                f['notas'] = agregar(f.get('notas'), notas.get(f['orden_amazon'], ''))
            verificar(lectura, db, salida)

    ruta = B.ruta_salida(f'{PREFIJO}_{pasada}', 'csv')
    B.escribir_csv(ruta, salida, COLUMNAS)
    db.close()

    log.info('')
    log.info(f"=== 35 {'lote 3' if LOTE3 else 'lote 1'}, CFDI de Amazon ({pasada}, {ENTORNO}) ===")
    clave = 'resultado' if pasada != 'revision' else 'revision'
    por = Counter((f.get(clave) or '', clave_motivo(f.get('motivo')) if clave == 'revision' else '')
                  for f in salida)
    for (k, mot), n in sorted(por.items()):
        log.info(f"   {k:<22} {mot:<28} {n:>5} AB")
    log.info(f"   ordenes: {len({f['orden_amazon'] for f in salida})}")
    log.info(f"CSV: {ruta}")


if __name__ == '__main__':
    main()
