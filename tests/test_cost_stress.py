import copy
import json
from pathlib import Path
from typing import Any

import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.accounting import execution_price
from tradingai.dashboard import service
from tradingai.research import cost_stress as cs

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def make_trade(
    trade_id: str,
    *,
    side: str = "long",
    qty: float = 10.0,
    ref_in: float = 100.0,
    ref_out: float = 102.0,
    fee: float = 0.001,
    slip: float = 0.0005,
    regime: str = "trend_up",
    entry_index: int = 0,
    incomplete: bool = False,
) -> dict[str, Any]:
    entry = execution_price(ref_in, side, slip, opening=True)
    exit_ = execution_price(ref_out, side, slip, opening=False)
    gross = qty * (exit_ - entry) if side == "long" else qty * (entry - exit_)
    fees = entry * qty * fee + exit_ * qty * fee
    trade = {
        "trade_id": trade_id,
        "experiment_id": "exp_1",
        "strategy_id": "strategy_1",
        "direction": side,
        "quantity": qty,
        "entry_reference_price": ref_in,
        "exit_reference_price": ref_out,
        "entry_price": entry,
        "exit_price": exit_,
        "entry_slippage": qty * ref_in * slip,
        "exit_slippage": qty * ref_out * slip,
        "fees": fees,
        "gross_pnl": gross,
        "net_pnl": gross - fees,
        "entry_index": entry_index,
        "exit_index": entry_index + 2,
        "entry_regime": regime,
        "exit_regime": regime,
        "regimes_during": [],
    }
    if incomplete:
        trade["entry_reference_price"] = None
    return trade


def ledger(trades: list[dict[str, Any]], experiment_id: str = "exp_1") -> dict[str, Any]:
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
    return {"validation": {"folds": folds}}


def fold(fold_id: str, start: int, end: int, net_return: float) -> dict[str, Any]:
    return {
        "fold_id": fold_id,
        "evaluation_start": start,
        "evaluation_end": end,
        "selected_config_id": "cfg",
        "oos_metrics": {"net_return": net_return},
        "invalid_reason": None,
    }


def config(*scenarios: cs.CostScenario) -> cs.CostStressConfig:
    return cs.CostStressConfig(scenarios=scenarios)


def test_long_and_short_base_reproduces_history() -> None:
    base = cs.default_scenarios()[0]
    for side in ("long", "short"):
        trade = make_trade(f"{side}_trade", side=side)
        result = cs.simulate_trade_with_rates(trade, base)
        assert result["status"] == cs.DERIVED
        assert result["net_pnl"] == pytest.approx(trade["net_pnl"])
        assert result["gross_pnl"] == pytest.approx(trade["gross_pnl"])
        assert result["fees"] == pytest.approx(trade["fees"])


def test_asymmetric_fees_and_slippage() -> None:
    trade = make_trade("asym")
    scenario = cs.CostScenario("asym", "Asimétrico", "custom", 0.001, 0.003, 0.0, 0.002)
    result = cs.simulate_trade_with_rates(trade, scenario)
    expected_in = cs.execution_price(trade["entry_reference_price"], "long", 0.0, opening=True)
    expected_out = cs.execution_price(trade["exit_reference_price"], "long", 0.002, opening=False)
    assert result["entry_execution_price"] == pytest.approx(expected_in)
    assert result["exit_execution_price"] == pytest.approx(expected_out)
    assert result["entry_fee"] == pytest.approx(expected_in * trade["quantity"] * 0.001)
    assert result["exit_fee"] == pytest.approx(expected_out * trade["quantity"] * 0.003)
    assert result["fees"] == pytest.approx(result["entry_fee"] + result["exit_fee"])


def test_reference_prices_are_used_not_effective_prices() -> None:
    trade = make_trade("ref")
    base = cs.simulate_trade_with_rates(trade, cs.default_scenarios()[0])
    adverse = cs.simulate_trade_with_rates(
        trade, cs.CostScenario("adv", "Adverso", "adverse", 0.002, 0.002, 0.001, 0.001)
    )
    assert base["gross_pnl"] != adverse["gross_pnl"]
    assert adverse["net_pnl"] < base["net_pnl"]
    assert adverse["slippage_embedded"] is True


def test_no_double_counting_of_slippage() -> None:
    trade = make_trade("nodup")
    result = cs.simulate_trade_with_rates(trade, cs.default_scenarios()[0])
    assert result["net_pnl"] == pytest.approx(result["gross_pnl"] - result["fees"])
    assert "slippage" not in ("fees", "gross_pnl")


def test_incomplete_trade_is_not_available() -> None:
    trade = make_trade("bad", incomplete=True)
    result = cs.simulate_trade_with_rates(trade, cs.default_scenarios()[0])
    assert result["status"] == cs.INSUFFICIENT_EVIDENCE
    report = cs.analyze_cost_stress([ledger([trade])], [], config(cs.default_scenarios()[0]))
    assert report.n_trades == 1
    assert report.n_simulated == 0
    assert any("reconstruir" in warning for warning in report.warnings)


def test_sign_flips_and_degradation() -> None:
    trade = make_trade("flip", qty=10.0, ref_in=100.0, ref_out=100.03, fee=0.0001, slip=0.00001)
    adverse = cs.CostScenario("adv", "Adverso", "adverse", 0.01, 0.01, 0.01, 0.01)
    report = cs.analyze_cost_stress(
        [ledger([trade])], [], config(cs.default_scenarios()[0], adverse)
    )
    assert report.sign_flips["adv"]["count"] == 1
    assert report.by_scenario["adv"]["status"] == cs.SIMULATED
    assert report.by_scenario["base"]["status"] == cs.DERIVED
    assert report.by_scenario["adv"]["degradation"]["value"] > 0


def test_break_even_and_grouping() -> None:
    trades = [
        make_trade("a", qty=10.0, ref_out=104.0, regime="trend_up"),
        make_trade("b", side="short", qty=5.0, ref_out=98.0, regime="range"),
    ]
    report = cs.analyze_cost_stress([ledger(trades)], [], config(cs.default_scenarios()[0]))
    break_even = report.break_even
    assert break_even["status"] == cs.DERIVED
    assert break_even["uniform_cost_rate"] == pytest.approx(
        break_even["net_base"] / break_even["total_notional"]
    )
    assert set(report.long_short) == {"long", "short"}
    assert set(report.by_entry_regime) == {"trend_up", "range"}


def test_break_even_none_when_base_not_profitable() -> None:
    trade = make_trade("loss", ref_out=99.0)
    report = cs.analyze_cost_stress([ledger([trade])], [], config(cs.default_scenarios()[0]))
    assert report.break_even["uniform_cost_rate"] is None


def test_fold_results_and_non_overlap_warning() -> None:
    trades = [make_trade("a", entry_index=2)]
    folds = [fold("f0", 0, 10, 0.01), fold("f1", 5, 15, 0.02)]
    report = cs.analyze_cost_stress(
        [ledger(trades)], [summary(folds)], config(cs.default_scenarios()[0])
    )
    assert len(report.fold_results) == 2
    assert all(item["status"] == cs.SIMULATED for item in report.fold_results)
    assert any("solapad" in warning for warning in report.warnings)


def test_immutable_scenarios_and_identity() -> None:
    cs.CostScenario("base", "Base", "base", 0.0, 0.0, 0.0, 0.0)
    with pytest.raises(ValueError):
        cs.CostScenario("bad", "Bad", "unknown", 0.0, 0.0, 0.0, 0.0)
    with pytest.raises(ValueError):
        cs.CostScenario("bad2", "Bad", "base", -1.0, 0.0, 0.0, 0.0)
    assert cs.cost_stress_identity() == cs.cost_stress_identity()
    assert len(cs.cost_stress_identity()["source_sha256"]) == 64


def test_reproducibility_and_no_mutation() -> None:
    ledgers = [ledger([make_trade("a"), make_trade("b", side="short")])]
    snapshot = copy.deepcopy(ledgers)
    first = cs.analyze_cost_stress(ledgers, [])
    second = cs.analyze_cost_stress(ledgers, [])
    assert first.to_dict() == second.to_dict()
    assert ledgers == snapshot


def test_persistence_corruption_and_non_finite(tmp_path: Path) -> None:
    report = cs.analyze_cost_stress([ledger([make_trade("a")])], [])
    store = cs.CostStressStore(tmp_path)
    path = store.save_report(report)
    with pytest.raises(cs.DuplicateCostStressError):
        store.save_report(report)
    payload = store.load_report(store.report_id(report))
    from tradingai.backtesting.telemetry import content_sha256

    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_reports() == [store.report_id(report)]
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["n_trades"] = 99
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(cs.CorruptCostStressError):
        store.load_report(store.report_id(report))

    broken = cs.analyze_cost_stress([ledger([make_trade("b")])], [])
    broken.by_scenario["base"]["net_pnl"]["value"] = float("nan")
    with pytest.raises(ValueError):
        cs.CostStressStore(tmp_path / "other").save_report(broken)
    assert list((tmp_path / "other").glob("CS-*.json")) == []


def test_dashboard_section_without_automatic_analysis(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    service.execute_research(
        service.load_dataset("BTC_USDT_5m.parquet", data), dashboard_tests.make_config(store)
    )
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Execution Cost Stress Testing").run()
    assert not at.exception
    assert list((store / "cost_stress").glob("CS-*.json")) == []
    for button in list(at.button):
        if button.label == "Analizar escenarios de coste":
            button.click().run()
            break
    assert not at.exception
    assert any(m.label == "Operaciones" for m in at.metric)
    assert list((store / "cost_stress").glob("CS-*.json"))
