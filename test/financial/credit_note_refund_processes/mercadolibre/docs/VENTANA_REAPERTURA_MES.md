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

## Cierre del 14–16 de diciembre (periodos abiertos completos)

Con el candado en 31-mar no hace falta `CANDADO_EXCEPCION`. Lo que se agregó en este cierre:

- **Pares de órdenes canceladas** (`pares_canceladas_ml.py`): el 01 solo mina órdenes pagadas; una orden que MeLi
  canceló después quedaba sin su factura ni su NC. El script consulta la factura (`resale` / `sale`) y la NC
  (`resale_devolution` / `devolution`) de las canceladas sin factura cargada:
  `PAR` (factura + NC que la relaciona), `FACTURA_VIGENTE` (factura sin NC, vigente ante el SAT), `ONLY_NC_IN_ML`
  (a la alerta), `CANCELADA_SAT` y `CANCELADA_SIN_CFDI` (se vuelven a consultar cada 7 días hasta los 45).
  - Histórico: `ESTADO_CARGA=PAR_PENDIENTE` deja factura y NC en espera; `LIBERAR=N` las pasa a PENDING en bloques
    que el 02 (`ONLY_ORDER_IDS`) y el 06 cargan **entre cadenas de Kestra** (00/06/12/18 para el 02; el 06 de Kestra
    corre tras los cobros de las 23:00).
  - Diario: `ml_pares_canceladas_flow` (10:30, `DIAS=60`, `ESTADO_CARGA=PENDING`); no toca Odoo.
- **Envío acordado dentro de la factura de MeLi** (`billing_processes/mercadolibre/envio_en_factura_meli.py`, una vez):
  quita la C-ENVIO de la factura de MeLi (borrador, mismo costo, `move_reverse_cancel`), el 07 timbra el envío y se
  vuelven a conciliar los cobros. Usado en las 28 de junio.
- **02:** las líneas ya facturadas (`qty_invoiced`) no se vuelven a facturar (C-ENVIO en factura global); el envío se
  reconoce por producto, no por nombre ("Envio Gratis"); el cupón del vendedor se suma por carrito (`pack_id`).
- **04:** los cobros en `INVOICE_MISSING` se reintentan 200 días (`MISSING_RETRY_DAYS`): entran solos cuando llega
  la factura (TOTAL_DIFF corregido, par cargado). Sin SO en la tabla de facturas, busca la factura por UUID.
- **06 y sustituciones:** tolerancia de centavos $0.15 (`CENTS_TOLERANCE`) también en la sustitución.
- **CFDI duplicado de MeLi** (fila 10): dos CFDI de la misma orden en el mismo segundo; uno cancelado ante el SAT y el
  otro vigente. Si la NC relaciona el vigente y no está en Odoo: se carga el vigente como factura de la orden (XML del
  SAT en `xml_data`, status PENDING, 02) y el 06 registra la NC normal. No es refactura.

### Nombres que Odoo no deja publicar (15-dic)

Odoo 18 deduce año y mes del nombre del asiento (`sequence.mixin`) y rechaza publicar si no coinciden con la fecha
("La Date ingresada no coincide con la secuencia de número existente"). También rechaza publicar un nombre repetido
en el diario, aunque deja crear el borrador.

- **Traslado:** cuando el serie-folio ya existe, el sufijo `serie-folio-AAAAMM` fallaba con folios cortos
  (MELI-13-202606 se lee como 2013, MELI-1907-202606 como jul-2019). Ahora `nombre_fecha_ok()` replica la deducción
  de Odoo: folio de 1-2 dígitos va a 3 (MELI-013-202606) y, si aun así no cuadra, `serie-AAAAMM-folio`
  (MELI-202606-1907). Los 6 documentos que quedaron en borrador se completaron a mano (nombre, `action_post` con
  `move_reverse_cancel`, conciliación del cobro anterior por `ref` = nombre INV original).
- **06 (NC):** MeLi repite folios de NC (MELINC-43 de junio y de noviembre). Con `NC_NAME_FROM_CFDI` el borrador
  quedaba con el nombre repetido y fallaba al publicar ("Another entry with the same name"). `nombre_nc_libre()` lo
  detecta antes de publicar y usa `serie-AAAAMM-folio` (MELINC-202606-43). Los borradores se retoman solos al volver
  a PENDING.
- **02 (facturas):** el sufijo de folio repetido pasa de `serie-folio-AAAAMM` a `serie-AAAAMM-folio`. Con el
  anterior, un solo nombre mal leído (MELI-23-202606) hacía fallar el `action_post` del lote completo y las 40
  quedaban en PROCESSING. Los 64 borradores con el formato viejo se renombraron el 15-dic.
- **Borradores viejos del traslado:** 12 facturas de oct–nov quedaron en borrador por traslados fallidos del 1 al
  6-dic (5 sin costo). Se completaron con `rescate3.py` (scratchpad): costo desde la capa de valuación de la salida
  (cuadra con el costo de las 7 que lo conservaban), publicar con `move_reverse_cancel`, conciliar 205.06.003 con
  la salida y 105.01.004 con el cobro (`ref` = nombre INV original). Revisión rápida: borradores en los diarios
  227/230 que no sean del día.
