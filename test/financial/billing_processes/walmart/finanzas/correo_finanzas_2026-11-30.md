Asunto: RE: Walmart e IVA, respuesta al correo del 29-nov

Jero, gracias por la revisión y por el Excel. Respondo en tu orden. Todo lo que menciono se probó en la base de pruebas (timbrado apagado) y en nuestras tablas de staging; nada toca producción todavía.

1. Filas sin UUID de la master
Entendido. El flujo nuevo no usa wm_invoice_count ni wm_invoiced_amounts: los CFDI los toma del SAT. De todos modos lo agregué como control diario (punto 5).

2. IVA en MeLi y Amazon (A1)
- Las NC de MeLi ya usan el impuesto "IVA(16%) VENTAS", con el mismo candado que las facturas: si el impuesto no es al cobro con la 209.01.001, el proceso no corre.
- Corrí los 5 casos con los diarios reales MELI y MLNC. La factura se crea con el código real del loader de facturas y la NC con el del loader de NC. En todos, la factura y la NC quedaron en la cuenta por cobrar del canal (105.01.004 MeLi, 105.01.006 Amazon). El costo, los diarios, los nombres (MELI-…, MELINC-…, AB-…) y la conciliación de cobros quedaron como hoy.

| Caso | 105 | 208.01.001 | 209.01.001 |
|---|---|---|---|
| 1. Factura no cobrada + NC total | 0 | 0 | 0 |
| 2. Factura cobrada + NC + reembolso | 0 | 0 | 0 |
| 3. Factura cobrada + NC parcial (30 %) | 0 | 141.76 acreedor: IVA de la parte que sí se cobró | 0 |
| 4. Cobro parcial (50 %) + NC total | 0 | 0 | 0 |
| 5. Amazon Business con ajuste de centavo | 0 | 193.02 acreedor: IVA cobrado, sin NC | 0 |

- Factura cobrada: el CBMX inverso (Dr 208.01.001 / Cr 209.01.001) lo hace Odoo solo cuando la NC se concilia con el reembolso. No escribimos ningún asiento de IVA a mano.
- Factura no cobrada: queda en cero, pero Odoo sí pasa por la 208. Al conciliar la NC con su factura crea dos CBMX que se cancelan entre sí (209→208 y 208→209). Si prefieren que no toque la 208, tengo un ajuste ya probado: la NC se concilia sin base de efectivo cuando la factura es al cobro. Con el ajuste, la factura no cobrada no genera ningún CBMX, la cobrada parcial genera 2 en lugar de 4, y la cobrada queda igual. ¿Lo aplicamos?
- Facturas anteriores con el impuesto viejo: si reciben una NC con el nuevo, Odoo hace un solo CBMX y todo queda en cero. No necesitan trato aparte.
- Por qué MELI-189071 quedó en la 105.01.001: no la creó ningún proceso de producción. Fue un script de prueba nuestro del 25-nov que imitaba al loader para probar el nombre MELI-xxxx y se saltó la reasignación de la cuenta por cobrar. Odoo tomó la cuenta del cliente "Mercado Libre", que es la 105.01.001. El loader real reasigna la cuenta y adjunta el XML antes de publicar. En el diario MELI de pruebas solo esa y dos cancelaciones de prueba están en la 105.01.001.
- No probado: el timbrado (está apagado en pruebas) y una NC tipo B con devolución física real.
- Adjunto el detalle completo de los asientos por caso.

3. UPC en productos con código de kit
El flujo no compara contra el código de barras de Odoo, sino contra el UPC de la línea en Walmart, que es el mismo del CFDI. En los 4 casos coincide. La línea de la SO la escoge por SKU, y ahí 3 de 4 coinciden. SO10018292 no coincidía porque en Odoo el producto es SOFALUXE-BEI-OLD (renombrado). Ya lo resuelve: acepta el sufijo -OLD y, si Walmart vendió un solo producto y la SO tiene una sola línea pendiente, toma esa. Cuando hay más de un producto nunca toma otro, que es lo que evita casos como SO10339388.

4. Lo que necesito de ustedes (C3)
- Periodos: les aviso cuando toque el barrido.
- Descuentos: no toco las 25 facturas. Pero hacia adelante me obligó a corregir algo: el flujo comparaba el precio de Walmart contra el total del CFDI, así que un CFDI con descuento nunca se ligaba ni se importaba. En noviembre son 104 de 576 CFDI de Walmart (18 %, $10,053 de descuento sin IVA). Ahora se liga contra el total antes del descuento y se importa el CFDI tal cual, con su monto, porque es el documento del SAT. La diferencia contra lo que pagó Walmart queda anotada en cada factura para cobros (en pruebas: FI-4482 a FI-4485, $239.84 por pieza). Necesito su confirmación: ¿los importamos así desde el arranque o los retenemos hasta definir el tratamiento? Es un interruptor y no cambia nada más.
- Producto cruzado, cantidad distinta, duplicados exactos y SO sin CFDI: de acuerdo, van en el barrido.
- Clientes nuevos, centavos y diario WALM: gracias.

5. Controles sobre las tablas de Walmart (C4)
Quedaron en el control diario del flujo, con alerta aparte. Primera corrida, últimos 35 días:
- Completitud: no falta ningún pedido de wm_new_orders en wm_order_line ni en la master. Los 337 que no están en la master son pedidos que nacieron cancelados: la master no los da de alta, así que el control ya no los cuenta.
- Rezago de más de 72 horas: 547 pedidos en wm_order_line y 760 en la master.
- Estados: 218 líneas con estado distinto entre la master y wm_order_line, de las cuales 128 son Cancelled que la master no tiene.
- Filas sin UUID contadas en la master: 2 líneas en el periodo.
- Fénix (wm_fenix_invoices_report): llega hasta el 2-nov, 28 días de atraso.

Esto destapó un problema del flujo, ya corregido: tomaba el estado del pedido de la master y habría facturado a público general pedidos que Walmart canceló con la SO todavía viva en Odoo. En pruebas facturó 15 de octubre, ninguno cobrado. Ahora lee el estado de wm_order_line y esos pedidos no se facturan: se reportan para cancelar la SO. Adjunto la lista. Vale revisar en producción si el proceso manual facturó alguno de esos 15.
La corrección de las tablas (estados, filas sin UUID, Fénix al día) es de Data. ¿Se la pasan ustedes o la levanto yo?

6. Montos (C6)
De acuerdo. Nuestro reporte no marca SO10330699: el traslado compara cada factura contra su propio CFDI, que es la comparación correcta uno a uno. Para el pedido completo agregué al control un cuadre por línea que suma todos los CFDI vigentes contra el precio de Walmart: 520 líneas cuadran (55 con descuento) y ninguna tiene diferencia.

7. XML del SAT
De acuerdo: el barrido de 2026 cubre esos faltantes. Usé su carpeta para validar nuestra descarga del SAT: en los días que ya pedimos (1 al 23-nov y 6, 30 y 31-oct) están todos sus CFDI. Hay 5 que nosotros tenemos y ustedes no: el SAT los da cancelados, y su carpeta es de vigentes.

8. Tres PAC
Gracias, este dato corrigió un error: el flujo solo reconocía al PAC ICA050422AA6, así que habría descartado 20 CFDI de Walmart del 1 al 3 de octubre. Ahora reconoce los tres.

Complementos
- Las 8 facturas canceladas: de acuerdo con que las corrijan ustedes. Además de consultar el SAT antes de crear cada factura, el flujo ahora lo consulta cuando encuentra una factura que ya existe con el UUID. INV/2026/171548 ya sale marcada como "CFDI cancelado en el SAT". El control diario también revisa los CFDI importados en la última semana, por si se cancelan después.
- Bicis eléctricas: así quedó, sin excepción por SKU.

9. Plazo de gracia
Las 434 solicitudes salen de la API de Fénix: hora en que se pidió la factura contra el order_date, para ventas hasta el 9-oct, desde que corre nuestra lectura de esa API. Ustedes midieron la fecha de creación del CFDI entre julio y octubre, que es una muestra más larga; esa es la que hay que usar para dimensionar el control de duplicados. Con 7 días serán unos 14 pedidos al mes. El flujo los detecta al día siguiente como doble CFDI y el control periódico (D1) los cancela.

SO con líneas faltantes (acción 9)
Crucé cada línea vendida en Walmart en 2026 (sin cancelaciones) contra las líneas de su SO en Odoo. Fuente: la réplica odoo_master_txns_c; los kits se comparan por su código, no por caja. Resultado: 148 líneas en 142 SO, por $369,487 (precio de Walmart con IVA), en las que la SO no tiene el producto que vendió Walmart. 36 son de octubre y noviembre. Ahí están los tres que ustedes vieron (SO10167285, SO10302611 y SO10209935). No todas son líneas faltantes: varias son productos cambiados, por ejemplo una talla por otra (KHCESPIB vendido por Walmart, KHCESPMB en la SO). Hay 33 que no pude evaluar porque la réplica no trae el código del producto. Va la lista con lo que trae cada SO; antes de corregir, conviene que alguien de Operaciones confirme algunos casos.
Hacia adelante, el flujo ya no factura una SO incompleta: si el total no cuadra porque falta un producto que Walmart vendió, la deja como SO incompleta, con el SKU y el monto que faltan, y la vuelve a revisar sola cuando se corrige la SO.

Hoja de ruta, estado
| # | Acción | Estado |
|---|---|---|
| 1 | NC de MeLi con "IVA(16%) VENTAS" y 5 casos | Hecho; falta su respuesta sobre el ajuste de la factura no cobrada |
| 2 | Visto bueno MeLi y Amazon | Suyo |
| 3 | Emparejamiento de kits | Hecho |
| 4 | Fecha de arranque de Walmart | Propongan fecha. Solo me falta su respuesta sobre los descuentos |
| 5–6, 13 | Traslado y barrido de 2026 | Después del arranque |
| 7, 8 | Descuentos y 3 NC del 31-oct | Suyo |
| 9 | SO con líneas faltantes | Universo medido (lista adjunta); el flujo ya no factura incompletas |
| 10 | Controles de tablas | Hecho en el control diario; la corrección es de Data |
| 11 | Cuadre sumando todos los CFDI | Hecho |
| 12 | Repositorio para la auditoría | Luis |
| 14 | Cancelación automática de duplicados | Después de la auditoría |

Adjuntos:
- Asientos de los 5 casos de IVA (líneas y saldos).
- Pedidos cancelados por Walmart con SO viva (15).
- SO con líneas faltantes en 2026.
- Control diario del 30-nov (CSV).

Gracias,
Serch
