"""
05_wm_control.py
----------------
Reporte de control del flujo de Walmart. SOLO LECTURA.

  1. Conteo por estado de la tabla de control (marketplace='WALMART').
  2. Lo que necesita a una persona: DOBLE_CFDI, TOTAL_DIFF, XML_INVALIDO,
     ERROR agotados, y las esperas (sin SO, SO duplicada, mixtas, REVISAR...).
  3. Facturas de WB con timbrado fallido.
  4. Frescura de FTM, del ETL de la API de Fenix (00b) y del crawler.
  4b. Fuente propia de Fenix (marketplace='WALMART_FENIX'): peticiones por
     estado y CFDI de Walmart SIN_LIGAR (Finanzas los liga a mano o espera al
     crawler); van al CSV con UUID, total, receptor y fecha.
  4c. Salud de las tablas de Walmart que llena Data (Finanzas, 29-nov, C4):
     pedidos de wm_new_orders con mas de 72 h que faltan en wm_order_line o en
     la master; pedidos que llegaron con mas de 72 h de rezago; estado de la
     master distinto al de wm_order_line (Cancelled); lineas donde la master
     cuenta CFDI sin UUID; hasta cuando llega el crawler de Fenix.
  4d. Cuadre de cada linea contra TODOS sus CFDI de Walmart ligados (C6), con
     el descuento de Walmart aparte.
  5. Cruce opcional contra el CSV de Finanzas (WM_CSV_FINANZAS), en los dos
     sentidos, mientras corren en paralelo. Se aceptan las columnas de los
     archivos actuales: 'Marketplace Reference' (autofacturacion.csv) o
     'so_name' (facturacion_global.csv).

Escribe un CSV con el detalle en WM_REPORTE_DIR (por defecto, esta carpeta;
Kestra lo publica en Outputs de la ejecucion) y manda el resumen a Slack.
"""

import os
import sys
import csv
import json
from collections import Counter
from datetime import timedelta

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _wm_common import (configurar_log, log, banner, notify_slack, get_db_connection,
                        frescura_fenix, frescura_ftm, TBL_BILLING, MARKETPLACE, HOY_CORRIDA, KESTRA_EXECUTION_ID,
                        ST_DOBLE_CFDI, ST_TOTAL_DIFF, ST_XML_INVALIDO, ST_ERROR, ST_NO_SO,
                        ST_SO_DUPLICADA, ST_SO_OTRO_EQUIPO, ST_SO_CANCELADA, ST_ORDEN_MIXTA,
                        ST_WM_REVISAR, ST_WM_EXCEDENTE, ST_RECLASIFICAR, ST_PENDING_WM_XML,
                        ST_WB_INVOICED, ST_MANUAL_SERIE, ST_BORRADOR_AJENO, ST_WM_NO_VIGENTE,
                        ST_PENDING_WM_UUID, MKP_FENIX, CFDI_SIN_LIGAR, frescura_etl_fenix,
                        ST_LINEA_REVISAR, ST_ADOPTADA_REVISAR, ST_WM_CANCELADO,
                        ST_WM_CANCELADO_PARCIAL, ST_SO_INCOMPLETA, ST_DESCUENTO_RETENIDO,
                        CFDI_LIGADO, HOY_CORRIDA, a_float, a_datetime, leer_cfdi_b64, descuento_con_iva,
                        lotes, ST_WM_BACKLOG, ST_SIN_FACTURA_ANTES, ST_NOMINATIVA_UNICA, MAX_REINTENTOS)
import _sat_descarga as sat

WM_CSV_FINANZAS = os.getenv('WM_CSV_FINANZAS', '').strip()
WM_REPORTE_DIR = os.getenv('WM_REPORTE_DIR', _dir)
SALUD_DIAS = int(os.getenv('WM_SALUD_DIAS', '35'))        # ventana de los controles de tablas
SALUD_REZAGO_HORAS = int(os.getenv('WM_SALUD_REZAGO_HORAS', '72'))
SAT_REVISAR_DIAS = int(os.getenv('WM_SAT_REVISAR_DIAS', '7'))   # 0 = no revisa cancelaciones
# Revision mensual del ejercicio completo (Finanzas, 7-dic, punto 11: hay
# cancelaciones que llegan 2 a 5 semanas despues). Ese dia del mes la ventana
# es desde el 1-ene del ejercicio (en enero, del anterior). 0 = apagada.
SAT_DIA_REVISION_ANUAL = int(os.getenv('WM_SAT_DIA_REVISION_ANUAL', '3'))


def dias_revision_sat(hoy=None):
    """Ventana (dias) de la revision de cancelados: la semanal o, el dia de la
    revision mensual, el ejercicio."""
    hoy = hoy or HOY_CORRIDA
    if SAT_REVISAR_DIAS > 0 and SAT_DIA_REVISION_ANUAL and hoy.day == SAT_DIA_REVISION_ANUAL:
        anio = hoy.year - 1 if hoy.month == 1 else hoy.year
        return max(SAT_REVISAR_DIAS, (hoy.date() - hoy.date().replace(year=anio, month=1, day=1)).days + 1)
    return SAT_REVISAR_DIAS


def cancelados_despues(cur):
    """CFDI de Walmart ya replicados (WM_LINKED en los ultimos dias_revision_sat()
    dias) que el SAT reporta cancelados: la factura sigue publicada en Odoo y hay
    que cancelarla y luego importar el reemplazo o mandar la SO al backlog.
    Servicio publico de consulta, un CFDI por llamada. cur es un cursor de tuplas."""
    dias = dias_revision_sat()
    if dias <= 0:
        return []
    log.info(f"Revision de CFDI cancelados en el SAT: ultimos {dias} dias")
    cur.execute(f"""SELECT mkp_order_id, odoo_so_name, xml_data,
                           JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.facturas_odoo[0].name'))
                    FROM {TBL_BILLING} WHERE marketplace = %s AND status = 'WM_LINKED'
                      AND processed_at >= NOW() - INTERVAL %s DAY AND xml_data IS NOT NULL""",
                (MARKETPLACE, dias))
    filas, fallos_seguidos = [], 0
    for clave, so, xml, factura in cur.fetchall():
        try:
            c = leer_cfdi_b64(xml)
            est = sat.consultar_estado(c['emisor_rfc'], c['receptor_rfc'], c['total'], c['uuid'])
            fallos_seguidos = 0
        except Exception as e:
            log.warning(f"{clave}: sin estado del SAT ({str(e)[:120]})")
            fallos_seguidos += 1
            if fallos_seguidos >= 5:   # el servicio del SAT no responde: se deja para manana
                log.warning('5 consultas seguidas sin respuesta del SAT: se corta la revision de cancelados')
                break
            continue
        if est['estado'] == 'Cancelado':
            filas.append(('CFDI_CANCELADO_CON_FACTURA', clave.split(':', 1)[0], so, c['uuid'], c['total'],
                          'WM_LINKED', '', f"factura {factura} publicada; el SAT la da cancelada "
                                           f"({est['estatus_cancelacion']}): cancelar en Odoo"))
    return filas

ATENCION = (ST_DOBLE_CFDI, ST_TOTAL_DIFF, ST_XML_INVALIDO, ST_NO_SO, ST_SO_DUPLICADA,
            ST_SO_OTRO_EQUIPO, ST_SO_CANCELADA, ST_ORDEN_MIXTA, ST_WM_REVISAR,
            ST_WM_EXCEDENTE, ST_RECLASIFICAR, ST_MANUAL_SERIE, ST_BORRADOR_AJENO,
            ST_WM_NO_VIGENTE, ST_LINEA_REVISAR, ST_ADOPTADA_REVISAR, ST_WM_CANCELADO,
            ST_WM_CANCELADO_PARCIAL, ST_SO_INCOMPLETA, ST_DESCUENTO_RETENIDO, ST_WM_BACKLOG,
            ST_SIN_FACTURA_ANTES, ST_NOMINATIVA_UNICA)


def salud_tablas(cur):
    """Controles sobre las tablas de Walmart que llena Data (correo de Finanzas
    del 29-nov, C4). Ventana: ventas de los ultimos SALUD_DIAS dias. Devuelve
    (resumen, filas para el CSV). cur es un cursor de tuplas."""
    desde = (HOY_CORRIDA - timedelta(days=SALUD_DIAS)).strftime('%Y-%m-%d')
    corte = (HOY_CORRIDA - timedelta(hours=SALUD_REZAGO_HORAS)).strftime('%Y-%m-%d %H:%M:%S')
    res, filas = {}, []

    # 1. Completitud: pedidos de wm_new_orders con mas de 72 h que no estan en
    #    wm_order_line o en la master. La master no da de alta los pedidos que
    #    nacen cancelados (337 de 337 en la prueba del 30-nov): no cuentan.
    vivo = """AND EXISTS (SELECT 1 FROM somos_reyes.wm_order_line w WHERE w.customer_order_id = n.customer_order_id
                          AND (w.status <> 'Cancelled' OR w.status IS NULL))"""
    for tabla, clave, extra in (('wm_order_line', 'falta_en_order_line', ''),
                                ('wm_financial_transactions_master', 'falta_en_master', vivo)):
        cur.execute(f"""
            SELECT n.customer_order_id, n.order_date FROM somos_reyes.wm_new_orders n
            WHERE n.order_date >= %s AND n.order_date < %s
              AND NOT EXISTS (SELECT 1 FROM somos_reyes.{tabla} t WHERE t.customer_order_id = n.customer_order_id)
              {extra}
        """, (desde, corte))
        faltan = cur.fetchall()
        res[clave] = len(faltan)
        filas += [('SALUD_' + clave.upper(), p, '', '', '', '', '', f"order_date={d}") for p, d in faltan]

    # 2. Rezago: pedidos que llegaron (primera fila) mas de 72 h despues de la venta.
    for tabla, clave in (('wm_order_line', 'rezago_order_line'),
                         ('wm_financial_transactions_master', 'rezago_master')):
        cur.execute(f"""
            SELECT COUNT(*) FROM (
              SELECT customer_order_id, MIN(order_date) od, MIN(inserted_at) ia FROM somos_reyes.{tabla}
              WHERE order_date >= %s GROUP BY customer_order_id) x
            WHERE TIMESTAMPDIFF(HOUR, od, ia) > %s
        """, (desde, SALUD_REZAGO_HORAS))
        res[clave] = cur.fetchone()[0]

    # 3. Estados: la master contra wm_order_line, linea por linea.
    cur.execute("""
        SELECT f.customer_order_id, f.so_prime_line_sub_line_no, f.order_status, w.status
        FROM somos_reyes.wm_financial_transactions_master f
        JOIN somos_reyes.wm_order_line w ON w.so_prime_line_sub_line_no = f.so_prime_line_sub_line_no
        WHERE f.type = 'Order' AND f.order_date >= %s AND NOT (f.order_status <=> w.status)
    """, (desde,))
    distintos = cur.fetchall()
    res['estado_distinto'] = len(distintos)
    res['cancelado_no_en_master'] = sum(1 for r in distintos if r[3] == 'Cancelled')
    filas += [('SALUD_ESTADO_DISTINTO', p, '', '', '', f"master={fm} order_line={wo}", '', f"linea={l}")
              for p, l, fm, wo in distintos]

    # 4. CFDI: la master cuenta filas sin UUID (intentos de timbrado fallidos).
    cur.execute("""
        SELECT customer_order_id, so_prime_line_sub_line_no, wm_invoice_uuids, wm_invoice_count
        FROM somos_reyes.wm_financial_transactions_master
        WHERE type = 'Order' AND order_date >= %s AND wm_invoice_count > 0
    """, (desde,))
    sin_uuid = 0
    for p, l, uuids, n in cur.fetchall():
        con_uuid = len([u for u in str(uuids or '').split('|') if u.strip()])
        if int(n or 0) > con_uuid:
            sin_uuid += 1
            filas.append(('SALUD_MASTER_CFDI_SIN_UUID', p, '', '', '', '', '',
                          f"linea={l} wm_invoice_count={n} con_uuid={con_uuid}"))
    res['master_cuenta_sin_uuid'] = sin_uuid

    # 5. Fenix (crawler): hasta cuando llega.
    cur.execute("SELECT MAX(fecha_creacion) FROM somos_reyes.wm_fenix_invoices_report")
    ultimo = cur.fetchone()[0]
    if isinstance(ultimo, str):   # la columna es texto
        ultimo = a_datetime(ultimo.replace('T', ' ')[:19])
    res['fenix_crawler_hasta'] = str(ultimo)[:10] if ultimo else None
    res['fenix_crawler_dias'] = (HOY_CORRIDA - ultimo).days if ultimo else None
    return res, filas


def cuadre_por_linea(cur):
    """Cuadre de cada linea de Walmart contra TODOS sus CFDI vigentes ligados
    (correo de Finanzas del 29-nov, C6: no comparar un CFDI contra la SO
    completa). Solo lineas con todas sus piezas facturadas por Walmart (o de
    mas). El precio de Walmart se compara contra el total del CFDI antes del
    descuento; el descuento se reporta aparte. cur es un cursor de tuplas."""
    cur.execute(f"""SELECT cfdi_uuid, total_amount, raw_json, xml_data FROM {TBL_BILLING}
                    WHERE marketplace = %s AND mkp_order_id LIKE 'CFDI:%%' AND status = %s""",
                (MKP_FENIX, CFDI_LIGADO))
    por_linea = {}
    for uuid, total, raw, xml in cur.fetchall():
        raw = json.loads(raw) if isinstance(raw, str) else (raw or {})
        if not raw.get('iderp'):
            continue
        desc = raw.get('descuento')
        if desc is None and xml:
            try:
                desc = leer_cfdi_b64(xml)['descuento']
            except Exception:
                desc = 0.0
        l = por_linea.setdefault(raw['iderp'], {'orden': raw.get('orden'), 'piezas': 0.0, 'total': 0.0,
                                                'desc': 0.0, 'uuids': []})
        l['piezas'] += a_float(raw.get('cantidad')) or 1.0
        l['total'] += a_float(total)
        l['desc'] += descuento_con_iva(desc)
        l['uuids'].append(str(uuid)[:8])
    ftm = {}
    for chunk in lotes(sorted(por_linea), 500):
        cur.execute(f"""SELECT so_prime_line_sub_line_no, quantity, price_amount, so
                        FROM somos_reyes.wm_financial_transactions_master
                        WHERE type = 'Order' AND so_prime_line_sub_line_no IN ({','.join(['%s'] * len(chunk))})""",
                    tuple(chunk))
        for k, q, p, so in cur.fetchall():
            ftm[k] = (int(q or 0), a_float(p), so)
    res, filas = Counter(), []
    for k, l in por_linea.items():
        if k not in ftm:
            res['sin_linea_en_master'] += 1
            continue
        qty, precio, so = ftm[k]
        if l['piezas'] < qty:
            res['incompletas'] += 1      # faltan CFDI por ligar: no se compara todavia
            continue
        bruto = round(l['total'] + l['desc'], 2)
        dif = round(bruto - precio * (l['piezas'] / qty if qty else 1), 2)
        if l['piezas'] > qty:
            res['mas_piezas_que_vendidas'] += 1
            tipo = 'CUADRE_EXCEDENTE'
        elif abs(dif) > 1:
            res['diferencia'] += 1
            tipo = 'CUADRE_DIFERENCIA'
        else:
            res['cuadran'] += 1
            if l['desc'] > 0.05:
                res['cuadran_con_descuento'] += 1
                res['descuento_total'] = round(res['descuento_total'] + l['desc'], 2)
            continue
        filas.append((tipo, l['orden'], so, ' '.join(l['uuids']), round(l['total'], 2), '', '',
                      f"linea={k} piezas CFDI={l['piezas']:g} vendidas={qty} CFDI antes de descuento={bruto:,.2f} "
                      f"Walmart={precio:,.2f} dif={dif:+,.2f} descuento={l['desc']:,.2f}"))
    return dict(res), filas


def leer_csv_finanzas(ruta):
    """Ordenes de Walmart y SO del CSV de Finanzas."""
    ordenes, sos = set(), set()
    with open(ruta, encoding='utf-8-sig', newline='') as fh:
        for row in csv.DictReader(fh):
            ref = (row.get('Marketplace Reference') or '').strip()
            so = (row.get('so_name') or '').strip()
            if ref:
                ordenes.add(ref)
            if so:
                sos.add(so)
    return ordenes, sos


def main():
    banner('05 - CONTROL WALMART')
    db = get_db_connection()
    cur = db.cursor(dictionary=True)

    cur.execute(f"""SELECT status, COUNT(*) n FROM {TBL_BILLING}
                    WHERE marketplace = %s GROUP BY status ORDER BY status""", (MARKETPLACE,))
    conteo = {r['status']: r['n'] for r in cur.fetchall()}
    for s, n in conteo.items():
        log.info(f"  {s:<24} {n:>7}")

    marcas = ','.join(['%s'] * len(ATENCION))
    cur.execute(f"""
        SELECT mkp_order_id, odoo_so_name, cfdi_uuid, total_amount, status, error_log,
               retry_count_loader, processed_at
        FROM {TBL_BILLING}
        WHERE marketplace = %s
          AND (status IN ({marcas})
               OR (status = %s AND retry_count_loader >= {MAX_REINTENTOS})
               OR (status = %s AND error_log LIKE 'TIMBRADO_FALLIDO%%'))
        ORDER BY status, mkp_order_id
    """, tuple([MARKETPLACE] + list(ATENCION) + [ST_ERROR, ST_WB_INVOICED]))
    detalle = cur.fetchall()

    cur2 = db.cursor()
    h_ftm, h_fenix, h_etl = frescura_ftm(cur2), frescura_fenix(cur2), frescura_etl_fenix(cur2)
    salud, filas_salud = salud_tablas(cur2)
    log.info(f"Salud de las tablas de Walmart ({SALUD_DIAS} dias): {salud}")
    cuadre, filas_cuadre = cuadre_por_linea(cur2)
    log.info(f"Cuadre por linea contra todos sus CFDI de Walmart: {cuadre}")
    cancelados = cancelados_despues(cur2)
    log.info(f"CFDI replicados en {SAT_REVISAR_DIAS} dias que el SAT da cancelados: {len(cancelados)}")
    filas_cuadre += cancelados
    cur2.close()

    # Fuente propia de Fenix
    cur.execute(f"""SELECT SUBSTRING_INDEX(mkp_order_id, ':', 1) AS tipo, status, COUNT(*) n FROM {TBL_BILLING}
                    WHERE marketplace = %s GROUP BY 1, 2 ORDER BY 1, 2""", (MKP_FENIX,))
    fuente = {f"{r['tipo']}/{r['status']}": r['n'] for r in cur.fetchall()}
    log.info(f"Fuente propia de Fenix: {fuente}")
    cur.execute(f"""SELECT cfdi_uuid, total_amount, raw_json FROM {TBL_BILLING}
                    WHERE marketplace = %s AND mkp_order_id LIKE 'CFDI:%%' AND status = %s
                    ORDER BY cfdi_uuid""", (MKP_FENIX, CFDI_SIN_LIGAR))
    sin_ligar = []
    for r in cur.fetchall():
        raw = json.loads(r['raw_json']) if isinstance(r['raw_json'], str) else (r['raw_json'] or {})
        sin_ligar.append((r['cfdi_uuid'], r['total_amount'], raw))

    # Completitud contra el SAT (Finanzas, D4): el universo son los CFDI de
    # Fenix que bajo la descarga masiva (repositorio), no las tablas de
    # Walmart. Cada uno tiene que terminar como factura en Odoo (WM_LINKED).
    cur.execute(f"""
        SELECT r.cfdi_uuid, r.status AS st_repo, r.raw_json, b.status AS st_fila
        FROM {TBL_BILLING} r
        LEFT JOIN {TBL_BILLING} b
          ON b.marketplace = %s AND b.mkp_order_id = CONCAT(
               JSON_UNQUOTE(JSON_EXTRACT(r.raw_json, '$.orden')), ':', r.cfdi_uuid)
        WHERE r.marketplace = %s AND r.mkp_order_id LIKE 'CFDI:%%'
    """, (MARKETPLACE, MKP_FENIX))
    completitud, sin_factura = Counter(), []
    for r in cur.fetchall():
        if r['st_repo'] == CFDI_SIN_LIGAR:
            completitud['sin_ligar'] += 1
        elif r['st_fila'] == 'WM_LINKED':
            completitud['en_odoo'] += 1
        else:
            completitud['ligado_sin_factura'] += 1
            raw = json.loads(r['raw_json']) if isinstance(r['raw_json'], str) else (r['raw_json'] or {})
            sin_factura.append((r['cfdi_uuid'], raw.get('orden'), raw.get('fecha'), r['st_fila'] or 'SIN_FILA'))
    total_sat = sum(completitud.values())
    log.info(f"Completitud contra el SAT: {total_sat} CFDI de Fenix descargados | en Odoo "
             f"{completitud['en_odoo']} | ligados sin factura {completitud['ligado_sin_factura']} | "
             f"sin ligar {completitud['sin_ligar']}")

    cruce = []
    if WM_CSV_FINANZAS:
        ordenes_fin, sos_fin = leer_csv_finanzas(WM_CSV_FINANZAS)
        cur.execute(f"""SELECT SUBSTRING_INDEX(mkp_order_id, ':', 1) AS orden, odoo_so_name, status
                        FROM {TBL_BILLING} WHERE marketplace = %s""", (MARKETPLACE,))
        nuestras = cur.fetchall()
        ordenes_nuestras = {r['orden'] for r in nuestras}
        sos_nuestras = {r['odoo_so_name'] for r in nuestras if r['odoo_so_name']}
        for o in sorted(ordenes_fin - ordenes_nuestras):
            cruce.append({'lado': 'SOLO_FINANZAS', 'clave': o})
        for s in sorted(sos_fin - sos_nuestras):
            cruce.append({'lado': 'SOLO_FINANZAS', 'clave': s})
        log.info(f"CSV Finanzas: {len(ordenes_fin)} ordenes + {len(sos_fin)} SO; "
                 f"{len(cruce)} no estan en la tabla de control.")
    cur.close()
    db.close()

    nombre = os.path.join(WM_REPORTE_DIR, f"control_walmart_{HOY_CORRIDA:%Y%m%d_%H%M}.csv")
    with open(nombre, 'w', encoding='utf-8-sig', newline='') as fh:
        w = csv.writer(fh)
        w.writerow(['seccion', 'mkp_order_id', 'odoo_so_name', 'cfdi_uuid', 'total', 'status',
                    'retries', 'detalle'])
        for r in detalle:
            w.writerow(['ATENCION', r['mkp_order_id'], r['odoo_so_name'], r['cfdi_uuid'],
                        r['total_amount'], r['status'], r['retry_count_loader'], r['error_log']])
        for c in cruce:
            w.writerow(['CRUCE_FINANZAS', c['clave'], '', '', '', c['lado'], '', ''])
        for uuid, total, raw in sin_ligar:
            w.writerow(['CFDI_WALMART_SIN_LIGAR', '', '', uuid, total, CFDI_SIN_LIGAR, '',
                        f"fecha={raw.get('fecha')} receptor={raw.get('receptor_rfc')} {raw.get('receptor_nombre')} "
                        f"upc={raw.get('upc')} folio={raw.get('serie')}{raw.get('folio')}"])
        for uuid, orden, fecha, st in sin_factura:
            w.writerow(['SAT_SIN_FACTURA_EN_ODOO', orden, '', uuid, '', st, '', f"fecha={fecha}"])
        for fila in filas_cuadre + filas_salud:
            w.writerow(fila)
    log.info(f"Detalle: {nombre}")

    por_estado = Counter(r['status'] for r in detalle)
    resumen = (f"Walmart control | FTM {h_ftm} h | ETL Fenix {h_etl} h | crawler {h_fenix} h | "
               f"facturadas WB={conteo.get(ST_WB_INVOICED, 0)} "
               f"replicadas WM={conteo.get('WM_LINKED', 0)} "
               f"sin XML={conteo.get(ST_PENDING_WM_XML, 0)} "
               f"sin ligar={conteo.get(ST_PENDING_WM_UUID, 0)} ordenes / {len(sin_ligar)} CFDI | "
               f"SAT: {total_sat} CFDI de Walmart, {completitud['en_odoo']} en Odoo, "
               f"{completitud['ligado_sin_factura']} ligados sin factura | "
               f"peticiones con error={fuente.get('PRECFDI/CON_ERROR', 0)} nuevas={fuente.get('PRECFDI/NUEVO', 0)} | "
               f"atencion: " + (', '.join(f"{s}={n}" for s, n in sorted(por_estado.items())) or 'nada')
               + f" | detalle: {os.path.basename(nombre)} en Outputs de la ejecucion {KESTRA_EXECUTION_ID}")
    log.info(resumen)
    notify_slack(resumen)
    # Alerta aparte para Data cuando las tablas de Walmart fallan algun control.
    fallas = {k: v for k, v in salud.items()
              if (k.startswith(('falta_', 'rezago_', 'estado_', 'cancelado_', 'master_')) and v)
              or (k == 'fenix_crawler_dias' and (v is None or v > 2))}
    if cancelados:
        notify_slack(f"Walmart: {len(cancelados)} CFDI de Walmart replicados en Odoo estan CANCELADOS en el "
                     f"SAT y su factura sigue publicada (detalle en el CSV, CFDI_CANCELADO_CON_FACTURA).")
    if fallas or cuadre.get('diferencia') or cuadre.get('mas_piezas_que_vendidas'):
        notify_slack(f"Walmart tablas ({SALUD_DIAS} d): " + ', '.join(f"{k}={v}" for k, v in fallas.items())
                     + f" | cuadre por linea: diferencia={cuadre.get('diferencia', 0)} "
                       f"excedente={cuadre.get('mas_piezas_que_vendidas', 0)} "
                       f"con descuento={cuadre.get('cuadran_con_descuento', 0)}")


if __name__ == '__main__':
    configurar_log()
    main()
