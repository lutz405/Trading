import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from streamlit.testing.v1 import AppTest

from tradingai.ml.prediction_analysis_r2 import (
    analyze_probability_quality,
    analyze_r2,
    expected_calibration_error,
    prediction_analysis_r2_identity,
)
from tradingai.ml.prediction_ledger import PredictionLedgerStore
from tradingai.ml.prediction_ledger_r2 import (
    CorruptLedgerR2Error,
    DuplicateLedgerR2Error,
    PredictionLedgerR2Store,
    attach_calibrated_probabilities,
    attach_causal_regimes,
    content_sha256,
    from_r1,
    ledger_r2_identity,
    validate_probabilities,
)

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def r1_ledger(n: int = 120, seed: int = 4) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    predictions = []
    for i in range(n):
        vector = rng.dirichlet([2.0, 1.0, 1.0])
        true_label = int(i % 3)
        predicted_label = int(np.argmax(vector))
        predictions.append({
            "experiment_id": "EXP27-CAMPAIGN", "training_id": "TR-r20000000001",
            "model_id": "a" * 16, "dataset_hash": "b" * 64,
            "timestamp": f"2024-01-01T00:{i % 60:02d}:00+00:00",
            "observation_index": i, "partition": "test", "fold_id": None,
            "true_label": true_label, "predicted_label": predicted_label,
            "probabilities": {str(k): float(v) for k, v in enumerate(vector)},
            "prediction_status": "OBSERVED", "model_identity_hash": "a" * 64,
            "target_config_hash": "c" * 64, "feature_config_hash": "d" * 64,
        })
    content = {
        "experiment_id": "EXP27-CAMPAIGN", "training_id": "TR-r20000000001",
        "model_id": "a" * 16, "dataset_hash": "b" * 64,
        "predictions": predictions,
        "calibration": {"fitted": True, "metadata": {"method": "isotonic"}},
        "code_identity": {"source_hash": "e" * 64},
        "ledger_id": "PL-test00000001",
    }
    return {
        "schema_version": 1, "content": content,
        "content_sha256": content_sha256(content),
        "created_at": "2026-01-01T00:00:00+00:00",
    }


def test_r1_compatibility_and_no_invention(tmp_path: Path) -> None:
    original = r1_ledger()
    r1_store = PredictionLedgerStore(tmp_path / "r1")
    r1_store.save(original["content"])
    converted = from_r1(r1_store.load("TR-r20000000001"))
    assert converted["source_schema_version"] == 1
    assert converted["source_ledger_id"] == r1_store.load("TR-r20000000001")["content"]["ledger_id"]
    assert all(row["calibration_status"] == "NOT_AVAILABLE" for row in converted["predictions"])
    assert all(row["calibrated_probabilities"] == {} for row in converted["predictions"])
    assert all(row["regime_source"] == "NOT_AVAILABLE" for row in converted["predictions"])
    assert converted["predictions"][0]["base_probabilities"] == \
        original["content"]["predictions"][0]["probabilities"]
    assert original == r1_ledger()


def test_r2_persistence_roundtrip_and_corruption(tmp_path: Path) -> None:
    ledger = from_r1(r1_ledger())
    ledger["training_id"] = "TR-r20000000002"
    store = PredictionLedgerR2Store(tmp_path)
    path = store.save(ledger)
    with pytest.raises(DuplicateLedgerR2Error):
        store.save(ledger)
    payload = store.load("TR-r20000000002")
    assert payload["content"]["schema_version"] == 2
    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["content"]["predictions_sha256"] == content_sha256(payload["content"]["predictions"])
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_trainings() == ["TR-r20000000002"]
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["predictions"][0]["true_label"] = 99
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(CorruptLedgerR2Error):
        store.load("TR-r20000000002")


def test_probability_validation() -> None:
    assert validate_probabilities({"0": 0.2, "1": 0.3, "2": 0.5})["status"] == "OBSERVED"
    assert validate_probabilities({"0": 0.2, "1": 0.3})["status"] == "INSUFFICIENT_EVIDENCE"
    assert validate_probabilities({"0": np.nan, "1": 0.4, "2": 0.6})["status"] == "INSUFFICIENT_EVIDENCE"
    assert validate_probabilities({})["status"] == "NOT_AVAILABLE"


def test_calibrated_probabilities_are_not_invented() -> None:
    ledger = from_r1(r1_ledger(60))
    assert ledger["predictions"][0]["calibrated_probabilities"] == {}
    attached = attach_calibrated_probabilities(
        ledger, {0: {"0": 0.2, "1": 0.3, "2": 0.5}}
    )
    assert attached["n_calibrated"] == 1
    assert attached["predictions"][0]["calibration_status"] == "OBSERVED"
    assert attached["predictions"][1]["calibrated_probabilities"] == {}
    assert ledger["predictions"][0]["calibrated_probabilities"] == {}


def test_regime_requires_causal_availability() -> None:
    ledger = from_r1(r1_ledger(60))
    attached = attach_causal_regimes(
        ledger, {0: "trend_up", 1: "unknown"}, available_at="bar_close"
    )
    first, second = attached["predictions"][:2]
    assert first["regime_source"] == "causal_at_prediction"
    assert first["regime_available_at"] == "bar_close"
    assert second["regime_source"] == "unknown_at_prediction"
    assert second["regime_available_at"] == "bar_close"
    assert ledger["predictions"][0]["regime_label"] is None


def test_expected_calibration_error_handles_empty_bins() -> None:
    result = expected_calibration_error(
        [0, 1, 2], np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]),
        (0, 1, 2),
    )
    assert result["status"] == "INSUFFICIENT_EVIDENCE"
    assert result["ece"] == pytest.approx(0.0)
    assert len(result["bins"]) == 1
    assert expected_calibration_error([], np.empty((0, 3)), (0, 1, 2))["ece"] is None


def test_base_vs_calibrated_analysis() -> None:
    rows = r1_ledger(120)["content"]["predictions"]
    base = analyze_probability_quality(rows, classes=(0.0, 1.0, 2.0))
    assert base["calibrated"]["status"] == "NOT_AVAILABLE"
    calibrated = []
    for row in rows:
        clone = copy.deepcopy(row)
        clone["calibrated_probabilities"] = dict(clone["probabilities"])
        clone["calibration_status"] = "OBSERVED"
        calibrated.append(clone)
    result = analyze_probability_quality(calibrated, classes=(0.0, 1.0, 2.0))
    assert result["comparison"]["status"] == "OBSERVED"
    assert result["comparison"]["degraded"] is False
    assert result["comparison"]["delta"] == pytest.approx(0.0, abs=1e-9)


def test_class_wise_errors_and_regime_gating() -> None:
    ledger = from_r1(r1_ledger(120))
    analysis = analyze_r2(ledger)
    assert analysis["status"] == "OBSERVED"
    classification = analysis["classification"]
    assert set(classification["by_class"]) == {"0", "1", "2"}
    assert len(classification["confusion_matrix"]) == 3
    errors = analysis["errors"]
    assert errors["regime_evidence"]["status"] == "NOT_AVAILABLE"
    assert errors["by_regime"] == {}
    assert errors["by_partition"]["test"]["status"] == "OBSERVED"

    causal = attach_causal_regimes(ledger, {i: "trend_up" for i in range(120)},
                                   available_at="bar_close")
    with_causal = analyze_r2(causal)["errors"]
    assert with_causal["regime_evidence"]["status"] == "OBSERVED"
    assert with_causal["by_regime"]["trend_up"]["status"] == "OBSERVED"


def test_insufficient_samples_and_non_finite_report() -> None:
    assert analyze_r2(from_r1(r1_ledger(10)))["status"] == "INSUFFICIENT_EVIDENCE"
    assert prediction_analysis_r2_identity() == prediction_analysis_r2_identity()
    assert ledger_r2_identity() == ledger_r2_identity()


def test_dashboard_r2_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Prediction Evidence R2").run()
    assert not at.exception
    assert list((tmp_path / "prediction_ledger_r2").glob("PL2-*.json")) == []
