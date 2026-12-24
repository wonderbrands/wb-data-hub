# Notas de crédito de Walmart

**Estado (24-dic-2026): en `main` (PR #97), apagado.** Scripts en `processes/` (copia idéntica en `test/`) y flujo `wm_credit_notes_flow` con el trigger desactivado y `dry_run` en `true`. El miner y el clasificador ya corrieron contra `mkp_refunds_prod` (23-dic: 977 devoluciones; 850 clasificadas, 110 sin SO y 17 en espera). No se ha emitido ninguna NC. Ver "Para encenderlo".

## Qué hace

| Script | Hace | Escribe en |
|---|---|---|
| `_wm_nc_common.py` | Tabla, estados, fechas y cuentas propias de las NC. Lo demás sale de `billing_processes/walmart/_wm_common.py` | — |
| `01_miner_wm_refunds.py` | Registra las devoluciones completadas y las cancelaciones con factura | MySQL |
| `02_clasificador_wm_refunds.py` | Asigna la SO de Odoo 18 y el tipo A/B/C | MySQL |
| `03_loader_wm_credit_notes.py` | Crea, publica y timbra la NC, sin conciliar | Odoo y MySQL |
| `04_conciliacion_wm_nc.py` | Concilia la NC con su factura si Walmart no va a pagar la venta | Odoo y MySQL |
| `05_retornos_wm.py` | Reclasifica el producto que regresó y cierra la 107.06.001 | Odoo |
| `flows/…/walmart/wm_credit_notes_flow.yml` | Flujo, encadenado al término de `wm_billing_flow` | — |
| `migrations/001_…sql` (solo en `test/`) | Agrega `WM_RETURN` a `mkp_refunds_*.source_event` | Aplicada en staging (17-dic) y prod (23-dic) |

Los estados y las causas están en los encabezados de `_wm_nc_common.py` y `03`.

## Asientos

| Tipo | Cuándo | Diario | Ingreso | Costo |
|---|---|---|---|---|
| **A** | Sin salida de almacén | DEV | 402.01.003 | Regresa a la 205.06.003 de la factura y se concilia con ella |
| **B** | Con salida | DEV | 402.01.001 | 107.06.001; el retorno la cierra contra la 205.06.003 |
| **C** | Bonificación, solo por lista (`WM_NC_TIPO_C`) | BON | 402.01.002 | Sin costo |

- Hay **una NC por pieza devuelta**, por el importe de la línea facturada. Walmart devuelve líneas de una pieza y timbra un CFDI por pieza, así que cada NC toca una sola factura.
- IVA, CxC, receptor y forma de pago son los de la factura. Las globales tienen la CxC en la 105.01.001.
- Referencia: `AUTONC:<pedido>:<devolución>:<línea>`. Relación 01 al UUID de la factura.
- WMNC queda solo para las NC que timbre Walmart.

## Lo que hay que saber de los datos

- **Importe:** cargo `ItemPrice` de `wm_return_order_line.charges`. `refund_amount` son piezas. 556 de 556 devoluciones cuadran con su egreso.
- **Tipo C:** Walmart no lo informa bien. `keepIt` viene siempre en falso y `customer_keeps_product` marca devoluciones que sí regresaron.
- **NC manuales:** la copia de Odoo del 7-dic tiene **80 NC de Walmart publicadas a mano**. Ninguna coincide por SO con una devolución completada, pero **57 ($210,099)** no dicen a qué SO, pedido ni factura corresponden. Si una se parece en producto, precio y fecha, la devolución se detiene (`POSIBLE_NC_MANUAL`).
- **Piezas en cero:** las globales traen piezas en cantidad cero porque se devolvieron antes de facturar. No llevan NC (`PIEZA_NO_FACTURADA`).
- **FI a nombre de "Walmart":** 17 facturas que cargó el proceso manual estaban, en la copia del 7-dic, a nombre del contacto genérico Walmart (NWM9709244W4) y su CFDI es de un cliente. El traslado del 15-dic ya las corrigió, salvo INV/2026/171580 (réplica del 23-dic). La NC saldría con el RFC equivocado, así que se detienen (`FI_RECEPTOR_DISTINTO`).
- **Descuentos de Walmart en la FI:** la NC sale por lo facturado, aunque Walmart haya devuelto el precio completo.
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

## Para encenderlo

1. ~~`ALTER` de `source_event` en `mkp_refunds_prod`~~: aplicado el 23-dic-2026.
2. Corrida en seco en producción, con CSV para Finanzas.
3. Primera corrida real con `max_nc` bajo, solo facturas individuales de diciembre. Verificar el CFDI en el SAT.
4. Encender el trigger del flujo (`disabled: false`) y poner `dry_run` en `false`, por PR.
5. Encender FI y globales cuando Finanzas responda (`WM_NC_SOBRE_FI`, `WM_NC_SOBRE_GLOBAL`).
6. Abrir octubre y noviembre, y después abril a septiembre (`WM_NC_EMITIR_DESDE`).

## Candado contra la refacturación

Al conciliar la NC, la factura queda `reversed` y la SO vuelve a `to invoice`. `facturas_existentes()` descartaba las `reversed`, así que 04 de facturación habría vuelto a facturar la venta devuelta. Con `con_devoluciones=True`, que usa solo 04, la factura revertida por una NC `AUTONC:` sigue contando. Una NC manual que revierte toda la factura sigue liberándola, como antes. 03 y 07 no cambian.

Probado en el Odoo de pruebas (18-dic): SO10175454 y SO10327011 pasan de "sin factura" a "con factura"; SO10305786, con NC manual, sigue sin factura.

## Preguntas para Finanzas

1. **FI de Walmart:** ¿la NC la timbramos nosotros al RFC del cliente, y Walmart no la emitirá después? Para vigilarlo haría falta descargar del SAT los CFDI tipo E (serie FE); no está desarrollado.
2. **Globales:** ¿NC parcial por la pieza devuelta?
3. ~~FI a nombre de "Walmart"~~: resuelta. El cliente es siempre el receptor del CFDI (playbook 4.4, regla 2) y el traslado ya lo corrigió.
4. **NC manuales sin SO ni factura:** ¿a qué devoluciones corresponden?
5. **Producto que no regresa:** ¿a los cuántos días se da por perdido y contra qué cuenta sale de la 107.06.001? ¿Cambia si Walmart pagó un `Reclamo`?
6. ~~Devolución sin factura~~: resuelta. Primero la factura y después la NC (playbook 4.2.1).
7. **Ventas de Odoo 15:** ¿quién emite sus NC?
8. **WFS** (con Operaciones): ¿se registrará el retorno en Odoo?

## Límites conocidos

- Una venta ya cobrada deja su NC abierta en `nc_wm_sin_conciliar_*.csv` hasta que exista el flujo de cobros de Walmart.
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
