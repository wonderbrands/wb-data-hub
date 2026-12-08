"""
24_puente_portal_105.py -- USO UNICO, pendiente de aprobacion de Finanzas
(hoja de ruta 27-nov, punto 4: pares de refacturacion del portal).

Cuando un cliente refactura en el portal (usuario Public user), Odoo emite una
NC contra nuestra factura a publico general (relacion 01 por
l10n_mx_edi_cfdi_origin, sin reversed_entry_id) y una factura nueva a su RFC.
La NC del portal queda en 105.01.001 (CLIENTES NACIONALES) y nuestra factura en
105.01.006 (CxC Amazon): en cuentas distintas Odoo no las puede conciliar, y
las dos quedan con saldo.

Por cada par con saldo en los dos lados:
  PUENTE   NC en 105.01.001 y factura en 105.01.006. Asiento puente por el
           menor de los dos saldos:
              cargo 105.01.001 (partner de la NC)     -> se concilia con la NC
              abono 105.01.006 (partner de la factura) -> se concilia con la factura
  DIRECTO  NC y factura en la misma CxC: se concilian entre si, sin asiento.
  REVISAR  cualquier otra combinacion: no se toca.

Idempotencia: ref = 'PUENTE_PORTAL:<NC>:<factura>'; si ya existe un asiento
publicado con esa ref, el par se omite. Fecha del asiento: hoy (CDMX).

Simulacion por defecto (solo lectura). Escribe con --aplicar, que ademas exige
AMZ_PUENTE_DIARIO = codigo del diario de operaciones varias que elija Finanzas
(la simulacion lista los diarios tipo 'general'). --limite N para probar con N.

  $env:AMZ_ENTORNO='prod'; python 24_puente_portal_105.py
  $env:AMZ_ENTORNO='prod'; $env:AMZ_PUENTE_DIARIO='XXX'; python 24_puente_portal_105.py --aplicar
"""
import os
import sys
import csv
import logging
from datetime import datetime, timedelta, timezone

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(_dir)
from _amz_common import (ENTORNO, UTC_local, validar_entorno, OdooModelProxy,  # noqa: E402
                         get_account_id, get_amazon_team_ids, ejecutar_sin_retorno, a_float)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('24_puente_portal')

APLICAR = '--aplicar' in sys.argv
LIMITE = int(sys.argv[sys.argv.index('--limite') + 1]) if '--limite' in sys.argv else None
DESDE = os.getenv('AMZ_PUENTE_DESDE', '2026-10-01')
DIARIO = os.getenv('AMZ_PUENTE_DIARIO', '').strip()
CUENTA_NC = '105.01.001'
CUENTA_FACTURA = '105.01.006'
REF_PREFIJO = 'PUENTE_PORTAL:'
TOL = 0.005


def lineas_cxc(odoo, move_ids):
    """{move_id: [lineas por cobrar sin conciliar]}."""
    salida = {}
    for i in range(0, len(move_ids), 500):
        for l in odoo.execute_kw('account.move.line', 'search_read',
                                 [[('move_id', 'in', move_ids[i:i + 500]),
                                   ('account_type', '=', 'asset_receivable')]],
                                 {'fields': ['id', 'move_id', 'account_id', 'partner_id', 'amount_residual',
                                             'reconciled']}):
            salida.setdefault(l['move_id'][0], []).append(l)
    return salida


def buscar_pares(odoo):
    portal = odoo.execute_kw('ir.model.data', 'search_read',
                             [[('module', '=', 'base'), ('name', '=', 'public_user')]],
                             {'fields': ['res_id'], 'limit': 1})
    if not portal:
        raise Exception('No se encontro base.public_user')
    ncs = odoo.execute_kw('account.move', 'search_read',
                          [[('move_type', '=', 'out_refund'), ('state', '=', 'posted'),
                            ('create_uid', '=', portal[0]['res_id']), ('invoice_date', '>=', DESDE),
                            ('amount_residual', '>', TOL)]],
                          {'fields': ['id', 'name', 'invoice_date', 'amount_total', 'amount_residual',
                                      'partner_id', 'l10n_mx_edi_cfdi_origin']})
    por_uuid = {}
    for n in ncs:
        o = n['l10n_mx_edi_cfdi_origin'] or ''
        if '|' in o:
            for u in o.split('|', 1)[1].split(','):
                if u.strip():
                    por_uuid.setdefault(u.strip().upper(), []).append(n)
    equipos = get_amazon_team_ids(odoo)
    facturas = []
    lista = list(por_uuid)
    for i in range(0, len(lista), 300):
        facturas += odoo.execute_kw('account.move', 'search_read',
                                    [[('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
                                      ('l10n_mx_edi_cfdi_uuid', 'in', lista[i:i + 300]),
                                      ('amount_residual', '>', TOL)]],
                                    {'fields': ['id', 'name', 'invoice_date', 'amount_total', 'amount_residual',
                                                'partner_id', 'invoice_origin', 'team_id', 'ref',
                                                'l10n_mx_edi_cfdi_uuid']})
    # Solo Team_Amazon: el prefijo AUTOINV: es compartido con el 1a1 (Mayoreo,
    # TikTok, Coppel tambien tienen pares del portal; no son de este proceso).
    facturas = [f for f in facturas if f['team_id'] and f['team_id'][0] in equipos]
    pares = [(n, f) for f in facturas for n in por_uuid.get((f['l10n_mx_edi_cfdi_uuid'] or '').upper(), [])]
    log.info(f"NC del portal con saldo desde {DESDE}: {len(ncs)} | facturas de Amazon relacionadas con saldo: "
             f"{len(facturas)} | pares: {len(pares)}")
    return pares


def ya_hecho(odoo, ref):
    return odoo.execute_kw('account.move', 'search_count', [[('ref', '=', ref), ('state', '=', 'posted')]]) > 0


def conciliar(odoo, ids):
    ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', ids)


def aplicar_puente(odoo, diario_id, cta_nc, cta_fac, nc, fac, l_nc, l_fac, importe, ref, hoy):
    vals = {'move_type': 'entry', 'journal_id': diario_id, 'date': hoy, 'ref': ref,
            'line_ids': [
                (0, 0, {'account_id': cta_nc, 'partner_id': l_nc['partner_id'] and l_nc['partner_id'][0],
                        'debit': importe, 'credit': 0.0,
                        'name': f"Puente refacturacion portal {nc['name']} / {fac['name']}"}),
                (0, 0, {'account_id': cta_fac, 'partner_id': l_fac['partner_id'] and l_fac['partner_id'][0],
                        'debit': 0.0, 'credit': importe,
                        'name': f"Puente refacturacion portal {nc['name']} / {fac['name']}"})]}
    try:
        move_id = odoo.execute_kw('account.move', 'create', [vals])
    except Exception as e:
        # Un 502 en el create no dice si Odoo hizo commit: se confirma leyendo.
        existe = odoo.execute_kw('account.move', 'search', [[('ref', '=', ref)]])
        if not existe:
            raise
        log.warning(f"{ref}: el create fallo ({e}) pero el asiento existe; se continua con {existe[0]}")
        move_id = existe[0]
    odoo.execute_kw('account.move', 'action_post', [[move_id]])
    propias = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', move_id)]],
                              {'fields': ['id', 'account_id']})
    l_cargo = [l['id'] for l in propias if l['account_id'][0] == cta_nc]
    l_abono = [l['id'] for l in propias if l['account_id'][0] == cta_fac]
    conciliar(odoo, l_cargo + [l_nc['id']])
    conciliar(odoo, l_abono + [l_fac['id']])
    return move_id


def main():
    validar_entorno()
    log.info(f"24 | {ENTORNO} | {'APLICAR' if APLICAR else 'SIMULACION'}")
    odoo = OdooModelProxy(timeout=300)
    cta_nc = get_account_id(odoo, CUENTA_NC)
    cta_fac = get_account_id(odoo, CUENTA_FACTURA)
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
    else:
        log.info(f"Diarios generales disponibles: {[(j['code'], j['name']) for j in generales]}")

    pares = buscar_pares(odoo)
    cxc = lineas_cxc(odoo, list({n['id'] for n, _ in pares} | {f['id'] for _, f in pares}))
    saldo_nc, saldo_fac = {}, {}
    filas, resumen = [], {}
    hechos = 0
    for nc, fac in sorted(pares, key=lambda p: (p[0]['invoice_date'], p[0]['name'])):
        l_nc = [l for l in cxc.get(nc['id'], []) if not l['reconciled'] and l['amount_residual'] < -TOL]
        l_fac = [l for l in cxc.get(fac['id'], []) if not l['reconciled'] and l['amount_residual'] > TOL]
        fila = {'nc': nc['name'], 'nc_fecha': nc['invoice_date'], 'nc_partner': (nc['partner_id'] or [0, ''])[1],
                'nc_total': nc['amount_total'], 'factura': fac['name'], 'so': fac['invoice_origin'],
                'factura_fecha': fac['invoice_date'], 'factura_partner': (fac['partner_id'] or [0, ''])[1],
                'factura_total': fac['amount_total']}
        if len(l_nc) != 1 or len(l_fac) != 1:
            tipo, importe, estado = 'REVISAR', 0.0, f"lineas CxC abiertas: NC {len(l_nc)}, factura {len(l_fac)}"
        else:
            l_nc, l_fac = l_nc[0], l_fac[0]
            s_nc = saldo_nc.setdefault(nc['id'], -a_float(l_nc['amount_residual']))
            s_fac = saldo_fac.setdefault(fac['id'], a_float(l_fac['amount_residual']))
            importe = round(min(s_nc, s_fac), 2)
            fila.update({'nc_cuenta': l_nc['account_id'][1][:10], 'nc_saldo': round(s_nc, 2),
                         'factura_cuenta': l_fac['account_id'][1][:10], 'factura_saldo': round(s_fac, 2)})
            if l_nc['account_id'][0] == cta_nc and l_fac['account_id'][0] == cta_fac:
                tipo = 'PUENTE'
            elif l_nc['account_id'][0] == l_fac['account_id'][0]:
                tipo = 'DIRECTO'
            else:
                tipo = 'REVISAR'
            if importe <= TOL:
                tipo, estado = 'REVISAR', 'sin saldo despues de pares anteriores'
            elif tipo == 'REVISAR':
                estado = 'combinacion de cuentas no prevista'
            else:
                ref = f"{REF_PREFIJO}{nc['name']}:{fac['name']}"
                parcial = '' if abs(s_nc - s_fac) < TOL else (
                    ' | queda saldo en la NC' if s_nc > s_fac else ' | queda saldo en la factura')
                if ya_hecho(odoo, ref):
                    estado = 'YA_HECHO'
                elif not APLICAR or (LIMITE is not None and hechos >= LIMITE):
                    estado = 'SE_APLICARIA' + parcial
                else:
                    if tipo == 'PUENTE':
                        mid = aplicar_puente(odoo, diario_id, cta_nc, cta_fac, nc, fac, l_nc, l_fac, importe, ref, hoy)
                        estado = f"APLICADO asiento {mid}{parcial}"
                    else:
                        conciliar(odoo, [l_nc['id'], l_fac['id']])
                        estado = 'CONCILIADO' + parcial
                    hechos += 1
                    r = odoo.execute_kw('account.move', 'read', [[nc['id'], fac['id']]], {'fields': ['amount_residual']})
                    estado += f" | saldos ahora NC {r[0]['amount_residual']} factura {r[1]['amount_residual']}"
                saldo_nc[nc['id']] = s_nc - importe
                saldo_fac[fac['id']] = s_fac - importe
        fila.update({'tipo': tipo, 'importe': importe, 'estado': estado})
        filas.append(fila)
        k = (tipo, estado.split(' ')[0])
        resumen.setdefault(k, [0, 0.0])
        resumen[k][0] += 1
        resumen[k][1] = round(resumen[k][1] + importe, 2)

    for (tipo, estado), (n, imp) in sorted(resumen.items()):
        log.info(f"  {tipo:8} {estado:13} {n:5} pares  ${imp:,.2f}")
    os.makedirs(os.path.join(_dir, 'lote_auditoria_nov'), exist_ok=True)
    ruta = os.path.join(_dir, 'lote_auditoria_nov',
                        f"puente_portal_{ENTORNO}_{datetime.now():%Y%m%d_%H%M}.csv")
    columnas = ['tipo', 'estado', 'importe', 'nc', 'nc_fecha', 'nc_partner', 'nc_total', 'nc_cuenta', 'nc_saldo',
                'factura', 'so', 'factura_fecha', 'factura_partner', 'factura_total', 'factura_cuenta',
                'factura_saldo']
    with open(ruta, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=columnas, extrasaction='ignore')
        w.writeheader()
        w.writerows(filas)
    log.info(f"CSV: {ruta}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
