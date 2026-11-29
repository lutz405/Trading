import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from test_first_experiment_readiness import ready

from tradingai.research import ml_feature_candidate_validation as fcmod
from tradingai.research import ml_feature_diagnostics as fdmod
from tradingai.research import ml_feature_evidence_chain as chain
from tradingai.research import ml_feature_selection as fsmod
from tradingai.research import ml_first_experiment_specification as specmod
from tradingai.research import ml_spe1_execution as sx


def verify(data: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "fc1_id": data["fc1"]["validation_id"],
        **data["chain_stores"],
        "dataset_hash": data["dataset_hash"],
        "manifest_hash": data["built"].manifest.manifest_hash,
        "require_av2": False,
    }
    params.update(overrides)
    return chain.verify_chain(**params)


def _store_copy(path: Path, target: Path, mutate: Any) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    from tradingai.research.ml_feature_engineering import content_sha256

    payload["content"] = mutate(dict(payload["content"]))
    payload["content_sha256"] = content_sha256(payload["content"])
    target.mkdir(parents=True, exist_ok=True)
    (target / path.name).write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def test_fs1_from_other_dataset_cannot_verify(tmp_path: Path) -> None:
    data = ready(tmp_path)
    source = data["fs_store"].root / f"{data['fs1']['selection_id']}.json"
    target = tmp_path / "fs1_other"
    _store_copy(source, target, lambda c: dict(c, dataset_hash="f" * 64))
    store = fsmod.FeatureSelectionStore(target)
    result = verify(data, fs1_store=store)
    assert result["status"] == chain.INVALID
    assert result["links"]["FS1"]["status"] == chain.INVALID


def test_fb1_from_other_manifest_cannot_verify(tmp_path: Path) -> None:
    data = ready(tmp_path)
    from tradingai.research import ml_feature_selection_evidence as fbmod

    source = data["chain_stores"]["fb1_store"].root / f"{data['fb1']['binding_id']}.json"
    target = tmp_path / "fb1_other"
    _store_copy(source, target, lambda c: dict(c, feature_manifest_hash="f" * 64))
    result = verify(data, fb1_store=fbmod.FeatureSelectionEvidenceStore(target))
    assert result["links"]["FB1"]["status"] == chain.INVALID


def test_pv1_from_other_partition_cannot_verify(tmp_path: Path) -> None:
    data = ready(tmp_path)
    from tradingai.research import ml_partition_evidence_verification as pvmod

    def alter(c: dict[str, Any]) -> dict[str, Any]:
        rec = copy.deepcopy(c)
        rec["reconstructed"]["train_positions"] = rec["reconstructed"]["train_positions"][:-1]
        return rec

    pv1_id = data["chain_stores"]["pv1_store"].list_records()[0]
    source = data["chain_stores"]["pv1_store"].root / f"{pv1_id}.json"
    target = tmp_path / "pv1_other"
    _store_copy(source, target, alter)
    result = verify(data, pv1_store=pvmod.PartitionVerificationStore(target))
    assert result["status"] == chain.INVALID


def test_incompatible_fb1_pv1_bounds_invalidate(tmp_path: Path) -> None:
    data = ready(tmp_path)
    from tradingai.research import ml_partition_evidence_verification as pvmod

    def alter(c: dict[str, Any]) -> dict[str, Any]:
        rec = copy.deepcopy(c)
        rec["reconstructed"]["boundaries"]["gap"] = 99
        return rec

    pv1_id = data["chain_stores"]["pv1_store"].list_records()[0]
    source = data["chain_stores"]["pv1_store"].root / f"{pv1_id}.json"
    target = tmp_path / "pv1_bounds"
    _store_copy(source, target, alter)
    result = verify(data, pv1_store=pvmod.PartitionVerificationStore(target))
    assert result["links"]["PARTITION_LINK"]["status"] == chain.INVALID


def test_incomplete_chain_never_verified(tmp_path: Path) -> None:
    data = ready(tmp_path)
    empty_fd = fdmod.FeatureDiagnosticsStore(tmp_path / "empty_fd")
    result = verify(data, fd1_store=empty_fd)
    assert result["status"] != chain.VERIFIED


def test_authorize_blocks_without_verified_chain(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = specmod.authorize_ready_spec(
        data["spec"], chain_stores={**data["chain_stores"],
                                    "fd1_store": fdmod.FeatureDiagnosticsStore(tmp_path / "none")},
        dataset_hash=data["dataset_hash"],
    )
    assert result["status"] == specmod.GATE_BLOCKED


def test_execution_readiness_blocks_without_verified_chain(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = sx.validate_execution_readiness(
        specmod.authorize_ready_spec(
            data["spec"], chain_stores=data["chain_stores"],
            dataset_hash=data["dataset_hash"],
        )["spec"],
        frame=data["clean"], **{**data["chain_stores"],
                                "fd1_store": fdmod.FeatureDiagnosticsStore(tmp_path / "none")},
    )
    assert result["status"] != specmod.GATE_READY


def test_no_alternative_route_without_chain_stores(tmp_path: Path) -> None:
    data = ready(tmp_path)
    assert specmod.authorize_ready_spec(data["spec"])["status"] == specmod.GATE_BLOCKED


def test_close_does_not_require_av2(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = verify(data, require_av2=False)
    assert result["status"] == chain.VERIFIED
    assert result["links"]["AV2"]["status"] == chain.NOT_REQUIRED


def test_open_requires_verified_av2(tmp_path: Path) -> None:
    from tradingai.research import ml_feature_availability_verification as avmod

    data = ready(tmp_path, instant="OPEN")
    result = verify(data, require_av2=True)
    assert result["status"] == chain.VERIFIED
    missing = verify(
        data, require_av2=True,
        av2_store=avmod.FeatureAvailabilityStore(tmp_path / "empty_av2"),
    )
    assert missing["status"] != chain.VERIFIED


def test_historical_fd1_keeps_hash(tmp_path: Path) -> None:
    artifact = Path("data/research/feature_diagnostics/FD1-326a60d88a3a052f.json")
    if not artifact.exists():
        pytest.skip("no historical FD1")
    before = artifact.read_bytes()
    payload = json.loads(before)
    fdmod.verify_diagnostics(payload["content"], expected_id=payload["content"]["diagnostics_id"])
    assert artifact.read_bytes() == before
    assert payload["content"].get("legacy_diagnostics_id") == "FD1-d5daa63762ca7dbb"


def test_new_fd1_has_no_legacy_field(tmp_path: Path) -> None:
    data = ready(tmp_path)
    assert "legacy_diagnostics_id" not in data["diag"]
    assert data["diag"]["producer_identity"] == fdmod.producer_identity()


def test_producer_identity_tracks_module_bytes(monkeypatch: Any) -> None:
    current = fdmod.producer_identity()
    assert current == hashlib.sha256(Path(fdmod.__file__).read_bytes()).hexdigest()

    def fake_read(self: Any, *args: Any, **kwargs: Any) -> bytes:
        return b"modified diagnostics implementation"

    monkeypatch.setattr(Path, "read_bytes", fake_read)
    assert fdmod.producer_identity() != current


def test_duplicate_pf1_is_invalid(tmp_path: Path) -> None:
    data = ready(tmp_path)
    original = data["pf1"]
    other = copy.deepcopy(original)
    other["preflight_id"] = "PF1-duplicate"
    other["result_sha256"] = fcmod.content_sha256({
        k: v for k, v in other.items() if k != "result_sha256"
    })
    store = data["chain_stores"]["pf1_store"]
    store.save(other)
    assert store.list_records()
    result = verify(data)
    assert result["links"]["PF1"]["status"] == chain.INVALID


def test_other_candidate_chain_cannot_authorize(tmp_path: Path) -> None:
    data = ready(tmp_path)
    result = specmod.authorize_ready_spec(
        {**data["spec"], "candidate": {**data["spec"]["candidate"], "fc1_id": "FC1-other"}},
        chain_stores=data["chain_stores"], dataset_hash=data["dataset_hash"],
    )
    assert result["status"] != specmod.GATE_READY
