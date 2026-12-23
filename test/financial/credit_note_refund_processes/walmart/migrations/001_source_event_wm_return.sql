-- Agrega WM_RETURN a mkp_refunds_*.source_event (devoluciones de Walmart).
-- Va al final de la lista: no cambia el valor de ninguna fila existente.
-- staging: aplicada el 17-dic-2026. prod: aplicada el 23-dic-2026.
ALTER TABLE finance.mkp_refunds_staging
  MODIFY COLUMN source_event
  ENUM('ORDER_CANCELLED','CLAIM','DISPUTE','AUTOMATIC_RETURN','MP_REFUND','AMZ_REFUND','WM_RETURN') NOT NULL;

ALTER TABLE finance.mkp_refunds_prod
  MODIFY COLUMN source_event
  ENUM('ORDER_CANCELLED','CLAIM','DISPUTE','AUTOMATIC_RETURN','MP_REFUND','AMZ_REFUND','WM_RETURN') NOT NULL,
  ALGORITHM=INSTANT;
