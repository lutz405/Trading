import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal, assert_series_equal

from tradingai.research import (
    Condition,
    RegimeConfig,
    StrategySpec,
    detect_regimes,
    evaluate_strategy,
    reference_spec,
    signals_to_frame,
)


def _frame(close, high, low, seed=3):
    n = len(close)
    rng = np.random.default_rng(seed)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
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


def regimes_for(df):
    return detect_regimes(df, RegimeConfig(adx_threshold=20.0, atr_norm_threshold=1.0))


def simple_spec(direction="both", allowed=("trend_up", "trend_down", "range"), long_conditions=None,
                short_conditions=None, exit_conditions=None):
    return StrategySpec(
        id="test_strategy",
        name="Test strategy",
        direction=direction,
        allowed_regimes=allowed,
        entry_long=tuple(long_conditions or ()),
        entry_short=tuple(short_conditions or ()),
        exit_conditions=tuple(exit_conditions or ()),
        entry_min_confirmations=1,
    )


def test_long_entry():
    df = make_trend(direction=1)
    regimes = regimes_for(df)
    spec = simple_spec(
        direction="long",
        allowed=("trend_up",),
        long_conditions=[Condition("close", "gt", "ema_20")],
    )
    signals = evaluate_strategy(df, spec, regimes)
    assert signals[-1].signal == "LONG"
    assert signals[-1].reason == "entry_conditions"
    assert signals[-1].regime == "trend_up"
    assert signals[-1].strategy_id == spec.id


def test_short_entry():
    df = make_trend(direction=-1)
    regimes = regimes_for(df)
    spec = simple_spec(
        direction="short",
        allowed=("trend_down",),
        short_conditions=[Condition("close", "lt", "ema_20")],
    )
    signals = evaluate_strategy(df, spec, regimes)
    assert signals[-1].signal == "SHORT"


def test_no_signal_is_flat():
    df = make_range()
    regimes = regimes_for(df)
    spec = simple_spec(
        direction="long",
        long_conditions=[Condition("rsi_14", "lt", 0.0)],
    )
    signals = evaluate_strategy(df, spec, regimes)
    assert signals[-1].signal == "FLAT"
    assert signals[-1].reason == "no_entry_signal"


def test_regime_not_allowed():
    df = make_trend(direction=1)
    regimes = regimes_for(df)
    spec = simple_spec(direction="long", allowed=("trend_down",),
                       long_conditions=[Condition("close", "gt", "ema_20")])
    signals = evaluate_strategy(df, spec, regimes)
    assert signals[-1].signal == "FLAT"
    assert signals[-1].reason == "regime_not_allowed"


def test_exit_conditions_take_priority():
    df = make_trend(direction=1)
    regimes = regimes_for(df)
    spec = simple_spec(
        direction="long",
        allowed=("trend_up",),
        long_conditions=[Condition("close", "gt", "ema_20")],
        exit_conditions=[Condition("atr_norm", "gte", 0.0)],
    )
    signals = evaluate_strategy(df, spec, regimes)
    assert signals[-1].signal == "FLAT"
    assert signals[-1].reason == "exit_conditions"


def test_insufficient_data_and_nan():
    short_df = make_trend(n=5)
    spec = simple_spec(direction="long", long_conditions=[Condition("close", "gt", "ema_20")])
    assert all(s.signal == "ABSTAIN" for s in evaluate_strategy(short_df, spec, regimes_for(short_df)))

    df = make_trend(n=60)
    df.loc[30, "close"] = np.nan
    regimes = regimes_for(df)
    signals = evaluate_strategy(df, spec, regimes)
    assert signals[30].signal == "ABSTAIN"
    assert signals[30].reason == "missing_or_nonfinite_data"


def test_invalid_parameters():
    with pytest.raises(ValueError):
        Condition("close", "eq", 1.0)
    with pytest.raises(ValueError):
        Condition("close", "gt", np.inf)
    with pytest.raises(ValueError):
        StrategySpec("x", "x", "sideways", ("range",), (), (), ())
    with pytest.raises(ValueError):
        StrategySpec("x", "x", "long", ("unknown",), (), (), ())


def test_determinism():
    df = make_trend(n=60)
    regimes = regimes_for(df)
    spec = reference_spec()
    first = [s.to_dict() for s in evaluate_strategy(df, spec, regimes)]
    second = [s.to_dict() for s in evaluate_strategy(df, spec, regimes)]
    assert first == second


def test_no_lookahead_future_perturbation():
    df = make_trend(n=80)
    regimes = regimes_for(df)
    spec = simple_spec(direction="long", long_conditions=[Condition("close", "gt", "ema_20")])
    before = [s.to_dict() for s in evaluate_strategy(df, spec, regimes)]
    changed = df.copy(deep=True)
    changed.loc[40:, "close"] = changed.loc[40:, "close"] * 5.0
    after = [s.to_dict() for s in evaluate_strategy(changed, spec, regimes)]
    assert before[:40] == after[:40]


def test_inputs_not_mutated():
    df = make_trend(n=60)
    regimes = regimes_for(df)
    df_copy = df.copy(deep=True)
    regimes_copy = regimes.copy(deep=True)
    evaluate_strategy(df, reference_spec(), regimes)
    assert_frame_equal(df, df_copy)
    assert_series_equal(regimes, regimes_copy)


def test_direction_restriction():
    df = make_trend(direction=-1)
    regimes = regimes_for(df)
    spec = simple_spec(
        direction="long",
        short_conditions=[Condition("close", "lt", "ema_20")],
    )
    signals = evaluate_strategy(df, spec, regimes)
    assert all(s.signal != "SHORT" for s in signals)


def test_flat_and_abstain_are_distinct():
    df = make_trend(n=60)
    regimes = regimes_for(df)
    spec = simple_spec(direction="long", long_conditions=[Condition("close", "lt", "ema_20")])
    signals = evaluate_strategy(df, spec, regimes)
    assert any(s.signal == "ABSTAIN" and s.reason == "missing_or_nonfinite_data" for s in signals)
    assert any(s.signal == "FLAT" and s.reason == "no_entry_signal" for s in signals)


def test_reference_spec_and_frame_output():
    spec = reference_spec()
    assert spec.id == "ref_trend_rsi_v1"
    df = make_trend(n=80)
    signals = evaluate_strategy(df, spec, regimes_for(df))
    frame = signals_to_frame(signals)
    assert len(frame) == len(df)
    assert {"timestamp", "strategy_id", "signal", "regime", "reason", "params", "execution_delay"} <= set(frame.columns)
    assert set(frame["signal"]) <= {"LONG", "SHORT", "FLAT", "ABSTAIN"}
    assert (frame["execution_delay"] == "next_bar").all()
