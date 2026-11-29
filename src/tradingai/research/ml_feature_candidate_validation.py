"""Independent validation of feature-selection candidates.

Consumes Feature Engineering R1, Diagnostics R1, Selection R1, Evidence Binding
R1 and Partition Verification R1.  It decides whether a candidate is
structurally consistent, temporally usable and sufficiently documented.  It
never trains, predicts, or treats structural validity as predictive skill.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe
from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256
from tradingai.research.ml_temporal_contract import VERIFIED as TEMPORAL_VERIFIED

VALIDATION_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "FC1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

VALIDATED = "VALIDATED"
VALIDATED_WITH_WARNINGS = "VALIDATED_WITH_WARNINGS"
INVALID = "INVALID"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

DEFAULT_CRITERIA: dict[str, Any] = {
    "min_coverage": 0.80,
    "min_usable_observations": 30,
    "min_segment_coverage": 0.50,
    "correlation_warning": 0.95,
    "n_segments": 4,
}


class CandidateValidationError(Exception):
    """Base error for candidate validation."""


class DuplicateValidationError(CandidateValidationError):
    """Raised when a validation record already exists."""


class CorruptValidationError(CandidateValidationError):
    """Raised when a stored validation record fails validation."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


def _parse(value: Any) -> pd.Timestamp | None:
    try:
        result = pd.Timestamp(str(value))
    except (TypeError, ValueError):
        return None
    return None if pd.isna(result) else None if pd.isna(result) else result


def _evidence_status(payload: Mapping[str, Any] | None, key: str = "status") -> str | None:
    if payload is None:
        return None
    return str(payload.get(key) or "")


# ---------------------------------------------------------------------------
# Structural validation
# ---------------------------------------------------------------------------


def structural_validation(
    candidate: Mapping[str, Any],
    *,
    manifest: fe.FeatureManifest,
    selection: Mapping[str, Any],
    diagnostics: Mapping[str, Any],
) -> dict[str, Any]:
    features = list(candidate.get("features") or [])
    names = set(manifest.names)
    problems: list[str] = []
    if not features:
        problems.append("candidato sin features")
    if len(features) != len(set(features)):
        problems.append("nombres de features duplicados")
    unknown = [name for name in features if name not in names]
    if unknown:
        problems.append(f"features desconocidas: {unknown}")
    if features != sorted(set(features)):
        problems.append("orden de columnas no determinista")
    if selection.get("feature_manifest_hash") != manifest.manifest_hash:
        problems.append("hash de manifiesto inconsistente entre FS1 y manifiesto real")
    if diagnostics.get("feature_manifest_hash") != manifest.manifest_hash:
        problems.append("hash de manifiesto inconsistente en el diagnóstico")
    excluded = {
        name for name, item in (diagnostics.get("quality") or {}).items()
        if item.get("status") == "NOT_VERIFIABLE"
    }
    present_excluded = sorted(set(features) & excluded)
    if present_excluded:
        problems.append(f"features no verificables presentes: {present_excluded}")
    eligibility = (selection.get("eligibility") or {}).get("features") or {}
    ineligible = [
        name for name in features
        if name in eligibility and eligibility[name]["status"] in (
            "NOT_VERIFIABLE", "EXCLUDED_BY_CONFIGURATION",
        )
    ]
    if ineligible:
        problems.append(f"features no elegibles en el candidato: {ineligible}")
    expected_hashes = {item.get("set_hash") for item in selection.get("candidates") or []}
    if features and candidate.get("set_hash") not in expected_hashes:
        problems.append("el candidato no pertenece a los conjuntos registrados en FS1")
    if candidate.get("set_hash") != content_sha256(sorted(set(features))):
        problems.append("set_hash no coincide con el conjunto ordenado")
    return (
        _status(INVALID, "; ".join(problems)) if problems
        else {"status": VALIDATED, "n_features": len(features)}
    )


# ---------------------------------------------------------------------------
# Temporal validation
# ---------------------------------------------------------------------------


def temporal_availability_validation(
    candidate: Mapping[str, Any],
    *,
    built: fe.FeatureEngineeringResult,
    horizon: int | None,
    training_end: Any,
) -> dict[str, Any]:
    availability = built.availability.get("features", {})
    instant = built.availability.get("decision_instant")
    if instant not in ("OPEN", "CLOSE"):
        return _status(NOT_VERIFIABLE, "instante de decisión no verificado")
    end = _parse(training_end)
    results: dict[str, Any] = {}
    for name in candidate.get("features") or []:
        item = availability.get(name)
        if item is None:
            results[name] = _status(NOT_VERIFIABLE, "sin declaración de disponibilidad")
            continue
        definition = next(
            (definition for definition in built.manifest.definitions
             if definition.name == name), None
        )
        if definition is None or definition.lookback < 1:
            results[name] = _status(NOT_VERIFIABLE, "lookback no documentado")
            continue
        reasons: list[str] = []
        if item.get("status") != TEMPORAL_VERIFIED:
            reasons.append(f"disponibilidad {item.get('status')}")
        if definition.availability != "CLOSE":
            reasons.append("disponibilidad no declarada al cierre de barra")
        results[name] = (
            {"status": VALIDATED, "lookback": definition.lookback,
             "available_at": definition.availability}
            if not reasons else _status(NOT_VERIFIABLE, "; ".join(reasons))
        )
    statuses = {item["status"] for item in results.values()}
    return {
        "status": INVALID if INVALID in statuses else
                  NOT_VERIFIABLE if NOT_VERIFIABLE in statuses else VALIDATED,
        "decision_instant": instant,
        "training_end": end.isoformat() if end else None,
        "features": results,
        "note": "No se infiere disponibilidad a partir del nombre de la feature.",
    }


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------


def coverage_validation(
    candidate: Mapping[str, Any],
    *,
    frame: pd.DataFrame,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    params = {**DEFAULT_CRITERIA, **(criteria or {})}
    features = sorted({name for name in candidate.get("features") or [] if name in frame.columns})
    if not features:
        return _status(INSUFFICIENT_EVIDENCE, "sin features presentes en el frame")
    numeric = frame[features].apply(pd.to_numeric, errors="coerce").replace(
        [np.inf, -np.inf], np.nan
    )
    valid = np.isfinite(numeric.to_numpy(dtype=float, na_value=np.nan)).all(axis=1)
    n_total = len(frame)
    n_usable = int(valid.sum())
    coverage = float(n_usable / n_total) if n_total else 0.0
    per_feature = {
        name: {
            "n_valid": int(numeric[name].notna().sum()),
            "coverage": float(numeric[name].notna().sum() / n_total) if n_total else 0.0,
        }
        for name in features
    }
    segments = []
    n_segments = int(params["n_segments"])
    if n_total >= n_segments * 2:
        edges = np.linspace(0, n_total, n_segments + 1).astype(int)
        for index in range(n_segments):
            block = valid[edges[index]:edges[index + 1]]
            segments.append({
                "segment": index + 1,
                "n": len(block),
                "coverage": float(block.mean()) if len(block) else 0.0,
            })
    low_segments = [
        item for item in segments if item["coverage"] < float(params["min_segment_coverage"])
    ]
    status = VALIDATED
    reasons: list[str] = []
    if n_usable < int(params["min_usable_observations"]):
        status = INSUFFICIENT_EVIDENCE
        reasons.append("observaciones conjuntas insuficientes")
    elif coverage < float(params["min_coverage"]):
        status = VALIDATED_WITH_WARNINGS
        reasons.append("cobertura conjunta baja")
    if low_segments:
        if status == VALIDATED:
            status = VALIDATED_WITH_WARNINGS
        reasons.append(f"segmentos con cobertura baja: {len(low_segments)}")
    return {
        "status": status,
        "n_features": len(features),
        "n_total": n_total,
        "n_usable": n_usable,
        "n_discarded": n_total - n_usable,
        "joint_coverage": coverage,
        "per_feature": per_feature,
        "segments": segments,
        "reasons": reasons,
        "note": "No se rellenan NaN ni se usan particiones de validación o test.",
    }


# ---------------------------------------------------------------------------
# Redundancy and stability
# ---------------------------------------------------------------------------


def redundancy_validation(
    candidate: Mapping[str, Any],
    *,
    diagnostics: Mapping[str, Any],
    manifest: fe.FeatureManifest,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    params = {**DEFAULT_CRITERIA, **(criteria or {})}
    features = list(candidate.get("features") or [])
    families = {
        item.name: item.category for item in manifest.definitions
    }
    present_families = sorted({families.get(name, "unknown") for name in features})
    groups = (diagnostics.get("redundancy") or {}).get("pairs") or []
    chosen = set(features)
    pairs = [
        pair for pair in groups
        if pair.get("left") in chosen and pair.get("right") in chosen
        and abs(pair.get("pearson") or 0.0) >= float(params["correlation_warning"])
    ]
    return {
        "status": VALIDATED,
        "n_families": len(present_families),
        "families": present_families,
        "n_high_correlation_pairs": len(pairs),
        "pairs": pairs[:20],
        "concentration": {
            family: sum(1 for name in features if families.get(name) == family)
            for family in present_families
        },
        "note": (
            "Menor correlación no implica mayor capacidad predictiva; "
            "la diversidad es descriptiva."
        ),
    }


def stability_validation(
    candidate: Mapping[str, Any],
    *,
    diagnostics: Mapping[str, Any],
    coverage: Mapping[str, Any],
) -> dict[str, Any]:
    features = list(candidate.get("features") or [])
    drift = (diagnostics.get("drift") or {}).get("changes") or {}
    stability = (diagnostics.get("stability") or {}).get("variation") or {}
    warnings: list[str] = []
    per_feature: dict[str, Any] = {}
    for name in features:
        drifted = [item for item in drift.get(name, []) if item.get("status") == fd.WARNING]
        deltas = [
            item for item in stability.get(name, [])
            if item.get("mean_delta") is not None and abs(item["mean_delta"]) > 0.5
        ]
        if drifted or deltas:
            warnings.append(name)
        per_feature[name] = {
            "drift_segments": [item.get("to") for item in drifted],
            "large_mean_shifts": len(deltas),
        }
    low_segments = [
        item for item in coverage.get("segments", [])
        if item["coverage"] < 0.50
    ]
    status = VALIDATED_WITH_WARNINGS if warnings or low_segments else VALIDATED
    return {
        "status": status,
        "features_with_warnings": warnings,
        "per_feature": per_feature,
        "low_coverage_segments": low_segments,
        "note": "El drift se conserva como advertencia; no excluye automáticamente.",
    }


# ---------------------------------------------------------------------------
# Evidence and orchestration
# ---------------------------------------------------------------------------


def evidence_completeness_validation(
    *,
    selection: Mapping[str, Any] | None,
    binding: Mapping[str, Any] | None,
    partition_verification: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if selection is None or binding is None or partition_verification is None:
        return _status(NOT_VERIFIABLE, "faltan FS1, FB1 o PV1")
    binding_status = _evidence_status(binding)
    partition_status = _evidence_status(partition_verification)
    if binding_status == INVALID or partition_status == INVALID:
        return {
            "status": INVALID,
            "binding_status": binding_status,
            "partition_status": partition_status,
            "reason": "evidencia de procedencia contradicha",
        }
    if binding_status != VALIDATED and binding_status != "VERIFIED":
        return _status(NOT_VERIFIABLE, f"FB1 en estado {binding_status}")
    if partition_status != "VERIFIED" and partition_status != VALIDATED:
        return _status(NOT_VERIFIABLE, f"PV1 en estado {partition_status}")
    return {
        "status": VALIDATED,
        "selection_id": selection.get("selection_id"),
        "binding_id": binding.get("binding_id"),
        "partition_verification_id": partition_verification.get("verification_id"),
    }


def validate_candidate(
    candidate: Mapping[str, Any],
    *,
    built: fe.FeatureEngineeringResult,
    diagnostics: Mapping[str, Any],
    selection: Mapping[str, Any],
    binding: Mapping[str, Any] | None,
    partition_verification: Mapping[str, Any] | None,
    dataset_hash: str | None = None,
    horizon: int | None = None,
    training_end: Any = None,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate one candidate against all five consumed evidence layers."""

    params = {**DEFAULT_CRITERIA, **(criteria or {})}
    checks = {
        "structural": structural_validation(
            candidate, manifest=built.manifest, selection=selection,
            diagnostics=diagnostics,
        ),
        "temporal": temporal_availability_validation(
            candidate, built=built, horizon=horizon, training_end=training_end,
        ),
        "coverage": coverage_validation(
            candidate, frame=built.frame, criteria=params
        ),
        "redundancy": redundancy_validation(
            candidate, diagnostics=diagnostics, manifest=built.manifest, criteria=params
        ),
        "stability": stability_validation(
            candidate, diagnostics=diagnostics,
            coverage=coverage_validation(candidate, frame=built.frame, criteria=params),
        ),
        "profile_consistency": _profile_consistency(candidate, selection, built),
        "evidence": evidence_completeness_validation(
            selection=selection, binding=binding,
            partition_verification=partition_verification,
        ),
    }
    if dataset_hash is not None and selection.get("dataset_hash") not in (None, dataset_hash):
        checks["structural"] = _status(INVALID, "dataset_hash distinto al de la selección")
    statuses = {item["status"] for item in checks.values()}
    if INVALID in statuses:
        final = INVALID
    elif INSUFFICIENT_EVIDENCE in statuses:
        final = INSUFFICIENT_EVIDENCE
    elif NOT_VERIFIABLE in statuses:
        final = NOT_VERIFIABLE
    elif VALIDATED_WITH_WARNINGS in statuses:
        final = VALIDATED_WITH_WARNINGS
    else:
        final = VALIDATED
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "validation_version": VALIDATION_VERSION,
        "selection_id": selection.get("selection_id"),
        "binding_id": (binding or {}).get("binding_id"),
        "partition_verification_id": (partition_verification or {}).get("verification_id"),
        "dataset_hash": dataset_hash or selection.get("dataset_hash"),
        "feature_manifest_hash": built.manifest.manifest_hash,
        "features": sorted(candidate.get("features") or []),
        "parameters": dict(params),
        "diagnostics_id": diagnostics.get("diagnostics_id"),
        "diagnostics_sha256": diagnostics.get("result_sha256"),
        "thresholds": dict(diagnostics.get("thresholds") or {}),
        "period": {
            "start": str(built.frame["timestamp"].iloc[0]) if "timestamp" in built.frame else None,
            "end": (str(training_end) if training_end is not None else None),
        },
        "checks": checks,
        "warnings": [
            f"{name}: {item.get('reason') or item.get('reasons')}"
            for name, item in checks.items()
            if item["status"] in (VALIDATED_WITH_WARNINGS, NOT_VERIFIABLE, INSUFFICIENT_EVIDENCE)
        ],
        "status": final,
        "identity": feature_candidate_validation_identity(),
        "limitations": (
            "La validación estructural no implica capacidad predictiva ni rentabilidad.",
            "No se usan observaciones de validación o test.",
            "No se entrenan modelos ni se generan predicciones.",
        ),
        "note": "Determina si el candidato es técnicamente utilizable para un experimento futuro.",
    }
    digest = content_sha256({
        "selection_id": record["selection_id"],
        "features": record["features"],
        "checks": checks,
        "parameters": params,
        "diagnostics_id": record["diagnostics_id"],
        "diagnostics_sha256": record["diagnostics_sha256"],
        "thresholds": record["thresholds"],
    })
    record["validation_id"] = f"{RECORD_PREFIX}{digest[:16]}"
    record["result_sha256"] = content_sha256(record)
    return record


def _profile_consistency(
    candidate: Mapping[str, Any],
    selection: Mapping[str, Any],
    built: fe.FeatureEngineeringResult,
) -> dict[str, Any]:
    source = candidate.get("source")
    if source == "existing_profile":
        name = candidate.get("name", "").split(":", 1)[-1]
        expected = sorted(set(fe.PROFILES.get(name, ())))
        declared = sorted(candidate.get("features") or [])
        if declared != expected:
            return _status(INVALID, "el perfil referenciado no coincide con el candidato")
        return {"status": VALIDATED, "profile": name}
    if built.manifest.feature_set not in (selection.get("profile_id"), None):
        return _status(INVALID, "perfil del manifiesto distinto al de la selección")
    return {"status": VALIDATED, "profile": selection.get("profile_id")}


def compare_candidates(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Describe differences without ranking or selecting a winner."""

    rows = []
    for record in records:
        coverage = record.get("checks", {}).get("coverage", {})
        redundancy = record.get("checks", {}).get("redundancy", {})
        rows.append({
            "validation_id": record.get("validation_id"),
            "status": record.get("status"),
            "n_features": len(record.get("features") or []),
            "joint_coverage": coverage.get("joint_coverage"),
            "n_usable": coverage.get("n_usable"),
            "n_families": redundancy.get("n_families"),
            "n_high_correlation_pairs": redundancy.get("n_high_correlation_pairs"),
            "warnings": len(record.get("warnings") or []),
        })
    return {
        "status": VALIDATED,
        "candidates": rows,
        "note": (
            "No se ordena por rendimiento predictivo ni se selecciona automáticamente "
            "un ganador."
        ),
    }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def candidate_validation_root() -> Path:
    explicit = os.environ.get("TRADINGAI_FEATURE_CANDIDATE_VALIDATION_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "feature_candidate_validation").resolve()


class FeatureCandidateValidationStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else candidate_validation_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("candidate validation root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid validation id")
        path = (self.root / f"{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("validation path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = dict(record)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["validation_id"]))
        if path.exists():
            raise DuplicateValidationError(f"validation already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_fc1_", suffix=".json", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(canonical_bytes(payload))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()
        return path

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptValidationError(f"unreadable validation: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptValidationError("unsupported validation schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "validation_id" not in content:
            raise CorruptValidationError("missing validation content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptValidationError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise CandidateValidationError(f"validation not found: {record_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def feature_candidate_validation_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "validation_version": VALIDATION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "statuses": [
            VALIDATED, VALIDATED_WITH_WARNINGS, INVALID,
            NOT_VERIFIABLE, INSUFFICIENT_EVIDENCE,
        ],
        "checks": (
            "structural", "temporal", "coverage", "redundancy",
            "stability", "profile_consistency", "evidence",
        ),
        "requires": ("FB1_VERIFIED", "PV1_VERIFIED"),
        "predictive_claim": False,
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
