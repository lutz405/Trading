import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tradingai.ml.calibration import Calibrator
from tradingai.ml.prediction_capture_r3 import PredictionCaptureStoreR3
from tradingai.research import ml_training as mlt
from tradingai.research.ml_model_provenance import (
    CalibratorProvenance,
    CorruptProvenanceError,
    DecisionContract,
    DuplicateProvenanceError,
    ModelProvenanceStore,
    ProvenanceError,
    adapt_decision_instant,
    artifact_bytes,
    artifact_hash,
    build_calibrator_provenance,
    build_model_identity,
    provenance_identity,
)
from tradingai.research.ml_training import TargetSpec, TrainingConfig

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
FEATURES = ("close", "ret_1", "ema_20", "vol_rel", "atr_14")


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


def fitted_calibrator() -> Calibrator:
    rng = np.random.default_rng(1)
    proba = rng.dirichlet([2.0, 1.0, 1.0], size=120)
    labels = np.tile([0, 1, 2], 40)
    calibrator = Calibrator()
    calibrator.fit(proba, labels, classes=[0, 1, 2])
    return calibrator


def test_real_model_artifact_hash() -> None:
    from sklearn.linear_model import LogisticRegression

    model = LogisticRegression().fit(np.array([[0.0], [1.0]]), np.array([0, 1]))
    identity = build_model_identity(
        model, training_id="TR-x", dataset_hash="a" * 64, feature_hash="b" * 64,
        target_hash="c" * 64, code_identity_hash="d" * 64,
        training_partition="train", training_window={"end": 10},
    )
    assert artifact_hash(artifact_bytes(model)) == identity.model_artifact_sha256
    assert len(identity.model_artifact_sha256) == 64
    assert identity.model_id.startswith("MD-")


def test_calibrator_provenance_rejects_other_partition() -> None:
    calibrator = fitted_calibrator()
    prov = build_calibrator_provenance(
        calibrator, model_id="MD-x", fit_dataset_hash="a" * 64,
        fit_observation_range={"start": 100, "end": 200},
    )
    assert prov.fit_partition == "validation"
    assert prov.calibrator_artifact_sha256 == artifact_hash(artifact_bytes(calibrator))
    assert prov.class_order == (0, 1, 2)
    with pytest.raises(ProvenanceError):
        CalibratorProvenance(
            calibrator_id="CB-x", model_id="MD-x", calibrator_method="isotonic",
            fit_partition="test", fit_dataset_hash="a" * 64,
            fit_observation_range={}, calibrator_artifact_sha256="a" * 64,
            calibrator_metadata_hash="b" * 64, class_order=(0, 1, 2),
            calibration_schema_version=2,
        )


def test_decision_contract_open_close_and_adapter() -> None:
    close = DecisionContract(
        decision_instant="CLOSE", decision_timestamp="2024-01-01T00:01:00+00:00",
        feature_available_at="2024-01-01T00:01:00+00:00",
        regime_available_at="2024-01-01T00:01:00+00:00",
    )
    assert close.contract_id.startswith("DC-")
    with pytest.raises(ProvenanceError):
        DecisionContract(
            decision_instant="OPEN", decision_timestamp="2024-01-01T00:01:00+00:00",
            feature_available_at="2024-01-01T00:01:00+00:00",
        )
    with pytest.raises(ProvenanceError):
        DecisionContract(
            decision_instant="CLOSE", decision_timestamp="2024-01-01T00:01:00+00:00",
            feature_available_at="2024-01-01T00:02:00+00:00",
        )
    assert adapt_decision_instant("close") == "CLOSE"
    with pytest.raises(ValueError):
        adapt_decision_instant("later")


def test_real_calibrator_artifact_hash(tmp_path: Path) -> None:
    calibrator = fitted_calibrator()
    prov = build_calibrator_provenance(
        calibrator, model_id="MD-x", fit_dataset_hash="a" * 64,
        fit_observation_range={"start": 0, "end": 120},
    )
    path = tmp_path / f"{prov.calibrator_id}.joblib"
    path.write_bytes(artifact_bytes(calibrator))
    assert artifact_hash(path.read_bytes()) == prov.calibrator_artifact_sha256


def test_provenance_store_roundtrip_and_corruption(tmp_path: Path) -> None:
    from sklearn.linear_model import LogisticRegression

    model = LogisticRegression().fit(np.array([[0.0], [1.0]]), np.array([0, 1]))
    identity = build_model_identity(
        model, training_id="TR-x", dataset_hash="a" * 64, feature_hash="b" * 64,
        target_hash="c" * 64, code_identity_hash="d" * 64,
        training_partition="train", training_window={"end": 10},
    )
    store = ModelProvenanceStore(tmp_path)
    path = store.save(identity.to_dict())
    with __import__("pytest").raises(DuplicateProvenanceError):
        store.save(identity.to_dict())
    store.save_artifact(identity.model_id, artifact_bytes(model))
    assert store.list_models()[0]["model_id"] == identity.model_id
    assert store.verify_references()["status"] == "OBSERVED"
    payload = store.load(identity.model_id)
    assert payload["created_at"] not in json.dumps(payload["content"])
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["model_type"] = "ALTERED"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with __import__("pytest").raises(CorruptProvenanceError):
        store.load(identity.model_id)


def test_incompatible_calibrator_reference(tmp_path: Path) -> None:
    store = ModelProvenanceStore(tmp_path)
    prov = build_calibrator_provenance(
        fitted_calibrator(), model_id="MD-missing", fit_dataset_hash="a" * 64,
        fit_observation_range={"start": 0, "end": 100},
    )
    store.save(prov.to_dict())
    assert store.verify_references()["status"] == "INVALID"


def test_integration_registers_model_calibrator_and_folds(tmp_path: Path, monkeypatch: Any) -> None:
    from tradingai.dashboard import service

    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    frame = make_frame()
    store = ModelProvenanceStore(tmp_path / "model_provenance")
    r3_store = PredictionCaptureStoreR3(tmp_path / "prediction_capture_r3")
    report, _artifact, _ledger, r3 = mlt.train_with_r3_evidence(
        frame, config(walk_forward=True, train_window=120, test_window=40, step=60),
        r3_store=r3_store, provenance_store=store,
    )
    models = store.list_models()
    calibrators = store.list_calibrators()
    folds = [item for item in models if item.get("fold_id")]
    assert len(folds) == len(report.walk_forward["folds"])
    assert any(item["model_id"] == calibrators[0]["model_id"] for item in models)
    assert all(row["model_artifact_sha256"] for row in r3["predictions"])
    assert all(row["decision_contract_id"] for row in r3["predictions"])
    assert service.model_provenance_view(tmp_path)["verification"]["status"] == "OBSERVED"


def test_identity_and_no_mutation() -> None:
    assert provenance_identity() == provenance_identity()
    frame = make_frame()
    snapshot = copy.deepcopy(frame)
    mlt._train_internal(frame, config())
    pd.testing.assert_frame_equal(frame, snapshot)


def test_dashboard_provenance_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Model Provenance").run()
    assert not at.exception
    assert list((tmp_path / "model_provenance").glob("MP-*.json")) == []
