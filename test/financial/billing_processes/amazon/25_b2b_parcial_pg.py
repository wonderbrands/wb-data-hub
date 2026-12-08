"""
25_b2b_parcial_pg.py -- USO UNICO. Orden Business con CFDI de Amazon solo por
una parte: se vincula el CFDI a su parte y el resto se factura a publico
general.

Jero, 8-dic-2026, decision sobre AB-1440 (702-6172070-5807446): "vinculen
AB-1440 por su parte ($3,874.52, el colchon King) y facturen a Publico en
General la diferencia de $2,358.07 (el Individual)". Ordenes de antes del
27-nov (cambio de modelo de Amazon): Amazon no timbro todos los envios. Mismo
criterio que el barrido historico.

Que hace con cada orden (--orden, repetible):
  1. Lee la fila de la tabla de control (TOTAL_DIFF, B2B_SPLIT_MISMATCH o
     PENDING_B2B_LINK) y los CFDI vivos de Amazon de la orden (con la regla
     del nominativo sobre el generico de 01).
  2. Empareja cada CFDI con UNA linea pendiente de la SO por importe
     (price_total +-1). Las lineas que sobran son la parte a publico general.
     Si algun CFDI no empareja, o no sobra nada, no toca la orden.
  3. Revalida en Odoo que la SO no tenga facturas vivas (fail-closed).
  4. Crea las facturas con crear_parte() de 01: mismos blindajes, mismo
     cuadre al centavo con el CFDI, timbrado de la parte a publico general
     (en prod), conciliacion con la salida y chatter.
       B2B  ref AUTOINV:<SO>:<uuid>, diario AMZB, fecha del CFDI, sin timbrar
       PG   ref AUTOINV:<SO>, fecha del dia, timbrada
  5. Deja la fila en ODOO_B2B_LINKED con las dos facturas en raw_json.

Simulacion por defecto. Escribe con --aplicar.
  $env:AMZ_ENTORNO='prod'; python 25_b2b_parcial_pg.py --orden 702-6172070-5807446
  $env:AMZ_ENTORNO='prod'; python 25_b2b_parcial_pg.py --orden 702-6172070-5807446 --aplicar
"""
import os
import sys
import importlib
import logging

_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(_dir)
amz = importlib.import_module('01_amz_billing')
from _amz_common import (ENTORNO, TBL_BILLING, MARKETPLACE, OdooModelProxy, get_db_connection,  # noqa: E402
                         validar_entorno, get_account_id, a_float, IDEMPOTENCY_PREFIX,
                         ACCOUNT_AMAZON_CXC)

log = logging.getLogger('25_b2b_parcial_pg')
APLICAR = '--aplicar' in sys.argv
ORDENES = [sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == '--orden' and i + 1 < len(sys.argv)]
ESTADOS = ('TOTAL_DIFF', 'B2B_SPLIT_MISMATCH', 'PENDING_B2B_LINK')
TOL = 1.0


def planear(odoo, db, order_id):
    """(record, so, partes) o (None, None, motivo)."""
    cur = db.cursor(dictionary=True)
    cur.execute(f"""SELECT id, mkp_order_id, odoo_so_name, cfdi_uuid, total_amount, raw_json, status,
                           retry_count_loader
                    FROM {TBL_BILLING} WHERE marketplace = %s AND mkp_order_id = %s""",
                (MARKETPLACE, order_id))
    record = cur.fetchone()
    if not record:
        return None, None, 'sin fila en la tabla de control'
    if record['status'] not in ESTADOS:
        return None, None, f"estado {record['status']}"
    cur.execute(amz.QUERY_CFDIS_B2B, (order_id,))
    cfdis = cur.fetchall()
    cur.close()
    if not cfdis:
        return None, None, 'sin CFDI vivo de Amazon'
    so = amz.buscar_so(odoo, record['odoo_so_name'])
    if not so:
        return None, None, f"no existe la SO {record['odoo_so_name']}"
    existentes = amz.facturas_existentes(odoo, so['name'], so)
    if existentes:
        return None, None, f"la SO ya tiene facturas: {', '.join(e['name'] for e in existentes)}"
    lineas = amz.leer_lineas_so(odoo, so)
    totales = {l['id']: l['price_total'] for l in odoo.execute_kw(
        'sale.order.line', 'read', [[l['id'] for l in lineas]], {'fields': ['price_total']})} if lineas else {}
    for l in lineas:
        l['price_total'] = totales.get(l['id'], 0.0)
    libres = list(lineas)
    partes = []
    for i, c in enumerate(sorted(cfdis, key=lambda x: (str(x['date']), str(x['folio']))), 1):
        total = a_float(c['total'])
        l = next((l for l in libres if abs(a_float(l.get('price_total')) - total) <= TOL), None)
        if not l:
            return None, None, (f"el CFDI {c['series']}-{c['folio']} por {total:,.2f} no empareja con "
                                f"ninguna linea pendiente de {so['name']}")
        libres.remove(l)
        partes.append({'ref': f"{IDEMPOTENCY_PREFIX}{so['name']}:{c['uuid']}", 'cfdi': c,
                       'lineas': [amz.comando_linea(l, l['product_uom_qty'])], 'referencia': total,
                       'etiqueta': f" [CFDI {c['series']}-{c['folio']}]", 'religar': [], 'es_b2b': True})
    if not libres:
        return None, None, 'los CFDI de Amazon cubren toda la SO: es un caso normal de 01'
    resto = round(sum(a_float(l.get('price_total')) for l in libres), 2)
    partes.append({'ref': f"{IDEMPOTENCY_PREFIX}{so['name']}", 'cfdi': {},
                   'lineas': [amz.comando_linea(l, l['product_uom_qty']) for l in libres],
                   'referencia': resto, 'etiqueta': ' [publico general]', 'religar': [], 'es_b2b': False})
    return record, so, partes


def main():
    validar_entorno()
    if not ORDENES:
        log.error('Falta --orden')
        return 2
    log.info(f"25 | {ENTORNO} | {'APLICAR' if APLICAR else 'SIMULACION'} | ordenes: {ORDENES}")
    odoo = OdooModelProxy(timeout=300)
    db = get_db_connection()
    account_cxc = get_account_id(odoo, ACCOUNT_AMAZON_CXC)
    catalogos = amz.cargar_catalogos(odoo)
    stats = amz.nuevos_stats()
    cache = {}
    error = False
    for order_id in ORDENES:
        record, so, partes = planear(odoo, db, order_id)
        if not record:
            log.warning(f"{order_id}: no se toca ({partes})")
            continue
        for p in partes:
            log.info(f"{order_id} {so['name']}{p['etiqueta']}: {'B2B' if p['es_b2b'] else 'PG'} "
                     f"${p['referencia']:,.2f} ref {p['ref']}")
        if not APLICAR:
            continue
        cur = db.cursor()
        cur.execute(f"UPDATE {TBL_BILLING} SET status = 'PROCESSING', processed_at = NOW() "
                    f"WHERE id = %s AND status = %s", (record['id'], record['status']))
        db.commit()
        ganado = cur.rowcount > 0
        cur.close()
        if not ganado:
            log.warning(f"{order_id}: la fila cambio de estado; no se toca")
            continue
        creadas = []
        for p in partes:
            # Revalidacion justo antes de crear (blindaje 2): solo las de esta corrida.
            propias = {i for c in creadas for i in c['inv_ids']}
            vivas = [e for e in amz.facturas_existentes(odoo, so['name'], so) if e['id'] not in propias]
            if vivas:
                raise Exception(f"{so['name']}: aparecio {vivas[0]['name']} antes de crear {p['ref']}")
            partner = amz.resolver_partner_b2b(odoo, p['cfdi'], so, catalogos, cache) if p['es_b2b'] else None
            c = amz.crear_parte(odoo, db, record, so, p, account_cxc, stats, catalogos, p['es_b2b'],
                                'B2B' if p['es_b2b'] else 'B2C_PUBLICO_GENERAL', partner)
            if c is None:
                log.error(f"{order_id}{p['etiqueta']}: crear_parte no creo la factura (ver la tabla de control)")
                error = True
                break
            c['inv_ids'] = [f['id'] for f in amz.buscar_por_ref(odoo, p['ref'])]
            creadas.append(c)
        if len(creadas) == len(partes):
            notas = ["B2B_PARCIAL_PG: CFDI de Amazon por su parte y el resto a publico general "
                     "(decision de Finanzas, 8-dic-2026)"]
            notas += [f"TIMBRADO_FALLIDO {c['factura']}" for c in creadas if c['timbre'] == 'FALLIDO']
            amz.update_staging(db, record['id'], 'ODOO_B2B_LINKED', cfdi_uuid=record['cfdi_uuid'],
                               error_log=' | '.join(notas),
                               facturas=[{'factura': c['factura'], 'uuid': c['uuid'], 'fecha': c['fecha'],
                                          'timbre': c['timbre'], 'total': c['total_odoo']} for c in creadas])
            for c in creadas:
                log.info(f"{order_id}: {c['factura']} {c['tipo']} total Odoo {c['total_odoo']} "
                         f"timbre {c['timbre']} {c['uuid'] or ''}")
    return 1 if error else 0


if __name__ == '__main__':
    sys.exit(main())
