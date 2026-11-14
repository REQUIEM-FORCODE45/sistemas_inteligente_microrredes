"""Predictor Unificado MOS v3 (`TimeXerSOFTSForecaster`): TimeXer + SOFTS + LightGBM + CQR.

Provee un predictor climático multi-horizonte (72 horas, 10 variables meteorológicas,
bandas P10/P50/P90 calibradas con Conformal Quantile Regression por horizonte)
100% compatible con el contrato `ClimateForecaster` del controlador MPC de la microrred,
sin modificar los módulos congelados de producción.

Soporta tres perfiles de operación (`profile`):
- `"hybrid"` (por defecto): Ensamble completo `TimeXer_Heavy + SOFTS_Heavy + TimeXer_Local + LightGBM_v2 + CQR`.
  Logra el menor MAE en las 10 de 10 variables meteorológicas.
- `"neural"`: Ensamble 100% PyTorch (`TimeXer_Heavy + SOFTS_Heavy + TimeXer_Local + CQR`, sin LightGBM).
  Logra el menor error en Potencia Fotovoltaica AC (`1.812 kW` MAE en planta de 100 kWp) y menor latencia.
- `"fast"`: Un único modelo `TimeXer_Heavy_MOS + CQR` (o `TimeXer_MOS_NWP` 128d), diseñado para
  inferencia ultra-rápida (~2-4 ms en GPU, ~6-10 ms en CPU) manteniendo precisión SOTA.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import torch

from src.models.itransformer import build_itransformer
from src.models.softs import SOFTSMOS
from src.models.timexer import TimeXerMOS

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]

WEATHER_VARIABLES = [
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "temperature_2m",
    "relative_humidity_2m",
    "cloud_cover",
    "wind_speed_100m",
    "wind_speed_10m",
    "surface_pressure",
    "precipitation",
]

TRANSFORMS = {
    "shortwave_radiation": {"type": "divide", "denom": "ghi_toa"},
    "direct_normal_irradiance": {"type": "divide", "denom": "sin_elev"},
    "diffuse_radiation": {"type": "divide", "denom": "ghi_toa"},
    "temperature_2m": {"type": "anomaly"},
    "relative_humidity_2m": {"type": "anomaly"},
    "cloud_cover": {"type": "anomaly"},
    "wind_speed_100m": {"type": "anomaly"},
    "wind_speed_10m": {"type": "anomaly"},
    "surface_pressure": {"type": "anomaly"},
    "precipitation": {"type": "none"},
}
MIND = {"ghi_toa": 10.0, "sin_elev": 0.1}

NWP_CHANNEL_WEIGHTS = np.array(
    [0.75, 0.70, 0.45, 0.55, 0.50, 0.20, 0.05, 0.05, 0.55, 0.50], dtype=np.float32
)
PERS_CHANNEL_WEIGHTS = np.array(
    [0.10, 0.10, 0.20, 0.25, 0.25, 0.20, 0.35, 0.35, 0.30, 0.10], dtype=np.float32
)


@dataclass
class MOSv3ForecastResult:
    """Resultado compatible con `ClimateForecast` del MPC, enriquecido con cuantiles P10/P90."""

    data: pd.DataFrame          # Serie central P50 (index tz-aware, 10 columnas WEATHER_VARIABLES)
    horizon_h: int
    provider: str = "mos_v3"
    p10: Optional[pd.DataFrame] = None
    p90: Optional[pd.DataFrame] = None
    mode: str = "mos_nwp"       # "mos_nwp" | "hist_fallback"

    @property
    def variables(self) -> list[str]:
        return list(self.data.columns)

    def to_dict(self) -> dict:
        """Serializa el pronóstico completo (P10/P50/P90) al formato JSON de servidor."""
        series = {}
        for var in self.variables:
            series[var] = {
                "p10": self.p10[var].round(3).tolist() if self.p10 is not None else self.data[var].round(3).tolist(),
                "p50": self.data[var].round(3).tolist(),
                "p90": self.p90[var].round(3).tolist() if self.p90 is not None else self.data[var].round(3).tolist(),
            }
        return {
            "provider": self.provider,
            "mode": self.mode,
            "horizon_hours": self.horizon_h,
            "quantiles": [0.1, 0.5, 0.9],
            "timestamps": [ts.isoformat() for ts in self.data.index],
            "series": series,
        }


def compute_solar_geometry(time_idx: pd.DatetimeIndex, lat_deg: float = 1.2136) -> tuple[np.ndarray, np.ndarray]:
    """Calcula (ghi_toa, sin_elev) deterministas para un DatetimeIndex."""
    doy = np.asarray(time_idx.dayofyear, dtype=np.float64)
    hour = np.asarray(time_idx.hour + time_idx.minute / 60.0, dtype=np.float64)
    decl = np.deg2rad(23.45) * np.sin(np.deg2rad(360.0 * (284.0 + doy) / 365.0))
    omega = np.deg2rad(15.0 * (hour - 12.0))
    lat_r = np.deg2rad(lat_deg)
    sin_elev = np.clip(
        np.sin(lat_r) * np.sin(decl) + np.cos(lat_r) * np.cos(decl) * np.cos(omega),
        0.0,
        None,
    )
    e0 = 1.0 + 0.033 * np.cos(np.deg2rad(360.0 * doy / 365.0))
    ghi_toa = 1367.0 * e0 * sin_elev
    return ghi_toa.astype(np.float32), sin_elev.astype(np.float32)


class TimeXerSOFTSForecaster:
    """Predictor Climático Unificado MOS v3 (TimeXer + SOFTS + LightGBM Stacking + CQR)."""

    provider_name = "mos_v3"
    MAX_HORIZON_H = 72
    CONTEXT_LENGTH = 512

    def __init__(
        self,
        site_cfg: Optional[dict] = None,
        device: Optional[str] = None,
        use_hybrid_lgbm: bool = True,
        profile: str = "hybrid",  # "hybrid" | "neural" | "fast"
        heavy_dir: Path = ROOT / "reports" / "timexer_softs_colab_heavy",
        local_dir: Path = ROOT / "reports" / "timexer_softs_local",
    ):
        self.site_cfg = site_cfg or {
            "latitude": 1.2136,
            "longitude": -77.2811,
            "elevation_m": 2527.0,
            "timezone": "America/Bogota",
        }
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.profile = profile.lower()
        self.use_hybrid_lgbm = use_hybrid_lgbm and (self.profile == "hybrid")
        self.heavy_dir = Path(heavy_dir)
        self.local_dir = Path(local_dir)

        self._loaded = False
        self._cfg_v1 = None
        self._features = None
        self._tgt_idx = None
        self._stats = None
        self._clim = None

        self._tx_heavy_mos: Optional[TimeXerMOS] = None
        self._sf_heavy_mos: Optional[SOFTSMOS] = None
        self._tx_local_mos: Optional[TimeXerMOS] = None
        self._tx_heavy_hist: Optional[TimeXerMOS] = None
        self._sf_heavy_hist: Optional[SOFTSMOS] = None
        self._it_v1 = None
        self._lgbm_boosters = {}
        self._lgbm_vers = {}
        self._lgbm_feats = {}

        self._stack_weights = None
        self._stack_weights_neural = None
        self._cqr_deltas = None
        self._offline_bundle = None
        self._fast_cache = None

    @property
    def variables(self) -> list[str]:
        return list(WEATHER_VARIABLES)

    def to_device(self, device: str):
        """Mueve todos los modelos neuronales cargados al dispositivo indicado ('cuda' o 'cpu')."""
        self.device = device
        for m in (
            self._tx_heavy_mos,
            self._sf_heavy_mos,
            self._tx_local_mos,
            self._tx_heavy_hist,
            self._sf_heavy_hist,
            self._it_v1,
        ):
            if m is not None:
                m.to(device)
        return self

    def _load_lazy(self):
        if self._loaded:
            return

        cfg_path = ROOT / "modelos_itransformer" / "config_modelos.json"
        self._cfg_v1 = json.loads(cfg_path.read_text(encoding="utf-8"))
        self._features = list(self._cfg_v1["FEATURES"])
        self._tgt_idx = [self._features.index(f"{t}__tr") for t in WEATHER_VARIABLES]
        self._stats = {k: (float(v[0]), float(v[1])) for k, v in self._cfg_v1["stats"].items()}
        self._clim = {k: np.asarray(v, dtype=np.float32) for k, v in self._cfg_v1["clim"].items()}

        n_ch = len(self._features)
        L, H = 512, 72
        Q = (0.1, 0.5, 0.9)

        # 1) Cargar TimeXer_Heavy_MOS (d_model=256, patch_len=16, e_layers=3)
        ckpt_tx_hm = self.heavy_dir / "TimeXer_Heavy_MOS_best.pt"
        if ckpt_tx_hm.exists():
            m = TimeXerMOS(
                n_channels=n_ch, tgt_idx=self._tgt_idx, L=L, H=H, Q=Q,
                patch_len=16, d_model=256, n_heads=8, d_ff=512, e_layers=3,
                dropout=0.0, n_fut_covs=26, use_revin=True,
            ).to(self.device)
            m.load_state_dict(torch.load(ckpt_tx_hm, map_location=self.device, weights_only=True))
            m.eval()
            self._tx_heavy_mos = m

        # 2) Cargar SOFTS_Heavy_MOS (d_model=256, d_core=128, e_layers=4)
        ckpt_sf_hm = self.heavy_dir / "SOFTS_Heavy_MOS_best.pt"
        if ckpt_sf_hm.exists():
            m = SOFTSMOS(
                n_channels=n_ch, tgt_idx=self._tgt_idx, L=L, H=H, Q=Q,
                d_model=256, d_core=128, d_ff=512, e_layers=4,
                dropout=0.0, n_fut_covs=26, use_revin=True,
            ).to(self.device)
            m.load_state_dict(torch.load(ckpt_sf_hm, map_location=self.device, weights_only=True))
            m.eval()
            self._sf_heavy_mos = m

        # 3) Cargar TimeXer_MOS_NWP local (patch_len=32, d_model=128, e_layers=2)
        ckpt_tx_loc = self.local_dir / "TimeXer_MOS_NWP_best.pt"
        if ckpt_tx_loc.exists():
            m = TimeXerMOS(
                n_channels=n_ch, tgt_idx=self._tgt_idx, L=L, H=H, Q=Q,
                patch_len=32, d_model=128, n_heads=8, d_ff=256, e_layers=2,
                dropout=0.0, n_fut_covs=26, use_revin=True,
            ).to(self.device)
            m.load_state_dict(torch.load(ckpt_tx_loc, map_location=self.device, weights_only=True), strict=False)
            m.eval()
            self._tx_local_mos = m

        # 4) Cargar modelos históricos de respaldo (sin NWP)
        ckpt_tx_hh = self.heavy_dir / "TimeXer_Heavy_Hist_best.pt"
        if ckpt_tx_hh.exists():
            m = TimeXerMOS(
                n_channels=n_ch, tgt_idx=self._tgt_idx, L=L, H=H, Q=Q,
                patch_len=16, d_model=256, n_heads=8, d_ff=512, e_layers=3,
                dropout=0.0, n_fut_covs=16, use_revin=True,
            ).to(self.device)
            m.load_state_dict(torch.load(ckpt_tx_hh, map_location=self.device, weights_only=True))
            m.eval()
            self._tx_heavy_hist = m

        ckpt_sf_hh = self.heavy_dir / "SOFTS_Heavy_Hist_best.pt"
        if ckpt_sf_hh.exists():
            m = SOFTSMOS(
                n_channels=n_ch, tgt_idx=self._tgt_idx, L=L, H=H, Q=Q,
                d_model=256, d_core=128, d_ff=512, e_layers=4,
                dropout=0.0, n_fut_covs=16, use_revin=True,
            ).to(self.device)
            m.load_state_dict(torch.load(ckpt_sf_hh, map_location=self.device, weights_only=True))
            m.eval()
            self._sf_heavy_hist = m

        # 5) Cargar configuración de pesos de stacking y CQR
        stack_cfg_path = self.heavy_dir / "mos_v3_stacking_config.json"
        if stack_cfg_path.exists():
            cfg_s = json.loads(stack_cfg_path.read_text(encoding="utf-8"))
            self._stack_weights = cfg_s["weights"]
            self._stack_weights_neural = cfg_s.get("weights_neural_only", cfg_s["weights"])
        else:
            ens_cfg_path = self.heavy_dir / "ensemble_cqr_config.json"
            if ens_cfg_path.exists():
                w_tx = json.loads(ens_cfg_path.read_text(encoding="utf-8"))["ensemble_weights_timexer"]
                self._stack_weights = {
                    var: {"tx_heavy": float(w_tx[var]), "sf_heavy": float(1.0 - w_tx[var]), "tx_local": 0.0, "lgbm_v2": 0.0}
                    for var in WEATHER_VARIABLES
                }
            else:
                self._stack_weights = {
                    var: {"tx_heavy": 0.5, "sf_heavy": 0.5, "tx_local": 0.0, "lgbm_v2": 0.0}
                    for var in WEATHER_VARIABLES
                }
            self._stack_weights_neural = self._stack_weights

        cqr_path = self.heavy_dir / "cqr_deltas_72h.npz"
        if cqr_path.exists():
            npz = np.load(cqr_path)
            self._cqr_deltas = {var: npz[var].astype(np.float32) for var in WEATHER_VARIABLES if var in npz}
        else:
            self._cqr_deltas = {var: np.zeros(H, dtype=np.float32) for var in WEATHER_VARIABLES}

        if self.use_hybrid_lgbm:
            self._load_lgbm_boosters()

        self._loaded = True

    def _load_lgbm_boosters(self):
        try:
            import lightgbm as lgb
        except ImportError:
            logger.warning("LightGBM no disponible; operando en modo 100%% neuronal.")
            return

        models_dir = ROOT / "sistemas_inteligente_microrredes" / "optimization" / "prediction" / "mos" / "models"
        if not models_dir.exists():
            return

        v1_feats = [
            "proxy_ecmwf", "v1", "pers_h24", "ghi_toa", "hora",
            "nubes_ecmwf", "temp_ecmwf", "viento_ecmwf",
        ]
        v2_feats_map = {
            "cloud_cover": v1_feats,
            "wind_speed_100m": ["wind10_ecmwf", "pers_h24", "hora"],
            "direct_normal_irradiance": ["dni_ecmwf", "pers_h24", "hora"],
            "diffuse_radiation": ["dhi_ecmwf", "pers_h24", "hora"],
        }

        for var in WEATHER_VARIABLES:
            if var == "precipitation":
                continue
            p_v2 = models_dir / f"lgbm_mos_{var}_v2.txt"
            p_v1 = models_dir / f"lgbm_mos_{var}.txt"
            if p_v2.exists() and var in v2_feats_map:
                self._lgbm_boosters[var] = lgb.Booster(model_file=str(p_v2))
                self._lgbm_vers[var] = "v2"
                self._lgbm_feats[var] = v2_feats_map[var]
            elif p_v1.exists():
                self._lgbm_boosters[var] = lgb.Booster(model_file=str(p_v1))
                self._lgbm_vers[var] = "v1"
                self._lgbm_feats[var] = v1_feats

        if self._lgbm_boosters:
            self._it_v1 = build_itransformer().to(self.device)
            self._it_v1.eval()

    def _ensure_offline_bundle(self):
        if self._offline_bundle is None:
            from scripts.experimento_timexer_softs_mos import load_and_prepare_data
            self._offline_bundle = load_and_prepare_data()
        if self._fast_cache is None:
            era = self._offline_bundle["era"]
            ecw_df = self._offline_bundle["ecw_df"]
            self._fast_cache = {
                "era_hours": pd.to_datetime(era.index).hour.values.astype(np.int64),
                "era_hours_f32": pd.to_datetime(era.index).hour.values.astype(np.float32),
                "era_toa": era["ghi_toa"].values.astype(np.float32),
                "era_sin": era["sin_elev"].values.astype(np.float32),
                "era_vars": {v: era[v].values.astype(np.float32) for v in WEATHER_VARIABLES},
                "w10_kmh": ecw_df["wind_speed_10m"].values.astype(np.float32) * 3.6,
                "ghi_ecw": ecw_df["shortwave_radiation"].values.astype(np.float32),
                "dni_ecw": ecw_df["direct_normal_irradiance"].values.astype(np.float32),
                "dhi_ecw": ecw_df["diffuse_radiation"].values.astype(np.float32),
                "temp_ecw": ecw_df["temperature_2m"].values.astype(np.float32),
                "rh_ecw": ecw_df["relative_humidity_2m"].values.astype(np.float32),
                "cloud_ecw": ecw_df["cloud_cover"].values.astype(np.float32),
                "pres_ecw": ecw_df["surface_pressure"].values.astype(np.float32),
                "precip_ecw": ecw_df["precipitation"].values.astype(np.float32),
            }
        return self._offline_bundle

    def _decode_fast(self, pred_z: np.ndarray, window_idxs: np.ndarray) -> dict[str, np.ndarray]:
        """Decodificación vectorizada rápida sin reconstruir índices de 52,608 filas en cada llamada."""
        fc = self._fast_cache
        N = len(window_idxs)
        L, H = 512, 72

        hours_mat = np.empty((N, H), dtype=np.int64)
        denom_toa = np.empty((N, H), dtype=np.float32)
        denom_sin = np.empty((N, H), dtype=np.float32)

        eh = fc["era_hours"]
        etoa = fc["era_toa"]
        esin = fc["era_sin"]

        for k, i in enumerate(window_idxs):
            s = int(i) + L
            e = s + H
            hours_mat[k] = eh[s:e]
            denom_toa[k] = etoa[s:e]
            denom_sin[k] = esin[s:e]

        out_phys = {}
        for ti, var in enumerate(WEATHER_VARIABLES):
            m, s = self._stats[f"{var}__tr"]
            p_tr = pred_z[:, :, ti, :] * s + m
            sp = TRANSFORMS[var]
            if sp["type"] == "divide":
                d = denom_toa if sp["denom"] == "ghi_toa" else denom_sin
                phys = p_tr * d[:, :, None]
            elif sp["type"] == "anomaly":
                add = self._clim[var][hours_mat]
                phys = p_tr + add[:, :, None]
            else:
                phys = p_tr

            if var in ("relative_humidity_2m", "cloud_cover"):
                phys = np.clip(phys, 0.0, 100.0)
            elif var in (
                "shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation",
                "precipitation", "wind_speed_100m", "wind_speed_10m",
            ):
                phys = np.clip(phys, 0.0, None)
            out_phys[var] = phys
        return out_phys

    def predict_batch_from_bundle(
        self,
        window_idxs: np.ndarray,
        data_bundle: Optional[dict] = None,
        use_nwp: bool = True,
    ) -> dict[str, np.ndarray]:
        """Predice un lote de ventanas indexadas en `data_bundle` -> {var: (N, H, 3)}."""
        self._load_lazy()
        if data_bundle is not None and self._offline_bundle is None:
            self._offline_bundle = data_bundle
        bundle = self._ensure_offline_bundle()
        Xg = bundle["Xg"]
        Yg = bundle["Yg"]
        Z_ecw = bundle["Z_ecw"]

        N = len(window_idxs)
        L, H = 512, 72
        pers_offsets = L - 24 + (np.arange(H) % 24)
        w_nwp = NWP_CHANNEL_WEIGHTS[None, :]
        w_pers = PERS_CHANNEL_WEIGHTS[None, :]

        X_batch = np.empty((N, L, Xg.shape[1]), dtype=np.float32)
        Z_fut_26 = np.empty((N, H, 26), dtype=np.float32)
        Z_fut_16 = np.empty((N, H, 16), dtype=np.float32)
        base_mos_heavy = np.empty((N, H, len(WEATHER_VARIABLES)), dtype=np.float32)
        base_mos_local = np.empty((N, H, len(WEATHER_VARIABLES)), dtype=np.float32)
        base_hist = np.empty((N, H, len(WEATHER_VARIABLES)), dtype=np.float32)

        for k, i in enumerate(window_idxs):
            ii = int(i)
            X_batch[k] = Xg[ii:ii + L]
            pers_y = Yg[ii + pers_offsets]
            zf = Z_ecw[ii + L:ii + L + H]
            nwp_y = zf[:, :len(WEATHER_VARIABLES)]
            z_det = zf[:, len(WEATHER_VARIABLES):]

            Z_fut_26[k, :, :16] = zf
            Z_fut_26[k, :, 16:] = pers_y
            Z_fut_16[k, :, :6] = z_det
            Z_fut_16[k, :, 6:] = pers_y
            base_mos_heavy[k] = w_nwp * nwp_y + w_pers * pers_y
            base_mos_local[k] = 0.55 * nwp_y + 0.25 * pers_y
            base_hist[k] = 0.15 * pers_y

        def _run_neural(model, z_arr, base_arr, bs=128):
            preds_z = []
            with torch.no_grad():
                for s in range(0, N, bs):
                    xb = torch.from_numpy(X_batch[s:s + bs]).to(self.device)
                    zb = torch.from_numpy(z_arr[s:s + bs]).to(self.device)
                    bb = torch.from_numpy(base_arr[s:s + bs]).to(self.device)
                    pr = model(xb, z_fut=zb, base_fut=bb).cpu().numpy()
                    preds_z.append(pr)
            return self._decode_fast(np.concatenate(preds_z, axis=0), window_idxs)

        if not use_nwp:
            p_tx = _run_neural(self._tx_heavy_hist, Z_fut_16, base_hist)
            p_sf = _run_neural(self._sf_heavy_hist, Z_fut_16, base_hist)
            return {var: 0.55 * p_tx[var] + 0.45 * p_sf[var] for var in WEATHER_VARIABLES}

        # En perfil "fast", ejecutamos únicamente TimeXer_Heavy_MOS + CQR (1 sola red)
        if self.profile == "fast":
            p_tx_hm = _run_neural(self._tx_heavy_mos, Z_fut_26, base_mos_heavy)
            out = {}
            for var in WEATHER_VARIABLES:
                cal = p_tx_hm[var].copy()
                delta = self._cqr_deltas.get(var, np.zeros(H, dtype=np.float32))[None, :]
                cal[:, :, 0] = np.minimum(cal[:, :, 1], cal[:, :, 0] - delta)
                cal[:, :, 2] = np.maximum(cal[:, :, 1], cal[:, :, 2] + delta)
                if var in ("relative_humidity_2m", "cloud_cover"):
                    cal = np.clip(cal, 0.0, 100.0)
                elif var in (
                    "shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation",
                    "precipitation", "wind_speed_100m", "wind_speed_10m",
                ):
                    cal = np.clip(cal, 0.0, None)
                    if var in ("shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation"):
                        night_mask = cal[:, :, 1] < 1.0
                        cal[:, :, 0][night_mask] = 0.0
                        cal[:, :, 1][night_mask] = 0.0
                        cal[:, :, 2][night_mask] = 0.0
                out[var] = np.sort(cal, axis=-1)
            return out

        weights_map = self._stack_weights_neural if self.profile == "neural" else self._stack_weights

        # Ejecutar solo los expertos que tengan peso > 0 en al menos una variable
        need_txh = any(weights_map[v].get("tx_heavy", 0.0) > 0.0 for v in WEATHER_VARIABLES)
        need_sfh = any(weights_map[v].get("sf_heavy", 0.0) > 0.0 for v in WEATHER_VARIABLES)
        need_txl = self._tx_local_mos is not None and any(weights_map[v].get("tx_local", 0.0) > 0.0 for v in WEATHER_VARIABLES)

        p_tx_hm = _run_neural(self._tx_heavy_mos, Z_fut_26, base_mos_heavy) if need_txh else None
        p_sf_hm = _run_neural(self._sf_heavy_mos, Z_fut_26, base_mos_heavy) if need_sfh else p_tx_hm
        p_tx_loc = _run_neural(self._tx_local_mos, Z_fut_26, base_mos_local) if need_txl else p_tx_hm

        need_lgbm = (
            self.profile == "hybrid"
            and self.use_hybrid_lgbm
            and bool(self._lgbm_boosters)
            and any(weights_map.get(v, {}).get("lgbm_v2", 0.0) > 0.0 for v in WEATHER_VARIABLES)
        )
        p_lgbm = self._predict_lgbm_batch(window_idxs, X_batch) if need_lgbm else None

        out = {}
        for var in WEATHER_VARIABLES:
            w = weights_map[var]
            w_txh = float(w.get("tx_heavy", 0.5))
            w_sfh = float(w.get("sf_heavy", 0.5))
            w_txl = float(w.get("tx_local", 0.0))
            w_lgb = float(w.get("lgbm_v2", 0.0)) if p_lgbm is not None else 0.0
            w_neural_sum = max(1e-6, w_txh + w_sfh + w_txl)

            q_neural = (
                w_txh * p_tx_hm[var] + w_sfh * p_sf_hm[var] + w_txl * p_tx_loc[var]
            ) / w_neural_sum

            if w_lgb > 0.0 and p_lgbm is not None:
                p50_blend = (
                    w_txh * p_tx_hm[var][:, :, 1]
                    + w_sfh * p_sf_hm[var][:, :, 1]
                    + w_txl * p_tx_loc[var][:, :, 1]
                    + w_lgb * p_lgbm[var]
                )
                half_lo = np.maximum(0.0, q_neural[:, :, 1] - q_neural[:, :, 0])
                half_hi = np.maximum(0.0, q_neural[:, :, 2] - q_neural[:, :, 1])
                cal = np.empty_like(q_neural)
                cal[:, :, 1] = p50_blend
                cal[:, :, 0] = p50_blend - half_lo
                cal[:, :, 2] = p50_blend + half_hi
            else:
                cal = q_neural.copy()

            delta = self._cqr_deltas.get(var, np.zeros(H, dtype=np.float32))[None, :]
            cal[:, :, 0] = np.minimum(cal[:, :, 1], cal[:, :, 0] - delta)
            cal[:, :, 2] = np.maximum(cal[:, :, 1], cal[:, :, 2] + delta)

            if var in ("relative_humidity_2m", "cloud_cover"):
                cal = np.clip(cal, 0.0, 100.0)
            elif var in (
                "shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation",
                "precipitation", "wind_speed_100m", "wind_speed_10m",
            ):
                cal = np.clip(cal, 0.0, None)
                if var in ("shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation"):
                    night_mask = cal[:, :, 1] < 1.0
                    cal[:, :, 0][night_mask] = 0.0
                    cal[:, :, 1][night_mask] = 0.0
                    cal[:, :, 2][night_mask] = 0.0
            out[var] = np.sort(cal, axis=-1)
        return out

    def _predict_lgbm_batch(
        self,
        window_idxs: np.ndarray,
        X_batch: np.ndarray,
        bundle: Optional[dict] = None,
        era: Optional[pd.DataFrame] = None,
        ecw_df: Optional[pd.DataFrame] = None,
    ) -> dict[str, np.ndarray]:
        """Evalúa los boosters LightGBM MOS v2 usando arreglos pre-cacheados (cero copias de DataFrame)."""
        self._ensure_offline_bundle()
        fc = self._fast_cache
        N = len(window_idxs)
        L, H = 512, 72
        pers_offsets = L - 24 + (np.arange(H) % 24)

        it_preds_z = []
        with torch.no_grad():
            for s in range(0, N, 128):
                xb = torch.from_numpy(X_batch[s:s + 128]).to(self.device)
                pr = self._it_v1(xb)
                pr, _ = torch.sort(pr, dim=-1)
                it_preds_z.append(pr.cpu().numpy())
        it_phys = self._decode_fast(np.concatenate(it_preds_z, axis=0), window_idxs)

        sl_list = [slice(int(i) + L, int(i) + L + H) for i in window_idxs]
        ghi_ecw = np.concatenate([fc["ghi_ecw"][sl] for sl in sl_list])
        dni_ecw = np.concatenate([fc["dni_ecw"][sl] for sl in sl_list])
        dhi_ecw = np.concatenate([fc["dhi_ecw"][sl] for sl in sl_list])
        temp_ecw = np.concatenate([fc["temp_ecw"][sl] for sl in sl_list])
        rh_ecw = np.concatenate([fc["rh_ecw"][sl] for sl in sl_list])
        cloud_ecw = np.concatenate([fc["cloud_ecw"][sl] for sl in sl_list])
        pres_ecw = np.concatenate([fc["pres_ecw"][sl] for sl in sl_list])
        w10_kmh = np.concatenate([fc["w10_kmh"][sl] for sl in sl_list])
        toa_vec = np.concatenate([fc["era_toa"][sl] for sl in sl_list])
        hora_vec = np.concatenate([fc["era_hours_f32"][sl] for sl in sl_list])

        proxy_map = {
            "shortwave_radiation": ghi_ecw,
            "direct_normal_irradiance": ghi_ecw,
            "diffuse_radiation": ghi_ecw,
            "temperature_2m": temp_ecw,
            "relative_humidity_2m": rh_ecw,
            "cloud_cover": cloud_ecw,
            "wind_speed_100m": w10_kmh * 1.3,
            "wind_speed_10m": w10_kmh,
            "surface_pressure": pres_ecw,
        }

        out_lgbm = {}
        for var in WEATHER_VARIABLES:
            if var == "precipitation" or var not in self._lgbm_boosters:
                out_lgbm[var] = np.stack([fc["precip_ecw"][sl] for sl in sl_list], axis=0)
                continue

            era_var = fc["era_vars"][var]
            pers_vec = np.concatenate([era_var[int(i) + pers_offsets] for i in window_idxs])
            v1_vec = it_phys[var][:, :, 1].ravel()

            cols = {
                "proxy_ecmwf": proxy_map[var],
                "v1": v1_vec,
                "pers_h24": pers_vec,
                "ghi_toa": toa_vec,
                "hora": hora_vec,
                "nubes_ecmwf": cloud_ecw,
                "temp_ecmwf": temp_ecw,
                "viento_ecmwf": w10_kmh,
                "wind10_ecmwf": w10_kmh,
                "dni_ecmwf": dni_ecw,
                "dhi_ecmwf": dhi_ecw,
            }
            b = self._lgbm_boosters[var]
            feat_names = self._lgbm_feats[var]
            X_mat = np.stack([cols[fn] for fn in feat_names], axis=1)
            pred_flat = b.predict(np.nan_to_num(X_mat, nan=0.0)).astype(np.float32)
            pred_2d = pred_flat.reshape(N, H)
            if var in ("relative_humidity_2m", "cloud_cover"):
                pred_2d = np.clip(pred_2d, 0.0, 100.0)
            elif var in (
                "shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation",
                "wind_speed_100m", "wind_speed_10m", "precipitation",
            ):
                pred_2d = np.clip(pred_2d, 0.0, None)
            out_lgbm[var] = pred_2d
        return out_lgbm

    def predict_72h(
        self,
        anchor: Optional[pd.Timestamp | str] = None,
        days: float = 3.0,
    ) -> MOSv3ForecastResult:
        """Emite el pronóstico de hasta 72h (P10, P50, P90) para la fecha/hora `anchor`."""
        horizon = max(1, min(self.MAX_HORIZON_H, int(days * 24)))
        self._load_lazy()
        tz = self.site_cfg.get("timezone", "America/Bogota")

        bundle = self._ensure_offline_bundle()
        era = bundle["era"]

        if anchor is None:
            win_idx = len(era) - self.CONTEXT_LENGTH - self.MAX_HORIZON_H
        else:
            ts = pd.Timestamp(anchor)
            if ts.tz is not None:
                ts = ts.tz_convert(tz).tz_localize(None)
            pos = int(np.searchsorted(era.index, ts))
            win_idx = max(0, min(pos - self.CONTEXT_LENGTH, len(era) - self.CONTEXT_LENGTH - self.MAX_HORIZON_H))

        pred_dict = self.predict_batch_from_bundle(np.array([win_idx]), bundle, use_nwp=True)
        fut_index = pd.DatetimeIndex(era.index[win_idx + self.CONTEXT_LENGTH:win_idx + self.CONTEXT_LENGTH + horizon]).tz_localize(tz)

        p10_df = pd.DataFrame({var: pred_dict[var][0, :horizon, 0] for var in WEATHER_VARIABLES}, index=fut_index)
        p50_df = pd.DataFrame({var: pred_dict[var][0, :horizon, 1] for var in WEATHER_VARIABLES}, index=fut_index)
        p90_df = pd.DataFrame({var: pred_dict[var][0, :horizon, 2] for var in WEATHER_VARIABLES}, index=fut_index)

        return MOSv3ForecastResult(
            data=p50_df.astype("float64"),
            horizon_h=horizon,
            provider=self.provider_name,
            p10=p10_df.astype("float64"),
            p90=p90_df.astype("float64"),
            mode="mos_nwp",
        )

    def forecast(
        self,
        days: float = 1.0,
        anchor: Optional[pd.Timestamp | str] = None,
    ) -> MOSv3ForecastResult:
        """Método compatible 1 a 1 con `ClimateForecaster.forecast(days, anchor)` del MPC."""
        return self.predict_72h(anchor=anchor, days=days)
