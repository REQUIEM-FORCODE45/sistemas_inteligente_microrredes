# Roadmap futuro — Sprint 2 (Copiloto) y Sprint 3 (Producción y resiliencia), revisado contra el repo (2026-12-11)

> **Origen:** dos especificaciones externas (`sprint_2_especificacion_agente_copiloto.md` y `sprint_3_especificacion_produccion_resiliencia.md`), **no versionadas**; sus detalles útiles quedan en el Anexo. Las redactó alguien sin contexto de las carpetas: **la intención es buena, pero las rutas, los nombres y varios parámetros no coinciden con el repositorio**.
> **Este documento:** conserva cada idea, anota los errores encontrados al contrastarla con el código real y la reescribe sobre la estructura existente.
> **Estado:** *futuro*. Nada implementado. Las marcas 🔒 señalan lo que **requiere aprobación y evaluación del autor** antes de tocar código.
> **Relacionados:** [`PLAN_CORRECCION_AUDITORIA_2026-12.md`](PLAN_CORRECCION_AUDITORIA_2026-12.md) y [`PLAN_CORRECCION_TECNICA_PREDICCION_OPTIMIZACION_2026-12.md`](PLAN_CORRECCION_TECNICA_PREDICCION_OPTIMIZACION_2026-12.md). Varias tareas dependen de puntos de esos planes; se indican como *Depende de*.

---

## 0. Errores transversales de las dos especificaciones

| # | Lo que dicen las specs | Lo que hay en el repo | Consecuencia / regla para implementar |
|---|------------------------|------------------------|---------------------------------------|
| X1 | Backend en **TypeScript** bajo `Backend/src/...` (`*.ts`, `MODIFICAR sigeCopilotGraph.ts`, `mpcEventBus.ts`) | Backend **JavaScript CommonJS**, sin `Backend/src/` ni `tsconfig`. El agente vive en `Backend/services/agent/` (`agentGraph.js`, `graphState.js`, `nodes/*.js`) | Los "MODIFICAR" apuntan a archivos inexistentes. Implementar en JS dentro de `Backend/services/...` (o decidir una migración a TS como tarea aparte 🔒) |
| X2 | Frontend con `src/store/slices/*.ts` y `src/components/Copilot/*.tsx` | Frontend **JSX**. El store está en `src/Authentication/store/store.js` y los slices en `src/Dashboard/store/<dominio>/` | Crear `src/Dashboard/store/copilot/copilotSlice.js` y registrarlo en `store.js` |
| X3 | `config/sites/pasto_narino.yaml` en la raíz (CREAR) | **Ya existe** `optimization/config/sites/pasto_narino.yaml` con su cargador `optimization/config/loader.py` (`load_site`, `lru_cache`) | No duplicar. Extender el YAML existente (ver S3-1) |
| X4 | Módulos en `optimization/mpc/` y `optimization/mlops/` | El solver vive en `optimization/solver/` (`model_builder.py`, `solvers.py`, `run_once.py`). El monitoreo, en `optimization/monitoring/` (`drift.py`, `calibration_lifecycle.py`) | Ubicar el código nuevo en esas carpetas |
| X5 | `tests/` en la raíz | Pruebas Python en `optimization/tests/` (30) y backend en `Backend/tests/` (1). No hay pruebas de frontend | Respetar esas carpetas |
| X6 | Nombres del modelo Pyomo `P_ch`, `P_dis`, `P_grid`, `P_solar`, `P_load`, `C_var_grid`, `SOC_min`, `P_grid_max`; escenarios `"P10"`, `"P50"` | Variables reales: `P_charge`, `P_discharge`, `P_import`/`P_export` (E2), `P_diesel`, `U_diesel`, `ENS`, `CURT`, `Z`, `SOC`, `TERM_DEV_POS`. Escenarios **`Soleado`/`Nublado`/`Lluvia`** (P90/P50/P10) | El código de ejemplo del Sprint 2 **no corre**. Hay que reescribirlo sobre los nombres reales |
| X7 | Moneda en **USD** (tarifas, combustible) | Todo el modelo y los experimentos usan **COP** (ToU 45/80/140 COP/kWh; combustible `fuel.price_cop_per_l` del YAML) | Mantener COP como unidad interna. Usar USD solo como conversión de presentación, si se quiere |
| X8 | Enlaces `google.com/search?q=https://...` y cuadernos de Gemini | Enlaces envueltos o privados, no verificables | No citarlos en la tesis ni en el código. Citar fuentes primarias |
| X9 | Invariantes físicas fijas en el código (`SoC ∈ [0.20, 0.95]`, rampa 25 kW/h) | El Sprint 3 prohíbe constantes del sitio en código, y el YAML real dice `soc_min: 0.10` | Las *guardrails* deben leer los límites del **sitio/diagrama**, no constantes |

---

## Sprint 3 — Blindaje para producción

### [ ] S3-1. Configuración declarativa del sitio (*site-agnostic*)
- **Idea que se conserva:** un único YAML versionado por sitio, validado al arrancar (*fail-fast*), sin constantes del emplazamiento en el código.
- **Errores de la spec:**
  - Crea un YAML nuevo en la raíz cuando ya existe uno (X3).
  - Varios valores contradicen al YAML real o son incorrectos:

    | Campo | Spec | YAML real / realidad |
    |-------|------|----------------------|
    | `tilt_deg` | 10,0 | 2,0 |
    | `soc_min` | 0,20 | 0,10 |
    | `soc_initial_default` | 0,65 | 0,30 |
    | `temp_coeff` | −0,004 | −0,0038 (−0,38 %/°C) |
    | Combustible | **0,025 USD/L** (≈ 100 COP/L) | **2 782 COP/L** (CREG, oct-2026) → la spec lo subestima **~28 veces** y haría el diésel casi gratis |
    | Tópicos MQTT | `sites/pasto_narino/devices/+/telemetry` | `DataSensor/+` (`mqttService.js:33`) |

  - Las colecciones `pasto_solar_pv` / `pasto_load` / `pasto_bess` solo aparecen en `optimization/experiments/` (`config.py:31-36`, `data_loader.py:121`). No están "dispersas en la lógica de negocio", aunque sí deben pasar al YAML.
- **Versión corregida:**
  - Extender `optimization/config/sites/pasto_narino.yaml` con los bloques `persistence`, `mpc` (intervalo, horizonte, solver, `time_limit`, penalización ENS) y `tariffs` (ToU en COP, hoy en `experiments/config.py:86-92`).
  - Validar `loader.py` con **Pydantic v2** y crear un cargador JS en `Backend/config/siteConfig.js` validado con **Zod**.
  - Mover los tópicos y colecciones del código al YAML. El cambio de esquema de tópicos (`DataSensor/+` → jerárquico) es 🔒: rompe los dispositivos existentes, así que debe ser compatible con ambos durante una transición.
- **Depende de:** O5 (capacidad PV del diagrama) y TR1/TR2 (perfil de sensor y diagrama en servidor): el YAML describe el **sitio** y el diagrama describe la **topología**. Hay que definir cuál manda en cada campo 🔒.
- **Verificación:** cambiar `SITE_ID` carga otro YAML; una clave faltante aborta el arranque con un error que nombra la clave; `grep -rn "1.2136\|pasto_" Backend optimization/solver optimization/prediction` sin resultados fuera de `config/`.

### [ ] S3-2. Solver: HiGHS por defecto, Gurobi opcional
- **Idea:** eliminar la dependencia de una licencia comercial.
- **Estado real:** `solvers.py` ya intenta **Gurobi y cae a `appsi_highs`**. La spec propone `primary: highs` + `fallback: appsi_highs`, que es **el mismo solver dos veces**.
- **Versión corregida:**
  - `MPC_SOLVER=highs|gurobi` (default `highs`), con el otro como respaldo.
  - Medir con el Exp B el tiempo de HiGHS con el modelo **completo** (binarias diésel/complementariedad/switches y piecewise Willans) antes de afirmar "< 0,7 s". La cifra de la spec no está medida en este repo.
- **Depende de:** T5 (interfaz persistente y gap real) y T6 (restricciones indexadas).
- **Verificación:** Exp B con HiGHS reporta p50/p95/p99 y gap; los tests pasan sin `gurobipy` instalado.

### [ ] S3-3. Cascada de resiliencia (3 niveles) 🔒
- **Idea que se conserva:** que el lazo **siempre** entregue una consigna válida. Si el pronóstico falla, usar un predictor local; si el MILP falla o se pasa de tiempo, aplicar reglas.
- **Errores de la spec:**
  - **El Nivel 2 no existe:** se describe un "iTransformer local sin internet", pero el iTransformer actual es parte del MOS. Sus features (`proxy_ecmwf`, `nubes_ecmwf`, `temp_ecmwf`…, `mos_forecaster.py:71-86`) requieren ECMWF de Open-Meteo. Un pronóstico 100 % local necesita un modelo nuevo entrenado solo con telemetría propia. La planta no tiene piranómetro: sus sensores son PV, carga, BESS y viento.
  - **El Nivel 3 vive en el proceso que puede fallar:** si el contenedor Python cae, una heurística en Python tampoco corre. La salvaguarda final debe estar en **Node** (o en el dispositivo).
  - `heur_fallback_fn` cita `ems_balance.py`, que no existe. La heurística real es `strategy_heur` en `optimization/experiments/strategies.py:180`.
  - `telemetry_window_512h[-1]` no está definido en la arquitectura actual: el MPC no recibe telemetría (ver T1).
  - Mezcla `soc_init_kwh` (kWh) con el `initial_soc` fraccional del job.
- **Versión corregida:**
  1. **N1 (nominal):** MOS/IA nueva → MILP.
  2. **N2 (degradado de pronóstico):** último pronóstico válido en caché (≤ 6–12 h, desplazado) o persistencia/climatología horaria del sitio → MILP. Solo se reemplaza por un modelo local cuando exista y esté validado (N3 del plan técnico).
  3. **N3 (salvaguarda):** heurística portada a JS en `Backend/services/heurFallback.js`, ejecutada por `mpcScheduler` si el job Python no responde a tiempo o falla.
  4. El resultado reporta `tier_used`, `degradation_reasons` y la antigüedad del pronóstico. La UI muestra un indicador.
- **Depende de:** T1 (estado medido en t0), R* del plan de auditoría (timeouts y reintentos) y T7 (tope duro del proceso).
- **Verificación:** con Open-Meteo cortado → N2 y consigna en < 5 s; con Python detenido → N3 desde Node; 0 ciclos sin consigna en una prueba de 24 h con fallos inyectados.

### [ ] S3-4. Orquestación sin *polling*
- **Idea:** reemplazar `pollProgress` (150 consultas cada 2 s a Redis) por eventos.
- **Error de la spec:** `BullMQ QueueEvents` solo emite eventos si el **worker es BullMQ**. Hoy el solver es un proceso Python lanzado por Node (`child_process`) que escribe en claves Redis. BullMQ solo se usa para `analysis-queue` (`queueService.js`).
- **Versión corregida (dos opciones, elegir 🔒):**
  - **(a) Simple:** Python hace `PUBLISH optimization:done <jobId>` (o `LPUSH` a una lista de resultado). Node espera con `SUBSCRIBE`/`BLPOP` con timeout. No hace falta reescribir el worker.
  - **(b) Completa:** worker Python con el paquete `bullmq` (port oficial para Python) y `QueueEvents` en Node.
  - En ambos casos, emitir `mpc:cycle_completed` por Socket.IO con `tier_used`.
- **Verificación:** no queda ningún `setInterval`/bucle de consulta para resultados; la latencia fin-de-solve → evento es < 50 ms (medir con `perfMetrics`).

### [ ] S3-5. Persistencia *edge-first* y sincronización diferida a Atlas 🔒
- **Idea:** que el lazo no dependa de internet ni de la latencia de Atlas. **Es válida:** hoy `MONGO_URL` apunta a un cluster `mongodb+srv` (Atlas, `docs/DESPLIEGUE_RASPBERRY.md:49`).
- **Errores de la spec:**
  - Marcar `synced_to_cloud: true` documento a documento choca con las colecciones *time-series* propuestas en TR4, que tienen actualizaciones restringidas, y duplica escrituras.
  - `insertMany(ordered:false)` + "marcar después" **duplica datos** si el proceso cae entre ambos pasos.
- **Versión corregida:**
  - Mongo local como primario.
  - Sincronizar por **marca de agua** (`_id`/`ts` del último lote confirmado, guardada en una colección `sync_state`).
  - Inserción **idempotente** (`_id` estable, `upsert` o ignorar `E11000`).
  - Lotes de 500 cada 60 s.
  - Alternativa: el `mongosync`/Atlas Device Sync oficial, si está disponible para el plan contratado.
- **Depende de:** TR4 (ingesta time-series) y R* (reconexión Mongo).
- **Verificación:** se corta la red 2 h a 10 msg/s; al volver, Atlas tiene **exactamente** los mismos documentos (conteo y hash por hora) y no hay duplicados.

### [ ] S3-6. MLOps: auditoría de pronóstico y deriva
- **Idea:** comparar automáticamente lo pronosticado con lo medido, detectar degradación (CUSUM + MAE móvil) y reentrenar de forma controlada.
- **Estado real:** ya existe `optimization/monitoring/drift.py` (RMSE rodante vs umbral) y `calibration_lifecycle.py`. Extenderlos; no crear `mlops/`.
- **Errores de la spec:**
  - La línea base **29,26 W/m²** es el MAE de GHI del MOS frente a ERA5/ECMWF (jul–dic 2025, `docs/SPRINT_1_FORECAST_MOS.md:293`), **no** frente a un sensor local. No hay piranómetro, así que `ghi_real` no existe. La deriva debe medirse sobre **potencia PV y carga medidas**, con su propia línea base.
  - Dato a considerar: ECMWF crudo da 30,93 W/m² y el MOS 29,26 (−5 %). El MOS mejora poco sobre el NWP. Esto pesa al justificar un reentrenamiento automático y 1+ GB de modelos.
  - "Reentrenar LightGBM MOS con 90 días en < 30 s": el MOS se entrenó con años de ECMWF + ERA5. Reentrenarlo con 90 días locales cambia su objetivo. Lo que sí tiene sentido reentrenar con datos locales es el **residuo/calibración de la planta** (P1–P5).
  - Reentrenar sin revisión humana en producción es riesgoso 🔒. Mejor: entrenar un **candidato**, evaluarlo con rolling-origin (N3) y promoverlo **solo si mejora** (registro de modelos, N2).
- **Versión corregida:**
  - Colección `forecast_audit_logs`: pronóstico emitido (con `issued_at`, horizonte 1/6/24 h, P10/P50/P90) vs medición.
  - Métricas diarias: MAE, pinball y cobertura **en horas de sol**.
  - CUSUM bilateral sobre el residuo de potencia PV (detecta suciedad).
  - Alerta, más un job nocturno que entrena un candidato con promoción manual o por regla declarada.
- **Depende de:** P1–P5, N1–N3 y TR1 (normalización de sensores).
- **Verificación:** inyectar un sesgo sintético de −10 % en PV durante 5 días → CUSUM alerta en ≤ 3 días; el candidato se guarda con fecha y no reemplaza el modelo activo.

### [ ] S3-7. Despliegue en borde (`docker-compose.edge.yml`, `deploy_pi.sh`)
- **Idea:** stack completo con límites de memoria, `restart`, *healthchecks* y respaldos.
- **Estado real:**
  - `deploy_pi.sh` despliega con **pm2 + nginx + ngrok**, por etapas, sin Docker salvo Redis/ngrok.
  - `docker-compose.yml` solo tiene Redis (con `--protected-mode no` y el puerto 6379 publicado; ver plan de auditoría).
  - La guía de la Pi contempla equipos de 2–4 GB.
- **Errores de la spec:** asume 8 GB o 5,6 GB y suma ~4 GB de límites. Cita "1,19 GB de modelos ML" sin verificar. Mezcla Docker con el despliegue pm2 actual sin decidir cuál manda.
- **Versión corregida 🔒:**
  - Decidir **un** método (pm2 nativo o compose) para la Pi.
  - Si es compose: Mongo local, Mosquitto, Redis **sin puerto publicado** y con `appendonly yes`, Python, Node y nginx sirviendo el build. Límites de memoria **medidos** en la Pi real (Exp C `sample_resources.py`) y *healthchecks* (`/health` en FastAPI y Node).
  - Respaldo programado de Mongo y de checkpoints.
- **Depende de:** D1 (no publicar el dev server) y S* del plan de auditoría.
- **Verificación:** `docker compose -f docker-compose.edge.yml config` válido; reinicio de la Pi → todo vuelve solo; la suma de límites cabe en la RAM real con margen.

### [ ] S3-8. CI/CD (GitHub Actions)
- **Idea:** pruebas automáticas en cada push/PR.
- **Error de la spec:** invoca `tests/test_sprint1_forecasting.py`, `test_copilot_golden_dataset.spec.ts` y `test_sprint3_resilience.py`, que no existen. No hay `.github/`. El backend no tiene runner de tests configurado como suite (`node:test` o Jest), con 1 archivo de prueba.
- **Versión corregida:**
  - Paso 1: `pytest optimization/tests` (con HiGHS, sin Gurobi) + `node --test Backend/tests` + `yarn lint` + `yarn build`.
  - Paso 2: agregar las pruebas nuevas de cada tarea.
  - Los tests que usan red o LLM se marcan y se ejecutan con *mocks*/grabaciones.
- **Verificación:** el workflow corre en verde en un PR de prueba y falla si se rompe un test.

---

## Sprint 2 — Copiloto operativo

> **Nota previa:** el flujo reactivo actual (`changeStreamService` → análisis → grafo) depende del detector estadístico. **A1** del plan de auditoría (la tasa de cambio nunca dispara y el Z-score incluye el punto evaluado) debe corregirse antes; si no, el copiloto "atiende" alertas que no se generan.

### [ ] S2-1. Explicabilidad del MPC basada en el modelo (sin inventar números)
- **Idea (el aporte académico más valioso):** que el LLM explique el despacho leyendo el **modelo resuelto** (restricciones activas, precios sombra), no improvisando.
- **Errores de la spec:**
  - Nombres de variables y escenarios inexistentes (X6). Unidades mezcladas: compara SOC con `1e-2` y luego con `±1.5`/`2.0` como si fuera kWh. Umbrales de tarifa en USD (X7).
  - **Los duales no existen en un MILP.** Hay que fijar las binarias en su valor óptimo, re-resolver el LP y entonces leer `model.dual`. La spec lo menciona de pasada sin implementarlo.
  - "Arbitraje… para evitar red cara/**exportar**": con E2 no hay ingreso por exportación (`export_tariff = 0`).
  - Se planteaba como servicio FastAPI, pero el solver no vive en la API de predicción: es `run_once.py`, lanzado por Node, y el modelo no persiste tras resolver.
- **Versión corregida:**
  - `optimization/solver/explain.py`. Tras resolver: (1) fijar `U_diesel`, `Z`, `U_grid`, `SW_*`, (2) re-resolver el LP con HiGHS, (3) extraer el **dual del balance** por (t, s) (precio marginal de la energía en COP/kWh), las restricciones activas (SOC en límites, tope de importación, rampas) y las holguras.
  - Guardar ese resumen **dentro del resultado del job** (`result.explain`), para que el agente lo lea sin volver a resolver.
  - Las reglas en lenguaje natural se generan con plantillas a partir de esos datos.
- **Verificación:** un caso sintético con tope de importación saturado → el dual del balance en esa hora = costo marginal del diésel (±1e-6) y la explicación nombra "tope de importación". Tiempo de extracción < 100 ms.

### [ ] S2-2. Simulador *what-if* aislado (sandbox)
- **Idea:** "¿qué pasa si nos quedamos en isla 8 h / si la batería fuera de 300 kWh?" resuelto en el modelo real, **sin tocar** el despacho productivo.
- **Versión corregida:**
  - Reutilizar `run_once`/`build_and_solve` con un flag `dry_run` que no escribe las claves Redis del MPC (`optimization:result:*`, "latest") y usa una cola/prefijo propio (`whatif:*`).
  - Overrides validados: ventana de isla (`max_import = max_export = 0` en [t1, t2]), escalas de PV/carga, parámetros BESS y régimen forzado (un solo escenario).
  - Respuesta: deltas de costo, litros diésel, ENS, ciclos y trayectorias base vs simulada.
  - Límite de concurrencia (1–2 *what-if* simultáneos en la Pi).
- **Depende de:** T5/T6 (tiempo de solve) y T1 (estado base medido).
- **Verificación:** un *what-if* de isla de 8 h no cambia `optimization:results:latest` ni el estado del `mpcScheduler`; devuelve ambas trayectorias.

### [ ] S2-3. Herramientas del agente (5) y guardrails 🔒
- **Idea que se conserva:**
  - Agente *advisory-only* con *human-in-the-loop*.
  - Herramientas de solo lectura (`get_live_microgrid_summary`, `explain_mpc_dispatch`, `run_what_if_simulation`) y herramientas que solo **proponen** (`propose_strategy_profile`, `propose_topology_patch`).
  - Validación en 4 capas (esquema, *allowlist*, física, auditoría).
- **Errores de la spec:**
  - Tipos de nodo inventados (`power_grid`, `main_ac_bus`). Los reales están en `deviceTypes.js` (`solar_panel`, `solar_panel_ac`, `diesel_generator`, `wind_turbine`, `grid`, `inverter`, `battery`, `load`, `transformer`, …).
  - `toggle_breaker` como operación de **nodo**: desde el cambio 15 los seccionadores son **atributos del edge** (`edge.data.switch_state`).
  - Límites físicos fijos en el código (X9). Además se contradicen entre sí: el esquema permite `soc_min ≥ 0.15`, la invariante dice 0,20 y el YAML real 0,10.
- **Versión corregida:**
  - Herramientas en `Backend/services/agent/tools/` (JS + Zod).
  - El *allowlist* se genera desde `DEVICE_DEFINITIONS` (fuente única; podría exponerse por un endpoint).
  - Las *guardrails* físicas leen los límites del sitio (S3-1) y del nodo en el diagrama (TR2).
  - Auditoría en `agent_audit_logs` con `userId`, propuesta, decisión, versión del diagrama y hash del resultado.
- **Verificación:** propuestas con `soc_min` < mínimo del sitio, tipo de nodo desconocido u operación sobre un edge inexistente → rechazadas y auditadas.

### [ ] S2-4. Grafo LangGraph de 7 nodos con memoria 🔒
- **Idea:** pasar del grafo actual de 4 nodos (`router → alerta | optimización → formatter`, `agentGraph.js`) a un grafo dual (`anomaly_stream` + `operator_chat`) con *tool-calling* y memoria por sesión.
- **Errores en el código de ejemplo** (no funcionaría tal cual):
  - Las herramientas devuelven `ToolMessage`, pero **nada llena `pending_proposals` ni `what_if_result`**. El `physics_guardrail_node` valida una lista siempre vacía y `what_if_comparison` nunca aparece. Hace falta un nodo que lea los `ToolMessage` y actualice el estado.
  - `safe_tool_executor` siempre vuelve a `interactive_copilot_node`, incluso si el disparo fue `anomaly_stream`: cambia el *prompt* del sistema a mitad del flujo.
  - `alert_level` nunca se calcula: siempre queda en "Normal".
  - `CopilotResponseEnvelopeSchema.parse` **lanza** si el LLM se desvía. Falta `safeParse` + respuesta de respaldo determinista (la regla 4 de la propia spec lo exige).
  - `MemorySaver` es memoria RAM: se pierde al reiniciar y crece sin límite. Usar un checkpointer en Mongo/Redis con TTL, o limitar los mensajes por sesión.
  - Falta un tope de iteraciones del bucle ReAct (`recursionLimit`) y un control de costo/tokens por sesión.
- **Versión corregida:** extender `Backend/services/agent/` en JS con los nodos `router`, `diagnostico_anomalia`, `copiloto`, `herramientas`, `recolector_resultados` (nuevo), `guardrail_fisico`, `formatter` y `auditoria`, aplicando las correcciones anteriores.
- **Verificación:** con el LLM simulado (respuestas grabadas), una conversación *what-if* termina con `what_if_comparison` lleno; sin API key, las herramientas deterministas responden con plantillas; un JSON inválido del LLM no rompe el flujo.

### [ ] S2-5. Perfiles estratégicos 🔒
- **Idea:** cuatro perfiles (`profit_max`, `efficiency_first`, `battery_life`, `resilience_island`) que mapean de forma determinista a parámetros del MPC.
- **Errores de la spec:**
  - "λ_bat = 200 COP/kWh, óptimo de Pareto, 6,6 ciclos/mes" no aparece en este repo. Hoy la degradación es **30 COP/kWh** por defecto (`cost_functions.py:45`) y **40** en el experimento (`experiments/config.py:49`). Hay que **medir** la frontera (barrido de λ en el Exp A) antes de fijar valores.
  - `profit_max` habla de "venta de excedentes a la red": con `export_tariff = 0` no hay ingreso. El perfil no hace nada distinto salvo que se modele una tarifa de exportación real.
  - Cambiar los pesos de los escenarios (π) por "estrategia" mezcla **probabilidades** (que deberían salir del pronóstico) con **aversión al riesgo**. Lo correcto es mantener π y añadir un término de riesgo (CVaR o reserva mínima en el escenario Lluvia).
- **Versión corregida:**
  - Perfiles = conjuntos de `{λ_deg, [soc_min, soc_max] operativos dentro de los del equipo, SOC terminal (ya existe TERM_DEV_POS), reserva mínima / peso CVaR}`.
  - Cada perfil, validado con un barrido del Exp A que reporte costo, ciclos y ENS.
  - El agente solo **propone** el cambio; el operador lo aprueba.
- **Verificación:** la tabla de perfiles tiene una fila de resultados medidos (costo, ciclos/mes, ENS) por perfil.

### [ ] S2-6. Frontend del copiloto y *ghost nodes*
- **Idea:** panel de chat, tarjetas de confirmación, curvas *what-if* superpuestas en los gráficos de despacho/SOC y nodos propuestos "fantasma" en ReactFlow, que solo se vuelven reales al confirmar.
- **Versión corregida:**
  - `src/Dashboard/store/copilot/copilotSlice.js`, `components/copilot/CopilotDrawer.jsx`.
  - Los *ghost nodes* se renderizan como capa derivada (selector que combina los nodos del diagrama + propuestas). No se escriben en `diagramSlice` hasta aprobar.
  - Al aprobar: aplicar el parche en el diagrama del servidor (TR2, con versión) y relanzar la optimización.
  - Reutilizar el socket único (Q6 del plan de auditoría).
- **Depende de:** TR2 (diagrama persistido; sin él, aprobar un parche solo cambia el `localStorage` de un navegador).
- **Verificación:** una propuesta aparece como fantasma, no altera el diagrama guardado hasta aprobarla, y queda auditada con la versión resultante del diagrama.

### [ ] S2-7. Evaluación del agente (*golden dataset*)
- **Idea:** 25 casos de prueba automáticos.
- **Corrección:** el criterio "100 % de selección correcta de herramienta" no es reproducible con un LLM real.
  - Separar **(a) pruebas deterministas** (esquemas, guardrails, ruteo con LLM simulado o grabado) que deben pasar al 100 % en CI.
  - Y **(b) evaluación del LLM real** fuera de CI, que reporta tasa de acierto con IC sobre N repeticiones, latencia y costo por proveedor.
- **Verificación:** (a) en CI; (b) informe versionado en `docs/`.

---

## Orden sugerido

| Etapa | Tareas | Motivo |
|-------|--------|--------|
| A — Base (sin decisiones) | S3-1 (extender YAML + validación), S3-2, S3-8 (CI mínima) | Bajo riesgo; prerequisito de todo lo demás |
| B — Tras planes de corrección | S3-4, S2-1, S2-2 | Requieren T1, T5–T7 y A1 corregidos |
| C — Con aprobación 🔒 | S3-3, S3-5, S3-6, S3-7 | Cambian arquitectura/operación; evaluar costo vs beneficio en la Pi |
| D — Con aprobación 🔒 | S2-3, S2-4, S2-5, S2-6, S2-7 | Agente con propuestas sobre la planta; requiere TR2 y evaluación |

## Decisiones pendientes del autor

1. ¿Migrar backend/frontend a TypeScript o seguir en JS? (afecta X1/X2)
2. Esquema de tópicos MQTT definitivo y plan de transición (S3-1).
3. Método de despliegue único en la Pi: pm2 o Docker (S3-7).
4. Orquestación: Pub/Sub simple o worker BullMQ en Python (S3-4).
5. ¿Reentrenamiento automático o candidato con promoción manual? (S3-6)
6. Perfiles estratégicos: ¿pesos π fijos + término de riesgo, o pesos por perfil? (S2-5)

## Anexo — Detalles de las especificaciones originales que se conservan

> Las specs originales **no** se versionan; este anexo guarda los datos útiles que traían. Todo valor numérico aquí es una **hipótesis de partida**: se valida o se mide antes de fijarlo (ver la tarea correspondiente).

### A1. Contratos del copiloto (S2-3, S2-4, S2-6)
- **Entrada *what-if* (rangos propuestos):**

  | Campo | Rango / valor |
  |-------|---------------|
  | `scenario_title` | 5–120 caracteres |
  | `horizon_hours` | 1–24 (default 24) |
  | `island_mode_window` | `{enabled, start_hour_offset 0–23, end_hour_offset 1–24}` |
  | `grid_import_limit_kw` | 0–500 |
  | `bess_parameter_overrides` | `{capacity_kwh, soc_initial, soc_min, soc_target, lambda_degradation_cop_kwh 0–5000}` |
  | `pv_scaling_factor` | 0–4 (default 1) |
  | `load_scaling_factor` | 0,2–3 (default 1) |
  | `forced_weather_regime` | `stochastic_default \| force_lluvia \| force_nublado \| force_soleado` (renombrado a los escenarios reales) |

  > Los rangos de SOC deben salir de los límites del sitio y del equipo (X9), no de constantes.
- **Explicación:** `{start_hour_offset, end_hour_offset, focus_asset: all|battery|diesel|grid|solar}`.
- **Parche de topología:**
  - Campos: `{operation: add_node|update_node_params|remove_node, node_type ∈ DEVICE_DEFINITIONS, target_node_id?, proposed_label 2–60, electrical_parameters, rationale 10–300}`.
  - Los seccionadores van como operación sobre **edge** (`set_switch_state`), no sobre nodo.
- **Sobre de respuesta:** `{message_id (uuid), session_id, trigger_source: operator_chat|anomaly_stream, alert_level: Normal|Warning|Critical, natural_language_answer, citations_and_metrics[{metric_name, value, unit, source_module: mqtt_telemetry|forecast|mpc|anomaly_detector}], what_if_comparison?, pending_ui_proposals[{proposal_id, proposal_type: topology_patch|strategy_switch|mpc_recompute, summary, payload, requires_human_confirmation: true, expires_at_utc}], dynamic_dashboard_widgets?}`.
- **Comparación *what-if*:**
  - Totales: costo neto, litros diésel, ENS y ciclos BESS (base vs simulado), más el delta de costo.
  - Trayectorias por hora: `soc`, `p_diesel`, `p_grid` (base vs simulado).
- **Eventos Socket.IO:** `copilot:message`, `copilot:response`, `copilot:approve_proposal`, `copilot:reject_proposal`, `copilot:what_if_result`, `mpc:cycle_completed`.
- **UI:**
  - Curvas *what-if* en línea punteada sobre Despacho y SOC, con una tarjeta de ΔCosto (COP), ΔDiésel (L) y ΔENS (kWh).
  - *Ghost node* con `data.isGhostProposal = true`, borde discontinuo ámbar y opacidad 0,85.
  - Banner "Confirmar y aplicar". Las decisiones se auditan como `operator_decision: approved|rejected`.
  - Indicador discreto de "operación degradada" en la barra superior cuando `tier_used ≠ nominal`.
- **Reglas del *prompt* del copiloto:**
  1. Para explicar decisiones, invocar **siempre** `explain_mpc_dispatch`; nunca inventar precios ni potencias.
  2. Para "¿qué pasaría si…?", invocar **siempre** el *what-if*.
  3. Los cambios de diagrama o estrategia **siempre** se proponen y requieren confirmación.
- **Herramientas:**

  | Herramienta | Qué hace | ¿Modifica estado? |
  |-------------|----------|-------------------|
  | `get_live_microgrid_summary` | Lee últimas lecturas, SOC y anomalías recientes | No |
  | `explain_mpc_dispatch` | Lee `result.explain` (S2-1) | No |
  | `run_what_if_simulation` | Ejecuta el sandbox (S2-2) | No |
  | `propose_strategy_profile` | Crea una propuesta | No (solo propone) |
  | `propose_topology_patch` | Crea un *ghost node* | No (solo propone) |

### A2. Perfiles estratégicos propuestos (S2-5) — **a validar con barrido del Exp A**

| Perfil | λ_deg (COP/kWh) | Rango SOC operativo | SOC terminal | π (Soleado, Nublado, Lluvia) en la spec | Intención |
|--------|-----------------|---------------------|--------------|------------------------------------------|-----------|
| `profit_max` | 50 | [0,20, 0,95] | 0,60 | (0,25, 0,60, 0,15) | Arbitraje valle-punta (sin exportación remunerada no aporta: ver S2-5) |
| `efficiency_first` | 120 | [0,25, 0,90] | 0,65 | (0,20, 0,60, 0,20) | Evitar ciclos con margen tarifario menor a las pérdidas η_c·η_d |
| `battery_life` | 200 | [0,30, 0,85] | 0,65 | (0,20, 0,60, 0,20) | Menos ciclado con ENS = 0 (la spec afirma 6,6 ciclos/mes: **no medido aquí**) |
| `resilience_island` | 100 | [0,45, 0,95] | 0,80 | (0,10, 0,40, 0,50) | Reserva ante tormenta o apertura de la red |

> Según S2-5, la columna π se reemplaza por un término de riesgo (reserva/CVaR) manteniendo las probabilidades del pronóstico.

### A3. Producción y MLOps (S3-3, S3-5, S3-6, S3-7)
- **Cascada:** consigna en < 5 s en cualquier nivel; `solver_time_limit_s` de partida = 3 s; objetivo de 0 ciclos sin consigna.
- **Sincronización a Atlas:** cada 60 s, lotes de hasta 500 documentos en orden ascendente de `ts`, sin bloquear la ingesta (referencia de carga: 10 msg/s).
  - Cifras de la spec sin medir en este repo: Atlas 97 ms p50 / 950 ms p99 por escritura frente a < 5 ms en local. Medirlas con Exp C antes de citarlas.
- **Deriva (umbrales de partida, a recalibrar sobre potencia medida):**
  - Alerta si el MAE móvil de 5 días supera 1,20 × la línea base durante 5 días consecutivos, **o** si la cobertura P10–P90 diurna cae fuera de [72 %, 88 %].
  - Horas diurnas: `GHI_TOA > 20 W/m²`.
  - Horizontes auditados: 1, 6 y 24 h.
  - CUSUM bilateral: `S⁺ = max(0, S⁺ + e − k)`, `S⁻ = max(0, S⁻ − e − k)`.
  - Job nocturno a la 01:00 local, ventana de 90 días. Los artefactos se guardan con fecha (`*_YYYYMMDD`) **sin sobrescribir** el modelo base.
- **Límites de memoria propuestos (a medir en la Pi real):**

  | Servicio | Límite |
  |----------|--------|
  | mosquitto | 128 MB |
  | redis (`appendonly yes`) | 256 MB |
  | mongodb local | 1 GB |
  | python (predicción + solver) | 2 GB (`OMP_NUM_THREADS` acotado) |
  | node | 512 MB |

  Todos con `restart: unless-stopped` y *healthcheck*. Meta de la spec: suma < 4,2 GB.
- **Despliegue:** script idempotente con verificación `/health`, rotación de logs y respaldo de checkpoints.
- **CI:** en cada push/PR a `main`: contratos del pronóstico (forma de salida, no cruce de cuantiles, respaldo offline), pruebas deterministas del agente, cascada de resiliencia y solve con HiGHS.

---

## Registro de avance

| Tarea | Fecha | Commit | Notas |
|-------|-------|--------|-------|
| | | | |
