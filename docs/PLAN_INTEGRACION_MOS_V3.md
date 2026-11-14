# Plan Maestro de Integración: Predictor Operacional `MOS v3` en la Plataforma

**Proyecto**: Gestión Energética Inteligente en Microrredes (Pasto, Nariño)  
**Objetivo**: Integrar `MOS v3` (`TimeXer + SOFTS + CQR`) como el modelo predictor operacional **principal (por defecto)** en la plataforma, manteniendo compatibilidad total con los modelos activos previos (`mos`, `itransformer`, `openmeteo`; `patchtst` permanece retirado según `bc94708`).  
**Perfil Operativo por Defecto**: `fast2` (`TimeXer 256d Heavy + SOFTS 128d Local + CQR Conformal`)  
**Perfil Secundario Disponible**: `optimal` (`fast2 + LightGBM Directo + CQR Conformal`)  
**Paquete Versionado de Artefactos**: [`integracion_plataforma/mos_v3_integracion/`](../integracion_plataforma/mos_v3_integracion/)  

---

## 1. Motivación Científica y Razones del Cambio a MOS v3

### 1.1. Diagnóstico del Estado Previo (`LightGBM MOS v2` e `iTransformer v1`)
La plataforma contaba con dos aproximaciones previas para predicción meteorológica multi-horizonte ($H = 72\text{ h}$):
1. **`iTransformer v1` (Deep Learning Puro, sin pronóstico numérico NWP)**:
   - Sufría de desfase temporal (*lag*) y error elevado en radiación solar (MAE en planta FV de $3.042\text{ kW}$ sobre una instalación de $100\text{ kWp}$).
   - Aunque emitía cuantiles, sus intervalos de predicción no estaban calibrados conformalmente, arrojando un ancho medio excesivo ($\text{MPIW} = 18.00\text{ kW}$) que sobredimensionaba innecesariamente las reservas en el despacho del MPC.
2. **`LightGBM MOS v2` (Machine Learning Tradicional de Árboles con NWP ECMWF)**:
   - Logró reducir el error a $2.501\text{ kW}$ de MAE en potencia FV al utilizar el pronóstico físico de ECMWF y el iTransformer como feature $v_1$.
   - **Limitación crítica**: Era un modelo puramente determinista / puntual ($P_{50}$), sin capacidad nativa de cuantificación de incertidumbre probabilística ($P_{10}, P_{90}$).
   - Dependía de un pipeline híbrido secuencial complejo y vulnerable a desalineaciones de unidades (como el hallazgo de escala en viento $v^3$).

### 1.2. Avances Clave Desarrollados en `MOS v3`
1. **Fusión de Arquitecturas de Frontera (NeurIPS 2024)**:
   - **`TimeXerMOS` (256d Heavy, 3.42M params)**: Segmenta la serie histórica endógena en parches temporales ($P = 16\text{ h}$) para capturar dinámicas rápidas locales, e inyecta las covariables futuras del modelo físico global de ECMWF mediante Atención Cruzada (*Cross-Attention*) sobre un Token Global por variable.
   - **`SOFTSMOS` (128d Local, 1.12M params)**: Aplica una Descomposición Causal Biescala ($K = 12\text{ h}$) separando la tendencia suave de las fluctuaciones de alta frecuencia, y fusiona los canales con un Núcleo Estrella (*STAR Module*) de complejidad lineal $\mathcal{O}(C)$.
2. **Eliminación del Sobreajuste de Redes Gigantes**:
   - Se evaluó una variante `SOFTS Heavy` de 5.0M de parámetros, pero sobreajustó en el conjunto de prueba (MAE FV $1.908\text{ kW}$). La versión `SOFTS 128d` (1.12M params) resultó ser más limpia, generalizable y robusta (MAE FV $1.867\text{ kW}$).
3. **Pérdida Compuesta Anti-Lag (`HybridForecastLoss`)**:
   - Combina pérdida cuantílica ponderada (`PinballLoss`), descomposición de tendencia con gradiente detenido (`DBLoss`, NeurIPS 2025) y preservación morfológica de rampas (`RampMorphologyLoss`), erradicando el colapso de varianza en nubosidad y viento.
4. **Calibración Conformal Cuantílica Adaptativa por Horizonte (`CQR`)**:
   - Ajusta los cuantiles $P_{10}$ y $P_{90}$ para garantizar matemáticamente una cobertura $\ge 80\%$ en datos futuros intercambiables, reduciendo el ancho medio de banda en un **$42.9\%$** comparado con `iTransformer v1`.

---

## 2. Comparativa Completa de los 6 Modelos Evaluados

Evaluación rigurosa sobre el conjunto canónico de prueba disjunto (**julio a diciembre de 2025**, 28,800 horas de inferencia / 400 ventanas de 72 horas) comparado contra la verdad terreno de reanálisis `ERA5`:

### 2.1. Desempeño en Potencia Fotovoltaica de la Microrred (Instalación de 100 kWp, simulación física con `pvlib`)

| Modelo Predictor | MAE [kW] | RMSE [kW] | Ramp MAE [kW/h] | Correlación ($r$) | Cobertura $P_{10}\text{–}P_{90}$ | MPIW [kW] | Latencia CPU | Latencia GPU |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **01. `iTransformer v1`** | 3.042 kW | 5.948 kW | 2.457 kW/h | 0.9640 | 91.6 % | 18.00 kW | 14.7 ms | 12.5 ms |
| **02. `LightGBM MOS v2`** | 2.501 kW | 4.935 kW | 2.738 kW/h | 0.9766 | *Sin cuantiles* | *0.00 kW* | 28.5 ms | 28.5 ms |
| **03. `SOFTS Heavy 256d`** *(5.0M, sobreajustado)* | 1.908 kW | 3.812 kW | 2.215 kW/h | 0.9842 | 87.2 % | 10.95 kW | 96.8 ms | 37.8 ms |
| **04. `SOFTS 128d Local`** *(1.12M, limpio)* | 1.867 kW | 3.754 kW | 2.189 kW/h | 0.9850 | 88.9 % | 10.62 kW | 39.1 ms | 21.9 ms |
| **05. `MOS v3 Fast` (`fast2`)** 🥇 *(TX256 + SF128 + CQR)* | **1.803 kW** | **3.622 kW** | **2.133 kW/h** | **0.9863** | **90.6 %** | **10.27 kW** | **37.3 ms** | **19.9 ms** |
| **06. `MOS v3 Optimal`** 🥈 *(TX256 + SF128 + LGBM + CQR)* | **1.827 kW** | **3.659 kW** | **2.138 kW/h** | **0.9859** | **89.4 %** | **10.31 kW** | **92.4 ms** | **56.1 ms** |

> **Conclusión Fotovoltaica**: `MOS v3 Fast` (`fast2`) alcanza el **#1 absoluto en potencia fotovoltaica** reduciendo el error en un **$27.9\%$ frente al MOS v2** de producción y en un **$40.7\%$ frente a iTransformer v1**, con una latencia de apenas **$37.3\text{ ms}$ en CPU**, lo que lo convierte en el candidato ideal para ser el **modelo predeterminado de la plataforma**.

---

### 2.2. Desempeño por Variable Meteorológica (MAE contra ERA5)

| Variable Meteorológica | `iTransformer v1` | `ECMWF Crudo` (IFS) | `LightGBM v2` (Prod) | `MOS v3 Fast` (`fast2`) | **`MOS v3 Optimal`** 🥇 | Mejor Modelo |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **GHI** (`W/m²`) | 51.18 | 30.93 | 29.30 | 28.89 | **28.12** 🥇 | `MOS v3 Optimal` |
| **DNI** (`W/m²`) | 95.09 | 64.09 | 60.12 | 56.10 | **53.89** 🥇 | `MOS v3 Optimal` |
| **DHI** (`W/m²`) | 22.03 | 27.26 | 19.38 | 19.58 | **18.21** 🥇 | `MOS v3 Optimal` |
| **Temperatura 2m** (`°C`) | 0.889 | 1.074 | 0.601 | 0.565 | **0.557** 🥇 | `MOS v3 Optimal` |
| **Humedad Relativa** (`%`) | 6.52 | 7.38 | 4.52 | 4.34 | **4.24** 🥇 | `MOS v3 Optimal` |
| **Nubosidad** (`%`) | 14.59 *(sin var)* | 29.10 | 15.13 | **13.34** 🥇 | **13.34** 🥇 | `MOS v3` (Empate) |
| **Viento 100m** (`m/s`) | 0.585 | 2.776 | 0.618 | 0.534 | **0.520** 🥇 | `MOS v3 Optimal` |
| **Viento 10m** (`m/s`) | 0.388 | 1.618 | 0.369 | 0.356 | **0.345** 🥇 | `MOS v3 Optimal` |
| **Presión Superficial** (`hPa`) | 0.781 | 1.722 | 0.412 | 0.388 | **0.378** 🥇 | `MOS v3 Optimal` |
| **Precipitación** (`mm`) | 0.378 | 0.355 | 0.355 | 0.354 | **0.342** 🥇 | `MOS v3 Optimal` |

> **Conclusión Meteorológica**: `MOS v3 Optimal` es el **#1 en 9 de las 10 variables meteorológicas**, superando a todos los modelos de Machine Learning y al modelo físico crudo de ECMWF. Queda integrado como perfil opcional de alta precisión para estudios climáticos y análisis detallados.

---

## 3. Arquitectura y Pesos de Ensamble de los Perfiles

### 3.1. Perfil `fast2` (Predeterminado)
Ensamble puramente neuronal de dos modelos con distinta escala y topología:
$$\hat{\mathbf{Y}}_{\text{fast2}}(c) = w_{\text{tx}, c} \cdot \hat{\mathbf{Y}}_{\text{TimeXer256}}(c) + (1 - w_{\text{tx}, c}) \cdot \hat{\mathbf{Y}}_{\text{SOFTS128}}(c)$$

Pesos convexos optimizados en validación (`mos_v3_lean_stacking_config.json`):
- `shortwave_radiation` (GHI): $75\%$ TimeXer, $25\%$ SOFTS
- `direct_normal_irradiance` (DNI): $60\%$ TimeXer, $40\%$ SOFTS
- `diffuse_radiation` (DHI): $75\%$ TimeXer, $25\%$ SOFTS
- `temperature_2m`: $90\%$ TimeXer, $10\%$ SOFTS
- `relative_humidity_2m`: $70\%$ TimeXer, $30\%$ SOFTS
- `cloud_cover`: $30\%$ TimeXer, $70\%$ SOFTS
- `wind_speed_100m`: $60\%$ TimeXer, $40\%$ SOFTS
- `wind_speed_10m`: $55\%$ TimeXer, $45\%$ SOFTS
- `surface_pressure`: $60\%$ TimeXer, $40\%$ SOFTS
- `precipitation`: $10\%$ TimeXer, $90\%$ SOFTS

### 3.2. Perfil `optimal` (Opcional)
Toma la mediana ($P_{50}$) de `fast2` y la inyecta como feature $v_1$ en los boosters LightGBM existentes de producción:
- `shortwave_radiation`: $35\%$ `fast2`, $65\%$ LightGBM
- `direct_normal_irradiance`: $75\%$ `fast2`, $25\%$ LightGBM
- `diffuse_radiation`: $75\%$ `fast2`, $25\%$ LightGBM
- `temperature_2m`: $55\%$ `fast2`, $45\%$ LightGBM
- `relative_humidity_2m`: $45\%$ `fast2`, $55\%$ LightGBM
- `cloud_cover`: $100\%$ `fast2`, $0\%$ LightGBM
- `wind_speed_100m`: $80\%$ `fast2`, $20\%$ LightGBM
- `wind_speed_10m`: $50\%$ `fast2`, $50\%$ LightGBM
- `surface_pressure`: $50\%$ `fast2`, $50\%$ LightGBM
- `precipitation`: $45\%$ `fast2`, $55\%$ LightGBM

---

## 4. Plan de Trabajo para el Agente de Programación (Tareas T1 a T6)

### T1: Empaquetar el Módulo `optimization/prediction/mos_v3/`
1. Crear el paquete `optimization/prediction/mos_v3/` en la plataforma.
2. Copiar los modelos de red neuronal de `integracion_plataforma/mos_v3_integracion/reference/`:
   - `timexer.py` (`TimeXerMOS`, `AdaptiveGatedRevIN`, `TimeXerBlock`)
   - `softs.py` (`SOFTSMOS`, `CausalDualBandDecomposition`, `STARBlock`)
3. Copiar los checkpoints de `integracion_plataforma/mos_v3_integracion/checkpoints/` a `optimization/prediction/mos_v3/checkpoints/`:
   - `TimeXer_Heavy_MOS_best.pt` (13.69 MB)
   - `SOFTS_MOS_NWP_best.pt` (4.54 MB)
4. Copiar los archivos de configuración, estadísticas y calibración CQR a `optimization/prediction/mos_v3/config/`:
   - `config_modelos.json`
   - `mos_v3_lean_stacking_config.json`
   - `cqr_deltas_72h_lean_fast.npz`
   - `cqr_deltas_72h_lean_optimal.npz`
5. Verificar integridad con el archivo `MANIFEST.json`.

### T2: Implementar la Clase `MOSv3ClimateForecaster`
1. Crear [`optimization/prediction/mos_v3_forecaster.py`](../optimization/prediction/mos_v3_forecaster.py) heredando de `ClimateForecaster`.
2. Implementar carga lazy (`_load_lazy`) de los modelos, `config_modelos.json` (`FEATURES`, `stats`, `clim`) y deltas CQR.
3. Extraer el contexto histórico ($L = 512\text{ h}$) y el pronóstico numérico de ECMWF ($H = 72\text{ h}$, las 10 variables completas) usando `OpenMeteoClient` en **`wind_speed_unit="ms"`** (reutilizando el patrón de `_context_df` y `_proxy_df` de `mos_forecaster.py`).
4. Garantizar la coherencia de unidades: viento en $\text{m/s}$ para la entrada de las redes neuronales (`X_batch`, `Z_fut_26`) y convertido a $\text{km/h}$ ($\times 3.6$) solo al invocar los boosters LightGBM en el perfil `optimal`.
5. Ejecutar la inferencia con el perfil indicado por `MOS_V3_PROFILE` (por defecto `"fast2"`).
6. Aplicar la calibración conformal CQR por horizonte paso a paso.
7. Aplicar recortes físicos estrictos (noche solar $G_{\text{TOA}} < 1.0\text{ W/m}^2 \implies 0$, humedad y nubes $[0, 100]\%$, radiación, viento y precipitación $\ge 0$).
8. Retornar `ClimateForecast` con $P_{50}$ en `.data` y los DataFrames de $P_{10}$ y $P_{90}$ como atributos adjuntos.

### T3: Registrar `mos_v3` como Default Operacional
1. En [`optimization/prediction/forecaster.py`](../optimization/prediction/forecaster.py):
   - Importar `MOSv3ClimateForecaster` de forma perezosa en `get_climate_provider`.
   - Ajustar el fallback predeterminado en la línea 331 para que asuma `"mos_v3"`:
     ```python
     name = (name or os.environ.get("FORECASTER") or "mos_v3").lower()
     ```
   - Mantener `"mos"`, `"itransformer"` y `"openmeteo"` intactos (y `"patchtst"` / `"timesfm"` retirados).
2. En [`optimization/prediction/main.py`](../optimization/prediction/main.py):
   - Agregar `"mos_v3"` a la tupla `_OPERATIVOS` en la línea 207: `("openmeteo", "mos", "itransformer", "mos_v3")`.

### T4: Actualizar Backend y Frontend
1. En [`Backend/routes/Front.js`](../Backend/routes/Front.js) (línea 125):
   - Ajustar la consulta de clima para que el fallback sea `'mos_v3'`:
     ```javascript
     provider: req.query.provider || 'mos_v3',
     ```
2. En [`Backend/services/forecastComparisonService.js`](../Backend/services/forecastComparisonService.js) (línea 124):
   - Incluir `mos_v3` en `--providers mos_v3,mos,itransformer`.
3. En [`Frontend/GestionFront/src/Dashboard/pages/DashboardPage.jsx`](../Frontend/GestionFront/src/Dashboard/pages/DashboardPage.jsx):
   - Agregar `{ id: 'mos_v3', label: 'MOS v3' }` como primera opción en `PROVIDERS`, manteniendo `{ id: 'mos', label: 'MOS' }`, `{ id: 'itransformer', label: 'iTransformer' }` y `{ id: 'openmeteo', label: 'Open-Meteo (NWP)' }` (sin re-añadir el retirado `patchtst`).
   - Inicializar el estado de React con `'mos_v3'`: `useState('mos_v3')`.
4. En [`Frontend/GestionFront/src/Dashboard/components/prediction/forecastColors.js`](../Frontend/GestionFront/src/Dashboard/components/prediction/forecastColors.js):
   - Asignar color distintivo a `mos_v3` (`'#7c3aed'`).
5. En [`Frontend/GestionFront/src/Dashboard/components/prediction/ForecastMetricsTable.jsx`](../Frontend/GestionFront/src/Dashboard/components/prediction/ForecastMetricsTable.jsx):
   - Añadir `'mos_v3'` a la lista `ALL_CONTENDERS`.

### T5: Desarrollar Suite de Tests Herméticos
Crear [`optimization/tests/test_mos_v3_forecaster.py`](../optimization/tests/test_mos_v3_forecaster.py):
1. `test_mos_v3_shape_and_tz`: 72 filas, 10 columnas, índice tz-aware, 0 valores NaN/Inf.
2. `test_mos_v3_quantile_monotonicity`: $P_{10} \le P_{50} \le P_{90}$ en todas las horas y variables.
3. `test_mos_v3_physical_bounds`: variables acotadas y noche solar respetada.
4. `test_mos_v3_profiles_and_default`: ejecución correcta de `profile="fast2"` y `profile="optimal"`, y confirmación de que `get_climate_provider()` devuelve `mos_v3` por defecto.
5. `test_no_regression_legacy_providers`: instanciación y ejecución exitosa de `"mos"`, `"itransformer"` y `"openmeteo"` (y que `test_forecaster.py` existente sigue pasando).

### T6: Verificación y Reporte de Integración
Generar el reporte de verificación `integracion_plataforma/mos_v3_integracion/VERIFICACION.md` documentando la ejecución de los tests, tiempos de respuesta medidos y confirmación de no-regresión.
