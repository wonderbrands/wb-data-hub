"""
30_revalidar_barrido.py -- SOLO LECTURA. Lista revalidada de los lotes 1 y 2
del barrido historico de Amazon (entrega del 14-dic a Finanzas).

Toma las filas de los lotes 1 y 2 de la base del 7-dic
(base_barrido_diferencias_20261207.xlsx) y revalida cada documento contra
Odoo en vivo: estado, UUID, estado SAT, cobros conciliados, NC que ya lo
acreditan, receptor (nominativa o publico general), periodo, y que el
documento que sobrevive siga vigente. Deja una fila por orden y documento con
la accion que se ejecutaria (Jero la valida el 15-dic).

  Lote 1 (16-dic)  CANCELAR       CFDI individual de Odoo 18, motivo 02
  Lote 2 (18-dic)  NC_GLOBAL      NC parcial a su global (Odoo 15 u 18), una por global
                   NC_INDIVIDUAL  NC relacionada a su factura individual

ESTADO DE CADA FILA (estado_revalidacion)
  OK           se ejecuta en su lote
  INVERTIDA    lote 1: se cancela el otro documento. (a) La base cancelaba la
               nominativa y conservaba la de publico general: se cancela la de
               publico general. (b) Dos nominativas: la base cancelaba la
               refactura de Finanzas y conservaba la del portal: se cancela la
               del portal (criterio 5 del 10-dic).
  SIN_CAMBIO   ya esta hecho (cancelada, o ya hay NC que la cubre)
               NC_NO_CONTADA_EN_BASE: la base solo ve las NC con lineas
               ligadas a la SO; las relacionadas solo por UUID (RDEV de Odoo 18
               contra una global de Odoo 15, RINV del portal) se le escapan y
               la diferencia salia inflada. Se descuentan de la accion; si
               queda algo, la fila va a REVISAR con el remanente.
  FLUJO_NC     NC individual que emite el flujo de NC (la devolucion esta en
               CLASSIFIED u ON_HOLD en mkp_refunds_prod): el barrido no la toca
  REVISAR      no se ejecuta; motivo_revalidacion dice por que
  EXCLUIDA     Finanzas la atiende a mano (respuesta de Jero del 10-dic)

NO ESCRIBE NADA. Odoo 18 pasa por SoloLectura (solo search/read); Odoo 15 por
el usuario de solo lectura; MySQL solo SELECT.

Uso (las lecturas de produccion las corre Sergio):
    $env:AMZ_ENTORNO = 'prod'
    ..\\..\\..\\..\\.venv\\Scripts\\python.exe 30_revalidar_barrido.py
    ... 30_revalidar_barrido.py --sin-odoo15     # sin releer Odoo 15 (usa la base)
Con AMZ_ENTORNO=staging lee la copia de pruebas (ODOO_TEST_URL) y las tablas
_prod de MySQL (solo lectura), para probar el script.

Salida (barrido_dic/, no versionar):
    revalidacion_lotes12_<entorno>_AAAAMMDD_HHMMSS.csv   una fila por orden y documento
    revalidacion_lotes12_<entorno>_AAAAMMDD_HHMMSS.xlsx  Resumen, Detalle, Globales
"""
import os
import re
import sys
import json
import logging
from collections import defaultdict, Counter

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('30_revalidar')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, ODOO_DB,  # noqa: E402
                         validar_entorno, OdooModelProxy, get_db_connection)
import _barrido_dic as B  # noqa: E402
from _barrido_dic import NC_GLOBAL, NC_INDIVIDUAL  # noqa: E402

SIN_ODOO15 = '--sin-odoo15' in sys.argv
RFC_GENERICOS = ('XAXX010101000', 'XEXX010101000')
MONTO_SIN_ACEPTACION = 1000.00   # SAT: hasta $1,000 no requiere aceptacion del receptor
ESTADOS_FLUJO_NC = ('CLASSIFIED', 'ON_HOLD', 'PROCESSING', 'ODOO_NC_POSTED', 'ODOO_NC_B2B_LINKED')

CAMPOS_18 = ['id', 'name', 'move_type', 'state', 'payment_state', 'amount_total',
             'amount_residual', 'invoice_date', 'date', 'partner_id', 'invoice_origin', 'ref',
             'journal_id', 'reversed_entry_id', 'create_date', 'create_uid', 'team_id',
             'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_state', 'l10n_mx_edi_cfdi_sat_state',
             'l10n_mx_edi_cfdi_origin']
CAMPOS_15 = ['id', 'name', 'move_type', 'state', 'payment_state', 'amount_total',
             'amount_residual', 'invoice_date', 'partner_id', 'invoice_origin',
             'reversed_entry_id', 'l10n_mx_edi_cfdi_uuid', 'edi_state']

COLUMNAS = ['lote', 'accion', 'estado_revalidacion', 'motivo_revalidacion', 'importe_accion',
            'orden_amazon', 'so', 'odoo_base', 'business', 'mes_compra', 'motivo_base',
            'lote_base', 'accion_sugerida_base', 'documento', 'documento_base', 'doc_odoo',
            'doc_alcance', 'doc_fecha', 'doc_total', 'doc_total_orden_base', 'doc_total_orden_hoy',
            'doc_estado', 'doc_uuid', 'doc_estado_cfdi', 'doc_estado_sat', 'doc_pago',
            'doc_saldo', 'doc_cobros', 'receptor', 'receptor_rfc', 'aceptacion_receptor',
            'periodo', 'sobreviviente', 'sobreviviente_estado', 'nc_sin_timbre_a_cancelar', 'nc_existentes',
            'docs_nuevos_desde_base', 'devoluciones_flujo_nc', 'falta_facturar_despues', 'notas']


def uuid_norm(u):
    return (u or '').strip().upper()


# =============================================================================
# LECTURAS DE ODOO 18
# =============================================================================

def leer_odoo18(odoo, filas, planes):
    """Todo lo que se necesita de Odoo 18 en pocas lecturas por tramos."""
    hay = odoo.execute_kw('account.move', 'fields_get', [], {'attributes': ['type']})
    campos = [c for c in CAMPOS_18 if c in hay]

    # Documentos objetivo y sobrevivientes de Odoo 18 (por nombre).
    nombres = set()
    for d in filas:
        for p in planes[id(d)]:
            if str(d['docs'].get(p['documento'], {}).get('odoo')) == '18':
                nombres.add(p['documento'])
            for s in p['sobrevivientes']:
                if '/' in s and str(d['docs'].get(s, {}).get('odoo')) == '18':
                    nombres.add(s)
    docs = {m['name']: m for m in B.leer_en_tramos(odoo, 'account.move',
                                                    [('move_type', 'in', ['out_invoice', 'out_refund'])],
                                                    'name', nombres, campos)}
    log.info(f"Odoo 18: {len(docs)} de {len(nombres)} documentos encontrados por nombre")

    # Cobros y otras conciliaciones (solo de los que no estan sin pagar).
    con_pago = [m['id'] for m in docs.values() if m['payment_state'] not in ('not_paid', False)]
    widget = {}
    for i in range(0, len(con_pago), 100):
        for w in odoo.execute_kw('account.move', 'read', [con_pago[i:i + 100]],
                                 {'fields': ['invoice_payments_widget']}):
            widget[w['id']] = [e for e in ((w['invoice_payments_widget'] or {}).get('content') or [])]

    # Receptores.
    pids = sorted({m['partner_id'][0] for m in docs.values() if m['partner_id']})
    rfc = {p['id']: (p['vat'] or '').strip().upper() for p in
           B.leer_en_tramos(odoo, 'res.partner', [], 'id', pids, ['id', 'vat'])}

    # NC vivas ligadas a los documentos: por reversed_entry_id y por UUID en
    # l10n_mx_edi_cfdi_origin (las del portal y las de las globales de Odoo 15).
    ids = [m['id'] for m in docs.values()]
    campos_nc = ['id', 'name', 'state', 'amount_total', 'ref', 'reversed_entry_id', 'create_date',
                 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_origin', 'invoice_origin']
    ncs_por_doc = defaultdict(list)
    for nc in B.leer_en_tramos(odoo, 'account.move', [('move_type', '=', 'out_refund'),
                                                      ('state', '!=', 'cancel')],
                               'reversed_entry_id', ids, campos_nc):
        nc['name'] = nc['name'] or f"(borrador id {nc['id']})"
        ncs_por_doc[nc['reversed_entry_id'][1].split(' ')[0]].append(nc)
    uuids = set()
    for d in filas:
        for p in planes[id(d)]:
            u = uuid_norm(d['docs'].get(p['documento'], {}).get('uuid'))
            if u:
                uuids.add(u)
    for m in docs.values():
        if m.get('l10n_mx_edi_cfdi_uuid'):
            uuids.add(uuid_norm(m['l10n_mx_edi_cfdi_uuid']))
    uuids = sorted(uuids)
    por_uuid = defaultdict(list)
    for i in range(0, len(uuids), 40):
        tramo = uuids[i:i + 40]
        dominio = [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel')]
        dominio += ['|'] * (len(tramo) - 1) + [('l10n_mx_edi_cfdi_origin', 'ilike', u) for u in tramo]
        for nc in odoo.execute_kw('account.move', 'search_read', [dominio], {'fields': campos_nc}):
            nc['name'] = nc['name'] or f"(borrador id {nc['id']})"
            for u in tramo:
                if u in uuid_norm(nc['l10n_mx_edi_cfdi_origin']):
                    por_uuid[u].append(nc)

    # NC del barrido ya creadas (idempotencia del lote 2).
    nc_barrido = odoo.execute_kw('account.move', 'search_read',
                                 [[('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
                                   ('ref', '=like', 'AUTONC:BARRIDO:%')]], {'fields': campos_nc})

    # SO de Odoo 18 de las filas: lineas -> documentos ligados hoy, importe por
    # documento y SO, y los documentos creados despues de la base.
    so_names = sorted({d['so'] for d in filas if d.get('so') and str(d.get('odoo_base')) == '18'})
    sos = {s['name']: s for s in B.leer_en_tramos(odoo, 'sale.order', [], 'name', so_names,
                                                   ['id', 'name', 'state', 'invoice_status',
                                                    'order_line'])}
    so_de_linea = {lid: s['name'] for s in sos.values() for lid in s['order_line']}
    por_doc_so = defaultdict(float)          # (move_id, so) -> importe
    docs_de_so = defaultdict(set)            # so -> move_ids
    lineas = list(so_de_linea)
    for i in range(0, len(lineas), 1000):
        for l in odoo.execute_kw('account.move.line', 'search_read',
                                 [[('sale_line_ids', 'in', lineas[i:i + 1000])]],
                                 {'fields': ['move_id', 'price_total', 'sale_line_ids']}):
            so = next((so_de_linea[x] for x in l['sale_line_ids'] if x in so_de_linea), None)
            if so:
                por_doc_so[(l['move_id'][0], so)] += l['price_total'] or 0.0
                docs_de_so[so].add(l['move_id'][0])
    todos = sorted({m for s in docs_de_so.values() for m in s})
    cab = {m['id']: m for m in B.leer_en_tramos(odoo, 'account.move', [], 'id', todos,
                                                 ['id', 'name', 'move_type', 'state',
                                                  'create_date', 'l10n_mx_edi_cfdi_uuid'])}
    nuevos = defaultdict(list)
    for so, mids in docs_de_so.items():
        for mid in mids:
            m = cab.get(mid)
            if m and str(m['create_date']) > B.BASE_LEIDA:
                nuevos[so].append(f"{m['name']} ({m['move_type']}, {m['state']})")
    log.info(f"Odoo 18: {len(sos)} SO, {len(lineas)} lineas, {len(todos)} documentos ligados, "
             f"{sum(len(v) for v in nuevos.values())} documentos nuevos desde la base")

    comp = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['id', 'name', 'fiscalyear_lock_date', 'sale_lock_date',
                                       'tax_lock_date', 'hard_lock_date'], 'limit': 1})[0]
    candado = max(str(comp.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date',
                                                   'hard_lock_date'))
    portal = odoo.execute_kw('ir.model.data', 'search_read',
                             [[('module', '=', 'base'), ('name', '=', 'public_user')]],
                             {'fields': ['res_id'], 'limit': 1})
    return {'portal': portal[0]['res_id'] if portal else -1,
            'docs': docs, 'widget': widget, 'rfc': rfc, 'ncs_por_doc': ncs_por_doc,
            'por_uuid': por_uuid, 'nc_barrido': nc_barrido, 'sos': sos,
            'por_doc_so': {(cab[k[0]]['name'] if k[0] in cab else k[0], k[1]): round(v, 2)
                           for k, v in por_doc_so.items()},
            'nuevos': nuevos, 'candado': candado}


def leer_odoo15(filas, planes):
    """Documentos de Odoo 15 de las acciones e importe por SO hoy (por lineas)."""
    if SIN_ODOO15:
        log.warning("--sin-odoo15: los documentos de Odoo 15 se toman de la base del 7-dic")
        return None
    try:
        o15 = B.Odoo15Lectura()
    except Exception as e:
        log.error(f"No se pudo conectar a Odoo 15 (solo lectura): {e}. Sus filas quedan en REVISAR.")
        return {'error': str(e)}
    nombres, so_names = set(), set()
    for d in filas:
        for p in planes[id(d)]:
            if str(d['docs'].get(p['documento'], {}).get('odoo')) == '15':
                nombres.add(p['documento'])
                if d.get('so'):
                    so_names.add(d['so'])
    docs = {m['name']: m for m in B.leer_en_tramos(o15, 'account.move', [], 'name', nombres, CAMPOS_15)}
    sos = B.leer_en_tramos(o15, 'sale.order', [], 'name', sorted(so_names), ['id', 'name', 'order_line'])
    so_de_linea = {lid: s['name'] for s in sos for lid in s['order_line']}
    ids = [m['id'] for m in docs.values()]
    por_doc_so = defaultdict(float)
    for i in range(0, len(ids), 20):
        for l in o15.execute_kw('account.move.line', 'search_read',
                                [[('move_id', 'in', ids[i:i + 20]), ('sale_line_ids', '!=', False)]],
                                {'fields': ['move_id', 'price_total', 'sale_line_ids']}):
            so = next((so_de_linea[x] for x in l['sale_line_ids'] if x in so_de_linea), None)
            if so:
                por_doc_so[(l['move_id'][1].split(' ')[0], so)] += l['price_total'] or 0.0
    log.info(f"Odoo 15: {len(docs)} de {len(nombres)} documentos; {len(sos)} SO")
    return {'docs': docs, 'por_doc_so': {k: round(v, 2) for k, v in por_doc_so.items()}}


# =============================================================================
# LECTURAS DE MYSQL
# =============================================================================

def leer_mysql(filas):
    db = get_db_connection()
    cur = db.cursor(dictionary=True)
    ordenes = sorted({d['orden_amazon'] for d in filas})
    refunds = defaultdict(list)
    for i in range(0, len(ordenes), 500):
        tramo = ordenes[i:i + 500]
        cur.execute(f"""SELECT mkp_order_id, mp_refund_id, status, refund_type, refund_amount,
                               ml_transaction_type
                        FROM finance.mkp_refunds_prod
                        WHERE marketplace = 'AMAZON' AND mkp_order_id IN ({','.join(['%s'] * len(tramo))})""",
                    tramo)
        for r in cur.fetchall():
            refunds[r['mkp_order_id']].append(r)
    uuids = sorted({uuid_norm(x.get('uuid')) for d in filas for x in d['docs'].values()
                    if str(x.get('emisor') or '').startswith('Amazon') and x.get('uuid')})
    b2b = {}
    for i in range(0, len(uuids), 500):
        tramo = uuids[i:i + 500]
        cur.execute(f"""SELECT UPPER(uuid) uuid, status, cancellation_date, receipt_type, total
                        FROM somos_reyes.amz_b2b_invoices
                        WHERE UPPER(uuid) IN ({','.join(['%s'] * len(tramo))})""", tramo)
        for r in cur.fetchall():
            b2b[r['uuid']] = r
    cur.close()
    db.close()
    log.info(f"MySQL: {sum(len(v) for v in refunds.values())} devoluciones del flujo de NC en "
             f"{len(refunds)} ordenes; {len(b2b)} de {len(uuids)} CFDI de Amazon encontrados")
    return refunds, b2b


# =============================================================================
# REVALIDACION
# =============================================================================

def es_nominativa(rfc):
    return bool(rfc) and rfc not in RFC_GENERICOS


def pagos_de(widget_doc):
    """(cobros, otras conciliaciones) del widget de pagos de la factura."""
    cobros = [e for e in widget_doc if e.get('account_payment_id')]
    otras = [e for e in widget_doc if not e.get('account_payment_id')]
    return cobros, otras


def texto_cobros(cobros, otras):
    partes = [f"{(e.get('ref') or e.get('name') or '')[:60]} ${e.get('amount', 0):,.2f}" for e in cobros]
    partes += [f"conciliado con {(e.get('ref') or e.get('name') or '')[:40]} ${e.get('amount', 0):,.2f}"
               for e in otras]
    return ' | '.join(partes)


def estado_sobreviviente(d, folio, o18, b2b):
    """(vigente?, texto) del documento que se conserva."""
    x = d['docs'].get(folio) or {}
    if folio.startswith('AB-'):
        r = b2b.get(uuid_norm(x.get('uuid')))
        if not r:
            return False, f"{folio}: no esta en amz_b2b_invoices"
        if r['cancellation_date'] or (r['status'] or '').upper() != 'AUTHORIZED':
            return False, f"{folio}: {r['status']} cancelado {r['cancellation_date']}"
        return True, f"{folio}: vigente en amz_b2b_invoices (sin registrar en Odoo)" \
            if 'CFDI_AMAZON_NO_REGISTRADO' in (d.get('alertas') or '') else f"{folio}: vigente"
    if str(x.get('odoo')) == '18':
        m = o18['docs'].get(folio)
        if not m:
            return False, f"{folio}: no se encontro en Odoo 18"
        ok = (m['state'] == 'posted' and m.get('l10n_mx_edi_cfdi_uuid')
              and m.get('l10n_mx_edi_cfdi_sat_state') != 'cancelled'
              and m.get('l10n_mx_edi_cfdi_state') not in ('cancel', 'cancel_requested'))
        return bool(ok), (f"{folio}: {m['state']} cfdi {m.get('l10n_mx_edi_cfdi_state')} "
                          f"sat {m.get('l10n_mx_edi_cfdi_sat_state')} pago {m['payment_state']} "
                          f"saldo {m['amount_residual']:,.2f}")
    return x.get('vigente') == 'Si', f"{folio}: Odoo {x.get('odoo')} segun la base ({x.get('vigente')})"


def revalidar_cancelar(fila, d, p, o18, refunds, b2b):
    folio = p['documento']
    m = o18['docs'].get(folio)
    if not m:
        return 'REVISAR', 'NO_ENCONTRADO en Odoo 18'
    fila.update(datos_doc18(m, o18))
    rfc_doc = o18['rfc'].get(m['partner_id'][0]) if m['partner_id'] else ''
    if m['state'] == 'cancel':
        return 'SIN_CAMBIO', 'YA_CANCELADA en Odoo'
    if m['state'] != 'posted':
        return 'REVISAR', f"EN_{m['state'].upper()}"
    if not m.get('l10n_mx_edi_cfdi_uuid'):
        return 'REVISAR', 'SIN_TIMBRE: no hay CFDI que cancelar ante el SAT'
    if m.get('l10n_mx_edi_cfdi_sat_state') == 'cancelled':
        return 'REVISAR', 'CANCELADA_EN_SAT_CON_ASIENTO_PUBLICADO: se cancela solo en Odoo (Finanzas)'
    ncs = nc_del_doc(m, o18)
    if ncs:
        return 'REVISAR', f"TIENE_NC: {', '.join(n['name'] for n in ncs)}; no se cancela"

    # Sobrevivientes.
    vivos, textos = [], []
    for s in p['sobrevivientes']:
        ok, t = estado_sobreviviente(d, s, o18, b2b)
        vivos.append(ok)
        textos.append(t)
    fila['sobreviviente'] = ', '.join(p['sobrevivientes'])
    fila['sobreviviente_estado'] = ' | '.join(textos)
    if p['sobrevivientes'] and not all(vivos):
        return 'REVISAR', 'SOBREVIVIENTE_NO_VIGENTE: no se cancela hasta confirmar cual queda'

    # Refacturacion del portal que la base no vio: la NC del portal se relaciona
    # por UUID (l10n_mx_edi_cfdi_origin) y no liga lineas a la SO, asi que la
    # base conto la PG y la nominativa como duplicado. Si el sobreviviente ya
    # esta neteado por NC timbradas, no sobra nada: no se cancela.
    for s in p['sobrevivientes']:
        ms = o18['docs'].get(s)
        if not ms:
            continue
        timbradas = [n for n in nc_del_doc(ms, o18) if n.get('l10n_mx_edi_cfdi_uuid')]
        if timbradas and sum(n['amount_total'] for n in timbradas) >= ms['amount_total'] - B.TOL:
            return 'SIN_CAMBIO', (f"REFACTURACION_PORTAL: {s} ya tiene la NC timbrada "
                                  f"{', '.join(n['name'] for n in timbradas)}; {folio} es la factura que "
                                  f"pidio el cliente. No sobra nada (conciliar NC y factura con 24 si "
                                  f"quedaron con saldo)")

    # Se invierte que se cancela en dos casos (la base conservaba la otra):
    #  a) nominativa contra publico general: se conserva la del cliente (9-dic);
    #  b) dos nominativas, una del portal y otra refactura de Finanzas: se
    #     conserva la refactura (respuesta de Jero del 10-dic, criterio 5).
    if es_nominativa(rfc_doc) and len(p['sobrevivientes']) == 1 and p['sobrevivientes'][0] in o18['docs']:
        s_folio = p['sobrevivientes'][0]
        alterna = o18['docs'][s_folio]
        rfc_alt = o18['rfc'].get((alterna['partner_id'] or [0])[0], '')
        doc_portal = (m.get('create_uid') or [0])[0] == o18['portal']
        alt_portal = (alterna.get('create_uid') or [0])[0] == o18['portal']
        caso = None
        if not es_nominativa(rfc_alt):
            caso = (f"La base cancelaba la nominativa {folio} ({rfc_doc}) y conservaba la de "
                    f"publico general {s_folio}. Se cancela {s_folio}: no requiere aceptacion.")
        elif alt_portal and not doc_portal:
            caso = (f"Dos nominativas: la base cancelaba la refactura de Finanzas {folio} ({rfc_doc}) "
                    f"y conservaba la del portal {s_folio} ({rfc_alt}). Se cancela la del portal "
                    f"(criterio 5 del 10-dic).")
        elif es_nominativa(rfc_alt) and not (doc_portal and not alt_portal):
            fila['notas'] = agregar(fila.get('notas'), f"DOS_NOMINATIVAS: ni {folio} ni {s_folio} es "
                                                       f"claramente la del portal; se deja como la base")
        if caso:
            estado = invertir(fila, folio, alterna, rfc_doc, o18, caso)
            if estado:
                return estado
            fila['notas'] = agregar(fila.get('notas'), f"NO_SE_INVIERTE: {s_folio} tiene cobros o NC "
                                                       f"timbrada; se deja como estaba en la base")

    cobros, otras = pagos_de(o18['widget'].get(m['id'], []))
    if cobros or otras:
        fila['doc_cobros'] = texto_cobros(cobros, otras)
        destino = [s for s in p['sobrevivientes'] if s in o18['docs']]
        es_amz = len(cobros) == 1 and not otras and 'AMZ ' in (cobros[0].get('ref') or cobros[0].get('name') or '')
        if es_amz and len(destino) == 1 and \
                o18['docs'][destino[0]]['amount_residual'] >= cobros[0].get('amount', 0) - 0.01:
            fila['accion'] = 'CANCELAR_Y_MOVER_COBRO'
            return 'OK', f"MOVER_COBRO a {destino[0]} antes de cancelar"
        return 'REVISAR', 'COBRO_SIN_DESTINO: el cobro no es de Amazon o no hay a donde moverlo'
    if refunds.get(d['orden_amazon']):
        fila['notas'] = agregar(fila.get('notas'), 'EL_FLUJO_NC_TIENE_DEVOLUCION_DE_ESTA_ORDEN: '
                                                   'revisar el 16-dic que no la haya acreditado')
    return 'OK', ''


def invertir(fila, folio, alterna, rfc_doc, o18, caso):
    """Cancela la alterna en lugar de folio, si la alterna no tiene cobros,
    conciliaciones que no sean sus NC, ni NC timbradas. La NC del portal SIN
    timbre (no existe ante el SAT) se cancela en Odoo junto con ella."""
    cob_alt, otras_alt = pagos_de(o18['widget'].get(alterna['id'], []))
    ncs_alt = nc_del_doc(alterna, o18)
    sin_timbre = [n for n in ncs_alt if not n.get('l10n_mx_edi_cfdi_uuid')]
    timbradas = [n for n in ncs_alt if n.get('l10n_mx_edi_cfdi_uuid')]
    ids_nc = {n['id'] for n in ncs_alt}
    otras_no_nc = [e for e in otras_alt if e.get('move_id') not in ids_nc]
    if cob_alt or otras_no_nc or timbradas:
        return None
    fila['documento_base'] = folio
    fila['documento'] = alterna['name']
    fila['sobreviviente'] = folio
    fila['sobreviviente_estado'] = f"{folio}: nominativa a {rfc_doc}; se conserva"
    fila.update(datos_doc18(alterna, o18))
    fila['importe_accion'] = round(alterna['amount_total'], 2)
    fila['nc_sin_timbre_a_cancelar'] = ', '.join(n['name'] for n in sin_timbre)
    extra = (f" Ademas se cancela en Odoo, sin SAT, su NC sin timbre "
             f"{fila['nc_sin_timbre_a_cancelar']}." if sin_timbre else '')
    return 'INVERTIDA', caso + extra


def datos_doc18(m, o18):
    rfc = o18['rfc'].get(m['partner_id'][0]) if m['partner_id'] else ''
    total = m['amount_total']
    acept = ''
    if es_nominativa(rfc):
        acept = 'SI' if total > MONTO_SIN_ACEPTACION else 'NO (<= $1,000)'
    fecha = str(m.get('invoice_date') or m.get('date') or '')
    return {'doc_fecha': fecha, 'doc_total': total, 'doc_estado': m['state'],
            'doc_uuid': m.get('l10n_mx_edi_cfdi_uuid') or '',
            'doc_estado_cfdi': m.get('l10n_mx_edi_cfdi_state') or '',
            'doc_estado_sat': m.get('l10n_mx_edi_cfdi_sat_state') or '',
            'doc_pago': m['payment_state'], 'doc_saldo': m['amount_residual'],
            'receptor': (m['partner_id'] or [0, ''])[1], 'receptor_rfc': rfc,
            'aceptacion_receptor': acept,
            'periodo': (f"CERRADO (candado {o18['candado']})" if fecha and fecha <= o18['candado']
                        else 'abierto')}


def nc_del_doc(m, o18):
    vistas, salida = set(), []
    for nc in o18['ncs_por_doc'].get(m['name'], []) + \
            o18['por_uuid'].get(uuid_norm(m.get('l10n_mx_edi_cfdi_uuid')), []):
        if nc['id'] not in vistas:
            vistas.add(nc['id'])
            salida.append(nc)
    return salida


def clave_motivo(motivo):
    """Codigo del motivo para el resumen (NC_NO_CONTADA_EN_BASE, TIENE_NC...)."""
    m = re.match(r'[A-Z][A-Z0-9_]{3,}', motivo or '')
    return m.group(0)[:45] if m else ''


def agregar(texto, nuevo):
    return f"{texto} | {nuevo}" if texto else nuevo


def nombra_so(nc, so):
    texto = f"{nc.get('invoice_origin') or ''} {nc.get('ref') or ''}"
    return bool(so) and re.search(rf'\b{re.escape(so)}\b', texto) is not None


def nc_no_contadas(fila, d, p, ncs, so, es_global):
    """NC relacionadas al documento (por reversion o por UUID) que la base no
    listo. La base solo ve las NC con lineas ligadas a la SO; las del portal
    (RINV, refacturacion) y las devoluciones de Odoo 18 contra un CFDI de Odoo 15
    (RDEV) se le escapan y la diferencia sale inflada por su importe.
    En una global solo cuentan las que nombran a esta SO.
    Timbradas: se descuentan del importe de la accion. Sin timbre: aviso."""
    if es_global:
        propias = [n for n in ncs if nombra_so(n, so)]
        otras = len(ncs) - len(propias)
    else:
        propias, otras = ncs, 0
    if propias:
        fila['nc_existentes'] = ', '.join(f"{n['name']} ${n['amount_total']:,.2f}"
                                          f"{'' if n.get('l10n_mx_edi_cfdi_uuid') else ' (sin timbre)'}"
                                          f"{' (contada en la base)' if n['name'] in d['docs'] else ''}"
                                          for n in propias)
    elif otras:
        fila['nc_existentes'] = f"{otras} NC relacionadas a la global (otras SO)"
    fuera = [n for n in propias if n['name'] not in d['docs']]
    sin_timbre = [n for n in fuera if not n.get('l10n_mx_edi_cfdi_uuid')]
    if sin_timbre:
        fila['notas'] = agregar(fila.get('notas'), f"NC_SIN_TIMBRE_NO_CONTADA: "
                                                   f"{', '.join(n['name'] for n in sin_timbre)}")
    timbradas = [n for n in fuera if n.get('l10n_mx_edi_cfdi_uuid')]
    if not timbradas:
        return None
    extra = round(sum(n['amount_total'] for n in timbradas), 2)
    nombres = ', '.join(n['name'] for n in timbradas)
    etiqueta = ('NC_NUEVA_DESDE_BASE' if all(str(n['create_date']) > B.BASE_LEIDA for n in timbradas)
                else 'NC_NO_CONTADA_EN_BASE')
    queda = round(p['importe'] - extra, 2)
    if queda <= B.TOL:
        return 'SIN_CAMBIO', f"{etiqueta}: {nombres} ya acredita {extra:,.2f} de {p['importe']:,.2f}"
    fila['importe_accion'] = queda
    destino = ''
    if es_global:
        # Si el portal refacturo la SO, lo que queda es devolucion de la nominativa.
        indiv = [k for k, x in d['docs'].items() if x.get('tipo') == 'Factura' and k != p['documento']
                 and str(x.get('alcance') or '').startswith('Individual')
                 and str(x.get('vigente') or '').upper() in ('SI', 'SÍ', 'TRUE', '1')]
        if indiv:
            destino = f"; posible destino: {', '.join(indiv)} (factura individual de la orden)"
    return 'REVISAR', (f"{etiqueta}_PARCIAL: {nombres} acredita {extra:,.2f}; quedan {queda:,.2f} "
                       f"de {p['importe']:,.2f}{destino}")


def revalidar_nc(fila, d, p, o18, o15, refunds):
    folio = p['documento']
    x = d['docs'].get(folio) or {}
    odoo = str(x.get('odoo'))
    so = d.get('so') or ''
    u = uuid_norm(x.get('uuid'))
    base_orden = B.a_num(x.get('total_orden'))
    # NC que el barrido ya emitio (corrida anterior).
    hechas = [n for n in o18['nc_barrido'] if (n['ref'] or '').endswith(f":{d['orden_amazon']}:{folio}")]
    if hechas:
        return 'SIN_CAMBIO', f"NC_DEL_BARRIDO_YA_EMITIDA: {', '.join(n['name'] for n in hechas)}"

    if odoo == '18':
        m = o18['docs'].get(folio)
        if not m:
            return 'REVISAR', 'NO_ENCONTRADO en Odoo 18'
        fila.update(datos_doc18(m, o18))
        fila['periodo'] = 'la NC va con fecha de diciembre'
        if m['state'] != 'posted':
            return 'REVISAR', f"DOCUMENTO_EN_{m['state'].upper()}"
        if not m.get('l10n_mx_edi_cfdi_uuid') or m.get('l10n_mx_edi_cfdi_sat_state') == 'cancelled':
            return 'REVISAR', 'DOCUMENTO_SIN_CFDI_VIGENTE: no hay UUID que relacionar'
        hoy = o18['por_doc_so'].get((folio, so))
        fila['doc_total_orden_hoy'] = hoy if hoy is not None else ''
        if p['accion'] == NC_GLOBAL and hoy is not None and hoy < p['importe'] - B.TOL:
            return 'REVISAR', (f"LA_GLOBAL_YA_NO_FACTURA_ESE_IMPORTE: hoy {hoy:,.2f} de {so}, la NC "
                               f"seria {p['importe']:,.2f}")
        estado = nc_no_contadas(fila, d, p, nc_del_doc(m, o18), so, p['accion'] == NC_GLOBAL)
        if estado:
            return estado
        cobros, otras = pagos_de(o18['widget'].get(m['id'], []))
        if cobros or otras:
            fila['doc_cobros'] = texto_cobros(cobros, otras)
        if p['accion'] == NC_INDIVIDUAL:
            fila['notas'] = agregar(fila.get('notas'),
                                    'la NC se concilia con la factura' if m['amount_residual'] >= p['importe'] - 0.01
                                    else 'FACTURA_COBRADA: la NC queda con saldo a favor del cliente')
    else:
        fila['periodo'] = 'la NC va con fecha de diciembre'
        fila['doc_fecha'] = x.get('fecha')
        fila['doc_total'] = x.get('total_doc')
        fila['doc_uuid'] = x.get('uuid')
        fila['doc_pago'] = x.get('estado_pago')
        if o15 is None:
            fila['doc_estado'] = 'posted (base del 7-dic)'
            fila['notas'] = agregar(fila.get('notas'), 'ODOO15_SIN_RELEER')
        elif 'error' in o15:
            return 'REVISAR', f"ODOO15_SIN_LECTURA: {o15['error'][:120]}"
        else:
            m = o15['docs'].get(folio)
            if not m:
                return 'REVISAR', 'NO_ENCONTRADO en Odoo 15'
            fila.update({'doc_estado': m['state'], 'doc_uuid': m.get('l10n_mx_edi_cfdi_uuid') or '',
                         'doc_estado_cfdi': m.get('edi_state') or '', 'doc_pago': m['payment_state'],
                         'doc_saldo': m['amount_residual'], 'doc_total': m['amount_total'],
                         'receptor': (m['partner_id'] or [0, ''])[1]})
            if m['state'] != 'posted' or not m.get('l10n_mx_edi_cfdi_uuid'):
                return 'REVISAR', f"ODOO15_DOCUMENTO_NO_VIGENTE: {m['state']}"
            u = uuid_norm(m['l10n_mx_edi_cfdi_uuid'])
            hoy = o15['por_doc_so'].get((folio, so))
            fila['doc_total_orden_hoy'] = hoy if hoy is not None else ''
            if p['accion'] == NC_GLOBAL and hoy is not None and hoy < p['importe'] - B.TOL:
                return 'REVISAR', (f"LA_GLOBAL_YA_NO_FACTURA_ESE_IMPORTE: hoy {hoy:,.2f} de {so}, la NC "
                                   f"seria {p['importe']:,.2f}")
        # NC en Odoo 18 relacionadas al UUID de Odoo 15 (por ejemplo, del portal).
        estado = nc_no_contadas(fila, d, p, o18['por_uuid'].get(u, []), so, p['accion'] == NC_GLOBAL)
        if estado:
            return estado
        if p['accion'] == NC_INDIVIDUAL:
            fila['notas'] = agregar(fila.get('notas'), 'ODOO15: NC en Odoo 18 relacionada por UUID, '
                                                       'sin reversed_entry_id; queda con saldo en la CxC')
        if p['accion'] == NC_GLOBAL:
            fila['notas'] = agregar(fila.get('notas'), 'ODOO15: la global vive en Odoo 15; la NC queda '
                                                       'con saldo en la CxC de Odoo 18')

    # Devoluciones que lleva el flujo de NC (solo NC individual de Odoo 18).
    rs = refunds.get(d['orden_amazon'], [])
    if rs:
        fila['devoluciones_flujo_nc'] = ', '.join(f"{r['mp_refund_id']}:{r['status']}" for r in rs)
    if p['accion'] == NC_INDIVIDUAL and odoo == '18' and any(r['status'] in ESTADOS_FLUJO_NC for r in rs):
        return 'FLUJO_NC', 'la emite el flujo de NC (devolucion en mkp_refunds_prod)'
    if base_orden and p['importe'] < base_orden - B.TOL:
        fila['notas'] = agregar(fila.get('notas'), f"NC_PARCIAL: {p['importe']:,.2f} de {base_orden:,.2f}")
    return 'OK', ''


def revalidar_filas(filas_base, planes, o18, o15, refunds, b2b):
    """Una fila por orden y accion con estado_revalidacion y motivo. La usa
    tambien el lote 1 (31) para revalidar en vivo justo antes de escribir."""
    salida = []
    for d in filas_base:
        falta = ''
        mf = re.search(r'despues falta facturar \$([\d,]+\.\d+)', d.get('accion_sugerida') or '')
        if mf:
            falta = B.a_num(mf.group(1).replace(',', ''))
        for p in planes[id(d)]:
            x = d['docs'].get(p['documento']) or {}
            fila = {'lote': '1' if p['accion'] == B.CANCELAR else '2', 'accion': p['accion'],
                    'importe_accion': p['importe'], 'orden_amazon': d['orden_amazon'], 'so': d.get('so'),
                    'odoo_base': d.get('odoo_base'), 'business': d.get('business'),
                    'mes_compra': d.get('mes_compra'), 'motivo_base': d.get('motivo'),
                    'lote_base': d.get('lote_barrido'), 'accion_sugerida_base': d.get('accion_sugerida'),
                    'documento': p['documento'], 'doc_odoo': x.get('odoo'), 'doc_alcance': x.get('alcance'),
                    'doc_total_orden_base': x.get('total_orden'), 'falta_facturar_despues': falta,
                    'docs_nuevos_desde_base': ', '.join(o18['nuevos'].get(d.get('so'), [])),
                    'doc_total': x.get('total_doc'), 'doc_fecha': x.get('fecha'),
                    'notas': p['reclasificada']}
            try:
                if d.get('so') in B.SO_EXCLUIDAS_FINANZAS:
                    estado, motivo = 'EXCLUIDA', ('FINANZAS_LA_ATIENDE: Finanzas cancela a mano esta SO '
                                                  '(respuesta del 10-dic, criterio 5)')
                elif p['documento'] in B.ODOO15_CANCELADAS_POR_FINANZAS:
                    estado, motivo = 'EXCLUIDA', ('CANCELADA_POR_FINANZAS_EN_ODOO15: la cancela Finanzas '
                                                  '(10 y 11-dic); su AB se importa cuando avise')
                elif p['accion'] == B.CANCELAR:
                    estado, motivo = revalidar_cancelar(fila, d, p, o18, refunds, b2b)
                else:
                    estado, motivo = revalidar_nc(fila, d, p, o18, o15, refunds)
            except Exception as e:
                estado, motivo = 'REVISAR', f"ERROR_DE_LECTURA: {str(e)[:200]}"
            if estado in ('OK', 'INVERTIDA') and fila['docs_nuevos_desde_base'] and p['accion'] != B.CANCELAR:
                estado, motivo = 'REVISAR', agregar(motivo, 'DOCUMENTOS_NUEVOS_DESDE_LA_BASE: '
                                                            're-evaluar la orden')
            fila['estado_revalidacion'] = estado
            fila['motivo_revalidacion'] = motivo
            salida.append(fila)
    return salida


def main():
    validar_entorno()
    log.info(f"30 | {ENTORNO} | Odoo {ODOO_DB} | base {B.BASE_XLSX}")
    filas_base = B.cargar_base(B.LOTES_1_2)
    planes = {id(d): B.plan_de_fila(d) for d in filas_base}
    log.info(f"Base: {len(filas_base)} ordenes de los lotes 1 y 2, "
             f"{sum(len(p) for p in planes.values())} acciones")

    odoo = B.SoloLectura(OdooModelProxy(timeout=300))
    o18 = leer_odoo18(odoo, filas_base, planes)
    o15 = leer_odoo15(filas_base, planes)
    refunds, b2b = leer_mysql(filas_base)
    salida = revalidar_filas(filas_base, planes, o18, o15, refunds, b2b)
    resumir_y_escribir(salida, o18)


def resumir_y_escribir(salida, o18):
    # Resumen por global (lote 2).
    globales = {}
    for f in salida:
        if f['accion'] != B.NC_GLOBAL:
            continue
        g = globales.setdefault(f['documento'], {'global': f['documento'], 'odoo': f['doc_odoo'],
                                                 'uuid': f.get('doc_uuid'), 'fecha': f.get('doc_fecha'),
                                                 'total_global': f.get('doc_total'),
                                                 'ordenes_ok': 0, 'importe_nc_ok': 0.0,
                                                 'ordenes_revisar': 0, 'importe_revisar': 0.0,
                                                 'motivos': Counter()})
        if f['estado_revalidacion'] == 'OK':
            g['ordenes_ok'] += 1
            g['importe_nc_ok'] = round(g['importe_nc_ok'] + f['importe_accion'], 2)
        elif f['estado_revalidacion'] != 'SIN_CAMBIO':
            g['ordenes_revisar'] += 1
            g['importe_revisar'] = round(g['importe_revisar'] + f['importe_accion'], 2)
        g['motivos'][f['motivo_base']] += 1
    for g in globales.values():
        g['motivos'] = ', '.join(f"{k} {v}" for k, v in g['motivos'].most_common())

    resumen = Counter()
    importes = defaultdict(float)
    for f in salida:
        k = (f['lote'], f['accion'], f['estado_revalidacion'],
             clave_motivo(f['motivo_revalidacion']))
        resumen[k] += 1
        importes[k] += f['importe_accion'] or 0
    filas_resumen = [{'lote': k[0], 'accion': k[1], 'estado': k[2], 'motivo': k[3], 'filas': v,
                      'importe': round(importes[k], 2)} for k, v in sorted(resumen.items())]
    log.info('')
    for r in filas_resumen:
        log.info(f"  lote {r['lote']} {r['accion']:24} {r['estado']:11} {r['motivo'][:45]:45} "
                 f"{r['filas']:5}  ${r['importe']:>14,.2f}")
    log.info(f"  NC por global: {sum(1 for g in globales.values() if g['ordenes_ok'])} globales con "
             f"ordenes OK ({sum(1 for g in globales.values() if g['odoo'] == '15' and g['ordenes_ok'])} de Odoo 15)")

    nombre = f"revalidacion_lotes12_{ENTORNO}"
    ruta_csv = B.ruta_salida(nombre, 'csv')
    B.escribir_csv(ruta_csv, salida, COLUMNAS)
    ruta_xlsx = ruta_csv[:-4] + '.xlsx'
    col_g = ['global', 'odoo', 'uuid', 'fecha', 'total_global', 'ordenes_ok', 'importe_nc_ok',
             'ordenes_revisar', 'importe_revisar', 'motivos']
    B.escribir_xlsx(ruta_xlsx, [('Resumen', ['lote', 'accion', 'estado', 'motivo', 'filas', 'importe'],
                                 filas_resumen),
                                ('Detalle', COLUMNAS, salida),
                                ('Globales', col_g, sorted(globales.values(), key=lambda g: g['global']))])
    log.info(f"CSV: {ruta_csv}")
    log.info(f"XLSX: {ruta_xlsx}")
    with open(ruta_csv[:-4] + '.json', 'w', encoding='utf-8') as fh:
        json.dump({'entorno': ENTORNO, 'odoo_db': ODOO_DB, 'candado': o18['candado'],
                   'sin_odoo15': SIN_ODOO15, 'filas': len(salida)}, fh)


if __name__ == '__main__':
    main()
