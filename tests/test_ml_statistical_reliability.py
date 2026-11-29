import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tradingai.ml.prediction_capture_r3 import PredictionCaptureStoreR3
from tradingai.research import ml_statistical_reliability as sr

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
BASE = pd.Timestamp("2024-01-01", tz="UTC")


def make_series(
    n: int = 120,
    *,
    mode: str = "independent",
    horizon: int = 5,
    status: str = "VERIFIED",
    seed: int = 3,
) -> list[dict[str, Any]]:
    rng = np.random.default_rng(seed)
    if mode == "always_correct":
        correct = [True] * n
    elif mode == "always_wrong":
        correct = [False] * n
    elif mode == "autocorrelated":
        correct = [bool((index // 20) % 2 == 0) for index in range(n)]
    else:
        correct = [bool(rng.integers(0, 2)) for index in range(n)]
    rows: list[dict[str, Any]] = []
    for index in range(n):
        truth = index % 3
        predicted = truth if correct[index] else (truth + 1) % 3
        probabilities = np.full(3, 0.05)
        probabilities[predicted] = 0.90
        rows.append({
            "observation_index": index,
            "training_id": "TR-x",
            "model_id": "MD-x",
            "fold_id": f"wf_{index // 40:03d}",
            "timestamp": (BASE + pd.Timedelta(minutes=index)).isoformat(),
            "true_label": truth,
            "predicted_label": predicted,
            "base_probabilities": {str(k): float(v) for k, v in enumerate(probabilities)},
            "calibrated_probabilities": {str(k): float(v) for k, v in enumerate(probabilities)},
            "evidence_status": "OBSERVED",
            "temporal_validation_status": status,
            "decision_contract_id": "DC2-x",
            "model_artifact_sha256": "a" * 64,
            "partition": "test",
            "horizon": horizon,
        })
    return rows


def evaluation_of(rows: list[dict[str, Any]], *, dataset: str = "d" * 64,
                  horizon: int = 5) -> dict[str, Any]:
    return {
        "evaluation_id": "EV1-x",
        "classes": [0, 1, 2],
        "dataset_hash": dataset,
        "target_hash": "t" * 64,
        "horizon": horizon,
        "evidence": {"coverage": 1.0},
        "n": len(rows),
    }


def reliability(rows: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "metrics": ("accuracy", "brier"), "replicas": 60, "seed": 7,
    }
    params.update(kwargs)
    return sr.build_reliability(evaluation_of(rows), observations=rows, **params)


def test_confidence_intervals() -> None:
    result = sr.estimate_interval(
        make_series(), metric="accuracy", classes=(0, 1, 2),
        replicas=60, seed=1, method="block",
    )
    assert result["status"] == "ESTIMATED"
    lower, upper = result["confidence_interval"]
    assert lower <= result["point_estimate"] <= upper
    assert result["valid_replicas"] == 60
    assert result["confidence_level"] == 0.95


def test_block_bootstrap_metadata() -> None:
    block = sr.estimate_interval(
        make_series(), metric="accuracy", classes=(0, 1, 2),
        replicas=40, seed=2, method="block",
    )
    iid = sr.estimate_interval(
        make_series(), metric="accuracy", classes=(0, 1, 2),
        replicas=40, seed=2, method="iid",
    )
    assert block["method"] == "block_bootstrap"
    assert block["primary"] is True
    assert block["block_length"] >= 2
    assert iid["method"] == "iid_bootstrap_diagnostic"
    assert iid["primary"] is False
    assert iid["block_length"] is None


def test_independent_and_autocorrelated_series() -> None:
    independent = sr.analyze_dependence(make_series(mode="independent"))
    autocorrelated = sr.analyze_dependence(make_series(mode="autocorrelated"))
    rho_independent = independent["autocorrelation_outcomes"]["value"]
    rho_autocorrelated = autocorrelated["autocorrelation_outcomes"]["value"]
    assert abs(rho_independent) < abs(rho_autocorrelated)
    assert rho_autocorrelated > 0.5
    assert autocorrelated["effective_sample_size"]["status"] == "ESTIMATED"
    assert autocorrelated["effective_sample_size"]["effective_n"] < 120
    independent_n = independent["effective_sample_size"]
    if independent_n["status"] == "ESTIMATED":
        assert independent_n["effective_n"] > autocorrelated["effective_sample_size"]["effective_n"]


def test_iid_and_block_intervals_differ_under_autocorrelation() -> None:
    rows = make_series(mode="autocorrelated")
    block = sr.estimate_interval(
        rows, metric="accuracy", classes=(0, 1, 2),
        block_length=20, replicas=80, seed=5, method="block",
    )
    iid = sr.estimate_interval(
        rows, metric="accuracy", classes=(0, 1, 2),
        replicas=80, seed=5, method="iid",
    )
    width_block = block["confidence_interval"][1] - block["confidence_interval"][0]
    width_iid = iid["confidence_interval"][1] - iid["confidence_interval"][0]
    assert abs(width_block - width_iid) > 0.01


def test_horizon_overlap() -> None:
    short = sr.analyze_dependence(make_series(horizon=1))
    long = sr.analyze_dependence(make_series(horizon=20))
    assert short["horizon_overlap"]["fraction"] == 0.0
    assert long["horizon_overlap"]["fraction"] > 0.0
    assert long["fold_dependence"]["n_folds"] == 3


def test_insufficient_sample_size() -> None:
    result = sr.estimate_interval(
        make_series(10), metric="accuracy", classes=(0, 1, 2), replicas=40
    )
    assert result["status"] == "NOT_AVAILABLE"
    assert "muestra insuficiente" in result["reason"]


def test_invalid_bootstrap_replicas_are_discarded(monkeypatch: Any) -> None:
    original = sr._bootstrap_indices

    def patched(n: int, **kwargs: Any) -> list[np.ndarray]:
        indices = original(n, **kwargs)
        return [
            np.array([], dtype=int) if position % 2 == 0 else item
            for position, item in enumerate(indices)
        ]

    monkeypatch.setattr(sr, "_bootstrap_indices", patched)
    result = sr.estimate_interval(
        make_series(), metric="accuracy", classes=(0, 1, 2), replicas=60, seed=1
    )
    assert result["status"] == "ESTIMATED"
    assert result["discarded_replicas"]
    assert result["valid_replicas"] == 30


def test_paired_comparison() -> None:
    left = make_series(mode="always_correct")
    right = make_series(mode="always_wrong")
    result = sr.compare_paired(
        evaluation_of(left), evaluation_of(right),
        left_rows=left, right_rows=right, metric="accuracy", replicas=60, seed=1,
    )
    assert result["status"] == "FAVORABLE_EVIDENCE"
    assert result["confidence_interval"][0] > 0
    reversed_result = sr.compare_paired(
        evaluation_of(right), evaluation_of(left),
        left_rows=right, right_rows=left, metric="accuracy", replicas=60, seed=1,
    )
    assert reversed_result["status"] == "UNFAVORABLE_EVIDENCE"


def test_incompatible_samples_are_not_comparable() -> None:
    left = make_series()
    right = make_series(seed=9)
    result = sr.compare_paired(
        evaluation_of(left, dataset="a" * 64), evaluation_of(right, dataset="b" * 64),
        left_rows=left, right_rows=right, metric="accuracy", replicas=40,
    )
    assert result["status"] == "NOT_COMPARABLE"
    assert any("dataset_hash" in reason for reason in result["reasons"])


def test_multiple_comparison_correction() -> None:
    rows = make_series()
    result = sr.compare_paired(
        evaluation_of(rows), evaluation_of(rows),
        left_rows=rows, right_rows=rows, metric="accuracy",
        replicas=40, seed=1, n_comparisons=4,
    )
    assert result["multiple_comparison_correction"] == "bonferroni"
    assert result["adjusted_confidence_level"] > result["confidence_level"]
    assert abs(result["adjusted_confidence_level"] - 0.9875) < 1e-9
    lower, upper = result["confidence_interval"]
    assert lower <= 0 <= upper


def test_no_clear_difference() -> None:
    rows = make_series(seed=13)
    result = sr.compare_paired(
        evaluation_of(rows), evaluation_of(rows),
        left_rows=rows, right_rows=rows, metric="accuracy", replicas=60, seed=2,
    )
    assert result["status"] == "NO_CLEAR_DIFFERENCE"


def test_unavailable_metrics() -> None:
    unsupported = sr.estimate_interval(
        make_series(), metric="not_a_metric", classes=(0, 1, 2), replicas=40
    )
    assert unsupported["status"] == "NOT_AVAILABLE"
    rows = make_series()
    for row in rows:
        row["base_probabilities"] = {}
    no_probability = sr.estimate_interval(
        rows, metric="brier", classes=(0, 1, 2), replicas=40
    )
    assert no_probability["status"] == "NOT_AVAILABLE"


def test_seed_reproducibility() -> None:
    rows = make_series()
    first = reliability(rows, seed=11)
    second = reliability(rows, seed=11)
    third = reliability(rows, seed=12)
    assert first["intervals"]["accuracy"]["confidence_interval"] == \
        second["intervals"]["accuracy"]["confidence_interval"]
    assert first["reliability_id"] == second["reliability_id"]
    assert first["intervals"]["accuracy"]["confidence_interval"] != \
        third["intervals"]["accuracy"]["confidence_interval"]


def test_unverified_predictions_cannot_affect_intervals() -> None:
    verified = make_series(60, mode="always_correct")
    invalid = make_series(30, mode="always_wrong", status="INVALID")
    not_verifiable = make_series(30, mode="always_wrong", status="NOT_VERIFIABLE")
    rows = verified + invalid + not_verifiable
    record = reliability(rows)
    assert record["n_observations"] == 60
    before = record["intervals"]["accuracy"]["confidence_interval"]
    for row in invalid + not_verifiable:
        row["true_label"] = 0
        row["predicted_label"] = 1
    after = reliability(rows)["intervals"]["accuracy"]["confidence_interval"]
    assert before == after


def test_hash_integrity_and_atomic_persistence(tmp_path: Path) -> None:
    record = reliability(make_series())
    store = sr.StatisticalReliabilityStore(tmp_path)
    path = store.save(record)
    assert store.list_records() == [record["reliability_id"]]
    assert record["result_sha256"] == sr.content_sha256({
        key: value for key, value in record.items() if key != "result_sha256"
    })
    with pytest.raises(sr.DuplicateReliabilityError):
        store.save(record)
    assert not list(tmp_path.glob(".tmp_sr1_*"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["horizon"] = 999
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(sr.CorruptReliabilityError):
        store.load(record["reliability_id"])


def test_existing_ev1_and_r3_are_not_mutated(tmp_path: Path, monkeypatch: Any) -> None:
    from tradingai.dashboard import service
    from tradingai.research.ml_model_provenance import ModelProvenanceStore
    from tradingai.research.ml_temporal_contract import TemporalContract, TemporalContractStore

    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    ModelProvenanceStore(tmp_path / "model_provenance").save({
        "model_id": "MD-x", "training_id": "TR-x", "model_type": "logistic",
        "dataset_hash": "d" * 64, "feature_hash": "f" * 64, "target_hash": "t" * 64,
        "code_identity_hash": "c" * 64, "training_partition": "test",
        "training_window": {}, "model_artifact_sha256": "a" * 64,
        "model_schema_version": 1,
    })
    contract = TemporalContract(
        decision_instant="CLOSE",
        observation_timestamp=BASE.isoformat(), prediction_timestamp=BASE.isoformat(),
        decision_timestamp=BASE.isoformat(), feature_available_at=BASE.isoformat(),
        regime_available_at=None, target_available_at=None,
        dataset_hash="d" * 64, feature_hash="f" * 64, regime_source_identity=None,
        feature_provenance_status="VERIFIED", temporal_validation_status="VERIFIED",
    )
    TemporalContractStore(tmp_path / "temporal_contracts").save(contract)
    rows = make_series(60)
    for row in rows:
        row["decision_contract_id"] = contract.decision_contract_id
    capture_dir = tmp_path / "prediction_capture_r3"
    path = PredictionCaptureStoreR3(capture_dir).save({
        "training_id": "TR-x", "dataset_hash": "d" * 64, "target_hash": "t" * 64,
        "predictions": rows,
    })
    before = path.read_bytes()
    record = service.build_statistical_reliability(
        "TR-x", root=tmp_path, metrics=("accuracy",), replicas=30, seed=1,
    )
    assert record["n_observations"] == 60
    assert path.read_bytes() == before
    assert list((tmp_path / "verified_prediction_evaluation").glob("EV1-*.json")) == []
    assert list((tmp_path / "statistical_reliability").glob("SR1-*.json")) == []


def test_bias_controls_report_unverifiable_selection() -> None:
    controls = sr.bias_controls(
        n_comparisons=3, coverage=0.4,
        dependence=sr.analyze_dependence(make_series(horizon=20)),
        comparable_pairs=1,
    )
    assert controls["selection_after_results"]["status"] == "NOT_VERIFIABLE"
    assert controls["multiple_tests"]["status"] == "DETECTED"
    assert controls["low_verified_coverage"]["status"] == "DETECTED"
    assert controls["horizon_overlap"]["status"] == "DETECTED"


def test_dashboard_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Statistical Reliability").run()
    assert not at.exception
    assert list((tmp_path / "statistical_reliability").glob("SR1-*.json")) == []


def test_identity_is_stable() -> None:
    assert sr.statistical_reliability_identity() == sr.statistical_reliability_identity()
