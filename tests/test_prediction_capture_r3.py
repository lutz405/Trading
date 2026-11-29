import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tradingai.ml.calibration import Calibrator
from tradingai.ml.prediction_analysis import prediction_analysis_identity
from tradingai.ml.prediction_capture_r3 import (
    CaptureR3Error,
    CorruptCaptureR3Error,
    DuplicateCaptureR3Error,
    PredictionCaptureStoreR3,
    calibrator_identity,
    capture_identity,
    capture_predictions,
    causal_regimes_at_open,
    content_sha256,
    from_r2,
    to_r2,
    validate_probabilities,
)

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
CLASSES = (0, 1, 2)


def probabilities(n: int = 80, seed: int = 6) -> np.ndarray:
    rng = np.random.default_rng(seed)
    matrix = rng.dirichlet([2.0, 1.0, 1.0], size=n)
    return matrix / matrix.sum(axis=1, keepdims=True)


def capture_rows(n: int = 80, *, calibrated: bool = False) -> list[dict[str, Any]]:
    matrix = probabilities(n)
    return capture_predictions(
        experiment_id="EXP-R3", training_id="TR-r30000000001", model_id="a" * 16,
        dataset_hash="b" * 64, code_identity_hash="c" * 64,
        target_hash="d" * 64, feature_hash="e" * 64,
        timestamps=[f"2024-01-01T00:{i % 60:02d}:00+00:00" for i in range(n)],
        observation_indices=list(range(n)), partition="test", fold_id=None,
        true_labels=[i % 3 for i in range(n)], predicted_labels=matrix.argmax(axis=1).tolist(),
        base_probabilities=matrix, classes=CLASSES,
        calibrated_probabilities=matrix if calibrated else None,
        calibration_status="OBSERVED" if calibrated else "NOT_AVAILABLE",
        calibrator_id="cal_test" if calibrated else None,
    )


def test_base_capture_separates_probabilities() -> None:
    rows = capture_rows()
    assert len(rows) == 80
    assert rows[0]["base_probabilities"] != {}
    assert rows[0]["calibrated_probabilities"] == {}
    assert rows[0]["calibration_status"] == "NOT_AVAILABLE"
    assert rows[0]["partition"] == "test"
    assert rows[0]["observation_index"] == 0


def test_calibrated_capture_requires_explicit_probabilities() -> None:
    rows = capture_rows(calibrated=True)
    assert rows[0]["calibrated_probabilities"]
    assert rows[0]["calibration_status"] == "OBSERVED"
    assert rows[0]["calibrator_id"] == "cal_test"
    with pytest.raises(CaptureR3Error):
        capture_predictions(
            experiment_id=None, training_id="TR-x", model_id=None, dataset_hash=None,
            code_identity_hash=None, target_hash=None, feature_hash=None,
            timestamps=["t"], observation_indices=[0], partition="test", fold_id=None,
            true_labels=[1], predicted_labels=[1], base_probabilities=[[0.2, 0.5, 0.3]],
            classes=CLASSES, calibration_status="OBSERVED",
        )


def test_probability_validation_order_and_values() -> None:
    assert validate_probabilities({"0": 0.2, "1": 0.3, "2": 0.5}, classes=CLASSES)["status"] == "OBSERVED"
    assert validate_probabilities({"2": 0.5, "1": 0.3, "0": 0.2}, classes=CLASSES)["status"] != "OBSERVED"
    assert validate_probabilities({"0": np.nan, "1": 0.4, "2": 0.6}, classes=CLASSES)["status"] != "OBSERVED"
    assert validate_probabilities({}, classes=CLASSES)["status"] == "NOT_AVAILABLE"


def test_calibrator_identity_requires_validation_fit() -> None:
    calibrator = Calibrator()
    calibrator.method = "isotonic"
    calibrator.classes = [0, 1, 2]
    calibrator.calibrators = [object(), object(), object()]
    calibrator.fitted = True
    identity = calibrator_identity(calibrator, fit_partition="validation",
                                   calibration_source_sha256="f" * 64)
    assert identity["fit_partition"] == "validation"
    assert identity["identity_hash"]
    with pytest.raises(CaptureR3Error):
        calibrator_identity(calibrator, fit_partition="test",
                            calibration_source_sha256="f" * 64)


def test_causal_regime_at_open_uses_previous_bar() -> None:
    regimes = pd.Series(["unknown", "trend_up", "range", "high_vol", "trend_down"])
    timestamps = pd.date_range("2024-01-01", periods=5, freq="min", tz="UTC")
    result = causal_regimes_at_open(regimes, timestamps)
    assert 0 not in result
    assert result[1]["regime_label"] == "unknown"
    assert result[1]["regime_available_at"] == timestamps[0].isoformat()
    assert result[2]["regime_source"] == "causal_at_prediction"
    assert result[2]["regime_available_at"] == timestamps[1].isoformat()


def test_future_regime_is_rejected() -> None:
    rows = capture_rows(10)
    future = {
        0: {
            "regime_label": "trend_up", "regime_source": "causal_at_prediction",
            "regime_available_at": "2025-01-01T00:00:00+00:00",
            "prediction_timestamp": rows[0]["timestamp"],
        }
    }
    no_regime = capture_predictions(
        experiment_id=None, training_id="TR-x", model_id=None, dataset_hash=None,
        code_identity_hash=None, target_hash=None, feature_hash=None,
        timestamps=[row["timestamp"] for row in rows], observation_indices=list(range(10)),
        partition="test", fold_id=None, true_labels=[r["true_label"] for r in rows],
        predicted_labels=[r["predicted_label"] for r in rows],
        base_probabilities=[list(r["base_probabilities"].values()) for r in rows],
        classes=CLASSES, regimes=future,
    )
    assert no_regime[0]["regime_source"] == "NOT_AVAILABLE"
    assert no_regime[0]["regime_label"] is None


def test_partition_and_fold_tracing() -> None:
    rows = capture_predictions(
        experiment_id="EXP-R3", training_id="TR-r30000000001", model_id="a" * 16,
        dataset_hash="b" * 64, code_identity_hash="c" * 64,
        target_hash="d" * 64, feature_hash="e" * 64,
        timestamps=[f"2024-01-01T00:{i:02d}:00+00:00" for i in range(40)],
        observation_indices=list(range(40)), partition="walk_forward", fold_id="wf_000",
        true_labels=[i % 3 for i in range(40)], predicted_labels=[i % 3 for i in range(40)],
        base_probabilities=probabilities(40), classes=CLASSES,
    )
    assert all(row["partition"] == "walk_forward" and row["fold_id"] == "wf_000" for row in rows)


def test_persistence_roundtrip_corruption_and_compat(tmp_path: Path) -> None:
    ledger = {
        "experiment_id": "EXP-R3", "training_id": "TR-r30000000001",
        "model_id": "a" * 16, "dataset_hash": "b" * 64,
        "code_identity": {"source_hash": "c" * 64}, "predictions": capture_rows(),
    }
    store = PredictionCaptureStoreR3(tmp_path)
    path = store.save(ledger)
    with pytest.raises(DuplicateCaptureR3Error):
        store.save(ledger)
    payload = store.load("TR-r30000000001")
    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["content"]["predictions_sha256"] == content_sha256(payload["content"]["predictions"])
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_trainings() == ["TR-r30000000001"]

    r2 = to_r2(payload["content"])
    assert r2["predictions"][0]["base_probabilities"]
    assert from_r2(r2)["predictions"][0]["base_probabilities"]

    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["predictions"][0]["true_label"] = 99
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(CorruptCaptureR3Error):
        store.load("TR-r30000000001")


def test_no_mutation_and_identity() -> None:
    rows = capture_rows()
    snapshot = copy.deepcopy(rows)
    to_r2({"predictions": rows})
    assert rows == snapshot
    assert capture_identity() == capture_identity()
    assert len(capture_identity()["source_sha256"]) == 64
    assert prediction_analysis_identity()["analyzer_version"] == "1.0.0"


def test_dashboard_section_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Prediction Capture R3").run()
    assert not at.exception
    assert list((tmp_path / "prediction_capture_r3").glob("PC3-*.json")) == []
