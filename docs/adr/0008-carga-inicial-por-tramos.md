# ADR 0008 · Carga inicial por tramos

**Estado:** Propuesto — pendiente de H9 y H19–H22 en QAS · **Fecha:** 08.12.2026

## Contexto

El 08.12.2026 se lanzó en QAS la inicialización de delta de ACDOCA (CDS `ZFIACDOCAODP` con CDC, servicio `ZFI_WS_ACDOCA…`, unos 150 M de filas) en una sola petición, sin filtros. Leyó unas 400 000 filas en unos 6 minutos (≈ 1 100 filas/s) y SAP abortó con un dump `ASSERTION_FAILED` en `CL_ODQ_QUEUED_TASK_MANAGER` (`BC-BW-ODP`), que Gateway devolvió como HTTP 400 «Could not prefetch data via extraction API RODPS_REPL_ODP_PREFETCH». En `ODQMON` quedó una suscripción con una petición y sin unidades.

Aunque SAP no hubiera abortado, una sola petición no sirve para ese volumen:

- a 1 100 filas/s, 150 M filas son unas 38 horas en una petición secuencial (plan 06 §6: un run lee de forma secuencial);
- un corte a mitad no se reanuda: la init falla sin reintento automático (H10) y se repite entera;
- el spool de toda la carga vive en el disco del worker hasta el final (unos 15–40 GB en Parquet para ACDOCA, estimado).

El plan 06 (§6, «Cargas iniciales grandes») ya preveía resolverlo con una init particionada decidida en un ADR. Crear a mano decenas de pipelines con filtros no es una opción para el usuario.

## Decisión

### 1. Qué es

Un pipeline `DELTA` puede hacer su **carga inicial por tramos**. El usuario sigue viendo **un solo pipeline**. La plataforma:

1. abre la suscripción de delta **sin traer datos** y guarda su token de partida (T0);
2. divide la carga completa en **tramos** con filtros sobre un campo (por ejemplo ejercicio y período);
3. ejecuta los tramos como cargas completas independientes, **varios a la vez**, hasta un límite;
4. cuando todos los tramos están cargados, deja correr el delta desde T0.

### 2. Por qué el resultado es correcto

Requisitos: origen con `delta_semantics = after_image` y carga `upsert` por clave (Snowflake o SQL Server).

- Todo cambio posterior a T0 queda en la cola de SAP y lo trae el primer delta.
- Un tramo leído antes de un cambio carga la imagen vieja. El delta, que se aplica **después de todos los tramos**, la sustituye por la nueva.
- Un tramo leído después de un cambio ya trae la imagen nueva. El delta vuelve a aplicar la misma imagen, sin efecto.
- Un borrado posterior a T0 llega en el delta como `D` y marca la fila (`_sx_deleted`), se leyera o no en su tramo.

Por eso, **ningún run `DELTA` del pipeline se ejecuta mientras haya tramos pendientes**: un tramo cargado después de un delta podría volver a escribir una imagen vieja.

Orígenes `additive` o `before_after` (2LIS) quedan fuera. Con ellos, el solape entre tramos y delta suma dos veces.

### 3. Tramos

**Definición.** El usuario elige uno o dos campos filtrables del origen y la plataforma genera la lista de tramos:

| Generador | Ejemplo | Tramos |
|---|---|---|
| Rango numérico con paso | `GJAHR` de 2018 a 2026, paso 1 | 9 tramos, más los de cierre |
| Combinación de dos campos | `GJAHR` 2018–2026 × `POPER` 001–016 | 144 tramos, más los de cierre |
| Lista de valores | `RBUKRS` = 1000, 2000, 3000 | 3 tramos, más el de cierre |

**Completitud.** La unión de los tramos tiene que cubrir todas las filas:

- En rangos, la plataforma añade siempre dos **tramos de cierre**: `campo lt <mínimo>` y `campo gt <máximo>`. Así no se pierden filas fuera del rango previsto.
- En listas de valores, OData de ODP no garantiza `not` ni `ne` en `$filter`. El tramo de cierre de una lista se valida con H19; si no se admite, el generador de listas exige confirmar que la lista es completa, y se compara el total con un `$count` sin filtro si H19 lo permite.
- Los filtros del origen y del pipeline se añaden a todos los tramos con `and`.

**Campo de partición.** Debe ser un campo que no cambie en la vida de la fila (en ACDOCA: `RBUKRS`, `GJAHR`, `POPER`, `RLDNR`). Si cambiara, una fila podría aparecer en dos tramos; con `upsert` no se duplica, y el delta corrige cualquier diferencia posterior a T0. El asistente lo avisa pero no lo bloquea.

**Tamaño.** Objetivo de 2–5 M filas por tramo, a confirmar con H20. Si H19 confirma que `$count` con filtro no lanza la extracción, la vista previa muestra las filas de cada tramo y avisa de los que superan el máximo seguro.

### 4. Flujo y estados

```
backfill: planned ──► opening ──► loading ──► completed
                        │            ├──► paused ──► loading
                        │            └──► failed (tramos fallidos) ──► loading (reintentar fallidos)
                        └──► failed (no se pudo abrir la suscripción)
          cualquiera salvo completed ──► cancelled
```

1. **`opening`.** Run `DELTA_INIT_NO_DATA` (plan 06 §1; existe solo si H9 se confirma). Abre la suscripción con los filtros del pipeline, sin traer filas, y confirma `current_token = T0` en `delta_state`, que pasa a `INITIALIZED`.
2. **`loading`.** El scheduler encola tramos hasta el paralelismo configurado (§6). Cada tramo es un run `BACKFILL`.
3. **`completed`.** Todos los tramos en `succeeded`. Se liberan los runs `DELTA`; el primero trae todo lo cambiado desde T0.

Con `delta_state.status = INITIALIZED` y un backfill en `opening`, `loading`, `paused` o `failed`, la toma de la cola no acepta runs `DELTA` del pipeline. Las programaciones se saltan con el motivo «Carga inicial en curso».

### 5. Modelo de datos

```
backfill                            -- una por pipeline y generación de delta
  id                 uuid PK
  pipeline_id        uuid FK pipeline
  generation         int             -- la de delta_state; una reinicialización crea otra
  status             text            -- planned | opening | loading | paused | completed | failed | cancelled
  partition_spec     jsonb           -- campos, generador, valores; versión del formato
  parallel           int  CHECK 1..16
  anchor_run_id      uuid NULL FK run   -- el DELTA_INIT_NO_DATA
  slices_total, slices_done, slices_failed, rows_loaded   -- desnormalizados para la pantalla
  created_by, created_at, started_at, finished_at
  UNIQUE (pipeline_id, generation)

backfill_slice                      -- un tramo
  id                 uuid PK
  backfill_id        uuid FK backfill
  seq                int             -- orden de ejecución
  label              text            -- «GJAHR 2024 · POPER 003»
  filters            jsonb           -- condiciones del tramo (mismo formato que los filtros del origen)
  status             text            -- pending | queued | running | succeeded | failed | cancelled
  run_id             uuid NULL FK run   -- último run del tramo
  estimated_rows     bigint NULL     -- de $count, si H19 lo permite
  rows_loaded        bigint NULL
  UNIQUE (backfill_id, seq)
```

- `run` añade `backfill_slice_id` (nulo fuera de tramos) y el modo `BACKFILL`.
- Identidad del lote (ADR 0006 §4): tipo `b`, tupla `pipeline_id`, `generation`, `backfill_slice_id`. Repetir un tramo, en el mismo run o en uno nuevo, produce el mismo lote: el destino no duplica.
- Migración Alembic nueva; el estado del pipeline no se guarda dos veces, se deriva del backfill vigente.

### 6. Ejecución y concurrencia

- **Excepción a «un solo run vivo por pipeline»** (plan 08, decisiones del 21.11.2026). Un pipeline puede tener a la vez hasta `parallel` runs `BACKFILL`. Sigue sin poder tener dos runs de otro modo ni un run de otro modo junto a tramos. El índice único parcial pasa a excluir `mode = 'BACKFILL'`, y la toma comprueba el límite del backfill.
- **Los límites existentes siguen valiendo.** Cada tramo cuenta para `sap_system.max_concurrent_runs`, para el grupo de concurrencia y para el pool de workers. El paralelismo real es el menor de todos.
- **Quién encola.** El scheduler, en su ciclo (como las dependencias, plan 08): mantiene `parallel` tramos entre `queued` y `running`, en orden de `seq`. Si un worker cae, el tramo vuelve a la cola por el mecanismo normal (`stale`).
- **Ventanas de exclusión.** No se encolan tramos nuevos dentro de una ventana del pipeline; los que están en curso terminan.
- **Reintentos.** Los de la política del pipeline, por tramo. Un tramo que agota sus intentos queda `failed` y los demás siguen. Al acabar la cola, el backfill queda `failed` si hay tramos fallidos y `completed` si no.
- **Recursos.** Un tramo de 2–5 M filas son unos 0,3–1 GB de spool y unos 30–75 min a 1 100 filas/s. El disco necesario pasa de «toda la tabla» a «`parallel` tramos».

### 7. Carga en el destino

- Los tramos usan `upsert` por clave con su `batch_id`. La tabla de control (`__sx_load_state`) registra cada tramo, así que un tramo ya aplicado no se vuelve a cargar.
- **Destino vacío y campo de partición inmutable** → los tramos usan `append` (inserción por lote, ADR 0006): mucho más rápido que `MERGE` en 150 M filas y sin duplicados, porque los tramos no se solapan. El asistente lo propone solo si la tabla no existe o está vacía al empezar.
- Varios `MERGE` simultáneos sobre la misma tabla se bloquean entre sí (Snowflake los serializa; SQL Server puede dar *deadlocks*). En `upsert`, el paso `load` de los tramos se serializa por tabla de destino con un *advisory lock*. La extracción, que es lo lento, sigue en paralelo.

### 8. Control por el usuario

| Acción | Efecto | Permiso | Auditoría |
|---|---|---|---|
| Iniciar carga por tramos | Crea el backfill y lanza `opening` | `pipeline:run` | `backfill.started` |
| Pausar | No encola tramos nuevos; los que están en curso terminan | `pipeline:run` | `backfill.paused` |
| Reanudar | Vuelve a `loading` | `pipeline:run` | `backfill.resumed` |
| Reintentar tramos fallidos | Pasa los `failed` a `pending` | `pipeline:run` | `backfill.slices_retried` |
| Cancelar | Cancela tramos en cola y en curso; los cargados se quedan en el destino | `pipeline:reset_delta` | `backfill.cancelled` (motivo) |

Cancelar no cierra la suscripción: el pipeline queda `INITIALIZED` con deltas bloqueados hasta reiniciar la carga por tramos o reinicializar (plan 06 §3.6, con el cierre en SAP de siempre).

### 9. API

| Método y ruta | Qué hace |
|---|---|
| `POST /pipelines/{id}/backfill/preview` | Genera los tramos de una especificación sin guardar; con `count: true`, estima filas por tramo (si H19) |
| `POST /pipelines/{id}/backfill` | Inicia la carga por tramos |
| `GET /pipelines/{id}/backfill` | Estado, progreso, filas/s y estimación de fin |
| `GET /pipelines/{id}/backfill/slices` | Tramos con estado, filas y run; paginado y filtrable por estado |
| `POST /pipelines/{id}/backfill/pause`, `/resume`, `/retry-failed`, `/cancel` | Acciones del §8 |

Todas las de escritura con `require_permission` y `audited(...)`; acciones nuevas en el catálogo de auditoría. Errores en Problem Details: `SX-BACKFILL-ACTIVE`, `SX-BACKFILL-NOT-SUPPORTED` (origen aditivo, destino CSV, H9 no disponible), `SX-BACKFILL-INCOMPLETE-COVER`.

### 10. Pantallas

- **Asistente de pipeline, paso «Carga inicial»:** «De una vez» o «Por tramos». Por tramos: campo o campos, generador, paralelismo (por defecto 2, con el límite del sistema SAP a la vista) y vista previa de los tramos con filas estimadas.
- **Ficha del pipeline, pestaña «Carga inicial»:** barra de progreso (tramos y filas), ritmo, estimación de fin, tabla de tramos con su estado y enlace a su run, y las acciones del §8.
- **Panel (plan 09):** un backfill en curso cuenta como una actividad, no como N runs sueltos. Alertas nuevas: «Tramo fallido» y «Carga inicial detenida» (sin progreso en X horas).

### 11. Alcance de la primera versión

- Pipelines `DELTA` con origen `after_image` y destino Snowflake o SQL Server.
- Fuera: pipelines `FULL` con `replace` (necesitan cargar todos los tramos en una tabla aparte y cambiarla al final), orígenes aditivos y CSV.
- Fuera: partir tramos sobre la marcha según su tamaño real.

## Qué depende del spike (QAS)

| # | Hipótesis | Cómo se valida | Si falla |
|---|---|---|---|
| H9 | Existe una init **sin datos** vía OData (ya en el ADR 0002) | Init con `odata.track-changes` y `$top=0`; `ODQMON` muestra la suscripción sin unidades; un cambio posterior llega en el primer delta | Ver «Alternativa si H9 falla» |
| H19 | `$count` con `$filter` sobre la CDS devuelve el número exacto sin lanzar la extracción, y `$filter` admite los operadores de los tramos de cierre | Tiempos y `ODQMON` con `$count` por tramo; operadores `lt`, `gt`, `ne`, `not` | Sin estimación de filas: el usuario fija el tamaño a ojo; listas sin tramo de cierre |
| H20 | Tamaño máximo de tramo sin el dump `ASSERTION_FAILED` de `CL_ODQ_QUEUED_TASK_MANAGER` | Tramos de 1, 2, 5 y 10 M filas de ACDOCA; `ST22` y `ODQMON` | Tramos más pequeños; nota de SAP para el dump (`BC-BW-ODP`) |
| H21 | Lecturas `FULL` en paralelo sobre el mismo servicio y usuario conviven entre sí y con la suscripción abierta en T0 | 2–4 tramos simultáneos con la suscripción ya abierta; `ODQMON`; después, un delta trae los cambios hechos durante los tramos | Paralelismo 1; si las lecturas tocan la suscripción, rediseñar |
| H22 | Filas por segundo por tramo con distintos `page_size` y columnas | Mismo tramo con 5 000, 20 000 y 50 000 filas por página | Ajustar los valores por defecto del asistente |

### Alternativa si H9 falla

Sin init sin datos, la suscripción tiene que traer datos al abrirse. Variante:

- **Tramos históricos `FULL`** para los periodos cerrados (por ejemplo, ejercicios anteriores al actual).
- **`DELTA_INIT` con filtro** solo sobre el periodo abierto (ejercicio actual), que es pequeño.

Coste: los cambios en periodos cerrados (compensaciones de partidas antiguas, por ejemplo `AUGBL`) no llegan por delta. Se mitiga con una recarga periódica de los tramos históricos (por ejemplo mensual). Es una decisión del cliente: se le explica antes de activarla.

## Alternativas descartadas

- **Una sola init más rápida** (páginas mayores, menos columnas). Ayuda, pero sigue siendo una petición de horas que se repite entera ante cualquier corte.
- **Init reanudable desde el spool.** Una petición ODQ no se puede retomar a mitad (H10); el spool solo evita volver a SAP si lo que falla es la carga.
- **N pipelines con filtros creados por el usuario.** Funciona hoy, pero obliga a gestionar decenas de pipelines, no garantiza la completitud y deja el delta sin coordinar.
- **Leer ACDOCA por RFC o directamente de la base de datos.** Fuera del principio de extracción solo por OData (ADR 0002, plan 00 §3).

## Consecuencias

- Una carga de 150 M filas pasa de unas 38 h en una petición a unas 9–10 h con 4 tramos en paralelo al ritmo medido, y un fallo cuesta repetir un tramo, no la carga entera.
- El disco de spool necesario baja a lo que ocupan `parallel` tramos.
- La cola deja de garantizar «un run vivo por pipeline» para los tramos; la regla se mantiene para el resto de modos.
- El destino recibe varias cargas a la vez sobre la misma tabla: `append` o `load` serializado por tabla.
- Aparece un modo de run (`BACKFILL`), un tipo de lote (`b`) y dos tablas; el ADR 0006 se actualiza con notas de implementación cuando se construya.

## Notas de implementación (iteración 5b, 08.12.2026)

Construido contra el mock SAP; falta validar H9 y H19–H22 en QAS.

- **Dominio** (`orchestration/domain/backfill.py`): especificación con 1 o 2 dimensiones (rango con paso y relleno de ceros, o lista de valores), generación de tramos con los de cierre (`lt`/`gt` de cada rango) y límite de 2000 tramos. Un tramo de rango con paso 1 usa `eq`; con paso mayor, `ge`/`le`. Las listas exigen confirmar que están completas (`values_complete`).
- **Modelo**: tablas `backfill` y `backfill_slice`, columna `run.backfill_slice_id`, modos `DELTA_INIT_NO_DATA` y `BACKFILL`, disparador `backfill`, lotes `n` y `b` (migración `0014_backfill`). El índice `uq_run_pipeline_live` excluye `BACKFILL`; `uq_backfill_pipeline_open` permite una sola carga abierta por pipeline.
- **Conector**: `read_delta_init_no_data` pide `$top=0` con `odata.track-changes` y descarta cualquier fila que devuelva SAP, siguiendo las páginas hasta el token.
- **Motor**: la suscripción sin datos pasa por el ciclo normal (spool vacío, tabla de control con el token) y fija `backfill.generation` al tomarse. Cada tramo lee con los filtros del pipeline más los del tramo, carga en `append` si la estrategia es de inserción directa y, en `upsert`, serializa la carga por tabla con un `pg_advisory_lock` de sesión.
- **Retención de deltas**: un predicado SQL común (`BACKFILL_BLOCKS` en `queue.py`) lo aplican la toma de la cola, `enqueue_run`, el «Ejecutar ahora» (`SX-BACKFILL-ACTIVE`) y el scheduler (omisión con motivo `backfill`). Retiene mientras la carga está planificada o abriendo, y mientras no esté completada con el delta `INITIALIZED` en su generación.
- **Driver** (`backfill_driver.py`, en cada ciclo del scheduler): pasa de `opening` a `loading` al terminar la suscripción, sincroniza los tramos con sus runs, encola hasta el paralelismo respetando las ventanas de exclusión del pipeline y cierra la carga como `completed` o `failed`.
- **Reinicializar el delta** cancela la carga abierta del pipeline.
- **API**: `preview`, alta, consulta, tramos paginados, `pause`, `resume`, `retry-failed` y `cancel` bajo `/pipelines/{id}/backfill`, con auditoría `backfill.*`.
- **Pantalla**: pestaña «Carga inicial» en la ficha de los pipelines delta: formulario con vista previa de tramos, progreso (tramos, filas, ritmo, fin estimado), acciones y tabla de tramos.
- **Pendiente**: comprobar que el destino está vacío antes de proponer `append`; estimación de filas por tramo con `$count` (H19); alertas «Tramo fallido» y «Carga inicial detenida»; H19–H22 en el script del spike.

## Plan de implementación

1. **Spike en QAS:** H9 y H19–H22 sobre ACDOCA, con la suscripción del 08.12.2026 limpia en `ODQMON`. `spike_odp.py` ya cubre H9 (`$top=0` con `odata.track-changes`); hay que añadirle H19–H22 (`$count` por tramo, tramos de tamaño creciente, lecturas simultáneas y tamaños de página) antes de la sesión.
2. **Motor:** `DELTA_INIT_NO_DATA` en el conector y el motor; modo `BACKFILL` y lote `b`; filtros por tramo en `read_full`.
3. **Orquestación:** tablas y migración; toma de la cola con la excepción del §6 y el bloqueo de deltas; driver del scheduler; acciones y API.
4. **Destino:** `append` por tramo y `load` serializado por tabla en `upsert`.
5. **Mock SAP:** init sin datos, `$count` con filtro y un servicio grande para pruebas de tramos.
6. **Pantallas:** paso del asistente y pestaña de la ficha; alertas del plan 09.
7. **Pruebas:** completitud de los tramos generados; delta bloqueado durante la carga; cambio y borrado durante la carga que el primer delta corrige; caída de un worker a mitad de un tramo; reintento de tramos fallidos; E2E del flujo con el mock.
