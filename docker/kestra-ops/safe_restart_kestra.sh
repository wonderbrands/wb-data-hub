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
#      espera a que terminen las que lleva. Los crons que caigan durante el drenado se SALTAN (no se
#      recuperan al volver; validado el 30-nov-2026 con test_drenado_cron). Un trigger DESBLOQUEADO a
#      mano si repite los slots perdidos: ver README "Trigger bloqueado".
#   3. Candado: si despues de bajar Kestra queda algun contenedor de tarea vivo (un script de Python
#      todavia corriendo), espera ~5 min y PREGUNTA antes de levantar Kestra (evita la doble corrida
#      del incidente del 26-jul). Los contenedores del host que no son tareas (Prometheus) se ignoran.
#   4. Cierra las huerfanas y recrea Kestra (--force-recreate: toma el .env nuevo).
#   5. Espera VERIFICAR_SEG s (default 180; 0 la omite) y avisa de las ejecuciones que quedaron vivas
#      y siguen sin cambios: huerfanas probables (termina con codigo 3). Antes del SIGTERM espera a
#      estar a >60 s de un slot de cron :00/:15/:30/:45 UTC (caso 9-dic-2026, ver README).
#
# Requisito: `stop_grace_period` (compose) Y `kestra.server.terminationGracePeriod` (dentro de
# KESTRA_CONFIGURATION) iguales o mayores a --max-min. Sin el segundo, Kestra se apaga solo a los
# 5 min aunque Docker espere 4 h (ver docker/kestra-ops/README.md). NO PROBADO en v2.0.3: validar
# primero con el flujo de sandbox descrito en el README.
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
COMPOSE_DIR="${COMPOSE_DIR:-/home/ubuntu}"
OPS_DIR="${OPS_DIR:-/home/ubuntu/kestra-ops}"
# Contenedores que NO son tareas de Kestra y el candado debe ignorar (monitoreo del host, etc.).
# Regex extendida que se compara contra "nombre imagen" de cada contenedor. Por defecto ignora
# Prometheus (en la EC2 corre un prom/prometheus que nunca termina y bloqueaba el candado).
# Se puede ampliar con la variable IGNORAR_CONTENEDORES o con un archivo, una regex por linea
# (# = comentario): $OPS_DIR/ignorar_contenedores.txt
IGNORAR_CONTENEDORES="${IGNORAR_CONTENEDORES:-prom/prometheus}"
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

regex_ignorar() {
  local re="$IGNORAR_CONTENEDORES" linea
  if [ -f "$OPS_DIR/ignorar_contenedores.txt" ]; then
    while IFS= read -r linea; do
      case "$linea" in ''|'#'*) continue ;; esac
      re="$re|$linea"
    done < "$OPS_DIR/ignorar_contenedores.txt"
  fi
  [ -n "$re" ] || re='^$'
  echo "$re"
}

# Contenedores vivos que no son del compose ni estan en la lista de ignorados: "nombre (imagen)".
# En un drenado normal son tareas de Kestra (scripts en Docker) que aun no terminan.
contenedores_extra() {
  local propios re n img
  propios=$(docker compose ps -a --format '{{.Name}}')
  re=$(regex_ignorar)
  docker ps --format '{{.Names}} {{.Image}}' | while read -r n img; do
    echo "$propios" | grep -qxF "$n" && continue
    [[ "$n $img" =~ $re ]] && continue
    echo "$n ($img)"
  done
}

echo "=== Contenedores vivos que no son del compose ni estan ignorados (tareas de Kestra) ==="
ce=$(contenedores_extra)
if [ -n "$ce" ]; then echo "$ce"; else echo "(ninguno)"; fi
echo
echo "=== Ejecuciones activas (se esperara a que terminen) ==="
act=$(activas)
if [ -n "$act" ]; then echo "flujo | estado | id | minutos"; echo "$act"; else echo "(ninguna)"; fi
[ "${#huerfanas[@]}" -gt 0 ] && echo "Huerfanas a cerrar: ${huerfanas[*]}"
echo
echo "Aviso: durante el drenado no arranca nada nuevo; los crons que caigan en ese lapso se SALTAN."
if ! docker compose config 2>/dev/null | grep -qi 'terminationGracePeriod'; then
  echo "AVISO: no encontre terminationGracePeriod en la config de Kestra: Kestra se apagara a los"
  echo "       5 min y matara lo que siga corriendo. Agregalo en KESTRA_CONFIGURATION (kestra.server)."
fi
echo "Aviso: espera maxima ${MAX_MIN} min; pasado ese tiempo Docker mata lo que siga vivo."

[ "$DRY" -eq 1 ] && { echo "(--dry-run: no se toco nada)"; exit 0; }

read -r -p "Drenar y reiniciar Kestra. Escribe SI para continuar: " ans
[ "$ans" = "SI" ] || { echo "Cancelado."; exit 1; }

# El SIGTERM no debe caer en el mismo segundo que un slot de cron: el scheduler crea la ejecucion pero
# Kestra muere antes de que un worker tome la tarea y queda huerfana (git_sync_flows y
# tiktok_bulky_labels_pipeline, 9-dic-2026 20:45:01 UTC). Todos los crons caen en multiplos de 15 min.
# Ventana prohibida: 60 s antes y 60 s despues de cada slot (:00/:15/:30/:45 UTC).
espera_fuera_de_slot() {
  local seg avisado=0
  while :; do
    seg=$(( (10#$(date -u +%M) % 15) * 60 + 10#$(date -u +%S) ))   # segundos desde el ultimo slot
    if [ "$seg" -ge 840 ] || [ "$seg" -lt 60 ]; then
      [ "$avisado" -eq 0 ] && echo "[$(date -u +%T) UTC] Cerca de un slot de cron; espero para no cruzarme con el scheduler..."
      avisado=1; sleep 5
    else
      break
    fi
  done
}
espera_fuera_de_slot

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
for _ in $(seq 1 20); do                      # hasta ~5 min
  extra=$(contenedores_extra)
  [ -z "$extra" ] && break
  echo "[$(date +%T)] siguen contenedores, esperando: $(echo "$extra" | tr '
' ' ')"
  sleep 15
done
extra=$(contenedores_extra)
if [ -n "$extra" ]; then
  echo "AVISO: siguen contenedores que no son del compose ni estan ignorados:"
  echo "$extra" | sed 's/^/  /'
  echo "Si son TAREAS de Kestra, no sigas: al levantar Kestra podria lanzarse otra corrida encima"
  echo "(incidente del 26-jul). Si son otros servicios del host, ignorarlos es seguro (para que no"
  echo "vuelva a preguntar, agregalos a $OPS_DIR/ignorar_contenedores.txt)."
  read -r -p "Ignorarlos y continuar? Escribe SI (otra cosa = abortar y dejar Kestra detenido): " ans3
  if [ "$ans3" != "SI" ]; then
    echo "ABORTO. Kestra queda DETENIDO. Cuando termine lo anterior: docker compose up -d --force-recreate kestra"
    exit 1
  fi
fi

# --- 3. Ejecuciones que siguen "vivas" en la base con Kestra ya detenido ---
# OJO (validado el 30-nov y el 1-dic-2026): tras un drenado LIMPIO es NORMAL que queden aqui
# ejecuciones cuyo trabajo ya termino (el executor se detuvo y no las cerro). RESPONDER QUE NO es lo
# recomendado: Kestra las retoma y las cierra en SUCCESS al subir (validado con coffee_etl_live).
# Responder SI las marca KILLED y BLOQUEA su trigger (hay que hacer Unlock). Sin validar: ejecuciones
# cuya primera tarea no llego a iniciar o con tareas de primer nivel pendientes.
resto=$(activas)
if [ -n "$resto" ]; then
  echo "AVISO: con Kestra detenido siguen 'vivas' en la base estas ejecuciones:"
  echo "flujo | estado | id | minutos"; echo "$resto"
  echo "Es NORMAL: durante el drenado el worker termina los scripts pero el executor ya no cierra la"
  echo "ejecucion. RECOMENDADO: responde que NO; al subir, Kestra las retoma y las cierra en SUCCESS"
  echo "(validado 1-dic con coffee_etl_live). SI las marca KILLED y deja BLOQUEADO el trigger de cada"
  echo "una (tendras que hacer Unlock en Administracion > Triggers). Si ya con Kestra arriba alguna"
  echo "no avanza, cierrala despues con: safe_restart_kestra.sh <ID>."
  echo "Si eran flujos de facturacion/cobros, revisa Odoo (OdooWriteUncertain) antes de relanzarlos."
  read -r -p "Cerrarlas como KILLED? Escribe SI (cualquier otra cosa = dejarlas, RECOMENDADO): " ans2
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

# Huella (id | md5 del estado) de las ejecuciones que quedaron vivas: cambia si Kestra las retoma o las
# cierra. Sirve para detectar, tras subir Kestra, las que nunca se mueven (caso 9-dic-2026).
huella() {
  local arr; arr="{$(IFS=,; echo "$*")}"
  pg -c "SELECT key, md5(value::text) FROM executions WHERE key = ANY ('$arr'::text[]);" | sort
}
vivas_ids=()
for id in $(echo "$resto" | awk -F' [|] ' '{print $3}'); do
  cerrada=0
  for h in "${huerfanas[@]:-}"; do [ "$h" = "$id" ] && cerrada=1; done
  [ "$cerrada" -eq 0 ] && vivas_ids+=("$id")
done
antes=""
[ "${#vivas_ids[@]}" -gt 0 ] && antes=$(huella "${vivas_ids[@]}")

# --- 5. Recrear Kestra (toma el .env nuevo) ---
docker compose up -d --force-recreate kestra
rm -f "$OPS_DIR/.maintenance"
echo "Kestra levantado. Espera ~1 min antes de usar la UI."
echo "Verifica: contadores de concurrencia y que git_sync_flows vuelva a correr (cada 15 min)."
[ "${#huerfanas[@]}" -gt 0 ] && echo "Si fix_execution.sh listo triggers ligados: Administracion > Triggers > Actions > Delete."

# --- 6. Verificar que Kestra retomo las ejecuciones que quedaron vivas ---
# Una ejecucion que nacio en el mismo segundo del SIGTERM (tarea SUBMITTED sin worker) NO se retoma:
# queda RUNNING para siempre y deja bloqueado su trigger (9-dic-2026: git_sync_flows y
# tiktok_bulky_labels_pipeline). VERIFICAR_SEG=0 omite la espera.
VERIFICAR_SEG="${VERIFICAR_SEG:-180}"
[[ "$VERIFICAR_SEG" =~ ^[0-9]+$ ]] || VERIFICAR_SEG=180
if [ "${#vivas_ids[@]}" -gt 0 ] && [ "$VERIFICAR_SEG" -gt 0 ]; then
  echo "Esperando ${VERIFICAR_SEG}s a ver si Kestra retoma las ${#vivas_ids[@]} ejecuciones que quedaron vivas..."
  sleep "$VERIFICAR_SEG"
  atoradas=$(comm -12 <(echo "$antes") <(huella "${vivas_ids[@]}") | awk -F' [|] ' '{print $1}' | tr '\n' ' ')
  if [ -n "$atoradas" ]; then
    echo "AVISO: siguen SIN CAMBIOS tras ${VERIFICAR_SEG}s (huerfanas probables): $atoradas"
    echo "  1) Administracion > Triggers: Delete del trigger ligado a cada una (esta bloqueado)."
    echo "  2) Cerrarlas y re-registrar triggers: $OPS_DIR/safe_restart_kestra.sh $atoradas"
    echo "     (hazlo con la ventana tranquila y lejos de un slot :00/:15/:30/:45)"
    [ "$rc" -eq 0 ] && rc=3
  else
    echo "OK: Kestra retomo todas las ejecuciones que habian quedado vivas."
  fi
fi
exit "$rc"
