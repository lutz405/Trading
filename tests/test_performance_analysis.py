import copy
import json
from pathlib import Path
from typing import Any

import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.dashboard import service
from tradingai.research import performance_analysis as pa

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def trade(
    trade_id: str,
    net: float | None,
    gross: float | None = None,
    *,
    direction: str = "long",
    entry_regime: str | None = "trend_up",
    exit_regime: str | None = "trend_up",
    regimes_during: list[str] | None = None,
    fees: float | None = 1.0,
    slippage: float = 0.5,
    bars: int | None = 3,
    entry_index: int = 0,
    exit_reason: str = "end",
    maer: float | None = 0.01,
    mfer: float | None = 0.02,
    risk: float | None = 10.0,
) -> dict[str, Any]:
    return {
        "trade_id": trade_id,
        "experiment_id": "exp_1",
        "strategy_id": "strategy_1",
        "direction": direction,
        "net_pnl": net,
        "gross_pnl": gross if gross is not None else (None if net is None else net + 1.0),
        "fees": fees,
        "entry_slippage": slippage,
        "exit_slippage": slippage,
        "holding_bars": bars,
        "entry_regime": entry_regime,
        "exit_regime": exit_regime,
        "regimes_during": regimes_during or [],
        "signal_regime": entry_regime,
        "maer": maer,
        "mfer": mfer,
        "initial_risk": risk,
        "risk_to_result": (net / risk if net is not None and risk else None),
        "entry_index": entry_index,
        "exit_reason": exit_reason,
    }


def ledger(experiment_id: str, trades: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "content": {
            "experiment_id": experiment_id,
            "strategy_id": "strategy_1",
            "trades": trades,
            "events": [],
        },
        "content_sha256": "x" * 64,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


def summary(folds: list[dict[str, Any]]) -> dict[str, Any]:
    return {"research_id": "study", "validation": {"folds": folds}}


def fold(
    fold_id: str,
    start: int,
    end: int,
    net_return: float,
    *,
    invalid_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "fold_id": fold_id,
        "evaluation_start": start,
        "evaluation_end": end,
        "selected_config_id": "cfg",
        "oos_metrics": {"net_return": net_return},
        "invalid_reason": invalid_reason,
    }


def test_long_and_short_metrics() -> None:
    trades = [
        trade("a", 10.0, 12.0, direction="long"),
        trade("b", -4.0, -2.0, direction="short"),
        trade("c", 6.0, 8.0, direction="short"),
    ]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    perf = report.performance
    assert perf["gross_pnl"]["value"] == pytest.approx(18.0)
    assert perf["net_pnl"]["value"] == pytest.approx(12.0)
    assert perf["expectancy"]["value"] == pytest.approx(4.0)
    assert perf["win_rate"]["value"] == pytest.approx(2 / 3)
    assert perf["profit_factor"]["value"] == pytest.approx(16 / 4)
    assert perf["by_direction"]["long"]["n"] == 1
    assert perf["by_direction"]["short"]["n"] == 2
    assert perf["by_direction"]["short"]["net_pnl"]["value"] == pytest.approx(2.0)


def test_cost_reconciliation_and_definitions() -> None:
    trades = [trade("a", 8.0, 10.0, fees=1.5, slippage=0.25)]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    assert "no restar" in report.definitions["slippage"]["limitations"]
    assert report.performance["net_pnl"]["value"] == pytest.approx(8.0)
    assert report.performance["fees"]["value"] == pytest.approx(1.5)
    assert report.performance["slippage"]["value"] == pytest.approx(0.5)
    assert all(
        set(definition) == {"formula", "denominator", "missing", "limitations"}
        for definition in report.definitions.values()
    )


def test_missing_values_are_excluded_from_denominators() -> None:
    trades = [trade("a", None, None, fees=None), trade("b", 5.0, 7.0)]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    assert report.performance["net_pnl"]["denominator"] == 1
    assert report.performance["fees"]["denominator"] == 1
    empty = pa.analyze_performance([ledger("exp_2", [trade("c", None, None, fees=None)])], [])
    assert empty.performance["net_pnl"]["status"] == pa.INSUFFICIENT_EVIDENCE
    assert empty.performance["net_pnl"]["value"] is None


def test_insufficient_trades_and_bootstrap_gate() -> None:
    trades = [trade("a", 1.0), trade("b", 2.0)]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    assert report.robustness["block_bootstrap"]["status"] == pa.INSUFFICIENT_EVIDENCE
    assert any("operaciones" in warning for warning in report.warnings)
    assert any(item["status"] == pa.INSUFFICIENT_EVIDENCE for item in report.evidence)


def test_regime_attribution_separates_moments() -> None:
    trades = [
        trade("a", 5.0, entry_regime="trend_up", exit_regime="range",
              regimes_during=["trend_up", "range"]),
        trade("b", -2.0, entry_regime="range", exit_regime="range", regimes_during=["range"]),
    ]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    entry = report.regime_performance["by_entry_regime"]
    exit_ = report.regime_performance["by_exit_regime"]
    assert entry["trend_up"]["net_pnl"]["value"] == pytest.approx(5.0)
    assert entry["range"]["net_pnl"]["value"] == pytest.approx(-2.0)
    assert entry["trend_up"]["attribution_basis"] == "entry_regime"
    assert exit_["range"]["attribution_basis"] == "exit_regime_descriptive"
    assert "no atribuye causalmente" in exit_["range"]["note"]
    intermediate = report.regime_performance["intermediate_regimes"]
    assert intermediate["trend_up"]["n_trades"] == 1
    assert "net_pnl" not in intermediate["trend_up"]


def test_concentration_and_single_trade_dependence() -> None:
    trades = [trade("best", 100.0), trade("b", -1.0), trade("c", -2.0)]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    assert report.performance["concentration"]["value"]["top1_share"] == pytest.approx(1.0)
    dependence = report.performance["trade_dependence"]["value"]
    assert dependence["sign_flips"] is True
    assert any("mejor operación" in warning for warning in report.warnings)


def test_fold_comparison_and_temporal_separation() -> None:
    folds = [
        fold("f0", 0, 10, 0.05),
        fold("f1", 10, 20, -0.02),
        fold("f2", 20, 30, 0.01),
    ]
    report = pa.analyze_performance([], [summary(folds)])
    consistency = report.robustness["oos_consistency"]
    assert consistency["status"] == pa.OBSERVED
    assert consistency["value"]["n"] == 3
    assert consistency["value"]["mean"] == pytest.approx(0.04 / 3)
    assert report.robustness["independent_windows"]["n"] == 3
    assert report.robustness["temporal_dependence"]["first_oos"] == 0
    assert report.robustness["temporal_dependence"]["last_oos_end"] == 30
    assert all(
        set(item) == {"fold_id", "evaluation_start", "evaluation_end", "net_return",
                      "max_drawdown", "selected_config_id"}
        for item in report.robustness["fold_details"]
    )


def test_overlapping_folds_are_not_independent() -> None:
    folds = [fold("f0", 0, 10, 0.05), fold("f1", 5, 15, 0.02)]
    report = pa.analyze_performance([], [summary(folds)])
    assert report.robustness["independent_windows"]["status"] == pa.INSUFFICIENT_EVIDENCE
    assert report.robustness["oos_consistency"]["status"] == pa.INSUFFICIENT_EVIDENCE
    assert any("solapan" in warning for warning in report.warnings)


def test_cost_sensitivity_is_inferred() -> None:
    trades = [trade("a", 8.0, 10.0, fees=1.0, slippage=0.5)]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    sensitivity = report.robustness["cost_sensitivity"]
    assert sensitivity["status"] == pa.INFERRED
    assert sensitivity["value"]["mean"] == pytest.approx(2.0 / 10.0)


def test_deterministic_block_bootstrap() -> None:
    trades = [trade(f"t{i}", 1.0 if i % 2 == 0 else -0.5, entry_index=i) for i in range(25)]
    report = pa.analyze_performance([ledger("exp_1", trades)], [])
    bootstrap = report.robustness["block_bootstrap"]
    assert bootstrap["status"] == pa.DERIVED
    assert bootstrap["samples"] == 200
    assert bootstrap["block"] == 5
    second = pa.analyze_performance([ledger("exp_1", trades)], [])
    assert second.robustness["block_bootstrap"] == bootstrap


def test_reproducibility_and_no_mutation() -> None:
    ledgers = [ledger("exp_1", [trade("a", 1.0), trade("b", -1.0)])]
    snapshot = copy.deepcopy(ledgers)
    first = pa.analyze_performance(ledgers, [])
    second = pa.analyze_performance(ledgers, [])
    assert first.to_dict() == second.to_dict()
    assert ledgers == snapshot


def test_persistence_integrity_and_corruption(tmp_path: Path) -> None:
    report = pa.analyze_performance([ledger("exp_1", [trade("a", 1.0)])], [])
    store = pa.PerformanceStore(tmp_path)
    path = store.save_report(report)
    with pytest.raises(pa.DuplicatePerformanceError):
        store.save_report(report)
    payload = store.load_report(store.report_id(report))
    from tradingai.backtesting.telemetry import content_sha256

    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_reports() == [store.report_id(report)]
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["confidence"]["status"] = "ALTERED"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(pa.CorruptPerformanceError):
        store.load_report(store.report_id(report))


def test_non_finite_report_is_rejected(tmp_path: Path) -> None:
    report = pa.analyze_performance([ledger("exp_1", [trade("a", 1.0)])], [])
    report.performance["net_pnl"]["value"] = float("nan")
    with pytest.raises(ValueError):
        pa.PerformanceStore(tmp_path).save_report(report)
    assert list(tmp_path.glob("PA-*.json")) == []


def test_dashboard_section_without_automatic_analysis(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    monkeypatch.setenv("TRADINGAI_TELEMETRY_ROOT", str(tmp_path / "telemetry"))
    service.execute_research(
        service.load_dataset("BTC_USDT_5m.parquet", data), dashboard_tests.make_config(store)
    )
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Strategy Performance & Robustness").run()
    assert not at.exception
    assert list((store / "performance").glob("PA-*.json")) == []
    for button in list(at.button):
        if button.label == "Analizar rendimiento y robustez":
            button.click().run()
            break
    assert not at.exception
    assert any(m.label == "Nivel de evidencia" for m in at.metric)
    assert list((store / "performance").glob("PA-*.json"))
