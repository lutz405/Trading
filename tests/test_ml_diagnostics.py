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
from tradingai.research import ml_diagnostics as md

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
FEATURES = ("close", "ret_1", "ema_20", "vol_rel", "atr_14")


def make_frame(n: int = 400, seed: int = 1) -> pd.DataFrame:
    close = 100.0 + 4.0 * np.sin(np.arange(n) / 6.0)
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close, "high": close + 0.4 + rng.uniform(0, 0.1, n),
        "low": close - 0.4 - rng.uniform(0, 0.1, n),
        "close": close, "volume": np.linspace(1.0, 2.0, n),
    })


def metrics(accuracy: float = 0.42) -> dict[str, Any]:
    return {
        "accuracy": accuracy, "balanced_accuracy": 0.34,
        "precision": 0.23, "recall": 0.34, "f1": 0.20,
        "roc_auc": 0.52, "pr_auc": 0.34, "brier": 0.21, "log_loss": 1.06,
        "ece": 0.02, "n_classes_present": 3, "classes_present": [0, 1, 2],
        "confusion_matrix": [[100, 0, 0], [50, 0, 0], [80, 0, 0]],
    }


def record(training_id: str, model: str, folds: bool = True) -> dict[str, Any]:
    content: dict[str, Any] = {
        "training_id": training_id,
        "dataset_sha256": "a" * 64,
        "n_rows": 400,
        "features": list(FEATURES),
        "target": {"kind": "direction", "horizon": 5, "vol_mult": 0.5,
                   "definition": "make_labels"},
        "config": {
            "dataset": "BTC_USDT_5m.parquet", "model": model,
            "feature_cols": list(FEATURES), "train_fraction": 0.5,
            "validation_fraction": 0.2, "gap": 5, "embargo": 5,
            "seed": 42, "walk_forward": folds, "train_window": 120,
            "test_window": 40, "step": 60,
        },
        "temporal": {
            "train_indices": list(range(150)), "validation_indices": list(range(150, 200)),
            "test_indices": list(range(200, 250)), "gap": 5, "embargo": 5,
            "label_purge_satisfied": True, "train_end_position": 200,
            "validation_start_position": 210, "validation_end_position": 260,
            "test_start_position": 270,
        },
        "metrics": {"train": metrics(), "validation": metrics(), "test": metrics(),
                    "calibrated_test": metrics()},
        "walk_forward": {
            "aggregate": {"accuracy": 0.39, "f1": 0.18},
            "folds": [
                {"window": i, "status": "ok", "metrics": metrics(0.4 + i * 0.01),
                 "train_label_end_position": 100 + i * 60, "test_start": 120 + i * 60,
                 "vol_mult": 0.5}
                for i in range(4)
            ],
        },
        "calibration": {"fitted": True, "persisted": True, "status": "OBSERVED",
                        "reason": "", "metadata": {"method": "isotonic"}},
        "evidence": [], "warnings": [], "limitations": [],
        "code_identity": {"source_hash": "b" * 64},
        "analyzer_identity": {"identity_hash": "c" * 64},
        "model_sha256": "d" * 64, "calibrator_sha256": "e" * 64,
    }
    return {"schema_version": 1, "content": content,
            "content_sha256": content_sha256(content),
            "created_at": "2026-01-01T00:00:00+00:00"}


def test_audit_detects_comparable_trainings() -> None:
    records = [record("TR-a", "baseline"), record("TR-b", "logistic"), record("TR-c", "random_forest")]
    audit = md.audit_experiment(records)
    assert audit["identical"] is True
    assert audit["n_trainings"] == 3
    assert set(audit["models"]) == {"baseline", "logistic", "random_forest"}


def test_audit_detects_non_comparable_trainings() -> None:
    other = record("TR-b", "logistic")
    other["content"]["temporal"]["test_indices"] = list(range(200, 240))
    other["content_sha256"] = content_sha256(other["content"])
    audit = md.audit_experiment([record("TR-a", "baseline"), other])
    assert audit["identical"] is False
    assert audit["differences"]["temporal"] is False


def test_target_distribution_and_persistence() -> None:
    frame = make_frame()
    target = md.analyze_target(frame, md.DiagnosticsConfig())
    assert target["status"] == md.OBSERVED
    assert set(target["class_shares"]) == {"0", "1", "2"}
    assert abs(sum(target["class_shares"].values()) - 1.0) < 1e-9
    assert target["n_labeled"] > 0
    assert target["windows"]
    assert target["class_change_rate"] >= 0


def test_target_labels_match_make_labels() -> None:
    from tradingai.ml.labels import make_labels

    frame = make_frame()
    labels = make_labels(frame, horizon=5, vol_mult=0.5).dropna()
    target = md.analyze_target(frame, md.DiagnosticsConfig())
    expected = {str(int(k)): int(v) for k, v in labels.value_counts().sort_index().items()}
    assert target["class_counts"] == expected


def test_feature_diagnostics_use_train_basis() -> None:
    frame = make_frame()
    from tradingai.ml.labels import make_labels

    labels = make_labels(frame, horizon=5, vol_mult=0.5)
    feat = md.analyze_features(frame, FEATURES, labels, md.DiagnosticsConfig(),
                               train_indices=list(range(150)))
    assert feat["basis"] == "train"
    assert feat["n_basis"] <= 150
    assert set(feat["distributions"]) == set(FEATURES)
    assert isinstance(feat["redundant_pairs"], list)
    assert "close" in feat["correlations"] and "ema_20" in feat["correlations"]
    assert all("no causalidad" in info["discriminative_power"]["note"]
               for info in feat["distributions"].values())


def test_feature_diagnostics_without_indices_never_uses_test_selection() -> None:
    frame = make_frame()
    from tradingai.ml.labels import make_labels

    labels = make_labels(frame, horizon=5, vol_mult=0.5)
    feat = md.analyze_features(frame, FEATURES, labels, md.DiagnosticsConfig())
    assert feat["basis"] in {"all_available"}
    assert "nunca test" in feat["note"]


def test_temporal_diagnostics_and_invalid_folds() -> None:
    records = [record("TR-a", "baseline")]
    records[0]["content"]["walk_forward"]["folds"][0]["status"] = "insufficient data"
    records[0]["content"]["walk_forward"]["folds"][0]["metrics"] = None
    temporal = md.analyze_temporal(records, md.DiagnosticsConfig())
    model = temporal["by_model"]["baseline"]
    assert model["n_folds"] == 4
    assert model["n_valid_folds"] == 3
    assert model["metrics"]["accuracy"]["n"] == 3
    assert model["status"] == md.OBSERVED


def test_temporal_diagnostics_insufficient_folds() -> None:
    other = record("TR-a", "baseline")
    other["content"]["walk_forward"]["folds"] = other["content"]["walk_forward"]["folds"][:2]
    temporal = md.analyze_temporal([other], md.DiagnosticsConfig())
    assert temporal["by_model"]["baseline"]["status"] == md.INSUFFICIENT_EVIDENCE


def test_regime_diagnostics_and_causality_note() -> None:
    frame = make_frame(600)
    from tradingai.ml.labels import make_labels

    labels = make_labels(frame, horizon=5, vol_mult=0.5)
    output = md.analyze_regimes(frame, labels, FEATURES, md.DiagnosticsConfig())
    assert output["status"] == md.OBSERVED
    assert set(output["by_regime"]) == set(md.REGIME_LABELS)
    assert "no se calculan métricas predictivas" in output["note"]
    for info in output["by_regime"].values():
        if info["status"] == md.OBSERVED:
            assert abs(sum(info["class_shares"].values()) - 1.0) < 1e-9


def test_regime_insufficient_evidence() -> None:
    frame = make_frame(80)
    from tradingai.ml.labels import make_labels

    labels = make_labels(frame, horizon=5, vol_mult=0.5)
    output = md.analyze_regimes(frame, labels, FEATURES,
                                md.DiagnosticsConfig(min_obs_for_regime=200))
    assert all(info["status"] == md.INSUFFICIENT_EVIDENCE
               for info in output["by_regime"].values())


def test_model_diagnostics_detect_dominant_prediction() -> None:
    records = [record("TR-a", "baseline")]
    models = md.analyze_models(records)["by_model"]["baseline"]
    assert models["dominant_prediction_share"] == 1.0
    assert models["status"] == md.OBSERVED


def test_hypotheses_are_falsifiable_and_proposed() -> None:
    frame = make_frame()
    records = [record("TR-a", "baseline"), record("TR-b", "logistic")]
    report = md.build_report(frame, records)
    assert report.hypotheses
    for hypothesis in report.hypotheses:
        assert hypothesis["status"] == md.PROPOSED
        assert hypothesis["falsification_condition"]
        assert hypothesis["proposed_experiment"]
        assert hypothesis["evidence"]
    assert any("desbalance" in h["title"] for h in report.hypotheses)


def test_report_reproducibility_and_no_mutation() -> None:
    frame = make_frame()
    records = [record("TR-a", "baseline")]
    snapshot = copy.deepcopy(records)
    first = md.build_report(frame, records)
    second = md.build_report(frame, records)
    assert first.to_dict() == second.to_dict()
    assert records == snapshot
    assert frame.equals(make_frame())


def test_persistence_integrity_corruption_and_non_finite(tmp_path: Path) -> None:
    report = md.build_report(make_frame(), [record("TR-a", "baseline")])
    store = md.DiagnosticsStore(tmp_path)
    path = store.save_report(report)
    with pytest.raises(md.DuplicateDiagnosticsError):
        store.save_report(report)
    payload = store.load_report(store.report_id(report))
    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_reports() == [store.report_id(report)]
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["dataset"] = "altered"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(md.CorruptDiagnosticsError):
        store.load_report(store.report_id(report))

    broken = md.build_report(make_frame(seed=2), [record("TR-b", "logistic")])
    broken.target_diagnostics["n_labeled"] = float("nan")
    with pytest.raises(ValueError):
        md.DiagnosticsStore(tmp_path / "other").save_report(broken)
    assert list((tmp_path / "other").glob("MD-*.json")) == []


def test_identity_is_reproducible() -> None:
    config = md.DiagnosticsConfig()
    assert md.diagnostics_identity(config) == md.diagnostics_identity(config)
    assert len(md.diagnostics_identity(config)["source_sha256"]) == 64


def test_dashboard_section_without_automatic_analysis(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("ML Diagnostics").run()
    assert not at.exception
    assert list((store / "ml_diagnostics").glob("MD-*.json")) == []
    for button in list(at.button):
        if button.label == "Diagnosticar entrenamientos persistidos":
            button.click().run()
            break
    assert any("no hay entrenamientos" in e.value for e in at.error)
    assert list((store / "ml_diagnostics").glob("MD-*.json")) == []
