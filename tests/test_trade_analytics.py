import copy
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.backtesting.engine import BacktestEngine
from tradingai.backtesting.telemetry import (
    EVENT_TYPES,
    CorruptTelemetryError,
    DuplicateTelemetryError,
    NonFiniteTelemetryError,
    TelemetryCollector,
    TradeLedgerStore,
    build_ledger,
    canonical_bytes,
    telemetry_identity,
)
from tradingai.dashboard import service
from tradingai.research import trade_analytics as ta

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def make_frame(n: int = 8, open_price: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": [open_price] * n,
        "high": [open_price + 0.5] * n,
        "low": [open_price - 0.5] * n,
        "close": [open_price] * n,
        "volume": [1.0] * n,
    })


def run_engine(
    frame: pd.DataFrame,
    *,
    collect: bool = True,
    exit_fn: Any = None,
    fee: float = 0.0,
    slippage: float = 0.0,
) -> tuple[BacktestEngine, TelemetryCollector | None]:
    collector = TelemetryCollector() if collect else None

    def decision(i: int, row: pd.Series, engine: BacktestEngine) -> str:
        if i == 0:
            return "LONG_SIMULATED"
        return "HOLD"

    engine = BacktestEngine(
        capital=10000.0, fee=fee, slippage=slippage,
        exit_fn=exit_fn, telemetry=collector,
    )
    engine.run(frame, decision)
    return engine, collector


def ledger_from(
    frame: pd.DataFrame,
    collector: TelemetryCollector,
    regimes: pd.Series | None = None,
    signals: list[Any] | None = None,
    experiment_id: str = "test_experiment",
) -> dict[str, Any]:
    return build_ledger(
        experiment_id=experiment_id,
        strategy_id="test_strategy",
        collector=collector,
        frame=frame,
        regimes=regimes,
        signals=signals,
    )


def test_engine_compatibility_without_telemetry() -> None:
    frame = make_frame()
    plain, _ = run_engine(frame, collect=False)
    observed, _ = run_engine(frame, collect=True)
    assert len(plain.trades) == len(observed.trades) == 1
    assert plain.trades[0] == observed.trades[0]
    assert plain.equity == observed.equity
    assert plain.capital == observed.capital
    assert plain.max_dd == observed.max_dd


def test_long_open_close_and_end_liquidation_events() -> None:
    frame = make_frame()
    engine, collector = run_engine(frame)
    assert collector is not None
    trade = engine.trades[0]
    assert trade.reason == "end"
    assert trade.entry_idx == 1 and trade.exit_idx == 7
    types = [event.event_type for event in collector.events]
    for expected in ("SIGNAL_RECEIVED", "ORDER_PENDING", "ENTRY_EXECUTED",
                     "POSITION_UPDATED", "END_OF_DATA_CLOSE", "POSITION_CLOSED"):
        assert expected in types
    entry = next(e for e in collector.events if e.event_type == "ENTRY_EXECUTED")
    close = next(e for e in collector.events if e.event_type == "POSITION_CLOSED")
    assert entry.sequence < close.sequence
    assert entry.trade_id == close.trade_id


def test_short_trade_records_direction() -> None:
    frame = make_frame()

    def decision(i: int, row: pd.Series, engine: BacktestEngine) -> str:
        return "SHORT_SIMULATED" if i == 0 else "HOLD"

    collector = TelemetryCollector()
    engine = BacktestEngine(capital=10000.0, telemetry=collector)
    engine.run(frame, decision)
    ledger = ledger_from(frame, collector)
    assert ledger["trades"][0]["direction"] == "short"
    assert ledger["trades"][0]["trade_id"].endswith("-short")


def test_stop_loss_and_take_profit_events() -> None:
    frame = make_frame()
    frame.loc[1, "low"] = 98.5
    engine, collector = run_engine(frame)
    assert engine.trades[0].reason == "stop"
    assert any(e.event_type == "STOP_TRIGGERED" and e.evidence.get("reason") == "intrabar"
               for e in collector.events if collector is not None)

    frame2 = make_frame()
    frame2.loc[1, "high"] = 103.0
    engine2, collector2 = run_engine(frame2)
    assert engine2.trades[0].reason == "take"
    assert any(e.event_type == "TAKE_PROFIT_TRIGGERED" and e.evidence.get("reason") == "intrabar"
               for e in collector2.events if collector2 is not None)


def test_gap_exit_is_labeled_with_real_reason() -> None:
    frame = make_frame()
    frame.loc[1, "open"] = 98.0
    engine, collector = run_engine(frame)
    assert engine.trades[0].reason == "stop"
    assert engine.trades[0].entry_idx == engine.trades[0].exit_idx == 1
    assert any(e.event_type == "GAP_EXIT" for e in collector.events if collector is not None)
    assert not any(e.event_type == "GAP" for e in collector.events if collector is not None)


def test_strategy_exit_callback_event() -> None:
    frame = make_frame()
    engine, collector = run_engine(frame, exit_fn=lambda i, row, eng: i == 2)
    assert engine.trades[0].reason == "strategy_exit"
    assert any(e.event_type == "STRATEGY_EXIT_TRIGGERED" for e in collector.events if collector is not None)


def test_fees_and_slippage_are_observed() -> None:
    frame = make_frame()
    engine, collector = run_engine(frame, fee=0.001, slippage=0.0005)
    ledger = ledger_from(frame, collector)
    trade = ledger["trades"][0]
    assert trade["fees"] == pytest.approx(engine.trades[0].fees)
    assert trade["entry_slippage"] is not None and trade["entry_slippage"] > 0
    assert trade["exit_slippage"] is not None and trade["exit_slippage"] > 0
    assert trade["field_provenance"]["prices_fees_indices_reason"] == "OBSERVED"


def test_mae_mfe_and_risk_are_derived() -> None:
    frame = make_frame()
    frame.loc[2, "high"] = 101.0
    frame.loc[3, "low"] = 99.0
    _, collector = run_engine(frame)
    ledger = ledger_from(frame, collector)
    trade = ledger["trades"][0]
    assert trade["maer"] is not None and trade["maer"] >= 0
    assert trade["mfer"] is not None and trade["mfer"] >= 0
    assert trade["initial_risk"] is not None and trade["initial_risk"] > 0
    assert trade["risk_to_result"] is not None
    assert trade["field_provenance"]["mae_mfe"] == "DERIVED"


def test_regime_attribution_uses_available_information() -> None:
    frame = make_frame()
    regimes = pd.Series(
        ["unknown", "trend_up", "trend_up", "range", "range", "range", "range", "range"]
    )
    _, collector = run_engine(frame)
    signals = [type("SignalStub", (), {"regime": regime})() for regime in regimes]
    ledger = ledger_from(frame, collector, regimes, signals)
    trade = ledger["trades"][0]
    # Entry executes at bar 1 open: the last completed bar is 0 ("unknown").
    assert trade["entry_regime"] == "unknown"
    assert trade["signal_regime"] == "unknown"
    assert trade["exit_regime"] == "range"
    assert trade["field_provenance"]["exit_regime"] == "AVAILABLE_AT_CLOSE"
    assert trade["regimes_during"] == ["trend_up", "range"]  # chronological first appearance
    assert trade["field_provenance"]["regime_attribution"] == "OBSERVED"


def test_chronological_reconstruction_and_event_catalog() -> None:
    frame = make_frame()
    _, collector = run_engine(frame)
    ledger = ledger_from(frame, collector)
    events = ledger["events"]
    assert [event["sequence"] for event in events] == sorted(event["sequence"] for event in events)
    assert all(event["event_type"] in EVENT_TYPES for event in events)
    assert all(event["timestamp"] is not None for event in events)
    assert all(event["index"] is not None for event in events)


def test_persistence_integrity_and_corruption(tmp_path: Path) -> None:
    frame = make_frame()
    _, collector = run_engine(frame)
    ledger = ledger_from(frame, collector)
    store = TradeLedgerStore(tmp_path)
    path = store.save(ledger)
    with pytest.raises(DuplicateTelemetryError):
        store.save(ledger)
    payload = store.load("test_experiment")
    from tradingai.research.experiment_store import content_sha256

    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_experiments() == ["test_experiment"]
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["trades"] = []
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(CorruptTelemetryError):
        store.load("test_experiment")


def test_frame_is_not_mutated() -> None:
    frame = make_frame()
    snapshot = copy.deepcopy(frame)
    run_engine(frame)
    pd.testing.assert_frame_equal(frame, snapshot)


def test_analytics_attribution_and_low_evidence() -> None:
    frame = make_frame()
    _, collector = run_engine(frame, fee=0.001, slippage=0.0005)
    ledger = ledger_from(frame, collector)
    report = ta.analyze_trade_ledger(ledger)
    assert report.n_trades == 1
    assert report.confidence["status"] == "LOW_EVIDENCE"
    assert report.pnl_summary["net"]["n"] == 1
    assert "long" in report.by_direction
    assert "end" in report.by_exit_reason
    assert report.cost_analysis["fees"]["sum"] > 0
    assert report.position_analytics["maer"]["status"] == "OBSERVED"
    assert set(report.formulas) >= {"net_pnl", "maer", "mfer"}
    assert len(report.timeline) == len(ledger["events"])


def test_analytics_identity_reproducible() -> None:
    assert telemetry_identity() == telemetry_identity()
    assert ta.trade_analytics_identity() == ta.trade_analytics_identity()
    assert len(telemetry_identity()["source_sha256"]) == 64


def test_runner_persists_telemetry_and_exposes_it(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    monkeypatch.setenv("TRADINGAI_TELEMETRY_ROOT", str(tmp_path / "telemetry"))
    frame = service.load_dataset("BTC_USDT_5m.parquet", data)
    result = service.execute_research(frame, dashboard_tests.make_config(store))
    assert result["status"] == "COMPLETED"
    assert list((tmp_path / "telemetry").glob("TL-*.json"))
    assert service.list_trade_ledgers()


def test_dashboard_trade_analytics_section(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    monkeypatch.setenv("TRADINGAI_TELEMETRY_ROOT", str(tmp_path / "telemetry"))
    service.execute_research(
        service.load_dataset("BTC_USDT_5m.parquet", data), dashboard_tests.make_config(store)
    )
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Trade Analytics").run()
    assert not at.exception
    for button in list(at.button):
        if button.label == "Analizar operaciones":
            button.click().run()
            break
    assert not at.exception
    assert any(m.label == "Operaciones" for m in at.metric)
    assert len(at.get("plotly_chart")) >= 1


# ---- AUD-19-01: MAE/MFE temporal hygiene ----


def test_gap_same_bar_mae_mfe_not_available() -> None:
    frame = make_frame()
    frame.loc[1, "open"] = 98.0
    frame.loc[1, "high"] = 110.0
    frame.loc[1, "low"] = 97.0
    _, collector = run_engine(frame)
    trade = ledger_from(frame, collector)["trades"][0]
    assert trade["exit_index"] == trade["entry_index"] == 1
    assert trade["maer"] is None and trade["mfer"] is None
    assert trade["field_provenance"]["mae_mfe"] == "NOT_AVAILABLE"


def test_strategy_exit_open_excludes_exit_bar() -> None:
    frame = make_frame()
    frame.loc[2, "high"] = 500.0
    frame.loc[2, "low"] = 1.0
    _, collector = run_engine(frame, exit_fn=lambda i, row, eng: i == 2)
    trade = ledger_from(frame, collector)["trades"][0]
    assert trade["exit_reason"] == "strategy_exit"
    assert trade["maer"] is not None and trade["maer"] < 0.02
    assert trade["mfer"] is not None and trade["mfer"] < 0.02


def test_intrabar_stop_excludes_exit_bar() -> None:
    frame = make_frame()
    frame.loc[2, "low"] = 98.5
    frame.loc[2, "high"] = 500.0
    _, collector = run_engine(frame)
    trade = ledger_from(frame, collector)["trades"][0]
    assert trade["exit_reason"] == "stop" and trade["exit_index"] == 2
    assert trade["maer"] is not None and trade["maer"] < 0.02
    assert trade["mfer"] is not None and trade["mfer"] < 0.02


def test_end_close_includes_exit_bar() -> None:
    frame = make_frame()
    frame.loc[7, "low"] = 99.2
    frame.loc[7, "high"] = 101.0
    _, collector = run_engine(frame)
    trade = ledger_from(frame, collector)["trades"][0]
    assert trade["exit_reason"] == "end"
    assert trade["maer"] == pytest.approx((100.0 - 99.2) / 100.0)
    assert trade["mfer"] == pytest.approx((101.0 - 100.0) / 100.0)


def test_long_and_short_mae_mfe_formulas() -> None:
    frame = make_frame()
    frame.loc[2, "high"] = 100.8
    frame.loc[2, "low"] = 99.2
    for side, expected_mae, expected_mfer in (
        ("LONG", (100.05 - 99.2) / 100.05, (100.8 - 100.05) / 100.05),
        ("SHORT", (100.8 - 99.95) / 99.95, (99.95 - 99.2) / 99.95),
    ):
        collector = TelemetryCollector()
        engine = BacktestEngine(capital=10000.0, telemetry=collector)
        engine.run(frame, lambda i, row, eng, side=side: f"{side}_SIMULATED" if i == 0 else "HOLD")
        trade = ledger_from(frame, collector)["trades"][0]
        assert trade["maer"] == pytest.approx(expected_mae)
        assert trade["mfer"] == pytest.approx(expected_mfer)


# ---- AUD-19-02: causal regime attribution ----


def test_open_exit_regime_uses_previous_bar() -> None:
    frame = make_frame()
    frame.loc[1, "open"] = 98.0
    _, collector = run_engine(frame)
    regimes = pd.Series(
        ["unknown", "trend_up", "trend_up", "range", "range", "range", "range", "range"]
    )
    trade = ledger_from(frame, collector, regimes)["trades"][0]
    assert trade["exit_reason"] == "stop"
    assert trade["entry_regime"] == "unknown"
    assert trade["exit_regime"] == "unknown"
    assert trade["field_provenance"]["exit_regime"] == "AVAILABLE_AT_EXECUTION"


def test_future_perturbation_does_not_change_execution_regimes() -> None:
    frame = make_frame()
    frame.loc[1, "open"] = 98.0
    _, collector = run_engine(frame)
    regimes_a = pd.Series(
        ["unknown", "trend_up", "trend_up", "range", "range", "range", "range", "range"]
    )
    regimes_b = pd.Series(
        ["unknown", "high_vol", "high_vol", "high_vol", "high_vol", "high_vol", "high_vol", "high_vol"]
    )
    signals_a = [type("S", (), {"regime": v})() for v in regimes_a]
    signals_b = [type("S", (), {"regime": v})() for v in regimes_b]
    first = ledger_from(frame, collector, regimes_a, signals_a)["trades"][0]
    second = ledger_from(frame, collector, regimes_b, signals_b)["trades"][0]
    assert first["entry_regime"] == second["entry_regime"] == "unknown"
    assert first["exit_regime"] == second["exit_regime"] == "unknown"
    assert first["signal_regime"] == second["signal_regime"] == "unknown"


# ---- AUD-19-03: cost reconciliation ----


def test_cost_reconciliation_long_and_short() -> None:
    for side in ("LONG", "SHORT"):
        frame = make_frame()
        collector = TelemetryCollector()
        engine = BacktestEngine(capital=10000.0, fee=0.001, slippage=0.0005, telemetry=collector)
        engine.run(frame, lambda i, row, eng, side=side: f"{side}_SIMULATED" if i == 0 else "HOLD")
        trade = engine.trades[0]
        assert trade.pnl == pytest.approx(trade.gross_pnl - trade.entry_fee - trade.exit_fee)
        ledger_trade = ledger_from(frame, collector)["trades"][0]
        assert ledger_trade["entry_reference_price"] == pytest.approx(100.0)
        assert ledger_trade["exit_reference_price"] == pytest.approx(100.0)
        assert ledger_trade["entry_price_impact"] is not None
        assert ledger_trade["exit_price_impact"] is not None
        report = ta.analyze_trade_ledger(ledger_from(frame, collector))
        assert "no debe restarse" in report.pnl_summary["cost_note"]
        assert report.pnl_summary["explicit_costs_recorded"] == report.pnl_summary["costs"]


# ---- AUD-19-04: strict JSON ----


def test_non_finite_direct_and_nested_are_rejected(tmp_path: Path) -> None:
    frame = make_frame()
    _, collector = run_engine(frame)
    base = ledger_from(frame, collector)
    store = TradeLedgerStore(tmp_path)

    direct = json.loads(json.dumps(base))
    direct["trades"][0]["net_pnl"] = float("nan")
    with pytest.raises(NonFiniteTelemetryError):
        store.save(direct)

    nested = json.loads(json.dumps(base))
    nested["events"][0]["evidence"]["nested"] = {"bad": float("inf")}
    with pytest.raises(NonFiniteTelemetryError):
        store.save(nested)

    assert list(tmp_path.glob("TL-*.json")) == []
    assert list(tmp_path.glob(".tmp_*")) == []


# ---- AUD-19-06/07: canonical roundtrip and qualified ids ----


def test_canonical_roundtrip_and_cross_experiment_ids(tmp_path: Path) -> None:
    frame = make_frame()
    _, collector = run_engine(frame)
    first = ledger_from(frame, collector, experiment_id="exp_a")
    second = ledger_from(frame, collector, experiment_id="exp_b")
    assert first["trades"][0]["trade_id"] != second["trades"][0]["trade_id"]
    assert first["trades"][0]["trade_id"] == "exp_a:T000001-long"
    before = canonical_bytes(first)
    store = TradeLedgerStore(tmp_path)
    store.save(first)
    assert canonical_bytes(store.load("exp_a")["content"]) == before


def test_historical_ledger_with_unqualified_id_is_readable(tmp_path: Path) -> None:
    from tradingai.backtesting.telemetry import content_sha256

    content = {
        "telemetry_version": "1.0.0",
        "experiment_id": "legacy_exp",
        "strategy_id": "legacy",
        "trades": [{"trade_id": "T000001-long", "net_pnl": 1.0}],
        "events": [],
    }
    (tmp_path / "TL-legacy_exp.json").write_text(
        json.dumps({
            "schema_version": 1,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": "2025-01-01T00:00:00+00:00",
        }),
        encoding="utf-8",
    )
    loaded = TradeLedgerStore(tmp_path).load("legacy_exp")
    assert loaded["content"]["trades"][0]["trade_id"] == "T000001-long"

