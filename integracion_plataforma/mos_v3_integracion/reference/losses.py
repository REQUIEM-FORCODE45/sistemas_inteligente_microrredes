"""Funciones de pérdida avanzadas para predicción meteorológica multi-horizonte.

Implementa las funciones de costo propuestas en la literatura (2024-2026) para
eliminar el retraso de fase (lag), el sesgo de baja frecuencia y el aplanamiento
de rampas en irradiancia solar, nubosidad y viento:

1. PinballLoss: pérdida cuantílica estándar para P10/P50/P90.
2. DBLoss (Decomposition-Based Loss, NeurIPS 2025): descompone la secuencia predicha
   y la verdad terreno en el horizonte H mediante un bloque de suavizado temporal
   en tendencia (baja frecuencia) y fluctuación rápida (alta frecuencia / rampas),
   ponderando dinámicamente ambas con detención de gradiente (stopgrad).
3. RampMorphologyLoss (Inspirada en DILATE / Shape & Time): penaliza errores en la
   primera diferencia temporal (pendiente de rampa horaria Δy_t), pérdida de
   amplitud/varianza intra-ventana (evita colapso a constante como en cloud_cover)
   y desfase temporal local mediante ventana deslizante suave (local Soft-DTW).
4. HybridForecastLoss: combina PinballLoss + DBLoss + RampMorphologyLoss.
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F


class PinballLoss(nn.Module):
    """Pérdida cuantílica multi-horizonte con pesos opcionales por variable."""

    def __init__(self, quantiles: list[float] | tuple[float, ...] = (0.1, 0.5, 0.9),
                 channel_weights: torch.Tensor | None = None):
        super().__init__()
        self.register_buffer("q", torch.tensor(list(quantiles), dtype=torch.float32).view(1, 1, 1, -1))
        if channel_weights is not None:
            self.register_buffer("cw", channel_weights.view(1, 1, -1, 1))
        else:
            self.cw = None

    def forward(self, pred: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
        """
        pred:   (B, H, C, Q)
        target: (B, H, C)
        """
        q = self.q.to(device=pred.device, dtype=pred.dtype)
        err = target.unsqueeze(-1).to(dtype=pred.dtype) - pred
        loss = torch.maximum(q * err, (q - 1.0) * err)
        if self.cw is not None:
            loss = loss * self.cw.to(device=pred.device, dtype=pred.dtype)
        return loss.mean()


class DBLoss(nn.Module):
    """Decomposition-Based Loss (NeurIPS 2025).

    Separa en el horizonte H la componente de tendencia (media móvil causal/simétrica)
    y la componente de alta frecuencia (estacionalidad intra-diaria / rampa rápida).
    Usa stopgrad sobre la razón de magnitudes para balancear automáticamente el
    gradiente entre bajas y altas frecuencias.
    """

    def __init__(self, kernel_size: int = 5, eps: float = 1e-5):
        super().__init__()
        self.kernel_size = kernel_size
        self.eps = eps

    def _decompose(self, seq: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """seq: (B, H, C) -> (trend, high_freq) ambos (B, H, C)."""
        # Permutar a (B, C, H) para aplicar AvgPool1d con padding reflect
        x = seq.permute(0, 2, 1)
        pad = self.kernel_size // 2
        x_pad = F.pad(x, (pad, pad), mode="replicate")
        trend = F.avg_pool1d(x_pad, kernel_size=self.kernel_size, stride=1)
        trend = trend.permute(0, 2, 1)
        high_freq = seq - trend
        return trend, high_freq

    def forward(self, pred_p50: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
        """
        pred_p50: (B, H, C)
        target:   (B, H, C)
        """
        pred_trend, pred_high = self._decompose(pred_p50)
        true_trend, true_high = self._decompose(target)

        loss_trend = F.l1_loss(pred_trend, true_trend, reduction="none").mean(dim=(0, 1))  # (C,)
        loss_high = F.l1_loss(pred_high, true_high, reduction="none").mean(dim=(0, 1))    # (C,)

        # Razón de alineación con stopgrad (.detach()) para evitar que una componente aplaste a la otra
        ratio = (loss_trend.detach() / (loss_high.detach() + self.eps)).clamp(0.2, 5.0)
        weighted = 0.5 * (loss_trend + ratio * loss_high)
        return weighted.mean()


class RampMorphologyLoss(nn.Module):
    """Pérdida morfológica y temporal ligera (inspirada en DILATE).

    1. Pendiente de rampa (Δt): penaliza el error en la tasa de cambio horaria
       (y_{t+1} - y_t) y aceleración (segunda diferencia), corrigiendo el retraso de fase.
    2. Preservación de variabilidad intra-horizonte (std matching): penaliza cuando
       el modelo emite una línea plana (std -> 0) ante series volátiles como nubosidad.
    3. Alineación temporal local (Soft-Min Shift): evalúa desfases de ±1h con penalización
       temporal explícita (TDI local) para empujar los picos a la hora exacta.
    """

    def __init__(self, w_diff1: float = 1.0, w_diff2: float = 0.3,
                 w_std: float = 0.4, w_tdi: float = 0.3):
        super().__init__()
        self.w_diff1 = w_diff1
        self.w_diff2 = w_diff2
        self.w_std = w_std
        self.w_tdi = w_tdi

    def forward(self, pred_p50: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
        """
        pred_p50: (B, H, C)
        target:   (B, H, C)
        """
        # 1) Primera diferencia (rampa horaria)
        dp = pred_p50[:, 1:, :] - pred_p50[:, :-1, :]
        dt = target[:, 1:, :] - target[:, :-1, :]
        loss_d1 = F.l1_loss(dp, dt)

        # 2) Segunda diferencia (curvatura en picos y valles)
        d2p = dp[:, 1:, :] - dp[:, :-1, :]
        d2t = dt[:, 1:, :] - dt[:, :-1, :]
        loss_d2 = F.l1_loss(d2p, d2t)

        # 3) Preservación de amplitud/desviación estándar por ventana (anti-aplanamiento)
        std_p = torch.sqrt(pred_p50.var(dim=1, unbiased=False) + 1e-6)
        std_t = torch.sqrt(target.var(dim=1, unbiased=False) + 1e-6)
        loss_std = F.l1_loss(std_p, std_t)

        # 4) Penalización de distorsión temporal local (TDI local ±1 paso)
        # Si el modelo predice la rampa desplazada 1h antes o después, medimos la asimetría
        err_0 = (pred_p50[:, 1:-1, :] - target[:, 1:-1, :]).abs()
        err_lag_plus = (pred_p50[:, 2:, :] - target[:, 1:-1, :]).abs()   # pred retrasada +1h
        err_lag_minus = (pred_p50[:, :-2, :] - target[:, 1:-1, :]).abs() # pred adelantada -1h
        # Si err_lag_plus < err_0, hay retraso de fase (lag): penalizar proporcionalmente
        lag_penalty = F.relu(err_0 - 0.5 * (err_lag_plus + err_lag_minus)).mean()

        return (self.w_diff1 * loss_d1
                + self.w_diff2 * loss_d2
                + self.w_std * loss_std
                + self.w_tdi * lag_penalty)


class HybridForecastLoss(nn.Module):
    """Pérdida combinada: Pinball (cuantiles) + DBLoss (frecuencia) + RampMorphology (forma/fase)."""

    def __init__(self, quantiles: list[float] | tuple[float, ...] = (0.1, 0.5, 0.9),
                 lambda_db: float = 0.35, lambda_ramp: float = 0.35,
                 channel_weights: torch.Tensor | None = None):
        super().__init__()
        self.pinball = PinballLoss(quantiles=quantiles, channel_weights=channel_weights)
        self.dbloss = DBLoss(kernel_size=5)
        self.ramploss = RampMorphologyLoss()
        self.lambda_db = lambda_db
        self.lambda_ramp = lambda_ramp
        self.p50_idx = list(quantiles).index(0.5) if 0.5 in quantiles else len(quantiles) // 2

    def forward(self, pred: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
        """
        pred:   (B, H, C, Q)
        target: (B, H, C)
        """
        l_pb = self.pinball(pred, target)
        pred_p50 = pred[..., self.p50_idx]
        l_db = self.dbloss(pred_p50, target)
        l_ramp = self.ramploss(pred_p50, target)
        return l_pb + self.lambda_db * l_db + self.lambda_ramp * l_ramp
