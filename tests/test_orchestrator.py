from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from tradingai.research.experiment_store import ExperimentStore, canonical_bytes, content_sha256
from tradingai.research.explorer import SearchGrid, SelectionCriteria
from tradingai.research.orchestrator import (
    OrchestratorError,
    ResearchConfig,
    load_research,
    run_research,
)
from tradingai.research.regimes import RegimeConfig
from tradingai.research.runner import RunnerConfig
from tradingai.research.strategies import Condition, StrategySpec
from tradingai.research.strategy_validation import WalkForwardSpec


def make_df(n=300):
    close = 100.0 + np.arange(n) * 0.2
    rng = np.random.default_rng(31)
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


def make_config(root, research_id="study"):
    spec = StrategySpec(
        id="orch_base",
        name="Orchestrator base",
        direction="long",
        allowed_regimes=("trend_up", "trend_down", "range"),
        entry_long=(Condition("close", "gt", "ema_20"),),
        entry_short=(),
        exit_conditions=(Condition("close", "gte", 500.0),),
        entry_min_confirmations=1,
    )
    grid = SearchGrid(condition_values={("close", "gt"): (100.0, 120.0)})
    runner = RunnerConfig(
        experiment_id="unused",
        timeframe="1h",
        min_rows=30,
        regime_config=RegimeConfig(adx_threshold=20.0, atr_norm_threshold=1.0),
    )
    walk_forward = WalkForwardSpec(
        validation_id="unused_wf",
        initial_train_size=200,
        test_size=60,
        step=100,
        gap=5,
        warmup_bars=40,
        min_obs_per_window=60,
        min_folds=1,
        max_candidates=4,
    )
    return ResearchConfig(
        research_id=research_id,
        base_spec=spec,
        grid=grid,
        runner_config=runner,
        walk_forward=walk_forward,
        selection=SelectionCriteria(min_trades=2, max_drawdown=0.95, objective="net_return"),
        max_candidates=4,
        timeframe="1h",
        store_root=root,
    )


def test_full_run_and_persistence(tmp_path):
    config = make_config(tmp_path / "research")
    result = run_research(make_df(), config)
    assert result["status"] == "COMPLETED"
    assert result["stages_completed"] == [
        "data_validation", "temporal_validation", "store_initialization",
        "exploration", "validation", "report",
    ]
    assert result["stage_failed"] is None
    assert result["exploratory_selected_config_id"] in [c["config_id"] for c in result["candidates"]]
    assert result["global_candidate_validated"] is False
    assert "selected_config_id" not in result
    assert result["validated_config_ids"] == [] or isinstance(result["validated_config_ids"], list)
    assert "exploration_internal_final_experiment_id" in result["exploration"]
    assert result["report"] is not None
    assert result["experiments"]
    stored = load_research(config.store_root, "study")
    assert stored["content_sha256"]
    assert stored["config_hash"] == result["config_hash"]
    assert stored["data_hash"] == result["data_hash"]
    assert ExperimentStore(config.store_root).list_experiments()


def test_reproducibility(tmp_path):
    a = run_research(make_df(), make_config(tmp_path / "a"))
    b = run_research(make_df(), make_config(tmp_path / "b"))
    assert a["config_hash"] == b["config_hash"]
    assert a["data_hash"] == b["data_hash"]
    assert a["exploratory_selected_config_id"] == b["exploratory_selected_config_id"]
    assert a["report"] == b["report"]


def test_warmup_and_no_lookahead(tmp_path):
    a = run_research(make_df(), make_config(tmp_path / "a"))
    changed = make_df()
    for column in ("open", "high", "low", "close"):
        changed.iloc[266:, changed.columns.get_loc(column)] += 20.0
    b = run_research(changed, make_config(tmp_path / "b"))
    fold_a = a["validation"]["folds"][0]
    fold_b = b["validation"]["folds"][0]
    assert fold_a["evaluation_start"] == fold_a["test_start"]
    assert fold_a["warmup_start"] == fold_a["test_start"] - 40
    assert fold_a["selected_config_id"] == fold_b["selected_config_id"]
    assert fold_a["oos_metrics"] == fold_b["oos_metrics"]


def test_partial_failure_is_not_success(tmp_path, monkeypatch):
    from tradingai.research import orchestrator

    def broken(*args, **kwargs):
        raise RuntimeError("synthetic validation failure")

    monkeypatch.setattr(orchestrator, "validate_strategy_walk_forward", broken)
    config = make_config(tmp_path / "partial")
    with pytest.raises(OrchestratorError, match="validation failed"):
        run_research(make_df(), config)
    stored = load_research(config.store_root, "study")
    assert stored["status"] == "INCOMPLETE"
    assert stored["stage_failed"] == "validation"
    assert "exploration" in stored["stages_completed"]
    assert stored["report"] is None
    assert stored["error"] == "synthetic validation failure"


def test_insufficient_data_records_failure(tmp_path):
    config = make_config(tmp_path / "small", research_id="small")
    with pytest.raises(OrchestratorError, match="data_validation failed"):
        run_research(make_df(n=20), config)
    stored = load_research(config.store_root, "small")
    assert stored["status"] == "INCOMPLETE"
    assert stored["stage_failed"] == "data_validation"
    assert stored["experiments"] == []


def test_no_overwrite(tmp_path):
    config = make_config(tmp_path / "once")
    first = run_research(make_df(), config)
    with pytest.raises(OrchestratorError, match="research already exists"):
        run_research(make_df(), config)
    assert load_research(config.store_root, "study")["content_sha256"]
    assert first["status"] == "COMPLETED"


def test_inputs_not_mutated(tmp_path):
    df = make_df()
    original = df.copy(deep=True)
    config = make_config(tmp_path / "mutation")
    run_research(df, config)
    assert_frame_equal(df, original)
    assert config.research_id == "study"


def test_invalid_config():
    with pytest.raises(ValueError, match="invalid research_id"):
        make_config("data/unused", research_id="../bad")


def test_temporal_separation_discovery_vs_oos(tmp_path):
    result = run_research(make_df(), make_config(tmp_path / "boundary"))
    bounds = result["temporal_separation"]
    assert bounds["discovery_end"] == 200
    assert bounds["first_oos_start"] >= bounds["discovery_end"]
    for start, _ in bounds["oos_ranges"]:
        assert start >= bounds["discovery_end"]
    for start, end in bounds["warmup_ranges"]:
        assert end < start + 40
    assert result["exploration"]["exploration_internal_final_experiment_id"] is not None
    assert result["validation"]["folds"]


def test_insufficient_step_fails_explicitly(tmp_path):
    config = make_config(tmp_path / "step")
    bad = replace(config, walk_forward=replace(config.walk_forward, step=70))
    with pytest.raises(OrchestratorError, match="step=70"):
        run_research(make_df(), bad)
    stored = load_research(bad.store_root, "study")
    assert stored["status"] == "INCOMPLETE"
    assert stored["stage_failed"] == "temporal_validation"


def test_historical_report_with_alias_still_readable(tmp_path):
    root = tmp_path / "historical"
    root.mkdir(parents=True)
    payload = {
        "schema_version": 1,
        "research_id": "legacy",
        "selected_config_id": "old_global",
        "exploratory_selected_config_id": "old_global",
        "global_candidate_validated": False,
        "status": "COMPLETED",
    }
    payload["content_sha256"] = content_sha256(payload)
    payload["created_at"] = "2024-01-01T00:00:00+00:00"
    path = root / "legacy.rjson"
    path.write_text(canonical_bytes(payload).decode("utf-8"), encoding="utf-8")

    loaded = load_research(root, "legacy")
    assert loaded["selected_config_id"] == "old_global"
    assert loaded["global_candidate_validated"] is False
