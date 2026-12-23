"""
41_lote3_resto_globales.py -- Lote 3 del barrido historico de Amazon: las SO de
las globales sin timbre que cancelo 33 (INV/2026/01076 e INV/2026/03617) y que NO
estaban en el grupo A (15-dic).

POR QUE QUEDARON FUERA: la base 22 solo manda a Diferencias las ordenes con
|dif| >= $1, y estas 35 cuadraban el 7-dic:
  - 7 Business con su CFDI de Amazon (AB) vigente en amz_b2b_invoices. La base
    lo cuenta como vigente aunque no este registrado en Odoo. Fiscalmente estan
    facturadas: NO llevan factura de diciembre (seria doble CFDI). Su AB se
    registra con su fecha con 35 --lote3.
  - 22 reembolsadas completas (SIN_VENTA_NETA: neto Amazon 0, neto fiscal 0).
    No llevan documento fiscal.
  - 6 con otra factura timbrada viva (individual o la global INV/2026/00844).

FASES (solo con --aplicar escribe; sin --aplicar es simulacion):

  --fase revision (por omision): el plan de cada SO, sin escribir.

  --fase nc: cancela la NC sin timbre que quedo huerfana. RINV/2026/00339 (SO10026020,
     "NC por refacturacion") revertia la parte de esa SO en INV/2026/01076; con la
     global cancelada deja la venta de la SO en 0 (su factura timbrada es
     INV/2026/01140). Es el mismo caso que RINV/2026/02185 en 33. Revalida antes
     de escribir: publicada, sin UUID, periodo abierto, de esa SO, sin
     conciliaciones y con su global ya cancelada. Cualquier otra NC sin timbre de
     estas SO sale REVISAR y no se toca.
     Si la NC esta conciliada, sale REVISAR CONCILIADA. Con --desconciliar, y solo
     si la contraparte es la prevista (RINV/2026/00339 con INV/2026/01249), se
     quita esa conciliacion (confirmado leyendo) y despues se cancela; la
     contraparte vuelve a quedar por cobrar y lleva una nota en el chatter.

  --fase costo: la salida de almacen (OUT de mayo/junio, en la 107.05.001) estaba
     conciliada con el costo de la global; al cancelarla quedo abierta. Solo se
     trabajan esas partidas (las de la foto de 33); una salida que ya estaba
     abierta antes del lote 3 se reporta y no se toca.
       CONCILIAR     la factura viva de la SO tiene su costo abierto en la
                     107.05.001 (era costo doble): se concilia directo con la salida.
       RECLASIFICAR  la factura viva (o el AB que registra 35) lleva el costo en
                     la 205.06.003 (la cuenta puente desde julio). Asiento
                     205.06.003 contra 107.05.001 con la fecha de la factura (o de
                     la salida, la mas tardia); la diferencia va a 501.01.001. Se
                     concilian las dos puntas.
       DEVUELTA      reembolsada, sin factura: el costo que llevaba la global,
                     501.01.001 contra 107.05.001, conciliado con la salida. SOLO
                     con --devueltas global (fecha de la global cancelada) o
                     --devueltas AAAA-MM-DD: lo decide Finanzas.
       SIN_COBRO     una linea a $0.001 (reposicion) que solo facturaba la global
                     (SO10022386): igual que DEVUELTA y con la misma bandera.
       ESPERA_AB     Business sin su AB en Odoo: corre antes 35 --lote3.
       REVISAR       lo demas (importes que no cuadran, varias facturas...).
     Asiento: diario de ajustes como 11 (AMZ_JOURNAL_AJUSTES o el primer diario
     general), ref BARRIDO41:<SO> (idempotente: si ya existe no se crea otro).

ANTES DE APLICAR: 33 --fase cancelar ya corrio (las globales canceladas) y, para
las 7 Business, 35 --lote3 --aplicar. No correr junto con el flujo de Amazon.

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 41_lote3_resto_globales.py                                  # revision
    & $py 41_lote3_resto_globales.py --fase nc                        # simulacion
    & $py 41_lote3_resto_globales.py --fase nc --aplicar
    & $py 41_lote3_resto_globales.py --fase nc --aplicar --desconciliar   # con el OK de Finanzas
    & $py 41_lote3_resto_globales.py --fase costo                     # simulacion
    & $py 41_lote3_resto_globales.py --fase costo --aplicar --solo SO10026048
    & $py 41_lote3_resto_globales.py --fase costo --aplicar
    & $py 41_lote3_resto_globales.py --fase costo --aplicar --devueltas global   # con el OK de Finanzas

  --solo A,B   solo esas SO

Salida (barrido_dic/, no versionar): lote3_resto_<fase>_<entorno>_<simulacion|aplicar>_*.csv
"""
import os
import sys
import json
import logging
from collections import Counter, defaultdict

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('41_lote3_resto')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy, OdooWriteUncertain,  # noqa: E402
                         get_account_id, ejecutar_sin_retorno, a_float, ACCOUNT_MERC_NO_ENVIADA)
import _barrido_dic as B  # noqa: E402


def _arg(nombre):
    return sys.argv[sys.argv.index(nombre) + 1] if nombre in sys.argv else None


FASE = _arg('--fase') or 'revision'
APLICAR = '--aplicar' in sys.argv
SOLO = set(_arg('--solo').split(',')) if _arg('--solo') else None
DEVUELTAS = _arg('--devueltas')            # None | 'global' | 'AAAA-MM-DD'
DESCONCILIAR = '--desconciliar' in sys.argv
NC_HUERFANAS = {'RINV/2026/00339': 'SO10026020'}
# Produccion (15-dic): RINV/2026/00339 aparecio conciliada en la 105.01.001 con
# INV/2026/01249 (SO10037537, Farmacias del Ahorro, timbrada, $3,049), que no tiene
# nada que ver con la SO. En la copia del 7-dic las dos estaban abiertas. Solo ese
# par, y solo con --desconciliar, se quita antes de cancelar la NC.
PAR_PREVISTO = {'RINV/2026/00339': 'INV/2026/01249'}
CUENTA_SALIDA_VIEJA = '107.05.001'         # cuenta puente de la salida hasta junio
CUENTA_COSTO = os.getenv('AMZ_ACCOUNT_COSTO_VENTA', '501.01.001').strip()
JOURNAL_AJUSTES = os.getenv('AMZ_JOURNAL_AJUSTES', '').strip()
PREFIJO_REF = 'BARRIDO41:'
TOL = 0.015


# =============================================================================
# ENTRADA
# =============================================================================

def cargar_foto():
    ruta = B.ultimo_archivo(f'lote3_foto_{ENTORNO}', 'json')
    if not ruta:
        sys.exit(f"No hay lote3_foto_{ENTORNO}_*.json (la toma 33 --fase foto).")
    log.info(f"Foto de 33: {ruta}")
    with open(ruta, encoding='utf-8') as fh:
        return json.load(fh)


def sos_fuera_grupo_a(foto):
    """{so: {'globales': [doc], 'fecha_global': fecha, 'liberadas': {linea OUT: importe}}}
    de las SO de las facturas de la foto que no estan en el grupo A."""
    grupo_a = {d['so'] for d in B.cargar_base([B.L3_GLOBAL_DIC]) if d['motivo'] == 'DOCUMENTO_SIN_TIMBRE'}
    salida = {}
    for nombre in sorted(foto['docs']):
        f = foto['docs'][nombre]
        if f['move_type'] != 'out_invoice':
            continue
        for so, datos in f['por_so'].items():
            if so in grupo_a:
                continue
            s = salida.setdefault(so, {'globales': [], 'fecha_global': f['date'], 'liberadas': defaultdict(float),
                                       'costo_foto': 0.0})
            s['globales'].append(nombre)
            for c in datos['costo']:
                s['costo_foto'] = round(s['costo_foto'] + c['importe'], 2)
                for lid in c['contrapartidas']:
                    s['liberadas'][lid] = round(s['liberadas'][lid] + c['importe'], 2)
    if SOLO:
        salida = {k: v for k, v in salida.items() if k in SOLO}
    return salida


def candado(odoo):
    comp = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                            'limit': 1})[0]
    return max(str(comp.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'))


def grupo_de(base_fila):
    if not base_fila:
        return 'SIN_BASE'
    ab = [k for k, v in base_fila['docs'].items()
          if v.get('emisor') == 'Amazon AB' and v.get('tipo') == 'Factura' and v.get('vigente') == 'Si']
    if ab:
        return 'BUSINESS_AB'
    if base_fila.get('motivo') == 'SIN_VENTA_NETA':
        return 'REEMBOLSADA'
    return 'OTRA_FACTURA'


def documentos_so(odoo, so_id, so_name):
    """Facturas y NC de la SO (por sus lineas de venta), con su estado y UUID."""
    lineas = odoo.execute_kw('sale.order.line', 'search', [[('order_id', '=', so_id)]])
    ids = set()
    if lineas:
        for l in odoo.execute_kw('account.move.line', 'search_read',
                                 [[('sale_line_ids', 'in', lineas), ('display_type', '=', 'product')]],
                                 {'fields': ['move_id']}):
            ids.add(l['move_id'][0])
    # Sin ilike: las globales timbradas de mayo traen en invoice_origin SO que no
    # facturan (INV/2026/01241 lista SO10026048 y no tiene su linea).
    ids |= set(odoo.execute_kw('account.move', 'search', [[('invoice_origin', '=', so_name),
                                                            ('move_type', 'in', ('out_invoice', 'out_refund'))]]))
    if not ids:
        return []
    return odoo.execute_kw('account.move', 'read', [sorted(ids)],
                           {'fields': ['name', 'move_type', 'state', 'date', 'invoice_date', 'amount_total',
                                       'amount_residual', 'l10n_mx_edi_cfdi_uuid', 'invoice_origin', 'ref']})


# =============================================================================
# FASE NC
# =============================================================================

def conciliaciones_nc(odoo, move_id):
    """([{partial, linea_nc, linea_contra, contra_id, contra_doc, importe}], [lineas CxC de la NC])."""
    rec = odoo.execute_kw('account.move.line', 'search_read',
                          [[('move_id', '=', move_id), ('account_type', '=', 'asset_receivable')]],
                          {'fields': ['id', 'matched_debit_ids', 'matched_credit_ids']})
    propias = {l['id'] for l in rec}
    pids = sorted({p for l in rec for p in l['matched_debit_ids'] + l['matched_credit_ids']})
    salida = []
    for p in (odoo.execute_kw('account.partial.reconcile', 'read', [pids],
                              {'fields': ['debit_move_id', 'credit_move_id', 'amount']}) if pids else []):
        mia = p['debit_move_id'][0] if p['debit_move_id'][0] in propias else p['credit_move_id'][0]
        otra = p['credit_move_id'][0] if mia == p['debit_move_id'][0] else p['debit_move_id'][0]
        c = odoo.execute_kw('account.move.line', 'read', [[otra]], {'fields': ['move_id']})[0]
        salida.append({'partial': p['id'], 'linea_nc': mia, 'linea_contra': otra, 'contra_id': c['move_id'][0],
                       'contra_doc': c['move_id'][1].split(' ')[0], 'importe': round(a_float(p['amount']), 2)})
    return salida, sorted(propias)


def revisar_nc(odoo, nombre, so_name, lock, globales):
    """(resultado, motivo, doc, conciliaciones). resultado OK si se puede cancelar
    (con --desconciliar, despues de quitar la conciliacion prevista)."""
    m = odoo.execute_kw('account.move', 'search_read', [[('name', '=', nombre)]],
                        {'fields': ['id', 'state', 'move_type', 'date', 'amount_total', 'amount_residual',
                                    'l10n_mx_edi_cfdi_uuid', 'invoice_origin', 'ref']})
    if not m:
        return 'REVISAR', 'NO_EXISTE', None, []
    d = m[0]
    if d['state'] == 'cancel':
        return 'YA_CANCELADA', '', d, []
    if d['state'] != 'posted' or d['move_type'] != 'out_refund':
        return 'REVISAR', f"NO_ES_NC_PUBLICADA: {d['move_type']} {d['state']}", d, []
    if d['l10n_mx_edi_cfdi_uuid']:
        return 'REVISAR', f"TIENE_UUID: {d['l10n_mx_edi_cfdi_uuid']} (se cancela ante el SAT)", d, []
    if str(d['date']) <= lock:
        return 'REVISAR', f"PERIODO_CERRADO: {d['date']} con candado {lock}", d, []
    texto = f"{d['invoice_origin'] or ''} {d['ref'] or ''}"
    if so_name not in texto:
        return 'REVISAR', f"NO_ES_DE_{so_name}: origen '{texto.strip()}'", d, []
    vivas = [g for g in globales if odoo.execute_kw('account.move', 'search_count',
                                                    [[('name', '=', g), ('state', '!=', 'cancel')]])]
    if vivas:
        return ('REVISAR', f"LA_GLOBAL_SIGUE_VIVA: {', '.join(vivas)} (cancelarla antes; si no, la venta queda doble)",
                d, [])
    concs, _ = conciliaciones_nc(odoo, d['id'])
    if concs:
        texto = '; '.join(f"{c['contra_doc']} ${c['importe']:,.2f}" for c in concs)
        previsto = PAR_PREVISTO.get(nombre)
        if {c['contra_doc'] for c in concs} != {previsto}:
            return 'REVISAR', f"CONCILIADA: {texto} (no es el par previsto; no se toca)", d, concs
        if abs(sum(c['importe'] for c in concs) + a_float(d['amount_residual']) - a_float(d['amount_total'])) > 0.01:
            return 'REVISAR', f"SALDO_DISTINTO: conciliado {texto} y saldo {d['amount_residual']}", d, concs
        if not DESCONCILIAR:
            return 'REVISAR', f"CONCILIADA: {texto} (se quita solo con --desconciliar, con el OK de Finanzas)", d, concs
        return 'OK', f"SE_DESCONCILIA: {texto}", d, concs
    if abs(a_float(d['amount_residual']) - a_float(d['amount_total'])) > 0.01:
        return 'REVISAR', f"SALDO_DISTINTO: {d['amount_residual']} de {d['amount_total']}", d, []
    return 'OK', '', d, []


def fase_nc(odoo, sos):
    lock = candado(odoo)
    filas = []
    # NC sin timbre de estas SO que no esperamos: se reportan, no se tocan.
    for so_name in sorted(sos):
        so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so_name)]], {'fields': ['id'], 'limit': 1})
        if not so:
            continue
        for d in documentos_so(odoo, so[0]['id'], so_name):
            if (d['move_type'] == 'out_refund' and d['state'] == 'posted' and not d['l10n_mx_edi_cfdi_uuid']
                    and d['name'] not in NC_HUERFANAS):
                filas.append({'documento': d['name'], 'so': so_name, 'fecha': d['date'], 'total': d['amount_total'],
                              'resultado': 'REVISAR', 'motivo': 'NC_SIN_TIMBRE_NO_PREVISTA: no se toca'})
    for nombre, so_name in sorted(NC_HUERFANAS.items()):
        if SOLO and so_name not in SOLO:
            continue
        globales = (sos.get(so_name) or {}).get('globales') or []
        res, motivo, d, concs = revisar_nc(odoo, nombre, so_name, lock, globales)
        fila = {'documento': nombre, 'so': so_name, 'fecha': d and d['date'], 'total': d and d['amount_total'],
                'resultado': res, 'motivo': motivo,
                'conciliaciones': '; '.join(f"{c['contra_doc']} ${c['importe']:,.2f} (partial {c['partial']}, "
                                            f"lineas {c['linea_nc']}/{c['linea_contra']})" for c in concs)}
        filas.append(fila)
        if res != 'OK':
            continue
        if not APLICAR:
            fila['resultado'] = 'SE_DESCONCILIARIA_Y_CANCELARIA' if concs else 'SE_CANCELARIA'
            continue
        # Revalidacion justo antes de escribir (fail-closed).
        try:
            res, motivo, d, concs = revisar_nc(odoo, nombre, so_name, lock, globales)
        except Exception as e:
            fila.update(resultado='REVISAR', motivo=f"NO_SE_PUDO_REVALIDAR: {str(e)[:150]}")
            continue
        if res != 'OK':
            fila.update(resultado=res, motivo=motivo)
            continue
        if concs:
            contras = {c['contra_id']: c['contra_doc'] for c in concs}
            antes = {x['id']: a_float(x['amount_residual']) for x in odoo.execute_kw(
                'account.move', 'read', [sorted(contras)], {'fields': ['amount_residual']})}
            _, rec = conciliaciones_nc(odoo, d['id'])
            try:
                ejecutar_sin_retorno(odoo, 'account.move.line', 'remove_move_reconcile', rec)
            except OdooWriteUncertain as e:
                log.warning(f"{nombre}: respuesta incierta al desconciliar ({e}); se confirma leyendo")
            quedan, _ = conciliaciones_nc(odoo, d['id'])
            if quedan:
                fila.update(resultado='REVISAR', motivo=f"NO_SE_DESCONCILIO: siguen {len(quedan)}; no se cancelo")
                continue
            despues = {x['id']: (x['amount_residual'], x['payment_state']) for x in odoo.execute_kw(
                'account.move', 'read', [sorted(contras)], {'fields': ['amount_residual', 'payment_state']})}
            fila['contraparte_despues'] = '; '.join(
                f"{contras[i]} saldo {antes[i]:,.2f} -> {despues[i][0]:,.2f} ({despues[i][1]})" for i in contras)
            for i, nom in contras.items():
                try:
                    odoo.execute_kw('account.move', 'message_post', [i], {
                        'body': (f"Barrido dic (41): se quito la conciliacion con {nombre} "
                                 f"(${sum(c['importe'] for c in concs if c['contra_id'] == i):,.2f}). {nombre} es una "
                                 f"NC sin timbre de la refacturacion de {so_name} (Amazon) y se cancela: no es un "
                                 f"cobro de esta factura, que vuelve a quedar por cobrar."),
                        'message_type': 'comment'})
                except Exception as e:
                    log.warning(f"{nom}: no se pudo postear el chatter: {e}")
        try:
            ejecutar_sin_retorno(odoo, 'account.move', 'button_draft', [d['id']])
            ejecutar_sin_retorno(odoo, 'account.move', 'button_cancel', [d['id']])
        except Exception as e:
            log.warning(f"{nombre}: error al cancelar, se verifica leyendo: {e}")
        estado = odoo.execute_kw('account.move', 'read', [[d['id']]], {'fields': ['state']})[0]['state']
        if estado == 'cancel':
            fila['resultado'] = 'CANCELADA'
            try:
                odoo.execute_kw('account.move', 'message_post', [d['id']], {
                    'body': (f"Barrido dic (41): NC sin timbre cancelada. Revertia la parte de {so_name} en "
                             f"{', '.join(globales)}, que se cancelo en el lote 3; la venta de la SO queda en "
                             f"su factura timbrada."), 'message_type': 'comment'})
            except Exception as e:
                log.warning(f"{nombre}: no se pudo postear el chatter: {e}")
        else:
            fila.update(resultado='REVISAR', motivo=f"QUEDO_EN_{estado.upper()}")
        log.info(f"{nombre}: {fila['resultado']} {fila.get('motivo') or ''}")
    return filas, ['documento', 'so', 'fecha', 'total', 'conciliaciones', 'resultado', 'motivo',
                   'contraparte_despues']


# =============================================================================
# FASE COSTO (y revision)
# =============================================================================

def leer_lineas(odoo, ids):
    if not ids:
        return []
    return odoo.execute_kw('account.move.line', 'read', [sorted(ids)],
                           {'fields': ['id', 'move_id', 'account_id', 'product_id', 'debit', 'credit',
                                       'amount_residual', 'reconciled', 'date', 'parent_state']})


def emparejar(outs, costos):
    """Cada salida abierta con una partida de costo abierta del mismo producto e
    importe. Devuelve (pares, salidas sin pareja, costos sin pareja)."""
    pares, libres = [], list(costos)
    sin = []
    for o in outs:
        c = next((x for x in libres if x['product_id'] == o['product_id']
                  and abs(abs(x['amount_residual']) - o['amount_residual']) < TOL), None)
        if c:
            libres.remove(c)
            pares.append((o, c))
        else:
            sin.append(o)
    return pares, sin, libres


def planear(odoo, so_name, info, base_fila, cuentas):
    """Plan de costo de una SO (solo lectura)."""
    c107, c205 = cuentas['107'], cuentas['205']
    p = {'so': so_name, 'orden_amazon': (base_fila or {}).get('orden_amazon', ''), 'grupo': grupo_de(base_fila),
         'globales': ', '.join(info['globales']), 'costo_foto': info['costo_foto'],
         'acciones': [], 'plan': '', 'motivo': ''}
    so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so_name)]],
                         {'fields': ['id', 'state'], 'limit': 1})
    if not so:
        p.update(plan='REVISAR', motivo='SO_NO_EN_ODOO18')
        return p
    docs = documentos_so(odoo, so[0]['id'], so_name)
    vivas = [d for d in docs if d['move_type'] == 'out_invoice' and d['state'] == 'posted'
             and d['name'] not in info['globales']]
    p['facturas_vivas'] = ', '.join(f"{d['name']}{'' if d['l10n_mx_edi_cfdi_uuid'] else ' (sin timbre)'}"
                                    for d in vivas)
    p['nc_vivas'] = ', '.join(d['name'] for d in docs if d['move_type'] == 'out_refund' and d['state'] == 'posted')

    # Salidas de la SO en las cuentas puente.
    salidas = odoo.execute_kw('account.move.line', 'search_read',
                              [[('move_id.stock_move_id.sale_line_id.order_id', '=', so[0]['id']),
                                ('parent_state', '=', 'posted'), ('account_id', 'in', [c107, c205]),
                                ('debit', '>', 0)]],
                              {'fields': ['id', 'move_id', 'account_id', 'product_id', 'debit', 'credit',
                                          'amount_residual', 'reconciled', 'date']})
    liberadas = {int(k): v for k, v in info['liberadas'].items()}
    abiertas = [s for s in salidas if s['amount_residual'] > 0.005]
    outs = [s for s in abiertas if s['id'] in liberadas]
    previas = [s for s in abiertas if s['id'] not in liberadas]
    p['salida_abierta'] = round(sum(s['amount_residual'] for s in outs), 2)
    p['salida_abierta_desde_antes'] = round(sum(s['amount_residual'] for s in previas), 2)
    p['fecha_salida'] = max((str(s['date']) for s in outs), default='')
    sin_cerrar = [lid for lid in liberadas if lid not in {s['id'] for s in salidas}]
    if sin_cerrar:
        p.update(plan='REVISAR', motivo=f"SALIDA_DE_LA_FOTO_NO_ENCONTRADA: {sin_cerrar}")
        return p
    if not outs:
        p['plan'] = 'NADA'
        p['motivo'] = ('la salida que liberaria la global sigue conciliada (la global sigue viva?)'
                       if liberadas else 'la global no llevaba costo de esta SO')
        if previas:
            p['motivo'] += f"; salida abierta desde antes del lote 3: {p['salida_abierta_desde_antes']:,.2f} (no se toca)"
        return p

    # Costo abierto de las facturas vivas. Las propias de la SO (invoice_origin = SO,
    # como el AB de 01) completas; de una global (INV/2026/00844) solo los productos
    # de esas salidas.
    productos = sorted({s['product_id'][0] for s in outs if s['product_id']})
    propias = [d['id'] for d in vivas if (d['invoice_origin'] or '').strip() == so_name]
    ajenas = [d['id'] for d in vivas if d['id'] not in propias]
    dom = [('display_type', '=', 'cogs'), ('account_id', 'in', [c107, c205]), ('credit', '>', 0),
           ('reconciled', '=', False)]
    campos = {'fields': ['id', 'move_id', 'account_id', 'product_id', 'credit', 'amount_residual', 'date']}
    costos = []
    if propias:
        costos += odoo.execute_kw('account.move.line', 'search_read', [dom + [('move_id', 'in', propias)]], campos)
    if ajenas:
        costos += odoo.execute_kw('account.move.line', 'search_read',
                                  [dom + [('move_id', 'in', ajenas), ('product_id', 'in', productos)]], campos)
    fecha_fact = {d['id']: str(d['invoice_date'] or d['date']) for d in vivas}
    pares, sin, libres = emparejar(outs, costos)
    resto = [c for c in libres if c['move_id'][0] in propias]
    if sin and resto and len({c['move_id'][0] for c in resto}) == 1 and len({c['account_id'][0] for c in resto}) == 1:
        # Kit u otro producto en la factura propia de la SO: por totales.
        pares.append((sin, resto))
        sin, resto = [], []
    if sin:
        sin_cobro = lineas_sin_cobro(odoo, sin, info['globales']) if vivas and not pares else None
        if sin_cobro:
            # SO10022386: una linea a $0.001 (reposicion) que solo facturaba la global
            # cancelada; su costo lo llevaba la global. Ninguna factura viva lo lleva.
            p.update(plan='SIN_COBRO', motivo=(f"linea sin cobro ({sin_cobro}) que solo facturaba la global "
                                               f"cancelada: su costo a 501.01.001, como lo llevaba la global"))
            p['acciones'].append({'tipo': 'SIN_COBRO', 'outs': outs, 'costos': []})
        elif vivas:
            p.update(plan='REVISAR', motivo=(f"SALIDA_SIN_COSTO_EN_FACTURA: {len(sin)} salida(s) por "
                                             f"{sum(s['amount_residual'] for s in sin):,.2f}; facturas {p['facturas_vivas']}"))
        elif p['grupo'] == 'BUSINESS_AB':
            p.update(plan='ESPERA_AB', motivo='su AB no esta en Odoo: corre antes 35 --lote3 --aplicar')
        elif p['grupo'] == 'REEMBOLSADA':
            p.update(plan='DEVUELTA', motivo='reembolsada sin factura: costo a 501.01.001 (decision de Finanzas)')
            p['acciones'].append({'tipo': 'DEVUELTA', 'outs': outs, 'costos': []})
        else:
            p.update(plan='REVISAR', motivo='SIN_FACTURA_VIVA')
        if sin and pares:
            p.update(plan='REVISAR', motivo=f"MIXTO: {p['motivo']}")
            p['acciones'] = []
        return p

    # Todas las salidas tienen su costo en una factura viva.
    for o, c in pares:
        grupo_c = c if isinstance(c, list) else [c]
        grupo_o = o if isinstance(o, list) else [o]
        cuenta = grupo_c[0]['account_id'][0]
        tipo = 'CONCILIAR' if cuenta == c107 else 'RECLASIFICAR'
        p['acciones'].append({'tipo': tipo, 'outs': grupo_o, 'costos': grupo_c,
                              'fecha': max([fecha_fact[x['move_id'][0]] for x in grupo_c]
                                           + [str(x['date']) for x in grupo_o])})
    tipos = sorted({a['tipo'] for a in p['acciones']})
    p['plan'] = '+'.join(tipos)
    p['costo_factura'] = round(sum(abs(c['amount_residual']) for a in p['acciones'] for c in a['costos']), 2)
    p['cuenta_costo_factura'] = ', '.join(sorted({c['account_id'][1].split(' ')[0]
                                                  for a in p['acciones'] for c in a['costos']}))
    p['diferencia_501'] = round(p['costo_factura'] - p['salida_abierta'], 2)
    if 'CONCILIAR' in tipos and any(a['tipo'] == 'CONCILIAR' and abs(
            sum(abs(c['amount_residual']) for c in a['costos']) - sum(o['amount_residual'] for o in a['outs'])) >= TOL
            for a in p['acciones']):
        p['motivo'] = 'CONCILIAR con diferencia: queda residuo en la 107.05.001'
    if resto:
        p['motivo'] = '; '.join(x for x in (p['motivo'], (
            f"costo abierto en la factura sin salida: {sum(abs(c['amount_residual']) for c in resto):,.2f} "
            f"(no se toca)")) if x)
    return p


def lineas_sin_cobro(odoo, salidas, globales):
    """Texto de las lineas de venta de esas salidas si TODAS son sin cobro (precio
    < $0.01) y no tienen factura viva fuera de las globales canceladas; si no, ''."""
    moves = odoo.execute_kw('account.move', 'read', [sorted({s['move_id'][0] for s in salidas})],
                            {'fields': ['stock_move_id']})
    sm = [m['stock_move_id'][0] for m in moves if m['stock_move_id']]
    if len(sm) != len(moves):
        return ''
    sl = {x['sale_line_id'][0] for x in odoo.execute_kw('stock.move', 'read', [sm], {'fields': ['sale_line_id']})
          if x['sale_line_id']}
    if not sl:
        return ''
    lineas = odoo.execute_kw('sale.order.line', 'read', [sorted(sl)],
                             {'fields': ['product_id', 'price_unit', 'product_uom_qty', 'invoice_lines']})
    if any(l['price_unit'] >= 0.01 for l in lineas):
        return ''
    fl = sorted({i for l in lineas for i in l['invoice_lines']})
    vivas = [x for x in (odoo.execute_kw('account.move.line', 'read', [fl], {'fields': ['move_id', 'parent_state']})
                         if fl else [])
             if x['parent_state'] == 'posted' and x['move_id'][1].split(' ')[0] not in globales]
    if vivas:
        return ''
    return ', '.join(f"{(l['product_id'] or [0, ''])[1][:30]} x{l['product_uom_qty']:g} a {l['price_unit']}"
                     for l in lineas)


def diario_ajustes(odoo):
    d = odoo.execute_kw('account.journal', 'search',
                        [[('code', '=', JOURNAL_AJUSTES)] if JOURNAL_AJUSTES else [('type', '=', 'general')]],
                        {'limit': 1})
    if not d:
        raise Exception(f"No hay diario de ajustes ({JOURNAL_AJUSTES or 'tipo general'}).")
    return d[0]


def conciliar(odoo, ids):
    """Concilia las que sigan abiertas y confirma leyendo."""
    abiertas = [x['id'] for x in odoo.execute_kw('account.move.line', 'read', [sorted(ids)],
                                                 {'fields': ['reconciled']}) if not x['reconciled']]
    if len(abiertas) >= 2:
        ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', abiertas)
    return all(x['reconciled'] for x in odoo.execute_kw('account.move.line', 'read', [sorted(ids)],
                                                        {'fields': ['reconciled']}))


def crear_asiento(odoo, p, a, fecha, diario, cuentas):
    """Asiento de RECLASIFICAR, DEVUELTA o SIN_COBRO; devuelve (move_id, nombre). Idempotente por ref."""
    ref = f"{PREFIJO_REF}{p['so']}:{a['tipo']}"
    ya = odoo.execute_kw('account.move', 'search_read', [[('ref', '=', ref), ('state', '!=', 'cancel')]],
                         {'fields': ['id', 'name', 'state']})
    if ya:
        if ya[0]['state'] == 'draft':
            odoo.execute_kw('account.move', 'action_post', [[ya[0]['id']]])
        return ya[0]['id'], ya[0]['name'], True
    salida = round(sum(o['amount_residual'] for o in a['outs']), 2)
    costo = round(sum(abs(c['amount_residual']) for c in a['costos']), 2)
    if a['tipo'] == 'RECLASIFICAR':
        etiqueta = (f"Barrido dic: costo de {p['so']} de la salida ({CUENTA_SALIDA_VIEJA}) a la factura "
                    f"({ACCOUNT_MERC_NO_ENVIADA}) | {p['globales']} cancelada")
        lineas = [(0, 0, {'account_id': cuentas['205'], 'name': etiqueta, 'debit': costo, 'credit': 0.0}),
                  (0, 0, {'account_id': cuentas['107'], 'name': etiqueta, 'debit': 0.0, 'credit': salida})]
        dif = round(costo - salida, 2)
        if abs(dif) >= 0.005:
            lineas.append((0, 0, {'account_id': cuentas['501'], 'name': etiqueta,
                                  'debit': -dif if dif < 0 else 0.0, 'credit': dif if dif > 0 else 0.0}))
    else:
        etiqueta = (f"Barrido dic: costo de {p['so']} (reembolsada; su global {p['globales']} se cancelo)"
                    if a['tipo'] == 'DEVUELTA' else
                    f"Barrido dic: costo de {p['so']} (linea sin cobro; solo la facturaba {p['globales']}, cancelada)")
        lineas = [(0, 0, {'account_id': cuentas['501'], 'name': etiqueta, 'debit': salida, 'credit': 0.0}),
                  (0, 0, {'account_id': cuentas['107'], 'name': etiqueta, 'debit': 0.0, 'credit': salida})]
    try:
        move_id = odoo.execute_kw('account.move', 'create', [{
            'move_type': 'entry', 'journal_id': diario, 'date': fecha, 'ref': ref, 'line_ids': lineas}])
    except OdooWriteUncertain:
        ya = odoo.execute_kw('account.move', 'search', [[('ref', '=', ref), ('state', '!=', 'cancel')]])
        if not ya:
            raise
        move_id = ya[0]
    odoo.execute_kw('account.move', 'action_post', [[move_id]])
    m = odoo.execute_kw('account.move', 'read', [[move_id]], {'fields': ['name', 'state', 'date']})[0]
    if m['state'] != 'posted' or str(m['date']) != fecha:
        raise Exception(f"el asiento {m['name']} quedo {m['state']} con fecha {m['date']} (se pidio {fecha})")
    return move_id, m['name'], False


def aplicar_plan(odoo, p, info, diario, cuentas, lock):
    hechos, notas = [], []
    for a in p['acciones']:
        outs = [o['id'] for o in a['outs']]
        costos = [c['id'] for c in a['costos']]
        if a['tipo'] == 'CONCILIAR':
            ok = conciliar(odoo, outs + costos)
            hechos.append('CONCILIADO' if ok else 'CONCILIADO_PARCIAL')
            continue
        if a['tipo'] in ('DEVUELTA', 'SIN_COBRO'):
            fecha = info['fecha_global'] if DEVUELTAS == 'global' else DEVUELTAS
        else:
            fecha = a['fecha']
        if fecha <= lock:
            notas.append(f"PERIODO_CERRADO: {fecha} con candado {lock}")
            hechos.append('REVISAR')
            continue
        move_id, nombre, existia = crear_asiento(odoo, p, a, fecha, diario, cuentas)
        p['asiento'] = nombre
        nuevas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', move_id)]],
                                 {'fields': ['id', 'account_id', 'reconciled']})
        l107 = [x['id'] for x in nuevas if x['account_id'][0] == cuentas['107']]
        l205 = [x['id'] for x in nuevas if x['account_id'][0] == cuentas['205']]
        ok = conciliar(odoo, outs + l107)
        if a['tipo'] == 'RECLASIFICAR':
            ok = conciliar(odoo, costos + l205) and ok
        hechos.append(('YA_EXISTIA_' if existia else '') + ('ASENTADO' if ok else 'ASENTADO_CONCILIACION_PARCIAL'))
    return ' + '.join(hechos), '; '.join(notas)


def fase_costo(odoo, sos):
    cuentas = {'107': get_account_id(odoo, CUENTA_SALIDA_VIEJA), '205': get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA),
               '501': get_account_id(odoo, CUENTA_COSTO)}
    base = B.cargar_base_completa(set(sos))
    lock = candado(odoo)
    diario = diario_ajustes(odoo) if APLICAR and FASE == 'costo' else None
    if DEVUELTAS and DEVUELTAS != 'global' and not (len(DEVUELTAS) == 10 and DEVUELTAS[4] == '-'):
        sys.exit("--devueltas: 'global' o una fecha AAAA-MM-DD")
    filas = []
    for so_name in sorted(sos):
        info = sos[so_name]
        try:
            p = planear(odoo, so_name, info, base.get(so_name), cuentas)
        except Exception as e:
            p = {'so': so_name, 'plan': 'REVISAR', 'motivo': f"ERROR_AL_PLANEAR: {str(e)[:150]}", 'acciones': []}
        p['resultado'] = p['plan']
        accionable = p['acciones'] and p['plan'] != 'REVISAR'
        if FASE == 'costo' and accionable:
            if p['plan'] in ('DEVUELTA', 'SIN_COBRO') and not DEVUELTAS:
                p['resultado'] = 'PENDIENTE_FINANZAS'
            elif not APLICAR:
                p['resultado'] = f"SE_HARIA {p['plan']}"
            else:
                # Revalidacion justo antes de escribir (fail-closed).
                try:
                    p2 = planear(odoo, so_name, info, base.get(so_name), cuentas)
                except Exception as e:
                    p2 = {'plan': 'REVISAR', 'motivo': f"NO_SE_PUDO_REVALIDAR: {str(e)[:150]}", 'acciones': []}
                if p2['plan'] != p['plan'] or not p2['acciones']:
                    p.update(resultado='REVISAR', motivo=f"CAMBIO_AL_REVALIDAR: {p2['plan']} {p2.get('motivo', '')}")
                else:
                    p = dict(p2, resultado=p2['plan'])
                    try:
                        p['resultado'], nota = aplicar_plan(odoo, p, info, diario, cuentas, lock)
                        if nota:
                            p['motivo'] = '; '.join(x for x in (p.get('motivo'), nota) if x)
                    except Exception as e:
                        p.update(resultado='REVISAR', motivo=f"ERROR_AL_APLICAR: {str(e)[:200]} (verifica leyendo)")
                log.info(f"{so_name}: {p['resultado']} {p.get('asiento') or ''} {p.get('motivo') or ''}")
        filas.append(p)
    return filas, ['so', 'orden_amazon', 'grupo', 'globales', 'facturas_vivas', 'nc_vivas', 'costo_foto',
                   'salida_abierta', 'salida_abierta_desde_antes', 'fecha_salida', 'costo_factura',
                   'cuenta_costo_factura', 'diferencia_501', 'plan', 'resultado', 'asiento', 'motivo']


# =============================================================================

def main():
    validar_entorno()
    if FASE not in ('revision', 'nc', 'costo'):
        sys.exit("--fase revision | nc | costo")
    if APLICAR and FASE == 'revision':
        sys.exit("--aplicar va con --fase nc o --fase costo")
    foto = cargar_foto()
    sos = sos_fuera_grupo_a(foto)
    log.info(f"SO de la foto fuera del grupo A: {len(sos)}")
    odoo = OdooModelProxy(timeout=300)
    lectura = B.SoloLectura(odoo)
    trabajo = odoo if APLICAR else lectura

    if FASE == 'nc':
        filas, columnas = fase_nc(trabajo, sos)
    else:
        filas, columnas = fase_costo(trabajo, sos)
        if FASE == 'revision':
            nc, _ = fase_nc(lectura, sos)
            por_so = defaultdict(list)
            for n in nc:
                por_so[n['so']].append(f"{n['documento']} {n['resultado'].replace('OK', 'SE_CANCELARIA')}")
            for f in filas:
                f['nc_huerfana'] = '; '.join(por_so.get(f['so'], []))
            columnas = columnas[:6] + ['nc_huerfana'] + columnas[6:]

    pasada = 'aplicar' if APLICAR else 'simulacion'
    ruta = B.ruta_salida(f'lote3_resto_{FASE}_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, filas, columnas)

    log.info('')
    log.info(f"=== 41 lote 3, SO de las globales fuera del grupo A ({FASE}, {pasada}, {ENTORNO}) ===")
    if FASE == 'nc':
        for f in filas:
            log.info(f"   {f['documento']:<18} {f['so']:<12} {f['resultado']:<14} {f.get('motivo') or ''}")
    else:
        por = Counter((f.get('grupo', ''), f['resultado']) for f in filas)
        for (g, r), n in sorted(por.items()):
            imp = sum(f.get('salida_abierta') or 0 for f in filas if f.get('grupo', '') == g and f['resultado'] == r)
            log.info(f"   {g:<14} {r:<34} {n:>3} SO   salida abierta {imp:>11,.2f}")
    log.info(f"CSV: {ruta}")


if __name__ == '__main__':
    main()
