#!/usr/bin/env bash
# Reinicia (recrea) Kestra SIN matar las ejecuciones en curso: las DRENA.
#
# Uso:
#   safe_restart_kestra.sh [--dry-run] [--max-min N] [ID_HUERFANA ...]
#
#   --dry-run    Solo muestra que hay activo y sale (no toca nada).
#   --max-min N  Minutos maximos de espera al drenado (default 240). Debe ser >= a la ejecucion mas
#                larga posible (maximo visto: ml_payments_flow, 168 min). Si se rebasa, Docker mata
#                lo que siga vivo.
#   ID_HUERFANA  Ejecuciones muertas (p. ej. KILLING sin worker) que se cierran como KILLED con
#                fix_execution.sh --ya-detenido ANTES de levantar Kestra. No cuentan para el drenado.
#
# Que hace:
#   1. Lista las ejecuciones activas (con minutos transcurridos) y pide confirmacion.
#   2. SIGTERM a Kestra con `stop -t`: el scheduler deja de lanzar ejecuciones nuevas y el worker
#      espera a que terminen las que lleva. Los crons que caigan durante el drenado se SALTAN o se
#      RECUPERAN al volver segun `recoverMissedSchedules` de cada trigger (NO validado: el 30-nov un
#      trigger desbloqueado repitio todos los slots perdidos pese a la config global). La prueba de
#      sandbox (test_drenado_cron) lo aclara; ver README.
#   3. Candado: si despues de bajar Kestra queda algun contenedor de tarea vivo (un script de Python
#      todavia corriendo), NO levanta Kestra (evita la doble corrida del incidente del 26-jul).
#   4. Cierra las huerfanas y recrea Kestra (--force-recreate: toma el .env nuevo).
#
# Requisito: `stop_grace_period` (compose) Y `kestra.server.terminationGracePeriod` (dentro de
# KESTRA_CONFIGURATION) iguales o mayores a --max-min. Sin el segundo, Kestra se apaga solo a los
# 5 min aunque Docker espere 4 h (ver docker/kestra-ops/README.md). NO PROBADO en v2.0.3: validar
# primero con el flujo de sandbox descrito en el README.
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
COMPOSE_DIR="${COMPOSE_DIR:-/home/ubuntu}"
OPS_DIR="${OPS_DIR:-/home/ubuntu/kestra-ops}"
# Regex de nombres de contenedor a ignorar en el candado (otros servicios del host, si los hay)
IGNORAR_CONTENEDORES="${IGNORAR_CONTENEDORES:-^$}"
MAX_MIN=240
DRY=0
cd "$COMPOSE_DIR"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift ;;
    --max-min) MAX_MIN="${2:?falta el valor de --max-min}"; shift 2 ;;
    -*) echo "Opcion desconocida: $1"; exit 1 ;;
    *) break ;;
  esac
done
[[ "$MAX_MIN" =~ ^[0-9]+$ ]] || { echo "--max-min debe ser un entero"; exit 1; }
huerfanas=("$@")
for id in "${huerfanas[@]:-}"; do
  [ -z "$id" ] && continue
  [[ "$id" =~ ^[A-Za-z0-9]{10,40}$ ]] || { echo "ID invalido: $id"; exit 1; }
done
excl="{$(IFS=,; echo "${huerfanas[*]:-}")}"

pg() { docker compose exec -T postgres psql -U kestra -d kestra -tA -F ' | ' "$@"; }

# Ejecuciones vivas, sin contar las huerfanas indicadas. Columnas: flujo | estado | id | minutos
activas() {
  pg -c "SELECT (value->>'namespace') || '.' || (value->>'flowId'),
                value#>>'{state,current}', key,
                round(extract(epoch FROM now() - (value#>>'{state,startDate}')::timestamptz)/60)
         FROM executions
         WHERE value#>>'{state,current}' IN ('CREATED','RUNNING','RETRYING','RESTARTED','KILLING')
           AND NOT coalesce((value->>'deleted')::boolean, false)
           AND key <> ALL ('$excl'::text[])
         ORDER BY 4 DESC;"
}
contar() { activas | grep -c . || true; }

contenedores_extra() {
  docker ps --format '{{.Names}}' \
    | grep -vxFf <(docker compose ps -a --format '{{.Name}}') \
    | grep -vE "$IGNORAR_CONTENEDORES" || true
}

echo "=== Ejecuciones activas (se esperara a que terminen) ==="
act=$(activas)
if [ -n "$act" ]; then echo "flujo | estado | id | minutos"; echo "$act"; else echo "(ninguna)"; fi
[ "${#huerfanas[@]}" -gt 0 ] && echo "Huerfanas a cerrar: ${huerfanas[*]}"
echo
echo "Aviso: durante el drenado no arranca nada nuevo; los crons perdidos se saltan o se recuperan"
echo "       al volver segun recoverMissedSchedules (NO validado, ver README)."
if ! docker compose config 2>/dev/null | grep -qi 'terminationGracePeriod'; then
  echo "AVISO: no encontre terminationGracePeriod en la config de Kestra: Kestra se apagara a los"
  echo "       5 min y matara lo que siga corriendo. Agregalo en KESTRA_CONFIGURATION (kestra.server)."
fi
echo "Aviso: espera maxima ${MAX_MIN} min; pasado ese tiempo Docker mata lo que siga vivo."

[ "$DRY" -eq 1 ] && { echo "(--dry-run: no se toco nada)"; exit 0; }

read -r -p "Drenar y reiniciar Kestra. Escribe SI para continuar: " ans
[ "$ans" = "SI" ] || { echo "Cancelado."; exit 1; }

touch "$OPS_DIR/.maintenance"

# --- 1. Drenado ---
if [ -n "$(docker compose ps --status running -q kestra)" ]; then
  echo "[$(date +%T)] SIGTERM a Kestra; esperando que terminen las ejecuciones..."
  docker compose stop -t $((MAX_MIN * 60)) kestra &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    echo "[$(date +%T)] ejecuciones activas: $(contar)"
    sleep 60
  done
  wait "$pid" || { echo "ERROR: docker compose stop fallo."; exit 1; }
else
  echo "Kestra ya estaba detenido; se omite el drenado."
fi

# --- 2. Candado: nada de contenedores de tarea vivos ---
for _ in $(seq 1 40); do                      # hasta ~10 min
  extra=$(contenedores_extra)
  [ -z "$extra" ] && break
  echo "[$(date +%T)] siguen contenedores de tarea, esperando: $(echo "$extra" | tr '\n' ' ')"
  sleep 15
done
extra=$(contenedores_extra)
if [ -n "$extra" ]; then
  echo "ABORTO: siguen contenedores de tarea vivos: $(echo "$extra" | tr '\n' ' ')"
  echo "Kestra queda DETENIDO para no duplicar corridas. Cuando terminen: docker compose up -d --force-recreate kestra"
  exit 1
fi

# --- 3. Ejecuciones que siguen "vivas" en la base con Kestra ya detenido ---
# OJO: tras un drenado LIMPIO es NORMAL que queden aqui los flujos de varias tareas (p. ej. Amazon
# 00->01->02->03) que estaban ENTRE tareas: el executor se detuvo y se reanudan solos al subir Kestra.
# Solo son huerfanas si Docker/Kestra mato por tiempo (rebaso --max-min o terminationGracePeriod).
resto=$(activas)
if [ -n "$resto" ]; then
  echo "AVISO: con Kestra detenido siguen 'vivas' en la base estas ejecuciones:"
  echo "flujo | estado | id | minutos"; echo "$resto"
  echo "Es NORMAL si son flujos de varias tareas que estaban entre tareas: se reanudan al subir Kestra."
  echo "Responde SI solo si quedaron HUERFANAS (el drenado se paso de tiempo y algo fue matado)."
  echo "Si eran flujos de facturacion/cobros, revisa Odoo (OdooWriteUncertain) antes de relanzarlos."
  read -r -p "Cerrarlas como KILLED? Escribe SI (cualquier otra cosa = dejarlas, lo seguro): " ans2
  if [ "$ans2" = "SI" ]; then
    ids_resto=$(echo "$resto" | awk -F' [|] ' '{print $3}')
    for id in $ids_resto; do huerfanas+=("$id"); done
  fi
fi

# --- 4. Cierre de huerfanas ---
rc=0
if [ "${#huerfanas[@]}" -gt 0 ]; then
  "$OPS_DIR/fix_execution.sh" --ya-detenido "${huerfanas[@]}" || rc=$?
  [ "$rc" -ne 0 ] && echo "ERROR en fix_execution.sh (rollback). Se levanta Kestra igual; revisa las huerfanas a mano."
fi

# --- 5. Recrear Kestra (toma el .env nuevo) ---
docker compose up -d --force-recreate kestra
rm -f "$OPS_DIR/.maintenance"
echo "Kestra levantado. Espera ~1 min antes de usar la UI."
echo "Verifica: contadores de concurrencia y que git_sync_flows vuelva a correr (cada 15 min)."
[ "${#huerfanas[@]}" -gt 0 ] && echo "Si fix_execution.sh listo triggers ligados: Administracion > Triggers > Actions > Delete."
exit "$rc"
