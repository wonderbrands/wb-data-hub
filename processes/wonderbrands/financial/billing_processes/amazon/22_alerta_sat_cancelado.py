"""
22_alerta_sat_cancelado.py -- Documentos de Odoo (toda la compania) con el CFDI
cancelado ante el SAT y el asiento todavia publicado.

El cron de Odoo que actualiza el estado SAT no cancela el asiento si el
periodo esta bloqueado (Jero, 17-nov-2026). 01 ya lo avisa por Slack en cada
corrida; Finanzas pidio recibirlo por correo (Jero, 26-nov: Carlos, Jero,
Luis y Rodrigo). Lo manda el flujo amz_alerta_sat_flow, L-V.

Solo lee Odoo. Deja en la carpeta actual, solo si hay documentos:
  sat_cancelado.csv     la lista completa (adjunto)
  email_body_sat.html   el cuerpo del correo

  $env:AMZ_ENTORNO='prod'; python 22_alerta_sat_cancelado.py
"""
import os
import csv
import html
import logging

from _amz_common import ENTORNO, OdooModelProxy, validar_entorno, a_float

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('22_alerta_sat_cancelado')

SALIDA = os.getenv('AMZ_SAT_SALIDA', '.')
TIPOS = {'out_invoice': 'Factura', 'out_refund': 'NC', 'entry': 'Pago / asiento',
         'in_invoice': 'Factura proveedor', 'in_refund': 'NC proveedor'}


def main():
    validar_entorno()
    odoo = OdooModelProxy(timeout=300)
    campos = odoo.execute_kw('account.move', 'fields_get', [['l10n_mx_edi_cfdi_sat_state']],
                             {'attributes': ['selection']})
    opciones = (campos.get('l10n_mx_edi_cfdi_sat_state') or {}).get('selection') or []
    clave = next((k for k, _ in opciones if str(k).startswith('cancel')), None)
    if not clave:
        raise Exception("l10n_mx_edi_cfdi_sat_state no tiene la opcion 'cancelado'.")
    docs = odoo.execute_kw(
        'account.move', 'search_read',
        [[('l10n_mx_edi_cfdi_sat_state', '=', clave), ('state', '=', 'posted')]],
        {'fields': ['name', 'move_type', 'date', 'amount_total', 'invoice_origin',
                    'team_id', 'l10n_mx_edi_cfdi_uuid'], 'order': 'date asc'})
    log.info(f"{ENTORNO}: {len(docs)} documento(s) con CFDI cancelado ante el SAT y asiento publicado.")
    if not docs:
        return 0

    filas = [{'documento': d['name'], 'tipo': TIPOS.get(d['move_type'], d['move_type']),
              'fecha': d['date'], 'total': round(a_float(d['amount_total']), 2),
              'origen': d['invoice_origin'] or '',
              'equipo': d['team_id'][1] if d['team_id'] else '',
              'uuid': d['l10n_mx_edi_cfdi_uuid'] or ''} for d in docs]
    with open(os.path.join(SALIDA, 'sat_cancelado.csv'), 'w', newline='', encoding='utf-8-sig') as fh:
        w = csv.DictWriter(fh, fieldnames=list(filas[0]))
        w.writeheader()
        w.writerows(filas)

    renglones = ''.join(
        f"<tr><td>{html.escape(f['documento'])}</td><td>{f['tipo']}</td><td>{f['fecha']}</td>"
        f"<td align='right'>${f['total']:,.2f}</td><td>{html.escape(f['origen'])}</td>"
        f"<td>{html.escape(f['equipo'])}</td></tr>" for f in filas[:60])
    cuerpo = f"""
<p>Documentos de Odoo con el <b>CFDI cancelado ante el SAT</b> y el <b>asiento todavía publicado</b>
(todas las áreas). El cron de Odoo no los cancela cuando el periodo está bloqueado: hay que cancelar el
asiento en Odoo.</p>
<p><b>{len(filas)} documento(s)</b> (lista completa en el adjunto).</p>
<table border="1" cellpadding="4" cellspacing="0" style="border-collapse:collapse;font-family:Arial;font-size:12px">
<tr style="background:#eee"><th>Documento</th><th>Tipo</th><th>Fecha</th><th>Total</th><th>Origen</th><th>Equipo</th></tr>
{renglones}
</table>
{'<p>(Se muestran 60; el resto está en el adjunto.)</p>' if len(filas) > 60 else ''}
<p>Saludos,<br><b>Data team</b></p>
"""
    with open(os.path.join(SALIDA, 'email_body_sat.html'), 'w', encoding='utf-8') as fh:
        fh.write(cuerpo)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
