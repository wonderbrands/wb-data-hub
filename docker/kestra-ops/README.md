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
   el switch. Por eso `git_sync_flows` lleva ahora `recoverMissedSchedules: NONE` en el propio trigger.

Lecciones: el trigger guarda su estado (`evaluatedAt`, `nextEvaluationDate`, `locked`,
`executionId`) y lo continua al volver; la config global de recuperacion no es de fiar; y el bloque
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

**Ejecuciones "vivas" tras el drenado:** es normal que queden en la base los flujos de varias tareas
que estaban entre tareas; se reanudan al subir. Solo se cierran (`SI`) si son huerfanas.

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

## Prueba de sandbox (obligatoria antes de usar con facturacion)

**Ya validado el 30-nov-2026** (primer reinicio, con la config vieja de 5 min): el scheduler se
detiene con SIGTERM (no arranco nada durante la espera), Kestra espero sus 5 min (305 s) y al volver
registro de nuevo los triggers sin repetir slots viejos. **Pendiente de validar:** que con
`terminationGracePeriod: 4h` cargado Kestra espere mas de 5 min y que una ejecucion con tarea de
>5 min termine bien y su siguiente tarea corra tras el reinicio.

La tarea debe durar **mas de 5 min** para detectar un `terminationGracePeriod` mal cargado.

1. En `wonderbrands.sandbox` deben existir `test_drenado` (tarea 1 `sleep 420` en Docker y tarea 2
   `echo tarea_2_corrio`) y `test_drenado_cron` (Log cada 2 min).
2. Ejecutar `test_drenado` (Execute) y, dentro de `tmux`, `safe_restart_kestra.sh`; escribir `SI`.
3. Durante la espera, en otra sesion SSH (la UI cae), ver que `test_drenado_cron` no arranque
   ejecuciones nuevas: `SELECT value#>>'{state,startDate}', value#>>'{state,current}' FROM executions
   WHERE value->>'flowId'='test_drenado_cron' ORDER BY 1 DESC LIMIT 15;` (via `docker compose exec -T
   postgres psql -U kestra -d kestra -c ...`).
4. Esperado: el script espera ~7 min (no 5); `test_drenado` termina en SUCCESS con duracion >= 7 min
   y `tarea_2` corre; el cron no tiene ticks entre el `SI` y el reinicio.
5. Si algo falla, no usar el script con flujos de Odoo. Al terminar, borrar los flujos de sandbox.

## Trigger bloqueado

Detectar (lectura, desde el navegador logueado en Kestra):

```
/api/v1/triggers/search?size=200      -> buscar state.locked == true con executionId viejo
```

o en la UI: Administracion > Triggers. Un trigger bloqueado cuya ejecucion ya termino (o no existe)
deja a su flujo sin correr.

Arreglar: fila del trigger > Actions > **Delete** (borra solo el estado del trigger, no el flujo).
*Unlock* libera el lock pero conserva `nextEvaluationDate` y repite los slots perdidos si el trigger
no tiene `recoverMissedSchedules: NONE`.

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
