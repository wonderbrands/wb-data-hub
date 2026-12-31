# Walmart 3P — Facturación automática (primera versión)

**En producción desde el 7-dic-2026** (PR #63): `processes/wonderbrands/financial/billing_processes/walmart/` y `wm_billing_flow` en `flows/`, diario a las 10:30 CDMX. Los cambios de la hoja de ruta del 9-dic (PR #81) están en `main` desde el 10-dic, antes de la corrida de las 10:30. Los arreglos previos al cierre del 1-ene (PR #103 y #105), desde el 24-dic.
- **Pull:** los CFDI de Walmart se importan desde noviembre.
- **Push a público general:** ventas desde el 1-dic (`WM_PUSH_DESDE`) tras 7 días de gracia; una venta anterior sin factura sale con fecha del día (desde el 9-dic). Las primeras 5 se timbraron el 8-dic.
- **Dobles CFDI de 2026:** los cancela 07 solo hasta el 31-dic (ver § 14-dic).
- **Notas de crédito:** construidas y apagadas; ver `credit_note_refund_processes/walmart/README_NC_WALMART.md`. **Cobros:** construidos y apagados (08, 09 y `wm_payments_flow`); ver "Cobros".

Las secciones con fecha son bitácora de ese día. Lo vigente está en "Scripts", "Tabla de control", "Blindajes" y "Pendientes vigentes".

Análisis y decisiones pendientes: [ANALISIS_FACTURACION_WALMART.md](ANALISIS_FACTURACION_WALMART.md).

## Quién factura cada venta

| Fuente | Para qué |
|---|---|
| `somos_reyes.wm_financial_transactions_master` (FTM), `type='Order'` | Qué vendió Walmart. Una fila por línea (`so_prime_line_sub_line_no`) |
| `somos_reyes.wm_order_line` (API de Walmart, al día) | El **UPC** de cada línea: es el `NoIdentificacion` del CFDI de Walmart (232 de 232 en octubre). Lo usan el ligado y el candado B2 |
| **API de Fénix** (`00b`, filas `PRECFDI:<cfdiid>` en la tabla de control) | **Qué líneas pidió facturar el cliente en Walmart**, en vivo: `RECIBIDO` (Fénix ya timbró), `CON_ERROR`, `NUEVO`, `BLOQUEADO`. No trae el UUID |
| **Descarga masiva del SAT** (e.firma de `SRE1410278MA`, `02`) | El XML de cada CFDI que timbró Fénix (tres PAC, serie `FI`): se guarda en un repositorio (`CFDI:<UUID>`) y se liga con su línea |
| `somos_reyes.wm_fenix_invoices_report` (crawler de Data, **opcional**) | El UUID de cada línea. Si está al día liga el ~13 % que la fuente propia no puede (`WM_USAR_CRAWLER`) |
| `somos_reyes.odoo_new_sale_order_live` | La SO (`channel_order_reference` = `customer_order_id`) |

Solo las ventas autofacturadas en Walmart (~8 %) necesitan el XML del SAT. El resto, que es la mayoría, las timbra 04 en Odoo.

Por línea: las piezas con CFDI vigente de Walmart igualan las vendidas → **la timbró Walmart**. Walmart timbró solo las piezas que el cliente pidió y no queda petición en camino → **parcial**: sus CFDI se importan y **el resto lo timbramos nosotros** (fila `:RESTO`). La línea tiene una petición `RECIBIDO` pero falta ligar su CFDI → **espera** (`PENDING_WM_UUID`). Petición con error, nueva o bloqueada → **revisar**. Nadie dice nada → **la timbramos nosotros**. Solo cuentan las líneas nuestras: `seller_id` en `WM_SELLER_IDS` o vendedor en `WM_VENDEDORES`.

**Por qué el crawler sigue siendo opcional y no se eliminó.** La API de Fénix no devuelve el UUID (ver "Fuentes de Walmart" abajo), y el XML timbrado casi nunca trae el pedido (3 de 232 en el `Folio`). Sin el crawler, `ligar_cfdis` liga un XML con su petición de tres formas, todas exigiendo precio × piezas = total, mismo UPC y una sola respuesta posible:

1. **Folio con el pedido** (3 de 232).
2. **Camino rápido:** petición entre 0 y 30 min antes del timbrado (110).
3. **Tramo de folios:** el `Folio` de la serie FI crece en el mismo orden que el `cfdiid` de la petición. Los CFDI sin ligar entre dos ya ligados se emparejan en orden con las peticiones que caen entre esas dos (90).

Con los 232 CFDI de octubre: **203 ligados (87 %), los 203 iguales al crawler, 0 errores**. Los 29 restantes quedan `SIN_LIGAR`: los liga el crawler si está al día o Finanzas a mano (lista en el CSV de 05); mientras tanto el candado B2 frena las órdenes que podrían ser suyas. Lo que evita el doble CFDI (saber si el cliente pidió factura) no depende del crawler.

## Scripts

| Script | Hace | Escribe |
|---|---|---|
| `_wm_common.py` | Conmutador `WM_ENTORNO`, Odoo, MySQL, CFDI, funciones de Odoo (de `amazon/01`), repositorio de CFDI y ligado (`ligar_cfdis`) | — |
| `_fenix_api.py` | Cliente de la API_SELLERS de Fénix (solo métodos de lectura) | — |
| `_sat_descarga.py` | Cliente del web service de descarga masiva del SAT v1.5 (firmado con la e.firma) y consulta pública de estado de un CFDI | — |
| `test_sat_descarga.py` | Pruebas del firmado (sin SAT y sin la e.firma real) | — |
| `00_wm_precheck.py` | Candado de entorno, Odoo, cuentas, equipo, frescura de FTM, credenciales de Fénix, e.firma | — |
| `00b_wm_fenix_etl.py` | **ETL de la API de Fénix**: peticiones de factura por línea → filas `WALMART_FENIX` y la marca `ETL:ULTIMA_CORRIDA` | MySQL |
| `01_wm_miner.py` | Clasifica cada orden y llena la tabla de control | MySQL |
| `02_wm_xml_loader.py` | Descarga del SAT, guarda los CFDI de Fénix en el repositorio, llena las filas `PENDING_WM_XML` y liga CFDI con línea. Respaldo: ZIP o carpeta (`WM_XML_PATH`) | MySQL |
| `03_wm_loader_pull.py` | Replica cada CFDI de Walmart en Odoo, **sin timbrar**, solo si el SAT lo reporta `Vigente` | Odoo + MySQL |
| `04_wm_billing_push.py` | Factura a público general por SO y la timbra (solo en prod) | Odoo + MySQL |
| `05_wm_control.py` | Conteos, alertas, CFDI de Walmart sin ligar, cruce contra el CSV de Finanzas | CSV + Slack |
| `07_cancelar_dobles_pg.py` | **Saneamiento de dobles 2026** (desde el 14-dic): si una factura a público general duplica CFDI de Walmart y se cumplen las validaciones a)–e) de Finanzas, la cancela ante el SAT con motivo 02 e importa los CFDI de Walmart en la misma corrida (`03.procesar`). Escribe el correo para Finanzas. Vigente hasta `WM_DOBLES_AUTO_HASTA` (31-dic-2026); después solo reporta | Odoo + MySQL + correo |
| `_wm_cobros_common.py` | Cobros: estados, tolerancia, primer corte | — |
| `08_miner_wm_payments.py` | **Apagado.** Un cobro por línea y corte desde `wm_payments_report`; aparta reversos y pagos repetidos | MySQL |
| `09_loader_wm_payments.py` | **Apagado.** Aplica cada cobro a su factura en el diario WMT | Odoo + MySQL |

Uso único, solo en `test/`: `06_traslado_walm.py` (traslado de un mes al diario WALM, ver abajo) y `06b_corregir_cogs_traslado.py` (regresa la cuenta y el importe del costo que Odoo regenera al volver a publicar; correr siempre después de 06, ver § 14-dic). `kestra/diag_fenix_403.yml` (diagnóstico de los secrets de Fénix: se pega en la UI de Kestra y se borra de ahí; el 9-dic ya se borró).

Kestra (`flows/wonderbrands/financial/billing_processes/walmart/`, producción; `WM_ENTORNO=prod`, `concurrency: limit 1`): `wm_billing_flow` (00→00b→01→02→01→03→07→04→05, diario 10:30 CDMX; input `max_facturas` para topar 03, 07 y 04; tarea `correo_dobles` con lo que cancela e importa 07; el detalle de 05 queda en Outputs como `control_walmart_*.csv`) y `wm_carga_xml_flow` (02 con el ZIP, manual, solo de respaldo).

## Descarga masiva del SAT (02)

**Cómo pide.** El SAT es asíncrono: lo que se pide en una corrida se descarga en otra.

1. **Avanza lo pedido antes.** Verifica las solicitudes abiertas; si están terminadas, descarga sus paquetes (ZIP en base64) y guarda cada XML.
2. **Pide por día.** Pide los CFDI **emitidos** por `SRE1410278MA`, tipo I, vigentes, de 00:00:00 a 23:59:59, para cada día con CFDI de Walmart de UUID conocido sin XML (fecha del crawler) y para el día de cada petición `RECIBIDO` de las órdenes `PENDING_WM_UUID` más `WM_SAT_DIAS_TRAS_PETICION` (1). Solo días ya cerrados.
3. **Segunda descarga (definitiva).** El PAC tiene hasta 72 h para entregar un CFDI al SAT, así que lo que se pide al día siguiente puede llegar incompleto.
   - Una solicitud del día D hecha antes de D+4 es **provisional**. Al cumplirse D+4, el día se pide otra vez: es la segunda y última que permite el SAT.
   - Si la primera ya se hizo en D+4 o después, es definitiva y no se repite.
   - Los CFDI de Walmart que solo trae la definitiva se avisan por Slack, porque su orden pudo timbrarse a público general.
   - Si la definitiva falla, el día se queda con lo que bajó la provisional.
   - Variable: `WM_SAT_DIAS_DEFINITIVA` (4).

   Se descartaron dos alternativas:
   - **Pedir un rango semanal:** baja ~7 veces más XML.
   - **Pedir metadatos y luego folios:** requiere otro tipo de solicitud y otro lector.
4. **Pide por folio.** Lo que siga faltando después de la descarga definitiva de su día se pide UUID por UUID.

**Pruebas:** `WM_SAT_SOLO_DIAS=AAAA-MM-DD[,…]` pide solo esos días; apaga el barrido, los pendientes y los folios.

**Repositorio.** De todo lo descargado, los CFDI de Fénix se reconocen por PAC y serie `FI`. Walmart cambió de PAC dos veces en 2026, así que se aceptan tres (`WM_PAC_FENIX`): `PPD101129EA3` (ene–feb), `LSO1306189R5` (feb–oct) e `ICA050422AA6` (desde octubre). Esos CFDI se guardan como filas `CFDI:<UUID>` (`marketplace='WALMART_FENIX'`), estén pendientes o no. Lo demás (Mercado Libre, Amazon, público general) se descarta. Después `ligar_cfdis` liga cada CFDI suelto con su línea y la segunda pasada del miner crea las filas `<orden>:<UUID>`.

**Seguimiento.** Cada solicitud es una fila de la misma tabla de control, con `marketplace='SAT_DESCARGA'` y `mkp_order_id` = `EMITIDOS:<día>` o `FOLIO:<uuid>`:
- **Estados:** `SOLICITADA` → `TERMINADA` → `DESCARGADA`, o bien `SIN_CFDI`, `RECHAZADA`, `VENCIDA` o `ERROR`.
- **`raw_json`:** el `IdSolicitud`, los paquetes y los ya descargados.
- **`retry_count`:** veces que se pidió. El SAT admite 2 solicitudes con los mismos parámetros "de por vida" (código 5002), y no se pasa de ahí.

Un error del SAT no corta el flujo: se avisa por Slack y se reintenta en la siguiente corrida.

**Firmado.** RSA-SHA1 con la e.firma, armado como texto canónico, igual que la implementación de referencia [phpcfdi/sat-ws-descarga-masiva](https://github.com/phpcfdi/sat-ws-descarga-masiva). La única dependencia nueva es `cryptography`, ya agregada a `requirements.txt` y a `docker/python_librariesv2.Dockerfile`.

**e.firma en local** (en el `.env`; la contraseña nunca en el chat ni en el repo):

```
SAT_FIEL_CER_PATH=C:\ruta\segura\efirma_SRE1410278MA.cer
SAT_FIEL_KEY_PATH=C:\ruta\segura\efirma_SRE1410278MA.key
SAT_FIEL_PASSWORD=...
```

**e.firma en Kestra (EC2).** Va como secrets en el `.env` del docker-compose de Kestra, igual que los demás. Kestra OSS decodifica una vez el base64 de `SECRET_*`. Como el script espera el **archivo en base64**, el `.cer` y el `.key` se codifican **dos veces**:

```bash
echo "SECRET_SAT_FIEL_CER_B64=$(base64 -w0 efirma.cer | base64 -w0)" >> .env
echo "SECRET_SAT_FIEL_KEY_B64=$(base64 -w0 efirma.key | base64 -w0)" >> .env
echo "SECRET_SAT_FIEL_PASSWORD=$(printf '%s' 'LA_CONTRASENA' | base64 -w0)" >> .env
docker compose up -d   # para que Kestra lea los secrets nuevos
```

Los tres secrets tienen que existir antes de activar el flujo: `secret()` falla si no existen. Cuando se renueve la e.firma, se cambian los tres; `00` y `02` avisan por Slack 30 días antes de que venza.

**API de Fénix en Kestra.** Dos secrets más: `SECRET_FENIX_WALMART_USER` y `SECRET_FENIX_WALMART_PASSWORD` (base64 una vez).

**Imagen.** `build_and_publish_docker_image` clona `main`: el Dockerfile con `cryptography` tiene que estar fusionado antes de construir. Se construye con `docker/python_librariesv2.Dockerfile` y el tag `v2.0`; la usan los flujos de Walmart y `odoo_control_cfdi_mensual_flow`, así que reemplazarla los afecta a todos. Los demás usan `v1`.

## Tabla de control

`finance.mkp_billing_{staging,prod}`, `marketplace='WALMART'`.

- `mkp_order_id = <customer_order_id>`: una fila por orden que factura WB o que está en espera.
- `mkp_order_id = <customer_order_id>:<UUID>`: una fila por CFDI (pieza) de Walmart, con `cfdi_uuid` y `xml_data` (base64).
- `mkp_order_id = <customer_order_id>:RESTO` (desde el 9-dic): **factura parcial**. El cliente pidió a Walmart factura de solo algunas piezas: esas van en filas `<pedido>:<UUID>` y las piezas que nadie pidió van en esta fila (`raw_json.parcial`, importes prorrateados por pieza). 04 la emite a público general cuando todos los CFDI de Walmart de la orden están `WM_LINKED`.

| Estado | Significa | Lo toma |
|---|---|---|
| `PENDING_WB_INVOICE` | Factura WB | 04 (después de la gracia) |
| `PENDING_WM_UUID` | Walmart facturó (petición `RECIBIDO` en la API) y falta ligar su CFDI | 02 (descarga y liga) |
| `PENDING_WM_XML` | CFDI de Walmart sin XML | 02 |
| `PENDING_WM_LINK` | CFDI de Walmart con XML | 03 |
| `WB_INVOICED` / `WM_LINKED` / `ALREADY_ODOO_INVOICED` | Cerrada | — |
| `NO_SO`, `SO_DUPLICADA`, `SO_OTRO_EQUIPO`, `SO_CANCELADA` | Problema con la SO | 01 la reevalúa |
| `ORDEN_MIXTA`, `WM_CFDI_REVISAR`, `WM_CFDI_EXCEDENTE` | Fénix no deja decidir quién factura | 01 la reevalúa |
| `DOBLE_CFDI` | CFDI de Walmart y otra factura viva en la SO | Finanzas cancela la nuestra (motivo 02); **03 la revisa en cada corrida, de cualquier fecha**, e importa el CFDI de Walmart en cuanto la otra factura queda cancelada |
| `WM_SIN_FACTURA_ANTES_ARRANQUE` | Histórico (7 al 9-dic): venta de noviembre sin factura. Ya no se produce: desde el 9-dic 04 factura esas ventas con fecha del día | — |
| `RECLASIFICAR` | Apareció Fénix justo antes de timbrar | 01 la reevalúa |
| `BORRADOR_AJENO` | La SO tiene un borrador sin CFDI de otro proceso | Finanzas lo cancela; 01 la reevalúa |
| `FACTURA_MANUAL_SERIE` | Ya no se produce: `WM_SKUS_FACTURA_MANUAL` está vacía desde el 25-nov (Finanzas, A3) y las bicis eléctricas las factura 04 como cualquier otra venta | — |
| `TOTAL_DIFF`, `XML_INVALIDO` | No cuadra | Finanzas |
| `WM_CFDI_NO_VIGENTE` | El SAT reporta cancelado el CFDI de Walmart: no se replica | Finanzas |
| `WM_PEDIDO_CANCELADO`, `WM_CANCELACION_PARCIAL` | Walmart canceló el pedido (o parte) y la SO sigue viva | 01 la reevalúa |
| `SO_INCOMPLETA` | A la SO le falta un producto que Walmart vendió | 01 la reevalúa cuando se corrige la SO |
| `WM_LINEA_REVISAR`, `WM_ADOPTADA_REVISAR` | El CFDI no corresponde a la línea de la SO, o la factura que ya existía no coincide con él | Finanzas; 01 la reevalúa |
| `WM_BACKLOG_CFDI_CANCELADO` | La SO tuvo un CFDI nominativo que se canceló sin reemplazo | Finanzas (cierre anual) |
| `WM_NOMINATIVA_UNICA` | Odoo rechazó un segundo CFDI nominativo en la misma SO | 03 la reintenta en cada corrida, sin gastar reintentos |
| `ERROR` | Falló Odoo o el `create` | 03 y 04 la reintentan hasta 3 veces; agotada, a mano: ver abajo |

**Qué pasa con un `ERROR`** (desde el 24-dic, PR #103).
- El motivo está en `error_log`. La siguiente corrida lo vuelve a tomar mientras `retry_count_loader` sea menor a 3. Antes de crear busca la factura del intento anterior: si está en borrador la retoma, y si ya está publicada la da por hecha.
- Con 3 intentos se queda en `ERROR` y sale en el control de 05. Corregida la causa, se regresa a mano a `PENDING_WM_LINK` (CFDI de Walmart) o `PENDING_WB_INVOICE` (público general) con `retry_count_loader` en 0.
- **Timbrado fallido de 04:** la factura queda publicada y la fila en `WB_INVOICED` con `TIMBRADO_FALLIDO`. 04 vuelve a timbrarla, hasta 3 veces y dentro de las 72 h del SAT, después de repetir los candados (PR #105).

**Pedidos con varios CFDI de Walmart.** Walmart timbra un CFDI por pieza. Del ~17 al 24-dic-2026 Odoo rechazó publicar una segunda factura nominativa en la misma SO; esa regla ya está apagada. Dejó 74 filas con borrador y 121 sin él.
- **24-dic, primera corrida con el PR #103:** 74 facturas publicadas en WALM ($111,649.06), todas con diferencia $0.00 contra el CFDI: 73 de los 74 borradores y 1 de los 121. De ellas, 24 no tienen salida de almacén registrada, así que su 205.06.003 sigue abierta.
- **Queda un borrador:** FI-5361 de SO10490087 ($1,999.00), en `ERROR` porque ya existe otro asiento con ese nombre. Le queda un intento.
- **Quedan 120 en `WM_NOMINATIVA_UNICA`** (56 SO, $192,912.91): las toma la corrida del 25-dic a las 10:30.
- Entran con la fecha de su CFDI. No se publican a mano. Si Odoo vuelve a rechazar, no se evade quitando la SO ni cambiando el receptor.
- `WM_SO_PRIMERO` (SO10098173 y SO10146639 van primero en la cola) ya se puede vaciar en el YAML: FI-3075, 3076, 3078 y 3281 están en `WM_LINKED`.

**Fuente propia de Fénix** (`marketplace='WALMART_FENIX'`, misma tabla):

| `mkp_order_id` | Estados | Escribe |
|---|---|---|
| `PRECFDI:<cfdiid>` | `RECIBIDO`, `CON_ERROR`, `NUEVO` | 00b (cada corrida reescribe todo; una petición que desaparece se queda) |
| `BLOQUEADO:<id>` | `BLOQUEADO` (falta serie, lote o pedimento) | 00b |
| `CFDI:<UUID>` | `SIN_LIGAR` → `LIGADO` (`raw_json`: `iderp`, `orden`, `cfdiid`, `metodo` = `crawler`, `folio_pedido`, `api_ventana` o `folio_tramo`) | 02 |
| `ETL:ULTIMA_CORRIDA` | `OK` | 00b, solo si las cuatro llamadas a la API salieron bien |

## Blindajes (CLAUDE.md §6)

- `concurrency: limit 1, behavior: FAIL`, sin retry.
- Revalidación fail-closed antes de cada `create` (`facturas_existentes`: `invoice_origin`, `ref AUTOINV:<SO>%` y `invoice_ids`, que ve las globales y las del proceso manual con `ref=''`).
- Idempotencia: `AUTOINV:<SO>` (WB) y `AUTOINV:<SO>:<UUID>` (Walmart).
- Escritura con red caída → `OdooWriteUncertain` → se busca por `ref`, nunca se reintenta.
- 04 no emite si la última corrida buena del ETL de la API de Fénix (00b) tiene más de `WM_FENIX_MAX_HORAS` (6 en el flujo), y justo antes de emitir vuelve a buscar peticiones de la API y filas del crawler para las órdenes del lote.
- Con el mes de la venta ya cerrado, una petición a Fénix `CON_ERROR`, o `NUEVO` con más de `WM_FENIX_NUEVO_HORAS` (24), ya no detiene la venta. `RECIBIDO`, `BLOQUEADO` u otro estado sí. En un pedido partido solo cuentan las peticiones de las líneas de esa orden de compra.
- 07 no cancela la factura a público general de una SO que quedaría con varios CFDI si Odoo acaba de rechazar un segundo nominativo. Una cancelación que rechaza el PAC se pide hasta en 3 corridas; después avisa por Slack.
- 01 reevalúa las ventas abiertas desde `WM_ABIERTAS_DESDE` (2026-11-01), aunque ya no estén en su ventana.
- 03 solo replica un CFDI que el SAT reporta `Vigente` (consulta pública); si el servicio no responde, no crea.
- Un CFDI de Walmart solo se liga a una línea cuando no hay duda (crawler, folio con el pedido, camino rápido o un tramo de folios con una sola forma de emparejar); nunca por aproximación. Una petición recibe un solo CFDI y una línea no recibe más CFDI que piezas vendidas.

## Probar en local

Desde esta carpeta, con el Python del `.venv` del repo. Por defecto `WM_ENTORNO=staging` (tablas `_staging`, `ODOO_TEST_URL`, timbrado apagado, tope de 20 facturas).

```powershell
$env:WM_DRY_RUN = "1"; $env:WM_START_DATE = "2026-10-01"; $env:WM_END_DATE = "2026-11-01"
..\..\..\..\.venv\Scripts\python.exe 01_wm_miner.py          # solo lee
Remove-Item Env:WM_DRY_RUN
..\..\..\..\.venv\Scripts\python.exe 00_wm_precheck.py
..\..\..\..\.venv\Scripts\python.exe 00b_wm_fenix_etl.py     # API de Fenix (FENIX_WALMART_* en el .env)
..\..\..\..\.venv\Scripts\python.exe 01_wm_miner.py          # escribe mkp_billing_staging
..\..\..\..\.venv\Scripts\python.exe test_sat_descarga.py    # firmado, sin SAT
..\..\..\..\.venv\Scripts\python.exe 02_wm_xml_loader.py     # SAT (SAT_FIEL_* en el .env); correr de nuevo mas tarde para descargar
# Respaldo con ZIP: $env:WM_XML_PATH = "C:\ruta\xmls_walmart.zip"
..\..\..\..\.venv\Scripts\python.exe 03_wm_loader_pull.py
..\..\..\..\.venv\Scripts\python.exe 04_wm_billing_push.py
..\..\..\..\.venv\Scripts\python.exe 05_wm_control.py
```

## Validación de solo lectura (12-nov-2026)

- **Miner en `WM_DRY_RUN` (sep y oct).** Septiembre: 2,044 órdenes para WB, 265 CFDI de Walmart, 6 SO canceladas, 7 duplicadas y 25 `WM_CFDI_REVISAR`. Octubre: 1,684 para WB, 197 CFDI de Walmart, 3 sin SO, 32 SO canceladas, 6 duplicadas, 5 mixtas y 22 `WM_CFDI_REVISAR`. Cuadra con el perfil del análisis.
- **Fénix contra el SAT.** De los 197 CFDI de Walmart de octubre, 192 están en la carpeta `xmls_walmart` de Finanzas. En los 192 coinciden el UUID, el emisor `SRE1410278MA` y el total al centavo con Fénix; son tipo I, nominativos y de un solo concepto. Los otros 5 no están en la carpeta. 187 cuadran ±$1 contra el precio de Walmart; los 5 restantes se van a `TOTAL_DIFF`.
- **CSV de Finanzas.** `autofacturacion.csv` de octubre trae XML solo en 2 de 129 filas: el miner encuentra 197 CFDI de Walmart en el mes. Además, 48 de las 163 SO de `facturacion_global.csv` (la lista para timbrar WB) ya tienen CFDI vigente de Walmart. Según los resultados del 1a1 manual, 21 se timbraron el 2–3 de noviembre (ej. SO10311316 → INV/2026/181091) y los 26 CFDI de Walmart de esas SO son anteriores al 2 de noviembre: **probable doble CFDI, confirmar en Odoo y en el SAT**.
- **`00_wm_precheck.py` contra el Odoo de pruebas** (`somosreyes-test-06-nov-2026`): encuentra la CxC, la 205.06.003 y `Team_Walmart` (id 30). Fénix: 244.7 h sin cargarse.
- **Sin ejecutar:** 01 escribiendo, 02, 03, 04 y 05 (escriben en MySQL u Odoo).

## Validación del cliente del SAT (13-nov-2026)

- **`test_sat_descarga.py`, ida y vuelta** con una e.firma ficticia: los cinco sobres (autenticación, solicitud por día, solicitud por folio, verificación y descarga) son XML válido, el digest corresponde al nodo firmado y la firma RSA-SHA1 se verifica con la llave pública.
- **Contra la referencia**, con la e.firma de pruebas del SAT (`EKU9003173C9`) y los casos de phpcfdi: los cinco sobres salen idénticos en forma canónica, con el mismo `DigestValue` y el mismo `SignatureValue`. También se leen bien las respuestas de ejemplo (token, verificación con 2 paquetes, paquete ZIP).
- **Contra el SAT real**, con esa misma e.firma pública de pruebas:
  - La autenticación **devolvió token**.
  - La solicitud llegó y el SAT la rechazó con `305 Certificado Inválido`: el certificado de pruebas no es de producción. No hubo 301/302 (*XML o sello mal formado*), así que el formato y la firma son aceptados.
- **No probado:** el ciclo completo con la e.firma real de `SRE1410278MA` (solicitud aceptada, verificación, descarga y carga a la tabla).

## Prueba con la e.firma real y en Odoo pruebas (19-nov-2026)

**SAT, e.firma de `SRE1410278MA`:**
- **e.firma:** abre con su contraseña del `.env` y la llave corresponde al certificado, vigente hasta el 15-sep-2029.
- **Autenticación:** token recibido.
- **Solicitud por folio** del CFDI de Walmart `78EB8339-…F15C` (SO10187391): `5000 Solicitud Aceptada`.
- **Verificación:** horas después quedó `TERMINADA`, con 1 CFDI y 1 paquete.
- **Descarga:** ZIP con el XML; UUID, emisor `SRE1410278MA`, total $1,358.99 y serie-folio `FI 3482`, el mismo Folio del CSV de Finanzas de julio.
- **No probado:** el ciclo dentro de 02, con sus filas `SAT_DESCARGA`. Para no gastar las 2 solicitudes "de por vida" por día, la carga de XML de esta prueba se hizo con la carpeta de Finanzas.

**Flujo en `somosreyes-test-13-10-2026-41883942`, ventana octubre, timbrado apagado:**

| Paso | Resultado |
|---|---|
| 00 | Odoo, CxC, 205.06.003, `Team_Walmart` y la e.firma OK. Fénix: 413 h sin carga |
| 01 | 1,949 filas: 1,684 para WB, 197 CFDI de Walmart, 68 en espera (32 SO canceladas, 22 REVISAR, 6 SO duplicadas, 5 mixtas, 3 sin SO) |
| 02 (carpeta de Finanzas) | 192 de 197 XML cargados; los 5 que faltan no están en la carpeta |
| 03 (tope 20) | 20 facturas creadas, todas con dif $0.00; los pedidos de varias unidades salen con una factura por CFDI (SO10352113: 4). 30 adoptadas del proceso manual (UUID con sufijo `@`). **6 `DOBLE_CFDI` reales**: facturas a público general que el 1a1 manual timbró el 2–3 de noviembre (INV/2026/181084 a 181106) sobre pedidos que Walmart ya había facturado al cliente |
| 04 (tope 20; `WM_FENIX_MAX_HORAS=1000` solo para la prueba) | 20 facturas creadas, dif de ±$0.02 como máximo. 432 ya facturadas por el proceso manual. 7 SO en borrador confirmadas |
| 05 | Conteos y alertas OK. Cruce con el CSV de Finanzas: 36 SO del CSV están fuera de la ventana de octubre |

**Asiento de ejemplo (INV/2026/255548, CFDI de Walmart):** cliente GRUPO CALZAPATO (receptor del CFDI), Dr 105.01.007 729.00 / Cr 401.01.001 628.45 / Cr 208.01.001 100.55 / Dr 501.01.001 249.53 / Cr 205.06.003 249.53, conciliada con la salida; XML adjunto, uso G03.

**205.06.003 con WFS.** Las 40 facturas son WFS:
- **21 conciliadas** con su salida.
- **10 sin salida porque Walmart no las ha enviado** (`Created`).
- **8 `Delivered` y sin salida en Odoo** al 13-nov: validar con Operaciones cómo y cuándo se registra la salida de WFS.

**Lo que quedó en la base de pruebas:**
- **Facturas:** INV/2026/255545 a 255584, 40 publicadas sin timbrar.
- **Clientes nuevos:** 9 (ids 170523 a 170531).
- **SO:** 7 confirmadas.
- **Tabla de control:** `finance.mkp_billing_staging` con `marketplace='WALMART'`.

## Contraste con los correos de Finanzas (17 al 19-nov-2026)

| Punto del correo | Qué pasó (evidencia) | Cómo lo cubre este flujo |
|---|---|---|
| 1. Pedidos de varias unidades (29 borradores, 166 pedidos incompletos) | El CSV de Finanzas traía **una fila (un Folio) por pedido** (`Julio/autofacturacion.csv`: `600000104852023,3482`), así que solo entraba un CFDI. El script recorría las piezas de la línea y creaba la factura de la segunda sin XML. En Odoo pruebas: SO10187391 tiene 339171 publicada y 339172 en borrador, creada 4 s después por el mismo script ("Autofacturación (Odoo 18)"), sin adjunto | El universo de CFDI sale de Fénix (una fila por CFDI). Una factura por UUID (`AUTOINV:<SO>:<UUID>`). 03 solo crea facturas con XML y valida el total antes del `create` |
| UUID en Odoo | Las facturas del proceso manual guardaron el UUID con el sufijo del archivo (`78EB8339-…F15C@3000000000XX0`). Un cruce por UUID exacto no las reconoce | `normalizar_uuid` quita el sufijo: esas facturas se adoptan, no se duplican. **Para el cruce de Finanzas:** comparar sin el sufijo |
| 2. SO10022462 y SO10016216 (1 unidad) | Su única factura es un borrador de DataBot sin chatter ni adjunto (3-may 19:47 y 31-may 20:50). El del 3-may coincide con la corrida de la factura global (INV/2026/00458, 3-may 19:27) | Estado `BORRADOR_AJENO`: no se crea nada encima. Cuando Finanzas cancela el borrador, la orden se reevalúa y se replica el CFDI de Walmart |
| 3. SO10292125 (cierre a público en general) | Bitácora `Septiembre/resultado_walmart_1a1_20261002_160526.csv`: `ERROR_CONFIRMACION`, *Posting indeterminado: message_post: 502 BAD GATEWAY*. El 502 llegó en el chatter, antes de publicar; quedó el borrador `AUTOINV:SO10292125` (CxC 105.01.007) y nadie lo retomó | 04 escribe el chatter después de publicar. Su propio borrador (`AUTOINV:<SO>`) lo retoma en la corrida siguiente, desde el 24-dic (ver "Tabla de control") |
| Correo 2, 1.1: carga mensual de facturas de Walmart en 105.01.001 | Confirmado en Odoo pruebas (339171, 25577: CxC 105.01.001, cliente "Walmart") | 03 fuerza la 105.01.007. El cliente de la factura es el receptor del CFDI (RFC del comprador), no "Walmart": **confirmar con Finanzas** |
| Correo 2, 1.1: equipo de la factura | — | 03 y 04 ponen `Team_Walmart` |
| Correo 2, 2.1: asientos | La factura original lleva el costo contra 205.06.003 | 03 y 04 son la "factura original": Dr CxC / Cr 401 y 208, Dr 501 / Cr 205.06.003 |
| Correo 3: Walmart | Solicitadas por el cliente → portal de Walmart con nuestros sellos. No solicitadas → script automático. Portal de Somos Reyes → nada | 02/03 replican las del portal de Walmart; 04 timbra las no solicitadas. El bloqueo del portal de Somos Reyes es otra tarea; si algo entra por ahí, la revalidación lo ve |
| Correo 3: bicis eléctricas | Walmart las bloqueó en su portal y las deriva a Somos Reyes; se facturan a mano (CS + Finanzas) con número de serie. En FTM hay 629 líneas en 2026 (`EBIKE500-*`, `EBIKE350-B`, `EX-1*`) | Sin trato especial desde el 25-nov (Finanzas, A3): 04 las factura a público general. Si Walmart ya emitió el CFDI, se replica igual |
| Acción 24: sanear 166 pedidos y 348 CFDI | — | Correr el miner con `WM_START_DATE` histórico (FTM empieza en ene-2026). Primero cancelar los borradores ajenos. Los 43 de Odoo 15 quedan en `NO_SO` |

## Fuente propia de Fénix: validación en staging (23-nov-2026)

**API de Fénix** (`00b`): 1,258 peticiones recibidas, 209 con error y 14 nuevas; 0 bloqueadas. La API ignora el rango de fechas y siempre regresa todo. De los 197 CFDI de octubre del crawler, la petición de 196 está en la API (el `invoiceno` del crawler coincide). El que falta, pedido **600000121084541** (CFDI `aa32c3ce`, vigente), no sale en ninguna lista de la API: por eso existen el barrido del SAT y el candado B2 de 04.

**Repositorio** (carpeta de octubre de Finanzas, 140,514 archivos leídos, 52 min): 232 CFDI de Fénix reconocidos por PAC + serie; **los 232 están en el crawler** (ningún falso positivo).

**Ligado sin crawler** (solo camino rápido, 23-nov): 110 de 232 ligados, **los 110 iguales al crawler**, 0 errores; 122 quedan `SIN_LIGAR`. Con el crawler encendido se ligan los 122 restantes. El 24-nov subió a 203 con el folio (ver abajo).

**Miner de octubre:**

| | Solo crawler (19-nov) | API + repositorio, crawler apagado | API + repositorio + crawler |
|---|---|---|---|
| Para timbrar WB | 1,684 | 1,681 | 1,680 |
| CFDI de Walmart (filas) | 197 | 105 + 63 órdenes `PENDING_WM_UUID` | 198 + 13 `PENDING_WM_UUID` |
| `WM_CFDI_REVISAR` | 22 | 17 | 17 |
| `ORDEN_MIXTA` | 5 | 0 | 0 |

Sin crawler, solo 1 orden queda para timbrar WB cuando Walmart ya la facturó (la 600000121084541). **Candado B2** (CFDI sin ligar timbrado hasta 7 días después de la venta, mismo total y mismo UPC): el 23-nov, sin crawler, detenía ese caso y el 6.9 % de las órdenes de WB (118 de 1,721). Con el ligado por folio y el UPC de `wm_order_line` baja a 0.6 % (ver abajo).

**Flujo completo en `somosreyes-test-13-10-2026-41883942`** (00 → 00b → 01 → 02 → 01 → 03 → 04 → 05, crawler encendido, 02 sin e.firma para no gastar solicitudes del SAT):
- 03: 20 facturas con dif $0.00 (INV/2026/255585 a 255604), todas confirmadas `Vigente` en el SAT antes del `create`; 30 adoptadas; 2 `TOTAL_DIFF`; más `DOBLE_CFDI` (lista abajo).
- 04: 20 facturas a público general, dif ±$0.01 (INV/2026/255605 a 255624); 330 ya facturadas; 0 detenidas por B o B2.
- 05: ETL de Fénix con 0.1 h; crawler con 517 h.

- 03 sin tope sobre el resto de octubre: 23 creadas más, 51 adoptadas, 2 `TOTAL_DIFF`, 0 errores. Ya no queda ningún CFDI de Walmart de octubre pendiente de replicar.

**Dobles CFDI de octubre confirmados en el SAT** (las dos facturas vigentes): **15 facturas a público general** sobre 20 CFDI de Walmart. Las 6 del correo (INV/2026/181084, 181088, 181089, 181097, 181105, 181106) y además:

| Factura a cancelar | SO | Total | CFDI de Walmart |
|---|---|---|---|
| INV/2026/181098 | SO10325753 | $4,349.00 | 1 (05-oct) |
| INV/2026/181107 | SO10330699 | $5,818.00 | 2 (06-oct) |
| INV/2026/181113 | SO10335253 | $1,799.00 | 1 (09-oct) |
| INV/2026/181119 | SO10336204 | $2,899.00 | 1 (09-oct) |
| INV/2026/181120 | SO10326227 | $2,998.99 | 1 (06-oct) |
| INV/2026/181121 | SO10328570 | $5,499.00 | 1 (06-oct) |
| INV/2026/181142 | SO10324742 | $549.00 | 1 (07-oct) |
| INV/2026/181154 | SO10340774 | $2,945.01 | 5 de $589 (12-oct) |
| INV/2026/181173 | SO10349009 | $1,199.00 | 1 (15-oct) |

## Fuentes de Walmart y ligado por folio (24-nov-2026)

### Qué trae cada fuente

| Fuente | Cómo se llena | Trae | No trae | Última carga |
|---|---|---|---|---|
| `wm_fenix_invoices_report` (crawler, `crawler_wm_invoices.py`) | Selenium sobre el portal `edifacturacionsellers.com` (Reportes > Reporte CFDI, últimos 30 días). Lo corre Data a mano en Windows (lee la versión de Chrome del registro) | Una fila por petición: `identificador`, `invoice`, pedido, línea, **UUID**, `estado_cfdi` (`CON_XML_PDF`, `ERROR`, `CANCELADO`, `REEMPLAZADO`), UPC, total | — | **2-nov-2026** (22 días) |
| API de Fénix (`00b`) | En vivo, cada corrida | Las mismas peticiones: **`cfdiid` = `identificador` e `invoiceno` = `invoice`** (232 de 232) y su estado | **El UUID** y el estado del CFDI | Cada corrida |
| FTM (`wm_financial_transactions_master`) | ETL de Data (Yanina), fuera de este repo; carga diaria (24-nov: 67 filas nuevas y 455 actualizadas). Es una tabla **consolidada** por línea (`so_prime_line_sub_line_no`): la orden de la API de Walmart (`wm_order_line`), los pagos del reporte de pagos de Walmart (`wm_payments_report`: un renglón por línea y concepto, de ahí `venta`, `comision`, `killer`, retenciones, cargos WFS y sus fechas de pago; `venta` coincide en 4,010 de 4,108 líneas de sep–oct), las devoluciones (`wm_return_orders`, filas `type='Refund'`) y el crawler de Fénix (`wm_invoice_*`) | Ventas, devoluciones y cobros. Las columnas `wm_invoice_uuids`, `wm_invoice_count`… **salen del crawler**: los 1,622 UUID están en el crawler y noviembre tiene 1 | Fuente independiente de UUID | 22-nov |
| `wm_new_orders` / `wm_order_line` | API de Walmart | Orden, línea, SKU, **UPC**, precio, estado | Nada de facturación | 24-nov |

**¿La API sustituye al crawler?**
- **Para saber quién pidió factura, sí.** Están 196 de 197 peticiones de octubre; la que falta la cubren el barrido del SAT y el candado B2.
- **Para saber qué UUID tiene cada factura, no.** La API tiene 12 métodos (especificación OpenAPI completa), y ninguno de sus modelos trae el UUID del CFDI timbrado:
  - `descargarLista` entrega la petición (pre-CFDI), no el CFDI.
  - `recibirCfdiTimbrado` sirve para **subir** un CFDI, no para descargarlo.
- **El script viejo tampoco lo sacaba de una API.** `invoice_creation_qtyV18.py` tomaba el UUID de la columna `xml` de `autofacturacion.csv`, que Finanzas armaba a mano con el mismo reporte del portal.
- **El sustituto:** el XML del SAT más `ligar_cfdis`, que liga el 87 % sin el crawler.

### Pruebas (solo lectura, o tabla temporal de MySQL que no toca staging)

| # | Prueba | Para qué | Resultado |
|---|---|---|---|
| 1 | Columnas y fecha de carga de las cuatro tablas | Saber qué trae cada una | Tabla de arriba |
| 2 | UUID de FTM contra el crawler | ¿FTM es otra fuente de UUID? | 1,622 de 1,622 están en el crawler: no |
| 3 | Campos de la API dentro del XML | Buscar una llave exacta | Sin addenda; ningún `cfdiid`, `invoiceno` ni `reqtransactionid` en el XML |
| 4 | `Folio` del XML contra el `cfdiid` (verdad: crawler) | ¿El orden alinea? | Folios 4075–4374 (229): **0 inversiones**. 3 folios traen el pedido |
| 5 | UPC del XML contra `wm_order_line` | ¿Sirve para distinguir? | 232 de 232 iguales (y 2,064 de 2,064 contra el crawler) |
| 6 | Simulación de reglas | Elegir la regla | Ventana de 24 h + UPC: 128 bien. Ventana de 7 días: 1 mal. Sin API (fecha de venta + UPC): 2 a 4 mal. **Las tres se descartaron.** Tramo de folios: +90, **0 mal** |
| 7 | Tramo de folios con la mitad de las anclas | ¿Falla si hay menos ligas previas? | 0 errores; cobertura 70–76 % |
| 8 | `ligar_cfdis()` real, crawler apagado, sobre tabla temporal | Probar el código, no la simulación | **203 de 232 bien** (110 camino rápido + 90 tramo + 3 folio con pedido), **0 mal**, 29 `SIN_LIGAR`. Staging intacta |
| 9 | Candado B2 con el UPC de `wm_order_line`, sin crawler | ¿Cuánto frena? | **10 de 1,721 órdenes WB (0.6 %)**, antes 118 (6.9 %). El caso 600000121084541 sigue detenido |

**Cambios en el código:**
- `_wm_common.ligar_cfdis`: folio con el pedido, tramo de folios, UPC, y una petición por CFDI.
- `_wm_common.upc_por_linea`: nueva.
- `04.cfdi_sin_ligar_posible`: usa el UPC de la línea en vez del mapa aprendido. Se borró `upc_por_sku`.

**No probado:**
- **Otro mes.** Solo octubre tiene XML en el repositorio. No se pidió otro mes al SAT para no gastar solicitudes que producción va a necesitar.
- **La corrida completa en Odoo con el ligado nuevo.** En staging los 232 ya estaban ligados por el crawler, así que 01 y 03 no tendrían nada nuevo que hacer.

## Pruebas del 24-nov-2026 (tarde): SAT real, SIN_LIGAR y noviembre

Todo en staging (`finance.mkp_billing_staging`) y Odoo pruebas `somosreyes-test-13-10-2026-41883942` (copia con órdenes hasta el 13-nov), crawler apagado, timbrado apagado.

### Ciclo de 02 con el SAT real

Ya había corrido completo el 23-nov para el 30 y el 31-oct (1,353 y 11,953 CFDI; 1 y 2 paquetes). El 24-nov se pidieron con `WM_SAT_SOLO_DIAS` el **6-oct** y del **1 al 23-nov**:

| Qué | Resultado |
|---|---|
| Solicitudes | 24 aceptadas (5000). El SAT terminó la verificación de las 24 en 25 minutos |
| Descarga | 24 paquetes, 73,737 CFDI de la empresa. Se guardaron 535 de Fénix (noviembre) y se desechó el resto |
| 6-oct contra la carpeta de Finanzas | El SAT trajo 34 CFDI de Fénix y **los 34 ya estaban** en el repositorio cargado con la carpeta de Finanzas: 0 nuevos y 0 faltantes |
| Fallas de red | 3 corridas con *timeout* al conectar con el SAT. La corrida siguiente retomó donde iba, sin perder paquetes ni repetir solicitudes |
| Segunda descarga | Del 1 al 20-nov quedaron `definitiva=True`, porque se pidieron en D+4 o después. Del 21 al 23-nov quedaron provisionales: se vuelven a pedir del 25 al 27-nov |

Costo: el 6-oct y del 1 al 23-nov ya gastaron 1 de sus 2 solicitudes. Producción no los vuelve a pedir si se siembra con estas filas (ver "Pendiente antes de producción").

### Por qué queda SIN_LIGAR (octubre, crawler apagado)

Son 29 de 232 CFDI, de **13 órdenes: el 0.7 % de las órdenes de Walmart del mes** (12.5 % de los CFDI de Walmart).

| CFDI | Motivo |
|---|---|
| 22 | **Ambiguos.** El mismo cliente compró piezas iguales al mismo precio en varias órdenes: 10 CFDI de $589 en 2 órdenes, 10 de $1,359 en 3 órdenes (con 6 órdenes candidatas) y 2 de $3,738 en la misma línea. En cada grupo **todos los CFDI tienen el mismo receptor** |
| 4 | El total del CFDI es menor que el precio de FTM (de $70 a $600). Aunque se ligaran caerían en `TOTAL_DIFF`, así que Finanzas los ve de todos modos |
| 2 | Una sola petición candidata, pero a 68 min y a 12 días del timbrado: fuera de la ventana y de un tramo |
| 1 | El pedido no tiene petición en la API (600000121084541) |

**¿Requiere a una persona?** No siempre. Con el crawler al día se ligan los 29.

Sin el crawler hay una regla segura, **todavía no implementada**, que ligaría 12 de los 22 ambiguos. Se aplica a un grupo cerrado: N CFDI con el mismo receptor, UPC y total, que solo pueden ir a N piezas pedidas, y esas piezas no tienen otro CFDI posible. En ese caso cualquier forma de emparejarlos da el mismo resultado contable: mismo cliente, producto y precio, y cada orden recibe sus piezas.

Lo que queda (el grupo de $1,359, los 2 fuera de ventana y el que no está en la API) sí necesita el crawler o la liga manual.

### Noviembre (ventas del 1 al 12-nov, crawler apagado)

| Paso | Resultado |
|---|---|
| 00b | 1,267 peticiones recibidas, 210 con error y 14 nuevas |
| 01 | 1,514 órdenes para WB, 85 `PENDING_WM_UUID`, 30 SO canceladas, 8 duplicadas, 7 `WM_CFDI_REVISAR`, 13 bicis eléctricas y 1 sin SO |
| 02 | 535 CFDI de Fénix (1 al 23-nov): **356 ligados (66 %)** (256 por el camino rápido, 15 por el folio con el pedido y 85 por tramo) y 179 `SIN_LIGAR` |
| 01 (segunda pasada, con la corrección) | 101 CFDI de Walmart de las ventas del 1 al 12-nov tomaron su XML del repositorio |
| 03 (sin tope) | **92 facturas sin timbrar (INV/2026/255698 a 255789), las 92 con dif $0.00**. 89 quedaron conciliadas con su salida y 3 no tienen salida todavía. Se crearon clientes nuevos con el RFC del receptor. Las otras 9 no se crearon: el SAT no respondió la consulta de vigencia, así que 03 se detuvo como debe y las reintenta en la corrida siguiente |
| 04 (tope 50) | 50 facturas a público general (INV/2026/255648 a 255697), dif de $0.01 como máximo, 0 errores. El candado B2 detuvo **21 órdenes** (`RECLASIFICAR`), el 1.4 % |

**Noviembre liga menos que octubre (66 % contra 87 %).** La semana del Buen Fin (13 al 20-nov) trajo de 38 a 75 CFDI de Walmart por día, contra unos 8 en octubre. Con tanto volumen hay más piezas iguales y más brecha entre la petición y el timbrado. De los 179 `SIN_LIGAR`:
- 75 no tienen ninguna petición candidata;
- 59 tienen una a ≤ 30 min, pero son ambiguos;
- 45 tienen la candidata más cercana a más de 30 min.

**Lo que no se pudo verificar:** si los 356 ligados de noviembre son correctos. El crawler no se carga desde el 2-nov, así que no hay contra qué comparar. Hace falta que Data lo corra una vez.

**Lo que quedó en la base de pruebas:** INV/2026/255648 a 255789 (142 facturas publicadas sin timbrar) y 68 clientes nuevos creados por 03 (ids 170551 a 170618).

**Error encontrado y corregido.** La segunda pasada de 01 creaba las filas `<orden>:<UUID>` sin XML: el XML solo se copiaba del repositorio al empezar 02. Por eso 03 no replicaba lo recién ligado hasta la corrida siguiente, aunque el YAML dice que lo hace en la misma. Ahora 01 llama a `llenar_xml_desde_repositorio` (en `_wm_common`) al terminar de escribir.

## Respuesta de Finanzas (25-nov-2026) y cambios

| Punto | Pedido | Cambio | Por qué y cómo |
|---|---|---|---|
| A1 | IVA como **no cobrado** (209.01.001) hasta el cobro | 03 y 04 usan el impuesto **14** (`WM_TAX_ID`), no el 38 | En Odoo el 14 ("16%") es exigible al cobro con transitoria 209.01.001: al publicar va a la 209 y Odoo lo pasa a la 208 al conciliar el cobro. El 38 (ML y Amazon) es exigible al facturar. `cargar_catalogos` valida que el impuesto sea al cobro con la 209, y si no, no factura. **ML y Amazon van en su propia rama** |
| A3 | Bicis eléctricas sin trato especial | `WM_SKUS_FACTURA_MANUAL` vacío por defecto | Ya no existe `FACTURA_MANUAL_SERIE`: pasada la gracia, 04 las factura a público general |
| A4 | Gracia lo más larga posible, desde `order_date` | `WM_GRACE_DAYS=7` | 434 peticiones de ventas hasta el 9-oct: 94 % llega en 3 días, 99.8 % en 5 y 100 % en 10. Más de 7 días casi no evita dobles CFDI y amontona el cierre de mes (todo lo pendiente se timbra los días 1 y 2; ~500 órdenes con 7 días) |
| B2 | Una factura por CFDI vigente; público general una por orden | Sin cambio | Ya era así (03 por UUID, 04 por SO). 03 respeta la cantidad del CFDI (hay de 2 y 4 piezas) |
| B3 / D4 | Completitud siempre contra el SAT | 05 reporta **completitud contra el SAT** | El universo es el repositorio de la descarga masiva: CFDI en Odoo, ligados sin factura y sin ligar. Los que faltan salen en el CSV (`SAT_SIN_FACTURA_EN_ODOO`) |
| C1 | Importar los CFDI faltantes y corregir la existente | 03 adopta una factura existente **solo si coincide** con el CFDI | Si no coinciden total, cliente (RFC), CxC o diario → `WM_ADOPTADA_REVISAR` con el motivo. Esas facturas las corrige el traslado de 2026 (C3). Las piezas que faltan se importan normal |
| C2 | Datos cruzados (UUID con otro producto y monto) | 03 nunca usa la línea de otro SKU; el UPC del CFDI tiene que ser el de la línea | **Causa:** si la línea del SKU ya estaba facturada, 03 tomaba "la única línea pendiente" aunque fuera otro producto. En SO10339388 la línea GARDENSET3 la había tomado INV/2026/171511 (proceso manual, con el UUID equivocado), y 03 puso el CFDI de $1,605 sobre la línea LIVGREEN4. Ahora → `WM_LINEA_REVISAR` |
| C3 / D5 | CFDI de Walmart en el diario WALM con su serie y folio | 03 crea en el diario `WALM` (`WM_JOURNAL_CODE`) con nombre `FI-<folio>` | Mismo patrón que `MELI-xxxxx` y `AB-xxxx`. No consume la secuencia INV. 04 (público general) sigue en INV |
| C6 | Monto: `price_amount` cruzado con la SO | Sin cambio | 04 factura las líneas de la SO y las cruza contra `price_amount` (±$1, si no `TOTAL_DIFF`). 03 toma el monto del CFDI y lo cruza contra `price_amount` por pieza. Nunca se usa `tax_amount` |
| C7 | Solo CFDI vigentes | Sin cambio | El crawler solo cuenta `CON_XML_PDF` (incluye `REFACTURAR`); la descarga pide solo vigentes, y 03 consulta el SAT antes de crear |

**Regla de grupo cerrado** (`WM_GRUPO_CERRADO`, 5.º método de `ligar_cfdis`). Aplica a N CFDI del mismo receptor, UPC, total y piezas que solo pueden ser de N peticiones libres, y esas peticiones de ningún otro CFDI. Se emparejan en orden de folio y `cfdiid`. Medida contra el crawler en octubre (tabla temporal):

| Modo | Ligas nuevas (oct + nov) | Octubre | Errores contra el crawler |
|---|---|---|---|
| `orden` (por defecto): solo si las N peticiones son de la misma orden | 21 | 207 de 232 (89 %) | 0 |
| `cliente`: también entre órdenes del mismo cliente | 71 | 227 de 232 (98 %) | 2: CFDI cruzados entre dos órdenes del mismo cliente |

**Prueba en Odoo pruebas (25-nov, staging, timbrado apagado).** El diario `WALM` (id 231) se creó en la copia de pruebas, porque esta es del 13-nov y Finanzas lo creó después en prod.

| Qué | Resultado |
|---|---|
| 03, CFDI de noviembre | **14 facturas en el diario WALM, nombradas `FI-4384`, `FI-4714`…**, dif $0.00. No consumieron la secuencia INV: la siguiente de 04 fue INV/2026/255798 |
| IVA | FI-4384: Dr 105.01.007 1,149.00 / Cr 401.01.001 990.52 / **Cr 209.01.001 158.48** / Dr 501.01.001 640.80 / Cr 205.06.003 640.80. Las 10 de público general de 04 (INV/2026/255798 a 255807) también van a la 209 |
| C1, SO10352113 | INV/2026/171541 → `WM_ADOPTADA_REVISAR`: "cliente Walmart (sin RFC) vs receptor GCA951222FA5; CxC 105.01.001; diario Customer Invoices". Las otras 4 piezas ya estaban importadas |
| C2, SO10339388 | INV/2026/171511 (UUID 8B982DAA) → `WM_ADOPTADA_REVISAR`: "total 1,605.00 vs CFDI 3,270.01; cliente Walmart; CxC 105.01.001". El CFDI C10C6640 → `WM_LINEA_REVISAR`: la línea GARDENSET3 ya la facturó 171511, así que **no se crea nada cruzado** (antes salió INV/2026/255564, que se canceló en pruebas) |
| Facturas del proceso manual (octubre) | Las 111 que 03 había adoptado → `WM_ADOPTADA_REVISAR`. Las 111 tienen cliente "Walmart" sin RFC, CxC 105.01.001 y diario INV; 1 además con total distinto. Es la lista para el traslado de 2026 (C3) |
| Grupo cerrado (modo `orden`) | 17 CFDI de noviembre ligados de más; se crearon junto con los 9 que el SAT no respondió el 24-nov |
| 05, completitud contra el SAT | 767 CFDI de Fénix descargados: 163 en Odoo, 162 sin ligar y 442 ligados sin factura. Los 442 son en su mayoría las 111 por corregir y CFDI de ventas del 13 al 23-nov, fuera de la ventana de la prueba |

Emparejar por fecha en lugar de folio cruzaba 8 de 24. Un CFDI en la orden equivocada da el mismo asiento, pero confunde la NC de una devolución, por eso el modo por defecto es `orden`.

## Respuesta de Finanzas (29-nov-2026) y cambios

| Punto | Lo que dijeron | Cambio | Por qué y cómo |
|---|---|---|---|
| 1 | Los 13 "Walmart de más" eran filas sin UUID de la master | Ninguno en el flujo | El flujo no usa `wm_invoice_count` ni `wm_invoiced_amounts`: lee de la master solo `type='Order'` (sin filas repetidas por línea) y los CFDI salen del SAT. 05 ahora cuenta las líneas donde la master suma filas sin UUID (`SALUD_MASTER_CFDI_SIN_UUID`) |
| 3 | UPC de kits | Emparejamiento de respaldo por SKU | El UPC del CFDI se compara con el de **Walmart** (`wm_order_line`), no con el código de barras de Odoo: en los 4 kits coincide (750645214890, …215427, …214720, …215156). La línea de la SO se elige por SKU: 3 coinciden; en SO10018292 el producto es `SOFALUXE-BEI-OLD` (renombrado). `mismo_sku()` acepta el sufijo `-OLD` y, si Walmart vendió un solo producto y la SO tiene una sola línea pendiente, toma esa (no hay con qué cruzarse) |
| 4.2 | 25 casos con descuento en el CFDI de Walmart | Ligado y réplica | **Hallazgo:** el ligado comparaba el precio de Walmart con el total del CFDI, así que un CFDI con descuento nunca se ligaba (quedaba `SIN_LIGAR` y la orden en `PENDING_WM_UUID`). En noviembre son **104 de 576 CFDI (18 %)**. Ahora `ligar_cfdis`, 04 (B2) y 03 comparan contra el total **antes** del descuento. 03 replica el CFDI tal cual (`WM_DESCUENTO_WALMART=replicar`) y anota `descuento_walmart` y `precio_walmart` en la fila y en el chatter, para cobros. Con `retener` queda en `WM_DESCUENTO_RETENIDO` |
| 5 / C4 | Controles sobre las tablas de Walmart | 05: salud de tablas | Completitud (pedidos de `wm_new_orders` con más de 72 h que faltan en `wm_order_line` o en la master), rezago de más de 72 h, estado de la master contra `wm_order_line`, filas sin UUID contadas en la master y días de atraso del crawler. Alerta aparte por Slack |
| 5 / C4 | La master no actualiza `Cancelled` | 01: `WM_PEDIDO_CANCELADO` | **Hallazgo:** el flujo leía el estado de la master y habría facturado a público general pedidos que Walmart canceló con la SO viva. En la prueba, 04 facturó 15 (INV/2026/255565 a 255661, ninguno cobrado). Ahora 01 lee `wm_order_line`: todo cancelado y SO cancelada → `DESCARTADA`; todo cancelado y SO viva → `WM_PEDIDO_CANCELADO`; parcial → `WM_CANCELACION_PARCIAL` |
| 6 / C6 | Sumar todos los CFDI vigentes del pedido | 05: cuadre por línea | Cada línea contra todos sus CFDI ligados (precio de Walmart vs total antes del descuento). El traslado y 03 comparan cada factura contra **su** CFDI, que es lo correcto 1:1 |
| 8 | Tres PAC | `WM_PAC_FENIX` con los tres | `es_cfdi_walmart` solo aceptaba ICA050422AA6: **20 CFDI de Walmart del 1 al 3-oct (PAC LSO1306189R5) se descartaban**. Ahora acepta PPD101129EA3, LSO1306189R5 e ICA050422AA6 |
| 9, 1 | SO con líneas faltantes | 04: `SO_INCOMPLETA` | Si el total no cuadra porque a la SO le falta un SKU que Walmart vendió, no se factura incompleta: queda en `SO_INCOMPLETA` con el SKU y monto que faltan, y se reevalúa sola al corregir la SO |
| Compl. 1 | Para el estado manda el SAT | 03 y 05 | 03 ya consultaba el SAT antes de crear. Ahora también al **adoptar** una factura existente (INV/2026/171548 es una de las 8 de Luis: su CFDI está cancelado y antes solo salía por cliente y CxC). 05 revisa los CFDI replicados en los últimos `WM_SAT_REVISAR_DIAS` (7) y avisa si alguno ya está cancelado; corta tras 5 consultas sin respuesta |
| Compl. 2 | Bicis sin excepción por SKU | Sin cambio | `WM_SKUS_FACTURA_MANUAL` ya viene vacío |
| — | Carga de los XML de Luis | 02: `WM_XML_DESDE` | Con `WM_XML_PATH`, solo entran al repositorio los CFDI desde esa fecha (por defecto, la ventana del miner); lo de ene–sep es del barrido |

**Pruebas del 30-nov (staging y Odoo pruebas, timbrado apagado):**

| Qué | Resultado |
|---|---|
| Descarga del SAT contra los XML de Luis (oct–nov) | En los días que pedimos (1–23-nov, 6, 30 y 31-oct) **están todos los de Luis**. Lo que faltaba: 20 del PAC anterior (1–3-oct), 25 de días que no pedimos (1–3-oct) y 45 del 24–25-nov, que aún no tocaban. 5 que tenemos y Luis no: **cancelados** en el SAT (su ZIP es de vigentes) |
| Carga con `WM_XML_PATH` y `WM_XML_DESDE=2026-10-01` | 70 CFDI nuevos al repositorio; 1,574 de ene–sep omitidos |
| Ligado | 202 ligas nuevas; quedan 30 sin ligar (antes 162). Sin crawler, en tabla temporal: **796 de 837 (95 %)** y **0 errores** en los 246 que el crawler permite verificar |
| 01 (oct–nov) | `WM_PEDIDO_CANCELADO` 16 (1 abierta; 15 ya facturadas por la prueba anterior), `DESCARTADA` 137 |
| 03 con descuento | FI-4482 a FI-4485 (SO10404535): total = CFDI (1,359.16), IVA en 209.01.001, CxC 105.01.007, `descuento_walmart` 239.84 por pieza contra el precio de 1,599 |
| Kits | 3 de 4 por SKU exacto; SOFALUXE-BEI-OLD con el respaldo (prueba unitaria de `elegir_linea_so`, 6 de 6, incluido SO10339388 que sigue sin cruzarse) |
| SO con líneas faltantes (2026, `odoo_master_txns_c`, kits sin `#BOX`) | 148 líneas de Walmart en 142 SO ($369,487) sin el producto en la SO, 36 de oct–nov; incluye los 3 de Finanzas y productos cambiados (KHCESPIB vs KHCESPMB). 45 combos `ARCH-<sku>` eran falsos y ahora los acepta `mismo_sku` |
| 05 | Salud (35 días): 0 pedidos faltantes en `wm_order_line` y en la master (los 337 que no están en la master nacieron cancelados), 547 y 760 pedidos con rezago de más de 72 h, 218 líneas con estado distinto (128 `Cancelled` que la master no tiene), 2 líneas con filas sin UUID, crawler 28 días atrasado. Cuadre: 520 líneas cuadran (55 con descuento, $12,530.54), 0 diferencias |

## Respuesta de Finanzas (7-dic-2026), cambios y arranque

| Punto | Lo que dijeron | Cambio |
|---|---|---|
| 4 | Descuentos: importar el CFDI tal cual; en cobros, la diferencia contra 401.01.001 con su IVA en 208.01.001 | Ninguno (`WM_DESCUENTO_WALMART=replicar` ya era el defecto). El asiento de cobro queda para la fase de cobros (transitoria 102.03.008) |
| 5 | Arrancar en producción con noviembre | `WM_PUSH_DESDE=2026-12-01`: el flujo barre noviembre para **importar los CFDI de Walmart** (01-03); 04 factura a público general solo desde el 1-dic. Noviembre lo timbró el hotfix con fecha de noviembre; lo que quedó sin factura lo cierra 04 en `WM_SIN_FACTURA_ANTES_ARRANQUE` (estado cerrado, decide Finanzas) y lo ya facturado en `ALREADY_ODOO_INVOICED` (la réplica descarta primero las SO facturadas) |
| 7 | Pedido partido en órdenes de compra; CFDI por línea del pedido del cliente | 01: si el pedido tiene varias órdenes de compra, una fila `<pedido>:PO<orden>` por cada una, con la SO cuyo `channel_order_id` = orden de compra. FTM.so no sirve ahí (pone la misma SO en las dos). Noviembre: `SO_DUPLICADA` de 30 a 1 |
| 9 | Líneas faltantes: comparar contra todas las SO del pedido y solo líneas nuestras | 01: `WM_VENDEDORES` (SOMOS-REYES = nodos WFS, Bodega Tlanepantla = nodo propio); las 15 de "Mexico City DC 5976" no son nuestras. `mismo_sku` acepta paquetes (`TOLIXKIT#4-BA2BLA` contra el kit `TOLIXKIT`). Base nueva: **6 líneas reales** ($15,078, productos distintos: KHCESPIG/KHCESPIB, RUMB30/RUM30, SH4-BLM/SH4-BLA, LOUNGE-GRO/KHLOUNGERLG), 1 SO sin código en la réplica, 31 líneas sin SO; 6,067 de Odoo 15 fuera |
| 10 | 77 `WM_CFDI_REVISAR` | 01: si la petición a Walmart solo tiene `CON_ERROR`/`NUEVO` (sin CFDI vigente), espera todo el mes; con el mes cerrado pasa a WB. Si Walmart timbra después, 03 lo marca `DOBLE_CFDI` |
| 10 | 30 CFDI sin ligar | Causa: el ETL de Fénix (00b) llevaba días sin correr. Al correrlo se ligaron 85. Los que quedan son CFDI por pieza de pedidos de varias piezas del mismo producto y precio, pedidos en el mismo minuto por dos clientes: con UPC, monto y hora no hay cómo saber de quién es cada uno (falta el pedido o el RFC en la API) |
| 11 | CFDI de Walmart cancelado sin reemplazo → backlog, no público general | 04: `cfdis_cliente_cancelados()` busca facturas canceladas de la SO con UUID y cliente distinto de público general; si no hay factura viva → `WM_BACKLOG_CFDI_CANCELADO`. Fail-closed |
| 11 | Importar 2 refacturaciones (87CAD2D9, FI-3227) | XML de la carpeta de Luis al repositorio, ligados por el crawler y 01 con `WM_SOLO_PEDIDOS` (nuevo: pedidos puntuales fuera de la ventana) |
| 11 | Reconsulta periódica del SAT | 05: además de los 7 días diarios, el día `WM_SAT_DIA_REVISION_ANUAL` (3) revisa el ejercicio. Detecta y avisa; la cancelación en Odoo sigue manual (cancelar una factura importada dispara la cancelación ante el PAC: falta probarlo) |

**Prueba del 7-dic** (staging + Odoo pruebas 7-12-2026, copia de producción con las facturas del hotfix; timbrado apagado): 03 importó **523 CFDI** (incluye las 2 refacturaciones), 0 errores, 0 diferencias, 62 con descuento; **82 CFDI en `DOBLE_CFDI`** (60 SO, $147,375.66): el hotfix los timbró a público general y Walmart también; 19 esperan respuesta del SAT. 04: de 4,693 ventas anteriores al 1-dic, 4,590 ya facturadas y **103 sin factura** ($249,591.28).

## Traslado de octubre al diario WALM (8-dic-2026)

`06_traslado_walm.py --mes AAAA-MM` (uso único, solo en `test/`, mismo patrón que `16_traslado_amzb.py` de Amazon). Toma los CFDI de Walmart del mes en el repositorio del SAT y, para cada factura publicada fuera de WALM: borrador → diario WALM con nombre serie-folio (FI-4077) → cliente = receptor del CFDI (`resolver_cliente` de 03) → uso y forma de pago del CFDI → CxC 105.01.007 → publicar → volver a conciliar. Compara contra una foto previa (total, IVA, líneas de producto, conciliaciones, UUID, estado del CFDI) y deja nota en el chatter. No timbra. Simulación por defecto; `--aplicar`, `--limite N`. Revisa el SAT antes de tocar cada una (fail-closed: si no responde, la deja para la siguiente corrida).

**Octubre (candado al 30-sep):** 257 CFDI de Walmart en el repositorio (29 días; el 4 y el 18 sin CFDI).

| Qué | CFDI | Resultado |
|---|---|---|
| Facturas del proceso manual en INV/ (cliente "Walmart" sin RFC, CxC 105.01.001; ya con impuesto 14, IVA en 209, XML adjunto y 205.06.003 conciliada) | 119 | **113 trasladadas** en producción (staging: 104 + 4 sin respuesta del SAT, 0 a revisar). Verificadas con un análisis independiente |
| Total de Odoo distinto del CFDI | 5 | No se tocan: 4 parecen CFDI con descuento de Walmart ($500 a $600 menos) y 1 con el CFDI mayor que la factura (FI-4152) |
| CFDI cancelado en el SAT con factura publicada | 1 | INV/2026/171520 (FI-4187): cancelar en Odoo (Finanzas) |
| Sin ninguna factura en Odoo | 137 | 78 pedidos. Importados el mismo día con `01` (`WM_SOLO_PEDIDOS` = los 78) → `03`, en producción: **86 en WALM**; 33 `DOBLE_CFDI` (27 SO con factura viva a público general, $78,715.05); 14 CFDI de 4 pedidos de varias piezas iguales sin ligar a su línea (`PENDING_WM_UUID`, $11,826); 2 `WM_LINEA_REVISAR` (SO10209935 y SO10339388, producto cruzado: barrido); 2 sin respuesta del SAT (los retoma 03) |
| Solo factura cancelada | 1 | INV/2026/171548, el caso del correo del 29-nov |

03 también creó 6 CFDI de noviembre de esos pedidos y adoptó 29 facturas ya trasladadas. Cierre de octubre: **199 de 257 CFDI en WALM y correctos**. 28 de ellos están en SO con una factura a público general de agosto o septiembre ya revertida con NC (`payment_state = reversed`): no son dobles.

**`DOBLE_CFDI` fuera de la ventana** (resuelto el 9-dic): 03 revisa todos los `DOBLE_CFDI` con XML en cada corrida, de cualquier fecha, e importa el CFDI de Walmart en cuanto la otra factura queda cancelada. Ya no hace falta `01` con `WM_SOLO_PEDIDOS`.

Listas (carpeta `finanzas/`, ignorada por git): `WM_traslado_octubre_PROD_2026-12-08.csv` (las 113), `WM_traslado_octubre_pendientes_2026-12-08.csv` (las 6 no tocadas), `WM_dobles_cfdi_octubre_PROD_2026-12-08.csv` (33, con la factura a cancelar), `WM_octubre_sin_factura_2026-12-08.csv` (las 51 sin factura).

## Fénix en Kestra y primeras facturas de diciembre (8-dic-2026)

**Síntoma:** del 7 al 8-dic, `00b` respondía **403** en Kestra y `04` no emitía nada. Sin la marca `ETL:ULTIMA_CORRIDA` fresca (`WM_FENIX_MAX_HORAS`), 04 no sabe qué clientes pidieron factura a Walmart, así que no factura (candado contra doble CFDI). En local, la misma API respondía 200.

**Causa:** `kestra/diag_fenix_403.yml` compara el largo y una huella sha256 de 4 caracteres de los secrets, sin mostrarlos.

| | Usuario | Contraseña |
|---|---|---|
| `.env` local | largo 20 | largo 8 |
| Kestra (antes de corregir) | largo 24, huella distinta | largo 8, huella distinta |

Kestra tenía cargado otro usuario de Fénix. El usuario era válido pero no tenía el rol de API.

Cómo leer las respuestas de Fénix:

| Código | Significado |
|---|---|
| 401 | Usuario o contraseña incorrectos |
| 403 | Usuario válido sin el rol de API ("Acceso restringido… rol especial") |
| 500 | Falta la cabecera `Authorization` |

No era la IP de salida (34.230.188.172).

**Arreglo:** en el `.env` del EC2, `SECRET_FENIX_WALMART_USER` y `SECRET_FENIX_WALMART_PASSWORD` se reemplazan por el base64 de los valores del `.env` local, sin salto de línea. Después se corre `docker compose up -d`. El diagnóstico ya da HTTP 200 con 1,464 peticiones.

**Primera corrida con tope** (`max_facturas=5`, 8-dic 23:20 UTC):
- 04 timbró 5 facturas a público general: SO10460972, SO10461585, SO10461048, SO10460891 y SO10461400. Están en `WB_INVOICED` con UUID.
- 03 ligó 4 CFDI.
- 116 `DOBLE_CFDI` se reevaluaron y siguen igual.
- Quedan **282 ventas de diciembre en `PENDING_WB_INVOICE`** ($713,806.70). Salen en las corridas de las 10:30 conforme cumplen los 7 días de gracia, con fecha del día.

**Si vuelve a aparecer el 403:** correr el diagnóstico antes de culpar a la IP o a Data.

## Respuesta de Finanzas (9-dic-2026): cierre de la hoja de ruta

| # | Finanzas | Qué se hizo |
|---|---|---|
| 1 | NC MeLi sin base de efectivo a prod; mismo criterio en NC Amazon y WMNC | **MeLi:** `no_cash_basis` en `06_loader_ml_credit_notes.py` desde el 7-dic (PR #64); el flujo corre tras `ml_payments_flow`. Finanzas ya las validó en producción (114 NC, 10-dic). **Amazon:** `08_loader_amz_refund_payments.py` ya concilia con `no_cash_basis`, y `amz_credit_notes_flow` está activo desde el 14-dic (PR #86). **Walmart:** `04_conciliacion_wm_nc.py` lleva el mismo criterio; el flujo está apagado |
| 2 | Cancelar con motivo 02 los 76 dobles de noviembre ($181,050.11) y los 27 de octubre ($78,715.05) e importar el CFDI de Walmart | `07_cancelar_dobles_pg.py` (uso único, `test/`): **102 canceladas ante el SAT** ($258,166.16, cuadra al centavo con las listas). INV/2026/147410 (sept, $1,599.00) queda por el candado del 30-sep. 03 ahora revisa los `DOBLE_CFDI` de cualquier fecha: **143 CFDI importados** en la misma noche |
| 3 | Facturar a PG con fecha del día las 103 SO de noviembre sin factura ($249,591.28) | 04: una venta anterior a `WM_PUSH_DESDE` se factura con fecha del día, sin gracia y con todos los candados (antes se cerraba en `WM_SIN_FACTURA_ANTES_ARRANQUE`). Las 103 se reabrieron a `PENDING_WB_INVOICE`. Resultado: **98 facturadas y timbradas** con fecha 9-dic ($234,715.28) y **5 en `RECLASIFICAR`** ($14,876.00): Fénix ya tiene petición del cliente, 01 las reevalúa. Cuadra al centavo |
| 4 | Día 1: facturar diciembre con fecha 31-dic sin esperar los 7 días | Programado desde el arranque (`WM_DIAS_CIERRE_MES=2`). Todavía no ha corrido: la primera vez es el 1-ene |
| 5 | Traslado WALM ene–sep con reapertura | `06_traslado_walm.py --mes AAAA-MM` en cuanto se reabra. Sin desarrollo |
| 6 | Barrido 2026 | Después de la auditoría. SO10344034: el CFDI de Walmart que tenía (AA32C3CE) el SAT lo da "Cancelado (Plazo vencido)" → `WM_CFDI_NO_VIGENTE`; entra en el barrido |
| 7 | 66 SO de pedidos cancelados | Will / Demian |
| 8 | Ligar CFDI sueltos de pedidos con piezas iguales | (a) **Factura parcial** (01 clase `PARCIAL`, fila `<pedido>:RESTO`, ver "Tabla de control"). Con los 4 pedidos del caso (SO10328100, SO10328347, SO10328346, SO10437090) resultó que FTM trae más piezas que la SO: **la SO solo tiene las piezas que Walmart timbró** (5 de 9, 2 de 3). Sus CFDI quedaron importados (SO10328100 y SO10437090 completas; SO10328347 y SO10328346 cuando se cancele su factura PG de octubre) y el RESTO cerró en `ALREADY_ODOO_INVOICED` sin facturar de más. El mecanismo queda para el parcial real; **no se ha probado con un caso real en producción** (solo dry run de 01). (b) **Partición por receptor** en `_grupos_cerrados` (`_partir_por_receptor`): si un grupo de CFDI de un mismo producto tiene varios clientes, se liga solo si hay **una** combinación perfecta CFDI↔petición. 00b ligó 3 más; quedan 31 sin ligar (sin combinación única) para el barrido. El pedido de julio 600000115602688 (SO10208434) sigue en `PENDING_WM_UUID`: barrido |
| 9 | Cancelación automática o NC en el control de duplicados | Después de la auditoría. Mientras tanto la importación tras cancelar ya es automática (punto 2) |
| 9 (7-dic) | Líneas de otro vendedor: filtrar por seller_id 10001041851 | `es_linea_propia()`: seller_id en `WM_SELLER_IDS` **o** nombre en `WM_VENDEDORES`. Solo con el seller_id se perdían las líneas WFS (SOMOS-REYES trae el id del CEDIS: DC_5975, DC_8711…) |

**Corrida en producción del 9-dic (19:20–20:10, código nuevo desde local; en Kestra entra con el PR #81, fusionado el 10-dic):** 07 (3 pasadas: la 1.ª dejó 13 con error 708 del PAC y 37 en `cancel_requested`; la 2.ª y 3.ª los cerraron) → 00b → reabrir 103 → 01 → 01 (`WM_SOLO_PEDIDOS`: 3 parciales de octubre y SO10344034) → 02 → 01 → 03 (143 creadas, 0 errores, 0 `TOTAL_DIFF`, 7 sin respuesta del SAT, 2 no vigentes) → 04 (132 facturas timbradas, 0 errores: 98 de noviembre y 34 de diciembre ya fuera de gracia; 2 RESTO a `ALREADY_ODOO_INVOICED`, 2 RESTO esperan; quedan 329 ventas de diciembre en gracia).

**Dobles que quedan** (8 facturas, $23,218.65, ninguna en las listas de Finanzas): INV/2026/303342 (SO10209654), 300978 (SO10415224), 299479 (SO10432271), 298624 (SO10450985), 298702 (SO10448433), 298686 (SO10449030), y las de octubre 181103 (SO10328347) y 181104 (SO10328346), que cubren las mismas piezas que timbró Walmart. Se cancelan con `07 --aplicar` cuando Finanzas autorice (las filas RESTO de esas dos SO esperan y cerrarán en `ALREADY_ODOO_INVOICED`).

**Verificación independiente (Odoo, no la tabla de control):** las 102 están `cancel` en Odoo y en el SAT ($258,166.16). De las 103 SO, 97 ya tienen su CFDI de Walmart vivo en WALM, 1 tiene la de septiembre, 4 esperan respuesta del SAT (`PENDING_WM_LINK`, las toma 03 en la siguiente corrida) y **SO10450608** quedó sin factura viva: su CFDI de Walmart está cancelado en el SAT (`WM_CFDI_NO_VIGENTE`). Se le preguntó a Finanzas si Walmart la refactura o va a PG.

## Respuesta de Finanzas (14-dic-2026): saneamiento 2026 y periodos abiertos

Todo 2026 está abierto para Finanzas hasta el cierre fiscal (el candado de Odoo 18 sigue al 31-mar: ene–mar vive en Odoo 15). Compromiso con Finanzas: cerrar lo de periodos abiertos al 16-dic.

| # | Finanzas | Qué se hizo |
|---|---|---|
| 1 | Cancelar los 8 dobles e importar su CFDI de Walmart; mandar el UUID | Hecho el 14-dic con `07 --aplicar` (ver abajo), junto con 147410 y 5 dobles nuevos |
| 2 | Regla fija (saneamiento 2026, sin autorización caso por caso) con validaciones a)–e) y correo por corrida | `07_cancelar_dobles_pg.py` pasa a producción y al flujo (tras 03), vigente hasta `WM_DOBLES_AUTO_HASTA=2026-12-31`. Tarea `correo_dobles` del flujo: correo a Finanzas solo si 07 canceló o importó algo |
| 3 | Reintentar los 7 CFDI pendientes; lo que falte al 31-dic va a PG | Ya entraron en la corrida de Kestra del 10-dic: los 7 UUID están publicados en WALM (verificado en Odoo). No queda ninguno |
| 4 | SO10450608: PG con fecha del día o barrido, a criterio | **Barrido.** Su CFDI de Walmart está "Cancelado sin aceptación": Walmart puede volver a timbrarlo y una factura PG hoy podría volver a ser doble. Es inmaterial |
| 5 | Traslado a WALM ene–sep, con INV/2026/147410 y SO10209654 | 147410 y SO10209654 salieron por 07. Abr–sep: descarga del SAT y `06 --mes` (ver abajo). **Ene–mar no se puede:** está en Odoo 15 y no tenemos credenciales |
| 6 | NC de Walmart sin base de efectivo | Hecho en `04_conciliacion_wm_nc.py` (PR #97, 23-dic). El flujo de NC sigue apagado |
| 7 | Will / Demian | Sin cambio |
| 8, 9 | Barrido y regla 2027 | Después de la auditoría |

**Las validaciones de 07** (todas por SO; si una falla no se cancela y se reporta):
- a) todos los CFDI de Walmart de la SO están `Vigente` en el SAT en ese momento (un reintento a los 5 s; sin respuesta no se cancela);
- b) cubren todas las piezas de la factura PG, por SKU (sin contar C-ENVIO);
- c) la fecha del CFDI y la de la factura son posteriores al candado de Odoo;
- d) la factura no tiene cobro;
- e) cada CFDI pasa las validaciones de 03 (emisor, tipo I, total contra el precio de Walmart, UPC de la línea, y que la SO tenga piezas libres por facturar una vez cancelada la PG).

Solo se compara contra los CFDI de la **misma SO** (un pedido puede repartirse en varias: SO10209654 y SO10209935). Si la cancelación queda en `cancel_requested`, la siguiente corrida la confirma e importa; si el SAT no responde al importar, 03 lo retoma.

**Corrida del 14-dic (local, producción):** 2 pasadas de 07 y una de 03. **14 facturas PG canceladas** con motivo 02 ($36,230.65): las 8 de la lista del 9-dic, INV/2026/147410 (SO10278960, septiembre) y 5 nuevas (301602 SO10405712, 300815 SO10417202, 299697 SO10429214, 299500 SO10432009, 298511 SO10453910). **28 CFDI de Walmart publicados en WALM** ($36,206.59; la diferencia son descuentos de Walmart en el CFDI). Verificado en Odoo, no en la tabla de control: las 14 en `cancel/cancel` y los 28 UUID publicados en "Facturas Walmart". No queda ninguna fila `DOBLE_CFDI`. Lista con UUID: `finanzas/dobles_14dic_verificacion_odoo.csv`.

**Traslado a WALM de abril a septiembre (14/15-dic, producción).** 02 descargó del SAT los 183 días (el SAT corta la conexión cada ~35 solicitudes; ver cambios de código). Después `06 --mes` y `06b` por mes, más un reintento de los que el SAT no respondió:

| Mes | CFDI de Walmart | Trasladadas | No trasladadas | Sin factura en Odoo 18 (barrido) |
|---|---|---|---|---|
| Abril | 198 | 42 ($115,633.00) | 10 total distinto | 146 (incluye 1–16 abr, Odoo 15) |
| Mayo | 153 | 89 ($272,573.96) | 8 total distinto | 55 |
| Junio | 181 | 0 | nada fuera de WALM | 180 |
| Julio | 178 | 96 ($249,568.01) | — | 82 |
| Agosto | 162 | 77 ($211,303.02) | 38 otra factura en la SO, 6 total distinto, 1 nombre ocupado | 39 |
| Septiembre | 265 | 113 ($288,634.02) | 3 total distinto, 1 otra factura en la SO | 147 |

**Efecto en el costo (lo que aprendimos):** 06 regresa la factura a borrador y la vuelve a publicar, y Odoo **regenera las líneas de costo** con la configuración de hoy. Abril y mayo tenían el costo en 107.05.001 conciliado con la salida; Odoo lo puso en 205.06.003. `06b_corregir_cogs_traslado.py` lo regresa con un asiento por mes en MISC (cargo 205.06.003 / abono 107.05.001, conciliado de los dos lados): MISC/2026/04/0055-OD77 y OD78, MISC/2026/05/0129 y 0130, MISC/2026/07/0357, MISC/2026/09/0495. 4 reclasificaciones de julio/septiembre no procedían (costo ya en 205.06.003, sin salida en 107.05.001) y se revirtieron (MISC/2026/07/0360, MISC/2026/09/0496); 06b ya no lo hace. Además 23 facturas **no tenían costo** y Odoo se lo reconoció al publicar ($40,877.33); en algunas Odoo **recalculó el importe**. Desde el 14-dic 06 guarda la foto del costo (`costo_antes`/`costo_despues` en su CSV) y 06b regresa el importe original cuando la tiene (FI-2974, FI-3009). Lo demás se reportó a Finanzas (correo del 14-dic) para que decida. **Antes de volver a usar 06 en otro mes: simular, revisar el CSV y correr 06b.**

**Cambios de código del 14-dic:**
- `07_cancelar_dobles_pg.py` reescrito como proceso diario (antes uso único con lista).
- `_sat_descarga._post`: una caída de conexión con el SAT (`WinError 10060`) ahora es `ErrorSAT`, y 02 deja de pedir solicitudes en esa corrida sin gastar intentos (el SAT acepta 2 con los mismos parámetros). Antes abortaba todo 02 y no llegaba a ligar ni a cargar.

## Cobros (construidos y apagados, 24-dic-2026)

08 → 09 en `wm_payments_flow`, con el trigger desactivado, `dry_run` en `true` y sin primer corte. Mientras tanto Finanzas los registra como hoy. Perfil de los datos, pruebas y preguntas: `test/.../walmart/DISENO_COBROS_WALMART.md`.

**Asiento:** Dr 102.03.008 / Cr 105.01.007, diario **WMT**, fecha del corte de Walmart, factura por factura.
- **Descuento de Walmart (F-91):** la diferencia, en el mismo asiento, a 401.01.001 y su IVA a 208.01.001.
- **Centavos:** hasta $0.15 por factura, a 704.23.001.
- **Otra diferencia:** no se aplica nada (`NO_CUADRA`). Un pago parcial solo vale si faltan piezas u otras líneas por liberar.
- **IVA:** Odoo lo pasa de la 209 a la 208. Las 5,456 facturas de noviembre a público general no llevan ese traslado (F-119). 09 comprueba los dos casos.

**A qué factura:** a los CFDI de Walmart de la línea y, si no cubren todas las piezas, a la factura a público general de la SO.

**Contra el doble cobro:** memo `WMT <corte> / <línea> / <factura>`, que 09 busca en Odoo antes de cada escritura. Los pagos de una línea, en todos los cortes, no pueden sumar más que su precio. Un cobro sin respuesta, o que falla con un pago ya escrito, queda en `COBRO_INCIERTO` y se retoma a las 2 h. **No cambiar el memo de un pago WMT a mano.**

**Si Data recarga el reporte:** 08 compara cada corrida contra lo guardado. Lo no aplicado que desaparece se retira. Si desaparece o cambia de importe algo ya aplicado, avisa por Slack y detiene lo nuevo de esa línea.

**Corte sospechoso:** 08 no toca ninguna de sus filas y avisa si pasa algo de esto:
- cambió hace menos de 2 h;
- faltan más de 5 renglones seguidos;
- las ventas y las comisiones difieren en más de 5;
- trae piezas repetidas.

**Si el corte apartado es legítimo** (Walmart pagó ventas de otro corte, como el 23 y el 30-sep), correr una vez con `solo_corte` y `deposito`. Si el neto cuadra con el banco, 08 lo acepta y aparta solo las líneas con piezas repetidas. Queda aceptado mientras Data no agregue ni quite líneas. La espera de 2 h se respeta siempre.

Los renglones sueltos que faltan (de 4 a 20 por corte) son normales. Una carga cortada al final no se nota con esto: solo la detecta el neto contra el depósito (input `deposito`).

**Avisos:** cada corrida que escribe manda a Slack lo aplicado y lo que falta, por estado, con importe y antigüedad. El detalle queda en Outputs (`cobros_walmart_pendientes_*.csv`).

| Estado (`mkp_payments_*`, `marketplace='WALMART'`) | Qué hacer |
|---|---|
| `PENDING`, `PROCESSING`, `COBRO_INCIERTO`, `ERROR`, `ESPERA_FACTURA` | Nada: 09 los retoma |
| `ODOO_PAID` | Aplicado y comprobado |
| `ALREADY_PAID` | La factura ya no tenía saldo. Revisar quién la cobró |
| `CON_REVERSO` | Walmart pagó y reversó. Retenido hasta que exista el reverso en el flujo de NC |
| `EXCEDE_ORDEN` | Walmart liberó más de lo que vale la línea, o repitió una pieza. Si en ese corte también hay piezas nuevas de la línea, la nota dice cuánto dinero legítimo quedó retenido |
| `CORTE_CAMBIO` | Un cobro ya aplicado de la línea desapareció del reporte. Detiene todo lo nuevo de esa línea. Ver "Resolver un `CORTE_CAMBIO`" |
| `RETIRADO` | El renglón salió del reporte antes de aplicarse. Si vuelve, se reabre |
| `SIN_ORDEN` | Falta en `wm_order_line` (Data) |
| `CXC_INCORRECTA` | La factura no está en 105.01.007: Contabilidad la corrige |
| `PERIODO_CERRADO` | El corte cae en un periodo bloqueado. Odoo no lo rechazaría: lo pondría con fecha de hoy |
| `NO_CUADRA`, `FACTURA_REVISAR` | Leer la causa en `error_log` |
| `COBRO_REVISAR` | Se escribió y no quedó como se esperaba, o el importe del corte subió después de cobrarlo. Revisar en Odoo; no se reintenta |

**Resolver un `CORTE_CAMBIO`.** El pago en Odoo tiene la fecha vieja y el reporte trae la venta con otra. Primero confirmar en el reporte que es la misma venta. Después:
- **El pago de Odoo se queda como está:** cambiar **las dos filas juntas**, la vieja a `RETIRADO` y la nueva a `ODOO_PAID`. Las piezas que Walmart pague después se liberan solas en la siguiente corrida.
- **El pago debe llevar la fecha nueva:** Finanzas cancela el pago WMT y la fila vieja se pasa a `RETIRADO`. La nueva se cobra sola.

```sql
UPDATE finance.mkp_payments_prod
SET error_log = 'CORTE_CAMBIO resuelto a mano: misma venta con otra fecha',
    status = IF(payment_id = '<corte viejo>:<línea>', 'RETIRADO', 'ODOO_PAID')
WHERE marketplace = 'WALMART'
  AND payment_id IN ('<corte viejo>:<línea>', '<corte nuevo>:<línea>');
```

Si alguien marca solo la fila vieja, 09 no cobra la nueva: la deja en `NO_CUADRA`, porque Odoo tiene un pago de la línea que la tabla no reconoce.

**Si sube el importe de un cobro ya aplicado,** 08 avisa por Slack y no lo toca. Al regresar la fila a `PENDING`, 09 aplica solo lo que falta si va a otra factura de la línea. Si va a la misma factura queda en `COBRO_REVISAR` y el resto se registra a mano.

Si Finanzas cancela un pago WMT, regresar la fila a `PENDING` para que se vuelva a aplicar.

**Para encenderlo:**
1. Finanzas confirma el **primer corte** y que su depósito no esté registrado contra 105.01.007. Desde ese corte, el depósito **y las comisiones y retenciones** van contra 102.03.008.
2. Corrida en seco en Kestra con `primer_corte` y `solo_corte` en esa fecha, `deposito` con el importe del banco y **`max_cobros=600`** (el corte del 16-dic trae 481; con 200 quedaría a medias). Si el neto y el depósito difieren más de $1, se detiene.
3. Piloto: los mismos inputs, `dry_run=false` y `max_cobros=20`. Finanzas revisa los asientos.
4. El resto del corte, con `max_cobros=600`. **Tarda entre 30 minutos y 4.2 horas** (de 3 a 25 s por cobro, medido en la copia de Odoo; en producción no se ha medido). El límite del flujo es de 6 h. Conviene lanzarlo cuando no se encime con Amazon (02:30 y 15:00).
5. Por PR: `disabled: false`, `primer_corte` con la fecha y `dry_run: false` en el trigger. Los cortes de fin de año traen hasta 2,000 cobros. Mantener `max_cobros` en 600 como máximo y dejar que se apliquen en varias corridas.

El código no acepta un primer corte anterior al 16-dic-2026 en producción (`CORTE_MINIMO`).

**Orden con las NC:** `wm_credit_notes_flow` arranca al terminar `wm_payments_flow`, salvo que los cobros hayan corrido en seco (salida `en_seco`). Necesita saber qué facturas ya se cobraron y los dos escriben en WMT. Con las NC encendidas, una corrida manual de cobros con `dry_run = false` también las lanza.

## Respuesta de Finanzas (24-dic-2026): publicar antes de cancelar

**Regla nueva de 07:** primero se publica el CFDI de Walmart y después se cancela la factura a público general. 07 llama a 03 con `cancelar_despues` (esa factura no cuenta como doble y sus piezas se toman como libres). Solo si todos los CFDI de la SO quedan publicados pide la cancelación. Si alguno no se publica, no cancela nada. La corrida del 23-dic hizo lo contrario.

**Cancelación pendiente:** se registra en `CANCELACION:<factura>` (`WALMART_DOBLES`) con estado `POR_CANCELAR`, `EN_CANCELACION`, `RECHAZADA` o `CANCELADA`. Las siguientes corridas la retoman aunque sus CFDI ya estén en `WM_LINKED`. Si Finanzas la cancela a mano, pasa a `CERRADA`. Al cancelarse, se vuelve a conciliar la 205.06.003 de las facturas de WALM de la SO.

**Rechazada 3 veces** (las 10 de julio y agosto, error 798 del PAC): 07 publica sus CFDI, no pide otra cancelación y la reporta como `CANCELAR_A_MANO`.

**Ajustes de datos del 28-dic** (tabla de control, producción):
- `CFDI:0BF69361` sustituye a `52739764` (FI-5062, SO10450608): el XML trae `TipoRelacion 04`. Quedó `LIGADO` a `600000146284421-2` (método `sustitucion_04`) y el anterior quedó `SUSTITUIDO`. Con eso, 01 y 03 importan el CFDI vigente de SO10450608, y SO10460157 deja de esperar ese CFDI y sale a público general.
- `600000105958903:8F11220A` (SO10209935) pasa de `WM_LINEA_REVISAR` a `PENDING_WM_LINK`. 03 lo importa cuando Finanzas cancele INV/2026/123079 en Odoo.

**`WM_PEDIDOS_PUNTUALES`** (flujo): pedidos fuera de la ventana que 01 revisa en una pasada aparte, con `WM_SOLO_PEDIDOS`. 04 los factura a público general con fecha del día si nadie los facturó. Está vacío: SO10177379 la facturó Finanzas (INV/2026/321453). `WM_SO_PRIMERO` también quedó vacío.

## Respuesta de Finanzas (30-dic-2026): 42 CFDI por importar

Finanzas mandó 42 CFDI de Walmart de 23 ventas ($59,161.01) para publicar en WALM sin cancelar nada. El 31-dic los 42 seguían vigentes en el SAT y su XML coincide con la lista.

- **11 ventas (23 CFDI, $25,210.00):** Finanzas canceló nuestra factura. No tenían fila de control por ser de antes de la ventana; se crearon el 31-dic con 01 y 03 las importa como cualquier otra. 04 no las toca: no tienen fila a público general. En SO10253526 se descartó a mano BE6F2668, que el crawler da por vigente y está cancelado en el SAT (lo sustituye E9FC5FBA, relación 04).
- **12 ventas (19 CFDI, $33,951.01):** nuestra factura sigue viva porque ya tiene una NC (las 10 de julio y agosto, por el total; SO10102599 y SO10145551, en la NC agrupada RDEV/2026/03534). Van en `WM_SO_CON_NC`: 03 comprueba en Odoo que haya una NC publicada y timbrada, no cuenta esa factura como doble y toma sus piezas como libres. No cancela nada. Sin NC, la fila sigue en `DOBLE_CFDI`.
- **07 ya reconoce las NC agrupadas** (varias SO en `invoice_origin`): antes podía pedir la cancelación de una factura compensada así.
- **FI-5361 (SO10490087):** el nombre lo tenía una factura nuestra a Nueva Wal Mart. Finanzas publicó el CFDI como `FI-5361-W`; se bajó `retry_count_loader` de la fila para que 03 la adopte.
- **Regla de 2027:** en la corrida del 30-dic, SO10485056 se canceló segundos antes de publicar sus CFDI (código anterior al PR #121). Publicar siempre primero.

## Pendientes vigentes (24-dic-2026)

Respuestas a Finanzas en `test/.../walmart/finanzas/` (carpeta ignorada por git): `correo_finanzas_2026-12-09.html` y `correo_finanzas_2026-12-14.html`.

**Nosotros:**
- **25-dic, 10:30:** revisar que entren los 120 CFDI en `WM_NOMINATIVA_UNICA` y el borrador de SO10490087.
- **1-ene:** vence la regla de dobles (`WM_DOBLES_AUTO_HASTA`). 07 termina las cancelaciones ya pedidas, no pide nuevas, y avisa por Slack que solo reporta. También corre por primera vez el cierre de mes de 04. Revisar esa corrida y desarrollar la regla de 2027 tras la auditoría.

**Finanzas:**
- **Dobles que 07 solo reporta** (`DOBLE_SIN_FILA`): SO con factura en WALM y otra viva a público general que juntas suman más que la SO. Decidir si se cancelan.
- **Barrido 2026:** después de su auditoría. Entran: SO10450608 (CFDI de Walmart "Cancelado sin aceptación", sin factura viva), el Excel del 29-nov (INV/2026/123079, producto cruzado de SO10209935, SO10339388 e INV/2026/171511), las 6 líneas de producto distinto, SO10344034 (`WM_CFDI_NO_VIGENTE`), los `PENDING_WM_UUID` de varias piezas iguales (incluye el pedido de julio de SO10208434), los 31 CFDI sin ligar de noviembre y las facturas de pedidos cancelados.

**Will / Demian:** cancelar las 66 SO de pedidos cancelados.

**Desarrollo:** encender los cobros (ver "Cobros > Para encenderlo") y, en el flujo de NC, el reverso del cobro. Las NC ya están construidas; para encenderlas, ver `README_NC_WALMART.md`.

**Data:**
- Cargar FTM y `wm_order_line` todos los días antes de las 10:30, con aviso si una carga falla.

## Pendiente antes de producción (24-nov-2026, histórico)

Lista que se usó para la salida del 7-dic. Los puntos 10 a 13 ya se cumplieron: tablas `_prod`, secrets (los de Fénix corregidos el 8-dic), orden de salida y corte con `WM_PUSH_DESDE`. El punto 8 (descuento) se resolvió el 7-dic: se replica el CFDI.

**Desarrollo (nuestro):**
1. ~~Segunda descarga de cada día~~ **hecha el 24-nov** (`WM_SAT_DIAS_DEFINITIVA`, ver "Descarga masiva del SAT").
2. ~~Ciclo de 02 con el SAT real~~ **probado** (23 y 24-nov, ver arriba).
3. **Ligado manual.** Hoy Finanzas ve los `SIN_LIGAR` en el CSV de 05, pero no puede cargar la liga. Falta una entrada `uuid,orden` (CSV) que lea 02. Con el crawler apagado es el 0.7 % de las órdenes en un mes normal, y más en Buen Fin.
4. ~~Regla de grupo cerrado~~ **hecha el 25-nov** (modo `orden`, 0 errores).
5. **Validar las ligas de noviembre** cuando Data corra el crawler una vez (373 ligas sin verificar).
6. **Corrida de noviembre completo** (ventas del 13 al 30) en una copia nueva de Odoo pruebas. La actual llega al 13-nov. **No frena la salida.**
6b. **Traslado de 2026 al diario WALM** (C3): mover las facturas importadas del proceso manual y corregir cliente (receptor del CFDI) y CxC (105.01.007) desde el 31-jul. Base: `credit_note_refund_processes/traslado_diarios_terceros.py` (el de MeLi). La lista son las filas `WM_ADOPTADA_REVISAR`. **No frena la salida:** el flujo nuevo no las toca, solo las reporta.
6c. **Revisión periódica de dobles CFDI** (D1): cancelar en el mismo mes o hacer NC en un mes posterior. Va después de la auditoría contra el SAT de Luis (D2). Hoy el flujo los detecta (`DOBLE_CFDI`), pero no los cancela.
6d. **IVA 209 en ML y Amazon** (A1): rama propia (`fix/iva-209-ml-amazon`), porque son flujos en producción.

**Finanzas (25 y 29-nov):** ver "Respuesta de Finanzas". Para salir falta:

7. ~~Visto bueno a la prueba del 25-nov~~ y ~~diario `WALM` en producción~~: confirmados el 29-nov.
8. **Descuento de Walmart:** confirmar que se replica el CFDI tal cual (`WM_DESCUENTO_WALMART=replicar`) o retenerlos hasta definir el tratamiento.
9. ~~Gracia, cliente = receptor, bicis eléctricas~~: resuelto (7 días, sí y sin trato especial).
9b. **Fecha de arranque** (hoja de ruta 4).

**Finanzas y Operaciones (no frenan la salida):**
- Cancelar las 15 facturas con doble CFDI de octubre y los borradores ajenos, **en Odoo producción y ante el SAT**. Son facturas reales del proceso manual; la copia de pruebas se desecha. El flujo ya los deja en `DOBLE_CFDI` y `BORRADOR_AJENO`.
- Revisar con Operaciones la salida de WFS.

**Infraestructura y salida:**

10. **Tablas `_staging` y `_prod`.** Todas las pruebas usan `finance.mkp_billing_staging` y Odoo pruebas. `_prod` está vacía para Walmart. El cambio lo hace una sola variable, `WM_ENTORNO=prod`, que ya trae el YAML de Kestra: entra en vigor cuando el flujo llega a `flows/` en `main`.

   El repositorio de CFDI y las solicitudes al SAT no dependen del entorno: el mismo día vale igual en staging y en prod. Antes de la primera corrida de prod se copian de staging, para no volver a pedir días que ya gastaron solicitudes:

   ```sql
   INSERT IGNORE INTO finance.mkp_billing_prod
     (marketplace, mkp_order_id, cfdi_uuid, total_amount, xml_data, raw_json, status,
      error_log, retry_count, retry_count_loader, processed_at)
   SELECT marketplace, mkp_order_id, cfdi_uuid, total_amount, xml_data, raw_json, status,
          error_log, retry_count, retry_count_loader, processed_at
   FROM finance.mkp_billing_staging
   WHERE marketplace = 'SAT_DESCARGA'
      OR (marketplace = 'WALMART_FENIX' AND mkp_order_id LIKE 'CFDI:%');
   ```

   No se copian las filas `WALMART`, porque apuntan a facturas de Odoo pruebas, ni las `PRECFDI`, que 00b reescribe en cada corrida.
11. **Secrets en Kestra:** `SAT_FIEL_*` y `FENIX_WALMART_*`, en el `.env` del EC2.
12. **Orden de salida:**
   1. PR con `requirements.txt` y el Dockerfile.
   2. Reconstruir `wonderbrands-python:v2.0`.
   3. Dar de alta los secrets.
   4. PR con `processes/` y `flows/`.

   Si el YAML llega a `main` antes que la imagen o los secrets, la corrida de las 10:30 falla.
13. **Corte:**
    - Fijar una fecha de arranque (`start_date`). Ese día se dejan de correr los dos scripts manuales. `Team_Walmart` ya está fuera del 1a1, y la revalidación ve las facturas del proceso manual.
    - Los primeros días, con `max_facturas` bajo.
14. **Fuentes diarias:** FTM y `wm_order_line` tienen que cargarse a diario. El crawler es opcional: sin él se liga del 66 % (Buen Fin) al 87 % (octubre); con él, el resto. Automatizarlo (hoy es Selenium a mano) quitaría casi toda la liga manual.
