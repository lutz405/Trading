import copy
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_ml_feature_candidate_training import chain, training_config

from tradingai.ml.calibration import Calibrator
from tradingai.research import ml_feature_candidate_preflight as pfp
from tradingai.research import ml_feature_candidate_training as fct
from tradingai.research import ml_training as mlt
from tradingai.research.ml_training import TargetSpec, TrainingConfig


def preflight(data: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    frame = kwargs.pop("df", data["clean"])
    config = kwargs.pop("config", training_config(data))
    params: dict[str, Any] = {
        "fc1_store": data["fc_store"], "fs1_store": data["fs_store"],
        "fb1_store": data["fb_store"], "pv1_store": data["pv_store"],
        "manifest": data["built"].manifest,
    }
    params.update(kwargs)
    return pfp.run_preflight(
        data["fc1"]["validation_id"], frame, config, **params,
    )


def test_valid_candidate_prepares_real_matrices(tmp_path: Path) -> None:
    data = chain(tmp_path)
    result = preflight(data)
    assert result["status"] in (pfp.READY_FOR_TRAINING, pfp.READY_WITH_WARNINGS)
    matrix = result["checks"]["matrix"]
    assert matrix["n_after_warmup"] > 0
    assert matrix["X_shape"][1] == len(data["fc1"]["features"])
    assert result["checks"]["partitions"]["checks"]["gap_embargo"]["status"] == "VERIFIED"


def test_missing_and_altered_fc1(tmp_path: Path) -> None:
    data = chain(tmp_path)
    from tradingai.research import ml_feature_candidate_validation as fcv

    with pytest.raises(fcv.CandidateValidationError):
        pfp.run_preflight(
            "PF1-missing", data["clean"], training_config(data),
            fc1_store=data["fc_store"], fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest,
        )
    altered = copy.deepcopy(data["fc1"])
    altered["result_sha256"] = "b" * 64
    store = fct.fc1_store = None
    from tradingai.research import ml_feature_candidate_validation as fcv
    bad_store = fcv.FeatureCandidateValidationStore(tmp_path / "badfc")
    bad_store.save(altered)
    with pytest.raises(fct.CandidateTrainingError):
        pfp.run_preflight(
            altered["validation_id"], data["clean"], training_config(data),
            fc1_store=bad_store, fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest,
        )
    assert store is None


def test_non_enabled_statuses(tmp_path: Path) -> None:
    from tradingai.research import ml_feature_candidate_validation as fcv

    data = chain(tmp_path)
    for status in (fcv.VALIDATED_WITH_WARNINGS, fcv.INVALID, fcv.NOT_VERIFIABLE):
        altered = copy.deepcopy(data["fc1"])
        altered["status"] = status
        altered["result_sha256"] = fct.content_sha256({
            key: value for key, value in altered.items() if key != "result_sha256"
        })
        store = fcv.FeatureCandidateValidationStore(tmp_path / f"fc_{status}")
        store.save(altered)
        with pytest.raises(fct.CandidateNotEligibleError):
            pfp.run_preflight(
                altered["validation_id"], data["clean"], training_config(data),
                fc1_store=store, fs1_store=data["fs_store"],
                fb1_store=data["fb_store"], pv1_store=data["pv_store"],
                manifest=data["built"].manifest,
            )


def test_fb1_pv1_not_verified(tmp_path: Path) -> None:
    from tradingai.research import ml_feature_selection_evidence as fbe

    data = chain(tmp_path)
    bad = dict(data["fb1"], status="NOT_VERIFIABLE")
    bad["result_sha256"] = fct.content_sha256({
        key: value for key, value in bad.items() if key != "result_sha256"
    })
    store = fbe.FeatureSelectionEvidenceStore(tmp_path / "badfb")
    store.save(bad)
    with pytest.raises(fct.CandidateNotEligibleError):
        pfp.run_preflight(
            data["fc1"]["validation_id"], data["clean"], training_config(data),
            fc1_store=data["fc_store"], fs1_store=data["fs_store"],
            fb1_store=store, pv1_store=data["pv_store"],
            manifest=data["built"].manifest,
        )


def test_dataset_and_manifest_incompatible(tmp_path: Path) -> None:
    data = chain(tmp_path)
    with pytest.raises(fct.CandidateTrainingError):
        pfp.run_preflight(
            data["fc1"]["validation_id"], data["clean"].iloc[::-1].reset_index(drop=True),
            training_config(data), fc1_store=data["fc_store"], fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest,
        )
    other = copy.replace(data["built"].manifest, manifest_hash="c" * 64)
    with pytest.raises(fct.CandidateTrainingError):
        pfp.run_preflight(
            data["fc1"]["validation_id"], data["clean"], training_config(data),
            fc1_store=data["fc_store"], fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=other,
        )


def test_missing_columns_and_wrong_order(tmp_path: Path) -> None:
    data = chain(tmp_path)
    with pytest.raises(fct.CandidateTrainingError):
        pfp.run_preflight(
            data["fc1"]["validation_id"], data["clean"].drop(columns=["close"]),
            training_config(data), fc1_store=data["fc_store"], fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest,
        )
    config = TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        feature_cols=tuple(reversed(data["fc1"]["features"])),
        feature_candidate_id=data["fc1"]["validation_id"],
    )
    with pytest.raises(fct.CandidateTrainingError):
        pfp.run_preflight(
            data["fc1"]["validation_id"], data["clean"], config,
            fc1_store=data["fc_store"], fs1_store=data["fs_store"],
            fb1_store=data["fb_store"], pv1_store=data["pv_store"],
            manifest=data["built"].manifest,
        )


def test_warmup_nan_and_joint_coverage(tmp_path: Path) -> None:
    data = chain(tmp_path)
    result = preflight(data)
    matrix = result["checks"]["matrix"]
    assert matrix["n_after_warmup"] <= matrix["n_original_rows"]
    assert matrix["n_inf"] == 0
    assert 0.0 <= matrix["joint_coverage"] <= 1.0
    assert matrix["feature_order_exact"] is True


def test_partitions_and_temporal_contract(tmp_path: Path) -> None:
    data = chain(tmp_path)
    result = preflight(data)
    partitions = result["checks"]["partitions"]
    assert partitions["checks"]["chronological"]["status"] == "VERIFIED"
    assert partitions["checks"]["purge"]["status"] == "VERIFIED"
    assert set(partitions["bounds"]) == {"train", "validation", "test"}
    contract = result["checks"]["temporal_contract"]
    assert contract["status"] in ("VALIDATED", "NOT_VERIFIABLE")


def test_open_close_and_no_leakage(tmp_path: Path) -> None:
    data = chain(tmp_path)
    close = preflight(data, decision_instant="CLOSE")
    open_result = preflight(data, decision_instant="OPEN")
    assert close["checks"]["temporal_contract"]["status"] != "NOT_VERIFIABLE"
    assert open_result["checks"]["temporal_contract"]["status"] == "VALIDATED"
    assert open_result["decision_instant"] == "OPEN"
    assert open_result["checks"]["alignment"]["labels_shifted"] is False
    assert open_result["checks"]["alignment"]["n_shifted"] > 0


def test_insufficient_evidence(tmp_path: Path) -> None:
    data = chain(tmp_path)
    with pytest.raises(fct.CandidateTrainingError, match="dataset"):
        preflight(data, df=data["clean"].head(40))
    criteria = {"min_training_rows": 10_000, "min_partition_rows": 10_000}
    result = preflight(data, criteria=criteria)
    assert result["status"] in (
        pfp.READY_WITH_WARNINGS, pfp.NOT_VERIFIABLE, pfp.INSUFFICIENT_EVIDENCE
    )
    assert result["checks"]["matrix"]["warnings"]


def test_determinism_and_persistence(tmp_path: Path) -> None:
    data = chain(tmp_path)
    first = preflight(data)
    second = preflight(data)
    assert first["preflight_id"] == second["preflight_id"]
    assert first["result_sha256"] == second["result_sha256"]
    rest = {key: value for key, value in first.items() if key != "result_sha256"}
    assert first["result_sha256"] == pfp.content_sha256(rest)
    store = pfp.FeatureCandidatePreflightStore(tmp_path / "pf1")
    store.save(first)
    assert store.list_records() == [first["preflight_id"]]
    with pytest.raises(pfp.DuplicatePreflightError):
        store.save(first)


def test_historical_pipeline_compatibility(tmp_path: Path) -> None:
    from test_ml_feature_engineering import make_frame

    frame = make_frame(120)
    config = TrainingConfig(dataset="synthetic", feature_cols=("close", "ret_1"))
    X, y, metadata = mlt.build_supervised(frame, config)
    partition = mlt.temporal_partition(
        np.asarray(metadata["positions"]), np.arange(len(X)), len(frame), config
    )
    assert len(X) == len(y)
    assert {"train_indices", "validation_indices", "test_indices"} <= set(partition)


def test_no_fit_predict_or_calibration(tmp_path: Path, monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("fit/predict must not run in preflight")

    for method in ("fit", "predict", "predict_proba"):
        monkeypatch.setattr(LogisticRegression, method, forbidden)
    monkeypatch.setattr(Calibrator, "fit", forbidden)
    monkeypatch.setattr(Calibrator, "transform", forbidden)
    monkeypatch.setattr(mlt, "_train_internal", forbidden)
    data = chain(tmp_path)
    result = preflight(data)
    assert result["preflight_id"].startswith("PF1-")


def test_input_artifacts_not_mutated(tmp_path: Path) -> None:
    data = chain(tmp_path)
    fc1_snapshot = copy.deepcopy(data["fc1"])
    frame_snapshot = data["clean"].copy()
    preflight(data)
    assert data["fc1"] == fc1_snapshot
    assert data["clean"].equals(frame_snapshot)


def test_identity_is_stable() -> None:
    identity = pfp.preflight_identity()
    assert identity == pfp.preflight_identity()
    assert "predict" in identity["forbidden_operations"]
