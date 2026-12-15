# ── Sustituciones de CFDI de MeLi (relación 04) sin esperar una NC — hoja de ruta de Finanzas del 9-dic, fila 11 ──
# El comprador pide factura a su RFC después de la compra: MeLi emite una F2 que sustituye (relación 04) a la factura
# a Público en General que ya está en Odoo (F1). Hasta ahora el 06 solo la detectaba cuando llegaba una NC. Este script
# aplica el MISMO esquema ya acordado (substitute_invoice del 06): cancela la F1 en Odoo, carga la F2 en MELI con la
# venta, el costo original y las conciliaciones (cobro, salida). Solo si el SAT dice que la F1 está CANCELADA; si sigue
# vigente, no se toca y va a la lista para Finanzas.
#   MODO=lista    -> rezago: CSV de Finanzas (columnas "UUID" = F2, "UUID F1 sustituida", "Orden MeLi de la F1"; solo el
#                    grupo "1. Sustitución").
#   MODO=detectar -> automático (diario): las facturas a Público en General de MeLi con EDADES días (p. ej. 3, 10, 25) se
#                    vuelven a consultar en MeLi; si la vigente es otra con relación 04 a la de Odoo, se sustituye.
# Control: finance.mkp_billing_prod (marketplace MERCADO_LIBRE): cfdi_uuid pasa a la F2 y error_log anota la sustitución.
# Periodo: usa el candado efectivo (CANDADO_EXCEPCION=true respeta las excepciones de Odoo). DRY_RUN=true por defecto.
import os
import sys
import csv
import time
import base64
import importlib.util
import logging
from datetime import datetime, timedelta, timezone

os.environ.setdefault("RUN_MODE", "orders")        # el 06 valida RUN_MODE al importarse; aquí no corre su main
os.environ.setdefault("ODOO_TARGET", os.getenv("LOCAL_ODOO", "prod"))
_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("nc06", os.path.join(_HERE, "06_loader_ml_credit_notes.py"))
nc06 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nc06)
import MySQLdb
import requests
sys.path.insert(0, _HERE)
from status_sat import consultar_sat

log = logging.getLogger(__name__)
MODO = os.getenv("MODO", "lista").strip().lower()
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() == "true"
CASOS_FILE = os.getenv("CASOS_FILE", "")
EDADES = [int(x) for x in os.getenv("EDADES", "3,10,25").split(",") if x.strip()]
DESDE, HASTA = os.getenv("DESDE", "2026-01-01"), os.getenv("HASTA", "2099-12-31")    # fecha de la F2 (modo lista)
MAX_CASOS = int(os.getenv("MAX_CASOS", "1000"))
F1_DESDE = os.getenv("F1_DESDE", "")   # opcional: solo F1 con fecha >= (p. ej. para no chocar con un traslado en curso)
F1_HASTA = os.getenv("F1_HASTA", "")   # opcional: solo F1 con fecha <=
if nc06.ODOO_TARGET == "prod" and not DRY_RUN and os.getenv("CONFIRMAR_PROD") != "SUSTITUIR":
    raise SystemExit("Escritura en producción: falta CONFIRMAR_PROD=SUSTITUIR")


def sat_state(odoo, inv):
    """Estado SAT de la F1 con su XML adjunto (Vigente | Cancelado | No Encontrado | ERROR)."""
    att = odoo.read('ir.attachment', [('res_model', '=', 'account.move'), ('res_id', '=', inv['id']),
                                      ('name', '=ilike', f"{inv['l10n_mx_edi_cfdi_uuid']}.xml")], ['datas'], limit=1)
    if not att:
        return "SIN_XML"
    import xml.etree.ElementTree as ET
    root = ET.fromstring(base64.b64decode(att[0]['datas']))
    ns = {'cfdi': 'http://www.sat.gob.mx/cfd/4', 'tfd': 'http://www.sat.gob.mx/TimbreFiscalDigital'}
    tfd = root.find('.//tfd:TimbreFiscalDigital', ns)
    try:
        r = consultar_sat({"rfc_emisor": root.find('cfdi:Emisor', ns).get('Rfc'), "rfc_receptor": root.find('cfdi:Receptor', ns).get('Rfc'),
                           "total": root.get('Total'), "uuid": tfd.get('UUID'), "sello_ultimos_8": (root.get('Sello') or '')[-8:]})
        return r.get("estado") or "ERROR"
    except Exception as e:
        return f"ERROR: {str(e)[:80]}"


def main():
    db = MySQLdb.connect(host=nc06.DB_HOST, user=nc06.DB_USER, passwd=nc06.DB_PASSWORD, db=nc06.DB_NAME, charset='utf8mb4', autocommit=True)
    cur = db.cursor()
    odoo = nc06.Odoo()
    cfg = nc06.load_config(odoo)
    headers = nc06.ml_headers(db)
    if not headers:
        raise SystemExit("Sin token de MeLi")
    inv_fields = ['id', 'name', 'state', 'journal_id', 'team_id', 'invoice_origin', 'l10n_mx_edi_cfdi_uuid', 'amount_total',
                  'date', 'l10n_mx_edi_cfdi_state', 'partner_id']
    casos = []   # (orden, uuid F2 esperado o None, F1 en Odoo)
    if MODO == "lista":
        rows = [r for r in csv.DictReader(open(CASOS_FILE, encoding="utf-8-sig"))
                if r.get("Grupo", "").startswith("1.") and r.get("Orden MeLi de la F1") and DESDE <= r["Fecha CFDI"][:10] <= HASTA]
        f1s = {r["UUID F1 sustituida"].upper(): r for r in rows}
        found = []
        uu = list(f1s)
        for i in range(0, len(uu), 200):
            found += odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
                                                ('l10n_mx_edi_cfdi_uuid', 'in', uu[i:i + 200])], inv_fields)
        by_uuid = {(f['l10n_mx_edi_cfdi_uuid'] or '').upper(): f for f in found}
        for u, r in f1s.items():
            casos.append((r["Orden MeLi de la F1"], r["UUID"].upper(), by_uuid.get(u)))
    else:
        hoy = (datetime.now(timezone.utc) - timedelta(hours=6)).date()
        fechas = [str(hoy - timedelta(days=d)) for d in EDADES]
        pg = odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'), ('journal_id', '=', cfg['journal_invoice']),
                                        ('partner_id', '=', nc06.PARTNER_ID_PUBLICO_GENERAL), ('date', 'in', fechas)], inv_fields)
        sos = {s['name']: s['channel_order_reference'] for s in
               odoo.read('sale.order', [('name', 'in', list({p['invoice_origin'] for p in pg if p['invoice_origin']}))],
                         ['name', 'channel_order_reference'])}
        casos = [(sos.get(p['invoice_origin']), None, p) for p in pg if sos.get(p['invoice_origin'])]
    log.info(f"=== Sustituciones relación 04 | modo {MODO} | {'EN SECO' if DRY_RUN else 'REAL'} | {nc06.ODOO_URL} | "
             f"candado {cfg['lock_date'] or '-'} | casos {len(casos)} ===")
    counts, out = {}, []
    for order, f2_uuid, f1 in casos[:MAX_CASOS]:
        row = {"Orden": order, "F1": f1['name'] if f1 else "", "UUID F1": f1['l10n_mx_edi_cfdi_uuid'] if f1 else "", "UUID F2": f2_uuid or ""}
        status = None
        if f1 and ((F1_DESDE and str(f1['date']) < F1_DESDE) or (F1_HASTA and str(f1['date']) > F1_HASTA)):
            continue
        if not f1 and f2_uuid and odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
                                                            ('l10n_mx_edi_cfdi_uuid', '=ilike', f2_uuid)], ['id'], limit=1):
            counts["YA_SUSTITUIDA"] = counts.get("YA_SUSTITUIDA", 0) + 1   # corrida anterior: no es excepción
            continue
        if not f1:
            status, note = "F1_NO_PUBLICADA_EN_ODOO", "La F1 no está publicada en Odoo (ya sustituida, cancelada o nunca cargada)"
        else:
            doc = nc06.fetch_sale_document(headers, order)
            time.sleep(0.25)
            f2 = nc06.parse_invoice_cfdi(doc) if doc else None
            f1u = (f1['l10n_mx_edi_cfdi_uuid'] or '').upper()
            if not f2 or f2['uuid'] == f1u:
                status, note = "SIN_SUSTITUCION", "MeLi devuelve la misma factura (no hay F2)" if f2 else "MeLi no devolvió factura"
            elif f2_uuid and f2['uuid'] != f2_uuid:
                status, note = "OTRA_F2", f"MeLi devuelve {f2['uuid']}, no la F2 de la lista"
            elif f1u not in [u.upper() for u in f2['rels'].get('04', [])]:
                status, note = "SIN_RELACION_04", f"La vigente {f2['serie']}-{f2['folio']} no sustituye a la F1: {f2['rels']}"
            elif f1['l10n_mx_edi_cfdi_state']:
                status, note = "F1_TIMBRADA_POR_ODOO", "La F1 la timbró Odoo: no se cancela desde aquí"
            elif abs(f2['total'] - f1['amount_total']) > nc06.CENTS_TOLERANCE:   # hasta $0.15, como cobros y NC (Finanzas 10-dic)
                status, note = "TOTAL_DISTINTO", f"F2 ${f2['total']:,.2f} vs F1 ${f1['amount_total']:,.2f}"
            elif cfg['lock_date'] and min(f2['date'], f1['date']) <= cfg['lock_date']:
                status, note = "PERIODO_CERRADO", f"F2 {f2['date']} / F1 {f1['date']} (candado {cfg['lock_date']})"
            else:
                sat = sat_state(odoo, f1)
                row["SAT F1"] = sat
                if sat != "Cancelado":
                    status, note = "F1_VIGENTE_SAT" if sat == "Vigente" else "SAT_SIN_RESPUESTA", f"SAT de la F1: {sat}"
                elif DRY_RUN:
                    status, note = "POR_SUSTITUIR", f"{f1['name']} -> {f2['serie']}-{f2['folio']} a {f2['rfc']}"
                else:
                    try:
                        plan = {'pg': f1, 'f2': f2, 'f2_xml': doc, 'so': None}
                        so = odoo.read('sale.order', [('name', '=', f1['invoice_origin'])], ['id'], limit=1)
                        plan['so'] = so[0] if so else None
                        f2_id, notes = nc06.substitute_invoice(odoo, None, plan, cfg)
                        status, note = "SUSTITUIDA", "; ".join(notes)
                    except Exception as e:
                        f2_id = None
                        status, note = "ERROR", str(e)[:300]
                    if status == "SUSTITUIDA":   # la tabla de control apunta a la F2 (reintenta si MySQL está ocupado)
                        for attempt in range(3):
                            try:
                                cur.execute("UPDATE finance.mkp_billing_prod SET cfdi_uuid = %s, error_log = %s WHERE marketplace = %s AND mkp_order_id = %s",
                                            (f2['uuid'], f"Sustituida (relación 04): {f1['name']} {f1u} -> {f2['serie']}-{f2['folio']} {f2['uuid']}",
                                             nc06.MKP_MARKETPLACE, order))
                                break
                            except MySQLdb.OperationalError:
                                time.sleep(10 * (attempt + 1))
        counts[status] = counts.get(status, 0) + 1
        row.update({"Estado": status, "Nota": note})
        if not DRY_RUN and status not in ("SIN_SUSTITUCION", "OTRA_F2"):   # control para la alerta diaria
          try:
            cur.execute("""INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, odoo_so_name, cfdi_uuid, status, error_log, processed_at)
                           VALUES (%s, %s, %s, %s, %s, %s, NOW())
                           ON DUPLICATE KEY UPDATE status = VALUES(status), error_log = VALUES(error_log), processed_at = NOW()""",
                        (nc06.MKP_MARKETPLACE.replace('MERCADO_LIBRE', 'MERCADO_LIBRE_SUST', 1), order,
                         f1['invoice_origin'] if f1 else None, f2_uuid, status, note[:2000]))
          except MySQLdb.OperationalError as e:
            log.warning(f"{order}: no se pudo anotar el control ({e}); el CSV lo trae")
        out.append(row)
        if status not in ("SIN_SUSTITUCION",):
            log.info(f"{order} {row['F1']}: {status} {note}")
    path = os.path.join(_HERE, "finanzas", f"Sustituciones_rel04_{MODO}_{'seco_' if DRY_RUN else ''}{datetime.now():%Y-%m-%d_%H%M}.csv")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["Orden", "F1", "UUID F1", "UUID F2", "SAT F1", "Estado", "Nota"])
        w.writeheader()
        w.writerows(out)
    log.info(f"=== Resumen: {counts} | CSV: {path} ===")
    db.close()


if __name__ == "__main__":
    main()
