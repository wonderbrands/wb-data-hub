# Kestra ops: reinicio seguro y ejecuciones atoradas

Scripts para correr **en la EC2** (`~/kestra-ops/`). Viven aqui solo para versionarlos.

> **Estado: NO PROBADO.** Se escribieron sin acceso al servidor. Antes de usarlos con facturacion,
> validar con la prueba de sandbox de abajo.

## Que problema resuelven

- `docker compose stop/up -d/restart` esperan 10 s y luego hacen SIGKILL. Con
  `workerTaskRestartStrategy: NEVER` una tarea cortada a medias **no se reenvia**: queda
  `SUBMITTED`/`RUNNING` para siempre, ocupa el slot de `concurrency` y las corridas siguientes
  se cancelan en silencio (caso `git_sync_flows`, 25 al 30-nov-2026).
- Reiniciar Kestra para cargar tokens nuevos del `.env` obliga a hacerlo con flujos corriendo.

## Scripts

| Script | Hace |
|---|---|
| `safe_restart_kestra.sh [--dry-run] [--max-min N] [ID ...]` | **Drena**: SIGTERM + espera a que terminen las ejecuciones (no mata nada), candado de contenedores de tarea, cierra huerfanas y recrea Kestra con el `.env` nuevo |
| `fix_execution.sh --ya-detenido ID ...` | Solo el SQL que cierra huerfanas como KILLED (Kestra debe estar detenido). Sin el flag delega en `safe_restart_kestra.sh` |

Reinicio por `.env` (sin huerfanas):

```bash
~/kestra-ops/safe_restart_kestra.sh --dry-run     # ver que esta activo
~/kestra-ops/safe_restart_kestra.sh               # drenar y recrear
```

Con una ejecucion huerfana: `~/kestra-ops/safe_restart_kestra.sh <EXECUTION_ID>`.

**Costo del drenado:** mientras dura, no arranca ningun flujo (guias, ETL, facturacion...). Los crons
que caigan en ese lapso **se saltan**. Elegir el momento: evitar arrancarlo justo antes de las
corridas de Amazon (02:30 y 15:00 CDMX) o con `ml_payments_flow` / `amz_billing_payments_flow`
recien lanzados (hasta 168 y 113 min).

## Configuracion requerida en el servidor

En el `docker-compose.yml` del servicio `kestra`:

```yaml
    stop_grace_period: 4h
```

En la configuracion de Kestra (verificar el nombre exacto en la doc de v2.0.3):

```yaml
kestra:
  server:
    terminationGracePeriod: 4h
```

Sin esto, Docker o Kestra matan lo que siga vivo a los 10 s / 5 min.

## Prueba de sandbox (obligatoria antes de usar con facturacion)

1. En `wonderbrands.sandbox` crear un flujo con tarea 1 `sleep 240` (Shell Commands) y tarea 2 `echo ok`.
2. Lanzarlo y correr `safe_restart_kestra.sh`.
3. Esperado: el script espera ~4 min; no arranca ningun flujo nuevo durante la espera; al levantar
   Kestra la ejecucion termina en SUCCESS y **la tarea 2 si corre**.
4. Si algo de eso falla, no usar el script con flujos de Odoo.

## Vigilante (`watchdog_ejecuciones_atoradas`)

Flujo en `flows/wonderbrands/system/`, **apagado** por defecto. Para encenderlo:

1. Agregar `SECRET_KESTRA_API_USER` y `SECRET_KESTRA_API_PASS` (base64, `-w 0`) al `.env`
   (requiere recrear Kestra: usar `safe_restart_kestra.sh`).
2. Validar el filtro de la API **antes de encenderlo** (con la ejecucion atorada todavia viva debe
   devolver `total >= 1`; si devuelve 0 el filtro `endDate` no es por fecha de inicio y el vigilante
   nunca avisaria):

```bash
curl -s -u "USER:PASS" "http://localhost:8080/api/v1/executions/search?namespace=wonderbrands.system&flowId=git_sync_flows&state=RUNNING&state=KILLING&state=CREATED&endDate=$(date -u -d '-2 hours' +%Y-%m-%dT%H:%M:%SZ)&size=5" | head -c 600
```

   Si la ruta no responde, probar `/api/v1/main/executions/search` y ajustar `variables.api`.
3. Ejecutarlo a mano una vez; si todo bien, quitar `disabled: true` del trigger por PR.

Umbrales: `git_sync_flows` > 2 h (el maximo visto fue 101 min por cola de workers) y cualquier
flujo > 6 h (maximo legitimo visto: 168 min).
