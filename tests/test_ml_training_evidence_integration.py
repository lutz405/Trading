import copy
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from streamlit.testing.v1 import AppTest

from tradingai.ml.prediction_analysis_r2 import analyze_r2
from tradingai.ml.prediction_capture_r3 import (
    PredictionCaptureStoreR3,
    calibrator_artifact_sha256,
    calibrator_identity,
)
from tradingai.research import ml_training as mlt
from tradingai.research.ml_training import TargetSpec, TrainingConfig

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
FEATURES = ("close", "ret_1", "ema_20", "vol_rel", "atr_14", "bb_mid", "macd")


def make_frame(n: int = 400, seed: int = 5) -> pd.DataFrame:
    steps = np.array([0.02, 0.5, -0.5, 0.02, -0.02, 0.4, -0.4] * (n // 7 + 1))[:n]
    close = 100.0 + np.cumsum(steps)
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close, "high": close + 0.05,
        "low": close - 0.05,
        "close": close, "volume": np.linspace(1.0, 2.0, n),
    })


def config(**kwargs: Any) -> TrainingConfig:
    defaults: dict[str, Any] = {
        "dataset": "synthetic", "model": "logistic", "feature_cols": FEATURES,
        "target": TargetSpec("direction", 5, 0.5), "walk_forward": True,
        "train_window": 120, "test_window": 40, "step": 60,
    }
    defaults.update(kwargs)
    return TrainingConfig(**defaults)


def test_capture_disabled_by_default(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame()
    _report, _model, _calibrator, ledger, r3 = mlt._train_internal(
        frame, config(), capture_predictions=True
    )
    assert ledger is not None
    assert r3 is None
    assert list((tmp_path / "prediction_capture_r3").glob("PC3-*.json")) == []


def test_capture_enabled_creates_r3_ledger(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame()
    store = PredictionCaptureStoreR3(tmp_path / "r3")
    report, _artifact, ledger, r3 = mlt.train_with_r3_evidence(
        frame, config(), r3_store=store, decision_instant="close"
    )
    assert ledger["predictions"]
    assert r3["predictions"]
    assert store.list_trainings() == [report.training_id]
    base_rows = [r for r in r3["predictions"] if r["base_probabilities"]]
    cal_rows = [r for r in r3["predictions"] if r["calibrated_probabilities"]]
    assert base_rows and cal_rows
    assert {r["partition"] for r in r3["predictions"]} >= {"train", "validation", "test"}
    assert all(r["timestamp"] == r["prediction_timestamp"] == r["decision_timestamp"]
               for r in r3["predictions"])


def test_calibrator_artifact_hash_matches_metadata(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame()
    store = PredictionCaptureStoreR3(tmp_path / "r3b")
    _report, _artifact, _ledger, r3 = mlt.train_with_r3_evidence(frame, config(), r3_store=store)
    calibrator = _artifact["calibrator"]
    assert calibrator is not None and calibrator.fitted
    expected = calibrator_artifact_sha256(calibrator)
    assert expected == r3["calibrator_artifact_sha256"]
    identity = calibrator_identity(
        calibrator, fit_partition="validation", calibration_source_sha256="f" * 64
    )
    assert identity["artifact_sha256"] == expected
    assert r3["calibrator_id"]


def test_r3_consumed_by_r2_without_duplicated_analysis(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame()
    store = PredictionCaptureStoreR3(tmp_path / "r3c")
    report, _artifact, _ledger, _r3 = mlt.train_with_r3_evidence(frame, config(), r3_store=store)
    payload = store.load(report.training_id)
    analysis = analyze_r2(payload["content"])
    assert analysis["status"] in {"OBSERVED", "INSUFFICIENT_EVIDENCE"}
    assert "probability_quality" in analysis and "errors" in analysis


def test_reject_future_regime_in_capture(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame(120)
    store = PredictionCaptureStoreR3(tmp_path / "r3d")
    _report, _artifact, _ledger, r3 = mlt.train_with_r3_evidence(frame, config(), r3_store=store)
    for row in r3["predictions"]:
        if row["timestamp"]:
            assert row["regime_available_at"] is None or row["regime_available_at"] <= row["timestamp"]


def test_walk_forward_rows_have_fold_provenance(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame()
    store = PredictionCaptureStoreR3(tmp_path / "r3e")
    report, _artifact, _ledger, r3 = mlt.train_with_r3_evidence(frame, config(), r3_store=store)
    folds = {str(row["fold_id"]) for row in r3["predictions"] if row["fold_id"]}
    assert folds
    assert len(folds) == len(report.walk_forward["folds"])
    assert all(row["model_id"] == report.training_id[:8] or len(row["model_id"]) == 16
               for row in r3["predictions"])


def test_existing_metrics_unchanged_when_capture_disabled() -> None:
    frame = make_frame()
    first, model_a, _cal_a, _ledger_a, r3_a = mlt._train_internal(frame, config())
    second, model_b, _cal_b, _ledger_b, r3_b = mlt._train_internal(frame, config())
    assert first.metrics == second.metrics
    assert first.temporal == second.temporal
    assert first.walk_forward == second.walk_forward
    assert r3_a is None and r3_b is None
    assert type(model_a).__name__ == type(model_b).__name__


def test_dashboard_does_not_auto_train(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("ML Training").run()
    assert not at.exception
    assert list((tmp_path / "ml_training").glob("TR-*.json")) == []
    assert list((tmp_path / "prediction_capture_r3").glob("PC3-*.json")) == []


def test_no_mutation_of_input_frame(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame()
    snapshot = copy.deepcopy(frame)
    mlt._train_internal(frame, config(), capture_r3=True)
    pd.testing.assert_frame_equal(frame, snapshot)
