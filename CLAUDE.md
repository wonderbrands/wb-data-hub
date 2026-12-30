# Proyecto-Facturación — Automatización financiera e-commerce

**Tu rol:** Senior Data Engineer y Arquitecto de Odoo 18 (XML-RPC).
**Mi rol:** Tech Lead del proyecto.

Automatizamos la **facturación (CFDI)**, la **aplicación de cobros** y las **notas de crédito** de las ventas en marketplaces, conectando MySQL, las APIs de los marketplaces y la API de Odoo 18, orquestado con **Kestra**.

**Estado al 24-dic-2026** (lo que hay en `main`):

| | Facturación | Cobros | Notas de crédito |
|---|---|---|---|
| **Mercado Libre** (dos tiendas) | ✅ | ✅ | ✅ (§9) |
| **Amazon** | ✅ | ✅ | ✅ desde el 14-dic (§10 y §11) |
| **Walmart** | ✅ desde el 7-dic (§12) | ❌ | construidas, apagadas |
| **TikTok, Coppel y muestras de $0** | ✅ desde el 24-dic (§12) | ❌ | ❌ |
| **Los demás** | 1a1 | ❌ | ❌ |

---

# 1. Reglas estrictas de interacción

**CUMPLIMIENTO OBLIGATORIO.**

1. **NO MODIFICAR SIN AUTORIZACIÓN.** Nunca escribas, sobrescribas, modifiques ni elimines archivos sin autorización explícita previa. Propón el código primero y pregunta: *"¿Procedo a crear/modificar el archivo en la carpeta test?"*.

2. **CÓDIGO SIMPLE Y PROCEDURAL.** Mantén el estilo de `/processes/`: funciones, no jerarquías de clases. Se acepta una clase cuando envuelve un recurso (`OdooModelProxy`, `TimeoutTransport`) porque ya es el patrón del repo. No uses librerías oscuras ni algoritmos avanzados; si algo lo requiere, **explícalo y justifícalo antes de escribirlo**.

3. **AISLAMIENTO DE PRUEBAS.** Todo script nuevo, prueba de API o mock-up va exclusivamente dentro de la subcarpeta correspondiente en `/test/`.

4. **INTERPRETACIÓN DE NEGOCIO PRIMERO.** Antes de tirar código: lee el documento de Finanzas, analízalo, **reporta lagunas lógicas** y propón la arquitectura (queries SQL, endpoints, mapeo a Odoo). Traducir requerimientos financieros a Python es la tarea principal, no escribir código.

5. **ASISTENCIA PROACTIVA.** Si un flujo requiere un endpoint específico de un marketplace, dilo y propón el bloque de conexión. Ayuda con queries MySQL y mapeo de estados.

6. **VALIDAR LOS DATOS ANTES DE CONFIAR EN ELLOS.** El reporte del que iba a colgar la facturación de Amazon traía **49 de 94 ventas al doble**; la réplica `odoo_master_txns_c` dejó **~11,400 ventas de Odoo 15 "sin SO"** que sí estaban facturadas. Antes de automatizar o entregar un número, cruza contra una fuente independiente. Con emisión de CFDI un error no se corrige con un `UPDATE`.

7. **UNA RAMA POR REQUERIMIENTO**, cortada de `origin/main`, nunca trabajar en `main`. Nombres `feat/…`, `fix/…`, `upd/…`; merge por PR. `cld_conector` fue la rama de Amazon (ya fusionada, PR #9). Las NC de Amazon y cada marketplace nuevo van en su propia rama.

8. **COMMIT / PUSH / PR solo cuando yo lo pida.**

---

# 2. Estructura del repositorio

```
wb-data-hub/
├── processes/wonderbrands/                ← PRODUCCIÓN. Solo se escribe al pasar a producción.
│   ├── financial/billing_processes/
│   │   ├── amazon/          _amz_common, 00_precheck, 01, 02, 03, 11, 19, 22, README_AMAZON.md
│   │   ├── mercadolibre/    01–04, 07 (envío acordado), ml_stores.py (dos tiendas)
│   │   ├── walmart/         _wm_common, _fenix_api, _sat_descarga, 00, 00b, 01–05, 07, README_WALMART.md
│   │   ├── marketplaces/    01_mkp_billing.py, mkp_sources.py, _mkp_*, README_MARKETPLACES.md (TikTok, Coppel, muestras)
│   │   └── odoo/            facturacion_automatica_1a1.py, control_cfdi_mensual.py, dispatchs_alerts.py
│   ├── financial/credit_note_refund_processes/
│   │   ├── amazon/          04, 06, 07, 08, 11 (usa _amz_common de billing_processes/amazon)
│   │   ├── mercadolibre/    05, 06, pares_canceladas, sustituciones_relacion04, alerta_excepciones (usa ml_stores.py)
│   │   └── walmart/         _wm_nc_common, 01–05, README_NC_WALMART.md (apagado)
│   └── shipping_labels/     guías (otro proyecto; útil por sus patrones)
├── test/financial/                        ← ENTORNO DE TRABAJO
│   ├── billing_processes/[marketplace]/            scripts + .html de Finanzas
│   └── credit_note_refund_processes/[marketplace]/ scripts de NC + .html de Finanzas (devoluciones)
├── flows/wonderbrands/                    ← YAML de Kestra. main = producción (ver §5)
│   ├── financial/billing_processes/{amazon,mercadolibre,walmart,marketplaces,odoo}/
│   ├── financial/credit_note_refund_processes/{amazon,mercadolibre,walmart}/
│   ├── shipping_labels/, system/, reports/
│   └── README.md            reglas de sincronización
└── docker/, requirements.txt, .venv/
```

- **Misma ruta en las tres carpetas:** el script `processes/wonderbrands/financial/<proceso>/<marketplace>/`, su copia en `test/financial/<proceso>/<marketplace>/` y su flujo en `flows/wonderbrands/financial/<proceso>/<marketplace>/`, con namespace `wonderbrands.financial.<proceso>.<marketplace>` (`<proceso>` = `billing_processes` o `credit_note_refund_processes`).
- `/processes/` es la **copia de producción**. Un script pasa ahí solo cuando está probado, y desde ese momento **todo cambio va en las dos copias** (`test/` y `processes/`, idénticas).
- Dentro de `/test/` cada marketplace tiene los `.html` de **Finanzas** con flujos, reglas y asientos. Son el requerimiento y **tienen huecos**: detectarlos es parte del trabajo.

---

# 3. Arquitectura de datos

## Bases MySQL

| Schema | Contenido |
|---|---|
| `somos_reyes` | Datos crudos de marketplaces (ETL) y réplicas de Odoo |
| `finance` | Tablas de control de nuestros procesos |
| `bi` | Feeds de BI |

## Tablas de control (`finance`) — genéricas, multi-marketplace

Se reutilizan para **todos** los marketplaces vía la columna `marketplace` (`MERCADO_LIBRE`, `MERCADO_LIBRE_OFICIALES`, `AMAZON`, `TIKTOK`, `COPPEL`, `MUESTRAS`, …). **No crear tablas por marketplace.**

| Tabla | Clave | Uso |
|---|---|---|
| `mkp_billing_{staging,prod}` | `uk_mkp_order (marketplace, mkp_order_id)` | Una fila por orden. `status varchar(40)`, `raw_json`, `cfdi_uuid`, `odoo_so_name` |
| `mkp_payments_{staging,prod}` | `uk_payment (marketplace, payment_id)` — **sin `mkp_order_id`** | Una fila por cobro |
| `mkp_credit_notes_{staging,prod}` | UUID de la NC | NC de Mercado Libre (CFDI E que timbra MeLi). La cola de revisión es `mkp_credit_notes_scan` |
| `mkp_refunds_{staging,prod}` | `event_key` | Una fila por devolución: Amazon y Walmart |
| `cfdi_sat_estado` | UUID | Caché del estado SAT del control mensual de CFDI |
| `mkp_sync_watermarks` | | Existe, vacía. Sin uso todavía |
| `billing_audit_log` | | Auditoría del 1a1 |

**`payment_id` cuando el depósito agrupa órdenes** (Amazon): `f"{settlement_id}:{order_id}"`. Separador `:` porque el `order_id` trae guiones.

## Conmutador `_staging` → `_prod`

Una sola variable cambia tablas, base de Odoo, límites de lote y timbrado a la vez, con candado cruzado (si `ENTORNO='staging'` y la URL de Odoo no parece de pruebas, aborta; y al revés). Patrón en `_amz_common.py`:

```python
ENTORNO = os.getenv('AMZ_ENTORNO', 'staging')   # 'staging' | 'prod'
TBL_BILLING  = f'finance.mkp_billing_{ENTORNO}'
TBL_PAYMENTS = f'finance.mkp_payments_{ENTORNO}'
```

## Odoo

- **Odoo 18 producción:** `odoo_urlV18` / `odoo_dbV18` (env). Todo por XML-RPC.
- **Odoo 18 pruebas:** cada lote usa una copia nueva de producción en `.dev.odoo.com` que después se borra; la URL fija se vuelve obsoleta. Usar `ODOO_TEST_URL` / `ODOO_TEST_DB`.
- **Odoo 15 (histórico):** operó hasta el **16-abr-2026**. No tenemos credenciales ni código contra él.
- **Nombres de SO:** Odoo 15 = `SO3xxxxxx` / `SO4xxxxxx`. Odoo 18 = `SO10xxxxxx` y unos con número bajo (`S00…`).

## Réplicas de Odoo en MySQL (`somos_reyes`)

| Tabla | Para qué | Ojo |
|---|---|---|
| `odoo_new_sale_order_live` | SO de **Odoo 15 y 18** con `state`, `invoice_status`, `team_name`. **`channel_order_reference` = orden del marketplace (indexada)** | Las de Odoo 15 están congeladas al 16-abr |
| `odoo_master_txns_c` | Una fila por línea de SO (`marketplace_order_id` → `order_id`) | **Incompleta para Odoo 15.** No usarla sola para decir "sin SO" |
| `odoo_new_account_invoice`, `odoo_new_account_move(_line)` | Facturas y asientos | Validar frescura antes de usar |

Para consultar MySQL desde aquí: el `python` del sistema no tiene `mysql.connector`; usar `.venv\Scripts\python.exe`. Las lecturas de Odoo de **producción** desde esta máquina las bloquea el clasificador: los scripts que leen Odoo prod los corro yo.

---

# 4. Catálogo contable

| Cuenta | Uso |
|---|---|
| 105.01.004 / 105.01.005 | CxC Mercado Libre / ML Oficiales |
| 105.01.006 | CxC Amazon |
| 105.01.007 / 105.01.008 | CxC Walmart / Walmart 1P |
| 105.01.009 | CxC Coppel |
| 105.01.010 | CxC Elektra |
| 105.01.011 | CxC TikTok |
| 105.01.012 | CxC Mayoreo |
| 105.01.014 | CxC Sitio Web (la pone el 1a1 desde el 17-dic, PR #92) |
| 105.01.001 | CLIENTES NACIONALES. La reciben Piso, Salderos y Muestras (sin cuenta propia). **No** debe recibir cobros de marketplace, salvo el cobro híbrido de Amazon (§10) |
| 102.02.008 | Transitoria de cobros Amazon (diario AMZ) |
| 102.02.009 | Transitoria de cobros ML Oficiales (diario MPO) |
| 102.03.001 / 102.03.007 | Reverso del cobro en las NC de ML / ML Oficiales |
| 102.03.008 | Transitoria de cobros Walmart (diario WMT); sin uso todavía |
| 205.06.003 | Mercancías facturadas no enviadas (puente de facturación sin OUT) |
| 501.01.001 | Costo de venta |
| 401.01.001 / 401.01.002 | Ventas / envío (la 002 la pone el producto `C-ENVIO`) |
| 403.01.002 + 208.01.001 | Promoción pagada por el marketplace |
| 208.01.001 / 209.01.001 | IVA trasladado cobrado / no cobrado |
| 704.23.001 | Redondeo de centavos |
| 107.06.001 | Devoluciones en tránsito (NC tipo B) |
| 402.01.001 / 402.01.002 / 402.01.003 | Ingreso de las NC: devolución (B) / bonificación (C) / cancelación (A) |
| 401.01.006 | Refacturaciones |

Impuestos: `39` = IVA 16 % incluido en el precio, también al cobro: TikTok, Coppel y muestras. `14` = IVA 16 % **al cobro** (transitoria 209.01.001 → 208.01.001 al conciliar el cobro, diario CBMX); lo usan ML, Amazon y Walmart desde el A1 de Finanzas (25-nov-2026), facturas y NC; cada loader valida el impuesto y aborta si deja de ser así. `38` = IVA 16 % al facturar (directo a 208.01.001); solo sigue en el 1a1. Una NC lleva el impuesto de su factura. Partner público general `13436` (XAXX010101000).

---

# 5. Kestra

## Sincronización: `main` es producción

`flows/` es la fuente de verdad. `wonderbrands.system.git_sync_flows` aplica `main` a Kestra **cada 15 min** (crea, actualiza y **borra**). Una edición en la UI de Kestra se pierde en ≤ 15 min (queda respaldada en la rama `kestra-drift`). **Todo cambio de flujo va por PR a `main`.** Reglas en `flows/README.md`.

## Horarios (CDMX)

Los crons de facturación y cobros de ML **no tienen `timezone`**: corren en UTC. Los demás flujos financieros están en `America/Mexico_City`, salvo `daily_dispatch_alerts` (UTC).

| Flujo | Horario CDMX | Si ya hay otra corrida |
|---|---|---|
| `ml_billing_process_flow` | 00, 06, 12, 18 | CANCEL |
| `ml_oficiales_billing_process_flow` | 03, 09, 15, 21 | CANCEL |
| `ml_payments_flow` / `ml_oficiales_payments_flow` | tras su facturación, más 23:00 / 23:30 | CANCEL |
| `ml_credit_notes_flow` / `ml_oficiales_credit_notes_flow` (05 → 06) | tras sus cobros | CANCEL |
| `ml_envio_acordado_flow` (07) | 10:20 diario | FAIL |
| `ml_pares_canceladas_flow` (solo MySQL y API de MeLi) | 10:30 diario | FAIL |
| `ml_sustituciones_flow` | 10:40 diario | FAIL |
| `ml_alerta_excepciones_flow` (solo MySQL, correo a Finanzas) | L–V 09:15 | FAIL |
| `ml_traslado_diarios_terceros_flow` | trigger apagado; a mano | FAIL |
| `amz_billing_payments_flow` | 02:30 y 15:00 | FAIL |
| `amz_credit_notes_flow` (04 → 06 → 07 → 08 → 11) | tras `amz_billing_payments_flow` | FAIL |
| `amz_cierre_mercFacNoEnv_flow` (⚠️ no usar `seco`, §10) | día 2, 09:00 | FAIL |
| `amz_alerta_nc_sin_conciliar_flow` (solo lectura, correo a Finanzas) | día 2, 08:00 | FAIL |
| `mkp_billing_flow` (TikTok, Coppel y muestras) | 07:30 diario; días 1 a 3, también 13:30 | FAIL |
| `amz_alerta_sin_so_flow` (solo MySQL, correo) | L–V 09:00 | FAIL |
| `amz_alerta_sat_flow` (solo lectura de Odoo, correo a Finanzas) | L–V 08:30 | FAIL |
| `wm_billing_flow` | 10:30 diario | FAIL |
| `wm_carga_xml_flow` | manual (respaldo con ZIP) | FAIL |
| `wm_credit_notes_flow` | trigger apagado; al encenderlo, tras `wm_billing_flow` | FAIL |
| `odoo_facturacion_1a1_mkp_pipeline` | 04:30 y 19:30 | FAIL |
| `odoo_control_cfdi_mensual_flow` (estado SAT, duplicados y genéricos sin importar; correo a Finanzas) | día 3, 07:00 | FAIL |
| `daily_dispatch_alerts` | 08:00 L–V | FAIL |

`FAIL`: la ejecución nueva falla y avisa por Slack. `CANCEL`: la nueva se cancela sin pasar por la alerta de error, y ese turno se pierde.

⚠️ **Choques en Odoo:** Amazon 15:00 y el cierre de Amazon (día 2, 09:00) coinciden con ML Oficiales. ML Oficiales 03:00 cae dentro de la corrida larga de Amazon del día 1. De 10:20 a 10:40 arrancan tres flujos que escriben en Odoo (envío acordado, Walmart y sustituciones). No duplican CFDI (son otros equipos), pero cargan Odoo a la vez. `mkp_billing_flow` puede coincidir con el final de ML 06:00 y 12:00. Un flujo nuevo debe buscar hueco en esta tabla.

⚠️ **Kestra tiene pocos lugares simultáneos:** no lanzar a mano dos flujos largos a la vez. El 24-dic `git_sync_flows` llegó a tardar 10 min.

---

# 6. Blindajes obligatorios (incidente del 26-jul-2026)

Dos ejecuciones concurrentes se traslaparon 1h51m: **549 órdenes con doble CFDI timbrado**. Todo script que factura lleva:

1. **Exclusión mutua en Kestra:** `concurrency: limit 1` y sin retry automático. `behavior: FAIL` en todo flujo nuevo; los de facturación, cobros y NC de ML usan `CANCEL` (§5): tampoco corren dos a la vez, pero no avisan.
2. **Revalidación antes del `create`, FAIL-CLOSED:** se pregunta a Odoo justo antes de crear. Si la consulta falla, **no se crea**.
3. **Idempotencia:** `account.move.ref = 'AUTOINV:<SO>'`. **Prefijo compartido entre todos los scripts a propósito**: cada uno ve las facturas de los otros. Variantes: `AUTOINV:<SO>:<uuid>` y `AUTOINV:<SO>:ENVIO`. Las NC: `AUTONC:<orden>:<refund_id>` (Amazon), `AUTONC:<pedido>:<devolución>:<línea>` (Walmart) y `MLNC:<UUID>` (ML).
4. **Solo se reintentan lecturas.** Un 502 en una escritura no dice si Odoo hizo commit: se lanza `OdooWriteUncertain` y se reconcilia **leyendo**.
5. **Detección real de duplicados:** `{origen: [facturas]}`, nunca `{origen: factura}`.

**Regla de Odoo de una sola factura nominativa vigente por SO (~17 al 24-dic-2026, ya apagada).** En esos días Odoo rechazó publicar una segunda ("Solo se permite un CFDI nominativo vigente por pedido"). La apagó Will el 24-dic, según avisó Finanzas; no está en este repo.
- **Frenó casos legítimos:** pedidos de Walmart con un CFDI por pieza y órdenes de Amazon Business con dos AB. Dejó 74 borradores de Walmart ($111,979.06), 2 de Amazon (AB-864 y AB-1509) y 121 CFDI de Walmart sin importar (57 SO, $194,581.91).
- **Los publica el flujo, no se hace a mano.** Walmart (PR #103): 73 borradores y 1 CFDI sin borrador publicados el 24-dic; quedan 120 CFDI y el borrador FI-5361 (SO10490087). Amazon (PR #107): AB-864 y AB-1509 publicadas el 24-dic.
- **Si Odoo vuelve a rechazar, no se evade** (quitar la liga con la SO, cambiar el receptor o el diario): el pedido espera y se avisa a Finanzas.

---

# 7. Estado por marketplace

Volumen de SO en Odoo del 1-nov al 24-dic-2026 (`odoo_new_sale_order_live`, `state` en `sale`/`done`), medido antes de la primera corrida de `mkp_billing_flow`.

| Equipo Odoo | Facturación hoy | Cobros | NC | SO nov–dic (facturadas / por facturar) |
|---|---|---|---|---|
| `Team_MercadoLibre` | ✅ pull (ML timbra) | ✅ | ✅ pull | 68,174 / 443 |
| `Team_MercadoLibreOficiales` | ✅ pull | ✅ | ✅ pull | 25 / 0 |
| `Team_Amazon` | ✅ propio (01) | ✅ propio (02→03) | ✅ propio (04→11) | 15,605 / 1,954 |
| `Team_Walmart` | ✅ propio: pull desde noviembre, push desde el 1-dic (§12) | ❌ | ⏸️ construidas, apagadas | 6,156 / 713 |
| `Team_TikTok` | ✅ propio desde el 24-dic (§12) | ❌ | 📋 `.html` sin desarrollar | 8,728 / 244 |
| `Team_Coppel` | ✅ propio desde el 24-dic (§12) | ❌ | 📋 `.html` sin desarrollar | 4,847 / 204 |
| `Team_Muestras` | ✅ propio desde el 24-dic, a $0.01 por pieza | — | — | 374 / 3 |
| `Team_Walmart_1P` | 1a1 | ❌ | — | — |
| `Team_Piso` | 1a1 (verificar; hay `odoo_new_pos_order`) | ❌ | — | 148 / 17 |
| `Team_Sitioweb` | 1a1 (CxC 105.01.014) | ❌ | — | 123 / 4 |
| `Team_Mayoreo` | 1a1 | ❌ | — | 74 / 12 |
| `Team_Salderos` | ⚠️ el 1a1 excluye `'Salderos / Facebook'`, que no es este nombre | — | — | 56 / 21 |

**El 1a1** (`processes/.../odoo/facturacion_automatica_1a1.py`):
- Recorre día por día las `sale.order` con `invoice_status='to invoice'`, agrupa por `team_id` y emite CFDI 1 a 1 a público general, con la CxC de `account_for_team()`.
- Mantiene la **restricción de OUT** (`qty_delivered < qty_ordered` → `IGNORED_NO_STOCK`) y 1 día de gracia.
- Excluye: `Team_Walmart`, `'Salderos / Facebook'`, ML desde el 1-jun-2026, **todo Amazon** (desde el 1-oct-2026), `Team_TikTok`, `Team_Coppel` y `Team_Muestras` (desde el 24-dic) y toda SO de $0.

---

# 8. Patrones aprendidos (aplican a cualquier marketplace)

- **Pull vs push.** Si el marketplace timbra (ML, Amazon Business), se **jala** su CFDI y se registra en Odoo con su UUID, sin timbrar. Si no, **emitimos** nosotros a público general. Un marketplace puede tener los dos (Amazon: B2B pull, B2C push).
- **Sin XML no hay `ir.attachment`.** Si el marketplace no da el XML (Amazon Business), se sella `l10n_mx_edi_cfdi_uuid` + `narration` y nada más.
- **Toda venta cobrada se factura**, aunque la SO esté en borrador (`action_confirm`) o cancelada (se factura y la NC sale por devoluciones). **Yuju crea las SO; nosotros nunca.** Sin SO → solo alerta.
- **Sin restricción de OUT.** Se factura lo pedido; la contrapartida va a la 205.06.003 y se concilia con la salida (`conciliar_salida`). Cierre mensual del residuo de costeo contra 501.01.001 (`11_ajuste_cogs_205.py`).
- **La venta se factura en su mes.** Los días de cierre (≤ 3 por las 72 h del SAT) la venta del mes anterior sale con fecha del último día, sin gracia. **El SAT no permite timbrar un CFDI con más de 72 h de antigüedad**: el histórico no se puede emitir con su fecha.
- **Centavos.** En una factura que timbramos **nunca se edita la línea de IVA**: Odoo recalcula por línea y el PAC rechaza (CFDI40119). La diferencia (en Amazon, hasta $1.00 por factura) se salda en el cobro contra 704.23.001.
- **Cobros.** La unidad de liberación puede ser la pieza, no la orden: una factura puede quedar **parcialmente pagada** entre depósitos (no es error). La conciliación va contra la **transitoria** del marketplace.
- **El asistente de pago usa la CxC de la factura.** Antes de aplicar, se valida que la factura esté en la CxC del marketplace (`CXC_INCORRECTA`).
- **Un cobro aplicado a una factura que después se cancela queda colgado** y el loader lo da por aplicado. No aplicar cobros a facturas que se van a cancelar (por eso los cobros de B2B esperan a que se vincule el CFDI).
- **XML-RPC:** `reconcile` y `remove_move_reconcile` hacen el trabajo y fallan al responder ("cannot marshal None"). Usar `ejecutar_sin_retorno()` y confirmar leyendo.
- **CFDI de terceros:** van con su serie y folio en un diario exclusivo del emisor (MELI, MLNC, MLOF, MLONC, AMZB, WALM), nunca en INV. Entre un CFDI genérico y uno nominativo de la misma venta sobrevive el **nominativo**.
- **NC contra una factura con IVA al cobro sin cobrar:** se concilia con `no_cash_basis`; si no, Odoo crea asientos CBMX que solo se cancelan entre sí.
- **Kits:** en SO cancelada la línea se crea sin `sale_line_ids` (para que tome costo) y se religa después de publicar.
- **Zona horaria:** UTC → CDMX es −6 fijo (sin horario de verano desde 2022). Calcular la hora desde UTC, no desde el servidor (Kestra corre en UTC). Fronteras de día exclusivas (`<`).
- **Timbrado apagado en pruebas.** Publicar ya genera el asiento, que es lo que Finanzas revisa.
- **Campos personalizados en `account.move`** (`order_id`, `settlement_id`, tipo) no existen: van al chatter (`message_post`).

---

# 9. Mercado Libre — producción

Patrón **pull**: ML timbra facturas y NC; nosotros jalamos el XML y lo registramos, sin timbrar. La única factura que emitimos es la del envío acordado (07).

| Script | Hace |
|---|---|
| `01_miner_ml_billing.py` | `GET /invoices/io/documents/stream/order/{id}/xml`. Sin factura y < 720 h → `NO_INVOICE_IN_ML` (reintenta); > 720 h → `NEVER_BILLED_BY_ML` |
| `02_loader_ml_billing.py` | `account.move` con el UUID, `ir.attachment` con el XML, `account.edi.document` `sent`, valida total ±$1.00 (`TOTAL_DIFF`), `action_post` |
| `03_miner_ml_payments.py` → `04_loader_ml_payments.py` | Pagos de Mercado Pago (`date_released`) → `account.payment.register` |
| `07_envio_acordado_ml.py` | Timbra el envío que el comprador pagó aparte ("Costo de envío"), a los 6 días del pago. `AUTOINV:<SO>:ENVIO` |

**Notas de crédito** (`credit_note_refund_processes/mercadolibre/`):

| Script | Hace |
|---|---|
| `05_miner_ml_credit_notes.py` → `06_loader_ml_credit_notes.py` | Baja el CFDI de egreso de ML y lo registra (`MLNC:<UUID>`): tipo A/B/C, reverso del cobro y retornos (107.06.001). Tope de 300 NC por corrida |
| `pares_canceladas_ml.py` | Órdenes canceladas que MeLi facturó y acreditó: deja la factura y la NC en `PENDING` para 02 y 06. No toca Odoo |
| `sustituciones_relacion04.py` | Si MeLi reemplazó una factura a público general por una al RFC del comprador (relación 04) y el SAT da la original por cancelada, la cambia en Odoo |
| `alerta_excepciones_ml.py` | Correo a Finanzas con lo que los flujos no resuelven solos |
| `traslado_diarios_terceros.py` | Pasa CFDI ya publicados a los diarios de MeLi. Guarda un respaldo antes de tocar cada documento y termina lo que quedó a medias. `modo=recuperar`: borradores viejos, a mano y en seco por defecto (el 24-dic publicó 6 facturas, $10,924.17). Runbook en `test/.../mercadolibre/docs/` |

**Desde el 24-dic (PR #104 y #108):**
- **02** publica una por una: una factura rechazada ya no frena al lote. `ERROR` = la rechazó Odoo; `ERROR_BG` = fallo de red o rechazo de todo el lote, se reintenta sin tope.
- **04** aplica un pago "Costo de envío" solo a la factura del envío; si aún no existe, espera en `INVOICE_MISSING`.
- **06** solo cancela en Odoo una factura sustituida si el SAT la da por `Cancelado`.
- **`LIGAR_SO` está apagado** en los dos flujos de NC. No encenderlo hasta que Tech confirme que ni el portal ni "Crear factura" ofrecen refacturar una SO que vuelve a "por facturar".
- **Repaso de sustituciones del 10 al 17-dic: hecho.** 12 sustituidas, 3 con la original vigente en el SAT (en seguimiento) y 2 sin relación 04, por revisar (órdenes 2000019923639684 y 2000019595422486).
- En `mkp_billing_prod`, las filas `MERCADO_LIBRE_REVSUST…` son el avance de la revisión de sustituciones, no ventas.

**Dos tiendas** con los mismos scripts, configuradas en `ml_stores.py`. Kestra solo inyecta `ML_SELLER_ID`.
- **25523702 (`MERCADO_LIBRE`):** CxC 105.01.004; diarios MP (cobros), MELI (facturas) y MLNC (NC).
- **160190870 (`MERCADO_LIBRE_OFICIALES`):** CxC 105.01.005; diarios MPO, MLOF y MLONC; corte 17-sep-2026.

Una tienda nueva va en `ml_stores.STORES` más un par de YAML, nunca con scripts copiados. Las ventas de Oficiales anteriores al corte no se consideran (Finanzas, 24-nov).

---

# 10. Amazon — producción

**Referencia completa: `processes/.../amazon/README_AMAZON.md`** (scripts, flujos, estados de facturación y cobros, qué atender a mano, cuentas y NC). Factura desde el 1-oct-2026; octubre cerrado.

**Resumen:**
- `amz_billing_payments_flow` corre 00 → 01 → 02 → 03 a las 02:30 y 15:00. `start_date` vacío = día 1 del mes anterior.
- **01:** Business (`IsBusinessOrder` o CFDI de Amazon) = solo la factura Amazon: con CFDI se vincula (no se timbra), sin CFDI queda en `B2B_SIN_CFDI`. Un CFDI genérico de Amazon espera 72 h (`B2B_GENERICO_ESPERA`) por si llega el nominativo. B2C = lo timbramos nosotros tras 6 días de gracia desde la compra.
- **Varios CFDI de Amazon en un pedido (PR #107):** se registran todos, uno por comprobante.
- **02/03:** cobros por settlement; solo contra 105.01.006, salvo las facturas del portal (Public user) desde el 1-oct, que se cobran contra su 105.01.001 (cobro híbrido); los cobros de Business esperan la vinculación del CFDI de Amazon; redondeo hasta $1.00 por factura contra 704.23.001. 02 recupera los settlements que llegan tarde o incompletos, y 03 busca el pago en Odoo antes de aplicarlo (PR #107).
- **Barrido histórico:** lotes 1 a 3 ejecutados del 15 al 23-dic. Criterios y lo que queda: `test/.../amazon/BARRIDO_DIC_AMAZON.md`.
- **Autocorrección:** una factura cancelada sin reemplazo reabre la orden (la B2C se reemite con sustitución 04), un cobro que cancela Finanzas se reaplica solo, y los estados de espera (`LIBERACION_PARCIAL`, `B2B_SPLIT_MISMATCH`, `NO_SO_IN_ODOO`…) se reevalúan en cada corrida.
- **Business** va al diario **AMZB** con su serie-folio (AB-1245), sin forzar la fecha contable (respeta el candado). 01 marca `sale.order.is_amazon_business` para el portal.
- El envío (C-ENVIO) que 01 agrega a la factura también queda en la SO (`AMZ_ENVIO_EN_SO=1`), salvo si la SO está cancelada.
- `amz_cierre_mercFacNoEnv_flow` (11): cierre de la 205.06.003, día 2. ⚠️ Con `seco = true` no asienta, pero puede mandar a Finanzas el correo que dice que el ajuste ya quedó asentado: no usarlo en Kestra hasta corregirlo.

**Datos de Amazon (`somos_reyes`):**
- `amz_transactions`: cabecera. **La PK incluye `transaction_status`**: la misma venta existe como `DEFERRED` y luego liberada.
- `amz_transaction_items`: los importes, por pieza.
- `amz_b2b_invoices`: CFDI de Amazon Business (`receipt_type` I/E).
- `amazon_orders`: **N filas por orden**, siempre agrupar.
- `amz_settlement_report`: fechas de depósito.
- **No hay índice por `order_id`** en `amz_transactions` ni en `amz_b2b_invoices`.

**Fórmula (validada al centavo):**
```
base = product_charges + shipping + shipping_discount + our_price_discount
iva  = our_price_tax + shipping_tax + shipping_tax_discount + our_price_tax_disc
neto = base + iva + amazon_fees + marketplace_vat_principal + marketplace_vat_shipping = item_amount
```
`amazon_fees` ya incluye `amazon_for_all_fee` y `shipping_hb`. Nunca sumar `promo_rebates` con `shipping_discount`, ni `total_amount` entre filas.

**Deduplicación:** clave de negocio por pieza; gana la fila liberada más reciente. `DEFERRED` solo si la pieza no tiene liberada. Las devoluciones (`Refund`) tienen el mismo ciclo.

**Scripts de un solo uso** (`test/.../amazon/`): `12` a `18`, `20`, `21` y `23` a `26` (saneamientos y pruebas de octubre a diciembre) y `30` a `44` (barrido de diciembre). No están en ningún flujo.

**Resultado del 24-dic (PR #107):** 8 facturas en 5 pedidos (AB-864, 887, 889, 890, 897, 1479, 1493 y 1509), todos en `ODOO_B2B_LINKED`.

---

# 11. Notas de crédito de Amazon — producción (desde el 14-dic-2026)

`amz_credit_notes_flow` corre al terminar cada `amz_billing_payments_flow` (PR #86; reglas del 24-dic en el PR #100). Detalle en `README_AMAZON.md` § Notas de crédito y en el encabezado de cada script.

| Script | Hace |
|---|---|
| `04_miner_amz_refunds.py` | Una fila por `REFUND_ID` en `mkp_refunds_prod` |
| `06_classifier_amz_refunds.py` | Tipo A/B/C, canal y si ya se puede emitir |
| `07_loader_amz_credit_notes.py` | Crea la NC sin conciliar, `AUTONC:<orden>:<refund_id>`. B2C: la timbramos con relación 01. Business: se registra el egreso NCAB de Amazon en AMZB, sin timbrar |
| `08_loader_amz_refund_payments.py` | Concilia: reverso contra la 102.02.008 si la venta se cobró, o contra su factura si no |
| `11_loader_amz_retornos.py` | Pasa el retorno de la 205.06.003 a la 107.06.001 y lo concilia con la NC tipo B |

| Tipo | Situación | Diario y cuenta | Costo |
|---|---|---|---|
| **A** | Sin salida de almacén | DEV, 402.01.003 | Revierte la 205.06.003 |
| **B** | Con salida, unidades enteras | DEV, 402.01.001 | 107.06.001 |
| **C** | Bonificación | BON, 402.01.002 | Sin movimiento |

ML (06) y Walmart (03) usan las mismas cuentas por tipo. En las NC que timbra el marketplace, el diario es el suyo.

**Corrida en seco:** lanzar el flujo a mano con `dry_run = true`. 07 timbra: probar los cambios con `AMZ_ENTORNO=staging`.

**Promoción de Amazon (PR #100):** el 24-dic se liberaron 86 de las 93 devoluciones retenidas ($245,328.05); 5 esperan su `AUTOPROMO` y 2 están en `MANUAL_REVIEW` (SO10409955 y SO10459085).

**Correo a Finanzas:** `amz_alerta_nc_sin_conciliar_flow`, el día 2 a las 08:00, con las NC sin conciliar.

**Con Finanzas:** contracargos, reclamos A-to-Z y `DisbursementOnlyRefund` esperan motivo (`EN_ESPERA_MOTIVO`); FBA no registra retornos en Odoo. `LabmanLabelRefund` no se mina: no es una devolución al cliente.

---

# 12. Siguiente frente — Facturación del resto de marketplaces

Walmart, TikTok, Coppel y las muestras de $0 ya tienen flujo propio (ver abajo). **Piso, Mayoreo y Sitioweb los factura el 1a1** a público general con restricción de OUT.

Para los demás, el objetivo es el modelo de Amazon. Por marketplace, en su rama:

1. **Leer el `.html` de Finanzas** y reportar huecos: B2B/autofactura, envío, promociones, OUT, gracia.
2. **Identificar la fuente de cobro** y validarla contra el depósito antes de diseñar (regla 6).
3. **Perfilar el estado real en Odoo:** facturadas y por facturar por equipo (`odoo_new_sale_order_live`), quién factura hoy, globales.
4. **Proponer** estados, mapeo a Odoo y cuentas; luego reutilizar `_amz_common` como plantilla (conmutador `ENTORNO`, `OdooModelProxy`, blindajes).
5. **Al activar un flujo propio, sacar ese equipo del 1a1 en el mismo release** (como se hizo con Amazon el 1-oct). Entre los dos pasos nadie lo factura.

| Marketplace | Docs de Finanzas (`test/financial/…`) | Datos en `somos_reyes` |
|---|---|---|
| **Walmart** (facturación en producción) | `billing_processes/walmart/6. flujo_facturacion_walmart.html`, `credit_note_refund_processes/walmart/7. …` | `wm_financial_transactions_master` (FTM, qué se vendió), `wm_order_line` (UPC), `wm_payments_report` (cobros), `wm_fenix_invoices_report` (crawler, opcional). Además la API de Fénix y la descarga masiva del SAT, que no viven en `somos_reyes` |
| **TikTok** (facturación en producción) | `tiktok/10. …facturacion…`, `tiktok/11. …devoluciones…` | `tiktok_orders`, `tiktok_order_line`, `tiktok_order_transactions`, `tiktok_statements`, `tiktok_statement_transactions`, `tiktok_financial_transactions_master`, `tiktok_returns`, `tiktok_shop_tokens` (al día) |
| **Coppel** (facturación en producción) | `coppel/8. …facturacion…`, `coppel/9. …devoluciones…` | `coppel_orders`, `coppel_order_line`, `coppel_financial_transactions_master`, `coppel_refunds`, `coppel_shipments` (al día) |
| **Piso / Mayoreo / Sitioweb** | sin documento | solo Odoo (`odoo_new_pos_order` para piso) |
| **Elektra / Liverpool** | sin documento | catálogos y envíos; Liverpool con órdenes históricas |

## TikTok, Coppel y muestras de $0 — facturación en producción (desde el 24-dic-2026)

**Referencia completa:** `processes/.../billing_processes/marketplaces/README_MARKETPLACES.md`: reglas, estados, operación y pendientes.

- `mkp_billing_flow` corre `01_mkp_billing.py` tres veces (`MKP=TIKTOK`, `COPPEL`, `MUESTRAS`). Lo que cambia entre fuentes vive en `mkp_sources.py`.
- Push: timbramos a público general lo que pagó el cliente, haya salida o no. Muestras a $0.01 por pieza.
- **Primer día (24-dic):** 192 CFDI por $501,500.60 (TikTok 94, Coppel 95, muestras 3), igual a lo pagado. Los asientos no se revisaron en Odoo.
- Cobros y NC: sin desarrollar.
- Lo que quedó abierto está en la §13.

## Walmart — facturación en producción (desde el 7-dic-2026)

**Referencia completa:** `processes/.../walmart/README_WALMART.md`: fuentes, scripts, estados, respuestas de Finanzas y pendientes.

**Resumen:**
- `wm_billing_flow` corre a diario a las 10:30 CDMX la cadena 00 → 00b → 01 → 02 → 01 → 03 → 07 → 04 → 05, y manda a Finanzas el correo de 07 cuando cancela o importa algo. Usa la imagen `wonderbrands-python:v2.0` y lleva `WM_ENTORNO=prod`.
- El input `max_facturas` topa lo que crean 03, 07 y 04. Las filas de la tabla de control (`WALMART`, `WALMART_FENIX`, `SAT_DESCARGA`) están en el README.

**Pull: CFDI que timbró Walmart (Fénix, serie FI, ~8 % de las ventas; tres PAC en 2026).**
- **00b:** ETL de la API de Fénix. Dice qué líneas pidió facturar el cliente; la API no da el UUID.
- **02:** descarga masiva del SAT con la e.firma. El SAT acepta máximo 2 solicitudes con parámetros idénticos.
- **Ligado** CFDI ↔ línea: por folio, por hora de la petición o por tramo de folios. El crawler de Data es opcional.
- **03:** replica cada CFDI en el diario **WALM** con nombre `FI-<folio>`, el cliente del CFDI, la CxC 105.01.007 y el impuesto 14. **Nunca timbra** y solo replica si el SAT lo da `Vigente`. Los descuentos de Walmart se importan con el total del CFDI.
- Se importa desde noviembre. Abril a octubre se trasladó a mano en diciembre (`06_traslado_walm.py`; cifras en el README). **06 vuelve a publicar y Odoo regenera el costo** (cuenta y a veces importe): correr siempre `06b_corregir_cogs_traslado.py` después (ver README § 14-dic).

**Push: lo demás, a público general (04).**
- Ventas desde el 1-dic (`WM_PUSH_DESDE`), tras **7 días de gracia** desde la compra. Una venta anterior que siga sin factura (noviembre, pedidos de `WM_SOLO_PEDIDOS`) sale con fecha del día, sin gracia (Finanzas, 9-dic).
- **Candado:** si la marca de 00b tiene más de `WM_FENIX_MAX_HORAS` horas, 04 no emite nada, porque sin Fénix no sabe si el cliente pidió factura a Walmart. Lo mismo hace el candado B2 con los CFDI sin ligar.
- **Factura parcial:** si el cliente pidió a Walmart factura de solo algunas piezas, 01 crea las filas de sus CFDI y una fila `<pedido>:RESTO` con las demás piezas; 04 la emite a público general cuando los CFDI de Walmart ya están en Odoo. Aún no hay un caso real en producción: revisar el primero.
- **Día 1:** el 1 y 2 de cada mes lo pendiente del mes anterior sale con fecha del último día, sin gracia (`WM_DIAS_CIERRE_MES=2`). Corre por primera vez el 1-ene.
- Línea nuestra = `seller_id` 10001041851 (`WM_SELLER_IDS`) **o** vendedor SOMOS-REYES / Bodega Tlanepantla. Solo el `seller_id` dejaría fuera las líneas WFS.

**Lo que hay que saber:**
- **`DOBLE_CFDI`:** Walmart timbró y también hay una factura viva a público general. **Hasta el 31-dic-2026** (`WM_DOBLES_AUTO_HASTA`, saneamiento de Finanzas del 14-dic) **07 la cancela sola** con motivo 02 si pasa las cinco validaciones (README § 14-dic), importa los CFDI de Walmart en la misma corrida y manda el correo. **Desde 2027** 07 solo reporta. La regla nueva de Finanzas (mismo mes → cancelar; mes posterior → NC) está por desarrollar.
- **`ERROR` se reintenta hasta 3 veces** (01, 03 y 04), retomando el borrador del intento anterior. Agotado, sale en el control de 05 y se regresa a mano a su `PENDING_*` (README § Tabla de control). 04 también reintenta un timbrado fallido dentro de las 72 h.
- **Varios CFDI en una SO** son normales: Walmart timbra uno por pieza. Si Odoo rechaza el segundo, queda en `WM_NOMINATIVA_UNICA` y 03 lo reintenta en cada corrida.
- **Fénix 403 en Kestra** = usuario válido sin el rol de API. 401 = credenciales malas. Se diagnostica con `test/.../walmart/kestra/diag_fenix_403.yml`. Los secrets van en el `.env` del EC2, en base64 y sin salto de línea.
- **Data:** FTM y `wm_order_line` deben estar cargadas antes de las 10:30.
- **Cobros (diario WMT, transitoria 102.03.008):** no hay flujo en `main`. Finanzas los aplica a mano.
- **Notas de crédito: en `processes/`, apagadas, con visto bueno de Finanzas para el piloto (30-dic-2026).** `wm_credit_notes_flow` lleva el trigger desactivado y `dry_run` en `true`. Referencia: `processes/.../credit_note_refund_processes/walmart/README_NC_WALMART.md`.
  - 01 → 02 → 03 → 04 → 05, en `mkp_refunds_*` con `marketplace='WALMART'`. Una NC por pieza devuelta, `AUTONC:<pedido>:<devolución>:<línea>`, en DEV (A/B) o BON (C). WMNC es solo para NC que timbre Walmart.
  - Finanzas aprobó las NC sobre facturas FI y globales, y que el retorno pase a la 107.06.001 exista o no la NC.
  - **Las devoluciones hasta noviembre las emite el cierre fiscal (Grupo 1), agrupadas.** Marcarlas con `NC_CIERRE_2026` antes de emitir diciembre completo. SO10094841 y SO10250722 no se emiten (`NC_DE_OTROS`).
  - 04 de facturación usa `facturas_existentes(..., con_devoluciones=True)` para no refacturar una venta devuelta: no quitarlo.
  - Para encenderlas falta: el piloto de 10 NC (primer timbrado real), que Finanzas lo valide y marcar el Grupo 1.
- El 1a1 sigue excluyendo `Team_Walmart`.

**Preguntas a resolver antes de empezar:**
- **Salderos:** ¿debe excluirse? El nombre del filtro del 1a1 no coincide.
- **Piso:** ¿es POS?
- **Mayoreo y Sitioweb:** ¿siguen en el 1a1 o pasan al modelo nuevo?

---

# 13. Pendientes

**Finanzas:**
- 🟡 Amazon: motivo de contracargos y `DisbursementOnlyRefund`; retornos de FBA; lo que quedó abierto del barrido (`BARRIDO_DIC_AMAZON.md`).
- 🟡 Walmart: barrido 2026 y regla de dobles de 2027 (mismo mes → cancelar; mes posterior → NC), después de su auditoría. Los dobles de 2026 los cancela 07 solo (§12).
- 🟡 Amazon: estados de cuenta del 30-jul (`27044880571`) y 06-ago (`27172333181`), para validar la deduplicación contra banco.
- 🟡 Walmart: respuestas para encender las NC (`README_NC_WALMART.md`); cuentas de comisión, envío, killers, WFS y retenciones para los cobros.
- 🟡 TikTok: OK para facturar 55 ventas del 31-oct ($47,803.91, `LISTA_PREVIA`).
- 🟡 TikTok, Coppel y muestras: cancelar 19, 1 y 378 facturas que el 1a1 publicó sin CFDI (`FACTURA_SIN_TIMBRE`); el flujo las reemite.
- 🟡 Amazon: si los AB del barrido histórico se excluyen del cierre de la 205.06.003 del 2-ene. Hoy el código no los excluye.
- 🟡 Salderos, Piso, Mayoreo y Sitioweb: preguntas al final de la §12.

**Técnicos:**
- 🔴 Walmart, **25-dic 10:30**: revisar que entren los 120 CFDI que faltan y el borrador FI-5361 (SO10490087). Después, vaciar `WM_SO_PRIMERO` por PR.
- 🔴 Amazon: antes del **2-ene 09:00**, corregir el correo de `amz_cierre_mercFacNoEnv_flow` en seco (§10).
- 🔴 Walmart: el **1-ene** vence la regla de dobles de 2026 (`WM_DOBLES_AUTO_HASTA`) y corre por primera vez el cierre de mes de 04. Revisar esa corrida.
- 🟡 SO10390187 (Coppel, INV/2026/316336, $100): el PAC la rechaza (CFDI40165) porque la unidad de medida del producto no tiene clave del SAT. SO10491747 (TikTok): en `TOTAL_DIFF`.
- 🟡 MeLi: confirmación de Tech para encender `LIGAR_SO`; revisar las 2 órdenes sin relación 04 (§9).
- 🟡 Choques de horario en Odoo (§5).
- 🟡 IVA al cobro: el 1a1 sigue con el impuesto 38 (Piso, Mayoreo y Sitioweb).
- 🟡 Acceso de lectura a Odoo 15 para el histórico.
- 🟡 Campos personalizados en `account.move` (admin de Odoo).
- 🟡 Índices: `amz_transactions(order_id)`, `amz_transaction_items(order_adjustment_item_id)`.
- 🟡 Data: carga diaria de FTM y `wm_order_line` antes de las 10:30, con aviso si falla.
- 🟡 Will / Demian: cancelar las 66 SO de pedidos de Walmart cancelados.
- ⏸️ Anular automáticamente las `B2B_FACTURADA_PG`.

---

# 14. Verificación de código

```powershell
cd "...\test\financial\billing_processes\amazon"
..\..\..\..\.venv\Scripts\python.exe -m py_compile _amz_common.py 01_amz_billing.py 02_miner_amz_payments.py 03_loader_amz_payments.py
```

Al pasar a producción, comparar las dos copias (`diff -q test/... processes/...`).

**No afirmes que un script está verificado si no lo pudiste ejecutar.** Di qué revisaste y qué no.
