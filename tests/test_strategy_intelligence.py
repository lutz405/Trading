import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.dashboard import service
from tradingai.research import strategy_intelligence as si

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"

STRATEGY: dict[str, Any] = {
    "id": "si_spec",
    "name": "si_spec",
    "direction": "long",
    "allowed_regimes": ("trend_up", "range"),
    "entry_long": [{"column": "close", "op": "gt", "value": 100.0}],
    "entry_short": [],
    "exit_conditions": [{"column": "rsi_14", "op": "gte", "value": 70.0}],
    "entry_min_confirmations": 1,
    "exit_match": "any",
    "abstain_on_missing_data": True,
}
REGIME = {
    "adx_period": 14,
    "atr_period": 14,
    "ema_span": 20,
    "adx_threshold": 25.0,
    "atr_norm_threshold": 0.05,
}


def make_record(
    experiment_id: str,
    strategy_id: str = "si_spec",
    threshold: float = 100.0,
    net_return: float = 0.1,
    data_hash: str = "a" * 64,
) -> dict[str, Any]:
    strategy = copy.deepcopy(STRATEGY)
    strategy["id"] = strategy_id
    strategy["entry_long"] = [{"column": "close", "op": "gt", "value": threshold}]
    return {
        "schema_version": 1,
        "content": {
            "experiment_id": experiment_id,
            "config_hash": "b" * 64,
            "data_hash": data_hash,
            "code_version": "0.1.0",
            "timeframe": "5m",
            "period_start": "2024-01-01T00:00:00+00:00",
            "period_end": "2024-01-02T00:00:00+00:00",
            "strategy": strategy,
            "regime_config": dict(REGIME),
            "runner_config": {"warmup_bars": 20},
            "metrics": {
                "net_return": net_return,
                "total_trades": 7,
                "sharpe": 0.4,
                "max_drawdown": -0.1,
                "profit_factor": 1.2,
                "total_fees": 0.01,
                "total_slippage": 0.005,
            },
            "non_finite_metrics": [],
        },
        "content_sha256": "c" * 64,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


def exploration_item(record: dict[str, Any], config_id: str) -> dict[str, Any]:
    content = record["content"]
    return {
        "config_id": config_id,
        "experiment_id": content["experiment_id"],
        "config_hash": content["config_hash"],
        "data_hash": content["data_hash"],
        "timeframe": content["timeframe"],
        "period_start": content["period_start"],
        "period_end": content["period_end"],
        "strategy_id": content["strategy"]["id"],
        "regime_config": content["regime_config"],
        "metrics": content["metrics"],
        "non_finite_metrics": [],
    }


def test_profile_uses_persisted_spec_and_marks_missing_fields() -> None:
    records = [make_record("exp_1")]
    profile = si.build_profile(records)
    assert profile.strategy_id == "si_spec"
    assert profile.strategy_version == "bbbbbbbb"
    assert profile.direction == "long"
    assert profile.indicators == ("close", "rsi_14")
    assert len(profile.entry_conditions) == 1
    assert len(profile.exit_conditions) == 1
    assert profile.executed_trades["status"] == "OBSERVED"
    assert profile.signal_frequency["status"] == "NOT_AVAILABLE"
    assert profile.trade_duration["status"] == "NOT_AVAILABLE"
    assert profile.warmup_bars["value"] == 20


def test_profile_requires_persisted_strategy() -> None:
    with pytest.raises(si.StrategyIntelligenceError):
        si.build_profile([])


def behavior_frame(n: int = 300) -> pd.DataFrame:
    close = 100.0 + 5.0 * np.sin(np.arange(n) / 5.0)
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close,
        "high": close + 0.5,
        "low": close - 0.5,
        "close": close,
        "volume": np.linspace(1.0, 2.0, n),
    })


def test_behavior_recomputes_signals_without_inventing_trades() -> None:
    frame = behavior_frame()
    records = [make_record("exp_1")]
    behavior = si.analyze_behavior(records, frame=frame)
    counts = behavior.signal_counts["value"]["counts"]
    assert sum(counts.values()) == len(frame)
    assert behavior.signal_counts["status"] == "OBSERVED"
    assert behavior.reason_counts["status"] == "OBSERVED"
    assert "entry_conditions" in behavior.reason_counts["value"]
    assert behavior.entry_conditions_met["value"] == counts["LONG"]
    assert behavior.signals_vs_trades["value"]["executed_trades"] == 7
    assert behavior.signals_vs_trades["value"]["interpretation"].startswith("INFERRED")
    assert behavior.rejected_or_unexecuted["status"] == "NOT_AVAILABLE"
    assert behavior.exposure_by_regime["status"] == "NOT_AVAILABLE"


def test_behavior_without_frame_reports_unavailable() -> None:
    behavior = si.analyze_behavior([make_record("exp_1")])
    for field in (
        "signal_counts", "reason_counts", "entry_conditions_met",
        "exit_conditions_met", "rejected_or_unexecuted", "exposure_by_regime",
    ):
        assert getattr(behavior, field)["status"] == "NOT_AVAILABLE"
    assert behavior.fold_behavior["status"] == "NOT_AVAILABLE"


def test_sensitivity_uses_compatible_exploratory_pairs() -> None:
    first = make_record("exp_1", threshold=100.0, net_return=0.10)
    second = make_record("exp_2", threshold=120.0, net_return=0.30)
    records = [first, second]
    summaries = [{
        "exploration": {
            "research": [exploration_item(first, "cfg1"), exploration_item(second, "cfg2")]
        },
        "validation": {"folds": []},
    }]
    result = si.analyze_sensitivity(
        records, summaries, si.StrategyIntelligenceConfig(min_pairs_for_influence=1)
    )
    assert result.observations == 2
    assert result.compatible_pairs == 1
    assert "entry_long[0].close.gt" in result.influential_parameters
    assert any("causalidad" in warning for warning in result.warnings)
    assert any("OOS" in warning for warning in result.warnings)


def test_sensitivity_excludes_incompatible_pairs() -> None:
    first = make_record("exp_1", threshold=100.0)
    second = make_record("exp_2", threshold=120.0, data_hash="d" * 64)
    records = [first, second]
    summaries = [{
        "exploration": {
            "research": [exploration_item(first, "cfg1"), exploration_item(second, "cfg2")]
        }
    }]
    result = si.analyze_sensitivity(records, summaries)
    assert result.compatible_pairs == 0
    assert len(result.excluded_pairs) == 1
    assert result.influential_parameters == ()


def test_regime_analysis_does_not_fabricate_results() -> None:
    records = [make_record("exp_1")]
    missing = si.analyze_regime(records, [], signal_counts_by_regime={"trend_up": {"LONG": 1}})
    assert missing.available is False
    assert missing.performance_by_regime["status"] == "NOT_AVAILABLE"
    assert missing.signal_counts_by_regime == {"trend_up": {"LONG": 1}}
    assert len(missing.proposed_instrumentation) >= 2

    with_breakdown = [{"by_regime": {"trend_up": {"net_return": 0.1}}}]
    present = si.analyze_regime(with_breakdown, [])
    assert present.available is True
    assert present.performance_by_regime["by_regime"]["trend_up"]["net_return"] == 0.1


class FakeStore:
    def __init__(self, comparable: bool = True) -> None:
        self.comparable = comparable

    def compare(self, a: str, b: str) -> dict[str, Any]:
        warnings = [] if self.comparable else ["different period", "different data hash"]
        return {
            "a": a, "b": b, "comparable": not warnings, "warnings": warnings,
            "metrics": {"net_return": {"a": 0.1, "b": 0.2}},
        }


def test_strategy_comparison_equivalence_warnings() -> None:
    records = [
        make_record("exp_1", strategy_id="alpha"),
        make_record("exp_2", strategy_id="beta"),
    ]
    compatible = si.compare_strategies(records, FakeStore(True))
    assert compatible.pairs[0]["comparable"] is True
    incompatible = si.compare_strategies(records, FakeStore(False))
    assert incompatible.pairs[0]["comparable"] is False
    assert "different period" in incompatible.pairs[0]["warnings"]
    assert "rank" not in compatible.pairs[0]["note"].lower() or "sin ranking" in compatible.pairs[0]["note"].lower()


def test_report_links_conclusions_to_evidence_states() -> None:
    records = [make_record("exp_1")]
    report = si.build_report(records, [])
    assert report.strategy_id == "si_spec"
    assert {item["status"] for item in report.evidence} <= set(si.EVIDENCE_STATES)
    assert any("OOS" in item for item in report.recommendations)
    assert len(report.limitations) >= 4
    assert report.robustness_assessment["excluded_pairs"] == 0


def test_separation_between_exploration_and_oos() -> None:
    records = [make_record("exp_1")]
    fold = {
        "fold_id": "wf_f000", "selected_config_id": "cfg1",
        "oos_metrics": {"net_return": 0.9}, "invalid_reason": None,
    }
    summaries = [{
        "exploration": {"research": [exploration_item(records[0], "cfg1")]},
        "validation": {"folds": [fold]},
    }]
    report = si.build_report(records, summaries)
    assert report.parameter_sensitivity["observations"] == 1
    assert report.parameter_sensitivity["influential_parameters"] == []
    assert report.robustness_assessment["oos_folds"] == 1
    assert "no equivale a validación OOS" in report.robustness_assessment["note"]


def test_reproducibility_and_no_mutation() -> None:
    records = [make_record("exp_1")] * 1
    snapshot = copy.deepcopy(records)
    first = si.build_report(records, [])
    second = si.build_report(records, [])
    assert first.to_dict() == second.to_dict()
    assert records == snapshot


def test_persistence_integrity_and_corruption(tmp_path: Path) -> None:
    report = si.build_report([make_record("exp_1")], [])
    store = si.StrategyIntelligenceStore(tmp_path)
    path = store.save_report(report)
    with pytest.raises(si.DuplicateStrategyReportError):
        store.save_report(report)
    payload = store.load_report(store.report_id(report))
    from tradingai.research.experiment_store import content_sha256

    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_reports() == [store.report_id(report)]
    assert store.find_by_strategy("si_spec") is not None
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["report"]["strategy_id"] = "altered"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(si.CorruptStrategyReportError):
        store.load_report(store.report_id(report))


def test_strategy_identity_is_reproducible() -> None:
    first = si.strategy_identity()
    second = si.strategy_identity()
    assert first == second
    assert len(first["source_sha256"]) == 64
    assert first["analyzer_version"] == "1.0.0"
    assert first["configuration"]["abrupt_delta_threshold"] == 0.25


def test_dashboard_section_and_no_automatic_analysis(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    frame = service.load_dataset("BTC_USDT_5m.parquet", data)
    service.execute_research(frame, dashboard_tests.make_config(store))

    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Strategy Intelligence").run()
    assert not at.exception
    assert list((store / "strategy_intelligence").glob("SI-*.json")) == []
    for button in list(at.button):
        if button.label == "Analizar estrategias persistidas":
            button.click().run()
            break
    assert not at.exception
    assert any(m.label == "Estrategia" for m in at.metric)
    assert list((store / "strategy_intelligence").glob("SI-*.json"))
    assert pd.read_parquet(data / "BTC_USDT_5m.parquet").equals(frame)
