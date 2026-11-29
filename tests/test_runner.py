import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from tradingai.research import (
    BacktestError,
    Condition,
    RegimeConfig,
    ResearchRunnerError,
    RunnerConfig,
    StrategySpec,
    WalkForwardConfig,
    run_experiment,
)


def make_trend(n=120, direction=1, seed=5):
    close = 100.0 + direction * np.arange(n) * 0.6
    rng = np.random.default_rng(seed)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
            "open": close + rng.normal(0, 0.01, n),
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": rng.uniform(1, 5, n),
        }
    )


def long_spec():
    return StrategySpec(
        id="runner_test_long",
        name="Runner test long",
        direction="long",
        allowed_regimes=("trend_up", "trend_down", "range"),
        entry_long=(Condition("close", "gt", "ema_20"),),
        entry_short=(),
        exit_conditions=(),
        entry_min_confirmations=1,
    )


def config(**kwargs):
    defaults = {
        "experiment_id": "test_exp",
        "timeframe": "1h",
        "min_rows": 30,
        "regime_config": RegimeConfig(adx_threshold=20.0, atr_norm_threshold=1.0),
    }
    defaults.update(kwargs)
    return RunnerConfig(**defaults)


def test_end_to_end_real_modules():
    result = run_experiment(make_trend(), long_spec(), config())
    assert result.experiment_id == "test_exp"
    assert len(result.signals) == 120
    assert set(result.signals["signal"]) <= {"LONG", "SHORT", "FLAT", "ABSTAIN"}
    assert "net_return" in result.metrics
    assert "total_trades" in result.metrics
    assert result.period_start == pd.Timestamp("2024-01-01", tz="UTC")
    assert result.period_end == pd.Timestamp("2024-01-05 23:00", tz="UTC")


def test_next_bar_execution_alignment(monkeypatch):
    from tradingai.research import runner

    real_engine = runner.BacktestEngine
    captured = []

    class SpyEngine(real_engine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(runner, "BacktestEngine", SpyEngine)
    result = run_experiment(make_trend(), long_spec(), config())
    longs = result.signals.index[result.signals["signal"] == "LONG"].tolist()
    assert longs
    first_long = longs[0]
    assert result.metrics["total_trades"] >= 1
    assert captured[0].trades[0].entry_idx == first_long + 1
    assert result.signals.loc[first_long, "execution_delay"] == "next_bar"


def test_no_lookahead_future_perturbation():
    df = make_trend(n=100)
    before = run_experiment(df, long_spec(), config())
    changed = df.copy(deep=True)
    changed.loc[60:, ["open", "high", "low", "close"]] += 50.0
    after = run_experiment(changed, long_spec(), config())
    assert_frame_equal(before.signals.iloc[:60], after.signals.iloc[:60])


def test_reproducible_hashes():
    df = make_trend(n=80)
    first = run_experiment(df, long_spec(), config())
    second = run_experiment(df, long_spec(), config())
    assert first.config_hash == second.config_hash
    assert first.data_hash == second.data_hash
    assert len(first.data_hash) == 64
    assert first.metrics == second.metrics
    assert_frame_equal(first.signals, second.signals)


def test_invalid_data():
    df = make_trend()
    with pytest.raises(ResearchRunnerError, match="missing columns"):
        run_experiment(df.drop(columns=["high"]), long_spec(), config())
    bad = df.copy()
    bad.loc[5, "close"] = np.nan
    with pytest.raises(ResearchRunnerError, match="non-finite"):
        run_experiment(bad, long_spec(), config())


def test_insufficient_data():
    with pytest.raises(ResearchRunnerError, match="insufficient rows"):
        run_experiment(make_trend(n=10), long_spec(), config(min_rows=30))


def test_non_finite_metrics_are_explicit(monkeypatch):
    from tradingai.research import runner

    monkeypatch.setattr(
        runner,
        "compute_metrics",
        lambda engine: {"sharpe": float("nan"), "profit_factor": float("inf"), "ok": 1.0},
    )
    result = run_experiment(make_trend(n=80), long_spec(), config())
    assert result.metrics["sharpe"] is None
    assert result.metrics["profit_factor"] is None
    assert result.metrics["ok"] == 1.0
    assert result.non_finite_metrics == ("profit_factor", "sharpe")


def test_invalid_configurations():
    with pytest.raises(ValueError):
        config(capital=-1.0)
    with pytest.raises(ValueError):
        config(fee=float("nan"))
    with pytest.raises(ValueError):
        WalkForwardConfig(gap=-1)
    with pytest.raises(ValueError):
        RegimeConfig(adx_threshold=0.0)


def test_inputs_not_mutated():
    df = make_trend(n=60)
    spec = long_spec()
    original = df.copy(deep=True)
    run_experiment(df, spec, config())
    assert_frame_equal(df, original)


def test_walk_forward_gap_is_passed(monkeypatch):
    from tradingai.research import runner

    captured = {}

    def fake_walk_forward(df, feature_cols, horizon, train_fn, eval_fn, **kwargs):
        captured.update(kwargs)
        captured["horizon"] = horizon
        captured["feature_cols"] = feature_cols
        return [], {"accuracy": 0.75}

    monkeypatch.setattr(runner, "run_walk_forward", fake_walk_forward)
    wf_cfg = WalkForwardConfig(
        horizon=3, train_window=40, test_window=20, step=20, gap=7,
        rf_params={"n_estimators": 5, "random_state": 1},
    )
    result = run_experiment(make_trend(n=100), long_spec(), config(walk_forward=wf_cfg))
    assert captured["gap"] == 7
    assert captured["horizon"] == 3
    assert captured["train_window"] == 40
    assert captured["feature_cols"]
    assert result.walk_forward is not None
    assert result.walk_forward["aggregate"]["accuracy"] == 0.75


def test_backtester_errors_are_explicit(monkeypatch):
    from tradingai.research import runner

    def broken_run(self, df, decision_fn, exit_fn=None):
        raise ValueError("synthetic engine failure")

    monkeypatch.setattr(runner.BacktestEngine, "run", broken_run)
    with pytest.raises(BacktestError, match="synthetic engine failure"):
        run_experiment(make_trend(n=60), long_spec(), config())


def exit_spec():
    return StrategySpec(
        id="runner_exit_spec",
        name="Runner exit strategy",
        direction="long",
        allowed_regimes=("trend_up", "trend_down", "range"),
        entry_long=(Condition("close", "gt", "ema_20"),),
        entry_short=(),
        exit_conditions=(Condition("close", "gte", 116.5),),
        entry_min_confirmations=1,
    )


def captured_engine(monkeypatch):
    from tradingai.research import runner

    real_engine = runner.BacktestEngine
    captured = []

    class SpyEngine(real_engine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(runner, "BacktestEngine", SpyEngine)
    return captured


def test_strategy_exit_end_to_end(monkeypatch):
    captured = captured_engine(monkeypatch)
    df = make_trend(n=100)
    result = run_experiment(df, exit_spec(), config())
    trades = captured[0].trades
    assert trades
    strategy_exits = [t for t in trades if t.reason == "strategy_exit"]
    assert strategy_exits
    assert all(t.exit_idx > t.entry_idx for t in strategy_exits)
    assert result.metrics["total_trades"] == len(trades)


def test_strategy_exit_disabled(monkeypatch):
    captured = captured_engine(monkeypatch)
    run_experiment(make_trend(n=100), exit_spec(), config(strategy_exit_enabled=False))
    assert not any(t.reason == "strategy_exit" for t in captured[0].trades)


def test_config_hash_tracks_exit_flag():
    enabled = run_experiment(make_trend(n=80), long_spec(), config(strategy_exit_enabled=True))
    disabled = run_experiment(make_trend(n=80), long_spec(), config(strategy_exit_enabled=False))
    assert enabled.config_hash != disabled.config_hash


def test_warmup_config_validation_and_defaults():
    assert RunnerConfig().warmup_bars == 0
    assert RunnerConfig().evaluation_offset == 0
    with pytest.raises(ValueError, match="warmup_bars"):
        config(warmup_bars=-1, evaluation_offset=-1)
    with pytest.raises(ValueError, match="evaluation_offset"):
        config(warmup_bars=10, evaluation_offset=5)
    with pytest.raises(ResearchRunnerError, match="warmup_bars must be smaller"):
        run_experiment(make_trend(n=40), long_spec(), config(warmup_bars=40, evaluation_offset=40))
    with pytest.raises(ResearchRunnerError, match="insufficient evaluation rows"):
        run_experiment(make_trend(n=40), long_spec(), config(warmup_bars=30, evaluation_offset=30, min_rows=30))


def test_warmup_no_trades_and_evaluation_period(monkeypatch):
    from tradingai.research import runner

    real_engine = runner.BacktestEngine
    captured = []

    class SpyEngine(real_engine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(runner, "BacktestEngine", SpyEngine)
    df = make_trend(n=100)
    warmup = 40
    result = run_experiment(
        df, long_spec(), config(warmup_bars=warmup, evaluation_offset=warmup)
    )
    engine = captured[0]
    assert all(t.entry_idx >= warmup for t in engine.trades)
    assert result.metrics["total_trades"] == len(engine.trades)
    assert result.period_start == df.iloc[warmup]["timestamp"]
    assert result.data_hash == runner._data_hash(df.iloc[warmup:])
    assert len(result.signals) == len(df) - warmup


def test_context_hash_and_first_evaluated_bar(monkeypatch):
    from tradingai.backtesting.metrics import compute_metrics
    from tradingai.research import runner

    df = make_trend(n=100)
    other = df.copy(deep=True)
    for column in ("open", "high", "low", "close"):
        other.iloc[:40, other.columns.get_loc(column)] -= 5.0
    warmup = 40
    a = run_experiment(df, long_spec(), config(warmup_bars=warmup, evaluation_offset=warmup))
    b = run_experiment(other, long_spec(), config(warmup_bars=warmup, evaluation_offset=warmup))
    assert a.data_hash == b.data_hash
    assert a.config_hash != b.config_hash

    real_engine = runner.BacktestEngine
    captured = []

    class SpyEngine(real_engine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(runner, "BacktestEngine", SpyEngine)
    result = run_experiment(df, long_spec(), config(warmup_bars=warmup, evaluation_offset=warmup))
    engine = captured[0]
    evaluation_equity = [float(v) for v in engine.equity[warmup:]]
    initial = float(engine.equity[warmup - 1])
    view = runner._MetricsView(
        trades=[t for t in engine.trades if t.entry_idx >= warmup],
        equity=evaluation_equity,
        initial_capital=initial,
        max_dd=runner._max_drawdown(evaluation_equity, initial),
    )
    assert result.metrics["net_return"] == compute_metrics(view)["net_return"]
    assert result.metrics["net_return"] != 0.0


def test_code_identity_deterministic_and_dirty_state(monkeypatch):
    from tradingai.research import runner

    clean = runner.code_identity_hash()
    assert runner.code_identity_hash() == clean
    assert runner.code_identity()["source_hash"]

    monkeypatch.setattr(
        runner, "_git_info", lambda: {"git_head": "abc", "git_dirty": "True"}
    )
    dirty = runner.code_identity_hash()
    assert dirty != clean
    assert runner.code_identity_hash() == dirty


def test_code_identity_git_unavailable_fallback(monkeypatch):
    from tradingai.research import runner

    monkeypatch.setattr(runner.shutil, "which", lambda _: None)
    identity = runner.code_identity()
    first = runner.code_identity_hash()
    assert identity["git_head"] == "NO_DISPONIBLE"
    assert identity["git_dirty"] == "NO_DISPONIBLE"
    assert runner.code_identity_hash() == first


def test_source_hash_detects_module_change(tmp_path):
    from tradingai.research import runner

    a = tmp_path / "a.py"
    b = tmp_path / "b.py"
    a.write_text("x=1", encoding="utf-8")
    b.write_text("y=2", encoding="utf-8")
    paths = (a, b)
    first = runner._source_hash(paths)
    b.write_text("y=3", encoding="utf-8")
    second = runner._source_hash(paths)
    assert first != second


def test_git_dirty_ignores_persisted_artifacts(monkeypatch):
    from tradingai.research import runner

    calls = []

    class Result:
        def __init__(self, stdout, returncode=0):
            self.stdout = stdout
            self.returncode = returncode

    outputs = [
        Result("abc123\n"),
        Result(""),
        Result("abc123\n"),
        Result("?? src/tradingai/features/volume.py\n"),
    ]

    def fake_run(args, **kwargs):
        calls.append(args)
        return outputs.pop(0)

    monkeypatch.setattr(runner.shutil, "which", lambda _: "git")
    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    artifact_info = runner._git_info()
    module_info = runner._git_info()

    assert artifact_info["git_dirty"] == "False"
    assert module_info["git_dirty"] == "True"
    status_command = next(c for c in calls if "status" in c)
    assert status_command[:3] == ["git", "status", "--porcelain=v1"]
    assert "--" in status_command
    assert "src/tradingai/features/volume.py" in status_command
    assert "data/research/study.rjson" not in status_command


def test_code_identity_sensitive_to_participating_modules(tmp_path, monkeypatch):
    from tradingai.research import runner

    for rel in runner.CODE_MODULES:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {rel}\n", encoding="utf-8")

    monkeypatch.setattr(runner, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        runner, "_git_info", lambda: {"git_head": "x", "git_dirty": "False"}
    )
    before = runner.code_identity_hash()
    volume = tmp_path / "src/tradingai/features/volume.py"
    volume.write_text("# changed\n", encoding="utf-8")
    after = runner.code_identity_hash()
    assert after != before

    ml_module = tmp_path / "src/tradingai/ml/walkforward.py"
    ml_module.write_text("# changed ml\n", encoding="utf-8")
    assert runner.code_identity_hash() != after


def test_config_hash_includes_code_identity(monkeypatch):
    from tradingai.research import runner

    config = RunnerConfig(experiment_id="identity")
    spec = StrategySpec(
        id="id",
        name="Identity",
        direction="long",
        allowed_regimes=("trend_up",),
        entry_long=(Condition("close", "gt", "ema_20"),),
        entry_short=(),
        exit_conditions=(),
        entry_min_confirmations=1,
    )
    monkeypatch.setattr(runner, "code_identity_hash", lambda: "a" * 64)
    first = runner._config_hash(config, spec)
    monkeypatch.setattr(runner, "code_identity_hash", lambda: "b" * 64)
    assert runner._config_hash(config, spec) != first
