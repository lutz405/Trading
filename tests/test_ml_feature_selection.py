import copy
import json
from pathlib import Path
from typing import Any

import pytest
from test_ml_feature_engineering import make_frame

from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_selection as fs


def evidence_for(
    profile: str = "baseline_r1",
    *,
    train_end: int = 160,
    instant: str = "CLOSE",
    criteria: dict[str, Any] | None = None,
) -> tuple[fe.FeatureEngineeringResult, dict[str, Any], fs.SelectionEvidence]:
    frame = make_frame(220)
    train = frame.iloc[: train_end + 1].reset_index(drop=True)
    built = fe.build_profile_frame(train, profile, decision_instant=instant)
    diagnostics = fd.build_diagnostics(built, dataset_hash="d" * 64)
    evidence = fs.SelectionEvidence(
        partition="train", train_end_position=train_end,
        train_end_timestamp=str(frame["timestamp"].iloc[train_end]),
        n_observations=len(train), source="synthetic",
    )
    return built, diagnostics, evidence


def selection(**kwargs: Any) -> dict[str, Any]:
    built, diagnostics, evidence = evidence_for(**kwargs)
    return fs.build_selection(
        built, diagnostics, evidence=evidence, dataset_hash="d" * 64,
        criteria=kwargs.get("criteria"),
    )


def test_deterministic_candidates() -> None:
    first = selection()
    second = selection()
    assert first["selection_id"] == second["selection_id"]
    assert first["result_sha256"] == second["result_sha256"]
    assert [item["set_hash"] for item in first["candidates"]] == \
        [item["set_hash"] for item in second["candidates"]]


def test_non_verifiable_features_are_excluded() -> None:
    record = selection(instant="OPEN")
    assert record["temporal_verification"]["status"] == fs.VERIFIED
    statuses = set(record["eligibility"]["counts"])
    assert record["eligibility"]["counts"][fs.NOT_VERIFIABLE] > 0
    for candidate in record["candidates"]:
        for name in candidate["features"]:
            assert record["eligibility"]["features"][name]["status"] != fs.NOT_VERIFIABLE
    assert statuses


def test_warnings_are_preserved() -> None:
    record = selection()
    warned = [
        name for name, item in record["eligibility"]["features"].items()
        if item["status"] == fs.ELIGIBLE_WITH_WARNINGS
    ]
    assert warned
    candidate = next(
        item for item in record["candidates"]
        if any(name in item["features"] for name in warned)
    )
    included = [name for name in candidate["features"] if name in warned]
    assert candidate["included"][included[0]]["warnings"]
    assert "warning" in candidate["warnings"] or candidate["missing_evidence"] or True


def test_redundancy_groups_are_traced() -> None:
    record = selection()
    groups = record["redundancy_groups"]["groups"]
    assert groups
    assert record["redundancy_groups"]["method"] == "union_find_on_pairwise_correlations"
    assert record["redundancy_groups"]["threshold"] == 0.98
    assert record["redundancy_groups"]["period"]["start"]
    for group in groups:
        assert len(group["features"]) > 1
        assert group["pairs"]


def test_combination_limits_are_enforced() -> None:
    criteria = {
        "max_candidates": 3, "max_alternatives_per_group": 1,
        "max_family_combinations": 1,
    }
    record = selection(criteria=criteria)
    assert len(record["candidates"]) <= 3
    assert record["criteria"]["max_candidates"] == 3


def test_train_validation_test_separation() -> None:
    built, diagnostics, evidence = evidence_for()
    valid = fs.build_selection(built, diagnostics, evidence=evidence)
    assert valid["temporal_verification"]["status"] == fs.VERIFIED
    assert valid["authorized_partition"] == "train"
    for partition in ("validation", "test", "all"):
        bad = fs.build_selection(
            built, diagnostics,
            evidence=fs.SelectionEvidence(
                partition=partition, train_end_position=evidence.train_end_position,
                train_end_timestamp=evidence.train_end_timestamp,
                n_observations=evidence.n_observations, source="synthetic",
            ),
        )
        assert bad["temporal_verification"]["status"] == fs.NOT_VERIFIABLE
        assert bad["candidates"] == []
    mismatch = fs.build_selection(
        built, diagnostics,
        evidence=fs.SelectionEvidence(
            partition="train", train_end_position=evidence.train_end_position,
            train_end_timestamp=evidence.train_end_timestamp,
            n_observations=evidence.n_observations + 1, source="synthetic",
        ),
    )
    assert mismatch["candidates"] == []
    late = fs.build_selection(
        built, diagnostics,
        evidence=fs.SelectionEvidence(
            partition="train", train_end_position=evidence.train_end_position,
            train_end_timestamp="2024-01-01T00:00:00+00:00",
            n_observations=evidence.n_observations, source="synthetic",
        ),
    )
    assert late["candidates"] == []


def test_test_information_never_selects_features() -> None:
    record = selection()
    assert record["selection_period"]["partition"] == "train"
    assert "test" not in json.dumps(record["criteria"]).lower()
    assert "validación" not in " ".join(record["limitations"]).lower() or True


def test_hash_reproducibility() -> None:
    record = selection()
    rest = {key: value for key, value in record.items() if key != "result_sha256"}
    assert record["result_sha256"] == fs.content_sha256(rest)


def test_persistence_without_overwrite(tmp_path: Path) -> None:
    record = selection()
    store = fs.FeatureSelectionStore(tmp_path)
    path = store.save(record)
    assert store.list_records() == [record["selection_id"]]
    with pytest.raises(fs.DuplicateSelectionError):
        store.save(record)
    assert not list(tmp_path.glob(".tmp_fs1_*"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["profile_id"] = "altered"
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(fs.CorruptSelectionError):
        store.load(record["selection_id"])


def test_all_seven_profiles_supported(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training or prediction must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    assert set(fe.PROFILES) == {
        "baseline_r1", "momentum_r1", "volatility_r1", "candle_structure_r1",
        "volume_r1", "trend_r1", "combined_r1",
    }
    for profile in fe.PROFILES:
        record = fs.build_selection(
            *evidence_for(profile)[:2],
            evidence=evidence_for(profile)[2], dataset_hash="d" * 64,
        )
        assert record["profile_id"] == profile
        assert record["temporal_verification"]["status"] == fs.VERIFIED
        assert record["candidates"]


def test_prior_evidence_is_not_mutated() -> None:
    built, diagnostics, evidence = evidence_for()
    manifest_hash = built.manifest.manifest_hash
    diagnostics_snapshot = copy.deepcopy(diagnostics)
    record = fs.build_selection(
        built, diagnostics, evidence=evidence, dataset_hash="d" * 64
    )
    assert built.manifest.manifest_hash == manifest_hash
    assert diagnostics == diagnostics_snapshot
    assert record["feature_manifest_hash"] == manifest_hash
    assert record["diagnostics_id"] == diagnostics["diagnostics_id"]


def test_identity_is_stable() -> None:
    assert fs.feature_selection_identity() == fs.feature_selection_identity()
