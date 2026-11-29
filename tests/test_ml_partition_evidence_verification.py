import copy
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_ml_feature_engineering import make_frame

from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_selection as fs
from tradingai.research import ml_feature_selection_evidence as fbe
from tradingai.research import ml_partition_evidence_verification as pve
from tradingai.research import ml_training as mlt


def context(n: int = 260, seed: int = 7) -> dict[str, Any]:
    frame = make_frame(n, seed)
    clean = mlt.validate_ohlcv(frame)
    config = pve.PartitionConfiguration(
        n_rows=len(clean), train_fraction=0.5, validation_fraction=0.2,
        horizon=5, gap=5, embargo=5,
    )
    positions = tuple(int(value) for value in np.arange(len(clean)))
    source = pve.SourcePositions(positions, positions)
    evidence = pve.build_partition_evidence(df=clean, config=config, source=source)
    return {
        "frame": frame, "clean": clean, "config": config, "source": source,
        "evidence": evidence,
    }


def verify(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    params = {
        "evidence": kwargs.get("evidence", ctx["evidence"]),
        "df": kwargs.get("df", ctx["clean"]),
        "config": kwargs.get("config", ctx["config"]),
        "source": kwargs.get("source", ctx["source"]),
    }
    return pve.verify_partition_evidence(**params)


def altered_evidence(ctx: dict[str, Any], **changes: Any) -> dict[str, Any]:
    values = ctx["evidence"].to_dict()
    values.update(changes)
    return values


def test_exact_reconstruction() -> None:
    result = verify(context())
    assert result["status"] == pve.VERIFIED
    assert all(item["status"] == pve.VERIFIED for item in result["checks"].values())


def test_train_positions_altered() -> None:
    ctx = context()
    values = altered_evidence(ctx)
    values["train_positions"] = values["train_positions"][:-1]
    result = verify(ctx, evidence=values)
    assert result["status"] == pve.INVALID
    assert result["checks"]["train_positions"]["status"] == pve.INVALID


def test_validation_and_test_positions_altered() -> None:
    ctx = context()
    for key in ("validation_positions", "test_positions"):
        values = altered_evidence(ctx)
        values[key] = list(reversed(values[key]))
        result = verify(ctx, evidence=values)
        assert result["status"] == pve.INVALID
        assert result["checks"][key]["status"] == pve.INVALID


def test_different_dataset() -> None:
    ctx = context()
    other = mlt.validate_ohlcv(make_frame(260, 99))
    result = verify(ctx, df=other)
    assert result["status"] == pve.INVALID
    assert result["checks"]["dataset_identity"]["status"] == pve.INVALID


def test_source_positions_and_ordinals_differ() -> None:
    ctx = context()
    shifted = pve.SourcePositions(
        tuple(int(value) + 1 for value in ctx["source"].positions),
        ctx["source"].ordinals,
    )
    assert verify(ctx, source=shifted)["status"] in (pve.INVALID, pve.NOT_VERIFIABLE)
    swapped = pve.SourcePositions(
        ctx["source"].positions, tuple(reversed(ctx["source"].ordinals))
    )
    result = verify(ctx, source=swapped)
    assert result["status"] == pve.INVALID


def test_horizon_gap_purge_and_embargo_differences() -> None:
    ctx = context()
    for field, value in (("gap", 6), ("embargo", 6)):
        config = replace(ctx["config"], **{field: value})
        result = verify(ctx, config=config)
        assert result["status"] == pve.INVALID
    horizon_config = replace(ctx["config"], horizon=8, gap=8)
    assert verify(ctx, config=horizon_config)["status"] == pve.INVALID
    # Purge is horizon-driven inside temporal_partition.
    purge_config = replace(ctx["config"], horizon=8, gap=8)
    assert verify(ctx, config=purge_config)["status"] == pve.INVALID


def test_temporal_boundaries_and_timestamps_altered() -> None:
    ctx = context()
    values = altered_evidence(ctx, train_end_position=999)
    result = verify(ctx, evidence=values)
    assert result["checks"]["temporal_boundaries"]["status"] == pve.INVALID
    values = altered_evidence(ctx, train_end_timestamp="2000-01-01T00:00:00+00:00")
    result = verify(ctx, evidence=values)
    assert result["checks"]["timestamps"]["status"] == pve.INVALID


def test_incomplete_and_missing_evidence() -> None:
    ctx = context()
    values = ctx["evidence"].to_dict()
    values.pop("test_positions")
    assert verify(ctx, evidence=values)["status"] == pve.INSUFFICIENT_EVIDENCE
    assert pve.verify_partition_evidence(
        None, df=ctx["clean"], config=ctx["config"], source=ctx["source"]
    )["status"] == pve.NOT_VERIFIABLE
    assert pve.verify_partition_evidence(
        ctx["evidence"], df=None, config=None, source=None
    )["status"] == pve.NOT_VERIFIABLE


def test_determinism(tmp_path: Path) -> None:
    first = context()
    second = context()
    assert first["evidence"].evidence_id == second["evidence"].evidence_id
    assert first["evidence"].evidence_sha256 == second["evidence"].evidence_sha256
    assert verify(first) == verify(second)
    store = pve.PartitionVerificationStore(tmp_path)
    payload = dict(verify(first))
    payload["evidence_sha256"] = first["evidence"].evidence_sha256
    path = store.save(payload)
    assert store.list_records() == [path.stem]
    with pytest.raises(pve.DuplicateVerificationError):
        store.save(payload)


def test_previous_api_remains_compatible() -> None:
    ctx = context()
    partition = mlt.temporal_partition(
        np.asarray(ctx["source"].positions), np.asarray(ctx["source"].ordinals),
        ctx["config"].n_rows, ctx["config"].to_training_config(),
    )
    direct = mlt.temporal_partition(
        np.arange(ctx["config"].n_rows), np.arange(ctx["config"].n_rows),
        ctx["config"].n_rows, ctx["config"].to_training_config(),
    )
    assert partition == direct
    legacy = fbe.partition_evidence_from_component(
        partition, timestamps=ctx["clean"]["timestamp"].tolist(),
        dataset_hash=mlt.dataset_sha256(ctx["clean"]),
    )
    assert legacy.partition_id.startswith("PT-")


def _binding_context(ctx: dict[str, Any]) -> dict[str, Any]:
    partition = mlt.temporal_partition(
        np.asarray(ctx["source"].positions), np.asarray(ctx["source"].ordinals),
        ctx["config"].n_rows, ctx["config"].to_training_config(),
    )
    legacy = fbe.partition_evidence_from_component(
        partition, timestamps=ctx["clean"]["timestamp"].tolist(),
        dataset_hash=mlt.dataset_sha256(ctx["clean"]),
    )
    train = ctx["clean"].iloc[list(legacy.train_positions)].reset_index(drop=True)
    built = fe.build_profile_frame(train, "baseline_r1")
    dataset = fbe.build_dataset_identity(
        ctx["clean"], source_id="synthetic", manifest=built.manifest
    )
    diagnostics = fd.build_diagnostics(built, dataset_hash=dataset.dataset_hash)
    selection = fs.build_selection(
        built, diagnostics,
        evidence=fs.SelectionEvidence(
            "train", legacy.train_end_position, legacy.train_end_timestamp,
            legacy.n_observations, "synthetic",
        ),
        dataset_hash=dataset.dataset_hash,
    )
    return {
        "selection": selection, "dataset": dataset, "evidence": legacy,
        "diagnostics": diagnostics, "manifest": built.manifest, "built": built,
    }


def test_fb1_integration_requires_reconstruction() -> None:
    ctx = context()
    data = _binding_context(ctx)
    reconstruction = verify(ctx)
    verified = fbe.build_binding(
        **data, declared_partition="train",
        partition_verification=reconstruction,
        require_partition_reconstruction=True,
    )
    assert verified["status"] == fbe.VERIFIED
    assert verified["checks"]["partition_reconstruction"]["status"] == pve.VERIFIED
    missing = fbe.build_binding(
        **data, declared_partition="train", require_partition_reconstruction=True
    )
    assert missing["status"] == fbe.NOT_VERIFIABLE
    invalid = fbe.build_binding(
        **data, declared_partition="train",
        partition_verification=_status_invalid(),
        require_partition_reconstruction=True,
    )
    assert invalid["status"] == fbe.INVALID
    legacy_read = fbe.build_binding(**data, declared_partition="train")
    assert legacy_read["status"] == fbe.VERIFIED


def _status_invalid() -> dict[str, Any]:
    return {"status": pve.INVALID, "reason": "reconstrucción contradicts evidencia"}


def test_no_training_or_prediction(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training or prediction must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    assert verify(context())["status"] == pve.VERIFIED


def test_prior_artifacts_are_not_mutated() -> None:
    ctx = context()
    frame_snapshot = copy.deepcopy(ctx["frame"])
    evidence_snapshot = ctx["evidence"].to_dict()
    verify(ctx)
    assert ctx["frame"].equals(frame_snapshot)
    assert ctx["evidence"].to_dict() == evidence_snapshot


def test_identity_is_stable() -> None:
    identity = pve.partition_verification_identity()
    assert identity == pve.partition_verification_identity()
    assert "no certificación criptográfica" in identity["guarantee"]
