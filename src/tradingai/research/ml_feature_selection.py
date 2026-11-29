"""Research-only feature subset proposals from descriptive evidence.

This module consumes Feature Engineering R1, Feature Diagnostics R1 and
Temporal Contract R2 evidence.  It produces *hypotheses* for a future
experiment: it never trains, predicts, scores predictive capacity, and never
uses validation or test evidence to choose features.  If train-only separation
cannot be demonstrated, it returns NOT_VERIFIABLE and generates no candidates.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe
from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256
from tradingai.research.ml_temporal_contract import NOT_VERIFIABLE, VERIFIED

SELECTION_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "FS1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

ELIGIBLE_FOR_RESEARCH = "ELIGIBLE_FOR_RESEARCH"
ELIGIBLE_WITH_WARNINGS = "ELIGIBLE_WITH_WARNINGS"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
NOT_VERIFIABLE_STATUS = NOT_VERIFIABLE
EXCLUDED_BY_CONFIGURATION = "EXCLUDED_BY_CONFIGURATION"
VALID_STATUSES = (
    ELIGIBLE_FOR_RESEARCH, ELIGIBLE_WITH_WARNINGS, INSUFFICIENT_EVIDENCE,
    NOT_VERIFIABLE_STATUS, EXCLUDED_BY_CONFIGURATION,
)

DEFAULT_CRITERIA: dict[str, Any] = {
    "min_coverage": 0.80,
    "min_valid_observations": 30,
    "correlation_threshold": 0.98,
    "max_alternatives_per_group": 3,
    "max_family_combinations": 6,
    "max_candidates": 32,
    "min_features_per_family": 3,
    "max_stability_delta": 0.50,
    "excluded_features": [],
}


class SelectionError(Exception):
    """Base error for feature selection research."""


class DuplicateSelectionError(SelectionError):
    """Raised when a selection record already exists."""


class CorruptSelectionError(SelectionError):
    """Raised when a stored selection record fails validation."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


# ---------------------------------------------------------------------------
# Temporal separation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SelectionEvidence:
    """Caller-supplied, externally verifiable train-only evidence."""

    partition: str
    train_end_position: int
    train_end_timestamp: str
    n_observations: int
    source: str


def verify_temporal_separation(
    diagnostics: Mapping[str, Any],
    evidence: SelectionEvidence,
) -> dict[str, Any]:
    """Require train-only diagnostics with matching count and time range."""

    if evidence.partition != "train":
        return _status(
            NOT_VERIFIABLE_STATUS,
            "la selección solo puede usar evidencia de entrenamiento",
        )
    observed = int(diagnostics.get("n_observations") or 0)
    if observed != int(evidence.n_observations):
        return _status(
            NOT_VERIFIABLE_STATUS,
            f"el diagnóstico cubre {observed} filas, declaradas {evidence.n_observations}",
        )
    if observed > int(evidence.train_end_position) + 1:
        return _status(
            NOT_VERIFIABLE_STATUS,
            "el diagnóstico incluye observaciones posteriores al corte de entrenamiento",
        )
    end = (diagnostics.get("temporal_range") or {}).get("end")
    try:
        end_stamp = pd.Timestamp(str(end)) if end is not None else None
        declared_stamp = pd.Timestamp(str(evidence.train_end_timestamp))
    except (TypeError, ValueError):
        return _status(NOT_VERIFIABLE_STATUS, "timestamps de evidencia inválidos")
    if end_stamp is None or pd.isna(end_stamp) or pd.isna(declared_stamp) \
            or end_stamp > declared_stamp:
        return _status(
            NOT_VERIFIABLE_STATUS,
            "el periodo del diagnóstico excede el corte temporal de entrenamiento",
        )
    if diagnostics.get("feature_manifest_hash") is None or diagnostics.get("diagnostics_id") is None:
        return _status(NOT_VERIFIABLE_STATUS, "evidencia de procedencia incompleta")
    return {
        "status": VERIFIED,
        "authorized_partition": "train",
        "train_end_position": int(evidence.train_end_position),
        "train_end_timestamp": str(evidence.train_end_timestamp),
        "n_observations": observed,
        "source": evidence.source,
        "note": (
            "Validación y test quedan fuera de la selección; no se usan sus métricas "
            "ni sus estadísticas descriptivas."
        ),
    }


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------


def eligibility_analysis(
    built: fe.FeatureEngineeringResult,
    diagnostics: Mapping[str, Any],
    *,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    params = dict(criteria or DEFAULT_CRITERIA)
    excluded = set(params["excluded_features"])
    availability = built.availability.get("features", {})
    quality = diagnostics.get("quality", {})
    per_feature = diagnostics.get("per_feature", {})
    drift = diagnostics.get("drift", {}).get("changes", {})
    variation = diagnostics.get("stability", {}).get("variation", {})
    families = {
        item.name: item.category for item in built.manifest.definitions
    }
    result: dict[str, Any] = {}
    for name in built.manifest.names:
        reasons: list[str] = []
        warnings: list[str] = []
        if name in excluded:
            result[name] = {
                "status": EXCLUDED_BY_CONFIGURATION, "family": families.get(name),
                "reasons": ["excluida explícitamente por configuración"], "warnings": [],
            }
            continue
        feature_availability = availability.get(name, {})
        if feature_availability.get("status") != VERIFIED:
            result[name] = {
                "status": NOT_VERIFIABLE_STATUS, "family": families.get(name),
                "reasons": ["disponibilidad temporal no verificada"], "warnings": [],
            }
            continue
        stats = per_feature.get(name, {})
        quality_status = quality.get(name, {}).get("status", NOT_VERIFIABLE_STATUS)
        n_valid = int(stats.get("n_valid") or 0)
        coverage = float(stats.get("coverage") or 0.0)
        near_zero = bool(stats.get("near_zero_variance", False))
        drift_warnings = [item for item in drift.get(name, []) if item.get("status") == fd.WARNING]
        deltas = [
            abs(item.get("mean_delta") or 0.0) for item in variation.get(name, [])
            if item.get("mean_delta") is not None
        ]
        unstable = bool(deltas) and max(deltas) > float(params["max_stability_delta"])
        if n_valid < int(params["min_valid_observations"]) or quality_status == fd.INSUFFICIENT_DATA:
            status = INSUFFICIENT_EVIDENCE
            reasons.append("observaciones insuficientes")
        elif quality_status == NOT_VERIFIABLE_STATUS:
            status = NOT_VERIFIABLE_STATUS
            reasons.append("calidad no verificable")
        else:
            status = ELIGIBLE_FOR_RESEARCH
        if coverage < float(params["min_coverage"]):
            warnings.append("cobertura por debajo del umbral")
        if near_zero:
            warnings.append("varianza nula o casi nula")
        if drift_warnings:
            warnings.append("drift detectado (no excluye automáticamente)")
        if unstable:
            warnings.append("inestabilidad temporal entre segmentos")
        if warnings and status == ELIGIBLE_FOR_RESEARCH:
            status = ELIGIBLE_WITH_WARNINGS
        result[name] = {
            "status": status, "family": families.get(name),
            "coverage": coverage, "n_valid": n_valid,
            "near_zero_variance": near_zero,
            "drift_segments": [item["to"] for item in drift_warnings],
            "reasons": reasons, "warnings": warnings,
        }
    counts = {status: sum(1 for item in result.values() if item["status"] == status)
              for status in VALID_STATUSES}
    return {
        "features": result, "counts": counts,
        "note": "La elegibilidad describe evidencia, no utilidad predictiva.",
    }


ELIGIBLE_STATUSES = (ELIGIBLE_FOR_RESEARCH, ELIGIBLE_WITH_WARNINGS)


# ---------------------------------------------------------------------------
# Redundancy groups
# ---------------------------------------------------------------------------


def redundancy_group_analysis(
    diagnostics: Mapping[str, Any],
    *,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    params = dict(criteria or DEFAULT_CRITERIA)
    threshold = float(params["correlation_threshold"])
    pairs = [
        pair for pair in diagnostics.get("redundancy", {}).get("pairs", [])
        if pair.get("status") in (fd.HIGH_CORRELATION, fd.WARNING)
        and max(abs(pair.get("pearson") or 0.0), abs(pair.get("spearman") or 0.0)) >= threshold
    ]
    parent: dict[str, str] = {}

    def find(name: str) -> str:
        parent.setdefault(name, name)
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    for pair in pairs:
        left, right = find(pair["left"]), find(pair["right"])
        if left != right:
            parent[left] = right
    grouped: dict[str, list[str]] = {}
    for name in list(parent):
        grouped.setdefault(find(name), []).append(name)
    groups = [
        {
            "group_id": f"RG-{index + 1:02d}",
            "features": sorted(members),
            "pairs": [
                {
                    "left": pair["left"], "right": pair["right"],
                    "pearson": pair.get("pearson"), "spearman": pair.get("spearman"),
                    "n_valid": pair.get("n_valid"),
                }
                for pair in pairs
                if pair["left"] in members and pair["right"] in members
            ],
        }
        for index, (_, members) in enumerate(sorted(grouped.items()))
        if len(members) > 1
    ]
    return {
        "status": fd.VALID,
        "groups": groups,
        "method": "union_find_on_pairwise_correlations",
        "threshold": threshold,
        "sample": diagnostics.get("redundancy", {}).get("pearson") is not None,
        "period": diagnostics.get("temporal_range"),
        "note": (
            "No se elimina ninguna variable automáticamente; los grupos solo "
            "organizan propuestas alternativas trazables."
        ),
    }


# ---------------------------------------------------------------------------
# Subset generation
# ---------------------------------------------------------------------------


def _candidate(
    name: str,
    features: Sequence[str],
    *,
    source: str,
    rationale: str,
    eligibility: Mapping[str, Any],
    warnings: Sequence[str] = (),
    redundancy_addressed: Sequence[str] = (),
) -> dict[str, Any]:
    selected = tuple(sorted(set(features)))
    included = {feature: eligibility[feature] for feature in selected if feature in eligibility}
    excluded = {
        feature: {
            "status": item["status"],
            "reasons": item["reasons"] + item["warnings"],
        }
        for feature, item in eligibility.items() if feature not in selected
    }
    return {
        "name": name,
        "features": list(selected),
        "n_features": len(selected),
        "set_hash": content_sha256(list(selected)),
        "source": source,
        "rationale": rationale,
        "included": included,
        "excluded": excluded,
        "warnings": list(warnings),
        "redundancy_addressed": list(redundancy_addressed),
        "missing_evidence": [
            feature for feature, item in included.items()
            if item["status"] != ELIGIBLE_FOR_RESEARCH
        ],
        "limitations": (
            "Propuesta descriptiva: no evalúa capacidad predictiva ni rentabilidad.",
        ),
    }


def subset_generation(
    built: fe.FeatureEngineeringResult,
    eligibility: Mapping[str, Any],
    groups: Mapping[str, Any],
    *,
    criteria: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    params = dict(criteria or DEFAULT_CRITERIA)
    features = eligibility["features"]
    eligible = [
        name for name in built.manifest.names
        if features[name]["status"] in ELIGIBLE_STATUSES
    ]
    clean = [
        name for name in eligible if features[name]["status"] == ELIGIBLE_FOR_RESEARCH
    ]
    candidates: list[dict[str, Any]] = []

    def add(name: str, selected: Sequence[str], source: str, rationale: str,
            redundancy: Sequence[str] = ()) -> None:
        candidates.append(_candidate(
            name, selected, source=source, rationale=rationale,
            eligibility=features, redundancy_addressed=redundancy,
        ))

    # Existing profiles kept as explicit references.
    for profile_name in sorted(fe.PROFILES):
        add(
            f"reference:{profile_name}",
            [
                name for name in fe.PROFILES[profile_name]
                if name in features
                and features[name]["status"] not in (
                    NOT_VERIFIABLE_STATUS, EXCLUDED_BY_CONFIGURATION
                )
            ],
            "existing_profile", f"Referencia del perfil versionado {profile_name}.",
        )
    add("all_eligible", eligible, "eligibility", "Todas las features con evidencia suficiente.")
    add("clean_eligible", clean, "eligibility", "Solo features sin advertencias.")

    families = sorted({item["family"] for item in features.values() if item["family"]})
    for family in families:
        members = [name for name in eligible if features[name]["family"] == family]
        if len(members) >= int(params["min_features_per_family"]):
            add(f"family:{family}", members, "family", f"Familia {family}.")

    no_low_coverage = [
        name for name in eligible if features[name]["coverage"] >= float(params["min_coverage"])
    ]
    add("no_low_coverage", no_low_coverage, "coverage", "Descarta cobertura insuficiente.")
    no_flat = [name for name in eligible if not features[name]["near_zero_variance"]]
    add("no_near_zero_variance", no_flat, "variance", "Descarta varianza casi nula.")
    stable = [
        name for name in eligible
        if "inestabilidad temporal entre segmentos" not in features[name]["warnings"]
    ]
    add("stability_prioritized", stable, "stability", "Prioriza estabilidad entre segmentos.")

    grouped = groups.get("groups", [])
    reduced = list(eligible)
    for group in grouped:
        members = [name for name in group["features"] if name in eligible]
        if len(members) > 1:
            for name in members[1:]:
                if name in reduced:
                    reduced.remove(name)
    add("reduced_redundancy", reduced, "redundancy",
        "Un representante por grupo redundante.",
        [group["group_id"] for group in grouped])

    limit_groups = int(params["max_alternatives_per_group"])
    for group in grouped:
        members = [name for name in group["features"] if name in eligible]
        others = [name for name in eligible if name not in members]
        for member in members[:limit_groups]:
            add(
                f"alternative:{group['group_id']}:{member}", others + [member],
                "redundancy_alternative",
                f"Alternativa conservando {member} del grupo {group['group_id']}.",
                [group["group_id"]],
            )

    max_combinations = int(params["max_family_combinations"])
    for index, left in enumerate(families):
        for right in families[index + 1:]:
            if len(candidates) >= max_combinations:
                break
            members = [
                name for name in eligible
                if features[name]["family"] in (left, right)
            ]
            if len(members) >= int(params["min_features_per_family"]):
                add(f"families:{left}+{right}", members, "family_combination",
                    f"Combinación controlada de {left} y {right}.")
        if len(candidates) >= max_combinations:
            break

    seen: set[tuple[str, ...]] = set()
    unique: list[dict[str, Any]] = []
    for candidate in sorted(candidates, key=lambda item: item["name"]):
        signature = tuple(candidate["features"])
        if signature in seen:
            continue
        seen.add(signature)
        unique.append(candidate)
    return unique[: int(params["max_candidates"])]


def selection_explanations(
    eligibility: Mapping[str, Any],
    groups: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "status": fd.VALID,
        "n_candidates": len(candidates),
        "eligibility_summary": eligibility.get("counts", {}),
        "redundancy_groups": [group["group_id"] for group in groups.get("groups", [])],
        "rule": (
            "Cada candidato declara inclusiones, exclusiones, advertencias conservadas, "
            "redundancias atendidas y evidencia faltante. No se usa ninguna métrica de test."
        ),
        "cautions": [
            "La elegibilidad no implica utilidad predictiva.",
            "Un candidato es una hipótesis para un experimento futuro controlado.",
            "La correlación no demuestra redundancia funcional.",
        ],
    }


# ---------------------------------------------------------------------------
# Orchestration and persistence
# ---------------------------------------------------------------------------


def build_selection(
    built: fe.FeatureEngineeringResult,
    diagnostics: Mapping[str, Any],
    *,
    evidence: SelectionEvidence,
    dataset_hash: str | None = None,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an FS1 record; no candidates are produced without train-only proof."""

    params = {**DEFAULT_CRITERIA, **(criteria or {})}
    verification = verify_temporal_separation(diagnostics, evidence)
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "selection_version": SELECTION_VERSION,
        "feature_manifest_hash": built.manifest.manifest_hash,
        "diagnostics_id": diagnostics.get("diagnostics_id"),
        "dataset_hash": dataset_hash,
        "profile_id": built.manifest.feature_set,
        "selection_period": {
            "start": (diagnostics.get("temporal_range") or {}).get("start"),
            "end": evidence.train_end_timestamp,
            "partition": "train",
        },
        "authorized_partition": "train",
        "criteria": params,
        "thresholds": dict(params),
        "temporal_verification": verification,
        "identity": feature_selection_identity(),
        "limitations": (
            "La selección es una hipótesis de investigación, no una conclusión predictiva.",
            "No se usan estadísticas de validación ni de test.",
            "No se entrenan modelos ni se generan predicciones.",
        ),
    }
    if verification["status"] != VERIFIED:
        record.update({
            "eligibility": {}, "redundancy_groups": {}, "candidates": [],
            "explanations": _status(
                NOT_VERIFIABLE_STATUS,
                "sin separación temporal demostrable no se generan candidatos",
            ),
            "note": "No se propone ningún subconjunto.",
        })
    else:
        eligibility = eligibility_analysis(built, diagnostics, criteria=params)
        groups = redundancy_group_analysis(diagnostics, criteria=params)
        candidates = subset_generation(built, eligibility, groups, criteria=params)
        record.update({
            "eligibility": eligibility,
            "redundancy_groups": groups,
            "candidates": candidates,
            "explanations": selection_explanations(eligibility, groups, candidates),
            "note": "Propuestas descriptivas sobre evidencia exclusivamente de entrenamiento.",
        })
    digest = content_sha256({
        "feature_manifest_hash": record["feature_manifest_hash"],
        "diagnostics_id": record["diagnostics_id"],
        "dataset_hash": dataset_hash,
        "criteria": params,
        "temporal": verification,
        "candidates": [item.get("set_hash") for item in record["candidates"]],
    })
    record["selection_id"] = f"{RECORD_PREFIX}{digest[:16]}"
    record["result_sha256"] = content_sha256(record)
    return record


def feature_selection_root() -> Path:
    explicit = os.environ.get("TRADINGAI_FEATURE_SELECTION_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "feature_selection").resolve()


class FeatureSelectionStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else feature_selection_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("feature selection root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid selection id")
        path = (self.root / f"{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("selection path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = dict(record)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["selection_id"]))
        if path.exists():
            raise DuplicateSelectionError(f"selection already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_fs1_", suffix=".json", delete=False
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
            raise CorruptSelectionError(f"unreadable selection: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptSelectionError("unsupported selection schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "selection_id" not in content:
            raise CorruptSelectionError("missing selection content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptSelectionError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise SelectionError(f"selection not found: {record_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def feature_selection_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "selection_version": SELECTION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "eligibility_statuses": list(VALID_STATUSES),
        "default_criteria": dict(DEFAULT_CRITERIA),
        "authorized_partition": "train",
        "predictive_claim": False,
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
