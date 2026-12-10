"""
10_renumerar_facturas_amz_business.py
-------------------------------------
RENUMERACION DE LAS FACTURAS DE AMAZON BUSINESS (una sola vez)

Toda factura o NC emitida por Amazon lleva en Odoo la serie y el folio de su
CFDI, en el diario AMZB, nunca la secuencia de Odoo (flujo de devoluciones
v4; correo de Jero, 25-nov-2026: "renumerar todas las facturas AB existentes
lo antes posible"). Las NC (NCAB-…) ya nacen asi en 07. Este script mueve las
facturas de Business que 01 registro en INV (INV/2026/…) a AMZB con su
serie-folio (AB-1154). Las nuevas tienen que nacer asi en 01 (cambio aparte,
en la rama de facturacion).

COMO (probado en Odoo de pruebas el 25-nov-2026)
  Odoo no deja cambiar el diario ni los importes de un asiento publicado:
  1. Foto de la factura: lineas, lineas de costo y contrapartidas conciliadas
     (cobro, NC, salida de almacen). Se guarda en un JSON antes de tocar nada.
  2. button_draft (deshace las conciliaciones y borra las lineas de costo),
     nombre '/', diario AMZB, nombre AB-<folio>.
  3. Se vuelven a poner las lineas de costo de la foto y se publica con el
     contexto move_reverse_cancel, para que Odoo NO recalcule el costo: sin
     salida de almacen lo recalcula al costo estandar de hoy (AB-1154 paso de
     1,174.31 a 854.37 y descuadro la 205.06.003 contra su NC).
  4. Se reconcilia cada contrapartida con la linea de la misma cuenta.
  5. Se verifica: mismas lineas e importes, mismo saldo y estado de pago,
     mismo UUID. Cualquier diferencia detiene la corrida.

  El UUID, la ref AUTOINV:, la SO y las NC ligadas (reversed_entry_id) no
  cambian: el id de la factura es el mismo.

LO QUE NO SE TOCA
  - Facturas con fecha en periodo cerrado (bloqueo global, de ventas o de
    impuestos): se listan. Para moverlas, Finanzas abre los tres bloqueos.
  - Facturas que ya estan en AMZB.

BLINDAJES
  Fail-closed: si la foto falla, no se toca la factura. Si algo falla con la
  factura en borrador, la corrida se detiene y el log dice que factura quedo
  en borrador; la foto del JSON permite rehacerla. Concurrencia 1, a mano.

VARIABLES
  AMZ_RENUM_APPLY   true = renumera. Por default solo lista lo que haria.
  AMZ_RENUM_LIMIT   maximo de facturas por corrida (default 5 en pruebas,
                    sin limite en produccion)
  AMZ_RENUM_NAMES   solo estas facturas (INV/2026/…, separadas por coma)
"""

import os
import sys
import json
import logging
import xmlrpc.client
from datetime import datetime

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
    ENTORNO, validar_entorno, banner, get_db_connection, OdooModelProxy, OdooWriteUncertain,
)

APPLY = os.getenv('AMZ_RENUM_APPLY', 'false').lower().strip() in ('1', 'true', 'si')
_limite = os.getenv('AMZ_RENUM_LIMIT', '' if ENTORNO == 'prod' else '5').strip()
LIMITE = int(_limite) if _limite else None
NOMBRES = [n.strip() for n in os.getenv('AMZ_RENUM_NAMES', '').split(',') if n.strip()]
DIARIO_B2B = os.getenv('AMZ_B2B_JOURNAL', 'AMZB').strip()

CAMPOS_LINEA = ['id', 'account_id', 'debit', 'credit', 'display_type', 'product_id', 'name',
                'partner_id', 'quantity', 'reconciled', 'matched_debit_ids', 'matched_credit_ids']
CAMPOS_FACTURA = ['id', 'name', 'journal_id', 'state', 'date', 'invoice_date', 'payment_state',
                  'amount_total', 'amount_residual', 'l10n_mx_edi_cfdi_uuid']


class Detener(Exception):
    """Algo salio mal con una factura ya en borrador: no se sigue."""


def llamar(odoo, modelo, metodo, ids, contexto=None):
    """Metodos que hacen el trabajo y fallan al responder ('cannot marshal None')."""
    try:
        odoo.execute_kw(modelo, metodo, [ids], {'context': contexto} if contexto else {})
    except xmlrpc.client.Fault as e:
        if 'cannot marshal None' not in (e.faultString or ''):
            raise


def folios_amazon(db_conn):
    """UUID -> 'AB-<folio>' de los CFDI de ingreso de Amazon Business."""
    cursor = db_conn.cursor(dictionary=True)
    cursor.execute("""SELECT UPPER(uuid) AS uuid, series, invoice FROM somos_reyes.amz_b2b_invoices
                      WHERE receipt_type = 'I' AND uuid IS NOT NULL""")
    folios = {r['uuid']: f"{r['series']}-{r['invoice']}" for r in cursor.fetchall()}
    cursor.close()
    return folios


def candidatas(odoo, folios, diario_b2b):
    dominio = [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
               ('journal_id', '!=', diario_b2b)]
    if NOMBRES:
        dominio.append(('name', 'in', NOMBRES))
    uuids, facturas = sorted(folios), []
    for i in range(0, len(uuids), 300):
        facturas += odoo.execute_kw('account.move', 'search_read',
                                    [dominio + [('l10n_mx_edi_cfdi_uuid', 'in', uuids[i:i + 300])]],
                                    {'fields': CAMPOS_FACTURA, 'order': 'invoice_date, id'})
    return facturas


def foto(odoo, move_id):
    factura = odoo.execute_kw('account.move', 'read', [[move_id]], {'fields': CAMPOS_FACTURA})[0]
    lineas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', move_id)]],
                             {'fields': CAMPOS_LINEA})
    parciales = [p for l in lineas for p in l['matched_debit_ids'] + l['matched_credit_ids']]
    propias = {l['id'] for l in lineas}
    contrapartes = set()
    if parciales:
        for p in odoo.execute_kw('account.partial.reconcile', 'read', [parciales],
                                 {'fields': ['debit_move_id', 'credit_move_id']}):
            contrapartes |= {p['debit_move_id'][0], p['credit_move_id'][0]} - propias
    return factura, lineas, sorted(contrapartes)


def huella(lineas):
    return sorted((l['account_id'][0], round(l['debit'], 2), round(l['credit'], 2)) for l in lineas)


def renumerar(odoo, f, folio, diario_b2b, bitacora):
    antes, lineas, contrapartes = foto(odoo, f['id'])
    costo = [l for l in lineas if l['display_type'] == 'cogs']
    bitacora.append({'factura': antes, 'folio': folio, 'lineas': lineas,
                     'contrapartes': contrapartes})
    guardar_bitacora(bitacora)

    llamar(odoo, 'account.move', 'button_draft', [f['id']])
    try:
        odoo.execute_kw('account.move', 'write', [[f['id']], {'name': '/'}])
        odoo.execute_kw('account.move', 'write', [[f['id']], {'journal_id': diario_b2b}])
        odoo.execute_kw('account.move', 'write', [[f['id']], {
            'name': folio,
            'line_ids': [(0, 0, {'display_type': 'cogs', 'account_id': l['account_id'][0],
                                 'debit': l['debit'], 'credit': l['credit'],
                                 'product_id': l['product_id'][0] if l['product_id'] else False,
                                 'quantity': l['quantity'], 'name': l['name'],
                                 'partner_id': l['partner_id'][0] if l['partner_id'] else False})
                         for l in costo]}])
        # move_reverse_cancel: Odoo no recalcula las lineas de costo al publicar.
        llamar(odoo, 'account.move', 'action_post', [f['id']], {'move_reverse_cancel': True})
    except (xmlrpc.client.Fault, OdooWriteUncertain) as e:
        raise Detener(f"{antes['name']} (id {f['id']}) quedo a medias, revisar en Odoo: {e}")

    # Cada contrapartida vuelve con la linea de su misma cuenta.
    nuevas = odoo.execute_kw('account.move.line', 'search_read', [[('move_id', '=', f['id'])]],
                             {'fields': CAMPOS_LINEA})
    abiertas = odoo.execute_kw('account.move.line', 'search_read',
                               [[('id', 'in', contrapartes), ('reconciled', '=', False)]],
                               {'fields': ['id', 'account_id']})
    for cuenta in {a['account_id'][0] for a in abiertas}:
        ids = ([l['id'] for l in nuevas if l['account_id'][0] == cuenta and not l['reconciled']]
               + [a['id'] for a in abiertas if a['account_id'][0] == cuenta])
        llamar(odoo, 'account.move.line', 'reconcile', ids)

    despues, lineas_despues, _ = foto(odoo, f['id'])
    problemas = []
    if despues['state'] != 'posted' or despues['name'] != folio or despues['journal_id'][0] != diario_b2b:
        problemas.append(f"quedo {despues['name']} en {despues['journal_id'][1]} ({despues['state']})")
    if huella(lineas_despues) != huella(lineas):
        problemas.append('las lineas o importes cambiaron')
    for campo in ('payment_state', 'amount_residual', 'l10n_mx_edi_cfdi_uuid'):
        if despues[campo] != antes[campo]:
            problemas.append(f"{campo}: {antes[campo]} -> {despues[campo]}")
    if problemas:
        raise Detener(f"{antes['name']} -> {folio}: {'; '.join(problemas)}")
    log.info(f"{antes['name']} -> {folio} | {antes['payment_state']} | "
             f"{len(costo)} linea(s) de costo conservadas | {len(contrapartes)} conciliacion(es) rehechas")


_bitacora_ruta = os.path.join(_dir, f"renumeracion_ab_{datetime.now():%Y%m%d_%H%M}.json")


def guardar_bitacora(bitacora):
    with open(_bitacora_ruta, 'w', encoding='utf-8') as fh:
        json.dump(bitacora, fh, ensure_ascii=False, indent=1, default=str)


def run():
    validar_entorno()
    db_conn = get_db_connection()
    folios = folios_amazon(db_conn)
    db_conn.close()
    odoo = OdooModelProxy()
    diario = odoo.execute_kw('account.journal', 'search', [[('code', '=', DIARIO_B2B)]], {'limit': 1})
    if not diario:
        raise Exception(f"No existe el diario {DIARIO_B2B} (09_setup_odoo_nc_amz.py).")
    compania = odoo.execute_kw('res.company', 'search_read', [[]],
                               {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'tax_lock_date'],
                                'limit': 1})[0]
    # Las tres fechas: la factura lleva IVA y el bloqueo de impuestos tambien
    # impide pasarla a borrador (probado el 7-dic con AB-1071 y AB-1046).
    cierre = max([str(d) for d in (compania['fiscalyear_lock_date'], compania['sale_lock_date'],
                                    compania['tax_lock_date']) if d] or [''])

    facturas = candidatas(odoo, folios, diario[0])
    cerradas = [f for f in facturas if cierre and f['date'] <= cierre]
    abiertas = [f for f in facturas if f not in cerradas]
    log.info(f"{len(facturas)} factura(s) de Amazon Business fuera de {DIARIO_B2B}: "
             f"{len(abiertas)} en periodo abierto, {len(cerradas)} en periodo cerrado (al {cierre})"
             f"{'' if APPLY else ' | solo lectura (AMZ_RENUM_APPLY=true para renumerar)'}")
    for f in cerradas:
        log.warning(f"PERIODO_CERRADO: {f['name']} ({f['date']}) -> "
                    f"{folios[f['l10n_mx_edi_cfdi_uuid'].upper()]} no se puede renumerar")
    lote = abiertas[:LIMITE] if LIMITE is not None else abiertas
    if not APPLY:
        for f in lote:
            log.info(f"RENUMERARIA {f['name']} ({f['invoice_date']}, {f['payment_state']}) -> "
                     f"{folios[f['l10n_mx_edi_cfdi_uuid'].upper()]}")
        return

    bitacora, hechas = [], 0
    for f in lote:
        renumerar(odoo, f, folios[f['l10n_mx_edi_cfdi_uuid'].upper()], diario[0], bitacora)
        hechas += 1
    log.info(f"Renumeradas {hechas} de {len(abiertas)}. Foto previa en {_bitacora_ruta}")


if __name__ == '__main__':
    banner('RENUMERACION DE FACTURAS AMAZON BUSINESS')
    try:
        run()
    except Detener as e:
        log.error(f"CORRIDA DETENIDA: {e}")
        sys.exit(1)
    except Exception as e:
        log.error(f'Fallo critico en la renumeracion: {e}')
        sys.exit(1)
