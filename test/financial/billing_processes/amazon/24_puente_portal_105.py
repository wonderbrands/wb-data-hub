"""
24_puente_portal_105.py -- USO UNICO. Pares de refacturacion del portal
(hoja de ruta 27-nov, punto 4; aprobado por Finanzas el 7-dic; ampliado con
las 31 NC abiertas del correo de Jero del 8-dic).

Cuando un cliente refactura en el portal (usuario Public user), Odoo emite una
NC contra nuestra factura a publico general (relacion 01 por
l10n_mx_edi_cfdi_origin, sin reversed_entry_id) y una factura nueva a su RFC.
Hasta el 1-dic la NC del portal quedaba en 105.01.001 (CLIENTES NACIONALES) y
nuestra factura en 105.01.006 (CxC Amazon): en cuentas distintas Odoo no las
puede conciliar, y las dos quedan con saldo.

Casos:
  PUENTE       NC en 105.01.001 y factura PG en 105.01.006, las dos con saldo.
               Asiento puente por el menor de los dos saldos:
                  cargo 105.01.001 (partner de la NC)     -> se concilia con la NC
                  abono 105.01.006 (partner de la factura) -> se concilia con la factura
  DIRECTO      NC y factura en la misma CxC: se concilian entre si, sin asiento.
  MOVER_COBRO  La factura PG ya estaba pagada por un cobro de Amazon (PAMZ,
               aplicado antes de que el cliente refacturara) y la factura al
               RFC del portal quedo con el saldo. Correccion de Finanzas
               (8-dic): el cobro va a la factura al RFC y la NC pasa por el
               puente contra la factura PG.
                  1. Se cancela el PAMZ (no esta timbrado; su linea de la
                     102.02.008 no esta conciliada).
                  2. Se registra el cobro contra la factura al RFC con el
                     asistente de pago, mismo diario, fecha, importe y memo
                     ('AMZ <settlement> / <orden>'). Con el mismo memo, 03 ve un
                     pago vivo y no reabre el cancelado.
                  3. PUENTE de la NC contra la factura PG (que quedo con saldo).
               Si falla a la mitad: se detiene y dice en que paso quedo. Una
               nueva corrida lo resuelve como PUENTE (paso 3), y si faltara el
               paso 2, 03 reabre el cobro cancelado y lo aplica a la factura
               vigente.
  REVISAR      cualquier otra combinacion: no se toca.

Pares manuales: --par NC=FACTURA (repetible) para NC que no son del portal o
cuya relacion no trae UUID (globales: l10n_mx_edi_cfdi_origin = '01|False').
Se clasifican igual (PUENTE o DIRECTO por cuentas).

Idempotencia: ref = 'PUENTE_PORTAL:<NC>:<factura>' (':2', ':3'... si el par ya
tuvo un puente parcial). Si un puente anterior del par quedo con lineas sin
conciliar (create o reconcile interrumpido), se terminan de conciliar en lugar
de crear otro asiento. Fecha del asiento: hoy (CDMX).

Simulacion por defecto (solo lectura). Escribe con --aplicar, que ademas exige
AMZ_PUENTE_DIARIO = codigo del diario de operaciones varias (MISC).
--limite N para probar con N. --solo-manuales para no buscar pares del portal.

  $env:AMZ_ENTORNO='prod'; python 24_puente_portal_105.py
  $env:AMZ_ENTORNO='prod'; $env:AMZ_PUENTE_DIARIO='MISC'; python 24_puente_portal_105.py --aplicar `
      --par RINV/2026/01716=INV/2026/129469 --par RINV/2026/01799=INV/2026/03616
"""
import os
import sys
import csv
import logging
from datetime import datetime, timedelta, timezone

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(_dir)
from _amz_common import (ENTORNO, UTC_local, validar_entorno, OdooModelProxy,  # noqa: E402
                         get_account_id, get_amazon_team_ids, ejecutar_sin_retorno, a_float,
                         PAYMENT_METHOD_TRANSFERENCIA, OdooWriteUncertain, ACCOUNT_REDONDEO)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('24_puente_portal')

APLICAR = '--aplicar' in sys.argv
SOLO_MANUALES = '--solo-manuales' in sys.argv
LIMITE = int(sys.argv[sys.argv.index('--limite') + 1]) if '--limite' in sys.argv else None
PARES_MANUALES = [sys.argv[i + 1].split('=', 1) for i, a in enumerate(sys.argv)
                  if a == '--par' and i + 1 < len(sys.argv) and '=' in sys.argv[i + 1]]
DESDE = os.getenv('AMZ_PUENTE_DESDE', '2026-10-01')
DIARIO = os.getenv('AMZ_PUENTE_DIARIO', '').strip()
CUENTA_NC = '105.01.001'
CUENTA_FACTURA = '105.01.006'
REF_PREFIJO = 'PUENTE_PORTAL:'
TOL = 0.005
TOL_REDONDEO = 0.05   # pago de Amazon con el centavo saldado contra la 704 (como en 03)
CAMPOS_MOVE = ['id', 'name', 'invoice_date', 'amount_total', 'amount_residual', 'partner_id',
               'invoice_origin', 'team_id', 'ref', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_origin',
               'create_uid', 'payment_state']


def lineas_cxc(odoo, move_ids):
    """{move_id: [lineas por cobrar]}."""
    salida = {}
    for i in range(0, len(move_ids), 500):
        for l in odoo.execute_kw('account.move.line', 'search_read',
                                 [[('move_id', 'in', move_ids[i:i + 500]),
                                   ('account_type', '=', 'asset_receivable')]],
                                 {'fields': ['id', 'move_id', 'account_id', 'partner_id', 'amount_residual',
                                             'reconciled']}):
            salida.setdefault(l['move_id'][0], []).append(l)
    return salida


def usuario_portal(odoo):
    portal = odoo.execute_kw('ir.model.data', 'search_read',
                             [[('module', '=', 'base'), ('name', '=', 'public_user')]],
                             {'fields': ['res_id'], 'limit': 1})
    if not portal:
        raise Exception('No se encontro base.public_user')
    return portal[0]['res_id']


def buscar_pares(odoo, portal_id, equipos):
    """[(nc, factura, caso)] de las NC del portal con saldo y su factura de
    Amazon: 'SALDO' si la factura tiene saldo, 'PAGADA' si no."""
    ncs = odoo.execute_kw('account.move', 'search_read',
                          [[('move_type', '=', 'out_refund'), ('state', '=', 'posted'),
                            ('create_uid', '=', portal_id), ('invoice_date', '>=', DESDE),
                            ('amount_residual', '>', TOL)]],
                          {'fields': CAMPOS_MOVE})
    por_uuid = {}
    for n in ncs:
        o = n['l10n_mx_edi_cfdi_origin'] or ''
        if '|' in o:
            for u in o.split('|', 1)[1].split(','):
                if u.strip() and u.strip().lower() != 'false':
                    por_uuid.setdefault(u.strip().upper(), []).append(n)
    facturas = []
    lista = list(por_uuid)
    for i in range(0, len(lista), 300):
        tramo = lista[i:i + 300]
        facturas += odoo.execute_kw('account.move', 'search_read',
                                    [[('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
                                      ('l10n_mx_edi_cfdi_uuid', 'in', tramo + [u.lower() for u in tramo])]],
                                    {'fields': CAMPOS_MOVE})
    # Solo Team_Amazon: el prefijo AUTOINV: es compartido con el 1a1 (Mayoreo,
    # TikTok, Coppel tambien tienen pares del portal; no son de este proceso).
    facturas = [f for f in facturas if f['team_id'] and f['team_id'][0] in equipos]
    pares = [(n, f, 'SALDO' if f['amount_residual'] > TOL else 'PAGADA')
             for f in facturas for n in por_uuid.get((f['l10n_mx_edi_cfdi_uuid'] or '').upper(), [])]
    log.info(f"NC del portal con saldo desde {DESDE}: {len(ncs)} | pares con factura de Amazon: {len(pares)} "
             f"({sum(1 for p in pares if p[2] == 'SALDO')} con saldo, "
             f"{sum(1 for p in pares if p[2] == 'PAGADA')} con la factura ya pagada)")
    return pares


def buscar_manuales(odoo):
    pares = []
    for nc_name, fac_name in PARES_MANUALES:
        nc = odoo.execute_kw('account.move', 'search_read',
                             [[('name', '=', nc_name.strip()), ('move_type', '=', 'out_refund'),
                               ('state', '=', 'posted')]], {'fields': CAMPOS_MOVE})
        fac = odoo.execute_kw('account.move', 'search_read',
                              [[('name', '=', fac_name.strip()), ('move_type', '=', 'out_invoice'),
                                ('state', '=', 'posted')]], {'fields': CAMPOS_MOVE})
        if not nc or not fac:
            log.warning(f"Par manual {nc_name}={fac_name}: no se encontro "
                        f"{'la NC' if not nc else 'la factura'} publicada")
            continue
        pares.append((nc[0], fac[0], 'MANUAL'))
    return pares


def asientos_puente(odoo, base):
    """Asientos publicados del par (ref base, base:2, base:3...)."""
    return odoo.execute_kw('account.move', 'search',
                           [['&', ('state', '=', 'posted'), '|', ('ref', '=', base),
                             ('ref', '=like', base + ':%')]])


def conciliar(odoo, ids):
    ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', ids)


def aplicar_puente(odoo, diario_id, cta_nc, cta_fac, nc, fac, l_nc, l_fac, importe, base, hoy):
    """Crea (o termina) el asiento puente. Devuelve (move_id, texto)."""
    previos = asientos_puente(odoo, base)
    abiertas = odoo.execute_kw('account.move.line', 'search_read',
                               [[('move_id', 'in', previos), ('account_type', '=', 'asset_receivable'),
                                 ('reconciled', '=', False)]],
                               {'fields': ['id', 'move_id', 'account_id']}) if previos else []
    if abiertas:
        # Un puente anterior quedo sin conciliar: se termina, no se crea otro.
        move_id, texto = abiertas[0]['move_id'][0], 'COMPLETADO'
    else:
        ref = base if not previos else f"{base}:{len(previos) + 1}"
        etiqueta = f"Puente refacturacion portal {nc['name']} / {fac['name']}"
        vals = {'move_type': 'entry', 'journal_id': diario_id, 'date': hoy, 'ref': ref,
                'line_ids': [
                    (0, 0, {'account_id': cta_nc, 'partner_id': l_nc['partner_id'] and l_nc['partner_id'][0],
                            'debit': importe, 'credit': 0.0, 'name': etiqueta}),
                    (0, 0, {'account_id': cta_fac, 'partner_id': l_fac['partner_id'] and l_fac['partner_id'][0],
                            'debit': 0.0, 'credit': importe, 'name': etiqueta})]}
        try:
            move_id = odoo.execute_kw('account.move', 'create', [vals])
        except Exception as e:
            # Un 502 en el create no dice si Odoo hizo commit: se confirma leyendo.
            existe = odoo.execute_kw('account.move', 'search', [[('ref', '=', ref)]])
            if not existe:
                raise
            log.warning(f"{ref}: el create fallo ({e}) pero el asiento existe; se continua con {existe[0]}")
            move_id = existe[0]
        estado = odoo.execute_kw('account.move', 'read', [[move_id]], {'fields': ['state']})[0]['state']
        if estado != 'posted':
            odoo.execute_kw('account.move', 'action_post', [[move_id]])
        texto = 'APLICADO'
    propias = odoo.execute_kw('account.move.line', 'search_read',
                              [[('move_id', '=', move_id), ('reconciled', '=', False)]],
                              {'fields': ['id', 'account_id']})
    l_cargo = [l['id'] for l in propias if l['account_id'][0] == cta_nc]
    l_abono = [l['id'] for l in propias if l['account_id'][0] == cta_fac]
    if l_cargo:
        conciliar(odoo, l_cargo + [l_nc['id']])
    if l_abono:
        conciliar(odoo, l_abono + [l_fac['id']])
    return move_id, f"{texto} asiento {move_id}"


def evaluar_mover_cobro(odoo, nc, pg, cta_nc, portal_id):
    """Para una NC del portal cuya factura PG ya esta pagada: devuelve
    ({pago, rfc, l_rfc}, None) si se puede mover el cobro, o (None, motivo)."""
    widget = odoo.execute_kw('account.move', 'read', [[pg['id']]],
                             {'fields': ['invoice_payments_widget']})[0]['invoice_payments_widget'] or {}
    pagos = [c for c in (widget.get('content') or []) if c.get('account_payment_id')]
    if len(pagos) != 1:
        return None, f"la factura PG tiene {len(pagos)} pagos"
    p = odoo.execute_kw('account.payment', 'read', [[pagos[0]['account_payment_id']]],
                        {'fields': ['id', 'name', 'state', 'amount', 'date', 'memo', 'journal_id',
                                    'move_id', 'outstanding_account_id', 'l10n_mx_edi_cfdi_uuid']})[0]
    s_nc = -sum(a_float(l['amount_residual']) for l in lineas_cxc(odoo, [nc['id']]).get(nc['id'], [])
                if not l['reconciled'])
    if p['state'] not in ('paid', 'in_process'):
        return None, f"{p['name']} en estado {p['state']}"
    if p['l10n_mx_edi_cfdi_uuid']:
        return None, f"{p['name']} esta timbrado"
    if not (p['memo'] or '').startswith('AMZ '):
        return None, f"{p['name']} no es un cobro de Amazon (memo {p['memo']!r})"
    aplicado = a_float(pagos[0].get('amount'))
    if abs(a_float(p['amount']) - aplicado) > TOL_REDONDEO:
        return None, f"{p['name']} por {p['amount']} aplicado {aplicado} a la factura PG"
    if abs(aplicado - s_nc) > TOL:
        return None, f"{p['name']} aplicado {aplicado} y la NC con saldo {round(s_nc, 2)}"
    liquidez = odoo.execute_kw('account.move.line', 'search_read',
                               [[('move_id', '=', p['move_id'][0]),
                                 ('account_id', '=', p['outstanding_account_id'][0])]],
                               {'fields': ['reconciled', 'matched_debit_ids', 'matched_credit_ids']})
    if any(l['reconciled'] or l['matched_debit_ids'] or l['matched_credit_ids'] for l in liquidez):
        return None, f"{p['name']}: su linea de {p['outstanding_account_id'][1][:10]} esta conciliada"
    rfc = odoo.execute_kw('account.move', 'search_read',
                          [[('invoice_origin', '=', pg['invoice_origin']), ('move_type', '=', 'out_invoice'),
                            ('state', '=', 'posted'), ('id', '!=', pg['id']), ('create_uid', '=', portal_id),
                            ('amount_residual', '>', TOL)]],
                          {'fields': CAMPOS_MOVE})
    if len(rfc) != 1:
        return None, f"{len(rfc)} facturas del portal con saldo en {pg['invoice_origin']}"
    l_rfc = [l for l in lineas_cxc(odoo, [rfc[0]['id']]).get(rfc[0]['id'], [])
             if not l['reconciled'] and l['amount_residual'] > TOL]
    if len(l_rfc) != 1 or l_rfc[0]['account_id'][0] != cta_nc:
        return None, f"la factura al RFC {rfc[0]['name']} no tiene una linea abierta en {CUENTA_NC}"
    if abs(a_float(l_rfc[0]['amount_residual']) - aplicado) > TOL:
        return None, f"la factura al RFC {rfc[0]['name']} tiene saldo {l_rfc[0]['amount_residual']}"
    return {'pago': p, 'rfc': rfc[0], 'l_rfc': l_rfc[0], 'aplicado': aplicado}, None


def mover_cobro(odoo, plan):
    """Pasos 1 y 2 de MOVER_COBRO. Devuelve el nombre del pago nuevo."""
    p, rfc = plan['pago'], plan['rfc']
    paso = 'cancelar el pago'
    try:
        ejecutar_sin_retorno(odoo, 'account.payment', 'action_draft', [p['id']])
        ejecutar_sin_retorno(odoo, 'account.payment', 'action_cancel', [p['id']])
    except OdooWriteUncertain:
        pass
    estado = odoo.execute_kw('account.payment', 'read', [[p['id']]], {'fields': ['state']})[0]['state']
    if estado not in ('canceled', 'cancel'):
        raise Exception(f"{paso}: {p['name']} quedo en estado {estado}")
    paso = 'registrar el cobro en la factura al RFC'
    ctx = {'active_model': 'account.move', 'active_ids': [rfc['id']]}
    vals = {'journal_id': p['journal_id'][0], 'amount': round(a_float(p['amount']), 2),
            'payment_date': str(p['date'])[:10],
            'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA,
            'communication': p['memo']}
    if abs(a_float(p['amount']) - plan['aplicado']) > TOL:
        # El cobro original saldo el centavo contra la 704: se repite igual.
        vals.update({'payment_difference_handling': 'reconcile',
                     'writeoff_account_id': get_account_id(odoo, ACCOUNT_REDONDEO),
                     'writeoff_label': f"Redondeo Amazon {p['memo'][4:]}"})
    try:
        wiz = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': ctx})
        odoo.execute_kw('account.payment.register', 'action_create_payments', [[wiz]], {'context': ctx})
    except OdooWriteUncertain as e:
        log.warning(f"{paso}: respuesta incierta ({e}); se confirma leyendo")
    nuevo = odoo.execute_kw('account.payment', 'search_read',
                            [[('memo', '=', p['memo']), ('state', 'not in', ['canceled', 'cancel']),
                              ('journal_id', '=', p['journal_id'][0])]],
                            {'fields': ['name', 'destination_account_id']})
    r = odoo.execute_kw('account.move', 'read', [[rfc['id']]], {'fields': ['amount_residual']})[0]
    if not nuevo or r['amount_residual'] > TOL:
        raise Exception(f"{paso}: {p['name']} cancelado pero {rfc['name']} quedo con saldo "
                        f"{r['amount_residual']}. 03 lo reabre en su siguiente corrida.")
    try:
        odoo.execute_kw('account.move', 'message_post', [[rfc['id']]],
                        {'body': f"Cobro de Amazon {p['memo']} movido desde la factura a publico general "
                                 f"({p['name']} cancelado, ahora {nuevo[0]['name']}). Refacturacion del portal; "
                                 f"correccion acordada con Finanzas el 8-dic-2026.",
                         'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
    except Exception as e:
        log.warning(f"chatter de {rfc['name']}: {e}")
    return nuevo[0]['name']


def main():
    validar_entorno()
    log.info(f"24 | {ENTORNO} | {'APLICAR' if APLICAR else 'SIMULACION'} | pares manuales: {len(PARES_MANUALES)}")
    odoo = OdooModelProxy(timeout=300)
    cta_nc = get_account_id(odoo, CUENTA_NC)
    cta_fac = get_account_id(odoo, CUENTA_FACTURA)
    portal_id = usuario_portal(odoo)
    equipos = get_amazon_team_ids(odoo)
    hoy = (datetime.now(timezone.utc) + timedelta(hours=UTC_local)).strftime('%Y-%m-%d')
    diario_id = None
    generales = odoo.execute_kw('account.journal', 'search_read', [[('type', '=', 'general')]],
                                {'fields': ['id', 'code', 'name']})
    if APLICAR:
        elegido = [j for j in generales if j['code'] == DIARIO]
        if not DIARIO or not elegido:
            raise Exception(f"--aplicar exige AMZ_PUENTE_DIARIO con el codigo de un diario general. "
                            f"Disponibles: {[(j['code'], j['name']) for j in generales]}")
        diario_id = elegido[0]['id']

    pares = ([] if SOLO_MANUALES else buscar_pares(odoo, portal_id, equipos)) + buscar_manuales(odoo)
    filas, resumen = [], {}
    hechos = 0
    for nc, fac, caso in sorted(pares, key=lambda p: (str(p[0]['invoice_date']), p[0]['name'])):
        # Se releen las lineas en cada par: un par anterior pudo mover saldos.
        cxc = lineas_cxc(odoo, [nc['id'], fac['id']])
        l_nc = [l for l in cxc.get(nc['id'], []) if not l['reconciled'] and l['amount_residual'] < -TOL]
        l_fac_abiertas = [l for l in cxc.get(fac['id'], []) if not l['reconciled'] and l['amount_residual'] > TOL]
        fila = {'caso': caso, 'nc': nc['name'], 'nc_fecha': nc['invoice_date'],
                'nc_partner': (nc['partner_id'] or [0, ''])[1], 'nc_total': nc['amount_total'],
                'factura': fac['name'], 'so': fac['invoice_origin'], 'factura_fecha': fac['invoice_date'],
                'factura_partner': (fac['partner_id'] or [0, ''])[1], 'factura_total': fac['amount_total']}
        plan = None
        if len(l_nc) != 1:
            tipo, importe, estado = 'REVISAR', 0.0, f"lineas CxC abiertas en la NC: {len(l_nc)}"
        elif caso == 'PAGADA' and not l_fac_abiertas:
            plan, motivo = evaluar_mover_cobro(odoo, nc, fac, cta_nc, portal_id)
            importe = round(-a_float(l_nc[0]['amount_residual']), 2)
            tipo = 'MOVER_COBRO' if plan else 'REVISAR'
            estado = motivo or ''
            if plan:
                fila.update({'cobro': plan['pago']['name'], 'factura_rfc': plan['rfc']['name']})
        elif len(l_fac_abiertas) != 1:
            tipo, importe, estado = 'REVISAR', 0.0, f"lineas CxC abiertas en la factura: {len(l_fac_abiertas)}"
        else:
            tipo = None
            l_fac = l_fac_abiertas[0]
            importe = round(min(-a_float(l_nc[0]['amount_residual']), a_float(l_fac['amount_residual'])), 2)
            if l_nc[0]['account_id'][0] == cta_nc and l_fac['account_id'][0] == cta_fac:
                tipo = 'PUENTE'
            elif l_nc[0]['account_id'][0] == l_fac['account_id'][0]:
                tipo = 'DIRECTO'
            else:
                tipo, estado = 'REVISAR', 'combinacion de cuentas no prevista'
        if tipo in ('PUENTE', 'DIRECTO', 'MOVER_COBRO'):
            l_nc = l_nc[0]
            s_nc = -a_float(l_nc['amount_residual'])
            fila.update({'nc_cuenta': l_nc['account_id'][1][:10], 'nc_saldo': round(s_nc, 2)})
            if tipo != 'MOVER_COBRO':
                s_fac = a_float(l_fac['amount_residual'])
                fila.update({'factura_cuenta': l_fac['account_id'][1][:10], 'factura_saldo': round(s_fac, 2)})
                parcial = '' if abs(s_nc - s_fac) < TOL else (
                    ' | queda saldo en la NC' if s_nc > s_fac else ' | queda saldo en la factura')
            else:
                parcial = ''
            base = f"{REF_PREFIJO}{nc['name']}:{fac['name']}"
            if not APLICAR or (LIMITE is not None and hechos >= LIMITE):
                estado = 'SE_APLICARIA' + parcial
            else:
                paso = 'inicio'
                try:
                    if tipo == 'MOVER_COBRO':
                        paso = 'mover el cobro'
                        nuevo = mover_cobro(odoo, plan)
                        paso = 'puente contra la factura PG'
                        l_pg = [l for l in lineas_cxc(odoo, [fac['id']]).get(fac['id'], [])
                                if not l['reconciled'] and l['amount_residual'] > TOL]
                        if len(l_pg) != 1 or l_pg[0]['account_id'][0] != cta_fac:
                            raise Exception(f"la factura PG no quedo con una linea abierta en {CUENTA_FACTURA}")
                        imp = round(min(s_nc, a_float(l_pg[0]['amount_residual'])), 2)
                        _, texto = aplicar_puente(odoo, diario_id, cta_nc, cta_fac, nc, fac, l_nc, l_pg[0],
                                                  imp, base, hoy)
                        estado = f"APLICADO {plan['pago']['name']} cancelado -> {nuevo} en {plan['rfc']['name']} | {texto}"
                    elif tipo == 'PUENTE':
                        _, texto = aplicar_puente(odoo, diario_id, cta_nc, cta_fac, nc, fac, l_nc, l_fac,
                                                  importe, base, hoy)
                        estado = texto + parcial
                    else:
                        conciliar(odoo, [l_nc['id'], l_fac['id']])
                        estado = 'CONCILIADO' + parcial
                except Exception as e:
                    estado = f"ERROR en '{paso}': {e}"
                    log.error(f"{nc['name']} / {fac['name']}: {estado}")
                    fila.update({'tipo': tipo, 'importe': importe, 'estado': estado})
                    filas.append(fila)
                    break
                hechos += 1
                ids = [nc['id'], fac['id']] + ([plan['rfc']['id']] if plan else [])
                r = {m['id']: m['amount_residual'] for m in
                     odoo.execute_kw('account.move', 'read', [ids], {'fields': ['amount_residual']})}
                estado += f" | saldos ahora NC {r[nc['id']]} factura {r[fac['id']]}"
                if plan:
                    estado += f" RFC {r[plan['rfc']['id']]}"
        fila.update({'tipo': tipo, 'importe': importe, 'estado': estado})
        filas.append(fila)
        k = (tipo, estado.split(' ')[0])
        resumen.setdefault(k, [0, 0.0])
        resumen[k][0] += 1
        resumen[k][1] = round(resumen[k][1] + importe, 2)

    for (tipo, estado), (n, imp) in sorted(resumen.items()):
        log.info(f"  {tipo:11} {estado:13} {n:5} pares  ${imp:,.2f}")
    os.makedirs(os.path.join(_dir, 'lote_auditoria_nov'), exist_ok=True)
    ruta = os.path.join(_dir, 'lote_auditoria_nov',
                        f"puente_portal_{ENTORNO}_{datetime.now():%Y%m%d_%H%M}.csv")
    columnas = ['tipo', 'estado', 'importe', 'caso', 'nc', 'nc_fecha', 'nc_partner', 'nc_total', 'nc_cuenta',
                'nc_saldo', 'factura', 'so', 'factura_fecha', 'factura_partner', 'factura_total',
                'factura_cuenta', 'factura_saldo', 'cobro', 'factura_rfc']
    with open(ruta, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=columnas, extrasaction='ignore')
        w.writeheader()
        w.writerows(filas)
    log.info(f"CSV: {ruta}")
    return 1 if any(str(f.get('estado', '')).startswith('ERROR') for f in filas) else 0


if __name__ == '__main__':
    sys.exit(main())
