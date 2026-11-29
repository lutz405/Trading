import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tradingai.ml.prediction_capture_r3 import PredictionCaptureStoreR3, from_r2
from tradingai.ml.prediction_ledger import PredictionLedgerStore
from tradingai.ml.prediction_ledger_r2 import PredictionLedgerR2Store
from tradingai.research import ml_verified_prediction_evaluation as ev

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
MODELS = {"MD-x": {"model_id": "MD-x", "model_artifact_sha256": "a" * 64}}
CALIBRATORS = {
    "CB-x": {
        "calibrator_id": "CB-x", "model_id": "MD-x",
        "fit_partition": "validation", "calibrator_method": "sigmoid",
        "calibrator_artifact_sha256": "b" * 64,
    }
}
CONTRACTS = {"DC2-x": {"decision_contract_id": "DC2-x", "temporal_validation_status": "VERIFIED"}}


def make_rows(n: int = 120, *, status: str = "VERIFIED", start: int = 0,
              fold: str = "wf_000", model_id: str = "MD-x") -> list[dict[str, Any]]:
    rng = np.random.default_rng(11 + start)
    base = pd.Timestamp("2024-01-01", tz="UTC")
    rows: list[dict[str, Any]] = []
    for index in range(n):
        position = start + index
        proba = rng.dirichlet([2.0, 1.0, 1.0])
        truth = int(np.argmax(proba)) if index % 3 == 0 else (index % 3)
        rows.append({
            "observation_index": position,
            "training_id": "TR-x",
            "model_id": model_id,
            "fold_id": fold,
            "timestamp": (base + pd.Timedelta(minutes=position)).isoformat(),
            "true_label": truth,
            "predicted_label": int(np.argmax(proba)),
            "base_probabilities": {str(k): float(v) for k, v in enumerate(proba)},
            "calibrated_probabilities": {str(k): float(v) for k, v in enumerate(proba)},
            "calibration_status": "OBSERVED",
            "calibrator_id": "CB-x",
            "regime_label": "trend_up" if index % 2 else "range",
            "regime_source": "causal_at_prediction",
            "regime_available_at": (base + pd.Timedelta(minutes=position)).isoformat(),
            "decision_contract_id": "DC2-x",
            "temporal_validation_status": status,
            "model_artifact_sha256": "a" * 64,
            "calibrator_artifact_sha256": "b" * 64,
            "evidence_status": "OBSERVED",
            "partition": "test",
        })
    return rows


def capture_of(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "content": {
            "capture_id": "PC3-x", "training_id": "TR-x",
            "dataset_hash": "d" * 64, "target_hash": "t" * 64,
            "predictions": rows,
        }
    }


def evaluate(rows: list[dict[str, Any]], **params: Any) -> dict[str, Any]:
    return ev.evaluate_capture(
        capture_of(rows), models=MODELS, calibrators=CALIBRATORS,
        contracts=CONTRACTS, parameters=params,
    )


def test_only_verified_rows_affect_metrics() -> None:
    verified = make_rows(30)
    invalid = make_rows(1, status="INVALID", start=500)
    not_verifiable = make_rows(1, status="NOT_VERIFIABLE", start=501)
    insufficient = make_rows(1, start=502)
    insufficient[0]["true_label"] = None
    rows = verified + invalid + not_verifiable + insufficient
    record = evaluate(rows)
    assert record["evidence"]["counts"]["VERIFIED"] == 30
    assert record["evidence"]["counts"]["INVALID"] == 1
    assert record["evidence"]["counts"]["NOT_VERIFIABLE"] == 1
    assert record["evidence"]["counts"]["INSUFFICIENT_EVIDENCE"] == 1
    before = record["metrics"]["classification"]["accuracy"]
    for row in invalid + not_verifiable:
        row["true_label"] = 2
        row["predicted_label"] = 0
        row["base_probabilities"] = {"0": 1.0, "1": 0.0, "2": 0.0}
    after = evaluate(rows)["metrics"]["classification"]["accuracy"]
    assert before == after


def test_invalid_and_not_verifiable_are_excluded_with_reasons() -> None:
    rows = make_rows(2, status="INVALID") + make_rows(2, status="NOT_VERIFIABLE", start=10)
    result = ev.classify_rows(
        rows, models=MODELS, calibrators=CALIBRATORS, contracts=CONTRACTS
    )
    assert result["n_verified"] == 0
    assert all(item["status"] == "INVALID" for item in result["excluded"][:2])
    assert all(item["status"] == "NOT_VERIFIABLE" for item in result["excluded"][2:])
    assert all(item["reasons"] for item in result["excluded"])


def test_insufficient_evidence_statuses() -> None:
    rows = make_rows(2)
    rows[0]["true_label"] = None
    rows[1]["base_probabilities"] = {}
    rows[1]["calibrated_probabilities"] = {}
    result = ev.classify_rows(
        rows, models=MODELS, calibrators=CALIBRATORS, contracts=CONTRACTS
    )
    assert result["counts"]["INSUFFICIENT_EVIDENCE"] == 2
    assert result["n_verified"] == 0


def test_classification_metrics() -> None:
    metrics = ev.evaluate_classification(make_rows(60), classes=(0, 1, 2))
    assert metrics["status"] == "OBSERVED"
    assert metrics["n"] == 60
    assert 0.0 <= metrics["accuracy"] <= 1.0
    assert 0.0 <= metrics["balanced_accuracy"] <= 1.0
    assert metrics["macro_f1"]["status"] == "OBSERVED"
    assert len(metrics["confusion_matrix"]) == 3
    assert len(metrics["confusion_matrix_labels"]) == 3
    assert set(metrics["precision_recall_f1_by_class"]) == {"0", "1", "2"}


def test_brier_and_log_loss() -> None:
    metrics = ev.evaluate_classification(make_rows(60), classes=(0, 1, 2))
    assert metrics["brier"]["status"] == "OBSERVED"
    assert 0.0 <= metrics["brier"]["value"] <= 1.0
    assert metrics["log_loss"]["status"] == "OBSERVED"
    assert metrics["log_loss"]["value"] >= 0.0


def test_regression_metrics() -> None:
    result = ev.evaluate_regression([
        {"true_value": 1.0, "predicted_value": 1.2},
        {"true_value": 2.0, "predicted_value": 1.8},
        {"true_value": 3.0, "predicted_value": 3.4},
    ])
    assert result["status"] == "OBSERVED"
    assert result["mae"] >= 0.0
    assert result["rmse"] >= result["mae"] - 1e-12
    assert "error_distribution" in result
    constant = ev.evaluate_regression([
        {"true_value": 1.0, "predicted_value": 1.0},
        {"true_value": 1.0, "predicted_value": 1.0},
    ])
    assert constant["r2"] is None
    assert constant["r2_reason"]


def test_calibration_base_and_calibrated_are_separate() -> None:
    rows = make_rows(60)
    for row in rows:
        row["calibrated_probabilities"] = {}
        row["calibration_status"] = "NOT_AVAILABLE"
    calibration = ev.evaluate_calibration(
        rows, classes=(0, 1, 2), calibrators=CALIBRATORS
    )
    assert calibration["base"]["status"] == "OBSERVED"
    assert calibration["calibrated"]["status"] == "NOT_AVAILABLE"
    full = ev.evaluate_calibration(rows=make_rows(60), classes=(0, 1, 2),
                                   calibrators=CALIBRATORS)
    assert full["calibrated"]["status"] == "OBSERVED"
    assert "comparison" in full
    assert "no implica que el modelo esté calibrado" in full["note"]
    assert full["calibrator_identities"][0]["fit_partition"] == "validation"


def test_non_applicable_metrics_are_explicit() -> None:
    single = ev.evaluate_classification(make_rows(40), classes=(0,))
    assert single["status"] == "INSUFFICIENT_EVIDENCE"
    rows = make_rows(40)
    for row in rows:
        row["base_probabilities"] = {}
    metrics = ev.evaluate_classification(rows, classes=(0, 1, 2))
    assert metrics["roc_auc"]["status"] == "NOT_AVAILABLE"
    assert metrics["brier"]["status"] == "NOT_AVAILABLE"


def test_folds_with_insufficient_samples() -> None:
    rows = make_rows(60, fold="wf_000") + make_rows(2, fold="wf_001", start=100)
    stability = ev.analyze_stability(rows, rows, classes=(0, 1, 2))
    small = stability["segments"]["fold_id:wf_001"]
    large = stability["segments"]["fold_id:wf_000"]
    assert small["metrics"]["status"] == "INSUFFICIENT_EVIDENCE"
    assert large["metrics"]["status"] == "OBSERVED"
    assert stability["folds"]["n_valid"] == 1
    assert stability["folds"]["n_total"] == 2


def test_overlapping_horizons_are_disclosed() -> None:
    rows = make_rows(40)
    stability = ev.analyze_stability(rows, rows, classes=(0, 1, 2))
    text = " ".join(stability["limitations"])
    assert "solaparse" in text
    assert "independientes" in text
    assert "no se tratan como" in text


def test_regime_without_provenance_is_not_segmented() -> None:
    rows = make_rows(20, start=1)
    rows[0]["regime_source"] = "NOT_AVAILABLE"
    rows[0]["regime_available_at"] = None
    stability = ev.analyze_stability(rows, rows, classes=(0, 1, 2),
                                     dimensions=("regime",))
    assert "regime:PROVENANCE_NOT_VERIFIABLE" in stability["segments"]
    assert "regime:trend_up" in stability["segments"]


def test_model_comparability() -> None:
    left = {"dataset_hash": "a", "target_hash": "t", "horizon": 5,
            "classes": [0, 1], "partition": "test", "period": ["2024-01"],
            "inclusion_criteria": {"temporal": "VERIFIED"}}
    right = dict(left)
    assert ev.comparability(left, right)["status"] == "COMPARABLE"
    right["dataset_hash"] = "b"
    result = ev.comparability(left, right)
    assert result["status"] == "NOT_COMPARABLE"
    assert any("dataset_hash" in reason for reason in result["reasons"])


def test_hash_corruption_and_atomic_persistence(tmp_path: Path) -> None:
    record = evaluate(make_rows(30))
    store = ev.VerifiedEvaluationStore(tmp_path)
    path = store.save(record)
    assert store.list_evaluations() == [record["evaluation_id"]]
    with pytest.raises(ev.DuplicateEvaluationError):
        store.save(record)
    assert not list(tmp_path.glob(".tmp_ev1_*"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["training_id"] = "ALTERED"
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(ev.CorruptEvaluationError):
        store.load(record["evaluation_id"])


def test_historical_r1_r2_r3_ledgers_not_mutated(tmp_path: Path) -> None:
    from tradingai.dashboard import service
    from tradingai.research.ml_model_provenance import ModelProvenanceStore

    ModelProvenanceStore(tmp_path / "model_provenance").save({
        "model_id": "MD-x", "training_id": "TR-x", "model_type": "logistic",
        "dataset_hash": "d" * 64, "feature_hash": "f" * 64,
        "target_hash": "t" * 64, "code_identity_hash": "c" * 64,
        "training_partition": "test", "training_window": {},
        "model_artifact_sha256": "a" * 64, "model_schema_version": 1,
    })

    rows = make_rows(60)
    r1_rows = [{
        "experiment_id": None, "training_id": "TR-x", "model_id": "MD-x",
        "dataset_hash": "d" * 64, "timestamp": row["timestamp"],
        "observation_index": row["observation_index"], "partition": "test",
        "fold_id": None, "true_label": row["true_label"],
        "predicted_label": row["predicted_label"],
        "probabilities": row["base_probabilities"], "prediction_status": "OBSERVED",
        "model_identity_hash": "m" * 64, "target_config_hash": "t" * 64,
        "feature_config_hash": "f" * 64,
    } for row in rows]
    r2_content = {
        "training_id": "TR-x", "dataset_hash": "d" * 64, "model_id": "MD-x",
        "predictions": copy.deepcopy(rows),
    }
    paths = [
        PredictionLedgerStore(tmp_path / "prediction_ledger").save({
            "training_id": "TR-x", "dataset_hash": "d" * 64,
            "model_id": "MD-x", "predictions": r1_rows,
        }),
        PredictionLedgerR2Store(tmp_path / "prediction_ledger_r2").save(r2_content),
    ]
    r3_content = from_r2(r2_content)
    for row in r3_content["predictions"]:
        row["temporal_validation_status"] = "VERIFIED"
        row["decision_contract_id"] = "DC2-x"
        row["model_artifact_sha256"] = "a" * 64
        row["calibrator_artifact_sha256"] = "b" * 64
    paths.append(PredictionCaptureStoreR3(tmp_path / "prediction_capture_r3").save(r3_content))
    before = {path: path.read_bytes() for path in paths}
    record = service.evaluate_verified_capture("TR-x", root=tmp_path)
    view = service.verified_evaluation_view(tmp_path)
    assert record["evidence"]["counts"]["VERIFIED"] == 60
    assert view["evaluations"]
    for path, data in before.items():
        assert path.read_bytes() == data


def test_dashboard_verified_evaluation_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("ML Verified Evaluation").run()
    assert not at.exception
    assert list((tmp_path / "verified_prediction_evaluation").glob("EV1-*.json")) == []
    assert list((tmp_path / "prediction_capture_r3").glob("PC3-*.json")) == []


def test_identity_is_stable() -> None:
    assert ev.verified_evaluation_identity() == ev.verified_evaluation_identity()
