from pathlib import Path
from typing import Any

import pytest
from test_first_experiment_readiness import ready

from tradingai.research import ml_experimental_protocol as ep
from tradingai.research import ml_feature_diagnostics as fdmod
from tradingai.research import ml_first_experiment_specification as spec


def authorized(data: dict[str, Any]) -> dict[str, Any]:
    result = spec.authorize_ready_spec(
        data["spec"], chain_stores=data["chain_stores"],
        dataset_hash=data["dataset_hash"],
    )
    assert result["status"] == spec.GATE_READY
    return result


def test_audit57_lambda_callback_route_removed(tmp_path: Path) -> None:
    data = ready(tmp_path)
    report = spec.build_protocol_report(dict(data["spec"], execution_gate="READY"),
                                        decision="READY")
    store = ep.ProtocolStore(tmp_path / "callback")
    assert not hasattr(store, "save_verified_spe1_report")
    with pytest.raises(ep.ProtocolError):
        store.save_report(report)
    assert list(store.list_reports()) == []


def test_valid_function_callback_cannot_substitute(tmp_path: Path) -> None:
    data = ready(tmp_path)
    report = spec.build_protocol_report(dict(data["spec"], execution_gate="READY"),
                                        decision="READY")
    store = ep.ProtocolStore(tmp_path / "callback2")
    with pytest.raises(ep.ProtocolError):
        store.save_report(report)
    assert list(store.list_reports()) == []


def test_ready_without_real_stores_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            auth["spec"], ep.ProtocolStore(tmp_path / "p1"),
            decision=spec.GATE_READY, authorization=auth["authorization"],
        )
    assert list((tmp_path / "p1").glob("EP-*.json")) == []


def test_forged_authorization_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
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
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            data["spec"], ep.ProtocolStore(tmp_path / "p2"),
            decision=spec.GATE_READY, authorization=payload,
            chain_stores=data["chain_stores"],
        )


def test_incomplete_chain_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    with pytest.raises(spec.SpecificationError):
        spec.persist_specification(
            auth["spec"], ep.ProtocolStore(tmp_path / "p3"),
            decision=spec.GATE_READY, authorization=auth["authorization"],
            chain_stores={**data["chain_stores"],
                          "fd1_store": fdmod.FeatureDiagnosticsStore(tmp_path / "none")},
        )


@pytest.mark.parametrize("kind,pid,sid", [
    ("FIRST_CONTROLLED_ML_EXPERIMENT", "EP-low", None),
    ("first_controlled_ml_experiment", "EP-low", None),
    ("First_Controlled_ML_Experiment", "EP-low", None),
    ("x", "spe1-low", None),
    ("x", "SpE1-LoW", None),
    ("x", "EP-low", "spe1-low"),
    ("x", "EP-low", "SPE1-low"),
])
def test_case_variants_blocked(tmp_path: Path, kind: str, pid: str,
                               sid: str | None) -> None:
    frozen: dict[str, Any] = {"spec_kind": kind, "design_hash": "a" * 64}
    if sid:
        frozen["spec_id"] = sid
    report = ep.ProtocolReport(
        protocol_id=pid, frozen_design=frozen, decision="READY", training_id=None,
        dataset_sha256="d" * 64, temporal={}, evidence=(), warnings=(), limitations=(),
    )
    store = ep.ProtocolStore(tmp_path / f"case_{kind}_{pid}_{sid}")
    with pytest.raises(ep.ProtocolError):
        store.save_report(report)
    assert list(store.list_reports()) == []


def test_legitimate_ep_ready_still_works(tmp_path: Path) -> None:
    report = ep.ProtocolReport(
        protocol_id="EP-legit", frozen_design={"design_hash": "a" * 64},
        decision="READY", training_id="TR-x", dataset_sha256="d" * 64,
        temporal={}, evidence=(), warnings=(), limitations=(),
    )
    store = ep.ProtocolStore(tmp_path / "legit")
    path = store.save_report(report)
    assert store.load_report(path.stem)["content"]["decision"] == "READY"


def test_spe1_blocked_still_works(tmp_path: Path) -> None:
    data = ready(tmp_path)
    store = ep.ProtocolStore(tmp_path / "blocked")
    path = spec.persist_specification(data["spec"], store)
    assert store.load_report(path.stem)["content"]["decision"] == spec.GATE_BLOCKED


def test_legitimate_ready_route_still_works(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    store = ep.ProtocolStore(tmp_path / "authorized")
    path = spec.persist_specification(
        auth["spec"], store, decision=spec.GATE_READY,
        authorization=auth["authorization"], chain_stores=data["chain_stores"],
    )
    content = store.load_report(path.stem)["content"]
    assert content["decision"] == spec.GATE_READY
    assert content["frozen_design"]["execution_gate"] == spec.GATE_READY


def test_no_alternative_public_ready_route(tmp_path: Path) -> None:
    data = ready(tmp_path)
    report = spec.build_protocol_report(dict(data["spec"], execution_gate="READY"),
                                        decision="READY")
    for name in ("save_report",):
        store = ep.ProtocolStore(tmp_path / f"alt_{name}")
        with pytest.raises(ep.ProtocolError):
            getattr(store, name)(report)
    assert not any(
        name.startswith("save_verified") for name in dir(ep.ProtocolStore)
    )
