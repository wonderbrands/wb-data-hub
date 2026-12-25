-- NC de TikTok y Coppel: valor nuevo de source_event en mkp_refunds_*.
-- Se agrega al final del ENUM: no reescribe filas ni cambia las existentes.
-- Antes de aplicarla, confirmar con SHOW CREATE TABLE que la lista de valores
-- sigue siendo esta: MODIFY reemplaza la lista completa.
--
-- staging: aplicada el 24-dic-2026.
-- prod:    PENDIENTE. Sin ella, 01 se detiene antes de escribir.

ALTER TABLE finance.mkp_refunds_staging
    MODIFY source_event ENUM('ORDER_CANCELLED','CLAIM','DISPUTE','AUTOMATIC_RETURN','MP_REFUND',
                             'AMZ_REFUND','WM_RETURN','MKP_REFUND') NOT NULL;

ALTER TABLE finance.mkp_refunds_prod
    MODIFY source_event ENUM('ORDER_CANCELLED','CLAIM','DISPUTE','AUTOMATIC_RETURN','MP_REFUND',
                             'AMZ_REFUND','WM_RETURN','MKP_REFUND') NOT NULL;
