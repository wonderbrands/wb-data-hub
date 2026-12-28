# ── Sustituciones de CFDI de MeLi (relación 04) sin esperar una NC — hoja de ruta de Finanzas del 9-dic, fila 11 ──
# El comprador pide factura a su RFC después de la compra: MeLi emite una F2 que sustituye (relación 04) a la factura
# a Público en General que ya está en Odoo (F1). Hasta ahora el 06 solo la detectaba cuando llegaba una NC. Este script
# aplica el MISMO esquema ya acordado (substitute_invoice del 06): cancela la F1 en Odoo, carga la F2 en MELI con la
# venta, el costo original y las conciliaciones (cobro, salida). Solo si el SAT dice que la F1 está CANCELADA; si sigue
# vigente, no se toca y va a la lista para Finanzas.
#   MODO=lista    -> rezago: CSV de Finanzas (columnas "UUID" = F2, "UUID F1 sustituida", "Orden MeLi de la F1"; solo el
#                    grupo "1. Sustitución").
#   MODO=detectar -> automático (diario): las facturas a Público en General de MeLi se vuelven a consultar en MeLi cuando
#                    cumplen EDADES días (p. ej. 3, 10, 25); si la vigente es otra con relación 04 a la de Odoo, se sustituye.
#
# Nada se pierde si una corrida falla (24-dic; el flujo falló del 10 al 17-dic y esas fechas no se revisaron):
#   * AVANCE POR EDAD: finance.mkp_billing_prod guarda, por tienda y edad, hasta qué fecha de factura se revisó
#     (marketplace MERCADO_LIBRE_REVSUST*, mkp_order_id 'EDAD:<n>', error_log en JSON). Cada corrida sigue desde ahí hasta
#     hoy, en orden de fecha. Sin avance guardado, parte de CORRIDAS_HECHAS_HASTA: la última corrida buena anterior a este cambio.
#   * PENDIENTES: PERIODO_CERRADO, F1_VIGENTE_SAT, SAT_SIN_RESPUESTA, MELI_SIN_RESPUESTA y ERROR se vuelven a evaluar en
#     cada corrida. Antes de llamar a MeLi se descarta lo que sigue igual: periodo aún cerrado, F1 aún vigente en el SAT.
#     Primero se terminan las sustituciones que quedaron a medias (F1 cancelada y F2 en borrador): mientras tanto la venta
#     no tiene factura en Odoo, así que quedan en ERROR hasta que la F2 se publique. El resto rota: MAX_PENDIENTES por
#     corrida, el que lleva más tiempo sin revisarse primero. Si MeLi falla en los pendientes, las edades se revisan igual.
#   * TOPE: MAX_CASOS consultas a MeLi por corrida entre las dos cosas (lo normal es ~500: ~170 facturas por día x 3
#     edades). Lo que no cabe sigue en la siguiente corrida. Si MeLi no responde MAX_FALLAS veces seguidas, se detiene.
#
# REPASO MANUAL de fechas concretas: FECHAS_F1 = fechas de la F1 ("2026-11-15..2026-11-16,2026-11-30"); no toca el avance
# ni los pendientes. Lo que tocaba del 10 al 17-dic son las F1 del 7 al 14-dic (3 días), 30-nov al 7-dic (10 días) y 15 al
# 22-nov (25 días). Las del 8 al 14-dic ya se consultaron a los 10 días (corridas del 18 al 24-dic). Quedan ~3,950
# facturas, en tres ejecuciones manuales de ml_sustituciones_flow, primero con dry_run=true (no choca con la diaria de
# las 10:40: el flujo admite una a la vez):
#     1) fechas_f1 = 2026-11-30..2026-12-07   max_casos = 1500   (~1,290 facturas)
#     2) fechas_f1 = 2026-11-15..2026-11-16   max_casos = 1500   (~1,210 facturas)
#     3) fechas_f1 = 2026-11-17..2026-11-22   max_casos = 1500   (~1,470 facturas)
#   Si el periodo de noviembre está cerrado, esos casos quedan en PERIODO_CERRADO y entran solos cuando se reabra.
# Control: finance.mkp_billing_prod (marketplace MERCADO_LIBRE): cfdi_uuid pasa a la F2 y error_log anota la sustitución.
# Periodo: usa el candado efectivo (CANDADO_EXCEPCION=true respeta las excepciones de Odoo). DRY_RUN=true por defecto.
import os
import re
import sys
import csv
import json
import time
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

log = logging.getLogger(__name__)
MODO = os.getenv("MODO", "lista").strip().lower()
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() == "true"
CASOS_FILE = os.getenv("CASOS_FILE", "")
EDADES = [int(x) for x in os.getenv("EDADES", "3,10,25").split(",") if x.strip()]
DESDE, HASTA = os.getenv("DESDE", "2026-01-01"), os.getenv("HASTA", "2099-12-31")    # fecha de la F2 (modo lista)
MAX_CASOS = int(os.getenv("MAX_CASOS", "1000"))
F1_DESDE = os.getenv("F1_DESDE", "")   # opcional: solo F1 con fecha >= (p. ej. para no chocar con un traslado en curso)
F1_HASTA = os.getenv("F1_HASTA", "")   # opcional: solo F1 con fecha <=
FECHAS_F1 = os.getenv("FECHAS_F1", "").strip()   # repaso manual (modo detectar): fechas de la F1
MAX_PENDIENTES = int(os.getenv("MAX_PENDIENTES", "200"))   # pendientes por corrida que cuestan una consulta (SAT o MeLi)
MAX_FALLAS = int(os.getenv("MAX_FALLAS", "10"))            # fallas seguidas de MeLi antes de detener la corrida
CORRIDAS_HECHAS_HASTA = os.getenv("CORRIDAS_HECHAS_HASTA", "2026-12-24")   # hasta ese día revisó la versión sin avance
MKP_SUST = nc06.MKP_MARKETPLACE.replace('MERCADO_LIBRE', 'MERCADO_LIBRE_SUST', 1)
MKP_REV = nc06.MKP_MARKETPLACE.replace('MERCADO_LIBRE', 'MERCADO_LIBRE_REVSUST', 1)
RETOMAR = ('PERIODO_CERRADO', 'F1_VIGENTE_SAT', 'SAT_SIN_RESPUESTA', 'MELI_SIN_RESPUESTA', 'ERROR')
INV_FIELDS = ['id', 'name', 'state', 'journal_id', 'team_id', 'invoice_origin', 'l10n_mx_edi_cfdi_uuid', 'amount_total',
              'date', 'l10n_mx_edi_cfdi_state', 'partner_id']
if nc06.ODOO_TARGET == "prod" and not DRY_RUN and os.getenv("CONFIRMAR_PROD") != "SUSTITUIR":
    raise SystemExit("Escritura en producción: falta CONFIRMAR_PROD=SUSTITUIR")


def rango_fechas(txt):
    """'2026-11-15..2026-11-17,2026-11-30' -> lista de fechas ISO, sin repetir y en orden."""
    out = set()
    for parte in (x.strip() for x in txt.split(",") if x.strip()):
        ini, _, fin = parte.partition("..")
        d, fin = datetime.strptime(ini.strip(), "%Y-%m-%d").date(), datetime.strptime((fin or ini).strip(), "%Y-%m-%d").date()
        if fin < d:
            raise SystemExit(f"FECHAS_F1: rango al revés '{parte}'")
        while d <= fin:
            out.add(str(d))
            d += timedelta(days=1)
    return sorted(out)


def leer_avance(cur, edad):
    """(última fecha de F1 revisada completa, último id de la fecha siguiente si quedó a medias)."""
    cur.execute("SELECT error_log FROM finance.mkp_billing_prod WHERE marketplace = %s AND mkp_order_id = %s", (MKP_REV, f"EDAD:{edad}"))
    row = cur.fetchone()
    if not row or not row[0]:
        return datetime.strptime(CORRIDAS_HECHAS_HASTA, "%Y-%m-%d").date() - timedelta(days=edad), 0
    a = json.loads(row[0])
    return datetime.strptime(a["hasta"], "%Y-%m-%d").date(), int(a.get("ultimo_id") or 0)


def guardar_avance(cur, edad, hasta, ultimo_id=0):
    if DRY_RUN:
        return
    ejecutar(cur, """INSERT INTO finance.mkp_billing_prod (marketplace, mkp_order_id, status, error_log, processed_at)
                     VALUES (%s, %s, 'REVISADO_HASTA', %s, UTC_TIMESTAMP())
                     ON DUPLICATE KEY UPDATE error_log = VALUES(error_log), processed_at = UTC_TIMESTAMP()""",
             (MKP_REV, f"EDAD:{edad}", json.dumps({"hasta": str(hasta), "ultimo_id": ultimo_id})))


def ejecutar(cur, sql, params):
    """Escritura en la tabla de control: reintenta si MySQL está ocupado."""
    for attempt in range(3):
        try:
            return cur.execute(sql, params)
        except MySQLdb.OperationalError:
            if attempt == 2:
                raise
            time.sleep(10 * (attempt + 1))


def facturas_pg(odoo, cfg, fecha, desde_id=0):
    """[(orden, F1)] de las facturas a Público en General de esa fecha, por id."""
    pg = odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'), ('journal_id', '=', cfg['journal_invoice']),
                                    ('partner_id', '=', nc06.PARTNER_ID_PUBLICO_GENERAL), ('date', '=', fecha), ('id', '>', desde_id)],
                   INV_FIELDS, order='id')
    sos = {}
    nombres = sorted({p['invoice_origin'] for p in pg if p['invoice_origin']})
    if nombres:
        sos = {x['name']: x['channel_order_reference'] for x in
               odoo.read('sale.order', [('name', 'in', nombres)], ['name', 'channel_order_reference'])}
    return [(sos.get(p['invoice_origin']), p) for p in pg]


def pendientes(cur, odoo, cfg):
    """Dos listas [(orden, F1)] de sustituciones por retomar: las que quedaron a medias (F1 fuera de Odoo) y hasta
    MAX_PENDIENTES del resto, el que lleva más tiempo sin revisarse primero. Sin llamar a MeLi descarta las que siguen
    igual. La F1 es la factura que la tabla de control tiene para la orden."""
    cur.execute(f"""SELECT s.mkp_order_id, s.status, IFNULL(s.error_log, ''), b.cfdi_uuid FROM finance.mkp_billing_prod s
                    JOIN finance.mkp_billing_prod b ON b.marketplace = %s AND b.mkp_order_id = s.mkp_order_id
                    WHERE s.marketplace = %s AND s.status IN ({','.join(['%s'] * len(RETOMAR))}) AND b.cfdi_uuid IS NOT NULL
                    ORDER BY s.processed_at, s.id""", (nc06.MKP_MARKETPLACE, MKP_SUST, *RETOMAR))
    rows = [(str(o), st, note, (u or '').upper()) for o, st, note, u in cur.fetchall()]
    f1s = {}
    for i in range(0, len(rows), 500):   # publicadas y canceladas: una cancelada con su F2 en borrador está a medias
        for f in odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('l10n_mx_edi_cfdi_uuid', 'in', [r[3] for r in rows[i:i + 500]])], INV_FIELDS):
            u = (f['l10n_mx_edi_cfdi_uuid'] or '').upper()
            if u not in f1s or f['state'] == 'posted':
                f1s[u] = f
    medias, resto, cerrados = [], [], 0
    for order, st, note, u in rows:
        f1 = f1s.get(u)
        if st == 'PERIODO_CERRADO' and f1:   # no cuesta ninguna consulta: no ocupa lugar en el tope
            fechas = re.findall(r'\d{4}-\d{2}-\d{2}', note.split('(')[0]) + [str(f1['date'])]
            if cfg['lock_date'] and min(fechas) <= cfg['lock_date']:
                cerrados += 1
                continue
        (medias if f1 and f1['state'] != 'posted' else resto).append((order, st, f1))
    out, vigentes = [], 0
    for order, st, f1 in resto[:MAX_PENDIENTES]:
        if st == 'F1_VIGENTE_SAT' and f1 and nc06.sat_state(odoo, f1) != 'Cancelado':
            vigentes += 1
            if not DRY_RUN:   # se marca como revisada para que la siguiente corrida tome otras
                ejecutar(cur, "UPDATE finance.mkp_billing_prod SET processed_at = UTC_TIMESTAMP() WHERE marketplace = %s AND mkp_order_id = %s",
                         (MKP_SUST, order))
            continue
        out.append((order, f1))
    log.info(f"Pendientes de corridas anteriores: {len(rows)} | a medias: {len(medias)} | periodo aún cerrado: {cerrados} | "
             f"original aún vigente en el SAT: {vigentes} | por revisar: {len(medias) + len(out)} | para otra corrida: {max(len(resto) - MAX_PENDIENTES, 0)}")
    return [(o, f) for o, _, f in medias], out


def revisar(odoo, cur, cfg, headers, order, f1, f2_uuid, row):
    """Una orden: pregunta a MeLi por la factura vigente y, si procede, sustituye. Devuelve (estado, nota)."""
    if not f1:
        return "F1_NO_PUBLICADA_EN_ODOO", "La F1 no está publicada en Odoo (ya sustituida, cancelada o nunca cargada)"
    fallas = []
    doc = nc06.fetch_sale_document(headers, order, fallas)
    time.sleep(0.25)
    sin_f1 = f1['state'] != 'posted'   # sustitución a medias: la venta está sin factura hasta que entre la F2
    if not doc and fallas:
        return "MELI_SIN_RESPUESTA", f"MeLi no respondió ({fallas[-1]}); se vuelve a consultar en la siguiente corrida"
    f2 = nc06.parse_invoice_cfdi(doc) if doc else None
    f1u = (f1['l10n_mx_edi_cfdi_uuid'] or '').upper()
    if sin_f1 and (not f2 or f2['uuid'] == f1u):
        return "ERROR", (f"{f1['name']} ya no está publicada en Odoo ({f1['state']}) y MeLi no entrega la factura que la sustituye: "
                         "la venta está sin factura. Se vuelve a consultar")
    if not f2 or f2['uuid'] == f1u:
        return "SIN_SUSTITUCION", "MeLi devuelve la misma factura (no hay F2)" if f2 else "MeLi no devolvió factura"
    row["UUID F2"] = f2['uuid']
    if f2_uuid and f2['uuid'] != f2_uuid:
        return "OTRA_F2", f"MeLi devuelve {f2['uuid']}, no la F2 de la lista"
    if f1u not in [u.upper() for u in f2['rels'].get('04', [])]:
        return "SIN_RELACION_04", f"La vigente {f2['serie']}-{f2['folio']} no sustituye a la F1: {f2['rels']}"
    nota_ok = f"Sustituida (relación 04): {f1['name']} {f1u} -> {f2['serie']}-{f2['folio']} {f2['uuid']}"
    if sin_f1:
        f2_odoo = odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('state', '!=', 'cancel'),
                                             ('l10n_mx_edi_cfdi_uuid', '=ilike', f2['uuid'])], ['id', 'state'], limit=1)
        if not f2_odoo:
            return "F1_NO_PUBLICADA_EN_ODOO", f"{f1['name']} está en '{f1['state']}' y la F2 {f2['serie']}-{f2['folio']} no está en Odoo"
        if f2_odoo[0]['state'] == 'posted':
            apuntar_f2(cur, order, f2, nota_ok)
            return "YA_SUSTITUIDA", f"La F2 {f2['serie']}-{f2['folio']} ya está publicada"
    if f1['l10n_mx_edi_cfdi_state']:
        return "F1_TIMBRADA_POR_ODOO", "La F1 la timbró Odoo: no se cancela desde aquí"
    if abs(f2['total'] - f1['amount_total']) > nc06.CENTS_TOLERANCE:   # hasta $0.15, como cobros y NC (Finanzas 10-dic)
        return "TOTAL_DISTINTO", f"F2 ${f2['total']:,.2f} vs F1 ${f1['amount_total']:,.2f}"
    if cfg['lock_date'] and min(f2['date'], str(f1['date'])) <= cfg['lock_date']:
        return "PERIODO_CERRADO", f"F2 {f2['date']} / F1 {f1['date']} (candado {cfg['lock_date']})"
    ok, status, sat = nc06.sat_permite_sustituir(odoo, f1)
    row["SAT F1"] = sat
    if not ok:
        return status, f"SAT de la F1: {sat}"
    if DRY_RUN:
        return "POR_SUSTITUIR", f"{f1['name']} -> {f2['serie']}-{f2['folio']} a {f2['rfc']}"
    so = odoo.read('sale.order', [('name', '=', f1['invoice_origin'])], ['id'], limit=1)
    try:
        _, notes = nc06.substitute_invoice(odoo, None, {'pg': f1, 'f2': f2, 'f2_xml': doc, 'so': so[0] if so else None}, cfg)
    except Exception as e:
        return "ERROR", str(e)[:300]
    apuntar_f2(cur, order, f2, nota_ok)
    return "SUSTITUIDA", "; ".join(notes)


def apuntar_f2(cur, order, f2, nota):
    """La tabla de control de facturas apunta a la F2."""
    if DRY_RUN:
        return
    try:
        ejecutar(cur, "UPDATE finance.mkp_billing_prod SET cfdi_uuid = %s, error_log = %s WHERE marketplace = %s AND mkp_order_id = %s",
                 (f2['uuid'], nota, nc06.MKP_MARKETPLACE, order))
    except MySQLdb.OperationalError as e:
        log.warning(f"{order}: la sustitución está en Odoo pero la tabla de control no se actualizó ({e})")


def main():
    db = MySQLdb.connect(host=nc06.DB_HOST, user=nc06.DB_USER, passwd=nc06.DB_PASSWORD, db=nc06.DB_NAME, charset='utf8mb4', autocommit=True)
    cur = db.cursor()
    odoo = nc06.Odoo()
    cfg = nc06.load_config(odoo)
    headers = nc06.ml_headers(db)
    if not headers:
        raise SystemExit("Sin token de MeLi")
    counts, out = {}, []
    estado = {"consultas": 0, "fallas": 0}

    def procesar(order, f1, f2_uuid=None, pendiente=False):
        """Un caso, su control y su renglón del CSV. Un caso que falla no detiene a los demás."""
        row = {"Orden": order, "F1": f1['name'] if f1 else "", "UUID F1": f1['l10n_mx_edi_cfdi_uuid'] if f1 else "", "UUID F2": f2_uuid or ""}
        estado["consultas"] += 1 if f1 else 0
        try:
            status, note = revisar(odoo, cur, cfg, headers, order, f1, f2_uuid, row)
        except (nc06.xmlrpc.client.ProtocolError, OSError):
            raise   # Odoo o la red caídos: se detiene sin guardar avance y la siguiente corrida sigue desde aquí
        except Exception as e:
            if "(401)" in str(e):   # token de MeLi vencido: ninguna consulta va a funcionar
                raise
            status, note = "ERROR", str(e)[:300]
        estado["fallas"] = estado["fallas"] + 1 if status == "MELI_SIN_RESPUESTA" else 0
        counts[status] = counts.get(status, 0) + 1
        row.update({"Estado": status, "Nota": note})
        # Control para la alerta diaria y los pendientes. Un pendiente que ya no tiene F2 se cierra como SIN_SUSTITUCION
        if not DRY_RUN and (pendiente or status not in ("SIN_SUSTITUCION", "OTRA_F2")):
            nc06.anotar_sustitucion(db, order, f1['invoice_origin'] if f1 else None, row["UUID F2"] or None, status, note)
        out.append(row)
        if status != "SIN_SUSTITUCION":
            log.info(f"{order} {row['F1']}: {status} {note}")
        if estado["fallas"] >= MAX_FALLAS and not pendiente:
            raise RuntimeError(f"MeLi no respondió {MAX_FALLAS} consultas seguidas: se detiene; la siguiente corrida sigue desde aquí")

    log.info(f"=== Sustituciones relación 04 | modo {MODO} | {'EN SECO' if DRY_RUN else 'REAL'} | {nc06.ODOO_URL} | "
             f"candado {cfg['lock_date'] or '-'} | tope {MAX_CASOS} consultas a MeLi ===")
    try:
        if MODO == "lista":
            correr_lista(odoo, procesar, estado, counts)
        elif FECHAS_F1:
            correr_fechas(odoo, cfg, procesar, estado, rango_fechas(FECHAS_F1))
        else:
            for grupo in pendientes(cur, odoo, cfg):
                estado["fallas"] = 0
                for order, f1 in grupo:
                    if estado["consultas"] >= MAX_CASOS or estado["fallas"] >= MAX_FALLAS:
                        break   # con MeLi fallando, los demás del grupo esperan; lo que sigue se revisa igual
                    procesar(order, f1, pendiente=True)
            estado["fallas"] = 0
            correr_edades(odoo, cur, cfg, procesar, estado)
    finally:   # aunque la corrida se detenga, lo hecho queda en el CSV y en el resumen
        path = os.path.join(_HERE, "finanzas", f"Sustituciones_rel04_{MODO}_{'seco_' if DRY_RUN else ''}{datetime.now():%Y-%m-%d_%H%M}.csv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["Orden", "F1", "UUID F1", "UUID F2", "SAT F1", "Estado", "Nota"])
            w.writeheader()
            w.writerows(out)
        log.info(f"=== Resumen: {counts} | consultas a MeLi: {estado['consultas']} | CSV: {path} ===")
        db.close()


def correr_lista(odoo, procesar, estado, counts):
    rows = [r for r in csv.DictReader(open(CASOS_FILE, encoding="utf-8-sig"))
            if r.get("Grupo", "").startswith("1.") and r.get("Orden MeLi de la F1") and DESDE <= r["Fecha CFDI"][:10] <= HASTA]
    f1s = {r["UUID F1 sustituida"].upper(): r for r in rows}
    found = []
    uu = list(f1s)
    for i in range(0, len(uu), 200):
        found += odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
                                            ('l10n_mx_edi_cfdi_uuid', 'in', uu[i:i + 200])], INV_FIELDS)
    by_uuid = {(f['l10n_mx_edi_cfdi_uuid'] or '').upper(): f for f in found}
    for u, r in list(f1s.items())[:MAX_CASOS]:
        f1, f2_uuid = by_uuid.get(u), r["UUID"].upper()
        if f1 and ((F1_DESDE and str(f1['date']) < F1_DESDE) or (F1_HASTA and str(f1['date']) > F1_HASTA)):
            continue
        if not f1 and f2_uuid and odoo.read('account.move', [('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
                                                            ('l10n_mx_edi_cfdi_uuid', '=ilike', f2_uuid)], ['id'], limit=1):
            counts["YA_SUSTITUIDA"] = counts.get("YA_SUSTITUIDA", 0) + 1   # corrida anterior: no es excepción
            continue
        procesar(r["Orden MeLi de la F1"], f1, f2_uuid)


def correr_fechas(odoo, cfg, procesar, estado, fechas):
    """Repaso manual: solo esas fechas de F1, sin tocar el avance guardado."""
    for fecha in fechas:
        casos = [(o, f) for o, f in facturas_pg(odoo, cfg, fecha) if o]
        if estado["consultas"] + len(casos) > MAX_CASOS:
            log.warning(f"Tope de {MAX_CASOS} consultas: falta repasar FECHAS_F1={fecha}..{fechas[-1]} "
                        f"({fecha} tiene {len(casos)} facturas). Repetir con ese rango o subir MAX_CASOS.")
            return
        log.info(f"F1 del {fecha}: {len(casos)} facturas a Público en General")
        for order, f1 in casos:
            procesar(order, f1)


def correr_edades(odoo, cur, cfg, procesar, estado):
    """Por cada edad, sigue desde la última fecha revisada hasta la que toca hoy."""
    hoy = (datetime.now(timezone.utc) - timedelta(hours=6)).date()
    for edad in EDADES:
        hasta, ultimo_id = leer_avance(cur, edad)
        meta = hoy - timedelta(days=edad)
        if (meta - hasta).days > 1:
            log.info(f"Edad {edad}: atraso de {(meta - hasta).days - 1} día(s); se revisa del {hasta + timedelta(days=1)} al {meta}")
        while hasta < meta:
            fecha = hasta + timedelta(days=1)
            try:
                for order, f1 in facturas_pg(odoo, cfg, str(fecha), ultimo_id):
                    if estado["consultas"] >= MAX_CASOS:
                        log.warning(f"Tope de {MAX_CASOS} consultas a MeLi: la edad {edad} se queda en el {fecha} y sigue en la siguiente corrida")
                        guardar_avance(cur, edad, hasta, ultimo_id)
                        return
                    if order:
                        procesar(order, f1)
                    ultimo_id = f1['id']
            except Exception:
                guardar_avance(cur, edad, hasta, ultimo_id)
                raise
            hasta, ultimo_id = fecha, 0
            guardar_avance(cur, edad, hasta)


if __name__ == "__main__":
    main()
