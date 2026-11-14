# Paquete de Integración MOS v3 (`TimeXer + SOFTS + CQR`)

Este paquete contiene todos los artefactos, pesos entrenados, configuraciones de ensamble, calibraciones conformales CQR y métricas de validación para integrar **`MOS v3`** como el **modelo predictor operacional principal (por defecto)** en la plataforma de microrredes, manteniendo la compatibilidad total con los modelos anteriores (`mos`, `itransformer`, `patchtst`, `openmeteo`) sin sobrescribir ni eliminar ningún dato histórico.

---

## 1. Contenido del Paquete

```text
integracion_plataforma/mos_v3_integracion/
├── MANIFEST.json                        # Hashes SHA-256 y tamaños de cada archivo
├── README.md                            # Guía general del paquete
├── SPEC_MOS_V3.md                       # Especificación técnica detallada de implementación
├── checkpoints/                         # Modelos neuronales entrenados (PyTorch)
│   ├── TimeXer_Heavy_MOS_best.pt        # 13.69 MB (TimeXer 256d Heavy, 3.42M params, patch_len=16)
│   ├── SOFTS_MOS_NWP_best.pt            # 4.54 MB (SOFTS 128d Biescala STAR, 1.12M params)
│   └── TimeXer_MOS_NWP_best.pt          # 3.05 MB (TimeXer 128d Local de respaldo)
├── config/                              # Stacking weights, stats/clim y deltas conformales CQR
│   ├── config_modelos.json              # FEATURES (33), stats (media/std) y clim (24h)
│   ├── mos_v3_lean_stacking_config.json # Pesos convexos para 'fast2' y 'optimal'
│   ├── cqr_deltas_72h_lean_fast.npz     # Desplazamientos conformales CQR para perfil 'fast2' (72h x 10)
│   ├── cqr_deltas_72h_lean_optimal.npz  # Desplazamientos conformales CQR para perfil 'optimal' (72h x 10)
│   ├── mos_v3_stacking_config.json      # Pesos del ensamble previo de 4 modelos
│   ├── cqr_deltas_72h.npz               # Deltas conformales CQR previos
│   └── ensemble_cqr_config.json         # Configuración CQR previa
├── metrics/                             # Resultados de backtest, benchmark y figuras
│   ├── INFORME_TECNICO_MOS_V3_TIMEXER_SOFTS.md # Documento técnico completo y formulación matemática
│   ├── resumen_6_modelos_graficados.json       # Métricas de los 6 modelos en Test (jul-dic 2025)
│   ├── experimento_candidatos_limpios.json     # Métricas en Validación y Test de candidatos
│   ├── benchmark_velocidad_mos_v3.json         # Latencias GPU y CPU medidas
│   ├── resultados_mos_v3_unificado.json        # Métricas detalladas por variable y horizonte
│   ├── impacto_pv_100kwp_72h.png               # Gráfica de impacto en planta FV de 100 kWp
│   └── comparacion_heavy_72h.png               # Comparación temporal de series predichas
└── reference/                           # Código de referencia verificado en Python
    ├── timexer.py                       # Clase TimeXerMOS y AdaptiveGatedRevIN
    ├── softs.py                         # Clase SOFTSMOS, CausalDualBandDecomposition y STARBlock
    ├── losses.py                        # HybridForecastLoss, DBLoss y RampMorphologyLoss
    └── mos_v3_forecaster_offline_ref.py # Predictor offline de referencia con decodificación física
```

---

## 2. Resumen Ejecutivo: Por Qué se Cambió a MOS v3

| Métrica Clave | `iTransformer v1` | `LightGBM MOS v2` (Anterior) | **`MOS v3 Fast` (`fast2`)** 🥇 | **`MOS v3 Optimal`** 🥈 | Mejora Relativa |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Rol en Plataforma** | Respaldo | Respaldo (anterior default) | **Nuevo Modelo Principal (Default)** | Perfil Opcional Alta Precisión | — |
| **MAE Potencia FV (100 kWp)** | 3.042 kW | 2.501 kW | **1.803 kW** | 1.827 kW | **-27.9 % vs v2** (-40.7 % vs v1) |
| **RMSE Potencia FV** | 5.948 kW | 4.935 kW | **3.622 kW** | 3.659 kW | **-26.6 % vs v2** (-39.1 % vs v1) |
| **Ramp MAE FV** | 2.457 kW/h | 2.738 kW/h | **2.133 kW/h** | 2.138 kW/h | **-22.1 % vs v2** (-13.2 % vs v1) |
| **Correlación Potencia FV ($r$)** | 0.9640 | 0.9766 | **0.9863** | 0.9859 | Mayor seguimiento de dinámica |
| **Cuantificación Incertidumbre** | Bandas no calibradas | *No tiene (puntual)* | **$P_{10}, P_{50}, P_{90}$ CQR Calibrados** | **$P_{10}, P_{50}, P_{90}$ CQR Calibrados** | Banda probabilística para S-MPC |
| **Cobertura Empírica ($1-\alpha=0.80$)** | 91.6 % | 0.0 % | **90.6 %** | 89.4 % | Cobertura garantizada $\ge 80\%$ |
| **Ancho Medio Banda (MPIW)** | 18.00 kW | — | **10.27 kW** | 10.31 kW | **-42.9 % más estrecha** que v1 |
| **Latencia CPU (Inferencia 72h)** | 14.7 ms | 28.5 ms | **37.3 ms** | 92.4 ms | Ultrarrápida para bucle MPC |
| **Latencia GPU (RTX 4050)** | 12.5 ms | 28.5 ms | **19.9 ms** | 56.1 ms | Inferencia en 20 milisegundos |
| **Variables Meteorológicas #1** | 0 / 10 | 0 / 10 | 1 / 10 (Potencia FV #1) | **9 / 10 (Clima General #1)** | Dominio sobre NWP y ML puro |

### Justificación Técnica de la Sustitución
1. **Bandas Cuantílicas Conformalizadas (CQR)**: El modelo de producción anterior (`LightGBM MOS v2`) solo predecía el valor esperado puntual ($P_{50}$), imposibilitando la generación de escenarios estocásticos confiables para el MPC robusto. `MOS v3` incluye calibración conformal por horizonte que asegura matemáticamente una cobertura $\ge 80\%$.
2. **Eliminación del Sobreajuste de Redes Gigantes**: Los experimentos demostraron que `SOFTS Heavy` (5.0M parámetros) sobreajustaba la validación. La combinación de `TimeXer 256d Heavy` (3.42M) con `SOFTS 128d Local` (1.12M) logró el punto óptimo de generalización y robustez.
3. **Resolución de la Nubosidad y el Viento**: Gracias a `RampMorphologyLoss` y `DBLoss`, la nubosidad ya no colapsa a una constante plana, logrando un MAE de 13.34% con correlación de 0.50 y varianza natural.
4. **Perfil Predeterminado `fast2`**: Ofrece el menor error fotovoltaico absoluto del proyecto (1.803 kW MAE) en apenas 37.3 ms en CPU, sin necesidad de ejecutar los boosters de LightGBM ni requerir GPU.

---

## 3. Reglas de Integración No Destructiva

1. **Cero Borrado de Modelos Anteriores**:
   - `optimization/prediction/mos_forecaster.py` permanece intacto como proveedor `"mos"` (LightGBM v2).
   - Los proveedores activos `"itransformer"` y `"openmeteo"` se conservan intactos (`"patchtst"` y `"timesfm"` permanecen retirados según el estado vigente de `forecaster.py`).
2. **Nuevo Proveedor `"mos_v3"`**:
   - Se crea `optimization/prediction/mos_v3_forecaster.py` con la clase `MOSv3ClimateForecaster`.
   - Se registra en `optimization/prediction/forecaster.py` bajo la clave `"mos_v3"`.
   - La variable de entorno `FORECASTER` asume `"mos_v3"` por defecto si no está definida.
   - La variable de entorno `MOS_V3_PROFILE` define el perfil (`"fast2"` por defecto, o `"optimal"`).
3. **Frontend y Backend**:
   - En `Backend/routes/Front.js:125`, el fallback de proveedor pasa a `'mos_v3'`.
   - En `Frontend/GestionFront/src/Dashboard/pages/DashboardPage.jsx`, la lista `PROVIDERS` añade `'mos_v3'` como opción inicial por defecto (`useState('mos_v3')`), manteniendo `'mos'`, `'itransformer'` y `'openmeteo'` seleccionables en la interfaz.
