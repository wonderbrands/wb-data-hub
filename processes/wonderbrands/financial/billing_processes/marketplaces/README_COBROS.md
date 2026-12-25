# Cobros de TikTok y Coppel

**Estado (24-dic-2026): construido, probado en la base de pruebas y APAGADO.** Falta que Finanzas fije la fecha de arranque.

Registra en Odoo un pago por factura con lo que TikTok y Coppel ya nos pagaron. Reglas: playbook v0.78, 3.4, 4.5.2, F-77, F-81, F-84 y F-87.

| Archivo | Qué hace |
|---|---|
| `02_mkp_carga_pagos_coppel.py` | Carga el reporte de pago de Coppel de Drive a `somos_reyes.coppel_payment_report` |
| `03_mkp_miner_cobros.py` | Deja una fila por orden y liquidación en `finance.mkp_payments_{staging,prod}` |
| `04_mkp_loader_cobros.py` | Aplica cada cobro en Odoo |
| `_mkp_cobros.py` | Fecha de arranque, estados, memo y lectura de las fuentes |

En `test/` están además `test_mkp_cobros.py` (pruebas simuladas, sin red) y `00_diag_mkp_cobros.py` (qué se aplicaría en producción, solo `SELECT`). Todo corre **en seco** salvo `MKP_COBROS_DRY_RUN=0`. 02 escribe en la tabla real, así que además exige `MKP_ENTORNO=prod`.

## Asientos

| | Diario | Debe | Haber |
|---|---|---|---|
| Cobro de TikTok | TTK | 102.03.010 | 105.01.011 |
| Cobro de Coppel | CPL | 102.03.009 | 105.01.009 |
| Diferencia de hasta $1.00 | el del cobro | en el mismo pago, contra 704.23.001 | |
| Cupón que paga TikTok | TTK | 102.03.010, cupón completo | 403.01.004 (cupón / 1.16) y 208.01.001 (su IVA) |

- **Fecha:** la del pago del marketplace. TikTok, `payment_time` del statement en hora de CDMX; Coppel, FECHA CORTE.
- **IVA:** si la factura lleva el impuesto al cobro (39), Odoo crea el asiento CBMX 209.01.001 → 208.01.001. Las del 1a1 llevan el 38 y no lo generan. El loader comprueba las dos cosas.
- **Fuera de esta fase:** comisiones, envío, guías, retenciones, el depósito en banco y la devolución de retención. Por eso la cuenta puente queda con saldo.

## Fecha de arranque

`MKP_COBROS_DESDE` es obligatoria, una por marketplace, y no tiene valor por defecto.

Contabilidad registra los depósitos en **un asiento global por mes** contra la cuenta por cobrar. En la copia de Odoo del 7-dic, el de octubre es igual al centavo a estas fuentes:

| Octubre 2026 | Asiento global en Odoo | Nuestra fuente |
|---|---:|---:|
| TikTok (105.01.011) | 8,592,979.21 | 8,592,979.21 (neto de los 235 statements pagados en octubre) |
| Coppel (105.01.009) | 5,360,859.76 | 5,360,859.76 (los cuatro cortes de octubre) |

Consecuencias:
- El arranque tiene que ser **día 1 de un mes** cuyo asiento global todavía no se haya hecho contra la cuenta por cobrar.
- Desde ese mes, el depósito se registra contra la **102.03.010 / 102.03.009**. Si se registra contra la cuenta por cobrar, esta recibe el abono dos veces y el saldo de las facturas no lo delata.
- No se puede mover hacia atrás una vez encendido.

**Propuesta: 1-dic-2026** para los dos, si Finanzas confirma que los depósitos de diciembre no se han registrado contra la cuenta por cobrar. Si ya se registraron, 1-ene-2027.

## Qué se aplica y qué no

El cobro salda la factura completa o no se aplica. No hay pagos parciales.

| Estado | Qué significa | Qué sigue |
|---|---|---|
| `PENDING` | Por aplicar | Lo toma 04 |
| `ODOO_PAID` | Aplicado y comprobado en Odoo | Final. Si Finanzas cancela el pago, se vuelve a aplicar solo (30 días) |
| `ALREADY_PAID` | La factura ya no tenía saldo (por ejemplo, tiene nota de crédito) | Final |
| `PAGO_DOBLE` | Segundo pago de una orden ya pagada, aunque el primero sea anterior al arranque | Finanzas reclama. Se avisa al detectarlo y sale en el CSV de cada corrida |
| `DEVOLUCION` | Importe negativo | Insumo del flujo de notas de crédito |
| `NO_INVOICE` | Sin SO, sin factura, en borrador o `FACTURA_SIN_CFDI` | Se revisa cada 12 h. Con más de 7 días desde el pago sale en Slack en cada corrida |
| `PERIODO_CERRADO` | La fecha del pago está bloqueada en Odoo | Se aplica solo cuando Finanzas abra el periodo; se revisa cada 12 h |
| `CXC_INCORRECTA` | La factura está en otra cuenta por cobrar | Contabilidad corrige; se revisa cada 72 h |
| `MONTO_DIFF` | Diferencia mayor a $1. Causas: `CUPON_FACTURADO`, `ENVIO_NO_FACTURADO`, `REEMBOLSO_EN_LA_LIQUIDACION`, `REEMBOLSO_SIN_EXPLICAR`, `PAGADO_DE_MENOS`, `PAGADO_DE_MAS`, `SIN_ORDEN` | Se revisa cada 72 h |
| `FACTURA_REVISAR` | `VARIAS_FACTURAS`, `FACTURA_GLOBAL`, `CON_ABONOS` o `CANCELADA_EN_SAT` | Se revisa cada 72 h |
| `ERROR` | Odoo rechazó la operación. La nota dice `INTENTO n/3` | Se reintenta a las 12 h, hasta 3 veces. Después espera a `reintentar_errores` |
| `COBRO_INCIERTO` | Se perdió la respuesta de Odoo | Pasadas 2 h se busca el memo y se completa lo que falte |
| `COBRO_REVISAR` | Se escribió y no quedó como se esperaba | A mano. No se reintenta. Se recuerda en cada corrida |
| `RETIRADO` | Finanzas corrigió el reporte de Coppel y el renglón ya no viene | Final, salvo que vuelva a aparecer. Si era el primer pago de una orden con dos, el segundo se reabre solo |

**`CUPON_FACTURADO`:** desde diciembre la SO de TikTok llega con el cupón sumado y el 1a1 lo facturó (277 facturas, $746,869.35 al 24-dic). Por defecto se retienen. Con `MKP_CUPON_FACTURADO=aplicar` la factura se cobra completa y el cupón no se asienta aparte. Lo decide Finanzas.

**`REEMBOLSO_EN_LA_LIQUIDACION`:** TikTok pagó la venta y descontó un reembolso parcial en el mismo statement (6 casos del 1 al 24-dic, $19,400.46). Siempre se cumple *pagado + reembolso = factura + cupón*. El cobro espera la nota de crédito `AUTONC:` por la parte del cliente y con ella salda el resto de la factura. El cupón se asienta sin la parte que TikTok recuperó. Ejemplo, orden 587172470412707373: factura 2,639.00; NC 263.90; cobro 2,375.10; cupón 30.00 − 3.00 = 27.00; pagado 2,402.10.

- **De dónde sale cada parte:** `tiktok_returns`. Lo descontado es `refund_subtotal` + `product_platform_discount` (en `discount_amount`), exacto en las 207 liquidaciones con devolución desde octubre. No se reparte en proporción a la orden, porque el cupón va por línea: en 587466136180786435 la proporción daría 37.79 y TikTok recuperó 88.72.
- **Varias devoluciones en la orden:** se toman solo las que suman lo descontado en esa liquidación. Si dos combinaciones distintas lo explican, no se elige.
- **`REEMBOLSO_SIN_EXPLICAR`:** la devolución aún no está cargada, no cuadra al centavo o las notas de crédito no corresponden. No se aplica y se revisa cada 72 h.

**`PERIODO_CERRADO`:** se toma el más reciente de los cuatro bloqueos de Odoo (ejercicio, impuestos, ventas y definitivo), con las excepciones del usuario del flujo. El de ventas no aplica a un diario de banco, así que un mes cerrado solo para ventas también retiene los cobros. Es a propósito, igual que en Mercado Libre: retener no daña y el cobro sale solo al abrir.

## Contra el doble cobro

1. Memo único por orden y liquidación.
2. Antes de escribir se busca ese memo en Odoo y se relee el saldo. Si la lectura falla, no se escribe.
3. Una escritura sin respuesta nunca se repite: se busca el pago.
4. Después de escribir se comprueban pago, asiento, saldo, IVA y cupón, y que los tres lleven la fecha pedida. Odoo no rechaza un pago con fecha bloqueada: deja su asiento con fecha de hoy.
5. Pago más cupón tiene que ser todo lo que pagó el marketplace. Si el cupón cambió en la fuente entre dos intentos, la fila queda en `COBRO_REVISAR`.
6. Tres fallos seguidos detienen esa fuente; la otra corre igual y el flujo falla al final.
7. Kestra: `concurrency: 1`, `FAIL`, sin retry.

## Para el flujo de notas de crédito

| Dato | Forma |
|---|---|
| Pago en Odoo | `account.payment`, diario TTK o CPL, `memo` = `TTK <statement_id>:<order_id>` o `CPL <AAAA-MM-DD>:<pedido>` |
| Cupón en Odoo | `account.move`, diario TTK, `ref` = `AUTOCUPON:<statement_id>:<order_id>` |
| Fila de control | `finance.mkp_payments_*`, `marketplace` TIKTOK o COPPEL, `payment_id` = lo que sigue al prefijo del memo, `mkp_order_id` = orden |

- **`ODOO_PAID`** (con el pago vivo en Odoo): la venta se cobró en la cuenta puente. El reverso va contra la 102.03.010 / 102.03.009, y el del cupón contra 403.01.004 y 208.01.001.
- **Cualquier otro estado, o sin fila:** este flujo no la cobró. La NC se concilia contra su factura. Si después llega el cobro, encuentra la factura sin saldo y queda en `ALREADY_PAID`.
- **Pagada antes del arranque:** no hay fila y la factura sigue abierta, pero el dinero **sí** entró, en el depósito global. No significa "no cobrada".
- **`COBRO_INCIERTO` y `COBRO_REVISAR`:** esperar; no revertir.
- Las filas `DEVOLUCION` traen el reembolso con importe negativo. TikTok usa el mismo formato de `payment_id`; Coppel agrega `:DEV`.
- No conciliar una NC contra una factura cuya fila esté en `PROCESSING`.
- **Reembolso parcial en la misma liquidación:** conciliar la NC con su factura (`ref` `AUTONC:…` y `reversed_entry_id` lleno). El cobro la reconoce y aplica solo el resto. El cupón queda asentado neto: no hace falta `AUTOCUPONREV`.

## Fuentes

**TikTok** (`tiktok_statements` + `tiktok_order_transactions`):
- Los 464 statements desde octubre cuadran al centavo con la suma de sus órdenes. Un statement que no cuadre no se cobra y se avisa.
- 298 de 298 pagos coinciden con `tiktok_payments`, pero esa tabla **no se carga desde el 12-jun-2026**.
- No se usa `tiktok_financial_transactions_master`: 796 de 12,098 cobros no coinciden con el statement.
- Solo cuentan los statements `PAID`. Ninguna orden ha tenido dos pagos positivos.

**Coppel** (reporte de pago, sin API):
- Finanzas deja el archivo en Drive, en "Coppel - Reporte de pagos". 02 revisa la carpeta y carga cada archivo una vez, completo o nada.
- **Archivo corregido:** hay que subirlo con el mismo nombre. Los renglones que ya no vienen se retiran. Los ya cobrados no se tocan y se avisan. Los que pudieron cobrarse (`ERROR`, `COBRO_INCIERTO`, `PERIODO_CERRADO`, `PROCESSING`) pasan a `COBRO_REVISAR`: ni se retiran ni se aplican.
- **Reemplazo rechazado:** no se carga si no coincide ningún renglón, o si faltan más del 10 % (y más de 5). Si es otro corte, hay que subirlo con otro nombre. Si es el mismo corte con la fecha corregida, **no basta con otro nombre**: los renglones con la fecha equivocada seguirían vivos y se cobrarían. Data tiene que retirarlos antes.
- **Archivo ajeno en la carpeta:** se ignora con aviso. Un reporte que no se puede leer hace fallar el flujo al final, después de cargar los demás.
- **En seco,** 02 deja lo que leyó en `MKP_COPPEL_PREVIO` y 03 y 04 lo toman en cuenta: se puede revisar un corte nuevo antes de guardarlo.
- 4,514 de 4,515 ventas de octubre y noviembre coinciden con la orden a ±$1.
- Hay corte los días 1, 8, 16 y 24. Si falta uno, el flujo avisa a los 3 días por Slack y no inventa nada. **Al 24-dic faltan los del 1, 8 y 16 de diciembre.**

## Operación

- **Horario al encenderlo:** 08:20 CDMX, después de `mkp_billing_flow`.
- **Tiempo:** unos 2 segundos por cobro. Tope de 300 por fuente y corrida.
- **Reporte:** `cobros_tiktok.csv` y `cobros_coppel.csv` en las salidas de Kestra. Incluyen lo abierto de corridas anteriores que nadie va a resolver solo: `PAGO_DOBLE`, `COBRO_REVISAR`, `ERROR` agotado y pagos con más de 7 días sin factura.
- **Turnos perdidos:** el trigger lleva `recoverMissedSchedules: NONE`, para que al encenderlo no lance una corrida atrasada. El valor por defecto de Kestra es `ALL`, así que no hay que borrar la línea.

**Para encenderlo:**
1. Finanzas fija las fechas de arranque y confirma cómo registrará los depósitos desde ese mes.
2. Corrida manual en seco en Kestra con esas fechas. Es la primera que lee Odoo de producción: revisar los CSV. También confirma que `GOOGLE_CREDS_TIKTOK_JSON` lee la carpeta de Coppel.
3. Corrida manual con `dry_run` = no y `max_cobros` = `5`. Finanzas revisa los asientos.
4. PR con las fechas y `dry_run: false` como valores por defecto y el trigger encendido.

## Probado y sin probar

**En Odoo de pruebas** (24-dic, `somosreyes-test-7-12-2026-43498578`), con los asientos revisados línea por línea:
- 12 cobros: exactos, con centavos a favor y en contra, con cupón, con impuesto 39 y con impuesto 38, y dos con reembolso parcial y su nota de crédito.
- Retenidos: factura en otra cuenta, importe que no cuadra, factura ya reembolsada y fecha en periodo cerrado.
- Repetición: filas regresadas a pendiente, asiento de cupón cancelado y pago cancelado. No se duplicó nada.
- Sin el control de periodo cerrado, Odoo dejó el pago con fecha 15-mar y su asiento con fecha 24-dic; la comprobación posterior lo detectó.
- En seco contra esa base: unos 2,570 cobros de TikTok en menos de 30 segundos.

**Con el archivo real de Coppel:** el lector da las mismas 5,990 filas que ya están en la tabla.

**Simulado:** respuesta perdida de Odoo, saldo que cambia durante la corrida, búsqueda que falla, cupón que cambia entre intentos, tres fallos seguidos, archivo de Coppel corregido o ajeno, y que una fuente no frene a la otra.

**Sin probar:** nada en Odoo de producción, el flujo en Kestra, el permiso de `kestra_bot` para escribir y borrar en `somos_reyes.coppel_payment_report`, la carga corregida contra MySQL real y un corte de Coppel de diciembre.
