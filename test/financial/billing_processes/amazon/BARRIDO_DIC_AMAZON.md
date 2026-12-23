# Barrido histórico de Amazon — diciembre 2026 (lotes 1 a 3)

**Fuentes:**
- Correo a Jero del 9-dic (`finanzas_9dic/correo_jero_9dic.html`).
- Respuesta de Jero del 10-dic (`finanzas_10dic/Amazon_respuesta_Sergio_10dic_verificacion_2026-12-10.xlsx`): sus criterios son **cerrados**.
- La base `base_barrido_diferencias_20261207.xlsx`: 6,129 órdenes con diferencia, en la columna `lote_barrido`.

**Rama:** `feat/barrido-historico-amazon-dic`. Los scripts van solo en esta carpeta. Las salidas van a `barrido_dic/` y no se versionan (los `.json` no los cubre `.gitignore`).

**Reglas de ejecución:**
- Orden 1 → 2 → 3. Cada lote sale cuando está listo y probado; el 21-dic no se programa nada.
- Primero la simulación; Sergio aprueba cada corrida en producción.
- Al terminar cada lote, aviso a Finanzas con un CSV por orden.
- Lo nuevo que aparezca se anota para la auditoría final; no se rediseña.

**Seguimiento:** `finanzas_9dic/PLAN_BARRIDO.md`.

## 0. Estado al 23-dic (manda sobre lo de abajo)

Los tres lotes se ejecutaron en producción entre el 15 y el 23-dic. Las secciones siguientes describen la preparación del 14-dic.

- **Lote 2, segunda pasada (23-dic):** `32 --resto` emitió las 27 NC que faltaban y `37` registró sus 79 AB. Los SKU de Odoo 15 van con su producto equivalente (`SKU_EQUIVALENTE`) o con el genérico `BON_SRV`.
- **`41_lote3_resto_globales.py`:** lo que quedaba de las globales del lote 3.
- **`42_ncab_historicas.py`:** NCAB-11 a 52. 32 registradas; 10 sembradas para el flujo de NC.
- **`43_ab_de_dos_envios.py`:** pedidos con dos AB. **Detenido:** desde el 18-dic Odoo solo permite un CFDI nominativo vigente por pedido. AB-864 está en borrador y faltan SO10189345 y SO10201262, a la espera de la excepción de Finanzas.
- **`44_verificar_ncab_flujo.py`:** solo lectura; dice si el flujo emitió las 10 NCAB sembradas.

## 1. Estado (14-dic)

Todo está probado en la copia del 7-dic. Desde la sesión no se puede correr en producción, porque el clasificador bloquea el acceso a Odoo prod. Lo corre Sergio con `finanzas_9dic/RUNBOOK_PROD.md`.

| Pieza | Script | Estado |
|---|---|---|
| Funciones comunes | `_barrido_dic.py` | Listo. Lleva las SO que atiende Finanzas y los documentos de Odoo 15 que cancela Finanzas (126899, 129037 y 125541) |
| Revalidación de los lotes 1 y 2 (solo lectura) | `30_revalidar_barrido.py` | Listo |
| Lote 1: cancelar los CFDI sobrantes (motivo 02) | `31_lote1_cancelar.py` | Simulación probada. La escritura no se puede probar en la copia: candado al 30-sep y PAC de pruebas |
| Lote 1: registrar el AB con su fecha | `35_lote1_registrar_ab.py` | Probado (AB-1478). `--verificar` trae lo facturado en la SO para el aviso |
| Lote 2: estado SAT de los documentos con NC | `36_lote2_sat_globales.py` | Los 109 documentos están Vigentes |
| Lote 2: NC por global y NC individuales | `32_lote2_nc.py` | Probado (RDEV/2026/01061, 01062 y 01066 a 01068) |
| Lote 2: AB de las duplicadas en diciembre y conciliación NC-AB en Odoo 15 | `37_lote2_registrar_ab.py` | Probado: AB-470, 573, 574 y 658; los de Odoo 15 quedaron conciliados con su NC |
| Lote 2: NC de las 2 Business con reembolso | `38_lote2_nc_business.py` | Probado: tipo A (RDEV/2026/01063) y tipo B (01064 y 01065) |
| Lote 3: foto, cancelación y facturas de la global A | `33_lote3_globales.py` | Probado: INV/2026/160504 cancelada y refacturada en INV/2026/305031, con el mismo costo conciliado con la salida |
| Lote 3: facturas de la global B | `39_lote3_global_b.py` | Simulación en la copia |
| Lote 3: emitir las globales A y B | `40_lote3_emitir_globales.py` | Probado hasta el PAC: la copia arma el XML y el PAC de pruebas rechaza con 702 |
| Avisos por lote | `34_aviso_lote.py` | Lotes 1, 2 y 3 |

## 2. Cómo se corre (producción, lo corre Sergio)

Paso a paso, con lo esperado y cuándo parar: `finanzas_9dic/RUNBOOK_PROD.md`.

- `--aplicar` solo ejecuta lo que dejó la **simulación más reciente**, si sigue igual al releerlo. Lo que cambió va a REVISAR.
- No se corre de 02:30 a 04:30 ni de 15:00 a 16:30 (CDMX), porque a esas horas corre el flujo de Amazon. Kestra no protege a estos scripts con su exclusión mutua.
- Antes de escribir, cada script **verifica el candado de Odoo**. Si el mes está cerrado, no escribe.
- Plazo con Jero: lo que escribe de abril a octubre (lote 1, más la foto y la cancelación del lote 3) va antes del miércoles 16-dic. Lo que va con fecha de diciembre sale antes de fin de año.

## 3. Criterios cerrados (correo del 9-dic y respuesta de Jero del 10-dic)

Reemplazan a las decisiones D1, D2, D4, D6 y D7 del 9-dic. D3, D5 y D8 siguen.

| # | Criterio | Dónde vive |
|---|---|---|
| 1 | Odoo 18 está abierto de abril a diciembre (candado al 31-mar; Jero, 11-dic). El aviso de periodos ya no se manda. Enero a marzo están en Odoo 15 | Candado en cada script |
| 2 | Toda factura y NC va ligada a la línea de venta de la SO. SO de Odoo 15: producto por SKU y sin liga. La orden de Amazon y la SO van en la descripción de cada línea. No se usa el producto de servicio | 32 y 35 |
| 3 | El AB se registra dentro del lote. Si nuestro documento se cancela, va con su fecha; si recibe NC de diciembre, va en diciembre. Los AB de órdenes de Odoo 15 van en AMZB de Odoo 18, en diciembre (Jero, 11-dic): nada contra Odoo 15. Los 6 AB de SO4084628 y SO4115191 esperan a que Finanzas cancele ante el SAT INV/8202/129037 e INV/8202/126899. En Odoo 15, la NC y el AB de la misma orden se concilian en la 105.01.006 (14-dic) | 35, 37 |
| 4 | Odoo 15: INV/8202/126899, 129037 y 125541 los cancela Finanzas (salen del barrido). INV/8202/129429 se conserva. INV/2026/00125 se cancela en el lote 1 | `_barrido_dic`, 30 |
| 5 | Entre dos nominativas se conserva la refactura de Finanzas y se cancela la del portal. Las 10 SO que Finanzas ya está cancelando salen del barrido | 30 (INVERTIDA y EXCLUIDA) |
| 6 | Las Business anteriores al 27-nov con reembolso no se cancelan: llevan nuestra NC. INV/2026/306233 es tipo A e INV/2026/306235 tipo B; aplica también a las 21 de la global B. Cuentas 402.01.003 (A) y 402.01.001 (B); costo según la regla A/B de 07 | 38 |
| 7 | En el lote 3 también se cancelan en Odoo las 45 publicadas sin UUID ($110,687.75), que entran en la global A | 33 |
| 8 | Global B: las 860 sin documento, las 46 parciales, el envío (571) y las SO que creó Yuju, por lo que **cobró Amazon**. Una Business con reembolso total no entra. Se excluye lo que el flujo ya facturó, revalidando justo antes de crear | 39 |
| 9 | Antes del lote 2 se consulta al SAT el estado de las globales de Odoo 15 con NC | 36 |
| D3 | Cuenta de las NC: devoluciones a 402.01.001; duplicados y canceladas sin cobro a 402.01.003. Sin movimiento de costo | 32 |
| D5 | Las NC contra Odoo 15 quedan con saldo a favor en la 105.01.006 y van al ajuste de la CxC de diciembre (H-5) | 32 |
| D8 | Lote 3: una factura por SO más la global nativa de Odoo, periodicidad mensual (04), mes 12 | 33, 39 y 40 |

## 4. Lo que dice la revalidación (copia del 7-dic, con los criterios del 10-dic)

| Lote | Acción | Estado | Filas | Importe |
|---|---|---|---|---|
| 1 | Cancelar | OK | 188 | $448,524.70 |
| | | INVERTIDA | 1 | $9,399.00 |
| | | EXCLUIDA (Finanzas) | 8 | $33,256.28 |
| | | SIN_CAMBIO (refacturaciones del portal) | 36 | $159,959.61 |
| | | REVISAR (ya tiene NC) | 1 | $5,149.00 |
| 2 | NC por global | OK | 1,361 | $2,920,863.07 |
| | | SIN_CAMBIO (NC por UUID que la base no veía) | 370 | $727,213.35 |
| | | REVISAR | 5 | $6,704.25 |
| | NC individual | OK | 835 | $1,996,219.44 |
| | | FLUJO_NC (la emite el flujo de NC) | 611 | $1,682,119.00 |
| | | EXCLUIDA | 3 | $17,997.75 |

**Detalles:**
- **Lote 1, AB:** 187 de las 189 cancelaciones dejan como único comprobante el AB, que no está en Odoo. Lo registra 35 con su fecha, de abril a septiembre.
- **SAT:** los 109 documentos con NC están Vigentes: 65 globales de Odoo 15, 3 individuales de Odoo 15 y 41 globales de Odoo 18. Finanzas contaba 63 globales de Odoo 15; se reconcilia con la corrida de producción.
- **SKU que no existen en Odoo 18:** algunas órdenes de Odoo 15 tienen productos sin equivalente (FOLTA-180, CEC2NVOLT, SOLOSPRING20, LIV-GARDEN4-NEG-AMZ, TOPPER2M). Quedan en REVISAR y van a la auditoría.

## 5. Mecánica

**35 (AB del lote 1):**
- Llama a 01 en el mismo proceso con `AMZ_ORDER_IDS` y usa su camino B2B: AMZB, nombre AB-folio, UUID sin timbrar, SO ligada, CxC 105.01.006, conciliación de la 205.06.003 y fecha del CFDI.
- Corre primero solo el miner. Toda orden que no quede en PENDING_B2B_LINK pasa a BARRIDO_REVISAR, para que la corrida normal de 01 no le timbre una factura a público general. Después corre el loader.
- Dentro del proceso, `DO_STAMPING=False` y `comando_linea` agrega la orden y la SO a la descripción. El archivo 01 no cambia.

**32 (NC del lote 2):**
- Una NC por documento: diario DEV, uso S01, PUE, relación 01 con el UUID y `ref = AUTONC:BARRIDO:<documento>`.
- Líneas por orden:
  - si la NC es por lo facturado de la orden, sus mismas líneas;
  - si es por N piezas de una línea, esa línea por N piezas;
  - si es otro importe parcial, el producto principal por 1 pieza.
- Impuesto: el del documento; contra Odoo 15, el 38.
- Se publica con `move_reverse_cancel`, como 07, para que Odoo no agregue líneas de costo (probado en la copia: sin ese contexto, Odoo carga 205.06.003 y abona 501.01.001).
- Después se pone `reversed_entry_id` y se concilia con el documento si su saldo la cubre. Contra Odoo 15 queda con saldo a favor en la 105.01.006.

**37 (AB del lote 2):**
- Va solo a las órdenes duplicadas en una global con NC de 32 ya publicada.
- El AB va en AMZB con el nombre AB-folio, la fecha de factura del CFDI, la fecha contable de diciembre y el UUID, sin timbrar y sin costo.
- Las líneas salen de la NC de esa orden (producto, piezas y liga a la SO si es de Odoo 18). Con varios AB, se reparten por el emparejamiento de envíos de 01.
- En las órdenes de Odoo 15 se concilia el AB contra la NC (o su parte de la global) en la 105.01.006. La CBMX pasa el IVA del AB de la 209 a la 208, y Odoo marca el AB como "reversed".

**38 (NC de las 2 Business):** usa el procedimiento de 07, con su regla A/B de costo: el tipo A regresa a la 205.06.003 y el tipo B va a la 107.06.001.

**33 (lote 3, global A):**
- **Costo.** Cancelar en Odoo 18 borra las líneas de costo de las globales INV/2026/03617 e INV/2026/01076: son 961 partidas en la 107.05.001, conciliadas con las salidas de mayo y junio.
- **Foto.** Antes de cancelar, `--fase foto` guarda por SO sus líneas y su costo. El costo se asigna a cada SO por la conciliación parcial: la partida conciliada lleva a la salida, la salida a `stock.move.sale_line_id` y de ahí a la SO.
- **Cancelar.** `button_draft` + `button_cancel`, sin SAT, porque no tienen UUID.
- **Facturas.** Una factura por SO, `AUTOINV:<SO>`, con fecha de diciembre, CxC 105.01.006 y líneas ligadas a la SO. Lleva el mismo costo copiado y se publica con `move_reverse_cancel`; después ese costo se concilia con la misma salida.
- **Reapertura.** 3 SO de ese grupo están en `mkp_billing_prod`. La refactura va en la misma ventana que la cancelación; si no, 01 las reabre.

**39 (lote 3, global B):**
- Una factura de diciembre por SO, por lo cobrado:
  - **COMPLETA:** lo pendiente de la SO, o las piezas que cuadran con lo cobrado.
  - **ENVIO:** C-ENVIO, que se liga a la SO como en 01.
  - **DIFERENCIA:** el producto principal, sin liga ni costo.
- Costo de las SO de Odoo 18:
  - con salida hecha, el de la salida, conciliado con ella;
  - sin salida, el que pone Odoo al publicar.
- Las SO de Odoo 15 van sin costo en Odoo 18.
- Las SO en borrador o canceladas van sin ligar: no se confirma una SO histórica porque eso crearía una entrega nueva.

**40 (globales):**
- Usa el asistente nativo `l10n_mx_edi.global_invoice.create` (`move_ids`, periodicidad 04), que arma un Concepto por factura con InformacionGlobal 04/12/2026.
- La llamada responde "cannot marshal None", así que el resultado se confirma leyendo `l10n_mx_edi.document`.
- Si el PAC rechaza, para. Las facturas con un intento fallido no entran a una global nueva: se reintenta desde ese documento en Odoo.
