"""Execution route for the frozen SPE1 experiment (prepared, never invoked here).

This module validates that the stored specification can be executed by reusing
``ml_training.train_with_validated_candidate`` with the exact frozen candidate,
dataset and configuration.  It refuses every deviation and never calls fit,
predict, calibration or walk-forward itself.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_evidence_chain as evidence_chain
from tradingai.research import ml_first_experiment_specification as spec_core
from tradingai.research import ml_training as mlt
from tradingai.research.ml_feature_candidate_training import resolve_validated_candidate

EXECUTION_VERSION = "1.0.0"


class SPE1ExecutionError(Exception):
    """Base error for SPE1 execution readiness."""


def execution_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "execution_version": EXECUTION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "training_entry_point": "ml_training.train_with_validated_candidate",
        "walk_forward": False,
        "feature_set": "fc1_validated",
        "rebuilds_design": False,
        "invoked_in_this_implementation": False,
    }
    identity["identity_hash"] = hashlib.sha256(
        spec_core.content_sha256(identity).encode()
    ).hexdigest()
    return identity


def frozen_config(design: Mapping[str, Any]) -> mlt.TrainingConfig:
    """Build a TrainingConfig from the frozen design without reconstruction."""

    target = design.get("target") or {}
    return mlt.TrainingConfig(
        dataset=str(design.get("dataset") or ""),
        target=mlt.TargetSpec(
            "direction", int(target.get("horizon", 5)), float(target.get("vol_mult", 0.5))
        ),
        model=str(design.get("model") or "logistic"),
        feature_cols=tuple(design.get("feature_cols") or ()),
        train_fraction=float(design.get("train_fraction", 0.5)),
        validation_fraction=float(design.get("validation_fraction", 0.2)),
        gap=design.get("gap"), embargo=design.get("embargo"),
        seed=int(design.get("seed", 42)),
        walk_forward=bool(design.get("walk_forward", False)),
        feature_profile=None,
        feature_candidate_id=design.get("feature_candidate_id"),
    )


def validate_execution_readiness(
    spec: Mapping[str, Any],
    *,
    frame: Any,
    fc1_store: Any,
    fb1_store: Any,
    pv1_store: Any,
    pf1_store: Any,
    fs1_store: Any,
    av2_store: Any | None = None,
    fd1_store: Any | None = None,
) -> dict[str, Any]:
    """Return a fail-closed execution plan; no training is performed."""

    verification = spec_core.verify_frozen_spec(spec, frame=frame)
    if verification["status"] != "VERIFIED":
        return {"status": "INVALID", "reason": f"spec verification failed: {verification['failed']}"}
    gate = spec_core.execution_authorization(spec)
    if gate["status"] != spec_core.GATE_READY:
        return {"status": "BLOCKED", "reason": gate.get("reason") or gate["status"]}

    dataset_hash = mlt.dataset_sha256(mlt.validate_ohlcv(frame))
    expected = spec["candidate"]
    if fd1_store is None or av2_store is None:
        return {"status": "BLOCKED", "reason": "verify_chain requiere FD1 y AV2 stores"}
    chain = evidence_chain.verify_chain(
        fc1_id=str(expected["fc1_id"]), fc1_store=fc1_store, fs1_store=fs1_store,
        fb1_store=fb1_store, pv1_store=pv1_store, fd1_store=fd1_store,
        pf1_store=pf1_store, av2_store=av2_store,
        dataset_hash=dataset_hash,
        manifest_hash=expected.get("feature_manifest_hash") or "",
        require_av2=str(expected.get("decision_instant") or "CLOSE").upper() == "OPEN",
    )
    if chain["status"] != evidence_chain.VERIFIED:
        return {
            "status": "BLOCKED" if chain["status"] != evidence_chain.INVALID else "INVALID",
            "reason": f"verify_chain={chain['status']}", "chain": chain,
        }


    try:
        fc1 = fc1_store.load(expected["fc1_id"])["content"]
        fs1 = fs1_store.load(expected["fs1_id"])["content"]
        fb1 = fb1_store.load(expected["fb1_id"])["content"]
        pv1 = pv1_store.load(expected["pv1_id"])["content"]
        pf1 = pf1_store.load(expected["pf1_id"])["content"]
    except Exception as exc:  # noqa: BLE001 - fail closed on missing evidence
        return {"status": "INVALID", "reason": f"missing evidence: {exc}"}

    if fc1.get("status") != "VALIDATED":
        return {"status": "BLOCKED", "reason": "FC1 is not VALIDATED"}
    if fb1.get("status") != "VERIFIED" or pv1.get("status") != "VERIFIED":
        return {"status": "BLOCKED", "reason": "FB1/PV1 not VERIFIED"}
    if pf1.get("status") != "READY_FOR_TRAINING":
        return {"status": "BLOCKED", "reason": "PF1 not READY_FOR_TRAINING"}
    if pf1.get("selection_evidence", {}).get("test_consulted") is not False:
        return {"status": "INVALID", "reason": "PF1 selection evidence consulted test"}

    for name, payload in (
        ("fc1", fc1), ("fb1", fb1), ("pf1", pf1),
    ):
        if payload.get("dataset_hash") != dataset_hash:
            return {"status": "INVALID", "reason": f"{name} dataset_hash mismatch"}
    if spec["dataset"]["dataset_hash"] != dataset_hash:
        return {"status": "INVALID", "reason": "SPE1 dataset_hash mismatch"}

    profile = fs1.get("profile_id") or "baseline_r1"
    manifest = fe.build_manifest(fe.get_profile(profile))
    if manifest.manifest_hash != fc1.get("feature_manifest_hash"):
        return {"status": "INVALID", "reason": "manifest_hash mismatch"}
    try:
        provenance = resolve_validated_candidate(
            expected["fc1_id"], fc1_store=fc1_store, fs1_store=fs1_store,
            fb1_store=fb1_store, pv1_store=pv1_store, manifest=manifest,
            dataset_hash=dataset_hash, expected_features=tuple(expected["features"]),
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on candidate mismatch
        return {"status": "INVALID", "reason": f"candidate resolution failed: {exc}"}

    arms = spec["arms"]
    plans: dict[str, Any] = {}
    for arm, design in arms.items():
        frozen_design = design["design"]
        if frozen_design.get("walk_forward") is not False:
            return {"status": "INVALID", "reason": f"{arm}: walk_forward must be False"}
        if frozen_design.get("feature_set") != "fc1_validated":
            return {"status": "INVALID", "reason": f"{arm}: unsupported feature_set"}
        config = frozen_config(frozen_design)
        if tuple(config.feature_cols) != provenance.features:
            return {"status": "INVALID", "reason": f"{arm}: feature set differs from candidate"}
        if config.horizon != spec["shared_configuration"]["horizon"]:
            return {"status": "INVALID", "reason": f"{arm}: horizon differs"}
        plans[arm] = {
            "model": config.model, "features": list(config.feature_cols),
            "seed": config.seed, "gap": config.gap, "embargo": config.embargo,
            "feature_candidate_id": provenance.feature_candidate_id,
            "design_hash": design["design_hash"],
        }
    return {
        "status": spec_core.GATE_READY,
        "selection_id": expected["fs1_id"],
        "candidate_id": expected["fc1_id"],
        "binding_id": expected["fb1_id"],
        "partition_id": expected["pv1_id"],
        "preflight_id": expected["pf1_id"],
        "dataset_hash": dataset_hash,
        "feature_manifest_hash": manifest.manifest_hash,
        "arms": plans,
        "entry_point": "train_with_validated_candidate",
        "identity": execution_identity(),
        "note": "Plan validado; este módulo no ejecuta el experimento.",
    }


def execute_arm(
    plan: Mapping[str, Any],
    *,
    frame: Any,
    arm: str,
    confirm: bool,
    stores: Mapping[str, Any],
) -> dict[str, Any]:
    """Reserved future entry point; fails closed unless explicitly confirmed."""

    if confirm is not True:
        raise SPE1ExecutionError("confirmación explícita requerida")
    if plan.get("status") != spec_core.GATE_READY:
        raise SPE1ExecutionError("execution plan is not READY")
    if arm not in (plan.get("arms") or {}):
        raise SPE1ExecutionError(f"unknown arm: {arm}")
    # Intentionally not implemented in this phase.  Any future implementation
    # must call ml_training.train_with_validated_candidate with the frozen
    # candidate and persist the returned provenance unchanged.
    raise SPE1ExecutionError("SPE1 execution is not enabled in this implementation")
