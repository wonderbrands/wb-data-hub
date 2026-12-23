import os
import sys
import MySQLdb

try:
    from dotenv import load_dotenv
    load_dotenv()  # solo para correr en local con el .env del repo; en Kestra las variables las pone el flujo
except ImportError:
    pass

# Credenciales por variables de entorno: DB_HOST, DB_USER, DB_PASSWORD (schema fijo somos_reyes).
# Tabla somos_reyes.sku_links_marketplace: una fila por SKU con publicación activa (de cualquiera de las tiendas
# Shopify: somosreyes, Rumbo, ColorDreams, Kingshouse; el título solo viene de somosreyes) y, por marketplace
# (MeLi, Amazon, Walmart, Coppel, TikTok), los links de sus publicaciones activas con su precio:
#   link_<mkp>            links, separados por ' | '
#   precio_<mkp>          precio de venta de cada publicación (mismo orden que los links)
#   precio_tachado_<mkp>  precio antes del descuento (mismo orden). Sin descuento = igual al precio.
# Las tres listas de un marketplace salen del mismo GROUP BY y del mismo ORDER BY: la posición N de cada
# lista es la misma publicación. Solo entran los SKUs publicados en al menos un marketplace.
# Se arma en una tabla _new y se intercambia al final con RENAME: la tabla nunca queda borrada ni a medias
# mientras corre, y si algo falla queda la de la corrida anterior.
#
# Fuente de cada precio:
#   MeLi    ml_prices_daily (snapshot más reciente): precio = MIN(amount) vigente en channel_marketplace;
#           tachado = precio 'standard' (de lista). Si el mlm no tiene fila vigente, cae a ml_listing.price /
#           original_price (ml_listing no refleja las promociones)
#   Amazon  amz_listing_report.price (no maneja tachado)
#   Walmart mauto.wm_price_inventory_latest.precio_final (tachado: precio_base) = precio de la página pública
#   Coppel  coppel_offers.price_offer (tachado: unit_origin_price, dentro del texto de all_prices)
#   TikTok  tiktok_products.price -> tax_exclusive_price (no maneja tachado)

TABLA = 'somos_reyes.sku_links_marketplace'
NUEVA = TABLA + '_new'
VIEJA = TABLA + '_old'

q = """CREATE TABLE """ + NUEVA + """
SELECT
    a.sku,
    a.titulo,
    b.link_meli,
    b.precio_meli,
    b.precio_tachado_meli,
    c.link_amazon,
    c.precio_amazon,
    c.precio_tachado_amazon,
    d.link_walmart,
    d.precio_walmart,
    d.precio_tachado_walmart,
    e.link_coppel,
    e.precio_coppel,
    e.precio_tachado_coppel,
    f.link_tiktok,
    f.precio_tiktok,
    f.precio_tachado_tiktok
FROM (
    -- Todo SKU con una publicación activa en algún marketplace, sea de la tienda Shopify que sea
    -- (somosreyes, Rumbo, ColorDreams, Kingshouse). El título solo existe para los SKUs de somosreyes.
    SELECT s.sku, t.titulo
    FROM (
        SELECT lp.sku AS sku
        FROM somos_reyes.ml_listing_product_id lp
        JOIN somos_reyes.ml_listing l ON lp.mlm = l.mlm
        WHERE l.status = 'active'
        UNION
        SELECT seller_sku FROM somos_reyes.amz_listing_report WHERE status = 'Active'
        UNION
        SELECT sku FROM somos_reyes.wm_listing WHERE status = 'PUBLISHED'
        UNION
        SELECT shop_sku FROM somos_reyes.coppel_offers WHERE active = 1
        UNION
        SELECT seller_sku FROM somos_reyes.tiktok_products WHERE product_status = 'ACTIVATE'
    ) s
    LEFT JOIN (
        SELECT v.sku,
               MAX(IF(v.title = 'Default Title', p.title, CONCAT(p.title, ' - ', v.title))) AS titulo
        FROM somos_reyes.shopify_product_variants v
        JOIN somos_reyes.shopify_products p ON p.id = v.product_id
        WHERE v.sku IS NOT NULL AND v.sku <> ''
        GROUP BY v.sku
    ) t ON t.sku = s.sku
    WHERE s.sku IS NOT NULL AND s.sku <> ''
) a
-- MeLi
LEFT JOIN (
    SELECT sku,
           GROUP_CONCAT(link    ORDER BY mlm SEPARATOR ' | ') AS link_meli,
           GROUP_CONCAT(precio  ORDER BY mlm SEPARATOR ' | ') AS precio_meli,
           GROUP_CONCAT(tachado ORDER BY mlm SEPARATOR ' | ') AS precio_tachado_meli
    FROM (
        SELECT lp.sku, lp.mlm,
               CONCAT('https://articulo.mercadolibre.com.mx/MLM-', SUBSTRING(lp.mlm, 4)) AS link,
               MAX(COALESCE(p.precio_publicado, l.price)) AS precio,
               GREATEST(MAX(COALESCE(p.precio_publicado, l.price)),
                        IFNULL(COALESCE(MAX(p.precio_lista), MAX(l.original_price)), 0)) AS tachado
        FROM somos_reyes.ml_listing_product_id lp
        JOIN somos_reyes.ml_listing l ON lp.mlm = l.mlm
        -- Precio vigente en el marketplace (con promociones) y precio de lista, del snapshot más reciente.
        -- Una fila por mlm. Si el mlm no tiene fila vigente, se usa ml_listing.
        LEFT JOIN (
            SELECT mlm,
                   MIN(amount) AS precio_publicado,
                   MAX(IF(type = 'standard', amount, NULL)) AS precio_lista
            FROM somos_reyes.ml_prices_daily
            WHERE date = (SELECT MAX(date) FROM somos_reyes.ml_prices_daily)
              AND (JSON_LENGTH(conditions->'$.context_restrictions') = 0
                   OR JSON_CONTAINS(conditions->'$.context_restrictions', '"channel_marketplace"'))
              AND IFNULL(STR_TO_DATE(conditions->>'$.start_time', '%Y-%m-%dT%H:%i:%sZ'), UTC_TIMESTAMP()) <= UTC_TIMESTAMP()
              AND IFNULL(STR_TO_DATE(conditions->>'$.end_time', '%Y-%m-%dT%H:%i:%sZ'), UTC_TIMESTAMP()) >= UTC_TIMESTAMP()
            GROUP BY mlm
        ) p ON p.mlm = lp.mlm
        WHERE l.status = 'active' AND l.price IS NOT NULL
        GROUP BY lp.sku, lp.mlm
    ) t
    GROUP BY sku
) b ON a.sku = b.sku
-- Amazon
LEFT JOIN (
    SELECT seller_sku,
           GROUP_CONCAT(link   ORDER BY asin1 SEPARATOR ' | ') AS link_amazon,
           GROUP_CONCAT(precio ORDER BY asin1 SEPARATOR ' | ') AS precio_amazon,
           GROUP_CONCAT(precio ORDER BY asin1 SEPARATOR ' | ') AS precio_tachado_amazon
    FROM (
        SELECT seller_sku, asin1,
               CONCAT('https://www.amazon.com.mx/dp/', asin1) AS link,
               MAX(price) AS precio
        FROM somos_reyes.amz_listing_report
        WHERE status = 'Active' AND price IS NOT NULL
        GROUP BY seller_sku, asin1
    ) t
    GROUP BY seller_sku
) c ON c.seller_sku = a.sku
-- Walmart
LEFT JOIN (
    SELECT sku,
           GROUP_CONCAT(link    ORDER BY link SEPARATOR ' | ') AS link_walmart,
           GROUP_CONCAT(precio  ORDER BY link SEPARATOR ' | ') AS precio_walmart,
           GROUP_CONCAT(tachado ORDER BY link SEPARATOR ' | ') AS precio_tachado_walmart
    FROM (
        SELECT l.sku, w.link,
               MAX(w.precio_final) AS precio,
               GREATEST(MAX(w.precio_final), IFNULL(MAX(w.precio_base), 0)) AS tachado
        FROM somos_reyes.wm_listing l
        JOIN mauto.wm_price_inventory_latest w ON w.sku = l.sku
        WHERE l.status = 'PUBLISHED' AND w.link IS NOT NULL AND w.link <> '' AND w.precio_final IS NOT NULL
        GROUP BY l.sku, w.link
    ) t
    GROUP BY sku
) d ON d.sku = a.sku
-- Coppel
LEFT JOIN (
    SELECT shop_sku,
           GROUP_CONCAT(link    ORDER BY link SEPARATOR ' | ') AS link_coppel,
           GROUP_CONCAT(precio  ORDER BY link SEPARATOR ' | ') AS precio_coppel,
           GROUP_CONCAT(tachado ORDER BY link SEPARATOR ' | ') AS precio_tachado_coppel
    FROM (
        SELECT shop_sku,
               CONCAT('https://www.coppel.com/pdp/',
                  TRIM(BOTH '-' FROM REGEXP_REPLACE(
                    REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(LOWER(product_title),
                      'á','a'),'é','e'),'í','i'),'ó','o'),'ú','u'),'ü','u'),'ñ','n'),
                    '[^a-z0-9]+', '-')),
                  '-', LOWER(product_sku)) AS link,
               MAX(price_offer) AS precio,
               GREATEST(MAX(price_offer),
                        IFNULL(MAX(CAST(SUBSTRING_INDEX(REGEXP_SUBSTR(all_prices, "'unit_origin_price': [0-9.]+"), ': ', -1)
                                        AS DECIMAL(12,2))), 0)) AS tachado
        FROM somos_reyes.coppel_offers
        WHERE active = 1 AND price_offer IS NOT NULL
        GROUP BY shop_sku, link
    ) t
    GROUP BY shop_sku
) e ON e.shop_sku = a.sku
-- TikTok
LEFT JOIN (
    SELECT seller_sku,
           GROUP_CONCAT(link   ORDER BY id SEPARATOR ' | ') AS link_tiktok,
           GROUP_CONCAT(precio ORDER BY id SEPARATOR ' | ') AS precio_tiktok,
           GROUP_CONCAT(precio ORDER BY id SEPARATOR ' | ') AS precio_tachado_tiktok
    FROM (
        SELECT seller_sku, id,
               CONCAT('https://www.tiktok.com/view/product/', id) AS link,
               MAX(CAST(JSON_UNQUOTE(JSON_EXTRACT(price, '$.tax_exclusive_price')) AS DECIMAL(12,2))) AS precio
        FROM somos_reyes.tiktok_products
        WHERE product_status = 'ACTIVATE' AND JSON_EXTRACT(price, '$.tax_exclusive_price') IS NOT NULL
        GROUP BY seller_sku, id
    ) t
    GROUP BY seller_sku
) f ON f.seller_sku = a.sku
WHERE COALESCE(b.link_meli, c.link_amazon, d.link_walmart, e.link_coppel, f.link_tiktok) IS NOT NULL"""

q_indices = """ALTER TABLE """ + NUEVA + """
    MODIFY sku VARCHAR(100) NOT NULL,
    ADD PRIMARY KEY (sku),
    ADD INDEX idx_link_meli    (link_meli(255)),
    ADD INDEX idx_link_amazon  (link_amazon(255)),
    ADD INDEX idx_link_walmart (link_walmart(255)),
    ADD INDEX idx_link_coppel  (link_coppel(255)),
    ADD INDEX idx_link_tiktok  (link_tiktok(255))"""


def main():
    db = MySQLdb.connect(host=os.environ['DB_HOST'], user=os.environ['DB_USER'], password=os.environ['DB_PASSWORD'],
                         database='somos_reyes', charset='utf8mb4')
    cursor = db.cursor()
    cursor.execute("SET NAMES utf8mb4;")
    # Por defecto GROUP_CONCAT corta en 1024 caracteres: un SKU con muchas publicaciones quedaría con listas truncadas.
    cursor.execute("SET SESSION group_concat_max_len = 1000000;")

    cursor.execute("DROP TABLE IF EXISTS " + NUEVA)
    cursor.execute("DROP TABLE IF EXISTS " + VIEJA)
    cursor.execute(q)
    cursor.execute(q_indices)

    cursor.execute("SELECT COUNT(*) FROM " + NUEVA)
    filas = cursor.fetchone()[0]
    if filas == 0:
        # No se intercambia una tabla vacía por la buena de la corrida anterior.
        cursor.execute("DROP TABLE " + NUEVA)
        sys.exit("ERROR: la consulta no devolvió SKUs; se conserva la tabla anterior")

    cursor.execute("""SELECT COUNT(*) FROM information_schema.tables
                      WHERE table_schema = 'somos_reyes' AND table_name = 'sku_links_marketplace'""")
    if cursor.fetchone()[0]:
        cursor.execute("RENAME TABLE " + TABLA + " TO " + VIEJA + ", " + NUEVA + " TO " + TABLA)
        cursor.execute("DROP TABLE " + VIEJA)
    else:
        cursor.execute("RENAME TABLE " + NUEVA + " TO " + TABLA)

    db.commit()
    db.close()
    print(f"{TABLA}: {filas} SKUs con al menos una publicación activa")


if __name__ == "__main__":
    main()
