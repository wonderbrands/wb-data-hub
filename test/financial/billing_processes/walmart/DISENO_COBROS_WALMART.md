# Cobros de Walmart: datos, pruebas y decisiones (24-dic-2026)

**Estado: construido y apagado.** Reglas, estados y cómo encenderlo: `README_WALMART.md`, "Cobros". Aquí queda lo que las respalda.

## 1. Qué dicen los datos

`wm_payments_report`, ventas de abril a diciembre de 2026 (24,367 renglones, 20,806 líneas), cruzadas contra `wm_order_line` y la tabla de control de facturación.

| Revisión | Resultado | Consecuencia |
|---|---|---|
| Venta contra el precio de la orden | De 20,746 líneas con orden, 20,707 coinciden, 35 son liberaciones parciales y 4 exceden | El reporte sirve como fuente |
| Renglones repetidos en un corte (1,742 líneas) | Un renglón por pieza, no duplicados | Se suman |
| Líneas liberadas en varios cortes | 129: 76 por piezas, 52 pagadas dos veces (23 y 30-sep, órdenes viejas) y 1 de más | Se compara lo acumulado contra la orden |
| Reversos (venta negativa) | 736 renglones, 659 con número de devolución. El 11-nov y el 9-dic Walmart reversó los pagos repetidos de septiembre | Una línea con reverso no se aplica |
| Pedidos partidos en varias órdenes de compra | 36 de 6,008 desde noviembre | La llave es la línea, no el pedido |
| Líneas con CFDI de Walmart y público general a la vez | Sí (SO10404535: FI-4482 y tres piezas más) | El cobro se reparte |
| SO de la tabla maestra de Data (FTM) | Difiere de la nuestra en 62 líneas | La SO sale solo de la tabla de control |

### Contra el banco

El **neto** de cada corte (ventas, reversos, comisiones, envíos y retenciones) se comparó con los depósitos de Banamex 1111 en la copia de Odoo del 7-dic. Walmart paga los miércoles y el depósito suele entrar al día siguiente.

De los 30 cortes del 1-abr al 28-oct:

| Resultado | Cortes |
|---|---|
| Un depósito a menos de $1 | 23 |
| 9-sep: dos depósitos (7 y 10-sep) que suman el corte, con $0.29 de diferencia | 1 |
| 13-may: el importe existe con fecha 8-may | 1 |
| Con diferencia: 16-sep (-1,124.60), 23-sep (+1,265.94), 7-oct (-423.95), 14-oct (-36.14) | 4 |
| Sin depósito localizado: 10-jun (995,489.85) | 1 |

El corte del 2-sep, que no aparece en el reporte, está dentro del del 9-sep.

**De noviembre en adelante no se pudo comparar:** la copia no tiene esos depósitos. Finanzas los captura a principios del mes siguiente (los de septiembre el 2-oct, los de octubre el 3-nov).

### Cómo se reconoce un corte malo

| Señal | En los cortes reales |
|---|---|
| Renglones sueltos que faltan | De 0 a 20 por corte. No indican nada: el 21 y el 28-oct tienen 4 y 2, y cuadran con el banco a $0.09 |
| Bloque de renglones seguidos | Ninguno desde el 18-nov: el mayor hueco es de 1 |
| Una comisión por venta | Difieren en 1 como mucho, salvo el 23 y el 30-sep (28 de diferencia): los dos cortes con ventas viejas pagadas otra vez |
| Pieza (línea + envío + renglón del envío) | Nunca se repite dentro de un corte. Entre cortes, 53 veces: los 53 pagos repetidos |

Una carga cortada al final no deja huella en ninguna de las cuatro. Solo la detecta el neto contra el depósito.

Al revés, un corte legítimo puede parecer malo. El del 23-sep se acepta con `deposito`: 419 cobros listos, 49 con reverso y 11 líneas repetidas aparte.

Data carga cada corte una sola vez, de 3 a 8 días después del pago, en menos de un minuto.

## 2. Arranque

El playbook (3.4) lo resuelve: antes del primer cobro del flujo, el depósito global contra 105.01.007 es correcto; desde ese cobro va contra 102.03.008. El arranque es hacia adelante. Cobrar las facturas de un corte ya depositado contra 105.01.007 abonaría la cuenta dos veces, y el saldo de la factura no lo delata.

**Primer corte propuesto: 16-dic-2026**, el último del reporte.

| 16-dic | Cobros | Importe |
|---|---:|---:|
| Se aplicaría | 469 | 1,083,708.36 |
| Espera su factura | 10 | 76,031.35 |
| Retenido por reverso | 2 | 3,898.00 |
| **Ventas** | **481** | **1,163,637.71** |
| Reversos | | -87,690.63 |
| Retenciones | | -103,516.07 |
| Comisiones, envíos y otros cargos | | -224,999.25 |
| **Neto a depositar** | | **747,431.76** |

**Condición:** que el depósito de $747,431.76 (hacia el 17-dic) no esté registrado contra 105.01.007. No se comprobó: no leemos Odoo de producción. Si ya está, el primero es el corte del 23-dic.

**Las comisiones también cambian de cuenta.** Hoy el asiento mensual abona a 105.01.007 las comisiones y las retenciones de Walmart (septiembre: 1,525,497.18 y 540,697.14, MISC/2026/09/0108 y 0107). Con cobros por el bruto, las de los cortes del flujo tienen que abonarse a 102.03.008. Si no, la cuenta por cobrar baja de más. Si arranca el 16-dic, el asiento de diciembre queda partido: los cortes del 2 y 9-dic por un lado y los del 16, 23 y 30 por el otro. Arrancar con el primer corte de enero (6-ene) lo evita.

## 3. Decisiones de Finanzas

1. **Primer corte:** ¿16-dic, si su depósito no está registrado, o 6-ene para no partir diciembre?
2. **Comisiones y retenciones** contra 102.03.008 desde ese corte: ¿de acuerdo?
3. **Venta pagada y reversada:** ¿se confirma el criterio de MeLi y Amazon? Se aplica el cobro y la NC registra el reverso (Dr 105.01.007 / Cr 102.03.008).
4. **Cobros ya aplicados a mano a una factura**, desde ese corte: ¿hay alguno?

La tolerancia queda en $0.15 (playbook 3.4 y 4.4).

## 4. Pruebas en Odoo

Copia `somosreyes-test-7-12-2026-43498578`, tablas `_staging`, corte del 2-dic. 31 pagos en WMT: 24 en la primera ronda (PWMT/2026/00001 a 00029, menos el 00022 al 00026, que son de la sesión de NC) y 7 tras la revisión del PR (00030 a 00036).

| Prueba | Resultado |
|---|---|
| Público general de noviembre, impuesto anterior | PWMT/2026/00001, 4,014.83. Sin asiento de traslado |
| CFDI de Walmart, impuesto al cobro | PWMT/2026/00004 sobre FI-4637, 2,694.00. Odoo pasó 371.59 de 209.01.001 a 208.01.001 |
| Descuento de Walmart | PWMT/2026/00015 sobre FI-4680: 10,199.00 = 9,749.00 + 387.93 (401.01.001) + 62.07 (208.01.001) |
| Centavos en los dos sentidos | 00002 (-0.01) y 00003 (+0.01), contra 704.23.001 |
| Dos líneas en una factura | 00007 y 00008 sobre INV/2026/300211: parcial y luego saldada |
| 3 piezas liberadas de 4 | 00011 a 00013: tres facturas saldadas y la cuarta sin tocar |
| Doble CFDI | No se cobró (`ESPERA_FACTURA`) |
| Respuesta perdida | 00019 y 00020: la siguiente corrida los reconoció sin repetirlos |
| Proceso matado a medio cobro | 00021 se reconoció; en un pedido con dos facturas (00028 y 00029) siguió solo con la que faltaba |
| Periodo cerrado | 00018: Odoo puso el asiento con fecha de hoy. Desde entonces 09 no lo intenta |
| Rechazo de Odoo con el pago ya creado | 00030 sobre FI-4864: quedó `COBRO_INCIERTO` y la siguiente corrida lo terminó |
| Cuatro facturas con descuento en un cobro | 00033 a 00036, 1,996.00 |
| La misma línea con otra fecha de corte | No se cobró (`NO_CUADRA`), 0 pagos nuevos |
| NC sobre una factura ya cobrada | RDEV/2026/01153 sobre FI-4666: `04_conciliacion_wm_nc` la deja abierta como `COBRO_POR_REVERSAR` |

- **Revisión posterior con lecturas aparte:** memos sin repetir, facturas en cero, y el IVA trasladado igual al de la factura en las 18 con impuesto al cobro.
- **Corte completo del 2-dic, solo lectura, con las reglas actuales:** 1,350 cobros aplicables (3,236,180.67), 44 en espera de factura (98,094.31), ninguno fuera de 105.01.007 y ninguno rechazado por las validaciones de importe.
- **08 en `mkp_payments_staging`:** 1,452 filas en 3 s. Una segunda corrida no cambió ninguna.
- **`test_cobros_wm.py`:** 67 pruebas con Odoo simulado, corregido según lo que hizo el Odoo real. Se quitaron 40 protecciones, una por una, y las pruebas detectaron las 40.

**Lo que las pruebas cambiaron**
1. Odoo 18 publica el pago con descuento pero deja su asiento en borrador: 09 publica también el asiento.
2. El estado `PERIODO_CERRADO`.
3. 08 inserta por lotes: fila por fila no terminaba en 80 s.
4. Un "descuento" de $0.01 a $0.03 en el XML (10 CFDI) son centavos: van a 704.23.001.

**Sin probar**
- El flujo en Kestra: solo se validó que el YAML se lea.
- Un cobro en producción y el complemento de pago.
- El corte completo escribiendo. Cada cobro tardó de 3 a 25 s en la copia.

## 5. Convivencia con las notas de crédito

`04_conciliacion_wm_nc.py` no choca con los cobros, pero no cierra el ciclo:

- **Factura ya cobrada:** la NC queda en `COBRO_POR_REVERSAR` para siempre. Falta el reverso: Dr 105.01.007 / Cr 102.03.008, conciliado con la NC.
- **Venta reversada antes de cobrarse:** 09 retiene el cobro (`CON_REVERSO`) y 04 espera un cobro que no va a llegar. Se destraba con la decisión 3.
- **NC conciliada con la factura antes del cobro:** 09 la ve revertida y no cobra (`FACTURA_REVISAR`).
- **Los reversos comparten diario y memo** (`WMT <fecha> / <pedido> / REV <NC>`, rama `feat/walmart-nc-piloto`). 09 no los confunde: solo cuenta pagos recibidos.
