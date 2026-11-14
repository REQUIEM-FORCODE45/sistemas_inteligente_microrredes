"""TimeXer (NeurIPS 2024) y TimeXer-MOS para predicción meteorológica en microrredes.

Implementa la arquitectura TimeXer (Empowering Transformers for Time Series
Forecasting with Exogenous Variables, Universidad de Tsinghua):
- Rama Endógena (variables objetivo): divide la serie en parches temporales
  (capturando eventos de rampa locales) y añade un Token Global aprendible por
  variable que resume el estado macroscópico del canal.
- Rama Exógena (covariables históricas + pronósticos NWP futuros ECMWF): proyecta
  cada serie exógena como un token a nivel de variable (admitiendo longitudes de
  ventana distintas L != H).
- Atención Cruzada Exógena-a-Endógena (Cross-Attention): el Token Global endógeno
  consulta (Query) los tokens exógenos históricos y futuros (Key, Value).
- Gated RevIN adaptativo por canal: evita que la normalización por instancia
  destruya la escala física en variables fuertemente asimétricas (GHI, nubes).
- Modo Cascada Residual MOS: permite corregir directamente el pronóstico futuro
  NWP/persistencia paso a paso y emite cuantiles ordenados (P10 <= P50 <= P90).
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F


class AdaptiveGatedRevIN(nn.Module):
    """RevIN con compuerta aprendible por canal (resuelve sesgo RevIN en series asimétricas)."""

    def __init__(self, n_channels: int, eps: float = 1e-5):
        super().__init__()
        self.eps = eps
        # gate=0 -> sin RevIN (usa z-score global); gate=1 -> RevIN completo
        self.gate_logit = nn.Parameter(torch.zeros(1, 1, n_channels))

    def normalize(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        mean = x.mean(dim=1, keepdim=True)
        std = x.std(dim=1, keepdim=True) + self.eps
        gate = torch.sigmoid(self.gate_logit)
        eff_mean = gate * mean
        eff_std = gate * std + (1.0 - gate) * 1.0
        x_norm = (x - eff_mean) / eff_std
        return x_norm, eff_mean, eff_std, gate

    @staticmethod
    def denormalize(out: torch.Tensor, eff_mean: torch.Tensor, eff_std: torch.Tensor,
                    tgt_idx: torch.Tensor | None = None) -> torch.Tensor:
        """out: (B, H, C_tgt, Q), eff_mean/eff_std: (B, 1, C)."""
        if tgt_idx is not None and tgt_idx.numel() > 0:
            m = eff_mean.index_select(2, tgt_idx).unsqueeze(-1)
            s = eff_std.index_select(2, tgt_idx).unsqueeze(-1)
        else:
            m = eff_mean.unsqueeze(-1)
            s = eff_std.unsqueeze(-1)
        return out * s + m


class TimeXerBlock(nn.Module):
    """Bloque TimeXer: Autoatención Temporal en Parches + Atención Cruzada con Exógenas."""

    def __init__(self, d_model: int, n_heads: int, d_ff: int, dropout: float = 0.1):
        super().__init__()
        # 1) Autoatención temporal intra-canal (parches endógenos + token global)
        self.self_attn = nn.MultiheadAttention(
            d_model, n_heads, dropout=dropout, batch_first=True
        )
        self.norm1 = nn.LayerNorm(d_model)

        # 2) Atención cruzada: Token Global Endógeno (Query) <- Tokens Exógenos (Key, Value)
        self.cross_attn = nn.MultiheadAttention(
            d_model, n_heads, dropout=dropout, batch_first=True
        )
        self.norm2 = nn.LayerNorm(d_model)

        # 3) FFN por token
        self.ffn = nn.Sequential(
            nn.Linear(d_model, d_ff),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_ff, d_model),
            nn.Dropout(dropout),
        )
        self.norm3 = nn.LayerNorm(d_model)

    def forward(self, endo_tokens: torch.Tensor, exo_tokens: torch.Tensor,
                n_targets: int) -> torch.Tensor:
        """
        endo_tokens: (B * C_tgt, N_p + 1, d_model)  [último token es el Global Token]
        exo_tokens:  (B, C_exo_total, d_model)
        """
        BC, Np1, D = endo_tokens.shape
        B = exo_tokens.shape[0]

        # Paso 1: Autoatención sobre parches temporales + token global de cada serie endógena
        attn_out, _ = self.self_attn(endo_tokens, endo_tokens, endo_tokens, need_weights=False)
        endo_tokens = self.norm1(endo_tokens + attn_out)

        # Paso 2: Extraer los Tokens Globales endógenos (B, C_tgt, D) para consultar a las exógenas
        endo_reshaped = endo_tokens.view(B, n_targets, Np1, D)
        patches = endo_reshaped[:, :, :-1, :]       # (B, C_tgt, N_p, D)
        global_tok = endo_reshaped[:, :, -1, :]     # (B, C_tgt, D)

        # Cross-Attention: Query = global_tok (B, C_tgt, D), Key/Value = exo_tokens (B, C_exo_total, D)
        cross_out, _ = self.cross_attn(global_tok, exo_tokens, exo_tokens, need_weights=False)
        global_tok = self.norm2(global_tok + cross_out)

        # Reconstruir secuencia (parches + token global enriquecido)
        endo_merged = torch.cat([patches, global_tok.unsqueeze(2)], dim=2).view(BC, Np1, D)

        # Paso 3: Feed-Forward Network
        endo_merged = self.norm3(endo_merged + self.ffn(endo_merged))
        return endo_merged


class TimeXerMOS(nn.Module):
    """Arquitectura TimeXer con soporte nativo para NWP futuro (MOS Neuronal) y Δkt.

    Soporta dos modos de operación con la misma clase:
    - Modo Histórico Puro (`z_fut=None`): usa las 33 series históricas divididas en
      los 10 canales endógenos (por parches) y las 33 series como contexto exógeno.
    - Modo MOS con Exógenas Futuras (`z_fut` de forma `(B, H, C_fut)`): inyecta además
      los pronósticos futuros de ECMWF + geometría solar + persistencia tanto en la
      atención cruzada global como en un decodificador residual horario por paso h.
    """

    def __init__(
        self,
        n_channels: int,
        tgt_idx: list[int],
        L: int = 512,
        H: int = 72,
        Q: tuple[float, ...] = (0.1, 0.5, 0.9),
        patch_len: int = 32,
        d_model: int = 128,
        n_heads: int = 8,
        d_ff: int = 256,
        e_layers: int = 2,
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
        self.patch_len = patch_len
        self.n_patches = L // patch_len
        self.L_eff = self.n_patches * patch_len
        self.d_model = d_model
        self.n_fut_covs = n_fut_covs
        self.use_revin = use_revin

        self.register_buffer("tgt_idx", torch.tensor(tgt_idx, dtype=torch.long))

        if use_revin:
            self.revin = AdaptiveGatedRevIN(n_channels)

        # Embedding de parches temporales para las series endógenas
        self.patch_embed = nn.Linear(patch_len, d_model)
        self.pos_embed = nn.Parameter(torch.randn(1, self.n_patches, d_model) * 0.02)
        # Token Global aprendible para cada variable endógena
        self.global_token = nn.Parameter(torch.randn(1, self.n_targets, 1, d_model) * 0.02)
        self.endo_var_embed = nn.Parameter(torch.randn(1, self.n_targets, 1, d_model) * 0.02)

        # Embedding a nivel de variable para todo el contexto histórico (L -> d_model)
        self.hist_exo_embed = nn.Linear(L, d_model)
        self.hist_var_embed = nn.Parameter(torch.randn(1, n_channels, d_model) * 0.02)

        # Si hay covariables futuras NWP (B, H, C_fut), se proyectan como tokens exógenos
        # y también paso a paso para corrección residual horaria MOS
        if n_fut_covs > 0:
            self.fut_exo_embed = nn.Linear(H, d_model)
            self.fut_var_embed = nn.Parameter(torch.randn(1, n_fut_covs, d_model) * 0.02)
            # Codificador horario punto a punto para el horizonte H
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

        self.blocks = nn.ModuleList([
            TimeXerBlock(d_model=d_model, n_heads=n_heads, d_ff=d_ff, dropout=dropout)
            for _ in range(e_layers)
        ])

        # Compuerta aprendible por canal y horizonte sobre el ancla residual
        self.base_gate = nn.Parameter(torch.ones(1, H, self.n_targets, 1))
        if n_fut_covs >= 2 * self.n_targets:
            self.nwp_pers_gate = nn.Parameter(torch.zeros(1, H, self.n_targets, 2))
        else:
            self.nwp_pers_gate = None
        # Usamos los últimos 4 parches (recencia fina) + el Token Global (contexto + exógenas)
        self.k_recent = min(4, self.n_patches)
        head_in = (self.k_recent + 1) * d_model
        self.head = nn.Sequential(
            nn.Linear(head_in, d_ff),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_ff, H * self.n_q),
        )

    def forward(self, x: torch.Tensor, z_fut: torch.Tensor | None = None,
                base_fut: torch.Tensor | None = None) -> torch.Tensor:
        """
        x:        (B, L, C) contexto histórico
        z_fut:    (B, H, C_fut) opcional — pronóstico NWP futuro + geometría + persistencia
        base_fut: (B, H, C_tgt) opcional — ancla residual en espacio normalizado
        Devuelve: (B, H, C_tgt, Q) con cuantiles ordenados (P10 <= P50 <= P90).
        """
        B, L_, C = x.shape

        if self.use_revin:
            x_norm, eff_mean, eff_std, _ = self.revin.normalize(x)
        else:
            x_norm = x

        # 1) Extraer series endógenas y formar parches temporales
        x_endo = x_norm.index_select(2, self.tgt_idx)  # (B, L, C_tgt)
        x_endo_cut = x_endo[:, -self.L_eff:, :]        # (B, N_p * P, C_tgt)
        # Reordenar a (B, C_tgt, N_p, P)
        patches = x_endo_cut.permute(0, 2, 1).contiguous().view(
            B, self.n_targets, self.n_patches, self.patch_len
        )
        p_tok = self.patch_embed(patches) + self.pos_embed.unsqueeze(1) + self.endo_var_embed
        g_tok = self.global_token.expand(B, -1, -1, -1) + self.endo_var_embed
        endo_tokens = torch.cat([p_tok, g_tok], dim=2).view(
            B * self.n_targets, self.n_patches + 1, self.d_model
        )

        # 2) Formar tokens exógenos (históricos + futuros NWP si están presentes)
        exo_hist = self.hist_exo_embed(x_norm.permute(0, 2, 1)) + self.hist_var_embed
        if z_fut is not None and self.n_fut_covs > 0:
            exo_fut = self.fut_exo_embed(z_fut.permute(0, 2, 1)) + self.fut_var_embed
            exo_tokens = torch.cat([exo_hist, exo_fut], dim=1)
        else:
            exo_tokens = exo_hist

        # 3) Pasar por los bloques TimeXer (Self-Attention en parches + Cross-Attention con NWP)
        for blk in self.blocks:
            endo_tokens = blk(endo_tokens, exo_tokens, self.n_targets)

        # 4) Decodificar usando los parches más recientes + el Token Global
        endo_out = endo_tokens.view(B, self.n_targets, self.n_patches + 1, self.d_model)
        recent_and_global = torch.cat(
            [endo_out[:, :, -self.k_recent - 1:-1, :], endo_out[:, :, -1:, :]], dim=2
        ).flatten(2)  # (B, C_tgt, (k_recent + 1) * d_model)

        out = self.head(recent_and_global).view(B, self.n_targets, self.H, self.n_q)
        out = out.permute(0, 2, 1, 3).contiguous()  # (B, H, C_tgt, Q)

        if self.use_revin:
            out = self.revin.denormalize(out, eff_mean, eff_std, self.tgt_idx)

        # 5) Fusión horaria directa con las covariables futuras NWP (MOS paso a paso)
        if z_fut is not None and self.n_fut_covs > 0:
            step_feat = self.step_fut_proj(z_fut).view(B, self.H, self.n_targets, 32)
            mos_in = torch.cat([out, step_feat], dim=-1)
            out = out + self.mos_head(mos_in)

        # 6) Si se provee un ancla residual (p.ej. persistencia o NWP base), aplicar compuerta aprendible por canal/horizonte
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

        # 7) Garantizar monotonía estricta de cuantiles: P10 <= P50 <= P90 en float32
        out, _ = torch.sort(out.float(), dim=-1)
        return out
