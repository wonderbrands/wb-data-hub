# Facturación de TikTok, Coppel y muestras de $0

Un solo script, `01_mkp_billing.py`, para las fuentes en las que **nosotros** emitimos el CFDI a público general. Kestra (`mkp_billing_flow`) lo corre tres veces: `MKP=TIKTOK`, `MKP=COPPEL` y `MKP=MUESTRAS`. Lo que cambia entre fuentes vive en `mkp_sources.py`.

Reemplaza al 1a1 para `Team_TikTok`, `Team_Coppel` y `Team_Muestras`. El 1a1 los excluye en el mismo release y ya no factura SO de $0 de ningún equipo.

## Archivos

| Archivo | Qué hace |
|---|---|
| `01_mkp_billing.py` | Miner (siembra `finance.mkp_billing_{entorno}`) y loader (factura en Odoo) |
| `mkp_sources.py` | Venta, importe y estado por fuente |
| `_mkp_api.py` | Estado en vivo (TikTok Shop, Mirakl). Solo lectura; solo sirve para **no** facturar |
| `_mkp_common.py` | Conmutador `MKP_ENTORNO`, Odoo, blindajes, impuesto y frescura |

La copia de trabajo está en `test/financial/billing_processes/marketplaces/` y debe ser idéntica. El diagnóstico `00_diag_mkp_billing.py` vive solo en test.

## Reglas (Playbook v2.6 y Finanzas del 24-nov, 7-dic y 9-dic-2026)

- **Qué se factura:** toda venta cobrada, haya salida o no. Una factura por SO, ref `AUTOINV:<SO>` (prefijo compartido con el 1a1 y Amazon).
- **Importe exacto:** el precio va con IVA incluido.
  - Impuesto: "IVA(16% incluido) VENTAS" (id 39), al cobro: el IVA va a la 209.01.001 y pasa a la 208.01.001 al conciliar el cobro.
  - El total es exactamente lo que pagó el cliente (producto + envío). Hasta $1 de diferencia se ajusta en una línea de 1 pieza; más que eso → `TOTAL_DIFF`.
- **Cuentas:** CxC 105.01.011 (TikTok) o 105.01.009 (Coppel); venta 401.01.001; envío 401.01.002 (C-ENVIO); costo 501.01.001 contra 205.06.003, conciliado con la salida.
- **Envío de TikTok:** `tiktok_orders.shipping_fee`, agregado como C-ENVIO si la SO no lo trae.
  - No entra el `handling_fee`: es el cargo por pago con tarjeta que TikTok no nos liquida.
  - El cupón (`platform_discount`) no va en el CFDI: se registra al aplicar el cobro.
- **Reembolso del 100% decidido y sin salida** (TikTok: devolución completada o aprobada; Coppel: REFUNDED o WAITING_REFUND_PAYMENT, solo líneas cobradas) → no se factura. Se reevalúa en cada corrida, sin límite de fecha.
- **Sin salida en Odoo**, antes de facturar:
  1. Estado en vivo por API si hay credenciales. Si la orden está cancelada o reembolsada, no se factura.
  2. SO cancelada en Odoo: solo se factura si el marketplace la da por enviada.
  3. Pasados 3 días desde la fecha del marketplace (TikTok `create_time` − 3 h; Coppel `created_date`), y con el estado leído **después** de cumplido el plazo.
- **Estado:** sale de las tablas crudas (`tiktok_orders`, `tiktok_returns`, `coppel_order_line`, `coppel_refunds`), que cargan a ~01:50 CDMX. Las `_master` dan solo los importes.
- **Cierre:** los días 1 a 3, la venta del mes anterior sale con fecha del último día del mes. El día 3 se barre el remanente sin esperar la gracia. Fuera de esa ventana sale con fecha del día y se reporta.
- **Muestras** (`MKP=MUESTRAS`): SO de `Team_TikTok` o `Team_Muestras` de $0 y con salida hecha → factura a $0.01 por pieza. CxC de TikTok si la SO es de TikTok Shop; si no tiene canal, 105.01.001. Las demás SO de $0 no se facturan.
- **Integridad:** si la tabla financiera tiene más de 48 h sin datos nuevos, no se factura y se avisa por Slack.

## Estados (`finance.mkp_billing_*`)

| Estado | Qué es | ¿Se reevalúa? |
|---|---|---|
| `PENDING` | Por facturar. `error_log` dice si espera la salida, la gracia (`EN_GRACIA`) o una lectura fresca (`ESPERANDO_LECTURA`) | — |
| `ODOO_INVOICED` | Facturada por este script | No |
| `ALREADY_ODOO_INVOICED` | Ya tenía factura viva. `CXC_INCORRECTA` en la nota si está en otra CxC | No |
| `REEMBOLSADA_SIN_FACTURA` | Reembolso del 100% decidido, sin salida | Sí |
| `SO_CANCELADA_SIN_SALIDA` | SO cancelada, sin salida, no enviada en el marketplace | Sí |
| `NO_VENTA` | El marketplace no la cobró o la canceló | Sí |
| `FUERA_DE_FUENTE` | La tabla financiera ya no trae la orden | Sí |
| `TOTAL_DIFF` | La SO no cuadra con lo pagado (producto, envío o cupón en el `error_log`) | Sí |
| `NO_SO_IN_ODOO`, `SO_MULTIPLE`, `EQUIPO_DISTINTO`, `SO_DRAFT` | Hay que arreglar la SO | Sí |
| `MUESTRA` | $0 en TikTok/Coppel; la factura `MKP=MUESTRAS` | No |
| `ERROR` | Fallo recuperable, hasta 3 intentos | — |

## Operación

- **Horario:** diario a las 07:30 CDMX; los días 1 a 3, también a las 13:30.
- **Ventana:** desde el día 1 del mes anterior, más las órdenes abiertas de cualquier fecha.
- **Exclusión mutua:** `concurrency: limit 1, behavior: FAIL`, sin retry.
- **Corrida manual:** inputs `start_date`, `end_date`, `max_facturas` y `barrido`.
- **Secrets:**
  - `API_KEY_MIRAKL` y los `TIKTOK_<TIENDA>_*` de las guías (KH, CDH, NEOND, NEON, VOLTIO).
  - Faltan Somos Reyes y Rumbo Maletas: hasta que Data cree sus secrets, esas tiendas usan la regla de la lectura.
- **Pruebas:** `MKP_ENTORNO=staging` (Odoo `ODOO_TEST_URL`, tabla `_staging`, sin timbrar), con `MKP_ORDER_IDS` y `MKP_HOY` para simular el día.

## Pendiente (fuera de este script)

- **Cobros** de TikTok (diario TTK, 102.03.010, con el cupón a 403.01.004 + 208.01.001) y de Coppel (diario CPL, 102.03.009, reporte de pagos de Finanzas).
- **Cierre del $0.01** de las muestras.
- **NC** de TikTok y Coppel con reclasificación del retorno (AUTORET) y ajuste de costo (AUTOCOGS), como en Amazon.
