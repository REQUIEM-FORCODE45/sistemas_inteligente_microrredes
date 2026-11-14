# Especificación Técnica de Implementación: `MOS v3` en Plataforma

**Destinatario**: Agente de Programación / VM Linux  
**Repositorio**: `sistemas_inteligente_microrredes`  
**Paquete de Artefactos**: `integracion_plataforma/mos_v3_integracion/`  
**Estado**: Especificación para Ejecución Hermética  

---

## 1. Reglas de Oro

1. **Aditivo y No Destructivo**: No borrar ni modificar los modelos anteriores (`mos`, `itransformer`, `openmeteo`). Los modelos retirados (`patchtst`, `timesfm`) permanecen retirados según el commit `bc94708`. Todos los tests y rutas vigentes deben seguir funcionando al 100%.
2. **Cero Reentrenamiento**: Todos los pesos neuronales (`.pt`), boosters LightGBM (`.txt`), pesos de stacking (`.json`) y calibraciones conformales (`.npz`) ya están entrenados y versionados en el paquete.
3. **Autocontenido**: No depender de parquets gigantes offline (`era5_v3.parquet` o `data/ecmwf/`). En producción / inferencia operativa, el modelo extrae el contexto reciente y el pronóstico NWP directamente de `OpenMeteoClient` (`_context_df` y `_proxy_df`), exactamente como hace `MOSClimateForecaster`.
4. **Monotonía y Físicos Garantizados**: Monotonía estricta $P_{10} \le P_{50} \le P_{90}$, noche solar exacta ($G_{\text{TOA}} < 1.0\text{ W/m}^2 \implies 0$), recorte $[0, 100]\%$ para humedad y nubes, y $\ge 0$ para radiación, viento y precipitación.

---

## 2. Tareas de Implementación

### Tarea 1: Paquetización del Módulo `optimization/prediction/mos_v3/`
Crear el subpaquete `optimization/prediction/mos_v3/` con la siguiente estructura:
- `optimization/prediction/mos_v3/__init__.py`
- `optimization/prediction/mos_v3/timexer.py` (copiar de `integracion_plataforma/mos_v3_integracion/reference/timexer.py`)
- `optimization/prediction/mos_v3/softs.py` (copiar de `integracion_plataforma/mos_v3_integracion/reference/softs.py`)
- `optimization/prediction/mos_v3/checkpoints/`:
  - `TimeXer_Heavy_MOS_best.pt`
  - `SOFTS_MOS_NWP_best.pt`
- `optimization/prediction/mos_v3/config/`:
  - `config_modelos.json`
  - `mos_v3_lean_stacking_config.json`
  - `cqr_deltas_72h_lean_fast.npz`
  - `cqr_deltas_72h_lean_optimal.npz`

### Tarea 2: Implementación de `MOSv3ClimateForecaster`
Crear `optimization/prediction/mos_v3_forecaster.py` heredando de `ClimateForecaster`.

#### 2.1. Carga Lazy y Selección de Perfil
- Argumento o variable de entorno `MOS_V3_PROFILE`:
  - `"fast2"` (**Predeterminado**): Ensamble convexo `TimeXer 256d Heavy` + `SOFTS 128d Local` + calibración conformal CQR. Latencia 37.3 ms en CPU, 1.803 kW de MAE en planta FV.
  - `"optimal"`: P50 de `fast2` inyectado directamente como feature `v1` en los boosters LightGBM existentes de `optimization/prediction/mos/models/` (prefiriendo los archivos `_v2.txt` cuando existan y el legado `.txt` en caso contrario, manteniendo `precipitation` en pass-through), ensamble convexo y CQR. Latencia 92 ms en CPU, #1 en 9 de 10 variables de clima.
- Cargar checkpoints de `mos_v3/checkpoints/` y configuración de `mos_v3/config/` (incluyendo `config_modelos.json` para `FEATURES`, `stats` y `clim` — recordando usar el diccionario `_TRANSFORMS` correcto y NO el campo corrupto `TRANSFORMS` del JSON) de forma perezosa (`_load_lazy()`) en la primera inferencia.
- Usar `torch.device("cuda" if torch.cuda.is_available() else "cpu")`.

#### 2.2. Construcción de Tensores en Tiempo Real
Para cualquier instante de predicción `anchor` y horizonte `horizon` (con `MAX_HORIZON_H = 72`, `L = 512`, `H = 72`):
1. **Contexto Histórico $L = 512$ horas**:
   - Extraer 512 horas previas a `anchor` usando `OpenMeteoClient` en **`wind_speed_unit="ms"`** (unidad SI por defecto del cliente) para las 10 `WEATHER_VARIABLES` + `wind_direction_100m`.
   - Calcular las 33 features oficiales (geometría solar $G_{\text{TOA}}$, $\sin\alpha$, componentes de viento $u, v, v^3$ en **$\text{m/s}$**, $k_t$, $k_{t,\text{roll3h}}$, $\Delta\text{cloud}_{1\text{h}}$, y las 10 transformaciones `__tr`).
   - Normalizar cada una de las 33 columnas con `stats[col]` de `config_modelos.json`: `(val - mean) / std`.
   - Tensor resultante: $\mathbf{X}_{\text{batch}} \in \mathbb{R}^{1 \times 512 \times 33}$.
2. **Covariables Futuras $H = 72$ horas**:
   - Extraer el pronóstico NWP de ECMWF (`models="ecmwf_ifs025"`) para las **10 variables meteorológicas** completas (incluyendo `wind_speed_100m` y `wind_speed_10m`!) usando **`wind_speed_unit="ms"`** (en modo `live` si `anchor is None` o `archive+live` en backtest, reutilizando la lógica de `_proxy_df` de `mos_forecaster.py`).
   - **¡CUIDADO CRÍTICO CON LAS UNIDADES!**:
     - En `Z_fut_26`, `wind_speed_100m` y `wind_speed_10m` deben estar en **$\text{m/s}$** para las redes neuronales (`TimeXer` y `SOFTS`).
     - Si se invoca el perfil `"optimal"` con LightGBM, los boosters fueron entrenados con viento ECMWF en **$\text{km/h}$**: pasar `w10_kmh = w10_ms * 3.6` (y `proxy_map["wind_speed_100m"] = w10_kmh * 1.3` para boosters v1 legado o `wind10_ecmwf = w10_kmh` para `_v2`), garantizando coherencia exacta con `mos_forecaster.py`.
   - Proyectar las 10 variables de NWP al espacio transformado `__tr` (`divide` por $G_{\text{TOA}}$ o $\sin\alpha$ con `MIND = {"ghi_toa": 10.0, "sin_elev": 0.1}`, `anomaly` restando la climatología horaria `clim[var][hora]`, o `none` para precipitación) y normalizar con `stats[f"{var}__tr"]`.
   - Calcular las 6 variables deterministas futuras normalizadas: $[G_{\text{TOA}}, \sin\alpha, \sin(\text{hora}), \cos(\text{hora}), \sin(\text{doy}), \cos(\text{doy})]$.
   - Extraer la persistencia causal de 24h desde el contexto histórico en espacio transformado y normalizado: $\mathbf{P}_{24\text{h}}(h) = \mathbf{Y}_{\text{hist}}[512 - 24 + (h \bmod 24)]$.
   - Concatenar para formar $\mathbf{Z}_{\text{fut}, 26} \in \mathbb{R}^{1 \times 72 \times 26}$.
   - Calcular anclas base:
     - `base_mos_heavy = NWP_CHANNEL_WEIGHTS * nwp_y + PERS_CHANNEL_WEIGHTS * pers_y` (para `TimeXer_Heavy_256d`).
     - `base_mos_local = 0.55 * nwp_y + 0.25 * pers_y` (para `SOFTS_128d`).

#### 2.3. Inferencia y Ensamble Convexo (`fast2`)
1. Inferencia `TimeXerMOS`: $\hat{\mathbf{Y}}_{\text{tx}} = \text{TimeXer}(\mathbf{X}, \mathbf{Z}_{\text{fut}}, \text{base}_{\text{heavy}})$.
2. Inferencia `SOFTSMOS`: $\hat{\mathbf{Y}}_{\text{sf}} = \text{SOFTS}(\mathbf{X}, \mathbf{Z}_{\text{fut}}, \text{base}_{\text{local}})$.
3. Desnormalizar ambas salidas a unidades físicas SI:
   - Invertir z-score: $y_{\text{tr}} = y_{\text{norm}} \cdot \text{std} + \text{mean}$.
   - Invertir transform: multiplicar por $G_{\text{TOA}} / \sin\alpha$ o sumar $\bar{v}_{\text{clim}}(\text{hora})$.
4. Ensamble en el simplex con los pesos de `mos_v3_lean_stacking_config.json`:
   $$\hat{\mathbf{Y}}_{\text{ens}}(c) = w_{\text{tx}, c} \cdot \hat{\mathbf{Y}}_{\text{tx}}(c) + (1 - w_{\text{tx}, c}) \cdot \hat{\mathbf{Y}}_{\text{sf}}(c)$$
5. Aplicar deltas conformales CQR de `cqr_deltas_72h_lean_fast.npz`:
   $$\tilde{P}_{10, c, h} = \min\big(\hat{P}_{50, c, h},\; \hat{P}_{10, c, h} - \delta_{c, h}\big)$$
   $$\tilde{P}_{90, c, h} = \max\big(\hat{P}_{50, c, h},\; \hat{P}_{90, c, h} + \delta_{c, h}\big)$$
6. Aplicar recortes físicos y noche solar.

#### 2.4. Salida del Predictor
Retornar un objeto `ClimateForecast`:
- `forecast.data`: `DataFrame` con las 10 columnas del contrato en unidades físicas SI para el cuantil $P_{50}$ (mediana).
- Atributos adjuntos: `forecast.p10` y `forecast.p90` conteniendo los DataFrames de los límites inferior y superior del intervalo de predicción conformal al 80%.

---

### Tarea 3: Registro en `forecaster.py` y `main.py`

1. **`optimization/prediction/forecaster.py` (líneas ~328-354)**:
   - Añadir rama de import perezoso para `"mos_v3"` (mismo patrón anti-ciclo que `"mos"` e `"itransformer"`) devolviendo `MOSv3ClimateForecaster(site_cfg)`.
   - Modificar la resolución por defecto en la línea 331:
     ```python
     name = (name or os.environ.get("FORECASTER") or "mos_v3").lower()
     ```
     (Si no se especifica, el sistema usa `"mos_v3"` de forma transparente).
   - Preservar `"mos"`, `"itransformer"` y `"openmeteo"` intactos (y mantener `"patchtst"` / `"timesfm"` retirados).
2. **`optimization/prediction/main.py` (línea 207)**:
   - Añadir `"mos_v3"` a `_OPERATIVOS`:
     ```python
     _OPERATIVOS = ("openmeteo", "mos", "itransformer", "mos_v3")
     ```

---

### Tarea 4: Integración en Backend y Frontend

1. **`Backend/routes/Front.js` (línea 125)**:
   - Actualizar el fallback de consulta de proveedor:
     ```javascript
     provider: req.query.provider || 'mos_v3',
     ```
2. **`Backend/services/forecastComparisonService.js` (línea 124)**:
   - Incluir `mos_v3` al ejecutar comparativas:
     `--providers mos_v3,mos,itransformer`
3. **`Frontend/GestionFront/src/Dashboard/pages/DashboardPage.jsx` (líneas 14-18 y 58)**:
   - Actualizar la lista `PROVIDERS` (manteniendo etiqueta limpia sin paréntesis para `MOS`, igual que el estilo vigente):
     ```javascript
     const PROVIDERS = [
       { id: 'mos_v3', label: 'MOS v3' },
       { id: 'mos', label: 'MOS' },
       { id: 'itransformer', label: 'iTransformer' },
       { id: 'openmeteo', label: 'Open-Meteo (NWP)' },
     ];
     ```
   - Iniciar el estado en `'mos_v3'`:
     ```javascript
     const [provider, setProvider] = useState('mos_v3');
     ```
4. **`Frontend/GestionFront/src/Dashboard/components/prediction/forecastColors.js`**:
   - Asignar color distintivo a `mos_v3` (p. ej. púrpura vibrante `'#7c3aed'`).
5. **`Frontend/GestionFront/src/Dashboard/components/prediction/ForecastMetricsTable.jsx` (línea 10)**:
   - Añadir `'mos_v3'` a `ALL_CONTENDERS`:
     `const ALL_CONTENDERS = ['mos_v3', 'mos', 'itransformer', 'ecmwf_crudo', 'persistence', 'climatology', 'arima'];`

---

### Tarea 5: Tests Automatizados Herméticos
Crear `optimization/tests/test_mos_v3_forecaster.py`:
1. `test_mos_v3_contract_shape_and_tz`: Verifica que la salida tenga exactamente 72 filas (o las pedidas según `days`), las 10 `WEATHER_VARIABLES`, índice tz-aware y sin valores NaN o infinitos.
2. `test_mos_v3_quantile_monotonicity`: Verifica que para las 10 variables y las 72 horas se cumpla estrictamente $P_{10} \le P_{50} \le P_{90}$.
3. `test_mos_v3_physical_bounds`: Verifica que radiación, viento y precipitación sean $\ge 0$, que humedad y nubes estén en $[0, 100]\%$, y que la radiación sea 0.0 cuando $G_{\text{TOA}} < 1.0\text{ W/m}^2$.
4. `test_mos_v3_profile_selection_and_default`: Verifica que `get_climate_provider()` devuelva `"mos_v3"` por defecto (sin `FORECASTER` env var), y que se puedan instanciar los perfiles `fast2` y `optimal`.
5. `test_no_regression_legacy_providers`: Verifica que `FORECASTER=mos`, `FORECASTER=itransformer`, `FORECASTER=openmeteo` sigan funcionando y que `test_forecaster.py` existente siga pasando en su totalidad.
