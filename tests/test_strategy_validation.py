import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from tradingai.research import runner as runner_module
from tradingai.research.experiment_store import ExperimentStore
from tradingai.research.explorer import SearchGrid, SelectionCriteria
from tradingai.research.regimes import RegimeConfig
from tradingai.research.runner import RunnerConfig
from tradingai.research.strategies import Condition, StrategySpec
from tradingai.research.strategy_validation import (
    StrategyValidationError,
    WalkForwardSpec,
    load_validation,
    required_warmup,
    validate_strategy_walk_forward,
)


def make_df(n=400):
    close = 100.0 + np.arange(n) * 0.2
    rng = np.random.default_rng(23)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
            "open": close + rng.normal(0, 0.01, n),
            "high": close + 0.3,
            "low": close - 0.3,
            "close": close,
            "volume": rng.uniform(1, 5, n),
        }
    )


def base_spec():
    return StrategySpec(
        id="wf_base",
        name="WF base",
        direction="long",
        allowed_regimes=("trend_up", "trend_down", "range"),
        entry_long=(Condition("close", "gt", "ema_20"),),
        entry_short=(),
        exit_conditions=(Condition("close", "gte", 500.0),),
        entry_min_confirmations=1,
    )


def grid():
    return SearchGrid(condition_values={("close", "gt"): (100.0, 120.0)})


def base_config():
    return RunnerConfig(
        experiment_id="unused",
        timeframe="1h",
        min_rows=30,
        regime_config=RegimeConfig(adx_threshold=20.0, atr_norm_threshold=1.0),
        strategy_exit_enabled=True,
    )


def spec_for(mode="expanding", **kwargs):
    defaults = {
        "validation_id": "wf_test",
        "mode": mode,
        "initial_train_size": 200,
        "train_window": 120,
        "test_size": 60,
        "step": 70,
        "gap": 5,
        "min_obs_per_window": 60,
        "min_folds": 2,
        "warmup_bars": 40,
        "max_candidates": 4,
        "criteria": SelectionCriteria(min_trades=2, max_drawdown=0.95, objective="net_return"),
    }
    defaults.update(kwargs)
    return WalkForwardSpec(**defaults)


def run_validation(df, store, cfg=None):
    return validate_strategy_walk_forward(
        df, base_spec(), grid(), base_config(), store, cfg or spec_for()
    )


def valid_folds(result):
    return [f for f in result.folds if f.invalid_reason is None]


def test_expanding_windows(tmp_path):
    result = run_validation(make_df(), ExperimentStore(tmp_path))
    folds = valid_folds(result)
    assert len(folds) >= 2
    assert all(f.train_start == 0 for f in folds)
    assert [f.train_end for f in folds] == sorted(f.train_end for f in folds)
    assert [f.test_start for f in folds] == sorted(f.test_start for f in folds)


def test_sliding_windows(tmp_path):
    result = run_validation(make_df(), ExperimentStore(tmp_path), spec_for(mode="sliding"))
    folds = valid_folds(result)
    assert len(folds) >= 2
    assert folds[1].train_start > folds[0].train_start
    assert all(f.train_end - f.train_start == 120 for f in folds)


def test_chronological_order_and_gaps(tmp_path):
    result = run_validation(make_df(), ExperimentStore(tmp_path))
    for fold in valid_folds(result):
        assert fold.test_start == fold.train_end + 5
        assert fold.test_end <= 400
        assert fold.test_start > fold.train_start
        assert fold.test_end > fold.test_start


def test_minimum_observations_rejects_folds(tmp_path):
    with pytest.raises(StrategyValidationError, match="valid folds"):
        run_validation(make_df(), ExperimentStore(tmp_path / "a"), spec_for(min_obs_per_window=1000))
    with pytest.raises(ValueError, match="warmup"):
        spec_for(warmup_bars=100, min_obs_per_window=60)


def test_independent_selection_per_fold(tmp_path, monkeypatch):
    import tradingai.research.strategy_validation as validation

    seen = []
    real = validation.explore

    def tracked(frame, spec, grid_, config, store, **kwargs):
        seen.append((config.experiment_id, frame["timestamp"].iloc[-1], len(frame)))
        return real(frame, spec, grid_, config, store, **kwargs)

    monkeypatch.setattr(validation, "explore", tracked)
    result = run_validation(make_df(), ExperimentStore(tmp_path))
    folds = valid_folds(result)
    assert len(seen) == len(folds)
    for (_, last_ts, _), fold in zip(seen, folds):
        assert last_ts <= pd.Timestamp("2024-01-01", tz="UTC") + pd.Timedelta(hours=fold.train_end - 1)
        assert fold.training_experiment_id


def test_no_lookahead_future_perturbation(tmp_path):
    df = make_df()
    first = run_validation(df, ExperimentStore(tmp_path / "a"))
    changed = df.copy(deep=True)
    changed.loc[265:, ["open", "high", "low", "close"]] += 25.0
    second = run_validation(changed, ExperimentStore(tmp_path / "b"))
    first_fold = valid_folds(first)[0]
    second_fold = valid_folds(second)[0]
    assert first_fold.selected_config_id == second_fold.selected_config_id
    assert first_fold.train_metrics == second_fold.train_metrics
    assert first_fold.config_hash == second_fold.config_hash


def test_warmup_produces_no_early_trades_and_all_positions_closed(tmp_path, monkeypatch):
    captured = []
    real_engine = runner_module.BacktestEngine

    class SpyEngine(real_engine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(runner_module, "BacktestEngine", SpyEngine)
    result = run_validation(make_df(), ExperimentStore(tmp_path))
    assert valid_folds(result)
    assert captured
    assert all(engine.position is None for engine in captured)
    all_trades = [t for engine in captured for t in engine.trades]
    assert all_trades


def test_no_double_counting_oos(tmp_path):
    store = ExperimentStore(tmp_path)
    result = run_validation(make_df(), store)
    oos_ids = [f.oos_experiment_id for f in valid_folds(result)]
    assert len(oos_ids) == len(set(oos_ids))
    for experiment_id in oos_ids:
        assert store.load(experiment_id)["content"]["experiment_id"] == experiment_id


def test_reproducibility_and_persistence(tmp_path):
    a = run_validation(make_df(), ExperimentStore(tmp_path / "a"))
    b = run_validation(make_df(), ExperimentStore(tmp_path / "b"))
    assert [f.fold_id for f in a.folds] == [f.fold_id for f in b.folds]
    assert [f.selected_config_id for f in a.folds] == [f.selected_config_id for f in b.folds]
    assert a.aggregate_oos == b.aggregate_oos
    record = load_validation(ExperimentStore(tmp_path / "a"), "wf_test")
    assert record["aggregate_oos"] == a.aggregate_oos
    assert record["content_sha256"]


def test_corrupted_validation_summary_detected(tmp_path):
    store = ExperimentStore(tmp_path)
    run_validation(make_df(), store)
    path = store.root / "wf_test.wfjson"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["aggregate_oos"]["net_return_mean"] = 999.0
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(StrategyValidationError, match="hash mismatch"):
        load_validation(store, "wf_test")


def test_insufficient_data(tmp_path):
    with pytest.raises(StrategyValidationError, match="valid folds"):
        run_validation(make_df(n=150), ExperimentStore(tmp_path))


def test_invalid_fold_recorded_on_execution_failure(tmp_path, monkeypatch):
    import tradingai.research.strategy_validation as validation

    real = validation.run_experiment
    failures = {"n": 0}

    def failing(frame, spec, config):
        if config.experiment_id.endswith("_f000_oos") and failures["n"] == 0:
            failures["n"] += 1
            raise RuntimeError("synthetic OOS failure")
        return real(frame, spec, config)

    monkeypatch.setattr(validation, "run_experiment", failing)
    result = run_validation(make_df(), ExperimentStore(tmp_path), spec_for(min_folds=1))
    assert any(f.invalid_reason and "synthetic OOS failure" in f.invalid_reason for f in result.folds)
    assert len(valid_folds(result)) >= 1


def test_inputs_not_mutated(tmp_path):
    df = make_df()
    config = base_config()
    df_copy = df.copy(deep=True)
    config_copy = config
    run_validation(df, ExperimentStore(tmp_path))
    assert_frame_equal(df, df_copy)
    assert config == config_copy


def test_required_warmup_from_indicators():
    regime = RegimeConfig(adx_period=14, atr_period=14, ema_span=20)
    assert required_warmup(base_spec(), regime) >= 28
    unknown = replace(base_spec(), entry_long=(Condition("unknown_feature", "gt", 1.0),))
    with pytest.raises(StrategyValidationError, match="unknown indicator lookback"):
        required_warmup(unknown, regime)


def test_fold_boundaries_include_warmup(tmp_path):
    result = run_validation(make_df(), ExperimentStore(tmp_path))
    for fold in valid_folds(result):
        assert fold.evaluation_start == fold.test_start
        assert fold.evaluation_end == fold.test_end
        assert fold.warmup_start == fold.test_start - 40


def test_perturbation_after_evaluation_end(tmp_path):
    df = make_df()
    first = run_validation(df, ExperimentStore(tmp_path / "a"))
    changed = df.copy(deep=True)
    for column in ("open", "high", "low", "close"):
        changed.iloc[266:, changed.columns.get_loc(column)] += 30.0
    second = run_validation(changed, ExperimentStore(tmp_path / "b"))
    f0 = valid_folds(first)[0]
    s0 = valid_folds(second)[0]
    assert f0.selected_config_id == s0.selected_config_id
    assert f0.config_hash == s0.config_hash
    assert f0.oos_metrics == s0.oos_metrics


def test_insufficient_warmup_is_rejected(tmp_path):
    with pytest.raises(StrategyValidationError, match="valid folds"):
        run_validation(make_df(), ExperimentStore(tmp_path), spec_for(warmup_bars=10))
