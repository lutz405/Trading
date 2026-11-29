import copy
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_ml_feature_candidate_validation import context
from test_ml_feature_engineering import make_frame

from tradingai.research import ml_feature_candidate_training as fct
from tradingai.research import ml_feature_candidate_validation as fcv
from tradingai.research import ml_feature_selection as fs
from tradingai.research import ml_feature_selection_evidence as fbe
from tradingai.research import ml_partition_evidence_verification as pve
from tradingai.research import ml_training as mlt
from tradingai.research.ml_training import TargetSpec, TrainingConfig


def chain(tmp_path: Path) -> dict[str, Any]:
    ctx = context()
    clean = ctx["clean"]
    real_hash = mlt.dataset_sha256(clean)
    ctx["diagnostics"]["dataset_hash"] = real_hash
    ctx["selection"]["dataset_hash"] = real_hash
    ctx["selection"]["result_sha256"] = fbe.content_sha256({
        key: value for key, value in ctx["selection"].items()
        if key != "result_sha256"
    })
    config = pve.PartitionConfiguration(
        n_rows=len(clean), train_fraction=0.5, validation_fraction=0.2,
        horizon=5, gap=5, embargo=5,
    )
    positions = tuple(int(value) for value in np.arange(len(clean)))
    source = pve.SourcePositions(positions, positions)
    partition = mlt.temporal_partition(
        np.asarray(positions), np.asarray(positions), len(clean),
        config.to_training_config(),
    )
    legacy = fbe.partition_evidence_from_component(
        partition, timestamps=clean["timestamp"].tolist(),
        dataset_hash=mlt.dataset_sha256(clean),
    )
    pv_result = pve.verify_partition_evidence(
        ctx["evidence"], df=clean, config=config, source=source
    )
    pv_store = pve.PartitionVerificationStore(tmp_path / "pv1")
    pv_store.save(dict(pv_result, dataset_hash=mlt.dataset_sha256(clean)))
    pv_content = pv_store.load(pv_store.list_records()[0])["content"]

    fs_store = fs.FeatureSelectionStore(tmp_path / "fs1")
    fs_store.save(ctx["selection"])
    dataset_identity = fbe.build_dataset_identity(
        clean, source_id="synthetic", manifest=ctx["built"].manifest
    )
    binding = fbe.build_binding(
        selection=ctx["selection"], dataset=dataset_identity, evidence=legacy,
        diagnostics=ctx["diagnostics"], manifest=ctx["built"].manifest,
        built=ctx["built"], declared_partition="train",
        partition_verification=pv_content, require_partition_reconstruction=True,
    )
    fb_store = fbe.FeatureSelectionEvidenceStore(tmp_path / "fb1")
    fb_store.save(binding)
    fb_content = fb_store.load(fb_store.list_records()[0])["content"]

    fc1 = fcv.validate_candidate(
        ctx["candidate"], built=ctx["built"], diagnostics=ctx["diagnostics"],
        selection=ctx["selection"], binding=fb_content,
        partition_verification=pv_content, dataset_hash=real_hash, horizon=5,
        training_end=legacy.train_end_timestamp,
    )
    # Synthetic fixture: promote to the only status the resolver enables.
    fc1["status"] = fcv.VALIDATED
    fc1["result_sha256"] = fct.content_sha256({
        key: value for key, value in fc1.items() if key != "result_sha256"
    })
    fc_store = fcv.FeatureCandidateValidationStore(tmp_path / "fc1")
    fc_store.save(fc1)
    return {
        **ctx, "fc_store": fc_store, "fs_store": fs_store,
        "fb_store": fb_store, "pv_store": pv_store,
        "fc1": fc1, "fb1": fb_content, "pv1": pv_content,
        "fs1": ctx["selection"], "legacy": legacy, "dataset_hash": real_hash,
    }


def resolve(data: dict[str, Any], **kwargs: Any) -> Any:
    params: dict[str, Any] = {
        "fc1_store": data["fc_store"], "fs1_store": data["fs_store"],
        "fb1_store": data["fb_store"], "pv1_store": data["pv_store"],
        "manifest": data["built"].manifest, "dataset_hash": data["dataset_hash"],
    }
    params.update(kwargs)
    return fct.resolve_validated_candidate(data["fc1"]["validation_id"], **params)


def training_config(data: dict[str, Any], *, features: tuple[str, ...] | None = None) -> TrainingConfig:
    return TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        model="logistic", feature_cols=features or tuple(data["fc1"]["features"]),
        feature_profile="baseline_r1",
        feature_candidate_id=data["fc1"]["validation_id"],
    )


def test_correct_resolution(tmp_path: Path) -> None:
    data = chain(tmp_path)
    provenance = resolve(data)
    assert provenance.feature_candidate_id == data["fc1"]["validation_id"]
    assert provenance.features == tuple(sorted(data["fc1"]["features"]))
    assert provenance.feature_manifest_hash == data["built"].manifest.manifest_hash
    assert provenance.fb1_id == data["fb1"]["binding_id"]
    assert provenance.pv1_id == data["pv1"]["verification_id"]
    assert provenance.to_dict()["features"] == list(provenance.features)


def test_wrong_fc1_hash_and_missing_candidate(tmp_path: Path) -> None:
    data = chain(tmp_path)
    with pytest.raises(fcv.CandidateValidationError):
        fct.resolve_validated_candidate(
            "FC1-missing", fc1_store=data["fc_store"], fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest, dataset_hash=data["dataset_hash"],
        )
    altered = copy.deepcopy(data["fc1"])
    altered["result_sha256"] = "b" * 64
    store = fcv.FeatureCandidateValidationStore(tmp_path / "fc1_bad")
    store.save(altered)
    with pytest.raises(fct.CandidateTrainingError, match="hash mismatch"):
        fct.resolve_validated_candidate(
            altered["validation_id"], fc1_store=store, fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest, dataset_hash=data["dataset_hash"],
        )


def test_non_validated_statuses_are_rejected(tmp_path: Path) -> None:
    data = chain(tmp_path)
    for status in (
        fcv.VALIDATED_WITH_WARNINGS, fcv.INVALID, fcv.NOT_VERIFIABLE,
        fcv.INSUFFICIENT_EVIDENCE,
    ):
        altered = copy.deepcopy(data["fc1"])
        altered["status"] = status
        altered["result_sha256"] = fct.content_sha256({
            key: value for key, value in altered.items() if key != "result_sha256"
        })
        store = fcv.FeatureCandidateValidationStore(tmp_path / f"fc1_{status}")
        store.save(altered)
        with pytest.raises(fct.CandidateNotEligibleError):
            fct.resolve_validated_candidate(
                altered["validation_id"], fc1_store=store, fs1_store=data["fs_store"],
                fb1_store=data["fb_store"], pv1_store=data["pv_store"],
                manifest=data["built"].manifest, dataset_hash="d" * 64,
            )


def test_fb1_and_pv1_required_and_verified(tmp_path: Path) -> None:
    data = chain(tmp_path)
    bad_binding = dict(data["fb1"], status="NOT_VERIFIABLE")
    bad_binding["result_sha256"] = fct.content_sha256({
        key: value for key, value in bad_binding.items() if key != "result_sha256"
    })
    bad_store = fbe.FeatureSelectionEvidenceStore(tmp_path / "fb1_bad")
    bad_store.save(bad_binding)
    with pytest.raises(fct.CandidateNotEligibleError):
        fct.resolve_validated_candidate(
            data["fc1"]["validation_id"], fc1_store=data["fc_store"],
            fs1_store=data["fs_store"], fb1_store=bad_store,
            pv1_store=data["pv_store"], manifest=data["built"].manifest,
            dataset_hash=data["dataset_hash"],
        )
    with pytest.raises(pve.PartitionVerificationError):
        fct.resolve_validated_candidate(
            data["fc1"]["validation_id"], fc1_store=data["fc_store"],
            fs1_store=data["fs_store"], fb1_store=data["fb_store"],
            pv1_store=pve.PartitionVerificationStore(tmp_path / "empty_pv"),
            manifest=data["built"].manifest, dataset_hash=data["dataset_hash"],
        )


def test_dataset_and_manifest_mismatch(tmp_path: Path) -> None:
    data = chain(tmp_path)
    with pytest.raises(fct.CandidateTrainingError, match="dataset"):
        resolve(data, dataset_hash="e" * 64)
    other = copy.replace(data["built"].manifest, manifest_hash="f" * 64)
    with pytest.raises(fct.CandidateTrainingError, match="manifest"):
        resolve(data, manifest=other)


def test_unknown_duplicate_and_external_override(tmp_path: Path) -> None:
    data = chain(tmp_path)
    altered = copy.deepcopy(data["fc1"])
    altered["features"] = sorted(data["fc1"]["features"] + ["unknown"])
    store = fcv.FeatureCandidateValidationStore(tmp_path / "fc1_unknown")
    store.save(altered)
    with pytest.raises(fct.CandidateTrainingError):
        fct.resolve_validated_candidate(
            altered["validation_id"], fc1_store=store, fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest, dataset_hash=data["dataset_hash"],
        )
    provenance = resolve(data)
    with pytest.raises(fct.CandidateTrainingError, match="override"):
        fct.candidate_training_config(training_config(data, features=("close",)), provenance)


def test_candidate_config_binds_features(tmp_path: Path) -> None:
    data = chain(tmp_path)
    provenance = resolve(data)
    config = fct.candidate_training_config(training_config(data), provenance)
    assert tuple(config.feature_cols) == provenance.features
    assert config.feature_candidate_id == provenance.feature_candidate_id
    assert config.to_dict()["feature_candidate_id"] == provenance.feature_candidate_id


def test_training_propagates_identity_without_real_fit(tmp_path: Path, monkeypatch: Any) -> None:
    data = chain(tmp_path)
    provenance = resolve(data)
    captured: dict[str, Any] = {}

    def fake_internal(df, config, **kwargs):
        captured.update(kwargs)
        report = mlt.TrainingReport(
            training_id="TR-test", config=config.to_dict(), dataset_sha256="d" * 64,
            n_rows=len(df), features=tuple(config.feature_cols), target={},
            temporal={}, metrics={}, walk_forward={}, calibration={}, evidence=(),
            warnings=(), limitations=(), code_identity={},
            feature_candidate=kwargs.get("feature_candidate"),
        )
        return report, object(), None, {"predictions": []}, {"predictions": []}

    monkeypatch.setattr(mlt, "_train_internal", fake_internal)
    report, _artifact, _ledger, _r3 = mlt.train_with_validated_candidate(
        data["clean"], training_config(data), candidate=provenance.to_dict()
    )
    assert captured["feature_candidate"]["feature_candidate_id"] == provenance.feature_candidate_id
    assert report.to_dict()["feature_candidate"]["features"] == list(provenance.features)


def test_missing_columns_are_rejected(tmp_path: Path) -> None:
    data = chain(tmp_path)
    provenance = resolve(data)
    config = training_config(data)
    with pytest.raises(ValueError):
        mlt.train_with_validated_candidate(
            data["clean"].drop(columns=["close"]), config,
            candidate=provenance.to_dict(),
        )


def test_r3_and_provenance_carry_candidate(tmp_path: Path) -> None:
    data = chain(tmp_path)
    from tradingai.ml.prediction_capture_r3 import capture_predictions

    rows = capture_predictions(
        experiment_id=None, training_id="TR-x", model_id="MD-x",
        dataset_hash="d" * 64, code_identity_hash="c" * 64,
        target_hash="t" * 64, feature_hash="f" * 64,
        timestamps=["2024-01-01T00:00:00+00:00"], observation_indices=[0],
        partition="test", fold_id=None, true_labels=[0], predicted_labels=[0],
        base_probabilities=[[1.0, 0.0, 0.0]], classes=(0, 1, 2),
        feature_candidate_id="FC1-x", feature_candidate_hash="a" * 64,
    )
    assert rows[0]["feature_candidate_id"] == "FC1-x"
    assert rows[0]["feature_candidate_hash"] == "a" * 64
    identity = data["built"].manifest
    from sklearn.linear_model import LogisticRegression

    from tradingai.research.ml_model_provenance import build_model_identity

    model = LogisticRegression().fit(np.array([[0], [1]]), np.array([0, 1]))
    model_identity = build_model_identity(
        model, training_id="TR-x", dataset_hash="d" * 64,
        feature_hash=identity.manifest_hash, target_hash="t" * 64,
        code_identity_hash="c" * 64, training_partition="train",
        training_window={}, feature_candidate={"feature_candidate_id": "FC1-x"},
    )
    assert model_identity.to_dict()["feature_candidate"]["feature_candidate_id"] == "FC1-x"


def test_historical_defaults_unchanged(tmp_path: Path) -> None:
    config = TrainingConfig(
        dataset="synthetic", feature_cols=("close",), feature_profile=None
    )
    assert "feature_candidate_id" not in config.to_dict()
    assert "feature_profile" not in config.to_dict()
    report = mlt.TrainingReport(
        training_id="TR-x", config=config.to_dict(), dataset_sha256="d" * 64,
        n_rows=1, features=("close",), target={}, temporal={}, metrics={},
        walk_forward={}, calibration={}, evidence=(), warnings=(), limitations=(),
        code_identity={},
    )
    assert "feature_candidate" not in report.to_dict()


def test_pipeline_behaviour_identical_when_disabled(tmp_path: Path) -> None:
    frame = make_frame(120)
    config = TrainingConfig(dataset="synthetic", feature_cols=("close", "ret_1"))
    hashes = mlt.derivation_hashes(config)
    assert hashes["feature_config_hash"] == mlt.content_sha256(["close", "ret_1"])
    X, y, _ = mlt.build_supervised(frame, config)
    assert len(X) == len(y)


def test_prior_artifacts_not_mutated(tmp_path: Path) -> None:
    data = chain(tmp_path)
    snapshot = copy.deepcopy(data["fc1"])
    resolve(data)
    assert data["fc1"] == snapshot
    assert data["fc_store"].list_records() == [data["fc1"]["validation_id"]]


def test_identity_is_stable() -> None:
    assert fct.candidate_identity() == fct.candidate_identity()


def test_no_training_or_prediction(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training or prediction must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    assert fct.candidate_identity()["fail_closed"] is True
