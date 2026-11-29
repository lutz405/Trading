"""Evidence binding for feature selection R1 selections.

A free-form ``partition="train"`` declaration is never sufficient.  This module
binds each FS1 selection to a DatasetIdentity derived from the dataset bytes, a
PartitionEvidence produced by the real ``ml_training.temporal_partition``
component, the FeatureDiagnosticsResult it consumed, the FeatureManifest and the
selection record itself.  Any demonstrable contradiction is INVALID; missing
provenance is NOT_VERIFIABLE and is never upgraded by caller statements.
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
from typing import Any, cast

import pandas as pd

from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_selection as fs
from tradingai.research import ml_training as mlt
from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256
from tradingai.research.ml_temporal_contract import infer_bar_duration

BINDING_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "FB1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

VERIFIED = "VERIFIED"
INVALID = "INVALID"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class BindingError(Exception):
    """Base error for evidence binding."""


class DuplicateBindingError(BindingError):
    """Raised when a binding record already exists."""


class CorruptBindingError(BindingError):
    """Raised when a stored binding record fails validation."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


def _stamp(value: Any) -> pd.Timestamp | None:
    try:
        result = pd.Timestamp(str(value))
    except (TypeError, ValueError):
        return None
    return None if pd.isna(result) else result


def partition_component_identity() -> str:
    """Hash the real component that builds train/validation/test partitions."""

    return hashlib.sha256(Path(mlt.__file__).read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Dataset identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DatasetIdentity:
    dataset_hash: str
    dataset_identity: str
    n_observations: int
    start_timestamp: str
    end_timestamp: str
    sampling_frequency_seconds: float | None
    source_id: str
    manifest_identity: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_hash": self.dataset_hash,
            "dataset_identity": self.dataset_identity,
            "n_observations": self.n_observations,
            "start_timestamp": self.start_timestamp,
            "end_timestamp": self.end_timestamp,
            "sampling_frequency_seconds": self.sampling_frequency_seconds,
            "source_id": self.source_id,
            "manifest_identity": self.manifest_identity,
        }


def build_dataset_identity(
    df: pd.DataFrame,
    *,
    source_id: str,
    manifest: fe.FeatureManifest,
) -> DatasetIdentity:
    """Derive identity from actual dataset bytes and timestamps."""

    if df.empty:
        raise BindingError("empty dataset")
    dataset_hash = mlt.dataset_sha256(df)
    stamps = [_stamp(value) for value in df["timestamp"]]
    if any(stamp is None for stamp in stamps):
        raise BindingError("invalid dataset timestamps")
    valid = [stamp for stamp in stamps if stamp is not None]
    duration = infer_bar_duration(valid)
    payload = {
        "dataset_hash": dataset_hash,
        "n_observations": len(df),
        "start_timestamp": valid[0].isoformat(),
        "end_timestamp": valid[-1].isoformat(),
        "sampling_frequency_seconds": (
            float(duration.total_seconds()) if duration is not None else None
        ),
        "source_id": source_id,
        "manifest_identity": manifest.manifest_hash,
    }
    return DatasetIdentity(**payload, dataset_identity=content_sha256(payload))


# ---------------------------------------------------------------------------
# Partition evidence from the real component
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PartitionEvidence:
    partition_id: str
    dataset_hash: str
    train_positions: tuple[int, ...]
    train_start_position: int
    train_end_position: int
    train_start_timestamp: str
    train_end_timestamp: str
    n_observations: int
    gap: int
    embargo: int
    policy: dict[str, Any]
    component_identity: str
    evidence_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "partition_id": self.partition_id,
            "dataset_hash": self.dataset_hash,
            "train_positions": list(self.train_positions),
            "train_start_position": self.train_start_position,
            "train_end_position": self.train_end_position,
            "train_start_timestamp": self.train_start_timestamp,
            "train_end_timestamp": self.train_end_timestamp,
            "n_observations": self.n_observations,
            "gap": self.gap,
            "embargo": self.embargo,
            "policy": dict(self.policy),
            "component_identity": self.component_identity,
            "evidence_sha256": self.evidence_sha256,
        }


def partition_evidence_from_component(
    partition: Mapping[str, Any],
    *,
    timestamps: Sequence[Any],
    dataset_hash: str,
    component_identity: str | None = None,
) -> PartitionEvidence:
    """Convert the real ``temporal_partition`` output into verifiable evidence."""

    component = component_identity or partition_component_identity()
    positions = tuple(int(value) for value in partition.get("train_indices") or [])
    if not positions:
        raise BindingError("partition has no train observations")
    if max(positions) >= len(timestamps):
        raise BindingError("train indices exceed dataset timestamps")
    payload = {
        "dataset_hash": dataset_hash,
        "train_positions": list(positions),
        "train_start_position": min(positions),
        "train_end_position": int(partition["train_end_position"]),
        "train_start_timestamp": str(timestamps[min(positions)]),
        "train_end_timestamp": str(timestamps[max(positions)]),
        "n_observations": len(positions),
        "gap": int(partition["gap"]),
        "embargo": int(partition["embargo"]),
        "policy": {
            "label_purge_satisfied": bool(partition.get("label_purge_satisfied")),
            "validation_start_position": partition.get("validation_start_position"),
            "validation_end_position": partition.get("validation_end_position"),
            "test_start_position": partition.get("test_start_position"),
        },
        "component_identity": component,
    }
    return PartitionEvidence(
        partition_id="PT-" + content_sha256(payload)[:16],
        dataset_hash=str(payload["dataset_hash"]),
        train_positions=positions,
        train_start_position=cast(int, payload["train_start_position"]),
        train_end_position=cast(int, payload["train_end_position"]),
        train_start_timestamp=str(payload["train_start_timestamp"]),
        train_end_timestamp=str(payload["train_end_timestamp"]),
        n_observations=len(positions),
        gap=cast(int, payload["gap"]),
        embargo=cast(int, payload["embargo"]),
        policy=cast(dict[str, Any], payload["policy"]),
        component_identity=component,
        evidence_sha256=content_sha256(payload),
    )


# ---------------------------------------------------------------------------
# Verification steps
# ---------------------------------------------------------------------------


def dataset_identity_verification(
    dataset: DatasetIdentity,
    *,
    selection: Mapping[str, Any],
    diagnostics: Mapping[str, Any],
) -> dict[str, Any]:
    if selection.get("dataset_hash") != dataset.dataset_hash:
        return _status(INVALID, "el FS1 declara un dataset_hash distinto")
    if diagnostics.get("dataset_hash") != dataset.dataset_hash:
        return _status(INVALID, "el diagnóstico usa un dataset distinto")
    return {
        "status": VERIFIED,
        "dataset_hash": dataset.dataset_hash,
        "dataset_identity": dataset.dataset_identity,
        "n_observations": dataset.n_observations,
        "sampling_frequency_seconds": dataset.sampling_frequency_seconds,
    }


def partition_provenance_verification(
    evidence: PartitionEvidence,
    *,
    dataset: DatasetIdentity,
    declared_partition: str | None,
) -> dict[str, Any]:
    if evidence.component_identity != partition_component_identity():
        return _status(INVALID, "la evidencia no proviene del componente real de partición")
    if evidence.dataset_hash != dataset.dataset_hash:
        return _status(INVALID, "la partición corresponde a otro dataset")
    if declared_partition not in (None, "train"):
        return _status(INVALID, "la selección declara una partición no autorizada")
    if not evidence.policy.get("label_purge_satisfied"):
        return _status(NOT_VERIFIABLE, "política de purge no verificada")
    return {
        "status": VERIFIED,
        "partition_id": evidence.partition_id,
        "component_identity": evidence.component_identity,
        "n_train_observations": evidence.n_observations,
        "gap": evidence.gap, "embargo": evidence.embargo,
        "note": "La partición fue producida por ml_training.temporal_partition.",
    }


def temporal_boundary_verification(
    evidence: PartitionEvidence,
    *,
    selection: Mapping[str, Any],
    diagnostics: Mapping[str, Any],
) -> dict[str, Any]:
    declared_end = _stamp((selection.get("selection_period") or {}).get("end"))
    evidence_end = _stamp(evidence.train_end_timestamp)
    diagnostics_end = _stamp((diagnostics.get("temporal_range") or {}).get("end"))
    if declared_end is None or evidence_end is None or diagnostics_end is None:
        return _status(INSUFFICIENT_EVIDENCE, "falta algún límite temporal verificable")
    if declared_end != evidence_end:
        return _status(INVALID, "el cierre declarado difiere del cierre real de entrenamiento")
    if diagnostics_end > evidence_end:
        return _status(INVALID, "el diagnóstico incluye observaciones posteriores al corte")
    return {
        "status": VERIFIED,
        "train_end_timestamp": evidence_end.isoformat(),
        "diagnostics_end_timestamp": diagnostics_end.isoformat(),
        "train_end_position": evidence.train_end_position,
    }


def diagnostics_scope_verification(
    diagnostics: Mapping[str, Any],
    *,
    selection: Mapping[str, Any],
    evidence: PartitionEvidence,
    manifest: fe.FeatureManifest,
) -> dict[str, Any]:
    if diagnostics.get("diagnostics_id") != selection.get("diagnostics_id"):
        return _status(INVALID, "el FS1 referencia un diagnostics_id distinto")
    if diagnostics.get("feature_manifest_hash") != selection.get("feature_manifest_hash"):
        return _status(INVALID, "manifiesto distinto entre diagnóstico y selección")
    if diagnostics.get("feature_manifest_hash") != manifest.manifest_hash:
        return _status(INVALID, "el manifiesto real no coincide con el diagnosticado")
    if int(diagnostics.get("n_observations") or 0) != evidence.n_observations:
        return _status(INVALID, "el diagnóstico no cubre exactamente las observaciones de train")
    if diagnostics.get("profile_id") != selection.get("profile_id"):
        return _status(INVALID, "perfil distinto entre diagnóstico y selección")
    return {
        "status": VERIFIED,
        "diagnostics_id": diagnostics.get("diagnostics_id"),
        "feature_manifest_hash": manifest.manifest_hash,
        "n_observations": evidence.n_observations,
        "profile_id": selection.get("profile_id"),
    }


def manifest_consistency_verification(
    manifest: fe.FeatureManifest,
    *,
    selection: Mapping[str, Any],
) -> dict[str, Any]:
    if selection.get("feature_manifest_hash") != manifest.manifest_hash:
        return _status(INVALID, "hash de manifiesto inconsistente")
    if not manifest.names:
        return _status(INSUFFICIENT_EVIDENCE, "manifiesto sin features")
    return {
        "status": VERIFIED,
        "manifest_hash": manifest.manifest_hash,
        "n_features": len(manifest.names),
        "version": manifest.version,
    }


def selection_integrity_verification(
    selection: Mapping[str, Any],
    *,
    diagnostics: Mapping[str, Any],
    manifest: fe.FeatureManifest,
    built: fe.FeatureEngineeringResult,
) -> dict[str, Any]:
    rest = {key: value for key, value in selection.items() if key != "result_sha256"}
    if selection.get("result_sha256") != content_sha256(rest):
        return _status(INVALID, "el FS1 fue modificado después de su generación")
    criteria = {**fs.DEFAULT_CRITERIA, **(selection.get("criteria") or {})}
    eligibility = fs.eligibility_analysis(built, diagnostics, criteria=criteria)
    groups = fs.redundancy_group_analysis(diagnostics, criteria=criteria)
    expected = fs.subset_generation(built, eligibility, groups, criteria=criteria)
    expected_hashes = {item["set_hash"] for item in expected}
    actual_hashes = {item.get("set_hash") for item in selection.get("candidates") or []}
    if expected_hashes != actual_hashes:
        return _status(INVALID, "los candidatos no coinciden con las reglas registradas")
    for candidate in selection.get("candidates") or []:
        for name in candidate.get("features") or []:
            if name not in manifest.names:
                return _status(INVALID, f"feature desconocida en candidato: {name}")
            if eligibility["features"][name]["status"] in (
                fs.NOT_VERIFIABLE_STATUS, fs.EXCLUDED_BY_CONFIGURATION,
            ):
                return _status(INVALID, f"candidato contiene feature no elegible: {name}")
    return {
        "status": VERIFIED,
        "n_candidates": len(actual_hashes),
        "selection_hash": selection.get("result_sha256"),
        "note": "Los conjuntos se reconstruyen de forma determinista desde la evidencia.",
    }


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def build_binding(
    *,
    selection: Mapping[str, Any],
    dataset: DatasetIdentity | None,
    evidence: PartitionEvidence | None,
    diagnostics: Mapping[str, Any] | None,
    manifest: fe.FeatureManifest | None,
    built: fe.FeatureEngineeringResult | None,
    declared_partition: str | None = None,
    partition_verification: Mapping[str, Any] | None = None,
    require_partition_reconstruction: bool = False,
) -> dict[str, Any]:
    """Bind an FS1 to real provenance; missing inputs never become VERIFIED."""

    checks: dict[str, Any] = {}
    if dataset is None or evidence is None or diagnostics is None \
            or manifest is None or built is None:
        checks["dataset_identity"] = _status(NOT_VERIFIABLE, "falta DatasetIdentity")
        checks["partition_provenance"] = _status(NOT_VERIFIABLE, "falta PartitionEvidence")
        checks["temporal_boundary"] = _status(INSUFFICIENT_EVIDENCE, "evidencia incompleta")
        checks["diagnostics_scope"] = _status(NOT_VERIFIABLE, "falta diagnóstico")
        checks["manifest_consistency"] = _status(NOT_VERIFIABLE, "falta manifiesto")
        checks["selection_integrity"] = _status(NOT_VERIFIABLE, "faltan entradas de reconstrucción")
        checks["partition_reconstruction"] = _status(
            NOT_VERIFIABLE, "sin verificación de reconstrucción"
        )
        overall = NOT_VERIFIABLE
    else:
        checks["dataset_identity"] = dataset_identity_verification(
            dataset, selection=selection, diagnostics=diagnostics
        )
        checks["partition_provenance"] = partition_provenance_verification(
            evidence, dataset=dataset, declared_partition=declared_partition
        )
        checks["temporal_boundary"] = temporal_boundary_verification(
            evidence, selection=selection, diagnostics=diagnostics
        )
        checks["diagnostics_scope"] = diagnostics_scope_verification(
            diagnostics, selection=selection, evidence=evidence, manifest=manifest
        )
        checks["manifest_consistency"] = manifest_consistency_verification(
            manifest, selection=selection
        )
        checks["selection_integrity"] = selection_integrity_verification(
            selection, diagnostics=diagnostics, manifest=manifest, built=built
        )
        if partition_verification is not None:
            checks["partition_reconstruction"] = dict(partition_verification)
        elif require_partition_reconstruction:
            checks["partition_reconstruction"] = _status(
                NOT_VERIFIABLE, "se requiere reconstrucción verificada de la partición"
            )
        statuses = {item["status"] for item in checks.values()}
        if INVALID in statuses:
            overall = INVALID
        elif INSUFFICIENT_EVIDENCE in statuses:
            overall = INSUFFICIENT_EVIDENCE
        elif NOT_VERIFIABLE in statuses:
            overall = NOT_VERIFIABLE
        else:
            overall = VERIFIED

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "binding_version": BINDING_VERSION,
        "selection_id": selection.get("selection_id"),
        "selection_sha256": selection.get("result_sha256"),
        "diagnostics_id": selection.get("diagnostics_id"),
        "feature_manifest_hash": selection.get("feature_manifest_hash"),
        "dataset_hash": selection.get("dataset_hash"),
        "dataset_identity": dataset.dataset_identity if dataset else None,
        "partition_id": evidence.partition_id if evidence else None,
        "partition_evidence_sha256": evidence.evidence_sha256 if evidence else None,
        "temporal_boundaries": {
            "start": evidence.train_start_timestamp if evidence else None,
            "end": evidence.train_end_timestamp if evidence else None,
        },
        "status": overall,
        "partition_reconstruction_required": bool(require_partition_reconstruction),
        "checks": checks,
        "reasons": [
            f"{name}: {item.get('reason') or item['status']}"
            for name, item in checks.items()
            if item["status"] != VERIFIED
        ],
        "identity": feature_selection_evidence_identity(),
        "limitations": (
            "Una declaración manual de partición nunca sustituye a la evidencia del componente.",
            "El binding describe procedencia, no capacidad predictiva ni rentabilidad.",
            "Las selecciones históricas sin evidencia permanecen como NOT_VERIFIABLE.",
        ),
        "note": "Generado sin entrenamiento, predicción ni modificación de artefactos previos.",
    }
    digest = content_sha256({
        "selection_id": record["selection_id"],
        "dataset_identity": record["dataset_identity"],
        "partition_id": record["partition_id"],
        "status": overall,
        "checks": checks,
    })
    record["binding_id"] = f"{RECORD_PREFIX}{digest[:16]}"
    record["result_sha256"] = content_sha256(record)
    return record


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def evidence_root() -> Path:
    explicit = os.environ.get("TRADINGAI_FEATURE_SELECTION_EVIDENCE_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "feature_selection_evidence").resolve()


class FeatureSelectionEvidenceStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else evidence_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("evidence root must be a directory")

    def _path(self, binding_id: str) -> Path:
        if not isinstance(binding_id, str) or not ID_PATTERN.fullmatch(binding_id):
            raise ValueError("invalid binding id")
        path = (self.root / f"{binding_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("evidence path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = dict(record)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["binding_id"]))
        if path.exists():
            raise DuplicateBindingError(f"binding already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_fb1_", suffix=".json", delete=False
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
            raise CorruptBindingError(f"unreadable binding: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptBindingError("unsupported binding schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "binding_id" not in content:
            raise CorruptBindingError("missing binding content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptBindingError("content hash mismatch")
        return payload

    def load(self, binding_id: str) -> dict[str, Any]:
        path = self._path(binding_id)
        if not path.exists():
            raise BindingError(f"binding not found: {binding_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def feature_selection_evidence_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "binding_version": BINDING_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "statuses": [VERIFIED, INVALID, NOT_VERIFIABLE, INSUFFICIENT_EVIDENCE],
        "partition_component": "tradingai.research.ml_training.temporal_partition",
        "partition_component_sha256": partition_component_identity(),
        "checks": (
            "dataset_identity", "partition_provenance", "temporal_boundary",
            "diagnostics_scope", "manifest_consistency", "selection_integrity",
        ),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
