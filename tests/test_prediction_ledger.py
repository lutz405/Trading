import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.ml.prediction_analysis import analyze_predictions
from tradingai.ml.prediction_ledger import (
    CorruptPredictionLedgerError,
    DuplicatePredictionLedgerError,
    PredictionLedgerStore,
    build_prediction_evidence,
    canonical_bytes,
    content_sha256,
    prediction_ledger_identity,
)

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
FEATURES = ("close", "ret_1", "ema_20", "vol_rel", "atr_14")
HASHES = {
    "model_identity_hash": "a" * 64,
    "target_config_hash": "b" * 64,
    "feature_config_hash": "c" * 64,
}


def make_rows(n: int = 60, *, partition: str = "test", fold: str | None = None) -> list[dict[str, Any]]:
    rng = np.random.default_rng(3)
    probabilities: list[list[float]] = []
    labels: list[int] = []
    predictions: list[int] = []
    for _ in range(n):
        vector = rng.dirichlet([1.0, 1.0, 1.0])
        probabilities.append(vector.tolist())
        labels.append(int(rng.integers(0, 3)))
        predictions.append(int(np.argmax(vector)))
    return build_prediction_evidence(
        experiment_id="EXP24-BTC-5M-DIR5", training_id="TR-test00000001",
        model_id=HASHES["model_identity_hash"][:16], dataset_hash="d" * 64,
        timestamps=[f"2024-01-01T00:{i:02d}:00+00:00" for i in range(n)],
        observation_indices=list(range(n)), partition=partition, fold_id=fold,
        true_labels=labels, predicted_labels=predictions, probabilities=probabilities,
        **HASHES,
    )


def ledger(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "experiment_id": "EXP24-BTC-5M-DIR5",
        "training_id": "TR-test00000001",
        "model_id": HASHES["model_identity_hash"][:16],
        "dataset_hash": "d" * 64,
        "predictions": rows,
    }


def test_exact_index_timestamp_label_correspondence() -> None:
    rows = make_rows(5)
    for position, row in enumerate(rows):
        assert row["observation_index"] == position
        assert row["timestamp"] == f"2024-01-01T00:{position:02d}:00+00:00"
        assert row["prediction_status"] == "OBSERVED"
        assert row["partition"] == "test"
        assert row["model_identity_hash"] == HASHES["model_identity_hash"]


def test_probabilities_are_valid_and_normalized() -> None:
    rows = make_rows(20)
    for row in rows:
        values = list(row["probabilities"].values())
        assert len(values) == 3
        assert all(0.0 <= value <= 1.0 for value in values)
        assert sum(values) == pytest.approx(1.0, abs=1e-9)


def test_invalid_probabilities_are_explicit() -> None:
    rows = build_prediction_evidence(
        experiment_id=None, training_id="TR-x", model_id=None, dataset_hash=None,
        timestamps=["t0"], observation_indices=[0], partition="test", fold_id=None,
        true_labels=[1], predicted_labels=[1],
        probabilities=[[np.nan, 0.5, 0.5]], **HASHES,
    )
    assert rows[0]["prediction_status"] == "invalid_probabilities"
    assert rows[0]["probabilities"] == {}


def test_missing_timestamps_reduce_evidence() -> None:
    rows = build_prediction_evidence(
        experiment_id=None, training_id="TR-x", model_id=None, dataset_hash=None,
        timestamps=None, observation_indices=[0], partition="test", fold_id=None,
        true_labels=[1], predicted_labels=[1], probabilities=[[0.2, 0.5, 0.3]], **HASHES,
    )
    assert rows[0]["prediction_status"] == "insufficient_evidence"
    assert rows[0]["timestamp"] is None


def test_partition_and_fold_separation() -> None:
    rows = make_rows(10, partition="train") + make_rows(10, partition="validation") \
        + make_rows(10, partition="test") + make_rows(10, partition="walk_forward", fold="wf_000")
    assert {row["partition"] for row in rows} == {"train", "validation", "test", "walk_forward"}
    assert {row["fold_id"] for row in rows if row["fold_id"]} == {"wf_000"}
    store_data = ledger(rows)
    assert store_data["predictions"][-1]["fold_id"] == "wf_000"


def test_persistence_integrity_and_atomic_failure(tmp_path: Path) -> None:
    store = PredictionLedgerStore(tmp_path)
    data = ledger(make_rows(20))
    path = store.save(data)
    with pytest.raises(DuplicatePredictionLedgerError):
        store.save(data)
    payload = store.load("TR-test00000001")
    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["content"]["predictions_sha256"] == content_sha256(payload["content"]["predictions"])
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_trainings() == ["TR-test00000001"]

    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["predictions"][0]["true_label"] = 9
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(CorruptPredictionLedgerError):
        store.load("TR-test00000001")

    broken = ledger(make_rows(5))
    broken["predictions"][0]["probabilities"]["0"] = float("inf")
    with pytest.raises(ValueError):
        PredictionLedgerStore(tmp_path / "other").save(broken)
    assert list((tmp_path / "other").glob("PL-*.json")) == []
    assert list((tmp_path / "other").glob(".tmp_*")) == []


def test_strict_canonical_bytes_rejects_non_finite() -> None:
    with pytest.raises(ValueError):
        canonical_bytes({"value": float("nan")})


def test_analysis_insufficient_and_observed() -> None:
    assert analyze_predictions(make_rows(5))["status"] == "INSUFFICIENT_EVIDENCE"
    report = analyze_predictions(make_rows(120))
    assert report["status"] == "OBSERVED"
    assert report["n"] == 120
    assert len(report["confusion_matrix"]) == 3
    assert "overall" in report and "by_partition" in report


def test_regime_attribution_requires_caller_supplied_causal_series() -> None:
    rows = make_rows(60)
    regimes = {i: "trend_up" if i % 2 == 0 else "range" for i in range(60)}
    report = analyze_predictions(rows, regimes=regimes)
    assert set(report["by_regime"]) == {"trend_up", "range"}
    assert analyze_predictions(rows)["by_regime"] == {}


def test_identity_and_no_mutation() -> None:
    assert prediction_ledger_identity() == prediction_ledger_identity()
    rows = make_rows(10)
    snapshot = copy.deepcopy(rows)
    analyze_predictions(rows)
    assert rows == snapshot


def test_integration_captures_partition_and_fold_predictions(tmp_path: Path, monkeypatch: Any) -> None:
    import test_ml_training as ml_tests

    from tradingai.dashboard import service
    from tradingai.research import ml_training as mlt

    data = ml_tests.write_oscillating(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    config = mlt.TrainingConfig(
        dataset="BTC_USDT_5m.parquet", model="logistic", feature_cols=FEATURES,
        target=mlt.TargetSpec("direction", 5, 0.5), walk_forward=True,
        train_window=120, test_window=40, step=60,
    )
    frame = service.load_dataset("BTC_USDT_5m.parquet")
    report, _artifact, ledger = mlt.train_with_prediction_evidence(frame, config)
    partitions = {row["partition"] for row in ledger["predictions"]}
    assert {"train", "validation", "test", "walk_forward"} <= partitions
    assert all(row["training_id"] == report.training_id for row in ledger["predictions"])
    assert all(row["timestamp"] for row in ledger["predictions"])
    ledger["experiment_id"] = "EXP24-SYNTHETIC"
    service.prediction_ledger_store(store).save(ledger)
    assert service.list_prediction_ledgers(store)
    assert dashboard_tests is not None


def test_dashboard_section_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("ML Prediction Evidence").run()
    assert not at.exception
    assert any("no hay ledgers" in c.value.lower() for c in at.caption) is False
    assert list((store / "prediction_ledger").glob("PL-*.json")) == []
