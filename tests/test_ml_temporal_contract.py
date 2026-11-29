import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from sklearn.linear_model import LogisticRegression
from streamlit.testing.v1 import AppTest

from tradingai.ml.prediction_capture_r3 import OBSERVED, capture_predictions
from tradingai.research import ml_training as mlt
from tradingai.research.ml_model_provenance import ModelProvenanceStore
from tradingai.research.ml_temporal_contract import (
    INVALID,
    NOT_VERIFIABLE,
    VERIFIED,
    CorruptTemporalContractError,
    TemporalContractError,
    TemporalContractStore,
    adapt_legacy_decision_contract,
    derive_temporal_contract,
    feature_availability,
    temporal_identity,
)
from tradingai.research.ml_training import TargetSpec, TrainingConfig

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
FEATURES = ("close", "ret_1", "ema_20", "vol_rel", "atr_14")
STAMPS = pd.date_range("2024-01-01", periods=12, freq="min", tz="UTC")


def make_frame(n: int = 400) -> pd.DataFrame:
    steps = np.array([0.02, 0.5, -0.5, 0.02, -0.02, 0.4, -0.4] * (n // 7 + 1))[:n]
    close = 100.0 + np.cumsum(steps)
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close, "high": close + 0.05, "low": close - 0.05,
        "close": close, "volume": np.linspace(1.0, 2.0, n),
    })


def config(**kwargs: Any) -> TrainingConfig:
    defaults: dict[str, Any] = {
        "dataset": "synthetic", "model": "logistic", "feature_cols": FEATURES,
        "target": TargetSpec("direction", 5, 0.5), "walk_forward": False,
    }
    defaults.update(kwargs)
    return TrainingConfig(**defaults)


def base_contract(instant: str = "CLOSE", regime_at: Any = None, **kwargs: Any) -> Any:
    params: dict[str, Any] = {
        "decision_instant": instant,
        "observation_timestamp": STAMPS[5],
        "timestamps": STAMPS,
        "features": ["close", "ret_1"],
        "dataset_hash": "a" * 64,
        "feature_hash": "b" * 64,
        "regime_available_at": STAMPS[5] if regime_at is None else regime_at,
        "regime_source": "causal_at_prediction",
        "target_horizon": 5,
    }
    params.update(kwargs)
    return derive_temporal_contract(**params)


def fitted_model() -> LogisticRegression:
    model = LogisticRegression(max_iter=200)
    frame = pd.DataFrame({"close": [0.0, 1.0, 2.0, 3.0] * 10})
    model.fit(frame, np.array([0, 1, 2, 0] * 10))
    return model


def test_open_valid() -> None:
    contract = base_contract("OPEN", regime_at=STAMPS[4])
    assert contract.temporal_validation_status == VERIFIED
    assert contract.decision_contract_id.startswith("DC2-")
    assert contract.regime_available_at == STAMPS[4].isoformat()
    assert contract.feature_available_at == STAMPS[6].isoformat()


def test_close_valid() -> None:
    contract = base_contract("CLOSE")
    assert contract.temporal_validation_status == VERIFIED
    assert contract.temporal_validation_status != contract.decision_instant


def test_open_regime_at_decision_is_invalid() -> None:
    contract = base_contract("OPEN", regime_at=STAMPS[6])
    assert contract.temporal_validation_status == INVALID
    assert any("OPEN" in reason for reason in contract.rejection_reasons)


def test_future_feature_is_invalid() -> None:
    contract = base_contract(observed_feature_at=STAMPS[9])
    assert contract.temporal_validation_status == INVALID
    assert any("después" in reason for reason in contract.rejection_reasons)


def test_feature_without_provenance_is_not_verifiable() -> None:
    availability = feature_availability(["totally_unknown"], STAMPS[5], pd.Timedelta(minutes=1))
    assert availability["status"] == NOT_VERIFIABLE
    contract = base_contract(features=["totally_unknown"])
    assert contract.temporal_validation_status == NOT_VERIFIABLE
    assert contract.feature_provenance_status == NOT_VERIFIABLE


def test_future_regime_is_invalid() -> None:
    contract = base_contract(regime_at=STAMPS[9])
    assert contract.temporal_validation_status == INVALID
    assert any("régimen disponible después" in reason for reason in contract.rejection_reasons)


def test_regime_without_identity_is_invalid() -> None:
    contract = base_contract(regime_source=None)
    assert contract.temporal_validation_status == INVALID
    assert any("fuente identificable" in reason for reason in contract.rejection_reasons)


def test_out_of_order_timestamps_rejected() -> None:
    stamps = list(STAMPS)
    stamps[5], stamps[6] = stamps[6], stamps[5]
    with pytest.raises(TemporalContractError):
        base_contract(timestamps=stamps)


def test_target_known_too_early_is_invalid() -> None:
    contract = base_contract(target_horizon=1)
    assert contract.temporal_validation_status == INVALID
    assert any("target conocido" in reason for reason in contract.rejection_reasons)


def test_invalid_prediction_cannot_be_verified_evidence() -> None:
    classes = (0, 1, 2)
    proba = np.full((2, 3), 1.0 / 3.0)
    invalid = base_contract(observed_feature_at=STAMPS[10]).to_dict()
    rows = capture_predictions(
        experiment_id=None, training_id="TR-x", model_id="MD-x",
        dataset_hash="a" * 64, code_identity_hash="c" * 64,
        target_hash="t" * 64, feature_hash="b" * 64,
        timestamps=[STAMPS[5].isoformat(), STAMPS[6].isoformat()],
        observation_indices=[5, 6], partition="test", fold_id=None,
        true_labels=[0, 1], predicted_labels=[0, 1],
        base_probabilities=proba, classes=classes,
        temporal_contracts={0: invalid, 1: invalid}, enforce_temporal=True,
    )
    assert all(row["temporal_validation_status"] == INVALID for row in rows)
    assert all(row["evidence_status"] != OBSERVED for row in rows)


def test_prediction_without_contract_is_not_valid_evidence() -> None:
    proba = np.full((1, 3), 1.0 / 3.0)
    rows = capture_predictions(
        experiment_id=None, training_id="TR-x", model_id="MD-x",
        dataset_hash="a" * 64, code_identity_hash="c" * 64,
        target_hash="t" * 64, feature_hash="b" * 64,
        timestamps=[STAMPS[5].isoformat()], observation_indices=[5],
        partition="test", fold_id=None, true_labels=[0], predicted_labels=[0],
        base_probabilities=proba, classes=(0, 1, 2), enforce_temporal=True,
    )
    assert rows[0]["evidence_status"] != OBSERVED
    assert rows[0]["temporal_validation_status"] is None


def test_historical_compatibility_without_enforcement() -> None:
    proba = np.full((1, 3), 1.0 / 3.0)
    rows = capture_predictions(
        experiment_id=None, training_id="TR-x", model_id="MD-x",
        dataset_hash="a" * 64, code_identity_hash="c" * 64,
        target_hash="t" * 64, feature_hash="b" * 64,
        timestamps=[STAMPS[5].isoformat()], observation_indices=[5],
        partition="test", fold_id=None, true_labels=[0], predicted_labels=[0],
        base_probabilities=proba, classes=(0, 1, 2),
    )
    assert rows[0]["evidence_status"] == OBSERVED
    assert rows[0]["decision_contract_id"].startswith("DC-")


def test_r1_adapter_is_not_verifiable() -> None:
    adapted = adapt_legacy_decision_contract({
        "decision_instant": "close",
        "decision_timestamp": STAMPS[5].isoformat(),
        "feature_available_at": STAMPS[5].isoformat(),
    })
    assert adapted.temporal_validation_status == NOT_VERIFIABLE
    assert adapted.decision_instant == "CLOSE"


def test_store_roundtrip_corruption_and_optional_persistence(tmp_path: Path) -> None:
    store = TemporalContractStore(tmp_path)
    contract = base_contract()
    path = store.save(contract)
    assert store.list_contracts() == [contract.decision_contract_id]
    payload = store.load(contract.decision_contract_id)
    assert payload["content"]["temporal_validation_status"] == VERIFIED
    assert payload["created_at"] not in json.dumps(payload["content"])
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["decision_instant"] = "OPEN"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(CorruptTemporalContractError):
        store.load(contract.decision_contract_id)


def test_inconsistent_fold_bounds_are_rejected() -> None:
    model = fitted_model()
    X = pd.DataFrame(np.linspace(0.0, 1.0, 12).reshape(-1, 1), columns=["close"])
    X.index = range(12)
    y = pd.Series([0, 1, 2, 0] * 3, index=X.index)
    hashes = {"model_identity_hash": "f" * 64, "target_config_hash": "t" * 64,
              "feature_config_hash": "b" * 64}
    rows = mlt._r3_capture_rows(
        model, X, y, partition="walk_forward", fold_id="wf_000",
        timestamps=[stamp.isoformat() for stamp in STAMPS[:12]],
        observation_indices=list(range(12)), hashes=hashes, training_id="TR-x",
        dataset_hash="a" * 64, enforce_temporal=True, target_horizon=5,
        fold_bounds={"train_start": 0, "train_end": 5, "test_start": 6,
                     "test_end": 11, "gap": 0, "horizon": 5},
    )
    assert len(rows) == 12
    assert all(row["temporal_validation_status"] == INVALID for row in rows)
    assert all(row["evidence_status"] != OBSERVED for row in rows)


def test_integration_provenance_temporal_and_capture(tmp_path: Path) -> None:
    from tradingai.dashboard import service

    store = ModelProvenanceStore(tmp_path / "model_provenance")
    temporal_store = TemporalContractStore(tmp_path / "temporal_contracts")
    capture_store = mlt.PredictionCaptureStoreR3(tmp_path / "prediction_capture_r3")
    frame = make_frame()
    snapshot = copy.deepcopy(frame)
    report, _artifact, _ledger, r3 = mlt.train_with_r3_evidence(
        frame, config(walk_forward=True, train_window=120, test_window=40, step=60),
        r3_store=capture_store, provenance_store=store,
        enforce_temporal=True, temporal_store=temporal_store,
    )
    pd.testing.assert_frame_equal(frame, snapshot)
    assert all(row["temporal_validation_status"] == VERIFIED for row in r3["predictions"])
    assert all(row["model_artifact_sha256"] for row in r3["predictions"])
    assert all(row["decision_contract_id"].startswith("DC2-") for row in r3["predictions"])
    assert temporal_store.list_contracts()
    assert store.verify_references()["status"] == "OBSERVED"
    view = service.temporal_diagnostics_view(tmp_path)
    assert view["status_counts"]["VERIFIED"] > 0
    analysis = service.analyze_capture_r3(report.training_id, root=tmp_path)
    assert analysis["status"] in ("OBSERVED", "INSUFFICIENT_EVIDENCE")
    assert analysis["n"] == len(r3["predictions"])


def test_temporal_persistence_is_optional(tmp_path: Path) -> None:
    capture_store = mlt.PredictionCaptureStoreR3(tmp_path / "prediction_capture_r3")
    mlt.train_with_r3_evidence(
        make_frame(), config(), r3_store=capture_store, enforce_temporal=True,
    )
    assert list((tmp_path / "temporal_contracts").glob("TC2-*.json")) == []


def test_dashboard_temporal_diagnostics_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Temporal Diagnostics").run()
    assert not at.exception
    assert list((tmp_path / "temporal_contracts").glob("TC2-*.json")) == []


def test_temporal_identity_is_stable() -> None:
    assert temporal_identity() == temporal_identity()
    assert "close" in temporal_identity()["documented_features"]
