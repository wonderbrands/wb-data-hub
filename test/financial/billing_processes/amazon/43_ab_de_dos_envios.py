"""
43_ab_de_dos_envios.py -- Registra los dos AB de SO10171287, SO10189345 y
SO10201262 (respuesta de Jero del 22-dic, punto 2). Nuestra factura ya esta
cancelada (lote 1).

POR QUE 35 NO PUDO: 01 lee los envios desde AMZ_START_DATE, que en produccion es
el dia 1 del mes anterior. Son ventas de julio: veia 0 envios y las dejo en
B2B_SPLIT_MISMATCH. Con una fecha de julio los 6 AB cuadran exacto, uno por envio
(863: 2 piezas y 864: 1; 887 y 890: 1 y 1; 889 y 897: 1 y 1).

COMO: el mismo camino de 35 (01 en este proceso, sin timbrar, con la orden y la SO
en cada linea y el candado contra publico general), con AMZ_START_DATE en julio.
01 reabre B2B_SPLIT_MISMATCH, reparte, crea una factura por AB en AMZB con la fecha
del CFDI, ligada a la SO, y concilia el costo con la salida.

    43_ab_de_dos_envios.py                        revision (solo lectura)
    43_ab_de_dos_envios.py --aplicar [--limite 1]
No correr dentro del flujo de Amazon de Kestra (02:30-04:30 y 15:00-16:30).
"""
import importlib.util
import os
import sys

os.environ['AMZ_START_DATE'] = '2026-07-01'
_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(_dir)
spec = importlib.util.spec_from_file_location('l1_35', os.path.join(_dir, '35_lote1_registrar_ab.py'))
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)
B, log = L.B, L.log

CASOS = [('701-2840198-0095400', 'SO10171287', 'INV/2026/60992'),
         ('701-3006881-6081062', 'SO10189345', 'INV/2026/73049'),
         ('702-2265086-8559438', 'SO10201262', 'INV/2026/70882')]


def main():
    L.validar_entorno()
    casos = CASOS[:L.LIMITE] if L.LIMITE else CASOS
    odoo = B.SoloLectura(L.OdooModelProxy(timeout=120))
    db = L.get_db_connection()
    A01 = L.cargar_01({o for o, _, _ in casos})
    mkp = L.leer_mkp(db, {o for o, _, _ in casos})
    salida, por_linea, listas = [], {}, []
    for orden, so_name, doc in casos:
        cur = db.cursor(dictionary=True)
        parejas, motivo = A01.emparejar_cfdi_con_envios(cur, orden)
        cur.close()
        motivos = [] if parejas else [motivo]
        m = odoo.execute_kw('account.move', 'search_read', [[('name', '=', doc)]], {'fields': ['state']})
        if not m or m[0]['state'] != 'cancel':
            motivos.append(f"DOC_NO_CANCELADO: {doc}")
        estado = (mkp.get(orden) or {}).get('status')
        if estado != 'B2B_SPLIT_MISMATCH':
            motivos.append(f"ESTADO_MKP: {estado}")
        so = odoo.execute_kw('sale.order', 'search_read', [[('name', '=', so_name)]],
                             {'fields': ['id', 'name', 'state', 'order_line', 'invoice_ids'], 'limit': 1})[0]
        for i in so['order_line']:
            por_linea[i] = f"Orden Amazon {orden} | {so_name}"
        if parejas:
            partes, motivo = A01.armar_partes_split(odoo, so, parejas)
            if motivo:
                motivos.append(motivo)
        en_odoo = L.cfdi_en_odoo(odoo, {p['cfdi']['uuid'] for p in parejas})
        if en_odoo:
            motivos.append(f"AB_YA_EN_ODOO: {', '.join(en_odoo.values())}")
        for p in parejas:
            c = p['cfdi']
            salida.append({'orden_amazon': orden, 'so': so_name, 'documento_cancelado': doc,
                           'ab': f"{c['series']}-{c['folio']}", 'ab_uuid': c['uuid'].upper(),
                           'ab_fecha': str(c['date'])[:10], 'ab_total': float(c['total']),
                           'revision': 'REVISAR' if motivos else 'LISTA', 'motivo': ' | '.join(motivos)})
        log.info(f"{so_name}: {'LISTA' if not motivos else 'REVISAR ' + ' | '.join(motivos)} "
                 f"{[(p['cfdi']['folio'], float(p['cfdi']['total']), sum(i['qty'] for i in p['envio']['items'])) for p in parejas]}")
        if not motivos:
            listas.append(orden)
    lock = L.candado(odoo)
    if lock >= '2026-07-01':
        sys.exit(f"PERIODO_CERRADO: el candado de Odoo esta en {lock}")
    if L.APLICAR and listas:
        L.instalar_descripcion(A01, por_linea)
        notas = L.correr_01(A01, db, listas)
        for f in salida:
            f['notas'] = notas.get(f['orden_amazon'], '')
        L.verificar(odoo, db, [f for f in salida if f['orden_amazon'] in listas])
        for f in salida:
            log.info(f"{f['so']} {f['ab']}: {f.get('resultado')} {f.get('factura_odoo') or ''} "
                     f"{f.get('fecha_contable') or ''} ligadas {f.get('lineas_ligadas_so')}/{f.get('lineas')} {f.get('notas') or ''}")
    ruta = B.ruta_salida(f"ab_dos_envios_{L.ENTORNO}_{'aplicar' if L.APLICAR else 'revision'}", 'csv')
    B.escribir_csv(ruta, salida, L.COLUMNAS)
    log.info(f"CSV: {ruta}")
    db.close()


if __name__ == '__main__':
    main()
