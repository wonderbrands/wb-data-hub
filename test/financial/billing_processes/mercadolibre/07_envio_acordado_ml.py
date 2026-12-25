# ── 07 · Facturación del envío acordado con el comprador (MeLi) — hoja de ruta de Finanzas, fila 14 ──
# Cuando el comprador y nosotros acordamos el envío fuera de la logística de MeLi, el comprador lo paga con un
# pago APARTE de Mercado Pago ("Costo de envío") y MeLi NO lo factura (su CFDI solo trae el producto). Hoy
# Contabilidad lo factura a mano. Este script lo factura solo, a los GRACE_DAYS días del pago:
#   Universo  : pagos "Costo de envío" de MP aprobados y no devueltos del todo (somos_reyes.ml_order_payments),
#               ligados a la orden; neto = cobrado - devuelto. NO se parte de la línea C-ENVIO de la SO (la pone
#               CS a mano y puede faltar o sobrar).
#   Excluye   : SO de la corrección manual de Contabilidad (EXCLUIR_SO_FILE), órdenes ya resueltas en la tabla
#               de control (marketplace MERCADO_LIBRE_ENVIO), SO cancelada o inexistente (se reportan).
#   Sin doble CFDI: no factura si la SO ya tiene una factura publicada con C-ENVIO (manual, portal o 02), si el
#               CFDI de MeLi de la orden ya trae el envío, o si existe ref AUTOINV:<SO>:ENVIO. Si la C-ENVIO
#               está DENTRO de la factura de MeLi sin que su CFDI la cubra -> ENVIO_EN_FACTURA_MELI (revisar).
#   Receptor  : el de la factura de MeLi del producto (si el comprador dio datos fiscales, su RFC y uso de CFDI);
#               si no hay, Público en General.
#   Factura   : diario de facturas de Somos Reyes (la timbramos nosotros), línea C-ENVIO (401.01.002) por el
#               neto / 1.16 con el IVA al cobro (impuesto 14), CxC de la tienda, ref AUTOINV:<SO>:ENVIO, fecha
#               del día (el SAT no timbra con más de 72 h). Si la SO tiene su línea C-ENVIO sin facturar, se liga.
# Blindajes: revalidación FAIL-CLOSED por ref justo antes del create; solo se reintentan lecturas; una corrida a
# la vez (Kestra concurrency 1). DRY_RUN=true por defecto. Timbrado apagado en staging.
# Factura nuestra a medias (ref AUTOINV:<SO>:ENVIO viva sin terminar): la siguiente corrida la retoma, nunca crea otra.
#   ERROR "SIN_PUBLICAR: ..."     borrador que Odoo no publicó -> se publica y se timbra.
#   ERROR "TIMBRADO_FALLIDO: ..." publicada sin UUID -> se vuelve a timbrar solo si sigue sin CFDI y dentro de las
#                                 72 h del SAT; después queda en la alerta diaria para que Finanzas decida.
# El mismo script hace el BARRIDO HISTÓRICO de 2026: DESDE=2026-01-01 y GRACE_DAYS=0, una sola vez.
import os
import sys
import csv
import time
import base64
import logging
import xmlrpc.client
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import MySQLdb

try:
    from dotenv import load_dotenv
    load_dotenv(r"C:\Users\Sergio Gil Guerrero\Documents\WonderBrands\Repos\wb-data-hub\.env", override=False)
except ImportError:
    pass

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, '..', '..', '..', '..', 'processes', 'wonderbrands', 'financial',
                               'billing_processes', 'mercadolibre')):
    if os.path.exists(os.path.join(_p, 'ml_stores.py')):
        sys.path.insert(0, os.path.abspath(_p))
        break
from ml_stores import get_store_config

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

# ══ CONFIGURACIÓN (en Kestra todo llega por variables de entorno) ════════════
ENTORNO      = os.getenv("ENTORNO", "staging").strip().lower()          # staging | prod
DRY_RUN      = os.getenv("DRY_RUN", "true").strip().lower() == "true"
DO_STAMPING  = os.getenv("DO_STAMPING", "true" if ENTORNO == "prod" else "false").strip().lower() == "true"
GRACE_DAYS   = int(os.getenv("GRACE_DAYS", "6"))                         # días desde el pago de envío
DESDE        = os.getenv("DESDE", "2026-12-01")                          # pagos aprobados desde esta fecha
MAX_PER_RUN  = int(os.getenv("MAX_PER_RUN", "200"))
EXCLUIR_SO_FILE = os.getenv("EXCLUIR_SO_FILE", "")                       # CSV con columna SO (corrección manual)
ONLY_ORDER_IDS = [o.strip() for o in os.getenv("ONLY_ORDER_IDS", "").split(",") if o.strip()]
# Barrido histórico (Finanzas, 9-dic): órdenes cuya SO quedó en Odoo 15. CSV con columnas "Orden MeLi" y "SO". La factura
# sale en Odoo 18 sin ligarse a la SO, con la SO de Odoo 15 en el origen y la marca ODOO15_MARK para encontrarlas.
ODOO15_SO_FILE = os.getenv("ODOO15_SO_FILE", "")
ODOO15_MARK = "ENVIO ACORDADO - SO ODOO 15"
# ═════════════════════════════════════════════════════════════════════════════
STORE = get_store_config()
MARKETPLACE_CTRL = STORE['marketplace'].replace('MERCADO_LIBRE', 'MERCADO_LIBRE_ENVIO', 1)
TBL = f"finance.mkp_billing_{ENTORNO}"
ENVIO_PRODUCT_CODE = "C-ENVIO"
DIAS_TIMBRADO = 3                                                        # el SAT no timbra con más de 72 h
TAX_ID = int(os.getenv("TAX_ID_MARKETPLACES", "14"))
PARTNER_PG = int(os.getenv("PARTNER_ID_PUBLICO_GENERAL", "13436"))
EDI_PAYMENT_METHOD_ID = int(os.getenv("EDI_PAYMENT_METHOD_ID", "3"))
REF_PREFIX, REF_SUFFIX = "AUTOINV:", ":ENVIO"
MELI_JOURNALS = (STORE.get('invoice_journal_code') or 'MELI',)
CLAVES_ENVIO = ("78102203", "78101800", "78101801", "78101802", "78102200")
NS = {'cfdi': 'http://www.sat.gob.mx/cfd/4'}

if ENTORNO == "prod":
    URL = (os.getenv("ODOO_URL") or os.getenv("odoo_urlV18") or "").strip()   # Kestra manda ODOO_URL / ODOO_DB
    DB = (os.getenv("ODOO_DB") or os.getenv("odoo_dbV18") or "").strip()
    if ".dev.odoo.com" in URL:
        raise SystemExit("CANDADO: ENTORNO=prod con una URL de pruebas")
    if not DRY_RUN and os.getenv("CONFIRMAR_PROD") != "FACTURAR_ENVIO":
        raise SystemExit("Escritura en producción: falta CONFIRMAR_PROD=FACTURAR_ENVIO")
else:
    URL, DB = os.getenv("ODOO_TEST_URL", "").strip(), os.getenv("ODOO_TEST_DB", "").strip()
    if ".dev.odoo.com" not in URL:
        raise SystemExit(f"CANDADO: ENTORNO=staging pero la URL no es de pruebas ({URL})")
USER = os.getenv("ODOO_USER") or os.getenv("odoo_user_dataV18")
PWD = os.getenv("ODOO_PASSWORD") or os.getenv("odoo_password_dataV18")


class UnaSolaPeticion(xmlrpc.client.SafeTransport):
    ultimo_uso = 0

    def request(self, host, handler, request_body, verbose=False):
        """xmlrpc repite la petición una vez si el servidor corta la conexión, aunque sea una escritura: un create
        podría quedar dos veces en Odoo. Aquí se envía una sola vez, y tras 20 s sin uso se abre conexión nueva."""
        if time.monotonic() - self.ultimo_uso > 20:
            self.close()
        try:
            return self.single_request(host, handler, request_body, verbose)
        finally:
            self.ultimo_uso = time.monotonic()


UID = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common").authenticate(DB, USER, PWD, {})
if not UID:
    raise SystemExit(f"Odoo rechazó la autenticación ({URL})")
_M = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object", transport=UnaSolaPeticion(), allow_none=True)


class OdooWriteUncertain(Exception):
    pass


def odoo(model, method, *args, **kw):
    """Solo se reintentan lecturas. Una escritura que falla por red no dice si Odoo hizo commit."""
    read = method in ("search_read", "read", "search", "search_count", "fields_get")
    for attempt in range(1, 4):
        try:
            return _M.execute_kw(DB, UID, PWD, model, method, list(args), kw)
        except xmlrpc.client.Fault as e:
            if "cannot marshal None" in str(e):
                return None
            raise
        except (xmlrpc.client.ProtocolError, OSError) as e:
            if not read:
                raise OdooWriteUncertain(str(e))
            if attempt == 3:
                raise
            time.sleep(3 * attempt)


def sr(model, domain, fields, **kw):
    return odoo(model, "search_read", domain, fields=fields, **kw)


def xml_info(xml_b64):
    """Del CFDI de MeLi del producto: ¿trae envío?, RFC y uso de CFDI del receptor."""
    try:
        root = ET.fromstring(base64.b64decode(xml_b64).decode("utf-8"))
    except Exception:
        return None
    ship = any(c.get("ClaveProdServ") in CLAVES_ENVIO or "transporte" in (c.get("Descripcion") or "").lower()
               for c in root.findall("cfdi:Conceptos/cfdi:Concepto", NS))
    rec = root.find("cfdi:Receptor", NS)
    return {"ship": ship, "rfc": rec.get("Rfc") if rec is not None else None,
            "uso": rec.get("UsoCFDI") if rec is not None else None}


def timbrar(inv_id):
    """Timbra una factura publicada. Devuelve (uuid, error): decide el UUID que queda en la factura, no la llamada."""
    error = None
    ctx = {"active_model": "account.move", "active_ids": [inv_id]}
    try:
        wiz = odoo("account.move.send.wizard", "create", {"is_download_only": False}, context=ctx)
        odoo("account.move.send.wizard", "action_send_and_print", [wiz], context=ctx)
    except Exception as e:
        if "cannot marshal None" not in str(e):
            error = str(e)
    uuid = sr("account.move", [("id", "=", inv_id)], ["l10n_mx_edi_cfdi_uuid"])[0]["l10n_mx_edi_cfdi_uuid"] or None
    return uuid, None if uuid else (error or "el timbrado terminó sin UUID")


def reabrir_cobro(cur, pay_ids, inv_name):
    """Cobro del envío: si el 04 ya lo había tomado y lo dejó como "factura ya pagada" (no había factura de envío),
    vuelve a PENDING para que el 04 lo aplique a esta factura (elige la de saldo igual al cobro)."""
    ids = [p.strip() for p in str(pay_ids).split(",") if p.strip()]
    cur.execute(f"""UPDATE finance.mkp_payments_prod SET status = 'PENDING', error_log = %s
                    WHERE marketplace = %s AND status = 'INVOICE_SETTLED' AND payment_id IN ({','.join(['%s'] * len(ids))})""",
                (f"Envío acordado: se aplica a {inv_name}", STORE['marketplace'], *ids))


def control(cur, order_id, so, status, note, total, inv_name=None, uuid=None):
    if DRY_RUN:
        return
    cur.execute(f"""INSERT INTO {TBL} (marketplace, mkp_order_id, odoo_so_name, cfdi_uuid, total_amount, status, error_log, processed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                    ON DUPLICATE KEY UPDATE odoo_so_name = VALUES(odoo_so_name), cfdi_uuid = VALUES(cfdi_uuid),
                        total_amount = VALUES(total_amount), status = VALUES(status), error_log = VALUES(error_log), processed_at = NOW()""",
                (MARKETPLACE_CTRL, order_id, so, uuid, total, status, (note or "")[:2000]))


def main():
    hoy_mx = (datetime.now(timezone.utc) - timedelta(hours=6)).date()
    corte = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=GRACE_DAYS)
    db = MySQLdb.connect(host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"), passwd=os.getenv("DB_PASSWORD"),
                         db=os.getenv("DB_NAME"), charset="utf8mb4", autocommit=True)
    cur = db.cursor()
    excl = set()
    if EXCLUIR_SO_FILE:
        excl = {(r.get("SO") or "").strip() for r in csv.DictReader(open(EXCLUIR_SO_FILE, encoding="utf-8-sig"))} - {""}
    cur.execute(f"SELECT mkp_order_id FROM {TBL} WHERE marketplace = %s AND status IN "
                "('ENVIO_FACTURADO', 'YA_FACTURADO', 'YA_EN_CFDI_MELI')", (MARKETPLACE_CTRL,))
    done = {r[0] for r in cur.fetchall()}
    q = """SELECT order_id, GROUP_CONCAT(payment_id), SUM(txn_amt), SUM(IFNULL(refunded_amt, 0)), MAX(date_approved)
           FROM somos_reyes.ml_order_payments
           WHERE seller_id = %s AND pay_status = 'approved' AND pay_reason_sku = 'Costo de envío'
             AND date_approved >= %s AND date_approved <= %s"""
    params = [STORE['seller_id'], DESDE, corte]
    if ONLY_ORDER_IDS:
        q += f" AND order_id IN ({','.join(['%s'] * len(ONLY_ORDER_IDS))})"
        params += ONLY_ORDER_IDS
    cur.execute(q + " GROUP BY order_id ORDER BY MAX(date_approved)", params)
    universe = [r for r in cur.fetchall() if str(r[0]) not in done and float(r[2]) - float(r[3]) > 0.005]
    so15 = {}
    if ODOO15_SO_FILE:
        so15 = {(r.get("Orden MeLi") or "").strip(): (r.get("SO") or "").strip()
                for r in csv.DictReader(open(ODOO15_SO_FILE, encoding="utf-8-sig"))}
    team = odoo("crm.team", "search", [("name", "=", STORE.get('team_name') or "Team_MercadoLibre")], limit=1)

    env_prod = odoo("product.product", "search", [("default_code", "=", ENVIO_PRODUCT_CODE)], limit=1)
    acc_cxc = odoo("account.account", "search", [("code", "=", STORE['account_code_cxc'])], limit=1)
    if not env_prod or not acc_cxc:
        raise SystemExit(f"Falta el producto {ENVIO_PRODUCT_CODE} o la cuenta {STORE['account_code_cxc']} en Odoo")
    log.info(f"=== 07 envío acordado | {ENTORNO.upper()} | {'EN SECO' if DRY_RUN else 'REAL'} | timbrado "
             f"{'sí' if DO_STAMPING else 'no'} | {STORE['marketplace']} | pagos {DESDE}..{corte:%Y-%m-%d %H:%M} UTC | "
             f"candidatas {len(universe)} (tope {MAX_PER_RUN}) ===")
    counts, rows = {}, []
    for order_id, pay_ids, paid, refunded, last_pay in universe[:MAX_PER_RUN]:
        order_id, net = str(order_id), round(float(paid) - float(refunded), 2)
        so = sr("sale.order", [("channel_order_reference", "=", order_id)], ["id", "name", "state", "team_id", "order_line"])
        status, note, inv_name, uuid = None, "", None, None
        if not so and so15.get(order_id):   # SO de Odoo 15: se factura sin ligar, con la SO como origen y la marca
            so = [{"id": None, "name": so15[order_id], "state": "sale", "team_id": [team[0], ""] if team else False,
                   "order_line": [], "odoo15": True}]
        if not so:
            status, note = "SIN_SO", "La orden no tiene SO en Odoo 18 (Yuju o Odoo 15)"
        elif so[0]["name"] in excl:
            status, note = "EXCLUIDA_MANUAL", "SO en la corrección manual de Contabilidad"
        elif so[0]["state"] == "cancel":
            status, note = "SO_CANCELADA", "SO cancelada con pago de envío vigente: revisar"
        if status:
            counts[status] = counts.get(status, 0) + 1
            rows.append({"Orden": order_id, "SO": so[0]["name"] if so else "", "Neto envío": net, "Estado": status, "Nota": note})
            if status != "EXCLUIDA_MANUAL":
                control(cur, order_id, so[0]["name"] if so else None, status, note, net)
            continue
        so = so[0]
        ref = f"{REF_PREFIX}{so['name']}{REF_SUFFIX}"
        # Facturas de la SO: las ligadas (invoice_ids, incluye globales) + las que la nombran en invoice_origin / ref
        so_inv_ids = sr("sale.order", [("id", "=", so["id"])], ["invoice_ids"])[0]["invoice_ids"] if so["id"] else []
        invs = sr("account.move", ["&", ("move_type", "=", "out_invoice"), ("state", "=", "posted"), "|", "|",
                                   ("id", "in", so_inv_ids), ("invoice_origin", "=", so["name"]), ("ref", "=", ref)],
                  ["id", "name", "partner_id", "l10n_mx_edi_usage", "ref", "invoice_origin", "l10n_mx_edi_cfdi_uuid"])
        cur.execute("SELECT xml_data, cfdi_uuid FROM finance.mkp_billing_prod WHERE marketplace = %s AND mkp_order_id = %s",
                    (STORE['marketplace'], order_id))
        xr = cur.fetchone()
        meli = xml_info(xr[0]) if xr and xr[0] else None
        meli_uuid = (xr[1] or "").upper() if xr else ""
        with_ship = sr("account.move.line", [("move_id", "in", [i["id"] for i in invs]), ("product_id", "=", env_prod[0])],
                       ["move_id"]) if invs else []
        inv_ship = [i for i in invs if i["id"] in {w["move_id"][0] for w in with_ship}]
        so_ship_lines = sr("sale.order.line", [("id", "in", so["order_line"]), ("product_id", "=", env_prod[0])],
                           ["qty_invoiced", "product_uom_qty"])
        globales = [i for i in invs if "," in (i.get("invoice_origin") or "")]
        # Factura de envío nuestra ya creada (publicada o borrador): terminada, a medias o repetida
        propias = sr("account.move", [("ref", "=", ref), ("move_type", "=", "out_invoice"), ("state", "!=", "cancel")],
                     ["id", "name", "state", "invoice_date", "amount_total", "l10n_mx_edi_cfdi_uuid", "l10n_mx_edi_cfdi_state"])
        propia = propias[0] if propias else None
        borrador = bool(propia) and propia["state"] == "draft"
        terminada = bool(propia) and not borrador and bool(
            propia["l10n_mx_edi_cfdi_uuid"] or propia["l10n_mx_edi_cfdi_state"] or not DO_STAMPING)
        if len(propias) > 1:
            status, note = "ERROR", f"Hay {len(propias)} facturas vivas con {ref} (ids {', '.join(str(i['id']) for i in propias)}): dejar una"
        elif terminada:
            status, note, uuid = "YA_FACTURADO", f"Ya existe {ref} ({propia['name']})", propia["l10n_mx_edi_cfdi_uuid"] or None
            if not DRY_RUN:
                reabrir_cobro(cur, pay_ids, propia["name"])
        elif propia and abs(float(propia["amount_total"]) - net) > 0.05:
            status, note = "ERROR", (f"{ref} (id {propia['id']}, {propia['state']}) es por ${float(propia['amount_total']):,.2f} y el "
                                     f"pago neto es ${net:,.2f}: revisar antes de {'publicar' if borrador else 'timbrar'}")
        elif propia and not borrador:
            if (hoy_mx - datetime.strptime(str(propia["invoice_date"]), "%Y-%m-%d").date()).days > DIAS_TIMBRADO:
                status, note = "ERROR", (f"TIMBRADO_FALLIDO: {propia['name']} del {propia['invoice_date']} sigue sin CFDI y ya pasaron "
                                         f"las 72 h del SAT: Finanzas decide")
        elif meli and meli["ship"]:
            status, note = "YA_EN_CFDI_MELI", "El CFDI de MeLi de la orden ya trae el envío"
        elif inv_ship and all((i.get("l10n_mx_edi_cfdi_uuid") or "").upper() == meli_uuid and meli_uuid for i in inv_ship):
            status, note = "ENVIO_EN_FACTURA_MELI", f"La C-ENVIO está en {inv_ship[0]['name']} (CFDI de MeLi) sin que el CFDI la cubra"
        elif inv_ship:
            status, note = "YA_FACTURADO", f"Envío ya facturado en {', '.join(i['name'] for i in inv_ship)}"
        elif not propia and any(ln["qty_invoiced"] >= ln["product_uom_qty"] > 0 for ln in so_ship_lines):
            # Odoo cuenta como facturada la línea aunque su factura siga en borrador: eso no es un envío facturado
            sin_publicar = sr("account.move.line", [("sale_line_ids", "in", [ln["id"] for ln in so_ship_lines]),
                                                    ("parent_state", "=", "draft")], ["move_id"])
            if sin_publicar:
                status, note = "ERROR", (f"SIN_PUBLICAR: la C-ENVIO de la SO está en una factura en borrador "
                                         f"(id {sin_publicar[0]['move_id'][0]}): publicarla o cancelarla")
            else:
                status, note = "YA_FACTURADO", "La línea de envío de la SO ya está facturada"
        elif globales:
            status, note = "EN_FACTURA_GLOBAL", f"La SO está en la factura global {globales[0]['name']}: revisar si cubre el envío"
        if status:
            counts[status] = counts.get(status, 0) + 1
            rows.append({"Orden": order_id, "SO": so["name"], "Neto envío": net, "Estado": status, "Nota": note})
            control(cur, order_id, so["name"], status, note, net, uuid=uuid)
            continue
        # Receptor: el de la factura de MeLi del producto; si no hay RFC, Público en General
        base_inv = next((i for i in invs if meli_uuid and (i.get("l10n_mx_edi_cfdi_uuid") or "").upper() == meli_uuid), None)
        rfc_ok = bool(meli and meli["rfc"] and meli["rfc"] != "XAXX010101000")
        partner = base_inv["partner_id"][0] if (rfc_ok and base_inv and base_inv["partner_id"]) else PARTNER_PG
        uso = (meli["uso"] if rfc_ok else None) or "S01"
        so_line = [ln for ln in sr("sale.order.line", [("id", "in", so["order_line"]), ("product_id", "=", env_prod[0])],
                                   ["id", "qty_invoiced", "product_uom_qty"]) if ln["qty_invoiced"] < ln["product_uom_qty"]]
        line = {"product_id": env_prod[0], "quantity": 1, "price_unit": round(net / 1.16, 6), "tax_ids": [(6, 0, [TAX_ID])]}
        if so_line:
            line["sale_line_ids"] = [(4, so_line[0]["id"])]
        msg = (f"{'factura' if not DRY_RUN else '[SECO] retomaría la factura del' if propia else '[SECO] facturaría'} envío ${net:,.2f} a "
               f"{'RFC ' + meli['rfc'] if rfc_ok else 'Público en General'}{' (ligada a la línea de la SO)' if so_line else ''}")
        if DRY_RUN:
            counts["POR_FACTURAR"] = counts.get("POR_FACTURAR", 0) + 1
            rows.append({"Orden": order_id, "SO": so["name"], "Neto envío": net, "Estado": "POR_FACTURAR", "Nota": msg})
            log.info(f"{order_id} {so['name']}: {msg}")
            continue
        sin_publicar = False
        try:
            if propia:   # se retoma la que quedó a medias
                inv_id = propia["id"]
            else:
                if sr("account.move", [("ref", "=", ref), ("state", "!=", "cancel")], ["id"]):   # FAIL-CLOSED: si falla, no se crea
                    raise RuntimeError(f"Ya existe {ref} (revalidación)")
                inv_id = odoo("account.move", "create", {
                    "move_type": "out_invoice", "ref": ref, "partner_id": partner, "invoice_origin": so["name"],
                    "team_id": so["team_id"][0] if so["team_id"] else False, "invoice_date": str(hoy_mx), "date": str(hoy_mx),
                    "l10n_mx_edi_usage": uso, "l10n_mx_edi_payment_method_id": EDI_PAYMENT_METHOD_ID,
                    "l10n_mx_edi_payment_policy": "PUE", "invoice_payment_term_id": False,
                    "narration": ODOO15_MARK if so.get("odoo15") else False,
                    "invoice_line_ids": [(0, 0, line)]})
            if not propia or borrador:
                sin_publicar = True
                if borrador:   # se publica hoy: fecha de hoy, como una nueva
                    odoo("account.move", "write", [inv_id], {"invoice_date": str(hoy_mx), "date": str(hoy_mx)})
                cxc = sr("account.move.line", [("move_id", "=", inv_id), ("account_type", "=", "asset_receivable")], ["id"])
                odoo("account.move", "write", [inv_id], {"line_ids": [(1, c["id"], {"account_id": acc_cxc[0]}) for c in cxc]})
                odoo("account.move", "action_post", [inv_id])
                sin_publicar = False
            uuid, error_timbre = timbrar(inv_id) if DO_STAMPING else (None, None)
            inv = sr("account.move", [("id", "=", inv_id)], ["name", "amount_total"])[0]
            inv_name = inv["name"]
            if error_timbre:
                status, note = "ERROR", f"TIMBRADO_FALLIDO: {inv_name} publicada sin CFDI, se reintenta en la siguiente corrida: {error_timbre[:300]}"
            else:
                odoo("account.move", "message_post", [inv_id], body=(
                    f"FACTURA DE ENVÍO ACORDADO (MeLi). Orden {order_id}, SO {so['name']}. Pago(s) MP 'Costo de envío': {pay_ids} "
                    f"(cobrado ${float(paid):,.2f}, devuelto ${float(refunded):,.2f}). MeLi no factura este envío."))
                status, note = "ENVIO_FACTURADO", f"{inv_name} ${inv['amount_total']:,.2f}; pagos MP {pay_ids}"
                reabrir_cobro(cur, pay_ids, inv_name)
        except OdooWriteUncertain as e:
            status, note = "ERROR_INCIERTO", f"Escritura incierta ({e}); se reconcilia leyendo ref {ref} en la siguiente corrida"
        except Exception as e:
            status, note = "ERROR", ("SIN_PUBLICAR: borrador, se retoma en la siguiente corrida: " if sin_publicar else "") + str(e)[:500]
        counts[status] = counts.get(status, 0) + 1
        rows.append({"Orden": order_id, "SO": so["name"], "Neto envío": net, "Estado": status, "Nota": note, "Factura": inv_name, "UUID": uuid})
        control(cur, order_id, so["name"], status, note, net, inv_name, uuid)
        log.info(f"{order_id} {so['name']}: {status} {note}")
    path = os.path.join(_HERE, "finanzas", f"Envio_acordado_{ENTORNO}_{'seco_' if DRY_RUN else ''}{datetime.now():%Y-%m-%d_%H%M}.csv")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["Orden", "SO", "Neto envío", "Estado", "Factura", "UUID", "Nota"])
        w.writeheader()
        w.writerows(rows)
    log.info(f"=== Resumen: {counts} | CSV: {path} ===")
    db.close()


if __name__ == "__main__":
    main()
