-- NC de TikTok y Coppel: valor nuevo de source_event en mkp_refunds_*.
-- Se agrega al final del ENUM y conserva los siete valores y el NOT NULL: es un
-- cambio de metadatos. ALGORITHM=INSTANT lo garantiza: si MySQL tuviera que
-- reescribir o bloquear la tabla, el ALTER falla en lugar de ejecutarse.
-- Antes de aplicarla, confirmar con SHOW CREATE TABLE que la lista de valores
-- sigue siendo esta: MODIFY reemplaza la lista completa.
--
-- staging: aplicada el 24-dic-2026.
-- prod:    PENDIENTE. Sin ella, 01 se detiene antes de escribir.

ALTER TABLE finance.mkp_refunds_staging
    MODIFY source_event ENUM('ORDER_CANCELLED','CLAIM','DISPUTE','AUTOMATIC_RETURN','MP_REFUND',
                             'AMZ_REFUND','WM_RETURN','MKP_REFUND') NOT NULL,
    ALGORITHM=INSTANT;

ALTER TABLE finance.mkp_refunds_prod
    MODIFY source_event ENUM('ORDER_CANCELLED','CLAIM','DISPUTE','AUTOMATIC_RETURN','MP_REFUND',
                             'AMZ_REFUND','WM_RETURN','MKP_REFUND') NOT NULL,
    ALGORITHM=INSTANT;
