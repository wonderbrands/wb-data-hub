# Ventana de reapertura de un mes (MeLi) — runbook

Probado con septiembre (30-nov) y agosto (9-dic). Un mes toma entre 2.5 y 6 horas. Finanzas abre la excepción al
candado "para todos" con fecha = último día del mes ANTERIOR al que se reabre (julio: 30-jun; junio: 31-may).

Todos los comandos se corren desde `test/financial/...` del repo con `CANDADO_EXCEPCION=true` (los scripts leen la
excepción vigente de Odoo; sin la variable siguen con el candado general). `$py` = `.venv\Scripts\python.exe`.
Ejemplo para **julio** (`MES=2026-07`, `DESDE=2026-07-01`, `HASTA=2026-07-31`).

**Orden** (no correr dos pasos a la vez; dejar libre la cadena de MeLi de las 18:00 y de medianoche):

1. **Traslado** a MELI/MLNC (`credit_note_refund_processes/mercadolibre`), 6 líneas, corte 1 h antes de que venza la excepción:
   `LOCAL_ODOO=prod DRY_RUN=false CONFIRMAR_PROD=TRASLADAR CANDADO_EXCEPCION=true FROM_JOURNALS=INV,DEV,BON DATE_FROM=… DATE_TO=… SERIES=MELI,MELINC HASTA=HH:MM PART=i/6 $py traslado_diarios_terceros.py`
   Folios repetidos: entran como `serie-folio-AAAAMM` (OK de Finanzas, 9-dic). Un 502 detiene la línea sin dañar el
   documento: revisar que siga publicado y relanzar la línea.
2. **TOTAL_DIFF** del mes (`billing_processes/mercadolibre`): `DRY_RUN=false TARGET=prod TODAS=true DESDE=… HASTA=… $py reactivar_total_diff_envio.py`
   y después el 02 con `ONLY_ORDER_IDS` (envío, cupón del vendedor o ambos; lo que no cuadre regresa a TOTAL_DIFF).
3. **NC cargadas como factura** del mes: XML de ingreso de la API (`stream/order/{id}/xml?transaction_type=sale`) y
   `LOCAL_ODOO=prod CONFIRMAR_PROD=CORREGIR MODO=nc_como_factura CASES_FILE=… XML_DIR=… $py corregir_cfdi_factura.py`.
4. **NC** del mes: `RUN_MODE=pending ODOO_TARGET=prod RECONSULTA=true CANDADO_EXCEPCION=true NC_MONTH=MES MAX_NC_PER_RUN=500 $py 06_loader_ml_credit_notes.py`
   (repetir hasta que no tome NC). Cadenas de sustitución con XML intermedio: `CFDI_INTERMEDIOS_DIR=…`.
5. **Sustituciones (relación 04)** del mes: `MODO=lista DRY_RUN=false CONFIRMAR_PROD=SUSTITUIR CANDADO_EXCEPCION=true DESDE=… HASTA=… CASOS_FILE=<CSV de Finanzas> $py sustituciones_relacion04.py`
   (solo aplica si el SAT dice que la original está cancelada).
6. **Cobros**: el 03 (registra producto y envío) y el 04 con `CANDADO_EXCEPCION=true` sobre los PENDING/ERROR del mes.
7. **Revisión**: corrida en seco del traslado del mes (debe dar 0 por trasladar) y la alerta `alerta_excepciones_ml.py`.

Lo que no se resuelve en la ventana queda en la alerta diaria (`ml_alerta_excepciones_flow`).
