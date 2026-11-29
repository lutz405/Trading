"""Verifiable chain of evidence linking FD1, FS1, FB1, PV1, FC1, PF1 and AV2.

Every link is verified from the persisted artifact and its hash.  Historical
records lacking the newer linkage fields remain readable but are reported as
NOT_VERIFIABLE; no evidence is reconstructed silently.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tradingai.research import ml_feature_availability_verification as availability
from tradingai.research import ml_feature_diagnostics as diagnostics

CHAIN_VERSION = "1.0.0"
VERIFIED = "VERIFIED"
INVALID = "INVALID"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
NOT_REQUIRED = "NOT_REQUIRED"


class EvidenceChainError(Exception):
    """Base error for evidence chain verification."""


def chain_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "chain_version": CHAIN_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "links": ("FD1", "FS1", "FB1", "PV1", "FC1", "PF1", "AV2"),
        "fail_closed": True,
        "reconstructs_silently": False,
    }
    identity["identity_hash"] = hashlib.sha256(
        diagnostics.content_sha256(identity).encode()
    ).hexdigest()
    return identity


def _payload(store: Any, record_id: str | None) -> dict[str, Any] | None:
    if not record_id:
        return None
    try:
        return store.load(record_id)["content"]
    except Exception:  # noqa: BLE001 - absence is evidence, not an exception
        return None


def verify_fd1(
    fd1_id: str | None,
    *,
    fd1_store: Any,
    dataset_hash: str,
    manifest_hash: str,
) -> dict[str, Any]:
    payload = _payload(fd1_store, fd1_id)
    if payload is None:
        return {"status": NOT_VERIFIABLE, "reason": "FD1 ausente"}
    result = diagnostics.verify_diagnostics(
        payload, dataset_hash=dataset_hash, manifest_hash=manifest_hash,
        expected_id=fd1_id,
    )
    if result["status"] != diagnostics.VALID:
        return {
            "status": (
                NOT_VERIFIABLE if result["status"] == diagnostics.NOT_VERIFIABLE else INVALID
            ),
            "failed": result["failed"],
            "provenance": result.get("provenance"),
            "legacy_ambiguity": result.get("legacy_ambiguity"),
        }
    return {"status": VERIFIED, "diagnostics_id": payload["diagnostics_id"]}


def verify_fc1_evidence(
    fc1: Mapping[str, Any],
    *,
    fd1_store: Any | None = None,
    dataset_hash: str,
    manifest_hash: str,
) -> dict[str, Any]:
    if not fc1.get("diagnostics_id") or not fc1.get("diagnostics_sha256"):
        return {
            "status": NOT_VERIFIABLE,
            "reason": "FC1 histórico sin vinculación FD1; no se reconstruye",
        }
    if fd1_store is None:
        return {"status": NOT_VERIFIABLE, "reason": "FD1 store no disponible"}
    fd1 = verify_fd1(
        fc1["diagnostics_id"], fd1_store=fd1_store,
        dataset_hash=dataset_hash, manifest_hash=manifest_hash,
    )
    if fd1["status"] != VERIFIED:
        return fd1
    linked_fd1 = _payload(fd1_store, fc1["diagnostics_id"])
    if linked_fd1 is None:
        return {"status": NOT_VERIFIABLE, "reason": "FD1 referenciado ausente"}
    if fc1.get("diagnostics_sha256") != linked_fd1.get("result_sha256"):
        return {"status": INVALID, "reason": "FC1 diagnostics_sha256 mismatch"}
    if fc1.get("dataset_hash") != dataset_hash:
        return {"status": INVALID, "reason": "FC1 dataset_hash mismatch"}
    if not fc1.get("thresholds"):
        return {"status": NOT_VERIFIABLE, "reason": "umbrales FC1 no registrados"}
    return {"status": VERIFIED, "thresholds": fc1["thresholds"]}


def verify_pf1_evidence(
    pf1: Mapping[str, Any] | None,
    *,
    fd1_store: Any | None = None,
    dataset_hash: str,
) -> dict[str, Any]:
    if pf1 is None:
        return {"status": NOT_VERIFIABLE, "reason": "PF1 ausente"}
    if not pf1.get("feature_diagnostics_id") or not pf1.get("feature_diagnostics_sha256"):
        return {"status": NOT_VERIFIABLE, "reason": "PF1 sin vinculación FD1"}
    if pf1.get("dataset_hash") != dataset_hash:
        return {"status": INVALID, "reason": "PF1 dataset_hash mismatch"}
    if pf1.get("selection_evidence", {}).get("test_consulted") is not False:
        return {"status": INVALID, "reason": "PF1 selection evidence touched test"}
    if fd1_store is None:
        return {"status": NOT_VERIFIABLE, "reason": "FD1 store no disponible"}
    fd1 = _payload(fd1_store, pf1["feature_diagnostics_id"])
    if fd1 is None:
        return {"status": NOT_VERIFIABLE, "reason": "PF1 FD1 referenciado ausente"}
    if fd1.get("result_sha256") != pf1["feature_diagnostics_sha256"]:
        return {"status": INVALID, "reason": "PF1 diagnostics hash mismatch"}
    return {"status": VERIFIED, "preflight_id": pf1.get("preflight_id")}


def verify_av2_evidence(
    av2: Mapping[str, Any] | None,
    *,
    pf1: Mapping[str, Any] | None,
    dataset_hash: str,
    manifest_hash: str,
) -> dict[str, Any]:
    if av2 is None:
        return {"status": NOT_VERIFIABLE, "reason": "AV2 ausente"}
    rest = {key: value for key, value in av2.items() if key != "result_sha256"}
    if av2.get("result_sha256") != availability.content_sha256(rest):
        return {"status": INVALID, "reason": "AV2 hash mismatch"}
    if av2.get("dataset_hash") != dataset_hash:
        return {"status": INVALID, "reason": "AV2 dataset_hash mismatch"}
    if av2.get("feature_manifest_hash") != manifest_hash:
        return {"status": INVALID, "reason": "AV2 manifest_hash mismatch"}
    if pf1 and av2.get("preflight_id") not in (None, pf1.get("preflight_id")):
        return {"status": INVALID, "reason": "AV2 preflight_id mismatch"}
    return {"status": VERIFIED, "verification_id": av2.get("verification_id")}


def _cross_reference(
    payload: Mapping[str, Any] | None,
    *,
    dataset_hash: str,
    manifest_hash: str,
    require_manifest: bool = True,
    require_dataset: bool = True,
) -> dict[str, Any]:
    """Compare a link's identities with the chain, not with caller labels."""

    if payload is None:
        return {"status": NOT_VERIFIABLE, "reason": "eslabón ausente"}
    checks: dict[str, Any] = {}
    if require_dataset:
        if payload.get("dataset_hash") is None:
            checks["dataset_hash"] = False
        else:
            checks["dataset_hash"] = payload["dataset_hash"] == dataset_hash
    if require_manifest:
        if payload.get("feature_manifest_hash") is None:
            checks["manifest_hash"] = False
        else:
            checks["manifest_hash"] = payload["feature_manifest_hash"] == manifest_hash
    failed = [key for key, value in checks.items() if not value]
    if failed:
        # Absent fields are NOT_VERIFIABLE; contradictory values are INVALID.
        absent = [
            key for key in failed
            if (key == "dataset_hash" and payload.get("dataset_hash") is None)
            or (key == "manifest_hash" and payload.get("feature_manifest_hash") is None)
        ]
        return {
            "status": NOT_VERIFIABLE if absent and len(absent) == len(failed) else INVALID,
            "checks": checks, "failed": failed,
        }
    return {"status": VERIFIED, "checks": checks}


def compare_partition_links(
    fb1: Mapping[str, Any] | None, pv1: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Compare FB1 and PV1 temporal structure; never infer absent fields."""

    if fb1 is None or pv1 is None:
        return {"status": NOT_VERIFIABLE, "reason": "FB1 o PV1 ausente"}
    reconstructed = pv1.get("reconstructed") or {}
    boundaries = reconstructed.get("boundaries") or {}
    provenance = (fb1.get("checks") or {}).get("partition_provenance") or {}
    checks: dict[str, Any] = {}
    train_count = len(reconstructed.get("train_positions") or [])
    checks["train_count"] = (
        provenance.get("n_train_observations") == train_count
        if provenance.get("n_train_observations") is not None and train_count
        else None
    )
    checks["gap"] = (
        provenance.get("gap") == boundaries.get("gap")
        if provenance.get("gap") is not None and boundaries.get("gap") is not None
        else None
    )
    checks["embargo"] = (
        provenance.get("embargo") == boundaries.get("embargo")
        if provenance.get("embargo") is not None and boundaries.get("embargo") is not None
        else None
    )
    checks["partition_id"] = (
        fb1.get("partition_id") == pv1.get("partition_id")
        if fb1.get("partition_id") and pv1.get("partition_id")
        else None
    )
    checks["temporal_boundaries"] = (
        fb1.get("temporal_boundaries") == pv1.get("temporal_boundaries")
        if fb1.get("temporal_boundaries") and pv1.get("temporal_boundaries")
        else None
    )
    contradictory = [key for key, value in checks.items() if value is False]
    missing = [key for key, value in checks.items() if value is None]
    return {
        "status": INVALID if contradictory else NOT_VERIFIABLE if missing else VERIFIED,
        "checks": checks, "contradictory": contradictory, "missing": missing,
        "note": "PV1/FB1 aportan estructura de partición, no evidencia de selección.",
    }


def verify_chain(
    *,
    fc1_id: str,
    fc1_store: Any,
    fs1_store: Any,
    fb1_store: Any,
    pv1_store: Any,
    fd1_store: Any,
    pf1_store: Any,
    av2_store: Any,
    dataset_hash: str,
    manifest_hash: str,
    require_av2: bool = True,
    expected_spec_id: str | None = None,
) -> dict[str, Any]:
    """Verify the complete persisted provenance chain without rebuilding it."""

    links: dict[str, Any] = {}
    fc1 = _payload(fc1_store, fc1_id)
    if fc1 is None:
        return {
            "status": NOT_VERIFIABLE, "links": {}, "reason": "FC1 ausente",
            "identity": chain_identity(),
        }
    rest = {key: value for key, value in fc1.items() if key != "result_sha256"}
    content_hash_ok = fc1.get("result_sha256") == diagnostics.content_sha256(rest)
    links["FC1"] = {
        "status": VERIFIED if content_hash_ok else INVALID,
        "validation_id": fc1_id,
        "content_hash": content_hash_ok,
    }
    fs1 = _payload(fs1_store, fc1.get("selection_id"))
    fs1_ref = _cross_reference(
        fs1, dataset_hash=dataset_hash, manifest_hash=manifest_hash
    )
    links["FS1"] = {
        **fs1_ref, "selection_id": (fs1 or {}).get("selection_id"),
        "status": (
            INVALID if fs1_ref["status"] == INVALID
            else VERIFIED if fs1_ref["status"] == VERIFIED
            and (fs1 or {}).get("selection_id") == fc1.get("selection_id")
            else NOT_VERIFIABLE
        ),
    }
    fb1 = _payload(fb1_store, fc1.get("binding_id"))
    fb1_ref = _cross_reference(
        fb1, dataset_hash=dataset_hash, manifest_hash=manifest_hash
    )
    links["FB1"] = {
        **fb1_ref, "binding_id": (fb1 or {}).get("binding_id"),
        "status": (
            INVALID if fb1_ref["status"] == INVALID
            or (fb1 and fb1.get("status") not in (None, VERIFIED))
            or (fb1 and fb1.get("selection_id") != fc1.get("selection_id"))
            else VERIFIED if fb1_ref["status"] == VERIFIED and fb1
            else NOT_VERIFIABLE
        ),
    }
    pv1 = _payload(pv1_store, fc1.get("partition_verification_id"))
    pv1_ref = _cross_reference(
        pv1, dataset_hash=dataset_hash, manifest_hash=manifest_hash
    )
    links["PV1"] = {
        **pv1_ref, "verification_id": (pv1 or {}).get("verification_id"),
        "status": (
            INVALID if pv1_ref["status"] == INVALID
            or (pv1 and pv1.get("status") not in (None, VERIFIED))
            else VERIFIED if pv1_ref["status"] == VERIFIED and pv1
            else NOT_VERIFIABLE
        ),
    }
    links["PARTITION_LINK"] = compare_partition_links(fb1, pv1)
    links["FD1"] = verify_fc1_evidence(
        fc1, fd1_store=fd1_store, dataset_hash=dataset_hash,
        manifest_hash=manifest_hash,
    )
    matches = [
        content for record_id in pf1_store.list_records()
        if (content := _payload(pf1_store, record_id))
        and content.get("selection_id") == fc1.get("selection_id")
    ]
    if len(matches) > 1:
        links["PF1"] = {
            "status": INVALID, "reason": f"{len(matches)} PF1 para el mismo selection_id",
        }
        pf1_payload = None
    else:
        pf1_payload = matches[0] if matches else None
        links["PF1"] = verify_pf1_evidence(
            pf1_payload, fd1_store=fd1_store, dataset_hash=dataset_hash
        )
    av2_payload = None
    av2_id = (pf1_payload.get("availability_verification") or {}).get(
        "verification_id"
    ) if pf1_payload else None
    if av2_id:
        av2_payload = _payload(av2_store, av2_id)
    if av2_payload is not None:
        links["AV2"] = verify_av2_evidence(
            av2_payload, pf1=pf1_payload, dataset_hash=dataset_hash,
            manifest_hash=manifest_hash,
        )
    elif require_av2:
        links["AV2"] = {"status": NOT_VERIFIABLE, "reason": "AV2 ausente"}
    else:
        links["AV2"] = {
            "status": NOT_REQUIRED, "reason": "AV2 no requerido para CLOSE",
        }
    if expected_spec_id is not None:
        linked_spec = (pf1_payload or {}).get("spec_id") or (fc1 or {}).get("spec_id")
        links["SPEC_BINDING"] = {
            "status": (
                INVALID if linked_spec and linked_spec != expected_spec_id
                else VERIFIED if linked_spec == expected_spec_id
                else NOT_VERIFIABLE
            ),
            "expected": expected_spec_id, "linked": linked_spec,
        }
    statuses = {
        item["status"] for item in links.values() if item["status"] != NOT_REQUIRED
    }
    if INVALID in statuses:
        final = INVALID
    elif NOT_VERIFIABLE in statuses:
        final = NOT_VERIFIABLE
    elif INSUFFICIENT_EVIDENCE in statuses:
        final = INSUFFICIENT_EVIDENCE
    else:
        final = VERIFIED
    return {
        "status": final, "links": links,
        "failed": [name for name, item in links.items() if item["status"] != VERIFIED],
        "identity": chain_identity(),
        "note": "Evidencia ausente o inconsistente nunca se reconstruye ni se promueve.",
    }
