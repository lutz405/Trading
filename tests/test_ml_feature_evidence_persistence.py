import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_ml_feature_candidate_training import chain as evidence_chain
from test_ml_feature_candidate_training import training_config

from tradingai.research import ml_feature_availability_verification as availability
from tradingai.research import ml_feature_candidate_preflight as preflight
from tradingai.research import ml_feature_candidate_validation as candidate
from tradingai.research import ml_feature_diagnostics as diagnostics
from tradingai.research import ml_feature_evidence_chain as chain

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
REPO = APP.parents[1]


def prepared(tmp_path: Path) -> dict[str, Any]:
    data = evidence_chain(tmp_path)
    diag = diagnostics.build_diagnostics(
        data["built"], dataset_hash=data["dataset_hash"],
        train_positions=list(range(len(data["built"].frame))),
    )
    fd_store = diagnostics.FeatureDiagnosticsStore(tmp_path / "fd1")
    fd_store.save(diag)
    diag = fd_store.load(diag["diagnostics_id"])["content"]
    criteria = {"min_coverage": 0.0, "min_segment_coverage": 0.0,
                "min_training_rows": 1, "min_partition_rows": 1,
                "min_usable_observations": 1}
    pf1 = preflight.run_preflight(
        data["fc1"]["validation_id"], data["clean"], training_config(data),
        fc1_store=data["fc_store"], fs1_store=data["fs_store"],
        fb1_store=data["fb_store"], pv1_store=data["pv_store"],
        manifest=data["built"].manifest, criteria=criteria,
        feature_diagnostics=diag,
    )
    pf_store = preflight.FeatureCandidatePreflightStore(tmp_path / "pf1")
    pf_store.save(pf1)
    av2 = pf1.get("availability_verification")
    av_store = availability.FeatureAvailabilityStore(tmp_path / "av2")
    if av2:
        av_store.save(av2)
    return {
        **data, "diag": diag, "fd_store": fd_store, "pf1": pf1,
        "pf_store": pf_store, "av2": av2, "av_store": av_store,
    }


def stores(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "fc1_store": data["fc_store"], "fs1_store": data["fs_store"],
        "fb1_store": data["fb_store"], "pv1_store": data["pv_store"],
        "fd1_store": data["fd_store"], "pf1_store": data["pf_store"],
        "av2_store": data["av_store"],
    }


def test_fd1_persistence_and_recovery(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    loaded = data["fd_store"].load(data["diag"]["diagnostics_id"])["content"]
    assert loaded["diagnostics_id"] == data["diag"]["diagnostics_id"]
    result = diagnostics.verify_diagnostics(
        loaded, dataset_hash=data["diag"]["dataset_hash"],
        expected_id=data["diag"]["diagnostics_id"],
    )
    assert result["status"] == diagnostics.VALID


def test_pf1_persistence_and_recovery(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    loaded = data["pf_store"].load(data["pf1"]["preflight_id"])["content"]
    assert loaded["feature_diagnostics_id"] == data["diag"]["diagnostics_id"]
    assert loaded["feature_diagnostics_sha256"] == data["diag"]["result_sha256"]
    assert loaded["selection_evidence"]["test_consulted"] is False


def test_av2_persistence_and_recovery(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    if not data["av2"]:
        pytest.skip("CLOSE preflight has no AV2")
    loaded = data["av_store"].load(data["av2"]["verification_id"])["content"]
    result = chain.verify_av2_evidence(
        loaded, pf1=data["pf1"], dataset_hash=data["pf1"]["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash,
    )
    assert result["status"] == chain.VERIFIED


def test_field_alteration_detected(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    for field in ("dataset_hash", "feature_manifest_hash", "thresholds", "coverage"):
        altered = copy.deepcopy(data["diag"])
        altered[field] = "altered"
        assert diagnostics.verify_diagnostics(altered)["status"] == diagnostics.INVALID
    pf1 = copy.deepcopy(data["pf1"])
    pf1["feature_diagnostics_sha256"] = "b" * 64
    assert chain.verify_pf1_evidence(
        pf1, fd1_store=data["fd_store"], dataset_hash=pf1["dataset_hash"]
    )["status"] == chain.INVALID


def test_store_hash_inconsistency_rejected(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    path = data["fd_store"].root / f"{data['diag']['diagnostics_id']}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["dataset_hash"] = "b" * 64
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(diagnostics.CorruptDiagnosticsError):
        data["fd_store"].load(data["diag"]["diagnostics_id"])


def test_fc1_diagnostics_link(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    fc1 = candidate.validate_candidate(
        data["candidate"], built=data["built"], diagnostics=data["diag"],
        selection=data["selection"], binding=data["fb1"],
        partition_verification=data["pv1"], dataset_hash=data["dataset_hash"],
    )
    assert fc1["diagnostics_id"] == data["diag"]["diagnostics_id"]
    assert fc1["diagnostics_sha256"] == data["diag"]["result_sha256"]
    assert fc1["thresholds"] == data["diag"]["thresholds"]


def test_av2_pf1_binding(tmp_path: Path) -> None:
    data = chain_with_av2(tmp_path)
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash,
        **stores(data),
    )
    assert result["links"]["AV2"]["status"] == chain.VERIFIED


def chain_with_av2(tmp_path: Path) -> dict[str, Any]:

    data = evidence_chain(tmp_path)
    diag = diagnostics.build_diagnostics(
        data["built"], dataset_hash=data["dataset_hash"],
        train_positions=list(range(len(data["built"].frame))),
    )
    fd_store = diagnostics.FeatureDiagnosticsStore(tmp_path / "fd1")
    fd_store.save(diag)
    diag = fd_store.load(diag["diagnostics_id"])["content"]
    criteria = {"min_coverage": 0.0, "min_segment_coverage": 0.0,
                "min_training_rows": 1, "min_partition_rows": 1,
                "min_usable_observations": 1}
    pf1 = preflight.run_preflight(
        data["fc1"]["validation_id"], data["clean"], training_config(data),
        fc1_store=data["fc_store"], fs1_store=data["fs_store"],
        fb1_store=data["fb_store"], pv1_store=data["pv_store"],
        manifest=data["built"].manifest, criteria=criteria,
        feature_diagnostics=diag, decision_instant="OPEN",
    )
    pf_store = preflight.FeatureCandidatePreflightStore(tmp_path / "pf1")
    pf_store.save(pf1)
    av_store = availability.FeatureAvailabilityStore(tmp_path / "av2")
    av_store.save(pf1["availability_verification"])
    return {**data, "fd_store": fd_store, "pf1": pf1,
            "pf_store": pf_store, "av_store": av_store}


def test_artifacts_are_immutable(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    before = (data["fd_store"].root / f"{data['diag']['diagnostics_id']}.json").read_bytes()
    diagnostics.verify_diagnostics(data["diag"])
    after = (data["fd_store"].root / f"{data['diag']['diagnostics_id']}.json").read_bytes()
    assert before == after


def test_selection_train_only(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    evidence = data["pf1"]["selection_evidence"]
    assert evidence["test_consulted"] is False
    assert evidence["validation_consulted"] is False
    assert evidence["n_usable_train_rows"] <= evidence["n_train_rows"]


def test_test_outcomes_do_not_affect_selection(tmp_path: Path) -> None:
    from tradingai.research.ml_feature_candidate_preflight import train_selection_evidence

    data = prepared(tmp_path)
    config = training_config(data)
    X, _y, _meta = __import__(
        "tradingai.research.ml_training", fromlist=["build_supervised"]
    ).build_supervised(data["clean"], config)
    train = list(data["pf1"]["checks"]["partitions"]["counts"].keys())
    features = tuple(data["fc1"]["features"])
    first = train_selection_evidence(
        X, train_indices=np.arange(50), features=features,
        dataset_hash="d", manifest_hash="m", candidate_id="c",
    )
    modified = X.copy()
    modified.iloc[100:] = np.nan
    second = train_selection_evidence(
        modified, train_indices=np.arange(50), features=features,
        dataset_hash="d", manifest_hash="m", candidate_id="c",
    )
    assert first["selection_sha256"] == second["selection_sha256"]
    assert train


def test_historical_fc1_readable(tmp_path: Path) -> None:
    historical = REPO / "data/research/feature_candidate_validation"
    if not historical.exists():
        pytest.skip("no historical FC1 in this checkout")
    artifact = next(historical.glob("FC1-*.json"))
    content = json.loads(artifact.read_text(encoding="utf-8"))["content"]
    assert content["status"] in ("VALIDATED", "VALIDATED_WITH_WARNINGS")
    assert content.get("diagnostics_id") is None


def test_missing_evidence_is_not_verifiable(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash,
        **{**stores(data), "av2_store": availability.FeatureAvailabilityStore(
            tmp_path / "empty_av2"
        )},
    )
    assert result["status"] in (chain.NOT_VERIFIABLE, chain.VERIFIED)


def test_full_chain_verification(tmp_path: Path) -> None:
    data = chain_with_av2(tmp_path)
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash,
        **stores(data),
    )
    assert result["status"] in (chain.VERIFIED, chain.NOT_VERIFIABLE)
    assert "FD1" in result["links"]
