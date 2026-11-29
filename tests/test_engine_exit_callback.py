import numpy as np
import pandas as pd
import pytest

from tradingai.backtesting.engine import BacktestEngine
from tradingai.backtesting.metrics import compute_metrics


def make_df(n=8):
    close = 100.0 + np.arange(n) * 0.2
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
            "open": close,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
        }
    )


def enter_at_zero(i, row, engine):
    return "LONG_SIMULATED" if i == 0 else "HOLD"


def test_callback_not_invoked_without_position():
    calls = []
    engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    engine.run(make_df(), lambda i, r, e: "HOLD", exit_fn=lambda i, r, e: calls.append(i) or True)
    assert calls == []
    assert engine.trades == []


def test_exit_executes_at_next_bar_open():
    df = make_df()
    calls = []
    engine = BacktestEngine(capital=1000, fee=0, slippage=0)

    def exit_fn(i, row, e):
        calls.append(i)
        return i == 2

    engine.run(df, enter_at_zero, exit_fn=exit_fn)
    trade = engine.trades[0]
    assert trade.entry_idx == 1
    assert trade.exit_idx == 2
    assert trade.reason == "strategy_exit"
    assert 1 not in calls
    assert trade.exit_price == pytest.approx(df.iloc[2]["open"])


def test_stop_and_take_still_work():
    df = make_df()
    df.loc[3, "low"] = 50.0
    engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    engine.run(df, enter_at_zero)
    assert engine.trades[0].reason == "stop"


def test_gap_exit_has_priority_over_strategy_exit():
    df = make_df()
    df.loc[2, "open"] = 50.0
    df.loc[2, "low"] = 50.0
    engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    engine.run(df, enter_at_zero, exit_fn=lambda i, r, e: i == 2)
    trade = engine.trades[0]
    assert trade.reason == "stop"
    assert trade.exit_price == pytest.approx(50.0)


def test_no_double_close():
    engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    engine.run(make_df(), enter_at_zero, exit_fn=lambda i, r, e: i >= 2)
    assert len(engine.trades) == 1
    assert engine.position is None


def test_fees_and_slippage_counted_once():
    engine = BacktestEngine(capital=1000, fee=0.001, slippage=0.0005)
    engine.run(make_df(), enter_at_zero, exit_fn=lambda i, r, e: i == 2)
    trade = engine.trades[0]
    assert engine.fees_paid == pytest.approx(trade.entry_fee + trade.exit_fee)
    assert engine.slippage_cost == pytest.approx(trade.slippage)
    assert engine.fees_paid > 0
    assert engine.slippage_cost > 0


@pytest.mark.parametrize("side,action", [("long", "LONG_SIMULATED"), ("short", "SHORT_SIMULATED")])
def test_long_short_symmetry_and_short_collateral(side, action):
    engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    engine.run(make_df(), lambda i, r, e: action if i == 0 else "HOLD", exit_fn=lambda i, r, e: i == 2)
    trade = engine.trades[0]
    assert trade.side == side
    assert trade.reason == "strategy_exit"
    assert engine.collateral == pytest.approx(0.0)


def test_end_liquidation_intact():
    engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    engine.run(make_df(6), enter_at_zero)
    trade = engine.trades[0]
    assert trade.reason == "end"
    assert trade.exit_idx == 5


def test_exit_fn_none_matches_legacy_behaviour():
    df = make_df()
    legacy = BacktestEngine(capital=1000, fee=0, slippage=0)
    legacy.run(df, enter_at_zero)
    explicit = BacktestEngine(capital=1000, fee=0, slippage=0)
    explicit.run(df, enter_at_zero, exit_fn=None)
    assert legacy.trades == explicit.trades
    assert legacy.equity == explicit.equity
    assert compute_metrics(legacy) == compute_metrics(explicit)


def test_inactive_callback_does_not_change_metrics():
    df = make_df()
    none_engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    none_engine.run(df, enter_at_zero)
    inactive = BacktestEngine(capital=1000, fee=0, slippage=0, exit_fn=lambda i, r, e: False)
    inactive.run(df, enter_at_zero)
    assert compute_metrics(none_engine) == compute_metrics(inactive)


def test_reentry_after_exit_has_no_orphan_pending():
    def decision(i, row, engine):
        if i in (0, 3):
            return "LONG_SIMULATED"
        return "HOLD"

    engine = BacktestEngine(capital=1000, fee=0, slippage=0)
    engine.run(make_df(8), decision, exit_fn=lambda i, r, e: i == 2)
    assert len(engine.trades) == 2
    assert engine.trades[0].reason == "strategy_exit"
    assert engine.trades[1].entry_idx == 4
    assert engine.pending is None
