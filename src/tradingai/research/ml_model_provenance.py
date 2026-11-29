"""Verifiable provenance for ML models, calibrators and decisions.

This infrastructure registers the *actual persisted bytes* of every model and
calibrator, binds them to their training partition and fold, and defines a
typed OPEN/CLOSE decision contract.  It never trains, recalibrates or changes
an experiment result.  Historical artifacts are not rewritten.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import joblib
import pandas as pd

PROVENANCE_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "MP-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

OBSERVED = "OBSERVED"
VERIFIED = "VERIFIED"
UNVERIFIED = "UNVERIFIED"
INVALID = "INVALID"

VALID_DECISION_INSTANTS = ("OPEN", "CLOSE")
VALID_FIT_PARTITIONS = ("validation",)
VALID_PROVENANCE_STATUSES = (OBSERVED, VERIFIED, UNVERIFIED, INVALID)


class ProvenanceError(Exception):
    """Base error for model provenance."""


class DuplicateProvenanceError(ProvenanceError):
    """Raised when a provenance record already exists."""


class CorruptProvenanceError(ProvenanceError):
    """Raised when a stored provenance record fails validation."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def strict_bytes(payload: Any) -> bytes:
    return json.dumps(
        _jsonable(payload), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str, allow_nan=False,
    ).encode("utf-8")


def strict_hash(content: Any) -> str:
    return hashlib.sha256(strict_bytes(content)).hexdigest()


def artifact_bytes(artifact: Any) -> bytes:
    """Serialize an estimator/calibrator to bytes for real artifact hashing."""

    buffer = io.BytesIO()
    joblib.dump(artifact, buffer)
    return buffer.getvalue()


def artifact_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class DecisionContract:
    decision_instant: str
    decision_timestamp: str
    feature_available_at: str
    regime_available_at: str | None = None
    prediction_timestamp: str | None = None

    def __post_init__(self) -> None:
        if self.decision_instant not in VALID_DECISION_INSTANTS:
            raise ValueError(f"invalid decision instant: {self.decision_instant}")
        for name in ("decision_timestamp", "feature_available_at"):
            value = getattr(self, name)
            try:
                pd.Timestamp(str(value))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid {name}: {value}") from exc
        if self.decision_instant == "OPEN":
            if pd.Timestamp(self.feature_available_at) >= pd.Timestamp(self.decision_timestamp):
                raise ProvenanceError("OPEN decision requires features available before the decision instant")
        elif pd.Timestamp(self.feature_available_at) > pd.Timestamp(self.decision_timestamp):
            raise ProvenanceError("feature_available_at is after the decision instant")
        if self.regime_available_at:
            if pd.Timestamp(self.regime_available_at) > pd.Timestamp(self.decision_timestamp):
                raise ProvenanceError("regime_available_at is after the decision instant")
            if self.decision_instant == "OPEN" \
                    and pd.Timestamp(self.regime_available_at) >= pd.Timestamp(self.decision_timestamp):
                raise ProvenanceError("OPEN decision cannot use a regime available at the same instant")

    @property
    def contract_id(self) -> str:
        return "DC-" + strict_hash(_jsonable(asdict(self)))[:16]

    def to_dict(self) -> dict[str, Any]:
        payload = _jsonable(asdict(self))
        payload["decision_contract_id"] = self.contract_id
        return payload


def adapt_decision_instant(value: str) -> str:
    """Explicit, validated compatibility adapter for the old free-form value."""

    normalized = str(value).strip().upper()
    if normalized not in VALID_DECISION_INSTANTS:
        raise ValueError(f"unsupported decision instant: {value}")
    return normalized


@dataclass(frozen=True)
class ModelIdentity:
    model_id: str
    training_id: str
    model_type: str
    dataset_hash: str
    feature_hash: str
    target_hash: str
    code_identity_hash: str
    training_partition: str
    training_window: dict[str, Any]
    model_artifact_sha256: str
    model_schema_version: int = SCHEMA_VERSION
    fold_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    feature_candidate: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if self.feature_candidate is None:
            payload.pop("feature_candidate", None)
        return _jsonable(payload)


@dataclass(frozen=True)
class CalibratorProvenance:
    calibrator_id: str
    model_id: str
    calibrator_method: str
    fit_partition: str
    fit_dataset_hash: str
    fit_observation_range: dict[str, Any]
    calibrator_artifact_sha256: str
    calibrator_metadata_hash: str
    class_order: tuple[Any, ...]
    calibration_schema_version: int
    fold_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def __post_init__(self) -> None:
        if self.fit_partition not in VALID_FIT_PARTITIONS:
            raise ProvenanceError("calibrator must be fitted only on validation")

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["class_order"] = list(self.class_order)
        return _jsonable(payload)


def build_model_identity(
    model: Any,
    *,
    training_id: str,
    dataset_hash: str,
    feature_hash: str,
    target_hash: str,
    code_identity_hash: str,
    training_partition: str,
    training_window: Mapping[str, Any],
    fold_id: str | None = None,
    feature_candidate: Mapping[str, Any] | None = None,
) -> ModelIdentity:
    data = artifact_bytes(model)
    digest = artifact_hash(data)
    payload = {
        "training_id": training_id,
        "model_type": type(model).__name__,
        "dataset_hash": dataset_hash,
        "feature_hash": feature_hash,
        "target_hash": target_hash,
        "code_identity_hash": code_identity_hash,
        "training_partition": training_partition,
        "training_window": _jsonable(training_window),
        "model_artifact_sha256": digest,
        "fold_id": fold_id,
    }
    if feature_candidate is not None:
        payload["feature_candidate"] = _jsonable(dict(feature_candidate))
    return ModelIdentity(model_id="MD-" + strict_hash(payload)[:16], **payload)


def build_calibrator_provenance(
    calibrator: Any,
    *,
    model_id: str,
    fit_dataset_hash: str,
    fit_observation_range: Mapping[str, Any],
    fold_id: str | None = None,
) -> CalibratorProvenance:
    if calibrator is None or not getattr(calibrator, "fitted", False):
        raise ProvenanceError("calibrator is not fitted")
    metadata = calibrator.metadata() if hasattr(calibrator, "metadata") else {}
    digest = artifact_hash(artifact_bytes(calibrator))
    payload = {
        "calibrator_id": "CB-" + strict_hash({
            "model_id": model_id,
            "artifact_sha256": digest,
            "fold_id": fold_id,
        })[:16],
        "model_id": model_id,
        "calibrator_method": metadata.get("method") or getattr(calibrator, "method", "none"),
        "fit_partition": "validation",
        "fit_dataset_hash": fit_dataset_hash,
        "fit_observation_range": _jsonable(fit_observation_range),
        "calibrator_artifact_sha256": digest,
        "calibrator_metadata_hash": strict_hash(metadata),
        "class_order": tuple(metadata.get("classes") or getattr(calibrator, "classes", [])),
        "calibration_schema_version": 2,
        "fold_id": fold_id,
    }
    return CalibratorProvenance(**payload)


def provenance_root() -> Path:
    explicit = os.environ.get("TRADINGAI_MODEL_PROVENANCE_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "model_provenance").resolve()


class ModelProvenanceStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else provenance_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("provenance root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid provenance record id")
        path = (self.root / f"{RECORD_PREFIX}{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("provenance path escapes the store root")
        return path

    def save(self, content: dict[str, Any]) -> Path:
        record_id = str(content.get("calibrator_id") or content.get("model_id") or "")
        if not record_id:
            raise ProvenanceError("record requires model_id or calibrator_id")
        payload_content: dict[str, Any] = _jsonable(content)
        payload_content["schema_version"] = SCHEMA_VERSION
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": payload_content,
            "content_sha256": strict_hash(payload_content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(record_id)
        if path.exists():
            raise DuplicateProvenanceError(f"provenance record already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_prov_", suffix=".json", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(strict_bytes(payload))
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
            raise CorruptProvenanceError(f"unreadable provenance record: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptProvenanceError("unsupported provenance schema")
        content = payload.get("content")
        if not isinstance(content, dict):
            raise CorruptProvenanceError("missing provenance content")
        if strict_hash(content) != payload.get("content_sha256"):
            raise CorruptProvenanceError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise ProvenanceError(f"provenance record not found: {record_id}")
        return self._load(path)

    def save_artifact(self, record_id: str, data: bytes) -> Path:
        """Persist the exact bytes whose hash is registered in the record."""

        content = self._load(self._path(record_id))["content"]
        expected = content.get("model_artifact_sha256") or content.get("calibrator_artifact_sha256")
        if artifact_hash(data) != expected:
            raise ProvenanceError("artifact bytes do not match the registered hash")
        path = (self.root / f"{RECORD_PREFIX}{record_id}.joblib").resolve()
        if path.parent != self.root:
            raise ProvenanceError("artifact path escapes the provenance root")
        if path.exists():
            raise DuplicateProvenanceError(f"artifact already exists: {path.name}")
        self._atomic_write(path, data)
        return path

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_prov_", suffix=".joblib", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[len(RECORD_PREFIX):-len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )

    def list_models(self) -> list[dict[str, Any]]:
        return [
            payload["content"] for rid in self.list_records()
            if rid.startswith("MD-") and (payload := self.load(rid))
        ]

    def list_calibrators(self) -> list[dict[str, Any]]:
        return [
            payload["content"] for rid in self.list_records()
            if rid.startswith("CB-") and (payload := self.load(rid))
        ]

    def verify_references(self) -> dict[str, Any]:
        models = {item["model_id"] for item in self.list_models()}
        calibrators = self.list_calibrators()
        errors = [
            f"calibrator {item['calibrator_id']} references unknown model {item['model_id']}"
            for item in calibrators if item["model_id"] not in models
        ]
        return {
            "status": OBSERVED if not errors else INVALID,
            "n_models": len(models), "n_calibrators": len(calibrators), "errors": errors,
        }


def provenance_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "provenance_version": PROVENANCE_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "decision_instants": list(VALID_DECISION_INSTANTS),
        "fit_partitions": list(VALID_FIT_PARTITIONS),
    }
    identity["identity_hash"] = hashlib.sha256(strict_bytes(identity)).hexdigest()
    return identity
