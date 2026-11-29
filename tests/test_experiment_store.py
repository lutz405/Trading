import hashlib
import json

import pandas as pd
import pytest

from tradingai.research.experiment_store import (
    CorruptExperimentError,
    DuplicateExperimentError,
    ExperimentStore,
    ExperimentStoreError,
    canonical_bytes,
    content_sha256,
)
from tradingai.research.regimes import RegimeConfig
from tradingai.research.runner import ExperimentResult, RunnerConfig
from tradingai.research.strategies import Condition, StrategySpec


def h(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def spec():
    return StrategySpec(
        id="s1",
        name="Strategy one",
        direction="long",
        allowed_regimes=("trend_up",),
        entry_long=(Condition("close", "gt", "ema_20"),),
        entry_short=(),
        exit_conditions=(),
        entry_min_confirmations=1,
    )


def result(experiment_id="exp_1", config_hash=None, metrics=None):
    return ExperimentResult(
        experiment_id=experiment_id,
        config_hash=config_hash or h("config"),
        data_hash=h("data"),
        code_version="test",
        timeframe="1h",
        period_start="2024-01-01T00:00:00+00:00",
        period_end="2024-01-02T00:00:00+00:00",
        strategy=spec(),
        metrics=metrics if metrics is not None else {
            "net_return": 0.1,
            "max_drawdown": 0.05,
            "sharpe": 1.2,
            "profit_factor": 2.0,
            "total_trades": 4.0,
            "win_rate": 0.5,
            "total_fees": 3.0,
            "total_slippage": 1.5,
        },
        non_finite_metrics=(),
        signals=pd.DataFrame(),
        walk_forward=None,
    )


def save_one(root, **kwargs):
    store = ExperimentStore(root)
    path = store.save(result(**kwargs), RegimeConfig(), RunnerConfig(experiment_id=kwargs.get("experiment_id", "exp_1")))
    return store, path


def test_save_and_load(tmp_path):
    store, path = save_one(tmp_path / "nested" / "experiments")
    assert path.exists()
    record = store.load("exp_1")
    content = record["content"]
    assert content["experiment_id"] == "exp_1"
    assert content["strategy"]["id"] == "s1"
    assert content["regime_config"]["adx_threshold"] == 25.0
    assert content["runner_config"]["timeframe"] == "1h"
    assert "created_at" in record
    assert "created_at" not in content


def test_canonical_serialization_and_hash(tmp_path):
    first, _ = save_one(tmp_path / "a")
    second, _ = save_one(tmp_path / "b")
    rec_a = first.load("exp_1")
    rec_b = second.load("exp_1")
    assert rec_a["content_sha256"] == rec_b["content_sha256"]
    assert content_sha256(rec_a["content"]) == rec_a["content_sha256"]
    assert canonical_bytes(rec_a["content"]) == canonical_bytes(rec_b["content"])


def test_corruption_detected(tmp_path):
    store, path = save_one(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["metrics"]["net_return"] = 99.0
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(CorruptExperimentError, match="content hash mismatch"):
        store.load("exp_1")


def test_duplicate_id(tmp_path):
    store, _ = save_one(tmp_path)
    with pytest.raises(DuplicateExperimentError):
        store.save(result(), RegimeConfig())


def test_atomic_write_failure_leaves_no_record(tmp_path, monkeypatch):
    import tradingai.research.experiment_store as module

    def fail_replace(src, dst):
        raise OSError("simulated interrupt")

    monkeypatch.setattr(module.os, "replace", fail_replace)
    store = ExperimentStore(tmp_path)
    with pytest.raises(OSError, match="simulated interrupt"):
        store.save(result(), RegimeConfig())
    assert store.list_experiments() == []
    assert list(tmp_path.glob(".tmp_*")) == []


def test_compare_metrics_and_warnings(tmp_path):
    store, _ = save_one(tmp_path, experiment_id="a")
    store.save(
        result(experiment_id="b", config_hash=h("other"), metrics={
            "net_return": 0.2, "max_drawdown": 0.1, "sharpe": 0.8,
            "profit_factor": None, "total_trades": 9.0, "win_rate": 0.4,
            "total_fees": 5.0, "total_slippage": 2.0,
        }),
        RegimeConfig(adx_threshold=30.0),
    )
    comparison = store.compare("a", "b")
    assert comparison["comparable"] is False
    assert "different config hash" in comparison["warnings"]
    assert comparison["metrics"]["net_return"]["delta"] == pytest.approx(0.1)
    assert comparison["metrics"]["total_trades"]["delta"] == pytest.approx(5.0)
    assert comparison["metrics"]["profit_factor"]["delta"] is None
    assert comparison["metrics"]["fees"]["a"] == 3.0
    assert comparison["metrics"]["slippage"]["b"] == 2.0


def test_list_and_find_by_config_hash(tmp_path):
    store, _ = save_one(tmp_path, experiment_id="a")
    store.save(result(experiment_id="b"), RegimeConfig())
    store.save(result(experiment_id="c", config_hash=h("different")), RegimeConfig())
    assert store.list_experiments() == ["a", "b", "c"]
    found = store.find_by_config_hash(h("config"))
    assert [r["content"]["experiment_id"] for r in found] == ["a", "b"]


def test_incomplete_and_invalid_inputs(tmp_path):
    store = ExperimentStore(tmp_path)
    with pytest.raises(TypeError):
        store.save({"not": "a result"}, RegimeConfig())
    with pytest.raises(ExperimentStoreError, match="invalid config_hash"):
        store.save(result(config_hash="short"), RegimeConfig())
    with pytest.raises(ValueError):
        store._path("../escape")


def test_path_traversal_rejected(tmp_path):
    store = ExperimentStore(tmp_path)
    with pytest.raises(ValueError):
        store.load("../../etc/passwd")
    with pytest.raises(ValueError):
        store.load("a/b")


def test_none_metrics_and_original_not_mutated(tmp_path):
    original = result(metrics={"net_return": None, "total_fees": 0.0})
    before = dict(original.metrics)
    store = ExperimentStore(tmp_path)
    store.save(original, RegimeConfig())
    loaded = store.load("exp_1")
    assert loaded["content"]["metrics"]["net_return"] is None
    assert original.metrics == before
    assert original.experiment_id == "exp_1"


def test_created_at_is_metadata_only(tmp_path):
    store, path = save_one(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    digest = payload["content_sha256"]
    payload["created_at"] = "2000-01-01T00:00:00+00:00"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert store.load("exp_1")["content_sha256"] == digest
