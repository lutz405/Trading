import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal, assert_series_equal

from tradingai.research import REGIME_LABELS, RegimeConfig, detect_regimes


def _frame(close, high, low, seed=1):
    n = len(close)
    rng = np.random.default_rng(seed)
    timestamps = pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": close + rng.normal(0, 0.01, n),
            "high": high,
            "low": low,
            "close": close,
            "volume": rng.uniform(1, 5, n),
        }
    )


def make_trend(n=80, direction=1):
    close = 100.0 + direction * np.arange(n) * 0.8
    return _frame(close, close + 0.25, close - 0.25)


def make_range(n=80):
    idx = np.arange(n)
    close = 100.0 + np.sin(idx * 0.6) * 0.6
    return _frame(close, close + 0.15, close - 0.15)


def make_high_vol(n=80):
    rng = np.random.default_rng(7)
    close = 100.0 + rng.normal(0, 9.0, n)
    return _frame(close, close + rng.uniform(1, 4, n), close - rng.uniform(1, 4, n))


def test_trend_up():
    cfg = RegimeConfig(adx_threshold=20.0, atr_norm_threshold=1.0)
    labels = detect_regimes(make_trend(direction=1), cfg)
    assert labels.iloc[-1] == "trend_up"
    assert set(labels.dropna().unique()) <= set(REGIME_LABELS)


def test_trend_down():
    cfg = RegimeConfig(adx_threshold=20.0, atr_norm_threshold=1.0)
    labels = detect_regimes(make_trend(direction=-1), cfg)
    assert labels.iloc[-1] == "trend_down"


def test_range_market():
    cfg = RegimeConfig(adx_threshold=25.0, atr_norm_threshold=1.0)
    labels = detect_regimes(make_range(), cfg)
    assert labels.iloc[-1] == "range"


def test_high_volatility():
    cfg = RegimeConfig(adx_threshold=25.0, atr_norm_threshold=0.03)
    labels = detect_regimes(make_high_vol(), cfg)
    assert labels.iloc[-1] == "high_vol"


def test_insufficient_data():
    cfg = RegimeConfig(adx_period=14, atr_period=14, ema_span=20)
    labels = detect_regimes(make_trend(n=5), cfg)
    assert (labels == "unknown").all()


def test_nan_and_infinite_values():
    df = make_trend(n=60)
    df.loc[30, "close"] = np.nan
    df.loc[31, "high"] = np.inf
    labels = detect_regimes(df, RegimeConfig(atr_norm_threshold=1.0))
    assert labels.iloc[30] == "unknown"
    assert labels.iloc[31] == "unknown"


def test_determinism():
    df = make_trend(n=60)
    cfg = RegimeConfig(adx_threshold=18.0, atr_norm_threshold=1.0)
    first = detect_regimes(df, cfg)
    second = detect_regimes(df, cfg)
    assert_series_equal(first, second)


def test_no_lookahead_future_perturbation():
    df = make_trend(n=80)
    cfg = RegimeConfig(adx_threshold=20.0, atr_norm_threshold=1.0)
    before = detect_regimes(df, cfg)
    changed = df.copy(deep=True)
    changed.loc[40:, "close"] = changed.loc[40:, "close"] * 5.0
    after = detect_regimes(changed, cfg)
    assert_series_equal(before.iloc[:40], after.iloc[:40])


def test_input_not_mutated():
    df = make_trend(n=60)
    original = df.copy(deep=True)
    detect_regimes(df, RegimeConfig(atr_norm_threshold=1.0))
    assert_frame_equal(df, original)


def test_configurable_thresholds():
    df = make_trend(n=80)
    permissive = detect_regimes(df, RegimeConfig(adx_threshold=10.0, atr_norm_threshold=1.0))
    strict = detect_regimes(df, RegimeConfig(adx_threshold=500.0, atr_norm_threshold=1.0))
    assert permissive.iloc[-1] == "trend_up"
    assert strict.iloc[-1] == "range"


def test_high_vol_priority_is_configurable():
    df = make_high_vol(n=80)
    vol_first = detect_regimes(
        df,
        RegimeConfig(adx_threshold=5.0, atr_norm_threshold=0.02, high_vol_over_trend=True),
    )
    trend_first = detect_regimes(
        df,
        RegimeConfig(adx_threshold=5.0, atr_norm_threshold=0.02, high_vol_over_trend=False),
    )
    assert vol_first.iloc[-1] == "high_vol"
    assert trend_first.iloc[-1] != "high_vol"


def test_invalid_config_rejected():
    with pytest.raises(ValueError):
        RegimeConfig(adx_threshold=0.0)
    with pytest.raises(ValueError):
        RegimeConfig(ema_span=1)
