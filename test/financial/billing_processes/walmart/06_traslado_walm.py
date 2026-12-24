"""
06_traslado_walm.py -- USO UNICO. Pasa al diario WALM los CFDI de Walmart que
el proceso manual registro en Customer Invoices (INV/) y corrige cliente, CxC
y datos del CFDI.

Finanzas, hoja de ruta del 26-nov, punto 5 (C3): "Trasladar 2026 a WALM y
corregir cliente, nombre y cuenta por cobrar". Desde el arranque, 03 crea los
CFDI de Walmart directo en WALM; este script corrige los que ya estaban. Se
corre por mes (--mes); el periodo tiene que estar abierto (enero a septiembre
esperan la reapertura).

Universo: los CFDI de Walmart del mes en el repositorio del SAT
(finance.mkp_billing_*, WALMART_FENIX, CFDI:<UUID>) que tienen en Odoo una
factura publicada fuera de WALM.

Que hace con cada factura (de una en una):
  1. Foto de lo que no debe cambiar: total, IVA, impuestos por linea,
     conciliaciones (la 205.06.003 contra la salida).
  2. La regresa a borrador (button_draft desconcilia).
  3. Diario WALM y nombre = serie-folio del CFDI (FI-4252). Odoo solo deja
     cambiar el diario si el nombre pasa antes por '/'.
  4. Cliente = receptor del CFDI (por RFC; si no existe se crea igual que en
     03), uso de CFDI y forma de pago del CFDI, narration como 03.
  5. CxC 105.01.007 y el IVA de la foto.
  6. La vuelve a publicar (no se timbra: el CFDI es el de Walmart) y concilia
     lo mismo que antes.
  7. Relee y compara contra la foto y contra el CFDI. Nota en el chatter.

No toca: UUID, importes, impuestos, cuentas de ingreso, fechas, el XML
adjunto. INV/ queda con huecos (los folios que se van a WALM), como AMZB.

Se reporta y NO se toca:
  TOTAL_DISTINTO      el total de Odoo no es el del CFDI (mas de $1.00)
  CON_COBRO           tiene cobros: cambiar la CxC los dejaria colgados
  OTRA_FACTURA_EN_SO  la SO tiene otra factura publicada (doble CFDI)
  CFDI_NO_VIGENTE     el SAT dice que el CFDI no esta vigente
  SAT_SIN_RESPUESTA   no se pudo consultar el SAT (fail-closed)
  PERIODO_CERRADO     fecha contable <= candado
  NOMBRE_OCUPADO      el serie-folio ya existe en WALM

Candados:
  * Simulacion por defecto. Escribe solo con --aplicar.
  * Si una factura falla a la mitad, se detiene y dice en que paso quedo.
  * --limite N para avanzar por tramos.

Uso (desde esta carpeta):
  $env:WM_ENTORNO='staging'; python 06_traslado_walm.py --mes 2026-10
  $env:WM_ENTORNO='staging'; python 06_traslado_walm.py --mes 2026-10 --aplicar --limite 3
Deja un CSV en finanzas/traslado_walm_<mes>_<entorno>_<fecha>.csv
"""
import os
import sys
import csv
import json
import argparse
import importlib
import xmlrpc.client
from datetime import datetime

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _wm_common import (configurar_log, log, banner, validar_entorno, get_db_connection,
                        OdooModelProxy, OdooWriteUncertain, ejecutar_sin_retorno,
                        cargar_catalogos, fijar_cxc, postear_chatter, leer_cfdi_b64,
                        normalizar_uuid, a_float, TBL_BILLING, MKP_FENIX, ENTORNO,
                        PAYMENT_METHOD_TRANSFERENCIA, TOLERANCIA_TOTAL, JOURNAL_WALMART_CODE)
import _sat_descarga as sat

# resolver_cliente es el de 03: el cliente queda igual que en un CFDI nuevo.
resolver_cliente = importlib.import_module('03_wm_loader_pull').resolver_cliente

CARPETA = os.path.join(_dir, 'finanzas')


# =============================================================================
# LECTURAS
# =============================================================================

def cfdis_del_mes(db, mes):
    """{UUID: cfdi} de los CFDI de Walmart del mes en el repositorio."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT cfdi_uuid, raw_json, xml_data FROM {TBL_BILLING}
                    WHERE marketplace = %s AND mkp_order_id LIKE 'CFDI:%%'
                      AND JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.fecha')) LIKE %s""",
                (MKP_FENIX, mes + '%'))
    salida = {}
    for r in cur.fetchall():
        if not r['xml_data']:
            continue
        cfdi = leer_cfdi_b64(r['xml_data'])
        raw = json.loads(r['raw_json']) if isinstance(r['raw_json'], str) else (r['raw_json'] or {})
        cfdi['pedido'] = raw.get('orden')
        salida[normalizar_uuid(r['cfdi_uuid'])] = cfdi
    cur.close()
    return salida


def candado(odoo):
    co = odoo.execute_kw('res.company', 'search_read', [[]],
                         {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                          'limit': 1})[0]
    fechas = [str(co[k]) for k in ('fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date')
              if co.get(k)]
    return max(fechas) if fechas else ''


def candidatas(odoo, diario_id, uuids):
    """Facturas publicadas con UUID de Walmart que no estan en WALM. =ilike con
    '%': el proceso manual guardo algunos UUID con sufijo '@...'."""
    lista = list(uuids)
    encontradas = []
    for i in range(0, len(lista), 40):
        tramo = lista[i:i + 40]
        dominio = ['|'] * (len(tramo) - 1) + [('l10n_mx_edi_cfdi_uuid', '=ilike', u + '%') for u in tramo]
        encontradas += odoo.execute_kw(
            'account.move', 'search_read',
            [[('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
              ('journal_id', '!=', diario_id)] + dominio],
            {'fields': ['id', 'name', 'invoice_origin', 'invoice_date', 'date', 'journal_id',
                        'partner_id', 'amount_total', 'payment_state', 'l10n_mx_edi_cfdi_uuid',
                        'l10n_mx_edi_cfdi_state']})
    return sorted(encontradas, key=lambda f: (str(f['invoice_date']), f['id']))


def otras_facturas_en_so(odoo, f):
    if not f['invoice_origin']:
        return []
    return odoo.execute_kw('account.move', 'search_read',
                           [[('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
                             ('invoice_origin', '=', f['invoice_origin']), ('id', '!=', f['id'])]],
                           {'fields': ['name']})


def conciliaciones(odoo, inv_id):
    """{cuenta: ([lineas de la factura], [contrapartes conciliadas])}. Por
    cuenta, no por id: las lineas del costo se recrean al publicar (16 de Amazon)."""
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', inv_id)]],
                             {'fields': ['id', 'account_id', 'matched_debit_ids', 'matched_credit_ids']})
    propias = {l['id'] for l in lineas}
    salida = {}
    for l in lineas:
        parciales = l['matched_debit_ids'] + l['matched_credit_ids']
        contrapartes = set()
        if parciales:
            for p in odoo.execute_kw('account.partial.reconcile', 'read', [parciales],
                                     {'fields': ['debit_move_id', 'credit_move_id']}):
                for k in ('debit_move_id', 'credit_move_id'):
                    if p[k] and p[k][0] not in propias:
                        contrapartes.add(p[k][0])
        ids, cps = salida.get(l['account_id'][0], ([], set()))
        salida[l['account_id'][0]] = (ids + [l['id']], cps | contrapartes)
    return {k: (ids, sorted(cps)) for k, (ids, cps) in salida.items()}


def foto(odoo, inv_id):
    """Lo que el traslado no debe cambiar."""
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', inv_id)]],
                             {'fields': ['display_type', 'account_id', 'balance', 'tax_ids', 'product_id']})
    iva = [l for l in lineas if l['display_type'] == 'tax']
    productos = sorted((l['product_id'][0] if l['product_id'] else 0, l['account_id'][0],
                        round(l['balance'], 2), tuple(sorted(l['tax_ids'])))
                       for l in lineas if l['display_type'] == 'product')
    return {'iva': round(iva[0]['balance'], 2) if len(iva) == 1 else None,
            'iva_cuenta': iva[0]['account_id'][0] if len(iva) == 1 else None,
            'productos': productos}


def costo(odoo, inv_id):
    """Linea puente del costo (cogs que no es 501) por producto: {producto: [cuenta, importe]}.
    Al volver a publicar Odoo la regenera con la cuenta y el costo vigentes; 06b la
    regresa a como estaba con esta foto."""
    salida = {}
    for l in odoo.execute_kw('account.move.line', 'search_read',
                             [[('move_id', '=', inv_id), ('display_type', '=', 'cogs'), ('balance', '<', 0)]],
                             {'fields': ['account_id', 'balance', 'product_id']}):
        pid = str(l['product_id'][0] if l['product_id'] else 0)
        cuenta = l['account_id'][1].split(' ')[0]
        actual = salida.setdefault(pid, [cuenta, 0.0])
        actual[1] = round(actual[1] - l['balance'], 2)
    return salida


# =============================================================================
# ESCRITURA
# =============================================================================

def restaurar_iva(odoo, inv_id, fotografia):
    """En borrador: regresa el IVA a la foto (Odoo lo recalcula por linea)."""
    iva = odoo.execute_kw('account.move.line', 'search_read',
                          [[('move_id', '=', inv_id), ('display_type', '=', 'tax')]],
                          {'fields': ['id', 'balance']})
    if fotografia['iva'] is not None and len(iva) == 1 and round(iva[0]['balance'], 2) != fotografia['iva']:
        odoo.execute_kw('account.move', 'write',
                        [[inv_id], {'line_ids': [(1, iva[0]['id'], {
                            'amount_currency': fotografia['iva'], 'balance': fotografia['iva']})]}],
                        {'context': {'tracking_disable': True}})
        return True
    return False


def reconciliar(odoo, inv_id, antes):
    ahora = conciliaciones(odoo, inv_id)
    hechas = 0
    for cuenta, (_, contrapartes) in antes.items():
        if not contrapartes or cuenta not in ahora:
            continue
        lineas, ya = ahora[cuenta]
        faltan = [c for c in contrapartes if c not in ya]
        if not faltan:
            continue
        vivas = odoo.execute_kw('account.move.line', 'search',
                                [[('id', 'in', faltan), ('reconciled', '=', False)]])
        abiertas = odoo.execute_kw('account.move.line', 'search',
                                   [[('id', 'in', lineas), ('reconciled', '=', False)]])
        if vivas and abiertas:
            ejecutar_sin_retorno(odoo, 'account.move.line', 'reconcile', abiertas + vivas)
            hechas += 1
    return hechas


def trasladar(odoo, catalogos, f, cfdi, nombre, partner_id):
    """Devuelve (estado, detalle). Se detiene en el primer paso que falla."""
    ctx = {'context': {'tracking_disable': True}}
    uuid = normalizar_uuid(f['l10n_mx_edi_cfdi_uuid'])
    paso = 'leer foto y conciliaciones'
    try:
        antes = conciliaciones(odoo, f['id'])
        conciliadas = {c for c, (_, cp) in antes.items() if cp}
        fot = foto(odoo, f['id'])
        f['costo_antes'] = costo(odoo, f['id'])
        paso = 'regresar a borrador'
        ejecutar_sin_retorno(odoo, 'account.move', 'button_draft', [f['id']])
        paso = 'cambiar diario'
        odoo.execute_kw('account.move', 'write',
                        [[f['id']], {'name': '/', 'journal_id': catalogos['diario_walmart']}], ctx)
        paso = 'poner nombre'
        odoo.execute_kw('account.move', 'write', [[f['id']], {'name': nombre}], ctx)
        paso = 'cambiar cliente'
        odoo.execute_kw('account.move', 'write', [[f['id']], {'partner_id': partner_id}], ctx)
        paso = 'datos del CFDI'
        fijar_cxc(odoo, f['id'], catalogos['cuenta_cxc'], {
            'l10n_mx_edi_usage': cfdi['receptor_uso'] or 'S01',
            'l10n_mx_edi_payment_method_id': catalogos['formas_pago'].get(
                cfdi['forma_pago'], PAYMENT_METHOD_TRANSFERENCIA),
            'l10n_mx_edi_payment_policy': cfdi['metodo_pago'] or 'PUE',
            'narration': f"CFDI autofacturador Walmart {nombre} | UUID {uuid}",
        })
        paso = 'restaurar IVA'
        if restaurar_iva(odoo, f['id'], fot):
            fijar_cxc(odoo, f['id'], catalogos['cuenta_cxc'])
        paso = 'publicar'
        try:
            odoo.execute_kw('account.move', 'action_post', [[f['id']]])
        except OdooWriteUncertain as e:
            log.warning(f"{f['name']}: post incierto, se verifica leyendo: {e}")
        paso = 'volver a conciliar'
        rehechas = reconciliar(odoo, f['id'], antes)

        paso = 'verificar'
        r = odoo.execute_kw('account.move', 'read', [[f['id']]],
                            {'fields': ['name', 'state', 'journal_id', 'partner_id', 'payment_state',
                                        'amount_total', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_state']})[0]
        vat = odoo.execute_kw('res.partner', 'read', [[r['partner_id'][0]]], {'fields': ['vat']})[0]['vat']
        cxc = odoo.execute_kw('account.move.line', 'search_read',
                              [[('move_id', '=', f['id']), ('display_type', '=', 'payment_term')]],
                              {'fields': ['account_id']})
        despues = conciliaciones(odoo, f['id'])
        perdidas = [c for c in conciliadas if not (despues.get(c) or (None, []))[1]]
        fot2 = foto(odoo, f['id'])
        f['costo_despues'] = costo(odoo, f['id'])
        problemas = []
        if r['state'] != 'posted':
            problemas.append(f"estado {r['state']}")
        if r['journal_id'][0] != catalogos['diario_walmart']:
            problemas.append(f"diario {r['journal_id'][1]}")
        if r['name'] != nombre:
            problemas.append(f"nombre {r['name']}")
        if (vat or '').upper() != (cfdi['receptor_rfc'] or '').upper():
            problemas.append(f"cliente {vat}")
        if not cxc or any(l['account_id'][0] != catalogos['cuenta_cxc'] for l in cxc):
            problemas.append('CxC')
        if abs(r['amount_total'] - f['amount_total']) > 0.005:
            problemas.append(f"total {f['amount_total']} -> {r['amount_total']}")
        if fot2 != fot:
            problemas.append('cambiaron IVA o lineas de producto')
        if r['payment_state'] != f['payment_state']:
            problemas.append(f"pago {f['payment_state']} -> {r['payment_state']}")
        if normalizar_uuid(r['l10n_mx_edi_cfdi_uuid']) != uuid:
            problemas.append('UUID cambio')
        if r['l10n_mx_edi_cfdi_state'] != f['l10n_mx_edi_cfdi_state']:
            problemas.append(f"estado del CFDI {f['l10n_mx_edi_cfdi_state']} -> {r['l10n_mx_edi_cfdi_state']}")
        if perdidas:
            problemas.append(f"{len(perdidas)} cuenta(s) quedaron sin conciliar")
        postear_chatter(odoo, f['id'], [
            f"Traslado al diario {JOURNAL_WALMART_CODE} (06_traslado_walm.py, Data): antes {f['name']} "
            f"en {f['journal_id'][1]}, cliente {f['partner_id'][1] if f['partner_id'] else '-'}.",
            f"Ahora {nombre}, cliente = receptor del CFDI ({cfdi['receptor_rfc']}), CxC 105.01.007. "
            f"Sin cambio de importes, impuestos ni UUID; no se timbra (CFDI de Walmart).",
        ])
        if problemas:
            return 'REVISAR', '; '.join(problemas)
        return 'TRASLADADA', (f"{len(conciliadas)} cuenta(s) conciliada(s) antes; "
                              f"{rehechas} se volvieron a conciliar")
    except (xmlrpc.client.Fault, OdooWriteUncertain, Exception) as e:
        return 'FALLO', f"en '{paso}': {str(e)[:300]}"


# =============================================================================
# MAIN
# =============================================================================

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mes', required=True, help='AAAA-MM de los CFDI de Walmart a trasladar')
    ap.add_argument('--aplicar', action='store_true', help='escribe en Odoo (sin esto, simula)')
    ap.add_argument('--limite', type=int, default=0, help='maximo de facturas a trasladar')
    args = ap.parse_args()

    configurar_log()
    banner(f"06 - TRASLADO A {JOURNAL_WALMART_CODE} | mes {args.mes} | "
           f"{'APLICAR' if args.aplicar else 'SIMULACION'}")
    validar_entorno()
    odoo = OdooModelProxy(timeout=300)
    catalogos = cargar_catalogos(odoo)
    lock = candado(odoo)
    db = get_db_connection()
    cfdis = cfdis_del_mes(db, args.mes)
    db.close()
    facturas = candidatas(odoo, catalogos['diario_walmart'], cfdis)
    log.info(f"Diario {JOURNAL_WALMART_CODE} (id {catalogos['diario_walmart']}) | candado "
             f"{lock or 'sin candado'} | {len(cfdis)} CFDI de Walmart del mes | "
             f"{len(facturas)} factura(s) fuera de {JOURNAL_WALMART_CODE}")

    existentes = {m['name'] for m in odoo.execute_kw(
        'account.move', 'search_read', [[('journal_id', '=', catalogos['diario_walmart'])]],
        {'fields': ['name']})}
    cache_clientes, filas, hechas = {}, [], 0
    for f in facturas:
        uuid = normalizar_uuid(f['l10n_mx_edi_cfdi_uuid'])
        cfdi = cfdis[uuid]
        nombre = f"{cfdi['serie'] or ''}-{cfdi['folio'] or ''}".strip('-')
        fila = {'factura': f['name'], 'so': f['invoice_origin'], 'pedido': cfdi.get('pedido'),
                'fecha': f['invoice_date'], 'fecha_contable': f['date'], 'total_odoo': f['amount_total'],
                'total_cfdi': cfdi['total'], 'pago': f['payment_state'], 'uuid': uuid,
                'cliente_antes': f['partner_id'][1] if f['partner_id'] else '',
                'receptor_rfc': cfdi['receptor_rfc'], 'receptor_nombre': cfdi.get('receptor_nombre'),
                'nombre_nuevo': nombre, 'estado': '', 'detalle': '', 'costo_antes': '', 'costo_despues': ''}
        otras = otras_facturas_en_so(odoo, f)
        if not (cfdi['serie'] and cfdi['folio']):
            fila['estado'], fila['detalle'] = 'SIN_FOLIO', 'el CFDI no trae serie y folio'
        elif nombre in existentes:
            fila['estado'], fila['detalle'] = 'NOMBRE_OCUPADO', f"{nombre} ya existe en {JOURNAL_WALMART_CODE}"
        elif lock and str(f['date']) <= lock:
            fila['estado'], fila['detalle'] = 'PERIODO_CERRADO', f"fecha contable {f['date']} <= candado {lock}"
        elif abs(a_float(f['amount_total']) - cfdi['total']) > TOLERANCIA_TOTAL:
            fila['estado'], fila['detalle'] = 'TOTAL_DISTINTO', (
                f"Odoo {a_float(f['amount_total']):,.2f} vs CFDI {cfdi['total']:,.2f}")
        elif f['payment_state'] != 'not_paid':
            fila['estado'], fila['detalle'] = 'CON_COBRO', f"payment_state {f['payment_state']}"
        elif otras:
            fila['estado'], fila['detalle'] = 'OTRA_FACTURA_EN_SO', ', '.join(o['name'] for o in otras)
        else:
            try:
                est = sat.consultar_estado(cfdi['emisor_rfc'], cfdi['receptor_rfc'], cfdi['total'], uuid)
                vigente = est['estado'] == 'Vigente'
                if not vigente:
                    fila['estado'], fila['detalle'] = 'CFDI_NO_VIGENTE', f"SAT: {est['estado']}"
            except sat.ErrorSAT as e:
                vigente = False
                fila['estado'], fila['detalle'] = 'SAT_SIN_RESPUESTA', str(e)[:200]
            if vigente:
                if not args.aplicar or (args.limite and hechas >= args.limite):
                    fila['estado'] = 'SE_TRASLADARIA' if not args.aplicar else 'PENDIENTE (limite)'
                else:
                    partner_id = resolver_cliente(odoo, cfdi, catalogos, cache_clientes)
                    if not partner_id:
                        fila['estado'], fila['detalle'] = 'FALLO', f"no se pudo resolver el cliente {cfdi['receptor_rfc']}"
                    else:
                        fila['estado'], fila['detalle'] = trasladar(odoo, catalogos, f, cfdi, nombre, partner_id)
                        fila['costo_antes'] = json.dumps(f.get('costo_antes', {}))
                        fila['costo_despues'] = json.dumps(f.get('costo_despues', {}))
                    hechas += 1
                    existentes.add(nombre)
                    log.info(f"{f['name']} -> {nombre}: {fila['estado']} {fila['detalle']}")
                    if fila['estado'] == 'FALLO':
                        filas.append(fila)
                        log.error(f"Se detiene: {f['name']} fallo {fila['detalle']}. Revisarla en Odoo "
                                  f"(puede haber quedado en borrador o sin conciliar).")
                        break
        filas.append(fila)

    os.makedirs(CARPETA, exist_ok=True)
    salida = os.path.join(CARPETA, f"traslado_walm_{args.mes}_{ENTORNO}_{datetime.now():%Y%m%d_%H%M}.csv")
    with open(salida, 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=list(filas[0]) if filas else ['factura'])
        w.writeheader()
        w.writerows(filas)
    resumen = {}
    for fila in filas:
        resumen[fila['estado']] = resumen.get(fila['estado'], 0) + 1
    log.info(f"Resumen: {resumen}")
    log.info(f"CSV: {salida}")
    return 1 if resumen.get('FALLO') or resumen.get('REVISAR') else 0


if __name__ == '__main__':
    sys.exit(main())
