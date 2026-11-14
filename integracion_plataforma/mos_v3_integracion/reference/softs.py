"""SOFTS (NeurIPS 2024) con descomposición dual en frecuencia y módulo STAR.

Implementa la arquitectura SOFTS (Series-cOre Fused Time Series forecaster)
descrita en la investigación (págs. 6, 13 y 16 del PDF):
- Descomposición causal biescala (Baja Frecuencia + Alta Frecuencia): antes de la
  proyección lineal, separa cada serie en su tendencia suave y su fluctuación
  rápida (rampas intra-diarias) evitando que la proyección lineal diluya los
  eventos bruscos de nubosidad y viento.
- Módulo STAR (STar Aggregate-Redistribute): sustituye la autoatención cuadrática
  O(C^2) por una topología centralizada en estrella O(C) que construye una
  representación nuclear global mediante pooling estocástico (softmax sobre canales)
  y la despacha a cada serie, siendo inmune a canales ruidosos o anómalos.
- Soporte opcional de covariables futuras NWP (SOFTS-MOS) y Gated RevIN.
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F

from src.models.timexer import AdaptiveGatedRevIN


class CausalDualBandDecomposition(nn.Module):
    """Separa causalmente una ventana histórica en Baja Frecuencia y Alta Frecuencia."""

    def __init__(self, kernel_size: int = 12):
        super().__init__()
        self.kernel_size = kernel_size

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """x: (B, L, C) -> (x_low, x_high) ambos (B, L, C) sin fuga futura."""
        xc = x.permute(0, 2, 1)  # (B, C, L)
        # Padding estrictamente a la izquierda (causal)
        xc_pad = F.pad(xc, (self.kernel_size - 1, 0), mode="replicate")
        low = F.avg_pool1d(xc_pad, kernel_size=self.kernel_size, stride=1).permute(0, 2, 1)
        high = x - low
        return low, high


class STARBlock(nn.Module):
    """Módulo STar Aggregate-Redistribute (NeurIPS 2024) con FFN."""

    def __init__(self, d_model: int, d_core: int = 64, d_ff: int = 256, dropout: float = 0.1):
        super().__init__()
        self.gen1 = nn.Linear(d_model, d_model)
        self.gen2 = nn.Linear(d_model, d_core)
        self.gen3 = nn.Linear(d_model + d_core, d_model)
        self.gen4 = nn.Linear(d_model, d_model)
        self.norm1 = nn.LayerNorm(d_model)
        self.ffn = nn.Sequential(
            nn.Linear(d_model, d_ff),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_ff, d_model),
            nn.Dropout(dropout),
        )
        self.norm2 = nn.LayerNorm(d_model)

    def forward(self, z: torch.Tensor) -> torch.Tensor:
        """z: (B, C_total, d_model)."""
        B, C, _ = z.shape
        # 1) Agregación al núcleo estrella (proyección estocástica inmune a outliers)
        core_raw = self.gen2(F.gelu(self.gen1(z)))  # (B, C, d_core)
        weights = F.softmax(core_raw, dim=1)         # (B, C, d_core)
        core = torch.sum(core_raw * weights, dim=1, keepdim=True).expand(B, C, -1)

        # 2) Redistribución y fusión con cada canal
        fused = torch.cat([z, core], dim=-1)
        fused = self.gen4(F.gelu(self.gen3(fused)))
        z = self.norm1(z + fused)

        # 3) FFN por canal
        z = self.norm2(z + self.ffn(z))
        return z


class SOFTSMOS(nn.Module):
    """Arquitectura SOFTS biescala con soporte opcional de NWP futuro (SOFTS-MOS)."""

    def __init__(
        self,
        n_channels: int,
        tgt_idx: list[int],
        L: int = 512,
        H: int = 72,
        Q: tuple[float, ...] = (0.1, 0.5, 0.9),
        d_model: int = 128,
        d_core: int = 64,
        d_ff: int = 256,
        e_layers: int = 3,
        dropout: float = 0.1,
        n_fut_covs: int = 0,
        use_revin: bool = True,
    ):
        super().__init__()
        self.n_channels = n_channels
        self.n_targets = len(tgt_idx)
        self.L = L
        self.H = H
        self.Q = list(Q)
        self.n_q = len(self.Q)
        self.n_fut_covs = n_fut_covs
        self.use_revin = use_revin

        self.register_buffer("tgt_idx", torch.tensor(tgt_idx, dtype=torch.long))

        if use_revin:
            self.revin = AdaptiveGatedRevIN(n_channels)

        self.decomp = CausalDualBandDecomposition(kernel_size=12)
        # Proyectores separados para baja frecuencia (L completa) y alta frecuencia (últimas 96h + L)
        self.L_recent = min(96, L)
        self.embed_low = nn.Linear(L, d_model)
        self.embed_high = nn.Linear(L + self.L_recent, d_model)
        self.var_embed = nn.Parameter(torch.randn(1, n_channels, d_model) * 0.02)

        if n_fut_covs > 0:
            self.fut_embed = nn.Linear(H, d_model)
            self.fut_var_embed = nn.Parameter(torch.randn(1, n_fut_covs, d_model) * 0.02)
            self.step_fut_proj = nn.Sequential(
                nn.Linear(n_fut_covs, d_model),
                nn.GELU(),
                nn.Linear(d_model, self.n_targets * 32),
            )
            self.mos_head = nn.Sequential(
                nn.Linear(32 + self.n_q, 64),
                nn.GELU(),
                nn.Linear(64, self.n_q),
            )

        self.blocks_low = nn.ModuleList([
            STARBlock(d_model=d_model, d_core=d_core, d_ff=d_ff, dropout=dropout)
            for _ in range(e_layers)
        ])
        self.blocks_high = nn.ModuleList([
            STARBlock(d_model=d_model, d_core=d_core, d_ff=d_ff, dropout=dropout)
            for _ in range(e_layers)
        ])

        self.base_gate = nn.Parameter(torch.ones(1, H, self.n_targets, 1))
        if n_fut_covs >= 2 * self.n_targets:
            self.nwp_pers_gate = nn.Parameter(torch.zeros(1, H, self.n_targets, 2))
        else:
            self.nwp_pers_gate = None

        self.head = nn.Sequential(
            nn.Linear(d_model * 2, d_ff),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_ff, H * self.n_q),
        )

    def forward(self, x: torch.Tensor, z_fut: torch.Tensor | None = None,
                base_fut: torch.Tensor | None = None) -> torch.Tensor:
        B, _, _ = x.shape

        if self.use_revin:
            x_norm, eff_mean, eff_std, _ = self.revin.normalize(x)
        else:
            x_norm = x

        x_low, x_high = self.decomp(x_norm)
        x_high_cat = torch.cat([x_high, x_high[:, -self.L_recent:, :]], dim=1)

        z_low = self.embed_low(x_low.permute(0, 2, 1)) + self.var_embed
        z_high = self.embed_high(x_high_cat.permute(0, 2, 1)) + self.var_embed

        if z_fut is not None and self.n_fut_covs > 0:
            zf_tok = self.fut_embed(z_fut.permute(0, 2, 1)) + self.fut_var_embed
            z_low = torch.cat([z_low, zf_tok], dim=1)
            z_high = torch.cat([z_high, zf_tok], dim=1)

        for blk_l, blk_h in zip(self.blocks_low, self.blocks_high):
            z_low = blk_l(z_low)
            z_high = blk_h(z_high)

        # Seleccionar únicamente los canales objetivo de las primeras C columnas
        z_low_tgt = z_low[:, :self.n_channels, :].index_select(1, self.tgt_idx)
        z_high_tgt = z_high[:, :self.n_channels, :].index_select(1, self.tgt_idx)

        z_cat = torch.cat([z_low_tgt, z_high_tgt], dim=-1)  # (B, C_tgt, 2*d_model)
        out = self.head(z_cat).view(B, self.n_targets, self.H, self.n_q)
        out = out.permute(0, 2, 1, 3).contiguous()          # (B, H, C_tgt, Q)

        if self.use_revin:
            out = self.revin.denormalize(out, eff_mean, eff_std, self.tgt_idx)

        if z_fut is not None and self.n_fut_covs > 0:
            step_feat = self.step_fut_proj(z_fut).view(B, self.H, self.n_targets, 32)
            mos_in = torch.cat([out, step_feat], dim=-1)
            out = out + self.mos_head(mos_in)

        if base_fut is not None:
            out = out + self.base_gate * base_fut.unsqueeze(-1)
        if self.nwp_pers_gate is not None and z_fut is not None and z_fut.shape[-1] >= 2 * self.n_targets:
            nwp_part = z_fut[:, :, :self.n_targets]
            pers_part = z_fut[:, :, -self.n_targets:]
            dyn_anchor = (
                self.nwp_pers_gate[..., 0] * nwp_part
                + self.nwp_pers_gate[..., 1] * pers_part
            )
            out = out + dyn_anchor.unsqueeze(-1)

        out, _ = torch.sort(out.float(), dim=-1)
        return out
