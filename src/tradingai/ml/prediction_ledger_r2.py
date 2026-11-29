"""Prediction Ledger R2 — compatible evolution of Prediction Ledger R1.

R2 adds explicit provenance for base vs calibrated probabilities and for the
temporal availability of the market regime.  It never reconstructs a missing
R1 value: absent calibrated probabilities or regimes are stored as
NOT_AVAILABLE.  R1 records remain readable and are never rewritten.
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

from tradingai.ml.prediction_ledger import PredictionLedgerStore

LEDGER_R2_VERSION = "1.0.0"
SCHEMA_VERSION = 2
RECORD_SUFFIX = ".json"
LEDGER_PREFIX = "PL2-"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
NOT_AVAILABLE = "NOT_AVAILABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

VALID_PARTITIONS = ("train", "validation", "test", "walk_forward")
VALID_CALIBRATION_STATUSES = (OBSERVED, NOT_AVAILABLE, "not_fitted")
VALID_REGIME_SOURCES = (NOT_AVAILABLE, "causal_at_prediction", "unknown_at_prediction")


class LedgerR2Error(Exception):
    """Base error for R2 ledgers."""


class DuplicateLedgerR2Error(LedgerR2Error):
    """Raised when an R2 ledger already exists."""


class CorruptLedgerR2Error(LedgerR2Error):
    """Raised when an R2 ledger fails validation."""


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
class PredictionEvidenceR2:
    experiment_id: str | None = None
    training_id: str | None = None
    model_id: str | None = None
    dataset_hash: str | None = None
    code_identity_hash: str | None = None
    observation_index: int | None = None
    timestamp: str | None = None
    partition: str | None = None
    fold_id: str | None = None
    true_label: int | float | None = None
    predicted_label: int | float | None = None
    base_probabilities: dict[str, float] = field(default_factory=dict)
    calibrated_probabilities: dict[str, float] = field(default_factory=dict)
    calibration_status: str = NOT_AVAILABLE
    regime_label: str | None = None
    regime_available_at: str | None = None
    regime_source: str = NOT_AVAILABLE
    target_hash: str | None = None
    feature_hash: str | None = None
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
        for probabilities in (self.base_probabilities, self.calibrated_probabilities):
            for class_label, value in probabilities.items():
                if not isinstance(value, (int, float)) or not np.isfinite(float(value)):
                    raise ValueError(f"non-finite probability for class {class_label}")
                if not 0.0 <= float(value) <= 1.0:
                    raise ValueError(f"probability outside [0,1] for class {class_label}")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def validate_probabilities(
    probabilities: Mapping[str, Any],
    *,
    expected_classes: tuple[str, ...] | None = None,
    tolerance: float = 1e-6,
) -> dict[str, Any]:
    """Validate dimensions, finite values and row sums; empty means unavailable."""

    if not probabilities:
        return {"status": NOT_AVAILABLE, "reason": "sin probabilidades registradas"}
    if expected_classes is not None:
        missing = [name for name in expected_classes if name not in probabilities]
        extra = [name for name in probabilities if name not in expected_classes]
        if missing or extra:
            return {
                "status": INSUFFICIENT_EVIDENCE,
                "reason": f"clases incompletas: missing={missing}, extra={extra}",
            }
    values: list[float] = []
    for class_label, value in probabilities.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"status": INSUFFICIENT_EVIDENCE, "reason": f"probabilidad no numérica: {class_label}"}
        number = float(value)
        if not np.isfinite(number) or not 0.0 <= number <= 1.0:
            return {"status": INSUFFICIENT_EVIDENCE, "reason": f"probabilidad inválida: {class_label}"}
        values.append(number)
    total = sum(values)
    if abs(total - 1.0) > tolerance:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "reason": f"la suma de probabilidades es {total:.8f}, no 1",
        }
    return {"status": OBSERVED, "n_classes": len(values), "sum": total}


def _coerce_label(value: Any) -> Any:
    """Normalize numeric labels without inventing a class."""

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return value
        return int(number) if number.is_integer() else number
    return value


def from_r1(ledger_r1: dict[str, Any]) -> dict[str, Any]:
    """Adapt an R1 ledger without rewriting it or inventing R2-only fields."""

    content_value = ledger_r1.get("content")
    content: dict[str, Any] = content_value if isinstance(content_value, dict) else {}
    rows: list[dict[str, Any]] = []
    for row in content.get("predictions") or []:
        base = dict(row.get("probabilities") or {})
        rows.append(
            PredictionEvidenceR2(
                experiment_id=row.get("experiment_id"),
                training_id=row.get("training_id"),
                model_id=row.get("model_id"),
                dataset_hash=row.get("dataset_hash"),
                code_identity_hash=None,
                observation_index=row.get("observation_index"),
                timestamp=row.get("timestamp"),
                partition=row.get("partition"),
                fold_id=row.get("fold_id"),
                true_label=_coerce_label(row.get("true_label")),
                predicted_label=_coerce_label(row.get("predicted_label")),
                base_probabilities=base,
                calibrated_probabilities={},
                calibration_status=NOT_AVAILABLE,
                regime_label=None,
                regime_available_at=None,
                regime_source=NOT_AVAILABLE,
                target_hash=row.get("target_config_hash"),
                feature_hash=row.get("feature_config_hash"),
                evidence_status=row.get("prediction_status", OBSERVED),
            ).to_dict()
        )
    return {
        "experiment_id": content.get("experiment_id"),
        "training_id": content.get("training_id"),
        "model_id": content.get("model_id"),
        "dataset_hash": content.get("dataset_hash"),
        "code_identity": content.get("code_identity"),
        "source_schema_version": 1,
        "source_ledger_id": content.get("ledger_id"),
        "calibration_metadata": content.get("calibration") or {},
        "predictions": rows,
        "note": (
            "Convertido desde R1; las probabilidades calibradas y el régimen no están "
            "disponibles y no se reconstruyen retrospectivamente."
        ),
    }


def attach_calibrated_probabilities(
    ledger: dict[str, Any],
    calibrated: Mapping[int, Mapping[str, float]],
    *,
    status: str = OBSERVED,
) -> dict[str, Any]:
    """Attach calibrated probabilities already computed from trusted artifacts."""

    if status not in VALID_CALIBRATION_STATUSES:
        raise ValueError(f"invalid calibration status: {status}")
    result = _jsonable(ledger)
    attached = 0
    for row in result["predictions"]:
        index = row.get("observation_index")
        if index in calibrated:
            vector = dict(calibrated[index])
            validation = validate_probabilities(vector)
            if validation["status"] == OBSERVED:
                row["calibrated_probabilities"] = vector
                row["calibration_status"] = status
                attached += 1
    result["n_calibrated"] = attached
    return result


def attach_causal_regimes(
    ledger: dict[str, Any],
    regimes: Mapping[int, str],
    *,
    available_at: str,
) -> dict[str, Any]:
    """Attach regimes only when the caller proves availability at decision time."""

    result = _jsonable(ledger)
    attached = 0
    for row in result["predictions"]:
        index = row.get("observation_index")
        if index in regimes:
            label = str(regimes[index])
            row["regime_label"] = label
            row["regime_available_at"] = available_at
            row["regime_source"] = (
                "unknown_at_prediction" if label == "unknown" else "causal_at_prediction"
            )
            attached += 1
    result["n_regimes_attached"] = attached
    return result


def ledger_r2_root() -> Path:
    explicit = os.environ.get("TRADINGAI_PREDICTION_LEDGER_R2_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "prediction_ledger_r2").resolve()


class PredictionLedgerR2Store:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else ledger_r2_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("R2 ledger root must be a directory")

    def _path(self, training_id: str) -> Path:
        if not isinstance(training_id, str) or not ID_PATTERN.fullmatch(training_id):
            raise ValueError("invalid training id for R2 ledger")
        path = (self.root / f"{LEDGER_PREFIX}{training_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("R2 ledger path escapes the store root")
        return path

    def save(self, ledger: dict[str, Any]) -> Path:
        training_id = str(ledger.get("training_id") or "")
        rows = ledger.get("predictions")
        if not training_id or not isinstance(rows, list):
            raise LedgerR2Error("R2 ledger requires training_id and predictions")
        for row in rows:
            row_validation = validate_probabilities(row.get("base_probabilities") or {})
            if row_validation["status"] not in {OBSERVED, NOT_AVAILABLE}:
                raise LedgerR2Error("invalid base probabilities in R2 ledger")
            if row.get("calibrated_probabilities"):
                cal_validation = validate_probabilities(row["calibrated_probabilities"])
                if cal_validation["status"] != OBSERVED:
                    raise LedgerR2Error("invalid calibrated probabilities in R2 ledger")
        content: dict[str, Any] = _jsonable(ledger)
        content["predictions_sha256"] = content_sha256(rows)
        content["n_predictions"] = len(rows)
        content["schema_version"] = SCHEMA_VERSION
        content["ledger_id"] = LEDGER_PREFIX + hashlib.sha256(canonical_bytes({
            "training_id": training_id,
            "dataset_hash": content.get("dataset_hash"),
            "predictions_sha256": content["predictions_sha256"],
        })).hexdigest()[:16]
        content["partitions"] = sorted({str(row.get("partition")) for row in rows})
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(training_id)
        if path.exists():
            raise DuplicateLedgerR2Error(f"R2 ledger already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_pl2_", suffix=".json", delete=False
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
            raise CorruptLedgerR2Error(f"unreadable R2 ledger: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptLedgerR2Error("unsupported R2 ledger schema")
        content = payload.get("content")
        if not isinstance(content, dict) or not isinstance(content.get("predictions"), list):
            raise CorruptLedgerR2Error("missing R2 ledger content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptLedgerR2Error("content hash mismatch")
        rows = content["predictions"]
        if content.get("predictions_sha256") != content_sha256(rows):
            raise CorruptLedgerR2Error("predictions hash mismatch")
        if content.get("n_predictions") != len(rows):
            raise CorruptLedgerR2Error("prediction count mismatch")
        expected_classes = tuple(sorted({key for row in rows for key in (row.get("base_probabilities") or {})}))
        for row in rows:
            for key in ("base_probabilities", "calibrated_probabilities"):
                if row.get(key):
                    result = validate_probabilities(row[key], expected_classes=expected_classes or None)
                    if result["status"] != OBSERVED:
                        raise CorruptLedgerR2Error(f"invalid {key}: {result['reason']}")
            if row.get("partition") not in VALID_PARTITIONS:
                raise CorruptLedgerR2Error("invalid partition in R2 ledger")
        return payload

    def load(self, training_id: str) -> dict[str, Any]:
        path = self._path(training_id)
        if not path.exists():
            raise LedgerR2Error(f"R2 ledger not found: {training_id}")
        return self._load(path)

    def list_trainings(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[len(LEDGER_PREFIX):-len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{LEDGER_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )

    def migrate_r1(self, training_id: str, *, r1_root: str | Path | None = None) -> Path:
        r1 = PredictionLedgerStore(r1_root).load(training_id)
        return self.save(from_r1(r1))


def ledger_r2_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "ledger_version": LEDGER_R2_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "compatible_with_schema": 1,
        "calibration_statuses": list(VALID_CALIBRATION_STATUSES),
        "regime_sources": list(VALID_REGIME_SOURCES),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
