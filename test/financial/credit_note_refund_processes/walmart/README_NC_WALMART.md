# Notas de crédito de Walmart

**Estado (24-dic-2026): apagado, listo para un piloto.** En `main` desde el PR #97; ajustado al playbook v0.78 en la rama `feat/walmart-nc-piloto`. Scripts en `processes/` (copia idéntica en `test/`) y flujo `wm_credit_notes_flow` con el trigger desactivado y `dry_run` en `true`. El miner y el clasificador ya corrieron contra `mkp_refunds_prod` (23-dic: 977 devoluciones; 850 clasificadas, 110 sin SO y 17 en espera). No se ha emitido ninguna NC. Ver "Para encenderlo".

## Qué hace

| Script | Hace | Escribe en |
|---|---|---|
| `_wm_nc_common.py` | Tabla, estados, fechas y cuentas propias de las NC. Lo demás sale de `billing_processes/walmart/_wm_common.py` | — |
| `01_miner_wm_refunds.py` | Registra las devoluciones completadas y las cancelaciones con factura | MySQL |
| `02_clasificador_wm_refunds.py` | Asigna la SO de Odoo 18 y el tipo A/B/C | MySQL |
| `03_loader_wm_credit_notes.py` | Crea, publica y timbra la NC, sin conciliar | Odoo y MySQL |
| `04_conciliacion_wm_nc.py` | Concilia la NC con su factura si Walmart no pagó la venta, o con el reverso del cobro si la pagó (apagado, ver abajo) | Odoo y MySQL |
| `05_retornos_wm.py` | Reclasifica el producto que regresó y cierra la 107.06.001. Reporta lo que salió, regresó y sigue sin factura | Odoo |
| `test_nc_wm.py` (solo en `test/`) | 8 pruebas de las reglas, sin Odoo ni MySQL | — |
| `flows/…/walmart/wm_credit_notes_flow.yml` | Flujo, encadenado al término de `wm_billing_flow` | — |
| `migrations/001_…sql` (solo en `test/`) | Agrega `WM_RETURN` a `mkp_refunds_*.source_event` | Aplicada en staging (17-dic) y prod (23-dic) |

Los estados y las causas están en los encabezados de `_wm_nc_common.py` y `03`.

## Asientos

| Tipo | Cuándo | Diario | Ingreso | Costo |
|---|---|---|---|---|
| **A** | Sin salida al cliente (SO sin fecha efectiva) | DEV | 402.01.003 | Regresa a la 205.06.003 de la factura y se concilia con ella |
| **B** | Con salida | DEV | 402.01.001 | 107.06.001; el retorno la cierra contra la 205.06.003 |
| **C** | Bonificación, solo por lista (`WM_NC_TIPO_C`) | BON | 402.01.002 | Sin costo |

- Hay **una NC por pieza devuelta**, por el importe de la línea facturada. Walmart devuelve líneas de una pieza y timbra un CFDI por pieza, así que cada NC toca una sola factura.
- IVA, CxC, receptor y forma de pago son los de la factura. Las globales tienen la CxC en la 105.01.001.
- Referencia: `AUTONC:<pedido>:<devolución>:<línea>`. Relación 01 al UUID de la factura.
- WMNC queda solo para las NC que timbre Walmart.
- **El tipo A o B lo decide Odoo** al emitir, por la fecha efectiva de la SO (Jero, 10-dic). 02 lo adelanta con la réplica y 03 lo corrige si cambió.
- **Toda NC queda ligada a la línea de su SO** (F-101). Si no hay forma de saber cuál es, no se emite (`SIN_LINEA_SO`).

## Conciliación (04)

Regla de oro del playbook (4.2.1): la NC se concilia con su factura o con el reverso del reembolso.

| Qué hizo Walmart | Qué hace 04 |
|---|---|
| No pagó la venta (cancelada, o 60 días sin pago ni descuento) | Con la factura, sin base de efectivo |
| Pagó y descontó, los dos desde el primer corte del flujo de cobros | Reverso Dr CxC / Cr 102.03.008 en WMT, cuando la factura ya tenga su cobro |
| Pagó antes de ese corte y descontó después | Reverso; la factura queda abierta frente al depósito global |
| Pagó y descontó antes de ese corte | Con la factura, sin base de efectivo |

**El reverso está apagado.** `WM_NC_REVERSO_DESDE` va vacío y debe llevar la misma fecha que `WM_COBROS_DESDE` del flujo de cobros. Mientras tanto, esas NC quedan publicadas y abiertas en `nc_wm_sin_conciliar_*.csv` (`COBRO_POR_REVERSAR`). Diferencias de hasta $0.15 van a la 704.23.001; una mayor no se reversa (`DIFERENCIA_REVERSO`).

## Lo que hay que saber de los datos

- **Importe:** cargo `ItemPrice` de `wm_return_order_line.charges`. `refund_amount` son piezas. 556 de 556 devoluciones cuadran con su egreso.
- **Tipo C:** Walmart no lo informa bien. `keepIt` viene siempre en falso y `customer_keeps_product` marca devoluciones que sí regresaron.
- **NC manuales:** la copia de Odoo del 7-dic tiene **80 NC de Walmart publicadas a mano**. Ninguna coincide por SO con una devolución completada, pero **57 ($210,099)** no dicen a qué SO, pedido ni factura corresponden. Si una se parece en producto, precio y fecha, la devolución se detiene (`POSIBLE_NC_MANUAL`).
- **Piezas en cero:** las globales traen piezas en cantidad cero porque se devolvieron antes de facturar. No llevan NC (`PIEZA_NO_FACTURADA`).
- **FI a nombre de "Walmart":** 17 facturas que cargó el proceso manual estaban, en la copia del 7-dic, a nombre del contacto genérico Walmart (NWM9709244W4) y su CFDI es de un cliente. El traslado del 15-dic ya las corrigió, salvo INV/2026/171580 (réplica del 23-dic). La NC saldría con el RFC equivocado, así que se detienen (`FI_RECEPTOR_DISTINTO`).
- **Descuentos de Walmart en la FI:** la NC sale por lo facturado, aunque Walmart haya devuelto el precio completo.
- **Pedido preparado que no salió:** en 12 devoluciones el pedido se empacó, la salida se canceló y el producto volvió del andén al estante. Antes se detenían como `RETORNO_SIN_SALIDA`; son tipo A. Solo se detienen si el producto regresó desde el cliente.
- **Pedido partido:** dos SO con el mismo pedido se distinguen por la orden de compra.

## Pruebas del 17-dic-2026

Odoo de pruebas (copia del 7-dic), timbrado apagado.

| Prueba | Resultado |
|---|---|
| Miner dos veces | 955 filas; la segunda corrida no cambia nada |
| NC reales en pruebas | 67: 65 tipo B, 1 C y 1 A (la A con una fila de prueba, porque no hay casos reales con factura en la copia) |
| Tipos de factura | Individual, global, FI y FI con descuento |
| Asientos A, B y C | Revisados línea por línea en un caso de cada uno |
| Adopción de una NC que no alcanzó a guardarse en MySQL | Se adopta; no se duplica |
| Conciliación sin base de efectivo | 9 NC conciliadas, 0 CBMX |
| Retornos | 13 reclasificados; la segunda corrida no repite ninguno |
| Corrida en seco completa | 762 devoluciones, 0 errores. Se emitirían **551 NC por $1,678,613**, todas con diferencia de $0.05 o menos contra Walmart |

Detalle de la corrida en seco (abril a diciembre, sin las 67 ya creadas):

| Resultado | Piezas | Importe |
|---|---|---|
| Se emitiría, factura individual | 391 | $1,119,145 |
| Se emitiría, factura global | 157 | $557,762 |
| Se emitiría, FI de Walmart | 3 | $1,707 |
| `SIN_FACTURA` (varias se facturaron después de la copia) | 131 | $388,887 |
| `POSIBLE_NC_MANUAL` | 39 | $246,755 |
| `FI_RECEPTOR_DISTINTO` | 23 | $79,364 |
| `PIEZA_NO_FACTURADA` | 16 | $47,257 |
| `SKU_NO_FACTURADO` | 1 | $5,839 |
| `SIN_SO` (SO posterior a la copia) | 1 | $399 |

**Sin probar:** el timbrado (PAC y relación 01 contra una FI o una global) y Kestra.

## Pruebas del 24-dic-2026

**Corrida en seco**, con las 977 devoluciones de `mkp_refunds_prod` contra el Odoo de pruebas (copia del 7-dic), con FI y globales apagadas. Sin errores; diferencia máxima contra Walmart, $0.01.

| Devoluciones completadas en | Se emitiría | Importe | Retenidas o sin factura |
|---|---:|---:|---:|
| Diciembre (lo que hoy abre `WM_NC_EMITIR_DESDE`) | 125 | $318,511.66 | 13: 11 FI y 2 sin factura |
| Octubre y noviembre | 165 | $375,906.40 | 50 |
| Abril a septiembre | 189 | $634,665.99 | 435, de ellas 192 en globales |

- Diciembre se completó con producción: 25 de las 125 usan facturas posteriores a la copia, tomadas de `mkp_billing_prod`. Las otras 100 se revisaron en la réplica (al 12-dic): publicadas, vigentes, sin pago ni NC. Una más (SO10427450) ya cambió su factura por un CFDI de Walmart y cuenta como FI.
- Octubre y antes **no** se cruzó con producción: son cifras de la copia.
- De las 125, 124 son tipo B y 1 tipo A.

**En Odoo de pruebas, sin timbrar:**

| Prueba | Resultado |
|---|---|
| Dos NC nuevas; a una se le puso a propósito el tipo A | 03 la corrigió a B con la fecha efectiva. Las dos ligadas a su línea de la SO |
| Repetir 03 con esas dos | Las adopta; no crea otra |
| Retorno (05) | Uno conciliado en cero; el otro, `SIN_RETORNO` |
| Venta que regresó sin factura | `DESPACHO_SIN_FACTURAR` |
| Reverso con la factura cobrada (2 FI, IVA al cobro) | CxC en cero, el IVA vuelve de la 208.01.001 a la 209.01.001 y $0.01 va a la 704.23.001 |
| Reverso de una venta pagada antes del corte | NC en cero; la factura queda abierta |
| Venta y descuento antes del corte | NC contra su factura, sin CBMX |
| Reversos apagados, o cobro sin registrar | Espera con su causa |

**Sin probar:** el timbrado, Kestra, una NC tipo A contra una factura real y la liga por SKU cuando la factura no la trae (solo con Odoo simulado).

## Piloto propuesto

Cuatro NC contra facturas nuestras, individuales y emitidas en diciembre. Las cuatro facturas están publicadas, con CFDI `valid` en el SAT y sin pago ni NC (réplica de producción del 24-dic).

| Pedido | SO | Factura | Tipo | NC | Qué prueba |
|---|---|---|---|---:|---|
| 600000151015240 | SO10478589 | INV/2026/314392 | B | $199.00 | Venta y devolución de diciembre, sin pago de Walmart |
| 600000136550182 | SO10416818 | INV/2026/306939 | B | $365.01 | Venta pagada, devolución sin descontar; un centavo contra Walmart |
| 600000136835241 | SO10419399 | INV/2026/306640 | B | $600.43 | Venta sin pago |
| 600000148686317 | SO10423646 | INV/2026/306643 | B | $3,499.00 | Venta pagada y devolución descontada; kit con tres retornos |

Total: **$4,663.44**. Se lanza con esos cuatro pedidos en `order_ids` y `max_nc = 4`, primero con `dry_run = true`. Conviene empezar solo con SO10478589 y revisar su CFDI en el SAT.

- Las cuatro quedan **abiertas**: los reversos están apagados y no se cumplen los 60 días sin pago.
- 05 registra el retorno con su fecha real: tres de las cuatro tienen retornos del 24-nov al 3-dic. Si noviembre está cerrado, salen como `PERIODO_CERRADO`.
- **Sin tipo A en el piloto.** El único caso de diciembre (SO10439143, $1,159.00) tiene su salida WLFL/OUT/11396 pendiente en Odoo. Si alguien la valida después de la NC, el costo queda mal. Primero hay que cancelar esa salida.

## Para encenderlo

1. ~~`ALTER` de `source_event` en `mkp_refunds_prod`~~: aplicado el 23-dic-2026.
2. Corrida en seco en producción (`dry_run = true`), con CSV para Finanzas. Es la única que lee el Odoo real.
3. Visto bueno de Finanzas y piloto (arriba). Verificar cada CFDI en el SAT.
4. Encender el trigger del flujo (`disabled: false`) y poner `dry_run` en `false`, por PR.
5. Encender FI y globales cuando Finanzas responda (`WM_NC_SOBRE_FI`, `WM_NC_SOBRE_GLOBAL`).
6. Abrir octubre y noviembre, y después abril a septiembre (`WM_NC_EMITIR_DESDE`).
7. Encender los reversos cuando arranquen los cobros (`WM_NC_REVERSO_DESDE` = `WM_COBROS_DESDE`).

## Candado contra la refacturación

Al conciliar la NC, la factura queda `reversed` y la SO vuelve a `to invoice`. `facturas_existentes()` descartaba las `reversed`, así que 04 de facturación habría vuelto a facturar la venta devuelta. Con `con_devoluciones=True`, que usa solo 04, la factura revertida por una NC `AUTONC:` sigue contando. Una NC manual que revierte toda la factura sigue liberándola, como antes. 03 y 07 no cambian.

Probado en el Odoo de pruebas (18-dic): SO10175454 y SO10327011 pasan de "sin factura" a "con factura"; SO10305786, con NC manual, sigue sin factura.

## Preguntas para Finanzas

Revisadas contra el playbook v0.78 (24-dic). Contestadas: 3 y 6. Las demás siguen abiertas y, donde aplica, apagadas por candado.

1. **FI de Walmart:** ¿la NC la timbramos nosotros al RFC del cliente, y Walmart no la emitirá después? Para vigilarlo haría falta descargar del SAT los CFDI tipo E (serie FE); no está desarrollado.
2. **Globales:** ¿NC parcial por la pieza devuelta? El playbook la aprueba solo para la parte duplicada con un CFDI de Walmart (4.4), no para devoluciones.
3. ~~FI a nombre de "Walmart"~~: resuelta. El cliente es siempre el receptor del CFDI (playbook 4.4, regla 2) y el traslado ya lo corrigió.
4. **NC manuales sin SO ni factura:** ¿a qué devoluciones corresponden?
5. **Producto que no regresa:** el playbook deja la 107.06.001 abierta al 100 % hasta el retorno (4.2.1). ¿A los cuántos días se da por perdido y contra qué cuenta sale de la 107.06.001? ¿Cambia si Walmart pagó un `Reclamo`?
6. ~~Devolución sin factura~~: resuelta. Primero la factura y después la NC (playbook 4.2.1).
7. **Ventas de Odoo 15:** ¿quién emite sus NC? Para Amazon, lo que se emite con fecha de diciembre va en Odoo 18 (4.2). Falta confirmarlo para Walmart.
8. **WFS** (con Operaciones): ¿se registrará el retorno en Odoo? ¿Y quién cancela las salidas WLFL de pedidos que nunca se entregaron?

## Límites conocidos

- **El cobro de una venta devuelta:** 08 de cobros (rama `feat/walmart-cobros`) retiene como `CON_REVERSO` la venta que Walmart pagó y luego descontó. Mientras la retenga, el reverso de esa NC se queda en `COBRO_SIN_REGISTRAR`. El playbook pide registro bruto: el cobro y su reverso. Hay que ajustarlo allá antes de encender los reversos.
- **Doble con NC:** 07 de facturación no revisa si la factura a público general ya tiene una NC `AUTONC:`. Si el cliente pide después su factura a Walmart, 07 cancelaría la nuestra y dejaría la NC sin factura. Falta esa validación en 07; el riesgo existe hasta el 31-dic-2026, cuando 07 deja de cancelar.
- Una NC tipo B deja la SO en "por facturar". 04 de facturación y el 1a1 no la refacturan, pero falta que Tech confirme que el portal y el botón "Crear factura" tampoco (mismo pendiente que en Mercado Libre).
- El 11 de Amazon no filtra por equipo al conciliar la 107.06.001: también cerraría NC de Walmart con su retorno. El asiento es el mismo y no se duplica.
- 21 de las 157 piezas en globales no tienen costo en la factura. Su NC saldría sin costo y el retorno dejaría un abono abierto en la 107.06.001. Hay que resolverlo antes de encender las globales.
- Las globales de abril y mayo usan la 107.05.001 como puente; sus retornos salen como `SIN_VALUACION` si no pasaron por la 205.06.003.

## Cómo correrlo en pruebas

```powershell
$env:WM_NC_DRY_RUN = "1"
```

```powershell
$env:WM_NC_TBL_BILLING = "finance.mkp_billing_prod"
```

```powershell
.venv\Scripts\python.exe test\financial\credit_note_refund_processes\walmart\03_loader_wm_credit_notes.py
```
