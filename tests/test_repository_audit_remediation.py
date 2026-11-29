from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from test_first_experiment_readiness import ready

from tradingai.research import ml_experimental_protocol as ep
from tradingai.research import ml_feature_candidate_preflight as pfmod
from tradingai.research import ml_feature_evidence_chain as chain
from tradingai.research import ml_first_experiment_specification as spec


def authorized(data: dict[str, Any]) -> dict[str, Any]:
    result = spec.authorize_ready_spec(
        data["spec"], chain_stores=data["chain_stores"],
        dataset_hash=data["dataset_hash"],
    )
    assert result["status"] == spec.GATE_READY
    return result


def spe1_ready_report(data: dict[str, Any]) -> ep.ProtocolReport:
    return spec.build_protocol_report(
        dict(data["spec"], execution_gate=spec.GATE_READY), decision=spec.GATE_READY
    )


def forged(data: dict[str, Any]) -> dict[str, Any]:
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


def test_write_spe1_ready_without_authorization_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    store = ep.ProtocolStore(tmp_path / "w1")
    with pytest.raises(ep.ProtocolError):
        store._write(spe1_ready_report(data))
    assert list(store.list_reports()) == []


def test_write_spe1_ready_with_forged_authorization_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    store = ep.ProtocolStore(tmp_path / "w2")
    with pytest.raises(ep.ProtocolError):
        store._write(
            spe1_ready_report(data), authorization=forged(data),
            chain_stores=data["chain_stores"],
        )
    assert list(store.list_reports()) == []


def test_write_spe1_ready_without_stores_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    store = ep.ProtocolStore(tmp_path / "w3")
    with pytest.raises(ep.ProtocolError):
        store._write(
            spe1_ready_report(data), authorization=auth["authorization"],
        )
    with pytest.raises(ep.ProtocolError):
        store._write(
            spe1_ready_report(data), authorization=auth["authorization"],
            chain_stores={},
        )
    assert list(store.list_reports()) == []


def test_verify_ready_authorization_without_stores_never_ready(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    for stores in (None, {}):
        result = spec.verify_ready_authorization(
            auth["spec"], auth["authorization"], chain_stores=stores
        )
        assert result["status"] != spec.GATE_READY
        assert result["status"] == spec.GATE_BLOCKED


def test_wrong_expected_spec_id_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = chain.verify_chain(
        fc1_id=data["fc1"]["validation_id"], **data["chain_stores"],
        dataset_hash=data["dataset_hash"],
        manifest_hash=data["built"].manifest.manifest_hash,
        require_av2=False, expected_spec_id="SPE1-wrong",
    )
    assert result["links"]["SPEC_BINDING"]["status"] == chain.INVALID
    assert result["status"] != chain.VERIFIED


def test_foreign_spec_chain_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    foreign_pf = dict(data["pf1"])
    foreign_pf["spec_id"] = "SPE1-foreign-evidence"
    target = tmp_path / "foreign_pf"
    target.mkdir(parents=True, exist_ok=True)
    pfmod.FeatureCandidatePreflightStore(target).save(foreign_pf)
    result = spec.authorize_ready_spec(
        data["spec"],
        chain_stores={**data["chain_stores"],
                      "pf1_store": pfmod.FeatureCandidatePreflightStore(target)},
        dataset_hash=data["dataset_hash"],
    )
    assert result["status"] != spec.GATE_READY


def test_correct_chain_and_authorization_accepted(tmp_path: Path) -> None:
    data = ready(tmp_path)
    auth = authorized(data)
    store = ep.ProtocolStore(tmp_path / "ok")
    path = spec.persist_specification(
        auth["spec"], store, decision=spec.GATE_READY,
        authorization=auth["authorization"], chain_stores=data["chain_stores"],
    )
    assert store.load_report(path.stem)["content"]["decision"] == spec.GATE_READY


def test_spe1_blocked_still_persists(tmp_path: Path) -> None:
    data = ready(tmp_path)
    store = ep.ProtocolStore(tmp_path / "blocked")
    path = spec.persist_specification(data["spec"], store)
    assert store.load_report(path.stem)["content"]["decision"] == spec.GATE_BLOCKED


def test_ep_ready_still_persists(tmp_path: Path) -> None:
    report = ep.ProtocolReport(
        protocol_id="EP-legit", frozen_design={"design_hash": "a" * 64},
        decision="READY", training_id="TR-x", dataset_sha256="d" * 64,
        temporal={}, evidence=(), warnings=(), limitations=(),
    )
    store = ep.ProtocolStore(tmp_path / "ep")
    path = store.save_report(report)
    assert store.load_report(path.stem)["content"]["decision"] == "READY"


def test_save_report_spe1_ready_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    store = ep.ProtocolStore(tmp_path / "sr")
    with pytest.raises(ep.ProtocolError):
        store.save_report(spe1_ready_report(data))
    assert list(store.list_reports()) == []


@pytest.mark.parametrize("kind,pid,sid", [
    ("first_controlled_ml_experiment", "EP-x", None),
    ("FIRST_CONTROLLED_ML_EXPERIMENT", "EP-x", None),
    ("x", "spe1-x", None),
    ("x", "SpE1-X", None),
    ("x", "EP-x", "spe1-x"),
])
def test_case_variants_rejected(tmp_path: Path, kind: str, pid: str,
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


def test_concurrent_write_cannot_overwrite(tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    base = ep.ProtocolReport(
        protocol_id="EP-concurrent", frozen_design={"design_hash": "a" * 64},
        decision="BLOCKED", training_id=None, dataset_sha256="d" * 64,
        temporal={}, evidence=(), warnings=(), limitations=(),
    )
    root = tmp_path / "concurrent"
    root.mkdir(parents=True, exist_ok=True)
    store = ep.ProtocolStore(root)
    changed = ep.ProtocolReport(
        protocol_id="EP-concurrent", frozen_design={"design_hash": "a" * 64},
        decision="BLOCKED", training_id=None, dataset_sha256="e" * 64,
        temporal={}, evidence=(), warnings=(), limitations=(),
    )

    barrier = threading.Barrier(2)
    real_link = ep.os.link

    def synced_link(src: Path, dst: Path) -> None:
        # Timeout keeps the test from deadlocking if scheduling serializes the
        # two threads; when both arrive it deterministically exercises the race.
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass
        real_link(src, dst)

    monkeypatch.setattr(ep.os, "link", synced_link)

    def write(report: ep.ProtocolReport) -> str:
        try:
            store.save_report(report)
            return "ok"
        except ep.DuplicateProtocolError:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, [base, changed]))

    assert sorted(outcomes) == ["duplicate", "ok"]
    files = list(root.glob("EP-*.json"))
    assert len(files) == 1
    stored = store.load_report(files[0].stem)
    assert stored["content"]["dataset_sha256"] in ("d" * 64, "e" * 64)
    assert list(root.glob(".tmp_protocol_*")) == []
