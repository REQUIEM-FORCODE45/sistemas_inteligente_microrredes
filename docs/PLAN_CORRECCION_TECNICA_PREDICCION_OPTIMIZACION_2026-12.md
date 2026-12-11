# Plan de corrección técnica — Predicción, optimización y tiempo real (2026-12-11)

> Origen: revisión técnica profunda (solo lectura) de la IA de predicción, el solver MPC y el flujo diagrama ↔ sensores MQTT.
> Complementa a [`PLAN_CORRECCION_AUDITORIA_2026-12.md`](PLAN_CORRECCION_AUDITORIA_2026-12.md) (seguridad, errores generales). Aquí **no** se repiten esos puntos.
> Estado: **pendiente** — ningún punto aplicado.
> Trabajo futuro (copiloto, producción, resiliencia) que depende de este plan: [`ROADMAP_SPRINT_2_3_COPILOTO_Y_PRODUCCION.md`](ROADMAP_SPRINT_2_3_COPILOTO_Y_PRODUCCION.md).
> Convención: *problema → archivo → corrección → verificación*. Marcar `[x]` y anotar commit/fecha.

## Contexto

- La IA de predicción **será reemplazada pronto**. Por eso este plan separa:
  - **P (pipeline de calibración/servicio):** errores que afectan a *cualquier* modelo nuevo y deben corregirse antes de comparar modelos.
  - **N (requisitos para la IA nueva):** contrato y protocolo que el reemplazo debe cumplir.
- Objetivo declarado del diagrama: conectarlo **en tiempo real** con los sensores MQTT disponibles (bloque TR).

## Orden recomendado

| Fase | Bloque | Motivo | Esfuerzo |
|------|--------|--------|----------|
| 0 | D — Despliegue | Código fuente expuesto en público | 0,5 día |
| 1 | P1–P7 — Pipeline de calibración | Sesgos que invalidan comparaciones entre modelos | 2 días |
| 2 | N — Contrato de la IA nueva | Diseñar antes de entrenar el reemplazo | 1 día (diseño) |
| 3 | T — MPC de lazo cerrado | Coherencia metodológica de la tesis | 2 días + re-correr Exp A |
| 4 | TR — Diagrama en tiempo real | Objetivo funcional del diagrama | 3–5 días |
| 5 | P8–P12, T5–T7 — Rendimiento y limpieza | Operación en el Pi | 1–2 días |
| 6 | C — Módulo de clima (ENSO) | Datos erróneos en pantalla + no aporta a la operación | 0,5 día (reducir) – 3 días (opción B) |

---

## Fase 0 — Despliegue

### [ ] D1. El túnel publica el servidor de **desarrollo** de Vite
- **Problema:** `https://*.trycloudflare.com` sirve `yarn dev` (modo `development`, HMR): `/src/**/*.jsx` y `/vite.config.js` responden 200 → todo el código fuente es público; el dev server no está diseñado para exponerse a internet.
- **Corrección:** publicar `yarn build` servido por nginx (o `vite preview`) detrás del túnel; proteger el túnel con Cloudflare Access (o al menos no anunciar la URL); si se mantiene dev, `server.allowedHosts` explícito y `server.fs.strict`.
- **Verificación:** `GET /src/main.jsx` y `/vite.config.js` → 404 a través del túnel.

### [ ] D2. Higiene de credenciales
- Cambiar la contraseña de la cuenta usada en las pruebas (quedó escrita en una conversación y tiene forma de número de documento). Crear una **cuenta de prueba** (seed) para demos y revisiones.

---

## Fase 1 — Pipeline de calibración y servicio de predicción (afecta a cualquier modelo)

### [ ] P1. Factor K aplicado en predicción pero no en entrenamiento del residuo
- **Problema:** K se estima contra la planta **nominal**; el GBR del residuo se entrena contra la planta **calibrada sin K**; luego se predice `K·P_calib + residuo`. Lo desplegado ≠ lo entrenado. Además `rmse_calibrado_kw` mide solo la física (`plant_calib`), no el predictor final.
- **Archivos:** `optimization/calibration/service.py:162-193`, `optimization/calibration/calibrated_plant.py:62-72`, `optimization/calibration/derating.py`
- **Corrección:** elegir una sola formulación y usarla en los tres sitios: (a) `P = P_calib + residuo` (sin K, porque los params ya absorben el sesgo) o (b) estimar K **contra `plant_calib`** y entrenar el residuo contra `K·P_calib`. Reportar el RMSE del **predictor final** en holdout.
- **Verificación:** test: con datos sintéticos de `truth.py`, `predict_power` en el tramo de ajuste reproduce `P_calib(+K) + residuo` exactamente; RMSE reportado = RMSE de `predict_power` en holdout.

### [ ] P2. Entrenamiento con reanálisis (ERA5), operación con pronóstico
- **Problema:** la calibración usa `fetch_archive` (ERA5 ≈ verdad), pero en operación entra el pronóstico (MOS/ECMWF). El radio conformal no incluye el error del pronóstico del clima → cobertura real < 80 % reportado.
- **Archivo:** `optimization/calibration/service.py:140-143`
- **Corrección:** calibrar la banda (y, si se puede, el residuo) con **pronósticos archivados** del mismo proveedor que se usa en operación (Open-Meteo *Previous Runs* / ECMWF archivado). Mantener ERA5 solo para el ajuste físico.
- **Verificación:** cobertura medida con clima pronosticado en un holdout temporal ≥ 0,78 para P10–P90.

### [ ] P3. P90 > 0 de noche en la ruta por defecto `/predict/power`
- **Problema:** `conformal_band` hace `P90 = P50 + radio` sin máscara solar. La ruta por sensor sí enmascara (`sensor_predictor.py:57-59`), pero `solar_power_forecast` (usada por `mpcScheduler.fetchPredictions` cuando no hay sensor PV) no → el escenario "Soleado" recibe PV nocturno.
- **Archivos:** `optimization/calibration/conformal.py:53-59`, `optimization/prediction/power_forecast.py:53-66`
- **Corrección:** máscara por **elevación solar** (pvlib, `apparent_elevation <= 0` → 0) dentro de `predict_band`, así cubre todas las rutas.
- **Verificación:** test: horas con elevación < 0 → P10 = P50 = P90 = 0 en ambas rutas.

### [ ] P4. Selección de datos por la variable objetivo
- **Problema:** se entrena solo con `potencia > 0.01` → se excluyen fallas, sombras e inversor apagado (modelo optimista) y el GBR nunca ve la noche.
- **Archivo:** `optimization/calibration/service.py:146`
- **Corrección:** filtrar por **elevación solar** (> 5°) y marcar/excluir fallas con una regla explícita y declarada (p. ej. `P_real < 5 % de P_fisica` con GHI > 200 W/m² → evento de falla, se reporta).
- **Verificación:** el resumen de calibración informa horas excluidas por noche y por falla por separado.

### [ ] P5. Features con distinto significado entre entrenamiento y operación
- **Problema:** `precip_accum` cuenta desde el inicio de cada ventana (en el pronóstico arranca en 0; en entrenamiento, tras filtrar filas, cuenta *filas* y no horas). `elapsed_days` en el futuro queda fuera del rango de entrenamiento (los árboles extrapolan plano).
- **Archivo:** `optimization/calibration/residual.py:32-58, 93-111`
- **Corrección:** calcular `precip_accum` sobre la serie horaria **completa y continua** que incluya la historia reciente (medida/archivada) antes del pronóstico; calcularla antes de filtrar filas. Reemplazar `elapsed_days` por una feature de suciedad acotada (días desde la última lluvia ≥ umbral, con tope) o eliminarla.
- **Verificación:** test: misma hora con mismo historial → mismo valor de feature en entrenamiento y en pronóstico.

### [ ] P6. Geometría solar en la etiqueta de la hora (desfase ~30 min)
- **Problema:** Open-Meteo entrega radiación como **promedio de la hora anterior**; `kt`, `ghi_toa` (MOS) y la posición solar (pvlib) se evalúan en la etiqueta → error sistemático en amaneceres/atardeceres.
- **Archivos:** `optimization/prediction/mos_forecaster.py:485-500` (`_engineer_ctx`), `_sol_geo`, `optimization/physics/pv.py` (`poa`)
- **Corrección:** evaluar la geometría en el **punto medio** del intervalo (`idx - 30 min`) y documentar la convención del índice. Ojo: cambiar features del MOS exige re-entrenar (hacerlo en la IA nueva, ver N1).
- **Verificación:** en días despejados, el residuo medio por hora (6–8 h y 16–18 h) se reduce frente a la versión actual.

### [ ] P7. Valores faltantes rellenados con 0
- **Problema:** `np.nan_to_num(nan=0)` / `fillna(0)` convierten temperatura, presión o persistencia faltantes en 0 sin aviso. LightGBM maneja NaN nativamente.
- **Archivos:** `optimization/prediction/mos_forecaster.py:341` y bloque de `forecast` (proxies y `pers`), `optimization/calibration/residual.py:118, 129`
- **Corrección:** pasar NaN a LightGBM; en GBR de sklearn usar `HistGradientBoostingRegressor` (soporta NaN) o imputación declarada; contar y reportar NaN por variable.
- **Verificación:** el resultado expone `nan_imputados` por variable; con un hueco forzado de temperatura la predicción no colapsa.

---

## Fase 2 — Requisitos para la IA de predicción nueva (contrato)

### [ ] N1. Contrato de salida único
- DataFrame con índice **tz-aware** (`SITE_TZ`), convención de intervalo declarada (`interval: "hour-ending"` o `"hour-beginning"`), **cuantiles por variable** (mínimo P10/P50/P90, monótonos), metadatos `{provider, model_version, issued_at, horizon_h}`.
- La API (`/predict/power`, `/predict/sensor`, `/predict/weather`) devuelve `time` en cada punto (hoy no lo hace: `power_forecast.py:90`).

### [ ] N2. Ciclo de vida del modelo
- Una instancia **cacheada por proceso** (registro de modelos con versión y hash del checkpoint); caché del NWP con TTL (~1 h) compartida por todas las rutas.
- Checkpoints con `torch.load(..., weights_only=True)` y la arquitectura definida en un módulo propio (no dentro de `_load_lazy`).

### [ ] N3. Protocolo de entrenamiento y evaluación
- Entrenar con **pronósticos archivados** como entrada (no reanálisis) → misma distribución que en operación.
- Validación de **origen móvil** (rolling-origin), sin fuga temporal; métricas probabilísticas: pinball loss, CRPS, cobertura y ancho de banda **solo en horas de sol**; skill vs persistencia y vs NWP crudo.
- Baselines fijos para la tesis: persistencia, NWP crudo, MOS actual.

### [ ] N4. Incertidumbre condicional
- La banda debe depender del tiempo (despejado vs nublado): cuantiles directos del modelo, o conformal **condicional** (por hora / por `kt`) en vez del radio constante actual (`calibrated_plant.py:75-104`).

### [ ] N5. Carga
- Pronóstico de carga con día de la semana, festivos (Colombia) y temperatura; banda propia. Hoy es perfil por hora del día con cuantiles constantes (`sensor_predictor.py:64-71`) y el pipeline solo usa P50.

---

## Fase 3 — Optimización: MPC de lazo cerrado

### [ ] T1. Estado medido en t0 (cerrar el lazo)
- **Problema:** el MPC no recibe la medición actual (SOC real, diésel encendido/apagado y potencia, carga actual). Es optimización deslizante en lazo abierto, no MPC de lazo cerrado. M2/M3 del plan de auditoría son síntomas.
- **Archivos:** `Backend/services/mpcScheduler.js` (armado del job), `optimization/solver/model_builder.py` (`soc_init`, rampa/arranque en t=0)
- **Corrección:** bloque `state0` en el job: `{soc_kwh, diesel_on, diesel_kw, load_kw, ts}` leído de los sensores enlazados (último valor con antigüedad < N min); si falta, respaldo declarado (plan anterior en h=1, `initial_soc` del diagrama) con warning.
- **Verificación:** el resultado incluye `state0` con su origen (`medido|plan_previo|diagrama`) y antigüedad.

### [ ] T2. Primer período desalineado con el reloj
- **Problema:** ciclo cada 15 min con paso de 60 min: a las 14:45 el período 0 se trata como 14:00–15:00 completo.
- **Corrección:** (a) paso de 15 min con pronóstico interpolado, o (b) período 0 de duración `dt0 = (próxima hora − ahora)` y el resto horario, o (c) ciclo horario sincronizado al inicio de la hora. Declarar la opción en la tesis.
- **Verificación:** test con `now = 14:45` → la energía del período 0 se escala por 0,25 h (opción b).

### [ ] T3. Escenarios solo cubren PV/viento
- **Problema:** la carga es determinista en todos los escenarios; la tarifa también.
- **Corrección:** escenarios conjuntos PV × carga (al menos P10/P50/P90 de carga combinados, o reducción de escenarios por muestreo); declarar en `scenario_results` qué incertidumbres se modelan.
- **Verificación:** con banda de carga ancha, el plan de t=0 reserva más batería/diésel que con carga determinista.

### [ ] T4. Re-ejecutar Exp A tras T1–T3 y M1–M2
- Documentar en `docs/TRAZA_CIFRAS_CAPITULO.md` las cifras antes/después.

### [ ] T5. Interfaz del solver y métricas del Exp B
- `SolverFactory("gurobi")` usa la interfaz por **archivo LP**: la escritura cae dentro de `t_solve`. Usar `gurobi_persistent`/`appsi_gurobi` (y `appsi_highs`) y medir `t_write` aparte.
- `result.solver.gap` no es estándar → el gap sale casi siempre `None`; calcularlo con `(UB − LB)/|UB|` de `result.problem`.
- Terminaciones no previstas (`unbounded`, `infeasibleOrUnbounded`, `error`) caen en "feasible" si hay valores (`optimization/solver/solvers.py`, ramas `else`). Mapear explícitamente.
- **Verificación:** Exp B reporta `t_build`, `t_write`, `t_solve` y gap real; un modelo no acotado devuelve `status: "unbounded"`.

### [ ] T6. Tiempo de construcción del modelo
- Miles de `add_component(f"...")` en bucles Python (balance, SOC, complementariedad, rampas, piecewise por (t, s)). Migrar a `Constraint(rule=..., index)` indexadas; reduce `t_build` (relevante en el Pi).
- **Verificación:** `t_build` p50 del Exp B baja ≥ 30 % con el mismo objetivo óptimo (±1e-6).

### [ ] T7. Modo exacto sin tope de tiempo
- En modo `exact` no hay `time_limit`: si el backend hace timeout (5 min) el proceso Python sigue vivo y consume CPU. Tope duro en `run_once` (p. ej. `TimeLimit` = timeout del poll − margen) y matar el hijo desde Node al expirar.

---

## Fase 4 — Diagrama conectado en tiempo real a sensores MQTT

**Estado actual (2026-12-11):**
- El diagrama se guarda **solo en `localStorage`** (`Frontend/GestionFront/src/Dashboard/components/diagram/hooks/useDiagram.js:183-192`); el servidor solo conoce "el último diagrama optimizado" (clave Redis global, compartida por todos los usuarios).
- El enlace es **nodo → sensor**, sin campo: la clave leída está fija por tipo (`power_kw`, `soc_pct`; `DashboardPage.jsx:22-31`) y la calibración exige esos nombres (`calibration/service.py`). Un sensor MQTT real con otra estructura (`PT`, `VA`, `{s1:{p,v}}`) **no se muestra ni se calibra**; hoy solo funcionan los sintéticos.
- El lienzo **no muestra lecturas en vivo**; la fila de sensores del Dashboard hace polling REST cada 60 s.
- `createAt` = hora de **recepción** del servidor (`mqttService.js`), no del dispositivo.
- No hay camino de **actuación** (el plan no se publica como consignas por MQTT).
- `read_sensor_series` trae toda la colección a memoria y recién después recorta a 30 días.

### [ ] TR1. Perfil de sensor (mapeo de campos)
- Modelo en backend: `SensorProfile { sensorId, fields: [{ path: "s2.p", magnitud: "potencia_activa", unidad: "W", escala: 0.001, signo: "+generacion" }], ts_field?: "ts" }`.
- Editable desde el diagrama al enlazar (vista previa del último payload para elegir el campo).
- Lo consumen: UI en vivo, calibración (`read_sensor_series` normaliza a `power_kw`/`soc_pct` vía el perfil) y estado medido del MPC (T1).
- **Verificación:** un sensor real con payload `{s1:{p:..}}` aparece en el nodo y se calibra sin renombrar campos en el dispositivo.

### [ ] TR2. Diagrama persistido en el servidor
- Colección `diagramas` por usuario/sitio con versión (`nodes`, `edges`, `sensorMappings`, `profiles`, `updatedAt`, `version`). `localStorage` queda solo como caché/borrador.
- El ciclo MPC automático usa el diagrama **activo del sitio**, no el último que alguien envió.
- **Verificación:** abrir el diagrama en otro navegador muestra el mismo diagrama; dos usuarios no se pisan.

### [ ] TR3. Bus en vivo en el lienzo
- Al montar el diagrama: unirse a las salas de los sensores enlazados (`join_sensor_room`, ya autorizado por sensor); guardar `{sensorId → {valor, ts}}` en un slice `live`; cada nodo muestra valor + antigüedad (gris si > N s sin datos).
- Un único socket compartido (ver Q6 del plan de auditoría), con throttle de render (p. ej. 2 Hz).
- **Verificación:** publicar un mensaje MQTT actualiza el nodo en < 1 s; sin datos por 60 s el nodo pasa a "sin señal".

### [ ] TR4. Ingesta orientada a series de tiempo
- Colecciones **time-series** de Mongo (`timeField: ts`, `metaField: sensorId`) o una colección común con `sensorId`; usar el **timestamp del dispositivo** (con validación de deriva vs hora del servidor) y guardar también `recv_ts`.
- Validar payload con el perfil (TR1) antes de insertar; inserción por lotes si la tasa es alta.
- `read_sensor_series`: filtrar por fecha **en la consulta** (`createAt >= desde`) y reutilizar el cliente Mongo.
- **Verificación:** calibración de 30 días con 1 msg/s no carga la colección completa en memoria (medir RAM).

### [ ] TR5. Estado medido para el MPC
- Servicio que expone el último valor normalizado por nodo (vía TR1) con antigüedad; es la fuente de `state0` (T1).

### [ ] TR6. (Opcional, si se quiere control real) Camino de actuación
- Tópico `Setpoint/<deviceId>` con el valor de t=0, `ack` del dispositivo, expiración y modo seguro si no hay plan nuevo. Mantener "modo asesor" por defecto y declararlo en la tesis.

### [ ] TR7. Propagación de sensores aguas abajo
- `propagateSensorDependencies` (`diagram/utils/diagramValidation.js:134`) asigna el sensor de un nodo a todos sus descendientes (p. ej. el sensor solar "hereda" a inversor, barra y carga). Revisar la semántica: un nodo aguas abajo no mide lo mismo. Limitarlo a indicador visual o eliminarlo.

---

## Fase 5 — Rendimiento y limpieza de predicción

- [ ] **P8.** `get_climate_provider` crea una instancia por petición → recarga 14 boosters + iTransformer y vuelve a pedir ECMWF (hasta 6 reintentos, ~60 s) en cada `/predict/power`, `/weather` y por cada sensor (`optimization/prediction/forecaster.py:328`). Singleton por proveedor + caché NWP (N2).
- [ ] **P9.** El MOS solo entrega P50; la banda PV no depende del clima (radio constante). Resolver con N1/N4.
- [ ] **P10.** Salida de `/predict/power` sin marcas de tiempo (`power_forecast.py:90`) → N1.
- [ ] **P11.** `_ecmwf_frame` fija `timezone="America/Bogota"` aunque el sitio declare otra (`mos_forecaster.py:397-422`); `torch.set_num_threads(cpu_count)` compite con Node/Gurobi en el Pi (limitar a 2).
- [ ] **P12.** `AGENTS.md` desactualizado: dice proveedor por defecto `openmeteo` y PatchTST disponible; el código usa `mos` por defecto y PatchTST está retirado. Actualizar al cambiar la IA.

---

## Fase 6 — Módulo de clima (índices ENSO: ONI/RONI/SOI/MEI/PDO/Niño) — revisión 2026-12-11

**Veredicto de diseño:** el módulo **no alimenta nada operativo**. Un `grep` de `roni|oni|nino4|ENSO|climate/context` en `optimization/` y `Backend/` confirma que los índices solo los consumen `climateContextService.js`, `climateSyncService.js`, las rutas `/front/climate/*`, la página `src/climate/*` y `build_clima_geo.py`. No llegan a la predicción, la calibración, los escenarios ni al MPC.

Tampoco tendría sentido conectarlos tal cual:
- **Escala temporal:** ENSO es mensual/estacional y el MPC decide a 24–72 h con paso horario. El NWP de hoy ya contiene el estado de la atmósfera; una anomalía trimestral del Pacífico no agrega información a esa escala.
- **Efecto pequeño:** la mejor correlación es Niño 4 vs nubosidad, con r = −0,23 (≈ 5 % de la varianza). Entre Niño y Niña la nubosidad difiere ≈ 2 puntos (89,4 % vs 87,5 %) y el GHI ≈ 4 %.

### [ ] C0. Decidir el rol del módulo (decisión del autor)
- **Opción A (recomendada): reducir.**
  - Dejar una sola tarjeta "contexto estacional": estado ENSO oficial de NOAA/CPC con su texto, y el efecto local declarado como pequeño.
  - Pasar la exploración de 11 índices, TNI, EP-CP y el mapa de teleconexión a un anexo/notebook de la tesis, fuera de la plataforma operativa.
- **Opción B: darle un uso real, pero en planificación (no en operación).**
  - Pronóstico mensual de energía PV condicionado a ENSO, para compra de combustible, mantenimiento y estrategia de batería.
  - Solo es aceptable si **supera a la climatología** en validación cruzada temporal (skill score > 0 con IC). Si no la supera, volver a la opción A.
- **Opción C (complemento con más valor operativo):**
  - Reemplazar el espacio por un panel de **verificación del pronóstico**: NWP/IA vs medido, error por hora y cobertura de la banda.
  - Opcionalmente, nowcasting satelital de radiación para el intradía. Esto sí ayuda al MPC.

### [ ] C1. MEI y SOI con centinelas −999 servidos como datos
- **Problema:** `parseYearTable(txt, missing)` solo descarta `v >= missing`, así que `−999.00` (MEI) y `−999.9` (SOI) pasan como valores. Al ejecutar el servicio con las semillas, MEI tiene `min = −999` y su último "dato" es `2026-12 = −999`. El gráfico "Índices de contexto" queda aplastado por picos de −999.
- **Archivo:** `Backend/services/climateContextService.js:69-81, 149-151`
- **Corrección:** descartar con `Math.abs(v) >= umbral`, o comparar exactamente contra la lista de centinelas por fuente (`−999`, `−999.9`, `99.99`).
- **Verificación:** test del parser con `meiv2.data` → ningún valor < −10.

### [ ] C2. SOI: se sirve el bloque equivocado y se pierde el año en curso
- **Problema:**
  - El archivo de CPC trae dos tablas, `ANOMALY` y `STANDARDIZED DATA`. El parser lee ambas y la segunda sobrescribe a la primera, así que se muestra el SOI **estandarizado**. Ejemplo: 2025-03 sale 1,7 en vez de 2,8, y la UI no lo dice.
  - Además, las filas con meses faltantes llegan pegadas (`-1.8-999.9-999.9…`). El `split(/\s+/)` da menos de 13 columnas y se descarta **todo el año en curso**: el último SOI servido es 2025-12 aunque haya datos hasta 2026-08.
- **Archivo:** `climateContextService.js:69-81` (`parseYearTable`)
- **Corrección:**
  - Parsear por secciones: elegir explícitamente un bloque y declararlo.
  - Parsear por **ancho fijo** (o con regex `-?\d+\.\d+`) en lugar de separar por espacios.
- **Verificación:** test con `soi.txt` → 2026-01 = 1,8 (bloque de anomalía), y presencia de 2026-01..2026-08.

### [ ] C3. La página de clima se rompe justo cuando la fuente externa falla
- **Problema:** con `stale`, la ruta responde `{...ult.cuerpo.datos}`, pero lo guardado es **solo `{indices}`**, sin `modo_vigente`, `sitio` ni `climatologia_sitio`. Luego `ClimatePage.jsx:139-140` hace `m.clasificacion` sobre `undefined` → `TypeError`. La "degradación honesta" diseñada para ese caso tumba la página.
- **Archivos:** `Backend/routes/Front.js:321-327`, `Backend/services/climateSyncService.js:22`, `Frontend/GestionFront/src/climate/ClimatePage.jsx:139`, `ClimaInsights.jsx:27-45`
- **Corrección:** guardar el payload completo en el almacén (o recomputar `modo_vigente` desde `indices` al servir el stale); en el front, guardas `context.modo_vigente?.…`.
- **Verificación:** con la red cortada y una versión guardada, la página carga y muestra el aviso STALE.

### [ ] C4. Cifras escritas a mano en el front (contradice su propio comentario)
- **Problema:** `ClimaInsights.jsx:5-6` dice "jamás se escriben a mano", pero:
  - En `ClimaInsights.jsx:17` y `:33/:49` están fijos `medias = {nina: 89.42, neutral: 88.36, nino: 87.46}`, "−1.96 pts · p = 0.002", "+4.4 %" y "1940–2025".
  - En `IndicesPanel.jsx:109` está fijo "r=−0.23".
  - En el backend, `readClimatologia()` tiene respaldos fijos (88,4 / 4,91) y `periodo: '1940-2025'` fijo.
  - Si se re-ejecuta el análisis, la UI no cambia.
- **Corrección:** servir esas cifras desde `exploracion_indices.json` (ya contiene `correlaciones` y los datos del sitio) o eliminarlas (ver C0).
- **Verificación:** `grep -nE "89\.42|1\.96|4\.4 %|0\.23" src/climate` → sin coincidencias.

### [ ] C5. Rigor estadístico de las afirmaciones mostradas
- **Problema** (`integracion_plataforma/cambio_05_contexto_climatico_visual/reference/scripts/explorar_indices_sitio.py:139-205`):
  - **Comparaciones múltiples:** son 11 índices × 2 variables × 4 desfases = 88 pruebas, y se reporta el máximo |r|. "Manda Niño 4" es una selección post-hoc y los p no están corregidos.
  - **Autocorrelación:** ENSO mensual está fuertemente autocorrelado, así que el n efectivo es ≪ 909 meses. Los p (1e-12, p = 0,002 del t de Welch) están muy inflados.
  - **Sin desestacionalizar:** el sitio se correlaciona en valores brutos mensuales, no en anomalías respecto a su ciclo anual.
  - **Dato de entrada dudoso:** la nubosidad ERA5 a 0,25° (~28 km) en terreno andino a 2 600 msnm no está validada contra suelo.
  - **Mapa de teleconexión:** `build_clima_geo.py:181` es un Spearman por celda sin máscara de significancia ni corrección de campo, así que colorea ruido.
- **Corrección** (si se conserva algo del análisis):
  - Trabajar con anomalías mensuales.
  - Corregir los p por autocorrelación: n efectivo (Bretherton) o bootstrap por bloques.
  - Ajustar por comparaciones múltiples: Holm/FDR, o elegir el índice *a priori*.
  - En el mapa, aplicar una máscara de significancia de campo (FDR de Wilks).
  - Reportar el tamaño de efecto con IC.
- **Verificación:** la tabla de correlaciones muestra n efectivo, p corregido e IC. Si Niño 4 deja de ser significativo, la UI y la tesis lo reflejan.

### [ ] C6. Clasificación del "modo vigente" con un solo mes
- **Problema:** `clasificar(refVal)` usa el último valor (≥ 0,5 → Niño). La definición operativa de NOAA exige **5 estaciones trimestrales consecutivas** sobre el umbral. Además, `ventanas_modo` ("último mes en cada modo") se muestra como texto sobre las barras de nubosidad media, lo que mezcla dos conceptos en un mismo gráfico.
- **Archivo:** `climateContextService.js:83-86, 192-204`; `ClimaInsights.jsx:22`
- **Corrección:** mostrar el estado oficial publicado por CPC (texto de *ENSO Diagnostic Discussion*) o aplicar la regla de 5 estaciones; quitar `ventanas_modo` del gráfico de compuestos.

### [ ] C7. Cada visita a `/climate/context` descarga 6 archivos de NOAA
- **Problema:**
  - La ruta llama `getContext({remote: true})` en **cada GET**: son 6 peticiones HTTPS con timeout de 8 s, en paralelo, al cargar la página. La caché solo se usa en el modo no remoto. El auto-sync diario queda redundante.
  - `stale` se calcula como "ninguna fuente respondió": si 5 de 6 fallan, se sirven semillas del repo (de fecha desconocida) marcadas como frescas.
- **Archivos:** `Backend/routes/Front.js:315-321`, `climateContextService.js:137-166, 187-231`
- **Corrección:** servir siempre la última versión del almacén; refrescar solo en el sync de 24 h o con el botón. Llevar `stale`/antigüedad **por fuente**.
- **Verificación:** cargar la página no genera tráfico a `cpc.ncep.noaa.gov`; con una fuente caída, el payload la marca stale individualmente.

### [ ] C8. Acoplamientos frágiles
- El código de producción lee semillas de `integracion_plataforma/cambio_05_…/reference/datos/raw` (carpeta de documentación) y la climatología de `reference/resultados/exploracion_indices.json`. Moverlas a `data/clima/` o al almacén versionado.
- `readSitio()` parsea el YAML con regex y tiene Pasto fijo como respaldo.
- `mapa.activos` trae `pv1/bess1` fijos con `lat: null`, sin relación con el diagrama.
- `POST /climate/geo/build` lanza un proceso Python que descarga GADM y hace cientos de consultas al archivo de Open-Meteo. Lo puede disparar **cualquier usuario autenticado**: exigir rol admin y limitar la frecuencia.

### [ ] C9. Código muerto relacionado: ajuste de pronóstico por alertas con LLM
- `Backend/services/agent/nodes/forecastAdjustNode.js` no se importa en ninguna parte.
- Si se conectara, un LLM devolvería **multiplicadores 0,5–2,0 por hora** sin base física ni validación, aplicados a P10/P50/P90. El respaldo por reglas usa factores fijos (0,95–0,55) sin calibrar.
- **Corrección:** eliminarlo, o documentarlo como experimento descartado. Si se quiere usar alertas IDEAM, que sea una variable de entrada del modelo de predicción evaluada con N3, no un multiplicador generado por un LLM.

---

## Áreas aún no auditadas en profundidad (pendiente de una próxima revisión)

| Área | Por qué importa |
|------|-----------------|
| Agentes LangGraph / `dashboardAgent.js` (469 l.) | Generan texto y alertas que el usuario puede tomar como diagnóstico; validar alucinaciones, costos y fallos del LLM |
| Generador sintético (`optimization/data/synthetic/`) | Hoy es la **única** fuente que calibra; si tiene sesgos, la calibración "funciona" por construcción |
| Experimentos A/B/C y `results/` | Reproducibilidad de cada cifra del capítulo (cruzar con `TRAZA_CIFRAS_CAPITULO.md`) |
| `monitoring/` (drift, ciclo de vida de calibración) | Si el drift dispara recalibraciones, hereda los problemas P1–P5 |
| Cobertura de pruebas | 30 tests Python, **1** test de backend, **0** tests de frontend; sin CI |
| Despliegue Raspberry (`DESPLIEGUE_RASPBERRY.md`) | Servicios, reinicio, backups de Mongo, recursos con torch + Gurobi |

---

## Registro de avance

| Punto | Fecha | Commit | Notas |
|-------|-------|--------|-------|
| | | | |
