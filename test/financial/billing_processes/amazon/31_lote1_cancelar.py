"""
31_lote1_cancelar.py -- Lote 1 del barrido historico de Amazon: cancelar con
motivo 02 los CFDI individuales que sobran (duplicados y los de las ordenes que
Amazon cancelo sin cobrar). Correo a Finanzas del 9-dic, punto 4.

QUE SE CANCELA
  Las filas del lote 1 que la revalidacion deja en OK o INVERTIDA. La
  revalidacion corre aqui mismo, en vivo, con la logica de 30 (revalidar_filas):
  SIN_CAMBIO, REVISAR y EXCLUIDA no se tocan y salen en el CSV con su motivo.

DOS PASADAS. El SAT no confirma al instante y las nominativas de mas de $1,000
esperan la aceptacion del receptor.

  Pasada 1 -- solicitar (por defecto)
    Sin --aplicar: simulacion (solo lectura). Deja lote1_<entorno>_simulacion_*.csv.
    Con --aplicar: ejecuta SOLO las filas que la simulacion (la mas reciente,
    o --entrada RUTA) dejo en OK o INVERTIDA y que hoy siguen igual (mismo
    documento, mismo estado). Lo que cambio desde la simulacion va a REVISAR.
    Por documento, justo antes de escribir, se relee de Odoo (FAIL-CLOSED: si
    la lectura falla no se escribe): publicado, timbrado, cfdi 'sent', SAT no
    cancelado, fecha posterior al candado de Odoo, sin NC y sin cobros (salvo
    el cobro que se mueve).
      1. INVERTIDA: se cancelan en Odoo, sin SAT, las NC del portal sin timbre
         de la factura de publico general que se cancela.
      2. CANCELAR_Y_MOVER_COBRO: el cobro de Amazon se cancela y se registra
         contra el sobreviviente, mismo diario, fecha, importe y memo (igual
         que 24_puente_portal_105.py).
      3. Se pide la cancelacion con motivo 02 (solicitar_y_confirmar de 12) y
         se confirma leyendo que Odoo la registro.
    Ninguna escritura se reintenta: si la respuesta es incierta se lee el
    estado y la fila queda con lo que se leyo.

  Pasada 2 -- --confirmar
    Relee los documentos que pidio la pasada 1 (todos los
    lote1_<entorno>_aplicar_*.csv). Con --aplicar consulta al SAT
    (l10n_mx_edi_cfdi_try_sat) los que siguen en cancel_requested, en rondas.
      CANCELADA                    Odoo y SAT cancelados
      ESPERA_ACEPTACION            nominativa > $1,000: espera al receptor
      EN_PROCESO_SAT               sin respuesta del SAT todavia
      RECHAZADA                    volvio a 'sent' (el receptor la rechazo)
      CANCELADA_SAT_ASIENTO_VIVO   se reporta, no se fuerza
    Se corre las veces que haga falta.

DESPUES: los CFDI de Amazon que sobreviven y no estan registrados en Odoo se
registran con 35_lote1_registrar_ab.py (con su fecha, criterio 3 del 10-dic),
que lee los CSV de la pasada 2. La pasada 2 tambien deja la lista en
lote1_vincular_<entorno>_*.txt (solo las ordenes ya canceladas).

ANTES DE APLICAR: Finanzas abrio abril a octubre en Odoo 18 (el script lo
verifica con el candado de cada documento; enero a marzo viven en Odoo 15) y
el flujo de Amazon de Kestra no esta corriendo:
este script no esta cubierto por su exclusion mutua (evitar 02:30-04:30 y
15:00-16:30).

Uso (lo corre Sergio con el .env de produccion):
    $env:AMZ_ENTORNO = 'prod'
    ..\\..\\..\\..\\.venv\\Scripts\\python.exe 31_lote1_cancelar.py                      # simulacion
    ... 31_lote1_cancelar.py --aplicar --limite 1                  # una
    ... 31_lote1_cancelar.py --aplicar --solo 701-...,702-...      # solo esas ordenes
    ... 31_lote1_cancelar.py --aplicar                             # todas
    ... 31_lote1_cancelar.py --confirmar                           # estado, solo lectura
    ... 31_lote1_cancelar.py --confirmar --aplicar [--rondas 3]    # consulta al SAT

Salida (barrido_dic/, no versionar): lote1_<entorno>_<pasada>_AAAAMMDD_HHMMSS.csv
"""
import os
import sys
import time as tm
import logging
import importlib.util
from collections import Counter

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('31_lote1')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import (ENTORNO, ODOO_DB, validar_entorno, OdooModelProxy,  # noqa: E402
                         OdooWriteUncertain, ejecutar_sin_retorno, a_float,
                         PAYMENT_METHOD_TRANSFERENCIA)
import _barrido_dic as B  # noqa: E402


def _cargar(nombre, archivo):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(_dir, archivo))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R30 = _cargar('revalidar_30', '30_revalidar_barrido.py')
S12 = _cargar('sanear_12', '12_sanear_facturas_amazon.py')

APLICAR = '--aplicar' in sys.argv
CONFIRMAR = '--confirmar' in sys.argv
LIMITE = int(sys.argv[sys.argv.index('--limite') + 1]) if '--limite' in sys.argv else None
ENTRADA = sys.argv[sys.argv.index('--entrada') + 1] if '--entrada' in sys.argv else None
RONDAS = int(sys.argv[sys.argv.index('--rondas') + 1]) if '--rondas' in sys.argv else 3
SOLO = set(sys.argv[sys.argv.index('--solo') + 1].split(',')) if '--solo' in sys.argv else None
ESPERA_SAT = 30          # segundos entre rondas de la pasada 2
TOL_REDONDEO = 0.05      # cobro de Amazon con el centavo saldado contra la 704 (como 03)
LOTES = (B.L1_CANCELAR, B.L1_SIN_COBRO, B.L1_DUP_GLOBAL)
EJECUTABLES = ('OK', 'INVERTIDA')
CAMPOS_DOC = ['id', 'name', 'state', 'move_type', 'payment_state', 'amount_total', 'amount_residual',
              'invoice_date', 'date', 'partner_id', 'invoice_origin',
              'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_cfdi_state', 'l10n_mx_edi_cfdi_sat_state']
COLUMNAS = ['orden_amazon', 'so', 'mes_compra', 'motivo_base', 'accion', 'documento', 'documento_base',
            'estado_revalidacion', 'motivo_revalidacion', 'resultado', 'detalle',
            'doc_fecha', 'doc_total', 'receptor', 'receptor_rfc', 'aceptacion_receptor',
            'cfdi_antes', 'estado_despues', 'cfdi_despues', 'sat_despues',
            'doc_cobros', 'cobro_movido', 'nc_sin_timbre_a_cancelar', 'nc_canceladas',
            'sobreviviente', 'sobreviviente_estado', 'vincular_cfdi_amazon', 'notas']


# =============================================================================
# LECTURAS
# =============================================================================

def candado(odoo):
    comp = odoo.execute_kw('res.company', 'search_read', [[]],
                           {'fields': ['fiscalyear_lock_date', 'sale_lock_date', 'hard_lock_date'],
                            'limit': 1})[0]
    return max(str(comp.get(k) or '') for k in ('fiscalyear_lock_date', 'sale_lock_date',
                                                'hard_lock_date'))


def leer_doc(odoo, nombre):
    r = odoo.execute_kw('account.move', 'search_read',
                        [[('name', '=', nombre), ('move_type', 'in', ['out_invoice', 'out_refund'])]],
                        {'fields': CAMPOS_DOC})
    if len(r) != 1:
        raise Exception(f"{len(r)} documentos con el nombre {nombre}")
    return r[0]


def ncs_vivas(odoo, m):
    dominio = [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel')]
    por_rev = odoo.execute_kw('account.move', 'search_read',
                              [dominio + [('reversed_entry_id', '=', m['id'])]],
                              {'fields': ['id', 'name', 'state', 'l10n_mx_edi_cfdi_uuid']})
    por_uuid = []
    if m.get('l10n_mx_edi_cfdi_uuid'):
        por_uuid = odoo.execute_kw('account.move', 'search_read',
                                   [dominio + [('l10n_mx_edi_cfdi_origin', 'ilike',
                                                m['l10n_mx_edi_cfdi_uuid'])]],
                                   {'fields': ['id', 'name', 'state', 'l10n_mx_edi_cfdi_uuid']})
    vistas = {}
    for n in por_rev + por_uuid:
        vistas[n['id']] = n
    return list(vistas.values())


def widget(odoo, m):
    w = odoo.execute_kw('account.move', 'read', [[m['id']]],
                        {'fields': ['invoice_payments_widget']})[0]['invoice_payments_widget'] or {}
    return w.get('content') or []


def cfdi_amazon_en_odoo(odoo, uuids):
    """UUID de Amazon (en mayusculas) que ya estan registrados en Odoo."""
    vistos = set()
    uuids = sorted({u.upper() for u in uuids if u})
    for i in range(0, len(uuids), 40):
        tramo = uuids[i:i + 40]
        dominio = [('state', '!=', 'cancel')] + ['|'] * (len(tramo) - 1) + \
                  [('l10n_mx_edi_cfdi_uuid', '=ilike', u) for u in tramo]
        for m in odoo.execute_kw('account.move', 'search_read', [dominio],
                                 {'fields': ['l10n_mx_edi_cfdi_uuid']}):
            vistos.add((m['l10n_mx_edi_cfdi_uuid'] or '').upper())
    return vistos


# =============================================================================
# ESCRITURAS (pasada 1)
# =============================================================================

def cancelar_nc_sin_timbre(odoo, nombre):
    """NC del portal publicada sin timbre: no existe ante el SAT. Se cancela solo
    en Odoo (borrador -> cancelada). Devuelve el estado leido."""
    n = leer_doc(odoo, nombre)
    if n['move_type'] != 'out_refund' or n.get('l10n_mx_edi_cfdi_uuid'):
        raise Exception(f"{nombre} no es una NC sin timbre")
    if n['state'] == 'cancel':
        return 'cancel'
    try:
        if n['state'] == 'posted':
            ejecutar_sin_retorno(odoo, 'account.move', 'button_draft', [n['id']])
        ejecutar_sin_retorno(odoo, 'account.move', 'button_cancel', [n['id']])
    except OdooWriteUncertain as e:
        log.warning(f"{nombre}: respuesta incierta al cancelar ({e}); se confirma leyendo")
    estado = leer_doc(odoo, nombre)['state']
    if estado != 'cancel':
        raise Exception(f"{nombre} quedo en {estado}")
    return estado


def plan_mover_cobro(odoo, m, contenido, sobreviviente):
    """(plan, None) si el unico cobro de la factura es de Amazon, sin timbrar,
    con su linea de banco sin conciliar, y cabe en el sobreviviente."""
    cobros = [c for c in contenido if c.get('account_payment_id')]
    if len(cobros) != 1 or len(contenido) != 1:
        return None, f"{len(cobros)} cobros y {len(contenido) - len(cobros)} otras conciliaciones"
    p = odoo.execute_kw('account.payment', 'read', [[cobros[0]['account_payment_id']]],
                        {'fields': ['id', 'name', 'state', 'amount', 'date', 'memo', 'journal_id',
                                    'move_id', 'outstanding_account_id', 'l10n_mx_edi_cfdi_uuid']})[0]
    aplicado = a_float(cobros[0].get('amount'))
    if p['state'] not in ('paid', 'in_process'):
        return None, f"{p['name']} en estado {p['state']}"
    if p['l10n_mx_edi_cfdi_uuid']:
        return None, f"{p['name']} esta timbrado (complemento de pago)"
    if not (p['memo'] or '').startswith('AMZ '):
        return None, f"{p['name']} no es un cobro de Amazon (memo {p['memo']!r})"
    if abs(a_float(p['amount']) - aplicado) > TOL_REDONDEO:
        return None, f"{p['name']} por {p['amount']} y aplicado {aplicado}"
    liquidez = odoo.execute_kw('account.move.line', 'search_read',
                               [[('move_id', '=', p['move_id'][0]),
                                 ('account_id', '=', p['outstanding_account_id'][0])]],
                               {'fields': ['reconciled', 'matched_debit_ids', 'matched_credit_ids']})
    if any(l['reconciled'] or l['matched_debit_ids'] or l['matched_credit_ids'] for l in liquidez):
        return None, f"{p['name']}: su linea de banco esta conciliada"
    s = leer_doc(odoo, sobreviviente)
    if s['state'] != 'posted' or s.get('l10n_mx_edi_cfdi_state') != 'sent':
        return None, f"el sobreviviente {sobreviviente} no esta vigente"
    if a_float(s['amount_residual']) < aplicado - 0.01:
        return None, f"el sobreviviente {sobreviviente} tiene saldo {s['amount_residual']} y el cobro es {aplicado}"
    return {'pago': p, 'destino': s, 'aplicado': aplicado}, None


def mover_cobro(odoo, plan, folio):
    """Cancela el cobro de Amazon y lo registra contra el sobreviviente con el
    asistente de pago (mismo diario, fecha, importe y memo). Con el mismo memo,
    03 ve un pago vivo y no reabre el cancelado."""
    p, s = plan['pago'], plan['destino']
    try:
        ejecutar_sin_retorno(odoo, 'account.payment', 'action_draft', [p['id']])
        ejecutar_sin_retorno(odoo, 'account.payment', 'action_cancel', [p['id']])
    except OdooWriteUncertain as e:
        log.warning(f"{p['name']}: respuesta incierta al cancelar ({e}); se confirma leyendo")
    estado = odoo.execute_kw('account.payment', 'read', [[p['id']]], {'fields': ['state']})[0]['state']
    if estado not in ('canceled', 'cancel'):
        raise Exception(f"cancelar el cobro: {p['name']} quedo en {estado}")
    ctx = {'active_model': 'account.move', 'active_ids': [s['id']]}
    vals = {'journal_id': p['journal_id'][0], 'amount': round(plan['aplicado'], 2),
            'payment_date': str(p['date'])[:10],
            'l10n_mx_edi_payment_method_id': PAYMENT_METHOD_TRANSFERENCIA,
            'communication': p['memo']}
    try:
        wiz = odoo.execute_kw('account.payment.register', 'create', [vals], {'context': ctx})
        odoo.execute_kw('account.payment.register', 'action_create_payments', [[wiz]], {'context': ctx})
    except OdooWriteUncertain as e:
        log.warning(f"registrar el cobro en {s['name']}: respuesta incierta ({e}); se confirma leyendo")
    nuevo = odoo.execute_kw('account.payment', 'search_read',
                            [[('memo', '=', p['memo']), ('state', 'not in', ['canceled', 'cancel']),
                              ('journal_id', '=', p['journal_id'][0])]], {'fields': ['name']})
    r = a_float(leer_doc(odoo, s['name'])['amount_residual'])
    if not nuevo or r > a_float(s['amount_residual']) - plan['aplicado'] + 0.01:
        raise Exception(f"{p['name']} cancelado pero {s['name']} quedo con saldo {r}: "
                        f"registrar el cobro a mano")
    try:
        odoo.execute_kw('account.move', 'message_post', [[s['id']]],
                        {'body': f"Cobro de Amazon {p['memo']} movido desde {folio}, que se cancela por "
                                 f"duplicada (barrido historico de Amazon, lote 1, dic-2026). "
                                 f"{p['name']} cancelado, ahora {nuevo[0]['name']}.",
                         'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
    except Exception as e:
        log.warning(f"chatter de {s['name']}: {e}")
    return f"{p['name']} -> {nuevo[0]['name']} en {s['name']}"


def ejecutar_fila(odoo, f):
    """Pasada 1 con --aplicar para una fila OK/INVERTIDA. Devuelve (resultado, detalle)."""
    folio = f['documento']
    m = leer_doc(odoo, folio)
    f['cfdi_antes'] = m.get('l10n_mx_edi_cfdi_state') or ''
    if m['state'] == 'cancel':
        return 'YA_CANCELADA', 'cancelada en Odoo antes de esta corrida'
    if m.get('l10n_mx_edi_cfdi_state') == 'cancel_requested':
        return 'YA_SOLICITADA', 'la cancelacion ya estaba solicitada: la confirma la pasada 2'
    if m['state'] != 'posted' or m.get('l10n_mx_edi_cfdi_state') != 'sent' or \
            not m.get('l10n_mx_edi_cfdi_uuid') or m.get('l10n_mx_edi_cfdi_sat_state') == 'cancelled':
        return 'REVISAR', (f"CAMBIO_EN_ODOO: {m['state']} cfdi {m.get('l10n_mx_edi_cfdi_state')} "
                           f"sat {m.get('l10n_mx_edi_cfdi_sat_state')}")
    c = candado(odoo)
    fecha = str(m.get('date') or m.get('invoice_date') or '')
    if not fecha or fecha <= c:
        return 'REVISAR', (f"PERIODO_CERRADO: el documento es del {fecha} y el candado esta en {c}. "
                           f"Si el SAT la cancela, Odoo no puede cancelar el asiento")
    por_cancelar = [x.strip() for x in (f.get('nc_sin_timbre_a_cancelar') or '').split(',') if x.strip()]
    otras_nc = [n for n in ncs_vivas(odoo, m) if n['name'] not in por_cancelar]
    if otras_nc:
        return 'REVISAR', f"TIENE_NC: {', '.join(n['name'] or str(n['id']) for n in otras_nc)}"

    # 1. NC del portal sin timbre (INVERTIDA).
    hechas = []
    for nombre in por_cancelar:
        try:
            cancelar_nc_sin_timbre(odoo, nombre)
            hechas.append(nombre)
        except Exception as e:
            f['nc_canceladas'] = ', '.join(hechas)
            return 'ERROR', f"NC {nombre}: {str(e)[:200]}. No se pidio la cancelacion de {folio}"
    f['nc_canceladas'] = ', '.join(hechas)

    # 2. Cobros: ninguno, o el que se mueve al sobreviviente.
    contenido = widget(odoo, m)
    if contenido:
        if f['accion'] != 'CANCELAR_Y_MOVER_COBRO':
            return 'REVISAR', f"COBRO_NUEVO: {R30.texto_cobros(*R30.pagos_de(contenido))}"
        destino = (f.get('sobreviviente') or '').split(',')[0].strip()
        plan, motivo = plan_mover_cobro(odoo, m, contenido, destino)
        if not plan:
            return 'REVISAR', f"COBRO_SIN_DESTINO: {motivo}"
        try:
            f['cobro_movido'] = mover_cobro(odoo, plan, folio)
        except Exception as e:
            return 'ERROR', f"MOVER_COBRO: {str(e)[:250]}. No se pidio la cancelacion de {folio}"
        if widget(odoo, m):
            return 'ERROR', f"{folio} sigue con conciliaciones despues de mover el cobro"

    # 3. Cancelacion ante el SAT, motivo 02.
    try:
        estado = S12.solicitar_y_confirmar(odoo, m['id'])
    except OdooWriteUncertain as e:
        log.warning(f"{folio}: respuesta incierta al solicitar ({e}); se lee el estado")
        estado = None
    except Exception as e:
        return 'ERROR', f"SOLICITAR: {str(e)[:250]}"
    d = leer_doc(odoo, folio)
    f.update({'estado_despues': d['state'], 'cfdi_despues': d.get('l10n_mx_edi_cfdi_state') or '',
              'sat_despues': d.get('l10n_mx_edi_cfdi_sat_state') or ''})
    if d['state'] == 'cancel':
        return 'CANCELADA', 'Odoo la cancelo al solicitar'
    if d.get('l10n_mx_edi_cfdi_state') == 'cancel_requested':
        return 'CANCELACION_SOLICITADA', 'motivo 02; la confirma la pasada 2'
    return 'ERROR', f"la solicitud no quedo registrada (cfdi {d.get('l10n_mx_edi_cfdi_state')}, {estado})"


# =============================================================================
# PASADAS
# =============================================================================

def revalidar(odoo):
    """Filas del lote 1 (accion CANCELAR) con la revalidacion de 30, en vivo."""
    filas_base = B.cargar_base(LOTES)
    planes = {id(d): [p for p in B.plan_de_fila(d) if p['accion'] == B.CANCELAR] for d in filas_base}
    filas_base = [d for d in filas_base if planes[id(d)]]
    log.info(f"Base: {len(filas_base)} ordenes con {sum(len(p) for p in planes.values())} cancelaciones")
    lectura = B.SoloLectura(odoo)
    o18 = R30.leer_odoo18(lectura, filas_base, planes)
    refunds, b2b = R30.leer_mysql(filas_base)
    salida = R30.revalidar_filas(filas_base, planes, o18, None, refunds, b2b)

    # Sobrevivientes que son CFDI de Amazon sin registrar en Odoo: se vinculan con 01.
    por_orden = {d['orden_amazon']: d for d in filas_base}
    uuid_ab = {}
    for f in salida:
        d = por_orden[f['orden_amazon']]
        for s in (f.get('sobreviviente') or '').split(','):
            s = s.strip()
            if s.startswith('AB-'):
                uuid_ab[(f['orden_amazon'], s)] = (d['docs'].get(s) or {}).get('uuid') or ''
    en_odoo = cfdi_amazon_en_odoo(lectura, uuid_ab.values())
    for f in salida:
        faltan = [s for (o, s), u in uuid_ab.items() if o == f['orden_amazon'] and u.upper() not in en_odoo]
        f['vincular_cfdi_amazon'] = ', '.join(faltan)
        f['resultado'] = ''
    return salida


def pasada_solicitar(odoo):
    salida = revalidar(odoo)
    if not APLICAR:
        for f in salida:
            f['resultado'] = 'SE_SOLICITARIA' if f['estado_revalidacion'] in EJECUTABLES else 'NO_SE_TOCA'
        return salida, 'simulacion'

    ruta = ENTRADA or B.ultimo_archivo(f'lote1_{ENTORNO}_simulacion', 'csv')
    if not ruta:
        raise Exception("No hay simulacion: correr primero sin --aplicar")
    aprobadas = {(r['orden_amazon'], r['documento_base'] or r['documento']): r for r in B.leer_csv(ruta)
                 if r['estado_revalidacion'] in EJECUTABLES}
    log.info(f"Simulacion aprobada: {ruta} ({len(aprobadas)} filas ejecutables)")
    hechas = 0
    for f in salida:
        clave = (f['orden_amazon'], f.get('documento_base') or f['documento'])
        if f['estado_revalidacion'] not in EJECUTABLES:
            f['resultado'] = 'NO_SE_TOCA'
            continue
        previa = aprobadas.get(clave)
        if not previa or previa['documento'] != f['documento'] or \
                previa['estado_revalidacion'] != f['estado_revalidacion']:
            f['resultado'], f['detalle'] = 'REVISAR', ('CAMBIO_DESDE_LA_SIMULACION: no estaba asi en '
                                                       f"{os.path.basename(ruta)}")
            continue
        if SOLO and f['orden_amazon'] not in SOLO:
            f['resultado'] = 'FUERA_DE_SOLO'
            continue
        if LIMITE is not None and hechas >= LIMITE:
            f['resultado'] = 'FUERA_DEL_LIMITE'
            continue
        hechas += 1
        try:
            f['resultado'], f['detalle'] = ejecutar_fila(odoo, f)
        except Exception as e:
            # Fallo de lectura antes de escribir, o algo inesperado: no se reintenta.
            f['resultado'], f['detalle'] = 'ERROR', str(e)[:300]
        log.info(f"{f['orden_amazon']} {f['documento']}: {f['resultado']} {f.get('detalle') or ''}")
    return salida, 'aplicar'


def clasificar(m, aceptacion):
    cfdi, sat = m.get('l10n_mx_edi_cfdi_state'), m.get('l10n_mx_edi_cfdi_sat_state')
    if m['state'] == 'cancel':
        return 'CANCELADA'
    if sat == 'cancelled' or cfdi == 'cancel':
        return 'CANCELADA_SAT_ASIENTO_VIVO'
    if cfdi == 'cancel_requested':
        return 'ESPERA_ACEPTACION' if str(aceptacion).startswith('SI') else 'EN_PROCESO_SAT'
    if cfdi == 'sent':
        return 'RECHAZADA'
    return f"REVISAR_{m['state']}_{cfdi}"


def pasada_confirmar(odoo):
    filas = {}
    for ruta in B.archivos_salida(f'lote1_{ENTORNO}_aplicar', 'csv'):
        for r in B.leer_csv(ruta):
            if r['resultado'] in ('CANCELACION_SOLICITADA', 'YA_SOLICITADA', 'CANCELADA', 'YA_CANCELADA'):
                filas[r['documento']] = r          # la mas reciente gana
    log.info(f"Pasada 2: {len(filas)} documentos solicitados en las corridas anteriores")
    docs = {n: leer_doc(odoo, n) for n in filas}
    for ronda in range(1, RONDAS + 1):
        pendientes = [m for m in docs.values() if m['state'] == 'posted'
                      and m.get('l10n_mx_edi_cfdi_state') == 'cancel_requested']
        if not pendientes or not APLICAR:
            break
        log.info(f"Ronda {ronda}/{RONDAS}: consulta al SAT de {len(pendientes)}")
        for m in pendientes:
            try:
                S12.estado_cancelacion(odoo, m['id'], [])
            except Exception as e:
                log.warning(f"{m['name']}: try_sat {str(e)[:150]}")
            docs[m['name']] = leer_doc(odoo, m['name'])
        if ronda < RONDAS and any(m['state'] == 'posted' and m.get('l10n_mx_edi_cfdi_state') == 'cancel_requested'
                                  for m in docs.values()):
            tm.sleep(ESPERA_SAT)
    salida, vincular = [], []
    for n, r in filas.items():
        m = docs[n]
        r = dict(r)
        r.update({'estado_despues': m['state'], 'cfdi_despues': m.get('l10n_mx_edi_cfdi_state') or '',
                  'sat_despues': m.get('l10n_mx_edi_cfdi_sat_state') or '',
                  'resultado': clasificar(m, r.get('aceptacion_receptor'))})
        r['detalle'] = '' if APLICAR else 'solo lectura (sin --aplicar no se consulta al SAT)'
        if r['resultado'] == 'CANCELADA' and r.get('vincular_cfdi_amazon'):
            vincular.append(r['orden_amazon'])
        salida.append(r)
    if vincular:
        ruta = B.ruta_salida(f'lote1_vincular_{ENTORNO}', 'txt')
        with open(ruta, 'w', encoding='utf-8') as fh:
            fh.write(','.join(sorted(set(vincular))) + '\n')
        log.info(f"{len(set(vincular))} ordenes para vincular el CFDI de Amazon con 01 "
                 f"(AMZ_ORDER_IDS): {ruta}")
    return salida, 'confirmar'


def main():
    validar_entorno()
    log.info(f"31 | {ENTORNO} | Odoo {ODOO_DB} | {'CONFIRMAR' if CONFIRMAR else 'SOLICITAR'} | "
             f"{'APLICAR' if APLICAR else 'SIMULACION'}{f' | limite {LIMITE}' if LIMITE else ''}")
    odoo = OdooModelProxy(timeout=300)
    salida, pasada = pasada_confirmar(odoo) if CONFIRMAR else pasada_solicitar(odoo)

    resumen = Counter((f.get('estado_revalidacion'), f.get('resultado'),
                       R30.clave_motivo(f.get('motivo_revalidacion') if f.get('resultado') in
                                        ('NO_SE_TOCA', 'SE_SOLICITARIA') else f.get('detalle')))
                      for f in salida)
    importe = Counter()
    for f in salida:
        importe[(f.get('estado_revalidacion'), f.get('resultado'),
                 R30.clave_motivo(f.get('motivo_revalidacion') if f.get('resultado') in
                                  ('NO_SE_TOCA', 'SE_SOLICITARIA') else f.get('detalle')))] += \
            B.a_num(f.get('doc_total')) or 0
    log.info('')
    for k, v in sorted(resumen.items(), key=lambda x: [str(y) for y in x[0]]):
        log.info(f"  {str(k[0]):11} {str(k[1]):24} {k[2][:40]:40} {v:5}  ${importe[k]:>13,.2f}")
    por_vincular = sum(1 for f in salida if f.get('vincular_cfdi_amazon') and
                       f.get('resultado') in ('SE_SOLICITARIA', 'CANCELACION_SOLICITADA', 'CANCELADA'))
    log.info(f"  ordenes cuyo CFDI de Amazon queda por vincular con 01: {por_vincular}")
    ruta = B.ruta_salida(f'lote1_{ENTORNO}_{pasada}', 'csv')
    B.escribir_csv(ruta, salida, COLUMNAS)
    log.info(f"CSV: {ruta}")


if __name__ == '__main__':
    main()
