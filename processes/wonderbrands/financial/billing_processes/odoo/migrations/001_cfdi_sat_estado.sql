-- =====================================================================
-- Migración: caché del estado SAT para el control mensual de CFDI
--   (control_cfdi_mensual.py, flujo odoo_control_cfdi_mensual_flow).
--
-- Una fila por UUID de CFDI de terceros (ML, Amazon Business, Walmart). El
-- control la usa para reanudar: los cancelados no se vuelven a consultar, los
-- vigentes se reconsultan pasados CFDI_SAT_RECONSULTAR_DIAS y los
-- No Encontrado / ERROR se reintentan en cada corrida.
--
-- ORDEN DE DESPLIEGUE:
--   1. Pasos 0-2 de este archivo (antes del merge a main).
--   2. Merge del PR. Reconstruir wonderbrands-python:v2.0 con
--      docker/python_librariesv2.Dockerfile (ya trae openpyxl).
--   3. Paso 3 (opcional): sembrar la caché con el CSV de la última corrida
--      manual, para que la primera corrida de Kestra no consulte el año completo.
-- =====================================================================


-- ---------------------------------------------------------------------
-- 0) Pre-checks (solo lectura)
-- ---------------------------------------------------------------------
-- Debe regresar vacío: la tabla no existe.
SHOW TABLES FROM finance LIKE 'cfdi_sat_estado';

-- Permisos actuales de kestra_bot. Si ya tiene SELECT, INSERT y UPDATE sobre
-- `finance`.* (como lo usan los loaders de facturación), el paso 2 sobra.
SELECT user, host FROM mysql.user WHERE user = 'kestra_bot';
SHOW GRANTS FOR 'kestra_bot'@'%';   -- ajustar el host al que devolvió la consulta anterior


-- ---------------------------------------------------------------------
-- 1) Tabla
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS finance.cfdi_sat_estado (
    uuid                varchar(36)   NOT NULL,
    estado              varchar(20)   NOT NULL,   -- Vigente | Cancelado | No Encontrado | ERROR
    codigo              varchar(150)  NULL,       -- CodigoEstatus del SAT o el error
    es_cancelable       varchar(60)   NULL,
    estatus_cancelacion varchar(60)   NULL,       -- En proceso, Plazo vencido, Cancelado sin aceptación...
    rfc_receptor        varchar(13)   NULL,       -- RFC receptor con el que respondió el SAT
    total               decimal(14,2) NULL,       -- total con el que respondió el SAT
    consultado_at       datetime      NOT NULL,
    PRIMARY KEY (uuid),
    KEY idx_estado (estado)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;


-- ---------------------------------------------------------------------
-- 2) Permisos (solo si el paso 0 mostró que faltan; ajustar el host)
-- ---------------------------------------------------------------------
-- GRANT SELECT, INSERT, UPDATE ON finance.cfdi_sat_estado TO 'kestra_bot'@'%';


-- ---------------------------------------------------------------------
-- 3) (Opcional) Sembrar con el CSV de la corrida manual
--    El CSV es acumulativo (puede traer varias filas por UUID); con REPLACE
--    gana la última, que es la más reciente.
--    Requiere local_infile habilitado en el cliente y el servidor.
-- ---------------------------------------------------------------------
-- LOAD DATA LOCAL INFILE 'C:/ruta/a/cfdi_sat_cache.csv'
--   REPLACE INTO TABLE finance.cfdi_sat_estado
--   CHARACTER SET utf8mb4
--   FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
--   LINES TERMINATED BY '\r\n'
--   IGNORE 1 LINES
--   (uuid, estado, codigo, es_cancelable, estatus_cancelacion, rfc_receptor, @total, consultado_at)
--   SET total = NULLIF(@total, '');


-- ---------------------------------------------------------------------
-- 4) Validación
-- ---------------------------------------------------------------------
SELECT estado, COUNT(*) FROM finance.cfdi_sat_estado GROUP BY estado;
