import copy
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.data.validation import validate_ohlcv
from tradingai.features.engineering import build_features
from tradingai.ml.labels import make_labels
from tradingai.ml.pipeline import evaluate
from tradingai.ml.walkforward import run_walk_forward
from tradingai.research import ml_training as mlt

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
FEATURES = ("close", "ret_1", "ema_20", "vol_rel", "atr_14")


def make_frame(n: int = 400, seed: int = 0) -> pd.DataFrame:
    close = 100.0 + 4.0 * np.sin(np.arange(n) / 6.0)
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close, "high": close + 0.4 + rng.uniform(0, 0.1, n),
        "low": close - 0.4 - rng.uniform(0, 0.1, n),
        "close": close, "volume": np.linspace(1.0, 2.0, n),
    })


def write_oscillating(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    make_frame().to_parquet(data / "BTC_USDT_5m.parquet", index=False)
    return data


def config(**kwargs: Any) -> mlt.TrainingConfig:
    defaults: dict[str, Any] = {
        "dataset": "synthetic", "model": "logistic", "feature_cols": FEATURES,
        "target": mlt.TargetSpec("direction", 5, 0.5), "walk_forward": False,
    }
    defaults.update(kwargs)
    return mlt.TrainingConfig(**defaults)


def test_dataset_construction_and_target_semantics() -> None:
    frame = make_frame()
    cfg = config()
    X, y, meta = mlt.build_supervised(frame, cfg)
    assert len(X) == len(y) == len(meta["timestamps"]) == meta["n_rows"]
    assert set(y.unique()) <= {0, 1, 2}
    assert "2=up" in meta["target_definition"]
    cleaned = validate_ohlcv(frame)
    expected = make_labels(cleaned, horizon=5, vol_mult=0.5)
    assert y.loc[X.index[:5]].tolist() == expected.loc[X.index[:5]].tolist()

    regression = mlt.build_supervised(frame, config(target=mlt.TargetSpec("return", 3)))
    assert regression[1].dtype.kind == "f"
    assert "close[t+h]" in regression[2]["target_definition"]


def test_no_lookahead_in_features() -> None:
    frame = make_frame(120)
    cfg = config()
    X, _, meta = mlt.build_supervised(frame, cfg)
    cleaned = validate_ohlcv(frame)
    position = int(meta["positions"][10])
    prefix = cleaned.iloc[: position + 1]
    prefix_features = build_features(prefix)
    expected = prefix_features.iloc[-1][list(FEATURES)].astype(float)
    actual = X.iloc[10][list(FEATURES)].astype(float)
    assert np.allclose(expected.to_numpy(), actual.to_numpy(), equal_nan=True)


def test_chronological_partition_and_purge() -> None:
    frame = make_frame()
    X, _, meta = mlt.build_supervised(frame, config())
    temporal = mlt.temporal_partition(
        np.asarray(meta["positions"]), np.arange(len(X)), len(frame), config()
    )
    train = temporal["train_indices"]
    val = temporal["validation_indices"]
    test = temporal["test_indices"]
    assert max(train) < min(val) < max(val) < min(test)
    assert set(train).isdisjoint(val) and set(val).isdisjoint(test)
    assert temporal["label_purge_satisfied"] is True
    assert temporal["gap"] >= config().horizon
    assert temporal["embargo"] >= config().horizon


def test_config_rejects_gap_below_horizon() -> None:
    with pytest.raises(ValueError):
        config(gap=2)


def test_temporal_partition_fails_closed_on_insufficient_data() -> None:
    with pytest.raises(mlt.InsufficientDataError):
        mlt.temporal_partition(np.arange(40), np.arange(40), 40, config())


def test_insufficient_and_non_finite_data() -> None:
    with pytest.raises(mlt.InsufficientDataError):
        mlt.build_supervised(make_frame(30), config())
    broken = make_frame(100)
    broken.loc[20, "close"] = np.nan
    with pytest.raises(mlt.InsufficientDataError):
        mlt.build_supervised(broken, config())


def test_training_reproducible_and_oos_separate() -> None:
    frame = make_frame()
    cfg = config()
    first, model_a = mlt.train_model(frame, cfg)
    second, model_b = mlt.train_model(frame, cfg)
    assert first.training_id == second.training_id
    assert first.to_dict() == second.to_dict()
    assert type(model_a).__name__ == type(model_b).__name__
    assert "test" in first.metrics
    assert set(first.temporal["train_indices"]).isdisjoint(first.temporal["test_indices"])


def test_all_initial_models_train() -> None:
    frame = make_frame()
    for model in mlt.MODEL_KINDS:
        report, fitted = mlt.train_model(frame, config(model=model))
        assert isinstance(report.metrics["test"], dict)
        assert "accuracy" in report.metrics["test"]
        assert fitted is not None


def test_calibration_only_on_validation() -> None:
    frame = make_frame()
    report, _ = mlt.train_model(frame, config())
    assert report.calibration["fitted"] is True
    assert report.calibration["metadata"]["method"] in {"sigmoid", "isotonic"}
    assert "calibrated_test" in report.metrics


def test_walk_forward_and_return_target() -> None:
    frame = make_frame()
    report, _ = mlt.train_model(frame, config(walk_forward=True, train_window=120,
                                               test_window=40, step=60))
    assert isinstance(report.walk_forward["folds"], list)
    regression, _ = mlt.train_model(frame, config(target=mlt.TargetSpec("return", 5),
                                                   walk_forward=True))
    assert any("regresión" in warning for warning in regression.warnings)
    assert "mse" in regression.metrics["test"]


def test_persistence_integrity_corruption_and_model_load(tmp_path: Path) -> None:
    frame = make_frame()
    report, model = mlt.train_model(frame, config())
    store = mlt.TrainingStore(tmp_path)
    store.save(report, model)
    with pytest.raises(mlt.DuplicateTrainingError):
        store.save(report, model)
    payload = store.load(report.training_id)
    from tradingai.backtesting.telemetry import content_sha256

    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_trainings() == [report.training_id]
    assert type(store.load_model(report.training_id)).__name__ == type(model).__name__

    record_path = tmp_path / f"{report.training_id}.json"
    damaged = json.loads(record_path.read_text(encoding="utf-8"))
    damaged["content"]["n_rows"] = 999
    record_path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(mlt.CorruptTrainingError):
        store.load(report.training_id)
    model_path = tmp_path / f"{report.training_id}.joblib"
    model_path.write_bytes(model_path.read_bytes() + b"tampered")
    with pytest.raises(mlt.CorruptTrainingError):
        store.load_model(report.training_id)


def test_identity_and_no_mutation() -> None:
    cfg = config()
    assert mlt.training_identity(cfg) == mlt.training_identity(cfg)
    assert len(mlt.training_identity(cfg)["source_sha256"]) == 64
    frame = make_frame()
    snapshot = copy.deepcopy(frame)
    mlt.train_model(frame, cfg)
    pd.testing.assert_frame_equal(frame, snapshot)


def test_dashboard_requires_confirmation_and_no_auto_training(tmp_path: Path, monkeypatch: Any) -> None:
    data = write_oscillating(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    at = AppTest.from_file(str(APP), default_timeout=60).run()
    at.radio[0].set_value("ML Training").run()
    assert not at.exception
    assert list((store / "ml_training").glob("TR-*.json")) == []
    for button in list(at.button):
        if button.label == "Iniciar entrenamiento":
            button.click().run()
            break
    assert any("confirmación explícita" in e.value for e in at.error)
    assert list((store / "ml_training").glob("TR-*.json")) == []
    for checkbox in list(at.checkbox):
        if "Confirmo explícitamente" in checkbox.label:
            checkbox.check().run()
            break
    for button in list(at.button):
        if button.label == "Iniciar entrenamiento":
            button.click().run()
            break
    assert not at.exception
    assert list((store / "ml_training").glob("TR-*.json"))


# ---- AUD-23 hardening ----


def test_random_forest_walk_forward_is_reproducible() -> None:
    frame = make_frame(400)
    cfg = config(model="random_forest", walk_forward=True,
                 train_window=120, test_window=40, step=60)
    first, _ = mlt.train_model(frame, cfg)
    second, _ = mlt.train_model(frame, cfg)
    assert first.walk_forward["folds"]
    assert all(fold["status"] == "ok" for fold in first.walk_forward["folds"])
    assert first.walk_forward == second.walk_forward
    assert first.training_id == second.training_id


def test_identity_uses_real_configuration() -> None:
    frame = make_frame()
    first_cfg = config(model="logistic")
    second_cfg = config(model="baseline")
    first, _ = mlt.train_model(frame, first_cfg)
    second, _ = mlt.train_model(frame, second_cfg)
    assert first.analyzer_identity["configuration"]["model"] == "logistic"
    assert second.analyzer_identity["configuration"]["model"] == "baseline"
    assert first.analyzer_identity["configuration_sha256"] != \
        second.analyzer_identity["configuration_sha256"]
    assert first.analyzer_identity["identity_hash"] != second.analyzer_identity["identity_hash"]


def test_calibrated_artifacts_are_persisted_and_reproduce_metrics() -> None:
    frame = make_frame()
    cfg = config()
    report, artifact = mlt.train_with_calibration(frame, cfg)
    store = mlt.TrainingStore(Path(tempfile.mkdtemp()))
    store.save(report, artifact)
    payload = store.load(report.training_id)["content"]
    assert payload["calibrator_sha256"] and payload["calibration"]["persisted"] is True
    base, calibrator = store.load_calibrated_model(report.training_id)
    assert calibrator is not None and calibrator.fitted
    X, _, meta = mlt.build_supervised(frame, cfg)
    temporal = mlt.temporal_partition(
        np.asarray(meta["positions"]), np.arange(len(X)), len(frame), cfg
    )
    X_test = X.iloc[temporal["test_indices"]]
    restored = mlt.calibrated_predictions(base, calibrator, X_test)
    rebuilt = evaluate(
        type("Adapter", (), {
            "classes_": np.array([0, 1, 2]),
            "predict_proba": lambda self, X: restored,
            "predict": lambda self, X: np.array([0, 1, 2])[restored.argmax(axis=1)],
        })(),
        X_test, mlt.build_supervised(frame, cfg)[1].iloc[temporal["test_indices"]],
    )
    expected = report.metrics["calibrated_test"]
    for key in ("accuracy", "precision", "recall", "f1"):
        assert rebuilt[key] == pytest.approx(expected[key], abs=1e-9)


def test_historical_artifact_without_calibrator_is_readable(tmp_path: Path) -> None:
    frame = make_frame(300)
    report, model = mlt.train_model(frame, config())
    path = tmp_path / f"{report.training_id}.joblib"
    joblib.dump(model, path)
    legacy: dict[str, Any] = json.loads(json.dumps(report.to_dict()))
    legacy["model_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    legacy["calibrator_sha256"] = None
    legacy["calibration"]["persisted"] = False
    (tmp_path / f"{report.training_id}.json").write_text(
        json.dumps({
            "schema_version": 1, "content": legacy,
            "content_sha256": __import__("tradingai.backtesting.telemetry", fromlist=["content_sha256"])
            .content_sha256(legacy),
            "created_at": "2025-01-01T00:00:00+00:00",
        }),
        encoding="utf-8",
    )
    store = mlt.TrainingStore(tmp_path)
    assert store.load_model(report.training_id) is not None
    assert store.load_calibrator(report.training_id) is None


def test_vol_mult_propagates_to_folds() -> None:
    frame = make_frame(400)
    cfg = config(target=mlt.TargetSpec("direction", 5, 0.9), walk_forward=True,
                 train_window=160, test_window=50, step=60)
    report, _ = mlt.train_model(frame, cfg)
    assert report.walk_forward["folds"]
    assert all(fold["vol_mult"] == 0.9 for fold in report.walk_forward["folds"])

    wf_cfg = mlt.TrainingConfig(
        dataset="x", model="logistic", feature_cols=FEATURES,
        target=mlt.TargetSpec("direction", 5, 0.9), walk_forward=True,
        train_window=120, test_window=40, step=60,
    )
    enriched = build_features(validate_ohlcv(frame))
    wf_frame = enriched.loc[:, list(FEATURES)].copy()
    wf_frame.insert(0, "timestamp", validate_ohlcv(frame)["timestamp"])
    windows, _ = run_walk_forward(
        wf_frame.dropna(), list(FEATURES), 5,
        lambda X, y: mlt._make_model(wf_cfg).fit(X, y), evaluate,
        train_window=120, test_window=40, step=60, gap=5, vol_mult=0.9,
    )
    assert windows[0]["vol_mult"] == 0.9
    assert windows[0]["train_label_end_position"] < windows[0]["test_start"]


def test_walk_forward_gap_validation_and_leakage() -> None:
    frame = validate_ohlcv(make_frame(200))
    with pytest.raises(ValueError, match="gap"):
        run_walk_forward(frame, ["close"], 5, lambda X, y: None, evaluate,
                         train_window=50, test_window=20, step=20, gap=2)
    windows, _ = run_walk_forward(
        frame, ["close"], 5, lambda X, y: mlt._make_model(config()).fit(X, y), evaluate,
        train_window=90, test_window=60, step=40, gap=5, vol_mult=0.5,
    )
    assert all(w["train_label_end_position"] < w["test_start"] for w in windows)


def test_invalid_folds_excluded_from_stability() -> None:
    frame = make_frame(400)
    cfg = config(walk_forward=True, train_window=120, test_window=40, step=60)
    report, _ = mlt.train_model(frame, cfg)
    folds = report.walk_forward["folds"]
    valid = [f for f in folds if f["status"] == "ok" and isinstance(f["metrics"], dict)
             and all(isinstance(f["metrics"].get(k), (int, float))
                     for k in ("accuracy", "precision", "recall", "f1"))]
    expected = mlt.OBSERVED if len(valid) >= 3 else mlt.INSUFFICIENT_EVIDENCE
    item = next(i for i in report.evidence if i["conclusion"] == "estabilidad entre folds")
    assert item["status"] == expected
    assert item["n_folds"] == len(valid)
    assert item["n_total_folds"] == len(folds)


def test_balanced_accuracy_and_class_coverage() -> None:
    frame = make_frame()
    X, y, meta = mlt.build_supervised(frame, config())
    temporal = mlt.temporal_partition(
        np.asarray(meta["positions"]), np.arange(len(X)), len(frame), config()
    )
    model = mlt._make_model(config())
    model.fit(X.iloc[temporal["train_indices"]], y.iloc[temporal["train_indices"]])
    metrics = evaluate(model, X.iloc[temporal["test_indices"]], y.iloc[temporal["test_indices"]])
    assert "balanced_accuracy" in metrics
    assert metrics["n_classes_present"] == len(metrics["classes_present"])
    assert 0.0 <= metrics["balanced_accuracy"] <= 1.0


def test_undefined_metrics_have_explicit_reasons() -> None:
    from sklearn.dummy import DummyClassifier

    X = pd.DataFrame({"close": np.linspace(100, 110, 40)})
    y = pd.Series([1] * 40)
    model = DummyClassifier(strategy="prior").fit(X, y)
    metrics = evaluate(model, X, y)
    assert metrics["roc_auc"] is None and "roc_auc_reason" in metrics
    assert metrics["log_loss"] is None and "log_loss_reason" in metrics


def test_protected_parquet_unchanged() -> None:
    h1 = hashlib.sha256(Path("data/raw/BTC_USDT_1m.parquet").read_bytes()).hexdigest()
    h2 = hashlib.sha256(Path("data/raw/BTC_USDT_5m.parquet").read_bytes()).hexdigest()
    assert h1 == "9973a433d3526b344b3548b219f8a10155ee7e850a90d729826a6b1aa8f21fb0"
    assert h2 == "b2e3bc2543da6eb603984099c3a72bd8f85adf9de3f72dc0a76a193d742aae32"
    assert dashboard_tests is not None
