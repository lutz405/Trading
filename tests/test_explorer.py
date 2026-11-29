import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from tradingai.research.experiment_store import ExperimentStore
from tradingai.research.explorer import (
    ExplorationError,
    ExplorerResult,
    SearchGrid,
    SelectionCriteria,
    explore,
    generate_candidates,
    split_periods,
)
from tradingai.research.regimes import RegimeConfig
from tradingai.research.runner import RunnerConfig
from tradingai.research.strategies import Condition, StrategySpec


def make_df(n=300):
    close = 100.0 + np.arange(n) * 0.3
    rng = np.random.default_rng(11)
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
        id="base",
        name="Base strategy",
        direction="long",
        allowed_regimes=("trend_up", "trend_down", "range"),
        entry_long=(Condition("close", "gt", "ema_20"),),
        entry_short=(),
        exit_conditions=(Condition("close", "gte", 200.0),),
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


def run_explore(df, store, **kwargs):
    defaults = {
        "research_fraction": 0.5,
        "validation_fraction": 0.2,
        "gap": 5,
        "max_candidates": 8,
        "criteria": SelectionCriteria(min_trades=2, max_drawdown=0.9, objective="sharpe"),
        "id_prefix": "exp",
    }
    defaults.update(kwargs)
    return explore(df, base_spec(), grid(), base_config(), store, **defaults)


def test_generation_deterministic_and_ids():
    cfg = base_config()
    first = generate_candidates(base_spec(), cfg.regime_config, grid(), 8)
    second = generate_candidates(base_spec(), cfg.regime_config, grid(), 8)
    assert first == second
    assert [c.config_id for c in first] == sorted(c.config_id for c in first)
    assert all(len(c.config_id) == 64 for c in first)
    assert first[0].strategy.id.startswith("base_")


def test_duplicate_values_removed():
    dup_grid = SearchGrid(condition_values={("close", "gt"): (100.0, 100.0, 120.0)})
    candidates = generate_candidates(base_spec(), base_config().regime_config, dup_grid, 8)
    assert len(candidates) == 2


def test_max_candidates_enforced():
    large = SearchGrid(condition_values={("close", "gt"): (100.0, 110.0, 120.0)})
    with pytest.raises(ValueError, match="max_candidates"):
        generate_candidates(base_spec(), base_config().regime_config, large, 2)


def test_unknown_axis_rejected():
    bad = SearchGrid(condition_values={("not_a_column", "gt"): (1.0,)})
    with pytest.raises(ValueError, match="not present"):
        generate_candidates(base_spec(), base_config().regime_config, bad, 8)


def test_end_to_end_persistence_and_store_integration(tmp_path):
    df = make_df()
    store = ExperimentStore(tmp_path / "experiments")
    result = run_explore(df, store)
    assert isinstance(result, ExplorerResult)
    assert len(result.research) == 2
    assert len(store.list_experiments()) >= 3
    record = store.load(result.research[0]["experiment_id"])
    assert record["content"]["strategy"]["id"].startswith("base_")
    assert record["content"]["metrics"] == result.research[0]["metrics"]
    if result.final_experiment_id:
        comparison = store.compare(result.research[0]["experiment_id"], result.final_experiment_id)
        assert comparison["warnings"]


def test_temporal_separation_and_gaps():
    df = make_df()
    split = split_periods(df, 0.5, 0.2, 5)
    assert split.research["timestamp"].iloc[-1] < split.validation["timestamp"].iloc[0]
    assert split.validation["timestamp"].iloc[-1] < split.final["timestamp"].iloc[0]
    assert split.validation_start == split.research_end + 5
    assert split.final_start == split.validation_end + 5


def test_no_lookahead_future_perturbation(tmp_path):
    df = make_df()
    first = run_explore(df, ExperimentStore(tmp_path / "a"))
    changed = df.copy(deep=True)
    changed.loc[220:, ["open", "high", "low", "close"]] += 10.0
    second = run_explore(changed, ExperimentStore(tmp_path / "b"))
    assert first.research == second.research
    assert first.selected_config_id == second.selected_config_id


def test_final_period_protected_from_selection(tmp_path, monkeypatch):
    from tradingai.research import explorer

    seen = []
    real = explorer.run_experiment

    def tracked(frame, spec, config):
        seen.append(str(frame["timestamp"].iloc[0]))
        return real(frame, spec, config)

    monkeypatch.setattr(explorer, "run_experiment", tracked)
    df = make_df()
    final_ts = str(df.iloc[220]["timestamp"])
    result = run_explore(
        df,
        ExperimentStore(tmp_path),
        criteria=SelectionCriteria(min_trades=1, max_drawdown=None, objective="net_return"),
    )
    assert final_ts in seen
    assert seen.count(final_ts) == 1
    assert seen[-1] == final_ts
    assert "final period excluded from parameter selection" in result.warnings


def test_reproducibility(tmp_path):
    df = make_df()
    a = run_explore(df, ExperimentStore(tmp_path / "a"))
    b = run_explore(df, ExperimentStore(tmp_path / "b"))
    assert [c.config_id for c in a.candidates] == [c.config_id for c in b.candidates]
    assert a.research == b.research
    assert a.selected_config_id == b.selected_config_id
    assert a.final_experiment_id == b.final_experiment_id


def test_execution_failure_is_explicit(tmp_path, monkeypatch):
    from tradingai.research import explorer

    def broken(frame, spec, config):
        raise RuntimeError("synthetic candidate failure")

    monkeypatch.setattr(explorer, "run_experiment", broken)
    with pytest.raises(ExplorationError, match="synthetic candidate failure"):
        run_explore(make_df(), ExperimentStore(tmp_path))


def test_inputs_not_mutated(tmp_path):
    df = make_df()
    spec = base_spec()
    snapshot = spec.entry_long[0].value
    df_copy = df.copy(deep=True)
    run_explore(df, ExperimentStore(tmp_path))
    assert_frame_equal(df, df_copy)
    assert spec.entry_long[0].value == snapshot
    assert base_config().experiment_id == "unused"


def test_no_eligible_candidate_skips_final(tmp_path):
    result = run_explore(
        make_df(),
        ExperimentStore(tmp_path),
        criteria=SelectionCriteria(min_trades=999, max_drawdown=0.9),
    )
    assert result.selected_config_id is None
    assert result.final_experiment_id is None
    assert result.validation == ()
