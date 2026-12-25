# Notas de crédito de TikTok y Coppel

**Estado (24-dic-2026): apagado.** El flujo `mkp_credit_notes_flow` lleva el trigger desactivado y `dry_run` en `true`. Probado en la base de pruebas de Odoo, sin timbrar. En producción no se ha emitido ninguna NC. Ver "Para encenderlo".

## Qué hace

Los mismos cinco scripts sirven para las dos fuentes; Kestra pone `MKP=TIKTOK` o `MKP=COPPEL`.

| Script | Hace | Escribe en |
|---|---|---|
| `_mkp_nc_common.py` | Tabla, estados, cuentas y fechas de las NC. Conexión y Odoo salen de `billing_processes/marketplaces/_mkp_common.py` | — |
| `01_miner_mkp_refunds.py` | Registra las devoluciones terminadas y las órdenes de TikTok canceladas que ya tenían factura | MySQL |
| `02_clasificador_mkp_refunds.py` | Asigna la SO de Odoo 18 y el tipo A/B/C | MySQL |
| `03_loader_mkp_credit_notes.py` | Crea, publica y timbra la NC, sin conciliar | Odoo y MySQL |
| `04_conciliacion_mkp_nc.py` | Concilia la NC con su factura o con el reverso del cobro | Odoo y MySQL |
| `05_retornos_mkp.py` | Reclasifica el producto que regresó y cierra la 107.06.001 | Odoo |
| `migrations/001_…sql` (solo en `test/`) | Agrega `MKP_REFUND` a `mkp_refunds_*.source_event` | Aplicada en staging. **Falta en producción** |
| `test_mkp_nc.py` (solo en `test/`) | 36 pruebas sin red | — |

Los estados y las causas de espera están en los encabezados de `_mkp_nc_common.py`, `02`, `03` y `04`.

## Asientos

| Tipo | Cuándo | Diario | Ingreso | Costo |
|---|---|---|---|---|
| **A** | Sin salida de almacén | DEV | 402.01.003 | Regresa a la 205.06.003 y se concilia con la factura |
| **B** | Con salida y se devolvió el precio completo | DEV | 402.01.001 | 107.06.001; el retorno la cierra |
| **C** | Con salida y se devolvió solo una parte | BON | 402.01.002 | Sin costo |

- **Una NC por devolución**, referencia `AUTONC:<orden>:<devolución>`. En TikTok la devolución es el `return_id`; en Coppel, el `id` del reembolso (uno por línea de la orden). En una orden cancelada, `CANCELADA`.
- **La emitimos nosotros**, con relación 01 al UUID de la factura, y con su impuesto, CxC y receptor. Queda ligada a la línea de la SO.
- **Importe:** lo que se le devolvió al cliente. El cupón de TikTok no va en la NC.
- **Reverso del cobro**, con fecha de la NC: Dr CxC / Cr 102.03.010 (TikTok, diario TTK) o 102.03.009 (Coppel, diario CPL). Si hubo cupón: Dr 403.01.004 y 208.01.001 / Cr 102.03.010, referencia `AUTOCUPONREV:`.
- **Venta que no se cobró:** la NC va contra la factura sin base de efectivo; no nacen CBMX.
- **Retorno:** `AUTORET:<retorno>`, Dr 205.06.003 / Cr 107.06.001. Diferencia de costo de hasta $1.00: `AUTORETAJ:<retorno>` contra 501.01.001.

## Lo que hay que saber de los datos

- **TikTok no reporta como devolución las ventas que se cancelan en el camino** ("La entrega del paquete falló", "Paquete perdido"). Solo aparecen como órdenes `CANCELLED`. Desde abril son 290 con factura ($531,464). El documento de Finanzas de junio no las contempla.
- **`refund_total` de TikTok no sirve como importe:** incluye el cargo por pago con tarjeta (`handling_fee`). Se usa `refund_subtotal + refund_shipping_fee`.
- **TikTok nunca paga una venta cancelada:** de 1,794 liquidadas, 1,793 suman cero.
- **Coppel no paga lo que se reembolsa antes de su corte.** De las ventas de octubre en adelante reembolsadas hasta noviembre, 835 no aparecen en el reporte de pagos y 83 se pagaron.
- **`rts_time` de TikTok no se usa:** la salida sale de Odoo.
- **`update_time` de TikTok puede moverse** después de terminada la devolución. Solo afecta desde qué corrida se emite, no la fecha de la NC.
- **Coppel, `WAITING_REFUND_PAYMENT`:** aprobado y sin pagar. La NC espera a que diga `REFUNDED`.

## Diferencias con los documentos de Finanzas de junio

| Documento de junio | Aquí | Por qué |
|---|---|---|
| 402-001-001 para los tres tipos | 402.01.003 / 001 / 002 | Playbook 4.2.1 |
| IVA siempre contra 208 | El impuesto de la factura | IVA al cobro desde el 24-dic |
| `REFUND_ONLY` = tipo C sin costo | Precio completo con salida = B, aunque el cliente no regrese el producto | Playbook 4.2.1. **Por confirmar**, pregunta 1 |
| Salida por `rts_time` / `shipped_date` | Salida de Odoo | Playbook F-76 |
| Sin factura: crear SO y factura | No se emite; primero factura el flujo de facturación | La SO la crea Yuju |

## Pruebas del 24-dic-2026

**Odoo de pruebas (copia del 7-dic), sin timbrar.** 18 NC: 10 de TikTok y 8 de Coppel, con sus asientos revisados.

| Prueba | Resultado |
|---|---|
| Tipos A, B y C, en TikTok y en Coppel | Diario, cuentas, IVA y costo correctos. Las dos A y la C de Coppel son casos armados: no hay reales con factura en la copia |
| Facturas con impuesto 38 y con impuesto 39 | La NC lleva el de su factura |
| Dos devoluciones de la misma factura; una pieza de dos | Cada NC toma su línea; el total no pasa de la factura |
| Segunda corrida, y otra devolución de una factura ya acreditada | No crea nada |
| Corrida cortada antes de guardar en MySQL | La siguiente adopta la NC |
| Venta no cobrada | Conciliada con su factura, sin CBMX |
| Venta cobrada, con y sin cupón (cobros registrados a mano con el formato de `mkp_payments_flow`) | Reverso contra la cuenta puente; con impuesto 39, CBMX de ida y de vuelta |
| Retornos | 8 reclasificados; la segunda corrida no repite ninguno |
| Retorno anterior a la factura (SO10377695) | Conciliado contra la factura; quedan $575.85 de diferencia de costo, los que documenta el playbook 4.5.1 |

**Sin probar:** el timbrado (PAC) y Kestra.

## Corrida en seco del 24-dic-2026

Devoluciones de octubre a diciembre (fuentes de producción), contra la copia de Odoo del 7-dic. 760 revisadas, 0 errores. No incluye las 15 devoluciones reales que ya tenían NC de las pruebas de arriba.

| Resultado | TikTok | Coppel |
|---|---|---|
| **Se emitiría, octubre y noviembre** | 179 · $315,935.61 | 290 · $924,156.17 |
| **Se emitiría, diciembre** | 105 · $181,118.91 | 152 · $463,122.16 |
| `TOTAL_DISTINTO` | 5 · $6,225.09 | — |
| `CXC_INCORRECTA` | — | 2 · $5,977.00 |
| La copia no tiene la SO, la salida o la factura (posteriores al 7-dic) | 16 · $28,816.90 | 11 · $28,876.00 |

- En total, 726 NC por $1,884,332.85: 717 tipo B, 9 tipo C y ninguna A.
- 724 coinciden con lo devuelto a ±$0.05. En 2 la NC sale $199 abajo: el 1a1 no facturó el envío, y lo que no se facturó no se acredita.

**En producción, con el límite del 1-dic,** serían unas 284 NC por ~$702,000: TikTok 121 y Coppel 163. Es un cálculo con las réplicas de Odoo en MySQL; la cifra exacta la da la corrida en seco en Kestra.

De ellas, con los cobros registrados desde el 1-dic, se conciliarían de inmediato unas 113. Las demás esperan, casi todas de Coppel, a los reportes de pago de diciembre.

Fuera del universo, por causa, de octubre a diciembre:

| Causa | TikTok | Coppel |
|---|---|---|
| Sin salida y sin factura: no lleva NC (F-76) | 1 · $2,099 | 1,028 · $3,610,849 |
| `MUESTRA_REEMBOLSABLE` | 22 · $43,065 | — |
| `REEMBOLSO_POR_PAGAR` | — | 26 · $66,600 |
| `SIN_FACTURA`: salió y no se ha facturado | 1 · $319 | 10 · $36,102 |

### Piloto propuesto

Cinco NC por $3,639.89. Facturas publicadas y vivas en la réplica del 22-dic, salvo la 4, facturada el 24-dic por `mkp_billing_flow`.

| # | Orden | SO | Factura | NC | Qué prueba |
|---|---|---|---|---|---|
| 1 | 587692018423268450 | SO10473001 | INV/2026/307383 | B, $479.00 | TikTok: entrega fallida, SO cancelada, con retorno |
| 2 | 587496249777489099 | SO10460407 | INV/2026/298121 | B, $699.00 | TikTok: con cupón de $100 fuera de la NC y con retorno |
| 3 | 587512604589786640 | SO10461508 | INV/2026/304045 | C, $203.90 | TikTok: bonificación |
| 4 | 587469387777344856 | SO10457779 | INV/2026/316239 | B, $1,698.99 | TikTok: factura con IVA al cobro (39) |
| 5 | 314429316-A | SO10405614 | INV/2026/261179 | B, $559.00 | Coppel: con retorno |

No hay tipo A real con factura: aparecerán con el flujo nuevo, que factura a los 3 días aunque no haya salida.

## No refactura una venta devuelta

Con la NC, la factura queda `reversed` y la SO vuelve a `to invoice`. `01_mkp_billing.py` cuenta toda factura no cancelada, también la revertida, así que no la vuelve a facturar. Verificado en Odoo con 3 SO: `ALREADY_ODOO_INVOICED`. No necesitó cambios. El 1a1 excluye estos equipos.

## Para encenderlo

1. Aplicar `migrations/001_mkp_refunds_source_event.sql` en `mkp_refunds_prod`.
2. Corrida en seco en Kestra (`dry_run` = sí). Mandar los CSV a Finanzas.
3. Piloto: `dry_run` = no, `order_ids` con las órdenes de arriba y `max_nc` = 5. Es el primer timbrado real: verificar en el SAT la relación 01.
4. Poner `DESDE_TIKTOK` y `DESDE_COPPEL` en el flujo, con las mismas fechas que `mkp_payments_flow`, y cambiar el trigger para que arranque después de él.
5. Con el OK de Finanzas, por PR: `disabled: false` y `dry_run` por defecto en `false`.
6. Abrir octubre y noviembre, y después abril a septiembre (`MKP_NC_EMITIR_DESDE`).

## Preguntas para Finanzas

1. **Reembolso completo sin que el producto regrese** (paquete perdido, "no llegó", "faltó una pieza"): ¿tipo B, como en Amazon y MeLi, o C, como dice el documento de junio? Con B el costo espera en la 107.06.001 hasta que alguien lo dé de baja: ¿a los cuántos días y contra qué cuenta?
2. **Muestras reembolsables de TikTok** (30 devoluciones, $67,419 desde abril): TikTok le devuelve su compra al creador de contenido, que se queda el producto. ¿Bonificación, o gasto de publicidad? Están retenidas.
3. **Facturas del 1a1 por un importe distinto a lo pagado:** ¿NC por el total de la factura, o cancelar y volver a emitir? Están retenidas.
4. **Coppel aprobó el reembolso y no lo ha pagado:** ¿se espera, o la NC sale al aprobarse?
5. **Diferencia de costo mayor a $1.00** entre el retorno y la factura: la 205.06.003 y la 107.06.001 quedan abiertas por el mismo importe. ¿Se cierran una contra la otra (Dr 205.06.003 / Cr 107.06.001)?
6. **Cobro y reembolso en la misma liquidación de TikTok:** la NC va contra la factura, sin registrar cobro ni reverso, porque TikTok no pagó nada. En Amazon se registran los dos. ¿Está bien?
7. **Histórico:** ¿desde qué fecha se emiten? El flujo está limitado al 1-dic.

## Límites conocidos

- **Sin flujo de cobros, las NC de ventas pagadas quedan abiertas** (`COBRO_SIN_REGISTRAR`) y salen en `nc_sin_conciliar_*.csv`.
- **Reembolso parcial en la misma liquidación que la venta:** TikTok paga solo la diferencia. La NC se concilia con la factura y el resto queda por cobrar; el flujo de cobros lo retiene como `CON_ABONOS`. Son pocas (tipo C, 9 de octubre a diciembre). Hay que ajustarlo en el flujo de cobros.
- **Una orden con dos devoluciones se revierte cuando el marketplace descontó las dos.**
- **Coppel depende del reporte de pagos que carga Finanzas.** El último cargado es el del 24-nov: sin los de diciembre, las NC de diciembre esperan (`VENTA_POR_PAGAR`).
- **El 11 de Amazon no filtra por equipo** al conciliar la 107.06.001: podría cerrar una NC de aquí con su retorno. El asiento es el mismo y no se duplica.

## Cómo correrlo en pruebas

Por defecto solo lee. Para escribir en la base de pruebas, `MKP_NC_DRY_RUN=0`.

```powershell
$env:MKP = "TIKTOK"
```

```powershell
.venv\Scripts\python.exe test\financial\credit_note_refund_processes\marketplaces\03_loader_mkp_credit_notes.py
```
