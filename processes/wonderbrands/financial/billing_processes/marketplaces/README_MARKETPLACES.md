# Facturación de TikTok, Coppel y muestras de $0

**Estado (24-dic-2026):** en producción, con los horarios encendidos (PR #106 y #109).

Un solo script, `01_mkp_billing.py`, para las fuentes en las que **nosotros** emitimos el CFDI a público general. Kestra (`mkp_billing_flow`) lo corre tres veces: `MKP=TIKTOK`, `MKP=COPPEL` y `MKP=MUESTRAS`. Lo que cambia entre fuentes vive en `mkp_sources.py`.

Reemplaza al 1a1 para `Team_TikTok`, `Team_Coppel` y `Team_Muestras`. El 1a1 los excluye desde el 24-dic y ya no factura SO de $0 de ningún equipo.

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

- **Horario:** diario a las 07:30 CDMX; los días 1 a 3, también a las 13:30.
- **Ventana:** desde el día 1 del mes anterior, más las órdenes abiertas de cualquier fecha.
- **Exclusión mutua:** `concurrency: limit 1, behavior: FAIL`, sin retry.
- **Corrida manual:** inputs `start_date`, `end_date`, `max_facturas` (tope de CFDI **por fuente**: con 3, hasta 9 en total; cuenta también los reintentos de timbrado), `barrido`, `reintentar_errores` y `order_ids` (limita la corrida a esas órdenes).
- **Reporte:** cada corrida deja en sus salidas `reporte_tiktok.csv`, `reporte_coppel.csv` y `reporte_muestras.csv`, con una fila por orden revisada: decisión, factura, fecha de venta y de factura, total, lo pagado y el motivo.
- **Histórico (corrida única, Finanzas 15-dic):**
  1. Correr a mano con `solo_lista` = sí y `start_date` = `2026-04-01`. Hace todas las validaciones, pero no confirma SO ni factura. Lo anterior a la ventana normal queda en `LISTA_PREVIA` y en los CSV. Una venta solo se descarta por facturada si su factura tiene CFDI en Odoo; el registro dice cuántas saca por mes (`[DESCARTE]`, Finanzas 24-dic). Las publicadas sin CFDI quedan en `FACTURA_SIN_TIMBRE`: al cancelarlas en Odoo, la siguiente revisión las pasa a `LISTA_PREVIA`.
  2. Mandar los CSV a Finanzas. Lo que Finanzas rechace se pasa a mano a otro estado.
  3. Con el OK, correr a mano con `aprobar_lista` = sí y en `order_ids` las órdenes aprobadas, separadas por coma (TikTok y Coppel: número de orden; muestras: la SO). Esas `LISTA_PREVIA` vuelven a `PENDING` y se facturan con fecha del día, con las mismas validaciones. El mismo `order_ids` llega a las tres fuentes; cada una toma solo las suyas.

  **Nada anterior a la ventana normal se factura sin aprobación.** La marca va en `raw_json.aprobada` y sobrevive a las corridas: `VENTANA` si la orden se sembró a tiempo, `FINANZAS` si pasó por `aprobar_lista`. Si la corrida diaria encuentra una venta histórica sin marca, la valida y la deja en `LISTA_PREVIA`. **En producción `aprobar_lista` sin `order_ids` aborta** (31-dic-2026): sin lista aprobaría toda la `LISTA_PREVIA`, y en ese momento el cierre ya había facturado 1,228 de esas ventas.

  **Facturas del cierre 2026.** Los Grupos 3 y 5 del cierre facturaron ventas de TikTok y Coppel con una factura por orden, `ref` = `NCCIERRE:<clave>:<orden>`, timbradas en un CFDI global. No están ligadas a la SO (`invoice_ids`), su `invoice_origin` puede ser otra SO de la orden y su UUID es el del CFDI global. El flujo las busca por la orden en la `ref` y las cuenta como facturadas (`ALREADY_ODOO_INVOICED`, "Facturada en el cierre 2026"), en el descarte por bloques y en la revalidación antes de crear o timbrar.

  El flujo diario no factura las `LISTA_PREVIA`. Las SO de Odoo 15 (1 a 16 de abril) no existen en Odoo 18 y quedan en `NO_SO_IN_ODOO`.
- **Muestras en $0 sin CFDI (Finanzas, 31-dic-2026):** `reemitir_muestras` = sí. Solo corre MUESTRAS. Por cada `FACTURA_SIN_TIMBRE`, SO por SO, cancela la factura en $0 del 1a1 y enseguida emite la de $0.01, con fecha del día.
  - Antes de cancelar revisa que la nueva se pueda emitir: una sola factura, del 1a1, en $0 y sin CFDI; SO con salida; productos y unidades con clave UNSPSC; y que la nueva caiga en el mismo año. Si algo falla, no la toca y deja el motivo (`NO_REEMITIDA`).
  - A las 5 canceladas sin factura nueva se detiene, y avisa por Slack cuáles hay que reemitir ese día.
  - Para un piloto: `max_facturas` = `3`, o las SO en `order_ids`.
- **Secrets:**
  - Todos existen: `GIT_USER`, `GIT_TOKEN_WB`, `odoo_user_dataV18`, `odoo_password_dataV18`, `DB_PASSWORD_KESTRA`, `SLACK_WEBHOOK`, `API_KEY_MIRAKL` y los `TIKTOK_<TIENDA>_{APP_KEY,APP_SECRET,SHOP_CIPHER}` de las guías (KH, CDH, NEOND, NEON, VOLTIO).
  - Faltan los de Somos Reyes y Rumbo Maletas (~1 de cada 3 órdenes). No detienen nada: sin ellos esas tiendas usan la regla de la lectura posterior al plazo. No están puestos en el YAML porque un secret inexistente haría fallar el flujo completo.
- **Pruebas:** `MKP_ENTORNO=staging` (Odoo `ODOO_TEST_URL`, tabla `_staging`, sin timbrar), con `MKP_ORDER_IDS` y `MKP_HOY` para simular el día.

## Puesta en producción (24-dic-2026)

Antes hubo una ronda en la base de pruebas (20 facturas, sin timbrar). En producción, una corrida controlada con `max_facturas` = `3` y luego la completa:

| Fuente | CFDI timbrados | Total |
|---|---|---|
| TikTok | 94 | $219,212.57 |
| Coppel | 95 | $282,288.00 |
| Muestras | 3 | $0.03 |
| **Total** | **192** | **$501,500.60** |

El total es igual a lo pagado y los 192 UUID son distintos. Verificado en el registro de Kestra y en `mkp_billing_prod`; los asientos no se revisaron en Odoo de producción.

**Quedó abierto:**
- **55 ventas de TikTok del 31-oct** ($47,803.91) en `LISTA_PREVIA`: se facturan con `aprobar_lista` cuando Finanzas dé el OK.
- **`FACTURA_SIN_TIMBRE`:** 19 facturas de TikTok, 1 de Coppel y 378 muestras en $0 que el 1a1 publicó sin CFDI. Hay que cancelarlas en Odoo y el flujo las reemite (F-150). Las de TikTok fallaron porque al producto le faltaba la categoría UNSPSC; el error de cada una está en `finance.billing_audit_log`.
- **SO10390187** (Coppel, INV/2026/316336, $100) en `TIMBRADO_PENDIENTE`: el PAC la rechaza con CFDI40165 porque la unidad de medida del producto no tiene clave del SAT. Hay que corregirla en Odoo.
- **SO10491747** (TikTok) en `TOTAL_DIFF`: la SO trae $254.86 más de lo pagado y no coincide con el cupón ($276.51).

## Pendiente (fuera de este script)

- **SO de `Team_Muestras` con precio:** no la toma este proceso ni el 1a1. Sale en el aviso `SO_SIN_VENTA`. No hay ninguna desde noviembre.

- **Cobros** de TikTok y Coppel: construidos y apagados. Ver `README_COBROS.md`.
- **Cierre del $0.01** de las muestras.
- **NC** de TikTok y Coppel con reclasificación del retorno (AUTORET) y ajuste de costo (AUTOCOGS), como en Amazon.
