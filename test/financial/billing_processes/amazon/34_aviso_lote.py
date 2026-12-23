"""
34_aviso_lote.py -- Aviso a Finanzas al terminar un lote del barrido historico
de Amazon: un HTML para el correo y un CSV con una fila por orden (que se hizo,
que quedo pendiente y el saldo pendiente).

Solo lee los CSV que dejaron los scripts del lote (barrido_dic/). No lee Odoo
ni MySQL: el aviso dice lo que registraron las corridas. Para el estado vivo,
volver a correr la pasada de confirmacion/verificacion del lote antes de esto.

  --lote 1   31 (simulacion, aplicar, confirmar) y 35 (aplicar, verificar)
  --lote 2   32 (simulacion, aplicar), 37 (AB en diciembre) y 38 (NC de Business)
  --lote 3   33 (cancelar, facturas), 39 (global B) y 40 (timbre de las globales)

Se toma, por documento, la fila mas reciente de cada tipo de corrida.

Uso:
    $env:AMZ_ENTORNO = 'prod'
    & $py 34_aviso_lote.py --lote 1

Salida: finanzas_9dic/aviso_lote<N>_<entorno>_AAAAMMDD.html y .csv (no versionar
el CSV: trae datos de produccion).
"""
import os
import sys
import html
import logging
from collections import Counter

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('34_aviso')

_dir = os.path.dirname(os.path.abspath(__file__))
if _dir not in sys.path:
    sys.path.append(_dir)

from _amz_common import ENTORNO  # noqa: E402
import _barrido_dic as B  # noqa: E402

LOTE = sys.argv[sys.argv.index('--lote') + 1] if '--lote' in sys.argv else None
DESTINO = os.path.join(_dir, 'finanzas_9dic')
COLUMNAS = ['orden_amazon', 'so', 'documento', 'accion', 'estado', 'que_se_hizo', 'pendiente',
            'importe', 'saldo_pendiente', 'documento_resultante', 'ab_importados', 'suma_ab',
            'total_so', 'facturado_so', 'dif_ab_vs_facturado', 'conciliado_nc_ab', 'residuo_nc_ab',
            'fecha', 'notas', 'uuid_global']


# Resultados de 31 que no son una ejecucion (la fila quedo fuera de la corrida).
NO_EJECUTADAS = ('FUERA_DE_SOLO', 'FUERA_DEL_LIMITE', 'NO_SE_TOCA', 'SE_SOLICITARIA', '')


def ultimas(prefijo, clave='documento', solo_ejecutadas=False):
    """{clave: fila} con la fila mas reciente de todos los CSV del prefijo."""
    filas = {}
    for ruta in B.archivos_salida(prefijo, 'csv'):
        for r in B.leer_csv(ruta):
            if solo_ejecutadas and (r.get('resultado') or '') in NO_EJECUTADAS:
                continue
            filas[r.get(clave) or r.get('orden_amazon')] = r
    return filas


def combinar(prefijo_sim, prefijo_apl, clave, rango):
    """{clave: fila} de un script corrido en varias tandas (--solo, --tipo, pasada final).
    De las corridas con --aplicar gana el resultado de mas rango, de cualquier corrida: una
    pasada posterior ve la SO ya facturada (o el documento ya cancelado) y lo reporta
    distinto. Entre iguales, la mas reciente. CAMBIO_DESDE_LA_SIMULACION quiere decir que
    la fila no estaba en la lista de la simulacion y --aplicar no la evaluo: queda la
    simulacion. Sin corrida de --aplicar, la simulacion mas reciente."""
    sim, apl = {}, {}
    for ruta in B.archivos_salida(prefijo_sim, 'csv'):
        for r in B.leer_csv(ruta):
            sim[clave(r)] = r
    for ruta in B.archivos_salida(prefijo_apl, 'csv'):
        for r in B.leer_csv(ruta):
            k = clave(r)
            if k not in apl or rango.get(r.get('resultado'), 0) >= rango.get(apl[k].get('resultado'), 0):
                apl[k] = r
    salida = dict(sim)
    for k, r in apl.items():
        if (r.get('motivo') or '').startswith('CAMBIO_DESDE_LA_SIMULACION') and k in sim:
            continue
        salida[k] = r
    return salida


RANGO_FACTURA = {'FACTURADA': 2, 'YA_FACTURADA': 1}
RANGO_CANCELA = {'CANCELADO': 2, 'YA_CANCELADO': 1}


# =============================================================================
# LOTE 1
# =============================================================================

ESTADO_L1 = {
    'CANCELADA': ('Cancelada en Odoo y ante el SAT (motivo 02)', ''),
    'YA_CANCELADA': ('Ya estaba cancelada', ''),
    'CANCELACION_SOLICITADA': ('Cancelacion solicitada', 'Confirmacion del SAT'),
    'YA_SOLICITADA': ('Cancelacion solicitada', 'Confirmacion del SAT'),
    'ESPERA_ACEPTACION': ('Cancelacion solicitada', 'Aceptacion del receptor (nominativa > $1,000)'),
    'EN_PROCESO_SAT': ('Cancelacion solicitada', 'Respuesta del SAT'),
    'RECHAZADA': ('El receptor rechazo la cancelacion', 'Decision de Finanzas'),
    'CANCELADA_SAT_ASIENTO_VIVO': ('Cancelada ante el SAT; el asiento sigue vivo', 'Cancelar el asiento en Odoo'),
}


def lote1():
    sim = ultimas(f'lote1_{ENTORNO}_simulacion')
    apl = ultimas(f'lote1_{ENTORNO}_aplicar', solo_ejecutadas=True)
    conf = ultimas(f'lote1_{ENTORNO}_confirmar', solo_ejecutadas=True)
    ab = {}
    for pref in (f'lote1_ab_{ENTORNO}_aplicar', f'lote1_ab_{ENTORNO}_verificar'):
        for ruta in B.archivos_salida(pref, 'csv'):
            for r in B.leer_csv(ruta):
                ab.setdefault(r['orden_amazon'], {})[r['ab']] = r
    if not sim:
        sys.exit(f"No hay lote1_{ENTORNO}_simulacion_*.csv")
    salida = []
    for doc, s in sorted(sim.items(), key=lambda x: x[1]['orden_amazon']):
        r = conf.get(doc) or apl.get(doc) or s
        importe = B.a_num(r.get('doc_total') or s.get('doc_total'))
        fila = {'orden_amazon': s['orden_amazon'], 'so': s['so'], 'documento': doc, 'accion': s['accion'],
                'importe': importe, 'fecha': r.get('doc_fecha') or s.get('doc_fecha'), 'notas': ''}
        estado_rev = s['estado_revalidacion']
        if estado_rev not in ('OK', 'INVERTIDA'):
            fila.update(estado=estado_rev, que_se_hizo='No se toco',
                        pendiente='' if estado_rev in ('SIN_CAMBIO', 'EXCLUIDA') else 'Revisar',
                        saldo_pendiente=0.0 if estado_rev in ('SIN_CAMBIO', 'EXCLUIDA') else importe,
                        notas=s['motivo_revalidacion'])
            salida.append(fila)
            continue
        resultado = r.get('resultado') if doc in conf or doc in apl else 'NO_EJECUTADA'
        hecho, falta = ESTADO_L1.get(resultado, ('No se ejecuto', 'Ejecutar'))
        if resultado == 'REVISAR':
            hecho, falta = 'No se ejecuto', f"Revisar: {(r.get('detalle') or '')[:120]}"
        elif resultado == 'ERROR':
            hecho, falta = 'Error al ejecutar', f"Revisar: {(r.get('detalle') or '')[:120]}"
        if r.get('cobro_movido'):
            hecho += f"; cobro movido a {r['sobreviviente']}"
        if r.get('nc_canceladas'):
            hecho += f"; NC sin timbre cancelada en Odoo: {r['nc_canceladas']}"
        # CFDI de Amazon (AB) que sobrevive.
        abs_ = [a.strip() for a in (s.get('vincular_cfdi_amazon') or '').split(',') if a.strip()]
        resultante = r.get('sobreviviente') or ''
        if abs_:
            reg = ab.get(s['orden_amazon'], {})
            hechos = [a for a in abs_ if (reg.get(a) or {}).get('resultado', '').startswith('REGISTRADO')]
            if hechos:
                hecho += f"; CFDI de Amazon registrado: {', '.join(hechos)}"
                # Jero, 11-dic: los AB importados y su suma contra lo facturado en la SO.
                suma = round(sum(B.a_num(reg[a].get('total_odoo') or reg[a].get('ab_total')) for a in hechos), 2)
                ult = reg[hechos[-1]]
                fact = B.a_num(ult.get('facturado_so')) if ult.get('facturado_so') not in (None, '') else None
                fila.update(ab_importados=', '.join(f"{a} ({reg[a].get('factura_odoo') or a})" for a in hechos),
                            suma_ab=suma, total_so=ult.get('total_so') or '',
                            facturado_so=fact if fact is not None else '',
                            dif_ab_vs_facturado=round(suma - fact, 2) if fact is not None else '')
            faltan = [a for a in abs_ if a not in hechos]
            if faltan and falta == '':
                falta = f"Registrar en Odoo el CFDI de Amazon {', '.join(faltan)}"
        terminado = resultado in ('CANCELADA', 'YA_CANCELADA') and not falta
        fila.update(estado=resultado or '', que_se_hizo=hecho, pendiente=falta,
                    saldo_pendiente=0.0 if terminado else importe, documento_resultante=resultante,
                    notas=r.get('detalle') or '')
        salida.append(fila)
    return salida


# =============================================================================
# LOTE 2
# =============================================================================

def lote2():
    sim = {}
    for ruta in B.archivos_salida(f'lote2_{ENTORNO}_simulacion', 'csv'):
        for r in B.leer_csv(ruta):
            sim[(r['documento'], r['orden_amazon'])] = r
    apl = {}
    for ruta in B.archivos_salida(f'lote2_{ENTORNO}_aplicar', 'csv'):
        for r in B.leer_csv(ruta):
            apl[(r['documento'], r['orden_amazon'])] = r
    if not sim:
        sys.exit(f"No hay lote2_{ENTORNO}_simulacion_*.csv")
    ab = {}
    for pref in (f'lote2_ab_{ENTORNO}_simulacion', f'lote2_ab_{ENTORNO}_aplicar',
                 f'lote2_ab_{ENTORNO}_conciliar'):
        for ruta in B.archivos_salida(pref, 'csv'):
            for r in B.leer_csv(ruta):
                ab.setdefault(r['orden_amazon'], {})[r['ab']] = r
    bus = {}
    for pref in (f'lote2_business_{ENTORNO}_simulacion', f'lote2_business_{ENTORNO}_aplicar'):
        for ruta in B.archivos_salida(pref, 'csv'):
            for r in B.leer_csv(ruta):
                if not (r.get('order_id') or '').startswith('PRUEBA'):
                    bus[r['factura_esperada']] = r
    salida = []
    for k, s in sorted(sim.items(), key=lambda x: (x[0][0], x[0][1])):
        r = apl.get(k, s)
        importe = B.a_num(s['importe'])
        hecha = r['estado'] in ('CREADA', 'ADOPTADA')
        hecho = (f"NC {r['nc']} de {k[0]} por {importe:,.2f} ({s['cuenta']}); "
                 f"conciliada: {r.get('conciliada') or '-'}; timbre: {r.get('timbre') or '-'}") if hecha \
            else ('No se toco' if r['estado'] in ('EXCLUIDA',) else 'No se emitio')
        falta = ''
        if not hecha and r['estado'] != 'EXCLUIDA':
            falta = r.get('motivo') or 'Ejecutar'
        elif hecha and (r.get('timbre') or '').startswith('FALLIDO'):
            falta = 'Timbrar la NC'
        # CFDI de Amazon (AB) de la orden duplicada, registrado en diciembre por 37.
        resultante = r.get('nc') or ''
        abs_ = ab.get(k[1], {})
        extra = {}
        if abs_:
            hechos = [f"{a} ({x.get('factura_odoo')})" for a, x in sorted(abs_.items())
                      if x.get('resultado') in ('REGISTRADO', 'YA_REGISTRADO')
                      or x.get('revision') == 'YA_REGISTRADO']
            faltan = [(a, x) for a, x in sorted(abs_.items())
                      if not (x.get('resultado') in ('REGISTRADO', 'YA_REGISTRADO')
                              or x.get('revision') == 'YA_REGISTRADO')]
            if hechos:
                hecho += f"; CFDI de Amazon registrado en diciembre: {', '.join(hechos)}"
                resultante += ''.join(f", {h}" for h in hechos)
                regs = [x for a, x in sorted(abs_.items()) if f"{a} ({x.get('factura_odoo')})" in hechos]
                extra['ab_importados'] = ', '.join(hechos)
                extra['suma_ab'] = round(sum(B.a_num(x.get('total_odoo') or x.get('ab_total')) for x in regs), 2)
                # Odoo 15 (14-dic): la NC contra el AB en la 105.01.006; el residuo va al ajuste de CxC.
                if any(x.get('conciliacion') for x in regs):
                    extra['conciliado_nc_ab'] = round(sum(B.a_num(x.get('conciliado')) for x in regs), 2)
                    extra['residuo_nc_ab'] = regs[-1].get('residuo_orden') or ''
                    malas = sorted({x['conciliacion'] for x in regs
                                    if x.get('conciliacion') not in ('CONCILIADA', 'YA_CONCILIADA')})
                    hecho += f"; conciliado contra la NC: {extra['conciliado_nc_ab']:,.2f}"
                    if malas and not falta:
                        falta = f"Conciliar la NC contra el AB ({'; '.join(malas)[:160]})"
                elif s.get('doc_odoo') == '15':
                    if not falta:
                        falta = 'Conciliar la NC contra el AB (37 --conciliar)'
            if faltan and not falta:
                motivos = {x.get('motivo') for _, x in faltan if x.get('motivo')}
                falta = (f"Registrar el CFDI de Amazon {', '.join(a for a, _ in faltan)}"
                         + (f" ({'; '.join(sorted(motivos))[:160]})" if motivos else ''))
        salida.append({'orden_amazon': k[1], 'so': s['so'], 'documento': k[0],
                       'accion': 'NC_GLOBAL' if s['grupo'] == 'global' else 'NC_INDIVIDUAL',
                       'estado': r['estado'], 'que_se_hizo': hecho, 'pendiente': falta, 'importe': importe,
                       'saldo_pendiente': 0.0 if (hecha and not falta) or r['estado'] == 'EXCLUIDA' else importe,
                       'documento_resultante': resultante, 'fecha': r.get('nc_fecha') or '',
                       'notas': r.get('notas') or '', **extra})

    # NC de Somos Reyes de las Business con reembolso total (38).
    for f in bus.values():
        emitida = f.get('resultado') == 'EMITIDA'
        importe = B.a_num(f.get('nc_total') or f.get('reembolso_amazon'))
        salida.append({'orden_amazon': f['order_id'], 'so': f['so'], 'documento': f['factura_esperada'],
                       'accion': f"NC_BUSINESS_{f.get('tipo')}", 'estado': f.get('estado'),
                       'que_se_hizo': (f"NC {f['nc']} por {importe:,.2f}; costo: {f.get('costo')}; "
                                       f"timbre: {f.get('timbre')}") if emitida else 'No se emitio',
                       'pendiente': '' if emitida and f.get('timbre') != 'FALLIDO'
                       else (f.get('causa') or 'Ejecutar'),
                       'importe': importe,
                       'saldo_pendiente': 0.0 if emitida and f.get('timbre') != 'FALLIDO' else importe,
                       'documento_resultante': f.get('nc') or '', 'fecha': f.get('fecha') or '',
                       'notas': f.get('so_ligada') or ''})
    return salida


# =============================================================================
# LOTE 3
# =============================================================================

def lote3():
    """Una fila por SO: global A (33: documento sin timbre cancelado y factura de
    diciembre) y global B (39: lo cobrado y nunca facturado), con su timbre (40)."""
    canc = combinar(f'lote3_cancelar_{ENTORNO}_simulacion', f'lote3_cancelar_{ENTORNO}_aplicar',
                    lambda r: r.get('documento') or r.get('orden_amazon'), RANGO_CANCELA)
    fa = combinar(f'lote3_facturas_{ENTORNO}_simulacion', f'lote3_facturas_{ENTORNO}_aplicar',
                  lambda r: r.get('so') or r.get('orden_amazon'), RANGO_FACTURA)
    fb = combinar(f'lote3_global_b_{ENTORNO}_simulacion', f'lote3_global_b_{ENTORNO}_aplicar',
                  lambda r: (r['so'] or r['orden_amazon'], r['tipo']), RANGO_FACTURA)
    # Timbre por factura: TIMBRADA_EN_GLOBAL de cualquier corrida de 40 (la global B se timbro
    # en partes y la primera corrida fallo); si no, la mas reciente.
    timbre = {}
    for g in ('A', 'B'):
        for ruta in B.archivos_salida(f'lote3_global{g}_{ENTORNO}_aplicar', 'csv'):
            for r in B.leer_csv(ruta):
                if (r.get('resultado') == 'TIMBRADA_EN_GLOBAL'
                        or (timbre.get(r['factura']) or {}).get('resultado') != 'TIMBRADA_EN_GLOBAL'):
                    timbre[r['factura']] = r
    if not fa and not fb:
        sys.exit(f"No hay CSV de 33 --fase facturas ni de 39 en {ENTORNO}")

    salida = []
    for nombre, c in sorted(canc.items()):
        if nombre.startswith('RINV'):
            hecha = c.get('resultado') in ('CANCELADO', 'YA_CANCELADO')
            salida.append({'orden_amazon': '', 'so': '', 'documento': nombre, 'accion': 'CANCELAR_NC',
                           'estado': c.get('resultado'), 'importe': B.a_num(c.get('total')),
                           'que_se_hizo': ('NC sin timbre cancelada en Odoo (33, lote 3)' if c.get('resultado') == 'CANCELADO'
                                           else 'Ya estaba cancelada en Odoo' if hecha else 'No se toco'),
                           'pendiente': '' if hecha else (c.get('motivo') or 'Cancelar en Odoo'),
                           'saldo_pendiente': 0.0, 'documento_resultante': '', 'fecha': '', 'notas': ''})

    def con_timbre(fila, factura, g):
        t = timbre.get(factura) or {}
        if t.get('resultado') == 'TIMBRADA_EN_GLOBAL':
            doc = f"documento {t.get('documento_global')}, " if t.get('documento_global') else ''
            fila['que_se_hizo'] += f"; timbrada en la global {g} ({doc}UUID {t.get('uuid')})"
            fila['uuid_global'] = t.get('uuid') or ''
            return True
        if not fila['pendiente']:
            fila['pendiente'] = f"Timbrar en la global {g}" + (
                f" ({t.get('resultado')})" if t.get('resultado') else '')
        return False

    for so, r in sorted(fa.items()):
        doc = r.get('documento') or ''
        c = canc.get(doc) or {}
        importe = B.a_num(r.get('total'))
        fila = {'orden_amazon': r.get('orden_amazon'), 'so': so, 'documento': doc, 'accion': 'GLOBAL_A',
                'estado': r.get('resultado'), 'importe': importe, 'documento_resultante': r.get('factura') or '',
                'fecha': '', 'notas': ' | '.join(x for x in (r.get('costo_conciliado'), r.get('cobro')) if x)}
        hecho = (f"{doc} cancelado en Odoo (no tenia timbre)" if c.get('resultado') in ('CANCELADO', 'YA_CANCELADO')
                 else f"{doc} sigue vivo")
        cobro = r.get('cobro') or ''
        if cobro.startswith('COBRO_MOVIDO'):
            hecho += f"; su cobro de Amazon paso a la factura de diciembre ({cobro})"
        if r.get('resultado') == 'FACTURADA':
            fila.update(que_se_hizo=f"{hecho}; factura de diciembre {r.get('factura')} con el mismo costo",
                        pendiente=cobro if 'COBRO_PENDIENTE' in cobro else '')
            ok = con_timbre(fila, r.get('factura'), 'A')
        elif r.get('resultado') == 'YA_FACTURADA':
            fila.update(que_se_hizo=f"{hecho}; la SO ya tenia otra factura: {r.get('motivo')}", pendiente='')
            ok = True
        else:
            fila.update(que_se_hizo=hecho, pendiente=r.get('motivo') or 'Facturar en diciembre')
            ok = False
        fila['saldo_pendiente'] = 0.0 if ok else importe
        salida.append(fila)

    for (so, tipo), r in sorted(fb.items()):
        importe = B.a_num(r.get('importe'))
        fila = {'orden_amazon': r.get('orden_amazon'), 'so': r.get('so'), 'documento': r.get('docs_base') or '',
                'accion': f"GLOBAL_B_{tipo}", 'estado': r.get('resultado'), 'importe': importe,
                'documento_resultante': r.get('factura') or '', 'fecha': '',
                'notas': ' | '.join(x for x in (r.get('motivo_base'), r.get('costo_modo'),
                                                r.get('costo_conciliado'), r.get('notas')) if x)}
        res = r.get('resultado')
        if res == 'FACTURADA':
            fila.update(que_se_hizo=f"Factura de diciembre {r.get('factura')} por lo cobrado", pendiente='')
            ok = con_timbre(fila, r.get('factura'), 'B')
        elif res == 'EXCLUIDA':
            fila.update(que_se_hizo='No entra: cobro neto cero', pendiente='')
            ok = True
        elif res == 'YA_FACTURADA':
            fila.update(que_se_hizo=f"Ya estaba facturada: {r.get('motivo')}", pendiente='')
            ok = True
        elif res == 'ESPERA_SO_DE_YUJU':
            fila.update(que_se_hizo='No se facturo', pendiente='Que Yuju cree la SO')
            ok = False
        else:
            fila.update(que_se_hizo='No se facturo', pendiente=r.get('motivo') or 'Facturar en diciembre')
            ok = False
        fila['saldo_pendiente'] = 0.0 if ok else importe
        salida.append(fila)
    return salida + lote3_resto()


def lote3_resto():
    """Las SO de las globales canceladas fuera del grupo A (15-dic): AB de las
    Business (35 --lote3), NC huerfana y costo (41)."""
    resto = {}
    for pref in ('revision', 'costo'):
        for pas in ('simulacion', 'aplicar'):
            resto.update(ultimas(f'lote3_resto_{pref}_{ENTORNO}_{pas}', clave='so'))
    if not resto:
        return []
    ab = {}
    for pas in ('revision', 'aplicar', 'verificar'):
        for ruta in B.archivos_salida(f'lote3_ab_{ENTORNO}_{pas}', 'csv'):
            for r in B.leer_csv(ruta):
                ab.setdefault(r['so'], {})[r['ab']] = r
    nc = ultimas(f'lote3_resto_nc_{ENTORNO}_simulacion')
    nc.update(ultimas(f'lote3_resto_nc_{ENTORNO}_aplicar'))
    canc = ultimas(f'lote3_cancelar_{ENTORNO}_aplicar')
    nc_pendiente = {c.get('so'): n for n, c in nc.items() if c.get('resultado') not in ('CANCELADA', 'YA_CANCELADA')}
    salida = []
    for nombre, c in sorted(nc.items()):
        hecha = c.get('resultado') in ('CANCELADA', 'YA_CANCELADA')
        salida.append({'orden_amazon': '', 'so': c.get('so'), 'documento': nombre, 'accion': 'CANCELAR_NC',
                       'estado': c.get('resultado'), 'importe': B.a_num(c.get('total')),
                       'que_se_hizo': ('NC sin timbre cancelada en Odoo: revertia la parte de la SO en su global '
                                       'cancelada') if hecha else 'No se toco',
                       'pendiente': '' if hecha else (c.get('motivo') or 'Cancelar en Odoo'),
                       'saldo_pendiente': 0.0, 'documento_resultante': '', 'fecha': '', 'notas': ''})
    costo_hecho = ('ASENTADO', 'CONCILIADO', 'YA_EXISTIA_ASENTADO', 'NADA')
    for so, r in sorted(resto.items()):
        grupo, res = r.get('grupo'), r.get('resultado') or ''
        costo_ok = all(x.split(' ')[0] in costo_hecho for x in res.split(' + ') if x)
        costo = f"costo: {res}" + (f" {r.get('asiento')}" if r.get('asiento') else '')
        fila = {'orden_amazon': r.get('orden_amazon'), 'so': so, 'documento': r.get('globales'),
                'estado': res, 'importe': 0.0, 'documento_resultante': '', 'fecha': '',
                'notas': ' | '.join(x for x in (costo, r.get('motivo')) if x)}
        globales = [g.strip() for g in (r.get('globales') or '').split(',') if g.strip()]
        vivas = [g for g in globales if (canc.get(g) or {}).get('resultado') not in ('CANCELADO', 'YA_CANCELADO')]
        hecho = (f"{', '.join(vivas)} sigue vivo" if vivas
                 else f"{r.get('globales')} cancelada en Odoo (no tenia timbre)")
        if grupo == 'BUSINESS_AB':
            abs_so = ab.get(so) or {}
            reg = [a for a, x in abs_so.items() if x.get('resultado', '').startswith('REGISTRADO')
                   or x.get('revision') == 'YA_REGISTRADO']
            fila.update(accion='AB_DE_GLOBAL_CANCELADA', importe=sum(B.a_num(x.get('ab_total')) for x in abs_so.values()),
                        documento_resultante=', '.join(sorted(abs_so)))
            if reg:
                fila.update(que_se_hizo=f"{hecho}; Amazon ya la facturo: {', '.join(sorted(reg))} registrado en "
                                        f"Odoo (AMZB, fecha del CFDI); no lleva factura de diciembre",
                            pendiente='' if costo_ok else 'Conciliar el costo (41 --fase costo)')
            else:
                fila.update(que_se_hizo=hecho, pendiente=f"Registrar {', '.join(sorted(abs_so)) or 'su AB'} (35 --lote3)")
        elif grupo == 'REEMBOLSADA':
            fila.update(accion='SIN_VENTA_NETA',
                        que_se_hizo=f"{hecho}; reembolsada completa por Amazon: no lleva documento fiscal",
                        pendiente='' if costo_ok else 'Decidir el costo de la salida (501.01.001 o esperar el regreso)')
        else:
            pend = [f"Cancelar {nc_pendiente[so]} (41 --fase nc)"] if so in nc_pendiente else []
            if not costo_ok:
                pend.append('Decidir el costo de la linea sin cobro (41 --devueltas)'
                            if 'SIN_COBRO' in res or 'PENDIENTE_FINANZAS' in res else 'Conciliar el costo (41 --fase costo)')
            fila.update(accion='OTRA_FACTURA_VIVA',
                        que_se_hizo=f"{hecho}; la SO queda con {r.get('facturas_vivas') or 'su otra factura'}",
                        pendiente='; '.join(pend))
        fila['saldo_pendiente'] = 0.0
        salida.append(fila)
    return salida


# =============================================================================
# HTML
# =============================================================================

TITULOS = {'1': 'Lote 1: cancelacion de los CFDI sobrantes y registro del CFDI de Amazon',
           '2': 'Lote 2: notas de credito de diciembre',
           '3': 'Lote 3: globales de diciembre a publico en general'}


def html_aviso(lote, filas, ruta_csv):
    por_estado = Counter()
    importe = Counter()
    for f in filas:
        # Resumen por tipo: "Revisar: PERIODO_CERRADO: detalle" -> "Revisar: PERIODO_CERRADO".
        p = f['pendiente'] or '-'
        if p.count(':') >= 2:
            p = p[:p.find(':', p.find(':') + 1)]
        clave = (f['que_se_hizo'].split(';')[0], p)
        por_estado[clave] += 1
        importe[clave] += f['importe']
    renglones = ''.join(
        f"<tr><td>{html.escape(h)}</td><td>{html.escape(p)}</td><td style='text-align:right'>{n}</td>"
        f"<td style='text-align:right'>${importe[(h, p)]:,.2f}</td></tr>"
        for (h, p), n in sorted(por_estado.items(), key=lambda x: -x[1]))
    saldo = sum(f['saldo_pendiente'] for f in filas)
    hechas = sum(1 for f in filas if not f['pendiente'] and f['que_se_hizo'] not in ('No se toco',))
    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<title>Amazon · barrido · {TITULOS[lote]}</title>
<style>
 body {{ font-family: Calibri, Arial, sans-serif; font-size: 14px; color: #222; max-width: 860px; }}
 table {{ border-collapse: collapse; margin: 8px 0 14px; }}
 th, td {{ border: 1px solid #bbb; padding: 5px 9px; text-align: left; vertical-align: top; }}
 th {{ background: #f0f0f0; }}
</style></head><body>
<p><b>Asunto:</b> Amazon · barrido · {TITULOS[lote]}</p>
<p>Jero:</p>
<p>Terminamos el {TITULOS[lote].lower()}. Hay {len(filas):,} ordenes en el lote: {hechas:,} quedaron completas
y el saldo pendiente es de <b>${saldo:,.2f}</b>.</p>
<table><tr><th>Que se hizo</th><th>Que falta</th><th>Ordenes</th><th>Importe</th></tr>{renglones}</table>
<p>El detalle por orden esta en el CSV adjunto ({html.escape(os.path.basename(ruta_csv))}): que se hizo, que quedo
pendiente y el saldo de cada una.</p>
<p>Gracias,<br>Serch</p>
</body></html>"""


def main():
    if LOTE not in TITULOS:
        sys.exit("Uso: 34_aviso_lote.py --lote 1|2|3")
    filas = {'1': lote1, '2': lote2, '3': lote3}[LOTE]()
    fecha = B.hoy_cdmx().strftime('%Y%m%d')
    base = os.path.join(DESTINO, f'aviso_lote{LOTE}_{ENTORNO}_{fecha}')
    B.escribir_csv(base + '.csv', filas, COLUMNAS)
    with open(base + '.html', 'w', encoding='utf-8') as fh:
        fh.write(html_aviso(LOTE, filas, base + '.csv'))
    log.info(f"{len(filas)} ordenes; saldo pendiente ${sum(f['saldo_pendiente'] for f in filas):,.2f}")
    log.info(f"HTML: {base}.html")
    log.info(f"CSV:  {base}.csv")


if __name__ == '__main__':
    main()
