"""
11_loader_amz_retornos.py
-------------------------
RETORNO DEL PRODUCTO EN DEVOLUCIONES AMAZON (tipo B)

Flujo de devoluciones v4 de Finanzas, paso 4, y correo de Jero del 1-dic-2026
(punto 4 de su hoja de ruta). Cuando el producto regresa, el almacen ya hace su
asiento natural:
    Dr 115.01.001 Inventario / Cr 205.06.003 Mercancias facturadas - no enviadas
Este script agrega la reclasificacion, con la fecha del retorno y exista o no
la NC:
    Dr 205.06.003 Mercancias facturadas - no enviadas / Cr 107.06.001 Devoluciones en transito
La 205.06.003 se concilia contra el asiento del retorno y la 107.06.001 queda
abierta hasta que la NC tipo B (que la cargo al publicarse) la concilia. Efecto
neto de una devolucion completa: Dr 115.01.001 / Cr 501.01.001. Mismo esquema
que las NC de MeLi (sweep_returns y link_returns_to_nc del 06 de ML).

QUE RETORNOS
  Movimientos de almacen 'done' desde el cliente (ubicacion origen de tipo
  cliente) de SO del equipo Amazon, con fecha desde AMZ_RET_DESDE. Solo
  productos que salieron en esa misma SO (un kit regresa por componente; un
  producto ajeno o una SO sin salida no se reclasifica). FBA no registra sus
  retornos en Odoo, asi que esos no aparecen (Finanzas lo revisa).
  Retornos en periodo cerrado: se listan y se dejan para la reapertura.

RETORNOS YA CONCILIADOS (correo de Jero, 8-dic-2026)
  Si el retorno es anterior a la factura (RDEV/2026/01040: factura del
  31-oct, retorno del 28-oct), Odoo concilia la 205.06.003 del retorno con la
  de la salida y la de la factura queda abierta. Se reclasifican igual, pero la
  205.06.003 de la reclasificacion se concilia contra la de la factura.

ESPERA A LA FACTURA (correo de Jero, 9-dic-2026)
  Un retorno puede llegar antes que la factura. Si la SO no tiene factura
  publicada (ni NC), el AUTORET no se crea: queda pendiente y cada corrida lo
  vuelve a evaluar. Cada corrida revisa TODOS los retornos desde AMZ_RET_DESDE
  (1-oct), no una ventana movil, asi que ninguno se saltea. Van al reporte
  retornos_pendientes_<fecha>.csv con su motivo:
    ESPERA_FACTURA          la SO aun esta dentro del plazo de facturacion
    DESPACHO_SIN_FACTURAR   pasaron AMZ_RET_PLAZO_FACTURA_DIAS desde la orden y
                            sigue sin factura
    EN_REVISION             retornos que Finanzas revisa con Operaciones
                            (AMZ_RET_EN_REVISION)
    PERIODO_CERRADO         el retorno cae en un periodo cerrado

CENTAVOS (correo de Jero, 9-dic-2026, punto 4)
  Cuando la reclasificacion se concilia contra la factura, el costo del
  retorno no siempre es el de la factura y la 205.06.003 queda con centavos.
  El ajuste mensual (AUTOCOGS, 11_ajuste_cogs_205.py) no los toma: omite las
  SO con devolucion y no ve estos asientos. Aqui, un residuo de hasta $1.00
  se lleva a 501.01.001 (asiento AUTORETAJ:<retorno>) y se concilia.

ORDEN EN KESTRA
  Despues de 07 y 08: cada corrida reclasifica los retornos nuevos y concilia
  las NC tipo B nuevas contra los retornos ya reclasificados.

BLINDAJES
  Idempotente por ref AUTORET:<retorno>: si el asiento ya existe no se crea
  otro. Solo se concilia lo que esta abierto. Concurrencia 1.

VARIABLES
  AMZ_REFUNDS_DRY_RUN   true = solo cuenta lo que haria
  AMZ_RET_DESDE         fecha minima del retorno (default 2026-10-01, inicio
                        del flujo de NC de Amazon)
  AMZ_RET_ORDENES       solo estas ordenes de Amazon (separadas por coma)
  AMZ_RET_PLAZO_FACTURA_DIAS  dias desde la orden para considerar el despacho
                        sin facturar (default 10: 5 de gracia de 01 y margen)
  AMZ_RET_EN_REVISION   retornos que se dejan pendientes (separados por coma)
"""

import os
import sys
import csv
import logging
import xmlrpc.client
from datetime import datetime, timedelta

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

_dir = os.path.dirname(os.path.abspath(__file__))
for _p in (_dir, os.path.normpath(os.path.join(_dir, '..', '..', 'billing_processes', 'amazon'))):
    if os.path.exists(os.path.join(_p, '_amz_common.py')):
        if _p not in sys.path:
            sys.path.append(_p)
        break

from _amz_common import (
    ENTORNO, ACCOUNT_DEV_TRANSITO, ACCOUNT_MERC_NO_ENVIADA,
    validar_entorno, banner, notify_slack, OdooModelProxy, get_account_id,
    get_amazon_team_ids, a_float,
)

DRY_RUN = os.getenv('AMZ_REFUNDS_DRY_RUN', 'false').lower().strip() in ('1', 'true', 'si')
DESDE = os.getenv('AMZ_RET_DESDE', '2026-10-01').strip()
ORDENES = [o.strip() for o in os.getenv('AMZ_RET_ORDENES', '').split(',') if o.strip()]
RET_PREFIX = 'AUTORET:'
AJ_PREFIX = 'AUTORETAJ:'
NC_PREFIX = 'AUTONC:'
DIARIO_MISC = 'MISC'
ACCOUNT_COSTO_VENTA = '501.01.001'
TOLERANCIA_CENTAVOS = 1.00
PLAZO_FACTURA_DIAS = int(os.getenv('AMZ_RET_PLAZO_FACTURA_DIAS', '10'))
# WH/DEV/06917 (SO10335722): Amazon cancelo sin cobrar, pero salio el 13-oct y
# volvio el 16-oct. Finanzas lo revisa con Operaciones (correo de Jero, 9-dic).
EN_REVISION = {p.strip() for p in os.getenv('AMZ_RET_EN_REVISION', 'WH/DEV/06917').split(',')
               if p.strip()}
REPORTE = ['retorno', 'so', 'orden', 'fecha_retorno', 'importe', 'motivo', 'detalle']


def leer(odoo, modelo, dominio, campos, **kw):
    return odoo.execute_kw(modelo, 'search_read', [dominio], dict(fields=campos, **kw))


def en_lotes(ids, n=500):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def conciliar(odoo, ids):
    try:
        odoo.execute_kw('account.move.line', 'reconcile', [ids])
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            raise


def asiento_retorno(odoo, ref, diario, fecha, lineas):
    """Asiento idempotente por ref. Devuelve su id publicado."""
    existe = odoo.execute_kw('account.move', 'search',
                             [[('ref', '=', ref), ('state', '!=', 'cancel')]], {'limit': 1})
    move_id = existe[0] if existe else odoo.execute_kw('account.move', 'create', [{
        'move_type': 'entry', 'journal_id': diario, 'date': fecha, 'ref': ref,
        'line_ids': [(0, 0, l) for l in lineas]}])
    if odoo.execute_kw('account.move', 'read', [[move_id]], {'fields': ['state']})[0]['state'] == 'draft':
        try:
            odoo.execute_kw('account.move', 'action_post', [[move_id]])
        except xmlrpc.client.Fault as e:
            if 'cannot marshal None' not in (e.faultString or ''):
                raise
    return move_id


def ligar_nc(odoo, cfg, so_id, so_name):
    """Concilia en la 107.06.001 el costo de las NC tipo B de la SO (Debe)
    contra los creditos abiertos de las reclasificaciones de sus retornos
    (Haber). Devuelve el texto de lo que quedo."""
    de_nc = leer(odoo, 'account.move.line', [
        ('account_id', '=', cfg['107']), ('debit', '>', 0), ('reconciled', '=', False),
        ('parent_state', '=', 'posted'), ('move_id.move_type', '=', 'out_refund'),
        ('move_id.ref', '=like', NC_PREFIX + '%'), ('move_id.invoice_origin', '=', so_name)],
        ['id', 'amount_residual'])
    if not de_nc:
        return 'sin NC tipo B aun: queda abierto en 107.06.001'
    refs = [RET_PREFIX + p['name'] for p in leer(odoo, 'stock.picking', [
        ('sale_id', '=', so_id), ('state', '=', 'done'), ('location_id.usage', '=', 'customer')], ['name'])]
    de_ret = leer(odoo, 'account.move.line', [
        ('account_id', '=', cfg['107']), ('credit', '>', 0), ('reconciled', '=', False),
        ('parent_state', '=', 'posted'), ('move_id.ref', 'in', refs)], ['id']) if refs else []
    if not de_ret:
        return 'NC tipo B sin retorno reclasificado'
    antes = sum(a_float(l['amount_residual']) for l in de_nc)
    if not DRY_RUN:
        conciliar(odoo, [l['id'] for l in de_nc + de_ret])
    despues = sum(a_float(l['amount_residual']) for l in odoo.execute_kw(
        'account.move.line', 'read', [[l['id'] for l in de_nc]], {'fields': ['amount_residual']}))
    return f"conciliado {antes - despues:,.2f} con la NC; abierto {despues:,.2f}"


def retornos_por_reclasificar(odoo, cfg):
    """Lineas de 205.06.003 (Haber) de asientos de retorno de SO de Amazon,
    abiertas o ya conciliadas (estas, si su retorno no tiene AUTORET)."""
    dominio = [('account_id', '=', cfg['205']), ('credit', '>', 0),
               ('parent_state', '=', 'posted'), ('date', '>=', DESDE),
               ('move_id.stock_move_id.picking_id.location_id.usage', '=', 'customer'),
               ('move_id.stock_move_id.picking_id.sale_id.team_id', 'in', cfg['equipos'])]
    if ORDENES:
        dominio.append(('move_id.stock_move_id.picking_id.sale_id.channel_order_reference', 'in', ORDENES))
    return leer(odoo, 'account.move.line', dominio,
                ['id', 'move_id', 'product_id', 'amount_residual', 'credit', 'reconciled', 'date'],
                order='date, id')


def de_la_factura(odoo, cfg, so_name, productos):
    """205.06.003 (Haber) abierta de las facturas de la SO: la contrapartida de
    un retorno cuya 205.06.003 ya estaba conciliada. Primero las lineas de los
    mismos productos. Si no hay (la factura trae el kit y el retorno sus
    componentes), las demas, pero solo si la SO ya no tiene salidas
    pendientes: con una salida pendiente ese saldo es de la salida."""
    lineas = leer(odoo, 'account.move.line', [
        ('account_id', '=', cfg['205']), ('credit', '>', 0), ('reconciled', '=', False),
        ('parent_state', '=', 'posted'), ('move_id.move_type', '=', 'out_invoice'),
        ('move_id.invoice_origin', '=', so_name)], ['id', 'product_id'])
    mismas = [l['id'] for l in lineas if l['product_id'] and l['product_id'][0] in productos]
    if mismas or not lineas:
        return mismas
    pendientes = odoo.execute_kw('stock.picking', 'search_count', [[
        ('sale_id.name', '=', so_name), ('picking_type_code', '=', 'outgoing'),
        ('state', 'not in', ['done', 'cancel'])]])
    return [] if pendientes else [l['id'] for l in lineas]


def cerrar_centavos(odoo, cfg, ids, retorno, so, fecha):
    """Si las lineas de 205.06.003 conciliadas juntas (reclasificacion y
    factura) dejan un residuo de hasta $1.00, es diferencia de costo entre el
    retorno y la factura: se lleva a 501.01.001 y se concilia (punto 4 de Jero,
    9-dic-2026). Devuelve el residuo cerrado o 0.0."""
    lineas = odoo.execute_kw('account.move.line', 'read', [ids],
                             {'fields': ['amount_residual', 'reconciled']})
    abiertas = [l for l in lineas if not l['reconciled'] and abs(a_float(l['amount_residual'])) > 0.005]
    residuo = round(sum(a_float(l['amount_residual']) for l in abiertas), 2)
    if not abiertas or abs(residuo) < 0.005 or abs(residuo) > TOLERANCIA_CENTAVOS:
        return 0.0
    if DRY_RUN:
        return residuo
    etiqueta = (f"Ajuste al COGS por diferencia de costo entre retorno y factura | "
                f"{retorno} | {so['name']}")
    # residuo > 0: la 205.06.003 quedo deudora -> se acredita contra el costo.
    asiento = [{'account_id': cfg['205'], 'partner_id': so['partner_id'][0], 'name': etiqueta,
                'debit': max(-residuo, 0), 'credit': max(residuo, 0)},
               {'account_id': cfg['501'], 'partner_id': so['partner_id'][0], 'name': etiqueta,
                'debit': max(residuo, 0), 'credit': max(-residuo, 0)}]
    move_id = asiento_retorno(odoo, AJ_PREFIX + retorno, cfg['diario'], fecha, asiento)
    mia = odoo.execute_kw('account.move.line', 'search', [[
        ('move_id', '=', move_id), ('account_id', '=', cfg['205']), ('reconciled', '=', False)]])
    if mia:
        conciliar(odoo, [l['id'] for l in abiertas] + mia)
    return residuo


def facturadas(odoo, sos):
    """Nombres de las SO con factura publicada (o NC): por invoice_ids y por
    invoice_origin, como 07."""
    ids = {i for s in sos.values() for i in s['invoice_ids']}
    publicadas = set()
    for ch in en_lotes(ids):
        publicadas |= {m['id'] for m in odoo.execute_kw('account.move', 'read', [ch], {
            'fields': ['move_type', 'state']}) if m['state'] == 'posted'
            and m['move_type'] in ('out_invoice', 'out_refund')}
    nombres = {s['name'] for s in sos.values() if publicadas & set(s['invoice_ids'])}
    for ch in en_lotes(sorted(s['name'] for s in sos.values())):
        nombres |= {m['invoice_origin'] for m in leer(odoo, 'account.move', [
            ('move_type', 'in', ['out_invoice', 'out_refund']), ('state', '=', 'posted'),
            ('invoice_origin', 'in', ch)], ['invoice_origin'])}
    return nombres


def run():
    validar_entorno()
    odoo = OdooModelProxy()
    compania = leer(odoo, 'res.company', [], ['fiscalyear_lock_date', 'sale_lock_date'], limit=1)[0]
    cfg = {'205': get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA),
           '107': get_account_id(odoo, ACCOUNT_DEV_TRANSITO),
           '501': get_account_id(odoo, ACCOUNT_COSTO_VENTA),
           'equipos': get_amazon_team_ids(odoo),
           'diario': odoo.execute_kw('account.journal', 'search', [[('code', '=', DIARIO_MISC)]], {'limit': 1})[0],
           'cierre': max([str(d) for d in (compania['fiscalyear_lock_date'], compania['sale_lock_date']) if d] or [''])}
    lineas = retornos_por_reclasificar(odoo, cfg)
    log.info(f"{len(lineas)} linea(s) de retorno abiertas en {ACCOUNT_MERC_NO_ENVIADA} desde {DESDE}"
             f"{' | DRY_RUN: no se escribe' if DRY_RUN else ''}")

    # retorno de cada linea: asiento de valuacion -> stock.move -> picking -> SO
    smove = {}
    for ch in en_lotes({l['move_id'][0] for l in lineas}):
        smove.update({m['id']: m['stock_move_id'][0] for m in odoo.execute_kw(
            'account.move', 'read', [ch], {'fields': ['stock_move_id']}) if m['stock_move_id']})
    picking_de = {}
    for ch in en_lotes(set(smove.values())):
        picking_de.update({m['id']: m['picking_id'][0] for m in odoo.execute_kw(
            'stock.move', 'read', [ch], {'fields': ['picking_id']}) if m['picking_id']})
    pickings = {}
    for ch in en_lotes(set(picking_de.values())):
        pickings.update({p['id']: p for p in odoo.execute_kw(
            'stock.picking', 'read', [ch], {'fields': ['name', 'sale_id']})})
    sos, salio = {}, {}
    for ch in en_lotes({p['sale_id'][0] for p in pickings.values() if p['sale_id']}):
        sos.update({s['id']: s for s in odoo.execute_kw(
            'sale.order', 'read', [ch], {'fields': ['name', 'partner_id', 'channel_order_reference',
                                                    'date_order', 'invoice_ids']})})
        salidas = {p['id']: p['sale_id'][0] for p in leer(odoo, 'stock.picking', [
            ('sale_id', 'in', ch), ('state', '=', 'done'), ('location_dest_id.usage', '=', 'customer')],
            ['sale_id'])}
        for ch2 in en_lotes(salidas):
            for m in leer(odoo, 'stock.move', [('picking_id', 'in', ch2), ('state', '=', 'done')],
                          ['product_id', 'picking_id']):
                salio.setdefault(salidas[m['picking_id'][0]], set()).add(m['product_id'][0])

    hechos = {m['ref'] for ch in en_lotes({RET_PREFIX + p['name'] for p in pickings.values()})
              for m in leer(odoo, 'account.move', [('ref', 'in', ch), ('state', '!=', 'cancel')], ['ref'])}
    por_picking = {}
    for l in lineas:
        pid = picking_de.get(smove.get(l['move_id'][0]))
        if pid:
            por_picking.setdefault(pid, []).append(l)

    con_factura = facturadas(odoo, sos)
    hoy = datetime.now().date()
    conteo, errores, sos_tocadas, pendientes = {}, [], set(), []
    sumar = lambda k, n=1: conteo.__setitem__(k, round(conteo.get(k, 0) + n, 2))
    for pid, plineas in por_picking.items():
        pick = pickings[pid]
        so = sos.get(pick['sale_id'][0]) if pick['sale_id'] else None
        if not so:
            continue
        if RET_PREFIX + pick['name'] in hechos:
            plineas = [l for l in plineas if not l['reconciled']]
        validas = [l for l in plineas if l['product_id'] and l['product_id'][0] in salio.get(so['id'], set())]
        abiertas = [l for l in validas if not l['reconciled']]
        # Ya conciliado con la salida (retorno anterior a la factura): todo el
        # retorno se reclasifica contra la factura. Si es mixto, solo lo abierto.
        preconciliado = bool(validas) and not abiertas
        if not preconciliado:
            validas = abiertas
        if not plineas:
            continue
        if len(validas) < len(plineas) and not preconciliado:
            sumar('lineas de producto que no salio en la SO (no se reclasifican)', len(plineas) - len(validas))
        if not validas:
            continue
        fecha = max(l['date'] for l in validas)
        importe = round(sum(a_float(l['credit']) if preconciliado else -a_float(l['amount_residual'])
                            for l in validas), 2)
        # Sin factura de la SO no hay AUTORET: pendiente y se reintenta.
        motivo, detalle = None, ''
        if pick['name'] in EN_REVISION:
            motivo, detalle = 'EN_REVISION', 'Finanzas lo revisa con Operaciones'
        elif so['name'] not in con_factura:
            vence = (datetime.fromisoformat(str(so['date_order'])[:19])
                     + timedelta(days=PLAZO_FACTURA_DIAS)).date()
            if vence < hoy:
                motivo, detalle = ('DESPACHO_SIN_FACTURAR', f"orden del {str(so['date_order'])[:10]}; "
                                   f"pasaron {PLAZO_FACTURA_DIAS} dias y la SO sigue sin factura")
            else:
                motivo, detalle = 'ESPERA_FACTURA', f"la SO aun no tiene factura (plazo al {vence})"
        periodo = 'cerrado' if cfg['cierre'] and fecha <= cfg['cierre'] else 'abierto'
        if not motivo and periodo == 'cerrado':
            motivo, detalle = 'PERIODO_CERRADO', f"cierre al {cfg['cierre']}; se deja para la reapertura"
        if motivo:
            pendientes.append({'retorno': pick['name'], 'so': so['name'],
                               'orden': so['channel_order_reference'] or '', 'fecha_retorno': fecha,
                               'importe': importe, 'motivo': motivo, 'detalle': detalle})
            sumar(f"retornos pendientes: {motivo}")
            log.info(f"PENDIENTE {motivo}: {pick['name']} {so['name']} {fecha} {importe:,.2f} ({detalle})")
            continue
        if preconciliado:
            sumar(f"retornos ya conciliados con la salida, en periodo {periodo}")
        sumar(f"retornos en periodo {periodo}")
        sumar(f"importe en periodo {periodo}", importe)
        if DRY_RUN:
            log.info(f"RECLASIFICARIA {pick['name']} {so['name']} {fecha} {importe:,.2f}"
                     f"{' contra la factura' if preconciliado else ''} | "
                     f"{ligar_nc(odoo, cfg, so['id'], so['name'])}")
            continue
        try:
            etiqueta = f"Retorno {pick['name']} - {so['name']} ({so['channel_order_reference']})"
            asiento = [{'account_id': cfg['205'], 'partner_id': so['partner_id'][0],
                        'product_id': l['product_id'][0],
                        'debit': round(a_float(l['credit']) if preconciliado else -a_float(l['amount_residual']), 2),
                        'credit': 0, 'name': etiqueta} for l in validas]
            asiento.append({'account_id': cfg['107'], 'partner_id': so['partner_id'][0],
                            'debit': 0, 'credit': importe, 'name': etiqueta})
            move_id = asiento_retorno(odoo, RET_PREFIX + pick['name'], cfg['diario'], fecha, asiento)
            mias = odoo.execute_kw('account.move.line', 'search', [[
                ('move_id', '=', move_id), ('account_id', '=', cfg['205']), ('reconciled', '=', False)]])
            contra = (de_la_factura(odoo, cfg, so['name'], {l['product_id'][0] for l in validas})
                      if preconciliado else [l['id'] for l in validas])
            if mias and contra:
                conciliar(odoo, mias + contra)
                centavos = (cerrar_centavos(odoo, cfg, mias + contra, pick['name'], so, fecha)
                            if preconciliado else 0.0)
                if centavos:
                    sumar(f"centavos de retornos llevados a {ACCOUNT_COSTO_VENTA}")
                    sumar(f"importe de centavos a {ACCOUNT_COSTO_VENTA}", centavos)
            elif mias and preconciliado:
                log.warning(f"{pick['name']}: la factura de {so['name']} no tiene "
                            f"{ACCOUNT_MERC_NO_ENVIADA} abierta; la reclasificacion queda abierta")
            sos_tocadas.add(so['id'])
            sumar('reclasificados contra la factura' if preconciliado else 'reclasificados')
            log.info(f"{so['name']} {pick['name']} {fecha} {importe:,.2f} "
                     f"{ACCOUNT_MERC_NO_ENVIADA} -> {ACCOUNT_DEV_TRANSITO} | "
                     f"{ligar_nc(odoo, cfg, so['id'], so['name'])}")
        except Exception as e:
            errores.append(f"{pick['name']}: {str(e)[:300]}")
            log.error(f"RETORNO ERROR {pick['name']}: {str(e)[:500]}")

    # Reclasificaciones con la 205.06.003 abierta (retorno anterior a la
    # factura): se concilian contra la factura en cuanto esta tenga saldo.
    # Si solo quedan centavos (ya se concilio contra la factura), van a 501.01.001.
    sueltas = leer(odoo, 'account.move.line', [
        ('account_id', '=', cfg['205']), ('debit', '>', 0), ('reconciled', '=', False),
        ('parent_state', '=', 'posted'), ('move_id.ref', '=like', RET_PREFIX + '%')],
        ['id', 'move_id', 'product_id', 'debit', 'amount_residual', 'date'])
    refs = {m['id']: m['ref'][len(RET_PREFIX):] for m in odoo.execute_kw('account.move', 'read', [
        list({l['move_id'][0] for l in sueltas})], {'fields': ['ref']})} if sueltas else {}
    so_de = {p['name']: p['sale_id'] for p in leer(odoo, 'stock.picking', [
        ('name', 'in', sorted(set(refs.values())))], ['name', 'sale_id']) if p['sale_id']}
    so_datos = {s['id']: s for s in odoo.execute_kw('sale.order', 'read', [
        sorted({v[0] for v in so_de.values()})], {'fields': ['name', 'partner_id']})} if so_de else {}
    for l in sueltas:
        retorno = refs.get(l['move_id'][0])
        so = so_datos.get((so_de.get(retorno) or [None])[0])
        fecha = l['date'] if not cfg['cierre'] or l['date'] > cfg['cierre'] else hoy.isoformat()
        contra = (de_la_factura(odoo, cfg, so['name'], {l['product_id'][0]} if l['product_id'] else set())
                  if so else [])
        if contra:
            if not DRY_RUN:
                conciliar(odoo, [l['id']] + contra)
            sumar(f"reclasificaciones con {ACCOUNT_MERC_NO_ENVIADA} conciliadas contra la factura")
            log.info(f"{retorno} {so['name']}: {ACCOUNT_MERC_NO_ENVIADA} conciliada contra la factura")
            centavos = 0.0 if DRY_RUN else cerrar_centavos(odoo, cfg, [l['id']] + contra, retorno, so, fecha)
        elif so and abs(a_float(l['amount_residual'])) < a_float(l['debit']) - 0.005:
            # Ya conciliada en parte contra la factura: lo que queda son centavos.
            centavos = cerrar_centavos(odoo, cfg, [l['id']], retorno, so, fecha)
            if not centavos:
                sumar(f"reclasificaciones con {ACCOUNT_MERC_NO_ENVIADA} con residuo mayor a $1.00")
        else:
            sumar(f"reclasificaciones con {ACCOUNT_MERC_NO_ENVIADA} abierta, sin saldo en la factura")
            continue
        if centavos:
            sumar(f"centavos de retornos llevados a {ACCOUNT_COSTO_VENTA}")
            sumar(f"importe de centavos a {ACCOUNT_COSTO_VENTA}", centavos)
            log.info(f"{retorno} {so['name']}: residuo {centavos:+,.2f} de {ACCOUNT_MERC_NO_ENVIADA} "
                     f"a {ACCOUNT_COSTO_VENTA}{' (DRY_RUN)' if DRY_RUN else ''}")

    # NC tipo B nuevas contra retornos ya reclasificados en corridas anteriores.
    nc_abiertas = leer(odoo, 'account.move.line', [
        ('account_id', '=', cfg['107']), ('debit', '>', 0), ('reconciled', '=', False),
        ('parent_state', '=', 'posted'), ('move_id.move_type', '=', 'out_refund'),
        ('move_id.ref', '=like', NC_PREFIX + '%')], ['move_id'])
    origenes = {m['invoice_origin'] for m in odoo.execute_kw('account.move', 'read', [
        list({l['move_id'][0] for l in nc_abiertas})], {'fields': ['invoice_origin']})} if nc_abiertas else set()
    for so in leer(odoo, 'sale.order', [('name', 'in', sorted(o for o in origenes if o))], ['id', 'name']):
        if so['id'] in sos_tocadas:
            continue
        texto = ligar_nc(odoo, cfg, so['id'], so['name'])
        if texto.startswith('conciliado'):
            sumar('NC tipo B conciliadas con un retorno anterior')
            log.info(f"{so['name']}: {texto}")

    log.info('')
    for clave, n in sorted(conteo.items()):
        log.info(f"  {clave:<62}{n:>14,}")
    if pendientes:
        salida = os.path.join(_dir, f"retornos_pendientes_{datetime.now():%Y%m%d_%H%M}.csv")
        with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
            writer = csv.DictWriter(fh, fieldnames=REPORTE)
            writer.writeheader()
            writer.writerows(sorted(pendientes, key=lambda p: (p['motivo'], p['fecha_retorno'])))
        log.info(f"RETORNOS PENDIENTES ({len(pendientes)}): {salida}")
    if errores and ENTORNO == 'prod' and not DRY_RUN:
        notify_slack(f":warning: Retornos Amazon: {len(errores)} retorno(s) sin reclasificar "
                     f"(11_loader_amz_retornos.py).")


if __name__ == '__main__':
    banner('RETORNOS DE DEVOLUCIONES -- AMAZON')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en los retornos: {e}')
        sys.exit(1)
