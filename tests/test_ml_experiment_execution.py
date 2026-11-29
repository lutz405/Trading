import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.backtesting.telemetry import content_sha256
from tradingai.ml.prediction_ledger import PredictionLedgerStore
from tradingai.research import ml_experiment_execution as ex
from tradingai.research import ml_experimental_protocol as ep
from tradingai.research.ml_training import TrainingStore, dataset_sha256

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def make_frame(n: int = 400, seed: int = 3) -> pd.DataFrame:
    close = 100.0 + 4.0 * np.sin(np.arange(n) / 6.0)
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close, "high": close + 0.4 + rng.uniform(0, 0.1, n),
        "low": close - 0.4 - rng.uniform(0, 0.1, n),
        "close": close, "volume": np.linspace(1.0, 2.0, n),
    })


def campaign_designs() -> list[ep.ExperimentalDesign]:
    return [
        ep.ExperimentalDesign(
            protocol_id=item["protocol_id"], dataset=item["dataset"],
            horizon=item["horizon"], vol_mult=item["vol_mult"],
            model=item["model"], feature_set=item["feature_set"],
            feature_cols=tuple(item["feature_cols"]),
        )
        for item in ex.initial_campaign("BTC_USDT_5m.parquet")
    ]


def frozen(design: ep.ExperimentalDesign, frame: pd.DataFrame) -> ep.FrozenDesign:
    return ep.freeze_design(
        design, frame, dataset_sha256=dataset_sha256(frame), code_identity_hash="a" * 64
    )


def test_initial_campaign_is_exactly_three_designs() -> None:
    designs = ex.initial_campaign("BTC_USDT_5m.parquet")
    assert len(designs) == 3
    assert {(d["model"], d["feature_set"]) for d in designs} == {
        ("logistic", "full"), ("random_forest", "full"), ("logistic", "without_ema_20"),
    }
    assert all(d["horizon"] == 5 and d["vol_mult"] == 0.5 for d in designs)
    assert all(d["gap"] >= 5 and d["embargo"] >= 5 for d in designs)


def test_campaign_shares_temporal_configuration() -> None:
    designs = campaign_designs()
    keys = ("train_fraction", "validation_fraction", "gap", "embargo", "seed",
            "train_window", "test_window", "step", "horizon", "vol_mult")
    for key in keys:
        values = [getattr(design, key) for design in designs]
        assert len(set(values)) == 1, key


def test_verify_frozen_fail_closed() -> None:
    frame = make_frame()
    design = campaign_designs()[0]
    good = ex.verify_frozen(frozen(design, frame), design, frame=frame)
    assert good["status"] == ex.OBSERVED
    altered = copy.replace(design, horizon=10, gap=10, protocol_id=design.protocol_id + "_x")
    assert ex.verify_frozen(frozen(design, frame), altered, frame=frame)["status"] == \
        ex.INSUFFICIENT_EVIDENCE
    other = make_frame(seed=9)
    assert ex.verify_frozen(frozen(design, frame), design, frame=other)["status"] == \
        ex.INSUFFICIENT_EVIDENCE


def test_historical_test_excluded_at_freeze() -> None:
    frame = make_frame()
    design = ep.ExperimentalDesign(
        protocol_id="TR-297028914328fd6a", dataset="BTC_USDT_5m.parquet",
        horizon=5, vol_mult=0.5, model="logistic", feature_set="full",
        feature_cols=ep.FEATURE_SETS["full"],
    )
    report = ex.execute_design(
        design=design, frozen=frozen(design, frame), frame=frame, confirm=True,
        training_store=TrainingStore("C:/Users/USER/AppData/Local/Temp/ex_no_train_a"),
        ledger_store=PredictionLedgerStore("C:/Users/USER/AppData/Local/Temp/ex_no_ledger_a"),
    )
    assert report.status == ex.BLOCKED
    assert any("EXPERIMENTO" in warning or "verificación" in warning
               for warning in report.warnings)


def test_confirmation_required_without_side_effects(tmp_path: Path) -> None:
    frame = make_frame(300)
    design = campaign_designs()[0]
    with pytest.raises(ex.ExecutionError):
        ex.execute_design(
            design=design, frozen=frozen(design, frame), frame=frame, confirm=False,
            training_store=TrainingStore(tmp_path / "tr"),
            ledger_store=PredictionLedgerStore(tmp_path / "pl"),
        )
    assert list((tmp_path / "tr").glob("TR-*.json")) == []
    assert list((tmp_path / "pl").glob("PL-*.json")) == []


def test_execution_uses_synthetic_frame_and_ledger(tmp_path: Path, monkeypatch: Any) -> None:
    from tradingai.dashboard import service

    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    frame = service.load_dataset("BTC_USDT_5m.parquet")
    design = ep.ExperimentalDesign(
        protocol_id="EXP27-SYNTHETIC", dataset="BTC_USDT_5m.parquet",
        horizon=5, vol_mult=0.5, model="logistic", feature_set="full",
        feature_cols=ep.FEATURE_SETS["full"],
        train_window=120, test_window=40, step=60,
    )
    result = ex.execute_design(
        design=design, frozen=frozen(design, frame), frame=frame, confirm=True,
        training_store=service.ml_training_store(store),
        ledger_store=service.prediction_ledger_store(store),
        experiment_id="EXP27-SYNTHETIC",
    )
    assert result.status in {ex.COMPLETED, ex.FAILED}
    if result.status == ex.COMPLETED:
        ledger = service.prediction_ledger_store(store).load(str(result.training_id))["content"]
        assert ledger["experiment_id"] == "EXP27-SYNTHETIC"
        assert {row["partition"] for row in ledger["predictions"]} >= {"train", "validation", "test"}
        analysis = result.metrics["prediction_analysis"]
        assert analysis["status"] in {"OBSERVED", "INSUFFICIENT_EVIDENCE"}


def test_persistence_integrity_corruption_and_partial_failure(tmp_path: Path) -> None:
    frame = make_frame(300)
    design = campaign_designs()[0]
    report = ex.execute_design(
        design=design, frozen=frozen(design, frame), frame=frame, confirm=True,
        training_store=TrainingStore(tmp_path / "tr"),
        ledger_store=PredictionLedgerStore(tmp_path / "pl"),
    )
    assert report.status in {ex.COMPLETED, ex.FAILED}
    store = ex.ExecutionStore(tmp_path)
    path = store.save_report(report)
    with pytest.raises(ex.DuplicateExecutionError):
        store.save_report(report)
    payload = store.load_report(store.report_id(report))
    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_reports() == [store.report_id(report)]
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["status"] = "ALTERED"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(ex.CorruptExecutionError):
        store.load_report(store.report_id(report))


def test_identity_and_reproducibility() -> None:
    assert ex.execution_identity() == ex.execution_identity()
    assert len(ex.execution_identity()["source_sha256"]) == 64
    frame = make_frame(300)
    design = campaign_designs()[0]
    with pytest.raises(ex.ExecutionError):
        ex.execute_design(
            design=design, frozen=frozen(design, frame), frame=frame, confirm=False,
            training_store=TrainingStore("C:/Users/USER/AppData/Local/Temp/ex_id_a"),
            ledger_store=PredictionLedgerStore("C:/Users/USER/AppData/Local/Temp/ex_id_b"),
        )
    verification = ex.verify_frozen(frozen(design, frame), design, frame=frame)
    assert verification == ex.verify_frozen(frozen(design, frame), design, frame=frame)


def test_dashboard_section_never_auto_executes(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("ML Experiment Execution").run()
    assert not at.exception
    assert list((store / "experiment_execution").glob("EX-*.json")) == []
    assert list((store / "ml_training").glob("TR-*.json")) == []
    for button in list(at.button):
        if button.label == "Ejecutar experimento":
            button.click().run()
            break
    assert any("confirmación explícita" in e.value for e in at.error)
    assert list((store / "experiment_execution").glob("EX-*.json")) == []
