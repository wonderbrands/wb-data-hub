#!/usr/bin/env bash
# Cierra como KILLED ejecuciones huerfanas de Kestra y limpia todo lo asociado.
#
# Uso:
#   fix_execution.sh <ID> [<ID> ...]                 -> delega en safe_restart_kestra.sh (drena, cierra, reinicia)
#   fix_execution.sh --ya-detenido <ID> [<ID> ...]   -> SOLO aplica el SQL; Kestra DEBE estar detenido
#
# Cambio respecto a la version anterior: este script ya no detiene ni levanta Kestra por su cuenta
# (el `docker compose stop` por defecto esperaba 10 s y luego mataba a todos los flujos en curso).
# Esa orquestacion vive ahora en safe_restart_kestra.sh, que ESPERA a que terminen.
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
COMPOSE_DIR="${COMPOSE_DIR:-/home/ubuntu}"
OPS_DIR="${OPS_DIR:-/home/ubuntu/kestra-ops}"
cd "$COMPOSE_DIR"

YA_DETENIDO=0
if [ "${1:-}" = "--ya-detenido" ]; then YA_DETENIDO=1; shift; fi

[ $# -ge 1 ] || { echo "Uso: $0 [--ya-detenido] <EXECUTION_ID> [...]"; exit 1; }
for id in "$@"; do
  [[ "$id" =~ ^[A-Za-z0-9]{10,40}$ ]] || { echo "ID invalido: $id"; exit 1; }
done

# Sin --ya-detenido: se comporta como siempre para quien ya lo usa, pero de forma segura.
if [ "$YA_DETENIDO" -eq 0 ]; then
  exec "$OPS_DIR/safe_restart_kestra.sh" "$@"
fi

# Escribir en `executions` con Kestra encendido es peligroso: el executor puede pisar el cambio
# con su estado en memoria.
if [ -n "$(docker compose ps --status running -q kestra)" ]; then
  echo "ERROR: Kestra esta corriendo. Detenlo primero (o usa safe_restart_kestra.sh)."
  exit 2
fi

ids="{$(IFS=,; echo "$*")}"
pg() { docker compose exec -T postgres psql -U kestra -d kestra -v ON_ERROR_STOP=1 -v ids="$ids" "$@"; }

echo "=== Ejecuciones a cerrar ==="
found=$(pg -tA -F ' | ' <<'SQL'
SELECT key, (value->>'namespace') || '.' || (value->>'flowId'), value#>>'{state,current}'
FROM executions WHERE key = ANY (:'ids'::text[]);
SQL
)
echo "$found"
[ "$(echo "$found" | grep -c .)" -eq $# ] || { echo "No se encontraron todas las ejecuciones. Abortado."; exit 1; }

if pg <<'SQL'
\set QUIET on
BEGIN;
CREATE TEMP TABLE _ids AS SELECT unnest(:'ids'::text[]) AS id;

CREATE FUNCTION pg_temp.arr(j jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS
$f$ SELECT CASE WHEN jsonb_typeof(j) = 'array' THEN j ELSE '[]'::jsonb END $f$;

CREATE FUNCTION pg_temp.terminal(st text) RETURNS boolean LANGUAGE sql IMMUTABLE AS
$f$ SELECT coalesce(st = ANY ('{SUCCESS,WARNING,FAILED,KILLED,CANCELLED,SKIPPED,RETRIED}'), false) $f$;

-- Estado -> KILLED si no es terminal, y el historial siempre termina en el estado actual
CREATE FUNCTION pg_temp.fix_state(s jsonb) RETURNS jsonb LANGUAGE sql AS $f$
  SELECT CASE
           WHEN s2#>>'{histories,-1,state}' IS DISTINCT FROM s2->>'current'
           THEN jsonb_set(s2, '{histories}', pg_temp.arr(s2->'histories')
                  || jsonb_build_object('state', s2->>'current',
                       'date', to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')))
           ELSE s2 END
  FROM (SELECT CASE WHEN pg_temp.terminal(s->>'current') THEN s
                    ELSE jsonb_set(s, '{current}', '"KILLED"') END AS s2) k
$f$;

-- Task run: corrige sus intentos y su propio estado
CREATE FUNCTION pg_temp.fix_taskrun(tr jsonb) RETURNS jsonb LANGUAGE sql AS $f$
  SELECT CASE WHEN jsonb_typeof(t1->'state') = 'object'
              THEN jsonb_set(t1, '{state}', pg_temp.fix_state(t1->'state')) ELSE t1 END
  FROM (SELECT CASE WHEN jsonb_array_length(pg_temp.arr(tr->'attempts')) > 0
                    THEN jsonb_set(tr, '{attempts}',
                           (SELECT jsonb_agg(CASE WHEN jsonb_typeof(a->'state') = 'object'
                                                  THEN jsonb_set(a, '{state}', pg_temp.fix_state(a->'state'))
                                                  ELSE a END ORDER BY o)
                            FROM jsonb_array_elements(tr->'attempts') WITH ORDINALITY x(a, o)))
                    ELSE tr END AS t1) k
$f$;

-- 1. Ejecuciones + task runs + intentos
UPDATE executions e
SET value = x.v
FROM (
  SELECT e2.key,
         CASE WHEN jsonb_array_length(pg_temp.arr(e2.value->'taskRunList')) > 0
              THEN jsonb_set(s.v1, '{taskRunList}',
                     (SELECT jsonb_agg(pg_temp.fix_taskrun(tr) ORDER BY o)
                      FROM jsonb_array_elements(e2.value->'taskRunList') WITH ORDINALITY t(tr, o)))
              ELSE s.v1 END AS v
  FROM executions e2
  CROSS JOIN LATERAL (SELECT jsonb_set(e2.value, '{state}', pg_temp.fix_state(e2.value->'state')) AS v1) s
  WHERE e2.key IN (SELECT id FROM _ids)
) x
WHERE e.key = x.key;

-- 2. Contadores de concurrencia = ejecuciones realmente vivas
UPDATE concurrency_limit c
SET value = jsonb_set(c.value, '{running}', to_jsonb(sub.vivas))
FROM (
  SELECT c2.key, count(e.key)::int AS vivas
  FROM concurrency_limit c2
  LEFT JOIN executions e
    ON  e.value->>'tenantId'  = c2.value->>'tenantId'
    AND e.value->>'namespace' = c2.value->>'namespace'
    AND e.value->>'flowId'    = c2.value->>'flowId'
    AND NOT pg_temp.terminal(e.value#>>'{state,current}')
    AND e.value#>>'{state,current}' <> 'QUEUED'
    AND NOT coalesce((e.value->>'deleted')::boolean, false)
  GROUP BY c2.key
) sub
WHERE c.key = sub.key AND c.running <> sub.vivas;

-- 3. Jobs de workers de ejecuciones terminadas o inexistentes
DELETE FROM worker_job_running w
WHERE NOT EXISTS (
  SELECT 1 FROM executions e
  WHERE e.key = w.value#>>'{taskRun,executionId}'
    AND NOT pg_temp.terminal(e.value#>>'{state,current}'));

-- 4. Verificacion: si algo no cuadra, se aborta todo (rollback)
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM executions WHERE value IS NULL;
  IF n > 0 THEN RAISE EXCEPTION 'ABORTADO: % ejecuciones quedarian con value NULL', n; END IF;

  SELECT count(*) INTO n
  FROM executions e JOIN _ids i ON i.id = e.key
  WHERE NOT pg_temp.terminal(e.value#>>'{state,current}')
     OR e.value#>>'{state,histories,-1,state}' IS DISTINCT FROM e.value#>>'{state,current}'
     OR EXISTS (SELECT 1 FROM jsonb_array_elements(pg_temp.arr(e.value->'taskRunList')) tr
                WHERE NOT pg_temp.terminal(tr#>>'{state,current}')
                   OR tr#>>'{state,histories,-1,state}' IS DISTINCT FROM tr#>>'{state,current}'
                   OR EXISTS (SELECT 1 FROM jsonb_array_elements(pg_temp.arr(tr->'attempts')) a
                              WHERE NOT pg_temp.terminal(a#>>'{state,current}')));
  IF n > 0 THEN RAISE EXCEPTION 'ABORTADO: % ejecuciones no quedaron cerradas', n; END IF;
END $$;

\echo '--- Resultado ---'
SELECT e.key, e.value->>'flowId' AS flow, e.value#>>'{state,current}' AS estado
FROM executions e JOIN _ids i ON i.id = e.key;
\echo '--- Contadores de concurrencia > 0 (deberian ser solo flows realmente corriendo) ---'
SELECT key, running FROM concurrency_limit WHERE running > 0;
COMMIT;
SQL
then
  echo "Correccion aplicada."
else
  echo "ERROR: la correccion fallo y se hizo rollback. No se cambio nada."
  exit 1
fi

# Un trigger Schedule queda BLOQUEADO con el id de la ejecucion que lanzo. Cerrar la ejecucion en
# la base no lo libera (el scheduler no se entera): el flujo deja de correr solo. Caso 25-30-nov-2026:
# git_sync_flows estuvo 5 dias sin correr por esto. Solo se DETECTA (lectura); no se escribe en
# `triggers` porque su esquema no esta validado. Si la consulta falla se avisa y se sigue.
echo
echo "=== Triggers ligados a estas ejecuciones (solo lectura) ==="
hay=0
for id in "$@"; do
  if filas=$(pg -tA -F ' | ' 2>/dev/null <<SQL
SELECT key FROM triggers WHERE value::text LIKE '%${id}%';
SQL
  ); then
    [ -n "$filas" ] && { echo "$filas"; hay=1; }
  else
    echo "(no se pudo consultar la tabla triggers; revisalos a mano en la UI)"
    hay=1
  fi
done
if [ "$hay" -eq 1 ]; then
  echo "AVISO: esos triggers siguen BLOQUEADOS por una ejecucion ya cerrada; su flujo NO correra solo."
  echo "Al levantar Kestra: Administracion > Triggers > fila del trigger > Actions > Delete"
  echo "(borra solo el estado del trigger y lo reinicia desde 'ahora'). Unlock, sin"
  echo "recoverMissedSchedules: NONE en el flujo, repite TODOS los slots perdidos (paso el 30-nov)."
else
  echo "(ninguno)"
fi
