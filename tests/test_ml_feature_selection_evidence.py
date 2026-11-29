import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_ml_feature_engineering import make_frame

from tradingai.dashboard import service
from tradingai.ml.prediction_capture_r3 import PredictionCaptureStoreR3
from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_selection as fs
from tradingai.research import ml_feature_selection_evidence as fbe
from tradingai.research import ml_training as mlt
from tradingai.research.ml_training import TargetSpec, TrainingConfig


def context(profile: str = "baseline_r1", n: int = 260) -> dict[str, Any]:
    frame = make_frame(n)
    clean = mlt.validate_ohlcv(frame)
    config = TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        feature_cols=("close",), train_fraction=0.5, validation_fraction=0.2,
    )
    partition = mlt.temporal_partition(
        np.arange(len(clean)), np.arange(len(clean)), len(clean), config
    )
    evidence = fbe.partition_evidence_from_component(
        partition, timestamps=clean["timestamp"].tolist(),
        dataset_hash=mlt.dataset_sha256(clean),
    )
    train = clean.iloc[list(evidence.train_positions)].reset_index(drop=True)
    built = fe.build_profile_frame(train, profile)
    dataset = fbe.build_dataset_identity(clean, source_id="synthetic", manifest=built.manifest)
    diagnostics = fd.build_diagnostics(built, dataset_hash=dataset.dataset_hash)
    selection = fs.build_selection(
        built, diagnostics,
        evidence=fs.SelectionEvidence(
            partition="train", train_end_position=evidence.train_end_position,
            train_end_timestamp=evidence.train_end_timestamp,
            n_observations=evidence.n_observations, source="synthetic",
        ),
        dataset_hash=dataset.dataset_hash,
    )
    return {
        "dataset": dataset, "evidence": evidence, "built": built,
        "diagnostics": diagnostics, "selection": selection,
    }


def binding_of(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "selection": ctx["selection"], "dataset": ctx["dataset"],
        "evidence": ctx["evidence"], "diagnostics": ctx["diagnostics"],
        "manifest": ctx["built"].manifest, "built": ctx["built"],
        "declared_partition": "train",
    }
    params.update(kwargs)
    return fbe.build_binding(**params)


def test_verified_binding() -> None:
    result = binding_of(context())
    assert result["status"] == fbe.VERIFIED
    assert result["partition_id"].startswith("PT-")
    assert all(item["status"] == fbe.VERIFIED for item in result["checks"].values())


def test_wrong_dataset_hash_is_invalid() -> None:
    ctx = context()
    altered = replace(ctx["dataset"], dataset_hash="b" * 64)
    result = binding_of(ctx, dataset=altered)
    assert result["status"] == fbe.INVALID
    assert result["checks"]["dataset_identity"]["status"] == fbe.INVALID


def test_declared_train_without_real_evidence_is_not_verifiable() -> None:
    ctx = context()
    result = fbe.build_binding(
        selection=ctx["selection"], dataset=None, evidence=None,
        diagnostics=None, manifest=None, built=None, declared_partition="train",
    )
    assert result["status"] == fbe.NOT_VERIFIABLE
    assert "partition_provenance" in result["checks"]


def test_validation_or_test_evidence_is_invalid() -> None:
    ctx = context()
    for partition in ("validation", "test"):
        result = binding_of(ctx, declared_partition=partition)
        assert result["status"] == fbe.INVALID
        assert result["checks"]["partition_provenance"]["status"] == fbe.INVALID


def test_inconsistent_temporal_boundaries() -> None:
    ctx = context()
    selection = copy.deepcopy(ctx["selection"])
    selection["selection_period"]["end"] = "2020-01-01T00:00:00+00:00"
    result = binding_of(ctx, selection=selection)
    assert result["checks"]["temporal_boundary"]["status"] == fbe.INVALID


def test_diagnostics_with_different_dataset() -> None:
    ctx = context()
    diagnostics = dict(ctx["diagnostics"])
    diagnostics["dataset_hash"] = "c" * 64
    result = binding_of(ctx, diagnostics=diagnostics)
    assert result["checks"]["dataset_identity"]["status"] == fbe.INVALID


def test_diagnostics_with_different_manifest_hash() -> None:
    ctx = context()
    diagnostics = dict(ctx["diagnostics"])
    diagnostics["feature_manifest_hash"] = "d" * 64
    result = binding_of(ctx, diagnostics=diagnostics)
    assert result["checks"]["diagnostics_scope"]["status"] == fbe.INVALID


def test_selection_altered_after_generation() -> None:
    ctx = context()
    selection = copy.deepcopy(ctx["selection"])
    selection["profile_id"] = "altered"
    result = binding_of(ctx, selection=selection)
    assert result["checks"]["selection_integrity"]["status"] == fbe.INVALID


def test_incomplete_evidence_is_not_verifiable() -> None:
    ctx = context()
    result = fbe.build_binding(
        selection=ctx["selection"], dataset=ctx["dataset"], evidence=None,
        diagnostics=ctx["diagnostics"], manifest=ctx["built"].manifest,
        built=ctx["built"], declared_partition="train",
    )
    assert result["status"] == fbe.NOT_VERIFIABLE
    assert result["reasons"]


def test_hash_integrity() -> None:
    result = binding_of(context())
    rest = {key: value for key, value in result.items() if key != "result_sha256"}
    assert result["result_sha256"] == fbe.content_sha256(rest)


def test_persistence_without_overwrite(tmp_path: Path) -> None:
    result = binding_of(context())
    store = fbe.FeatureSelectionEvidenceStore(tmp_path)
    path = store.save(result)
    assert store.list_records() == [result["binding_id"]]
    with pytest.raises(fbe.DuplicateBindingError):
        store.save(result)
    assert not list(tmp_path.glob(".tmp_fb1_*"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["content_sha256"] == fbe.content_sha256(payload["content"])
    payload["content"]["status"] = "ALTERED"
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(fbe.CorruptBindingError):
        store.load(result["binding_id"])


def test_legacy_fs1_selections_are_readable(tmp_path: Path) -> None:
    ctx = context()
    fs.FeatureSelectionStore(tmp_path / "feature_selection").save(ctx["selection"])
    view = service.feature_selection_evidence_view(None, root=tmp_path)
    assert view["legacy_selections"]
    assert all(item["status"] == fbe.NOT_VERIFIABLE for item in view["legacy_selections"])
    assert list((tmp_path / "feature_selection_evidence").glob("FB1-*.json")) == []


def test_no_training_or_prediction(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training or prediction must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    result = binding_of(context())
    assert result["status"] == fbe.VERIFIED


def test_prior_artifacts_are_not_mutated() -> None:
    ctx = context()
    selection_snapshot = copy.deepcopy(ctx["selection"])
    diagnostics_snapshot = copy.deepcopy(ctx["diagnostics"])
    manifest_hash = ctx["built"].manifest.manifest_hash
    binding_of(ctx)
    assert ctx["selection"] == selection_snapshot
    assert ctx["diagnostics"] == diagnostics_snapshot
    assert ctx["built"].manifest.manifest_hash == manifest_hash


def test_identity_is_stable() -> None:
    identity = fbe.feature_selection_evidence_identity()
    assert identity == fbe.feature_selection_evidence_identity()
    assert identity["partition_component"].endswith("temporal_partition")


def test_historical_artifacts_untouched(tmp_path: Path) -> None:
    ctx = context()
    capture_dir = tmp_path / "prediction_capture_r3"
    path = PredictionCaptureStoreR3(capture_dir).save({
        "training_id": "TR-x", "dataset_hash": "d" * 64,
        "predictions": [],
    })
    before = path.read_bytes()
    binding_of(ctx)
    assert path.read_bytes() == before
