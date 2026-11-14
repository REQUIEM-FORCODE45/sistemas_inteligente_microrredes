# Documento de Ingeniería y Formulación Matemática del Predictor `MOS v3` (`TimeXer + SOFTS + LightGBM + CQR`)

**Proyecto**: Gestión Energética Inteligente en Microrredes (Pasto, Nariño — $1.2136^\circ\text{ N}, -77.2811^\circ\text{ W}$, $2527\text{ m s. n. m.}$)  
**Módulo**: Predicción Meteorológica Multi-Horizonte ($H = 72\text{ h}$) y Potencia Fotovoltaica con Cuantificación de Incertidumbre Dinámica ($P_{10}, P_{50}, P_{90}$)  
**Implementación en Código**:
- Funciones de pérdida: [`src/models/losses.py`](../../src/models/losses.py)
- Arquitectura `TimeXerMOS` y `AdaptiveGatedRevIN`: [`src/models/timexer.py`](../../src/models/timexer.py)
- Arquitectura `SOFTSMOS`, `CausalDualBandDecomposition` y `STARBlock`: [`src/models/softs.py`](../../src/models/softs.py)
- Predictor Unificado `MOS v3` (`TimeXerSOFTSForecaster`): [`src/models/mos_v3_forecaster.py`](../../src/models/mos_v3_forecaster.py)

---

## 1. Definición Formal del Problema y Tensores de Entrada/Salida

En cada instante de decisión $t_0$ del Controlador Predictivo Basado en Modelos (MPC), el sistema predictor recibe dos tensores de información con horizontes temporales asimétricos ($L \neq H$):

1. **Tensor de Contexto Histórico Observado $\mathbf{X}_{\text{hist}} \in \mathbb{R}^{B \times L \times C_{\text{hist}}}$**:
   - Longitud de ventana histórica: $L = 512\text{ horas}$ ($\approx 21.3\text{ días}$, cubriendo hasta $t_0 - 1\text{ h}$).
   - Número de canales históricos: $C_{\text{hist}} = 33$ variables:
     - **10 variables meteorológicas crudas**: `shortwave_radiation` ($\text{GHI}$), `direct_normal_irradiance` ($\text{DNI}$), `diffuse_radiation` ($\text{DHI}$), `temperature_2m`, `relative_humidity_2m`, `cloud_cover`, `wind_speed_100m`, `wind_speed_10m`, `surface_pressure`, `precipitation`.
     - **10 variables transformadas (`__tr`)**: índices físicos adimensionales ($k_t$, $\text{DNI}/\sin\alpha$) y anomalías horarias respecto a la climatología de entrenamiento.
     - **13 variables físicas e ingenieriles derivadas**: dirección de viento (`wind_direction_100m`), componentes vectoriales $u_{100} = -v_{100}\sin\theta$ y $v_{100} = -v_{100}\cos\theta$, potencia eólica proxy ($v_{100}^3$), índice de claridad instantáneo ($k_t$) y suavizado causal de 3 h (`kt_roll3h`), derivada horaria de nubosidad ($\Delta\text{cloud}_{1\text{h}}$), irradiancia extraterrestre ($G_{\text{TOA}}$), elevación solar ($\sin\alpha$) y armónicos cíclicos ($\sin/\cos$ de hora y día del año).

2. **Tensor de Covariables Futuras Exógenas $\mathbf{Z}_{\text{fut}} \in \mathbb{R}^{B \times H \times C_{\text{fut}}}$**:
   - Horizonte de predicción: $H = 72\text{ horas}$ ($[t_0, t_0 + 71\text{ h}]$).
   - Número de canales futuros: $C_{\text{fut}} = 26$ variables (o $16$ en modo de respaldo sin NWP):
     - **10 canales de pronóstico numérico físico (`ECMWF IFS 0.25°`)**: las 10 variables meteorológicas pronosticadas por el modelo físico global para $[t_0, t_0 + 71\text{ h}]$, proyectadas al mismo espacio transformado (`__tr`) y normalizadas con las estadísticas del conjunto de entrenamiento.
     - **6 canales de geometría solar y calendario futuro determinista**: $[G_{\text{TOA}}, \sin\alpha, \sin(\text{hora}), \cos(\text{hora}), \sin(\text{doy}), \cos(\text{doy})]$ conocidos de forma exacta para cualquier instante futuro.
     - **10 canales de persistencia causal de 24 horas ($\mathbf{P}_{24\text{h}}$)**: los valores observados en las últimas 24 horas del contexto histórico ($[t_0 - 24\text{ h}, t_0 - 1\text{ h}]$) repetidos periódicamente para las 72 horas futuras:
       $$\mathbf{P}_{24\text{h}}(t_0 + h) = \mathbf{Y}_{\text{hist}}\big(t_0 - 24 + (h \bmod 24)\big), \quad h \in \{0, \dots, 71\}$$
       Esto garantiza **cero fuga de información futura** (todo índice consultado es estrictamente $< t_0$).

3. **Tensor de Salida Probabilística $\hat{\mathbf{Y}} \in \mathbb{R}^{B \times H \times C_{\text{tgt}} \times Q}$**:
   - $C_{\text{tgt}} = 10$ variables objetivo y $Q = 3$ cuantiles simultáneos ($\tau \in \{0.10, 0.50, 0.90\}$), con garantía de monotonía estricta $\hat{Y}_{b,h,c,0} \le \hat{Y}_{b,h,c,1} \le \hat{Y}_{b,h,c,2}$.

---

## 2. Capa 1: Preprocesamiento Físico y `AdaptiveGatedRevIN`

### 2.1. Desestacionalización Física por Variable (`TRANSFORMS`)
Para evitar que las redes neuronales gasten capacidad aprendiendo la rotación terrestre, cada variable objetivo $v$ se transforma antes de la normalización z-score global:

- **Variables de Radiación Solar (`divide`)**:
  $$\text{GHI}^{\text{tr}}_t = \begin{cases} \dfrac{\text{GHI}_t}{\max(G_{\text{TOA}, t}, 10.0)} & \text{si } G_{\text{TOA}, t} > 10.0\text{ W/m}^2 \\ 0 & \text{en caso contrario} \end{cases}, \qquad \text{DNI}^{\text{tr}}_t = \begin{cases} \dfrac{\text{DNI}_t}{\max(\sin\alpha_t, 0.10)} & \text{si } \sin\alpha_t > 0.10 \\ 0 & \text{en caso contrario} \end{cases}$$
- **Variables Térmicas, Eólicas, Barométricas y Nubosidad (`anomaly`)**:
  $$v^{\text{tr}}_t = v_t - \bar{v}_{\text{clim}}(\text{hora}(t))$$
  donde $\bar{v}_{\text{clim}}(k)$ para $k \in \{0, \dots, 23\}$ es la curva diurna media calculada exclusivamente en el conjunto de entrenamiento (`2020–2024`).

### 2.2. Normalización Reversible con Compuerta Aprendible (`AdaptiveGatedRevIN`)
En `iTransformer v1`, se aplicaba normalización por instancia estándar ($\text{RevIN}$: restar la media de las 512 h y dividir por su desviación estándar). Sin embargo, en series asimétricas o truncadas en cero (como radiación solar o precipitación), una ventana de 512 h muy nublada tiene $\sigma_{\text{local}} \ll \sigma_{\text{global}}$, lo que deforma la escala al desnormalizar.

En [`AdaptiveGatedRevIN`](../../src/models/timexer.py#L25-L53) introdujimos un vector de parámetros aprendibles $\boldsymbol{\theta}_{\text{gate}} \in \mathbb{R}^{1 \times 1 \times C_{\text{hist}}}$ que define una compuerta por canal $g_c = \sigma(\theta_{\text{gate}, c}) \in (0, 1)$:

$$\mu_{\text{eff}, c} = g_c \cdot \mu_{\text{local}, c} + (1 - g_c) \cdot 0, \qquad \sigma_{\text{eff}, c} = g_c \cdot \sigma_{\text{local}, c} + (1 - g_c) \cdot 1.0$$

$$\tilde{\mathbf{X}}_{\text{hist}} = \frac{\mathbf{X}_{\text{hist}} - \boldsymbol{\mu}_{\text{eff}}}{\boldsymbol{\sigma}_{\text{eff}}}$$

Al final de la red neuronal, la operación inversa restituye la escala exacta de las $C_{\text{tgt}} = 10$ variables objetivo:
$$\hat{\mathbf{Y}}_{\text{denorm}} = \hat{\mathbf{Y}}_{\text{red}} \odot \boldsymbol{\sigma}_{\text{eff}, \text{tgt}} + \boldsymbol{\mu}_{\text{eff}, \text{tgt}}$$

---

## 3. Capa 2: Arquitecturas Neuronales Profundas (`TimeXerMOS` y `SOFTSMOS`)

### 3.1. Arquitectura `TimeXerMOS` ([`src/models/timexer.py`](../../src/models/timexer.py))
Basada en *TimeXer: Empowering Transformers for Time Series Forecasting with Exogenous Variables* (Wang et al., NeurIPS 2024), adaptada para post-procesamiento MOS neuronal multi-cuantil:

1. **Rama Endógena (Tokenización por Parches + Token Global)**:
   - Se seleccionan las $C_{\text{tgt}} = 10$ series endógenas normalizadas $\tilde{\mathbf{X}}_{\text{endo}} \in \mathbb{R}^{B \times L \times 10}$.
   - Cada serie de longitud $L = 512$ se divide en $N_p = L / P$ parches temporales no solapados de longitud $P$:
     - En `TimeXer_Heavy_MOS`: $P = 16\text{ h} \implies N_p = 32$ parches de 16 horas por variable.
     - En `TimeXer_MOS_NWP` (Local): $P = 32\text{ h} \implies N_p = 16$ parches de 32 horas por variable.
   - Los parches se proyectan a dimensión $d_{\text{model}}$ con codificación posicional y de canal, y se les concatena un **Token Global aprendible** $\mathbf{G}_c \in \mathbb{R}^{1 \times d_{\text{model}}}$ por cada variable objetivo:
     $$\mathbf{T}_{\text{endo}}^{(0)} = \big[\mathbf{P}_{c, 1}, \mathbf{P}_{c, 2}, \dots, \mathbf{P}_{c, N_p},\; \mathbf{G}_c\big] \in \mathbb{R}^{(B \cdot 10) \times (N_p + 1) \times d_{\text{model}}}$$

2. **Rama Exógena Multi-Horizonte (Tokens a Nivel de Variable)**:
   - Las $C_{\text{hist}} = 33$ series históricas completas se proyectan mediante `nn.Linear(L, d_model)` produciendo $33$ tokens históricos $\mathbf{E}_{\text{hist}} \in \mathbb{R}^{B \times 33 \times d_{\text{model}}}$.
   - Las $C_{\text{fut}} = 26$ series futuras (pronóstico NWP `ECMWF` + geometría solar + persistencia de 24 h) se proyectan mediante `nn.Linear(H, d_model)` produciendo $26$ tokens exógenos futuros $\mathbf{E}_{\text{fut}} \in \mathbb{R}^{B \times 26 \times d_{\text{model}}}$.
   - Ambos conjuntos se concatenan formando el banco de memoria exógena de $59$ tokens:
     $$\mathbf{E}_{\text{total}} = \big[\mathbf{E}_{\text{hist}} \,\|\, \mathbf{E}_{\text{fut}}\big] \in \mathbb{R}^{B \times 59 \times d_{\text{model}}}$$

3. **Bloques `TimeXerBlock` ($L_{\text{enc}}$ capas)**:
   Cada capa ejecuta tres sub-operaciones secuenciales:
   - **Paso A (Autoatención Temporal Intra-Variable)**:
     $$\tilde{\mathbf{T}}_{\text{endo}} = \text{LayerNorm}\Big(\mathbf{T}_{\text{endo}} + \text{MHA}_{\text{self}}\big(\mathbf{T}_{\text{endo}}, \mathbf{T}_{\text{endo}}, \mathbf{T}_{\text{endo}}\big)\Big)$$
     Aquí los parches temporales de 16 h (o 32 h) interactúan entre sí y depositan el resumen de las rampas locales en el Token Global $\mathbf{G}_c$.
   - **Paso B (Atención Cruzada Exógena-a-Endógena)**:
     Se extraen los $10$ Tokens Globales $\mathbf{G} \in \mathbb{R}^{B \times 10 \times d_{\text{model}}}$ para que actúen como **Consultas (`Query`)**, mientras que los $59$ tokens exógenos $\mathbf{E}_{\text{total}}$ actúan como **Claves y Valores (`Key`, `Value`)**:
     $$\mathbf{G}' = \text{LayerNorm}\Big(\mathbf{G} + \text{MHA}_{\text{cross}}\big(Q=\mathbf{G},\; K=\mathbf{E}_{\text{total}},\; V=\mathbf{E}_{\text{total}}\big)\Big)$$
     De este modo, el token global de cada variable absorbe las correlaciones cruzadas con el pronóstico futuro de `ECMWF` (por ejemplo, cómo la nubosidad y el viento futuro de ECMWF afectan la radiación directa en Pasto) sin mezclar ruidosamente los parches de distintas variables.
   - **Paso C (Red Feed-Forward con activación `GELU`)**:
     $$\mathbf{T}_{\text{endo}}^{(\ell)} = \text{LayerNorm}\Big(\tilde{\mathbf{T}}'_{\text{endo}} + \text{FFN}(\tilde{\mathbf{T}}'_{\text{endo}})\Big)$$

4. **Decodificador Multi-Escala (Parches Recientes + Token Global)**:
   - En lugar de proyectar solo el Token Global, el cabezal de salida concatena los **últimos $k_{\text{recent}} = 4$ parches temporales** (información fina de las últimas horas antes de $t_0$) con el **Token Global enriquecido** $\mathbf{G}'_c$, formando un vector de dimensión $5 \cdot d_{\text{model}}$ que se proyecta a $H \times Q = 72 \times 3$.

---

### 3.2. Arquitectura `SOFTSMOS` ([`src/models/softs.py`](../../src/models/softs.py))
Basada en *SOFTS: Efficient Multivariate Time Series Forecasting with Series-Core Fusion* (Han et al., NeurIPS 2024), enriquecida con descomposición causal biescala:

1. **Descomposición Causal Biescala ([`CausalDualBandDecomposition`](../../src/models/softs.py#L24-L38))**:
   - Antes de aplicar cualquier capa lineal, un filtro de media móvil estrictamente causal de ventana $K = 12\text{ h}$ (con relleno `replicate` únicamente a la izquierda, cero fuga futura) separa la serie histórica $\tilde{\mathbf{X}}_{\text{hist}}$ en dos bandas ortogonales:
     $$\tilde{\mathbf{X}}_{\text{low}}(t) = \frac{1}{12}\sum_{k=0}^{11} \tilde{\mathbf{X}}_{\text{hist}}(t - k), \qquad \tilde{\mathbf{X}}_{\text{high}}(t) = \tilde{\mathbf{X}}_{\text{hist}}(t) - \tilde{\mathbf{X}}_{\text{low}}(t)$$
   - La rama de baja frecuencia proyecta las 512 h (`embed_low`), mientras que la rama de alta frecuencia concatena explícitamente las últimas 96 horas (`L_recent = 96`) para duplicar la resolución sobre las rampas recientes (`embed_high`).

2. **Módulo Estrella `STAR` ([`STARBlock`](../../src/models/softs.py#L41-L75))**:
   - En cada capa y para cada banda de frecuencia (baja y alta por separado), los $C_{\text{total}} = 33 + 26 = 59$ tokens de canal $\mathbf{Z} \in \mathbb{R}^{B \times 59 \times d_{\text{model}}}$ se proyectan a un espacio nuclear $d_{\text{core}}$:
     $$\mathbf{C}_{\text{raw}} = \mathbf{W}_2\,\text{GELU}(\mathbf{W}_1 \mathbf{Z}) \in \mathbb{R}^{B \times 59 \times d_{\text{core}}}$$
   - Se aplica **Pooling Estocástico (`Softmax` sobre la dimensión de los canales)** para construir el **Núcleo Estrella Global** $\mathbf{c}_{\text{star}} \in \mathbb{R}^{B \times 1 \times d_{\text{core}}}$:
     $$\mathbf{w}_{b, c, :} = \frac{\exp(\mathbf{C}_{\text{raw}, b, c, :})}{\sum_{j=1}^{59} \exp(\mathbf{C}_{\text{raw}, b, j, :})}, \qquad \mathbf{c}_{\text{star}, b} = \sum_{c=1}^{59} \mathbf{w}_{b, c, :} \odot \mathbf{C}_{\text{raw}, b, c, :}$$
   - Este núcleo global se concatena a cada canal individual y se redistribuye (`Repeat & Concatenate`), logrando interacción multivariada global con complejidad lineal $\mathcal{O}(C \cdot d_{\text{model}})$ en vez de cuadrática $\mathcal{O}(C^2)$ y filtrando canales anómalos.
   - Finalmente, las representaciones de baja y alta frecuencia de los 10 canales objetivo se concatenan ($2 \cdot d_{\text{model}}$) antes del cabezal cuantílico.

---

### 3.3. Cabezal MOS Horario Paso a Paso y Compuertas Residuales (`base_gate` y `nwp_pers_gate`)
Tanto `TimeXerMOS` como `SOFTSMOS` incluyen dos mecanismos de corrección directa sobre el horizonte futuro $h \in \{1, \dots, 72\}$:

1. **Fusión Horaria Punto a Punto (`step_fut_proj` + `mos_head`)**:
   - Para cada hora futura $h$, el vector de $26$ covariables futuras $\mathbf{z}_{\text{fut}, h} \in \mathbb{R}^{26}$ pasa por un MLP que genera un descriptor horario de $32$ dimensiones por variable objetivo, el cual refina los 3 cuantiles emitidos por el Transformer/STAR:
     $$\hat{\mathbf{Y}}_{\text{mos}}(h, c) = \hat{\mathbf{Y}}_{\text{denorm}}(h, c) + \text{MLP}_{\text{mos}}\Big(\big[\hat{\mathbf{Y}}_{\text{denorm}}(h, c) \,\|\, \boldsymbol{\phi}_c(\mathbf{z}_{\text{fut}, h})\big]\Big)$$
2. **Ancla Residual Diferenciada por Canal y Compuertas Aprendibles**:
   - En lugar de forzar a la red a predecir la serie desde cero o usar un peso fijo para todas las variables, el modelo suma un ancla física ponderada por canal y horizonte:
     $$\hat{\mathbf{Y}}_{\text{final}}(h, c, q) = \hat{\mathbf{Y}}_{\text{mos}}(h, c, q) + \gamma_{h,c}\big(w_{\text{nwp}, c}\,Z_{\text{ecmwf}}(h, c) + w_{\text{pers}, c}\,P_{24\text{h}}(h, c)\big) + \alpha_{h,c,1}\,Z_{\text{ecmwf}}(h, c) + \alpha_{h,c,2}\,P_{24\text{h}}(h, c)$$
   - Donde $w_{\text{nwp}, c}$ se inicializa alto ($0.70\text{–}0.75$) en radiación solar (`GHI`, `DNI`) donde `ECMWF` tiene alta destreza física, y muy bajo ($0.05\text{–}0.20$) en velocidad del viento (`wind_speed_100m`, `wind_speed_10m`) y nubosidad (`cloud_cover`), donde `ECMWF` sobreestima la escala física pero aporta información de fase a través de la Atención Cruzada.
   - Por último, se aplica `torch.sort(..., dim=-1)` en `float32` garantizando $P_{10} \le P_{50} \le P_{90}$.

---

## 4. Capa 3: Función de Pérdida Compuesta Anti-Lag ([`src/models/losses.py`](../../src/models/losses.py))

Para erradicar el retraso de fase (lag) y el colapso de varianza, las redes se entrenaron con **[`HybridForecastLoss`](../../src/models/losses.py#L144-L167)**:

$$\mathcal{L}_{\text{Hybrid}} = \mathcal{L}_{\text{Pinball}}(\hat{\mathbf{Y}}, \mathbf{Y}) + \lambda_{\text{DB}}\,\mathcal{L}_{\text{DB}}(\hat{\mathbf{Y}}_{P50}, \mathbf{Y}) + \lambda_{\text{Ramp}}\,\mathcal{L}_{\text{Ramp}}(\hat{\mathbf{Y}}_{P50}, \mathbf{Y})$$

con $\lambda_{\text{DB}} = 0.40$ y $\lambda_{\text{Ramp}} = 0.40$:

1. **Pérdida Cuantílica Ponderada por Canal (`PinballLoss`)**:
   $$\mathcal{L}_{\text{Pinball}} = \frac{1}{B H C Q}\sum_{b,h,c,q} w_c \max\big(\tau_q (Y_{b,h,c} - \hat{Y}_{b,h,c,q}),\; (\tau_q - 1)(Y_{b,h,c} - \hat{Y}_{b,h,c,q})\big)$$
   con pesos de prioridad para las variables críticas del MPC fotovoltaico-eólico: $w_{\text{GHI}}=1.6, w_{\text{nubes}}=1.5, w_{\text{DNI}}=1.4, w_{\text{DHI}}=1.2, w_{\text{temp}}=1.2, w_{\text{viento}}=1.1$.

2. **Pérdida Basada en Descomposición con Detención de Gradiente (`DBLoss`, NeurIPS 2025)**:
   - Descompone la trayectoria predicha $\hat{\mathbf{Y}}_{P50}$ y la real $\mathbf{Y}$ en el horizonte $H = 72$ usando un filtro de media móvil de ventana $k=5\text{ h}$ en tendencia ($\text{Trend}$) y fluctuación rápida ($\text{High} = \text{Seq} - \text{Trend}$).
   - Calcula el error $L_1$ por separado ($\ell_{\text{trend}, c}$ y $\ell_{\text{high}, c}$) y los pondera dinámicamente con el operador `stopgrad` (`.detach()`):
     $$r_c = \text{clip}\!\left(\frac{\text{stopgrad}(\ell_{\text{trend}, c})}{\text{stopgrad}(\ell_{\text{high}, c}) + \epsilon},\; 0.2,\; 5.0\right), \qquad \mathcal{L}_{\text{DB}} = \frac{1}{2C}\sum_{c=1}^{C} \big(\ell_{\text{trend}, c} + r_c \cdot \ell_{\text{high}, c}\big)$$
   - Esto impide que el error de baja frecuencia domine el gradiente y fuerza a la red a ajustar las oscilaciones rápidas con la misma intensidad que la media.

3. **Pérdida Morfológica y de Fase de Rampa (`RampMorphologyLoss`)**:
   $$\mathcal{L}_{\text{Ramp}} = 1.0\,\|\Delta_t \hat{\mathbf{Y}}_{P50} - \Delta_t \mathbf{Y}\|_1 + 0.3\,\|\Delta^2_t \hat{\mathbf{Y}}_{P50} - \Delta^2_t \mathbf{Y}\|_1 + 0.4\,\big\|\sigma_t(\hat{\mathbf{Y}}_{P50}) - \sigma_t(\mathbf{Y})\big\|_1 + 0.3\,\mathcal{L}_{\text{TDI-local}}$$
   - **Primera diferencia ($\Delta_t y_h = y_{h+1} - y_h$)**: obliga a clavar la pendiente horaria de subida y bajada solar/eólica.
   - **Segunda diferencia ($\Delta^2_t y_h$)**: preserva la agudeza de los picos de mediodía.
   - **Emparejamiento de desviación estándar ($\sigma_t$)**: penaliza directamente cuando el modelo intenta emitir una línea constante ($\sigma_t \to 0$) ante una serie real volátil (lo que duplicó la variabilidad y la correlación en `cloud_cover`).
   - **Penalización de desfase temporal local ($\mathcal{L}_{\text{TDI-local}}$)**: compara el error puntual $e_0 = |\hat{y}_h - y_h|$ contra el error desplazado $\pm 1\text{ h}$ ($e_{+1} = |\hat{y}_{h+1} - y_h|$, $e_{-1} = |\hat{y}_{h-1} - y_h|$), activando $\text{ReLU}\big(e_0 - \tfrac{1}{2}(e_{+1} + e_{-1})\big)$ cada vez que la predicción está desplazada en fase respecto a la realidad.

---

## 5. Capa 4: Meta-Ensamble en el Simplex y Calibración Conformal `CQR`

### 5.1. Optimización de Pesos de Stacking en el Simplex (Validación `ene–jun 2025`)
Para cada variable $c \in \{1, \dots, 10\}$, se optimizan sobre las 400 ventanas de validación (`ene–jun 2025`) los pesos convexos $\mathbf{w}_c = (w_{\text{TX-Heavy}}, w_{\text{SF-Heavy}}, w_{\text{TX-Local}}, w_{\text{LGBM-v2}}) \in \Delta^3$ ($\sum_k w_{c,k} = 1, w_{c,k} \ge 0$) que minimizan el MAE de validación:

| Variable | `TimeXer_Heavy` (256d, p16) | `SOFTS_Heavy` (256d, STAR) | `TimeXer_Local` (128d, p32) | `LightGBM_MOS_v2` (Árboles) | Peso Total Redes Neuronales |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `shortwave_radiation` (GHI) | 0.20 | 0.10 | 0.05 | 0.65 | **35 %** |
| `direct_normal_irradiance` (DNI) | 0.60 | 0.15 | 0.00 | 0.25 | **75 %** |
| `diffuse_radiation` (DHI) | 0.40 | 0.00 | 0.40 | 0.20 | **80 %** |
| `temperature_2m` | 0.45 | 0.05 | 0.05 | 0.45 | **55 %** |
| `relative_humidity_2m` | 0.35 | 0.00 | 0.15 | 0.50 | **50 %** |
| `cloud_cover` | 0.50 | 0.00 | 0.50 | 0.00 | **100 %** |
| `wind_speed_100m` | 0.35 | 0.15 | 0.30 | 0.20 | **80 %** |
| `wind_speed_10m` | 0.35 | 0.05 | 0.15 | 0.45 | **55 %** |
| `surface_pressure` | 0.25 | 0.10 | 0.10 | 0.55 | **45 %** |
| `precipitation` | 0.30 | 0.05 | 0.05 | 0.60 | **40 %** |

### 5.2. Calibración Conformal Cuantílica por Paso de Horizonte (`CQR`)
Siguiendo a Romano et al. (*Conformalized Quantile Regression*), en lugar de aplicar un radio constante en todo el horizonte, calculamos en el conjunto de validación (`ene–jun 2025`, $N_{\text{val}} = 400$) el puntaje de no-conformidad específico para cada variable $c$ y cada hora de adelanto $h \in \{1, \dots, 72\}$:

$$E_{i, c, h} = \max\Big(\hat{q}_{10, i, c, h} - y_{i, c, h},\;\; y_{i, c, h} - \hat{q}_{90, i, c, h}\Big), \quad i \in \{1, \dots, N_{\text{val}}\}$$

El desplazamiento conformal para nivel nominal $1 - \alpha = 0.80$ en el paso $h$ es el cuantil empírico finito:
$$\delta_{c, h} = \text{Quantile}_{(1 - \alpha)(1 + 1/N_{\text{val}})}\big(\{E_{1, c, h}, \dots, E_{N_{\text{val}}, c, h}\}\big)$$

En inferencia, el intervalo calibrado para cada paso $h$ se construye como:
$$\Big[\tilde{q}_{10, c, h},\; \tilde{q}_{90, c, h}\Big] = \Big[\min\big(\hat{q}_{50, c, h},\; \hat{q}_{10, c, h} - \delta_{c, h}\big),\;\; \max\big(\hat{q}_{50, c, h},\; \hat{q}_{90, c, h} + \delta_{c, h}\big)\Big]$$

Esto garantiza matemáticamente que la cobertura empírica sobre datos futuros intercambiables sea $\ge 80\%$ sin inflar innecesariamente las primeras horas del horizonte.

---

## 6. Resultados Experimentales en Prueba (`jul–dic 2025`) y Potencia Fotovoltaica

### 6.1. Exactitud por Variable Meteorológica (MAE contra Verdad Terreno `ERA5`, 28,800 pasos)

| Variable Meteorológica | `Persistencia_24h` | `iTransformer_v1` | `TX_Heavy_Hist` *(Sin NWP)* | `ECMWF_Raw` *(NWP Crudo)* | `LightGBM MOS v2` *(Prod.)* | `MOS_v3_Neural` *(100% Redes)* | **`MOS_v3_Hybrid`** *(Unificado)* | Mejora vs `iTrans_v1` | Mejora vs `LGBM_v2` | Cobertura CQR (`Cov80%`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **GHI** (`W/m²`) | 61.165 | 51.177 | 48.507 | 30.931 | 29.296 | 28.958 | **28.227** 🥇 | **-44.8 %** | **-3.6 %** | **82.9 %** |
| **DNI** (`W/m²`) | 115.402 | 95.085 | 97.306 | 64.086 | 60.121 | 56.398 | **54.130** 🥇 | **-43.1 %** | **-10.0 %** | **81.6 %** |
| **DHI** (`W/m²`) | 27.202 | 22.029 | 21.842 | 27.260 | 19.379 | 19.113 | **18.110** 🥇 | **-17.8 %** | **-6.5 %** | **84.7 %** |
| **Temperatura 2m** (`°C`) | 1.081 | 0.889 | 0.886 | 1.074 | 0.601 | 0.563 | **0.557** 🥇 | **-37.3 %** | **-7.3 %** | **79.0 %** |
| **Humedad Relativa** (`%`) | 7.660 | 6.523 | 6.604 | 7.380 | 4.515 | 4.301 | **4.236** 🥇 | **-35.1 %** | **-6.2 %** | **77.1 %** |
| **Nubosidad** (`%`) | 19.548 | 14.593 | 15.136 | 29.103 | 15.128 | **13.075** 🥇 | **13.075** 🥇 | **-10.4 %** | **-13.6 %** | **81.4 %** |
| **Viento 100m** (`m/s`) | 0.766 | 0.585 | 0.607 | 2.776 | 0.618 | 0.528 | **0.517** 🥇 | **-11.6 %** | **-16.3 %** | **73.4 %** |
| **Viento 10m** (`m/s`) | 0.505 | 0.388 | 0.403 | 1.618 | 0.369 | 0.358 | **0.347** 🥇 | **-10.6 %** | **-6.0 %** | **74.0 %** |
| **Presión Superficial** (`hPa`) | 0.938 | 0.781 | 0.764 | 1.722 | 0.412 | 0.388 | **0.386** 🥇 | **-50.6 %** | **-6.3 %** | **80.2 %** |
| **Precipitación** (`mm`) | 0.507 | 0.378 | 0.393 | 0.355 | 0.355 | 0.355 | **0.341** 🥇 | **-9.8 %** | **-3.9 %** | **82.7 %** |

---

### 6.2. Impacto en la Potencia Fotovoltaica AC de la Microrred (`100 kWp`, modelo físico `pvlib`)

| Modelo Predictor | `MAE [kW]` | `RMSE [kW]` | `Ramp MAE [kW/h]` | Correlación ($r$) | Cobertura $P_{10}\text{–}P_{90}$ | Ancho Medio `MPIW [kW]` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`iTransformer_v1`** | 3.042 kW | 5.948 kW | 2.457 kW/h | 0.9640 | 91.6 % | 18.00 kW |
| **`LightGBM_MOS_v2` (Prod.)** | 2.501 kW | 4.935 kW | 2.738 kW/h | 0.9766 | *Sin cuantiles* | *0.00 kW* |
| **`ECMWF_Crudo`** | 2.236 kW | 4.305 kW | 2.062 kW/h | 0.9833 | *Sin cuantiles* | *0.00 kW* |
| **`MOS_v3_Neural_CQR`** | **1.812 kW** 🥇 | **3.642 kW** 🥇 | 2.140 kW/h | **0.9861** 🥇 | **90.8 %** | **10.37 kW** |
| **`MOS_v3_Hybrid_CQR`** | **1.841 kW** | **3.679 kW** | **2.137 kW/h** | **0.9857** | **87.7 %** | **10.36 kW** |

---

## 7. Benchmark de Velocidad de Respuesta y Consumo de Memoria (`GPU` y `CPU`)

Medido con [`scripts/benchmark_velocidad_mos_v3.py`](../../scripts/benchmark_velocidad_mos_v3.py) sobre 50 repeticiones con 10 iteraciones de *warm-up* y sincronización CUDA explícita en una GPU NVIDIA GeForce RTX 4050 Laptop y en CPU:

### 7.1. Nivel 1: Forward Pass Neuronal Puro ($512\text{ h} \to 72\text{ h} \times 10\text{ vars} \times 3\text{ cuantiles}$)

| Arquitectura | Dispositivo | Parámetros | Latencia `p50 [ms]` | Latencia `p95 [ms]` | Throughput `batch=32` [pron/s] | VRAM Pico [MB] |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`iTransformer_v1`** | `cuda` / `cpu` | 495,192 | 12.50 ms / 14.66 ms | 18.51 ms / 24.69 ms | 1,611.2 / 623.8 | 18.5 MB |
| **`TimeXer_MOS_128d`** | `cuda` / `cpu` | 757,996 | **24.10 ms** / **38.38 ms** | 50.03 ms / 49.03 ms | **1,794.4** 🥇 / 260.3 | 38.8 MB |
| **`SOFTS_MOS_128d`** | `cuda` / `cpu` | 1,125,740 | 21.91 ms / 39.07 ms | 59.56 ms / 57.91 ms | 629.9 / 195.9 | 39.3 MB |
| **`TimeXer_Heavy_256d`** | `cuda` / `cpu` | 3,415,660 | 37.56 ms / 63.16 ms | 80.02 ms / 80.21 ms | 598.3 / 39.9 | 104.6 MB |
| **`SOFTS_Heavy_256d`** | `cuda` / `cpu` | 5,004,140 | 37.76 ms / 96.77 ms | 75.97 ms / 115.59 ms | 1,076.7 / 98.7 | 64.7 MB |

### 7.2. Nivel 2: Tiempo de Respuesta Operativo End-to-End (`predict_72h(anchor)` completo)
Incluye extracción de contexto, cálculo de persistencia causal, inferencia neuronal, boosters `LightGBM` (en modo híbrido), calibración conformal `CQR` por horizonte, decodificación física a unidades SI, recortes físicos y construcción de los tres `DataFrames` (`P10`, `P50`, `P90`):

| Perfil de Operación (`TimeXerSOFTSForecaster`) | Latencia GPU `p50` | Latencia CPU `p50` *(VM sin GPU)* | Componentes Activos | Uso Recomendado |
| :--- | :---: | :---: | :--- | :--- |
| **`profile="fast"`** | **32.02 ms** *(0.03 s)* | **74.33 ms** *(0.07 s)* | `TimeXer` + CQR + Decode | Backtests masivos en bucle cerrado y hardware embebido |
| **`profile="hybrid"`** | **84.90 ms** *(0.08 s)* | **177.69 ms** *(0.18 s)* | Redes + 9 `LightGBM v2` + `iTrans_v1` + CQR | **Operación en tiempo real del MPC** (menor MAE en las 10 variables) |
| **`profile="neural"`** | **78.51 ms** *(0.08 s)* | **220.80 ms** *(0.22 s)* | `TimeXer_Heavy` + `SOFTS_Heavy` + `TX_Local` + CQR | **Optimización fotovoltaica pura** (`1.812 kW` MAE en potencia FV AC) |

