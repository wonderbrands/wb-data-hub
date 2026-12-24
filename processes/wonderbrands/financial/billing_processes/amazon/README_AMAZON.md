# Amazon: facturación y cobros en Odoo 18

Contexto mínimo para operar el flujo y para construir el siguiente (notas de crédito).

**Estado (3-nov-2026):** en producción en Kestra. Facturación desde el 1-oct-2026 (Amazon salió del 1a1 ese día); octubre cerrado. Lo anterior a octubre no lo factura este flujo: ver *Fuera de alcance*.

## Scripts (`processes/.../amazon/`)

| Script | Qué hace |
|---|---|
| `_amz_common.py` | Configuración. `AMZ_ENTORNO=prod` → tablas `_prod`, Odoo de producción, timbrado. Cuentas, `OdooModelProxy` (solo reintenta lecturas). |
| `00_amz_precheck_prod.py` | Solo lectura: cuentas, diario, impuesto, C-ENVIO, tablas, token. Si falta algo, corta la corrida. |
| `01_amz_billing.py` | Facturación. **Miner** (Amazon → `mkp_billing_prod`) + **loader** (crea la factura en Odoo). |
| `02_miner_amz_payments.py` | Cobros liberados por settlement → `mkp_payments_prod`. |
| `03_loader_amz_payments.py` | Aplica los cobros a las facturas en Odoo. |
| `11_ajuste_cogs_205.py` | Cierre mensual de la 205.06.003 + `reporte_kits_<mes>.csv`. |

Las copias de trabajo y los scripts de un solo uso (saneamiento 12, centavos 13, reportes) viven en `test/financial/billing_processes/amazon/`. Todo cambio va en las dos copias.

## Flujos de Kestra (`flows/wonderbrands/financial/billing_processes/amazon/`)

| Flujo | Corre | Horario (CDMX) |
|---|---|---|
| `amz_billing_payments_flow` | 00 → 01 → 02 → 03 | 02:30 y 15:00 diario |
| `amz_cierre_mercFacNoEnv_flow` | 11 + correo de kits | día 2, 09:00 |
| `amz_alerta_sin_so_flow` | 19: correo con las órdenes cobradas sin SO (2+ días) para darle seguimiento con Yuju | L–V 09:00 |
| `amz_alerta_sat_flow` | 22: correo a Finanzas con los documentos (toda la compañía) con CFDI cancelado ante el SAT y asiento publicado | L–V 08:30 |

`concurrency: FAIL` y sin retry: nunca dos corridas a la vez (incidente del 26-jul-2026, 549 dobles CFDI). Los horarios esquivan ML (00/06/12/18 h), el 1a1 (04:30 y 19:30) y el housekeeping (03:15). Una corrida manual larga que se traslape hace fallar la del cron.

El flujo clona la rama de `vars.branch` (`main`): lo que no esté en `main` no corre en producción.

## Fuentes (MySQL `somos_reyes`)

| Tabla | Uso |
|---|---|
| `amz_transactions` / `amz_transaction_items` | Venta e importes por pieza. `description='Order Payment'`. Viene del ETL de Amazon, que no está en este repo. |
| `amz_b2b_invoices` | CFDI que emitió Amazon Business (`receipt_type` I = ingreso, E = egreso). |
| `amazon_orders` | `IsBusinessOrder`, `OrderTotal`, `PurchaseDate`. **N filas por orden**: siempre agrupar. |
| `amz_settlement_report` | `deposit_date` por settlement. |
| `odoo_master_txns_c` | Puente `order_id` de Amazon → SO de Odoo. Las SO las crea Yuju; nunca nosotros. |

**Deduplicación:** una pieza (`shipment_id`) aparece como `DEFERRED` y luego `RELEASED`/`DEFERRED_RELEASED`, a veces con la misma `posted_date`. Manda la fila liberada más reciente; la `DEFERRED` solo cuenta si la pieza no tiene liberada. `amazon_fees` ya incluye `amazon_for_all_fee` y `shipping_hb`.

## Facturación (01)

**Miner.** Lee desde el día 1 del mes anterior (`start_date` vacío) y siembra una fila por orden:
- **B2B (Amazon Business):** una orden es Business si tiene `IsBusinessOrder` o si Amazon ya emitió su CFDI. **Las Business las factura solo Amazon.**
  - Con CFDI: se replica en Odoo con su UUID, receptor, uso, forma de pago y fecha. **No se timbra**, porque Amazon no da el XML. Desde el 27-nov Amazon factura todas las Business: si el cliente no pidió factura, su CFDI viene a RFC genérico (XAXX010101000) y se registra al cliente Público en General (13436), igual en AMZB.
  - Varios CFDI por orden: uno por envío, emparejados por importe. Si Amazon pagó una promoción proporcional (CFDI = 85 % del envío, AB-1275/1277), se emparejan con el envío escalado por la proporción total.
  - Sin CFDI: `B2B_SIN_CFDI`. No se factura; en cuanto Amazon emita el CFDI, se vincula.
- **B2C:** lo timbramos nosotros a público general (partner 13436). Antes espera **6 días de gracia desde la compra** (`PurchaseDate`) por si el cliente autofactura, y la orden tiene que estar cobrada.

**Cierre de mes (días ≤ `dias_cierre_mes`, default 1).** La venta de un mes anterior (por `date_order` de la SO en CDMX) sale con **fecha del último día de ese mes, a las 23:59:59**:
- sin periodo de gracia;
- incluye las órdenes que Amazon cobró y aún no liberó (`DEFERRED`).

Una corrida que arranca en cierre termina en cierre, aunque pase la medianoche (`HOY_CORRIDA`). Si ya no alcanza a timbrar dentro de las 72 h del SAT, no crea la factura (`FUERA_72H`) y la deja pendiente; la siguiente corrida la emite con fecha del día y avisa por Slack.

**Sin SO.** Una orden cobrada que no tiene SO en Odoo se siembra como `NO_SO_IN_ODOO` y se avisa por Slack (la SO la crea Yuju, nunca el flujo). En cuanto la SO aparece, el miner la pasa a pendiente y se factura.

**Loader.** Al arrancar:
- **Alerta de compañía:** avisa por Slack de todo documento en Odoo (cualquier equipo; facturas, NC y pagos) con el CFDI cancelado ante el SAT y el asiento publicado. El cron de Odoo no los cancela si el periodo está bloqueado. Solo avisa.
- **`B2B_FACTURADA_PG`:** regresa todas, de cualquier mes, a `PENDING_B2B_LINK`. Si Finanzas ya canceló la factura a público general, se vincula el CFDI de Amazon; si sigue viva, vuelve a `B2B_FACTURADA_PG`.
- **Facturas canceladas sin reemplazo:** busca las facturas canceladas en los últimos `AMZ_REABRIR_DIAS` días (30). Si la SO ya no tiene ninguna factura viva, la fila (`ODOO_INVOICED` / `ALREADY_ODOO_INVOICED`) vuelve a pendiente:
  - B2B → se vincula el CFDI de Amazon;
  - Business sin CFDI → `B2B_SIN_CFDI`;
  - B2C → se reemite **con relación de sustitución (04)** con la cancelada (`AMZ_SUSTITUCION=1`).
- **Marca Business en la SO** (24-nov, para el portal de autofacturación): pone `sale.order.is_amazon_business = True` en las SO cuya orden tiene `IsBusinessOrder = 1` en `amazon_orders` (compras de los últimos `AMZ_MARCA_BUSINESS_DIAS` días, 45). Solo pone True. Si el campo no existe en Odoo, no hace nada.

Luego, por orden, con candado `PROCESSING`:
1. Toda venta que Amazon cobró se factura: la SO en borrador se confirma y la SO cancelada se factura igual (su NC sale por devoluciones).
2. Revalida en Odoo justo antes de crear (fail-closed). Una SO con factura viva, incluida una global, no se refactura.
3. Valida contra Amazon (±$1.00) antes de crear. Si no cuadra → `TOTAL_DIFF`. Si `amazon_orders` no trae lo que pagó el cliente (la orden se guardó en Pending), se pregunta a la API (`getOrder`, solo si ya está Shipped).
4. **Envío:** Yuju no pone C-ENVIO en la SO. Se agrega a la factura solo si lo confirma el settlement, el depósito o la API. Si la factura ya existía sin envío, se emite otra aparte: `AUTOINV:<SO>:ENVIO`. **En Business** se agrega si viene en las transacciones y con él la factura queda igual al CFDI de Amazon (SO10393600).
5. **Promoción pagada por Amazon:** la B2C se factura por lo que pagó el comprador; el excedente lo asienta 03.
5b. **Liberación parcial** (24-nov): la SO coincide con lo que pagó el cliente pero Amazon solo liberó parte de las piezas → `LIBERACION_PARCIAL`, se reevalúa cada corrida y se factura cuando Amazon libera todo. En el cierre de mes la venta del mes anterior se factura por lo que pagó el cliente, con fecha del último día.
6. **Kits:** en SO cancelada, la línea se crea sin liga a la SO (para que tome costo) y se religa después de publicar.
7. **Centavo:** en B2B se ajusta la línea de IVA al CFDI de Amazon. **En B2C nunca**: el PAC lo rechaza (CFDI40119). Ese centavo lo salda 03.
7b. **UUID y CxC confirmados leyendo** (27-nov): si el write del UUID de Amazon o de la CxC no quedó (502 de Odoo, INV/2026/286552), se reintenta una vez; si sigue sin quedar, el borrador se borra y la orden vuelve a pendiente. Nunca se publica una B2B sin UUID.
8. Publica, timbra (B2C) y concilia la 205.06.003 contra la salida de almacén (`conciliar_salida`).
9. **B2B en el diario AMZB** (24-nov): la factura que replica el CFDI de Amazon va al diario `AMZB` (`AMZ_B2B_JOURNAL_CODE`) y se llama como el CFDI (`AB-1245`). Lleva la fecha de factura del CFDI; la fecha contable la pone Odoo y respeta el candado (si el mes del CFDI está cerrado, cae en el primer día abierto). Las anteriores, que quedaron en INV/, se pasan con `test/.../amazon/16_traslado_amzb.py` (uso único).

**Identificación en Odoo.**
- `ref` de la factura:
  - `AUTOINV:<SO>`: prefijo compartido con el 1a1; así ninguno duplica al otro.
  - `AUTOINV:<SO>:<uuid>`: una factura por cada CFDI de Amazon cuando la orden trae varios.
  - `AUTOINV:<SO>:ENVIO`: la factura aparte de envío.
- El chatter lleva `order_id`, `settlement_id`, el tipo y los importes, porque no existen campos personalizados en `account.move`.

## Cobros (02 → 03)

- `payment_id = <settlement_id>:<order_id>`. Un cobro es una orden en un settlement. Amazon libera **por pieza**, así que una factura puede quedar pagada parcialmente hasta el siguiente settlement.
- 03 registra el pago por lo liberado en el diario AMZ (102.02.008 LIBERACIONES AMAZON PENDIENTES DE PROCESAR).
  - **Hasta ±$1.00 por factura** contra lo liberado (desde el 27-nov; antes $0.15): se salda en el mismo pago contra 704.23.001. Es el mismo margen con el que 01 valida el total antes de timbrar.
  - **Cobro híbrido** (Jero, 26-nov): las facturas que creó el portal (usuario Public user) desde el 1-oct con la 105.01.001 se cobran contra esa cuenta; el débito sigue en 102.02.008. `AMZ_COBRO_HIBRIDO_HASTA` = fecha desde la que el portal ya pone 105.01.006.
  - **Excedente:** si es promoción confirmada, va a un asiento `AUTOPROMO:<settlement>:<orden>` (403.01.002 + 208.01.001). Nunca se aplica a la factura más que su saldo.
  - **Orden liberada en varios settlements:** la promoción se asienta cuando ya están registrados todos los cobros de la orden y sus excedentes suman lo liberado menos lo que pagó el cliente (`asentar_promos_repartidas`).
  - **Cobros asignados por Finanzas** (`COBROS_DIRIGIDOS`): SO10460028, que Amazon facturó en parte (AB-1440) y nosotros el resto (INV/2026/305747).
- 03 busca la SO en `mkp_billing_prod`. Un cobro de una orden que 01 nunca leyó queda en `NO_INVOICE`.
- **Business sin el CFDI de Amazon vinculado** (`PENDING_B2B_LINK`, `B2B_FACTURADA_PG`, `B2B_SIN_CFDI`, o cualquier orden con `IsBusinessOrder` que no esté en `ODOO_B2B_LINKED`): el cobro espera en `NO_INVOICE`. Así nunca se aplica a una factura nuestra que Finanzas va a cancelar. El resto de los cobros sigue aplicándose.
- **Solo contra 105.01.006.** El asistente de pago usa la CxC de la factura; una factura del autofacturador trae 105.01.001. Si alguna factura abierta de la SO no está en 105.01.006, el cobro no se aplica: queda en `CXC_INCORRECTA` y avisa por Slack.
- **Cobros que cancela Finanzas** (acuerdo 2.4): al arrancar, 03 busca los pagos del diario AMZ cancelados en los últimos `AMZ_REAPLICAR_DIAS` días (30). Identifica su fila por el memo (`AMZ <settlement> / <orden>`) y la regresa a `PENDING`, salvo que la orden ya tenga otro pago vivo con el mismo memo. El cobro se aplica contra la factura vigente con las mismas reglas: CxC, espera de Business y promoción (`AUTOPROMO` no se duplica).

## Estados

**`finance.mkp_billing_prod`** (`marketplace='AMAZON'`, una fila por orden)

| Estado | Significado | ¿Se reevalúa? |
|---|---|---|
| `PENDING_B2B_LINK` / `PENDING_WB_INVOICE` | Por facturar (B2B / B2C) | lo toma el loader |
| `PROCESSING` | Tomada por una corrida; se libera sola a las 6 h | — |
| `SKIPPED_GRACE` | B2C dentro de los 6 días de gracia (desde la compra) | sí |
| `B2B_SIN_CFDI` | Orden Business sin CFDI de Amazon. No se factura | sí: se vincula cuando Amazon emita el CFDI |
| `ODOO_B2B_LINKED` | Factura B2B con el UUID de Amazon | final |
| `ODOO_INVOICED` | B2C emitida y timbrada por WB. `cfdi_uuid` = nuestro UUID; si el PAC falló, `error_log` empieza con `TIMBRADO_FALLIDO` | final, salvo que se cancele su factura sin reemplazo |
| `ALREADY_ODOO_INVOICED` | Ya tenía factura (1a1, global o ambas) | final, salvo que se cancele su factura sin reemplazo |
| `B2B_FACTURADA_PG` | Amazon emitió el CFDI B2B pero la orden tiene una factura viva a público general. Finanzas la cancela (SAT motivo 02) y se vincula sola | sí, cada corrida, de cualquier mes |
| `B2B_NO_RECEPTOR` / `SO_DRAFT` / `ENVIO_SIN_CONFIRMAR` | Excepción temporal | sí |
| `B2B_SPLIT_MISMATCH` | Varios CFDI de Amazon que no se pudieron repartir contra los envíos. Suele ser un envío que Amazon aún no libera; el motivo queda en `error_log` | sí, cada corrida; si persiste, a mano |
| `LIBERACION_PARCIAL` | B2C: la SO = lo que pagó el cliente, pero Amazon solo liberó parte. No se factura todavía | sí, cada corrida; en el cierre se factura por lo pagado |
| `TOTAL_DIFF` | Odoo ≠ Amazon por más de $1; no se facturó | a mano |
| `NO_SO_IN_ODOO` | Amazon cobró y no hay SO en Odoo (la crea Yuju). Alerta por Slack | sí: se factura cuando aparece la SO |
| `ERROR` | Fallo de Odoo (`FECHA_INCORRECTA`, create rechazado…). El miner actualiza sus datos pero no la reabre | a mano: regresarla a `PENDING_*` |
| `SANEO_CANCELACION` | Solo el saneamiento de oct-2026: cancelación pedida al SAT | script 12 |

En `raw_json`:
- `importes`: base, IVA, total, fees, depósito.
- `amazon`: posted/purchase date, red, SKUs, OrderTotal.
- `cfdi_amazon_business`.
- `facturas_odoo`: cada factura con UUID, fecha y timbre.

**`finance.mkp_payments_prod`** (una fila por orden y settlement)

| Estado | Significado | ¿Se reevalúa? |
|---|---|---|
| `PENDING` | Minado, por aplicar | lo toma 03 |
| `ODOO_PAID` | Aplicado (puede ser parcial) | final |
| `ALREADY_PAID` | La factura ya estaba pagada | final |
| `NO_INVOICE` | Sin factura todavía, o Business esperando su CFDI | cada 6 h durante 60 días |
| `CXC_INCORRECTA` | La factura no está en 105.01.006; no se aplicó | a mano: Contabilidad corrige la cuenta y TI la regresa a `PENDING` |
| `ERROR` | Fallo de Odoo | a mano |
| `HISTORICO_CONTABILIDAD` | Depósito del 23-sep-2026 (settlement 27581522881, 1,586 cobros de septiembre) que cierra Contabilidad | 03 no lo toca |

## Qué atender a mano

Lo avisa Slack o el reporte de la corrida:

| Caso | Quién | Acción |
|---|---|---|
| `B2B_FACTURADA_PG` | Finanzas | Cancelar la factura a público general (motivo 02). La vinculación y el cobro salen solos. |
| `CXC_INCORRECTA` | Contabilidad → TI | Contabilidad corrige la CxC de la factura a 105.01.006; TI regresa el cobro a `PENDING`. |
| `TOTAL_DIFF`, `ERROR`, `B2B_SPLIT_MISMATCH` que persiste | TI + Finanzas | Revisar la orden; regresarla a `PENDING_*` cuando esté corregida. |
| `NO_SO_IN_ODOO` | Yuju | Crear la SO; el miner la toma en la siguiente corrida mientras esté en la ventana. |
| `TIMBRADO_FALLIDO` en `error_log` | TI | La factura quedó publicada sin timbre; timbrar desde Odoo. |
| Cobro aplicado a una factura que después se cancela | Contabilidad | Cancelar el pago en Odoo. 03 lo reaplica solo contra la factura vigente. |
| Alerta "CFDI cancelado ante el SAT y asiento publicado" | Contabilidad | Cancelar el asiento (el cron no lo hace con periodo bloqueado). |

**Reemisión:** si alguna vez hay que reemitir facturas en lote (como el 1-3 nov), la nueva va con relación de sustitución (04) con la cancelada: Finanzas lo pidió para no repetir una cancelación masiva sin sustitución ante el SAT.

## Cuentas

| Cuenta | Uso |
|---|---|
| 105.01.006 | CxC Amazon (todas las facturas) |
| 102.02.008 | Transitoria de cobros (diario AMZ) |
| 205.06.003 / 501.01.001 | Mercancía facturada no enviada / costo de venta (anglosajona) |
| 401.01.001 / 401.01.002 | Ventas / envío (la pone el producto C-ENVIO) |
| 403.01.002 + 208.01.001 | Promoción pagada por Amazon |
| 704.23.001 | Redondeo de centavos |

Impuesto 14 (IVA 16 % **al cobro**, desde el 26-nov-2026; antes el 38): la factura deja el IVA en la 209.01.001 (no cobrado) y Odoo lo pasa a la 208.01.001 al conciliar el cobro (asiento de base de flujo, diario CBMX). `validar_impuesto` (`_amz_common`) detiene 01 si el impuesto deja de ser al cobro con esa transitoria. Partner público general 13436.

## Notas de crédito (en producción desde el 14-dic-2026)

`amz_credit_notes_flow` (04 → 06 → 07 → 08 → 11) corre después de cada corrida de este flujo. Reglas del 24-dic-2026:

- **Promoción de Amazon:** Amazon reembolsa el precio de lista. La NC lleva la parte del cliente, en la proporción de la venta, y 08 revierte la parte de Amazon con `AUTOPROMOREV:<settlement>:<orden>:<reembolso>` (403.01.002 + 208.01.001 contra 102.02.008). Necesita el `AUTOPROMO` de 03; sin él queda en `PROMO_AMAZON_EN_ESPERA`.
- **Venta depositada antes del 8-oct-2026** (sin cobro uno a uno): si el reembolso se depositó del 8-oct en adelante, 08 registra el reverso; si es anterior, concilia la NC con su factura.
- **Factura fuera de `mkp_billing_prod`** (refacturas del portal, facturas anteriores al flujo): 07 la busca en Odoo. Si Finanzas ya emitió la NC, la devolución cierra en `NC_FINANZAS`.

### Contexto con el que se construyó


- **Devoluciones en Amazon:**
  - `description='Refund'`, con el mismo ciclo `DEFERRED` → liberada que las ventas, así que necesita la misma deduplicación.
  - `DisbursementOnlyRefund`: bonificación sin retorno (tipo C).
  - `LabmanLabelRefund`: reembolso de guía, no de producto. Su tratamiento está pendiente con Finanzas.
- **B2B:** Amazon emite su propio CFDI de egreso (`amz_b2b_invoices.receipt_type='E'`, relación 03). Se replica igual que el de ingreso; no se timbra.
- **B2C:** la NC se timbra con `reversed_entry_id` y `l10n_mx_edi_cfdi_origin` relación 01 contra el UUID de la factura. La factura se encuentra por `ref AUTOINV:<SO>`, o por `cfdi_uuid` / `raw_json.facturas_odoo` en la tabla. Si la orden está en `ALREADY_ODOO_INVOICED`, la factura es del 1a1, o es una global con muchas SO.
- **Tipos de Finanzas:**

  | Tipo | Cuándo | Costo |
  |---|---|---|
  | A | Cancelada antes del envío | Revierte la 205.06.003, que se concilia con la NC |
  | B | Devuelta | 107.06.001 |
  | C | Bonificación | Sin movimiento |

  En los tres: 402 + 208 contra 105.01.006. Las SO canceladas que 01 facturó esperan su NC tipo A.
- **Cobro:** el reembolso llega restado en el settlement. Hoy 02 solo mina `Order Payment`, así que la 102.02.008 no cuadra contra el depósito mientras no se apliquen las devoluciones.
- **Blindajes:** concurrencia FAIL, revalidación antes de crear, idempotencia por `ref` (propuesta: `AUTONC:<order_id>:<item>`) y escrituras sin reintento a ciegas.

## Huecos conocidos

- Una SO "a facturar" sin transacción de Amazon (pedida y no enviada al cierre) no se factura hasta que Amazon cobre. El 1a1 sí la facturaba.
- Un cobro de una orden sin factura (sin SO en Odoo, o venta fuera de la ventana de 01) queda en `NO_INVOICE` y deja de reintentarse a los 60 días.
- **Cierre sin Shipment** (propuesta de Finanzas, 9-nov): facturar el día 1 con `OrderTotalAmount` las órdenes enviadas que Amazon aún no registra. En octubre habrían sido 281 órdenes ($597K, 3 %); hoy se facturan el mes siguiente con fecha del día. En discusión, no implementado.

## Fuera de alcance de este flujo

- **Ventas anteriores a octubre de 2026 sin facturar.** Finanzas pidió reabrir periodos y asentar cada factura en su mes. 01 no lo hace: factura con fecha del día (o del cierre) y el SAT no permite un CFDI B2C con más de 72 h de antigüedad. Lo anterior a la migración a Odoo 18 tiene la SO en Odoo 15, donde este flujo no opera. Se define con Finanzas sobre la base de `test/.../amazon/14_base_historico_amazon.py`.
- **Doble CFDI histórico de Amazon Business** (240 órdenes abr–nov, `000_historical_billing_back_analysis.py`): la cancelación es de Finanzas; al cancelar, 01 vincula el CFDI de Amazon solo.
- **Anular automáticamente las `B2B_FACTURADA_PG`** y **notas de crédito**: fuera de este flujo. El IVA al cobro (209 → 208) ya está, solo para facturas nuevas: las anteriores al cambio se quedan con el IVA en la 208.
