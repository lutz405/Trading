"""Deterministic, causal market regime detection.

The detector reuses the existing ADX, ATR and EMA implementations from
``tradingai.features.indicators``.  Every label at bar ``i`` depends only on
observations up to and including bar ``i``; no future data and no dynamic
threshold estimated over a future window is used.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from tradingai.features.indicators import adx, atr, ema

REGIME_LABELS = ("trend_up", "trend_down", "range", "high_vol", "unknown")


@dataclass(frozen=True)
class RegimeConfig:
    """Configurable thresholds for :func:`detect_regimes`.

    ``adx_threshold`` controls how much directional strength is required before
    a trend label is emitted.  ``atr_norm_threshold`` is an absolute threshold
    on ATR divided by the current close; it is static, so it needs no lookback
    window and is causal by construction.  ``high_vol_over_trend`` defines the
    priority when high volatility and a strong trend coincide.
    """

    adx_period: int = 14
    atr_period: int = 14
    ema_span: int = 20
    adx_threshold: float = 25.0
    atr_norm_threshold: float = 0.05
    high_vol_over_trend: bool = True

    def __post_init__(self) -> None:
        for name in ("adx_period", "atr_period", "ema_span"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 2:
                raise ValueError(f"{name} must be an integer >= 2")
        for name in ("adx_threshold", "atr_norm_threshold"):
            value = float(getattr(self, name))
            if not np.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")


def detect_regimes(df: pd.DataFrame, config: RegimeConfig | None = None) -> pd.Series:
    """Classify each row of ``df`` into one of :data:`REGIME_LABELS`.

    Parameters
    ----------
    df:
        OHLCV-like frame containing at least ``high``, ``low`` and ``close``.
        The input is never modified.
    config:
        Optional :class:`RegimeConfig`; defaults to the standard thresholds.

    Returns
    -------
    pandas.Series
        A series named ``regime`` aligned with ``df.index``.  Rows with
        missing, non-finite or non-positive price data, or with insufficient
        history for the configured indicators, receive ``unknown``.
    """
    cfg = config or RegimeConfig()
    required = ["high", "low", "close"]
    missing = [col for col in required if col not in df.columns]
    if missing:
        raise ValueError(f"missing columns: {missing}")

    # Work on a numeric copy: no mutation of the caller's frame.
    work = df[required].apply(pd.to_numeric, errors="coerce").copy()
    values = work.to_numpy(dtype=float)
    finite = np.isfinite(values).all(axis=1) & (values[:, 2] > 0)

    adx_values = np.asarray(adx(work, cfg.adx_period), dtype=float)
    atr_values = np.asarray(atr(work, cfg.atr_period), dtype=float)
    ema_values = np.asarray(ema(work["close"], cfg.ema_span), dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        atr_norm = atr_values / values[:, 2]

    usable = (
        finite
        & np.isfinite(adx_values)
        & np.isfinite(atr_norm)
        & np.isfinite(ema_values)
    )

    strong = adx_values >= cfg.adx_threshold
    high_vol = atr_norm >= cfg.atr_norm_threshold
    up = values[:, 2] > ema_values
    down = values[:, 2] < ema_values

    trend = np.full(len(df), "range", dtype=object)
    trend[strong & up] = "trend_up"
    trend[strong & down] = "trend_down"

    result = np.full(len(df), "unknown", dtype=object)
    result[usable] = trend[usable]

    if cfg.high_vol_over_trend:
        result[usable & high_vol] = "high_vol"
    else:
        # A strong trend wins; high volatility only overrides an absent trend.
        result[usable & high_vol & ~strong] = "high_vol"

    return pd.Series(result, index=df.index, name="regime")
