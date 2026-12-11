# Plan de corrección — Auditoría integral 2026-12-10

> Origen: análisis de solo lectura de todo el repositorio (Backend, Frontend, optimization).
> Estado: **pendiente** — ningún punto se ha aplicado todavía.
> Convención: cada punto trae *problema → archivo → corrección propuesta → criterio de verificación*.
> Marcar `[x]` al cerrar y anotar commit/fecha.
>
> **Revisión 2026-12-11:** tras la revisión técnica profunda (predicción, optimización y flujo diagrama↔MQTT) se corrigieron M3 (prioridad bajada a media, diagnóstico precisado) y O5 (ahora confirmado). Los hallazgos nuevos de esa revisión están en [`PLAN_CORRECCION_TECNICA_PREDICCION_OPTIMIZACION_2026-12.md`](PLAN_CORRECCION_TECNICA_PREDICCION_OPTIMIZACION_2026-12.md).

## Limitaciones de la auditoría (a tener en cuenta)

- No se ejecutaron `pytest` ni `yarn lint` (faltaban `pyomo` y `node_modules`; además escriben en el repo).
- El punto A2 (ObjectId sin `new`) es de **alta confianza** por la versión de bson del lockfile (6.10.4), pero no se ejecutó: verificarlo primero.
- No se revisó el contenido del historial de git en busca de credenciales (solo se confirmó que nunca se commiteó un `.env`).

## Orden recomendado

| Fase | Bloque | Motivo | Esfuerzo estimado |
|------|--------|--------|-------------------|
| 1 | S — Seguridad crítica (S1–S7) | Escalada de privilegios y fugas de datos | 1–2 días |
| 2 | M — Correctitud del modelo/MPC (M1–M2; M3 de prioridad media) | **Cambian los números reportados en la tesis** | 1 día + re-correr experimentos |
| 3 | A — Errores funcionales (A1–A4) | Funciones que hoy no hacen lo que dicen | 1 día |
| 4 | R — Fiabilidad y arquitectura (R1–R10) | Robustez en el despliegue (Pi) | 2 días |
| 5 | O — Modelo de optimización: transparencia (O1–O6) | Defensa metodológica | 1 día |
| 6 | Q — Reproducibilidad y calidad (Q1–Q8) | Entrega final de calidad | 1–2 días |

Después de la Fase 2: **re-ejecutar** Exp A/B y las validaciones de la plataforma que usen el lazo en vivo, y actualizar las cifras del informe si cambian.

---

## Fase 1 — Seguridad crítica

### [ ] S1. Auto-registro como administrador
- **Problema:** `POST /api/auth/new` es público y acepta `role` del body; cualquiera se registra como `admin`.
- **Archivo:** `Backend/controllers/auth.js:20-25`
- **Corrección:** ignorar `role` del body en el registro (siempre `'user'`). La asignación de rol solo por un admin vía `PUT /users/:id`. Crear el primer admin con un script/seed.
- **Verificación:** test: `POST /auth/new {role:'admin'}` → usuario creado con `role:'user'`.

### [ ] S2. Gestión de usuarios sin control de rol
- **Problema:** `GET/PUT/DELETE /api/auth/users` solo exigen JWT; cualquier usuario lista correos, se asciende a admin o borra a otros.
- **Archivo:** `Backend/routes/auth.js:25-29`, `Backend/controllers/auth.js` (`updateUser`, `deleteUser`)
- **Corrección:** middleware `requireRole('admin')` en las tres rutas. Validar `role` contra el enum en `updateUser`. Impedir que un admin se borre/degrade a sí mismo si es el último admin.
- **Verificación:** tests: usuario normal → 403 en las tres rutas; admin → 200.

### [ ] S3. Fuga de datos sin autenticación en `request_dashboard_spec`
- **Problema:** el handler no exige token y, si no hay sensores autorizados, usa `payload.userId` enviado por el cliente → devuelve sensores y 12 lecturas de otro usuario (y consume LLM).
- **Archivos:** `Backend/app.js:211-244`, `Backend/services/dashboardAgent.js:449`
- **Corrección:** rechazar si `!socket.userPayload`; usar siempre `authPayload.uid`, nunca `payload.userId`; eliminar el fallback `AuthorizedDevice.find({ userId })` o restringirlo al uid autenticado. Añadir rate-limit por socket.
- **Verificación:** socket sin token → `dashboard_spec_error`; socket con `userId` ajeno → solo ve sus sensores.

### [ ] S4. Resultados de optimización difundidos a todos los sockets
- **Problema:** `io.emit(...)` en el ciclo MPC y en `predictionPipeline`/`ioBus` llega a todos los clientes, incluso sockets sin token.
- **Archivos:** `Backend/services/mpcScheduler.js` (emits, p. ej. l. 340), `Backend/services/ioBus.js`, `Backend/services/predictionPipeline.js`, `Backend/app.js:104`
- **Corrección:** middleware `io.use()` que rechace conexiones sin JWT válido; emitir a una room por usuario (`user:<uid>`) o por job (`job:<jobId>`) que el iniciador se une; el ciclo automático emite a la room de admins/operadores.
- **Verificación:** cliente sin token no conecta; usuario B no recibe `optimization_result` del job de A.

### [ ] S5. API de predicción expuesta sin auth + traversal hacia `pickle.load`
- **Problema:** FastAPI escucha en `0.0.0.0` en el Pi, CORS `*`, sin auth. `sensor_id` sin validar arma la ruta `.pkl` que se deserializa con `pickle.load`.
- **Archivos:** `deploy_pi.sh:213`, `optimization/prediction/main.py:19-24`, `optimization/calibration/service.py:324-337`, proxies en `Backend/routes/Front.js:83-114`
- **Corrección:**
  1. Bind a `127.0.0.1` (solo Node la consume).
  2. Validar `sensor_id` con regex estricta (`^[A-Za-z0-9_-]{1,64}$`) en FastAPI y en Node; verificar con `os.path.realpath` que la ruta quede dentro de `ARTIFACT_DIR`.
  3. En Node, comprobar `canAccessSensor` antes de proxyar `/prediction/sensor` y `/prediction/calibrated`.
  4. Opcional: token compartido Node↔Python por header.
  5. `site_id`: validar contra la lista de YAML existentes.
- **Verificación:** `sensor_id=../../x` → 400; desde otra máquina de la LAN el puerto 8000 no responde.

### [ ] S6. MQTT sin autenticación ni TLS, broker fijo en código
- **Problema:** `mqtt://34.69.148.115` hardcodeado, sin credenciales; cualquiera que conozca un ID publica lecturas falsas.
- **Archivo:** `Backend/services/mqttService.js:28`
- **Corrección:** `MQTT_URL`, `MQTT_USER`, `MQTT_PASS` por `.env`; habilitar auth/ACL en el broker (por sensor: solo puede publicar en `DataSensor/<su_id>`); TLS (`mqtts://`) si sale a internet. Validar payload (objeto plano, tamaño máximo, sin `_id`).
- **Verificación:** publicar sin credenciales es rechazado por el broker; payload > N KB se descarta.

### [ ] S7. Endpoints operativos sin control de rol (complemento)
- **Problema:** cualquier usuario puede arrancar/parar el MPC, forzar el reinicio del ciclo de otro, lanzar Exp A, la comparativa de 12 h y el build del mapa.
- **Archivo:** `Backend/routes/Front.js:19-64, 207-225, 256-263, 284-290, 398-406`
- **Corrección:** `requireRole('admin','operator')` en esas rutas; validar `days`/`months` con rango (p. ej. 1–60 / 1–36).
- **Verificación:** usuario `user` → 403.

---

## Fase 2 — Correctitud del modelo / MPC (impacta resultados)

### [ ] M1. Tarifa ToU desalineada con la hora real (plataforma en vivo)
- **Problema:** el frontend arma un vector de 24 h indexado desde medianoche, pero el solver interpreta `t=0` como la hora actual (los pronósticos se desplazan a "ahora"). Optimizando a las 14:00, esa hora recibe tarifa valle (45).
- **Archivos:** `Frontend/GestionFront/src/Dashboard/components/diagram/DiagramOptimizationPanel.jsx:86-88`, `Backend/services/mpcScheduler.js` (armado del job), `optimization/solver/model_builder.py:1244-1249`
- **Corrección (recomendada):** que el job lleve `start_hour` (hora local `SITE_TZ` del primer período) y que el solver rote el perfil: `grid_e[t] = perfil[(start_hour + t) % 24]`. Alternativa: rotarlo en Node antes de encolar. Hacer lo mismo para cualquier perfil horario futuro.
- **Verificación:** test unitario: `start_hour=14`, perfil ToU → `grid_e[0]==80`, `grid_e[5]==140` (19:00). El backtest (que ya indexa por hora real) debe dar los mismos resultados.

### [ ] M2. Estado inicial del diésel tomado del final del horizonte anterior
- **Problema:** `getInitialDieselKw` usa la hora máxima (h=24) del plan anterior como potencia "actual" para rampa/arranque. En MPC deslizante debe ser la potencia aplicada en el período en curso (h=1 del plan anterior, o la que corresponda al tiempo transcurrido).
- **Archivo:** `Backend/services/mpcScheduler.js:66-83` (l. 72)
- **Corrección:** tomar la entrada con `hour === 1` (o indexar por `floor(minutos transcurridos / time_step) + 1`, acotado). Mejor aún: si hay medición real del diésel, usarla.
- **Verificación:** test con plan sintético donde h1=120 kW y h24=0 → `initial_diesel_kw == 120`.

### [ ] M3. SOC inicial de la batería: límites incorrectos y respaldo silencioso — **prioridad media** (corregido 2026-12-11)
- **Diagnóstico precisado:** el predictor BESS (`optimization/prediction/sensor_predictor.py:73-82`) devuelve una serie **constante** = último SOC medido, en **%** (`soc_pct`). Por eso tomar h=23 en `predictionPipeline.js` **no cambia el número hoy**, y dividir /100 en `mpcScheduler.js` **es correcto**. La versión anterior de este punto sobrestimaba el impacto.
- **Problemas que sí quedan:**
  1. Se acota a [0.05, 0.95] en lugar de `[soc_min, soc_max]` de la batería → con SOC medido < soc_min el `soc_init` puede volver infactible el MILP (o forzar carga).
  2. Si el sensor tiene < 5 lecturas en 3 días, el predictor usa **50 % sin avisar** (`sensor_predictor.py:76-77`).
  3. Fragilidad: `lastBessSoc` se sobrescribe por hora; si el predictor deja de ser constante, el bug de h=23 se activa.
- **Archivos:** `Backend/services/predictionPipeline.js:105-125`, `Backend/services/mpcScheduler.js:448-453`, `optimization/prediction/sensor_predictor.py:73-82`
- **Corrección:** tomar `values[0]` (o, mejor, la última **medición** real — ver T-MPC1 del plan técnico); acotar a `[soc_min, soc_max]` con warning; reemplazar el 50 % silencioso por un warning en la respuesta y usar el `initial_soc` del diagrama como respaldo declarado.
- **Verificación:** SOC medido 10 % con soc_min 0.2 → `initial_soc = 0.2` + warning; sensor sin lecturas → `initial_soc` del diagrama + warning visible en el resultado.

**Tras M1–M3:** re-correr las optimizaciones de validación de la plataforma (`integracion_plataforma/validacion`, `sld_validacion_*`) y comparar contra las cifras previas; documentar la diferencia.

---

## Fase 3 — Errores funcionales

### [ ] A1. Detección por tasa de cambio nunca dispara (compara la lectura consigo misma)
- **Problema:** el worker lee el historial después del insert → `history[0]` es la lectura actual. Igual en el análisis bajo demanda (`currentPayload = history[0]` y `history` lo incluye). El Z-score también incluye el punto evaluado.
- **Archivos:** `Backend/services/analysis/analysisWorker.js:19-25`, `Backend/app.js:168-175`, `Backend/services/analysis/strategies/RateOfChangeStrategy.js:15`, `ZScoreStrategy.js`
- **Corrección:** excluir del historial el documento actual (por `_id`) antes de pasar a las estrategias: `history = docs.filter(d => String(d._id) !== String(payload._id))`.
- **Verificación:** test: lectura 100 tras historial en 10 → `RateOfChange.anomalia_detectada === true`.

### [ ] A2. Listado de sensores roto para no-admin (alta confianza, verificar)
- **Problema:** `mongoose.Types.ObjectId(userId)` sin `new` lanza `TypeError` con bson 6.
- **Archivo:** `Backend/helpers/deviceAuthorization.js:37`
- **Corrección:** `new mongoose.Types.ObjectId(String(userId))`.
- **Verificación:** añadir al test P5 un `GET /sensors` con usuario no-admin → 200 con sus sensores.

### [ ] A3. Un 0 en el diagrama se reemplaza por el default
- **Problema:** defaults con `||`: SOC 0 % → 80 %, mínimo diésel 0 → 50 kW, capacidades 0 → default.
- **Archivo:** `Frontend/GestionFront/src/Dashboard/components/diagram/DiagramOptimizationPanel.jsx:23, 29, 39-40, 63, 93, 98, 112`
- **Corrección:** usar `??` y helper `num(v, def)` que distinga vacío/`null` de `0`. Revisar coherencia con la "regla del 0" de los cambios 13/14 (donde 0 = no declarado) y documentar qué campos admiten 0.
- **Verificación:** test del mapper: `minCapacity: 0` → `min_kw: 0`; `chargeLevel: 0` → `initial_soc: 0` (+ preflight si < soc_min).

### [ ] A4. Registro muestra "éxito" aunque la validación falle
- **Problema:** `validate` responde 200 con `ok:false`; el frontend no revisa `ok`.
- **Archivos:** `Backend/middleware/validateCampo.js:8`, `Frontend/GestionFront/Hooks/UseAuthSystem.js:40`
- **Corrección:** `res.status(400)` en `validate`; en el front, mostrar el primer error de `errors`.
- **Verificación:** registro con email inválido → mensaje de error en UI.

---

## Fase 4 — Fiabilidad y arquitectura

### [ ] R1. Cola BullMQ `optimization-queue` sin consumidor
- **Problema:** cada ciclo añade un job que nadie procesa → crece sin límite en Redis.
- **Archivo:** `Backend/services/optimizationService.js:48-71`
- **Corrección:** eliminar el `queue.add` (el transporte real es la lista `optimization:pending`) o migrar todo a BullMQ con un único consumidor. Limpiar las claves `bull:optimization-queue:*` existentes.
- **Verificación:** `redis-cli LLEN bull:optimization-queue:wait` no crece tras varios ciclos.

### [ ] R2. Cola LIFO y jobs obsoletos
- **Problema:** Node `RPUSH` + Python `BRPOP` = LIFO. Con backlog o daemon + `run_once` simultáneos se procesa un job viejo que sobrescribe `optimization:latest`.
- **Archivos:** `optimization/solver/run_once.py:39`, `optimization/solver/main.py:74`, `Backend/services/optimizationService.js:74`
- **Corrección:** usar `BLPOP` (FIFO) o, mejor, que `run_once` reciba el `job_id` por argumento y lea `optimization:job:<id>`. Descartar jobs con antigüedad > N min. Escribir `latest` solo si el job es más reciente que el actual (comparar timestamp).
- **Verificación:** encolar 2 jobs, ejecutar `run_once` → procesa el pedido, `latest` refleja el más nuevo.

### [ ] R3. Daemon y `run_once` divergen
- **Problema:** `solver/main.py` no escribe `optimization:latest` ni inyecta el `fuel` del sitio.
- **Corrección:** extraer una función común `process_job(r, job_data)` usada por ambos.
- **Verificación:** mismo job por ambas vías → mismo resultado y mismas claves en Redis.

### [ ] R4. Redis no reconecta tras 2 intentos
- **Problema:** `retryStrategy` devuelve `null` a la 3.ª → conexión muerta hasta reiniciar Node.
- **Archivos:** `Backend/services/queueService.js:17`, `Backend/services/optimizationService.js:21`
- **Corrección:** backoff acotado indefinido: `return Math.min(times * 1000, 30000)`; seguir silenciando logs.
- **Verificación:** `docker restart microrred-redis` → el backend recupera sin reinicio.

### [ ] R5. Carrera en el ciclo MPC
- **Problema:** `/optimization/trigger` hace `cleanupPoll()+resetMpcCycle()` mientras el ciclo anterior aún está en fase de predicción → dos ciclos concurrentes; el viejo pone `mpcRunning=false` al terminar.
- **Archivos:** `Backend/routes/Front.js:19-28`, `Backend/services/mpcScheduler.js`
- **Corrección:** token de ciclo (`cycleId`); solo el ciclo vigente puede cambiar `mpcRunning` o emitir resultados; los ciclos cancelados abortan tras cada `await`.
- **Verificación:** dos triggers seguidos → un solo resultado emitido (el último).

### [ ] R6. LLM invocado por cada lectura MQTT
- **Problema:** cada insert → worker → `runAgent` → llamada al LLM. Costo y latencia sin límite.
- **Archivo:** `Backend/services/analysis/analysisWorker.js:42-46`
- **Corrección:** invocar el agente solo si `nivel_alerta !== 'normal'` y con throttle por sensor (p. ej. 1 cada 10 min); variable `.env` para desactivarlo.
- **Verificación:** con 1 msg/s normal, 0 llamadas LLM.

### [ ] R7. Impacto de borrado busca calibraciones en la carpeta equivocada
- **Problema:** busca en `optimization/results/*/calibrated`, pero se guardan en `results/pasto_narino/calibrated`.
- **Archivo:** `Backend/services/sensorDeleteImpact.js:12`
- **Corrección:** `path.join(__dirname,'..','..','results')`; idealmente una constante compartida con `routes/Front.js:141` y `calibration/service.py:48` (que además fija `pasto_narino` en vez de usar `site_id`).
- **Verificación:** sensor calibrado → `impact.artefactos` no vacío.

### [ ] R8. Arranque y apagado sin manejo de errores
- **Problemas:** `startInfrastructure()` sin `catch`; `MongoDatabase.connect` traga el error y la app sigue; cliente MQTT sin handler `error`; `SIGTERM` no termina el proceso ni cierra el server; sin `SIGINT`; `dotenv` se carga después de varios `require` (frágil).
- **Archivos:** `Backend/app.js:14, 53-81, 247`, `Backend/data/database.js`, `Backend/services/mqttService.js`
- **Corrección:** `require('dotenv').config()` en la primera línea; `connect` relanza y el arranque aborta con `process.exit(1)` (pm2 reinicia); `client.on('error', ...)`; apagado ordenado con `server.close()` y `process.exit(0)`; validar variables obligatorias (`PORT`, `SECRET_JWT_SEED`, `MONGO_URL`).
- **Verificación:** Mongo caído al arrancar → salida con mensaje claro; `kill -TERM` termina en < 5 s.

### [ ] R9. Tokens JWT
- **Problemas:** `renewToken` reemite sin consultar la BD (usuario borrado/degradado renueva indefinidamente); `token` como global implícita; el frontend nunca usa `/renew`; el rol vive en el token (cambios de rol no aplican hasta re-login); sockets validan el token solo al conectar.
- **Archivos:** `Backend/controllers/auth.js:90-107`, `Backend/middleware/validateJwt.js`, `Frontend/GestionFront/src/api/grid-api.js`
- **Corrección:** en `renewToken` buscar el usuario en BD (existe, activo, rol actual); `const token`; renovación proactiva en el front antes de expirar; desconectar sockets al expirar (`exp` del payload).
- **Verificación:** usuario borrado → `/renew` 401.

### [ ] R10. Modelos y endpoints con validación débil
- `Usuario`: `require` → `required`; añadir `active` y `timestamps: true`; email `lowercase/trim` (`Backend/data/models/Usuario.js`).
- `Device`: quitar `getColombiaDate` (guardar UTC, como ya se hizo en cambio 19) y ampliar el `enum` de `type` a los tipos reales (weather, wind, bess, load…) (`Backend/data/models/Device.js:3-16`).
- `GET /sensors_data/:id/:limit`: tope (p. ej. 5000) (`Backend/controllers/Front.js:79`).
- No devolver `error` interno al cliente (`loginUser` devuelve el objeto `error`; varios `err.message`).
- `registerNewSensor`: validar `name` y `type`.
- FastAPI: devolver códigos HTTP de error (hoy responde 200 con `{"status":"error"}`); `/predict/sensor` es GET con efecto lateral (calibra) → separar.
- `exec` de experimentos: `maxBuffer` explícito en `experimentService.runExperimentA` (default 1 MB puede matar el proceso); citar rutas en `exec` del solver (espacios en ruta).

---

## Fase 5 — Modelo de optimización: transparencia metodológica

### [ ] O1. SOC terminal fijo
- `SOC_TERM_PEN = 300`, `SOC_TARGET_FRAC = 0.65` hardcodeados (`optimization/solver/model_builder.py:1175-1176`). Hacerlos parámetros del job/sitio, reportarlos en la salida (`cost_breakdown`/eco) y justificarlos en el documento.

### [ ] O2. Rampa en el arranque
- Al pasar de apagado a encendido la potencia puede saltar a `max_kw`, aunque el comentario dice "0 → mínimo técnico". Decidir el criterio (p. ej. `P[t] ≤ min_kw + ramp` al arrancar) e implementarlo o corregir el comentario y la documentación.

### [ ] O3. Pronóstico más corto que el horizonte
- PV/viento/carga valen 0 sin aviso si la serie es corta (`_band_at` y accesos con `t < len(...)`). Añadir warning declarado (o error) cuando `len(pred) < horizon`.

### [ ] O4. `scenario_results.total_power_kw` engañoso
- Suma kW de 24 h y mezcla diésel con importación neta (`model_builder.py:200-222`). Renombrar a `energia_kwh` con `dt` y separar componentes.

### [ ] O5. Capacidad PV del diagrama ignorada con banda — **confirmado** (2026-12-11)
- Con `predictions_pv_band`, el tamaño de los paneles del diagrama no influye. **Confirmado:** `/predict/power` (`optimization/prediction/power_forecast.py:69-94`) usa la planta del sitio (`pv.capacity_kwp` del YAML, 50 kWp) o la planta calibrada por defecto, sin recibir la capacidad del diagrama; tampoco usa el `site_id` al cargar la planta calibrada (`load_calibrated_plant()` sin argumentos, l. 79).
- **Corrección:** escalar la banda por `Σ max_kw` del diagrama / `capacity_kwp` del sitio (y declararlo en el eco), o enviar la capacidad al endpoint; pasar `site_id` a `default_calibration_path`.
- **Verificación:** duplicar la capacidad PV en el diagrama duplica la banda PV que llega al solver; el eco muestra el factor aplicado.

### [ ] O6. Sustituciones silenciosas de parámetros
- `fuel_cost == 100` y coeficientes "legacy" `(0.001, 0.5, 0.5)` se reemplazan por los del sitio/Willans sin distinguir un valor real del operador. Emitir warning cuando ocurra; quitar los nonant duplicados de `SW_S` (se añaden dos veces).

---

## Fase 6 — Reproducibilidad y calidad

- [ ] **Q1.** Fijar versiones exactas: `requirements.txt` → `requirements.lock` (pip-tools / `pip freeze`), incluir `torch` (CPU) y anotar versión de Gurobi/HiGHS usada en los experimentos.
- [ ] **Q2.** Binarios en git: mover `.pt`, `.zip`, `.mat` grandes a Git LFS o a un release; eliminar duplicados (`modelo_b.pt` ×2, `modelo_patchtst_pasto.zip` vs `patchtst_best.pt`, `results.zip`). Nota: reescribir historial es destructivo — hacerlo solo con respaldo.
- [ ] **Q3.** CI mínima (GitHub Actions): `pytest` (con HiGHS, sin Gurobi), `node --test` con Mongo en contenedor, `yarn lint` y `yarn build`.
- [ ] **Q4.** Tests nuevos para cada corrección de las fases 1–3 (autorización, ToU rotada, estado inicial MPC, anomalías, mapper con ceros). Tests de Frontend (Vitest) al menos para `TOPOLOGY_MAPPERS` y `deviceTypes`.
- [ ] **Q5.** Frontend: un solo lockfile (`yarn.lock`; borrar `package-lock.json`); quitar dependencias sobrantes (`card`, `redux-devtools-extension`, `shadcn-ui`, `plotly.js-dist-min` si sigue el script global); `JSON.parse` de localStorage con `try` (`authSlice.js:5`); sacar el efecto `localStorage` del reducer `logout`.
- [ ] **Q6.** Unificar sockets del frontend (hoy 4 conexiones independientes) en un proveedor único con reconexión y token actualizado.
- [ ] **Q7.** Limpieza: `Backend/pruebas.js` (contiene JSON, no es JS válido) → mover a `tests/fixtures/*.json`; quitar `saveToDatabase` sin uso en `mqttService.js`; agregar `"scripts"` (`start`, `dev`, `test`) a `Backend/package.json`.
- [ ] **Q8.** nginx/Docker: cabeceras de seguridad (`X-Content-Type-Options`, `X-Frame-Options`, CSP básica), `X-Forwarded-For`; CORS REST con lista explícita en producción (hoy default `*`); README raíz con arranque, variables `.env` requeridas y arquitectura.

---

## Registro de avance

| Punto | Fecha | Commit | Notas |
|-------|-------|--------|-------|
| | | | |
