import copy
import json
from pathlib import Path
from typing import Any

import pytest
from test_first_experiment_readiness import ready

from tradingai.research import ml_experimental_protocol as ep
from tradingai.research import ml_feature_diagnostics as fdmod
from tradingai.research import ml_feature_selection as fsmod
from tradingai.research import ml_first_experiment_specification as spec


def authorized(data: dict[str, Any]) -> dict[str, Any]:
    result = spec.authorize_ready_spec(
        data["spec"], chain_stores=data["chain_stores"],
        dataset_hash=data["dataset_hash"],
    )
    assert result["status"] == spec.GATE_READY
    return result


def forged(data: dict[str, Any]) -> dict[str, Any]:
    """Reproduce AUDIT-55: fabricated VERIFIED links with a valid hash."""

    links = {name: {"status": "VERIFIED"} for name in (
        "FC1", "FS1", "FB1", "PV1", "PARTITION_LINK", "FD1", "PF1", "AV2"
    )}
    payload = {
        "spec_id": data["spec"]["spec_id"],
        "spec_frozen_hash": data["spec"]["frozen_hash"],
        "dataset_hash": data["dataset_hash"],
        "manifest_hash": data["spec"]["candidate"]["feature_manifest_hash"],
        "candidate_id": data["spec"]["candidate"]["fc1_id"],
        "selection_id": data["spec"]["candidate"]["fs1_id"],
        "chain_result_hash": spec.content_sha256(links),
        "chain_status": "VERIFIED",
    }
    payload["authorization_hash"] = spec.content_sha256(
        {"salt": spec.AUTHORIZATION_SALT, **payload}
    )
    return payload


def test_ready_without_chain_stores_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            auth["spec"], ep.ProtocolStore(tmp_path / "p1"),
            decision=spec.GATE_READY, authorization=auth["authorization"],
        )
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            auth["spec"], ep.ProtocolStore(tmp_path / "p2"),
            decision=spec.GATE_READY, authorization=auth["authorization"],
            chain_stores={},
        )


def test_forged_authorization_without_stores_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ep.ProtocolStore(tmp_path / "p3"),
            decision=spec.GATE_READY, authorization=forged(data),
        )


def test_forged_authorization_with_stores_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ep.ProtocolStore(tmp_path / "p4"),
            decision=spec.GATE_READY, authorization=forged(data),
            chain_stores=data["chain_stores"],
        )


def test_valid_authorization_invalid_chain_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    original = data["chain_stores"]["fs1_store"].root / f"{data['fs1']['selection_id']}.json"
    target = tmp_path / "fs1_invalid"
    target.mkdir(parents=True, exist_ok=True)
    payload = json.loads(original.read_text(encoding="utf-8"))
    payload["content"]["dataset_hash"] = "f" * 64
    payload["content_sha256"] = spec.content_sha256(payload["content"])
    (target / original.name).write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            auth["spec"], ep.ProtocolStore(tmp_path / "p5"),
            decision=spec.GATE_READY, authorization=auth["authorization"],
            chain_stores={**data["chain_stores"], "fs1_store": fsmod.FeatureSelectionStore(target)},
        )


def test_valid_authorization_not_verifiable_chain_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            auth["spec"], ep.ProtocolStore(tmp_path / "p6"),
            decision=spec.GATE_READY, authorization=auth["authorization"],
            chain_stores={**data["chain_stores"],
                          "fd1_store": fdmod.FeatureDiagnosticsStore(tmp_path / "none")},
        )


def test_dataset_change_after_authorization_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    result = spec.verify_ready_authorization(
        auth["spec"], auth["authorization"], dataset_hash="f" * 64
    )
    assert result["status"] == spec.GATE_INVALID


def test_manifest_change_after_authorization_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    changed = dict(auth["spec"], candidate={
        **auth["spec"]["candidate"], "feature_manifest_hash": "f" * 64
    })
    assert spec.verify_ready_authorization(
        changed, auth["authorization"]
    )["status"] == spec.GATE_INVALID


def test_candidate_and_selection_change_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    for field in ("fc1_id", "fs1_id"):
        changed = dict(auth["spec"], candidate={
            **auth["spec"]["candidate"], field: "X-other"
        })
        assert spec.verify_ready_authorization(
            changed, auth["authorization"]
        )["status"] == spec.GATE_INVALID


def test_chain_link_change_after_authorization_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    changed_chain = copy.deepcopy(data["chain_stores"])
    changed_chain["fd1_store"] = fdmod.FeatureDiagnosticsStore(tmp_path / "fd1_changed")
    result = spec.verify_ready_authorization(
        auth["spec"], auth["authorization"], chain_stores=changed_chain
    )
    assert result["status"] != spec.GATE_READY


def test_generic_store_rejects_spe1_ready(tmp_path: Path) -> None:
    data = ready(tmp_path)
    report = spec.build_protocol_report(dict(data["spec"], execution_gate=spec.GATE_READY),
                                        decision=spec.GATE_READY)
    with pytest.raises(ep.ProtocolError):
        ep.ProtocolStore(tmp_path / "generic").save_report(report)


def test_generic_store_keeps_legitimate_ep_ready(tmp_path: Path) -> None:
    report = ep.ProtocolReport(
        protocol_id="EP-legit", frozen_design={"design_hash": "a" * 64},
        decision="READY", training_id="TR-x", dataset_sha256="d" * 64,
        temporal={}, evidence=(), warnings=(), limitations=(),
    )
    path = ep.ProtocolStore(tmp_path / "legit").save_report(report)
    assert ep.ProtocolStore(tmp_path / "legit").load_report(path.stem)["content"]["decision"] == "READY"


def test_no_indirect_ready_route(tmp_path: Path) -> None:
    data = ready(tmp_path)
    report = spec.build_protocol_report(data["spec"], decision=spec.GATE_READY)
    store = ep.ProtocolStore(tmp_path / "indirect")
    with pytest.raises(ep.ProtocolError):
        store.save_report(report)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(data["spec"], store, decision=spec.GATE_READY)


def test_blocked_reports_still_persist(tmp_path: Path) -> None:
    data = ready(tmp_path)
    path = spec.persist_specification(data["spec"], ep.ProtocolStore(tmp_path / "blocked"))
    content = ep.ProtocolStore(tmp_path / "blocked").load_report(path.stem)["content"]
    assert content["decision"] == spec.GATE_BLOCKED


def test_historical_hashes_unchanged(tmp_path: Path) -> None:
    fd_path = Path("data/research/feature_diagnostics/FD1-326a60d88a3a052f.json")
    ep_path = next(Path("data/research/experimental_protocol").glob("EP-*.json"))
    before = (fd_path.read_bytes(), ep_path.read_bytes())
    data = ready(tmp_path)
    authorized(data)
    assert (fd_path.read_bytes(), ep_path.read_bytes()) == before
