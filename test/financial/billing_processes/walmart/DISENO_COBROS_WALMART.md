# Cobros de Walmart — diseño (24-dic-2026)

**Estado: en pruebas.** Solo existe en `test/`. No está en `processes/`, no tiene flujo de Kestra y nunca ha corrido contra Odoo. Sustituye a la propuesta de cobros de `README_WALMART.md`.

| Archivo | Hace |
|---|---|
| `08_miner_wm_payments.py` | Lee `wm_payments_report` y deja un cobro por línea y corte en `finance.mkp_payments_*` |
| `09_loader_wm_payments.py` | Aplica cada cobro en Odoo, factura por factura, en el diario WMT |
| `_wm_cobros_common.py` | Estados, tolerancia, fecha de arranque |
| `test_cobros_wm.py` | 32 pruebas con Odoo simulado |

```powershell
$env:WM_ENTORNO='staging'; $env:WM_COBROS_DESDE='2026-12-16'; python 08_miner_wm_payments.py
```

Los dos corren **en seco** salvo `WM_COBROS_DRY_RUN=0`, y abortan sin `WM_COBROS_DESDE`.

## 1. Qué dicen los datos

`wm_payments_report`, ventas de abril a diciembre de 2026 (24,367 renglones, 20,806 líneas), cruzadas contra `wm_order_line` y la tabla de control de facturación.

| Revisión | Resultado | Consecuencia |
|---|---|---|
| Venta contra el precio de la orden | De 20,746 líneas con orden, 20,707 coinciden, 35 son liberaciones parciales y 4 exceden | El reporte sirve como fuente |
| Renglones repetidos en un corte (1,742 líneas) | Un renglón por pieza, no duplicados | Se suman |
| Líneas liberadas en varios cortes | 129: 76 por piezas, 52 pagadas dos veces (23 y 30-sep, órdenes viejas) y 1 de más | Se compara lo acumulado contra la orden |
| Reversos (venta negativa) | 736 renglones. 659 con número de devolución. El 11-nov y el 9-dic Walmart reversó los pagos repetidos de septiembre | Una línea con reverso no se aplica |
| Falta el corte del 2-sep | El del 9-sep trae el doble y casi no quedan entregas sin pagar de esas semanas | No falta dinero |
| Pedidos partidos en varias órdenes de compra | 36 de 6,008 desde noviembre | La llave es la línea, no el pedido |
| Líneas de varias piezas con CFDI de Walmart y público general a la vez | Sí (SO10404535: FI-4482 y tres piezas más) | El cobro se reparte |
| Renglones sin cargar | De 4 a 20 por corte desde el 11-nov: el número de fila salta | Cuadrar el neto contra el banco |
| SO de la tabla maestra de Data (FTM) | Difiere de la nuestra en 62 líneas | La SO sale solo de la tabla de control |

**Sin validar:** ningún corte se ha cuadrado contra el estado de cuenta. No tenemos los depósitos de Banamex.

| Corte | Ventas | Reversos | Neto que debe llegar al banco |
|---|---:|---:|---:|
| 18-nov | 1,385,121.93 | -76,314.00 | 994,143.50 |
| 25-nov | 3,533,454.71 | -38,290.00 | 2,702,823.37 |
| 2-dic | 3,465,219.77 | -58,547.13 | 2,345,705.03 |
| 9-dic | 1,506,228.73 | -141,312.20 | 1,247,939.70 |
| 16-dic | 1,163,637.71 | -87,690.63 | 747,431.76 |
| **Total** | **11,053,662.85** | **-402,153.96** | **8,038,043.36** |

## 2. El riesgo principal: cobrar dos veces lo que ya entró

El playbook (3.4) dice que los depósitos de Walmart se registran hoy **globales** contra 105.01.007, y que eso es correcto hasta el primer cobro del flujo. Esos depósitos no están conciliados con cada factura.

Si el flujo cobra las facturas de un corte ya depositado así, la 105.01.007 recibe el abono dos veces. **El saldo de la factura no lo delata**, porque sigue abierta. Por eso la fecha de arranque es obligatoria, no tiene valor por defecto y la decide Finanzas. Para un corte anterior, primero hay que pasar su depósito a la 102.03.008.

Lo que Finanzas haya aplicado **a la factura** sí se detecta: sin saldo queda en `ALREADY_PAID`.

## 3. Reglas

- **Asiento:** Dr 102.03.008 / Cr 105.01.007, fecha del corte, diario WMT.
- **A qué factura:** a los CFDI de Walmart de esa línea y, solo si no cubren todas las piezas, a la factura a público general de la SO.
- **Descuento de Walmart (F-91):** la diferencia tiene que ser el descuento del CFDI. Se cierra en el mismo asiento contra 401.01.001 y 208.01.001.
- **Centavos:** hasta $0.15 por factura a 704.23.001.
- **Otra diferencia:** no se aplica nada y queda en `NO_CUADRA` con su causa.
- **IVA:** lo traslada Odoo. 09 comprueba que haya asiento CBMX si el impuesto es al cobro y que no lo haya si es el anterior (F-119).
- **Cuenta:** fuera de 105.01.007 no se cobra (`CXC_INCORRECTA`) y se avisa.

### Contra el doble cobro

1. Memo único `WMT <corte> / <línea> / <factura>`.
2. Antes de escribir, **siempre** se busca ese memo en Odoo. Si la búsqueda falla, no se escribe.
3. Un cobro sin respuesta queda en `COBRO_INCIERTO`. Se retoma pasadas 2 horas y siempre por el punto 2.
4. El saldo se relee justo antes de cada pago.

En Amazon (`03_loader_amz_payments.py`) un cobro incierto queda en `ERROR`, y la cola vuelve a tomar los `ERROR` sin buscar el pago. Aquí no se copió.

### Estados

| Estado | Significa | Qué sigue |
|---|---|---|
| `PENDING` | Listo para aplicar | 09 |
| `CON_REVERSO` | Walmart liberó y reversó | Decisión de Finanzas |
| `EXCEDE_ORDEN` | Liberado más de lo que vale la línea | Revisar con Walmart |
| `SIN_ORDEN` | La línea no está en `wm_order_line` | Data |
| `ODOO_PAID` | Aplicado y comprobado | — |
| `ALREADY_PAID` | La factura ya no tenía saldo | — |
| `ESPERA_FACTURA` | Falta la factura, está en borrador o hay doble CFDI | Se reevalúa a las 12 h |
| `CXC_INCORRECTA`, `NO_CUADRA`, `FACTURA_REVISAR` | Ver la nota de la fila | Se corrige y se reevalúa |
| `ERROR` | Odoo rechazó la operación | Se reevalúa |
| `COBRO_INCIERTO` | Se perdió la respuesta de Odoo | Se busca el pago y se retoma |
| `COBRO_REVISAR` | Se escribió y no quedó como se esperaba | A mano. No se reintenta |

## 4. Decisiones de Finanzas

1. **¿Desde qué corte arranca?** Propuesta: piloto con un solo corte que Finanzas cuadre contra el banco, y de ahí en adelante.
2. **¿Qué se hace con los cortes ya depositados contra 105.01.007?** ¿Se pasan a la 102.03.008 y el flujo cobra sus facturas, o se quedan a mano? Incluye confirmar si noviembre sigue abierto, porque el cobro lleva la fecha del corte.
3. **¿Qué cobros ya aplicaron directamente a facturas?** Hace falta la lista para comprobar que el flujo los respeta.
4. **¿Cómo se registra una venta que Walmart pagó y luego reversó?** Del 18-nov al 16-dic son 100 cobros por $221,030.53, retenidos. Es la misma pregunta que la conciliación de las NC.
5. **¿La tolerancia queda en $0.15?** Amazon usa $1.00 desde noviembre.
6. **¿Aceptan que la 102.03.008 acumule saldo?** Sin comisiones, envío ni retenciones, los cinco cortes dejarían unos $3.0 millones entre lo cobrado y lo depositado.

## 5. Qué se probó y qué falta

**Probado**
- 32 pruebas con Odoo simulado. Se quitaron a propósito 12 protecciones, una por una, y las pruebas fallaron en las 12.
- 08 en seco contra producción, solo `SELECT`: 5,301 cobros en los cinco cortes; la suma es igual a las ventas del reporte.
- Las consultas de lectura de 09 contra MySQL. La cola está vacía porque 08 no ha escrito.
- El reparto de 09 sobre esos cortes, sin Odoo:

| Resultado | Cobros | Importe |
|---|---:|---:|
| Se aplicaría | 5,170 | 10,673,907.51 |
| Retenido por reverso | 100 | 221,030.53 |
| Espera su factura | 31 | 158,724.81 |

  79 pagos llevan descuento ($11,781.04 con IVA). **Supuesto:** las facturas de noviembre del proceso anterior no tienen su total en la tabla de control, así que se tomó el precio de Walmart. Cuenta por cobrar, saldos y cobros manuales solo se ven en Odoo.

**Falta, en una copia de Odoo**
1. Que `account.payment` acepte `write_off_line_vals` por XML-RPC y arme el asiento del descuento. Es la pieza menos segura. Si no, 09 no publica: deja el borrador en `COBRO_REVISAR`.
2. El asistente de pago con el diario WMT, en los dos sentidos de los centavos.
3. El asiento CBMX en una factura WALM, y que no aparezca en una de noviembre.
4. Un periodo bloqueado: ¿Odoo rechaza o cambia la fecha?
5. Las escrituras en `mkp_payments_staging` (INSERT y UPDATE no se han ejecutado).

**Fuera de esta fase:** comisiones, envío, retenciones, reclamos, el depósito en banco, reaplicar solo un cobro que Finanzas cancele (hoy: regresar la fila a `PENDING`) y el complemento de pago.

**Para producción:** pruebas en la copia, decisiones 1 a 4, un corte piloto validado, copia en `processes/` y flujo de Kestra con `concurrency: 1` después de `wm_billing_flow`.
