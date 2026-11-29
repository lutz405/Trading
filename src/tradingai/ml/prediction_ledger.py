"""Per-observation prediction evidence for ML experiments.

This module is a consumer-side ledger: it records predictions that the caller
has already produced, with explicit provenance hashes.  It never trains,
selects a model or changes an existing metric.  Historical records without a
ledger remain readable.

All timestamps, indices and labels supplied by the caller are preserved as-is.
Missing values are represented by ``None`` and never invented.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

PREDICTION_SCHEMA_VERSION = 1
LEDGER_VERSION = "1.0.0"
RECORD_SUFFIX = ".json"
LEDGER_PREFIX = "PL-"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

VALID_PARTITIONS = ("train", "validation", "test", "walk_forward")
VALID_PREDICTION_STATUSES = (
    OBSERVED, "ok", "insufficient_evidence", "invalid_probabilities"
)


class PredictionLedgerError(Exception):
    """Base error for prediction ledgers."""


class DuplicatePredictionLedgerError(PredictionLedgerError):
    """Raised when a ledger for the same training already exists."""


class CorruptPredictionLedgerError(PredictionLedgerError):
    """Raised when a stored ledger fails validation."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def canonical_bytes(payload: Any) -> bytes:
    """Canonical JSON with strict non-finite rejection."""

    return json.dumps(
        _jsonable(payload), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str, allow_nan=False,
    ).encode("utf-8")


def content_sha256(content: Any) -> str:
    return hashlib.sha256(canonical_bytes(content)).hexdigest()


@dataclass(frozen=True)
class PredictionEvidence:
    experiment_id: str | None = None
    training_id: str | None = None
    model_id: str | None = None
    dataset_hash: str | None = None
    timestamp: str | None = None
    observation_index: int | None = None
    partition: str | None = None
    fold_id: str | None = None
    true_label: int | float | None = None
    predicted_label: int | float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    prediction_status: str = OBSERVED
    model_identity_hash: str | None = None
    target_config_hash: str | None = None
    feature_config_hash: str | None = None

    def __post_init__(self) -> None:
        if self.partition is not None and self.partition not in VALID_PARTITIONS:
            raise ValueError(f"invalid partition: {self.partition}")
        if self.prediction_status not in VALID_PREDICTION_STATUSES:
            raise ValueError(f"invalid prediction status: {self.prediction_status}")
        for label in (self.true_label, self.predicted_label):
            if label is not None and isinstance(label, (int, float)) and not np.isfinite(float(label)):
                raise ValueError("labels must be finite")
        for key, value in self.probabilities.items():
            if not isinstance(value, (int, float)) or not np.isfinite(float(value)):
                raise ValueError(f"non-finite probability for class {key}")
            if not 0.0 <= float(value) <= 1.0:
                raise ValueError(f"probability outside [0,1] for class {key}")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if np.isfinite(number) else None


def build_prediction_evidence(
    *,
    experiment_id: str | None,
    training_id: str | None,
    model_id: str | None,
    dataset_hash: str | None,
    timestamps: list[str] | None,
    observation_indices: list[int] | None,
    partition: str,
    fold_id: str | None,
    true_labels: Any,
    predicted_labels: Any,
    probabilities: Any,
    model_identity_hash: str | None,
    target_config_hash: str | None,
    feature_config_hash: str | None,
) -> list[dict[str, Any]]:
    """Build typed evidence from already-computed predictions.

    ``timestamps`` and ``observation_indices`` are positional lists aligned with
    the prediction arrays.  A missing or misaligned input reduces the status to
    ``insufficient_evidence``; no timestamp or probability is fabricated.
    """

    y_true = list(true_labels)
    y_pred = list(predicted_labels)
    n = len(y_true)
    if n != len(y_pred):
        raise PredictionLedgerError("true and predicted labels have different lengths")
    proba = np.asarray(probabilities, dtype=float) if probabilities is not None else None
    if proba is not None and proba.ndim != 2:
        raise PredictionLedgerError("probabilities must be a 2-D array")
    if proba is not None and proba.shape[0] != n:
        raise PredictionLedgerError("probabilities and labels have different lengths")
    rows: list[dict[str, Any]] = []
    for position in range(n):
        row_proba = proba[position] if proba is not None else None
        if row_proba is not None and (
            not np.isfinite(row_proba).all()
            or (row_proba < 0).any()
            or (row_proba > 1).any()
            or row_proba.sum() <= 0
        ):
            status = "invalid_probabilities"
            row_proba = None
        else:
            status = OBSERVED
        mapping = {
            str(index): float(value)
            for index, value in enumerate(row_proba)
        } if row_proba is not None else {}
        timestamp = (
            timestamps[position]
            if timestamps is not None and 0 <= position < len(timestamps)
            else None
        )
        observation_index = (
            observation_indices[position]
            if observation_indices is not None and 0 <= position < len(observation_indices)
            else None
        )
        if timestamp is None or observation_index is None:
            status = "insufficient_evidence"
        rows.append(
            PredictionEvidence(
                experiment_id=experiment_id,
                training_id=training_id,
                model_id=model_id,
                dataset_hash=dataset_hash,
                timestamp=timestamp,
                observation_index=observation_index,
                partition=partition,
                fold_id=fold_id,
                true_label=_number(y_true[position])
                if isinstance(y_true[position], (int, float)) else y_true[position],
                predicted_label=_number(y_pred[position])
                if isinstance(y_pred[position], (int, float)) else y_pred[position],
                probabilities=mapping,
                prediction_status=status,
                model_identity_hash=model_identity_hash,
                target_config_hash=target_config_hash,
                feature_config_hash=feature_config_hash,
            ).to_dict()
        )
    return rows


def prediction_ledger_root() -> Path:
    explicit = os.environ.get("TRADINGAI_PREDICTION_LEDGER_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "prediction_ledger").resolve()


class PredictionLedgerStore:
    """Immutable, content-addressed prediction ledgers keyed by training id."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else prediction_ledger_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("prediction ledger root must be a directory")

    def _path(self, training_id: str) -> Path:
        if not isinstance(training_id, str) or not ID_PATTERN.fullmatch(training_id):
            raise ValueError("invalid training id for prediction ledger")
        path = (self.root / f"{LEDGER_PREFIX}{training_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("prediction ledger path escapes the store root")
        return path

    def ledger_id(self, content: dict[str, Any]) -> str:
        return LEDGER_PREFIX + hashlib.sha256(canonical_bytes({
            "training_id": content.get("training_id"),
            "dataset_hash": content.get("dataset_hash"),
            "predictions_sha256": content["predictions_sha256"],
        })).hexdigest()[:16]

    def save(self, ledger: dict[str, Any]) -> Path:
        training_id = str(ledger.get("training_id") or "")
        if not training_id:
            raise PredictionLedgerError("ledger is missing training_id")
        rows = ledger.get("predictions")
        if not isinstance(rows, list):
            raise PredictionLedgerError("ledger is missing predictions")
        content: dict[str, Any] = _jsonable(ledger)
        content["predictions_sha256"] = content_sha256(rows)
        content["n_predictions"] = len(rows)
        content["ledger_id"] = self.ledger_id(content)
        content["partitions"] = sorted({str(row.get("partition")) for row in rows})
        content["folds"] = sorted({str(row["fold_id"]) for row in rows if row.get("fold_id")})
        payload = {
            "schema_version": PREDICTION_SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(training_id)
        if path.exists():
            raise DuplicatePredictionLedgerError(f"prediction ledger already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_prediction_",
                suffix=".json", delete=False,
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
            raise CorruptPredictionLedgerError(f"unreadable prediction ledger: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != PREDICTION_SCHEMA_VERSION:
            raise CorruptPredictionLedgerError("unsupported prediction ledger schema")
        content = payload.get("content")
        if not isinstance(content, dict) or not isinstance(content.get("predictions"), list):
            raise CorruptPredictionLedgerError("missing prediction ledger content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptPredictionLedgerError("content hash mismatch")
        rows = content["predictions"]
        if content.get("predictions_sha256") != content_sha256(rows):
            raise CorruptPredictionLedgerError("predictions hash mismatch")
        if content.get("n_predictions") != len(rows):
            raise CorruptPredictionLedgerError("prediction count mismatch")
        expected = {str(row.get("partition")) for row in rows}
        if expected - set(VALID_PARTITIONS):
            raise CorruptPredictionLedgerError("invalid partition in ledger")
        for row in rows:
            if not isinstance(row, dict):
                raise CorruptPredictionLedgerError("invalid prediction row")
            probabilities = row.get("probabilities") or {}
            values = [v for v in probabilities.values() if isinstance(v, (int, float))]
            if any(v < 0 or v > 1 or not np.isfinite(v) for v in values):
                raise CorruptPredictionLedgerError("invalid probability in ledger")
        return payload

    def load(self, training_id: str) -> dict[str, Any]:
        path = self._path(training_id)
        if not path.exists():
            raise PredictionLedgerError(f"prediction ledger not found: {training_id}")
        return self._load(path)

    def list_trainings(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[len(LEDGER_PREFIX):-len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{LEDGER_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def prediction_ledger_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "ledger_version": LEDGER_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": PREDICTION_SCHEMA_VERSION,
        "partitions": list(VALID_PARTITIONS),
        "prediction_statuses": list(VALID_PREDICTION_STATUSES),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
