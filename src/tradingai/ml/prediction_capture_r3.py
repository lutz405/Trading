"""Prediction Capture R3 — capture evidence at the exact prediction moment.

R3 records probabilities as produced: base probabilities and, when the caller
applies the existing calibrator at capture time, calibrated probabilities.  It
never estimates or reconstructs calibrated probabilities, never trains and
never recalibrates.  Regimes are accepted only with a proven availability
timestamp that is not later than the prediction timestamp.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.research.ml_temporal_contract import NOT_VERIFIABLE, VERIFIED

CAPTURE_R3_VERSION = "1.0.0"
SCHEMA_VERSION = 3
RECORD_SUFFIX = ".json"
CAPTURE_PREFIX = "PC3-"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
NOT_AVAILABLE = "NOT_AVAILABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

VALID_PARTITIONS = ("train", "validation", "test", "walk_forward")
VALID_CALIBRATION_STATUSES = (OBSERVED, NOT_AVAILABLE)
VALID_REGIME_SOURCES = (NOT_AVAILABLE, "causal_at_prediction", "unknown_at_prediction")
PROBABILITY_TOLERANCE = 1e-6


class CaptureR3Error(Exception):
    """Base error for R3 capture."""


class DuplicateCaptureR3Error(CaptureR3Error):
    """Raised when a capture already exists."""


class CorruptCaptureR3Error(CaptureR3Error):
    """Raised when a stored capture fails validation."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        _jsonable(payload), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str, allow_nan=False,
    ).encode("utf-8")


def content_sha256(content: Any) -> str:
    return hashlib.sha256(canonical_bytes(content)).hexdigest()


@dataclass(frozen=True)
class PredictionCaptureR3:
    experiment_id: str | None = None
    training_id: str | None = None
    model_id: str | None = None
    dataset_hash: str | None = None
    code_identity_hash: str | None = None
    target_hash: str | None = None
    feature_hash: str | None = None
    observation_index: int | None = None
    timestamp: str | None = None
    prediction_timestamp: str | None = None
    decision_timestamp: str | None = None
    decision_contract_id: str | None = None
    model_artifact_sha256: str | None = None
    calibrator_artifact_sha256: str | None = None
    temporal_validation_status: str | None = None
    partition: str | None = None
    fold_id: str | None = None
    true_label: int | float | None = None
    predicted_label: int | float | None = None
    base_probabilities: dict[str, float] = field(default_factory=dict)
    calibrated_probabilities: dict[str, float] = field(default_factory=dict)
    calibration_status: str = NOT_AVAILABLE
    calibrator_id: str | None = None
    regime_label: str | None = None
    regime_source: str = NOT_AVAILABLE
    regime_available_at: str | None = None
    feature_candidate_id: str | None = None
    feature_candidate_hash: str | None = None
    evidence_status: str = OBSERVED

    def __post_init__(self) -> None:
        if self.partition is not None and self.partition not in VALID_PARTITIONS:
            raise ValueError(f"invalid partition: {self.partition}")
        if self.calibration_status not in VALID_CALIBRATION_STATUSES:
            raise ValueError(f"invalid calibration status: {self.calibration_status}")
        if self.regime_source not in VALID_REGIME_SOURCES:
            raise ValueError(f"invalid regime source: {self.regime_source}")
        for label in (self.true_label, self.predicted_label):
            if label is not None and isinstance(label, (int, float)) and not np.isfinite(float(label)):
                raise ValueError("labels must be finite")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def _class_key(label: Any) -> str:
    if isinstance(label, (int, float, np.integer, np.floating)) and float(label).is_integer():
        return str(int(label))
    return str(label)


def validate_probabilities(
    probabilities: Mapping[Any, Any] | None,
    *,
    classes: tuple[Any, ...],
    tolerance: float = PROBABILITY_TOLERANCE,
) -> dict[str, Any]:
    """Validate class order, dimensions, finite values, range and sum."""

    if not probabilities:
        return {"status": NOT_AVAILABLE, "reason": "sin probabilidades capturadas"}
    expected = [_class_key(label) for label in classes]
    keys = [_class_key(label) for label in probabilities]
    if keys != expected:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "reason": f"orden/clases inesperado: {keys} != {expected}",
        }
    values: list[float] = []
    for key in expected:
        raw = next(value for label, value in probabilities.items() if _class_key(label) == key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return {"status": INSUFFICIENT_EVIDENCE, "reason": f"probabilidad no numérica: {key}"}
        value = float(raw)
        if not np.isfinite(value) or not 0.0 <= value <= 1.0:
            return {"status": INSUFFICIENT_EVIDENCE, "reason": f"probabilidad inválida: {key}"}
        values.append(value)
    total = sum(values)
    if abs(total - 1.0) > tolerance:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "reason": f"suma de probabilidades {total:.8f} fuera de tolerancia",
        }
    return {"status": OBSERVED, "n_classes": len(values), "sum": total}


def calibrator_artifact_sha256(calibrator: Any) -> str | None:
    """Hash the serialized calibrator; distinct from metadata identity."""

    import io

    import joblib

    if calibrator is None or not getattr(calibrator, "fitted", False):
        return None
    buffer = io.BytesIO()
    joblib.dump(calibrator, buffer)
    return hashlib.sha256(buffer.getvalue()).hexdigest()


def calibrator_identity(
    calibrator: Any,
    *,
    fit_partition: str,
    calibration_source_sha256: str,
    artifact_sha256: str | None = None,
) -> dict[str, Any]:
    """Identify a calibrator and prove it was fitted only on validation."""

    if fit_partition != "validation":
        raise CaptureR3Error("el calibrador debe haberse ajustado exclusivamente con validation")
    if calibrator is None or not getattr(calibrator, "fitted", False):
        raise CaptureR3Error("el calibrador no está ajustado")
    metadata = calibrator.metadata() if hasattr(calibrator, "metadata") else {}
    identity: dict[str, Any] = {
        "calibrator_version": CAPTURE_R3_VERSION,
        "method": metadata.get("method") or getattr(calibrator, "method", "none"),
        "classes": [_class_key(label) for label in (metadata.get("classes") or [])],
        "n_calibrators": metadata.get("n_calibrators"),
        "fit_partition": fit_partition,
        "calibration_source_sha256": calibration_source_sha256,
        "artifact_sha256": artifact_sha256 or calibrator_artifact_sha256(calibrator),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity


def causal_regimes_at_open(
    regimes: pd.Series,
    timestamps: pd.Series | list[str],
    *,
    frame_timestamps: pd.Series | None = None,
) -> dict[int, dict[str, Any]]:
    """Map observation positions to regimes provably known at bar open.

    A prediction executed at the open of bar ``i`` may only use the regime of
    the last completed bar ``i-1``.  The regime of bar ``i`` is computed from
    its close and is therefore not available yet.  No value is inferred for
    the first row.
    """

    stamps = list(frame_timestamps if frame_timestamps is not None else timestamps)
    if len(stamps) != len(regimes):
        raise CaptureR3Error("regimes and timestamps have different lengths")
    parsed = [pd.Timestamp(str(value)) for value in stamps]
    if any(stamp.tzinfo is None for stamp in parsed) or any(
        parsed[index] >= parsed[index + 1] for index in range(len(parsed) - 1)
    ):
        raise CaptureR3Error("timestamps must be UTC and strictly increasing")

    result: dict[int, dict[str, Any]] = {}
    for position in range(len(regimes)):
        if position == 0:
            continue
        label = regimes.iloc[position - 1]
        if pd.isna(label):
            continue
        result[position] = {
            "regime_label": str(label),
            "regime_source": (
                "unknown_at_prediction" if str(label) == "unknown" else "causal_at_prediction"
            ),
            "regime_available_at": parsed[position - 1].isoformat(),
            "prediction_timestamp": parsed[position].isoformat(),
        }
    return result


def capture_predictions(
    *,
    experiment_id: str | None,
    training_id: str | None,
    model_id: str | None,
    dataset_hash: str | None,
    code_identity_hash: str | None,
    target_hash: str | None,
    feature_hash: str | None,
    timestamps: list[str] | None,
    observation_indices: list[int] | None,
    partition: str,
    fold_id: str | None,
    true_labels: Any,
    predicted_labels: Any,
    base_probabilities: Any,
    classes: tuple[Any, ...],
    calibrated_probabilities: Any = None,
    calibration_status: str = NOT_AVAILABLE,
    calibrator_id: str | None = None,
    regimes: Mapping[int, dict[str, Any]] | None = None,
    decision_instant: str = "close",
    model_artifact_sha256: str | None = None,
    calibrator_artifact_sha256: str | None = None,
    temporal_contracts: Mapping[int, Any] | None = None,
    enforce_temporal: bool = False,
    feature_candidate_id: str | None = None,
    feature_candidate_hash: str | None = None,
) -> list[dict[str, Any]]:
    """Capture already-computed predictions with strict provenance."""

    if partition not in VALID_PARTITIONS:
        raise CaptureR3Error(f"invalid partition: {partition}")
    instant = str(decision_instant).upper()
    if instant not in ("OPEN", "CLOSE"):
        raise CaptureR3Error(f"invalid decision instant: {decision_instant}")
    if calibration_status not in VALID_CALIBRATION_STATUSES:
        raise CaptureR3Error(f"invalid calibration status: {calibration_status}")
    truth = list(true_labels)
    predicted = list(predicted_labels)
    if len(truth) != len(predicted):
        raise CaptureR3Error("true and predicted labels have different lengths")
    base = np.asarray(base_probabilities, dtype=float) if base_probabilities is not None else None
    calibrated = np.asarray(calibrated_probabilities, dtype=float) \
        if calibrated_probabilities is not None else None
    if base is not None and base.shape != (len(truth), len(classes)):
        raise CaptureR3Error("base probabilities have wrong dimensions")
    if calibrated is not None and calibrated.shape != (len(truth), len(classes)):
        raise CaptureR3Error("calibrated probabilities have wrong dimensions")
    if calibrated is not None and calibration_status != OBSERVED:
        raise CaptureR3Error("calibrated probabilities require calibration_status=OBSERVED")
    if calibration_status == OBSERVED and calibrated is None:
        raise CaptureR3Error("calibration_status OBSERVED requires calibrated probabilities")

    rows: list[dict[str, Any]] = []
    for position in range(len(truth)):
        base_vector = {
            _class_key(label): float(base[position, index]) for index, label in enumerate(classes)
        } if base is not None else {}
        cal_vector = {
            _class_key(label): float(calibrated[position, index]) for index, label in enumerate(classes)
        } if calibrated is not None else {}
        base_check = validate_probabilities(base_vector, classes=classes)
        cal_check = validate_probabilities(cal_vector, classes=classes)
        status = OBSERVED if base_check["status"] == OBSERVED else INSUFFICIENT_EVIDENCE
        timestamp = timestamps[position] if timestamps and position < len(timestamps) else None
        observation_index = observation_indices[position] \
            if observation_indices and position < len(observation_indices) else None
        regime = (regimes or {}).get(position, {})
        available_at = regime.get("regime_available_at")
        if available_at and timestamp:
            available = pd.Timestamp(available_at)
            decision = pd.Timestamp(timestamp)
            too_late = available > decision if instant == "CLOSE" else available >= decision
            if too_late:
                regime = {}
        contract = (temporal_contracts or {}).get(position)
        if contract is not None:
            contract_status = str(
                contract.get("temporal_validation_status", NOT_AVAILABLE)
                if isinstance(contract, dict)
                else getattr(contract, "temporal_validation_status", NOT_AVAILABLE)
            )
            contract_id = str(
                contract.get("decision_contract_id", "")
                if isinstance(contract, dict)
                else getattr(contract, "decision_contract_id", "")
            )
            if contract_status != VERIFIED:
                status = NOT_AVAILABLE if contract_status == NOT_VERIFIABLE else INSUFFICIENT_EVIDENCE
        else:
            contract_id = "DC-" + content_sha256({
                "decision_instant": instant,
                "decision_timestamp": timestamp,
                "prediction_timestamp": timestamp,
            })[:16]
            contract_status = None
        if enforce_temporal and contract_status != VERIFIED:
            # Enforcement R2: without a VERIFIED derived contract the row can
            # never be accepted as valid evidence.
            status = NOT_AVAILABLE if contract_status == NOT_VERIFIABLE else INSUFFICIENT_EVIDENCE
        rows.append(
            PredictionCaptureR3(
                experiment_id=experiment_id, training_id=training_id, model_id=model_id,
                dataset_hash=dataset_hash, code_identity_hash=code_identity_hash,
                target_hash=target_hash, feature_hash=feature_hash,
                observation_index=observation_index, timestamp=timestamp,
                prediction_timestamp=timestamp, decision_timestamp=timestamp,
                decision_contract_id=contract_id,
                temporal_validation_status=contract_status,
                model_artifact_sha256=model_artifact_sha256,
                calibrator_artifact_sha256=calibrator_artifact_sha256,
                partition=partition, fold_id=fold_id,
                true_label=truth[position], predicted_label=predicted[position],
                base_probabilities=base_vector, calibrated_probabilities=cal_vector,
                calibration_status=calibration_status if cal_check["status"] == OBSERVED else NOT_AVAILABLE,
                calibrator_id=calibrator_id,
                regime_label=regime.get("regime_label"),
                regime_source=regime.get("regime_source", NOT_AVAILABLE),
                regime_available_at=regime.get("regime_available_at"),
                feature_candidate_id=feature_candidate_id,
                feature_candidate_hash=feature_candidate_hash,
                evidence_status=status,
            ).to_dict()
        )
    return rows


def capture_root() -> Path:
    explicit = os.environ.get("TRADINGAI_PREDICTION_CAPTURE_R3_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "prediction_capture_r3").resolve()


class PredictionCaptureStoreR3:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else capture_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("capture root must be a directory")

    def _path(self, training_id: str) -> Path:
        if not isinstance(training_id, str) or not ID_PATTERN.fullmatch(training_id):
            raise ValueError("invalid training id for capture")
        path = (self.root / f"{CAPTURE_PREFIX}{training_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("capture path escapes the store root")
        return path

    def save(self, capture: dict[str, Any]) -> Path:
        training_id = str(capture.get("training_id") or "")
        rows = capture.get("predictions")
        if not training_id or not isinstance(rows, list):
            raise CaptureR3Error("capture requires training_id and predictions")
        content: dict[str, Any] = _jsonable(capture)
        content["predictions_sha256"] = content_sha256(rows)
        content["n_predictions"] = len(rows)
        content["schema_version"] = SCHEMA_VERSION
        content["capture_id"] = CAPTURE_PREFIX + hashlib.sha256(canonical_bytes({
            "training_id": training_id,
            "dataset_hash": content.get("dataset_hash"),
            "predictions_sha256": content["predictions_sha256"],
        })).hexdigest()[:16]
        content["partitions"] = sorted({str(row.get("partition")) for row in rows})
        content["folds"] = sorted({str(row["fold_id"]) for row in rows if row.get("fold_id")})
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(training_id)
        if path.exists():
            raise DuplicateCaptureR3Error(f"capture already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_pc3_", suffix=".json", delete=False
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
            raise CorruptCaptureR3Error(f"unreadable capture: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptCaptureR3Error("unsupported capture schema")
        content = payload.get("content")
        if not isinstance(content, dict) or not isinstance(content.get("predictions"), list):
            raise CorruptCaptureR3Error("missing capture content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptCaptureR3Error("content hash mismatch")
        rows = content["predictions"]
        if content.get("predictions_sha256") != content_sha256(rows):
            raise CorruptCaptureR3Error("predictions hash mismatch")
        if content.get("n_predictions") != len(rows):
            raise CorruptCaptureR3Error("prediction count mismatch")
        classes = tuple(sorted({_class_key(k) for row in rows
                                for k in (row.get("base_probabilities") or {})}))
        for row in rows:
            if row.get("partition") not in VALID_PARTITIONS:
                raise CorruptCaptureR3Error("invalid partition in capture")
            for key in ("base_probabilities", "calibrated_probabilities"):
                if row.get(key) and validate_probabilities(row[key], classes=classes)["status"] != OBSERVED:
                    raise CorruptCaptureR3Error(f"invalid {key} in capture")
            available = row.get("regime_available_at")
            timestamp = row.get("timestamp")
            if available and timestamp and pd.Timestamp(available) > pd.Timestamp(timestamp):
                raise CorruptCaptureR3Error("non-causal regime in capture")
        return payload

    def load(self, training_id: str) -> dict[str, Any]:
        path = self._path(training_id)
        if not path.exists():
            raise CaptureR3Error(f"capture not found: {training_id}")
        return self._load(path)

    def list_trainings(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[len(CAPTURE_PREFIX):-len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{CAPTURE_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def from_r2(content: dict[str, Any]) -> dict[str, Any]:
    """Adapt R2 evidence into R3 without inventing calibrated or regime data."""

    rows = []
    for row in content.get("predictions") or []:
        rows.append(
            PredictionCaptureR3(
                experiment_id=row.get("experiment_id"), training_id=row.get("training_id"),
                model_id=row.get("model_id"), dataset_hash=row.get("dataset_hash"),
                code_identity_hash=row.get("code_identity_hash"),
                target_hash=row.get("target_hash"), feature_hash=row.get("feature_hash"),
                observation_index=row.get("observation_index"), timestamp=row.get("timestamp"),
                prediction_timestamp=row.get("prediction_timestamp") or row.get("timestamp"),
                decision_timestamp=row.get("decision_timestamp") or row.get("timestamp"),
                decision_contract_id=row.get("decision_contract_id"),
                model_artifact_sha256=row.get("model_artifact_sha256"),
                calibrator_artifact_sha256=row.get("calibrator_artifact_sha256"),
                temporal_validation_status=row.get("temporal_validation_status"),
                partition=row.get("partition"), fold_id=row.get("fold_id"),
                true_label=row.get("true_label"), predicted_label=row.get("predicted_label"),
                base_probabilities=dict(row.get("base_probabilities") or row.get("probabilities") or {}),
                calibrated_probabilities=dict(row.get("calibrated_probabilities") or {}),
                calibration_status=row.get("calibration_status", NOT_AVAILABLE),
                calibrator_id=None,
                regime_label=row.get("regime_label"),
                regime_source=row.get("regime_source", NOT_AVAILABLE),
                regime_available_at=row.get("regime_available_at"),
                feature_candidate_id=row.get("feature_candidate_id"),
                feature_candidate_hash=row.get("feature_candidate_hash"),
                evidence_status=row.get("evidence_status", OBSERVED),
            ).to_dict()
        )
    return {
        "experiment_id": content.get("experiment_id"),
        "training_id": content.get("training_id"),
        "model_id": content.get("model_id"),
        "dataset_hash": content.get("dataset_hash"),
        "code_identity": content.get("code_identity"),
        "source_schema_version": 2,
        "predictions": rows,
        "note": "Adaptado desde R2; evidencia no disponible no se reconstruye.",
    }


def to_r2(content: dict[str, Any]) -> dict[str, Any]:
    """Expose R3 evidence to R2 analysis without duplicating metrics."""

    rows = []
    for row in content.get("predictions") or []:
        rows.append({
            "experiment_id": row.get("experiment_id"),
            "training_id": row.get("training_id"),
            "model_id": row.get("model_id"),
            "dataset_hash": row.get("dataset_hash"),
            "code_identity_hash": row.get("code_identity_hash"),
            "observation_index": row.get("observation_index"),
            "timestamp": row.get("timestamp"),
            "prediction_timestamp": row.get("prediction_timestamp"),
            "decision_timestamp": row.get("decision_timestamp"),
            "decision_contract_id": row.get("decision_contract_id"),
            "model_artifact_sha256": row.get("model_artifact_sha256"),
            "calibrator_artifact_sha256": row.get("calibrator_artifact_sha256"),
            "temporal_validation_status": row.get("temporal_validation_status"),
            "partition": row.get("partition"),
            "fold_id": row.get("fold_id"),
            "true_label": row.get("true_label"),
            "predicted_label": row.get("predicted_label"),
            "base_probabilities": dict(row.get("base_probabilities") or {}),
            "calibrated_probabilities": dict(row.get("calibrated_probabilities") or {}),
            "calibration_status": row.get("calibration_status", NOT_AVAILABLE),
            "regime_label": row.get("regime_label"),
            "regime_source": row.get("regime_source", NOT_AVAILABLE),
            "regime_available_at": row.get("regime_available_at"),
            "feature_candidate_id": row.get("feature_candidate_id"),
            "feature_candidate_hash": row.get("feature_candidate_hash"),
            "target_hash": row.get("target_hash"),
            "feature_hash": row.get("feature_hash"),
            "evidence_status": row.get("evidence_status", OBSERVED),
        })
    return {
        "experiment_id": content.get("experiment_id"),
        "training_id": content.get("training_id"),
        "model_id": content.get("model_id"),
        "dataset_hash": content.get("dataset_hash"),
        "code_identity": content.get("code_identity"),
        "schema_version": 2,
        "calibration_metadata": content.get("calibration_metadata") or {},
        "predictions": rows,
    }


def capture_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "capture_version": CAPTURE_R3_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "partitions": list(VALID_PARTITIONS),
        "calibration_statuses": list(VALID_CALIBRATION_STATUSES),
        "regime_sources": list(VALID_REGIME_SOURCES),
        "probability_tolerance": PROBABILITY_TOLERANCE,
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
