"""Frozen specification for the first controlled ML experiment.

This module DEFINES and FREEZES the design; it never fits, predicts, calibrates,
runs walk-forward training, emits ledgers or R3 captures, and never reuses the
historical A/B/C campaign as this experiment.  It reuses Experimental Protocol
R1's ``ExperimentalDesign``, ``freeze_design`` and ``ProtocolStore``; no new
store is introduced.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.research import ml_feature_evidence_chain as evidence_chain
from tradingai.research import ml_training as mlt
from tradingai.research.ml_experimental_protocol import (
    FrozenDesign,
    ProtocolReport,
    ProtocolStore,
    protocol_identity,
)
from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256
from tradingai.research.ml_temporal_contract import VERIFIED as TEMPORAL_VERIFIED
from tradingai.research.runner import code_identity

SPEC_VERSION = "1.0.0"
SPEC_KIND = "FIRST_CONTROLLED_ML_EXPERIMENT"
RECORD_PREFIX = "SPE1-"

POSITIVE_EVIDENCE = "POSITIVE_EVIDENCE"
NEGATIVE_EVIDENCE = "NEGATIVE_EVIDENCE"
INCONCLUSIVE = "INCONCLUSIVE"
INVALID_EXPERIMENT = "INVALID_EXPERIMENT"

GATE_BLOCKED = "BLOCKED"
GATE_READY = "READY"
GATE_INVALID = "INVALID"
GATE_EXECUTION_COMPLETED = "EXECUTION_COMPLETED"

AUTHORIZATION_SALT = "SPE1-READY-AUTHORIZATION-R1"


@dataclass(frozen=True)
class ReadyAuthorization:
    """Integrity-checked, declaratively bound READY authorization.

    It provides field integrity, declarative binding to the specification and
    detection of post-issue modifications.  It is NOT a digital signature, does
    NOT provide independent cryptographic authenticity, and does NOT protect
    against forgery by a caller that knows the algorithm and the public
    ``AUTHORIZATION_SALT``.  Authorization only becomes effective when the real
    evidence chain is verified with trusted ``chain_stores`` at persistence
    time.  ``AUTHORIZATION_SALT`` is a domain-separation constant, not a secret.
    """

    spec_id: str
    spec_frozen_hash: str
    dataset_hash: str
    manifest_hash: str
    candidate_id: str
    selection_id: str
    chain_result_hash: str
    chain_status: str
    authorization_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec_id": self.spec_id,
            "spec_frozen_hash": self.spec_frozen_hash,
            "dataset_hash": self.dataset_hash,
            "manifest_hash": self.manifest_hash,
            "candidate_id": self.candidate_id,
            "selection_id": self.selection_id,
            "chain_result_hash": self.chain_result_hash,
            "chain_status": self.chain_status,
            "authorization_hash": self.authorization_hash,
        }

    @staticmethod
    def from_chain(
        spec: Mapping[str, Any], chain: Mapping[str, Any], *, dataset_hash: str
    ) -> ReadyAuthorization:
        candidate = spec.get("candidate") or {}
        payload = {
            "spec_id": spec.get("spec_id"),
            "spec_frozen_hash": spec.get("frozen_hash"),
            "dataset_hash": dataset_hash,
            "manifest_hash": candidate.get("feature_manifest_hash"),
            "candidate_id": candidate.get("fc1_id"),
            "selection_id": candidate.get("fs1_id"),
            "chain_result_hash": content_sha256(chain.get("links") or {}),
            "chain_status": chain.get("status"),
        }
        digest = content_sha256({"salt": AUTHORIZATION_SALT, **payload})
        return ReadyAuthorization(
            **{key: str(value) for key, value in payload.items()},
            authorization_hash=digest,
        )

DEFAULT_STATISTICAL_PARAMETERS: dict[str, Any] = {
    "primary_metric": "balanced_accuracy",
    "alpha": 0.05,
    "seed": 42,
    "block_policy": "temporal_segments",
    "min_paired_observations": 30,
    "min_joint_coverage": 0.80,
    "multiple_comparison_correction": "bonferroni",
}

SECONDARY_METRICS = (
    "accuracy", "balanced_accuracy", "precision_by_class", "recall_by_class",
    "macro_f1", "confusion_matrix", "roc_auc", "brier", "log_loss",
    "expected_calibration_error", "prediction_coverage",
    "temporal_stability", "block_bootstrap_confidence_intervals",
)


class SpecificationError(Exception):
    """Base error for the frozen experiment specification."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


def spec_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "spec_version": SPEC_VERSION,
        "spec_kind": SPEC_KIND,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "protocol_identity": protocol_identity()["identity_hash"],
        "decision_statuses": [
            POSITIVE_EVIDENCE, NEGATIVE_EVIDENCE, INCONCLUSIVE, INVALID_EXPERIMENT,
        ],
        "arms": ["baseline", "candidate"],
        "reuses_protocol_store": True,
        "executes_training": False,
    }
    identity["identity_hash"] = hashlib.sha256(
        canonical_bytes(identity)
    ).hexdigest()
    return identity


# ---------------------------------------------------------------------------
# Dataset identification
# ---------------------------------------------------------------------------


def describe_dataset(df: pd.DataFrame, *, name: str, file_sha256: str) -> dict[str, Any]:
    clean = mlt.validate_ohlcv(df)
    stamps = pd.to_datetime(clean["timestamp"], utc=True, errors="coerce")
    diffs = stamps.dropna().diff().dropna()
    cadence = float(diffs.dt.total_seconds().median()) if len(diffs) else None
    return {
        "name": name,
        "file_sha256": file_sha256,
        "dataset_hash": mlt.dataset_sha256(clean),
        "n_rows": len(clean),
        "period": {
            "start": str(stamps.iloc[0]) if len(stamps) else None,
            "end": str(stamps.iloc[-1]) if len(stamps) else None,
        },
        "cadence_seconds": cadence,
        "timestamp_semantics": "OPEN",
        "columns": list(clean.columns),
        "integrity": {
            "status": TEMPORAL_VERIFIED if len(clean) >= 400 and cadence else "INSUFFICIENT_EVIDENCE",
            "monotonic": bool(stamps.is_monotonic_increasing),
            "unique": bool(not stamps.duplicated().any()),
            "finite_ohlcv": bool(
                clean[["open", "high", "low", "close", "volume"]]
                .apply(pd.to_numeric, errors="coerce").notna().all().all()
            ),
        },
        "note": "Parquet de solo lectura; no se sustituye ni se modifica.",
    }


# ---------------------------------------------------------------------------
# Evidence selection
# ---------------------------------------------------------------------------


def select_candidate(
    *,
    dataset_hash: str,
    fc1_store: Any | None = None,
    fb1_store: Any | None = None,
    pv1_store: Any | None = None,
    pf1_store: Any | None = None,
    av2_store: Any | None = None,
    preferred_instant: str = "CLOSE",
) -> dict[str, Any]:
    """Select one fully evidenced candidate or document the blockade."""

    if any(store is None for store in (fc1_store, fb1_store, pv1_store, pf1_store)):
        return _status("BLOCKED", "faltan stores de evidencia FC1/FB1/PV1/PF1")
    accepted: list[dict[str, Any]] = []
    for record_id in fc1_store.list_records():  # type: ignore[union-attr]
        fc1 = fc1_store.load(record_id)["content"]  # type: ignore[union-attr]
        if fc1.get("status") != "VALIDATED" or fc1.get("dataset_hash") != dataset_hash:
            continue
        fb1 = fb1_store.load(fc1["binding_id"])["content"]  # type: ignore[union-attr]
        pv1 = pv1_store.load(fc1["partition_verification_id"])["content"]  # type: ignore[union-attr]
        if fb1.get("status") != TEMPORAL_VERIFIED or pv1.get("status") != TEMPORAL_VERIFIED:
            continue
        matching_pf1 = [
            pf1_store.load(item)["content"]  # type: ignore[union-attr]
            for item in pf1_store.list_records()  # type: ignore[union-attr]
        ]
        pf1 = next(
            (
                item for item in matching_pf1
                if item.get("selection_id") == fc1.get("selection_id")
                and item.get("status") == "READY_FOR_TRAINING"
                and item.get("dataset_hash") == dataset_hash
            ),
            None,
        )
        if pf1 is None:
            continue
        selection_evidence = pf1.get("selection_evidence")
        if (
            not selection_evidence
            or selection_evidence.get("status") not in ("VALIDATED", "READY_WITH_WARNINGS")
            or selection_evidence.get("test_consulted") is not False
            or selection_evidence.get("validation_consulted") is not False
        ):
            continue
        instant = str(pf1.get("decision_instant") or "CLOSE").upper()
        av2 = pf1.get("availability_verification")
        av2_id = (av2 or {}).get("verification_id")
        if instant == "OPEN" or av2_id:
            if av2_store is None or not av2_id:
                continue
            stored_av2 = av2_store.load(av2_id)["content"]
            if stored_av2.get("status") not in ("VERIFIED", "VERIFIED_WITH_WARNINGS"):
                continue
            if stored_av2.get("dataset_hash") != dataset_hash:
                continue
            if stored_av2.get("feature_manifest_hash") != fc1.get("feature_manifest_hash"):
                continue
            # AV2 is created inside PF1, so its embedded preflight_id may be
            # unset; dataset, manifest and alignment_hash provide the binding.
            if stored_av2.get("preflight_id") not in (None, pf1.get("preflight_id")):
                continue
            if stored_av2.get("alignment_hash") not in (
                None, (av2 or {}).get("alignment_hash")
            ):
                continue
        accepted.append({
            "fc1_id": fc1["validation_id"],
            "fs1_id": fc1["selection_id"],
            "fb1_id": fc1["binding_id"],
            "pv1_id": fc1["partition_verification_id"],
            "pf1_id": pf1["preflight_id"],
            "av2_id": av2_id,
            "selection_evidence_hash": selection_evidence.get("selection_sha256"),
            "decision_instant": instant,
            "features": sorted(fc1.get("features") or []),
            "feature_manifest_hash": fc1.get("feature_manifest_hash"),
        })
    if not accepted:
        return _status("BLOCKED", "ningún FC1 cumple VALIDATED/FB1/PV1/PF1/AV2 para este dataset")
    close = [item for item in accepted if item["decision_instant"] == "CLOSE"]
    chosen = (close or accepted)[0]
    return {
        "status": TEMPORAL_VERIFIED,
        "candidate": chosen,
        "n_accepted": len(accepted),
        "preferred_instant": preferred_instant,
        "note": "Se prefiere CLOSE si OPEN no tiene evidencia temporal suficiente.",
    }


# ---------------------------------------------------------------------------
# Frozen specification
# ---------------------------------------------------------------------------


def build_specification(
    *,
    dataset: Mapping[str, Any],
    frame: pd.DataFrame,
    candidate: Mapping[str, Any],
    horizon: int = 5,
    vol_mult: float = 0.5,
    train_fraction: float = 0.5,
    validation_fraction: float = 0.2,
    gap: int = 5,
    embargo: int = 5,
    seed: int = 42,
) -> dict[str, Any]:
    """Build both arms and freeze their temporal plans before any execution."""

    features = tuple(candidate.get("features") or ())
    if not features:
        raise SpecificationError("candidate has no features")
    clean = mlt.validate_ohlcv(frame)
    code = code_identity()
    arms: dict[str, Any] = {}
    for arm, model in (("baseline", "baseline"), ("candidate", "logistic")):
        config = mlt.TrainingConfig(
            dataset=str(dataset["name"]),
            target=mlt.TargetSpec("direction", int(horizon), float(vol_mult)),
            model=model, feature_cols=features,
            train_fraction=float(train_fraction),
            validation_fraction=float(validation_fraction),
            gap=int(gap), embargo=int(embargo), seed=int(seed),
            walk_forward=False,
        )
        _X, _y, metadata = mlt.build_supervised(clean, config)
        partition = mlt.temporal_partition(
            np.asarray(metadata["positions"]), np.arange(len(_X)),
            len(clean), config,
        )
        temporal_plan = {
            key: value for key, value in partition.items()
            if not key.endswith("_indices")
        }
        indices = {
            key: [int(value) for value in partition[key]]
            for key in ("train_indices", "validation_indices", "test_indices")
        }
        design = {
            **config.to_dict(),
            "protocol_id": f"FIRST_{dataset['name']}_{arm}",
            "feature_set": "fc1_validated",
            "feature_cols": list(features),
        }
        frozen = FrozenDesign(
            design=design, design_hash=content_sha256(design),
            temporal_plan=temporal_plan,
            dataset_sha256=str(dataset["dataset_hash"]),
            code_identity_hash=str(code["source_hash"]),
            instrument_identity_hash=protocol_identity()["identity_hash"],
        )
        arms[arm] = {
            "design": design, "frozen": frozen.to_dict(),
            "design_hash": frozen.design_hash,
            "indices": indices,
        }
    hypothesis = {
        "statement": (
            "Las características seleccionadas aportan información verificable para "
            "anticipar la clase de dirección a 5 barras frente a un baseline de "
            "clase mayoritaria, bajo el protocolo congelado y sin usar test para decisions."
        ),
        "falsifiable": True,
        "target": {
            "kind": "direction", "horizon": int(horizon), "vol_mult": float(vol_mult),
            "classes": ("down", "neutral", "up"),
            "definition": (
                "Etiqueta de dirección existente en ml_training.make_labels: "
                "umbral de volatilidad vol_mult sobre retorno futuro de horizon barras; "
                "clases 0=down, 1=neutral, 2=up."
            ),
        },
        "decision_instant": candidate.get("decision_instant", "CLOSE"),
        "information_available": (
            "Solo features con disponibilidad verificada en el instante de decisión; "
            "sin cierre de la barra de decisión en OPEN."
        ),
        "baseline": "DummyClassifier(strategy='most_frequent') sobre el mismo conjunto de features",
        "candidate_model": "LogisticRegression con hiperparámetros congelados de TrainingConfig",
        "primary_metrics": ("accuracy", "balanced_accuracy", "macro_f1", "roc_auc"),
        "refutation_conditions": (
            "El intervalo por bloques de la diferencia candidato-baseline en balanced accuracy "
            "cruza cero, o la ventaja no es estable entre segmentos, o la cobertura verificada "
            "es insuficiente, o el test muestra degradación frente al baseline."
        ),
    }
    decision_criteria = {
        POSITIVE_EVIDENCE: (
            "Diferencia fuera de muestra frente al baseline con CI por bloques "
            "enteramente positiva, estabilidad temporal y comparabilidad válida."
        ),
        NEGATIVE_EVIDENCE: (
            "Diferencia fuera de muestra con CI enteramente negativa y supuestos cumplidos."
        ),
        INCONCLUSIVE: (
            "CI cruza cero, muestra insuficiente, cobertura baja o inestabilidad temporal."
        ),
        INVALID_EXPERIMENT: (
            "Contradicción de hashes, evidencia, partición, disponibilidad o protocolo; "
            "uso de test en decisiones; o ejecución fuera del diseño congelado."
        ),
    }
    spec: dict[str, Any] = {
        "schema_version": 1,
        "spec_version": SPEC_VERSION,
        "spec_kind": SPEC_KIND,
        "dataset": dict(dataset),
        "hypothesis": hypothesis,
        "candidate": dict(candidate),
        "arms": arms,
        "shared_configuration": {
            "target": hypothesis["target"], "horizon": int(horizon),
            "vol_mult": float(vol_mult), "train_fraction": float(train_fraction),
            "validation_fraction": float(validation_fraction),
            "gap": int(gap), "embargo": int(embargo), "seed": int(seed),
            "walk_forward_training": False,
        },
        "metrics": list(SECONDARY_METRICS),
        "statistical_parameters": dict(DEFAULT_STATISTICAL_PARAMETERS),
        "decision_criteria": decision_criteria,
        "execution_gate": GATE_BLOCKED,
        "code_identity": code,
        "identity": spec_identity(),
        "limitations": (
            "La especificación no ejecuta entrenamiento ni produce predicciones.",
            "Experimento 24 y la campaña A/B/C no se reutilizan como este experimento.",
            "Métricas de clasificación no implican rentabilidad.",
            "El test permanece aislado de selección, configuración y ajuste.",
        ),
    }
    digest = content_sha256({
        "dataset": dataset, "candidate": candidate, "arms": arms,
        "hypothesis": hypothesis, "shared_configuration": spec["shared_configuration"],
        "metrics": spec["metrics"],
        "statistical_parameters": spec["statistical_parameters"],
        "decision_criteria": decision_criteria,
        "code_identity": code, "identity": spec["identity"],
        "limitations": spec["limitations"],
    })
    spec["spec_id"] = f"{RECORD_PREFIX}{digest[:16]}"
    spec["frozen_hash"] = content_sha256(spec)
    return spec


ALLOWED_SPEC_KEYS = {
    "schema_version", "spec_version", "spec_kind", "dataset", "hypothesis",
    "candidate", "arms", "shared_configuration", "metrics",
    "statistical_parameters", "decision_criteria", "execution_gate",
    "code_identity", "identity", "limitations", "spec_id", "frozen_hash",
    "design_hash",
}


def verify_frozen_spec(
    spec: Mapping[str, Any], *, frame: pd.DataFrame | None = None
) -> dict[str, Any]:
    """Recompute every identity and fail closed on any contradiction."""

    checks: dict[str, Any] = {}
    unknown = sorted(set(spec) - ALLOWED_SPEC_KEYS)
    checks["no_unknown_fields"] = not unknown
    checks["kind"] = spec.get("spec_kind") == SPEC_KIND
    checks["schema"] = spec.get("schema_version") == 1
    checks["identity"] = spec.get("identity") == spec_identity()
    checks["statistical_parameters"] = (
        set(spec.get("statistical_parameters") or {})
        == set(DEFAULT_STATISTICAL_PARAMETERS)
    )
    checks["gate_known"] = spec.get("execution_gate") in (
        GATE_BLOCKED, GATE_READY, GATE_INVALID, GATE_EXECUTION_COMPLETED,
    )

    payload = dict(spec)
    payload.pop("frozen_hash", None)
    payload.pop("design_hash", None)
    checks["frozen_hash"] = bool(spec.get("frozen_hash")) and (
        content_sha256(payload) == spec.get("frozen_hash")
    )
    digest = content_sha256({
        "dataset": spec.get("dataset"), "candidate": spec.get("candidate"),
        "arms": spec.get("arms"), "hypothesis": spec.get("hypothesis"),
        "shared_configuration": spec.get("shared_configuration"),
        "metrics": spec.get("metrics"),
        "statistical_parameters": spec.get("statistical_parameters"),
        "decision_criteria": spec.get("decision_criteria"),
        "code_identity": spec.get("code_identity"),
        "identity": spec.get("identity"), "limitations": spec.get("limitations"),
    })
    checks["spec_id"] = f"{RECORD_PREFIX}{digest[:16]}" == spec.get("spec_id")

    arms = spec.get("arms") or {}
    checks["two_arms"] = set(arms) == {"baseline", "candidate"}
    checks["arm_hashes"] = bool(arms) and all(
        content_sha256(arm.get("design") or {}) == arm.get("design_hash")
        for arm in arms.values()
    )
    baseline, candidate = arms.get("baseline") or {}, arms.get("candidate") or {}
    checks["same_indices"] = bool(baseline) and baseline.get("indices") == candidate.get("indices")
    checks["same_features"] = bool(baseline) and (
        (baseline.get("design") or {}).get("feature_cols")
        == (candidate.get("design") or {}).get("feature_cols")
    )
    shared = ("target", "horizon", "vol_mult", "train_fraction",
              "validation_fraction", "gap", "embargo", "seed")
    checks["same_configuration"] = bool(baseline) and all(
        (baseline.get("design") or {}).get(key) == (candidate.get("design") or {}).get(key)
        for key in shared
    )
    checks["no_walk_forward"] = bool(baseline) and all(
        (arm.get("design") or {}).get("walk_forward") is False
        for arm in arms.values()
    )
    checks["fc1_feature_set"] = bool(baseline) and all(
        (arm.get("design") or {}).get("feature_set") == "fc1_validated"
        for arm in arms.values()
    )
    if frame is not None:
        computed = mlt.dataset_sha256(mlt.validate_ohlcv(frame))
        checks["dataset_hash"] = computed == (spec.get("dataset") or {}).get("dataset_hash")
    else:
        checks["dataset_hash"] = bool((spec.get("dataset") or {}).get("dataset_hash"))
    checks["candidate_linked"] = all(
        (spec.get("candidate") or {}).get(key)
        for key in ("fc1_id", "fs1_id", "fb1_id", "pv1_id")
    )
    checks["gate_not_completed_without_training"] = not (
        spec.get("execution_gate") == GATE_EXECUTION_COMPLETED
        and not (spec.get("candidate") or {}).get("training_ids")
    )

    failed = [key for key, value in checks.items() if not value]
    status = GATE_INVALID if failed else TEMPORAL_VERIFIED
    return {
        "status": status, "checks": checks, "failed": failed,
        "unknown_fields": unknown,
        "note": "Verificación computable desde el contenido canónico recuperado.",
    }


def load_verified_spec(
    store: ProtocolStore, report_id: str, *, frame: pd.DataFrame | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load a stored SPE1 and verify its full identity before use."""

    content = store.load_report(report_id)["content"]
    spec = content.get("frozen_design") or {}
    verification = verify_frozen_spec(spec, frame=frame)
    if verification["status"] != TEMPORAL_VERIFIED:
        raise SpecificationError(f"stored SPE1 failed verification: {verification['failed']}")
    return spec, verification


def execution_authorization(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Independent gate: BLOCKED/INVALID can never authorize execution."""

    verification = verify_frozen_spec(spec)
    gate = spec.get("execution_gate")
    if gate == GATE_BLOCKED:
        return _status(GATE_BLOCKED, "la especificación fue congelada como BLOCKED")
    if gate == GATE_INVALID:
        return _status(GATE_INVALID, "especificación marcada como INVALID")
    if gate == GATE_EXECUTION_COMPLETED:
        return _status(GATE_EXECUTION_COMPLETED, "el experimento ya fue ejecutado")
    if verification["status"] != TEMPORAL_VERIFIED:
        return _status(GATE_INVALID, f"verificación fallida: {verification['failed']}")
    if gate != GATE_READY:
        return _status(GATE_BLOCKED, f"compuerta desconocida: {gate}")
    return {
        "status": GATE_READY,
        "checks": verification["checks"],
        "note": "Autorización técnica; no constituye autorización para ejecutar ahora.",
    }


def authorize_ready_spec(
    spec: Mapping[str, Any],
    *,
    chain_stores: Mapping[str, Any] | None = None,
    dataset_hash: str | None = None,
) -> dict[str, Any]:
    """Transition BLOCKED -> READY only after full verification and chain."""

    verification = verify_frozen_spec(spec)
    if verification["status"] != TEMPORAL_VERIFIED:
        return _status(GATE_INVALID, f"verificación fallida: {verification['failed']}")
    candidate = spec.get("candidate") or {}
    if not all(
        candidate.get(key)
        for key in ("fc1_id", "fs1_id", "fb1_id", "pv1_id", "pf1_id")
    ):
        return _status(GATE_BLOCKED, "evidencia de candidato incompleta")
    if chain_stores is None:
        return _status(GATE_BLOCKED, "verify_chain() es obligatoria para autorizar READY")
    instant = str(candidate.get("decision_instant") or "CLOSE").upper()
    chain = evidence_chain.verify_chain(
        fc1_id=str(candidate["fc1_id"]),
        dataset_hash=dataset_hash or (spec.get("dataset") or {}).get("dataset_hash") or "",
        manifest_hash=candidate.get("feature_manifest_hash") or "",
        require_av2=instant == "OPEN",
        expected_spec_id=str(spec.get("spec_id") or ""),
        **dict(chain_stores),
    )
    if chain["status"] != evidence_chain.VERIFIED:
        return {
            "status": GATE_INVALID if chain["status"] == evidence_chain.INVALID else GATE_BLOCKED,
            "reason": f"verify_chain={chain['status']}",
            "chain": chain,
        }
    updated = dict(spec)
    updated["execution_gate"] = GATE_READY
    payload = dict(updated)
    payload.pop("frozen_hash", None)
    payload.pop("design_hash", None)
    updated["frozen_hash"] = content_sha256(payload)
    authorization = ReadyAuthorization.from_chain(
        updated, chain,
        dataset_hash=dataset_hash or (spec.get("dataset") or {}).get("dataset_hash") or "",
    )
    return {
        "status": GATE_READY, "spec": updated,
        "authorization": authorization.to_dict(),
    }


def build_protocol_report(
    spec: Mapping[str, Any], *, decision: str = GATE_BLOCKED
) -> ProtocolReport:
    """Wrap the frozen spec in the existing ProtocolReport for ProtocolStore."""

    frozen_design = dict(spec)
    frozen_design["design_hash"] = spec["frozen_hash"]
    return ProtocolReport(
        protocol_id=str(spec["spec_id"]),
        frozen_design=frozen_design,
        decision=decision,
        training_id=None,
        dataset_sha256=str((spec.get("dataset") or {}).get("dataset_hash") or ""),
        temporal=dict((spec.get("arms") or {}).get("baseline", {}).get("frozen", {})
                      .get("temporal_plan", {})),
        evidence=(
            {
                "conclusion": "Especificación congelada antes de cualquier entrenamiento",
                "status": "OBSERVED",
                "checks": {
                    "no_training_executed": True,
                    "two_arms_shared_configuration": True,
                    "candidate_evidence_complete": True,
                },
            },
        ),
        warnings=(),
        limitations=tuple(spec.get("limitations") or ()),
        analyzer_identity=protocol_identity(),
    )


def verify_ready_authorization(
    spec: Mapping[str, Any],
    authorization: Mapping[str, Any] | None,
    *,
    chain_stores: Mapping[str, Any] | None = None,
    dataset_hash: str | None = None,
) -> dict[str, Any]:
    """Verify the identity and provenance of a READY authorization."""

    if not authorization:
        return _status(GATE_BLOCKED, "READY requiere autorización verificable")
    payload = dict(authorization)
    declared = payload.pop("authorization_hash", None)
    expected = content_sha256({"salt": AUTHORIZATION_SALT, **payload})
    if declared != expected:
        return _status(GATE_INVALID, "authorization_hash mismatch")
    candidate = spec.get("candidate") or {}
    actual_hash = dataset_hash or (spec.get("dataset") or {}).get("dataset_hash")
    bindings = {
        "spec_id": payload.get("spec_id") == spec.get("spec_id"),
        "spec_frozen_hash": payload.get("spec_frozen_hash") == spec.get("frozen_hash"),
        "dataset_hash": payload.get("dataset_hash") == actual_hash,
        "manifest_hash": payload.get("manifest_hash") == candidate.get("feature_manifest_hash"),
        "candidate_id": payload.get("candidate_id") == candidate.get("fc1_id"),
        "selection_id": payload.get("selection_id") == candidate.get("fs1_id"),
        "chain_status": payload.get("chain_status") == evidence_chain.VERIFIED,
        "chain_result_hash": bool(payload.get("chain_result_hash")),
    }
    failed = [key for key, value in bindings.items() if not value]
    if failed:
        return {"status": GATE_INVALID, "failed": failed}
    # A valid hash plus matching bindings is not enough: READY always requires
    # a real, complete chain verified at this moment.  Missing/incomplete stores
    # are BLOCKED (never READY), while contradictory evidence is INVALID above.
    if chain_stores is None or not dict(chain_stores):
        return _status(GATE_BLOCKED, "READY requiere chain_stores reales y no vacíos")
    if not all(key in chain_stores for key in (
        "fc1_store", "fs1_store", "fb1_store", "pv1_store",
        "fd1_store", "pf1_store", "av2_store",
    )):
        return _status(GATE_BLOCKED, "chain_stores incompletos")
    chain = evidence_chain.verify_chain(
        fc1_id=str(candidate.get("fc1_id")),
        dataset_hash=str(actual_hash or ""),
        manifest_hash=str(candidate.get("feature_manifest_hash") or ""),
        require_av2=str(candidate.get("decision_instant") or "CLOSE").upper() == "OPEN",
        expected_spec_id=str(spec.get("spec_id") or ""),
        **dict(chain_stores),
    )
    if chain["status"] != evidence_chain.VERIFIED:
        return {
            "status": GATE_BLOCKED,
            "reason": f"verify_chain={chain['status']}",
        }
    if content_sha256(chain.get("links") or {}) != payload.get("chain_result_hash"):
        return _status(GATE_INVALID, "authorization chain_result_hash mismatch")
    return {"status": GATE_READY, "checks": bindings}


def persist_specification(
    spec: Mapping[str, Any],
    store: ProtocolStore,
    *,
    decision: str = GATE_BLOCKED,
    authorization: Mapping[str, Any] | None = None,
    chain_stores: Mapping[str, Any] | None = None,
    dataset_hash: str | None = None,
) -> Path:
    verification = verify_frozen_spec(spec)
    if verification["status"] != TEMPORAL_VERIFIED:
        raise SpecificationError(f"cannot persist unverified spec: {verification['failed']}")
    if decision not in (GATE_BLOCKED, GATE_READY, GATE_INVALID):
        raise SpecificationError(f"unsupported decision: {decision}")
    if decision == GATE_READY:
        # READY is never granted by hash integrity or by a ReadyAuthorization
        # object alone.  Real stores must be supplied and the chain re-verified
        # at this exact moment.
        if chain_stores is None:
            raise SpecificationError(
                "READY requiere chain_stores reales; ReadyAuthorization no los sustituye"
            )
        if not dict(chain_stores):
            raise SpecificationError("READY requiere una cadena de Store no vacía")
        def authorize_at_write() -> dict[str, Any]:
            return verify_ready_authorization(
                spec, authorization, chain_stores=chain_stores,
                dataset_hash=dataset_hash or (spec.get("dataset") or {}).get("dataset_hash"),
            )

        auth = authorize_at_write()
        if auth["status"] != GATE_READY:
            raise SpecificationError(
                f"READY rejected: {auth.get('reason') or auth.get('failed')}"
            )
        # The generic ProtocolStore.save_report deliberately rejects SPE1 READY.
        # Only this gate, after verifying authorization and the real chain, uses
        # the store's write boundary.  The boundary re-verifies immediately
        # before writing; no caller-supplied verifier or boolean is accepted.
        return store._write(
            build_protocol_report(spec, decision=decision),
            authorization=authorization,
            chain_stores=chain_stores,
            dataset_hash=dataset_hash or (spec.get("dataset") or {}).get("dataset_hash"),
        )
    return store.save_report(build_protocol_report(spec, decision=decision))


def list_frozen_specifications(store: ProtocolStore) -> list[dict[str, Any]]:
    """Read-only view of SPE1 specs stored through the protocol store."""

    result = []
    for report_id in store.list_reports():
        content = store.load_report(report_id)["content"]
        frozen = content.get("frozen_design") or {}
        if frozen.get("spec_kind") != SPEC_KIND:
            continue
        result.append({
            "report_id": report_id,
            "spec_id": frozen.get("spec_id"),
            "decision": content.get("decision"),
            "dataset": (frozen.get("dataset") or {}).get("name"),
            "candidate": (frozen.get("candidate") or {}).get("fc1_id"),
            "decision_instant": (frozen.get("candidate") or {}).get("decision_instant"),
            "frozen_hash": frozen.get("frozen_hash"),
        })
    return result
