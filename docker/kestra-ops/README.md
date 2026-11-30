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
que caigan en ese lapso **o se saltan o se recuperan al volver**, segun `recoverMissedSchedules` de
cada trigger; **no esta validado cual de las dos** (la prueba de sandbox lo aclara). Elegir el
momento: evitar arrancarlo justo antes de las corridas de Amazon (02:30 y 15:00 CDMX) o con
`ml_payments_flow` / `amz_billing_payments_flow` recien lanzados (hasta 168 y 113 min).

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

La tarea debe durar **mas de 5 min** para que la prueba detecte un `terminationGracePeriod` faltante.

1. En `wonderbrands.sandbox`: `test_drenado` con tarea 1 `sleep 420` (Shell Commands, Docker) y
   tarea 2 `echo ok`; y `test_drenado_cron` (Log cada 2 min, `recoverMissedSchedules` sin definir).
2. Lanzar `test_drenado` y correr `safe_restart_kestra.sh` dentro de `tmux`.
3. Esperado:
   - el script espera ~7 min (no 5); la tarea 1 termina sola;
   - mientras espera, **no aparecen ejecuciones nuevas** de `test_drenado_cron`;
   - al levantar Kestra, `test_drenado` termina en SUCCESS y **la tarea 2 si corre**.
4. Anotar que pasa con los ticks perdidos de `test_drenado_cron` al volver (ninguno / ráfaga /
   solo el ultimo) y ajustar la seccion "Costo del drenado".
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
flujo queda sin trigger y no corre (solo a mano) hasta que Kestra lo registre de nuevo, lo que ocurre
al **reiniciar Kestra** (safe_restart_kestra.sh) o al **actualizar el flujo** (un cambio en `main` y un
sync que lo modifique). Despues de cualquiera de las dos, verificar que
`/api/v1/triggers/search?filters%5BflowId%5D%5BEQUALS%5D=<flujo>` devuelva el trigger con
`nextEvaluationDate` futuro y que no arranquen ejecuciones con fechas viejas.

## Vigilante (`watchdog_ejecuciones_atoradas`)

Flujo en `flows/wonderbrands/system/`, **apagado** por defecto. Avisa por Slack si `git_sync_flows`
no ha empezado ninguna ejecucion en 60 min o si hay ejecuciones vivas con mas de 6 h.

API de Kestra v2.0: `namespace=`, `flowId=`, `state=` y `endDate=` se **ignoran**; se usa
`filters[campo][OPERADOR]` con los corchetes codificados (`%5B` `%5D`). Validado en el servidor
(30-nov): `filters[state][IN]=RUNNING,KILLING,CREATED` + `filters[startDate][LESS_THAN]=…` devuelve
las vivas; `filters[flowId][EQUALS]` + `filters[startDate][GREATER_THAN]` devuelve el historial.

Para encenderlo:

1. Los secrets `KESTRA_API_USER` / `KESTRA_API_PASS` ya deben estar en el `.env` (base64, `-w 0`).
2. Ejecutarlo **a mano** una vez (Execute). Debe terminar en SUCCESS sin alerta si el sync esta sano;
   si falla en `vida_sync`/`atoradas`, revisar secrets y `variables.api`.
3. Quitar `disabled: true` del trigger por PR.
