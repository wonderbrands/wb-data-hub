"""
38_lote2_nc_business.py -- Lote 2 del barrido historico de Amazon: NC de Somos
Reyes para las Business anteriores al 27-nov con reembolso total.

CRITERIO (respuesta de Jero del 10-dic, punto 6, hallazgo H-4): de las 32
Business facturadas el 9-dic, dos tienen reembolso total en Amazon. No se
cancelan: llevan NC timbrada por nosotros dentro del barrido, porque el flujo
de NC (07) no toma ordenes Business.
  - INV/2026/306233 (SO10405060, 701-3980127-8841053): sin salida, tipo A.
  - INV/2026/306235 (SO10398901, 701-7063986-9105004): con salida
    FBA/OUT/57263, tipo B.
Cuentas 402.01.003 (A) y 402.01.001 (B); el costo, con la regla A/B de 07. Las
21 Business de la global B no llevan NC: la global B va por lo cobrado y una
Business con reembolso total no entra (su cobro neto es cero).

COMO: con el procedimiento de 07 (credit_note_refund_processes/amazon), en este
mismo proceso, como si fuera una devolucion regular (canal B2C: la factura es
nuestra, timbrada a publico general):
  - lineas de la factura (el reembolso es por su total) con su mismo IVA;
  - diario DEV, uso S01, PUE, relacion 01 con el UUID de la factura, CxC de la
    factura, fecha de hoy;
  - costo copiado de la factura: A regresa a la 205.06.003 y se concilia con la
    de la factura; B nace en la 107.06.001 (posicion fiscal de 07);
  - publicada con move_reverse_cancel, reversed_entry_id despues, lineas
    ligadas a la SO y timbre (solo en produccion).
Tres ajustes a 07 SOLO dentro de este proceso (el archivo no cambia):
  - no escribe en mkp_refunds (estas devoluciones no estan ahi): actualizar()
    queda en un log;
  - la descripcion de cada linea lleva "Orden Amazon <orden> | <SO>" (criterio 2);
  - DRY_RUN sigue a --aplicar.
Antes de escribir, una pasada en seco por caso confirma que 07 elige la factura
esperada; si elige otra, el caso va a REVISAR.

Idempotencia: ref AUTONC:BARRIDO:<factura>. 07 revalida por ref antes de crear
(fail-closed) y adopta la NC si ya existe.

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    & $py 38_lote2_nc_business.py            # en seco
    & $py 38_lote2_nc_business.py --aplicar

  --prueba ORDEN:SO:FACTURA:TIPO   solo pruebas (staging): otro caso en lugar de los dos

Salida (barrido_dic/, no versionar): lote2_business_<entorno>_<simulacion|aplicar>_*.csv
"""
import os
import sys
import logging
import importlib.util

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('38_lote2_business')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import ENTORNO, validar_entorno, OdooModelProxy, get_db_connection  # noqa: E402
import _barrido_dic as B  # noqa: E402

APLICAR = '--aplicar' in sys.argv
PRUEBA = sys.argv[sys.argv.index('--prueba') + 1] if '--prueba' in sys.argv else None
RUTA_07 = os.path.normpath(os.path.join(_dir, '..', '..', 'credit_note_refund_processes', 'amazon',
                                        '07_loader_amz_credit_notes.py'))
REF_PREFIJO = 'AUTONC:BARRIDO:'
# (factura, SO, orden de Amazon, tipo): respuesta de Jero del 10-dic, H-4.
CASOS = [('INV/2026/306233', 'SO10405060', '701-3980127-8841053', 'A'),
         ('INV/2026/306235', 'SO10398901', '701-7063986-9105004', 'B')]
COLUMNAS = ['factura_esperada', 'order_id', 'so', 'so_estado', 'tipo', 'factura', 'factura_total',
            'factura_cobrada', 'reembolso_amazon', 'nc', 'nc_total', 'diferencia', 'fecha', 'uuid',
            'timbre', 'costo', 'so_ligada', 'estado', 'causa', 'resultado']


def cargar_07():
    spec = importlib.util.spec_from_file_location('amz_07', RUTA_07)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def instalar_ajustes(M07):
    """actualizar() a un log y la orden + SO en la descripcion de las lineas."""
    def actualizar(db_conn, record_id, status, error_log=None, **kw):
        log.info(f"   (07 marcaria {status}{': ' + error_log if error_log else ''})")
    M07.actualizar = actualizar
    original = M07.armar_lineas

    def armar_lineas(odoo, r, factura, cat):
        comandos, total = original(odoo, r, factura, cat)
        if comandos:
            sufijo = f" | Orden Amazon {r['mkp_order_id']} | {r['odoo_so_name']}"
            for c in comandos:
                if sufijo not in (c[2].get('name') or ''):
                    c[2]['name'] = f"{c[2].get('name') or ''}{sufijo}"
        return comandos, total
    M07.armar_lineas = armar_lineas


def fila_07(odoo, factura, so, orden, tipo):
    """La devolucion como la arma fetch_clasificadas de 07: reembolso total."""
    f = odoo.execute_kw('account.move', 'search_read',
                        [[('name', '=', factura), ('move_type', '=', 'out_invoice')]],
                        {'fields': ['amount_total', 'state'], 'limit': 1})
    if not f:
        return None, f"SIN_FACTURA: {factura} no existe en Odoo"
    if f[0]['state'] != 'posted':
        return None, f"FACTURA_NO_PUBLICADA: {factura} esta en {f[0]['state']}"
    total = float(f[0]['amount_total'])
    return {'id': None, 'mkp_order_id': orden, 'mp_refund_id': 'BARRIDO', 'refund_type': tipo,
            'canal': 'B2C', 'solo_envio': False, 'total': total, 'producto': total, 'envio': 0.0,
            'odoo_so_name': so, 'egreso_uuid': None, 'ml_transaction_type': 'Refund',
            'raw': {'piezas': [], 'refund_id': 'barrido historico dic-2026 (criterio 6 de Finanzas)'},
            'ref': f"{REF_PREFIJO}{factura}"}, None


def main():
    validar_entorno()
    casos = CASOS
    if PRUEBA:
        if ENTORNO == 'prod':
            sys.exit("--prueba es solo para staging")
        orden, so, factura, tipo = PRUEBA.split(':')
        casos = [(factura, so, orden, tipo)]
    M07 = cargar_07()
    instalar_ajustes(M07)
    odoo = OdooModelProxy(timeout=300)
    db = get_db_connection()
    cat = M07.cargar_catalogos(B.SoloLectura(odoo))

    salida = []
    for factura, so, orden, tipo in casos:
        r, problema = fila_07(odoo, factura, so, orden, tipo)
        if problema:
            salida.append({'factura_esperada': factura, 'order_id': orden, 'so': so, 'tipo': tipo,
                           'estado': 'REVISAR', 'causa': problema, 'resultado': 'NO_SE_EMITE'})
            continue
        # Pasada en seco: 07 tiene que elegir la factura esperada.
        M07.DRY_RUN = True
        res = []
        M07.procesar(B.SoloLectura(odoo), db, r, cat, res)
        seco = res[-1]
        seco['factura_esperada'] = factura
        if seco['factura'] != factura or seco['estado'] not in ('CREARIA', 'ADOPTARIA'):
            seco['resultado'] = 'NO_SE_EMITE'
            if seco['factura'] and seco['factura'] != factura:
                seco['causa'] = f"OTRA_FACTURA: 07 eligio {seco['factura']}. {seco['causa']}"
            salida.append(seco)
            continue
        if not APLICAR:
            seco['resultado'] = 'SE_EMITIRIA'
            salida.append(seco)
            continue
        M07.DRY_RUN = False
        res = []
        try:
            M07.procesar(odoo, db, r, cat, res)
        except Exception as e:
            # La NC pudo quedar creada: se registra el error y se revisa leyendo
            # (la siguiente corrida la encuentra por su ref o por el saldo).
            log.error(f"{factura}: fallo a media escritura: {e}")
            if not res:
                res = [{'order_id': orden, 'so': so, 'tipo': tipo}]
            res[-1].update(estado='ERROR', causa=f"FALLO_A_MEDIA_ESCRITURA: {str(e)[:200]}")
        hecha = res[-1]
        hecha['factura_esperada'] = factura
        hecha['resultado'] = 'EMITIDA' if hecha['estado'] == 'ODOO_NC_POSTED' else 'REVISAR'
        salida.append(hecha)
    db.close()

    pasada = 'aplicar' if APLICAR else 'simulacion'
    ruta = B.ruta_salida(f'lote2_business_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, salida, COLUMNAS)
    log.info('')
    log.info(f"=== 38 lote 2, NC de Business con reembolso ({pasada}, {ENTORNO}) ===")
    for f in salida:
        log.info(f"   {f['factura_esperada']:<16} {f.get('tipo') or '':<2} {f.get('resultado') or '':<12} "
                 f"NC {f.get('nc') or '-':<18} {f.get('nc_total') or '':>10} costo: {f.get('costo') or '-'} | "
                 f"{f.get('so_ligada') or ''} | timbre {f.get('timbre') or '-'} | {f.get('causa') or ''}")
    log.info(f"CSV: {ruta}")


if __name__ == '__main__':
    main()
