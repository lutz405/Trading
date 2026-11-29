import json
from pathlib import Path
from typing import Any

import pytest
from test_first_experiment_readiness import ready

from tradingai.research import ml_feature_evidence_chain as chain
from tradingai.research import ml_first_experiment_specification as spec
from tradingai.research.ml_experimental_protocol import ProtocolStore


def authorized(data: dict[str, Any]) -> dict[str, Any]:
    result = spec.authorize_ready_spec(
        data["spec"], chain_stores=data["chain_stores"],
        dataset_hash=data["dataset_hash"],
    )
    assert result["status"] == spec.GATE_READY
    return result


def test_persist_ready_without_authorization_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ProtocolStore(tmp_path / "p1"), decision=spec.GATE_READY
        )
    assert list((tmp_path / "p1").glob("EP-*.json")) == []


def test_correct_hash_alone_is_not_enough(tmp_path: Path) -> None:
    data = ready(tmp_path)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ProtocolStore(tmp_path / "p2"), decision=spec.GATE_READY,
            authorization={"spec_id": data["spec"]["spec_id"]},
        )


def test_authorization_for_other_spec_blocked(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)["authorization"]
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ProtocolStore(tmp_path / "p3"), decision=spec.GATE_READY,
            authorization={**auth, "spec_id": "SPE1-other"},
        )


def test_authorization_for_other_dataset_blocked(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)["authorization"]
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ProtocolStore(tmp_path / "p4"), decision=spec.GATE_READY,
            authorization={**auth, "dataset_hash": "f" * 64},
        )


def test_authorization_for_other_candidate_blocked(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)["authorization"]
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ProtocolStore(tmp_path / "p5"), decision=spec.GATE_READY,
            authorization={**auth, "candidate_id": "FC1-other"},
        )


def test_ready_authorization_roundtrip(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    path = spec.persist_specification(
        auth["spec"], ProtocolStore(tmp_path / "p6"), decision=spec.GATE_READY,
        authorization=auth["authorization"], chain_stores=data["chain_stores"],
    )
    content = ProtocolStore(tmp_path / "p6").load_report(path.stem)["content"]
    assert content["decision"] == spec.GATE_READY
    assert content["frozen_design"]["execution_gate"] == spec.GATE_READY


def test_pv1_without_manifest_is_not_verifiable(tmp_path: Path) -> None:
    data = ready(tmp_path)

    from tradingai.research import ml_partition_evidence_verification as pv

    store = data["chain_stores"]["pv1_store"]
    original = store.load(store.list_records()[0])["content"]
    altered = dict(original)
    altered.pop("feature_manifest_hash", None)
    target = tmp_path / "pv_no_manifest"
    target.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1, "content": altered,
        "content_sha256": chain.diagnostics.content_sha256(altered),
    }
    (target / f"{store.list_records()[0]}.json").write_text(
        json.dumps(payload, sort_keys=True), encoding="utf-8"
    )
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"],
        **{**data["chain_stores"], "pv1_store": pv.PartitionVerificationStore(target)},
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash,
        require_av2=False,
    )
    assert result["links"]["PV1"]["status"] == chain.NOT_VERIFIABLE


def test_pv1_with_foreign_manifest_is_invalid(tmp_path: Path) -> None:
    data = ready(tmp_path)
    from tradingai.research import ml_partition_evidence_verification as pv

    store = data["chain_stores"]["pv1_store"]
    original = store.load(store.list_records()[0])["content"]
    altered = dict(original, feature_manifest_hash="f" * 64)
    target = tmp_path / "pv_foreign"
    target.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1, "content": altered,
        "content_sha256": chain.diagnostics.content_sha256(altered),
    }
    (target / f"{store.list_records()[0]}.json").write_text(
        json.dumps(payload, sort_keys=True), encoding="utf-8"
    )
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"],
        **{**data["chain_stores"], "pv1_store": pv.PartitionVerificationStore(target)},
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash,
        require_av2=False,
    )
    assert result["links"]["PV1"]["status"] == chain.INVALID


def test_pv1_with_correct_manifest_passes(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"], **data["chain_stores"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash, require_av2=False,
    )
    assert result["links"]["PV1"]["status"] == chain.VERIFIED


def test_close_without_av2_is_not_required(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"], **data["chain_stores"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash, require_av2=False,
    )
    assert result["links"]["AV2"]["status"] == chain.NOT_REQUIRED
    assert result["links"]["AV2"]["status"] != chain.VERIFIED
    assert result["status"] == chain.VERIFIED


def test_close_not_required_does_not_hide_other_failures(tmp_path: Path) -> None:
    data = ready(tmp_path)
    from tradingai.research import ml_feature_diagnostics as fd

    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"],
        **{**data["chain_stores"], "fd1_store": fd.FeatureDiagnosticsStore(tmp_path / "none")},
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash, require_av2=False,
    )
    assert result["links"]["AV2"]["status"] == chain.NOT_REQUIRED
    assert result["status"] != chain.VERIFIED


def test_open_without_av2_blocks(tmp_path: Path) -> None:
    from tradingai.research import ml_feature_availability_verification as av

    data = ready(tmp_path, instant="OPEN")
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"],
        **{**data["chain_stores"], "av2_store": av.FeatureAvailabilityStore(tmp_path / "empty")},
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash, require_av2=True,
    )
    assert result["links"]["AV2"]["status"] == chain.NOT_VERIFIABLE
    assert result["status"] != chain.VERIFIED


def test_open_with_legitimate_av2_verifies(tmp_path: Path) -> None:
    data = ready(tmp_path, instant="OPEN")
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"], **data["chain_stores"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash, require_av2=True,
    )
    assert result["links"]["AV2"]["status"] == chain.VERIFIED


def test_not_required_is_not_positive_evidence(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"], **data["chain_stores"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash, require_av2=False,
    )
    assert chain.NOT_REQUIRED not in {
        item["status"] for item in result["links"].values()
        if item["status"] == chain.VERIFIED
    }
    assert result["status"] == chain.VERIFIED


def test_historical_artifacts_intact(tmp_path: Path) -> None:
    fd_path = Path("data/research/feature_diagnostics/FD1-326a60d88a3a052f.json")
    ep_path = next(Path("data/research/experimental_protocol").glob("EP-*.json"))
    before = (fd_path.read_bytes(), ep_path.read_bytes())
    data = ready(tmp_path)
    authorized(data)
    assert (fd_path.read_bytes(), ep_path.read_bytes()) == before
