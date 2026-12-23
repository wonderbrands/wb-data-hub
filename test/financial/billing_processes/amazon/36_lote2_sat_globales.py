"""
36_lote2_sat_globales.py -- Lote 2 del barrido historico de Amazon, paso previo:
estado ante el SAT de las facturas globales que van a recibir NC.

CRITERIO (respuesta de Jero del 10-dic, punto 9): antes del lote 2 se consulta
al SAT cada global de Odoo 15 que recibe NC (Finanzas cuenta 63). Una NC con
relacion 01 a un CFDI cancelado no se puede emitir. Se consultan tambien las
globales de Odoo 18: cuesta lo mismo y Odoo puede tener su estado desfasado.

ENTRADA: la revalidacion mas reciente de 30 (revalidacion_lotes12_<entorno>_*.csv):
las globales con alguna fila NC_GLOBAL en OK.

CONSULTA: el servicio publico del SAT con consultar() de
../odoo/control_cfdi_mensual.py (mismas consultas que el control mensual).
Receptor y total: los que el cache ya conoce para el UUID y, si no, publico en
general y el total del documento. Cada respuesta se guarda en el cache
finance.cfdi_sat_estado, que es el del control mensual. Un CFDI ya Cancelado en
el cache no se vuelve a consultar (la cancelacion es definitiva).

NO ESCRIBE EN ODOO. MySQL: solo el cache del SAT.

DECISION por global:
  SE_EMITE      Vigente: sus NC salen en el lote 2
  NO_SE_EMITE   Cancelado: sus filas van a REVISAR en 32 (se anota para la auditoria)
  REVISAR       No Encontrado o ERROR: se vuelve a correr; si persiste, Finanzas

Uso (consulta publica del SAT; lo puede correr Sergio o esta sesion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 36_lote2_sat_globales.py

Salida (barrido_dic/, no versionar): lote2_sat_globales_<entorno>_AAAAMMDD_HHMMSS.csv
"""
import os
import sys
import logging
import importlib.util
from collections import Counter, defaultdict

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('36_lote2_sat')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import ENTORNO, validar_entorno, OdooModelProxy, get_db_connection  # noqa: E402
import _barrido_dic as B  # noqa: E402

RFC_GENERICO = 'XAXX010101000'
COLUMNAS = ['documento', 'doc_odoo', 'uuid', 'fecha', 'total', 'ordenes', 'importe_nc', 'estado_sat',
            'es_cancelable', 'estatus_cancelacion', 'rfc_consultado', 'total_consultado', 'codigo',
            'consultado_at', 'fuente', 'decision']


def cargar_control():
    """control_cfdi_mensual.py como modulo, con el cache en MySQL."""
    ruta = os.path.join(os.path.dirname(_dir), 'odoo', 'control_cfdi_mensual.py')
    spec = importlib.util.spec_from_file_location('control_cfdi', ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.CACHE = 'mysql'
    return mod


def globales_del_lote2():
    """{documento: {...}} de las globales con alguna NC_GLOBAL en OK (y las
    individuales de Odoo 15 con NC)."""
    ruta = B.ultimo_archivo(f'revalidacion_lotes12_{ENTORNO}', 'csv')
    if not ruta:
        sys.exit(f"No hay revalidacion_lotes12_{ENTORNO}_*.csv: corre antes 30_revalidar_barrido.py")
    log.info(f"Revalidacion: {ruta}")
    g = defaultdict(lambda: {'ordenes': 0, 'importe_nc': 0.0})
    for r in B.leer_csv(ruta):
        # Globales, y las individuales de Odoo 15 (Odoo 18 trae su estado SAT).
        if r['estado_revalidacion'] != 'OK' or not (
                r['accion'] == B.NC_GLOBAL or (r['accion'] == B.NC_INDIVIDUAL and r['doc_odoo'] == '15')):
            continue
        d = g[r['documento']]
        d.update({'documento': r['documento'], 'doc_odoo': r['doc_odoo'],
                  'individual': r['accion'] == B.NC_INDIVIDUAL,
                  'rfc': (r['receptor_rfc'] or '').strip().upper() if r['accion'] == B.NC_INDIVIDUAL
                  else RFC_GENERICO,
                  'uuid': (r['doc_uuid'] or '').upper(), 'fecha': r['doc_fecha'],
                  'total': B.a_num(r['doc_total'])})
        d['ordenes'] += 1
        d['importe_nc'] = round(d['importe_nc'] + B.a_num(r['importe_accion']), 2)
    return dict(g)


def leer_cache(db, uuids):
    cur = db.cursor(dictionary=True)
    salida, uuids = {}, sorted(u for u in uuids if u)
    for i in range(0, len(uuids), 500):
        tramo = uuids[i:i + 500]
        cur.execute(f"SELECT * FROM finance.cfdi_sat_estado WHERE uuid IN ({', '.join(['%s'] * len(tramo))})",
                    tuple(tramo))
        for f in cur.fetchall():
            f['consultado_at'] = str(f['consultado_at'])
            salida[f['uuid'].upper()] = f
    cur.close()
    return salida


def main():
    validar_entorno()
    CC = cargar_control()
    odoo = B.SoloLectura(OdooModelProxy(timeout=120))
    emisor = (odoo.execute_kw('res.company', 'search_read', [[]], {'fields': ['vat'], 'limit': 1})[0]['vat']
              or '').upper()
    globales = globales_del_lote2()
    log.info(f"{len(globales)} globales con NC en el lote 2: "
             f"{dict(Counter(g['doc_odoo'] for g in globales.values()))} (Odoo 15 / 18)")
    # Individuales de Odoo 15: la revalidacion no trae el RFC; se lee de Odoo 15.
    sin_rfc = [g for g in globales.values() if g['individual'] and not g['rfc']]
    if sin_rfc:
        o15 = B.Odoo15Lectura()
        for g in sin_rfc:
            f = o15.execute_kw('account.move', 'search_read', [[('name', '=', g['documento'])]],
                               {'fields': ['partner_id'], 'limit': 1})
            p = f and f[0]['partner_id'] and o15.execute_kw('res.partner', 'read', [[f[0]['partner_id'][0]]],
                                                             {'fields': ['vat']})
            g['rfc'] = ((p[0]['vat'] if p else '') or RFC_GENERICO).strip().upper()
    db = get_db_connection()
    cache = leer_cache(db, [g['uuid'] for g in globales.values()])
    db.close()

    nuevos = []
    for g in sorted(globales.values(), key=lambda x: x['documento']):
        previo = cache.get(g['uuid'])
        if not g['uuid']:
            r, fuente = {'estado': 'ERROR', 'codigo': 'sin UUID en la revalidacion'}, '-'
        elif previo and previo['estado'] == 'Cancelado':
            r, fuente = previo, 'cache'
        else:
            cands = CC.candidatos({'amount_total': g['total'], 'rfc_receptor': g['rfc']}, previo, None)
            r, fuente = CC.consultar(g['uuid'], emisor, cands), 'SAT'
            r = CC.fila_cache(g['uuid'], r)
            nuevos.append(r)
        g.update({'estado_sat': r.get('estado'), 'es_cancelable': r.get('es_cancelable'),
                  'estatus_cancelacion': r.get('estatus_cancelacion'),
                  'rfc_consultado': r.get('rfc_receptor'), 'total_consultado': r.get('total'),
                  'codigo': r.get('codigo'), 'consultado_at': r.get('consultado_at'), 'fuente': fuente})
        g['decision'] = {'Vigente': 'SE_EMITE', 'Cancelado': 'NO_SE_EMITE'}.get(g['estado_sat'], 'REVISAR')
    CC.guardar_cache([n for n in nuevos if n['estado'] != 'ERROR'])

    ruta = B.ruta_salida(f'lote2_sat_globales_{ENTORNO}', 'csv')
    B.escribir_csv(ruta, sorted(globales.values(), key=lambda x: x['documento']), COLUMNAS)
    log.info('')
    log.info(f"=== 36 lote 2, globales ante el SAT ({ENTORNO}) ===")
    por = defaultdict(lambda: [0, 0, 0.0])
    for g in globales.values():
        k = por[(g['doc_odoo'], g['decision'], g['estado_sat'])]
        k[0] += 1
        k[1] += g['ordenes']
        k[2] += g['importe_nc']
    for (odoo_v, dec, est), (n, o, imp) in sorted(por.items()):
        log.info(f"   Odoo {odoo_v:<3} {dec:<12} {est or '':<14} {n:>4} globales {o:>5} ordenes  ${imp:>14,.2f}")
    log.info(f"Consultas al SAT: {len(nuevos)}. CSV: {ruta}")


if __name__ == '__main__':
    main()
