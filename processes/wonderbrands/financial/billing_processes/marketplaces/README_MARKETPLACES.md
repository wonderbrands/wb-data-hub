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

La copia de trabajo está en `test/financial/billing_processes/marketplaces/` y debe ser idéntica. El diagnóstico `00_diag_mkp_billing.py` y las pruebas `test_mkp_billing.py` (datos simulados, sin red) viven solo en test.

## Reglas (Playbook v2.6 y Finanzas del 24-nov, 7-dic, 9-dic y 15-dic-2026)

- **Qué se factura:** toda venta cobrada, haya salida o no. Una factura por SO, ref `AUTOINV:<SO>` (prefijo compartido con el 1a1 y Amazon).
- **Importe exacto:** el precio va con IVA incluido.
  - Impuesto: "IVA(16% incluido) VENTAS" (id 39), al cobro: el IVA va a la 209.01.001 y pasa a la 208.01.001 al conciliar el cobro.
  - El flujo lo fija por id (`MKP_TAX_ID_INCLUIDO=39`), no por el nombre. Antes de facturar se valida que sea de venta, 16 %, al cobro con la 209.01.001, con precio incluido y sin "Afecta la base de los impuestos subsecuentes". Si algo no cuadra, no se factura nada.
  - El total es exactamente lo que pagó el cliente (producto + envío). Hasta $1 de diferencia se ajusta en una línea de 1 pieza; más que eso → `TOTAL_DIFF`.
- **Cuentas:** CxC 105.01.011 (TikTok) o 105.01.009 (Coppel); venta 401.01.001; envío 401.01.002 (C-ENVIO); costo 501.01.001 contra 205.06.003, conciliado con la salida.
- **Envío de TikTok:** `tiktok_orders.shipping_fee`, agregado como C-ENVIO si la SO no lo trae.
  - No entra el `handling_fee`: es el cargo por pago con tarjeta que TikTok no nos liquida.
  - El cupón (`platform_discount`) no va en el CFDI: se registra al aplicar el cobro.
  - **Desde el 17-dic-2026 la SO de TikTok llega con el cupón sumado al precio.** Si la diferencia entre la SO y lo pagado es exactamente el cupón (±$1), se descuenta de las líneas de la factura (`CUPON_FUERA_DEL_CFDI` en la nota). La SO no se toca.
- **Reembolso del 100% decidido y sin salida** (TikTok: devolución completada o aprobada; Coppel: REFUNDED o WAITING_REFUND_PAYMENT, solo líneas cobradas) → no se factura. Se reevalúa en cada corrida, sin límite de fecha.
- **Sin salida en Odoo**, antes de facturar:
  1. Estado en vivo por API si hay credenciales. Si la orden está cancelada o reembolsada, no se factura.
  2. SO cancelada en Odoo: solo se factura si el marketplace la da por enviada.
  3. Pasados 3 días desde la fecha del marketplace (TikTok `create_time` − 3 h; Coppel `created_date`), y con el estado leído **después** de cumplido el plazo.
- **Estado:** sale de las tablas crudas (`tiktok_orders`, `tiktok_returns`, `coppel_order_line`, `coppel_refunds`), que cargan a ~01:50 CDMX. Las `_master` dan solo los importes.
- **Cierre:** los días 1 a 3, la venta del mes anterior sale con fecha del último día del mes. El día 3 se barre el remanente sin esperar la gracia. Fuera de esa ventana sale con fecha del día y se reporta.
- **Muestras** (`MKP=MUESTRAS`): SO de `Team_TikTok` o `Team_Muestras` de $0 y con salida hecha → factura a $0.01 por pieza. CxC de TikTok si la SO es de TikTok Shop; si no tiene canal, 105.01.001. Las demás SO de $0 no se facturan. Una venta que TikTok cobró con la SO en $0 no es muestra: queda en `TOTAL_DIFF`.
- **Varias SO en una orden:** se buscan las facturas de todas, también las canceladas. Si una ya tiene CFDI, la orden está facturada. Dos SO vigentes → `SO_MULTIPLE`.
- **Integridad:** la lectura del estado se mide por tienda de TikTok, no por tabla. Además, si la tabla financiera tiene más de 48 h sin datos nuevos, no se factura y se avisa por Slack.

## Estados (`finance.mkp_billing_*`)

| Estado | Qué es | ¿Se reevalúa? |
|---|---|---|
| `PENDING` | Por facturar. `error_log` dice si espera la salida, la gracia (`EN_GRACIA`) o una lectura fresca (`ESPERANDO_LECTURA`) | — |
| `ODOO_INVOICED` | Facturada **y timbrada** | Solo si su factura se cancela en Odoo |
| `TIMBRADO_PENDIENTE` | Factura publicada sin CFDI. Se reintenta el timbrado de esa misma factura, hasta 3 veces y dentro de las 72 h; nunca se crea otra. Antes de cada reintento se revisa que la orden no tenga otra factura y que no se haya cancelado o reembolsado; si pasó, queda como `NO_TIMBRAR` y hay que cancelarla en Odoo. Si se timbra a mano, se cierra sola | Sí |
| `ALREADY_ODOO_INVOICED` | Ya tenía factura viva, aunque tenga NC. En la nota: `CXC_INCORRECTA`, `TOTAL_DISTINTO` (no es lo que pagó el cliente) o `MAS_DE_UNA_FACTURA` | Solo si su factura se cancela en Odoo |
| `FACTURA_SIN_TIMBRE` | Factura publicada sin CFDI que no es de este proceso, o con otro total (las muestras que el 1a1 publicó en $0). **Solo se reporta:** las del 1a1 llevan el IVA directo a cobrado (impuesto 38). Cuando Finanzas la cancela, el proceso emite la correcta | Sí |
| `BORRADOR_EN_ODOO` | La SO tiene un borrador de otro proceso o persona: publicarlo o borrarlo | Sí |
| `REEMBOLSADA_SIN_FACTURA` | Reembolso del 100% decidido, sin salida | Sí |
| `SO_CANCELADA_SIN_SALIDA` | SO cancelada, sin salida, no enviada en el marketplace | Sí |
| `NO_VENTA` | El marketplace no la cobró o la canceló | Sí |
| `FUERA_DE_FUENTE` | La tabla financiera ya no trae la orden | Sí |
| `TOTAL_DIFF` | La SO no cuadra con lo pagado (producto, envío o cupón en el `error_log`) | Sí |
| `NO_SO_IN_ODOO`, `SO_MULTIPLE`, `EQUIPO_DISTINTO`, `SO_DRAFT` | Hay que arreglar la SO | Sí |
| `MUESTRA` | $0 o pedido de muestra en TikTok/Coppel; la factura `MKP=MUESTRAS` | No |
| `LISTA_PREVIA` | Venta anterior a la ventana normal: pasó todas las validaciones y se facturaría. Espera el OK de Finanzas | Solo con `aprobar_lista` |
| `ERROR` | Fallo recuperable. Un fallo de red se reintenta en cada corrida, sin límite. Un rechazo de Odoo, hasta 3 veces; después se avisa por Slack en cada corrida hasta corregirlo y correr con `reintentar_errores` | — |

**Blindajes de escritura:**
- Un rechazo de Odoo borra el borrador de ese intento: no quedan borradores acumulados.
- Una escritura de resultado incierto (502) se resuelve leyendo en Odoo, nunca repitiéndola.
- Cinco timbrados fallidos seguidos, nuevos o reintentos, detienen la corrida, para no publicar cientos de facturas sin CFDI con el PAC caído.

**Factura cancelada en Odoo:** si no queda otra viva, la orden se reabre sola un día después y se emite de nuevo por lo que pagó el cliente (sin relación con la anterior). El día de margen es por si Finanzas va a emitir una nominativa. No se reemite si la venta está reembolsada al 100 %. Una SO cancelada no se reabre sola: regresar su fila a `PENDING`.

**Avisos (Slack y CSV):** además de los estados de arriba, `SO_SIN_VENTA` = SO por facturar de estos equipos, con más de 2 días, que ninguna fuente trae. Ni este proceso ni el 1a1 la facturan.

## Operación

- **Horario:** diario a las 07:30 CDMX; los días 1 a 3, también a las 13:30. **Apagado hasta el pase a producción** (abajo).
- **Ventana:** desde el día 1 del mes anterior, más las órdenes abiertas de cualquier fecha.
- **Exclusión mutua:** `concurrency: limit 1, behavior: FAIL`, sin retry.
- **Corrida manual:** inputs `start_date`, `end_date`, `max_facturas` (tope de CFDI **por fuente**: con 3, hasta 9 en total; cuenta también los reintentos de timbrado), `barrido` y `reintentar_errores`.
- **Reporte:** cada corrida deja en sus salidas `reporte_tiktok.csv`, `reporte_coppel.csv` y `reporte_muestras.csv`, con una fila por orden revisada: decisión, factura, fecha de venta y de factura, total, lo pagado y el motivo.
- **Histórico (corrida única, Finanzas 15-dic):**
  1. Correr a mano con `solo_lista` = sí y `start_date` = `2026-04-01`. Hace todas las validaciones, pero no confirma SO ni factura. Lo anterior a la ventana normal queda en `LISTA_PREVIA` y en los CSV.
  2. Mandar los CSV a Finanzas. Lo que Finanzas rechace se pasa a mano a otro estado.
  3. Con el OK, correr a mano con `aprobar_lista` = sí. Las `LISTA_PREVIA` vuelven a `PENDING` y se facturan con fecha del día, con las mismas validaciones.

  **Nada anterior a la ventana normal se factura sin aprobación.** La marca va en `raw_json.aprobada` y sobrevive a las corridas: `VENTANA` si la orden se sembró a tiempo, `FINANZAS` si pasó por `aprobar_lista`. Si la corrida diaria encuentra una venta histórica sin marca, la valida y la deja en `LISTA_PREVIA`. `aprobar_lista` aprueba todo lo que esté en ese estado: revisar antes que la lista sea la que Finanzas autorizó.

  El flujo diario no factura las `LISTA_PREVIA`. Las SO de Odoo 15 (1 a 16 de abril) no existen en Odoo 18 y quedan en `NO_SO_IN_ODOO`.
- **Secrets:**
  - Todos existen: `GIT_USER`, `GIT_TOKEN_WB`, `odoo_user_dataV18`, `odoo_password_dataV18`, `DB_PASSWORD_KESTRA`, `SLACK_WEBHOOK`, `API_KEY_MIRAKL` y los `TIKTOK_<TIENDA>_{APP_KEY,APP_SECRET,SHOP_CIPHER}` de las guías (KH, CDH, NEOND, NEON, VOLTIO).
  - Faltan los de Somos Reyes y Rumbo Maletas (~1 de cada 3 órdenes). No detienen nada: sin ellos esas tiendas usan la regla de la lectura posterior al plazo. No están puestos en el YAML porque un secret inexistente haría fallar el flujo completo.
- **Pruebas:** `MKP_ENTORNO=staging` (Odoo `ODOO_TEST_URL`, tabla `_staging`, sin timbrar), con `MKP_ORDER_IDS` y `MKP_HOY` para simular el día.

## Pase a producción

Al fusionar el PR, el 1a1 deja de facturar estos equipos y el flujo nuevo llega a Kestra **apagado**. Todo esto va el mismo día:

0. **Antes:** ronda en la base de pruebas con este código, hecha el 24-dic-2026 (20 facturas, INV/2026/305055 a 305074, sin timbrar). El timbrado con el impuesto 39 se estrena en la corrida controlada.
1. **Fusionar** entre las 11:00 y las 13:00, con el 1a1 sin correr (04:30 y 19:30). Esperar ≤ 15 min a que Kestra tome el flujo.
2. **Corrida controlada:** ejecutar a mano con `max_facturas` = `3` (hasta 3 CFDI por fuente, 9 en total). La primera corrida descarta antes, en bloque, ~13,300 órdenes de noviembre y diciembre que ya facturó el 1a1.
3. **Revisar** en Odoo: total igual a lo pagado, impuesto 39 (IVA en la 209.01.001), CxC, UUID y los CSV de la ejecución.
4. **Corrida completa:** a mano, sin tope (~200 facturas al 24-dic, ~30 min; otras 55 ventas de TikTok del 31-oct quedan en `LISTA_PREVIA`). Terminar antes de las 15:00 (Amazon y ML Oficiales).
5. **Encender:** PR que quita los dos `disabled: true` del YAML. Fusionarlo el mismo día.

**Si algo sale mal:** revertir el PR antes de las 19:30. El 1a1 retoma los equipos esa noche y salta lo ya facturado (comparten la ref `AUTOINV:<SO>`). El 1a1 solo ve el mes en curso.

## Pendiente (fuera de este script)

- **SO de `Team_Muestras` con precio:** no la toma este proceso ni el 1a1. Sale en el aviso `SO_SIN_VENTA`. No hay ninguna desde noviembre.

- **Cobros** de TikTok (diario TTK, 102.03.010, con el cupón a 403.01.004 + 208.01.001) y de Coppel (diario CPL, 102.03.009, reporte de pagos de Finanzas).
- **Cierre del $0.01** de las muestras.
- **NC** de TikTok y Coppel con reclasificación del retorno (AUTORET) y ajuste de costo (AUTOCOGS), como en Amazon.
