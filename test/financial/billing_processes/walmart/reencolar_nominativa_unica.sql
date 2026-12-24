-- reencolar_nominativa_unica.sql
-- Walmart: CFDI que Odoo no dejo publicar por "un solo CFDI nominativo vigente
-- por pedido". PREPARADO, SIN EJECUTAR (24-dic-2026).
--
-- NORMALMENTE NO HACE FALTA: con WM_EXCEPCION_NOMINATIVA="1" en wm_billing_flow,
-- 03 toma solo las filas WM_NOMINATIVA_UNICA (y los ERROR con menos de 3
-- intentos). Este script sirve para empezar con el contador en cero.
--
-- ORDEN OBLIGATORIO:
--   1. Finanzas confirma la excepcion para el diario WALM y ya esta en Odoo.
--   2. WM_EXCEPCION_NOMINATIVA="1" en wm_billing_flow (PR a main).
--   3. Este script, fuera del horario del flujo (10:30 CDMX).
--   Sin 1 y 2, 03 las devuelve a WM_NOMINATIVA_UNICA en la siguiente corrida.
-- Primera corrida: poner max_facturas = 5 y revisar en Odoo antes de soltar el resto.
-- 03 adopta el borrador que ya exista (ref AUTOINV:<SO>:<UUID>); no duplica.

-- A. Revisar. Corte del 24-dic: ERROR 74 filas / 41 SO / $111,979.06
--    WM_NOMINATIVA_UNICA 121 / 57 / $194,581.91. Total 195 / 98 / $306,560.97.
--    Al fusionar el PR, los 74 ERROR pasan solos a WM_NOMINATIVA_UNICA.
SELECT status, COUNT(*) filas, COUNT(DISTINCT odoo_so_name) sos, SUM(total_amount) total,
       SUM(xml_data IS NULL) sin_xml
FROM finance.mkp_billing_prod
WHERE marketplace = 'WALMART'
  AND (status = 'WM_NOMINATIVA_UNICA'
       OR (status = 'ERROR' AND error_log LIKE '%Solo se permite un CFDI nominativo vigente%'))
GROUP BY status;

-- B. Reencolar. COMMIT solo si ROW_COUNT() es igual al total de A.
START TRANSACTION;

UPDATE finance.mkp_billing_prod
SET status = 'PENDING_WM_LINK', retry_count_loader = 0,
    error_log = CONCAT('Reencolada tras la excepcion de Finanzas para WALM. Antes: ', LEFT(COALESCE(error_log, ''), 400))
WHERE marketplace = 'WALMART'
  AND xml_data IS NOT NULL
  AND (status = 'WM_NOMINATIVA_UNICA'
       OR (status = 'ERROR' AND error_log LIKE '%Solo se permite un CFDI nominativo vigente%'));

SELECT ROW_COUNT() AS reencoladas;

-- COMMIT;
-- ROLLBACK;
