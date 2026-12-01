# IVA no cobrado (209.01.001) en ML y Amazon: resumen para Finanzas

**Petición:** correo de Jero del 25-nov-2026, punto A1. El IVA de las facturas de marketplace queda como **no cobrado** (209.01.001) hasta que se cobra, en vez de **cobrado** (208.01.001) desde que se factura. Se corrigen primero Mercado Libre y Amazon, solo para las facturas nuevas. No hay barrido histórico.

**Rama:** `fix/iva-209-ml-amazon`. Todavía no está en producción.

## Qué cambia

| | Antes | Ahora |
|---|---|---|
| Impuesto en la factura | 38 "IVA(16%) Marketplaces", exigible al facturar | 14 "16%", exigible al cobro |
| Asiento de la factura | Cr 208.01.001 | Cr **209.01.001** |
| Al conciliar el cobro | nada más | Odoo crea un asiento de **base de flujo** en el diario CBMX "Effectively Paid": Dr 209.01.001 / Cr 208.01.001 |

- Aplica a **ML (las dos tiendas)** y a **Amazon (B2C y Business)**. Walmart ya nace así.
- **Notas de crédito de ML (06):** también pasan al impuesto 14 (correo de Jero del 29-nov). Ver la sección de notas de crédito más abajo.
- Los cobros se registran igual que hoy (ML 04, Amazon 03). El traspaso de 209 a 208 lo hace Odoo solo, con la fecha del cobro.
- **Candado:** si alguien cambia el impuesto 14 en Odoo (deja de ser al cobro o de usar la 209.01.001), la facturación de ML y de Amazon se detiene antes de crear facturas y avisa. El precheck de Amazon también lo revisa.

## Prueba en Odoo pruebas (copia de producción al 13-nov), 26-nov-2026

Facturas de prueba con `ref` `PRUEBA-IVA209:<caso>`. Script: `test/financial/billing_processes/amazon/20_prueba_iva_al_cobro.py`.

**ML.** Factura como la registra 02 (sin timbrar) y un cobro con 1 centavo de más, como 04.

| Asiento | Cuenta | Debe | Haber |
|---|---|---:|---:|
| Factura INV/2026/255823 | 105.01.004 CxC ML | 1,000.00 | |
| | 401.01.001 Ventas | | 862.07 |
| | **209.01.001 IVA no cobrado** | | **137.93** |
| | 501.01.001 / 205.06.003 (costo) | 1,136.66 | 1,136.66 |
| Base de flujo CBMX/…/OD5399 | 209.01.001 | 137.93 | |
| | **208.01.001 IVA cobrado** | | **137.93** |
| | 899.01.001 Base imponible (se netea) | 862.07 | 862.07 |

**Amazon B2C.** Primero un cobro parcial y luego el resto con −0.01 de redondeo a 704.23.001, como 03.
- Factura INV/2026/255824: Cr 209.01.001 137.93.
- Cobro parcial (499.99 de 999.99): la base de flujo pasa **68.97** a la 208 y en la 209 quedan 68.96.
- Cobro del resto: la base de flujo pasa **68.96**. En la 209 queda **0.00**.
- El IVA pasa a la 208 en proporción a lo cobrado. Una factura parcialmente pagada entre depósitos deja en la 209 el IVA de lo que falta cobrar.

**Amazon Business con centavo de IVA.** 01 ajusta la línea de IVA para igualarla al CFDI de Amazon.
- Factura INV/2026/255825: total 1,399.31, Cr 209.01.001 **193.02** (ya con el ajuste de +0.01).
- Cobro completo: la base de flujo pasa **193.02**. En la 209 queda 0.00. El ajuste de centavos sigue funcionando con la línea de IVA en la 209.

**Validación.** Amazon y ML aceptan el impuesto 14 y rechazan el 38.

**Timbrado.** En pruebas el timbrado está apagado, así que esta prueba no timbra. El impuesto 14 tiene la misma configuración SAT que el 38 (IVA, Tasa, 16 %). En la copia de producción hay **5,011 facturas ya timbradas con el impuesto 14** (Piso, Walmart, Mayoreo, Salderos), así que el PAC lo acepta.

## Notas de crédito de ML con el impuesto 14 (pedido de Jero, 29-nov)

**Cambio en el 06.** La NC usa el mismo impuesto que la factura: 14 "16%", al cobro. Su IVA se carga a la **209.01.001**, ya no a la 208.01.001. El 06 tiene el mismo candado que 02 y 01: si el impuesto 14 deja de ser al cobro con la 209.01.001, la corrida se detiene antes de tomar NC. Ningún flujo de Kestra fija `TAX_ID_MARKETPLACES`.

**Prueba en Odoo pruebas, 30-nov-2026.**
- Script: `test/financial/credit_note_refund_processes/mercadolibre/21_prueba_nc_iva_al_cobro.py`.
- La factura la crea el código real del 02 y la NC el código real del 06. Los cobros se hacen como en el 04 (Amazon como en el 03). No se toca MySQL.
- Los diarios son los reales: MELI y MLNC (Amazon: AMZB). Los documentos de prueba se llaman `MELI-PRUEBANC<n>`, `MELINC-PRUEBANC<n>` y `AB-PRUEBANC5`, con `ref` `PRUEBA-IVA-NC:<caso>:…`.
- Las líneas de cada asiento están en el CSV de la corrida.
- **Repetida el 1-dic-2026** con el 06 de `main` actual (rama `fix/ml-nc-iva-209`) y documentos nuevos (`MELI-PRUEBANCR2<n>`, ref `PRUEBA-IVA-NC-R2:`): mismos saldos en todos los casos (en el 3 la 208 queda con el IVA de lo cobrado, 45.95 con otro importe).
- **NC de producción con IVA en la 208 (26-nov → despliegue de este cambio):** `test/financial/credit_note_refund_processes/mercadolibre/22_auditar_nc_iva_208.py` (solo lectura) lista las NC del 06 (MLNC / MLONC) cuya factura lleva el impuesto 14, con el IVA y la cuenta que tocaron.

| Caso | Asientos | 105 | 208.01.001 | 209.01.001 |
|---|---|---:|---:|---:|
| 1. Factura sin cobrar + NC total (tipo A) | MELI-PRUEBANC1 (99.79; IVA 13.76) y MELINC-PRUEBANC1. Odoo concilia la NC con la factura **al publicarla**. Crea 2 asientos CBMX: factura Dr 209 / Cr 208 por 13.76 y NC Dr 208 / Cr 209 por 13.76 | 0.00 | 0.00 | 0.00 |
| 2. Factura cobrada + NC total (tipo B) + reembolso | MELI-PRUEBANC2 (1,727.36; IVA 238.26). Cobro PMP/2026/161974. MELINC-PRUEBANC2: costo Dr 107.06.001 / Cr 501.01.001 por 1,060.73. Reverso del cobro MP/2026/00014: Dr 105.01.004 / Cr 102.03.001. CBMX del cobro: 209→208 por 238.26. **CBMX inverso al conciliar la NC con el reverso: Dr 208 / Cr 209 por 238.26** | 0.00 | 0.00 | 0.00 |
| 3. Factura cobrada + NC parcial (tipo C, 30 %) + reembolso | MELI-PRUEBANC3 (1,468.26; IVA 202.52). Cobro PMP/2026/161975. MELINC-PRUEBANC3 por 440.48 (IVA 60.76), sin costo. Reverso MP/2026/00015. CBMX: 202.52 al cobrar e inverso de 60.76 | 0.00 | **141.76 acreedor** | 0.00 |
| 4. Cobro parcial (50 %) + NC total (tipo A) | MELI-PRUEBANC4 (999.00; IVA 137.79). Cobro PMP/2026/161976 por 499.50. MELINC-PRUEBANC4: Odoo concilia los 499.50 pendientes al publicarla. Reverso de los 499.50 cobrados: MP/2026/00016. 4 CBMX de 68.90 c/u: 2 de la factura (cobro y NC) y 2 inversos de la NC (factura y reverso) | 0.00 | 0.00 | 0.00 |
| 5. Amazon Business con centavo de IVA | AB-PRUEBANC5 (AMZB) por 1,399.31; IVA 193.02 con el +0.01 de `cuadrar_con_cfdi`. CxC 105.01.006. Cobro PAMZ/2026/08053 (102.02.008). CBMX 209→208 por 193.02 | 0.00 | **193.02 acreedor** | 0.00 |

- En 1, 2 y 4 la 208 y la 209 quedan en cero.
- En 3, la 208 queda con el IVA de lo que sí se cobró: 1,027.78 cobrados menos la NC, IVA 141.76.
- En 5 no hay NC: la 208 queda con el IVA cobrado de la factura.
- En el caso 4, cada documento traspasa 137.80 (2 × 68.90) contra un IVA de 137.79. Odoo redondea cada traspaso por separado. El centavo de la factura y el de la NC se cancelan y el caso queda en cero.

**Lo que no se movió:**
- La CxC es la del canal en factura y NC: 105.01.004 en ML y 105.01.006 en Amazon.
- Las facturas entran a MELI y las NC a MLNC (en Amazon, AMZB), con nombre serie-folio.
- El costo funciona igual:
  - la factura lleva Cr 205.06.003 / Dr 501.01.001;
  - la NC A lo revierte al mismo importe;
  - la NC B lo manda a 107.06.001;
  - la NC C no tiene costo.
- Los cobros se concilian igual y todas las NC terminan en `ODOO_CREDITED`.

**Facturas anteriores al cambio (impuesto 38, IVA ya en la 208).** Probado: T1 sin cobrar y T2 cobrada, ambas con NC nueva del 06 (impuesto 14).
- La NC carga la 209.
- Al conciliarse (con la factura o con el reverso del cobro), Odoo crea un solo CBMX: Dr 208 / Cr 209.
- Con eso regresa el IVA que la factura había mandado a la 208, y el caso queda en 0.00 en las dos cuentas.
- No hace falta tratarlas aparte.

### Lo que hace Odoo y lo que pidió Finanzas

- **Factura cobrada:** Odoo crea solo el CBMX inverso (Dr 208 / Cr 209) cuando el 06 concilia la NC con el reverso del cobro. Es justo lo pedido y no se escribe ningún asiento de IVA a mano.
- **Factura sin cobrar:** el total queda en cero, pero **sí toca la 208**. Odoo concilia la NC con su factura al publicarla y genera dos CBMX que se cancelan entre sí (caso 1; en el 4, por la parte no cobrada).

**Propuesta (no aplicada en el 06; lista para aprobar).**
- **Qué cambia:** publicar la NC y conciliarla con su factura con el contexto de Odoo `no_cash_basis`.
- **Cuándo aplica:** solo si la factura es de IVA al cobro. Una factura con el 38 necesita el CBMX de la NC para regresar su IVA de la 208.
- **Probado en pruebas con el código del 06 modificado** (casos R1, R2, R4 y RT1):

| | Sin cobrar | Cobrada | Cobro parcial | Factura con 38 |
|---|---|---|---|---|
| CBMX | **0** | 2 (cobro e inverso) | **2** (antes 4) | 1 (inverso) |

- En todos los casos la 105, la 208 y la 209 quedan en 0.00.
- La factura y la NC sin cobrar dejan su IVA en la 209 (Cr y Dr), que se netea en cero. La 209 no es conciliable en Odoo, así que esas dos partidas no se marcan entre sí.

**Lo que no se probó:**
- El timbrado: en pruebas está apagado, y las NC de ML son CFDI de MeLi que no se timbran.
- Una NC tipo B con retorno WH/DEV real.
- La actualización de las tablas de MySQL.

## Lo que Finanzas va a ver distinto

1. **Saldo de la 209.01.001:** es el IVA de las facturas de ML y Amazon que aún no se cobran. Se vacía conforme entran los cobros.
2. **Muchos asientos nuevos en CBMX:** uno por cada cobro aplicado a cada factura. En ML son miles al mes y en Amazon puede haber más de uno por factura cuando hay cobros parciales.
3. **Mes de transición:** las facturas emitidas antes del cambio siguen con el IVA en la 208 y sus cobros no generan base de flujo. No hay barrido histórico, como se pidió.
4. **Redondeo (704.23.001):** no afecta al IVA. Al saldarse la factura, pasa a la 208 todo su IVA.
5. **Promociones pagadas por Amazon (asiento `AUTOPROMO`):** el excedente sigue yendo a 403.01.002 + **208.01.001**. Es dinero ya cobrado, así que el IVA va directo a cobrado.

## Preguntas para Finanzas

1. **Facturas del 1a1 (TikTok, Coppel, Piso, Mayoreo, Sitioweb…):** siguen con el impuesto 38 (IVA cobrado al facturar). ¿También pasan a la 209?
2. **NC de factura sin cobrar:** ¿aprueban la propuesta `no_cash_basis`? Sin ella, la 208 recibe dos asientos CBMX que se cancelan. Con ella, la 208 no se toca. Lo mismo aplicará a las NC de Amazon cuando se construyan.
