import copy
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_ml_feature_engineering import make_frame

from tradingai.research import ml_feature_candidate_validation as fcv
from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_selection as fs
from tradingai.research import ml_partition_evidence_verification as pve
from tradingai.research import ml_training as mlt


def context(n: int = 260, instant: str = "CLOSE") -> dict[str, Any]:
    frame = make_frame(n)
    clean = mlt.validate_ohlcv(frame)
    config = pve.PartitionConfiguration(
        n_rows=len(clean), train_fraction=0.5, validation_fraction=0.2,
        horizon=5, gap=5, embargo=5,
    )
    positions = tuple(int(value) for value in np.arange(len(clean)))
    source = pve.SourcePositions(positions, positions)
    evidence = pve.build_partition_evidence(df=clean, config=config, source=source)
    partition_result = pve.verify_partition_evidence(
        evidence, df=clean, config=config, source=source
    )
    train = clean.iloc[list(evidence.train_positions)].reset_index(drop=True)
    built = fe.build_profile_frame(train, "baseline_r1", decision_instant=instant)
    diagnostics = fd.build_diagnostics(built, dataset_hash="d" * 64)
    selection = fs.build_selection(
        built, diagnostics,
        evidence=fs.SelectionEvidence(
            "train", evidence.train_end_position, evidence.train_end_timestamp,
            len(evidence.train_positions), "synthetic",
        ),
        dataset_hash="d" * 64,
    )
    candidate = next(item for item in selection["candidates"] if item["features"])
    binding = {
        "status": "VERIFIED", "binding_id": "FB1-x",
        "partition_reconstruction": {"status": "VERIFIED"},
    }
    return {
        "built": built, "diagnostics": diagnostics, "selection": selection,
        "candidate": candidate, "binding": binding, "partition": partition_result,
        "evidence": evidence, "clean": clean,
    }


def validate(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "built": ctx["built"], "diagnostics": ctx["diagnostics"],
        "selection": ctx["selection"], "candidate": ctx["candidate"],
        "binding": ctx["binding"], "partition_verification": ctx["partition"],
        "dataset_hash": "d" * 64, "horizon": 5,
        "training_end": ctx["evidence"].train_end_timestamp,
    }
    params.update(kwargs)
    return fcv.validate_candidate(**params)


def test_validated_candidate() -> None:
    result = validate(context())
    assert result["status"] in (fcv.VALIDATED, fcv.VALIDATED_WITH_WARNINGS)
    assert "result_sha256" in result


def test_nonexistent_feature() -> None:
    ctx = context()
    candidate = dict(ctx["candidate"])
    candidate["features"] = sorted(candidate["features"] + ["not_a_feature"])
    assert validate(ctx, candidate=candidate)["checks"]["structural"]["status"] == fcv.INVALID


def test_duplicate_feature() -> None:
    ctx = context()
    candidate = dict(ctx["candidate"])
    features = list(candidate["features"])
    candidate["features"] = sorted(features + [features[0]])
    result = validate(ctx, candidate=candidate)
    assert result["status"] == fcv.INVALID


def test_wrong_manifest_hash() -> None:
    ctx = context()
    selection = dict(ctx["selection"])
    selection["feature_manifest_hash"] = "b" * 64
    result = validate(ctx, selection=selection)
    assert result["checks"]["structural"]["status"] == fcv.INVALID


def test_inconsistent_column_order() -> None:
    ctx = context()
    candidate = dict(ctx["candidate"])
    candidate["features"] = list(reversed(candidate["features"]))
    result = validate(ctx, candidate=candidate)
    assert result["checks"]["structural"]["status"] == fcv.INVALID


def test_open_unavailable_feature() -> None:
    ctx = context()
    built = ctx["built"]
    availability = dict(built.availability)
    availability["decision_instant"] = "OPEN"
    availability["features"] = {
        name: dict(item, status="NOT_VERIFIABLE")
        for name, item in built.availability["features"].items()
    }
    modified = copy.replace(built, availability=availability)
    result = validate(ctx, built=modified)
    assert result["checks"]["temporal"]["status"] == fcv.NOT_VERIFIABLE


def test_insufficient_lookback() -> None:
    ctx = context()
    result = validate(ctx, horizon=0)
    assert result["status"] in (fcv.NOT_VERIFIABLE, fcv.VALIDATED_WITH_WARNINGS)


def test_joint_coverage_uses_intersection() -> None:
    ctx = context()
    result = validate(ctx)
    coverage = result["checks"]["coverage"]
    assert coverage["n_usable"] <= coverage["n_total"]
    assert coverage["n_discarded"] == coverage["n_total"] - coverage["n_usable"]
    assert coverage["joint_coverage"] == coverage["n_usable"] / coverage["n_total"]


def test_nan_and_infinite_handling() -> None:
    ctx = context()
    frame = ctx["built"].frame.copy()
    frame.loc[0, "close"] = np.nan
    frame.loc[1, "close"] = np.inf
    built = copy.replace(ctx["built"], frame=frame)
    result = validate(ctx, built=built)
    coverage = result["checks"]["coverage"]
    assert coverage["n_usable"] < coverage["n_total"]
    assert coverage["n_discarded"] >= 2


def test_low_segment_coverage_is_warning() -> None:
    ctx = context()
    criteria = {"min_usable_observations": 1, "min_coverage": 0.0,
                "min_segment_coverage": 0.99}
    result = validate(ctx, criteria=criteria)
    assert result["checks"]["coverage"]["status"] == fcv.VALIDATED_WITH_WARNINGS


def test_redundancy_and_drift_warnings_preserved() -> None:
    ctx = context()
    redundancy = fcv.redundancy_validation(
        ctx["candidate"], diagnostics=ctx["diagnostics"], manifest=ctx["built"].manifest
    )
    assert redundancy["status"] == fcv.VALIDATED
    assert redundancy["n_families"] >= 1
    stability = fcv.stability_validation(
        ctx["candidate"], diagnostics=ctx["diagnostics"],
        coverage=ctx["diagnostics"].get("coverage", {}),
    )
    assert stability["status"] in (fcv.VALIDATED, fcv.VALIDATED_WITH_WARNINGS)


def test_fb1_and_pv1_must_be_verified() -> None:
    ctx = context()
    assert validate(ctx, binding={"status": "INVALID"})["status"] == fcv.INVALID
    assert validate(ctx, binding=None)["status"] == fcv.NOT_VERIFIABLE
    assert validate(ctx, partition_verification={"status": "NOT_VERIFIABLE"})["status"] == fcv.NOT_VERIFIABLE


def test_different_dataset_is_invalid() -> None:
    ctx = context()
    result = validate(ctx, dataset_hash="e" * 64)
    assert result["checks"]["structural"]["status"] == fcv.INVALID


def test_validation_test_data_not_used() -> None:
    ctx = context()
    result = validate(ctx)
    assert "test" not in str(result["parameters"]).lower()
    assert "no se usan observaciones de validación o test" in " ".join(result["limitations"]).lower()


def test_determinism_and_hash() -> None:
    ctx = context()
    first = validate(ctx)
    second = validate(ctx)
    assert first["validation_id"] == second["validation_id"]
    assert first["result_sha256"] == second["result_sha256"]
    rest = {key: value for key, value in first.items() if key != "result_sha256"}
    assert first["result_sha256"] == fcv.content_sha256(rest)


def test_persistence_without_overwrite(tmp_path: Path) -> None:
    result = validate(context())
    store = fcv.FeatureCandidateValidationStore(tmp_path)
    store.save(result)
    assert store.list_records() == [result["validation_id"]]
    with pytest.raises(fcv.DuplicateValidationError):
        store.save(result)


def test_no_training_or_prediction(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training or prediction must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    assert validate(context())["validation_id"].startswith("FC1-")


def test_prior_evidence_not_mutated() -> None:
    ctx = context()
    selection_snapshot = copy.deepcopy(ctx["selection"])
    diagnostics_snapshot = copy.deepcopy(ctx["diagnostics"])
    validate(ctx)
    assert ctx["selection"] == selection_snapshot
    assert ctx["diagnostics"] == diagnostics_snapshot


def test_compare_candidates_is_descriptive() -> None:
    ctx = context()
    records = [validate(ctx)]
    comparison = fcv.compare_candidates(records)
    assert comparison["status"] == fcv.VALIDATED
    assert "rendimiento predictivo" in comparison["note"]
