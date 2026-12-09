# Kestra ops: reinicio seguro y ejecuciones atoradas

Scripts para correr **en la EC2** (`~/kestra-ops/`). Viven aqui solo para versionarlos.

> **Estado: NO PROBADO.** Se escribieron sin acceso al servidor. Antes de usarlos con facturacion,
> validar con la prueba de sandbox de abajo.

## Que paso (25 al 30-nov-2026)

1. Una ejecucion de `git_sync_flows` (`4pDqjXc8…`) quedo con `backup_financial` en `SUBMITTED` sin
   intentos: ningun worker tomo la tarea (probable reinicio de Kestra con el SIGKILL a los 10 s de
   Docker; con `workerTaskRestartStrategy: NEVER` no se reenvia).
2. El trigger `every_15_min` quedo **bloqueado** (`locked: true`) con el id de esa ejecucion: el sync
   no volvio a correr solo en 5 dias. No hubo ejecuciones canceladas ni fallidas, asi que nada avisó.
3. `fix_execution.sh` cerro la ejecucion en la base, pero eso **no libera el trigger** (el scheduler
   no se entera). Hubo que hacer *Unlock* en la UI.
4. El *Unlock* hizo que el trigger **repitiera todos los slots perdidos** desde el 25-nov 15:45
   (una ejecucion por cada :00/:15/:30/:45, una tras otra) pese a tener
   `recoverMissedSchedules: NONE` en la config global (`plugins.configurations`). Se detuvo apagando
   el switch.
5. Mas tarde, con `recoverMissedSchedules: NONE` ya puesto **en el propio flujo**, un nuevo *Unlock*
   de `git_sync_flows` volvio a repetir los slots perdidos (22:45 y 23:00). Es decir: **esa propiedad
   no evita la repeticion al hacer Unlock** (si se salta al reiniciar Kestra, ver "Costo del
   drenado"). Con poco tiempo perdido es inofensivo; con dias, no.

## Que paso el 9-dic-2026 (drenado cruzado con un slot de cron)

Se corrio `safe_restart_kestra.sh` con el SIGTERM a las ~20:45:00 UTC, el mismo segundo del slot
:45 de `git_sync_flows` y `tiktok_bulky_labels_pipeline` (ambos cada 15 min):

- Las dos ejecuciones nacieron a las 20:45:01 (CREATED → RUNNING en 5 ms) y Kestra se detuvo a las
  20:45:42. `git_sync_flows` quedo con `backup_financial` en `SUBMITTED` y 0 intentos; tiktok con
  `working_env_tiktok` `RUNNING` y 1 intento, sin worker. Es el cuadro del 25-nov: la tarea se mando a
  la cola, Kestra murio antes de que un worker la tomara y con `workerTaskRestartStrategy: NEVER` no
  se reenvia.
- Al subir Kestra (21:15) **no las retomo**: siguieron `RUNNING` 45+ min, con su trigger
  `locked: true` y su contador de concurrencia en 1. `git_sync_flows` y las guias bulky de TikTok no
  volvieron a correr. Esto refuta lo que estaba "sin validar": **contestar NO sirve cuando el trabajo ya
  termino, pero no para las ejecuciones que nacen en el SIGTERM.**
- La configuracion del compose estaba bien (`terminationGracePeriod: 4h`, `stop_grace_period: 4h`) y el
  script corria en `tmux`: la causa fue el cruce con el cron, no la configuracion.
- Ademas, `amz_billing_payments_flow` del slot de las 21:00 UTC **si se recupero**: arranco a las
  21:16:05, justo al subir Kestra. Es decir, "los crons perdidos se saltan" no siempre se cumple.

Cambios en el script a raiz de esto: `espera_fuera_de_slot` (no manda el SIGTERM a menos de 60 s de un
slot :00/:15/:30/:45 UTC) y el paso 6 (tras subir Kestra compara el estado de las ejecuciones que
quedaron vivas; las que siguen sin cambios tras `VERIFICAR_SEG` segundos, por defecto 180, se listan
como huerfanas probables y el script termina con codigo 3).

Lecciones: el trigger guarda su estado (`evaluatedAt`, `nextEvaluationDate`, `locked`,
`executionId`) y lo continua al desbloquearlo, sin importar `recoverMissedSchedules`; y el bloque
`errors` solo avisa de fallos, no de ejecuciones que nunca arrancan.

## Scripts

| Script | Hace |
|---|---|
| `safe_restart_kestra.sh [--dry-run] [--max-min N] [ID ...]` | **Drena**: SIGTERM + espera a que terminen las ejecuciones (no mata nada), candado de contenedores de tarea, cierra huerfanas y recrea Kestra con el `.env` nuevo |
| `fix_execution.sh --ya-detenido ID ...` | Solo el SQL que cierra huerfanas como KILLED (Kestra debe estar detenido) y **lista los triggers ligados** a esas ejecuciones. Sin el flag delega en `safe_restart_kestra.sh` |

Reinicio por `.env` (sin huerfanas):

```bash
~/kestra-ops/safe_restart_kestra.sh --dry-run     # ver que esta activo
~/kestra-ops/safe_restart_kestra.sh               # drenar y recrear
```

Con una ejecucion huerfana: `~/kestra-ops/safe_restart_kestra.sh <EXECUTION_ID>`. Despues, si el
script lista triggers ligados, ver "Trigger bloqueado" abajo.

**Ventana de slot de cron:** tras confirmar con `SI`, el script espera (hasta ~2 min) si la hora UTC esta a
menos de 60 s de un :00/:15/:30/:45, para no cruzar el SIGTERM con el scheduler (caso 9-dic).

**Verificacion posterior (paso 6):** tras subir Kestra espera `VERIFICAR_SEG` s (default 180; `0` la
omite) y compara el estado de las ejecuciones que quedaron vivas antes de recrear. Si alguna sigue sin
cambios la lista como huerfana probable y termina con codigo 3. Orden para limpiarlas: Delete del
trigger en la UI (Administracion > Triggers) y luego `safe_restart_kestra.sh <ID ...>` (cierra la
ejecucion con Kestra detenido y, al subir, registra el trigger de nuevo).

**Costo del drenado:** mientras dura, no arranca ningun flujo (guias, ETL, facturacion...). Los crons
que caigan en ese lapso **se saltan**, no se recuperan al volver (validado el 30-nov-2026 con
`test_drenado_cron`: no hubo ticks durante la espera y al subir Kestra solo corrio el del momento).
Elegir el momento: la ventana mas tranquila de los flujos financieros (los que escriben en Odoo) fue
09:15–12:00 CDMX (0 de 7 dias con actividad), luego 21:15–23:00; con las guias incluidas nunca hay
hueco (corren cada ~15 min). Evitar arrancarlo con `ml_payments_flow` / `amz_billing_payments_flow`
corriendo (medianas de 100 y 43 min; maximos de 127 y 105).

**Candado de contenedores:** tras detener Kestra no debe quedar ningun contenedor de tarea vivo. El
script ignora por defecto `prom/prometheus` (monitoreo del host); para ignorar otros, agregar una
regex por linea (compara contra "nombre imagen") en `~/kestra-ops/ignorar_contenedores.txt` o usar la
variable `IGNORAR_CONTENEDORES`. Si despues de ~5 min siguen contenedores no ignorados, **pregunta**
(SI = ignorarlos y seguir; otra cosa = abortar con Kestra detenido) en lugar de abortar a ciegas.

**Ejecuciones "vivas" tras el drenado (validado el 30-nov-2026):**
- Durante el drenado el worker **termina los scripts en curso** (un flujo de scripts, es decir, con
  `WorkingDirectory`, completa todas sus tareas hijas: guias, ETL), pero el executor ya no cierra la
  ejecucion: queda `RUNNING` en la base aunque su trabajo ya termino.
- Las tareas de primer nivel **siguientes no se crean** (en `test_drenado`, `tarea_2` nunca nacio), y
  las ejecuciones que arrancaron justo en el SIGTERM nunca iniciaron su primera tarea.
- Contestar `SI` a "Cerrarlas como KILLED?" las marca KILLED (el trabajo ya hecho no se pierde) pero
  **deja BLOQUEADO el trigger de cada flujo**: despues hay que desbloquearlos (ver "Trigger
  bloqueado") o esos flujos no vuelven a correr solos.
- **Contestar `no` (RECOMENDADO) deja que Kestra las retome al subir** (validado el 1-dic-2026 con
  `coffee_etl_live`): la ejecucion que habia quedado `RUNNING` con el script ya terminado se cerro
  sola en **SUCCESS** al arrancar Kestra (17:22:58 UTC, con todas sus tareas en SUCCESS), sin KILLED y
  sin bloquear su trigger; y la ejecucion que esperaba en cola detras de ella paso a `RUNNING` en ese
  mismo instante y trabajo normal. Se ven asi: una ejecucion "viva" nueva puede mostrar en la columna
  de minutos del `--dry-run` el tiempo desde que se CREO (incluye la cola), no desde que empezo.
- **Refutado el 9-dic-2026:** las ejecuciones cuya primera tarea nunca inicio (las que nacen justo en
  el SIGTERM) NO se retoman al subir Kestra: quedan `RUNNING` con el trigger bloqueado (ver "Que paso
  el 9-dic"). El script ahora evita ese cruce y avisa si ocurre.
- **Sin validar:** el mismo comportamiento para flujos con varias tareas de primer nivel (como
  `test_drenado` con su `tarea_2`). Si al subir Kestra una ejecucion lleva mucho mas de su duracion normal sin avanzar, es
  huerfana: se cierra con `safe_restart_kestra.sh <ID>`.

## Configuracion requerida en el servidor

Hacen falta **las dos** (en el `docker-compose.yml`):

```yaml
  kestra:
    stop_grace_period: 4h                 # Docker espera 4 h antes del SIGKILL
    environment:
      KESTRA_CONFIGURATION: |
        kestra:
          server:
            workerTaskRestartStrategy: NEVER
            terminationGracePeriod: 4h    # Kestra espera 4 h a las tareas (default: 5 min)
```

Sin `terminationGracePeriod`, Docker esperaria 4 h pero Kestra se apagaria solo a los 5 min y
mataria lo que siga corriendo. Verificar: `docker inspect kestra --format '{{.HostConfig.StopTimeout}}'`
debe dar `14400` (solo cubre la parte de Docker; la de Kestra se valida con la prueba).

## Prueba de sandbox

**Validado el 30-nov-2026:**
- El scheduler se detiene con SIGTERM: no arranco ninguna ejecucion durante la espera.
- Con `terminationGracePeriod: 4h` Kestra **espero mas de 5 min**: `master_txns_live` termino a los 10
  min y `coffee_etl_live` a los 15 min del SIGTERM, y `test_drenado` (`sleep 420`) completo su
  `tarea_1` en 7 min 1 s.
- Al volver, los crons perdidos se saltan y los triggers se registran de nuevo sin repetir slots.
  (9-dic: `amz_billing_payments_flow` del slot de las 21:00 UTC si se recupero a las 21:16, al subir
  Kestra; no es una regla fiable.)

- Contestar `no` a "Cerrarlas como KILLED?" y dejar que Kestra retome la ejecucion al subir (1-dic,
  `coffee_etl_live`, ver arriba).

**Sin validar:** que una ejecucion con tareas de primer nivel pendientes (como `test_drenado` antes de
`tarea_2`) avance al subir Kestra. Para probarlo, repetir `test_drenado` (sleep 420 + `tarea_2`),
correr `safe_restart_kestra.sh`, contestar que **no** y, con Kestra arriba, ver si `tarea_2` corre.
Al terminar, borrar los flujos de sandbox.

Para ver desde otra sesion SSH (la UI cae durante la espera) que el cron no arranca nada:
`docker compose exec -T postgres psql -U kestra -d kestra -c "SELECT value#>>'{state,startDate}',
value#>>'{state,current}' FROM executions WHERE value->>'flowId'='test_drenado_cron' ORDER BY 1 DESC
LIMIT 15;"`

## Trigger bloqueado

Detectar (lectura, desde el navegador logueado en Kestra):

```
/api/v1/triggers/search?size=200      -> buscar state.locked == true con executionId viejo
```

o en la UI: Administracion > Triggers. Un trigger bloqueado cuya ejecucion ya termino (o no existe)
deja a su flujo sin correr.

Arreglar: fila del trigger > Actions > **Delete** (borra solo el estado del trigger, no el flujo).
*Unlock* libera el lock pero conserva `nextEvaluationDate` y **repite los slots perdidos aunque el
flujo tenga `recoverMissedSchedules: NONE`** (30-nov: `git_sync_flows` repitio 22:45 y 23:00;
`test_drenado_cron`, ~20 ticks). Con poco tiempo perdido es inofensivo; con dias de atraso no: en ese
caso apagar el switch del trigger apenas empiece, o preferir Delete + reinicio.

**OJO (observado el 30-nov-2026): tras Delete el scheduler NO recrea el estado por si solo.** El
flujo queda sin trigger y no corre (solo a mano) hasta que Kestra lo registre de nuevo. **Confirmado:
reiniciar Kestra (safe_restart_kestra.sh) lo registra de nuevo**, sin repetir slots viejos (siguiente
slot futuro). Actualizar el flujo (un cambio en `main` y un sync que lo modifique) no se probo.
Despues del reinicio, verificar que
`/api/v1/triggers/search?filters%5BflowId%5D%5BEQUALS%5D=<flujo>` devuelva el trigger con
`nextEvaluationDate` futuro y que no arranquen ejecuciones con fechas viejas.

## Vigilante (`watchdog_ejecuciones_atoradas`)

Flujo en `flows/wonderbrands/system/`, **apagado** por defecto. Avisa por Slack si `git_sync_flows`
no ha empezado ninguna ejecucion en 60 min o si hay ejecuciones vivas con mas de 6 h.

API de Kestra v2.0: `namespace=`, `flowId=`, `state=` y `endDate=` se **ignoran**; se usa
`filters[campo][OPERADOR]` con los corchetes codificados (`%5B` `%5D`). Validado en el servidor
(30-nov): `filters[state][IN]=RUNNING,KILLING,CREATED` + `filters[startDate][LESS_THAN]=…` devuelve
las vivas; `filters[flowId][EQUALS]` + `filters[startDate][GREATER_THAN]` devuelve el historial.

El `body` de la respuesta de `Request` llega como **texto JSON**, no como objeto:
`outputs.x.body.total` falla ("Unable to find total" / "Could not perform equals comparison", fallo
real del 30-nov). Se parsea con `fromJson(outputs.x.body).total`; la condicion, el `if/else` y el
bucle del mensaje de Slack se verificaron en el sandbox con la misma consulta.

Para encenderlo:

1. Los secrets `KESTRA_API_USER` / `KESTRA_API_PASS` ya deben estar en el `.env` (base64, `-w 0`).
2. Ejecutarlo **a mano** una vez (Execute). Debe terminar en SUCCESS sin alerta si el sync esta sano
   (autenticacion y URL ya probadas: los dos `Request` dan 200). Si falla, ver los logs de la
   ejecucion: el mensaje dice que tarea y que expresion.
3. Quitar `disabled: true` del trigger por PR.
