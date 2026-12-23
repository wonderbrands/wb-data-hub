"""
40_lote3_emitir_globales.py -- Lote 3 del barrido historico de Amazon: emite
las dos globales de diciembre a publico en general con el asistente nativo de
Odoo 18 (l10n_mx_edi.global_invoice.create, periodicidad 04 = mensual).

  --global A   las facturas por SO que hizo 33 (--fase facturas): lo publicado
               sin timbre que se cancelo y se facturo de nuevo en diciembre.
  --global B   las facturas por SO que hizo 39: lo cobrado y nunca facturado.

El asistente arma un CFDI con un Concepto por factura (InformacionGlobal
04/12/2026) y lo timbra. En la copia de pruebas el PAC rechaza (codigo 702):
ahi solo se valida que el XML se arme.

SIMULACION (sin --aplicar): lee las facturas de los CSV de 33/39 (resultado
FACTURADA) y revisa cada una en Odoo: publicada, publico en general, sin UUID,
sin CFDI enviado, de diciembre, mismo diario, y que no este ya en otra global.

--aplicar: relee todo justo antes (fail-closed: si la lectura falla, no se
emite), crea el asistente con esas facturas y lo ejecuta. Una escritura
incierta NO se reintenta: se confirma leyendo l10n_mx_edi.document. Si el PAC
rechaza, se para y se reporta el mensaje. Antes de emitir se revisa que todos los
productos y unidades de las facturas tengan clave UNSPSC (SIN_UNSPSC): si falta
una, Odoo rechaza la global entera antes de llegar al PAC.

--reintentar: para una global que Odoo rechazo ANTES del PAC (documento en
ginvoice_sent_failed sin XML ni UUID, p. ej. "Debes definir una 'Categoria de
producto UNSPSC'"). Ese documento no tiene boton Reintentar (retry_button_needed
= False) y action_retry no hace nada; lo que funciona es volver a correr el
asistente con las mismas facturas: Odoo reutiliza el documento fallido (no crea
otro). Verificado en la copia el 17-dic. Solo procede si todas las facturas
estan en UN documento fallido sin XML y son exactamente sus facturas. Un
documento fallido CON XML llego al PAC: sale REVISAR GLOBAL_FALLIDA_EN_PAC
(confirmar en el SAT que no hay CFDI antes de tocarlo). Excepcion: el rechazo
HTTP 413 de Finkok ("Server returned response (413)", la pagina de error de
nginx): la peticion no paso del servidor web, el PAC no la proceso. Ese
documento se reintenta, pero solo partido (--tanda).

--tanda N --parte k: parte la global en globales de a lo mas N facturas (las de
los CSV, ordenadas por nombre; la particion no cambia entre corridas) y emite
solo la parte k. La simulacion muestra las partes y el tamano estimado del XML.
Verificado en la copia el 17-dic: el asistente con un subconjunto de un
documento fallido reutiliza ese documento y le quita las demas facturas (quedan
sin documento); la siguiente parte crea un documento nuevo. Despues de emitir se
confirma leyendo que el documento tenga exactamente las facturas de la parte.

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 40_lote3_emitir_globales.py --global A             # simulacion
    & $py 40_lote3_emitir_globales.py --global A --aplicar
    & $py 40_lote3_emitir_globales.py --global A --reintentar             # simulacion del reintento
    & $py 40_lote3_emitir_globales.py --global A --reintentar --aplicar
    & $py 40_lote3_emitir_globales.py --global B --reintentar --tanda 500             # partes y tamano
    & $py 40_lote3_emitir_globales.py --global B --reintentar --tanda 500 --parte 1 --aplicar
    & $py 40_lote3_emitir_globales.py --global B
    & $py 40_lote3_emitir_globales.py --global B --aplicar

Salida (barrido_dic/, no versionar): lote3_global<A|B>_<entorno>_<simulacion|aplicar>_*.csv
"""
import os
import re
import sys
import logging
import xmlrpc.client
from collections import Counter

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('40_globales')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, validar_entorno, OdooModelProxy, OdooWriteUncertain,  # noqa: E402
                         a_float)
import _barrido_dic as B  # noqa: E402


def _arg(nombre):
    return sys.argv[sys.argv.index(nombre) + 1] if nombre in sys.argv else None


GLOBAL = (_arg('--global') or '').upper()
APLICAR = '--aplicar' in sys.argv
REINTENTAR = '--reintentar' in sys.argv
TANDA = int(_arg('--tanda') or 0)
PARTE = int(_arg('--parte') or 0)
RECHAZO_HTTP = 'response (413)'
PARTNER_PG = 13436
FUENTE = {'A': 'lote3_facturas', 'B': 'lote3_global_b'}
CAMPO_FACTURA = {'A': 'factura', 'B': 'factura'}
COLUMNAS = ['factura', 'so', 'orden_amazon', 'parte', 'total', 'fecha', 'diario', 'resultado', 'motivo',
            'documento_global', 'estado_cfdi', 'uuid']


def facturas_de_csv():
    """{factura: fila} de todos los CSV de aplicar de 33 (A) o 39 (B) con FACTURADA."""
    salida = {}
    for ruta in B.archivos_salida(f'{FUENTE[GLOBAL]}_{ENTORNO}_aplicar', 'csv'):
        for r in B.leer_csv(ruta):
            if r.get('resultado') == 'FACTURADA' and r.get(CAMPO_FACTURA[GLOBAL]):
                salida[r[CAMPO_FACTURA[GLOBAL]]] = r
    return salida


def leer(odoo, nombres):
    movs = []
    nombres = sorted(nombres)
    for i in range(0, len(nombres), 300):
        movs += odoo.execute_kw('account.move', 'search_read', [[('name', 'in', nombres[i:i + 300]),
                                                                 ('move_type', '=', 'out_invoice')]],
                                {'fields': ['id', 'name', 'state', 'partner_id', 'journal_id', 'date',
                                            'amount_total', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_state',
                                            'l10n_mx_edi_cfdi_to_public']})
    ids = [m['id'] for m in movs]
    en_global = {}
    for i in range(0, len(ids), 300):
        for d in odoo.execute_kw('l10n_mx_edi.document', 'search_read',
                                 [[('invoice_ids', 'in', ids[i:i + 300]),
                                   ('state', 'in', ['ginvoice_sent', 'ginvoice_sent_failed'])]],
                                 {'fields': ['id', 'state', 'invoice_ids', 'attachment_id', 'attachment_uuid',
                                             'message']}):
            for x in d['invoice_ids']:
                en_global.setdefault(x, []).append(d)
    return {m['name']: m for m in movs}, en_global


def revisar(movs, en_global, origen):
    filas, ok = [], []
    diarios = Counter((m['journal_id'] or [0])[0] for m in movs.values())
    diario = diarios.most_common(1)[0][0] if diarios else None
    for nombre, r in sorted(origen.items()):
        m = movs.get(nombre)
        f = {'factura': nombre, 'so': r.get('so'), 'orden_amazon': r.get('orden_amazon')}
        filas.append(f)
        if not m:
            f.update(resultado='REVISAR', motivo='NO_ESTA_EN_ODOO')
            continue
        f.update(total=a_float(m['amount_total']), fecha=m['date'], diario=(m['journal_id'] or [0, ''])[1],
                 estado_cfdi=m.get('l10n_mx_edi_cfdi_state') or '', uuid=m.get('l10n_mx_edi_cfdi_uuid') or '')
        enviados = [d for d in en_global.get(m['id'], []) if d['state'] == 'ginvoice_sent']
        fallidas = [d for d in en_global.get(m['id'], []) if d['state'] == 'ginvoice_sent_failed']
        rechazo_http = [d for d in fallidas if RECHAZO_HTTP in (d.get('message') or '')]
        en_pac = [d for d in fallidas if (d.get('attachment_id') or d.get('attachment_uuid'))
                  and d not in rechazo_http]
        ids_doc = ', '.join(str(d['id']) for d in fallidas)
        motivo = None
        if m['state'] != 'posted':
            motivo = f"NO_PUBLICADA: {m['state']}"
        elif (m['partner_id'] or [0])[0] != PARTNER_PG:
            motivo = f"NO_ES_PUBLICO_GENERAL: {m['partner_id'][1] if m['partner_id'] else ''}"
        elif m.get('l10n_mx_edi_cfdi_uuid') or enviados:
            motivo = (f"YA_TIMBRADA: {m.get('l10n_mx_edi_cfdi_uuid') or ''} "
                      f"{', '.join(str(d['id']) for d in enviados)}").strip()
        elif en_pac:
            # Llego al PAC: si la respuesta se perdio, el SAT podria tener el CFDI. No se toca.
            motivo = (f"GLOBAL_FALLIDA_EN_PAC: documento {ids_doc} llego al PAC; confirmar en el SAT "
                      f"que no hay CFDI antes de reintentar")
        elif rechazo_http and not (REINTENTAR and TANDA):
            motivo = (f"GLOBAL_RECHAZO_413: documento {ids_doc}: Finkok la rechazo por tamano (HTTP 413); "
                      f"usar --reintentar --tanda N")
        elif fallidas and not REINTENTAR:
            # Odoo la rechazo antes del PAC: se corrige la causa y se corre con --reintentar.
            motivo = f"GLOBAL_FALLIDA_PREVIA: documento {ids_doc} fallo antes del PAC; usar --reintentar"
        elif m.get('l10n_mx_edi_cfdi_state'):
            motivo = f"CFDI_EN_ESTADO: {m['l10n_mx_edi_cfdi_state']}"
        elif not str(m['date']).startswith('2026-12'):
            motivo = f"NO_ES_DE_DICIEMBRE: {m['date']}"
        elif (m['journal_id'] or [0])[0] != diario:
            motivo = f"OTRO_DIARIO: {m['journal_id'][1]}"
        elif m.get('l10n_mx_edi_cfdi_to_public') is False:
            motivo = 'ODOO_NO_LA_VE_A_PUBLICO_GENERAL'
        if motivo:
            f.update(resultado='YA_EN_GLOBAL' if motivo.startswith('YA_TIMBRADA') else 'REVISAR', motivo=motivo)
            continue
        f['resultado'] = 'ENTRA'
        if fallidas:
            f['documento_global'] = ids_doc
        ok.append(m['id'])
    return filas, ok


def sin_unspsc(odoo, ids):
    """{move_id: [lo que no tiene clave UNSPSC]}. Odoo exige la clave del producto y la
    de la unidad en cada concepto; si falta una, rechaza la global entera antes del PAC."""
    lineas = []
    for i in range(0, len(ids), 300):
        lineas += odoo.execute_kw('account.move.line', 'search_read',
                                  [[('move_id', 'in', ids[i:i + 300]), ('display_type', '=', 'product')]],
                                  {'fields': ['move_id', 'product_id', 'product_uom_id']})
    prods = sorted({l['product_id'][0] for l in lineas if l['product_id']})
    uoms = sorted({l['product_uom_id'][0] for l in lineas if l['product_uom_id']})
    p_sin = {p['id']: f"producto {p['default_code'] or p['display_name']}"
             for p in (odoo.execute_kw('product.product', 'read', [prods],
                                       {'fields': ['default_code', 'display_name', 'unspsc_code_id']}) if prods else [])
             if not p['unspsc_code_id']}
    u_sin = {u['id']: f"unidad {u['name']}"
             for u in (odoo.execute_kw('uom.uom', 'read', [uoms], {'fields': ['name', 'unspsc_code_id']})
                       if uoms else [])
             if not u['unspsc_code_id']}
    falta = {}
    for l in lineas:
        for txt in (p_sin.get((l['product_id'] or [0])[0]), u_sin.get((l['product_uom_id'] or [0])[0])):
            if txt:
                falta.setdefault(l['move_id'][0], set()).add(txt)
    return falta


def marcar_sin_unspsc(odoo, filas, movs, ids):
    falta = sin_unspsc(odoo, ids)
    for f in filas:
        m = movs.get(f['factura'])
        if f.get('resultado') == 'ENTRA' and m and falta.get(m['id']):
            f.update(resultado='REVISAR', motivo='SIN_UNSPSC: ' + ', '.join(sorted(falta[m['id']])))
    if falta:
        todos = sorted({t for v in falta.values() for t in v})
        log.error(f"SIN_UNSPSC en {len(falta)} facturas: {', '.join(todos)}. Odoo rechazaria la global.")
    return [i for i in ids if not falta.get(i)]


def estimar_bytes(odoo, en_global):
    """Bytes de XML por factura, del documento fallido mas grande que tenga XML (None si no hay)."""
    docs = {d['id']: d for v in en_global.values() for d in v if d.get('attachment_id')}
    if not docs:
        return None
    d = max(docs.values(), key=lambda x: len(x['invoice_ids']))
    a = odoo.execute_kw('ir.attachment', 'read', [[d['attachment_id'][0]]], {'fields': ['file_size']})
    return (a[0]['file_size'] / len(d['invoice_ids'])) if a and d['invoice_ids'] else None


def cuadre_reintento(ids, en_global):
    """None si las facturas son exactamente las de UN documento fallido sin XML; si no, el motivo."""
    docs = {}
    for i in ids:
        for d in en_global.get(i, []):
            if d['state'] == 'ginvoice_sent_failed':
                docs[d['id']] = d
    if len(docs) != 1:
        return f"las facturas que entran estan en {len(docs)} documentos fallidos ({', '.join(map(str, docs))})"
    d = next(iter(docs.values()))
    if sorted(d['invoice_ids']) != sorted(ids):
        faltan = len(set(d['invoice_ids']) - set(ids))
        sobran = len(set(ids) - set(d['invoice_ids']))
        return (f"el documento {d['id']} tiene {len(d['invoice_ids'])} facturas y entran {len(ids)} "
                f"({faltan} del documento no entran, {sobran} no estan en el)")
    return None


def main():
    validar_entorno()
    if GLOBAL not in FUENTE:
        sys.exit("Uso: 40_lote3_emitir_globales.py --global A|B [--aplicar]")
    odoo_rw = OdooModelProxy(timeout=1800)
    lectura = B.SoloLectura(odoo_rw)
    origen = facturas_de_csv()
    log.info(f"Global {GLOBAL}: {len(origen)} facturas FACTURADA en los CSV de {FUENTE[GLOBAL]}")
    if not origen:
        sys.exit("Nada que emitir: corre antes 33 --fase facturas --aplicar (A) o 39 --aplicar (B)")
    movs, en_global = leer(lectura, origen)
    filas, ids = revisar(movs, en_global, origen)
    ids = marcar_sin_unspsc(lectura, filas, movs, ids)
    nombres = sorted(origen)
    partes = [nombres[i:i + TANDA] for i in range(0, len(nombres), TANDA)] if TANDA else [nombres]
    parte_de = {n: k + 1 for k, p in enumerate(partes) for n in p}
    for f in filas:
        f['parte'] = parte_de.get(f['factura'], '') if TANDA else ''
    total = round(sum(a_float(movs[f['factura']]['amount_total']) for f in filas if f['resultado'] == 'ENTRA'), 2)
    log.info(f"Entran {len(ids)} facturas por ${total:,.2f}")
    if REINTENTAR and not TANDA:
        cuadre = cuadre_reintento(ids, en_global)
        log.info(f"Reintento: {'NO CUADRA: ' + cuadre if cuadre else 'cuadra con el documento fallido'}")
    if TANDA:
        bpf = estimar_bytes(lectura, en_global)
        for k, p in enumerate(partes, 1):
            fp = [f for f in filas if f['parte'] == k]
            ent = [f for f in fp if f['resultado'] == 'ENTRA']
            tot = round(sum(a_float(movs[f['factura']]['amount_total']) for f in ent), 2)
            est = f", XML estimado ~{bpf * len(p) / 1024:,.0f} KB" if bpf else ''
            log.info(f"Parte {k}: {len(p)} facturas ({p[0]} a {p[-1]}), entran {len(ent)} por ${tot:,.2f}{est}")
        if bpf:
            log.info(f"(estimado con {bpf:,.0f} bytes por factura del XML fallido; la global A paso con 425 KB)")
        if APLICAR:
            if not 1 <= PARTE <= len(partes):
                sys.exit(f"Con --tanda y --aplicar hay que dar --parte entre 1 y {len(partes)}")
            fp = [f for f in filas if f['parte'] == PARTE]
            malas = Counter(clave_motivo(f.get('motivo')) or f['resultado'] for f in fp if f['resultado'] != 'ENTRA')
            if malas:
                sys.exit(f"PARTE_INCOMPLETA: en la parte {PARTE} no entran {sum(malas.values())} de {len(fp)} "
                         f"({dict(malas)}); no se emite")
            filas = fp
            ids = [movs[f['factura']]['id'] for f in fp]
            log.info(f"Se emite solo la parte {PARTE}: {len(ids)} facturas")

    if APLICAR and ids:
        # Revalidacion fail-closed justo antes de emitir: si la lectura falla, la excepcion sube.
        movs2, en_global2 = leer(lectura, [f['factura'] for f in filas if f['resultado'] == 'ENTRA'])
        filas2, ids2 = revisar(movs2, en_global2, {f['factura']: origen[f['factura']]
                                                   for f in filas if f['resultado'] == 'ENTRA'})
        ids2 = marcar_sin_unspsc(lectura, filas2, movs2, ids2)
        if sorted(ids2) != sorted(ids):
            sys.exit(f"CAMBIO_ANTES_DE_EMITIR: {len(ids)} en la lectura y {len(ids2)} en la relectura; no se emite")
        doc_previo = None
        if TANDA:
            doc_previo = next((d['id'] for i in ids2 for d in en_global2.get(i, [])
                               if d['state'] == 'ginvoice_sent_failed'), None)
            log.info(f"Parte {PARTE}: {len(ids2)} facturas; documento fallido previo: {doc_previo or 'ninguno'}")
        elif REINTENTAR:
            cuadre = cuadre_reintento(ids2, en_global2)
            if cuadre:
                sys.exit(f"REINTENTO_NO_CUADRA: {cuadre}; no se emite")
            doc_previo = next(d['id'] for i in ids2 for d in en_global2.get(i, [])
                              if d['state'] == 'ginvoice_sent_failed')
            log.info(f"Reintento sobre el documento {doc_previo} ({len(ids2)} facturas)")
        ctx = {'active_model': 'account.move', 'active_ids': ids}
        wiz = None
        try:
            wiz = odoo_rw.execute_kw('l10n_mx_edi.global_invoice.create', 'create',
                                     [{'move_ids': [(6, 0, ids)], 'periodicity': '04'}], {'context': ctx})
            log.info(f"Asistente {wiz}: emitiendo la global {GLOBAL} ({len(ids)} facturas)...")
            try:
                odoo_rw.execute_kw('l10n_mx_edi.global_invoice.create', 'action_create_global_invoice',
                                   [[wiz]], {'context': ctx})
            except xmlrpc.client.Fault as e:
                if 'cannot marshal None' not in (e.faultString or ''):
                    raise
        except OdooWriteUncertain as e:
            log.warning(f"Emision incierta (no se reintenta), se verifica leyendo: {e}")
        except xmlrpc.client.Fault as e:
            log.error(f"Odoo rechazo la global: {str(e)[:400]}")
        # Lo que quedo, leyendo.
        docs = lectura.execute_kw('l10n_mx_edi.document', 'search_read',
                                  [[('invoice_ids', 'in', ids), ('state', 'in', ['ginvoice_sent',
                                                                                 'ginvoice_sent_failed'])]],
                                  {'fields': ['id', 'state', 'attachment_uuid', 'message', 'invoice_ids',
                                              'datetime'], 'order': 'id desc'})
        ult = docs[0] if docs else None
        movs3 = {m['id']: m for m in lectura.execute_kw('account.move', 'read', [ids],
                                                        {'fields': ['name', 'l10n_mx_edi_cfdi_uuid',
                                                                    'l10n_mx_edi_cfdi_state']})}
        for f in filas:
            if f['resultado'] != 'ENTRA':
                continue
            m = next((x for x in movs3.values() if x['name'] == f['factura']), {})
            f.update(documento_global=ult['id'] if ult else '', estado_cfdi=m.get('l10n_mx_edi_cfdi_state') or '',
                     uuid=m.get('l10n_mx_edi_cfdi_uuid') or '',
                     resultado='TIMBRADA_EN_GLOBAL' if m.get('l10n_mx_edi_cfdi_uuid') else
                     ('PAC_RECHAZO' if ult and ult['state'] == 'ginvoice_sent_failed' else 'SIN_CONFIRMAR'))
        if ult:
            log.info(f"Documento {ult['id']}: {ult['state']} UUID {ult.get('attachment_uuid') or '-'}")
            if doc_previo and ult['id'] != doc_previo:
                log.warning(f"Odoo dejo el documento {ult['id']}, no el {doc_previo}: revisar los dos en Odoo")
            if TANDA and sorted(ult['invoice_ids']) != sorted(ids):
                log.error(f"PARTE_NO_CUADRA_EN_ODOO: el documento {ult['id']} tiene {len(ult['invoice_ids'])} "
                          f"facturas y la parte {PARTE} tiene {len(ids)}. PARA antes de la siguiente parte.")
            elif TANDA:
                log.info(f"Documento {ult['id']} con exactamente las {len(ids)} facturas de la parte {PARTE}")
            if ult['state'] == 'ginvoice_sent_failed':
                log.error(f"PAC: {(ult.get('message') or '')[:400]}")
                log.error("PARA: la global no quedo timbrada. Si Odoo la rechazo antes del PAC (sin XML), "
                          "corregir la causa y correr --reintentar; si llego al PAC, avisar en la sesion del barrido.")
        else:
            log.error("No hay documento de la global: revisar en Odoo antes de volver a correr.")

    pasada = 'aplicar' if APLICAR else 'simulacion'
    ruta = B.ruta_salida(f'lote3_global{GLOBAL}_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, filas, COLUMNAS)
    log.info('')
    log.info(f"=== 40 global {GLOBAL} ({pasada}, {ENTORNO}) ===")
    c = Counter((f['resultado'], clave_motivo(f.get('motivo'))) for f in filas)
    for (r, m), n in sorted(c.items()):
        log.info(f"   {r:<20} {m:<28} {n:>5}")
    log.info(f"CSV: {ruta}")


def clave_motivo(motivo):
    m = re.match(r'[A-Z][A-Z0-9_]{3,}', motivo or '')
    return m.group(0)[:28] if m else ''


if __name__ == '__main__':
    main()
